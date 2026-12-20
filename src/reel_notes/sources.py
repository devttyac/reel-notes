"""Source classification, OQ-8=A1 containment, magic-byte validation, and sidecar reader."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import urllib.parse

from reel_notes.config import Settings
from reel_notes.sanitiser import _FLAG_SINK, _sanitise_metadata_field


VIDEO_EXTENSIONS: frozenset[str] = frozenset({".mp4", ".mov", ".mkv", ".webm"})
AUDIO_EXTENSIONS: frozenset[str] = frozenset(
    {".mp3", ".m4a", ".wav", ".flac", ".ogg", ".aac", ".opus"}
)
SUPPORTED_MEDIA_EXTENSIONS: frozenset[str] = VIDEO_EXTENSIONS | AUDIO_EXTENSIONS

_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_UPLOAD_DATE_RE = re.compile(r"^\d{8}$")
_MAX_SIDECAR_BYTES = 65_536


class SourceError(ValueError):
    """Structured source-classification error with REEL_NOTES_ERROR code."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"REEL_NOTES_ERROR {code}: {message}")


@dataclass(frozen=True, slots=True)
class Source:
    """Validated input source ready for transcript or frame processing."""

    kind: str  # "youtube" | "file" | "queue"
    value: str
    video_id: str | None = None
    entry_id: str | None = None
    local_path: str | None = None
    is_video: bool | None = None
    external_media: bool = False


def parse_valid_upload_date(raw: object) -> str | None:
    """Validate YYYYMMDD date string strictly within [1990, current_year] (R13)."""
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not _UPLOAD_DATE_RE.fullmatch(cleaned):
        return None
    year = int(cleaned[:4])
    month = int(cleaned[4:6])
    day = int(cleaned[6:8])
    if year < 1990 or year > date.today().year:
        return None
    try:
        date(year, month, day)
    except ValueError:
        return None
    return cleaned


def year_from_upload_date(raw: object) -> int | None:
    """Extract integer year only from verified upload_date (never date.today())."""
    valid = parse_valid_upload_date(raw)
    return int(valid[:4]) if valid is not None else None


def extract_youtube_video_id(url: str) -> str:
    """Extract canonical 11-char YouTube video ID from standard YouTube/youtu.be URLs."""
    parsed = urllib.parse.urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    path_parts = [part for part in parsed.path.split("/") if part]

    candidate: str | None = None
    if host == "youtu.be" or host.endswith(".youtu.be"):
        candidate = path_parts[0] if path_parts else None
    elif host == "youtube.com" or host.endswith(".youtube.com"):
        qs = urllib.parse.parse_qs(parsed.query)
        if qs.get("v"):
            candidate = qs["v"][0]
        elif len(path_parts) >= 2 and path_parts[0] in {"shorts", "live", "embed", "v"}:
            candidate = path_parts[1]

    if not candidate or not _VIDEO_ID_RE.fullmatch(candidate):
        raise ValueError(f"Invalid YouTube URL or video ID: {parsed.netloc}")
    return candidate


def _matches_container_magic(ext: str, header: bytes) -> bool:
    """Verify binary container signature matching media extension to block spoofed text files."""
    if len(header) < 4:
        return False
    if ext in {".mp4", ".m4a", ".mov"}:
        # ISO BMFF 'ftyp' at offset 4 or QuickTime atom ('moov'/'mdat'/'wide'/'free') at offset 4
        return len(header) >= 8 and header[4:8] in {b"ftyp", b"moov", b"mdat", b"wide", b"free"}
    if ext in {".mkv", ".webm"}:
        return header.startswith(b"\x1a\x45\xdf\xa3")  # EBML header
    if ext == ".wav":
        return len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WAVE"
    if ext == ".flac":
        return header.startswith(b"fLaC")
    if ext in {".ogg", ".opus"}:
        return header.startswith(b"OggS")
    if ext == ".mp3":
        # ID3 tag or MPEG audio frame sync (0xFFE0 mask)
        return header.startswith(b"ID3") or (header[0] == 0xFF and (header[1] & 0xE0) == 0xE0)
    if ext == ".aac":
        # ADTS sync (0xFFF0 mask) or ADIF or MP4 container
        return (
            (header[0] == 0xFF and (header[1] & 0xF0) == 0xF0)
            or header.startswith(b"ADIF")
            or (len(header) >= 8 and header[4:8] == b"ftyp")
        )
    return False


