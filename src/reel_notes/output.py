"""Plain-Markdown-default and opt-in Obsidian note renderer for Reel-Notes v2."""

from __future__ import annotations

from datetime import date
import html
from importlib import resources
import os
from pathlib import Path
import re
import tempfile
from typing import Any
import urllib.parse

from reel_notes import history, queue_state
from reel_notes.config import Settings
from reel_notes.instructions import resolve_platform_descriptors
from reel_notes.note_schema import validate_summary
from reel_notes.sanitiser import (
    FLAGGED_NOTE_WARNING,
    _strip_invisible_and_control,
    sanitise_platform,
    sanitise_uri_contexts,
)


_SAFE_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_SAFE_LANG_RE = re.compile(r"^[A-Za-z0-9_+-]{0,32}$")
_BRACKET_LABEL_BODY = r"(?:[^\]\n]|\n(?!\s*\n))"
_MD_IMAGE_START_RE = re.compile(rf"!\[{_BRACKET_LABEL_BODY}*\]\(")
_MD_LINK_TITLE_TAIL_RE = re.compile(r'(\s*(?:"[^"\n]*"|\'[^\'\n]*\')?\s*)$')
_MD_IMAGE_REF_USED_RE = re.compile(
    rf"!\[({_BRACKET_LABEL_BODY}*)\]\[({_BRACKET_LABEL_BODY}+)\]|!\[(?!\[)({_BRACKET_LABEL_BODY}+)\](?:\[\])?(?!\()"
)
_MD_REF_DEF_LINE_RE = re.compile(rf"^([ \t]*\[({_BRACKET_LABEL_BODY}+)\]:[ \t]*)(<[^>\n]+>|\S+)", re.MULTILINE)
_HTML_IMG_TAG_RE = re.compile(
    r"<(?:img|video|audio|source|iframe|embed|object|image)\b[^>]*>",
    re.IGNORECASE,
)
_HTML_IMG_SRC_ATTR_RE = re.compile(
    r"\b(?:srcset|src|poster|data|xlink:href|href)\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s\"'=<>`]+))",
    re.IGNORECASE,
)


class OutputError(ValueError):
    """Fail-closed rendering/filesystem error mapped to REEL_NOTES_ERROR."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"REEL_NOTES_ERROR {code}: {message}")


def _is_external_http_uri(raw_target: str) -> bool:
    """Return True when canonicalised target uses http(s):// or protocol-relative //."""
    candidate = raw_target.strip()
    if candidate.startswith("<") and candidate.endswith(">") and len(candidate) >= 2:
        candidate = candidate[1:-1]
    for _ in range(3):
        unescaped = html.unescape(urllib.parse.unquote(candidate))
        if unescaped == candidate:
            break
        candidate = unescaped
    stripped = _strip_invisible_and_control(candidate)
    normalised = "".join(ch for ch in stripped if not ch.isspace()).lower()
    return normalised.startswith(("http://", "https://", "//"))


def _strip_external_md_inline_images(text: str) -> str:
    """Neutralise external http(s):// and protocol-relative inline Markdown images."""
    out: list[str] = []
    pos = 0
    n = len(text)
    while pos < n:
        m = _MD_IMAGE_START_RE.search(text, pos)
        if m is None:
            out.append(text[pos:])
            break
        idx = m.end()
        depth = 1
        while idx < n and depth > 0:
            ch = text[idx]
            if ch == "\\" and idx + 1 < n:
                idx += 2
                continue
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    break
            elif ch == "\n" and idx + 1 < n and text[idx + 1] == "\n":
                break
            idx += 1

        if depth != 0:
            out.append(text[pos : m.end()])
            pos = m.end()
            continue

        inner = text[m.end() : idx]
        body = inner.lstrip()
        tail_match = _MD_LINK_TITLE_TAIL_RE.search(body)
        tail = tail_match.group(1) if tail_match else ""
        target = body[: len(body) - len(tail)] if tail else body

        out.append(text[pos : m.start()])
        if target and _is_external_http_uri(target):
            out.append("[external-image-blocked]")
        else:
            out.append(text[m.start() : idx + 1])
        pos = idx + 1
    return "".join(out)


