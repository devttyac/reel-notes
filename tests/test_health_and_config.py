"""SL-1 MCP server, 7-tool schema (SD-C1), non-Obsidian health, and scrubbing tests (TC-1, TC-2, TC-8)."""

from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import logging
import os
from pathlib import Path
import stat
import subprocess
import sys
import tarfile
import time
import tomllib

import pytest

from reel_notes import mcp_server
from reel_notes.config import load_settings
from reel_notes.mcp_server import (
    MEDIA_META_MAX_AGE_SECONDS,
    MEDIA_META_MAX_ENTRIES,
    ToolError,
    clear_active_secrets,
    create_server,
    register_active_secret,
    startup,
)


_CLEAR_ENV_VARS = (
    "XDG_DATA_HOME",
    "XDG_CACHE_HOME",
    "XDG_CONFIG_HOME",
    "REEL_NOTES_OUTPUT_DIR",
    "REEL_NOTES_CLIPS_DIR",
    "REEL_NOTES_CACHE_DIR",
    "REEL_NOTES_CONFIG_DIR",
    "REEL_NOTES_HISTORY_FILE",
    "REEL_NOTES_LOG_FILE",
    "REEL_NOTES_STATE_FILE",
    "REEL_NOTES_WHISPER_BACKEND",
    "REEL_NOTES_WHISPER_LOCAL_ONLY",
    "REEL_NOTES_ALLOW_EXTERNAL_MEDIA",
    "REEL_NOTES_ALLOW_BROWSER_COOKIES",
    "REEL_NOTES_GROQ_API_KEY",
    "GROQ_API_KEY",
    "SUMTUBE_GROQ_API_KEY",
    "SUMTUBE_OUTPUT_DIR",
    "SUMTUBE_CLIPS_DIR",
    "SUMTUBE_CACHE_DIR",
    "SUMTUBE_STATE_FILE",
    "VAULT_ROOT",
)


