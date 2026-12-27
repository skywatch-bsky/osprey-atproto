# Workflow tools

Tools for worktree lifecycle, checkout-local caches, build locking, and supervised merges. Requires Linux, Git, Bash, and Python 3.10+; no pip packages are needed. Worktree commands use the helpers in this directory, even when the new checkout does not contain them yet.

## Worktrees

Run top-level commands from the primary repository root:

```sh
tools/worktree-create.bash my-task
cd .worktrees/my-task
```

Creation starts detached, then creates the branch inside the new checkout. Existing branches or paths are refused; `main` and branch names containing `/` are not accepted. The helper does not copy `.envrc`, trust direnv files, or install commit hooks. Bootstrap reports the detected toolchain without running it; `--sync` opts into `uv sync` for Python projects.

To fork a task from an Epic's HEAD, run the team helper from the clean Epic worktree:

```sh
/absolute/path/to/tools/worktree-create-for-team.bash my-task
```

Enter the path printed by the helper. Task worktrees use the repository's flat `.worktrees/` directory, not a directory nested inside the Epic.

## Cache and scratch

In the checkout whose cache you want to use:

```sh
eval "$(python3 /absolute/path/to/tools/dev-cache.py init --shell)"
/absolute/path/to/tools/dev-cache-scratch.sh jira-attach
```

`init` exports checkout-specific `CARGO_TARGET_DIR`, `TMPDIR`, `PYTHONPYCACHEPREFIX`, and `POLYTOKEN_DEV_SCRATCH_DIR`. The scratch helper creates and prints a private directory. To inspect paths without creating directories, use `dev-cache.py resolve`.

Cache storage defaults to `$XDG_CACHE_HOME/osprey-atproto/dev/<clone-id>/<worktree>` (or `~/.cache` when XDG is unset). `POLYTOKEN_DEV_CACHE_ROOT` overrides the clone-level root; do not share an override between unrelated clones.

## Remove a worktree

Leave the worktree first, then run from the primary repository root:

```sh
tools/worktree-remove.bash my-task
```

The team remover runs from the parent Epic checkout and retains the task branch:

```sh
/absolute/path/to/tools/worktree-remove-for-team.bash my-task
```

Removal refuses dirty work, reclaims the checkout's cache, and attempts `git branch -d`. Squash-merged branches may be retained because Git cannot prove merge ancestry; `--keep-branch` always retains the branch. Read any partial-failure report before retrying. Preview orphaned cache cleanup separately:

```sh
python3 tools/dev-cache.py gc
```

`gc --write` deletes eligible orphaned caches; review the preview first.

## Build lock

Wrap a build or test command to serialize it with other guarded commands and merge holders in this clone:

```sh
python3 tools/host-build-lock.py run -- cargo test --all
python3 tools/host-build-lock.py lock-path
```

Installing the helper does not wrap commands automatically. Use the branch's own verification commands and prerequisites; the command after `--` is run unchanged.

## Merge coordinator

The coordinator holds locks and supervises commands; it does not decide what is safe to merge. Follow the [merge workflow](../.polytoken/skills/merge-lock/SKILL.md) for acceptance, verification, publication, and recovery.

Start a holder as a session-managed service, using a fresh absolute attempt directory outside the target checkout:

```sh
python3 tools/merge-coordinator.py serve --scope epic \
  --target /absolute/path/to/epic-checkout \
  --attempt-dir /absolute/path/to/fresh-attempt
```

From another shell, wait for `health` to succeed before submitting commands:

```sh
python3 tools/merge-coordinator.py health --attempt-dir /absolute/path/to/fresh-attempt
python3 tools/merge-coordinator.py exec --attempt-dir /absolute/path/to/fresh-attempt -- git status --short
python3 tools/merge-coordinator.py finish --attempt-dir /absolute/path/to/fresh-attempt
python3 tools/merge-coordinator.py result --attempt-dir /absolute/path/to/fresh-attempt
```

Epic scope is local-only and refuses main. Main scope uses `redis://broker:6379`, lease key `osprey-atproto:merge-coordinator:main`, and queue prefix `osprey-atproto:merge-queue:`. All participating clones must use the same endpoint and keys; do not change namespaces while holders are active. `POLYTOKEN_MERGE_REDIS_URL` overrides the endpoint.

Use `status`, `queue-status`, and `preempt` as described in the merge workflow or `--help`. The upstream unattended `land` command is disabled here because its integration-gate assumptions have not been ported.

## Check instruction files

Run `bash tools/check-agents-md.sh` from any directory. It checks AGENTS.md body limits (400 lines, excluding frontmatter), rejects unclosed frontmatter, and validates the tools inventory. It excludes linked worktrees, caches, dependencies, and build outputs. Requires Python 3.10+; it does not require upstream Polytoken files or a shared lock.

## Test the tools

Run isolated tests from the repository root:

```sh
python3 -B -m unittest discover -s tools/tests -p 'test_*.py'
```

Tests use temporary repositories and lock paths. They do not require the shared broker. The real Redis protocol probe is a separate opt-in check:

```sh
POLYTOKEN_MERGE_QUEUE_PROBE_URL=redis://broker:6379 \
  python3 -B tools/tests/merge_broker_probe.py
```

The probe requires a reachable Redis endpoint and writes unique, expiring probe keys, not the live queue or lease keys.

## Source

Adopted from the skywatch-blockparty repository's `tools/` at commit `56ec87afc7ab`, itself adapted from [ed3dai/polytoken tools](https://github.com/ed3dai/polytoken/tree/ba60473fdcc6b6127af54ec6173fe6b7ece30907/tools), pinned at `ba60473fdcc6b6127af54ec6173fe6b7ece30907`. The port omits upstream Bazel, release, docs-browser, and Outpost infrastructure; Redis keys and cache paths are scoped to the adopting repository.