def _strip_external_images(text: str) -> str:
    """Neutralise external http(s):// Markdown inline/ref images and HTML media/vector tags."""
    out = _strip_external_md_inline_images(text)

    image_refs: set[str] = set()
    for m in _MD_IMAGE_REF_USED_RE.finditer(out):
        lbl = (m.group(2) if m.group(2) is not None else m.group(3)) or ""
        norm_lbl = " ".join(lbl.strip().lower().split())
        if norm_lbl:
            image_refs.add(norm_lbl)

    if image_refs:
        blocked_refs: set[str] = set()

        def _replace_img_ref_def(match: re.Match[str]) -> str:
            prefix, label, target = match.group(1), match.group(2), match.group(3)
            norm_lbl = " ".join(label.strip().lower().split())
            if norm_lbl in image_refs and _is_external_http_uri(target):
                blocked_refs.add(norm_lbl)
                return f"{prefix}image-blocked:"
            return match.group(0)

        out = _MD_REF_DEF_LINE_RE.sub(_replace_img_ref_def, out)
        if blocked_refs:
            def _replace_img_ref_use(match: re.Match[str]) -> str:
                lbl = (match.group(2) if match.group(2) is not None else match.group(3)) or ""
                norm_lbl = " ".join(lbl.strip().lower().split())
                if norm_lbl in blocked_refs:
                    return "[external-image-blocked]"
                return match.group(0)

            out = _MD_IMAGE_REF_USED_RE.sub(_replace_img_ref_use, out)

    def _replace_html_img(match: re.Match[str]) -> str:
        tag = match.group(0)
        for attr_m in _HTML_IMG_SRC_ATTR_RE.finditer(tag):
            attr_name = attr_m.group(0).split("=", 1)[0].strip().lower()
            dq, sq, uq = attr_m.group(1), attr_m.group(2), attr_m.group(3)
            val = dq if dq is not None else (sq if sq is not None else (uq or ""))
            if attr_name == "srcset":
                candidates = [part for part in html.unescape(val).split(",") if part.strip()]
                if any(_is_external_http_uri(c) for c in candidates):
                    return "[external-image-blocked]"
            elif _is_external_http_uri(val):
                return "[external-image-blocked]"
        return tag

    return _HTML_IMG_TAG_RE.sub(_replace_html_img, out)


def _sanitise_markdown_output(text: str) -> str:
    """Neutralise dangerous URI schemes and external http(s) images without altering free prose."""
    return _strip_external_images(sanitise_uri_contexts(text))


def _sanitise_filename(name: str, *, max_len: int = 100) -> str:
    cleaned = _SAFE_FILENAME_RE.sub("_", " ".join(str(name).split())).strip(" ._")
    return (cleaned or "Untitled Note")[:max_len].strip(" ._") or "Untitled Note"


def _sanitise_filename_with_suffix(title: str, suffix: str) -> str:
    suffix_part = f" ({suffix})"
    max_stem = max(16, 120 - len(suffix_part))
    return f"{_sanitise_filename(title, max_len=max_stem)}{suffix_part}"


def _escape_yaml_double_quoted(value: str) -> str:
    collapsed = " ".join(str(value).split())
    return collapsed.replace("\\", "\\\\").replace('"', '\\"')


def _load_template(name: str) -> str:
    tpl_path = resources.files("reel_notes") / "templates" / f"{name}.md"
    return tpl_path.read_text(encoding="utf-8")


def _check_path_symlinks_and_containment(target: Path, output_dir: Path) -> None:
    """Reject symlinks along target chain and ensure strict containment within output_dir."""
    if output_dir.is_symlink():
        raise OutputError("SYMLINK", "output_dir cannot be a symlink.")
    real_out = Path(os.path.realpath(str(output_dir)))
    if target.is_symlink():
        raise OutputError("SYMLINK", f"Refusing symlink target path {target.name!r}.")

    try:
        rel = target.relative_to(output_dir)
    except ValueError as exc:
        try:
            rel = target.relative_to(real_out)
        except ValueError:
            raise OutputError("OUTSIDE_OUTPUT", f"Target path {target.name!r} escapes output_dir.") from exc

    cur = output_dir
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise OutputError("SYMLINK", f"Refusing symlink path component {cur.name!r} under output_dir.")

    resolved_parent = Path(os.path.realpath(str(target.parent)))
    if os.path.commonpath([str(real_out), str(resolved_parent)]) != str(real_out):
        raise OutputError("OUTSIDE_OUTPUT", f"Resolved path {target.name!r} escapes output_dir.")


