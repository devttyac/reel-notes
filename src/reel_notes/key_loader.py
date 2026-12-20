"""Public Groq key isolation and loopback llm-keygate URL validator for Reel-Notes v2."""

from __future__ import annotations

import http.client
import io
import json
import os
from pathlib import Path
import stat
import sys
from typing import Mapping, TextIO
import urllib.error
import urllib.parse
import urllib.request

from dotenv import dotenv_values

from reel_notes.config import ConfigError


ALLOWLISTED_GROQ_ENV_VARS: tuple[str, ...] = (
    "REEL_NOTES_GROQ_API_KEY",
    "GROQ_API_KEY",
    "SUMTUBE_GROQ_API_KEY",
)
_ALLOWED_KEYGATE_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
_MAX_HEALTH_BYTES = 65_536


def _reject_symlink_ancestors(path: Path) -> None:
    """Fail closed if .env or any ancestor (excluding macOS /tmp & /var links) is a symlink."""
    if path.is_symlink():
        raise ConfigError(f"Refusing symlinked env file {path.name!r}.")
    for depth, _ in enumerate(path.parts[1:], start=1):
        sub = Path(*path.parts[: depth + 1])
        if depth == 1 and str(sub) in {"/tmp", "/var"}:
            continue
        if sub.is_symlink():
            raise ConfigError(f"Refusing symlinked parent directory {sub.name!r} for {path.name!r}.")


def load_groq_key(
    config_env_path: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    stderr: TextIO | None = None,
) -> str | None:
    """Resolve Groq API key strictly from allowlisted env vars or ~/.config/reel-notes/.env.

    Never reads repository/CWD .env files, never mutates os.environ, and never reads
    ANTHROPIC_API_KEY or OPENAI_API_KEY.
    """
    active_env = os.environ if env is None else env
    err_stream = sys.stderr if stderr is None else stderr

    for var in ALLOWLISTED_GROQ_ENV_VARS:
        raw = active_env.get(var, "").strip()
        if raw:
            return raw

    if config_env_path is not None:
        env_path = Path(config_env_path).expanduser()
    else:
        xdg_cfg = active_env.get("XDG_CONFIG_HOME", "").strip()
        base_cfg = Path(xdg_cfg).expanduser() if xdg_cfg else (Path.home() / ".config")
        env_path = base_cfg / "reel-notes" / ".env"

    _reject_symlink_ancestors(env_path)
    if not env_path.exists():
        return None

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(env_path), flags)
    except OSError as exc:
        if env_path.is_symlink():
            raise ConfigError(f"Refusing symlinked env file {env_path.name!r}.") from exc
        raise ConfigError(f"Cannot open {env_path.name!r}: {type(exc).__name__}") from exc

    handle = None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ConfigError(f"Config env file {env_path.name!r} must be a regular file.")
        if st.st_mode & 0o077:
            print(
                f"[reel-notes] WARNING: {env_path} has permissive mode {stat.S_IMODE(st.st_mode):04o}; "
                "run chmod 600 to protect credentials.",
                file=err_stream,
            )
        handle = os.fdopen(fd, "r", encoding="utf-8")
        content = handle.read(65_536)
    except Exception:
        if handle is None:
            try:
                os.close(fd)
            except OSError:
                pass
        raise
    finally:
        if handle is not None:
            handle.close()

    parsed = dotenv_values(stream=io.StringIO(content))
    for var in ALLOWLISTED_GROQ_ENV_VARS:
        val = (parsed.get(var) or "").strip()
        if val:
            return val
    return None


def validate_keygate_url(url: str) -> str:
    """Validate that keygate URL is strictly loopback http://127.0.0.1:<port>, localhost:<port>, or [::1]:<port>."""
    if not isinstance(url, str):
        raise ValueError("keygate_url must be a string.")
    raw = url.strip()
    if not raw:
        raise ValueError("keygate_url must not be empty.")
    if "?" in raw or "#" in raw:
        raise ValueError("Invalid keygate_url: query and fragment are not allowed.")

    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme.lower() != "http":
        raise ValueError("Invalid keygate_url scheme: only plain http loopback is allowed.")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError("Invalid keygate_url: userinfo is not allowed.")

    hostname = (parsed.hostname or "").lower()
    if hostname not in _ALLOWED_KEYGATE_HOSTS:
        raise ValueError("Invalid keygate_url host: only 127.0.0.1, localhost, or ::1 is allowed.")

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Invalid keygate_url port.") from exc
    if port is None or not (1 <= port <= 65535):
        raise ValueError("Invalid keygate_url: explicit port 1-65535 required.")

    expected_host = f"[{hostname}]" if ":" in hostname else hostname
    if parsed.netloc.lower() != f"{expected_host}:{port}":
        raise ValueError("Invalid keygate_url netloc.")
    if parsed.path != "" or parsed.query != "" or parsed.fragment != "":
        raise ValueError("Invalid keygate_url: path, query, and fragment are not allowed.")

    return f"http://{expected_host}:{port}"


def check_keygate_groq_status(
    base_url: str,
    route: str = "groq-whisper",
    timeout: float = 3.0,
    *,
    opener: urllib.request.OpenerDirector | None = None,
) -> str:
    """Query loopback GET <url>/health and return 'present', 'missing', or 'proxy_unreachable'."""
    url = validate_keygate_url(base_url)
    effective_opener = opener if opener is not None else urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(f"{url}/health", method="GET")
    try:
        with effective_opener.open(req, timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                return "proxy_unreachable"
            raw = resp.read(_MAX_HEALTH_BYTES + 1)
            if len(raw) > _MAX_HEALTH_BYTES:
                return "proxy_unreachable"
            payload = json.loads(raw.decode("utf-8"))
    except (
        urllib.error.HTTPError,
        urllib.error.URLError,
        http.client.HTTPException,
        TimeoutError,
        OSError,
        UnicodeDecodeError,
        json.JSONDecodeError,
    ):
        return "proxy_unreachable"

    if not isinstance(payload, dict):
        return "proxy_unreachable"
    routes = payload.get("routes")
    if not isinstance(routes, dict):
        return "proxy_unreachable"

    route_info = routes.get(route)
    if route_info is None:
        return "missing"
    if isinstance(route_info, dict):
        status = route_info.get("status")
        if status == "present":
            return "present"
        if status in ("absent", "missing"):
            return "missing"
        return "proxy_unreachable"
    if route_info in (True, "present", "configured"):
        return "present"
    return "proxy_unreachable"
