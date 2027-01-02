#!/usr/bin/env bash
# smoke_public_boot.sh — isolated public-stack smoke (AC.5).
#
# Boots the PUBLIC default stack (example rules, no private submodule, no
# models) on a git-archive snapshot of a source ref, completely isolated
# from any other Docker resources on the host, sends the ATProto-shaped
# fixture events through it, and asserts the expected rule outcomes in the
# smoke ClickHouse.
#
# Isolation contract:
#   - operates on a `git archive` extraction of --source-ref (default HEAD,
#     a public clone's HEAD; the release run passes $RELEASE_SHA): no
#     submodule checkout, empty models/, no .git
#   - every compose invocation runs in a sanitized subprocess environment
#     (env -i allowlisting PATH/HOME/LANG/HOSTNAME), so no operator shell
#     value can reach compose interpolation (shell env beats --env-file
#     otherwise); self-checked by rendering once clean and once with
#     hostile exported values injected and asserting identical renders
#   - the unique project name (osprey-public-smoke-*) is chosen BEFORE
#     rendering so materialized volume/network names carry the prefix
#   - the generated compose model keeps ONLY the smoke services, strips
#     container_name and host ports from every service, rejects external
#     resources, and checks all bind sources resolve inside the snapshot
#   - one command-argument array (-p <project> -f <generated>
#     --project-directory <snapshot> --env-file <smoke-env>) is reused for
#     every up/logs/exec/down invocation; trap-based teardown always uses
#     the generated model
#   - pre-existing Docker resources (containers and volumes) are captured
#     before the run and asserted unchanged after
#
# Outbound-effect policy: the Ozone label sink registers unconditionally
# and authenticates lazily per effect, so the generated env points
# OSPREY_BLUESKY_PDS_URL at a local dead-end (http://127.0.0.1:9) with
# placeholder credentials: any emission attempt fails fast inside the host
# without contacting any real PDS/Ozone endpoint. The smoke asserts no
# real PDS/Ozone hostname appears in the rendered config, and that
# emission failures are bounded (logged, counted) without crashing the
# worker. Label effects appear as PLANNED entries in the ClickHouse
# execution results — remote application never happens.
#
# Modes:
#   default         public smoke (boots the isolated stack)
#   --operator-mode config-render assertions against a checkout's .env +
#                  docker-compose.override.yaml; renders only, never boots
#
# Usage:
#   scripts/smoke_public_boot.sh [--source-ref <git-ref>] [--project-dir <dir>]
#                                [--baseline <manifest>]
#   scripts/smoke_public_boot.sh --operator-mode [--project-dir <dir>]
#
# Prerequisites: bash, git, docker (with the compose plugin), python3.
# python3 needs PyYAML for the model transform; if missing, uv is used
# (uv run --no-project --with pyyaml). Any public user with a clone and
# Docker can run this.

set -euo pipefail


SOURCE_REF="HEAD"
PROJECT_DIR=""
BASELINE=""
OPERATOR_MODE=0

usage() {
    grep '^#' "$0" | sed 's/^# \?//' | head -40
    exit 1
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --source-ref) SOURCE_REF="$2"; shift 2 ;;
        --project-dir) PROJECT_DIR="$2"; shift 2 ;;
        --baseline) BASELINE="$2"; shift 2 ;;
        --operator-mode) OPERATOR_MODE=1; shift ;;
        -h | --help) usage ;;
        *) echo "unknown argument: $1" >&2; usage ;;
    esac
done

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="${PROJECT_DIR:-$(cd -- "$SCRIPT_DIR/.." && pwd)}"

fail() { echo "SMOKE FAIL: $*" >&2; exit 1; }
info() { echo "SMOKE: $*"; }


command -v git >/dev/null 2>&1 || fail "git is required"
command -v docker >/dev/null 2>&1 || fail "docker is required"
docker compose version >/dev/null 2>&1 || fail "docker compose plugin is required"

git -C "$REPO_ROOT" rev-parse --is-inside-work-tree >/dev/null 2>&1 \
    || fail "$REPO_ROOT is not a git repository"

if command -v python3 >/dev/null 2>&1 && python3 -c 'import yaml' 2>/dev/null; then
    PY() { python3 "$@"; }
elif command -v uv >/dev/null 2>&1; then
    PY() { uv run --no-project --with pyyaml python "$@"; }
else
    fail "python3 with PyYAML (or uv) is required for the compose model transform"
fi


