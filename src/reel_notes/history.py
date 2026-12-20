"""Atomic 0600 O_NOFOLLOW processing history store with duplicate detection."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from typing import Any


_YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_MAX_HISTORY_BYTES = 16 * 1024 * 1024


class HistoryError(ValueError):
    """Fail-closed history storage error."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"REEL_NOTES_ERROR {code}: {message}")


def _reject_symlinks(path: Path) -> None:
    if path.is_symlink():
        raise HistoryError("SYMLINK", f"History path cannot be a symlink ({path.name!r}).")
    for depth, _ in enumerate(path.parts[1:], start=1):
        sub = Path(*path.parts[: depth + 1])
        if depth == 1 and str(sub) in {"/tmp", "/var"}:
            continue
        if sub.is_symlink():
            raise HistoryError("SYMLINK", f"History path has symlinked ancestor ({sub.name!r}).")


def make_key(source_kind: str, item_id: str, mode: str) -> str:
    """Return canonical history key '{source_kind}:{item_id}:{mode}'."""
    return f"{source_kind}:{item_id}:{mode}"


def normalize_legacy_key(raw_key: str) -> str:
    parts = raw_key.split(":")
    if len(parts) == 3 and parts[0] in ("youtube", "file", "queue"):
        return raw_key
    if len(parts) == 2:
        item_id, mode = parts
        kind = "youtube" if _YOUTUBE_ID_RE.fullmatch(item_id) else "file"
        return f"{kind}:{item_id}:{mode}"
    return raw_key


def load_history(history_file: Path) -> dict[str, Any]:
    """Load history JSON via O_NOFOLLOW; return {} if absent."""
    path = Path(history_file)
    _reject_symlinks(path)
    if not path.exists():
        return {}
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags)
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            st = os.fstat(handle.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_HISTORY_BYTES:
                raise HistoryError("INTERNAL", "History file is invalid or exceeds size cap.")
            raw = handle.read().strip()
            if not raw:
                return {}
            data = json.loads(raw)
    except HistoryError:
        raise
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise HistoryError("INTERNAL", f"Failed to read history file: {type(exc).__name__}") from exc

    if not isinstance(data, dict):
        raise HistoryError("INTERNAL", "History JSON root must be an object.")
    return data


def save_history(history_data: dict[str, Any], history_file: Path) -> None:
    """Write history JSON atomically with 0600 permissions via O_NOFOLLOW + os.replace."""
    path = Path(history_file)
    _reject_symlinks(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)

    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(history_data, handle, indent=2, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        os.chmod(path, 0o600)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def find_duplicate(
    source_kind: str,
    item_id: str,
    mode: str,
    history_data: dict[str, Any],
) -> dict[str, Any] | None:
    target = make_key(source_kind, item_id, mode)
    if target in history_data and isinstance(history_data[target], dict):
        return history_data[target]
    for raw_key, record in history_data.items():
        if normalize_legacy_key(raw_key) == target and isinstance(record, dict):
            return record
    return None


def record_processed(
    source_kind: str,
    item_id: str,
    mode: str,
    title: str,
    output_path: str,
    history_data: dict[str, Any],
    *,
    source_id: str | None = None,
    history_file: Path | None = None,
) -> str:
    key = make_key(source_kind, item_id, mode)
    history_data[key] = {
        "source_id": source_id or item_id,
        "title": title,
        "output_path": output_path,
        "processed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if history_file is not None:
        save_history(history_data, history_file)
    return key
