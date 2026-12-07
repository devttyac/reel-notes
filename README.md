<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/hero-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="assets/hero-light.svg">
  <img alt="reel-notes hero banner showing the media-downloader (v0.1.2) and sumtube (v0.2.0) dual-plugin video download and AI note pipeline" src="assets/hero-light.svg" width="840">
</picture>

# reel-notes

**Download any web video and convert YouTube, local video, or audio into plain-markdown notes with Claude.**

Built for developers, researchers, and AI coding agents who need portable, structured video summaries with zero vendor lock-in.

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Live E2E](https://img.shields.io/github/actions/workflow/status/devttyac/reel-notes/test-live.yml?branch=main)](.github/workflows/test-live.yml)
[![Release](https://img.shields.io/github/v/release/devttyac/reel-notes)](https://github.com/devttyac/reel-notes/releases)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776AB.svg)](plugins/sumtube/requirements.txt)

[Demo](#above-the-fold-demo) · [Quick Start](#quick-start) · [Architecture](#architecture) · [Security](#security--reliability) · [Contributing](#contributing) · [License](#license)

</div>

---

## Above-the-Fold Demo

![reel-notes terminal demo showing media-downloader and sumtube CLI interfaces](assets/demo.gif)

> Caption: `media-downloader` fetches and compresses a source video locally, and `sumtube` turns the recording into a timestamped plain-markdown note.

<details>
<summary>Reproduce this terminal recording locally with Charmbracelet VHS (assets/demo.tape)</summary>

After installing `reel-notes` dependencies and [vhs](https://github.com/charmbracelet/vhs), regenerate [`assets/demo.gif`](assets/demo.gif) from [`assets/demo.tape`](assets/demo.tape):

```bash
vhs assets/demo.tape
```

Commands executed:
1. `python3 plugins/media-downloader/scripts/download.py --help` — `media-downloader` (`0.1.2`) download & compression options
2. `python3 plugins/sumtube/scripts/summarize.py --help` — `sumtube` (`0.2.0`) transcription, chunking, `--compact`, and `--visual` options

</details>

---

## Why reel-notes?

Technical talks and walkthroughs lock code examples, architecture diagrams, and decisions inside linear video timelines. Watching at 2x speed still takes time and leaves nothing searchable.

`reel-notes` separates media capture from LLM summarisation into two decoupled Python 3.10+ CLIs and Claude Code plugins. `media-downloader` wraps `yt-dlp` and `ffmpeg` with zero Python package dependencies and zero API keys, while `sumtube` sanitises and converts captions, audio, or video frames into clean, portable Markdown.

---

## Key Features

| Feature | What It Does | Why It Matters |
|---|---|---|
| **Decoupled 2-plugin design** | Runs `media-downloader` (`0.1.2`) and `sumtube` (`0.2.0`) independently or chained together. | Download from 1,000+ sites without an API key, or summarise local media offline from YouTube. |
| **Four `sumtube` input paths** | Handles YouTube URLs, non-YouTube URLs, local video (`.mp4`, `.mov`, `.mkv`, `.webm`), and local audio (`.mp3`, `.m4a`, `.wav`, `.flac`, `.ogg`, `.aac`, `.opus`). | Direct audio inputs bypass `ffmpeg` completely up to Groq Whisper's 25 MB upload limit. |
| **Multimodal `--visual` pass** | Extracts up to 100 `512px`-wide JPEG frames via `ffprobe`/`ffmpeg` and analyses them with `claude-sonnet-4-6`. | Captures slides, terminal demos, and diagrams that spoken transcripts miss. |
| **Auto-visual signal detector** | Scans transcripts for 8 visual keywords and prompts for a visual re-run when 3 or more match. | Avoids Sonnet multimodal token costs on talking-head videos while flagging diagram-heavy talks. |
| **Chunked & compact modes** | Splits transcripts over 4,000 words (`--max-chunk-words`) with 200-word overlap; `--compact` caps notes at 5 concepts and 3 takeaways. | Handles multi-hour lectures reliably and supports brief executive digests. |
| **Hardened key & input boundary** | Loads `SUMTUBE_API_KEY` from process env or `~/.config/sumtube/.env` only, and flags common prompt-injection patterns in transcripts. | Prevents accidental `ANTHROPIC_API_KEY` billing fallback and warns readers when untrusted transcript text targets the model. |

---

## Quick Start

Install, configure, and run `reel-notes` in three verified steps:

**1. Install system tools, Python dependencies, and Claude Code plugins**

```bash
# macOS (use: sudo apt-get install -y ffmpeg && pip install yt-dlp on Linux)
brew install ffmpeg yt-dlp
pip install -r plugins/sumtube/requirements.txt

# Register the Claude Code marketplace and install both plugins
claude plugin marketplace add .
claude plugin install sumtube@reel-notes && claude plugin install media-downloader@reel-notes
```

**2. Configure API keys and run preflight checks**

Store `SUMTUBE_API_KEY` in your shell environment or `~/.config/sumtube/.env` (`chmod 600`). `sumtube` (`0.2.0`) intentionally ignores `ANTHROPIC_API_KEY` and `plugins/sumtube/.env`.

```bash
export SUMTUBE_API_KEY="sk-ant-your-key"   # or put SUMTUBE_API_KEY=... in ~/.config/sumtube/.env
export GROQ_API_KEY="gsk_your-key"         # optional: enables Groq Whisper fallback

python3 plugins/media-downloader/scripts/setup.py --check
python3 plugins/sumtube/scripts/setup.py --check
```

**3. Download and summarise**

```bash
# In Claude Code:
/media-downloader https://www.youtube.com/watch?v=jNQXAC9IVRw
/sumtube /absolute/path/to/media-downloader-output/<title>_compressed.mp4

# Standalone Python CLIs (local file arguments must be absolute paths):
python3 plugins/media-downloader/scripts/download.py https://www.youtube.com/watch?v=jNQXAC9IVRw
python3 plugins/sumtube/scripts/summarize.py /absolute/path/to/media-downloader-output/<title>_compressed.mp4
```

Expected output:

```text
Preflight checks passed.
...
  Created plain note: /absolute/path/to/Me-at-the-zoo_compressed-Full/Me-at-the-zoo_compressed-Full.md
Done. Note saved to: /absolute/path/to/Me-at-the-zoo_compressed-Full/Me-at-the-zoo_compressed-Full.md
```

---

## Architecture

```mermaid
graph LR
  accDescr: Left-to-right pipeline showing media-downloader (0.1.2) producing compressed MP4 files and sumtube (0.2.0) routing four input types through YouTube captions or Groq Whisper, applying prompt-injection sanitisation before Claude Haiku or optional Sonnet 4.6 visual analysis, and outputting a plain-markdown note.

  subgraph MediaDownloader["media-downloader (0.1.2)"]
    MD["yt-dlp + ffmpeg"] --> MP4["Compressed MP4"]
  end

  subgraph SumTube["sumtube (0.2.0)"]
    YT["YouTube URL"] --> Cap["YouTube Captions"]
    YT -. "fallback" .-> Whisper["Groq Whisper"]
    Web["Non-YouTube URL"] -->|"yt-dlp audio"| Whisper
    Vid["Local Video"] -->|"ffmpeg audio"| Whisper
    Aud["Local Audio <=25 MB"] --> Whisper
    Cap --> San["Prompt-Injection Sanitiser"]
    Whisper --> San
    San --> Haiku["Claude Haiku"]
    YT -. "--visual" .-> Sonnet["Claude Sonnet 4.6"]
    Vid -. "--visual" .-> Sonnet
    Haiku --> Note["Plain-Markdown Note"]
    Sonnet --> Note
  end

  MP4 -.-> Vid
```

*Diagram caption: Decoupled pipeline from `media-downloader` (`yt-dlp` + `ffmpeg`) and four `sumtube` (`0.2.0`) ingestion paths through prompt-injection sanitisation into Claude summarisation and plain Markdown output.*

1. **Media Capture (`media-downloader`):** `download.py` validates either an `https://` URL or an existing absolute local file path, checks free disk space (warning below 500 MB), downloads URLs via `yt-dlp` (`--no-playlist`), and optionally compresses video to H.264/AAC MP4 (`_compressed.mp4`) using `ffmpeg`. Because `--quality` defaults to `None`, `download.py` omits `--format` unless you specify one.
2. **Four-Path Ingestion (`sumtube`):** `transcript.py` classifies each input before requiring `SUMTUBE_API_KEY` so invalid paths fail immediately:
   - **YouTube URLs:** Fetches captions via `youtube-transcript-api`; falls back to `yt-dlp` audio download plus Groq `whisper-large-v3` if captions are unavailable.
   - **Non-YouTube `http(s)://` URLs:** Downloads MP3 audio via `yt-dlp` and transcribes through Groq Whisper.
   - **Local video files (`.mp4`, `.mov`, `.mkv`, `.webm`):** Extracts mono 64k MP3 audio with `ffmpeg` (enforcing the 25 MB Groq limit) and transcribes via Whisper.
   - **Local audio files (`.mp3`, `.m4a`, `.wav`, `.flac`, `.ogg`, `.aac`, `.opus`):** Skips `ffmpeg`, enforces the 25 MB cap, and sends the audio straight to Whisper.
3. **Sanitisation, Summarisation & Language Pinning:** `summariser.py` runs `_sanitise_transcript` (control-char and fixed-point closing-tag stripping, role-tag/token/URL-image replacement, Unicode-normalised fuzzy override detection, and Base64 payload flagging), chunks long inputs above `--max-chunk-words` (default `4000`), verifies a key via `_require_anthropic_key`, and calls `claude-haiku-4-5-20251001` (or `claude-sonnet-4-6` when `--visual` sends up to 100 `512px` JPEG frames). Pass `--language` or set `SUMTUBE_WHISPER_LANGUAGE` to pin Whisper's language instead of relying on auto-detection.
4. **Plain-Markdown Rendering:** `output.py` writes a single portable Markdown note per run with an overview, timestamped key concepts, detailed summary, takeaways, code snippets, timestamp index, and related links—no YAML frontmatter and no `[[wikilinks]]`.

<details>
<summary>CLI flags: summarize.py and download.py</summary>

### `plugins/sumtube/scripts/summarize.py`

| Flag | Default | Purpose |
|---|---|---|
| `url` | Required | YouTube URL, non-YouTube `http(s)://` URL, or absolute local video/audio file path. |
| `--output`, `-o` | `.` | Output directory for generated note folders. |
| `--model`, `-m` | `claude-haiku-4-5-20251001` | Claude model ID for text summarisation (`--visual` uses `claude-sonnet-4-6`). |
| `--api-key` | `None` | Anthropic API key; lookup order: `--api-key` -> `SUMTUBE_API_KEY` (process env) -> `~/.config/sumtube/.env`. `ANTHROPIC_API_KEY` and `plugins/sumtube/.env` are not read. |
| `--max-chunk-words` | `4000` | Maximum words per transcript chunk before multi-chunk consolidation (200-word overlap). |
| `--compact`, `-c` | `False` | Shorter note: max 5 key concepts, 2-paragraph detailed summary, and max 3 takeaways. |
| `--transcript-only` | `False` | Extract and print the timestamped transcript without calling Claude. |
| `--language` | `None` | ISO-639-1 language hint for Groq Whisper (e.g., `en`); overrides `SUMTUBE_WHISPER_LANGUAGE`. |
| `--force`, `-f` | `False` | Re-process YouTube videos even if recorded in `plugins/sumtube/scripts/.history.json`. |
| `--no-obsidian` | `False` | Compatibility no-op; output is always plain Markdown. |
| `--visual` | `False` | Extract up to 100 `512px` JPEG frames and run multimodal summarisation with `claude-sonnet-4-6`. |

### `plugins/media-downloader/scripts/download.py`

| Flag | Default | Purpose |
|---|---|---|
| `source` | Required | `https://` URL to download or absolute path to an existing local file. |
| `--output` | `./media-downloader-output` | Output directory for downloaded and compressed files. |
| `--no-compress` | `False` | Skip `ffmpeg` H.264/AAC compression and keep the source file. |
| `--quality` | `None` | Optional `yt-dlp --format` selector for URL downloads; omitted when `None`. |

</details>

<details>
<summary>Environment variables and key resolution</summary>

| Variable | Plugin(s) | Purpose |
|---|---|---|
| `SUMTUBE_API_KEY` | `sumtube` | Required Anthropic API key (overridden only by `--api-key`). Loaded from process env first, then `~/.config/sumtube/.env` via `plugins/sumtube/scripts/key_loader.py`. |
| `GROQ_API_KEY` | `sumtube` | Optional Groq API key required for Whisper transcription fallback and local media files (process env or `~/.config/sumtube/.env`). |
| `SUMTUBE_WHISPER_LANGUAGE` | `sumtube` | Optional ISO-639-1 language hint for Whisper; overridden by `--language`. |
| `SUMTUBE_LOG_FILE` | `sumtube` | Rotating structured log file path (`1 MB`, 3 backups; default: `./sumtube-run.log`). |
| `SUMTUBE_COOKIES_FILE` | `sumtube` | Path to a Netscape `cookies.txt` file for `yt-dlp` fallback/visual downloads. |
| `SUMTUBE_COOKIES_FROM_BROWSER` | `sumtube` | Browser name for `yt-dlp --cookies-from-browser` (checked after cookies file). |
| `MEDIA_DOWNLOADER_COOKIES_FILE` | `media-downloader` | Path to a `cookies.txt` file for `download.py` (highest precedence). |
| `MEDIA_DOWNLOADER_COOKIES_FROM_BROWSER` | `media-downloader` | Browser name for `download.py --cookies-from-browser` (checked after cookies file). |
| `YTDLP_COOKIES_FILE` | Both | Shared fallback `cookies.txt` path when plugin-specific file variables are unset. |
| `YTDLP_COOKIES_FROM_BROWSER` | Both | Shared fallback browser name when cookie files and plugin-specific browser variables are unset. |
| `REEL_NOTES_RUN_YOUTUBE_LIVE` | Test suite | Set to `1` to enable `@pytest.mark.youtube` live E2E tests locally. |

`sumtube` `0.2.0` removes `ANTHROPIC_API_KEY` fallback and `plugins/sumtube/.env` loading; both are intentionally ignored.

</details>

<details>
<summary>Verification suites and distribution channels</summary>

### Automated Test Suites

| Suite | Command | Scope |
|---|---|---|
| Offline E2E & smoke | `pytest tests/e2e -m "not live and not paid" -v` | Manifest validation, failure modes, flag parsing, key detection, and local `zoo.webm` compression. |
| E2E key-detection checks | `pytest tests/e2e/test_conftest_key_detection.py -v` | Offline validation of `conftest.py` key detection across process env and `~/.config/sumtube/.env`. |
| `sumtube` unit tests | `pytest plugins/sumtube/tests -v` | Public `sumtube` helpers, cookie precedence, 8-keyword `_signal_scan`, and injection hardening. |
| Injection-hardening boundary | `pytest plugins/sumtube/tests/test_injection_hardening.py -v` | Offline keyless boundary suite covering key location, `_require_anthropic_key`, 11 smoke-test payloads, benign/hex-hash preservation, and `FLAGGED_NOTE_WARNING`. |
| `media-downloader` unit tests | `pytest plugins/media-downloader/tests -v` | Input validation, compression, and cookie flag injection. |
| Live (free) E2E | `pytest tests/e2e -m "live and not paid" -v` | Network checks without Anthropic or Groq credit spend. |
| Live + paid E2E | `pytest tests/e2e -m "live and paid" -v` | End-to-end live transcription and Claude summarisation checks. |

### Distribution Channels

- **GitHub Repository & Releases:** Tagged `v*` releases run `scripts/build-skills.sh` to attach `dist/sumtube.skill` and `dist/media-downloader.skill`.
- **Claude Code Plugin Marketplace:** Defined in `.claude-plugin/marketplace.json`.
- **Codex Manifest:** Defined in `.codex-plugin/plugin.json`.
- **Not published to PyPI, npm, or Docker.**

</details>

---

## Security & Reliability

`reel-notes` treats transcripts, filenames, and remote URLs as untrusted inputs:

- **Subprocess safety:** Every `yt-dlp`, `ffmpeg`, and `ffprobe` call runs with `shell=False` and list-form arguments. `transcript.py` rejects `../`, `//`, null bytes, and shell metacharacters before invoking `ffmpeg`.
- **Path containment:** `output.py` verifies via `os.path.realpath` that generated note directories remain inside the requested `--output` directory.
- **Prompt-injection hardening (`sumtube 0.2.0`):** `summariser.py` sanitises untrusted transcript text before wrapping transcripts in `<transcript_content>` and frames in `<video_frames>`:
  - Strips ASCII control characters (retaining `\t` and `\n`) and runs fixed-point removal of closing delimiter tags (`</transcript_content>`, `</video_frames>`) until unchanged so split or nested tags cannot exit the wrapper early.
  - Replaces chat-template tokens (`</s>`, `<|im_end|>`, `<|im_start|>`, `<|endoftext|>`), line-leading `system:` prefixes, fake role/instruction tags (`<system_instruction>`, `</user_input>`, etc.), and external `http(s)://` Markdown images with `[SumTube flagged: text addressed to an AI was removed]`.
  - Runs Unicode-normalised fuzzy override detection (`_normalise_for_matching` applies NFKC, strips invisible `Cf` format characters, collapses letter-spaced smuggling, and lowercases) with `difflib.SequenceMatcher` at a `0.85` similarity threshold, replacing flagged spans while keeping unflagged original wording intact.
  - Flags Base64 runs of `>= 80` characters as `[SumTube flagged: encoded block of {n} characters removed]`, while excluding hex-only checksums and digests.
  - Prepends `FLAGGED_NOTE_WARNING` (`"This video's transcript contained text addressed to an AI. SumTube flagged it, and this note does not follow it."`) deterministically once to `overview` across every path (single, chunked, compact, and visual) whenever any span was flagged, backed by a `SYSTEM_PROMPT` non-compliance rule. This filter targets common injection variants and is not a guarantee against paraphrases, other languages, or homoglyphs; benign videos quoting attack phrases also trigger the warning.
- **Breaking key location, lookup order & `0.1.x` migration (`sumtube 0.2.0`):**
  - `summarize.py` resolves Anthropic credentials strictly as `--api-key` -> `SUMTUBE_API_KEY` (process env) -> `~/.config/sumtube/.env` (`plugins/sumtube/scripts/key_loader.py`).
  - `ANTHROPIC_API_KEY` and `plugins/sumtube/.env` are **intentionally ignored** everywhere in `sumtube`; `summariser.py` `_require_anthropic_key` rejects missing keys before creating an `Anthropic` client, blocking the `anthropic` SDK's implicit `ANTHROPIC_API_KEY` environment fallback.
  - Both `plugins/sumtube/scripts/setup.py --check` and the `SessionStart` hook (`plugins/sumtube/hooks/scripts/check-setup.sh`, invoked via quoted `"${CLAUDE_PLUGIN_ROOT}/hooks/scripts/check-setup.sh"` in `plugins/sumtube/hooks/hooks.json`) verify `SUMTUBE_API_KEY` in process env or `~/.config/sumtube/.env`.
  - **Migrating from `0.1.x`:** Run `mkdir -p ~/.config/sumtube && mv plugins/sumtube/.env ~/.config/sumtube/.env`, rename `ANTHROPIC_API_KEY` to `SUMTUBE_API_KEY` inside that file, set `chmod 600 ~/.config/sumtube/.env`, update any shell exports to `SUMTUBE_API_KEY`, and verify with `python3 plugins/sumtube/scripts/setup.py --check`.
- **YouTube bot-gate authentication:** When YouTube requests sign-in verification, supply a `cookies.txt` file or browser name via the `*_COOKIES_FILE` or `*_COOKIES_FROM_BROWSER` environment variables.

---

## FAQ

<details>
<summary>Why does summarize.py accept --no-obsidian if the output is always plain Markdown?</summary>

`--no-obsidian` is retained as a compatibility flag and acts as a deliberate no-op. `output.py` always renders portable plain Markdown without YAML frontmatter or `[[wikilinks]]`.

</details>

<details>
<summary>Why does sumtube ignore ANTHROPIC_API_KEY and plugins/sumtube/.env in 0.2.0?</summary>

Claude Code's sandbox injects an empty `ANTHROPIC_API_KEY` into child processes, and the `anthropic` Python SDK silently reads `ANTHROPIC_API_KEY` when no key is passed—which can switch a Claude Code subscriber to API billing if set. In `0.2.0`, `_require_anthropic_key` in `summariser.py` blocks that fallback, `plugins/sumtube/scripts/key_loader.py` reads `~/.config/sumtube/.env` outside the plugin folder (after process env), and both `plugins/sumtube/scripts/setup.py --check` and `plugins/sumtube/hooks/scripts/check-setup.sh` (quoted via `"${CLAUDE_PLUGIN_ROOT}/hooks/scripts/check-setup.sh"` in `plugins/sumtube/hooks/hooks.json`) check `SUMTUBE_API_KEY` only.

</details>

<details>
<summary>What happens when extracted audio exceeds 25 MB or visual keywords appear?</summary>

`transcript.py` enforces Groq Whisper's 25 MB (`26,214,400` bytes) upload limit on both `ffmpeg`-extracted MP3s and direct local audio files, raising `AudioFileTooLargeError` before upload. Separately, if you run without `--visual` and the transcript contains at least 3 of the 8 visual signal keywords (`diagram`, `architecture`, `code`, `slide`, `screen`, `demo`, `let me show`, `as you can see`), `summarize.py` prompts `[y/N]` to re-run with `claude-sonnet-4-6`.

</details>

---

## Contributing

1. Fork `devttyac/reel-notes` and create a feature branch (`git checkout -b feat/your-change`).
2. Run the offline verification suites before opening a pull request:
   - `pytest tests/e2e -m "not live and not paid" -v`
   - `pytest plugins/sumtube/tests -v`
   - `pytest plugins/media-downloader/tests -v`
3. Open a pull request describing the change, affected plugin(s), and observed test output.

## License

Released under the [MIT License](LICENSE).