if [[ "$OPERATOR_MODE" -eq 1 ]]; then
    info "operator mode: config-render assertions only (no boot)"
    [[ -f "$REPO_ROOT/.env" ]] || fail "$REPO_ROOT/.env is missing (see .env.example)"
    [[ -f "$REPO_ROOT/docker-compose.override.yaml" ]] \
        || fail "$REPO_ROOT/docker-compose.override.yaml is missing (see docker-compose.override.yaml.example)"
    RENDER="$(mktemp /tmp/osprey-operator-render-XXXX.yaml)"
    OPERATOR_CHECK_DIR="$(mktemp -d /tmp/osprey-operator-check-XXXX)"
    trap 'rm -f "$RENDER"; rm -rf "$OPERATOR_CHECK_DIR"' EXIT INT TERM
    env -i \
        PATH="$PATH" HOME="$HOME" LANG="${LANG:-C.UTF-8}" HOSTNAME="${HOSTNAME:-$(hostname)}" \
        docker compose --project-directory "$REPO_ROOT" \
        -f "$REPO_ROOT/docker-compose.yaml" -f "$REPO_ROOT/docker-compose.override.yaml" \
        --env-file "$REPO_ROOT/.env" config > "$RENDER" || fail "operator config render failed"

    OPERATOR_CHECK="$OPERATOR_CHECK_DIR/check.py"
    cat > "$OPERATOR_CHECK" <<'PYEOF'
import sys
from pathlib import Path

import yaml

render = yaml.safe_load(Path(sys.argv[1]).read_text())
env_file = Path(sys.argv[2])

env_values = {}
for line in env_file.read_text().splitlines():
    line = line.strip()
    if line and not line.startswith('#') and '=' in line:
        key, value = line.split('=', 1)
        env_values[key.strip()] = value.strip()

services = render['services']
problems = []

worker = services.get('osprey-worker')
if worker is None:
    problems.append('osprey-worker service missing from render')
else:
    worker_env = worker.get('environment', {})
    if not worker_env.get('OSPREY_RULES_PATH'):
        problems.append('OSPREY_RULES_PATH is not set')
    replicas = worker.get('deploy', {}).get('replicas')
    if replicas != 12:
        problems.append(f'worker replicas is {replicas!r}, expected 12')

clickhouse = services.get('clickhouse')
if clickhouse is None:
    problems.append('clickhouse service missing from render')
else:
    tailnet_ip = env_values.get('TAILNET_IP')
    if not tailnet_ip:
        problems.append('TAILNET_IP is not set in .env')
    else:
        targets = {
            p.get('target'): p.get('host_ip')
            for p in clickhouse.get('ports', []) or []
            if isinstance(p, dict)
        }
        for expected_port in (8123, 9000):
            if targets.get(expected_port) != tailnet_ip:
                problems.append(
                    f'clickhouse port {expected_port} is not bound to TAILNET_IP ({tailnet_ip}); '
                    f'rendered host_ip values: {targets}'
                )

consumer_dsn = services.get('label-consumer', {}).get('environment', {}).get('LABEL_CONSUMER_POSTGRES_DSN', '')
if not (
    consumer_dsn.startswith('postgresql://osprey:')
    and '@postgresosprey:5432/osprey' in consumer_dsn
    and len(consumer_dsn.split('@')[0]) > len('postgresql://osprey:')
):
    problems.append('label-consumer DSN is not a fully interpolated postgresql://osprey:<password>@postgresosprey:5432/osprey DSN')

if problems:
    print('\n'.join(problems), file=sys.stderr)
    sys.exit(1)
print('operator render assertions passed')
PYEOF
    PY "$OPERATOR_CHECK" "$RENDER" "$REPO_ROOT/.env" \
        || fail "operator config render assertions failed"
    rm -f "$RENDER"
    rm -rf "$OPERATOR_CHECK_DIR"
    trap - EXIT INT TERM
    info "operator mode: all config assertions passed (no boot performed)"
    exit 0
fi


info "source ref: $SOURCE_REF (repo: $REPO_ROOT)"

SNAPSHOT="$(mktemp -d /tmp/osprey-public-smoke-snapshot-XXXX)"
GENERATED="$(mktemp /tmp/osprey-public-smoke-compose-XXXX.yaml)"
SMOKE_ENV="$(mktemp /tmp/osprey-public-smoke-env-XXXX)"
WORK="$(mktemp -d /tmp/osprey-public-smoke-work-XXXX)"
SMOKE_PROJECT="osprey-public-smoke-$(date +%Y%m%d%H%M%S)-$$"