def _walk_components_no_symlink(
    candidate: Path,
    *,
    root_anchor: Path | None,
    basename_label: str,
) -> None:
    """Check existing components via os.lstat; never follow symlinks below root_anchor.

    When root_anchor is None (--allow-external-media), EVERY segment from '/' is checked,
    so literal '/tmp/...' fails closed as SYMLINK on macOS while canonical '/private/tmp/...' passes
    (G3-D3-I-1). When root_anchor is provided (e.g. canonicalised clips_dir for G2-D3-L-1), only
    the user-supplied components under root_anchor are walked.
    """
    if ".." in candidate.parts:
        raise SourceError("INPUT_REJECTED", f"Path traversal ('..') is not allowed: {basename_label!r}")

    if root_anchor is not None:
        rel_parts = candidate.relative_to(root_anchor).parts
        current = root_anchor
        for part in rel_parts:
            current = current / part
            try:
                st = os.lstat(current)
            except FileNotFoundError:
                break
            if stat.S_ISLNK(st.st_mode):
                raise SourceError("SYMLINK", f"Symlinks are not permitted as local media sources: {basename_label!r}")
        return

    parts = candidate.parts
    if not parts:
        raise SourceError("INPUT_REJECTED", "Local media path cannot be empty.")
    current = Path(parts[0])
    for part in parts[1:]:
        current = current / part
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            break
        if stat.S_ISLNK(st.st_mode):
            raise SourceError("SYMLINK", f"Symlinks are not permitted as local media sources: {basename_label!r}")


def _is_under_root(candidate: Path, root: Path) -> bool:
    try:
        return os.path.commonpath([str(root), str(candidate)]) == str(root) and str(candidate) != str(root)
    except ValueError:
        return False


def classify(source: str, settings: Settings) -> Source:
    """Classify and validate a YouTube URL, local media file (OQ-8=A1), or queue:<id>."""
    if not isinstance(source, str) or not source.strip():
        raise SourceError("INPUT_REJECTED", "Source must be a non-empty string.")
    raw = source.strip()
    if "\x00" in raw:
        raise SourceError("INPUT_REJECTED", "Source contains forbidden NUL byte.")

    # Queue entry
    if raw.startswith("queue:"):
        entry_id = raw[len("queue:") :].strip()
        if not entry_id:
            raise SourceError("INPUT_REJECTED", "Queue source must include an entry id after 'queue:'.")
        return Source(kind="queue", value=raw, entry_id=entry_id, is_video=None)

    # HTTP(S) URL
    if raw.startswith(("http://", "https://")):
        parsed = urllib.parse.urlparse(raw)
        host = (parsed.hostname or "").lower()
        if host in {"youtube.com", "youtu.be"} or host.endswith(".youtube.com") or host.endswith(".youtu.be"):
            try:
                video_id = extract_youtube_video_id(raw)
            except ValueError as exc:
                raise SourceError("INPUT_REJECTED", str(exc)) from exc
            canonical_url = f"https://www.youtube.com/watch?v={video_id}"
            return Source(kind="youtube", value=canonical_url, video_id=video_id, is_video=True)
        raise SourceError(
            "INPUT_REJECTED",
            "Non-YouTube URLs are not fetched directly by get_transcript/get_frames. "
            "Call download_media(url) first, then pass the returned file_path or queue entry.",
        )

    # Reject non-http URI schemes (file://, ftp://, etc.)
    if "://" in raw:
        raise SourceError("INPUT_REJECTED", "Unsupported URI scheme; supply an HTTPS URL or local file path.")

    # Local media file (OQ-8 = A1)
    if not os.path.isabs(raw):
        raise SourceError("INPUT_REJECTED", "Local media path must be an absolute path.")

    candidate = Path(raw)
    basename = candidate.name or "<file>"
    real_clips = Path(os.path.realpath(str(settings.clips_dir)))
    lexical_clips = settings.clips_dir

    in_lexical_clips = _is_under_root(candidate, lexical_clips)
    in_real_clips = _is_under_root(candidate, real_clips)
    external_media = False

    if in_lexical_clips:
        _walk_components_no_symlink(candidate, root_anchor=lexical_clips, basename_label=basename)
    elif in_real_clips:
        _walk_components_no_symlink(candidate, root_anchor=real_clips, basename_label=basename)
    else:
        # Outside clips_dir: OQ-8=A1 default denies unless --allow-external-media
        if not settings.allow_external_media:
            raise SourceError(
                "OUTSIDE_CLIPS",
                f"Local media {basename!r} is outside clips_dir (enable --allow-external-media to opt in).",
            )
        _walk_components_no_symlink(candidate, root_anchor=None, basename_label=basename)
        external_media = True

    real_path = Path(os.path.realpath(raw))
    if not external_media and not _is_under_root(real_path, real_clips):
        if not settings.allow_external_media:
            raise SourceError(
                "OUTSIDE_CLIPS",
                f"Local media {basename!r} resolves outside clips_dir (enable --allow-external-media to opt in).",
            )
        external_media = True

    ext = real_path.suffix.lower()
    if ext not in SUPPORTED_MEDIA_EXTENSIONS:
        raise SourceError("UNSUPPORTED_TYPE", f"Unsupported local media extension for {basename!r}.")

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(real_path), flags)
    except FileNotFoundError as exc:
        raise SourceError("INPUT_REJECTED", f"Local media file not found: {basename!r}") from exc
    except OSError as exc:
        raise SourceError("SYMLINK" if candidate.is_symlink() or real_path.is_symlink() else "INPUT_REJECTED", f"Cannot open local media {basename!r}.") from exc

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise SourceError("INPUT_REJECTED", f"Local media must be a regular file: {basename!r}")
        header = os.read(fd, 64)
    finally:
        os.close(fd)

    if not _matches_container_magic(ext, header):
        raise SourceError("UNSUPPORTED_TYPE", f"File content for {basename!r} does not match expected {ext} media header.")

    return Source(
        kind="file",
        value=str(real_path),
        local_path=str(real_path),
        is_video=ext in VIDEO_EXTENSIONS,
        external_media=external_media,
    )


