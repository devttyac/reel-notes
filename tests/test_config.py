"""SL-0 configuration, numeric safety ceiling, and PEP 621 dependency tests (TC-2, TC-9, TC-11)."""

from __future__ import annotations

import os
from pathlib import Path
import stat
import tomllib

import pytest

from reel_notes.config import ConfigError, load_settings


_ALL_ENV_VARS = (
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
    "REEL_NOTES_COOKIES_FILE",
    "REEL_NOTES_OBSIDIAN",
    "REEL_NOTES_ALLOW_EXTERNAL_MEDIA",
    "REEL_NOTES_ALLOW_BROWSER_COOKIES",
    "REEL_NOTES_WHISPER_BACKEND",
    "REEL_NOTES_WHISPER_MODEL",
    "REEL_NOTES_WHISPER_LOCAL_ONLY",
    "REEL_NOTES_KEYGATE_URL",
    "REEL_NOTES_MAX_FILESIZE_MB",
    "REEL_NOTES_DOWNLOAD_TIMEOUT",
    "REEL_NOTES_RSS_MAX_BYTES",
    "REEL_NOTES_MIN_FREE_DISK_MB",
    "REEL_NOTES_YTDLP_PATH",
    "REEL_NOTES_FFMPEG_PATH",
    "REEL_NOTES_FFPROBE_PATH",
    "SUMTUBE_OUTPUT_DIR",
    "SUMTUBE_CLIPS_DIR",
    "SUMTUBE_CACHE_DIR",
    "SUMTUBE_CONFIG_DIR",
    "SUMTUBE_HISTORY_FILE",
    "SUMTUBE_LOG_FILE",
    "SUMTUBE_STATE_FILE",
    "SUMTUBE_COOKIES_FILE",
    "SUMTUBE_OBSIDIAN",
    "SUMTUBE_ALLOW_EXTERNAL_MEDIA",
    "SUMTUBE_ALLOW_BROWSER_COOKIES",
    "SUMTUBE_WHISPER_BACKEND",
    "SUMTUBE_WHISPER_MODEL",
    "SUMTUBE_WHISPER_LOCAL_ONLY",
    "SUMTUBE_KEYGATE_URL",
    "SUMTUBE_MAX_FILESIZE_MB",
    "SUMTUBE_DOWNLOAD_TIMEOUT",
    "SUMTUBE_RSS_MAX_BYTES",
    "SUMTUBE_MIN_FREE_DISK_MB",
    "SUMTUBE_YTDLP_PATH",
    "SUMTUBE_FFMPEG_PATH",
    "SUMTUBE_FFPROBE_PATH",
    "YTDLP_COOKIES_FILE",
    "YTDLP_MAX_FILESIZE_MB",
    "YTDLP_DOWNLOAD_TIMEOUT",
    "YTDLP_RSS_MAX_BYTES",
    "YTDLP_MIN_FREE_DISK_MB",
    "YTDLP_PATH",
    "VAULT_ROOT",
)


@pytest.fixture()
def isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, str]:
    """Clear both REEL_NOTES_* and SUMTUBE_* variables and isolate XDG dirs to tmp_path."""
    for name in _ALL_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    env = {
        "XDG_DATA_HOME": str(tmp_path / "xdg_data"),
        "XDG_CACHE_HOME": str(tmp_path / "xdg_cache"),
        "XDG_CONFIG_HOME": str(tmp_path / "xdg_config"),
    }
    return env


