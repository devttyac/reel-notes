"""Bounded, SSRF-hardened in-process download_media engine for Reel-Notes v2."""

from __future__ import annotations

import base64
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hmac
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import selectors
import shutil
import socket
import ssl
import stat
import subprocess
import tempfile
import threading
from typing import Any, Callable, Literal, Mapping
import urllib.error
import urllib.parse
import urllib.request

from defusedxml import ElementTree as DefusedET

from reel_notes.config import ConfigError, Settings
from reel_notes.media_bin import (
    BinaryMissingError,
    MEDIA_META_MAX_AGE_SECONDS,
    MEDIA_META_MAX_ENTRIES,
    MediaToolError,
    find_binary,
    redact_secrets_and_urls,
    run_ffmpeg,
    run_ffprobe,
    sweep_directory as _sweep_directory,
)
from reel_notes.sanitiser import _FLAG_SINK, _sanitise_metadata_field
from reel_notes.sources import (
    SUPPORTED_MEDIA_EXTENSIONS,
    media_meta_sidecar_path,
    parse_valid_upload_date,
)


MAX_REDIRECT_HOPS = 5
_CONNECT_IDLE_TIMEOUT = 30.0
_CONNECT_HEADER_CAP = 8192

_VIDEO_CONTAINER_EXTS: frozenset[str] = frozenset({".mp4", ".mkv", ".webm", ".mov", ".m4v"})

_DRM_RE = re.compile(
    r"(?i)\b(?:drm(?:\s+protected)?|widevine|fairplay|playready|encrypted\s+stream)\b"
)
_XML_CONTENT_TYPES: tuple[str, ...] = (
    "application/rss+xml",
    "application/atom+xml",
    "application/xml",
    "text/xml",
)


class DownloadError(RuntimeError):
    """Structured fail-closed download error with REEL_NOTES_ERROR code."""

    def __init__(self, code: str, message: str) -> None:
        safe = " ".join(redact_secrets_and_urls(message).splitlines()).strip()
        self.code = code
        self.message = safe
        super().__init__(f"REEL_NOTES_ERROR {code}: {safe}")


def is_public_ip(ip_str: str) -> bool:
    """Return True iff ip_str represents a globally routable public IP (rejects private/CGNAT/mapped)."""
    cleaned = ip_str.split("%", 1)[0].strip()
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        return False

    while isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped

    return (
        addr.is_global
        and not addr.is_private
        and not addr.is_loopback
        and not addr.is_link_local
        and not addr.is_multicast
        and not addr.is_reserved
        and not addr.is_unspecified
    )


def _validate_https_url(url: object) -> str:
    """Validate strictly HTTPS URL with zero userinfo (@) or control whitespace."""
    if not isinstance(url, str) or not url.strip():
        raise DownloadError("INPUT_REJECTED", "URL must be a non-empty string.")
    raw = url.strip()
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in raw):
        raise DownloadError("INPUT_REJECTED", "URL contains control characters or whitespace.")
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError as exc:
        raise DownloadError("INPUT_REJECTED", "URL syntax is invalid.") from exc

    scheme = parsed.scheme.lower()
    if scheme != "https":
        raise DownloadError("SSRF_BLOCKED", f"Only https:// URLs are permitted (got {scheme or 'unknown'}://).")
    if "@" in parsed.netloc or parsed.username is not None or parsed.password is not None:
        raise DownloadError("SSRF_BLOCKED", "URLs containing '@' userinfo credentials are blocked.")
    if not parsed.hostname:
        raise DownloadError("INPUT_REJECTED", "URL must specify a valid hostname.")
    return raw


