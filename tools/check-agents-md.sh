#!/usr/bin/env bash
set -euo pipefail
unset CDPATH

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/.." && pwd)"

exec python3 - "$REPO_ROOT" <<'PY'
import os
import pathlib
import re
import sys

root = pathlib.Path(sys.argv[1])
failures = []
excluded = {".git", ".worktrees", ".cache", "tmp", "vendor", "node_modules", "target", "__pycache__"}
required = root / "tools" / "AGENTS.md"
if not required.is_file():
    failures.append("Required instruction file missing: tools/AGENTS.md")

checked = 0
try:
    def scan_error(error):
        raise error

    for directory, directories, files in os.walk(root, onerror=scan_error, followlinks=False):
        directories[:] = sorted(name for name in directories if name not in excluded)
        for name in sorted(files):
            if name.lower() != "agents.md":
                continue
            path = pathlib.Path(directory) / name
            relative = path.relative_to(root)
            if path.is_symlink():
                failures.append(f"{relative}: instruction-file symlinks are not supported")
                continue
            lines = path.read_text(encoding="utf-8").splitlines()
            body = lines
            if lines and lines[0] == "---":
                try:
                    end = lines.index("---", 1)
                except ValueError:
                    failures.append(f"{relative}: unclosed frontmatter")
                    continue
                body = lines[end + 1:]
            checked += 1
            if len(body) > 400:
                failures.append(f"{relative}: {len(body)} body lines exceed the 400-line limit")
            if path == required:
                if not any("**Table maintenance rule (binding):**" in line for line in body):
                    failures.append("tools/AGENTS.md: missing binding table maintenance rule")
                for number, line in enumerate(lines, 1):
                    if not line.startswith("| `"):
                        continue
                    cells = line.split("|")
                    if len(cells) != 4 or not cells[2].strip():
                        failures.append(f"{relative}:{number}: inventory entries require one file cell and one purpose cell")
                        continue
                    names = re.findall(r"`([^`]+)`", cells[1])
                    if not names:
                        failures.append(f"{relative}:{number}: inventory entry has no file")
                    for entry in names:
                        target = path.parent / entry
                        if not target.resolve().is_relative_to(path.parent.resolve()) or not target.is_file():
                            failures.append(f"{relative}:{number}: missing or out-of-scope inventory file: {entry}")
except (OSError, UnicodeError) as error:
    failures.append(f"Instruction scan failed: {error}")

if failures:
    for failure in failures:
        print(f"ERROR: {failure}", file=sys.stderr)
    print(f"FAILED: {len(failures)} check(s) failed.", file=sys.stderr)
    sys.exit(1)
print(f"OK: Checked {checked} instruction file(s); all AGENTS.md checks passed.")
PY