def test_xdg_defaults_without_obsidian_or_vault_root(
    isolated_env: dict[str, str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """TC-2: Resolve portable XDG defaults with 0700 dirs and zero .obsidian/VAULT_ROOT checks."""
    settings = load_settings(argv=[], env=isolated_env)

    assert settings.output_dir == (tmp_path / "xdg_data" / "reel-notes" / "notes").resolve()
    assert settings.clips_dir == (tmp_path / "xdg_data" / "reel-notes" / "clips").resolve()
    assert settings.cache_dir == (tmp_path / "xdg_cache" / "reel-notes").resolve()
    assert settings.config_dir == (tmp_path / "xdg_config" / "reel-notes").resolve()
    assert settings.state_file is None
    assert settings.obsidian is False
    assert settings.allow_external_media is False
    assert settings.allow_browser_cookies is False
    assert settings.whisper_local_only is False

    for directory in (
        settings.output_dir,
        settings.clips_dir,
        settings.cache_dir,
        settings.config_dir,
    ):
        assert stat.S_IMODE(os.lstat(directory).st_mode) == 0o700
        assert not (directory / ".obsidian").exists()

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Config resolved:" in captured.err


def test_strict_four_tier_precedence_and_sumtube_warning(
    isolated_env: dict[str, str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """TC-2: CLI > REEL_NOTES_* > SUMTUBE_* > XDG with stderr warning when alias active."""
    sumtube_out = tmp_path / "from_sumtube"
    reel_out = tmp_path / "from_reel"
    cli_out = tmp_path / "from_cli"

    # Tier 3 vs Tier 4 (SUMTUBE_* overrides XDG and warns on stderr)
    env_alias = {**isolated_env, "SUMTUBE_OUTPUT_DIR": str(sumtube_out)}
    s_alias = load_settings(argv=[], env=env_alias)
    assert s_alias.output_dir == sumtube_out.resolve()
    assert s_alias.sumtube_aliases_used == ("SUMTUBE_OUTPUT_DIR -> REEL_NOTES_OUTPUT_DIR",)
    assert "SUMTUBE_OUTPUT_DIR -> REEL_NOTES_OUTPUT_DIR" in capsys.readouterr().err

    # Tier 2 overrides Tier 3 (REEL_NOTES_* beats SUMTUBE_*)
    env_primary = {**env_alias, "REEL_NOTES_OUTPUT_DIR": str(reel_out)}
    s_primary = load_settings(argv=[], env=env_primary)
    assert s_primary.output_dir == reel_out.resolve()
    assert s_primary.sumtube_aliases_used == ()

    # Tier 1 overrides Tier 2 (CLI beats REEL_NOTES_*)
    s_cli = load_settings(
        argv=["--output-dir", str(cli_out), "--whisper-local-only", "--obsidian"],
        env=env_primary,
    )
    assert s_cli.output_dir == cli_out.resolve()
    assert s_cli.obsidian is True
    assert s_cli.whisper_local_only is True


def test_whisper_local_only_env_and_invalid_backend(isolated_env: dict[str, str]) -> None:
    """G2-D5-L-1 & LOGIC-1: REEL_NOTES_WHISPER_LOCAL_ONLY toggles flag; bad backend fails CONFIG."""
    env = {**isolated_env, "REEL_NOTES_WHISPER_LOCAL_ONLY": "1", "REEL_NOTES_WHISPER_BACKEND": "groq"}
    settings = load_settings(argv=[], env=env)
    assert settings.whisper_local_only is True
    assert settings.whisper_backend == "groq"

    with pytest.raises(ConfigError, match="REEL_NOTES_ERROR CONFIG"):
        load_settings(argv=["--whisper-backend", "openai-cloud"], env=isolated_env)


@pytest.mark.parametrize(
    ("flag", "value"),
    [
        ("--max-filesize-mb", "3000"),
        ("--max-filesize-mb", "0"),
        ("--download-timeout", "2000"),
        ("--download-timeout", "5"),
        ("--min-free-disk-mb", "10"),
        ("--min-free-disk-mb", "20000"),
        ("--rss-max-bytes", "1000"),
        ("--rss-max-bytes", "30000000"),
    ],
)
def test_numeric_ceilings_fail_closed(
    isolated_env: dict[str, str], flag: str, value: str
) -> None:
    """TC-11: Out-of-ceiling numeric overrides fail closed with REEL_NOTES_ERROR CONFIG."""
    with pytest.raises(ConfigError, match="REEL_NOTES_ERROR CONFIG"):
        load_settings(argv=[flag, value], env=isolated_env)


def test_symlink_directory_and_nested_ancestors_rejected(
    isolated_env: dict[str, str], tmp_path: Path
) -> None:
    """Symlinked config dirs, nested ancestor symlinks, and dangling file symlinks fail closed."""
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    link_dir = tmp_path / "sym_out"
    link_dir.symlink_to(real_dir)

    with pytest.raises(ConfigError, match="cannot traverse or target a symlink"):
        load_settings(argv=["--output-dir", str(link_dir)], env=isolated_env)

    # Multi-level nested path below a symlinked ancestor must also reject without creating dirs inside target
    nested_below_link = link_dir / "nested" / "deep"
    with pytest.raises(ConfigError, match="cannot traverse or target a symlink"):
        load_settings(argv=["--output-dir", str(nested_below_link)], env=isolated_env)
    assert not (real_dir / "nested").exists()

    # create_dirs=False still rejects symlinks rather than resolving them silently
    with pytest.raises(ConfigError, match="cannot traverse or target a symlink"):
        load_settings(argv=["--clips-dir", str(nested_below_link)], env=isolated_env, create_dirs=False)

    # Dangling symlinks on history_file and state_file fail closed
    dangling_history = tmp_path / "dangling_history.json"
    dangling_history.symlink_to(tmp_path / "does_not_exist.json")
    with pytest.raises(ConfigError, match="cannot traverse or target a symlink"):
        load_settings(argv=["--history-file", str(dangling_history)], env=isolated_env)

    dangling_state = tmp_path / "dangling_state.json"
    dangling_state.symlink_to(tmp_path / "missing_state.json")
    with pytest.raises(ConfigError, match="cannot traverse or target a symlink"):
        load_settings(argv=["--state-file", str(dangling_state)], env=isolated_env, create_dirs=False)


@pytest.mark.parametrize(
    ("flag", "value"),
    [
        ("--output-dir", ""),
        ("--output-dir", "   "),
        ("--state-file", "   "),
        ("--history-file", ""),
        ("--history-file", "."),
        ("--ytdlp-path", "   "),
    ],
)
def test_empty_or_whitespace_cli_args_fail_closed_without_touching_cwd(
    isolated_env: dict[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    flag: str,
    value: str,
) -> None:
    """Empty or whitespace CLI path args fail closed without chmodding CWD."""
    cwd_dir = tmp_path / "cwd_sentinel"
    cwd_dir.mkdir(mode=0o755)
    os.chmod(cwd_dir, 0o755)
    monkeypatch.chdir(cwd_dir)

    with pytest.raises(ConfigError):
        load_settings(argv=[flag, value], env=isolated_env)

    assert stat.S_IMODE(os.lstat(cwd_dir).st_mode) == 0o755


def test_pyproject_core_dependencies_audit() -> None:
    """TC-9: pyproject.toml declares only the 4 core deps plus [local-whisper] and no dead SDK pins."""
    repo_root = Path(__file__).resolve().parents[1]
    data = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))

    deps = [d.split(">=")[0].split("<")[0].strip().lower() for d in data["project"]["dependencies"]]
    assert deps == ["mcp", "youtube-transcript-api", "defusedxml", "python-dotenv"]

    optional = data["project"]["optional-dependencies"]
    assert list(optional["local-whisper"]) == ["faster-whisper>=1.1.0,<2.0.0"]
    all_deps_text = " ".join(data["project"]["dependencies"] + optional["local-whisper"]).lower()
    assert "anthropic" not in all_deps_text
    assert "groq" not in all_deps_text
    assert data["project"]["scripts"]["reel-notes"] == "reel_notes.mcp_server:main"


@pytest.mark.parametrize("help_flag", ["--help", "-h"])
def test_help_flags_print_usage_and_exit_zero_while_unknown_flags_fail(
    isolated_env: dict[str, str],
    capsys: pytest.CaptureFixture[str],
    help_flag: str,
) -> None:
    """Regression #13: --help and -h print usage and raise SystemExit(0); unknown flags raise ConfigError."""
    with pytest.raises(SystemExit) as exc_info:
        load_settings(argv=[help_flag], env=isolated_env)
    assert exc_info.value.code == 0

    captured = capsys.readouterr()
    assert "usage: reel-notes" in captured.out
    assert "--output-dir" in captured.out
    assert "--whisper-backend" in captured.out

    with pytest.raises(ConfigError, match="REEL_NOTES_ERROR CONFIG"):
        load_settings(argv=["--not-a-real-flag"], env=isolated_env)
    with pytest.raises(ConfigError, match="REEL_NOTES_ERROR CONFIG"):
        load_settings(argv=["--bogus", "value"], env=isolated_env)