def resolve_and_pin_host(
    hostname: str,
    port: int = 443,
    *,
    resolver: Callable[..., list[Any]] = socket.getaddrinfo,
) -> list[str]:
    """Resolve DNS host and verify ALL returned A/AAAA addresses are public."""
    host = hostname.strip("[]")
    try:
        addr = ipaddress.ip_address(host.split("%", 1)[0])
        if not is_public_ip(str(addr)):
            raise DownloadError("SSRF_BLOCKED", f"Blocked non-public IP address {host!r}.")
        return [str(addr)]
    except ValueError:
        pass

    try:
        infos = resolver(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise DownloadError("DOWNLOAD_FAILED", f"DNS lookup failed for {host!r}: {exc}") from exc

    if not infos:
        raise DownloadError("DOWNLOAD_FAILED", f"No addresses returned for {host!r}.")

    pinned: list[str] = []
    for info in infos:
        sockaddr = info[4]
        ip_raw = str(sockaddr[0]).split("%", 1)[0]
        if not is_public_ip(ip_raw):
            raise DownloadError("SSRF_BLOCKED", f"DNS resolved non-public IP for {host!r}.")
        if ip_raw not in pinned:
            pinned.append(ip_raw)
    return pinned


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection connecting TCP directly to a validated public IP while preserving SNI."""

    def __init__(self, host: str, port: int | None = None, *, pinned_ip: str, timeout: float = 30.0, **kwargs: Any) -> None:
        super().__init__(host, port=port, timeout=timeout, **kwargs)
        self._pinned_ip = pinned_ip

    def connect(self) -> None:
        raw_sock = socket.create_connection(
            (self._pinned_ip, self.port),
            timeout=self.timeout,
            source_address=self.source_address,
        )
        if self._tunnel_host:  # pragma: no cover - no nested tunnel expected
            self.sock = raw_sock
            self._tunnel()
        self.sock = self._context.wrap_socket(raw_sock, server_hostname=self.host)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    """HTTPSHandler resolving and pinning each target host before opening sockets."""

    def __init__(
        self,
        *,
        resolver: Callable[..., list[Any]] = socket.getaddrinfo,
        context: ssl.SSLContext | None = None,
    ) -> None:
        super().__init__(context=context or ssl.create_default_context())
        self._resolver = resolver

    def https_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        parsed = urllib.parse.urlsplit(req.full_url)
        host = parsed.hostname or ""
        port = parsed.port or 443
        pinned_ips = resolve_and_pin_host(host, port, resolver=self._resolver)
        pinned_ip = pinned_ips[0]

        def _factory(conn_host: str, **kwargs: Any) -> _PinnedHTTPSConnection:
            return _PinnedHTTPSConnection(conn_host, pinned_ip=pinned_ip, **kwargs)

        return self.do_open(_factory, req)


class _SSRFSafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Validate every HTTP redirect hop (https://, no @, public DNS, max 5 hops)."""

    def __init__(self, *, max_hops: int = MAX_REDIRECT_HOPS, resolver: Callable[..., list[Any]] = socket.getaddrinfo) -> None:
        super().__init__()
        self._max_hops = max_hops
        self._resolver = resolver

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Mapping[str, str],
        newurl: str,
    ) -> urllib.request.Request | None:
        hops = getattr(req, "_ssrf_hops", 0) + 1
        if hops > self._max_hops:
            raise DownloadError("SSRF_BLOCKED", f"Exceeded maximum {self._max_hops} HTTP redirects.")
        resolved_url = urllib.parse.urljoin(req.full_url, newurl)
        safe_url = _validate_https_url(resolved_url)
        parsed = urllib.parse.urlsplit(safe_url)
        resolve_and_pin_host(parsed.hostname or "", parsed.port or 443, resolver=self._resolver)
        new_req = super().redirect_request(req, fp, code, msg, headers, safe_url)
        if new_req is not None:
            setattr(new_req, "_ssrf_hops", hops)
        return new_req


class _NoHTTPHandler(urllib.request.BaseHandler):
    """Reject plain http:// at urllib handler level as defense-in-depth."""

    def http_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        raise DownloadError("SSRF_BLOCKED", "Plain http:// requests are disabled.")