@pytest.fixture()
def isolated_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Build isolated Settings in tmp_path with zero .obsidian/ or REEL_NOTES_*/SUMTUBE_* leakage."""
    for name in _CLEAR_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    clear_active_secrets()
    env = {
        "XDG_DATA_HOME": str(tmp_path / "xdg_data"),
        "XDG_CACHE_HOME": str(tmp_path / "xdg_cache"),
        "XDG_CONFIG_HOME": str(tmp_path / "xdg_config"),
    }
    return load_settings(argv=[], env=env)


def _tool_schema(tool: object) -> dict:
    return getattr(tool, "input_schema", None) or getattr(tool, "inputSchema", {}) or {}


def _extract_result_dict(res: object) -> dict:
    structured = getattr(res, "structured_content", None)
    if isinstance(structured, dict):
        return structured
    content = getattr(res, "content", None) or []
    if content:
        return json.loads(content[0].text)
    if isinstance(res, dict):
        return res
    raise AssertionError(f"Unexpected call_tool result shape: {res!r}")


def test_tools_list_exact_seven_and_sd_c1_schema(isolated_settings) -> None:
    """TC-1 & SD-C1: Register exact 7 tools, locked get_frames schema, 0 cookie/metadata args."""
    server = create_server(isolated_settings)
    tools = asyncio.run(server.list_tools())
    by_name = {t.name: t for t in tools}

    assert set(by_name) == {
        "health",
        "list_pending",
        "get_transcript",
        "get_summary_instructions",
        "get_frames",
        "save_note",
        "download_media",
    }

    # SD-C1 locked get_frames(source: str, page: int = 1, max_frames: int | None = None) -> list
    gf_props = _tool_schema(by_name["get_frames"]).get("properties", {})
    assert list(gf_props) == ["source", "page", "max_frames"]
    assert gf_props["page"]["default"] == 1
    assert gf_props["max_frames"]["default"] is None
    assert "published_year" not in gf_props
    assert "year" not in gf_props

    # Clean source-only get_transcript
    gt_props = _tool_schema(by_name["get_transcript"]).get("properties", {})
    assert list(gt_props) == ["source", "page", "mode", "force"]
    assert "published_year" not in gt_props
    assert "year" not in gt_props

    # Zero cookie parameters in download_media schema
    dm_props = _tool_schema(by_name["download_media"]).get("properties", {})
    assert list(dm_props) == ["url", "mode"]
    assert not any("cookie" in k.lower() for k in dm_props)


def test_stdio_subprocess_jsonrpc_zero_stray_stdout(tmp_path: Path) -> None:
    """TC-1 & NFR-1: Real stdio JSON-RPC handshake emits zero stray non-JSON bytes to stdout."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "XDG_DATA_HOME": str(tmp_path / "data"),
        "XDG_CACHE_HOME": str(tmp_path / "cache"),
        "XDG_CONFIG_HOME": str(tmp_path / "cfg"),
    }
    requests = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "pytest", "version": "1.0"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "health", "arguments": {}}},
    ]
    proc = subprocess.Popen(
        [sys.executable, "-m", "reel_notes.mcp_server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    try:
        # 1. Initialize handshake
        proc.stdin.write(json.dumps(requests[0]) + "\n")
        proc.stdin.flush()
        init_resp = json.loads(proc.stdout.readline())

        # 2. Initialized notification + tools/list
        proc.stdin.write(json.dumps(requests[1]) + "\n")
        proc.stdin.write(json.dumps(requests[2]) + "\n")
        proc.stdin.flush()
        tools_resp = json.loads(proc.stdout.readline())

        # 3. Call health tool
        proc.stdin.write(json.dumps(requests[3]) + "\n")
        proc.stdin.flush()
        health_resp = json.loads(proc.stdout.readline())

        proc.stdin.close()
        remaining_stdout = proc.stdout.read()
        stderr_text = proc.stderr.read()
        rc = proc.wait(timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill()

    assert rc == 0, f"stderr={stderr_text}"
    assert remaining_stdout.strip() == ""
    by_id = {msg["id"]: msg for msg in (init_resp, tools_resp, health_resp)}
    assert by_id[1]["result"]["serverInfo"]["name"] == "reel-notes"
    tool_names = {t["name"] for t in by_id[2]["result"]["tools"]}
    assert tool_names == {
        "health",
        "list_pending",
        "get_transcript",
        "get_summary_instructions",
        "get_frames",
        "save_note",
        "download_media",
    }

    health_result = by_id[3]["result"]
    assert health_result.get("isError", False) is False
    health_data = health_result.get("structuredContent") or json.loads(health_result["content"][0]["text"])
    assert health_data["output_dir_ok"] is True
    assert health_data["state_file"] == "unconfigured"
    assert "vault_root" not in health_data
    assert "vault_root_ok" not in health_data
    assert "Config resolved:" in stderr_text


def test_health_non_obsidian_missing_binaries_and_egress(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """TC-2 & A-1: Missing binaries report 'missing' cleanly; health works with zero .obsidian/."""
    monkeypatch.setenv("PATH", "")
    for name in _CLEAR_ENV_VARS:
        monkeypatch.delenv(name, raising=False)

    env_local = {
        "XDG_DATA_HOME": str(tmp_path / "d1"),
        "XDG_CACHE_HOME": str(tmp_path / "c1"),
        "XDG_CONFIG_HOME": str(tmp_path / "cfg1"),
        "REEL_NOTES_WHISPER_BACKEND": "captions-only",
        "REEL_NOTES_WHISPER_LOCAL_ONLY": "1",
    }
    s_local = load_settings(argv=[], env=env_local)
    res_local = _extract_result_dict(asyncio.run(create_server(s_local).call_tool("health", {})))
    assert res_local["ffmpeg"] == "missing"
    assert res_local["ffprobe"] == "missing"
    assert res_local["yt_dlp"] == "missing"
    assert res_local["output_dir_ok"] is True
    assert res_local["clips_dir_ok"] is True
    assert res_local["cache_dir_writable"] is True
    assert res_local["whisper_local_only"] is True
    assert res_local["external_audio_egress"] is False
    assert res_local["allow_external_media"] is False
    assert res_local["state_file"] == "unconfigured"
    assert res_local["state_file_status"] == "unconfigured"
    assert not (s_local.output_dir / ".obsidian").exists()

    env_groq = {
        "XDG_DATA_HOME": str(tmp_path / "d2"),
        "XDG_CACHE_HOME": str(tmp_path / "c2"),
        "XDG_CONFIG_HOME": str(tmp_path / "cfg2"),
        "REEL_NOTES_WHISPER_BACKEND": "groq",
    }
    s_groq = load_settings(argv=[], env=env_groq)
    res_groq = _extract_result_dict(asyncio.run(create_server(s_groq).call_tool("health", {})))
    assert res_groq["external_audio_egress"] is True
    assert "groq" in res_groq["external_audio_egress_notice"]


@pytest.mark.parametrize(
    ("tool_name", "args", "expected_code"),
    [
        ("get_transcript", {"source": ""}, "INPUT_REJECTED"),
        ("get_summary_instructions", {"source_id": "yt-missing"}, "CACHE_MISS"),
        ("get_frames", {"source": "yt-missing"}, "INPUT_REJECTED"),
        ("save_note", {"source_id": "yt-missing", "summary": {"title": "Test"}}, "CACHE_MISS"),
    ],
)
def test_wired_tools_fail_closed_on_missing_or_empty_inputs(
    isolated_settings, tool_name: str, args: dict, expected_code: str
) -> None:
    """All 4 SL-3 tools are live (no NOT_READY stubs) and raise semantic REEL_NOTES_ERROR codes."""
    server = create_server(isolated_settings)
    with pytest.raises(ToolError, match=f"REEL_NOTES_ERROR {expected_code}"):
        asyncio.run(server.call_tool(tool_name, args))


def test_list_pending_unconfigured_and_malformed_url_scrubbing(
    isolated_settings, capsys: pytest.CaptureFixture[str]
) -> None:
    """list_pending returns configured=False when state_file is unset; malformed URLs scrub safely."""
    server = create_server(isolated_settings)
    res = _extract_result_dict(asyncio.run(server.call_tool("list_pending", {})))
    assert res == {"configured": False, "entries": [], "reset_count": 0, "skipped_malformed": 0}

    startup(isolated_settings)
    try:
        logging.getLogger("reel_notes.test").info(
            "bad=https://[invalid-ipv6?token=secretVal&sig=sigVal tail=ok"
        )
        for handler in logging.getLogger().handlers:
            handler.flush()
    finally:
        for handler in list(logging.getLogger().handlers):
            logging.getLogger().removeHandler(handler)
            handler.close()

    err = capsys.readouterr().err
    assert "secretVal" not in err
    assert "sigVal" not in err
    assert "?[REDACTED]" in err
    assert "tail=ok" in err


def test_symlink_log_file_rejected_without_crashing_startup(isolated_settings, tmp_path: Path) -> None:
    """startup() refuses to open a symlinked log_file target without raising."""
    real_target = tmp_path / "real_outside.log"
    real_target.write_text("orig", encoding="utf-8")
    symlink_log = tmp_path / "sym.log"
    symlink_log.symlink_to(real_target)
    from dataclasses import replace

    s_sym = replace(isolated_settings, log_file=symlink_log)
    try:
        startup(s_sym)
    finally:
        for handler in list(logging.getLogger().handlers):
            logging.getLogger().removeHandler(handler)
            handler.close()
    assert real_target.read_text(encoding="utf-8") == "orig"


def test_scrubbing_formatter_query_params_secrets_and_0600_log(
    isolated_settings, capsys: pytest.CaptureFixture[str]
) -> None:
    """TC-8 & G3-D4-L-1: Scrub secrets and arbitrary URL query tokens on stderr & 0600 log file."""
    register_active_secret("my-runtime-groq-secret-value")
    try:
        startup(isolated_settings)
        logging.getLogger("reel_notes.test").info(
            "gsk_secretToken999 sk-openSecret999 Bearer jwtToken.123 "
            "Cookie: sid=super_secret_cookie\n"
            "Set-Cookie: csrf=secret_csrf\n"
            "literal=my-runtime-groq-secret-value "
            "url=https://cdn.example/media.mp4?token=abc&sig=def&custom_param=xyz&expires=999 "
            "safe_tail=visible"
        )
        for handler in logging.getLogger().handlers:
            handler.flush()
    finally:
        for handler in list(logging.getLogger().handlers):
            logging.getLogger().removeHandler(handler)
            handler.close()
        clear_active_secrets()

    log_mode = stat.S_IMODE(os.lstat(isolated_settings.log_file).st_mode)
    assert log_mode == 0o600
    log_text = isolated_settings.log_file.read_text(encoding="utf-8")
    err_text = capsys.readouterr().err

    for output in (log_text, err_text):
        for leaked in (
            "gsk_secretToken999",
            "sk-openSecret999",
            "jwtToken.123",
            "super_secret_cookie",
            "secret_csrf",
            "my-runtime-groq-secret-value",
            "abc",
            "def",
            "xyz",
            "999",
        ):
            assert leaked not in output
        assert "[REDACTED_GROQ_KEY]" in output
        assert "[REDACTED_KEY]" in output
        assert "token=[REDACTED]&sig=[REDACTED]&custom_param=[REDACTED]&expires=[REDACTED]" in output
        assert "safe_tail=visible" in output


def test_startup_sweeps_expired_and_capped_media_meta(isolated_settings) -> None:
    """G2-D1-L-1: startup() prunes expired media-meta/ files (>7d) and caps count at 200."""
    meta_dir = isolated_settings.media_meta_dir
    meta_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    expired = meta_dir / "expired.json"
    expired.write_text("{}", encoding="utf-8")
    old_ts = time.time() - (MEDIA_META_MAX_AGE_SECONDS + 3600)
    os.utime(expired, (old_ts, old_ts))

    # Create 205 fresh files with ordered mtimes so oldest 5 are evicted and newest 200 remain
    base_ts = time.time() - 300
    for idx in range(MEDIA_META_MAX_ENTRIES + 5):
        item = meta_dir / f"meta_{idx:03d}.json"
        item.write_text("{}", encoding="utf-8")
        ts = base_ts + idx
        os.utime(item, (ts, ts))

    swept = startup(isolated_settings)
    for handler in list(logging.getLogger().handlers):
        logging.getLogger().removeHandler(handler)
        handler.close()

    assert swept["media_meta_removed"] >= 6
    assert not expired.exists()
    remaining = sorted(p.name for p in meta_dir.iterdir())
    assert len(remaining) == MEDIA_META_MAX_ENTRIES
    assert "meta_000.json" not in remaining
    assert "meta_204.json" in remaining


def test_main_forwards_sys_argv(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Ensure main() forwards sys.argv[1:] cleanly when argv is None."""
    out_dir = tmp_path / "cli_out"
    seen: dict[str, object] = {}

    class DummyServer:
        def run(self, transport: str = "stdio") -> None:
            seen["transport"] = transport

    def fake_create_server(settings):
        seen["output_dir"] = settings.output_dir
        return DummyServer()

    monkeypatch.setattr(sys, "argv", ["reel-notes", "--output-dir", str(out_dir)])
    monkeypatch.setattr(mcp_server, "create_server", fake_create_server)
    monkeypatch.setattr(mcp_server, "startup", lambda settings: {})

    mcp_server.main()
    assert seen["output_dir"] == out_dir.resolve()
    assert seen["transport"] == "stdio"


def test_sdist_excludes_tests_and_static_leak_scanner_rejects_tests_in_sdist(tmp_path: Path) -> None:
    """Regression #4 & #10: pyproject.toml excludes tests/ from sdist, stale tests/e2e absent, check_static_leaks fails closed on tests/ in .tar.gz."""
    repo_root = Path(__file__).resolve().parents[1]
    pyproj = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
    sdist_cfg = pyproj["tool"]["hatch"]["build"]["targets"]["sdist"]

    assert "tests" in sdist_cfg["exclude"]
    assert "tests/**" in sdist_cfg["exclude"]
    assert "tests" not in sdist_cfg["only-include"]
    assert "src/reel_notes" in sdist_cfg["only-include"]
    assert not (repo_root / "tests" / "e2e").exists()

    scanner_path = repo_root / "scripts" / "check_static_leaks.py"
    spec = importlib.util.spec_from_file_location("check_static_leaks", scanner_path)
    assert spec is not None and spec.loader is not None
    scanner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(scanner)

    def _build_tar(path: Path, entries: list[tuple[str, bytes]]) -> None:
        with tarfile.open(path, "w:gz") as tf:
            for member_name, data in entries:
                ti = tarfile.TarInfo(name=member_name)
                ti.size = len(data)
                tf.addfile(ti, io.BytesIO(data))

    clean_tar = tmp_path / "reel_notes-2.0.0-clean.tar.gz"
    _build_tar(
        clean_tar,
        [
            ("reel_notes-2.0.0/pyproject.toml", b"[project]\nname = 'reel-notes'\n"),
            ("reel_notes-2.0.0/src/reel_notes/__init__.py", b"__version__ = '2.0.0'\n"),
        ],
    )
    assert scanner.scan_archive(clean_tar) == []

    dirty_dist = tmp_path / "dist"
    dirty_dist.mkdir()
    dirty_tar = dirty_dist / "reel_notes-2.0.0.tar.gz"
    _build_tar(
        dirty_tar,
        [
            ("reel_notes-2.0.0/pyproject.toml", b"[project]\nname = 'reel-notes'\n"),
            ("reel_notes-2.0.0/tests/test_leak.py", b"def test_stub(): pass\n"),
        ],
    )
    findings = scanner.scan_archive(dirty_tar)
    assert any("forbidden directory entry" in f and "tests/" in f for f in findings)

    empty_repo = tmp_path / "repo"
    empty_repo.mkdir()
    (empty_repo / "README.md").write_text("# Reel Notes\n", encoding="utf-8")
    assert scanner.main(["--repo-root", str(empty_repo), "--dist-dir", str(dirty_dist), "--require-dist"]) == 1


def test_mcp_sdk_non_error_logs_filtered_from_run_log(tmp_path: Path) -> None:
    """Suppress non-ERROR MCP SDK handshake chatter (including root-logged warnings) while keeping errors and app logs."""
    log_file = tmp_path / "reel-notes.log"
    root = logging.getLogger()
    mcp_logger = logging.getLogger("mcp")
    old_mcp_level = mcp_logger.level
    try:
        mcp_server.configure_logging(log_file)
        assert mcp_logger.level == logging.ERROR

        logging.getLogger("mcp.server.lowlevel.server").info("Processing request of type ListToolsRequest")
        root_warn = logging.LogRecord(
            name="root",
            level=logging.WARNING,
            pathname="/venv/lib/python3.14/site-packages/mcp/shared/session.py",
            lineno=1,
            msg="Failed to validate request: 31 validation errors",
            args=(),
            exc_info=None,
        )
        root.handle(root_warn)

        root_err = logging.LogRecord(
            name="root",
            level=logging.ERROR,
            pathname="/venv/lib/python3.14/site-packages/mcp/shared/session.py",
            lineno=1,
            msg="Unhandled MCP session error",
            args=(),
            exc_info=None,
        )
        root.handle(root_err)

        app_logger = logging.getLogger("reel_notes.mcp_server")
        app_logger.info("tool=health outcome=ok")
        app_logger.warning("ReelNotes warning kept")

        for handler in root.handlers:
            handler.flush()

        content = log_file.read_text(encoding="utf-8")
        assert "Processing request of type ListToolsRequest" not in content
        assert "Failed to validate request: 31 validation errors" not in content
        assert "Unhandled MCP session error" in content
        assert "tool=health outcome=ok" in content
        assert "ReelNotes warning kept" in content
    finally:
        for handler in list(root.handlers):
            root.removeHandler(handler)
            handler.close()
        mcp_logger.setLevel(old_mcp_level)