# Root-owned files (the worker container writes .pyc into the bind-mounted
# snapshot) can defeat a plain rm; fall back to a root-privileged container.
rm_tree() {
    local path="$1"
    if ! rm -rf "$path" 2>/dev/null; then
        docker run --rm -v "$path:/cleanup-target" alpine:3 \
            sh -c 'rm -rf /cleanup-target/.' >/dev/null 2>&1 || true
        rm -rf "$path" 2>/dev/null || true
    fi
}
# Early temp-cleanup trap: covers every failure path BEFORE the Docker
# teardown trap replaces it (archive/render/transform/baseline failures).
cleanup_temps() {
    trap - EXIT INT TERM
    rm -f "$SMOKE_ENV" "$GENERATED"
    rm_tree "$SNAPSHOT"
    rm_tree "$WORK"
}
trap cleanup_temps EXIT INT TERM

SMOKE_PG_PASSWORD="smoke-pg-password"
SMOKE_CH_PASSWORD="smoke-ch-password"
SMOKE_LABELER_DID="did:plc:smokelabeleraaaaaaaaaaaaaaaa"

mkdir -p "$SNAPSHOT/models"
git -C "$REPO_ROOT" archive --format=tar "$SOURCE_REF" | tar -x -C "$SNAPSHOT" \
    || fail "git archive extraction failed for $SOURCE_REF"
[[ ! -d "$SNAPSHOT/.git" ]] || fail "snapshot unexpectedly contains .git"
[[ -f "$SNAPSHOT/example_rules/main.sml" ]] || fail "snapshot lacks example_rules/main.sml"
[[ ! -e "$SNAPSHOT/.env" ]] || fail "snapshot unexpectedly contains .env"
info "snapshot extracted: $SNAPSHOT (project: $SMOKE_PROJECT)"

# Smoke env: dev-local credentials, the dead-end PDS for outbound-effect
# neutralization, placeholder emission credentials. The example classifiers
# need no environment at all: backend selection and endpoints live in the
# ruleset's config/classifiers.yaml, and every shipped entry is inert by
# default (no staged models, empty url/base_url).
cat > "$SMOKE_ENV" <<EOF
POSTGRES_PASSWORD=$SMOKE_PG_PASSWORD
CLICKHOUSE_PASSWORD=$SMOKE_CH_PASSWORD
OSPREY_BLUESKY_LABELER_DID=$SMOKE_LABELER_DID
OSPREY_BLUESKY_PDS_URL=http://127.0.0.1:9
OSPREY_BLUESKY_IDENTIFIER=smoke-placeholder-identifier
OSPREY_BLUESKY_PASSWORD=smoke-placeholder-password
LABEL_VALUE_SOURCE_DIDS=["$SMOKE_LABELER_DID"]
EOF

COMPOSE_ARGS=(-p "$SMOKE_PROJECT" -f "$GENERATED" --project-directory "$SNAPSHOT" --env-file "$SMOKE_ENV")
run_compose() {
    env -i \
        PATH="$PATH" HOME="$HOME" LANG="${LANG:-C.UTF-8}" HOSTNAME="${HOSTNAME:-$(hostname)}" \
        docker compose "${COMPOSE_ARGS[@]}" "$@"
}
render_base() {
    env -i \
        PATH="$PATH" HOME="$HOME" LANG="${LANG:-C.UTF-8}" HOSTNAME="${HOSTNAME:-$(hostname)}" \
        docker compose -p "$SMOKE_PROJECT" -f "$SNAPSHOT/docker-compose.yaml.example" \
        --project-directory "$SNAPSHOT" --env-file "$SMOKE_ENV" config
}

# Compose interpolation precedence is shell env > env-file. The sanitized
# env -i wrapper must therefore be airtight: with hostile values exported
# in THIS shell, the render must be byte-identical to the clean render.

CLEAN_RENDER="$WORK/clean-render.yaml"
render_base > "$CLEAN_RENDER" || fail "clean config render failed"

export OSPREY_BLUESKY_PDS_URL="http://hostile.invalid"
export OSPREY_BLUESKY_IDENTIFIER="hostile-identifier"
export OSPREY_BLUESKY_PASSWORD="hostile-password"
export POSTGRES_PASSWORD="hostile-pg"
export CLICKHOUSE_PASSWORD="hostile-ch"
export TAILNET_IP="203.0.113.9"
export LABEL_VALUE_SOURCE_DIDS='["did:plc:hostilehostilehostilehostile12"]'
HOSTILE_RENDER="$WORK/hostile-render.yaml"
render_base > "$HOSTILE_RENDER" || fail "hostile-env config render failed"
unset OSPREY_BLUESKY_PDS_URL OSPREY_BLUESKY_IDENTIFIER OSPREY_BLUESKY_PASSWORD \
    POSTGRES_PASSWORD CLICKHOUSE_PASSWORD TAILNET_IP \
    LABEL_VALUE_SOURCE_DIDS