class _ValidatingConnectProxy:
    """Ephemeral 127.0.0.1:0 validating CONNECT proxy with per-invocation Proxy-Authorization."""

    def __init__(
        self,
        *,
        resolver: Callable[..., list[Any]] = socket.getaddrinfo,
        dialer: Callable[[tuple[str, int], float], socket.socket] | None = None,
    ) -> None:
        self._resolver = resolver
        self._dialer = dialer or (lambda addr, timeout: socket.create_connection(addr, timeout=timeout))
        self.token = secrets.token_urlsafe(24)
        self._expected_auth = "Basic " + base64.b64encode(f"reel:{self.token}".encode("ascii")).decode("ascii")
        self._srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv_sock.bind(("127.0.0.1", 0))
        self._srv_sock.listen(16)
        self._srv_sock.settimeout(0.5)
        self.port: int = int(self._srv_sock.getsockname()[1])
        self.proxy_url = f"http://reel:{self.token}@127.0.0.1:{self.port}"
        self.blocked_reason: str | None = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self) -> _ValidatingConnectProxy:
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self._stop.set()
        try:
            self._srv_sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                client, _ = self._srv_sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_client, args=(client,), daemon=True).start()

    def _handle_client(self, client: socket.socket) -> None:
        upstream: socket.socket | None = None
        try:
            client.settimeout(_CONNECT_IDLE_TIMEOUT)
            buf = b""
            while b"\r\n\r\n" not in buf and len(buf) < _CONNECT_HEADER_CAP:
                chunk = client.recv(1024)
                if not chunk:
                    return
                buf += chunk
            if b"\r\n\r\n" not in buf:
                client.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")
                return

            header_block, leftover = buf.split(b"\r\n\r\n", 1)
            lines = header_block.decode("iso-8859-1", errors="replace").split("\r\n")
            if not lines:
                client.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")
                return

            parts = lines[0].split()
            if len(parts) != 3 or parts[0].upper() != "CONNECT":
                client.sendall(b"HTTP/1.1 405 Method Not Allowed\r\n\r\n")
                return

            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            auth_header = headers.get("proxy-authorization", "")
            if not hmac.compare_digest(auth_header, self._expected_auth):
                client.sendall(
                    b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                    b'Proxy-Authenticate: Basic realm="reel-notes"\r\n\r\n'
                )
                return

            target = parts[1]
            if ":" in target:
                host_part, port_part = target.rsplit(":", 1)
            else:
                host_part, port_part = target, "443"
            try:
                port = int(port_part)
            except ValueError:
                client.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")
                return

            if port != 443:
                self.blocked_reason = f"CONNECT port {port} is blocked (only 443 allowed)."
                client.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
                return

            try:
                pinned_ips = resolve_and_pin_host(host_part, port, resolver=self._resolver)
            except DownloadError as exc:
                self.blocked_reason = exc.message
                client.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
                return

            upstream = self._dialer((pinned_ips[0], port), _CONNECT_IDLE_TIMEOUT)
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            if leftover:
                upstream.sendall(leftover)

            sel = selectors.DefaultSelector()
            sel.register(client, selectors.EVENT_READ, data="c")
            sel.register(upstream, selectors.EVENT_READ, data="u")
            try:
                while not self._stop.is_set():
                    events = sel.select(timeout=0.5)
                    if not events:
                        continue
                    for key, _ in events:
                        src = client if key.data == "c" else upstream
                        dst = upstream if key.data == "c" else client
                        data = src.recv(16384)
                        if not data:
                            return
                        dst.sendall(data)
            finally:
                sel.close()
        except OSError:
            pass
        finally:
            try:
                client.close()
            except OSError:
                pass
            if upstream is not None:
                try:
                    upstream.close()
                except OSError:
                    pass


def _build_opener(resolver: Callable[..., list[Any]] = socket.getaddrinfo) -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(
        _NoHTTPHandler(),
        _PinnedHTTPSHandler(resolver=resolver),
        _SSRFSafeRedirectHandler(resolver=resolver),
    )


