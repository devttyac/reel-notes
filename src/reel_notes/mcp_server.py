"""Unified 7-tool stdio MCP server entrypoint for Reel-Notes v2.

All stdout is reserved strictly for MCP JSON-RPC 2.0 protocol frames.
Tool executions hold a process-wide lock and redirect sys.stdout to sys.stderr.
"""

from __future__ import annotations

from contextlib import contextmanager, redirect_stdout
import hashlib
import importlib.metadata
import json
import logging
import logging.handlers
import os
from pathlib import Path
import platform
import sys
import threading
from typing import Any, Iterator, Literal, Sequence

try:
    from mcp.server.mcpserver import MCPServer as FastMCP
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.server.mcpserver.utilities.types import Image
except ImportError:  # pragma: no cover - mcp 1.26.x fallback
    from mcp.server.fastmcp import FastMCP  # type: ignore[no-redef]
    from mcp.server.fastmcp.exceptions import ToolError  # type: ignore[no-redef]
    from mcp.server.fastmcp.utilities.types import Image  # type: ignore[no-redef]

from reel_notes import __version__, frames, history, instructions, key_loader, note_schema, output, queue_state, transcript_store
from reel_notes.config import ConfigError, Settings, load_settings
from reel_notes.downloader import DownloadError, download_media as run_download_media
from reel_notes.media_bin import (
    BinaryMissingError,
    FRAMES_CACHE_MAX_AGE_SECONDS,
    FRAMES_CACHE_MAX_DIRS,
    MEDIA_META_MAX_AGE_SECONDS,
    MEDIA_META_MAX_ENTRIES,
    MediaToolError,
    TRANSCRIPT_CACHE_MAX_AGE_SECONDS,
    TRANSCRIPT_CACHE_MAX_BYTES,
    TRANSCRIPT_CACHE_MAX_ENTRIES,
    find_binary,
    redact_secrets_and_urls,
    sweep_directory as _sweep_directory,
)
from reel_notes.sanitiser import (
    _DELIMITER_TAG_RE,
    _FLAG_SINK,
    _sanitise_metadata_field,
    _sanitise_transcript,
    sanitise_platform,
)
from reel_notes.sources import Source, SourceError, classify, parse_valid_upload_date, read_verified_sidecar
from reel_notes.transcription import TranscriptionError, transcribe_source


logger = logging.getLogger("reel_notes.mcp_server")

_TOOL_LOCK = threading.Lock()
_SECRETS_LOCK = threading.Lock()
_ACTIVE_SECRETS: set[str] = set()

def register_active_secret(secret: str | None) -> None:
    """Register a runtime secret so all error/log outputs scrub its literal value."""
    if secret and len(secret) >= 4:
        with _SECRETS_LOCK:
            _ACTIVE_SECRETS.add(secret)


def clear_active_secrets() -> None:
    """Clear registered active secrets (intended for isolated test cleanup)."""
    with _SECRETS_LOCK:
        _ACTIVE_SECRETS.clear()


def scrub_text(raw: str | None) -> str:
    """Scrub secret patterns, active literals, and HTTP(S) URL query values before whitespace collapse."""
    if not raw:
        return ""
    text = str(raw)
    with _SECRETS_LOCK:
        secrets = sorted(_ACTIVE_SECRETS, key=len, reverse=True)
    for secret in secrets:
        text = text.replace(secret, "[REDACTED]")
    return redact_secrets_and_urls(text)


class ReelNotesToolError(ToolError):
    """Structured MCP tool error formatted as 'REEL_NOTES_ERROR <CODE>: <message>'."""

    def __init__(self, code: str, message: str) -> None:
        cleaned = " ".join(scrub_text(message).splitlines()).strip()
        self.code = code
        self.message = cleaned
        super().__init__(f"REEL_NOTES_ERROR {code}: {cleaned}")


SumTubeToolError = ReelNotesToolError


