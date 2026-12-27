#!/usr/bin/env bash
set -euo pipefail
exec python3 -B "$(CDPATH="" cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/worktree-create.py" --team "$@"
