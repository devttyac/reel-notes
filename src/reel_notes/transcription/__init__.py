"""Transcription backend strategy selector and fallback orchestration."""

from __future__ import annotations

import importlib.util
import sys
from typing import Mapping

from reel_notes.config import Settings
from reel_notes.key_loader import check_keygate_groq_status, load_groq_key
from reel_notes.sources import Source
from reel_notes.transcription.base import (
    ALLOWLISTED_WHISPER_MODELS,
    MAX_GROQ_BYTES,
    MAX_GROQ_SECONDS,
    TRANSCRIPTION_TIMEOUT,
    TranscriptResult,
    TranscriptionBackend,
    TranscriptionError,
)
from reel_notes.transcription.captions import CaptionsBackend
from reel_notes.transcription.groq_direct import GroqDirectBackend
from reel_notes.transcription.keygate import KeygateBackend
from reel_notes.transcription.local_whisper import LocalWhisperBackend


__all__ = [
    "ALLOWLISTED_WHISPER_MODELS",
    "MAX_GROQ_BYTES",
    "MAX_GROQ_SECONDS",
    "TRANSCRIPTION_TIMEOUT",
    "CaptionsBackend",
    "GroqDirectBackend",
    "KeygateBackend",
    "LocalWhisperBackend",
    "TranscriptResult",
    "TranscriptionBackend",
    "TranscriptionError",
    "get_backend",
    "transcribe_source",
]


def _is_local_whisper_available() -> bool:
    """Return True iff faster_whisper is importable or explicitly stubbed in sys.modules."""
    if "faster_whisper" in sys.modules:
        return sys.modules["faster_whisper"] is not None
    try:
        return importlib.util.find_spec("faster_whisper") is not None
    except (ImportError, ValueError):
        return False


def get_backend(
    settings: Settings,
    *,
    env: Mapping[str, str] | None = None,
) -> TranscriptionBackend:
    """Select concrete TranscriptionBackend for configured settings."""
    mode = settings.whisper_backend
    if mode == "captions-only":
        return CaptionsBackend()
    if mode == "llm-keygate":
        return KeygateBackend()
    if mode == "groq":
        return GroqDirectBackend()
    if mode == "local-whisper":
        return LocalWhisperBackend()

    # auto mode: prefer local keygate if reachable, else direct Groq if key configured, else local-whisper
    try:
        if check_keygate_groq_status(settings.keygate_url) == "present":
            return KeygateBackend()
    except ValueError:
        pass
    try:
        if load_groq_key(settings.config_dir / ".env", env=env):
            return GroqDirectBackend()
    except Exception:
        pass
    return LocalWhisperBackend()


def transcribe_source(
    source: Source,
    settings: Settings,
    *,
    env: Mapping[str, str] | None = None,
) -> TranscriptResult:
    """Resolve and execute appropriate transcription strategy for YouTube or local media."""
    if settings.whisper_backend == "captions-only":
        return CaptionsBackend().transcribe(source, settings, env=env)

    if source.kind == "youtube":
        try:
            return CaptionsBackend().transcribe(source, settings, env=env)
        except TranscriptionError as cap_exc:
            if cap_exc.code != "CAPTIONS_UNAVAILABLE":
                raise
            backend = get_backend(settings, env=env)
            if isinstance(backend, CaptionsBackend):
                raise
            if (
                settings.whisper_backend == "auto"
                and isinstance(backend, LocalWhisperBackend)
                and not _is_local_whisper_available()
            ):
                raise

            from reel_notes.downloader import DownloadError, download_media

            try:
                dl_result = download_media(source.value, mode="audio", settings=settings, env=env)
            except DownloadError as dl_exc:
                raise TranscriptionError(dl_exc.code, dl_exc.message) from dl_exc

            audio_path = str(dl_result["file_path"])
            audio_source = Source(
                kind="file",
                value=audio_path,
                video_id=source.video_id,
                local_path=audio_path,
                is_video=False,
                external_media=False,
            )
            result = backend.transcribe(audio_source, settings, env=env)
            if not result.title and dl_result.get("title"):
                result.title = str(dl_result["title"])
            if not result.uploader and dl_result.get("uploader"):
                result.uploader = str(dl_result["uploader"])
            if not result.upload_date and dl_result.get("upload_date"):
                result.upload_date = str(dl_result["upload_date"])
            if not result.source_url:
                result.source_url = str(dl_result.get("source_url") or source.value)
            return result

    return get_backend(settings, env=env).transcribe(source, settings, env=env)
