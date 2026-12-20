# Security Policy

## Supported Versions

| Version | Status |
|---|---|
| `2.0.x` | Supported — receives security fixes and boundary-suite updates |
| `1.x` | End of life — no longer maintained or patched |

## Reporting a Vulnerability

Use **GitHub Private Vulnerability Reporting** on this repository (`Security` tab -> `Report a vulnerability`) rather than opening a public issue.

Include:

- The affected `reel-notes` version, OS, Python version, and MCP client.
- A minimal, **synthetic** reproduction payload or test vector (never real API keys, browser cookies, session tokens, private hostnames, or private media recordings).
- The expected fail-closed behavior versus the observed behavior.

We acknowledge valid reports promptly and coordinate fixes before public disclosure.

## In-Scope Security Issues

Reports covering defects in `reel-notes`' own boundaries are in scope:

- **SSRF or proxy bypass:** Bypassing public-IP checks, redirect hop limits (max 5), pinned HTTPS resolution, or the ephemeral `127.0.0.1:0` CONNECT proxy.
- **Symlink or path traversal:** Escaping `clips_dir`, `output_dir`, `cache_dir`, or `~/.config/reel-notes` through symlinks, `..` segments, or `O_NOFOLLOW`/ancestor-check gaps.
- **Prompt-injection sanitisation bypass:** Escaping XML untrusted-data framing or bypassing transcript/metadata sanitisation controls implemented in the server.
- **Secret or URL-query leakage:** Leaking credentials, active secret literals, or HTTP(S) URL query parameters in MCP responses, errors, or rotating logs, or reading prohibited keys (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, or repository `.env` files).
- **Archive or manifest leaks:** Shipping private paths, `.env` files, test fixtures, excluded directories, or secret-shaped tokens in built `.whl`, `.tar.gz`, or `.skill` release artifacts.

## Out of Scope

- DRM decryption, access-control bypass, or circumvention of protected media streams (`DRM_PROTECTED` fails closed by design).
- Third-party `yt-dlp` extractor breakage caused by upstream platform changes.
- Availability, rate limits, or retention policies of external services (such as Groq or HuggingFace Hub).
- Reasoning or tool-selection behavior of the user's host AI model beyond the sanitisation and framing boundaries provided by `reel-notes`.
- Attacks requiring physical access or an already-compromised local OS user account.

## Safe Testing Guidance

- Reproduce and verify issues strictly offline using synthetic fixtures:

  ```bash
  python -m pytest tests --ignore=tests/e2e -m "not live and not paid" -v
  python scripts/check_static_leaks.py
  ```

- When testing credential-isolation or sandbox deny rules, use a non-secret empty placeholder file in an isolated config path (without overwriting any existing `~/.config/reel-notes/.env`) — never real credentials or cookies.
- Do not probe third-party services, upload private recordings, or publish live exploit payloads before a fix is released.
- Note that `reel-notes` applies defense-in-depth controls; these layers reduce risk without guaranteeing 100% prompt-injection immunity in downstream LLMs.
