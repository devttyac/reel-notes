"""Portable media binary discovery and hardened subprocess execution for Reel-Notes v2."""

from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import time
from typing import Sequence
from urllib.parse import urlsplit, urlunsplit


ALLOWED_MEDIA_BINARIES: frozenset[str] = frozenset({"yt-dlp", "ffmpeg", "ffprobe"})
DEFAULT_FFMPEG_TIMEOUT = 120
DEFAULT_FFPROBE_TIMEOUT = 30
MAX_STDERR_CHARS = 300

_FFMPEG_WHITELIST_PREFIX: tuple[str, ...] = ("-nostdin", "-protocol_whitelist", "file,pipe")
_FFPROBE_WHITELIST_PREFIX: tuple[str, ...] = ("-protocol_whitelist", "file,pipe")

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bgsk_[A-Za-z0-9_-]{8,}\b"), "[REDACTED_GROQ_KEY]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b"), "[REDACTED_KEY]"),
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 [REDACTED]"),
    (re.compile(r"(?i)\b(cookie\s*:)\s*[^\r\n]+"), r"\1 [REDACTED]"),
    (re.compile(r"(?i)\b(set-cookie\s*:)\s*[^\r\n]+"), r"\1 [REDACTED]"),
)
_URL_RE = re.compile(r"https?://[^\s<>\"']+")
_TRAILING_URL_PUNCT = ".,;:)!?'\"]"


def _redact_url_query(match: re.Match[str]) -> str:
    raw = match.group(0)
    suffix = ""
    while raw and raw[-1] in _TRAILING_URL_PUNCT:
        if raw[-1] == ")" and raw.count("(") >= raw.count(")"):
            break
        suffix = raw[-1] + suffix
        raw = raw[:-1]

    try:
        parts = urlsplit(raw)
    except ValueError:
        base = raw.split("?", 1)[0]
        return (base + "?[REDACTED]" + suffix) if "?" in raw else (raw + suffix)

    if not parts.query:
        return raw + suffix

    redacted_pairs: list[str] = []
    for segment in parts.query.split("&"):
        if "=" in segment:
            key, _ = segment.split("=", 1)
            redacted_pairs.append(f"{key}=[REDACTED]")
        elif segment:
            redacted_pairs.append("[REDACTED]")
    redacted_query = "&".join(redacted_pairs)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, redacted_query, parts.fragment)) + suffix


def redact_secrets_and_urls(raw: str | bytes | None) -> str:
    """Scrub secret tokens and all HTTP(S) URL query values without collapsing whitespace."""
    if raw is None:
        return ""
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
    for pattern, repl in _SECRET_PATTERNS:
        text = pattern.sub(repl, text)
    return _URL_RE.sub(_redact_url_query, text)


class BinaryMissingError(FileNotFoundError):
    """Raised when a required media CLI binary cannot be resolved on PATH or override."""

    code: str = "DEPENDENCY_MISSING"

    def __init__(self, binary_name: str, override_path: str | None = None) -> None:
        detail = (
            f"configured override {Path(override_path).name!r} is not an executable file"
            if override_path
            else f"{binary_name} not found on PATH"
        )
        super().__init__(
            f"REEL_NOTES_ERROR DEPENDENCY_MISSING: {detail}. "
            "Install on macOS: 'brew install yt-dlp ffmpeg' or Linux: 'apt install yt-dlp ffmpeg'."
        )


class MediaToolError(RuntimeError):
    """Raised when yt-dlp, ffmpeg, or ffprobe fails or times out."""

    def __init__(self, code: str, message: str, returncode: int | None = None) -> None:
        self.code = code
        self.returncode = returncode
        super().__init__(f"REEL_NOTES_ERROR {code}: {message}")


def scrub_stderr(raw: str | bytes | None, max_chars: int = MAX_STDERR_CHARS) -> str:
    """Redact credentials and signed URL tokens from tool stderr and bound output length."""
    if raw is None:
        return ""
    scrubbed = redact_secrets_and_urls(raw).strip()
    cleaned = " ".join(scrubbed.split())
    if len(cleaned) > max_chars:
        return cleaned[: max_chars - 3] + "..."
    return cleaned


def find_binary(
    name: str,
    override: str | Path | None = None,
    *,
    path_env: str | None = None,
) -> str:
    """Resolve an allowlisted media CLI binary via explicit override or shutil.which.

    Never falls back to hardcoded OS package directories such as /opt/homebrew/bin.
    """
    if name not in ALLOWED_MEDIA_BINARIES:
        raise ValueError(f"Unsupported media binary {name!r}.")

    if override is not None:
        override_str = str(override).strip()
        if "\x00" in override_str or not override_str:
            raise BinaryMissingError(name, override_str)
        candidate = Path(override_str).expanduser()
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
        raise BinaryMissingError(name, override_str)

    resolved = shutil.which(name, path=path_env)
    if not resolved:
        raise BinaryMissingError(name)
    return resolved


