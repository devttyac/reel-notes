"""Loopback llm-keygate Whisper transcription backend."""

from __future__ import annotations

from pathlib import Path
import tempfile
from typing import Any, Mapping
import urllib.request

from reel_notes.config import Settings
from reel_notes.key_loader import check_keygate_groq_status, validate_keygate_url
from reel_notes.sources import Source
from reel_notes.transcription.base import (
    MAX_GROQ_BYTES,
    MAX_GROQ_SECONDS,
    TRANSCRIPTION_TIMEOUT,
    TranscriptResult,
    TranscriptionError,
    extract_audio_for_whisper,
    format_segments,
    post_multipart_transcription,
)


class KeygateBackend:
    """Transcribe local audio/video via loopback llm-keygate proxy (http://127.0.0.1/localhost)."""

    name = "llm-keygate"

    def __init__(self, opener: urllib.request.OpenerDirector | None = None) -> None:
        self._opener = opener

    def transcribe(
        self,
        source: Source,
        settings: Settings,
        *,
        env: Mapping[str, str] | None = None,
    ) -> TranscriptResult:
        if not source.local_path:
            raise TranscriptionError("INPUT_REJECTED", "llm-keygate requires a local media file path.")

        try:
            base_url = validate_keygate_url(settings.keygate_url)
        except ValueError as exc:
            raise TranscriptionError("CONFIG", str(exc)) from exc

        status = check_keygate_groq_status(base_url, opener=self._opener)
        if status == "proxy_unreachable":
            raise TranscriptionError(
                "PROXY_UNREACHABLE",
                f"llm-keygate proxy unreachable at {base_url}; start llm-keygate before transcribing.",
            )
        if status == "missing":
            raise TranscriptionError(
                "KEY_MISSING",
                f"llm-keygate route 'groq-whisper' has no configured Groq key at {base_url}.",
            )

        endpoint = f"{base_url}/v1/groq/audio/transcriptions"
        with tempfile.TemporaryDirectory(prefix="reel-notes-keygate-") as tmp:
            audio_path, duration = extract_audio_for_whisper(
                Path(source.local_path),
                Path(tmp),
                settings,
                max_bytes=MAX_GROQ_BYTES,
                max_seconds=MAX_GROQ_SECONDS,
            )
            payload = post_multipart_transcription(
                endpoint,
                audio_path,
                model=settings.whisper_model,
                api_key=None,
                timeout=TRANSCRIPTION_TIMEOUT,
                bypass_proxies=True,
                is_keygate=True,
                max_bytes=MAX_GROQ_BYTES,
                opener=self._opener,
            )

        raw_segments = payload.get("segments")
        segments: list[dict[str, Any]] = raw_segments if isinstance(raw_segments, list) else []
        text = format_segments(segments) if segments else str(payload.get("text") or "").strip()
        if not text:
            raise TranscriptionError("TRANSCRIPTION_FAILED", "llm-keygate returned an empty transcript.")

        return TranscriptResult(
            text=text,
            segments=segments,
            language=str(payload.get("language") or "en"),
            backend=self.name,
            duration_seconds=duration,
        )
