#!/usr/bin/env bash

POLYTOKEN_DEV_CACHE_HELPER="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/dev-cache.py"

polytoken_dev_cache_init() {
    local cache_exports
    cache_exports="$(python3 -B "$POLYTOKEN_DEV_CACHE_HELPER" init --shell "$@")" || return $?
    eval "$cache_exports"
}
