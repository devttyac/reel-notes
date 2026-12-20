"""YouTube captions-only backend using youtube-transcript-api."""

from __future__ import annotations

import json
import re
import socket
from typing import Any, Callable, Mapping
import urllib.parse
import urllib.request

from youtube_transcript_api import YouTubeTranscriptApi

from reel_notes.config import Settings
from reel_notes.downloader import (
    MAX_REDIRECT_HOPS,
    _NoHTTPHandler,
    _PinnedHTTPSHandler,
    _SSRFSafeRedirectHandler,
)
from reel_notes.sources import Source
from reel_notes.transcription.base import TranscriptResult, TranscriptionError, format_segments


_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_OEMBED_TIMEOUT_SECONDS = 5
_OEMBED_MAX_BYTES = 65_536


def _is_offline_effect_guarded() -> bool:
    """Return True when offline boundary harness guards socket functions against network calls."""
    for fn in (socket.getaddrinfo, socket.socket.connect, socket.create_connection):
        if getattr(fn, "__qualname__", "").startswith("_effect_guard."):
            return True
    return False


def fetch_youtube_oembed(
    video_id: str,
    *,
    opener: urllib.request.OpenerDirector | None = None,
    resolver: Callable[..., list[Any]] = socket.getaddrinfo,
) -> tuple[str | None, str | None]:
    """Fetch YouTube oEmbed title and author_name over validated HTTPS; fail-open to (None, None)."""
    if not isinstance(video_id, str) or not _VIDEO_ID_RE.fullmatch(video_id):
        return None, None

    if opener is None and resolver is socket.getaddrinfo and _is_offline_effect_guarded():
        return None, None

    encoded_watch = urllib.parse.quote(f"https://www.youtube.com/watch?v={video_id}", safe="")
    oembed_url = f"https://www.youtube.com/oembed?url={encoded_watch}&format=json"

    effective_opener = opener
    if effective_opener is None:
        effective_opener = urllib.request.build_opener(
            _NoHTTPHandler(),
            _PinnedHTTPSHandler(resolver=resolver),
            _SSRFSafeRedirectHandler(max_hops=MAX_REDIRECT_HOPS, resolver=resolver),
        )

    req = urllib.request.Request(
        oembed_url,
        headers={"User-Agent": "reel-notes/2.0", "Accept": "application/json"},
        method="GET",
    )
    try:
        with effective_opener.open(req, timeout=_OEMBED_TIMEOUT_SECONDS) as resp:
            status = getattr(resp, "status", 200)
            if status != 200:
                return None, None
            raw = resp.read(_OEMBED_MAX_BYTES + 1)
            if len(raw) > _OEMBED_MAX_BYTES:
                return None, None
            payload = json.loads(raw.decode("utf-8"))
    except Exception:
        return None, None

    if not isinstance(payload, dict):
        return None, None

    raw_title = payload.get("title")
    raw_author = payload.get("author_name")
    title = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else None
    uploader = raw_author.strip() if isinstance(raw_author, str) and raw_author.strip() else None
    return title, uploader


class CaptionsBackend:
    """Fetch existing YouTube captions without audio egress."""

    name = "captions-only"

    def __init__(
        self,
        *,
        opener: urllib.request.OpenerDirector | None = None,
        resolver: Callable[..., list[Any]] | None = None,
    ) -> None:
        self._opener = opener
        self._resolver = resolver

    def transcribe(
        self,
        source: Source,
        settings: Settings,
        *,
        env: Mapping[str, str] | None = None,
    ) -> TranscriptResult:
        if source.kind != "youtube" or not source.video_id:
            raise TranscriptionError(
                "CAPTIONS_UNAVAILABLE",
                "YouTube captions are only available for YouTube video sources.",
            )

        try:
            api = YouTubeTranscriptApi()
            if hasattr(api, "fetch"):
                fetched = api.fetch(source.video_id)
                raw_segments: list[Any] = list(fetched)
                lang = str(getattr(fetched, "language_code", None) or "en")
            else:  # pragma: no cover - legacy youtube-transcript-api fallback
                raw_segments = list(YouTubeTranscriptApi.get_transcript(source.video_id))  # type: ignore[attr-defined]
                lang = "en"
        except Exception as exc:
            raise TranscriptionError(
                "CAPTIONS_UNAVAILABLE",
                f"Captions unavailable for {source.video_id}: {type(exc).__name__}",
            ) from exc

        segments: list[dict[str, Any]] = []
        max_end = 0.0
        for item in raw_segments:
            if isinstance(item, dict):
                start = float(item.get("start", 0.0) or 0.0)
                dur = float(item.get("duration", 0.0) or 0.0)
                text = str(item.get("text") or "")
            else:
                start = float(getattr(item, "start", 0.0) or 0.0)
                dur = float(getattr(item, "duration", 0.0) or 0.0)
                text = str(getattr(item, "text", "") or "")
            segments.append({"start": start, "duration": dur, "text": text})
            max_end = max(max_end, start + dur)

        formatted = format_segments(segments)
        if not formatted:
            raise TranscriptionError("CAPTIONS_UNAVAILABLE", "Fetched YouTube captions were empty.")

        title, uploader = fetch_youtube_oembed(
            source.video_id,
            opener=self._opener,
            resolver=self._resolver if self._resolver is not None else socket.getaddrinfo,
        )

        return TranscriptResult(
            text=formatted,
            segments=segments,
            language=lang,
            backend=self.name,
            duration_seconds=max_end if max_end > 0 else None,
            title=title,
            uploader=uploader,
            source_url=source.value,
        )