def _check_non_symlink_regular_file(path: Path, field_name: str) -> Path:
    """Verify ancestor + leaf segments contain zero symlinks (except macOS depth-1 /tmp,/var)."""
    if ".." in path.parts:
        raise ConfigError(f"{field_name} cannot contain '..'.")
    abs_path = path if path.is_absolute() else Path.cwd() / path
    parts = abs_path.parts
    cur = Path(parts[0])
    for depth, part in enumerate(parts[1:], start=1):
        cur = cur / part
        if depth == 1 and str(cur) in {"/tmp", "/var"}:
            continue
        if cur.is_symlink():
            raise ConfigError(f"{field_name} cannot traverse or target a symlink.")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(abs_path), flags)
    except OSError as exc:
        raise ConfigError(f"{field_name} could not be opened safely: {path.name}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ConfigError(f"{field_name} must be a regular file.")
    finally:
        os.close(fd)
    return abs_path


def build_cookie_args(
    settings: Settings,
    env: Mapping[str, str] | None = None,
) -> list[str]:
    """Build yt-dlp cookie args strictly from server-side config/env (never MCP inputs)."""
    effective_env: Mapping[str, str] = os.environ if env is None else env
    if settings.cookies_file is not None:
        safe_cookie = _check_non_symlink_regular_file(settings.cookies_file, "cookies_file")
        return ["--cookies", str(safe_cookie)]

    if settings.allow_browser_cookies:
        browser = (
            effective_env.get("REEL_NOTES_COOKIES_FROM_BROWSER", "").strip()
            or effective_env.get("SUMTUBE_COOKIES_FROM_BROWSER", "").strip()
            or effective_env.get("YTDLP_COOKIES_FROM_BROWSER", "").strip()
        )
        if browser:
            return ["--cookies-from-browser", browser]
    return []


def _xml_ns_and_local(tag: str) -> tuple[str, str]:
    if tag.startswith("{") and "}" in tag:
        ns, local = tag[1:].split("}", 1)
        return ns.lower(), local.lower()
    return "", tag.lower()


def _find_child_title(container: Any) -> str | None:
    """Return stripped text of direct <title> within an XML container."""
    for child in container:
        _, local = _xml_ns_and_local(child.tag)
        if local == "title" and child.text and child.text.strip():
            return child.text.strip()
    return None


def _find_child_author(container: Any) -> str | None:
    """Return stripped author from <itunes:author>, <author>, or <dc:creator>."""
    itunes_author: str | None = None
    plain_author: str | None = None
    dc_creator: str | None = None
    for child in container:
        ns, local = _xml_ns_and_local(child.tag)
        if local == "author":
            val = child.text.strip() if child.text and child.text.strip() else None
            if val is None:
                for sub in child:
                    _, sub_local = _xml_ns_and_local(sub.tag)
                    if sub_local == "name" and sub.text and sub.text.strip():
                        val = sub.text.strip()
                        break
            if val:
                if "itunes" in ns:
                    itunes_author = itunes_author or val
                else:
                    plain_author = plain_author or val
        elif local == "creator" and child.text and child.text.strip():
            dc_creator = dc_creator or child.text.strip()
    return itunes_author or plain_author or dc_creator


def _parse_rss_date(raw_value: str | None) -> str | None:
    """Parse RFC 2822 (or ISO 8601 fallback) publication date into validated YYYYMMDD."""
    if not raw_value or not raw_value.strip():
        return None
    text = raw_value.strip()
    dt: datetime | None = None
    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        try:
            iso_candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
            dt = datetime.fromisoformat(iso_candidate)
        except ValueError:
            return None
    if dt is None:
        return None
    return parse_valid_upload_date(dt.strftime("%Y%m%d"))


def _find_child_upload_date(container: Any) -> str | None:
    """Extract validated YYYYMMDD from direct <pubDate>, <published>, <updated>, or <dc:date>."""
    by_tag: dict[str, str] = {}
    for child in container:
        _, local = _xml_ns_and_local(child.tag)
        if local in {"pubdate", "published", "updated", "date"} and child.text and child.text.strip():
            by_tag.setdefault(local, child.text.strip())
    for key in ("pubdate", "published", "updated", "date"):
        if key in by_tag:
            parsed = _parse_rss_date(by_tag[key])
            if parsed is not None:
                return parsed
    return None


def _is_media_enclosure(elem: Any) -> str | None:
    """Return enclosure URL if elem is an audio/video <enclosure> or <content>."""
    _, tag = _xml_ns_and_local(elem.tag)
    if tag not in {"enclosure", "content"}:
        return None
    url = (elem.attrib.get("url") or elem.attrib.get("href") or "").strip()
    if not url:
        return None
    mime = (elem.attrib.get("type") or "").lower()
    ext = Path(urllib.parse.urlsplit(url).path).suffix.lower()
    if mime.startswith(("audio/", "video/")) or ext in SUPPORTED_MEDIA_EXTENSIONS or ext == ".m4v":
        return url
    return None


def _parse_rss_enclosure(xml_bytes: bytes) -> tuple[str, str | None, str | None, str | None]:
    """Parse RSS/Atom XML safely via defusedxml and extract enclosure URL, title, upload_date, uploader."""
    try:
        root = DefusedET.fromstring(xml_bytes)
    except Exception as exc:
        raise DownloadError("INPUT_REJECTED", f"Invalid or unsafe RSS/XML payload: {type(exc).__name__}") from exc

    feed_title = _find_child_title(root)
    feed_author = _find_child_author(root)
    feed_upload_date = _find_child_upload_date(root)
    for sub in root:
        _, sub_local = _xml_ns_and_local(sub.tag)
        if sub_local == "channel":
            feed_title = feed_title or _find_child_title(sub)
            feed_author = feed_author or _find_child_author(sub)
            feed_upload_date = feed_upload_date or _find_child_upload_date(sub)
            break

    for elem in root.iter():
        _, tag = _xml_ns_and_local(elem.tag)
        if tag in {"item", "entry"}:
            item_title = _find_child_title(elem) or feed_title
            item_author = _find_child_author(elem) or feed_author
            item_upload_date = _find_child_upload_date(elem) or feed_upload_date
            for child in elem.iter():
                enc_url = _is_media_enclosure(child)
                if enc_url:
                    return enc_url, item_title, item_upload_date, item_author

    for elem in root.iter():
        enc_url = _is_media_enclosure(elem)
        if enc_url:
            return enc_url, feed_title, feed_upload_date, feed_author

    raise DownloadError("UNSUPPORTED_TYPE", "RSS feed contains no supported audio/video <enclosure> URL.")


def _stream_to_file(
    resp: http.client.HTTPResponse,
    dest_path: Path,
    max_bytes: int,
) -> int:
    """Stream HTTP body up to max_bytes, aborting with FILE_TOO_LARGE on overflow."""
    content_length = resp.headers.get("Content-Length")
    if content_length:
        try:
            declared = int(content_length)
            if declared > max_bytes:
                raise DownloadError(
                    "FILE_TOO_LARGE",
                    f"Remote media Content-Length ({declared} bytes) exceeds limit ({max_bytes} bytes).",
                )
        except ValueError:
            pass

    total = 0
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(dest_path), flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise DownloadError(
                        "FILE_TOO_LARGE",
                        f"Downloaded media exceeded max size limit ({max_bytes} bytes).",
                    )
                handle.write(chunk)
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        dest_path.unlink(missing_ok=True)
        raise
    return total


def _write_sidecar_atomic(
    media_path: Path,
    settings: Settings,
    payload: dict[str, Any],
) -> Path:
    """Sweep media-meta TTL/cap and write 0600 sidecar JSON atomically via O_NOFOLLOW."""
    meta_dir = settings.media_meta_dir
    meta_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(meta_dir, 0o700)
    _sweep_directory(
        meta_dir,
        max_age_seconds=MEDIA_META_MAX_AGE_SECONDS,
        max_entries=MEDIA_META_MAX_ENTRIES - 1,
    )

    sidecar_path = media_meta_sidecar_path(media_path, settings)
    if sidecar_path.is_symlink():
        raise DownloadError("SYMLINK", "Sidecar target cannot be a symlink.")

    fd, tmp_name = tempfile.mkstemp(dir=str(meta_dir), prefix=".meta.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, sidecar_path)
        os.chmod(sidecar_path, 0o600)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return sidecar_path


def _clean_yt_dlp_metadata(raw_meta: dict[str, Any], fallback_url: str, fallback_stem: str) -> tuple[dict[str, Any], list[str]]:
    flags_sink: list[bool] = []
    token = _FLAG_SINK.set(flags_sink)
    try:
        title = _sanitise_metadata_field(raw_meta.get("title") or fallback_stem)
        uploader = _sanitise_metadata_field(raw_meta.get("uploader") or raw_meta.get("channel") or "Unknown")
        source_url = _sanitise_metadata_field(raw_meta.get("webpage_url") or fallback_url)
    finally:
        _FLAG_SINK.reset(token)

    upload_date = parse_valid_upload_date(raw_meta.get("upload_date"))
    published_year = int(upload_date[:4]) if upload_date is not None else None
    duration = raw_meta.get("duration")
    platform = str(raw_meta.get("extractor_key") or raw_meta.get("extractor") or "media").lower()
    metadata_flags = ["metadata_injection_flagged"] if flags_sink else []
    return {
        "title": title,
        "uploader": uploader,
        "source_url": source_url,
        "upload_date": upload_date,
        "published_year": published_year,
        "duration": duration if isinstance(duration, (int, float)) else None,
        "platform": platform,
    }, metadata_flags


def _infer_direct_ext(url: str, content_type: str, mode: Literal["video", "audio"]) -> str:
    ext = Path(urllib.parse.urlsplit(url).path).suffix.lower()
    if ext in SUPPORTED_MEDIA_EXTENSIONS or ext == ".m4v":
        return ext
    mime = content_type.split(";", 1)[0].strip().lower()
    mapping = {
        "audio/mpeg": ".mp3",
        "audio/mp3": ".mp3",
        "audio/mp4": ".m4a",
        "audio/x-m4a": ".m4a",
        "audio/wav": ".wav",
        "audio/x-wav": ".wav",
        "audio/flac": ".flac",
        "audio/ogg": ".ogg",
        "audio/opus": ".opus",
        "audio/aac": ".aac",
        "video/mp4": ".mp4",
        "video/x-m4v": ".m4v",
        "video/quicktime": ".mov",
        "video/webm": ".webm",
        "video/x-matroska": ".mkv",
    }
    return mapping.get(mime, ".mp3" if mode == "audio" else ".mp4")


def _move_into_clips(src_file: Path, clips_dir: Path, title_hint: str) -> Path:
    safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", title_hint).strip("._-") or "media"
    safe_stem = safe_stem[:80]
    ext = src_file.suffix.lower()
    candidate = clips_dir / f"{safe_stem}{ext}"
    counter = 1
    while candidate.exists() or candidate.is_symlink():
        candidate = clips_dir / f"{safe_stem}_{counter}{ext}"
        counter += 1

    real_clips = Path(os.path.realpath(str(clips_dir)))
    real_dest_parent = Path(os.path.realpath(str(candidate.parent)))
    if os.path.commonpath([str(real_clips), str(real_dest_parent)]) != str(real_clips):
        raise DownloadError("OUTSIDE_CLIPS", "Destination path escapes clips_dir.")
    os.replace(src_file, candidate)
    os.chmod(candidate, 0o600)
    return Path(os.path.realpath(str(candidate)))


def _needs_video_normalisation(staged_media: Path, settings: Settings) -> bool:
    """Return True if staged video is not an H.264/AAC .mp4 container."""
    if staged_media.suffix.lower() != ".mp4":
        return True
    try:
        probe = run_ffprobe(
            ["-v", "error", "-show_entries", "stream=codec_type,codec_name", "-of", "json", str(staged_media)],
            override=settings.ffprobe_path,
        )
    except BinaryMissingError as exc:
        raise DownloadError("DEPENDENCY_MISSING", str(exc).removeprefix("REEL_NOTES_ERROR DEPENDENCY_MISSING: ")) from exc
    except MediaToolError as exc:
        raise DownloadError("TRANSCODE_FAILED", f"ffprobe failed on downloaded video: {exc}") from exc

    try:
        payload = json.loads(probe.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise DownloadError("TRANSCODE_FAILED", f"ffprobe returned invalid JSON: {exc}") from exc

    streams = payload.get("streams")
    if not isinstance(streams, list) or not streams:
        return True
    has_video = False
    for stream in streams:
        if not isinstance(stream, dict):
            continue
        stype = stream.get("codec_type")
        codec = str(stream.get("codec_name") or "").lower()
        if stype == "video":
            has_video = True
            if codec != "h264":
                return True
        elif stype == "audio" and codec != "aac":
            return True
    return not has_video


def _normalise_video_output(staged_media: Path, staging_dir: Path, settings: Settings) -> Path:
    """Normalise non-.mp4 or non-H.264/AAC video downloads to .mp4 via media_bin.run_ffmpeg."""
    if not _needs_video_normalisation(staged_media, settings):
        return staged_media

    norm_path = staging_dir / f"{staged_media.stem}.norm.mp4"
    try:
        run_ffmpeg(
            [
                "-y",
                "-i",
                str(staged_media),
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-c:a",
                "aac",
                "-movflags",
                "+faststart",
                str(norm_path),
            ],
            timeout=settings.download_timeout,
            override=settings.ffmpeg_path,
        )
    except BinaryMissingError as exc:
        raise DownloadError("DEPENDENCY_MISSING", str(exc).removeprefix("REEL_NOTES_ERROR DEPENDENCY_MISSING: ")) from exc
    except MediaToolError as exc:
        raise DownloadError("TRANSCODE_FAILED", f"ffmpeg video normalisation failed: {exc}") from exc

    if not norm_path.is_file():
        raise DownloadError("TRANSCODE_FAILED", "ffmpeg completed without producing normalised .mp4 output.")
    staged_media.unlink(missing_ok=True)
    return norm_path


def _extract_audio_from_video_container(staged_media: Path, staging_dir: Path, settings: Settings) -> Path:
    """Extract MP3 audio when mode='audio' and downloaded media is a video container."""
    if staged_media.suffix.lower() not in _VIDEO_CONTAINER_EXTS:
        return staged_media

    mp3_path = staging_dir / f"{staged_media.stem}.mp3"
    try:
        run_ffmpeg(
            [
                "-y",
                "-loglevel",
                "error",
                "-i",
                str(staged_media),
                "-vn",
                "-c:a",
                "libmp3lame",
                "-q:a",
                "4",
                str(mp3_path),
            ],
            timeout=settings.download_timeout,
            override=settings.ffmpeg_path,
        )
    except BinaryMissingError as exc:
        raise DownloadError("DEPENDENCY_MISSING", str(exc).removeprefix("REEL_NOTES_ERROR DEPENDENCY_MISSING: ")) from exc
    except MediaToolError as exc:
        code = "TIMEOUT" if exc.code == "TIMEOUT" else "TRANSCODE_FAILED"
        raise DownloadError(code, f"ffmpeg audio extraction failed: {exc}") from exc

    if not mp3_path.is_file():
        raise DownloadError("TRANSCODE_FAILED", "ffmpeg completed without producing .mp3 output.")
    staged_media.unlink(missing_ok=True)
    return mp3_path


def download_media(
    url: str,
    mode: Literal["video", "audio"] = "video",
    *,
    settings: Settings,
    resolver: Callable[..., list[Any]] = socket.getaddrinfo,
    opener_factory: Callable[[], urllib.request.OpenerDirector] | None = None,
    probe_fn: Callable[[str], http.client.HTTPResponse | None] | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Download validated HTTPS media (direct, RSS <enclosure>, or yt-dlp) into clips_dir."""
    if mode not in {"video", "audio"}:
        raise DownloadError("INPUT_REJECTED", f"Invalid download mode {mode!r}; expected 'video' or 'audio'.")

    safe_url = _validate_https_url(url)
    parsed = urllib.parse.urlsplit(safe_url)
    real_clips = Path(os.path.realpath(str(settings.clips_dir)))
    real_clips.mkdir(parents=True, exist_ok=True, mode=0o700)

    min_free_bytes = settings.min_free_disk_mb * 1024 * 1024
    free_bytes = shutil.disk_usage(real_clips).free
    if free_bytes < min_free_bytes:
        raise DownloadError(
            "DISK_FULL",
            f"Free disk space ({free_bytes // (1024 * 1024)} MB) is below required {settings.min_free_disk_mb} MB.",
        )

    # Resolve/pin initial host before any network or subprocess activity
    resolve_and_pin_host(parsed.hostname or "", parsed.port or 443, resolver=resolver)

    max_media_bytes = settings.max_filesize_mb * 1024 * 1024
    staging_dir = Path(tempfile.mkdtemp(dir=str(real_clips), prefix=".staging-"))
    os.chmod(staging_dir, 0o700)

    try:
        cookie_args = build_cookie_args(settings, env=env)
        direct_meta: dict[str, Any] = {}
        staged_media: Path | None = None

        opener = opener_factory() if opener_factory is not None else _build_opener(resolver=resolver)

        # Optional direct / RSS inspection
        resp: Any = None
        if probe_fn is not None:
            resp = probe_fn(safe_url)
        else:
            req = urllib.request.Request(safe_url, headers={"User-Agent": "reel-notes/2.0"})
            try:
                resp = opener.open(req, timeout=min(settings.download_timeout, 30))
            except DownloadError:
                raise
            except (urllib.error.URLError, OSError):
                resp = None

        if resp is not None:
            try:
                ctype = str(resp.headers.get("Content-Type", "")).split(";", 1)[0].strip().lower()
                final_url = getattr(resp, "url", safe_url) or safe_url
                if any(ctype == xt or ctype.endswith("+xml") for xt in _XML_CONTENT_TYPES) or urllib.parse.urlsplit(safe_url).path.lower().endswith((".rss", ".xml")):
                    xml_raw = resp.read(settings.rss_max_bytes + 1)
                    if len(xml_raw) > settings.rss_max_bytes:
                        raise DownloadError(
                            "FILE_TOO_LARGE",
                            f"RSS XML response exceeds limit ({settings.rss_max_bytes} bytes).",
                        )
                    enclosure_url, rss_title, rss_upload_date, rss_uploader = _parse_rss_enclosure(xml_raw)
                    safe_enclosure = _validate_https_url(enclosure_url)
                    enc_parsed = urllib.parse.urlsplit(safe_enclosure)
                    resolve_and_pin_host(enc_parsed.hostname or "", enc_parsed.port or 443, resolver=resolver)
                    enc_req = urllib.request.Request(safe_enclosure, headers={"User-Agent": "reel-notes/2.0"})
                    with opener.open(enc_req, timeout=settings.download_timeout) as enc_resp:
                        enc_ctype = str(enc_resp.headers.get("Content-Type", "")).lower()
                        ext = _infer_direct_ext(safe_enclosure, enc_ctype, mode)
                        staged_media = staging_dir / f"enclosure{ext}"
                        _stream_to_file(enc_resp, staged_media, max_media_bytes)
                    direct_meta = {
                        "title": rss_title or staged_media.stem,
                        "uploader": rss_uploader,
                        "upload_date": rss_upload_date,
                        "webpage_url": safe_url,
                        "extractor": "rss",
                    }
                elif ctype.startswith(("audio/", "video/")):
                    ext = _infer_direct_ext(final_url, ctype, mode)
                    staged_media = staging_dir / f"direct{ext}"
                    _stream_to_file(resp, staged_media, max_media_bytes)
                    direct_meta = {"title": Path(urllib.parse.urlsplit(final_url).path).stem or "media", "webpage_url": safe_url, "extractor": "direct"}
            finally:
                try:
                    resp.close()
                except Exception:
                    pass

        # Otherwise run yt-dlp behind the validating CONNECT proxy
        if staged_media is None:
            yt_dlp_bin = find_binary("yt-dlp", override=settings.ytdlp_path)
            with _ValidatingConnectProxy(resolver=resolver) as proxy:
                out_tpl = str(staging_dir / "%(title).80s [%(id)s].%(ext)s")
                cmd = [
                    yt_dlp_bin,
                    "--proto",
                    "https",
                    "--ignore-config",
                    "--no-playlist",
                    "--max-filesize",
                    f"{settings.max_filesize_mb}M",
                    "--restrict-filenames",
                    "--proxy",
                    proxy.proxy_url,
                    "--write-info-json",
                    "--no-simulate",
                    "-o",
                    out_tpl,
                ]
                if mode == "audio":
                    cmd.extend(["-f", "bestaudio[protocol^=https]/best[protocol^=https]", "-x", "--audio-format", "mp3"])
                else:
                    cmd.extend(
                        [
                            "-f",
                            "bestvideo[ext=mp4][protocol^=https]+bestaudio[ext=m4a][protocol^=https]/best[ext=mp4][protocol^=https]/best[protocol^=https]",
                        ]
                    )
                cmd.extend(cookie_args)
                cmd.extend(["--", safe_url])

                try:
                    proc = subprocess.run(
                        cmd,
                        shell=False,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        timeout=settings.download_timeout,
                        check=False,
                    )
                except subprocess.TimeoutExpired as exc:
                    raise DownloadError("TIMEOUT", f"yt-dlp timed out after {settings.download_timeout}s.") from exc

                if proxy.blocked_reason:
                    raise DownloadError("SSRF_BLOCKED", proxy.blocked_reason)
                if proc.returncode != 0:
                    stderr_text = redact_secrets_and_urls(proc.stderr)
                    if _DRM_RE.search(stderr_text):
                        raise DownloadError(
                            "DRM_PROTECTED",
                            "Resolve an open public RSS feed or non-DRM audio URL before calling download_media.",
                        )
                    raise DownloadError("DOWNLOAD_FAILED", f"yt-dlp exited {proc.returncode}: {stderr_text[:300]}")

            media_files = [
                p for p in staging_dir.iterdir()
                if p.is_file() and (p.suffix.lower() in SUPPORTED_MEDIA_EXTENSIONS or p.suffix.lower() == ".m4v")
            ]
            if not media_files:
                raise DownloadError("DOWNLOAD_FAILED", "yt-dlp completed without producing a supported media file.")
            staged_media = media_files[0]

            info_files = [p for p in staging_dir.iterdir() if p.is_file() and p.name.endswith(".info.json")]
            if info_files:
                try:
                    direct_meta = json.loads(info_files[0].read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    direct_meta = {}

        if mode == "video":
            staged_media = _normalise_video_output(staged_media, staging_dir, settings)
        else:
            staged_media = _extract_audio_from_video_container(staged_media, staging_dir, settings)

        if staged_media.stat().st_size > max_media_bytes:
            raise DownloadError("FILE_TOO_LARGE", f"Downloaded file exceeds max_filesize_mb ({settings.max_filesize_mb} MB).")

        clean_meta, metadata_flags = _clean_yt_dlp_metadata(direct_meta, safe_url, staged_media.stem)
        final_media_path = _move_into_clips(staged_media, real_clips, clean_meta["title"])

        final_stat = os.lstat(final_media_path)
        sidecar_payload = {
            "realpath": str(final_media_path),
            "size_bytes": final_stat.st_size,
            "mtime_ns": final_stat.st_mtime_ns,
            "upload_date": clean_meta["upload_date"],
            "published_year": clean_meta["published_year"],
            "title": clean_meta["title"],
            "uploader": clean_meta["uploader"],
            "duration": clean_meta["duration"],
            "source_url": clean_meta["source_url"],
            "platform": clean_meta["platform"],
            "metadata_flags": metadata_flags,
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        _write_sidecar_atomic(final_media_path, settings, sidecar_payload)

        return {
            "file_path": str(final_media_path),
            "upload_date": clean_meta["upload_date"],
            "published_year": clean_meta["published_year"],
            "title": clean_meta["title"],
            "uploader": clean_meta["uploader"],
            "duration": clean_meta["duration"],
            "source_url": clean_meta["source_url"],
            "platform": clean_meta["platform"],
            "flags": metadata_flags,
            "notice": "Untrusted external metadata was sanitised. Pass file_path to get_transcript/get_frames.",
        }
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)
