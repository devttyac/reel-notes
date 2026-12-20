#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SKILL_DIR="$REPO_ROOT/skills/reel-notes"
DIST_DIR="$REPO_ROOT/dist"
OUT_FILE="$DIST_DIR/reel-notes.skill"

if [[ ! -d "$SKILL_DIR" ]] || [[ ! -f "$SKILL_DIR/SKILL.md" ]]; then
  echo "Error: skill source directory missing SKILL.md at $SKILL_DIR" >&2
  exit 1
fi

mkdir -p "$DIST_DIR"
rm -f "$OUT_FILE"

echo "Building dist/reel-notes.skill..."
(
  cd "$SKILL_DIR"
  zip -r "$OUT_FILE" . \
    --exclude ".venv/*" \
    --exclude "*/.venv/*" \
    --exclude ".venv" \
    --exclude "tests/*" \
    --exclude "*/tests/*" \
    --exclude "tests" \
    --exclude "commands/*" \
    --exclude "*/commands/*" \
    --exclude "commands" \
    --exclude "hooks/*" \
    --exclude "*/hooks/*" \
    --exclude "hooks" \
    --exclude ".env" \
    --exclude ".env.*" \
    --exclude "*/.env" \
    --exclude "*/.env.*" \
    --exclude "__pycache__/*" \
    --exclude "*/__pycache__/*" \
    --exclude "*/__pycache__/" \
    --exclude "*.pyc" \
    --exclude "*.pyo" \
    --exclude "conftest.py" \
    --exclude "*/conftest.py" \
    --exclude ".pytest_cache/*" \
    --exclude "*/.pytest_cache/*" \
    --exclude ".git/*" \
    --exclude "*/.git/*" \
    --exclude ".DS_Store" \
    --exclude "*/.DS_Store"
)

echo "Verifying dist/reel-notes.skill archive hygiene..."
python3 - "$OUT_FILE" <<'PY'
from pathlib import PurePosixPath
import sys
import zipfile

archive_path = sys.argv[1]
forbidden_dirs = {".venv", "tests", "commands", "hooks", "__pycache__", ".pytest_cache", ".git"}

with zipfile.ZipFile(archive_path, "r") as zf:
    members = zf.namelist()

if not members:
    sys.stderr.write("Archive hygiene check failed: dist/reel-notes.skill is empty.\n")
    sys.exit(1)

if not any(m.lstrip("./") == "SKILL.md" for m in members):
    sys.stderr.write("Archive hygiene check failed: SKILL.md missing from dist/reel-notes.skill.\n")
    sys.exit(1)

violations: list[str] = []
for member in members:
    clean = member.lstrip("./")
    if not clean:
        continue
    parts = PurePosixPath(clean).parts
    if any(part in forbidden_dirs for part in parts):
        violations.append(member)
        continue
    name = parts[-1]
    if (
        name == ".env"
        or name.startswith(".env.")
        or name in {"conftest.py", ".DS_Store"}
        or name.endswith((".pyc", ".pyo"))
    ):
        violations.append(member)

if violations:
    sys.stderr.write("Archive hygiene check failed; forbidden entries present:\n")
    for item in violations:
        sys.stderr.write(f"  - {item}\n")
    sys.exit(1)

print(f"Verified {len(members)} clean archive member(s) in {archive_path}:")
for member in sorted(members):
    print(f"  {member}")
PY

echo "Build complete."
