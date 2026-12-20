"""Direct Groq Whisper API backend using stdlib HTTPS multipart POST."""

from __future__ import annotations

from pathlib import Path
import tempfile
from typing import Any, Mapping
import urllib.request

from reel_notes.config import ConfigError, Settings
from reel_notes.key_loader import load_groq_key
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


GROQ_TRANSCRIPTION_URL = "https://api.groq.com/openai/v1/audio/transcriptions"


class GroqDirectBackend:
    """Direct Groq Whisper backend loading key strictly from env allowlist or ~/.config/reel-notes/.env."""

    name = "groq"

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
            raise TranscriptionError("INPUT_REJECTED", "Groq transcription requires a local media file path.")

        try:
            api_key = load_groq_key(settings.config_dir / ".env", env=env)
        except ConfigError as exc:
            raise TranscriptionError("CONFIG", str(exc).removeprefix("REEL_NOTES_ERROR CONFIG: ")) from exc

        if not api_key:
            raise TranscriptionError(
                "KEY_MISSING",
                "Groq API key not configured. Set REEL_NOTES_GROQ_API_KEY, configure "
                f"{settings.config_dir / '.env'} (chmod 600), or use --whisper-backend local-whisper.",
            )

        with tempfile.TemporaryDirectory(prefix="reel-notes-groq-") as tmp:
            audio_path, duration = extract_audio_for_whisper(
                Path(source.local_path),
                Path(tmp),
                settings,
                max_bytes=MAX_GROQ_BYTES,
                max_seconds=MAX_GROQ_SECONDS,
            )
            payload = post_multipart_transcription(
                GROQ_TRANSCRIPTION_URL,
                audio_path,
                model=settings.whisper_model,
                api_key=api_key,
                timeout=TRANSCRIPTION_TIMEOUT,
                bypass_proxies=False,
                is_keygate=False,
                max_bytes=MAX_GROQ_BYTES,
                opener=self._opener,
            )

        raw_segments = payload.get("segments")
        segments: list[dict[str, Any]] = raw_segments if isinstance(raw_segments, list) else []
        text = format_segments(segments) if segments else str(payload.get("text") or "").strip()
        if not text:
            raise TranscriptionError("TRANSCRIPTION_FAILED", "Groq Whisper returned an empty transcript.")

        return TranscriptResult(
            text=text,
            segments=segments,
            language=str(payload.get("language") or "en"),
            backend=self.name,
            duration_seconds=duration,
        )