cmp -s "$CLEAN_RENDER" "$HOSTILE_RENDER" \
    || fail "sanitized-env self-check failed: hostile shell values changed the render"
info "sanitized-env self-check passed (hostile shell values cannot reach interpolation)"


TRANSFORM="$WORK/transform.py"
cat > "$TRANSFORM" <<'PYEOF'
import sys
from pathlib import Path

import yaml

snapshot = Path(sys.argv[1]).resolve()
project = sys.argv[2]
clean_render = Path(sys.argv[3])
generated = Path(sys.argv[4])

SMOKE_SERVICES = [
    'kafka',
    'kafka-topic-creator',
    'postgresosprey',
    'clickhouse',
    'clickhouse-init',
    'redis',
    'snowflake-id-worker',
    'osprey-worker',
]

model = yaml.safe_load(clean_render.read_text())

services = model.get('services', {})
for name in list(services):
    if name not in SMOKE_SERVICES:
        del services[name]

failures = []
for name, service in services.items():
    service.pop('container_name', None)
    service.pop('ports', None)
    for volume in service.get('volumes', []) or []:
        if not isinstance(volume, dict):
            failures.append(f'{name}: unsupported inline volume entry')
            continue
        if volume.get('type') != 'bind':
            # Named volumes (type: volume) are project-scoped and validated
            # via the materialized-name check below.
            continue
        source = volume.get('source')
        target = volume.get('target')
        if source and target:
            # compose config materializes relative binds as absolute paths,
            # so resolve BOTH forms and require path-aware containment
            # (is_relative_to, not a string prefix: a sibling like
            # /tmp/osprey-public-smoke-snapshot-X2 must not pass).
            resolved = Path(source).resolve() if source.startswith('/') else (snapshot / source).resolve()
            if not resolved.is_relative_to(snapshot):
                failures.append(f'{name}: bind source {source} resolves outside the snapshot')
            if not resolved.exists():
                failures.append(f'{name}: bind source {source} does not exist in the snapshot')

for kind in ('volumes', 'networks'):
    for name, entry in (model.get(kind) or {}).items():
        if not isinstance(entry, dict):
            continue
        if entry.get('external'):
            failures.append(f'{kind}.{name}: external resource rejected')
        materialized = entry.get('name', name)
        if project not in materialized:
            failures.append(f'{kind}.{name}: materialized name {materialized!r} lacks the project prefix')

# Flush every execution result row immediately so the smoke can poll
# ClickHouse without stopping the worker.
worker_env = services['osprey-worker'].setdefault('environment', {})
if not isinstance(worker_env, dict):
    failures.append('osprey-worker: expected a mapping-form environment after config render')
else:
    worker_env['OSPREY_CLICKHOUSE_BATCH_SIZE'] = '1'
    worker_env['OSPREY_KAFKA_OFFSET_RESET'] = 'earliest'

if failures:
    print('\n'.join(failures), file=sys.stderr)
    sys.exit(1)

generated.write_text(yaml.safe_dump(model, sort_keys=False))
print(f'generated model: {len(services)} smoke services, ports and container_name stripped')
PYEOF
PY "$TRANSFORM" "$SNAPSHOT" "$SMOKE_PROJECT" "$CLEAN_RENDER" "$GENERATED" \
    || fail "compose model transform failed"
info "generated isolated compose model: $GENERATED"

# No real PDS/Ozone/relay/firehose hostname anywhere in the GENERATED model
# (the base render legitimately carries at-kafka's firehose relay, which the
# transform removes): the outbound-effect dead-end is the only Bluesky
# endpoint the isolated stack knows about.
grep -Eiq 'bsky\.network|ozone\.skywatch|mozzius|relay\.labeler|public\.api\.bsky' "$GENERATED" \
    && fail "generated config references a real PDS/Ozone/relay hostname" \
    || true
grep -q 'http://127.0.0.1:9' "$GENERATED" \
    || fail "generated config lacks the dead-end PDS URL"


docker ps -a --format '{{.Names}} {{.ID}}' | sort > "$WORK/containers-before.txt"
docker volume ls --format '{{.Name}}' | sort > "$WORK/volumes-before.txt"

if [[ -n "$BASELINE" ]]; then
    [[ -f "$BASELINE" ]] || fail "baseline manifest not found: $BASELINE"
    awk '/^--- live container set/,/^--- worker container image ids/' "$BASELINE" \
        | grep -E '^[a-zA-Z0-9_-]+ [0-9a-f]{12} ' \
        | awk '{print $1, $2}' | sort > "$WORK/manifest-containers.txt"
    awk '{print $1, $2}' "$WORK/containers-before.txt" | sort > "$WORK/current-containers.txt"
    diff -u "$WORK/manifest-containers.txt" "$WORK/current-containers.txt" >/dev/null \
        || fail "pre-existing container set does not match the baseline manifest"
    info "baseline manifest cross-check passed"
