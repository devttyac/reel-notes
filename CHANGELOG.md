# Changelog

## Unreleased

### Fixes

- **Filter non-ERROR MCP SDK handshake noise from rotating logs (`src/reel_notes/mcp_server.py`):** `_ReelNotesLogFilter` drops `levelno < logging.ERROR` records from `mcp`/`mcp.*` loggers and from `root` records originating inside `/mcp/` (catching `mcp.shared.session`'s root-logged `logging.warning(...)` validation dumps on newer `server/discover` probes and pre-init `notifications/roots/list_changed`). `configure_logging()` also sets `logging.getLogger("mcp").setLevel(logging.ERROR)`. `ERROR`/`CRITICAL` events and all `reel_notes.*` logs remain intact.
- **Ignore rotated log backups (`.gitignore`):** Added `*.log.*` alongside `*.log`.
- **Regression test (`tests/test_health_and_config.py`):** Added `test_mcp_sdk_non_error_logs_filtered_from_run_log`.

## v2.0.0 — 2026-12-17

Standalone, vault-decoupled 7-tool stdio MCP server (`reel-notes` / `uvx reel-notes`, Python >= 3.11) replacing the v1 two-plugin shell architecture.

### Highlights

- **Unified 7-tool stdio MCP server (`reel_notes.mcp_server`):** Exposes `health`, `list_pending`, `download_media`, `get_transcript`, `get_summary_instructions`, `get_frames`, and `save_note` with strict stdout JSON-RPC isolation (logs and diagnostics routed to `stderr` + `0600` rotating log file with secret/URL-query redaction).
- **Host-AI summarisation:** Summarisation runs on the host AI client. `ANTHROPIC_API_KEY` and `OPENAI_API_KEY` are never read or required.
- **Plain Markdown default + opt-in `--obsidian`:** Renders standalone plain Markdown notes by default (zero YAML frontmatter, zero `[[wikilinks]]`, zero MOC files); `--obsidian` / `REEL_NOTES_OBSIDIAN=1` enables frontmatter, `output_dir`-scoped `[[wikilinks]]`, and MOC files.
- **SSRF & media-acquisition guardrails (`downloader.py`, `sources.py`):** HTTPS-only URLs, `@` userinfo rejection, DNS/IP pinning on initial requests and up to 5 redirect hops, ephemeral `127.0.0.1` validating CONNECT proxy for `yt-dlp` with `[protocol^=https]` format filters, `defusedxml` RSS parsing, `500 MB` size / disk-space / `300s` timeout bounds, server-env-only opt-in cookies, fail-closed `DRM_PROTECTED` handling, `clips_dir` containment (`--allow-external-media` opt-in), `O_NOFOLLOW` symlink checks, and container magic-byte verification.
- **Transcription & bounded frames (`transcription/`, `transcript_store.py`, `frames.py`):** YouTube captions (`youtube-transcript-api`), optional `local-whisper` (`faster-whisper` with allowlisted models and `REEL_NOTES_WHISPER_LOCAL_ONLY`), Groq direct, and validated loopback `llm-keygate` proxy; bounded paginated transcript cache (`<= 4,000` words / `<= 28,000` chars per page, 200-entry cap) and bounded keyframe extraction (`get_frames(source, page=1, max_frames=None)`, max 100 frames, 20/page, 512 KB/frame, 10 MB/page).
- **Schema, collision & PI hardening (`note_schema.py`, `sanitiser.py`, `output.py`):** Strict `additionalProperties: false` summary validation (`R13` server-owned `published_year`, compact-mode bounds of `<= 5` key concepts and `<= 3` takeaways), pre-write filename/folder collision guard (`COLLISION`), transcript/metadata injection scanning with deterministic `FLAGGED_NOTE_WARNING`, canonical URI/external-image neutralisation, and dynamic backtick code fences.
- **Multi-harness distribution & static hygiene:** Added `.claude-plugin/`, `.codex-plugin/`, `.mcp.json`, `skills/reel-notes/`, `.agents/skills/reel-notes/`, `scripts/build-skills.sh`, `[tool.hatch.build.targets.sdist]` test/secret exclusions in `pyproject.toml`, and `scripts/check_static_leaks.py` scanning repository, wheel, sdist, and `.skill` archives.

## Versioning scheme

reel-notes uses two version axes, by design:

- **`/.claude-plugin/plugin.json` `version`** — the **repo release tag**. Bumped on every public release of the marketplace as a whole (currently 0.1.8).
- **`/plugins/<name>/.claude-plugin/plugin.json` `version`** — the **per-plugin semver**. Bumped only when that specific plugin's behaviour, manifest, or runtime contract changes. As of 0.1.8: `sumtube` is at 0.1.7 (transcript.py portability fix), `media-downloader` is at 0.1.1 (compression suffix fix).

Per-plugin versions therefore lag the repo tag whenever a release contains no changes to that plugin. This is intentional: it lets each plugin advertise its own stability independently to users who install only one of them via `claude plugin install <name>@reel-notes`. Section headers below are repo-release versions; per-plugin bumps are noted inline.

## Unreleased — sumtube 0.2.1: blocked key folder stops with exit 4

- `plugins/sumtube/scripts/key_loader.py`: when the operating system refuses to read `~/.config/sumtube` (or its `.env`), sumtube prints one line to stderr and exits with code 4. No traceback. A missing file still behaves as before (nothing loaded).
- **User-visible change:** when the key folder is blocked, keys set in the environment are no longer used and sumtube stops instead. Previously a blocked folder looked like "no file" and an exported `SUMTUBE_API_KEY` carried on silently; an unreadable `.env` file raised a traceback. This happens, for example, inside AI tools whose sandbox blocks the folder (Codex CLI, Antigravity). Run sumtube from Claude Code or a normal terminal.
- `plugins/sumtube/scripts/setup.py`, `plugins/sumtube/skills/sumtube/SKILL.md`, `plugins/sumtube/README.md`: document exit code 4; SKILL.md tells the agent to stop and not ask the user to re-create keys.
- `plugins/sumtube/tests/test_injection_hardening.py`: adds `TestKeyFolderBlocked` (blocked folder and blocked file exit 4 with one line and no traceback, even with an environment key; readable and absent files unchanged).
- `plugins/sumtube/.claude-plugin/plugin.json`: version 0.2.0 → 0.2.1.

## Unreleased — BREAKING: sumtube key location and prompt-injection hardening

**Breaking change for existing sumtube installs.** `sumtube` plugin bumped to v0.2.0. The repo release tag (root `plugin.json`) is not bumped here; it moves when this is released.

What breaks:

- sumtube no longer reads a `.env` file inside the plugin folder. Keys load only from the process environment and from `~/.config/sumtube/.env`. There is no fallback to the old file.
- sumtube no longer accepts `ANTHROPIC_API_KEY`. Only `SUMTUBE_API_KEY` is read. This closes a trap: the Anthropic SDK reads `ANTHROPIC_API_KEY` by itself when given no key, so an unset `SUMTUBE_API_KEY` could make sumtube pick it up by accident (if that variable is set, Claude Code may switch a subscriber to API billing). A missing key is now an error, and no Anthropic client is built without one.

Migration steps:

1. Create the folder: `mkdir -p ~/.config/sumtube`
2. Move your key file there: `mv plugins/sumtube/.env ~/.config/sumtube/.env`
3. In that file, rename `ANTHROPIC_API_KEY` to `SUMTUBE_API_KEY` (if it used the old name). Keep `GROQ_API_KEY` as it is.
4. Restrict permissions: `chmod 600 ~/.config/sumtube/.env`
5. If you export `ANTHROPIC_API_KEY` in your shell for sumtube, export `SUMTUBE_API_KEY` instead.
6. Check: `python plugins/sumtube/scripts/setup.py --check`

Prompt-injection hardening of the transcript cleaner (a filter for common variants, not a guarantee; the model's own resistance remains the main defence):

- `plugins/sumtube/scripts/summariser.py`: `_sanitise_transcript` now matches override phrases ("ignore all previous instructions", "reveal your system prompt", "reply only with ...") loosely instead of by exact string. Matching runs on a private normalised copy (Unicode NFKC, invisible characters removed, letter-spaced words collapsed, lowercased) with `difflib` at a 0.85 similarity threshold. Each flagged span is replaced by a visible marker rather than deleted silently. Runs of 80 or more Base64 characters are flagged, except hex-only runs such as checksums. Closing-tag stripping (`</transcript_content>`, `</video_frames>`) repeats until stable.
- `SYSTEM_PROMPT` gains a rule: text addressed to an AI is named in one line and not followed.
- When the cleaner flags anything, sumtube's own code puts one warning line at the start of the note's overview, on every path (single, chunked, compact, visual). A harmless false flag, for example a video about prompt injection that quotes an attack phrase, also shows the warning.
- `plugins/sumtube/scripts/key_loader.py` (new): the shared key-file loader used by `setup.py` and `summarize.py`.
- `plugins/sumtube/scripts/setup.py`, `summarize.py`, `hooks/scripts/check-setup.sh`, `.env.example`, `skills/sumtube/SKILL.md`: accept `SUMTUBE_API_KEY` only; messages and help text updated.
- `plugins/sumtube/tests/test_public_sumtube.py`: new keyless, offline application-boundary tests (key location, key guard, cleaner on the 11 applicable smoke-test payloads, benign and hash text unchanged, flagged-note warning on each path). These are offline regression evidence, not evidence that a live model resisted injection. Setup tests rewritten to use a temporary `HOME`.
- `tests/e2e/`: key checks follow the new rule; a path-error test no longer reads the real home folder.
- `README.md`, `plugins/sumtube/README.md`, `MANUAL_CHECKLIST.md`: new key location, migration steps, honest description of the hardening.

## v0.1.11 — 2026-05-20

- `plugins/media-downloader/scripts/download.py`: optional `--cookies-from-browser` support added. Lookup order is `MEDIA_DOWNLOADER_COOKIES_FROM_BROWSER` → `YTDLP_COOKIES_FROM_BROWSER`. This is the practical fix for YouTube's `Sign in to confirm you're not a bot` challenge when a signed-in local browser session exists.
- `plugins/media-downloader/tests/test_public_media_downloader.py`: command-shape regression test added for cookie-flag injection.
- `plugins/media-downloader/README.md`: documents browser-cookie configuration and the authenticated-download fallback for YouTube's bot gate.
- `media-downloader` plugin bumped to v0.1.2.

## Unreleased — cookies.txt auth fallback

- `plugins/media-downloader/scripts/download.py`: adds cookies-file auth precedence (`MEDIA_DOWNLOADER_COOKIES_FILE` → `YTDLP_COOKIES_FILE`) ahead of browser-cookie extraction. This supports exported `cookies.txt` files when Keychain/browser-session access is unreliable.
- `plugins/media-downloader/tests/test_public_media_downloader.py`: adds regression coverage for `--cookies <file>` injection and precedence over browser-cookie auth.
- `plugins/media-downloader/README.md`: documents cookies-file configuration and the auth resolution order.
- `plugins/sumtube/scripts/summarize.py`: adds the same yt-dlp cookies-file fallback for Whisper fallback and `--visual` downloads (`SUMTUBE_COOKIES_FILE` → `YTDLP_COOKIES_FILE`).
- `plugins/sumtube/tests/test_public_sumtube.py`: adds public SumTube cookie-file resolution and command-shape regression tests.
- `plugins/sumtube/README.md`: documents cookies-file support for yt-dlp-authenticated downloads.
- `tests/e2e/conftest.py`: YouTube-marked live tests now require `REEL_NOTES_RUN_YOUTUBE_LIVE=1`. The deterministic local webm fixture remains the default regression gate; live YouTube extraction stays available as an explicit manual smoke path.

## v0.1.10 — 2026-05-07

- Maintenance release: drift resolution sync (plugin.json, hooks.json, test_manifest_structure.py updates)

## Unreleased — visual-detector unit test + doc cleanup

- Adds `plugins/sumtube/tests/test_signal_scan.py` covering `summariser._signal_scan` directly: zero/one/two keywords return below threshold; 3+ keywords trigger the offer signal; case-insensitivity; multi-word phrase keywords (`"let me show"`, `"as you can see"`); deduplication (same keyword counted once regardless of repetitions). The detector is what gates the post-delivery "Re-run with visual summary?" prompt — gating logic is interactive and stays in `MANUAL_CHECKLIST.md`, but the keyword scan itself is now regression-protected.
- `plugins/sumtube/skills/sumtube/SKILL.md`: exit-code 1 description corrected to mention both `SUMTUBE_API_KEY` and `ANTHROPIC_API_KEY` (was previously biased toward only `ANTHROPIC_API_KEY`, which is masked under Claude Code's sandbox).

## Unreleased — failure-path + manifest-structure tests

Two new offline-friendly test modules; no plugin behaviour changes.

- **Failure-path tests** (`tests/e2e/test_failure_modes.py`): asserts `MissingAPIKeyError` (Whisper without `GROQ_API_KEY`), `AudioFileTooLargeError` (>25MB Groq limit), Anthropic 401 surfaces a clean message (no leaked traceback), nonexistent input path is rejected before any API call, and `media-downloader` on a bad URL exits non-zero with a useful message.
- **Manifest-structure tests** (`tests/e2e/test_manifest_structure.py`): offline checks for `marketplace.json` well-formedness (name/owner/source paths resolve), per-plugin `plugin.json` semver, `SKILL.md` and slash-command file presence at conventional paths, and `hooks.json` nested-event schema with `${CLAUDE_PLUGIN_ROOT}` references that resolve to real script files. Regression for the day-one hook schema bug that broke plugin loading on v0.1.0.

## Unreleased — test infrastructure improvements

Two test-only changes; plugin behaviour unchanged.

- **`_ffprobe_codecs` parser fix** in `tests/e2e/test_media_downloader.py`. The previous implementation parsed ffprobe's `-of default=nw=1` output line-by-line, but ffprobe emits `codec_name=...` before `codec_type=...` per stream. The parser only assigned `codec_name` after seeing `codec_type`, so each stream's codec was filed under the previous stream's type — causing `test_compression_webm_source_produces_valid_mp4` to wrongly report `video=aac` for a valid h264+aac mp4. Switched to `-show_streams -of json` for unambiguous per-stream parsing.
- **Closes the v0.1.4 CI coverage gap.** Adds `tests/e2e/fixtures/zoo.webm` (~620KB, libvpx-vp9 + libopus, re-encoded from `zoo.mp4`) and a new test `test_compression_webm_local_fixture_produces_valid_mp4` that imports `download.compress_with_ffmpeg` directly and runs it on the local webm. Network-free, runs in CI on every tag push. Validates the v0.1.4 regression assertion (h264+aac in valid mp4) without depending on YouTube downloads (which are bot-blocked on GitHub Actions runners). The original YouTube-sourced compression test is retained as `@pytest.mark.youtube` for local manual runs.

## v0.1.8 — 2026-05-03

Linux portability — `ffmpeg` binary path was hardcoded to `/opt/homebrew/bin/ffmpeg` (macOS Homebrew arm64), breaking the plugin entirely on Linux. Surfaced by the v0.1.7 CI run on Ubuntu where `ffmpeg` is at `/usr/bin/ffmpeg`.

- `transcript.py`: resolve `_FFMPEG_PATH` via `shutil.which("ffmpeg")` first, fall back to `/opt/homebrew/bin/ffmpeg`. Same pattern already used for `yt-dlp` resolution.
- `setup.py`: same resolution; updated warning message to mention both `brew install` and `apt-get install`.
- `transcript.py`: updated runtime FileNotFoundError message similarly.
- `sumtube` plugin bumped to v0.1.7.

## v0.1.7 — 2026-05-03

Two CI-discovered fixes from the first `test-live.yml` workflow run.

- `summariser.py`: add `from __future__ import annotations`. Functions used `Anthropic` as a type annotation but imported `anthropic.Anthropic` lazily inside their bodies, so module-level annotation evaluation raised `NameError: name 'Anthropic' is not defined` on Python 3.12 / clean CI environments. PEP 563 deferred annotation evaluation resolves this without changing the lazy-import pattern. Local plugin runs masked the bug because the test venv had `anthropic` already in scope from a prior import path.
- `tests/e2e/conftest.py` + `pytest.ini`: register `youtube` marker; auto-skip YouTube tests when `GITHUB_ACTIONS=true`. GitHub Actions runner IPs are flagged by YouTube as bot traffic (`Sign in to confirm you're not a bot`), making yt-dlp YouTube downloads non-functional in CI. YouTube-dependent tests now run locally only; CI relies on Vimeo + local fixtures.
- `sumtube` plugin bumped to v0.1.6.

## Unreleased — e2e test kit (infra) — published as part of v0.1.7

Adds a pytest-based e2e test kit covering everything validated through v0.1.6, plus a manual checklist for paths the runner cannot drive (slash commands, auto-visual offer).

- `tests/e2e/` — `conftest.py` (shared fixtures, auto-skip on missing keys/network/CI YouTube blocks), `test_smoke.py`, `test_sumtube_youtube.py`, `test_sumtube_whisper.py`, `test_sumtube_non_youtube.py`, `test_sumtube_flags.py`, `test_media_downloader.py`. Regression assertions reference the bug version that motivated the test (e.g. `regression: v0.1.4 webm-compression empty-file`).
- `tests/e2e/fixtures/zoo.mp4` — local mp4 (~600KB) for Whisper-path tests; `tests/e2e/fixtures/TEST_URLS.md` documents the canonical and backup URLs used by live tests.
- `pytest.ini` — registers `live`, `paid`, `slow`, `youtube` markers. Default `pytest tests/e2e` runs offline tests only; live/paid require `-m`.
- `MANUAL_CHECKLIST.md` — interactive verification for slash-command and auto-visual-offer paths.
- `.github/workflows/test-live.yml` — runs the full suite on tag push (and via `workflow_dispatch`); requires `SUMTUBE_API_KEY` and `GROQ_API_KEY` repo secrets.

## v0.1.6 — 2026-05-03

True fix for non-YouTube URLs (the v0.1.5 `bestaudio/best` selector change wasn't the actual root cause).

- `summarize.py`: `_download_audio_yt_dlp` now `os.unlink`s the temp stub created by `tempfile.mkstemp(suffix=".mp3")` before invoking yt-dlp. Without this, yt-dlp sees the empty file already exists, prints "already downloaded", skips the download entirely, then attempts postprocessing on the 0-byte stub — `ffprobe` fails to obtain the audio codec and the run errors out. Same root-cause family as the v0.1.3 ffmpeg `-y` fix (both caused by `mkstemp` pre-creating empty files), but yt-dlp lacks an `-y`-equivalent, so unlink is the correct remedy.
- `sumtube` plugin bumped to v0.1.5.

## v0.1.5 — 2026-05-03

Three sumtube fixes uncovered by extended TC-20 live verification (non-YouTube URLs, parens-in-filenames, Groq preflight noise).

- `summarize.py`: yt-dlp format selector changed from `bestaudio` to `bestaudio/best`. The `bestaudio`-only selector failed on Vimeo (and likely other non-YouTube sources) when yt-dlp picked a DASH stream that ffprobe couldn't read for postprocess. The fallback chain ensures yt-dlp downloads a full video container if the audio-only format is unreadable, then ffmpeg extracts the audio downstream.
- `transcript.py`: relaxed local-file path validator to allow parentheses. Original validator rejected `()` as shell metacharacters, but every subprocess call in the plugin uses `shell=False`, so parens cannot trigger shell injection. yt-dlp produces filenames with parens by default (e.g., `Title (Year)_compressed.mp4`), so rejecting them broke the download → summarise handoff for many real-world sources.
- `summarize.py`: added `User-Agent: sumtube-preflight/0.1` header to the Groq preflight HTTPS check. The Cloudflare 1010 error logged on every Whisper run was caused by Cloudflare blocking the default Python `urllib` user-agent. The preflight is non-blocking, so this was log noise rather than a functional defect, but it polluted every Whisper run output.
- `sumtube` plugin bumped to v0.1.4.

## v0.1.4 — 2026-05-03

Fix media-downloader compression for non-mp4 source containers.

- `media-downloader/scripts/download.py`: force `.mp4` output for the compressed file (was inheriting input suffix). Webm sources previously produced a 264-byte broken file because libx264/aac aren't valid in a webm container. Also adds `-movflags +faststart` so the moov atom is at the start of the file (better streaming/preview behaviour).
- `media-downloader` plugin bumped to v0.1.1.

## v0.1.3 — 2026-05-03

Fix Whisper transcription on local files — every Whisper run on a local video file failed with "file is empty".

- `transcript.py`: pass `-y` to ffmpeg so it overwrites the empty mp3 tempfile that `tempfile.mkstemp` pre-creates. Without `-y`, ffmpeg refused (silently in stderr), leaving a 0-byte file that Groq Whisper rejected.

## v0.1.2 — 2026-05-03

Fix Claude Code sandbox compatibility — v0.1.1 was unusable under Claude Code because its sandbox injects an empty `ANTHROPIC_API_KEY` into all child processes, silently overwriting the user's real key.

- Add `SUMTUBE_API_KEY` as the preferred env var name under Claude Code (sandbox does not overwrite this name).
- Lookup order in `summarize.py` is now: `--api-key` flag → `SUMTUBE_API_KEY` → `ANTHROPIC_API_KEY`.
- Load `.env` from plugin root (`plugins/sumtube/.env`) via `python-dotenv`; both var names are read.
- Add `plugins/sumtube/.env.example` documenting the variables.
- `setup.py --check` accepts either `SUMTUBE_API_KEY` or `ANTHROPIC_API_KEY` and reads `.env`.
- Update README (root + sumtube) to document Claude Code sandbox workaround and `.env` flow.

## v0.1.1 — 2026-05-03

Marketplace install fixes — v0.1.0 was uninstallable in Claude Code. v0.1.1 makes the documented install flow work end-to-end.

- Add required `name` and `owner` fields to `.claude-plugin/marketplace.json`; rename `path` → `source`; drop redundant `skills` array (auto-discovered).
- Add per-plugin `.claude-plugin/plugin.json` manifests for `sumtube` and `media-downloader` (previously missing — caused install failure).
- Move each plugin's `SKILL.md` into `skills/<name>/SKILL.md` to match Claude Code's auto-discovery convention.
- Fix `hooks.json` schema in both plugins: nested `hooks` array structure, and replace hardcoded `plugins/<name>/...` paths with `${CLAUDE_PLUGIN_ROOT}` for portability.
- Update README install instructions (root + both plugins) to use the marketplace flow: `claude plugin marketplace add .` then `claude plugin install <plugin>@reel-notes`.

## v0.1.0 — 2026-05-03

- Initial public release: `sumtube` and `media-downloader` plugins for Claude Code, with a two-step download-then-summarise workflow supporting YouTube and 1,000+ yt-dlp sources.
