#!/usr/bin/env python3
"""Static leak and archive hygiene scanner for Reel-Notes v2 (TC-16, TC-18).

Scans the repository tree and optional built wheel/sdist/.skill archives for:
- Private vault paths and workspace identifiers
- Real-shaped credential tokens (gsk_*, sk-*) outside test fixtures
- Dot-env (.env*) files and hardcoded *_API_KEY assignments
- Unapproved llm-keygate references in client manifests/CI/Antigravity docs
- Excluded directories (.venv, tests, commands, hooks, __pycache__) in archives
"""

from __future__ import annotations

import argparse
from pathlib import Path, PurePosixPath
import re
import sys
import tarfile
import zipfile


# Construct patterns via concatenation so this scanner never self-matches.
_VAULT_HOME = "/Users/" + "aaronchan"
_VAULT_DOCS = _VAULT_HOME + "/Documents"
_VAULT_WORKSPACE = "Agent" + "OS"
_PRIVATE_PROJECT_DIR = "YOUTUBE-" + "SUMMARIZER-WORKFLOW"
_PRIVATE_PKG_DIR = "youtube-" + "summarizer/"
_KEYGATE_NAME = "llm-" + "keygate"

_ALWAYS_FORBIDDEN_LITERALS: tuple[str, ...] = (
    _VAULT_DOCS,
    _VAULT_HOME,
    _VAULT_WORKSPACE,
    _PRIVATE_PROJECT_DIR,
    _PRIVATE_PKG_DIR,
)

_GSK_TOKEN_RE = re.compile(r"\bgsk" + r"_([A-Za-z0-9_-]{6,})\b")
_SK_TOKEN_RE = re.compile(r"\bsk" + r"-((?:ant-|proj-)?[A-Za-z0-9_-]{6,})\b")
_KEY_ASSIGN_RE = re.compile(
    r"\b(?:ANTHROPIC|OPENAI|GROQ|SUMTUBE)_API_KEY\s*=\s*['\"]?([A-Za-z0-9_-]{8,})"
)

_SYNTHETIC_TEST_MARKERS: tuple[str, ...] = (
    "test",
    "secret",
    "fake",
    "dummy",
    "decoy",
    "isolated",
    "invalid",
    "12345678",
    "opensecret",
    "nope",
    "placeholder",
)

_SKIP_REPO_DIRS: frozenset[str] = frozenset(
    {".git", ".venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "dist", "build"}
)

_ARCHIVE_FORBIDDEN_DIRS: frozenset[str] = frozenset(
    {".venv", "tests", "commands", "hooks", "__pycache__", ".pytest_cache", ".git", "plugins", "dist"}
)

_KEYGATE_FORBIDDEN_PREFIXES: tuple[str, ...] = (
    ".claude-plugin/",
    ".codex-plugin/",
    ".mcp.json",
    ".github/workflows/",
    "docs/antigravity-setup.md",
)

_BINARY_EXTS: frozenset[str] = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".mp3",
        ".mp4",
        ".mov",
        ".mkv",
        ".webm",
        ".m4a",
        ".wav",
        ".flac",
        ".ogg",
        ".opus",
        ".aac",
        ".pyc",
        ".pyo",
        ".so",
        ".dylib",
        ".whl",
        ".zip",
        ".gz",
        ".skill",
    }
)


_SYNTHETIC_DOC_MARKERS: tuple[str, ...] = (
    "your_",
    "_here",
    "example",
    "placeholder",
    "dummy",
    "changeme",
)


def _is_env_filename(name: str) -> bool:
    return name == ".env" or (name.startswith(".env.") and name != ".env.example")


def _is_synthetic_test_token(token_body: str, *, in_test_file: bool) -> bool:
    if not in_test_file:
        return False
    lowered = token_body.lower()
    return any(marker in lowered for marker in _SYNTHETIC_TEST_MARKERS)


def _is_doc_placeholder(val: str) -> bool:
    lowered = val.lower()
    return any(marker in lowered for marker in _SYNTHETIC_DOC_MARKERS)


def _scan_text(rel_path: str, text: str, *, in_test_file: bool, check_keygate: bool) -> list[str]:
    findings: list[str] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        for literal in _ALWAYS_FORBIDDEN_LITERALS:
            if literal in line:
                findings.append(f"{rel_path}:{lineno}: forbidden private reference {literal!r}")

        if check_keygate and _KEYGATE_NAME in line:
            findings.append(f"{rel_path}:{lineno}: disallowed {_KEYGATE_NAME!r} reference in surface")

        for match in _GSK_TOKEN_RE.finditer(line):
            if not _is_synthetic_test_token(match.group(1), in_test_file=in_test_file):
                findings.append(f"{rel_path}:{lineno}: secret-shaped gsk token detected")

        for match in _SK_TOKEN_RE.finditer(line):
            if not _is_synthetic_test_token(match.group(1), in_test_file=in_test_file):
                findings.append(f"{rel_path}:{lineno}: secret-shaped sk token detected")

        for match in _KEY_ASSIGN_RE.finditer(line):
            val = match.group(1)
            if not _is_synthetic_test_token(val, in_test_file=in_test_file) and not _is_doc_placeholder(val):
                findings.append(f"{rel_path}:{lineno}: hardcoded API key assignment detected")

    return findings