fi


SMOKE_TORN_DOWN=0
teardown() {
    trap - EXIT INT TERM
    if [[ "$SMOKE_TORN_DOWN" -eq 0 ]]; then
        SMOKE_TORN_DOWN=1
        info "tearing down project $SMOKE_PROJECT"
        run_compose down --volumes --remove-orphans >/dev/null 2>&1 || true
        docker ps -a --format '{{.Names}} {{.ID}}' | sort > "$WORK/containers-after.txt" \
            || true
        docker volume ls --format '{{.Name}}' | sort > "$WORK/volumes-after.txt" || true
        if ! diff -u "$WORK/containers-before.txt" "$WORK/containers-after.txt" >/dev/null 2>&1; then
            echo "SMOKE FAIL: pre-existing containers changed" >&2
            diff -u "$WORK/containers-before.txt" "$WORK/containers-after.txt" >&2 || true
            exit 1
        fi
        if ! diff -u "$WORK/volumes-before.txt" "$WORK/volumes-after.txt" >/dev/null 2>&1; then
            echo "SMOKE FAIL: pre-existing volumes changed" >&2
            diff -u "$WORK/volumes-before.txt" "$WORK/volumes-after.txt" >&2 || true
            exit 1
        fi
        info "pre-existing Docker resources unchanged"
    fi
    rm -f "$SMOKE_ENV" "$GENERATED"
    rm_tree "$SNAPSHOT"
    rm_tree "$WORK"
}
trap teardown EXIT INT TERM


info "starting the smoke stack (this builds the worker image on first run)"
run_compose up -d --build \
    kafka kafka-topic-creator postgresosprey clickhouse clickhouse-init \
    redis snowflake-id-worker osprey-worker \
    || fail "docker compose up failed"

wait_for_stack() {
    local deadline=$((SECONDS + 600))
    local ok=""
    while (( SECONDS < deadline )); do
        ok=""
        for spec in "kafka:healthy" "postgresosprey:healthy" "clickhouse:healthy" \
            "redis:healthy" "snowflake-id-worker:running" "osprey-worker:running" \
            "kafka-topic-creator:exited" "clickhouse-init:exited"; do
            local service="${spec%%:*}" want="${spec##*:}"
            local container="${SMOKE_PROJECT}-${service}-1"
            local state health exit_code
            state="$(docker inspect --format '{{.State.Status}}' "$container" 2>/dev/null || echo missing)"
            health="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{end}}' "$container" 2>/dev/null || true)"
            exit_code="$(docker inspect --format '{{.State.ExitCode}}' "$container" 2>/dev/null || echo x)"
            case "$want" in
                healthy) [[ "$health" == "healthy" ]] || { ok="no"; break; } ;;
                running) [[ "$state" == "running" ]] || { ok="no"; break; } ;;
                exited) [[ "$state" == "exited" && "$exit_code" == "0" ]] || { ok="no"; break; } ;;
            esac
        done
        [[ "$ok" != "no" ]] && return 0
        sleep 5
    done
    return 1
}
wait_for_stack || fail "smoke stack did not become healthy within 600s"
info "smoke stack healthy"

WORKER_CONTAINER="${SMOKE_PROJECT}-osprey-worker-1"
WORKER_LOGS="$WORK/worker-logs.txt"

# Bounded wait for the worker CLI's own startup line: the container being
# Running only proves compose started it — `uv run` inside the entrypoint
# still needs time to resolve and start the async CLI.
deadline=$((SECONDS + 240))
rules_path_seen=0
while (( SECONDS < deadline )); do
    docker logs "$WORKER_CONTAINER" > "$WORKER_LOGS" 2>&1 || true
    if grep -q 'Rules path: ./example_rules/' "$WORKER_LOGS"; then
        rules_path_seen=1
        break
    fi
    docker inspect --format '{{.State.Status}}' "$WORKER_CONTAINER" | grep -q running || true
    sleep 5
done
if [[ "$rules_path_seen" -ne 1 ]]; then
    echo "---- worker log tail (last 60 lines) ----" >&2
    tail -60 "$WORKER_LOGS" >&2 || true
    echo "---- end worker log tail ----" >&2
    fail "worker log does not reference the example rules path within 240s"
