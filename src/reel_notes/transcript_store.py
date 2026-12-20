"""Bounded atomic 0600 transcript cache with 4000-word/28k-char pagination."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import stat
import tempfile
from typing import Any

from reel_notes.config import Settings
from reel_notes.media_bin import (
    TRANSCRIPT_CACHE_MAX_AGE_SECONDS,
    TRANSCRIPT_CACHE_MAX_BYTES,
    TRANSCRIPT_CACHE_MAX_ENTRIES,
    sweep_directory,
)


WORDS_PER_PAGE = 4000
MAX_PAGE_CHARS = 28_000
MAX_CACHE_FILE_BYTES = 16 * 1024 * 1024
_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9._-]+")


class TranscriptStoreError(ValueError):
    """Structured store error mapped to REEL_NOTES_ERROR."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"REEL_NOTES_ERROR {code}: {message}")


def normalise_source_id(raw_id: str) -> str:
    cleaned = _SAFE_ID_RE.sub("_", raw_id).strip("._-")
    if not cleaned:
        raise TranscriptStoreError("INPUT_REJECTED", "source_id must not be empty.")
    return cleaned[:120]


def _transcripts_dir(settings: Settings) -> Path:
    d = settings.cache_dir / "transcripts"
    if d.is_symlink():
        raise TranscriptStoreError("SYMLINK", "Transcript cache directory cannot be a symlink.")
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(d, 0o700)
    return d


def record_path(source_id: str, settings: Settings) -> Path:
    safe_id = normalise_source_id(source_id)
    return _transcripts_dir(settings) / f"{safe_id}.json"


def paginate_transcript(text: str, words_per_page: int = WORDS_PER_PAGE, max_chars: int = MAX_PAGE_CHARS) -> list[str]:
    """Split sanitised transcript into pages capped at <= words_per_page words and <= max_chars chars."""
    if max_chars < 1:
        raise ValueError("max_chars must be >= 1")
    if words_per_page < 1:
        raise ValueError("words_per_page must be >= 1")
    if not text:
        return [""]
    words = text.split()
    if len(words) <= words_per_page and len(text) <= max_chars:
        return [text]

    pages: list[str] = []
    cur_lines: list[str] = []
    cur_words = 0
    cur_chars = 0

    def _flush_cur_lines() -> None:
        nonlocal cur_lines, cur_words, cur_chars
        if not cur_lines:
            return
        flushed = "".join(cur_lines).rstrip("\n")
        if flushed or not pages:
            pages.append(flushed)
        cur_lines = []
        cur_words = 0
        cur_chars = 0

    for line in text.splitlines(keepends=True):
        line_words = len(line.split())
        line_chars = len(line)
        if cur_lines and (cur_words + line_words > words_per_page or cur_chars + line_chars > max_chars):
            _flush_cur_lines()

        if line_chars > max_chars or line_words > words_per_page:
            # Split long single line cleanly by word boundary, hard-splitting tokens > max_chars
            has_nl = line.endswith("\n")
            body = line[:-1] if has_nl else line
            tokens = body.split(" ")
            if len(tokens) == 1 and len(body.split()) > words_per_page:
                tokens = body.split()

            chunk: list[str] = []
            chunk_chars = 0
            for tok in tokens:
                if len(tok) > max_chars:
                    if chunk:
                        pages.append(" ".join(chunk))
                        chunk = []
                        chunk_chars = 0
                    slices = [tok[i : i + max_chars] for i in range(0, len(tok), max_chars)]
                    pages.extend(slices[:-1])
                    chunk = [slices[-1]]
                    chunk_chars = len(slices[-1])
                    continue

                add_len = len(tok) + (1 if chunk else 0)
                if chunk and (len(chunk) + 1 > words_per_page or chunk_chars + add_len > max_chars):
                    pages.append(" ".join(chunk))
                    chunk = [tok]
                    chunk_chars = len(tok)
                else:
                    chunk.append(tok)
                    chunk_chars += add_len

            if chunk:
                chunk_str = " ".join(chunk)
                chunk_words = len(chunk_str.split())
                if has_nl and len(chunk_str) + 1 <= max_chars:
                    cur_lines.append(chunk_str + "\n")
                    cur_words += chunk_words
                    cur_chars += len(chunk_str) + 1
                elif has_nl:
                    pages.append(chunk_str)
                else:
                    cur_lines.append(chunk_str)
                    cur_words += chunk_words
                    cur_chars += len(chunk_str)
        else:
            cur_lines.append(line)
            cur_words += line_words
            cur_chars += line_chars

    _flush_cur_lines()
    return pages or [text[:max_chars]]


