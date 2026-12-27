---
polytoken: true
---
# tools/

Repository-level operational scripts live here; product docs go in `docs/`. See `README.md` for commands and prerequisites.

**Table maintenance rule (binding):** Each entry must occupy one line and contain at most one concise purpose sentence; never include findings, tickets, or history. Put necessary, nonduplicative usage notes in the script header only where appropriate and consistent with the binding `comment-value` rule; do not add explanatory comments that restate code or record change history.

## Worktree Scripts

| File | Purpose |
|---|---|
| `worktree-create.bash` · `worktree-create.py` | Create a task checkout from the primary checkout's main branch. |
| `worktree-create-for-team.bash` | Create a task checkout from a clean Epic checkout's HEAD. |
| `worktree-remove.bash` · `worktree-remove.py` | Remove a clean registered task checkout and reclaim its cache. |
| `worktree-remove-for-team.bash` | Remove a task checkout from its parent Epic checkout while retaining its branch. |
| `worktree_lib.py` | Provide shared Git, path-validation, bootstrap, and cache operations for worktree commands. |

## Cache And Merge Scripts

| File | Purpose |
|---|---|
| `dev-cache.py` | Resolve, initialize, inspect, and reclaim development caches. |
| `dev-cache-env.sh` | Initialize and export the development-cache environment for shell commands. |
| `dev-cache-scratch.sh` | Create and print a private workflow scratch directory. |
| `host-build-lock.py` | Serialize guarded builds, tests, and merge holders within a clone. |
| `merge-coordinator.py` | Hold merge locks and supervise commands with local Epic coordination or Redis-backed main coordination. |

## Instruction Checks

| File | Purpose |
|---|---|
| `check-agents-md.sh` | Check instruction body limits, frontmatter closure, and the tools inventory. |

The instruction checker limits each AGENTS.md body to 400 lines, excluding frontmatter, and requires `tools/AGENTS.md` with its binding table rule and existing in-scope inventory paths. It scans the current checkout, excluding worktrees, caches, dependencies, and build outputs; upstream product-specific anchors do not apply.

## Tool Tests

| File | Purpose |
|---|---|
| `tests/test_check_agents_md.py` | Test instruction limits, inventory validation, and checkout scan boundaries. |
| `tests/test_worktree_and_dev_cache.py` | Test worktree lifecycle and cache ownership safeguards in temporary repositories. |
| `tests/test_host_build_lock.py` | Test host-lock exclusion and process lifecycle behavior. |
| `tests/test_merge_coordinator_local.py` | Test local coordinator lifecycle, scope restrictions, and repository defaults. |
| `tests/merge_broker_probe.py` | Probe Redis coordination with unique expiring keys on an explicitly selected endpoint. |

## Worktree And Cache Contracts

- Keep task checkouts flat under the primary repository's `.worktrees/<branch>` directory; do not nest task checkouts inside Epic checkouts.
- Top-level creation runs from the primary checkout on `main`; team creation runs from a clean Epic checkout and pins that checkout's HEAD. Refuse existing branches or paths rather than reusing them implicitly.
- Do not copy secrets or `.envrc`, approve direnv or mise trust, or install hooks implicitly. Use the source branch's actual bootstrap and verification requirements; `--sync` explicitly opts into `uv sync` for Python projects.
- Removal must refuse dirty checkouts, unregistered paths, and live cache holders. Never substitute forced worktree removal or forced branch deletion for a refusal; report partial failures truthfully.
- Cache storage defaults to `$XDG_CACHE_HOME/osprey-atproto/dev/<clone-id>/<worktree>` or the equivalent under `~/.cache`. `POLYTOKEN_DEV_CACHE_ROOT` overrides the clone-level root and must not be shared between unrelated clones.
- Preserve cache ownership checks, lifecycle locking, symlink protection, and live-process checks. Preview orphan cleanup with `dev-cache.py gc` before using `gc --write`.

## Merge Coordinator Contract

Use the `merge-lock` skill and the coordinator's `--help` for supervision and recovery. The coordinator does not replace acceptance, verification, commit hooks, or publication checks.

- Acquire the host build lock before merge work. Ordinary builds and tests participate only when explicitly wrapped with `host-build-lock.py run -- <command>`.
- Epic scope is local-only and refuses `main`. Main scope uses `redis://broker:6379`, lease key `osprey-atproto:merge-coordinator:main`, and queue prefix `osprey-atproto:merge-queue:`; `POLYTOKEN_MERGE_REDIS_URL` overrides the endpoint.
- All participating clones must share the main-scope endpoint and namespaces; never change namespaces while holders are active.
- Use `serve`, wait for successful `health`, submit commands with `exec`, then use `finish` and inspect `result`. Attempt directories must be fresh and outside the target checkout; never replay an attempt.
- Unattended `land` is disabled. Do not enable it without implementing and verifying repository-specific integration gates.
- Never automatically rebase, reset, force push, or bypass commit hooks. Use the target branch's verification commands rather than assuming upstream Bazel or release infrastructure exists.

## Validation

Run from the repository root:

```sh
for script in tools/*.sh tools/*.bash; do bash -n "$script" || exit; done
python3 -B -W error::ResourceWarning -m unittest discover -s tools/tests -p 'test_*.py'
```

The unittest suite uses temporary repositories and lock paths without requiring the shared broker. It does not establish real-broker correctness. `tests/merge_broker_probe.py` is opt-in, requires `POLYTOKEN_MERGE_QUEUE_PROBE_URL`, and writes unique expiring probe keys; do not run it as part of ordinary isolated validation.

### Test And Check Value

Prefer the cheapest layer that discriminates, and never remove a check merely to make a failing run pass. Ask the operator before removing sole coverage of cache trust or host cleanup, or when its value is unclear. Preserve isolation from real worktrees, shared deployments, live coordination keys, and user credentials.

Keep this inventory and `README.md` synchronized with installed tools and their command contracts. Do not document absent release, installer, Bazel, feed, or pre-commit-dispatch infrastructure as available.
