<div align="center">

# reel-notes

[![License: MIT](https://img.shields.io/badge/license-MIT-0284c7.svg?style=flat-square)](LICENSE)
[![CI](https://img.shields.io/github/actions/workflow/status/devttyac/reel-notes/pi-boundaries.yml?branch=main&style=flat-square&label=CI)](.github/workflows/pi-boundaries.yml)
[![Python >=3.11](https://img.shields.io/badge/python-%3E%3D3.11-334155.svg?style=flat-square)](pyproject.toml)

[Quick Start](#quick-start) · [Architecture](#architecture) · [Reference](#reference-and-configuration) · [Security](SECURITY.md)

Turn online videos, RSS podcasts, and local clips into structured Markdown notes inside your existing AI client, with zero separate summarisation keys.

<br>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/hero-flow-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="assets/hero-flow-light.svg">
  <img alt="Four-step stdio MCP workflow: Media, RSS, or Clip enters Download and Transcribe with bounded guards, passes to Host AI Summarises with zero separate API key, and outputs Markdown Notes." src="assets/hero-flow-light.svg" width="840">
</picture>

</div>

> [!NOTE]
> **Host-AI Summarisation Scope:** `reel-notes` handles retrieval, transcription, keyframe extraction, and validated file output. Your connected MCP client (Claude Code, Codex, or Antigravity CLI) performs summarisation using your existing session, so no separate Anthropic or OpenAI API key is ever read or stored.

## Why reel-notes?

Researchers, learners, and developers often juggle brittle download scripts, paid summarisation keys, and locked note formats just to turn a talk or podcast into usable notes. `reel-notes` v2.0.0 replaces that split setup with one portable, vault-decoupled MCP server.

| Area | Legacy v1 | `reel-notes` v2.0.0 |
|---|---|---|
| **Setup** | Two separate plugins (`sumtube` and `media-downloader`) | One unified 7-tool stdio MCP server |
| **Summarisation cost** | Required a separate paid API key | Delegated to your connected host AI client |
| **Output & storage** | Vault-coupled scripts with fixed note structure | Portable XDG defaults and plain Markdown (no YAML, wikilinks, or MOC required) |
| **Safety baseline** | Ad-hoc local script execution | Fail-closed network, path, and schema guards, plus prompt-injection sanitisation and framing |

## Capabilities

<table>
  <tr>
    <td width="50%"><strong>Multi-Source Retrieval</strong><br>Fetch online videos, open RSS podcasts, or local recordings into a structured queue with caption reuse.</td>
    <td width="50%"><strong>Flexible Transcription</strong><br>Use YouTube captions or on-device Whisper with zero audio egress, or opt into fast cloud transcription.</td>
  </tr>
  <tr>
    <td width="50%"><strong>Visual Context on Demand</strong><br>Extract bounded video keyframes so your AI client captures slides, demos, and diagrams alongside speech.</td>
    <td width="50%"><strong>Portable Note Output</strong><br>Save clean Markdown summaries or linked atomic concept notes, with Obsidian formatting strictly opt-in.</td>
  </tr>
</table>

## Quick Start

> [!TIP]
> **Distribution status:** Prebuilt `.whl`, `.tar.gz`, and `reel-notes.skill` artifacts publish via [GitHub Releases](https://github.com/devttyac/reel-notes/releases). PyPI publishing is gated behind repository variable `ENABLE_PYPI_PUBLISH == 'true'`, so use a local checkout or release artifact until PyPI availability is announced.

1. **Install media binaries and run the server:**

   ```bash
   # macOS
   brew install ffmpeg yt-dlp

   # Linux (Debian/Ubuntu)
   sudo apt install yt-dlp ffmpeg

   # Run from a local checkout before PyPI publication
   uvx --from /path/to/reel-notes reel-notes

   # Optional: on-device transcription without cloud audio egress
   pip install 'reel-notes[local-whisper]'

   # After PyPI publication is enabled
   uvx reel-notes
   ```

2. **Configure your MCP client (`.mcp.json`):**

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

   For Antigravity CLI, register the server in `~/.gemini/config/mcp_config.json` and follow [Antigravity setup](docs/antigravity-setup.md). When testing a local checkout prior to PyPI publication, insert `"--from", "/path/to/reel-notes"` before `"reel-notes"` in `args`.

   *(Optional)* For cloud Whisper fallback, set `REEL_NOTES_GROQ_API_KEY` (or `GROQ_API_KEY`), or place it in a non-symlink `~/.config/reel-notes/.env` (`chmod 600`).

3. **Verify the installation:**

   Call `health()` from your MCP client and run `reel-notes --help` in your terminal. Expect `output_dir_ok: true`, `clips_dir_ok: true`, `whisper_backend`, `external_audio_egress`, and availability statuses for `ffmpeg`, `ffprobe`, and `yt_dlp`.

## Architecture

`reel-notes` enforces a three-zone boundary between untrusted external media, the local server process, and your host AI client. All stdout stays strictly reserved for MCP JSON-RPC 2.0 frames while logs route to stderr and a `0600` rotating file.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/architecture-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="assets/architecture-light.svg">
  <img alt="Three-zone trust-boundary architecture for reel-notes v2.0.0 showing Zone 1 untrusted inputs, Zone 2 bounded MCP server layers with Fail-Closed, O_NOFOLLOW, and PI-Framed controls, and Zone 3 Host AI client outputting Plain Markdown, Optional Atomics, or Opt-In Obsidian bundles." src="assets/architecture-light.svg" width="840">
</picture>

<details>
<summary>View editable Mermaid sequence diagram source</summary>

```mermaid
sequenceDiagram
  accDescr: Host AI client invokes reel-notes stdio MCP tools through bounded network, file, transcription, and prompt-injection guards to save Markdown notes.
  actor User as User
  participant Host as Host AI Client
  participant MCP as reel-notes MCP
  participant Guards as Network File Guards
  participant Media as Media / Transcription
  participant Out as Markdown Output

  User->>Host: Share media URL
  Host->>MCP: health / list_pending
  Host->>MCP: download_media
  MCP->>Guards: Pin IP, check bytes
  Guards->>Media: Fetch validated media
  Host->>MCP: get_transcript / get_frames
  MCP->>Media: Captions, Whisper, Groq
  Media-->>MCP: Raw text, frames
  MCP-->>Host: XML-framed payload
  Host->>MCP: get_summary_instructions
  MCP-->>Host: Summary schema
  Note over Host: Host AI summarises
  Host->>MCP: save_note
  MCP->>Out: Write Markdown note
  Out-->>User: Plain .md / bundle
```

</details>

## Reference and Configuration

<details>
<summary>Tools, transcription backends, security controls, and CI</summary>

### MCP Tool Surface (7 Tools)

| Tool | Purpose |
|---|---|
| `health` | Reports version, binary availability, directory permissions, Whisper mode, and audio egress status. |
| `list_pending` | Lists queued items when an optional queue state file is configured. |
| `download_media` | Downloads bounded `video` or `audio` from a validated HTTPS URL into `clips_dir`. |
| `get_transcript` | Fetches YouTube captions or transcribes media into a paginated, sanitised record. |
| `get_summary_instructions` | Returns host-AI summarisation rules and schema requirements for a cached `source_id`. |
| `get_frames` | Extracts bounded JPEG keyframes (up to 100 frames) for a cached video source. |
| `save_note` | Validates summary JSON and writes plain Markdown, optional atomic notes (`with_atomics=True`), or opt-in Obsidian output (`--obsidian`). |

### Transcription Backends

| Backend | Audio Egress | Behavior & Limits |
|---|---|---|
| `captions-only` | None | Fetches YouTube captions only; fails with `CAPTIONS_UNAVAILABLE` when absent. |
| `local-whisper` | None | Runs `faster-whisper` locally; set `REEL_NOTES_WHISPER_LOCAL_ONLY=1` for strictly offline HuggingFace cache loading. |
| `groq` | Yes (`api.groq.com`) | Uploads extracted mono MP3 (`<= 25 MB`, `<= 7200s`) using your Groq key. |
| `auto` (default) | Conditional | Tries YouTube captions first, then falls back to an available configured backend. |

An optional user-supplied loopback proxy backend is supported via `REEL_NOTES_KEYGATE_URL` (`127.0.0.1`, `localhost`, or `[::1]` with an explicit port only) so credentials remain outside your workspace.

### Credentials, Paths, and macOS Note

- **Configuration priority:** CLI flags, then `REEL_NOTES_*` environment variables, then legacy compatibility aliases (with stderr deprecation notices), then portable XDG directories (`0700`).
- **Credential isolation:** `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, and repository `.env` files are never read. Optional Groq credentials load only from `REEL_NOTES_GROQ_API_KEY`, `GROQ_API_KEY`, or non-symlink `~/.config/reel-notes/.env` (`chmod 600`).
- **macOS external media:** When enabling `--allow-external-media`, pass canonical `/private/tmp/...` paths rather than `/tmp/...` symlinks.

### Defense-in-Depth Controls

These controls reduce common media-processing and prompt-injection risks without claiming complete prompt-injection immunity:

- **Network & SSRF:** Public-IP validation, pinned HTTPS resolution, max 5 redirect hops, and an ephemeral `127.0.0.1:0` validating CONNECT proxy.
- **Filesystem & media:** `O_NOFOLLOW`, ancestor `os.lstat` symlink checks, `clips_dir` containment, container magic-byte and `ffprobe` checks, and `ffmpeg`/`ffprobe` `-protocol_whitelist file,pipe`.
- **Data hygiene:** Secret and URL-query redaction across errors and logs, prompt-injection sanitisation, and XML untrusted-data framing.
- **DRM boundary:** Fails closed with `DRM_PROTECTED`, performs zero decryption or circumvention, and supports openly published public RSS audio fallbacks.

### Plugin Bundles & Local Verification

- **Client bundles:** Claude Code (`.claude-plugin/marketplace.json`, `.claude-plugin/plugin.json`), Codex (`.codex-plugin/plugin.json`), and Antigravity (`.agents/skills/reel-notes/SKILL.md`, [docs/antigravity-setup.md](docs/antigravity-setup.md)).
- **CI workflows:** [pi-boundaries.yml](.github/workflows/pi-boundaries.yml) runs `offline-tests` and the reusable `pi-smoke` boundary suite; [release.yml](.github/workflows/release.yml) builds release artifacts, runs offline pytest and `check_static_leaks.py`, publishes GitHub Releases on `v*` tags, and gates PyPI OIDC publishing.

```bash
python -m build && bash scripts/build-skills.sh && python -m pytest tests --ignore=tests/e2e -m "not live and not paid" -v && python scripts/check_static_leaks.py --dist-dir dist
```

</details>

## FAQ

**Does `reel-notes` require an Obsidian vault?**
No. Default output writes plain Markdown (`.md`) to portable XDG directories with zero YAML frontmatter, zero wikilinks, and zero MOC files. Pass `--obsidian` only if you want Obsidian formatting.

**Why did `get_transcript` return `CAPTIONS_UNAVAILABLE`?**
When `captions-only` is selected (or when no fallback backend is available in `auto` mode), YouTube videos without accessible captions fail closed with `CAPTIONS_UNAVAILABLE`. Install `reel-notes[local-whisper]` or configure a Whisper fallback to transcribe downloaded audio instead.

**Can `reel-notes` download DRM-protected streams?**
No. It fails closed with `DRM_PROTECTED` and removes partial files. Provide an openly published public RSS feed or non-DRM HTTPS audio URL instead.

## Contributing

Open an issue or pull request against `main` on GitHub. Run the local build, offline test suite, and static leak scanner shown under [Reference and configuration](#reference-and-configuration) before submitting changes.

## License

Released under the [MIT License](LICENSE) (Copyright 2026 Aaron Chan). Review [SECURITY.md](SECURITY.md) for supported versions, scope boundaries, and private vulnerability reporting.

<!-- readme-craft:style=agent-workbench palette=slate-sky-amber layout=centered-flow-bento diagram=3-zone-sequence -->