def save_record(source_id: str, payload: dict[str, Any], settings: Settings) -> Path:
    """Sweep TTL/entry/byte caps and write 0600 O_NOFOLLOW transcript record atomically."""
    tdir = _transcripts_dir(settings)
    sweep_directory(
        tdir,
        max_age_seconds=TRANSCRIPT_CACHE_MAX_AGE_SECONDS,
        max_entries=max(0, TRANSCRIPT_CACHE_MAX_ENTRIES - 1),
        max_bytes=TRANSCRIPT_CACHE_MAX_BYTES,
    )

    dest = record_path(source_id, settings)
    if dest.is_symlink():
        raise TranscriptStoreError("SYMLINK", "Transcript record path cannot be a symlink.")

    to_write = dict(payload)
    to_write.setdefault("source_id", normalise_source_id(source_id))
    to_write["cached_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    fd, tmp_name = tempfile.mkstemp(dir=str(tdir), prefix=f".{dest.stem}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(to_write, handle, indent=2, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dest)
        os.chmod(dest, 0o600)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    # Enforce byte budget after write too so total cache stays <= TRANSCRIPT_CACHE_MAX_BYTES
    sweep_directory(
        tdir,
        max_age_seconds=TRANSCRIPT_CACHE_MAX_AGE_SECONDS,
        max_entries=TRANSCRIPT_CACHE_MAX_ENTRIES,
        max_bytes=TRANSCRIPT_CACHE_MAX_BYTES,
    )
    return dest


def load_record(source_id: str, settings: Settings) -> dict[str, Any]:
    """Load cached transcript record via O_NOFOLLOW or raise CACHE_MISS / SYMLINK."""
    dest = record_path(source_id, settings)
    if dest.is_symlink():
        raise TranscriptStoreError("SYMLINK", "Transcript record path cannot be a symlink.")
    if not dest.exists():
        raise TranscriptStoreError(
            "CACHE_MISS",
            f"No cached transcript for {source_id!r}. Call get_transcript first.",
        )

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(dest), flags)
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            st = os.fstat(handle.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_CACHE_FILE_BYTES:
                raise TranscriptStoreError("CACHE_MISS", "Cached transcript record is invalid or oversize.")
            data = json.load(handle)
    except TranscriptStoreError:
        raise
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise TranscriptStoreError("CACHE_MISS", f"Failed to read cached transcript: {type(exc).__name__}") from exc

    if not isinstance(data, dict) or "transcript" not in data:
        raise TranscriptStoreError("CACHE_MISS", "Cached transcript record is malformed.")
    return data


def record_exists(source_id: str, settings: Settings) -> bool:
    try:
        dest = record_path(source_id, settings)
        return not dest.is_symlink() and dest.is_file()
    except TranscriptStoreError:
        return False


def format_page_response(record: dict[str, Any], *, page: int = 1, mode: str = "full") -> dict[str, Any]:
    """Return bounded get_transcript page payload with merged flags and compact word hint."""
    pages = paginate_transcript(str(record.get("transcript") or ""))
    total_pages = len(pages)
    if isinstance(page, bool) or not isinstance(page, int) or page < 1 or page > total_pages:
        raise TranscriptStoreError(
            "INPUT_REJECTED",
            f"Requested page {page!r} is out of range 1..{total_pages}.",
        )
    text = pages[page - 1]
    word_count = len(str(record.get("transcript") or "").split())
    return {
        "source_id": record["source_id"],
        "mode": mode,
        "page": page,
        "total_pages": total_pages,
        "estimated_total_pages": max(1, math.ceil(word_count / WORDS_PER_PAGE)),
        "word_count": word_count,
        "transcript": text,
        "metadata": record.get("metadata") or {},
        "flags": list(record.get("flags") or []),
        "backend": record.get("backend"),
        "language": record.get("language"),
        "is_video": record.get("is_video"),
        "next_step": "Call get_summary_instructions(source_id) (or fetch remaining pages first).",
    }
