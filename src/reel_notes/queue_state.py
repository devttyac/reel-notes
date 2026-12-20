"""Optional cross-platform locked download queue state manager for Reel-Notes v2."""

from __future__ import annotations

from contextlib import contextmanager
import json
import logging
import os
from pathlib import Path
import sys
import tempfile
from typing import Any, Iterator

from reel_notes.sanitiser import _sanitise_metadata_field, sanitise_platform


logger = logging.getLogger(__name__)

_BATCH_CAP = 10
_ENTRY_REQUIRED_KEYS: frozenset[str] = frozenset(
    {
        "id",
        "original_url",
        "local_path",
        "title",
        "platform",
        "downloaded_at",
        "status",
    }
)
_ENTRY_ALLOWED_KEYS: frozenset[str] = _ENTRY_REQUIRED_KEYS | frozenset(
    {
        "error_reason",
        "note_path",
        "vault_note_path",
        "upload_date",
        "uploader",
        "duration",
    }
)


def _sanitise_queue_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """Allowlist queue entry keys and sanitise all string fields."""
    cleaned: dict[str, Any] = {}
    for key, val in entry.items():
        if key not in _ENTRY_ALLOWED_KEYS:
            continue
        if val is None:
            cleaned[key] = None
        elif key == "platform":
            cleaned[key] = sanitise_platform(val, default="media")
        elif isinstance(val, (int, float)) and not isinstance(val, bool):
            cleaned[key] = val
        else:
            cleaned[key] = _sanitise_metadata_field(val)
    return cleaned


def _reject_symlink(path: Path) -> None:
    if path.is_symlink():
        raise OSError(f"Refusing symlink queue file {path.name!r}.")
    for depth, _ in enumerate(path.parts[1:], start=1):
        sub = Path(*path.parts[: depth + 1])
        if depth == 1 and str(sub) in {"/tmp", "/var"}:
            continue
        if sub.is_symlink():
            raise OSError(f"Refusing symlink component {sub.name!r} for queue file.")


@contextmanager
def _state_lock(state_file_path: Path) -> Iterator[None]:
    """Acquire an exclusive advisory lock across POSIX (fcntl) and Windows (msvcrt)."""
    lock_path = Path(f"{state_file_path}.lock")
    _reject_symlink(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(lock_path), flags, 0o600)
    handle = os.fdopen(fd, "a+", encoding="utf-8")
    try:
        if sys.platform == "win32":  # pragma: no cover - Windows branch
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


def _atomic_write_json(path: Path, data: list[dict[str, Any]]) -> None:
    """Write queue JSON atomically with 0600 permissions via fsync + os.replace."""
    _reject_symlink(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
        os.chmod(path, 0o600)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _read_unlocked_json(path: Path) -> Any:
    _reject_symlink(path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags)
    with os.fdopen(fd, "r", encoding="utf-8") as f:
        raw = f.read().strip()
    if not raw:
        return []
    return json.loads(raw)


def state_file_status(state_file_path: Path | str | None) -> str:
    """Return queue state classification: unconfigured | absent | readable | invalid."""
    if state_file_path is None:
        return "unconfigured"
    path = Path(state_file_path)
    try:
        _reject_symlink(path)
    except OSError:
        return "invalid"
    if not path.exists():
        return "absent"
    if not path.is_file():
        return "invalid"
    try:
        data = _read_unlocked_json(path)
    except (OSError, json.JSONDecodeError):
        return "invalid"
    return "readable" if isinstance(data, list) else "invalid"


def read_pending_entries_with_counts(state_file_path: Path | str | None = None) -> dict[str, Any]:
    """Read queue state, reset interrupted 'processing' items under lock, or return unconfigured."""
    if state_file_path is None:
        return {"configured": False, "entries": [], "reset_count": 0, "skipped_malformed": 0}

    path = Path(state_file_path)
    try:
        _reject_symlink(path)
    except OSError as exc:
        logger.warning("Queue state file rejected (%s): %s", path.name, exc)
        return {"configured": True, "entries": [], "reset_count": 0, "skipped_malformed": 0}

    if not path.exists():
        return {"configured": True, "entries": [], "reset_count": 0, "skipped_malformed": 0}

    with _state_lock(path):
        try:
            entries = _read_unlocked_json(path)
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Queue state unreadable (%s): %s", path.name, type(exc).__name__)
            return {"configured": True, "entries": [], "reset_count": 0, "skipped_malformed": 0}

        if not isinstance(entries, list):
            return {"configured": True, "entries": [], "reset_count": 0, "skipped_malformed": 0}

        reset_count = 0
        for entry in entries:
            if isinstance(entry, dict) and entry.get("status") == "processing":
                entry["status"] = "pending"
                reset_count += 1
        if reset_count:
            _atomic_write_json(path, entries)

    pending: list[dict[str, Any]] = []
    skipped_malformed = 0
    for entry in entries:
        if not isinstance(entry, dict):
            skipped_malformed += 1
            continue
        if _ENTRY_REQUIRED_KEYS - entry.keys():
            skipped_malformed += 1
            continue
        if entry.get("status") == "pending":
            pending.append(_sanitise_queue_entry(entry))

    return {
        "configured": True,
        "entries": pending[:_BATCH_CAP],
        "reset_count": reset_count,
        "skipped_malformed": skipped_malformed,
    }


def read_pending_entries(state_file_path: Path | str | None = None) -> list[dict[str, Any]]:
    """Return up to 10 pending queue entries."""
    return read_pending_entries_with_counts(state_file_path)["entries"]


def get_entry_by_id(state_file_path: Path | str | None, entry_id: str) -> dict[str, Any] | None:
    """Return a single queue entry matching entry_id, or None."""
    if state_file_path is None:
        return None
    path = Path(state_file_path)
    try:
        _reject_symlink(path)
        if not path.exists():
            return None
        entries = _read_unlocked_json(path)
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(entries, list):
        return None
    for entry in entries:
        if isinstance(entry, dict) and entry.get("id") == entry_id:
            return entry
    return None


def update_entry_status(
    state_file_path: Path | str,
    entry_id: str,
    status: str,
    error_reason: str | None = None,
    note_path: str | None = None,
    vault_note_path: str | None = None,
) -> None:
    """Update a queue entry's status atomically under advisory lock."""
    path = Path(state_file_path)
    _reject_symlink(path)
    with _state_lock(path):
        entries = _read_unlocked_json(path)
        if not isinstance(entries, list):
            raise ValueError(f"Queue state file must contain a JSON array: {path.name}")
        target = next(
            (e for e in entries if isinstance(e, dict) and e.get("id") == entry_id),
            None,
        )
        if target is None:
            raise ValueError(f"Entry id {entry_id!r} not found in queue state file.")
        target["status"] = status
        if error_reason is not None:
            target["error_reason"] = error_reason
        saved_note = note_path or vault_note_path
        if saved_note is not None:
            target["note_path"] = saved_note
        _atomic_write_json(path, entries)