def run_media_tool(
    binary: str,
    args: Sequence[str],
    timeout: int = DEFAULT_FFMPEG_TIMEOUT,
    *,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Execute a resolved media binary with shell=False, stdin=DEVNULL, and bounded timeout."""
    if "\x00" in binary:
        raise MediaToolError("INPUT_REJECTED", "Binary path contains NUL byte.")
    arg_list: list[str] = []
    for arg in args:
        arg_str = str(arg)
        if "\x00" in arg_str:
            raise MediaToolError("INPUT_REJECTED", "Command argument contains NUL byte.")
        arg_list.append(arg_str)

    try:
        proc = subprocess.run(
            [binary, *arg_list],
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        snippet = scrub_stderr(exc.stderr)
        raise MediaToolError(
            "TIMEOUT",
            f"{Path(binary).name} timed out after {timeout}s"
            + (f" ({snippet})" if snippet else "."),
        ) from exc
    except OSError as exc:
        detail = scrub_stderr(exc.strerror or str(exc))
        raise MediaToolError(
            "SUBPROCESS_FAILED",
            f"Failed to execute {Path(binary).name}: {detail}",
        ) from exc

    if check and proc.returncode != 0:
        snippet = scrub_stderr(proc.stderr)
        raise MediaToolError(
            "SUBPROCESS_FAILED",
            f"{Path(binary).name} exited {proc.returncode}"
            + (f": {snippet}" if snippet else "."),
            returncode=proc.returncode,
        )
    return proc


def _prepend_whitelist(
    args: Sequence[str],
    *,
    prefix: tuple[str, ...] = _FFMPEG_WHITELIST_PREFIX,
) -> list[str]:
    """Strip conflicting caller stdin/protocol flags and prepend the binary's whitelist prefix."""
    cleaned: list[str] = []
    skip_next = False
    for item in args:
        s = str(item)
        if skip_next:
            skip_next = False
            continue
        if s == "-nostdin":
            continue
        if s == "-protocol_whitelist":
            skip_next = True
            continue
        cleaned.append(s)
    return [*prefix, *cleaned]


def run_ffmpeg(
    args: Sequence[str],
    timeout: int = DEFAULT_FFMPEG_TIMEOUT,
    override: str | Path | None = None,
    *,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Invoke ffmpeg with local-only file,pipe protocol whitelist and 120s default timeout."""
    binary = find_binary("ffmpeg", override=override)
    return run_media_tool(binary, _prepend_whitelist(args, prefix=_FFMPEG_WHITELIST_PREFIX), timeout=timeout, check=check)


def run_ffprobe(
    args: Sequence[str],
    timeout: int = DEFAULT_FFPROBE_TIMEOUT,
    override: str | Path | None = None,
    *,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Invoke ffprobe with local-only file,pipe protocol whitelist and 30s default timeout."""
    binary = find_binary("ffprobe", override=override)
    return run_media_tool(binary, _prepend_whitelist(args, prefix=_FFPROBE_WHITELIST_PREFIX), timeout=timeout, check=check)


MEDIA_META_MAX_AGE_SECONDS = 7 * 24 * 3600
MEDIA_META_MAX_ENTRIES = 200
TRANSCRIPT_CACHE_MAX_AGE_SECONDS = 24 * 3600
TRANSCRIPT_CACHE_MAX_ENTRIES = 200
TRANSCRIPT_CACHE_MAX_BYTES = 100 * 1024 * 1024
FRAMES_CACHE_MAX_AGE_SECONDS = 2 * 3600
FRAMES_CACHE_MAX_DIRS = 8


def _dir_size_bytes(path: Path) -> int:
    total = 0
    for entry in path.rglob("*"):
        try:
            if not entry.is_symlink() and entry.is_file():
                total += entry.lstat().st_size
        except OSError:
            continue
    return total


def _remove_entry(path: Path, *, is_dir: bool) -> None:
    try:
        if is_dir and not path.is_symlink():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)
    except OSError:
        pass


def sweep_directory(
    directory: Path,
    *,
    max_age_seconds: int,
    max_entries: int,
    max_bytes: int | None = None,
    dirs_only: bool = False,
) -> int:
    """Prune expired, excess, or over-byte-cap cache entries safely without following symlinks."""
    if directory.is_symlink() or not directory.is_dir():
        return 0

    now = time.time()
    removed = 0
    survivors: list[tuple[float, int, Path, bool]] = []

    try:
        entries = list(os.scandir(directory))
    except OSError:
        return 0

    for entry in entries:
        entry_path = Path(entry.path)
        try:
            if entry.is_symlink():
                _remove_entry(entry_path, is_dir=False)
                removed += 1
                continue
            st = os.lstat(entry_path)
            is_dir = stat.S_ISDIR(st.st_mode)
            if dirs_only and not is_dir:
                continue
            if not dirs_only and is_dir:
                continue
            if now - st.st_mtime > max_age_seconds:
                _remove_entry(entry_path, is_dir=is_dir)
                removed += 1
                continue
            size = _dir_size_bytes(entry_path) if is_dir else st.st_size
            survivors.append((st.st_mtime, size, entry_path, is_dir))
        except OSError:
            continue

    survivors.sort(key=lambda item: item[0])  # oldest first
    total_bytes = sum(item[1] for item in survivors)

    while len(survivors) > max_entries or (max_bytes is not None and total_bytes > max_bytes and survivors):
        _, size, entry_path, is_dir = survivors.pop(0)
        _remove_entry(entry_path, is_dir=is_dir)
        total_bytes -= size
        removed += 1

    return removed