def _atomic_write_text(dest: Path, content: str, output_dir: Path) -> Path:
    """Atomically write UTF-8 text via temp file + fsync + os.replace after symlink/containment checks."""
    _check_path_symlinks_and_containment(dest, output_dir)
    dest.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    _check_path_symlinks_and_containment(dest, output_dir)

    fd, tmp_name = tempfile.mkstemp(dir=str(dest.parent), prefix=f".{dest.stem}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dest)
        os.chmod(dest, 0o600)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return Path(os.path.realpath(str(dest)))


def _scan_output_dir_notes(output_dir: Path) -> set[str]:
    """Scan only output_dir (skipping symlinks) for stem names usable as wikilink targets."""
    if output_dir.is_symlink() or not output_dir.is_dir():
        return set()
    stems: set[str] = set()
    for root, dirs, files in os.walk(output_dir, followlinks=False):
        root_path = Path(root)
        dirs[:] = [d for d in dirs if not (root_path / d).is_symlink()]
        for fname in files:
            fpath = root_path / fname
            if fpath.is_symlink():
                continue
            if fname.endswith(".md"):
                stems.add(Path(fname).stem)
    return stems


def _build_body_sections(
    validated: dict[str, Any],
    desc: dict[str, str],
    meta: dict[str, Any],
    *,
    external_media: bool,
) -> dict[str, str]:
    overview = _sanitise_markdown_output(validated["overview"].strip())
    detailed_summary = _sanitise_markdown_output(validated["detailed_summary"].strip())

    concept_lines: list[str] = []
    timestamp_lines: list[str] = []
    for kc in validated["key_concepts"]:
        cname = _sanitise_markdown_output(" ".join(kc["concept"].split()))
        ts = " ".join(kc["timestamp"].split())
        expl = _sanitise_markdown_output(kc["explanation"].strip())
        line = f"- **{cname}** ({ts}): {expl}" if ts else f"- **{cname}**: {expl}"
        concept_lines.append(line)
        if ts:
            timestamp_lines.append(f"- `{ts}` — {cname}")
        for sc in kc.get("sub_concepts", []):
            sc_name = _sanitise_markdown_output(" ".join(sc["concept"].split()))
            sc_ts = " ".join(sc["timestamp"].split())
            if sc_ts:
                timestamp_lines.append(f"  - `{sc_ts}` — {sc_name}")

    snippets = validated.get("code_snippets") or []
    if snippets:
        sn_blocks = ["## Code Snippets", ""]
        for sn in snippets:
            sdesc = _sanitise_markdown_output(sn["description"].strip())
            raw_lang = sn["language"].strip()
            lang = (
                raw_lang
                if _SAFE_LANG_RE.fullmatch(raw_lang)
                else re.sub(r"[^A-Za-z0-9_+-]+", "", raw_lang)[:32]
            )
            ts = sn["timestamp"].strip()
            code = _strip_invisible_and_control(str(sn["code"]).replace("\r\n", "\n").replace("\r", "\n"))
            max_backticks = max((len(m.group(0)) for m in re.finditer(r"`+", code)), default=0)
            fence = "`" * max(3, max_backticks + 1)
            header = f"### {sdesc} ({ts})" if ts else f"### {sdesc}"
            sn_blocks.append(header)
            sn_blocks.append(f"\n{fence}{lang}\n{code}\n{fence}\n")
        code_snippets_section = "\n".join(sn_blocks) + "\n"
    else:
        code_snippets_section = ""

    takeaways = "\n".join(f"- {_sanitise_markdown_output(t.strip())}" for t in validated["takeaways"]) or "- (None)"
    key_concepts_md = "\n".join(concept_lines) or "- (None)"
    timestamps_md = "\n".join(timestamp_lines) or "- (No timestamps recorded)"

    # R13: strict server-owned published_year only (never date.today())
    published_year = meta.get("published_year")
    year_part = (
        f"{published_year}, "
        if isinstance(published_year, int) and not isinstance(published_year, bool)
        else ""
    )

    # G2-D6-L-1 / SL3-CR-5: emit basename/title only for local paths (or external_media), never full host dirs
    raw_source = str(meta.get("source_url") or meta.get("title") or "")
    is_http_url = raw_source.lower().startswith(("http://", "https://"))
    if external_media or (raw_source and not is_http_url):
        source_ref = _sanitise_markdown_output(Path(raw_source).name or str(meta.get("title") or "local-media"))
        source_url_clean = source_ref
        source_markdown = source_ref
    else:
        source_url_clean = _sanitise_markdown_output(raw_source)
        source_ref = source_url_clean or _sanitise_markdown_output(str(meta.get("title") or desc["platform_label"]))
        if is_http_url and source_url_clean.startswith(("http://", "https://")):
            title_clean = _sanitise_markdown_output(str(meta.get("title") or source_url_clean))
            source_markdown = f"[{title_clean}]({source_url_clean})"
        else:
            source_markdown = source_ref

    return {
        "overview": overview,
        "key_concepts": key_concepts_md,
        "detailed_summary": detailed_summary,
        "code_snippets_section": code_snippets_section,
        "takeaways": takeaways,
        "timestamps": timestamps_md,
        "year_part": year_part,
        "source_ref": source_ref,
        "source_url_clean": source_url_clean,
        "source_markdown": source_markdown,
    }


def _allocate_concept_filename(concept_name: str, used_stems: set[str]) -> str:
    """Return a unique, collision-safe filename stem for a concept note."""
    base = _sanitise_filename(concept_name)
    candidate = base
    suffix = 2
    while candidate.lower() in used_stems:
        candidate = f"{base[:110]}_{suffix}"
        suffix += 1
    used_stems.add(candidate.lower())
    return candidate


def render_and_save(
    record: dict[str, Any],
    summary: dict[str, Any],
    settings: Settings,
    *,
    with_atomics: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Validate summary JSON and render plain Markdown (default) or opt-in Obsidian notes."""
    source_kind = str(record.get("source_kind") or "file")
    item_id = str(record.get("item_id") or record["source_id"])
    mode = str(record.get("mode") or "full")
    validated = validate_summary(summary, mode=mode)

    meta = record.get("metadata") or {}
    clean_platform = sanitise_platform(meta.get("platform"), default="media")
    desc = resolve_platform_descriptors(
        clean_platform,
        is_video=record.get("is_video"),
    )
    external_media = bool(record.get("external_media"))

    # OBS-2: Fail closed with DUPLICATE before touching any note file
    try:
        hist_data = history.load_history(settings.history_file)
    except history.HistoryError as exc:
        raise OutputError(exc.code, exc.message) from exc

    existing = history.find_duplicate(source_kind, item_id, mode, hist_data)
    if existing is not None and not force:
        raise OutputError(
            "DUPLICATE",
            f"Source {record['source_id']!r} ({mode}) was already saved at {existing.get('output_path', '<unknown>')!r}. "
            "Pass force=True to overwrite.",
        )

    output_dir = settings.output_dir
    if output_dir.is_symlink():
        raise OutputError("SYMLINK", "output_dir cannot be a symlink.")
    output_dir.mkdir(parents=True, exist_ok=True, mode=0o755)

    title = _sanitise_markdown_output(" ".join(str(meta.get("title") or record["source_id"]).split()))
    creator = _sanitise_markdown_output(" ".join(str(meta.get("uploader") or "Unknown").split()))
    mode_label = "Compact" if mode == "compact" else "Full"
    folder_name = _sanitise_filename_with_suffix(title, mode_label)
    note_dir = output_dir / folder_name

    parent_filename = folder_name
    moc_filename = _sanitise_filename_with_suffix(title, f"{mode_label} MOC")
    parent_dest = note_dir / f"{parent_filename}.md"
    moc_dest = note_dir / f"{moc_filename}.md"

    planned_atomics: list[tuple[dict[str, Any], str, str, Path]] = []
    if with_atomics:
        used_stems: set[str] = {parent_filename.lower(), moc_filename.lower()}
        for kc in validated["key_concepts"]:
            cname = _sanitise_markdown_output(" ".join(kc["concept"].split()))
            cfile = _allocate_concept_filename(cname, used_stems)
            planned_atomics.append((kc, cname, cfile, note_dir / f"{cfile}.md"))

    planned_files: list[Path] = [dest for _, _, _, dest in planned_atomics]
    planned_files.append(parent_dest)
    if settings.obsidian:
        planned_files.append(moc_dest)

    # Pre-flight symlink/containment checks across all planned outputs before collision or write
    _check_path_symlinks_and_containment(note_dir / "probe.md", output_dir)
    for dest in planned_files:
        _check_path_symlinks_and_containment(dest, output_dir)

    # Pre-write collision guard: abort if planned folder/files already exist for another source
    if not force:
        existing_targets = [p for p in planned_files if os.path.lexists(p)]
        if existing_targets or note_dir.exists():
            raise OutputError(
                "COLLISION",
                f"Planned output path for {folder_name!r} already exists on disk. "
                "Pass force=True to overwrite.",
            )

    flags = [str(f) for f in (record.get("flags") or []) if f]
    flag_warning = f"> **Warning:** {FLAGGED_NOTE_WARNING}\n\n" if flags else ""

    sections = _build_body_sections(validated, desc, meta, external_media=external_media)
    files_created: list[str] = []

    if settings.obsidian:
        raw_tags = validated.get("suggested_tags") or [f"#{desc['platform_tag']}"]
        tags_yaml = "\n".join(f"  - {t.lstrip('#')}" for t in raw_tags)
        today = date.today().isoformat()

        existing_notes = _scan_output_dir_notes(output_dir)
        related: list[str] = []
        for link_target in validated.get("suggested_links", []):
            stem = _sanitise_filename(link_target)
            if stem in existing_notes:
                related.append(f"- [[{stem}]]")

        concept_list_lines: list[str] = []
        atomic_tpl = _load_template("atomic")
        atomic_grouped_tpl = _load_template("atomic_grouped")

        for kc, cname, cfile, atomic_dest in planned_atomics:
            ts = " ".join(kc["timestamp"].split())
            expl = _sanitise_markdown_output(kc["explanation"].strip())
            subs = kc.get("sub_concepts", [])
            concept_list_lines.append(f"- [[{cfile}]]")

            if subs:
                sub_blocks: list[str] = []
                all_ts = [ts] if ts else []
                for sc in subs:
                    sc_name = _sanitise_markdown_output(" ".join(sc["concept"].split()))
                    sc_ts = " ".join(sc["timestamp"].split())
                    sc_expl = _sanitise_markdown_output(sc["explanation"].strip())
                    if sc_ts:
                        all_ts.append(sc_ts)
                    sub_blocks.append(f"### {sc_name}\n\n**Timestamp:** {sc_ts}\n\n{sc_expl}\n")
                atomic_body = atomic_grouped_tpl.format(
                    date=today,
                    tags_yaml=tags_yaml,
                    platform_tag=desc["platform_tag"],
                    source_url=_escape_yaml_double_quoted(sections["source_url_clean"]),
                    timestamp=_escape_yaml_double_quoted(ts),
                    concept_name=cname,
                    all_timestamps=", ".join(all_ts) or ts,
                    explanation=expl,
                    sub_concepts_section="\n".join(sub_blocks),
                    parent_filename=parent_filename,
                    moc_filename=moc_filename,
                    concepts_index_label=desc["concepts_index_label"],
                )
            else:
                atomic_body = atomic_tpl.format(
                    date=today,
                    tags_yaml=tags_yaml,
                    platform_tag=desc["platform_tag"],
                    source_url=_escape_yaml_double_quoted(sections["source_url_clean"]),
                    timestamp=_escape_yaml_double_quoted(ts),
                    concept_name=cname,
                    explanation=expl,
                    parent_filename=parent_filename,
                    moc_filename=moc_filename,
                    concepts_index_label=desc["concepts_index_label"],
                )
            written_atomic = _atomic_write_text(atomic_dest, _sanitise_markdown_output(atomic_body), output_dir)
            files_created.append(str(written_atomic))
            related.append(f"- [[{cfile}]]")

        related.insert(0, f"- [[{moc_filename}]] — {desc['concepts_index_label']}")
        related_links_md = "\n".join(related)

        parent_tpl = _load_template("parent")
        parent_body = parent_tpl.format(
            date=today,
            tags_yaml=tags_yaml,
            platform_tag=desc["platform_tag"],
            source_url=_escape_yaml_double_quoted(sections["source_url_clean"]),
            platform_label=_escape_yaml_double_quoted(desc["platform_label"]),
            creator=_escape_yaml_double_quoted(creator),
            title=_escape_yaml_double_quoted(title),
            flag_warning=flag_warning,
            overview=sections["overview"],
            key_concepts=sections["key_concepts"],
            detailed_summary=sections["detailed_summary"],
            code_snippets_section=sections["code_snippets_section"],
            takeaways=sections["takeaways"],
            timestamps=sections["timestamps"],
            year_part=sections["year_part"],
            source_ref=sections["source_ref"],
            related_links=related_links_md,
        )
        written_parent = _atomic_write_text(parent_dest, _sanitise_markdown_output(parent_body), output_dir)
        files_created.insert(0, str(written_parent))

        moc_tpl = _load_template("moc")
        moc_body = moc_tpl.format(
            date=today,
            tags_yaml=tags_yaml,
            platform_tag=desc["platform_tag"],
            title=title,
            platform_label=_escape_yaml_double_quoted(desc["platform_label"]),
            media_noun=desc["media_noun"],
            creator=creator,
            parent_filename=parent_filename,
            concept_list="\n".join(concept_list_lines) or "- (Summary note only)",
            source_markdown=sections["source_markdown"],
        )
        written_moc = _atomic_write_text(moc_dest, _sanitise_markdown_output(moc_body), output_dir)
        files_created.append(str(written_moc))
    else:
        # Default plain Markdown: 0 YAML frontmatter, 0 [[wikilinks]], 0 MOC file
        atomic_links: list[str] = []
        for kc, cname, cfile, atomic_dest in planned_atomics:
            ts = " ".join(kc["timestamp"].split())
            expl = _sanitise_markdown_output(kc["explanation"].strip())
            sub_parts: list[str] = []
            for sc in kc.get("sub_concepts", []):
                sc_name = _sanitise_markdown_output(" ".join(sc["concept"].split()))
                sc_ts = " ".join(sc["timestamp"].split())
                sc_expl = _sanitise_markdown_output(sc["explanation"].strip())
                sub_parts.append(f"## {sc_name}\n\n**Timestamp:** {sc_ts}\n\n{sc_expl}\n")
            plain_atomic = (
                f"# {cname}\n\n"
                f"**Timestamp:** {ts or 'N/A'}\n\n"
                f"{expl}\n\n"
                + ("\n".join(sub_parts) + "\n" if sub_parts else "")
                + f"## Parent Note\n\n- [{title}]({parent_filename}.md)\n"
            )
            written_atomic = _atomic_write_text(atomic_dest, _sanitise_markdown_output(plain_atomic), output_dir)
            files_created.append(str(written_atomic))
            atomic_links.append(f"- [{cname}]({cfile}.md)")

        concept_notes_block = (
            "\n## Concept Notes\n\n" + "\n".join(atomic_links) + "\n"
            if atomic_links
            else ""
        )
        plain_parent = (
            f"# {title}\n\n"
            f"{flag_warning}"
            f"## Overview\n\n{sections['overview']}\n\n"
            f"## Key Concepts\n\n{sections['key_concepts']}\n\n"
            f"## Detailed Summary\n\n{sections['detailed_summary']}\n\n"
            f"{sections['code_snippets_section']}"
            f"## Actionable Takeaways\n\n{sections['takeaways']}\n\n"
            f"## Timestamps Index\n\n{sections['timestamps']}\n\n"
            f"## References\n\n"
            f"| # | Source | Details (author, title, platform, year, URL) |\n"
            f"|---|--------|----------------------------------------------|\n"
            f"| 1 | {desc['platform_label']} | {creator}, \"{title}\", {desc['platform_label']}, "
            f"{sections['year_part']}{sections['source_ref']} |\n"
            f"{concept_notes_block}"
        )
        written_parent = _atomic_write_text(parent_dest, _sanitise_markdown_output(plain_parent), output_dir)
        files_created.insert(0, str(written_parent))

    try:
        history.record_processed(
            source_kind,
            item_id,
            mode,
            title,
            str(written_parent),
            hist_data,
            source_id=record["source_id"],
            history_file=settings.history_file,
        )
    except history.HistoryError as exc:
        raise OutputError(exc.code, exc.message) from exc

    queue_entry_id = record.get("queue_entry_id")
    if queue_entry_id and settings.state_file is not None:
        try:
            queue_state.update_entry_status(
                settings.state_file,
                str(queue_entry_id),
                "done",
                note_path=str(written_parent),
            )
        except OSError:
            pass

    return {
        "saved_path": str(written_parent),
        "files_created": files_created,
        "obsidian_mode": settings.obsidian,
        "with_atomics": bool(with_atomics),
        "flagged": bool(flags),
        "flags": flags,
        "published_year": meta.get("published_year"),
    }
