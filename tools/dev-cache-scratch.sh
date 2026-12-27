#!/usr/bin/env bash
set -euo pipefail
unset CDPATH
TOOLS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
source "${TOOLS_DIR}/dev-cache-env.sh"
polytoken_dev_cache_init
prefix="${1:-run}"
if [[ ! "$prefix" =~ ^[A-Za-z0-9_-]+$ ]]; then
    printf 'dev-cache-scratch: invalid prefix: %s\n' "$prefix" >&2
    exit 2
fi
mktemp -d "${POLYTOKEN_DEV_SCRATCH_DIR}/${prefix}.XXXXXXX"
