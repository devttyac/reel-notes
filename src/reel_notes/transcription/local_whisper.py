"""Optional lazy local faster-whisper transcription backend (G2-D5-L-1)."""

from __future__ import annotations

from pathlib import Path
import tempfile
from typing import Any, Mapping

from reel_notes.config import Settings
from reel_notes.sources import Source
from reel_notes.transcription.base import (
    ALLOWLISTED_WHISPER_MODELS,
    TranscriptResult,
    TranscriptionError,
    extract_audio_for_whisper,
    format_segments,
)


class LocalWhisperBackend:
    """On-device faster-whisper transcription with zero network audio egress."""

    name = "local-whisper"

    def transcribe(
        self,
        source: Source,
        settings: Settings,
        *,
        env: Mapping[str, str] | None = None,
    ) -> TranscriptResult:
        if not source.local_path:
            raise TranscriptionError("INPUT_REJECTED", "local-whisper requires a local media file path.")

        if settings.whisper_model not in ALLOWLISTED_WHISPER_MODELS:
            raise TranscriptionError(
                "CONFIG",
                f"Whisper model {settings.whisper_model!r} is not in allowlisted faster-whisper models.",
            )

        try:
            from faster_whisper import WhisperModel  # type: ignore[import-not-found]
        except ImportError as exc:
            raise TranscriptionError(
                "DEPENDENCY_MISSING",
                "Optional [local-whisper] dependencies are not installed. "
                "Install with: pip install 'reel-notes[local-whisper]' "
                "or switch --whisper-backend groq / captions-only.",
            ) from exc

        model_name = "large-v3-turbo" if settings.whisper_model == "whisper-large-v3-turbo" else settings.whisper_model
        with tempfile.TemporaryDirectory(prefix="reel-notes-local-") as tmp:
            # Local faster-whisper has no 25 MB / 7200s cloud upload ceiling (D5-L-1 / SL3-CR-3)
            audio_path, duration = extract_audio_for_whisper(
                Path(source.local_path),
                Path(tmp),
                settings,
                max_bytes=None,
                max_seconds=None,
            )
            try:
                model = WhisperModel(model_name, local_files_only=settings.whisper_local_only)
                raw_segments, info = model.transcribe(str(audio_path))
                segments: list[dict[str, Any]] = [
                    {
                        "start": float(getattr(seg, "start", 0.0) or 0.0),
                        "duration": max(
                            0.0,
                            float(getattr(seg, "end", 0.0) or 0.0) - float(getattr(seg, "start", 0.0) or 0.0),
                        ),
                        "text": str(getattr(seg, "text", "") or ""),
                    }
                    for seg in raw_segments
                ]
            except Exception as exc:
                raise TranscriptionError(
                    "TRANSCRIPTION_FAILED",
                    f"faster-whisper transcription failed (local_files_only={settings.whisper_local_only}): {exc}",
                ) from exc

        text = format_segments(segments)
        if not text:
            raise TranscriptionError("TRANSCRIPTION_FAILED", "local-whisper produced an empty transcript.")

        lang = str(getattr(info, "language", None) or "en")
        return TranscriptResult(
            text=text,
            segments=segments,
            language=lang,
            backend=self.name,
            duration_seconds=duration,
        )