fi
grep -q 'Traceback (most recent call last)' "$WORKER_LOGS" \
    && { tail -60 "$WORKER_LOGS" >&2 || true; fail "worker log shows a fatal startup traceback"; } \
    || true
docker inspect --format '{{.State.Status}}' "$WORKER_CONTAINER" | grep -q running \
    || fail "worker is not running after startup"
info "worker booted on the example ruleset (no fatal startup error)"


PY "$SNAPSHOT/example_data/atproto_fixtures.py" > "$WORK/fixtures.jsonl" \
    || fail "fixture generation failed"
FIXTURE_COUNT="$(wc -l < "$WORK/fixtures.jsonl")"
info "producing $FIXTURE_COUNT fixture events into osprey.actions_input"
run_compose exec -T kafka kafka-console-producer \
    --bootstrap-server kafka:29092 --topic osprey.actions_input \
    < "$WORK/fixtures.jsonl" \
    || fail "fixture production into Kafka failed"

chq() {
    run_compose exec -T clickhouse clickhouse-client --password "$SMOKE_CH_PASSWORD" \
        --query "$1" 2>/dev/null
}

deadline=$((SECONDS + 300))
fixture_rows=0
while (( SECONDS < deadline )); do
    fixture_rows="$(chq 'SELECT count() FROM default.osprey_execution_results WHERE __action_id BETWEEN 990101 AND 990127' || echo 0)"
    [[ "${fixture_rows:-0}" -ge "$FIXTURE_COUNT" ]] && break
    sleep 3
done
if [[ "${fixture_rows:-0}" -lt "$FIXTURE_COUNT" ]]; then
    run_compose logs --no-color --tail=100 osprey-worker >&2 || true
    fail "only ${fixture_rows:-0}/$FIXTURE_COUNT fixture rows reached ClickHouse within 300s"
fi
info "all $FIXTURE_COUNT fixture events processed into ClickHouse"


must_match="$(chq "SELECT count() FROM default.osprey_execution_results WHERE __action_id = 990101 AND PostSpamPatternMatchedRule = 1 AND arrayExists(x -> position(x, 'example-spam') > 0, __atproto_label)")"
[[ "${must_match:-0}" -ge 1 ]] \
    || fail "must-match fixture did not produce its PLANNED example-spam label effect"

french="$(chq "SELECT count() FROM default.osprey_execution_results WHERE __action_id = 990102 AND FrenchPostRule = 1 AND arrayExists(x -> position(x, 'example-french') > 0, __atproto_label)")"
[[ "${french:-0}" -ge 1 ]] \
    || fail "language-detection fixture did not fire FrenchPostRule with its PLANNED label"

# Identity, follow-burst, and account fixtures assert the outcomes their
#     rule definitions plan (the oracle is the SML, not the fixture
#     table's prose). All label assertions query __atproto_label — the
#     column the example ruleset's AtprotoLabel effects populate (strings
#     of entity|label|comment|expiration); __entity_label_mutations is the
#     engine's own dimension and is not written by these effects.
impersonation="$(chq "SELECT count() FROM default.osprey_execution_results WHERE __action_id = 990107 AND ImpersonationHandleRule = 1 AND arrayExists(x -> position(x, 'example-impersonation') > 0, __atproto_label)")"
[[ "${impersonation:-0}" -ge 1 ]] \
    || fail "identity fixture did not fire ImpersonationHandleRule with its PLANNED example-impersonation label"

# Follow burst: six follows from one DID (990111–990116) fill the per-user
#     IncrementWindow with counts 1..6 in processing order. The proof is
#     deliberately order-independent: arraySort pins the sorted multiset
#     to exactly [1,2,3,4,5,6], falsifying a miscounted window, a missing
#     or extra row, and NULL counts no matter which action ID carries
#     which count.
follow_counts="$(chq "SELECT arraySort(groupArray(ExampleFollowCount5m)) FROM default.osprey_execution_results WHERE __action_id BETWEEN 990111 AND 990116")"
[[ "$follow_counts" == "[1,2,3,4,5,6]" ]] \
    || fail "follow-burst window counts are not exactly [1,2,3,4,5,6] (got: ${follow_counts:-<none>})"

# The firing row is identified by its window count, never by action ID.
follow_fire="$(chq "SELECT count() FROM default.osprey_execution_results WHERE __action_id BETWEEN 990111 AND 990116 AND ExampleFollowCount5m = 5 AND ExampleBulkFollowRule = 1 AND arrayExists(x -> position(x, 'example-bulk-following') > 0, __atproto_label)")"
[[ "${follow_fire:-0}" -eq 1 ]] \
    || fail "follow burst did not fire ExampleBulkFollowRule with its PLANNED example-bulk-following label on exactly the count-5 row (count-5 rows with rule+effect: ${follow_fire:-0})"

