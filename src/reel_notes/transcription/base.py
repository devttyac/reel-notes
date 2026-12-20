"""Shared transcription protocol, bounded audio extraction, and stdlib multipart HTTP helper."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import secrets
from typing import Any, Mapping, Protocol
import urllib.error
import urllib.request

from reel_notes.config import Settings
from reel_notes.media_bin import (
    BinaryMissingError,
    MediaToolError,
    redact_secrets_and_urls,
    run_ffmpeg,
    run_ffprobe,
)
from reel_notes.sources import Source


TRANSCRIPTION_TIMEOUT = 120
MAX_GROQ_BYTES = 25 * 1024 * 1024  # 25 MB upload limit
MAX_GROQ_SECONDS = 7200  # 2 hour duration ceiling

ALLOWLISTED_WHISPER_MODELS: frozenset[str] = frozenset(
    {
        "tiny",
        "tiny.en",
        "base",
        "base.en",
        "small",
        "small.en",
        "medium",
        "medium.en",
        "large-v2",
        "large-v3",
        "large-v3-turbo",
        "distil-large-v3",
        "whisper-large-v3-turbo",
    }
)


class TranscriptionError(RuntimeError):
    """Fail-closed transcription error with scrubbed message and REEL_NOTES_ERROR code."""

    def __init__(self, code: str, message: str) -> None:
        cleaned = " ".join(redact_secrets_and_urls(message).splitlines()).strip()
        self.code = code
        self.message = cleaned
        super().__init__(f"REEL_NOTES_ERROR {code}: {cleaned}")


@dataclass(slots=True)
class TranscriptResult:
    """Normalised transcript payload returned by any TranscriptionBackend."""

    text: str
    segments: list[dict[str, Any]] = field(default_factory=list)
    language: str = "en"
    backend: str = "captions"
    duration_seconds: float | None = None
    title: str | None = None
    uploader: str | None = None
    upload_date: str | None = None
    source_url: str | None = None


class TranscriptionBackend(Protocol):
    """Strategy interface implemented by all 4 transcription backends."""

    name: str

    def transcribe(
        self,
        source: Source,
        settings: Settings,
        *,
        env: Mapping[str, str] | None = None,
    ) -> TranscriptResult:
        """Transcribe *source* or raise TranscriptionError."""
        ...


def format_timestamp(seconds: float) -> str:
    """Format seconds as MM:SS or H:MM:SS."""
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def format_segments(segments: list[dict[str, Any]]) -> str:
    """Render timestamped transcript segments into readable lines."""
    lines: list[str] = []
    for seg in segments:
        start = float(seg.get("start", 0.0) or 0.0)
        text = str(seg.get("text") or "").replace("\r\n", " ").replace("\r", " ").replace("\n", " ").strip()
        if text:
            lines.append(f"[{format_timestamp(start)}] {text}")
    return "\n".join(lines)


def probe_media_duration(
    media_path: Path,
    settings: Settings,
    *,
    max_seconds: int | None = None,
) -> float | None:
    """Probe media duration via ffprobe; enforce max_seconds when specified."""
    try:
        proc = run_ffprobe(
            [
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(media_path),
            ],
            timeout=30,
            override=settings.ffprobe_path,
        )
    except BinaryMissingError as exc:
        raise TranscriptionError("DEPENDENCY_MISSING", str(exc).removeprefix("REEL_NOTES_ERROR DEPENDENCY_MISSING: ")) from exc
    except MediaToolError as exc:
        raise TranscriptionError("TRANSCRIPTION_FAILED", f"ffprobe failed: {exc}") from exc

    raw = (proc.stdout or "").strip()
    if not raw or raw == "N/A":
        return None
    try:
        duration = float(raw)
    except ValueError:
        return None
    if max_seconds is not None and duration > max_seconds:
        raise TranscriptionError(
            "TOO_LARGE",
            f"Media duration ({int(duration)}s) exceeds Whisper upload ceiling ({max_seconds}s).",
        )
    return duration


def extract_audio_for_whisper(
    media_path: Path,
    tmp_dir: Path,
    settings: Settings,
    *,
    max_bytes: int | None = None,
    max_seconds: int | None = None,
) -> tuple[Path, float | None]:
    """Extract mono 16kHz MP3 via bounded 120s ffmpeg and enforce optional upload ceilings."""
    duration = probe_media_duration(media_path, settings, max_seconds=max_seconds)
    out_mp3 = tmp_dir / "audio.mp3"
    try:
        run_ffmpeg(
            [
                "-y",
                "-i",
                str(media_path),
                "-vn",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-b:a",
                "48k",
                str(out_mp3),
            ],
            timeout=TRANSCRIPTION_TIMEOUT,
            override=settings.ffmpeg_path,
        )
    except BinaryMissingError as exc:
        raise TranscriptionError("DEPENDENCY_MISSING", str(exc).removeprefix("REEL_NOTES_ERROR DEPENDENCY_MISSING: ")) from exc
    except MediaToolError as exc:
        code = "TIMEOUT" if exc.code == "TIMEOUT" else "TRANSCRIPTION_FAILED"
        raise TranscriptionError(code, f"ffmpeg audio extraction failed: {exc}") from exc

    if not out_mp3.is_file():
        raise TranscriptionError("TRANSCRIPTION_FAILED", "ffmpeg produced no audio file.")
    size = out_mp3.stat().st_size
    if max_bytes is not None and size > max_bytes:
        raise TranscriptionError(
            "TOO_LARGE",
            f"Extracted audio ({size} bytes) exceeds 25 MB Whisper upload limit ({max_bytes} bytes).",
        )
    return out_mp3, duration


def post_multipart_transcription(
    url: str,
    audio_path: Path,
    *,
    model: str,
    api_key: str | None = None,
    timeout: int = TRANSCRIPTION_TIMEOUT,
    bypass_proxies: bool = False,
    is_keygate: bool = False,
    max_bytes: int | None = MAX_GROQ_BYTES,
    opener: urllib.request.OpenerDirector | None = None,
) -> dict[str, Any]:
    """Post multipart/form-data audio file to Groq-compatible endpoint with 120s timeout."""
    audio_bytes = audio_path.read_bytes()
    if max_bytes is not None and len(audio_bytes) > max_bytes:
        raise TranscriptionError(
            "TOO_LARGE",
            f"Audio upload ({len(audio_bytes)} bytes) exceeds 25 MB Whisper limit.",
        )

    boundary = f"----ReelNotesBoundary{secrets.token_hex(12)}"
    crlf = b"\r\n"
    safe_name = os.path.basename(audio_path.name) or "audio.mp3"
    parts = [
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"model\"\r\n\r\n{model}\r\n".encode("utf-8"),
        (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"response_format\"\r\n\r\n"
            "verbose_json\r\n"
        ).encode("utf-8"),
        (
            f"--{boundary}\r\n"
            f"Content-Disposition: form-data; name=\"file\"; filename=\"{safe_name}\"\r\n"
            f"Content-Type: audio/mpeg\r\n\r\n"
        ).encode("utf-8"),
        audio_bytes,
        crlf,
        f"--{boundary}--\r\n".encode("utf-8"),
    ]
    body = b"".join(parts)

    headers = {
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "User-Agent": "reel-notes/2.0",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    effective_opener = opener
    if effective_opener is None:
        effective_opener = (
            urllib.request.build_opener(urllib.request.ProxyHandler({}))
            if bypass_proxies
            else urllib.request.build_opener()
        )

    def _scrub_secret(msg: str) -> str:
        return msg.replace(api_key, "[REDACTED]") if api_key else msg

    try:
        with effective_opener.open(req, timeout=timeout) as resp:
            raw = resp.read(16 * 1024 * 1024 + 1)
            if len(raw) > 16 * 1024 * 1024:
                raise TranscriptionError("TRANSCRIPTION_FAILED", "Transcription response exceeded 16 MB.")
            payload = json.loads(raw.decode("utf-8"))
    except TranscriptionError:
        raise
    except TimeoutError as exc:
        raise TranscriptionError("TIMEOUT", f"Transcription HTTP request timed out after {timeout}s.") from exc
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read(512).decode("utf-8", errors="replace")
        except Exception:
            pass
        detail = _scrub_secret(f"HTTP {exc.code}: {err_body[:200]}")
        if exc.code == 413:
            raise TranscriptionError("TOO_LARGE", detail) from exc
        if exc.code == 429:
            raise TranscriptionError("GROQ_QUOTA", detail) from exc
        if exc.code == 503 and is_keygate:
            raise TranscriptionError("KEY_MISSING", detail) from exc
        raise TranscriptionError("TRANSCRIPTION_FAILED", detail) from exc
    except (urllib.error.URLError, OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        detail = _scrub_secret(f"{type(exc).__name__}: {exc}")
        if "timed out" in detail.lower():
            raise TranscriptionError("TIMEOUT", f"Transcription HTTP request timed out after {timeout}s.") from exc
        if is_keygate and isinstance(exc, (urllib.error.URLError, OSError)):
            raise TranscriptionError("PROXY_UNREACHABLE", f"llm-keygate proxy unreachable: {detail}") from exc
        raise TranscriptionError("TRANSCRIPTION_FAILED", detail) from exc

    if not isinstance(payload, dict):
        raise TranscriptionError("TRANSCRIPTION_FAILED", "Invalid JSON payload from transcription endpoint.")
    return payload