def media_meta_sidecar_path(media_path: str | Path, settings: Settings) -> Path:
    """Return deterministic cache_dir/media-meta/<sha256(realpath)>.json path."""
    real = os.path.realpath(str(media_path))
    digest = hashlib.sha256(real.encode("utf-8")).hexdigest()
    return settings.media_meta_dir / f"{digest}.json"


def read_verified_sidecar(media_path: str | Path, settings: Settings) -> dict | None:
    """Read server-owned 0600 sidecar iff O_NOFOLLOW + (realpath, size_bytes, mtime_ns) match."""
    real_media = os.path.realpath(str(media_path))
    try:
        media_stat = os.lstat(real_media)
    except OSError:
        return None
    if stat.S_ISLNK(media_stat.st_mode) or not stat.S_ISREG(media_stat.st_mode):
        return None

    meta_dir = settings.media_meta_dir
    if meta_dir.is_symlink() or not meta_dir.is_dir():
        return None

    sidecar_path = media_meta_sidecar_path(real_media, settings)
    if sidecar_path.is_symlink() or not sidecar_path.is_file():
        return None

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(sidecar_path), flags)
        with os.fdopen(fd, "r", encoding="utf-8") as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_SIDECAR_BYTES:
                return None
            data = json.load(f)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None

    if not isinstance(data, dict):
        return None
    if data.get("realpath") != real_media:
        return None
    if data.get("size_bytes") != media_stat.st_size:
        return None
    if data.get("mtime_ns") != media_stat.st_mtime_ns:
        return None

    upload_date = parse_valid_upload_date(data.get("upload_date"))
    published_year = int(upload_date[:4]) if upload_date is not None else None

    flags_sink: list[bool] = []
    token = _FLAG_SINK.set(flags_sink)
    try:
        clean_title = _sanitise_metadata_field(data.get("title") or Path(real_media).stem)
        clean_uploader = _sanitise_metadata_field(data.get("uploader") or "Unknown")
        clean_url = _sanitise_metadata_field(data.get("source_url") or "")
    finally:
        _FLAG_SINK.reset(token)

    persisted_flags = [str(item) for item in data.get("metadata_flags", []) if isinstance(item, str)]
    if flags_sink and "metadata_injection_recheck" not in persisted_flags:
        persisted_flags.append("metadata_injection_recheck")

    return {
        "realpath": real_media,
        "upload_date": upload_date,
        "published_year": published_year,
        "title": clean_title,
        "uploader": clean_uploader,
        "duration": data.get("duration"),
        "source_url": clean_url,
        "platform": str(data.get("platform") or "media"),
        "metadata_flags": persisted_flags,
    }