follow_clean="$(chq "SELECT count() FROM default.osprey_execution_results WHERE __action_id BETWEEN 990111 AND 990116 AND ExampleFollowCount5m != 5 AND (ExampleBulkFollowRule = 1 OR arrayExists(x -> position(x, 'example-bulk-following') > 0, __atproto_label))")" \
    || fail "follow-burst negative check query failed with exit status $?"
[[ "$follow_clean" =~ ^[0-9]+$ ]] \
    || fail "follow-burst negative check returned non-numeric output ('${follow_clean:-empty}')"
[[ "$follow_clean" -eq 0 ]] \
    || fail "follow-burst rule or example-bulk-following label appeared on a row whose window count is not 5 ($follow_clean such rows)"

# Account: the takedown fixture (990120) records the AccountEventStatus
#     signal only — the rule wires no effects, so the row must carry no
#     example- label.
account_signal="$(chq "SELECT count() FROM default.osprey_execution_results WHERE __action_id = 990120 AND AccountStatusSignalRule = 1 AND AccountEventStatus = 'takendown'")"
[[ "${account_signal:-0}" -ge 1 ]] \
    || fail "account fixture did not evaluate AccountStatusSignalRule with AccountEventStatus = 'takendown'"

account_clean="$(chq "SELECT count() FROM default.osprey_execution_results WHERE __action_id = 990120 AND arrayExists(x -> position(x, 'example-') > 0, __atproto_label)")" \
    || fail "account negative check query failed with exit status $?"
[[ "$account_clean" =~ ^[0-9]+$ ]] \
    || fail "account negative check returned non-numeric output ('${account_clean:-empty}')"
[[ "$account_clean" -eq 0 ]] \
    || fail "SIGNAL-ONLY account rule unexpectedly produced example- label effects on the takedown fixture ($account_clean rows)"
info "OSP-13 assertions passed: 990107 ImpersonationHandleRule + example-impersonation; follow counts sorted == [1,2,3,4,5,6] with rule+example-bulk-following pinned to the unique count-5 row only; 990120 takendown signal, zero example- labels"

link_rows="$(chq "SELECT count(DISTINCT __action_id) FROM default.osprey_execution_results WHERE __action_id BETWEEN 990121 AND 990127")" \
    || fail "actor-link row-presence query failed with exit status $?"
[[ "$link_rows" =~ ^[0-9]+$ ]] \
    || fail "actor-link row-presence check returned non-numeric output ('${link_rows:-empty}')"
[[ "$link_rows" -eq 7 ]] \
    || fail "expected all 7 actor-link fixture rows (990121-990127) in ClickHouse; found $link_rows"

link_positives="$(chq "SELECT count(DISTINCT __action_id) FROM default.osprey_execution_results WHERE __action_id IN (990121, 990122, 990123) AND ActorLinkHostMatchedRule = 1 AND arrayExists(x -> position(x, 'example-link-domain') > 0, __atproto_label)")" \
    || fail "actor-link positive check query failed with exit status $?"
[[ "$link_positives" =~ ^[0-9]+$ ]] \
    || fail "actor-link positive check returned non-numeric output ('${link_positives:-empty}')"
[[ "$link_positives" -eq 3 ]] \
    || fail "expected all 3 actor-link positive fixtures (exact/subdomain/defanged) to fire ActorLinkHostMatchedRule with a PLANNED example-link-domain label; got $link_positives"

link_negatives="$(chq "SELECT count() FROM default.osprey_execution_results WHERE __action_id IN (990124, 990125, 990126, 990127) AND (ActorLinkHostMatchedRule = 1 OR arrayExists(x -> position(x, 'example-link-domain') > 0, __atproto_label))")" \
    || fail "actor-link negative check query failed with exit status $?"
[[ "$link_negatives" =~ ^[0-9]+$ ]] \
    || fail "actor-link negative check returned non-numeric output ('${link_negatives:-empty}')"
[[ "$link_negatives" -eq 0 ]] \
    || fail "actor-link adversarial fixtures (prefix/suffix lookalike, path host, query host) unexpectedly matched or planned example-link-domain ($link_negatives rows)"
info "actor-link assertions passed: 7 rows present, 3 positives fired with PLANNED example-link-domain, 4 adversarial lookalikes produced nothing"

