"""SL-0 portable media binary discovery and subprocess wrapper tests (TC-3)."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess

import pytest

from reel_notes.media_bin import (
    BinaryMissingError,
    MediaToolError,
    find_binary,
    run_ffmpeg,
    run_ffprobe,
    run_media_tool,
    scrub_stderr,
)


def _make_fake_exec(directory: Path, name: str) -> Path:
    exe = directory / name
    exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    exe.chmod(0o755)
    return exe


def test_find_binary_resolves_custom_path_without_homebrew(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """TC-3 / F-1: Resolve yt-dlp/ffmpeg/ffprobe via shutil.which with /opt/homebrew/bin stripped."""
    fake_bin = tmp_path / "custom_bin"
    fake_bin.mkdir()
    for tool in ("yt-dlp", "ffmpeg", "ffprobe"):
        _make_fake_exec(fake_bin, tool)

    monkeypatch.setenv("PATH", str(fake_bin))
    assert "/opt/homebrew/bin" not in os.environ["PATH"]

    for tool in ("yt-dlp", "ffmpeg", "ffprobe"):
        resolved = find_binary(tool)
        assert Path(resolved) == fake_bin / tool


def test_find_binary_missing_raises_dependency_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    """TC-3: Empty PATH raises BinaryMissingError with DEPENDENCY_MISSING and install instructions."""
    monkeypatch.setenv("PATH", "")
    with pytest.raises(BinaryMissingError, match="REEL_NOTES_ERROR DEPENDENCY_MISSING"):
        find_binary("yt-dlp")

    with pytest.raises(BinaryMissingError, match="DEPENDENCY_MISSING"):
        find_binary("ffmpeg", override="/nonexistent/path/ffmpeg")


def test_run_ffmpeg_and_ffprobe_enforce_whitelist_and_timeouts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """D4-L-1 & G2-D1-L-1: Inject binary-appropriate whitelist prefixes before args with 120s/30s timeouts."""
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    ffmpeg_exe = _make_fake_exec(fake_bin, "ffmpeg")
    ffprobe_exe = _make_fake_exec(fake_bin, "ffprobe")
    monkeypatch.setenv("PATH", str(fake_bin))

    calls: list[dict[str, object]] = []

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append({"cmd": cmd, "kwargs": kwargs})
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    run_ffmpeg(["-i", "/tmp/clip.mp4", "-vn", "/tmp/out.wav"])
    run_ffprobe(["-show_format", "-i", "/tmp/clip.mp4"])

    assert calls[0]["cmd"] == [
        str(ffmpeg_exe),
        "-nostdin",
        "-protocol_whitelist",
        "file,pipe",
        "-i",
        "/tmp/clip.mp4",
        "-vn",
        "/tmp/out.wav",
    ]
    assert "-nostdin" in calls[0]["cmd"]
    assert calls[0]["kwargs"]["shell"] is False
    assert calls[0]["kwargs"]["stdin"] is subprocess.DEVNULL
    assert calls[0]["kwargs"]["timeout"] == 120

    assert calls[1]["cmd"] == [
        str(ffprobe_exe),
        "-protocol_whitelist",
        "file,pipe",
        "-show_format",
        "-i",
        "/tmp/clip.mp4",
    ]
    assert "-nostdin" not in calls[1]["cmd"]
    assert calls[1]["kwargs"]["shell"] is False
    assert calls[1]["kwargs"]["stdin"] is subprocess.DEVNULL
    assert calls[1]["kwargs"]["timeout"] == 30


def test_run_media_tool_scrubs_secrets_in_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Scrub secrets and signed URL query params from stderr snippets bounded to 300 chars."""
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    exe = _make_fake_exec(fake_bin, "yt-dlp")

    def fake_fail(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            cmd,
            1,
            stdout="",
            stderr=(
                "Cookie: session=supersecret\n"
                "ERROR gsk_secret12345678 sk-openaiSecret99 Bearer topJwtToken.123 "
                "https://cdn.example/v?token=secretTok&X-Amz-Signature=deadbeef"
            ),
        )

    monkeypatch.setattr(subprocess, "run", fake_fail)

    with pytest.raises(MediaToolError) as exc_info:
        run_media_tool(str(exe), ["--version"], timeout=10)

    err_msg = str(exc_info.value)
    assert "supersecret" not in err_msg
    assert "gsk_secret12345678" not in err_msg
    assert "sk-openaiSecret99" not in err_msg
    assert "topJwtToken.123" not in err_msg
    assert "secretTok" not in err_msg
    assert "deadbeef" not in err_msg
    assert "Cookie: [REDACTED]" in err_msg
    # Subsequent lines after Cookie: remain visible (only credential redacted)
    assert "ERROR [REDACTED_GROQ_KEY] [REDACTED_KEY]" in err_msg
    assert "Bearer [REDACTED]" in err_msg
    assert len(scrub_stderr("x" * 500)) == 300


def test_run_media_tool_timeout_oserror_nul_and_whitelist_strip(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Handle TimeoutExpired scrubbing, OSError wrapping, NUL rejection, and conflicting flags."""
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    ffmpeg_exe = _make_fake_exec(fake_bin, "ffmpeg")
    ffprobe_exe = _make_fake_exec(fake_bin, "ffprobe")
    monkeypatch.setenv("PATH", str(fake_bin))

    # 1. NUL byte rejection
    with pytest.raises(MediaToolError, match="NUL byte"):
        run_media_tool(str(ffmpeg_exe), ["-i", "bad\x00clip.mp4"])

    # 2. TimeoutExpired stderr scrubbed
    def fake_timeout(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=5, stderr="Bearer secretTok123456")

    monkeypatch.setattr(subprocess, "run", fake_timeout)
    with pytest.raises(MediaToolError, match=r"TIMEOUT.*Bearer \[REDACTED\]") as t_exc:
        run_media_tool(str(ffmpeg_exe), ["-version"], timeout=5)
    assert "secretTok123456" not in str(t_exc.value)

    # 3. OSError wrapped cleanly as MediaToolError
    def fake_oserror(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError(2, "No such file or directory")

    monkeypatch.setattr(subprocess, "run", fake_oserror)
    with pytest.raises(MediaToolError, match="REEL_NOTES_ERROR SUBPROCESS_FAILED"):
        run_media_tool("/nonexistent/ffmpeg", ["-version"])

    # 4. Conflicting -protocol_whitelist / -nostdin stripped; ffprobe omits -nostdin
    captured: list[list[str]] = []

    def fake_ok(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_ok)
    run_ffmpeg(["-protocol_whitelist", "https,tcp", "-nostdin", "-i", "/tmp/in.mp4"])
    assert captured[0] == [str(ffmpeg_exe), "-nostdin", "-protocol_whitelist", "file,pipe", "-i", "/tmp/in.mp4"]

    run_ffprobe(["-protocol_whitelist", "https,tcp", "-nostdin", "-show_format", "-i", "/tmp/in.mp4"])
    assert captured[1] == [str(ffprobe_exe), "-protocol_whitelist", "file,pipe", "-show_format", "-i", "/tmp/in.mp4"]
    assert "-nostdin" not in captured[1]