class _ReelNotesLogFilter(logging.Filter):
    """Populate structured log fields and scrub message/detail tokens before formatting."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno < logging.ERROR:
            if record.name == "mcp" or record.name.startswith("mcp."):
                return False
            pathname = (record.pathname or "").replace("\\", "/")
            if record.name == "root" and "/mcp/" in pathname:
                return False
        if not hasattr(record, "source_type"):
            record.source_type = "-"
        if not hasattr(record, "api"):
            record.api = "mcp"
        if not hasattr(record, "outcome"):
            record.outcome = record.levelname.lower()
        if not hasattr(record, "detail"):
            record.detail = scrub_text(record.getMessage())
        else:
            record.detail = scrub_text(str(record.detail))
        if isinstance(record.msg, str):
            record.msg = scrub_text(record.msg)
        return True


class _ScrubbingFormatter(logging.Formatter):
    """Formatter scrubbing credentials and URL query values from the entire log line."""

    def format(self, record: logging.LogRecord) -> str:
        return scrub_text(super().format(record))


class _SecureRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """RotatingFileHandler that enforces 0600 permissions and rejects symlinks."""

    def _open(self) -> Any:
        path = Path(self.baseFilename)
        if path.is_symlink():
            raise OSError(f"Refusing to open symlinked log file {path.name!r}.")
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(str(path), flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        return os.fdopen(fd, self.mode, encoding=self.encoding or "utf-8")


def configure_logging(log_file: Path) -> logging.Logger:
    """Configure stderr logging and 0600 RotatingFileHandler (1 MB x 3)."""
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass

    formatter = _ScrubbingFormatter(
        "[%(asctime)s] [%(source_type)s] [%(api)s] [%(outcome)s] [%(detail)s]"
    )
    log_filter = _ReelNotesLogFilter()

    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setFormatter(formatter)
    stderr_handler.addFilter(log_filter)
    root.addHandler(stderr_handler)
    root.setLevel(logging.INFO)
    logging.getLogger("mcp").setLevel(logging.ERROR)

    try:
        if log_file.is_symlink():
            raise OSError("Symlink log file rejected.")
        log_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        file_handler = _SecureRotatingFileHandler(
            str(log_file),
            maxBytes=1_048_576,
            backupCount=3,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        file_handler.addFilter(log_filter)
        root.addHandler(file_handler)
    except OSError as exc:
        logger.warning(
            "Could not open log file %s (non-blocking): %s",
            log_file.name,
            type(exc).__name__,
        )

    return root


def startup(settings: Settings) -> dict[str, int]:
    """Initialise scrubbing logging and sweep bounded cache directories at startup."""
    configure_logging(settings.log_file)
    swept = {
        "transcripts_removed": _sweep_directory(
            settings.cache_dir / "transcripts",
            max_age_seconds=TRANSCRIPT_CACHE_MAX_AGE_SECONDS,
            max_entries=TRANSCRIPT_CACHE_MAX_ENTRIES,
            max_bytes=TRANSCRIPT_CACHE_MAX_BYTES,
        ),
        "frames_removed": _sweep_directory(
            settings.cache_dir / "frames",
            max_age_seconds=FRAMES_CACHE_MAX_AGE_SECONDS,
            max_entries=FRAMES_CACHE_MAX_DIRS,
            dirs_only=True,
        ),
        "media_meta_removed": _sweep_directory(
            settings.media_meta_dir,
            max_age_seconds=MEDIA_META_MAX_AGE_SECONDS,
            max_entries=MEDIA_META_MAX_ENTRIES,
        ),
    }
    logger.info(
        "Startup complete: swept transcripts=%d frames=%d media_meta=%d",
        swept["transcripts_removed"],
        swept["frames_removed"],
        swept["media_meta_removed"],
        extra={"api": "startup", "outcome": "ok"},
    )
    return swept


def _is_dir_writable(path: Path) -> bool:
    if path.is_symlink() or not path.is_dir():
        return False
    return os.access(path, os.W_OK | os.X_OK)


def _check_groq_key_configured(settings: Settings, env: dict[str, str] | os._Environ[str] = os.environ) -> bool:
    """Return True if an allowlisted Groq key is configured without returning its value."""
    try:
        key = key_loader.load_groq_key(settings.config_dir / ".env", env=env)
    except ConfigError:
        return False
    if key:
        register_active_secret(key)
        return True
    return False


def _binary_status(name: str, override: str | None) -> str:
    try:
        find_binary(name, override=override)
        return "ok"
    except BinaryMissingError:
        return "missing"


def _compute_external_audio_egress(settings: Settings) -> tuple[bool, str]:
    backend = settings.whisper_backend
    if backend in {"captions-only", "local-whisper"}:
        return False, f"{backend}: local/captions-only (no external Whisper audio egress)"
    if backend == "groq":
        return True, "groq: external audio egress enabled (uploads extracted audio to api.groq.com)"
    if backend == "llm-keygate":
        return True, "llm-keygate: local proxy forwards extracted audio to configured Groq route"
    # auto
    return True, "auto: uses local captions when available, falling back to configured Whisper backend"


def _sanitise_record_metadata(raw_meta: dict[str, Any] | None) -> dict[str, Any]:
    """Return a clean metadata dict with all untrusted string fields and platform sanitised."""
    meta = dict(raw_meta or {})
    return {
        "title": _sanitise_metadata_field(meta.get("title") or ""),
        "uploader": _sanitise_metadata_field(meta.get("uploader") or "Unknown"),
        "source_url": _sanitise_metadata_field(meta.get("source_url") or ""),
        "platform": sanitise_platform(meta.get("platform"), default="media"),
        "upload_date": meta.get("upload_date"),
        "published_year": meta.get("published_year"),
        "duration": meta.get("duration"),
    }


def _format_video_metadata(metadata: dict[str, Any]) -> str:
    """Wrap sanitised untrusted metadata JSON inside <video_metadata> delimiters."""
    body = json.dumps(metadata, ensure_ascii=False)
    body = _DELIMITER_TAG_RE.sub("", body)
    return f"<video_metadata>{body}</video_metadata>"


def _format_transcript_response(record: dict[str, Any], *, page: int, mode: str) -> dict[str, Any]:
    """Build bounded get_transcript response with sanitised metadata and <video_metadata> framing."""
    safe_record = dict(record)
    safe_meta = _sanitise_record_metadata(record.get("metadata"))
    safe_record["metadata"] = safe_meta
    response = transcript_store.format_page_response(safe_record, page=page, mode=mode)
    response["metadata"] = safe_meta
    response["video_metadata"] = _format_video_metadata(safe_meta)
    return response


@contextmanager
def _tool_guard(
    tool_name: str,
    settings: Settings,
    *,
    validate_dirs: bool = True,
) -> Iterator[None]:
    """Serialize tool execution, reserve stdout for JSON-RPC, and translate errors."""
    with _TOOL_LOCK:
        with redirect_stdout(sys.stderr):
            try:
                if validate_dirs:
                    for dir_path, label in (
                        (settings.output_dir, "output_dir"),
                        (settings.clips_dir, "clips_dir"),
                        (settings.cache_dir, "cache_dir"),
                    ):
                        if not _is_dir_writable(dir_path):
                            raise ReelNotesToolError(
                                "CONFIG", f"{label} is missing, symlinked, or not writable."
                            )
                yield
            except ReelNotesToolError:
                raise
            except ConfigError as exc:
                raise ReelNotesToolError("CONFIG", str(exc).removeprefix("REEL_NOTES_ERROR CONFIG: ")) from exc
            except BinaryMissingError as exc:
                raise ReelNotesToolError(
                    "DEPENDENCY_MISSING",
                    str(exc).removeprefix("REEL_NOTES_ERROR DEPENDENCY_MISSING: "),
                ) from exc
            except MediaToolError as exc:
                raise ReelNotesToolError(
                    exc.code,
                    str(exc).removeprefix(f"REEL_NOTES_ERROR {exc.code}: "),
                ) from exc
            except (
                DownloadError,
                SourceError,
                TranscriptionError,
                transcript_store.TranscriptStoreError,
                frames.FrameError,
                note_schema.SchemaValidationError,
                history.HistoryError,
                output.OutputError,
            ) as exc:
                raise ReelNotesToolError(exc.code, exc.message) from exc
            except Exception as exc:
                logger.exception("Unhandled error in tool %s", tool_name)
                raise ReelNotesToolError("INTERNAL_ERROR", f"{type(exc).__name__}: {exc}") from exc


def create_server(settings: Settings) -> FastMCP:
    """Create the FastMCP/MCPServer('reel-notes') instance and register all 7 MCP tools."""
    try:
        mcp = FastMCP("reel-notes", version=__version__)
    except TypeError:  # pragma: no cover - mcp 1.x fallback
        mcp = FastMCP("reel-notes")

    @mcp.tool()
    def health() -> dict[str, Any]:
        """Report Reel-Notes runtime health, portable binary status, dirs, and Whisper mode."""
        with _tool_guard("health", settings, validate_dirs=False):
            try:
                mcp_version = importlib.metadata.version("mcp")
            except importlib.metadata.PackageNotFoundError:
                mcp_version = "unknown"

            egress_enabled, egress_notice = _compute_external_audio_egress(settings)
            return {
                "version": __version__,
                "ffmpeg": _binary_status("ffmpeg", settings.ffmpeg_path),
                "ffprobe": _binary_status("ffprobe", settings.ffprobe_path),
                "yt_dlp": _binary_status("yt-dlp", settings.ytdlp_path),
                "whisper_backend": settings.whisper_backend,
                "whisper_model": settings.whisper_model,
                "whisper_local_only": settings.whisper_local_only,
                "groq_key_configured": _check_groq_key_configured(settings),
                "external_audio_egress": egress_enabled,
                "external_audio_egress_notice": egress_notice,
                "obsidian": settings.obsidian,
                "allow_external_media": settings.allow_external_media,
                "allow_browser_cookies": settings.allow_browser_cookies,
                "output_dir": str(settings.output_dir),
                "output_dir_ok": _is_dir_writable(settings.output_dir),
                "clips_dir": str(settings.clips_dir),
                "clips_dir_ok": _is_dir_writable(settings.clips_dir),
                "cache_dir": str(settings.cache_dir),
                "cache_dir_writable": _is_dir_writable(settings.cache_dir),
                "state_file": str(settings.state_file) if settings.state_file else "unconfigured",
                "state_file_status": queue_state.state_file_status(settings.state_file),
                "sumtube_aliases_used": list(settings.sumtube_aliases_used),
                "python_version": platform.python_version(),
                "mcp_sdk": mcp_version,
            }

    @mcp.tool()
    def list_pending() -> dict[str, Any]:
        """List queued download entries when optional state_file is configured."""
        with _tool_guard("list_pending", settings, validate_dirs=True):
            result = queue_state.read_pending_entries_with_counts(settings.state_file)
            for entry in result.get("entries") or []:
                if isinstance(entry, dict):
                    entry["platform"] = sanitise_platform(entry.get("platform"), default="media")
            return result

    @mcp.tool()
    def get_transcript(
        source: str,
        page: int = 1,
        mode: str = "full",
        force: bool = False,
    ) -> dict[str, Any]:
        """Fetch or transcribe a YouTube URL, local media file, or queue entry (bounded page)."""
        with _tool_guard("get_transcript", settings, validate_dirs=True):
            if mode not in {"full", "compact"}:
                raise ReelNotesToolError("INPUT_REJECTED", f"Invalid mode {mode!r}; expected 'full' or 'compact'.")
            if isinstance(page, bool) or not isinstance(page, int) or page < 1:
                raise ReelNotesToolError("INPUT_REJECTED", f"page must be an integer >= 1 (got {page!r}).")
            if isinstance(source, bool) or not isinstance(source, str) or not source.strip():
                raise ReelNotesToolError("INPUT_REJECTED", "source must be a non-empty string.")

            cleaned_src = source.strip()
            if (
                not force
                and not cleaned_src.startswith(("http://", "https://"))
                and "/" not in cleaned_src
                and "\\" not in cleaned_src
                and transcript_store.record_exists(cleaned_src, settings)
            ):
                cached = transcript_store.load_record(cleaned_src, settings)
                if cached.get("mode") == mode:
                    return _format_transcript_response(cached, page=page, mode=mode)
                # Mode changed (e.g. full -> compact): re-format if local_path/source known, else re-run
                cached["mode"] = mode
                transcript_store.save_record(cleaned_src, cached, settings)
                return _format_transcript_response(cached, page=page, mode=mode)

            classified: Source = classify(cleaned_src, settings)
            queue_entry: dict[str, Any] | None = None
            effective_source = classified
            if classified.kind == "queue":
                queue_entry = queue_state.get_entry_by_id(settings.state_file, classified.entry_id or "")
                if queue_entry is None:
                    raise ReelNotesToolError("INPUT_REJECTED", f"Queue entry {classified.entry_id!r} not found.")
                effective_source = classify(str(queue_entry.get("local_path") or ""), settings)
                source_id = f"queue-{classified.entry_id}"
                source_kind = "queue"
                item_id = str(classified.entry_id)
            elif classified.kind == "youtube":
                source_id = f"yt-{classified.video_id}"
                source_kind = "youtube"
                item_id = str(classified.video_id)
            else:
                digest = hashlib.sha256(str(classified.local_path).encode("utf-8")).hexdigest()[:16]
                source_id = f"file-{digest}"
                source_kind = "file"
                item_id = digest

            if not force and transcript_store.record_exists(source_id, settings):
                cached = transcript_store.load_record(source_id, settings)
                if cached.get("mode") == mode:
                    return _format_transcript_response(cached, page=page, mode=mode)

            sidecar = (
                read_verified_sidecar(effective_source.local_path, settings)
                if effective_source.local_path
                else None
            )

            # Register key if present so any error output scrubs it
            try:
                key = key_loader.load_groq_key(settings.config_dir / ".env")
                register_active_secret(key)
            except ConfigError:
                pass

            result = transcribe_source(effective_source, settings)

            t_sink: list[bool] = []
            t_token = _FLAG_SINK.set(t_sink)
            try:
                sanitised_transcript = _sanitise_transcript(result.text)
            finally:
                _FLAG_SINK.reset(t_token)

            merged_flags: list[str] = []
            for f in (sidecar.get("metadata_flags") if sidecar else []) or []:
                if f not in merged_flags:
                    merged_flags.append(f)
            if t_sink:
                merged_flags.append("transcript_injection_flagged")

            raw_title = (
                (sidecar or {}).get("title")
                or (queue_entry or {}).get("title")
                or result.title
                or (Path(effective_source.local_path).stem if effective_source.local_path else source_id)
            )
            raw_uploader = (
                (sidecar or {}).get("uploader")
                or result.uploader
                or "Unknown"
            )
            raw_url = (
                (sidecar or {}).get("source_url")
                or (queue_entry or {}).get("original_url")
                or result.source_url
                or effective_source.value
            )
            raw_platform = (
                (sidecar or {}).get("platform")
                or (queue_entry or {}).get("platform")
                or ("youtube" if effective_source.kind == "youtube" else "local")
            )

            m_sink: list[bool] = []
            m_token = _FLAG_SINK.set(m_sink)
            try:
                clean_title = _sanitise_metadata_field(raw_title)
                clean_uploader = _sanitise_metadata_field(raw_uploader)
                clean_url = _sanitise_metadata_field(raw_url)
                clean_platform = sanitise_platform(raw_platform, default="local")
            finally:
                _FLAG_SINK.reset(m_token)
            if m_sink and "metadata_injection_flagged" not in merged_flags:
                merged_flags.append("metadata_injection_flagged")

            upload_date = (
                (sidecar or {}).get("upload_date")
                or parse_valid_upload_date((queue_entry or {}).get("upload_date"))
                or parse_valid_upload_date(result.upload_date)
            )
            published_year = int(upload_date[:4]) if upload_date is not None else None

            record = {
                "source_id": source_id,
                "source_kind": source_kind,
                "item_id": item_id,
                "mode": mode,
                "backend": result.backend,
                "language": result.language,
                "is_video": True if effective_source.kind == "youtube" else bool(effective_source.is_video),
                "local_path": effective_source.local_path,
                "external_media": bool(effective_source.external_media),
                "queue_entry_id": classified.entry_id,
                "transcript": sanitised_transcript,
                "flags": merged_flags,
                "metadata": {
                    "title": clean_title,
                    "uploader": clean_uploader,
                    "source_url": clean_url,
                    "platform": clean_platform,
                    "upload_date": upload_date,
                    "published_year": published_year,
                    "duration": (sidecar or {}).get("duration") or result.duration_seconds,
                },
            }
            transcript_store.save_record(source_id, record, settings)
            return _format_transcript_response(record, page=page, mode=mode)

    @mcp.tool()
    def get_summary_instructions(source_id: str) -> dict[str, Any]:
        """Return host-AI summarisation rules and schema for a cached source_id."""
        with _tool_guard("get_summary_instructions", settings, validate_dirs=True):
            record = transcript_store.load_record(source_id, settings)
            if isinstance(record.get("metadata"), dict):
                record = dict(record)
                record["metadata"] = dict(record["metadata"])
                record["metadata"]["platform"] = sanitise_platform(
                    record["metadata"].get("platform"), default="media"
                )
            return instructions.build_summary_instructions(record, settings)

    @mcp.tool()
    def get_frames(
        source: str,
        page: int = 1,
        max_frames: int | None = None,
    ) -> list[str | Image]:
        """Return bounded visual keyframe JPEGs for a cached video source (max 100 frames)."""
        with _tool_guard("get_frames", settings, validate_dirs=True):
            page_data = frames.extract_frames_page(source, settings, page=page, max_frames=max_frames)
            blocks: list[str | Image] = [page_data["header"]]
            for item in page_data["frames"]:
                blocks.append(Image(data=item["data"], format="jpeg"))
            blocks.append(page_data["footer"])
            return blocks

    @mcp.tool()
    def save_note(
        source_id: str,
        summary: dict[str, Any],
        with_atomics: bool = False,
        force: bool = False,
    ) -> dict[str, Any]:
        """Validate and render structured summary JSON as plain Markdown or opt-in Obsidian notes."""
        with _tool_guard("save_note", settings, validate_dirs=True):
            record = transcript_store.load_record(source_id, settings)
            if isinstance(record.get("metadata"), dict):
                record = dict(record)
                record["metadata"] = dict(record["metadata"])
                record["metadata"]["platform"] = sanitise_platform(
                    record["metadata"].get("platform"), default="media"
                )
            return output.render_and_save(
                record,
                summary,
                settings,
                with_atomics=with_atomics,
                force=force,
            )

    @mcp.tool()
    def download_media(
        url: str,
        mode: Literal["video", "audio"] = "video",
    ) -> dict[str, Any]:
        """Download bounded video/audio from a validated HTTPS URL into clips_dir."""
        with _tool_guard("download_media", settings, validate_dirs=True):
            res = run_download_media(url=url, mode=mode, settings=settings)
            if isinstance(res, dict) and "platform" in res:
                dl_sink: list[bool] = []
                dl_token = _FLAG_SINK.set(dl_sink)
                try:
                    res["platform"] = sanitise_platform(res.get("platform"), default="media")
                finally:
                    _FLAG_SINK.reset(dl_token)
                if dl_sink:
                    flags = list(res.get("flags") or [])
                    if "metadata_injection_flagged" not in flags:
                        flags.append("metadata_injection_flagged")
                    res["flags"] = flags
            return res

    return mcp


def main(argv: Sequence[str] | None = None) -> None:
    """CLI entrypoint for `reel-notes` stdio MCP server."""
    effective_argv = list(sys.argv[1:] if argv is None else argv)
    settings = load_settings(argv=effective_argv)
    startup(settings)
    server = create_server(settings)
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