# (b) The resource-dependent classifiers stayed inert: their rules never
#     fired and their labels were never planned, with no staged models and
#     no configured endpoints (empty url/base_url in
#     config/classifiers.yaml — activation would be a config/staging
#     change, not a smoke concern).
inert_hate="$(chq "SELECT count() FROM default.osprey_execution_results WHERE HateScoredPostRule = 1 OR arrayExists(x -> position(x, 'example-hate') > 0, __atproto_label)")"
inert_shield="$(chq "SELECT count() FROM default.osprey_execution_results WHERE ShieldFlaggedPostRule = 1 OR arrayExists(x -> position(x, 'example-shield-intolerance') > 0, __atproto_label)")"
inert_title="$(chq "SELECT count() FROM default.osprey_execution_results WHERE SpamTitledStarterpackRule = 1 OR arrayExists(x -> position(x, 'example-spammy-starterpack') > 0, __atproto_label)")"
inert_jev="$(chq "SELECT count() FROM default.osprey_execution_results WHERE JevFlaggedPostRule = 1 OR arrayExists(x -> position(x, 'example-jev-intolerance') > 0, __atproto_label)")"
[[ "${inert_hate:-0}" -eq 0 ]] || fail "hate classifier fired without a staged checkpoint (must be inert)"
[[ "${inert_shield:-0}" -eq 0 ]] || fail "LLM safety classifier fired without a base_url (must be inert)"
[[ "${inert_title:-0}" -eq 0 ]] || fail "spam-title classifier fired without a staged checkpoint (must be inert)"
[[ "${inert_jev:-0}" -eq 0 ]] || fail "System One classifier fired without a base_url (must be inert)"

no_match="$(chq "SELECT count() FROM default.osprey_execution_results WHERE __action_id = 990106 AND arrayExists(x -> position(x, 'example-') > 0, __atproto_label)")"
[[ "${no_match:-0}" -eq 0 ]] || fail "no-match fixture unexpectedly produced label effects"

rule_errors="$(chq "SELECT count() FROM default.osprey_execution_results WHERE __action_id BETWEEN 990101 AND 990127 AND __error_count > 0")"
[[ "$rule_errors" =~ ^[0-9]+$ ]] \
    || fail "rule-error count query returned non-numeric output ('${rule_errors:-empty}') — the query itself failed"
[[ "$rule_errors" -eq 0 ]] \
    || fail "unexpected rule-evaluation errors on fixture rows (__error_count > 0)"

# (i) Bounded effect-delivery failures against the dead-end endpoint: the
#     fixtures DO produce label effects, so emission attempts must hit the
#     dead-end PDS (127.0.0.1:9) and be logged — the async session logs a
#     transient-creation warning per attempt (retry backoff is
#     asyncio.sleep-based, so the worker's event loop never blocks: all
#     fixtures already processed above), and the sinks log per-effect emit
#     errors. The worker must never restart (restart: unless-stopped would
#     hide a crash-restart loop from a momentary Running status).
#     The fixture partitions land on whichever replicas the 12-worker
#     consumer group assigned them, so the emission-failure log lines can
#     appear in ANY osprey-worker container of the smoke project — capture
#     and grep the union of all worker logs, and assert the bounded health
#     (running, 0 restarts) of every replica.
WORKER_LOGS_ALL="$WORK/worker-logs-all.txt"
: > "$WORKER_LOGS_ALL"
mapfile -t worker_containers < <(docker ps -a --format '{{.Names}}' | grep "^${SMOKE_PROJECT}-osprey-worker-[0-9]\+$" | sort)
[[ "${#worker_containers[@]}" -ge 1 ]] || fail "no osprey-worker containers found in the smoke project"
for container in "${worker_containers[@]}"; do
    docker logs "$container" >> "$WORKER_LOGS_ALL" 2>&1 || true
    docker inspect --format '{{.State.Status}}' "$container" | grep -q running \
        || fail "worker $container crashed after effect-delivery failures against the dead-end"
    restart_count="$(docker inspect --format '{{.RestartCount}}' "$container")"
    [[ "${restart_count:-0}" -eq 0 ]] \
        || fail "worker $container restarted ${restart_count}x during the smoke — effect delivery was not bounded-and-healthy"
done
emission_failures="$(grep -c 'Transient error during session creation\|Non-retryable error during session creation\|Failed to emit label event\|Ozone client not initialized\|Failed to create list record\|Failed to create async Ozone client' "$WORKER_LOGS_ALL" || true)"
[[ "${emission_failures:-0}" -ge 1 ]] \
    || fail "expected at least one logged emission failure against the dead-end PDS (fixtures produced label effects) — none found"
info "effect delivery correctly dead-ended ($emission_failures bounded failure(s) logged across ${#worker_containers[@]} worker replicas; all alive, 0 restarts)"


info "ALL SMOKE ASSERTIONS PASSED"
teardown
