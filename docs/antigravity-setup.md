# Antigravity CLI (`agy`) Setup Guide

This guide configures `reel-notes` v2 as a stdio MCP server for Antigravity CLI (`agy`) and documents the Seatbelt sandbox, loopback keygate proxy, offline Whisper, and DRM boundaries.

---

## 1. Register the Stdio MCP Server

Add `reel-notes` to `~/.gemini/config/mcp_config.json`:

```json
{
  "mcpServers": {
    "reel-notes": {
      "command": "uvx",
      "args": ["reel-notes"]
    }
  }
}
```

For a local git checkout prior to PyPI publication, pass `--from /path/to/reel-notes` before `reel-notes` in `args`:

```json
{
  "mcpServers": {
    "reel-notes": {
      "command": "uvx",
      "args": ["--from", "/path/to/reel-notes", "reel-notes"]
    }
  }
}
```

Antigravity automatically discovers workspace skill instructions from `.agents/skills/reel-notes/SKILL.md`. For global use outside this repository, copy or link `skills/reel-notes/SKILL.md` into `~/.gemini/config/skills/reel-notes/SKILL.md`.

Verify registration by calling `health()` inside `agy`: confirm `output_dir_ok: true`, `clips_dir_ok: true`, `state_file: "unconfigured"` (unless configured), and expected binary statuses (`ffmpeg`, `ffprobe`, `yt_dlp`).

---

## 2. Seatbelt Sandbox, Credential Isolation, and Trust Boundaries

When running `agy` with macOS Seatbelt enabled (`enableTerminalSandbox: true` in `~/.gemini/antigravity-cli/settings.json`), add `permissions.deny` rules to block agent file reads and terminal commands from touching `~/.config/reel-notes`:

```json
{
  "enableTerminalSandbox": true,
  "permissions": {
    "deny": [
      "read_file(~/.config/reel-notes)",
      "read_file(~/.config/reel-notes/**)"
    ]
  }
}
```

*(Use your expanded home directory path inside `read_file(...)` if your Antigravity settings require absolute paths.)*

**Known limits (why Layer 1 server checks remain primary):**
- MCP child processes (`reel-notes`) run outside `enableTerminalSandbox`, which allows `download_media` HTTPS fetches and `127.0.0.1:4195` loopback keygate proxy calls to operate without disabling terminal Seatbelt.
- Commands approved with `BypassSandbox` escape the terminal Seatbelt sandbox.
- Antigravity Desktop App and IDE surfaces have separate configurations from `agy` CLI and are not covered by CLI settings alone.
- Therefore, **Layer 1 in-server Python enforcement** (`downloader.py`, `sources.py`, `key_loader.py`, `sanitiser.py`, `output.py`) and CI checks are the primary security boundary — never client-side hooks.

**Canary verification:** Never test deny rules against real credential files. Create an empty placeholder file in `~/.config/reel-notes/` and verify that both sandboxed shell reads and `read_file` fail with permission denial rather than file-not-found.

---

## 3. Loopback Keygate Proxy, External Audio Egress, & Offline Whisper

- **Loopback keygate proxy (optional):** If your workstation isolates provider API keys behind a local loopback keygate proxy, configure `REEL_NOTES_KEYGATE_URL=http://127.0.0.1:4195` (loopback `127.0.0.1`, `localhost`, or `[::1]` with explicit port only) and select the keygate whisper backend via `--whisper-backend` or `REEL_NOTES_WHISPER_BACKEND`. The server validates `/health` and posts audio to the proxy's Groq-compatible route without storing raw keys in the workspace.
- **External audio egress disclosure:**
  - `captions-only` and `local-whisper` keep all media strictly on-device (`external_audio_egress: false`).
  - Direct Groq and loopback keygate modes send extracted mono audio (`<= 25 MB`, `<= 7200s`) to external cloud Whisper (`external_audio_egress: true`). Warn users before uploading sensitive audio and prefer `[local-whisper]` (`pip install 'reel-notes[local-whisper]'`) for private recordings or longer media.
- **Offline model loading (`REEL_NOTES_WHISPER_LOCAL_ONLY`):**
  - Set `--whisper-local-only` or `REEL_NOTES_WHISPER_LOCAL_ONLY=1` so `faster-whisper` loads strictly from local cache (`local_files_only=True`) with zero network calls.
  - When `REEL_NOTES_WHISPER_LOCAL_ONLY` is unset, allowlisted short model names fetch unpinned upstream HuggingFace Hub revisions over HTTPS; for strict revision pinning or air-gapped machines, pre-populate the local cache from verified revisions and set `REEL_NOTES_WHISPER_LOCAL_ONLY=1`.

---

## 4. DRM-Protected Links (`DRM_PROTECTED`)

`download_media` fails closed with `REEL_NOTES_ERROR DRM_PROTECTED` on DRM-restricted platforms or encrypted streams and cleans up all partial files. Never attempt DRM circumvention. Instead, use the host LLM's web search to locate the show's **openly published public RSS feed URL** or **non-DRM public audio URL** (`https://`), verify it is an open feed/media URL, and pass that URL to `download_media(url, mode="audio")`.
