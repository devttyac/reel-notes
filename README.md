# reel-notes

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg?style=flat-square)](LICENSE)
[![CI](https://img.shields.io/github/actions/workflow/status/devttyac/reel-notes/pi-boundaries.yml?branch=main&style=flat-square&label=CI)](.github/workflows/pi-boundaries.yml)
[![Python](https://img.shields.io/badge/python-%3E%3D3.11-3776ab.svg?style=flat-square)](pyproject.toml)

[What It Solves](#what-it-solves) · [Quick Start](#quick-start) · [Architecture](#architecture) · [Reference](#reference-and-configuration) · [Security](SECURITY.md)

Turn YouTube videos, podcast feeds, and local recordings into structured, timestamped Markdown notes inside your existing AI client with no summarisation API key and fail-closed security boundaries.

> [!IMPORTANT]
> **Trust Boundary & Host-AI Scope:** `reel-notes` treats all media metadata, transcripts, RSS feeds, and video frames as untrusted input. It validates URLs, confines file writes, and wraps extracted content in XML delimiters before returning it to your host AI client, which performs summarisation using your existing subscription. Defense-in-depth controls lower risk without guaranteeing absolute prompt-injection immunity in downstream language models.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/trust-boundary-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="assets/trust-boundary-light.svg">
  <img alt="Four-layer value-stepped trust boundary stack separating untrusted media inputs from acquisition containment, transcription and prompt-injection framing, and validated local Markdown notes" src="assets/trust-boundary-light.svg" width="840">
</picture>

## What It Solves

Researchers, analysts, and learners who turn talks, podcasts, and screen recordings into study notes typically stitch together separate downloaders, transcript scrapers, frame extractors, and paid summarisation API keys. That manual pipeline slows down note-taking and exposes local files and credentials to untrusted media metadata.

`reel-notes` runs as a single standalone stdio MCP server across Claude Code, Codex, and Antigravity CLI. Paste a YouTube URL, RSS feed, online clip, or local file path inside your chat client to generate a standalone `.md` summary note containing an Overview, Key Concepts, Detailed Summary, optional Code Snippets, Actionable Takeaways, a Timestamps Index, and a References table. Enable `with_atomics=true` to emit per-concept notes alongside the parent file. Plain Markdown is the default; add `--obsidian` only when you want YAML frontmatter, scoped `[[wikilinks]]`, and a `MOC` note.

## Security & Operational Guarantees

<table>
  <tr>
    <td width="50%"><strong>SSRF &amp; Pinned HTTPS</strong><br>Enforces HTTPS-only public DNS checks, 5-hop redirect caps, pinned TLS connections, and an ephemeral authenticated <code>127.0.0.1:0</code> CONNECT proxy for <code>yt-dlp</code>.</td>
    <td width="50%"><strong>Path Containment &amp; Atomic Writes</strong><br>Walks path segments against symlinks, opens clips with <code>O_NOFOLLOW</code> and magic-byte checks, and commits <code>0600</code> files via <code>os.replace</code>.</td>
  </tr>
  <tr>
    <td width="50%"><strong>Strict Schema &amp; Server-Owned Year</strong><br>Rejects host-supplied publication years (Rule R13) and unknown JSON fields; redacts dangerous URI schemes, spoofed tags, and external image URLs.</td>
    <td width="50%"><strong>Bounded Caches &amp; Scrubbed Logs</strong><br>Caps transcript pages, extracted keyframes, and summary JSON size; sweeps expired caches at startup and scrubs secrets and query values from logs.</td>
  </tr>
</table>

## Quick Start

1. **Install media binaries (and optional local transcription):**

   Requires Python `>=3.11`, `yt-dlp`, and `ffmpeg` (which includes `ffprobe`) on `PATH`.

   ```bash
   brew install yt-dlp ffmpeg   # macOS (or: apt install yt-dlp ffmpeg on Linux)
   pip install 'reel-notes[local-whisper]'   # optional offline Whisper extra
   ```

2. **Register the stdio MCP server in your client config:**

   Automated PyPI publishing is gated behind the repository variable `ENABLE_PYPI_PUBLISH == 'true'`. Until a release is published to PyPI, install from a local checkout or a `.whl` / `.tar.gz` artifact attached to a [GitHub Release](https://github.com/devttyac/reel-notes/releases).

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

   Once published on PyPI, replace `args` with `["reel-notes"]`. For Antigravity CLI setup details, see [docs/antigravity-setup.md](docs/antigravity-setup.md).

3. **Verify startup with `health()`:**

   Call `health()` inside your MCP client to confirm binaries, writable XDG directories, and active audio egress settings:

   ```json
   {
     "version": "2.0.0",
     "ffmpeg": "ok",
     "ffprobe": "ok",
     "yt_dlp": "ok",
     "whisper_backend": "auto",
     "whisper_local_only": false,
     "groq_key_configured": false,
     "external_audio_egress": true,
     "output_dir_ok": true,
     "clips_dir_ok": true,
     "cache_dir_writable": true,
     "state_file": "unconfigured"
   }
   ```

   Then pass a YouTube URL to `get_transcript`, or run `download_media` -> `get_transcript` (plus optional `get_frames` for video) -> `get_summary_instructions` -> `save_note`.

## Architecture

Each stdio tool call executes sequentially under a process lock while redirecting `stdout` to `stderr`, preventing protocol corruption. Startup creates `0700` XDG directories, initialises a `0600` rotating log (`1 MB x 3`), and sweeps expired transcript, frame, and metadata caches.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/pipeline-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="assets/pipeline-light.svg">
  <img alt="Three-column execution pipeline across the seven stdio MCP tools showing ingest and check, extract and frame, and validate and save with stdout JSON-RPC isolation and redacted 0600 logs" src="assets/pipeline-light.svg" width="840">
</picture>

<details>
<summary>Mermaid sequence diagram source</summary>

```mermaid
sequenceDiagram
  accDescr: User link passes through host AI client, 7-tool stdio reel-notes MCP server, pinned media acquisition or Whisper transcription, sanitiser and schema checks, and atomic local Markdown note storage.
  participant User as User
  participant Host as Host AI Client
  participant MCP as reel-notes MCP
  participant Net as Media or Whisper
  participant Guard as Sanitiser and Schema
  participant Disk as Local Notes Disk
  User->>Host: Paste link or path
  Host->>MCP: health / list_pending
  MCP-->>Host: Status and queue entries
  opt Non-YouTube or RSS
    Host->>MCP: download_media(url, mode)
    MCP->>Net: Pinned HTTPS or proxy
    Net-->>MCP: Media stream
    MCP->>Disk: Save 0600 clip
    MCP-->>Host: file_path and metadata
  end
  Host->>MCP: get_transcript(source)
  MCP->>Net: Captions or Whisper
  Net-->>MCP: Raw transcript text
  MCP->>Guard: Strip, redact, XML frame
  Guard-->>MCP: Bounded framed page
  MCP-->>Host: Paginated transcript
  opt Video frames requested
    Host->>MCP: get_frames(source)
    MCP->>Disk: Extract 512px JPEGs
    MCP-->>Host: Bounded frame page
  end
  Host->>MCP: get_summary_instructions(id)
  MCP-->>Host: Rules and JSON schema
  Host->>Host: Synthesise summary JSON
  Host->>MCP: save_note(id, summary)
  MCP->>Guard: Validate schema and R13
  Guard-->>MCP: Approved note payload
  MCP->>Disk: Atomic 0600 Markdown write
  MCP-->>Host: Saved file paths
  Host-->>User: Deliver note summary
```

*End-to-end stdio MCP execution flow across all seven `reel-notes` tools with stdout JSON-RPC isolation, XML prompt-injection framing, server-owned publication year locking, and atomic `0600` disk writes.*

</details>

## Reference and Configuration

<details>
<summary>MCP tools, transcription backends, safeguards, CLI/env options, and CI</summary>

### MCP Tools (7)

| Tool | Purpose |
|---|---|
| `health()` | Reports versions, `ffmpeg`/`ffprobe`/`yt-dlp` status, Whisper mode, `external_audio_egress`, directory writability, and `state_file` status. |
| `list_pending()` | Lists up to 10 queued entries from an optional advisory-locked `--state-file` JSON queue. |
| `download_media(url, mode="video")` | Downloads HTTPS media or `defusedxml`-parsed RSS enclosures into `clips_dir`, normalises `.mp4`/`.mp3`, and writes a `0600` metadata sidecar. DRM streams fail closed with `DRM_PROTECTED`. |
| `get_transcript(source, page=1, mode="full", force=False)` | Fetches YouTube captions or transcribes audio via the configured Whisper backend (`local-whisper`, Groq, or loopback proxy) from a YouTube URL, local `file_path`, `queue:<id>`, or cached `source_id` (when `force=False`). Returns bounded pages (`<=4,000` words / `<=28,000` chars) wrapped in `<transcript_content>` and `<video_metadata>`. |
| `get_summary_instructions(source_id)` | Returns platform-aware rules, `obsidian_mode`, sanitisation flags, and the strict JSON schema example. |
| `get_frames(source, page=1, max_frames=None)` | Extracts up to `100` `512px` JPEGs (`<=20`/page, `<=512 KB`/frame, `<=10 MB`/page) via whitelisted `ffmpeg` (`file,pipe` protocols only) wrapped in `<video_frames>`. |
| `save_note(source_id, summary, with_atomics=False, force=False)` | Validates `<=200 KB` JSON against `note_schema.py`, checks duplicates and collisions, neutralises unsafe URIs/images, writes atomic Markdown, and updates `history.json` (plus `--state-file` when configured). |

### Transcription Backends & Audio Egress

- **`auto` (default):** Tries YouTube captions first, then falls back to a configured loopback keygate proxy (if its `/health` reports `present`), direct Groq (if a Groq key is configured), or `local-whisper`. Note that `health()` reports `external_audio_egress: true` whenever `whisper_backend` is `auto`, even when captions or local Whisper handle the request without uploading audio.
- **`captions-only`:** Uses `youtube-transcript-api` only (`external_audio_egress: false`). Returns `CAPTIONS_UNAVAILABLE` if captions are missing.
- **`local-whisper`:** Runs `faster-whisper` offline (`external_audio_egress: false`) with 13 allowlisted models and optional `--whisper-local-only`.
- **`groq` / loopback keygate proxy:** Uploads extracted audio (`<=25 MB`, `<=7,200s`, `120s` timeout; `external_audio_egress: true`). The loopback proxy validator accepts only `http://127.0.0.1`, `localhost`, or `[::1]` with an explicit port.

### Key Isolation & Local Containment

- **Key isolation:** `reel-notes` never reads `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, or repository `.env` files. Only allowlisted Groq variables or `~/.config/reel-notes/.env` (`0600`) are checked when direct Groq transcription is used.
- **External media & macOS `/private/tmp/...`:** By default, local files outside `clips_dir` fail with `OUTSIDE_CLIPS`. Passing `--allow-external-media` permits regular non-symlink files verified by container magic bytes and logs basename-only references. Because every path segment from `/` is checked for symlinks on external media, `/tmp/...` fails as `SYMLINK` on macOS while `/private/tmp/...` passes (configured directories allow macOS depth-1 `/tmp` and `/var` symlinks).
- **Cache TTL sweeps:** Startup prunes `transcripts/` (`24h`, `200` files, `100 MB`), `frames/` (`2h`, `8` dirs), and `media-meta/` (`7d`, `200` files).

### CLI Flags & Environment Variables

Flags override `REEL_NOTES_*` environment variables, which override portable XDG defaults (`~/.local/share/reel-notes`, `~/.cache/reel-notes`, `~/.config/reel-notes`).

| Flag | Env Var | Default / Bounds |
|---|---|---|
| `--output-dir`, `--clips-dir` | `REEL_NOTES_OUTPUT_DIR`, `REEL_NOTES_CLIPS_DIR` | `$XDG_DATA_HOME/reel-notes/{notes,clips}` |
| `--cache-dir`, `--config-dir` | `REEL_NOTES_CACHE_DIR`, `REEL_NOTES_CONFIG_DIR` | `$XDG_CACHE_HOME/reel-notes`, `$XDG_CONFIG_HOME/reel-notes` |
| `--history-file`, `--log-file`, `--state-file` | `REEL_NOTES_HISTORY_FILE`, `REEL_NOTES_LOG_FILE`, `REEL_NOTES_STATE_FILE` | `<cache_dir>/history.json`, `<cache_dir>/reel-notes.log`, unconfigured |
| `--obsidian`, `--allow-external-media`, `--allow-browser-cookies` | Matching `REEL_NOTES_*` flags | `false` |
| `--whisper-backend`, `--whisper-model`, `--whisper-local-only` | Matching `REEL_NOTES_*` flags | `auto`, `whisper-large-v3-turbo`, `false` |
| `--keygate-url` | `REEL_NOTES_KEYGATE_URL` | `http://127.0.0.1:4195` (loopback HTTP + port) |
| `--max-filesize-mb`, `--download-timeout` | Matching `REEL_NOTES_*` flags | `500` (`1..2048`), `300` (`10..1800`) |
| `--rss-max-bytes`, `--min-free-disk-mb` | Matching `REEL_NOTES_*` flags | `5242880` (`65536..20971520`), `500` (`100..10240`) |
| `--ytdlp-path`, `--ffmpeg-path`, `--ffprobe-path` | Matching `REEL_NOTES_*` flags | `shutil.which` |
| *(env only)* | `REEL_NOTES_COOKIES_FILE`, `REEL_NOTES_COOKIES_FROM_BROWSER` | `None` (browser cookies require `--allow-browser-cookies`) |
| *(env only)* | `REEL_NOTES_GROQ_API_KEY`, `GROQ_API_KEY` | `None` (allowlisted for Groq backend only) |

### CI Workflows

- [`.github/workflows/pi-boundaries.yml`](.github/workflows/pi-boundaries.yml): Runs offline prompt-injection boundary smoke tests, offline `pytest`, and `scripts/check_static_leaks.py` on Python `3.12`.
- [`.github/workflows/release.yml`](.github/workflows/release.yml): Builds `.whl`, `.tar.gz`, and `.skill` release artifacts, runs offline tests and leak checks on Python `3.12`, and gates PyPI OIDC publishing on `ENABLE_PYPI_PUBLISH == 'true'`.

</details>

## FAQ

**Do I need an OpenAI or Anthropic API key?**
No. Your MCP host client summarises the sanitised transcript and optional keyframes using your existing subscription.

**Does `auto` mode guarantee zero audio uploads?**
No. `auto` checks captions first, then falls back to configured Whisper backends, so `health()` reports `external_audio_egress: true`. Set `--whisper-backend captions-only` or `--whisper-backend local-whisper` to prohibit audio egress.

**Why does `save_note` reject a `year` field from the model?**
Rule R13 enforces server-owned publication years verified from source metadata (`1990` through the current year), preventing fabricated dates.

**Can it process DRM-protected streams?**
No. Protected streams fail closed with `DRM_PROTECTED`.

## Contributing

1. Fork the repository and install dev dependencies: `python -m pip install -e ".[dev]" build`.
2. Run offline verification before opening a pull request:

   ```bash
   python -m pytest tests --ignore=tests/e2e -m "not live and not paid" -v
   python -m build && bash scripts/build-skills.sh
   python scripts/check_static_leaks.py --dist-dir dist
   ```

3. Keep changes synthetic-only—never commit real API keys, cookies, or private recordings.

## License

Released under the [MIT License](LICENSE). See [Security](SECURITY.md) for supported versions and GitHub Private Vulnerability Reporting (note that `SECURITY.md` and `docs/antigravity-setup.md` live in the GitHub repository and are excluded from the sdist archive).

<!-- readme-craft:style=blueprint-spec palette=slate-indigo-amber layout=left-aligned-stack-bento diagram=layer-stack-sequence -->
