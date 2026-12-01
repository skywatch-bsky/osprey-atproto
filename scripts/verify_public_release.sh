#!/usr/bin/env bash
# verify_public_release.sh — release-verification contract for the public
# repo (Phase 4.7 / AC.6 / AC.8).
#
# Run after the fresh-history public repo is pushed, pinned to the exact
# PUBLIC_SHA. Asserts:
#   (a) tree-hash equality: the public commit's tree equals the private
#       release commit's tree (byte-identical content including gitlinks)
#   (b) a fresh `git archive PUBLIC_SHA` extraction passes the denylist
#       grep (zero hits) — the denylist is operator-supplied at runtime and
#       never tracked, so this script itself carries no private values
#   (c) every required workflow (integration-tests, release-contract,
#       code-quality, secret-scan) has a completed, successful run whose
#       head SHA is exactly PUBLIC_SHA — absent, queued, in-progress, or
#       failed runs fail the verification
#
# After this script passes, also run once from a clean clone of the pushed
# public repo (AC.5 contract):
#   scripts/smoke_public_boot.sh --source-ref HEAD
#
# Usage:
#   scripts/verify_public_release.sh --repo <owner/name> \
#       --public-sha <sha> --release-sha <sha> \
#       --denylist <file> [--source <checkout>]
#
# Prerequisites: git, gh (authenticated against the public repo), python3.
# The denylist file: newline-separated strings that must not appear
# anywhere in the public archive (real secret values, PDS host, tailnet
# hostname, tailnet IPs, shield endpoint, real identifier, ...).

set -euo pipefail

REPO=""
PUBLIC_SHA=""
RELEASE_SHA=""
DENYLIST=""
SOURCE=""

usage() { grep '^#' "$0" | sed 's/^# \?//' | head -32; exit 1; }

while [[ $# -gt 0 ]]; do
    case "$1" in
        --repo) REPO="$2"; shift 2 ;;
        --public-sha) PUBLIC_SHA="$2"; shift 2 ;;
        --release-sha) RELEASE_SHA="$2"; shift 2 ;;
        --denylist) DENYLIST="$2"; shift 2 ;;
        --source) SOURCE="$2"; shift 2 ;;
        -h | --help) usage ;;
        *) echo "unknown argument: $1" >&2; usage ;;
    esac
done

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
SOURCE="${SOURCE:-$(cd -- "$SCRIPT_DIR/.." && pwd)}"

fail() { echo "VERIFY FAIL: $*" >&2; exit 1; }
info() { echo "VERIFY: $*"; }

for required in REPO PUBLIC_SHA RELEASE_SHA DENYLIST; do
    [[ -n "${!required}" ]] || fail "--$(echo "$required" | tr 'A-Z_' 'a-z-') is required"
done
[[ -f "$DENYLIST" ]] || fail "denylist file not found: $DENYLIST"

command -v git >/dev/null 2>&1 || fail "git is required"
command -v gh >/dev/null 2>&1 || fail "gh is required"
command -v python3 >/dev/null 2>&1 || fail "python3 is required"

git -C "$SOURCE" rev-parse --verify "${RELEASE_SHA}^{commit}" >/dev/null 2>&1 \
    || fail "release SHA ${RELEASE_SHA} not found in source checkout ${SOURCE}"

SCAN_DIR="$(mktemp -d /tmp/osprey-public-verify-XXXX)"
trap 'rm -rf "$SCAN_DIR"' EXIT INT TERM

# --- (a) tree-hash equality ---------------------------------------------------

public_tree="$(gh api "repos/${REPO}/git/commits/${PUBLIC_SHA}" --jq '.tree.sha')" \
    || fail "could not read the public commit tree via gh api"
release_tree="$(git -C "$SOURCE" rev-parse "${RELEASE_SHA}^{tree}")"
[[ "$public_tree" == "$release_tree" ]] \
    || fail "tree-hash mismatch: public ${public_tree} != release ${release_tree} (content differs, including gitlinks)"
info "tree-hash equality verified: ${public_tree}"

# --- (b) denylist scan over a fresh public archive ----------------------------

