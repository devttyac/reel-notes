"""Vault-decoupled runtime configuration loader for Reel-Notes v2.

Resolution priority for every setting:
1. Explicit CLI flags (--output-dir, --clips-dir, ...)
2. Primary REEL_NOTES_* environment variables
3. Compatibility SUMTUBE_* / YTDLP_* aliases (emits deprecation notice to stderr)
4. Portable XDG user directory defaults (zero .obsidian/ or VAULT_ROOT assumptions)
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import os
from pathlib import Path
import stat
import sys
from typing import Mapping, Sequence


VALID_WHISPER_BACKENDS: frozenset[str] = frozenset(
    {"auto", "captions-only", "llm-keygate", "groq", "local-whisper"}
)

DEFAULT_KEYGATE_URL = "http://127.0.0.1:4195"
DEFAULT_WHISPER_MODEL = "whisper-large-v3-turbo"

MAX_FILESIZE_MB_BOUNDS: tuple[int, int] = (1, 2048)
DOWNLOAD_TIMEOUT_BOUNDS: tuple[int, int] = (10, 1800)
RSS_MAX_BYTES_BOUNDS: tuple[int, int] = (65_536, 20_971_520)
MIN_FREE_DISK_MB_BOUNDS: tuple[int, int] = (100, 10_240)

_TRUTHY: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_FALSY: frozenset[str] = frozenset({"0", "false", "no", "off"})


class ConfigError(ValueError):
    """Raised when configuration values, bounds, or directory permissions fail closed."""

    code: str = "CONFIG"

    def __init__(self, message: str) -> None:
        super().__init__(f"REEL_NOTES_ERROR CONFIG: {message}")


@dataclass(frozen=True, slots=True)
class Settings:
    """Immutable validated runtime configuration for Reel-Notes v2."""

    output_dir: Path
    clips_dir: Path
    cache_dir: Path
    config_dir: Path
    history_file: Path
    log_file: Path
    state_file: Path | None
    cookies_file: Path | None
    obsidian: bool
    allow_external_media: bool
    allow_browser_cookies: bool
    whisper_backend: str
    whisper_model: str
    whisper_local_only: bool
    keygate_url: str
    max_filesize_mb: int
    download_timeout: int
    rss_max_bytes: int
    min_free_disk_mb: int
    ytdlp_path: str | None
    ffmpeg_path: str | None
    ffprobe_path: str | None
    sumtube_aliases_used: tuple[str, ...] = ()

    @property
    def media_meta_dir(self) -> Path:
        """Return server-owned sidecar metadata directory under cache_dir."""
        return self.cache_dir / "media-meta"


def _xdg_dir(env: Mapping[str, str], env_name: str, fallback: Path) -> Path:
    raw = env.get(env_name, "").strip()
    if raw:
        _reject_nul(raw, env_name)
        return Path(raw).expanduser()
    return fallback


def _reject_nul(raw: str, label: str) -> None:
    if "\x00" in raw:
        raise ConfigError(f"{label} contains forbidden NUL byte.")


def _resolve_raw(
    cli_value: str | bool | int | None,
    primary_env: str,
    alias_envs: Sequence[str],
    default: str | bool | int | None,
    env: Mapping[str, str],
    aliases_used: list[str],
) -> tuple[str | bool | int | None, str]:
    """Resolve one setting in strict CLI > REEL_NOTES_* > alias > default order."""
    if cli_value is not None:
        if isinstance(cli_value, str):
            _reject_nul(cli_value, f"CLI flag for {primary_env}")
            stripped = cli_value.strip()
            if not stripped:
                raise ConfigError(f"CLI flag for {primary_env} cannot be empty or whitespace.")
            return stripped, f"cli:{primary_env}"
        return cli_value, f"cli:{primary_env}"

    primary_raw = env.get(primary_env, "").strip()
    if primary_raw:
        _reject_nul(primary_raw, primary_env)
        return primary_raw, primary_env

    for alias in alias_envs:
        alias_raw = env.get(alias, "").strip()
        if alias_raw:
            _reject_nul(alias_raw, alias)
            aliases_used.append(f"{alias} -> {primary_env}")
            return alias_raw, alias

    return default, "default"


def _parse_bool(raw: str | bool, source_name: str) -> bool:
    if isinstance(raw, bool):
        return raw
    lowered = raw.strip().lower()
    if lowered in _TRUTHY:
        return True
    if lowered in _FALSY:
        return False
    raise ConfigError(f"{source_name} has invalid boolean value {raw!r}.")


def _parse_bounded_int(
    raw: str | int,
    bounds: tuple[int, int],
    field_name: str,
    source_name: str,
) -> int:
    if isinstance(raw, bool):
        raise ConfigError(f"{field_name} ({source_name}) must be an integer, not bool.")
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{field_name} ({source_name}) must be an integer.") from exc

    low, high = bounds
    if value < low or value > high:
        raise ConfigError(
            f"{field_name}={value} from {source_name} is outside allowed range [{low}..{high}]."
        )
    return value


def _check_no_symlink_components(path: Path, field_name: str) -> None:
    """Reject symlinks on any existing ancestor or leaf segment (except macOS /tmp and /var)."""
    expanded = path.expanduser()
    abs_path = expanded if expanded.is_absolute() else Path.cwd() / expanded
    # Normalize '..' lexically? Reject '..' outright or normalize via os.path.normpath?
    # Walk normalized components only when no '..' bypasses a symlink: walk raw parts first.
    parts = abs_path.parts
    if parts:
        current = Path(parts[0])
        for depth, part in enumerate(parts[1:], start=1):
            current = current / part
            # macOS root system symlinks /tmp -> private/tmp and /var -> private/var at depth 1
            if depth == 1 and str(current) in {"/tmp", "/var"}:
                continue
            try:
                is_link = current.is_symlink()
            except OSError:
                continue
            if is_link:
                raise ConfigError(f"{field_name} cannot traverse or target a symlink ({current.name}).")


def _ensure_dir_0700(raw_path: str | Path, field_name: str) -> Path:
    """Create a directory with 0700 permissions and fail closed on symlinks or unwritable dirs."""
    path = Path(raw_path).expanduser()
    _check_no_symlink_components(path, field_name)
    try:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        resolved = Path(os.path.realpath(str(path)))
        if resolved.is_symlink() or not resolved.is_dir():
            raise ConfigError(f"{field_name} is not a real directory.")
        os.chmod(resolved, 0o700)
        mode = stat.S_IMODE(os.lstat(resolved).st_mode)
        if mode & 0o077:
            raise ConfigError(f"{field_name} failed to enforce 0700 permissions.")
        if not os.access(resolved, os.W_OK | os.X_OK):
            raise ConfigError(f"{field_name} is not writable.")
    except ConfigError:
        raise
    except OSError as exc:
        raise ConfigError(f"{field_name} could not be prepared: {exc.strerror or exc}.") from exc
    return resolved


def _resolve_file_path(
    raw_path: str | Path,
    field_name: str,
    *,
    create_dirs: bool = True,
) -> Path:
    """Validate filename/no-symlink chain first, then ensure parent is 0700 writable."""
    raw_str = str(raw_path).strip()
    if not raw_str or raw_str in {".", ".."}:
        raise ConfigError(f"{field_name} must name a regular file.")
    _reject_nul(raw_str, field_name)
    candidate = Path(raw_str).expanduser()
    if not candidate.name or candidate.name in {".", ".."} or raw_str.endswith(("/", "\\")):
        raise ConfigError(f"{field_name} must name a regular file.")
    _check_no_symlink_components(candidate, field_name)
    if candidate.is_symlink():
        raise ConfigError(f"{field_name} cannot be a symlink.")
    if create_dirs:
        safe_parent = _ensure_dir_0700(candidate.parent, f"{field_name}.parent")
    else:
        safe_parent = Path(os.path.realpath(str(candidate.parent)))
    leaf = safe_parent / candidate.name
    if leaf.is_symlink():
        raise ConfigError(f"{field_name} cannot be a symlink.")
    return leaf


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        add_help=True,
        prog="reel-notes",
        description="Reel-Notes v2 stdio MCP server for downloading, transcribing, inspecting frames, and saving notes.",
    )
    parser.add_argument("--output-dir", default=None, help="Directory for saved Markdown notes.")
    parser.add_argument("--clips-dir", default=None, help="Directory for downloaded media clips.")
    parser.add_argument("--cache-dir", default=None, help="Directory for transcript, frame, and metadata caches.")
    parser.add_argument("--config-dir", default=None, help="Directory for optional .env configuration.")
    parser.add_argument("--history-file", default=None, help="Path to processed history JSON.")
    parser.add_argument("--log-file", default=None, help="Path to rotating server log file.")
    parser.add_argument("--state-file", default=None, help="Optional queue state JSON file path.")
    parser.add_argument("--obsidian", action="store_true", default=None, help="Enable Obsidian YAML frontmatter, wikilinks, and MOCs.")
    parser.add_argument("--allow-external-media", action="store_true", default=None, help="Allow reading local media files outside clips-dir.")
    parser.add_argument("--allow-browser-cookies", action="store_true", default=None, help="Allow yt-dlp browser cookie extraction from env.")
    parser.add_argument("--whisper-backend", default=None, help="Transcription backend: auto, captions-only, llm-keygate, groq, or local-whisper.")
    parser.add_argument("--whisper-model", default=None, help="Whisper model identifier.")
    parser.add_argument("--whisper-local-only", action="store_true", default=None, help="Restrict local-whisper to cached local models only.")
    parser.add_argument("--keygate-url", default=None, help="Loopback llm-keygate base URL.")
    parser.add_argument("--max-filesize-mb", type=int, default=None, help="Maximum downloaded media size in MB (1..2048).")
    parser.add_argument("--download-timeout", type=int, default=None, help="Download timeout in seconds (10..1800).")
    parser.add_argument("--rss-max-bytes", type=int, default=None, help="Maximum RSS XML payload in bytes.")
    parser.add_argument("--min-free-disk-mb", type=int, default=None, help="Minimum free disk space in MB (100..10240).")
    parser.add_argument("--ytdlp-path", default=None, help="Explicit path to yt-dlp executable.")
    parser.add_argument("--ffmpeg-path", default=None, help="Explicit path to ffmpeg executable.")
    parser.add_argument("--ffprobe-path", default=None, help="Explicit path to ffprobe executable.")
    return parser


def load_settings(
    argv: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
    *,
    create_dirs: bool = True,
) -> Settings:
    """Parse CLI args and environment variables into an immutable Settings object."""
    effective_env: Mapping[str, str] = os.environ if env is None else env
    parser = _build_arg_parser()
    try:
        args, unknown = parser.parse_known_args(list(argv) if argv is not None else [])
    except SystemExit as exc:
        if exc.code == 0:
            raise
        raise ConfigError("Invalid CLI argument syntax.") from exc
    if unknown:
        raise ConfigError(f"Unrecognised CLI argument(s): {' '.join(unknown)}.")

    aliases_used: list[str] = []
    home = Path.home()
    xdg_data = _xdg_dir(effective_env, "XDG_DATA_HOME", home / ".local" / "share")
    xdg_cache = _xdg_dir(effective_env, "XDG_CACHE_HOME", home / ".cache")
    xdg_config = _xdg_dir(effective_env, "XDG_CONFIG_HOME", home / ".config")

    raw_output, _ = _resolve_raw(
        args.output_dir,
        "REEL_NOTES_OUTPUT_DIR",
        ("SUMTUBE_OUTPUT_DIR",),
        str(xdg_data / "reel-notes" / "notes"),
        effective_env,
        aliases_used,
    )
    raw_clips, _ = _resolve_raw(
        args.clips_dir,
        "REEL_NOTES_CLIPS_DIR",
        ("SUMTUBE_CLIPS_DIR",),
        str(xdg_data / "reel-notes" / "clips"),
        effective_env,
        aliases_used,
    )
    raw_cache, _ = _resolve_raw(
        args.cache_dir,
        "REEL_NOTES_CACHE_DIR",
        ("SUMTUBE_CACHE_DIR",),
        str(xdg_cache / "reel-notes"),
        effective_env,
        aliases_used,
    )
    raw_config, _ = _resolve_raw(
        args.config_dir,
        "REEL_NOTES_CONFIG_DIR",
        ("SUMTUBE_CONFIG_DIR",),
        str(xdg_config / "reel-notes"),
        effective_env,
        aliases_used,
    )

    if create_dirs:
        output_dir = _ensure_dir_0700(str(raw_output), "output_dir")
        clips_dir = _ensure_dir_0700(str(raw_clips), "clips_dir")
        cache_dir = _ensure_dir_0700(str(raw_cache), "cache_dir")
        config_dir = _ensure_dir_0700(str(raw_config), "config_dir")
    else:
        for path_val, label in (
            (str(raw_output), "output_dir"),
            (str(raw_clips), "clips_dir"),
            (str(raw_cache), "cache_dir"),
            (str(raw_config), "config_dir"),
        ):
            _check_no_symlink_components(Path(path_val), label)
        output_dir = Path(os.path.realpath(str(Path(str(raw_output)).expanduser())))
        clips_dir = Path(os.path.realpath(str(Path(str(raw_clips)).expanduser())))
        cache_dir = Path(os.path.realpath(str(Path(str(raw_cache)).expanduser())))
        config_dir = Path(os.path.realpath(str(Path(str(raw_config)).expanduser())))

    raw_history, _ = _resolve_raw(
        args.history_file,
        "REEL_NOTES_HISTORY_FILE",
        ("SUMTUBE_HISTORY_FILE",),
        str(cache_dir / "history.json"),
        effective_env,
        aliases_used,
    )
    raw_log, _ = _resolve_raw(
        args.log_file,
        "REEL_NOTES_LOG_FILE",
        ("SUMTUBE_LOG_FILE",),
        str(cache_dir / "reel-notes.log"),
        effective_env,
        aliases_used,
    )
    raw_state, _ = _resolve_raw(
        args.state_file,
        "REEL_NOTES_STATE_FILE",
        ("SUMTUBE_STATE_FILE",),
        None,
        effective_env,
        aliases_used,
    )
    raw_cookies, _ = _resolve_raw(
        None,
        "REEL_NOTES_COOKIES_FILE",
        ("SUMTUBE_COOKIES_FILE", "YTDLP_COOKIES_FILE"),
        None,
        effective_env,
        aliases_used,
    )

    history_file = _resolve_file_path(str(raw_history), "history_file", create_dirs=create_dirs)
    log_file = _resolve_file_path(str(raw_log), "log_file", create_dirs=create_dirs)
    state_file = (
        _resolve_file_path(str(raw_state), "state_file", create_dirs=create_dirs)
        if raw_state
        else None
    )
    cookies_file = Path(str(raw_cookies)).expanduser() if raw_cookies else None

    raw_obsidian, src_obsidian = _resolve_raw(
        args.obsidian, "REEL_NOTES_OBSIDIAN", ("SUMTUBE_OBSIDIAN",), False, effective_env, aliases_used
    )
    raw_ext, src_ext = _resolve_raw(
        args.allow_external_media,
        "REEL_NOTES_ALLOW_EXTERNAL_MEDIA",
        ("SUMTUBE_ALLOW_EXTERNAL_MEDIA",),
        False,
        effective_env,
        aliases_used,
    )
    raw_cookies_bool, src_cookies_bool = _resolve_raw(
        args.allow_browser_cookies,
        "REEL_NOTES_ALLOW_BROWSER_COOKIES",
        ("SUMTUBE_ALLOW_BROWSER_COOKIES",),
        False,
        effective_env,
        aliases_used,
    )
    raw_local_only, src_local_only = _resolve_raw(
        args.whisper_local_only,
        "REEL_NOTES_WHISPER_LOCAL_ONLY",
        ("SUMTUBE_WHISPER_LOCAL_ONLY",),
        False,
        effective_env,
        aliases_used,
    )

    raw_backend, _ = _resolve_raw(
        args.whisper_backend,
        "REEL_NOTES_WHISPER_BACKEND",
        ("SUMTUBE_WHISPER_BACKEND",),
        "auto",
        effective_env,
        aliases_used,
    )
    whisper_backend = str(raw_backend).strip().lower()
    if whisper_backend not in VALID_WHISPER_BACKENDS:
        raise ConfigError(
            f"whisper_backend {whisper_backend!r} must be one of {sorted(VALID_WHISPER_BACKENDS)}."
        )

    raw_model, _ = _resolve_raw(
        args.whisper_model,
        "REEL_NOTES_WHISPER_MODEL",
        ("SUMTUBE_WHISPER_MODEL",),
        DEFAULT_WHISPER_MODEL,
        effective_env,
        aliases_used,
    )
    whisper_model = str(raw_model).strip()
    if not whisper_model or any(ch.isspace() for ch in whisper_model):
        raise ConfigError("whisper_model must be a non-empty identifier without whitespace.")

    raw_keygate, _ = _resolve_raw(
        args.keygate_url,
        "REEL_NOTES_KEYGATE_URL",
        ("SUMTUBE_KEYGATE_URL",),
        DEFAULT_KEYGATE_URL,
        effective_env,
        aliases_used,
    )
    keygate_url = str(raw_keygate).strip()

    raw_max_mb, src_max_mb = _resolve_raw(
        args.max_filesize_mb,
        "REEL_NOTES_MAX_FILESIZE_MB",
        ("YTDLP_MAX_FILESIZE_MB", "SUMTUBE_MAX_FILESIZE_MB"),
        500,
        effective_env,
        aliases_used,
    )
    raw_timeout, src_timeout = _resolve_raw(
        args.download_timeout,
        "REEL_NOTES_DOWNLOAD_TIMEOUT",
        ("YTDLP_DOWNLOAD_TIMEOUT", "SUMTUBE_DOWNLOAD_TIMEOUT"),
        300,
        effective_env,
        aliases_used,
    )
    raw_rss_bytes, src_rss_bytes = _resolve_raw(
        args.rss_max_bytes,
        "REEL_NOTES_RSS_MAX_BYTES",
        ("YTDLP_RSS_MAX_BYTES", "SUMTUBE_RSS_MAX_BYTES"),
        5_242_880,
        effective_env,
        aliases_used,
    )
    raw_min_disk, src_min_disk = _resolve_raw(
        args.min_free_disk_mb,
        "REEL_NOTES_MIN_FREE_DISK_MB",
        ("YTDLP_MIN_FREE_DISK_MB", "SUMTUBE_MIN_FREE_DISK_MB"),
        500,
        effective_env,
        aliases_used,
    )

    raw_ytdlp, _ = _resolve_raw(
        args.ytdlp_path, "REEL_NOTES_YTDLP_PATH", ("YTDLP_PATH", "SUMTUBE_YTDLP_PATH"), None, effective_env, aliases_used
    )
    raw_ffmpeg, _ = _resolve_raw(
        args.ffmpeg_path, "REEL_NOTES_FFMPEG_PATH", ("SUMTUBE_FFMPEG_PATH",), None, effective_env, aliases_used
    )
    raw_ffprobe, _ = _resolve_raw(
        args.ffprobe_path, "REEL_NOTES_FFPROBE_PATH", ("SUMTUBE_FFPROBE_PATH",), None, effective_env, aliases_used
    )

    settings = Settings(
        output_dir=output_dir,
        clips_dir=clips_dir,
        cache_dir=cache_dir,
        config_dir=config_dir,
        history_file=history_file,
        log_file=log_file,
        state_file=state_file,
        cookies_file=cookies_file,
        obsidian=_parse_bool(raw_obsidian if raw_obsidian is not None else False, src_obsidian),
        allow_external_media=_parse_bool(raw_ext if raw_ext is not None else False, src_ext),
        allow_browser_cookies=_parse_bool(
            raw_cookies_bool if raw_cookies_bool is not None else False, src_cookies_bool
        ),
        whisper_backend=whisper_backend,
        whisper_model=whisper_model,
        whisper_local_only=_parse_bool(
            raw_local_only if raw_local_only is not None else False, src_local_only
        ),
        keygate_url=keygate_url,
        max_filesize_mb=_parse_bounded_int(
            raw_max_mb if raw_max_mb is not None else 500,
            MAX_FILESIZE_MB_BOUNDS,
            "max_filesize_mb",
            src_max_mb,
        ),
        download_timeout=_parse_bounded_int(
            raw_timeout if raw_timeout is not None else 300,
            DOWNLOAD_TIMEOUT_BOUNDS,
            "download_timeout",
            src_timeout,
        ),
        rss_max_bytes=_parse_bounded_int(
            raw_rss_bytes if raw_rss_bytes is not None else 5_242_880,
            RSS_MAX_BYTES_BOUNDS,
            "rss_max_bytes",
            src_rss_bytes,
        ),
        min_free_disk_mb=_parse_bounded_int(
            raw_min_disk if raw_min_disk is not None else 500,
            MIN_FREE_DISK_MB_BOUNDS,
            "min_free_disk_mb",
            src_min_disk,
        ),
        ytdlp_path=str(raw_ytdlp).strip() if raw_ytdlp else None,
        ffmpeg_path=str(raw_ffmpeg).strip() if raw_ffmpeg else None,
        ffprobe_path=str(raw_ffprobe).strip() if raw_ffprobe else None,
        sumtube_aliases_used=tuple(aliases_used),
    )

    if settings.sumtube_aliases_used:
        print(
            "[reel-notes] Compatibility env alias(es) active (migrate to REEL_NOTES_*): "
            + ", ".join(settings.sumtube_aliases_used),
            file=sys.stderr,
        )
    print(
        f"[reel-notes] Config resolved: output_dir={settings.output_dir}, "
        f"clips_dir={settings.clips_dir}, cache_dir={settings.cache_dir}, "
        f"obsidian={settings.obsidian}, whisper_backend={settings.whisper_backend}, "
        f"whisper_local_only={settings.whisper_local_only}",
        file=sys.stderr,
    )
    return settings