def scan_repository(repo_root: Path) -> list[str]:
    """Scan tracked/working repository tree for private vault paths, secrets, and .env files."""
    findings: list[str] = []
    root = repo_root.resolve()

    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        rel_posix = rel.as_posix()
        if any(part in _SKIP_REPO_DIRS for part in rel.parts):
            continue
        if not path.is_file():
            continue

        if _is_env_filename(path.name):
            findings.append(f"{rel_posix}: forbidden dot-env file present in repository")
            continue

        if path.suffix.lower() in _BINARY_EXTS:
            continue

        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue

        in_test_file = rel.parts[0] == "tests" if rel.parts else False
        check_keygate = any(
            rel_posix == prefix or rel_posix.startswith(prefix)
            for prefix in _KEYGATE_FORBIDDEN_PREFIXES
        )
        findings.extend(
            _scan_text(rel_posix, text, in_test_file=in_test_file, check_keygate=check_keygate)
        )

    return findings


def _check_archive_member_hygiene(archive_label: str, member: str, *, check_excluded_dirs: bool) -> list[str]:
    findings: list[str] = []
    clean = member.lstrip("./")
    if not clean:
        return findings
    parts = PurePosixPath(clean).parts
    name = parts[-1]

    if check_excluded_dirs and any(part in _ARCHIVE_FORBIDDEN_DIRS for part in parts):
        findings.append(f"{archive_label}: forbidden directory entry {member!r}")
    if _is_env_filename(name):
        findings.append(f"{archive_label}: forbidden dot-env entry {member!r}")
    if name in {"conftest.py", ".DS_Store"} or name.endswith((".pyc", ".pyo")):
        if check_excluded_dirs:
            findings.append(f"{archive_label}: forbidden artifact entry {member!r}")
    return findings


def scan_archive(archive_path: Path) -> list[str]:
    """Scan a .whl, .skill, .zip, or .tar.gz archive for leak patterns and excluded members."""
    findings: list[str] = []
    label = archive_path.name
    is_skill = archive_path.suffix == ".skill"
    is_wheel = archive_path.suffix == ".whl"

    if archive_path.suffix in {".whl", ".skill", ".zip"}:
        with zipfile.ZipFile(archive_path, "r") as zf:
            members = zf.namelist()
            if not members:
                return [f"{label}: archive is empty"]
            for member in members:
                findings.extend(
                    _check_archive_member_hygiene(
                        label, member, check_excluded_dirs=(is_skill or is_wheel)
                    )
                )
                if Path(member).suffix.lower() in _BINARY_EXTS:
                    continue
                try:
                    raw = zf.read(member)
                    text = raw.decode("utf-8")
                except (KeyError, UnicodeDecodeError):
                    continue
                in_test = (not is_skill and not is_wheel) and PurePosixPath(member).parts[:1] == ("tests",)
                if not is_skill and not is_wheel and len(PurePosixPath(member).parts) > 1:
                    in_test = PurePosixPath(member).parts[1] == "tests"
                findings.extend(
                    _scan_text(
                        f"{label}!/{member}",
                        text,
                        in_test_file=in_test,
                        check_keygate=False,
                    )
                )
        return findings

    if archive_path.name.endswith((".tar.gz", ".tgz")):
        with tarfile.open(archive_path, "r:gz") as tf:
            for ti in tf.getmembers():
                if not ti.isfile():
                    continue
                member = ti.name
                findings.extend(
                    _check_archive_member_hygiene(label, member, check_excluded_dirs=False)
                )
                if Path(member).suffix.lower() in _BINARY_EXTS:
                    continue
                extracted = tf.extractfile(ti)
                if extracted is None:
                    continue
                try:
                    text = extracted.read().decode("utf-8")
                except UnicodeDecodeError:
                    continue
                parts = PurePosixPath(member.lstrip("./")).parts
                in_test = "tests" in parts[:2]
                findings.extend(
                    _scan_text(
                        f"{label}!/{member}",
                        text,
                        in_test_file=in_test,
                        check_keygate=False,
                    )
                )
        return findings

    return findings


def scan_all(repo_root: Path, dist_dir: Path | None = None, *, require_dist: bool = False) -> list[str]:
    """Run repository leak scan and optional built-archive scans."""
    findings = scan_repository(repo_root)
    if dist_dir is not None:
        if not dist_dir.is_dir():
            if require_dist:
                findings.append(f"{dist_dir}: distribution directory does not exist")
            return findings
        archives = sorted(
            p
            for p in dist_dir.iterdir()
            if p.is_file() and (p.suffix in {".whl", ".skill", ".zip"} or p.name.endswith(".tar.gz"))
        )
        if require_dist and not archives:
            findings.append(f"{dist_dir}: no built wheel/sdist/.skill archives found")
        for archive in archives:
            findings.extend(scan_archive(archive))
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo-root",
        default=str(Path(__file__).resolve().parents[1]),
        help="Repository root to scan (defaults to repo containing this script).",
    )
    parser.add_argument(
        "--dist-dir",
        default=None,
        help="Optional directory containing built .whl, .tar.gz, and .skill archives.",
    )
    parser.add_argument(
        "--require-dist",
        action="store_true",
        help="Fail if --dist-dir is missing or contains no built archives.",
    )
    args = parser.parse_args(argv)

    repo_root = Path(args.repo_root)
    dist_dir = Path(args.dist_dir) if args.dist_dir else None
    findings = scan_all(repo_root, dist_dir=dist_dir, require_dist=args.require_dist)
    if findings:
        sys.stderr.write("Static leak / hygiene scan FAILED:\n")
        for item in findings:
            sys.stderr.write(f"  - {item}\n")
        return 1

    print(f"Static leak / hygiene scan PASSED (0 findings in {repo_root}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