# Prefer a clone of the actual public repo so the archive is built from the
# published history; fall back to the source checkout only when it contains
# PUBLIC_SHA (same-history case).
ARCHIVE_REPO=""
if git clone --quiet "https://github.com/${REPO}.git" "$SCAN_DIR/clone" 2>/dev/null; then
    ARCHIVE_REPO="$SCAN_DIR/clone"
elif git -C "$SOURCE" rev-parse --verify "${PUBLIC_SHA}^{commit}" >/dev/null 2>&1; then
    ARCHIVE_REPO="$SOURCE"
else
    fail "cannot obtain a git repository containing ${PUBLIC_SHA}"
fi

EXTRACT_DIR="$SCAN_DIR/archive"
mkdir -p "$EXTRACT_DIR"
git -C "$ARCHIVE_REPO" archive --format=tar "$PUBLIC_SHA" | tar -x -C "$EXTRACT_DIR" \
    || fail "git archive extraction failed for ${PUBLIC_SHA}"

# Fixed-string scan list: drop empty lines (an empty pattern would match
# every file), then refuse a vacuous scan.
SCANLIST="$SCAN_DIR/scanlist.txt"
grep -v '^[[:space:]]*$' "$DENYLIST" > "$SCANLIST" || true
[[ -s "$SCANLIST" ]] || fail "denylist has no non-empty entries — refusing a vacuous scan"

# Fixed-string, recursive, BINARY-INCLUSIVE scan (-a: binary files are
# scanned, not skipped); zero hits required. Only file NAMES are reported;
# contents are never echoed. Exit codes: 0 = hits (fail), 1 = clean,
# >1 = scanner error (fail — never fail open).
set +e
grep -ralF -f "$SCANLIST" "$EXTRACT_DIR" > "$SCAN_DIR/hits.txt" 2>"$SCAN_DIR/scan-err.txt"
scan_status=$?
set -e
case "$scan_status" in
    0)
        echo "VERIFY FAIL: denylist hits in the public archive (files listed; contents not echoed):" >&2
        cat "$SCAN_DIR/hits.txt" >&2
        exit 1
        ;;
    1)
        ;;
    *)
        echo "VERIFY FAIL: denylist scanner error (exit ${scan_status}):" >&2
        cat "$SCAN_DIR/scan-err.txt" >&2
        exit 1
        ;;
esac
info "denylist scan passed: zero hits over the ${PUBLIC_SHA} archive"

# --- (c) per-workflow CI status pinned to PUBLIC_SHA ---------------------------

gh api "repos/${REPO}/actions/runs?head_sha=${PUBLIC_SHA}&per_page=100" > "$SCAN_DIR/runs.json" \
    || fail "could not list workflow runs for ${PUBLIC_SHA} via gh api"

python3 - "$SCAN_DIR/runs.json" "$PUBLIC_SHA" <<'PYEOF' || fail "required workflow checks failed (see messages above)"
import json
import sys

runs_path, public_sha = sys.argv[1], sys.argv[2]
runs = json.load(open(runs_path)).get('workflow_runs', [])

# Workflow display names as GitHub Actions renders them.
expected = {
    'integration-tests': 'Integration Tests',
    'release-contract': 'Release Contract',
    'code-quality': 'Code Quality Checks',
    'secret-scan': 'Secret Scan',
}

problems = []
for key, display in expected.items():
    matching = [r for r in runs if r.get('name') == display and r.get('head_sha') == public_sha]
    if not matching:
        problems.append(f"workflow '{display}' has no run whose head SHA is exactly {public_sha}")
        continue
    if any(r.get('status') != 'completed' for r in matching):
        problems.append(f"workflow '{display}': a run is still queued or in progress")
    if any(r.get('conclusion') == 'failure' for r in matching):
        problems.append(f"workflow '{display}': a run failed")
    if not any(r.get('status') == 'completed' and r.get('conclusion') == 'success' for r in matching):
        problems.append(f"workflow '{display}': no completed successful run at {public_sha}")

if problems:
    for problem in problems:
        print(f'workflow check: {problem}', file=sys.stderr)
    sys.exit(1)

print(f"workflow check: all required workflows completed successfully at {public_sha}")
PYEOF

info "ALL RELEASE VERIFICATIONS PASSED"
info "remaining manual step: from a clean clone of ${REPO} run scripts/smoke_public_boot.sh --source-ref HEAD"
