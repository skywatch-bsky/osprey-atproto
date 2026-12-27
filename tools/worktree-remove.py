#!/usr/bin/env python3
from __future__ import annotations

import argparse
import os
import pathlib
import sys

TOOLS_DIR = pathlib.Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from worktree_lib import (  # noqa: E402
    WorktreeError,
    dev_cache,
    git_toplevel,
    inside_linked_worktree,
    preflight_worktree_deletion,
    registered_worktree_paths,
    report_worktree_remove_failure,
    run_git,
    validate_branch_name,
    worktree_leaf,
    worktree_path_for,
)


def require_registered(workspace: pathlib.Path, root: pathlib.Path) -> None:
    if not workspace.exists() and not workspace.is_symlink():
        raise WorktreeError(f"No worktree at {workspace}")
    if not any(path == workspace for path in registered_worktree_paths(root)):
        raise WorktreeError(
            f"{workspace} exists but is not a registered git worktree; refusing to delete it with this tool."
        )


def require_clean_target(workspace: pathlib.Path) -> None:
    result = run_git(["status", "--porcelain"], workspace)
    if result.stdout.strip():
        raise WorktreeError(
            f"{workspace} is not clean; nothing was removed. Commit, stash, or delete the changes yourself:\n"
            + "\n".join(result.stdout.splitlines()[:20])
        )


def remove_one(workspace: pathlib.Path, branch: str | None, root: pathlib.Path, steps: list[str]) -> None:
    cache_root = dev_cache.configured_root(os.environ, workspace)
    name = dev_cache.worktree_name(workspace)
    dev_cache.verify_quiet(workspace, name, cache_root=cache_root)
    require_clean_target(workspace)
    for note in preflight_worktree_deletion(workspace):
        steps.append(note)
    try:
        reclaimed = dev_cache.reclaim(workspace, name, cache_root=cache_root)
        steps.append("dev-cache subtree removed" if reclaimed else "dev-cache subtree absent")
    except dev_cache.DevCacheError as error:
        raise WorktreeError(
            f"development cache reclamation failed for {workspace}: {error}. "
            f"Completed steps: {', '.join(steps) or 'none'}. The worktree and branch remain intact."
        ) from error
    result = run_git(["worktree", "remove", str(workspace)], root, check=False)
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise WorktreeError(
            f"git worktree remove failed for {workspace}: {detail}\n"
            + report_worktree_remove_failure(workspace, branch, root)
            + f"\nCompleted steps: {', '.join(steps) or 'none'}."
        )
    print(f"    removed worktree {workspace} (reclaimed: {', '.join(steps) or 'none'})")


def run(args: argparse.Namespace) -> int:
    branch = args.branch
    validate_branch_name(branch)
    cwd = pathlib.Path.cwd()
    if args.team:
        main_root, leaf = worktree_leaf(cwd)
        if branch == leaf:
            raise WorktreeError("refusing to remove the epic worktree you are standing in; run from the main checkout for that.")
        workspace = worktree_path_for(main_root, branch)
        require_registered(workspace, main_root)
        remove_one(workspace, None, main_root, steps=[])
        print(f"==> Removed team worktree {branch}; branch left in place.")
        return 0

    if inside_linked_worktree(cwd):
        raise WorktreeError("Cwd is inside a linked worktree; run from the main checkout, or use --team from an epic worktree root.")
    main_root = git_toplevel(cwd)
    workspace = worktree_path_for(main_root, branch)
    require_registered(workspace, main_root)
    remove_one(workspace, branch, main_root, steps=[])

    related = [
        path.name
        for path in registered_worktree_paths(main_root)
        if path != workspace and path.name.startswith(f"{branch}-")
    ]
    if related:
        print(f"==> Related worktrees still registered: {', '.join(sorted(related))}")

    if args.keep_branch:
        print(f"==> Branch {branch} kept (--keep-branch).")
        return 0
    deletion = run_git(["branch", "-d", branch], main_root, check=False)
    if deletion.returncode == 0:
        print(f"==> Removed worktree {branch} and deleted its branch.")
        return 0
    reason = deletion.stderr.strip() or deletion.stdout.strip()
    print(
        f"==> Worktree {branch} removed, but branch {branch} was NOT deleted: git considers it unmerged.\n"
        f"    ({reason})\n"
        "    A squash merge does not create commit ancestry, so `-d` refuses it. If you verified the\n"
        f"    squash merge landed, delete it yourself with: git branch -D {branch}. The branch is preserved."
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Remove a worktree, reclaim its development cache, and handle its branch.")
    parser.add_argument("branch")
    parser.add_argument("--team", action="store_true", help="remove an agent-team task worktree from inside an epic worktree; leaves the branch")
    parser.add_argument("--keep-branch", action="store_true", help="never delete the branch")
    args = parser.parse_args(argv)
    try:
        return run(args)
    except (WorktreeError, dev_cache.DevCacheError) as error:
        print(f"worktree-remove: ERROR: {error}", file=sys.stderr)
        return 1
    except OSError as error:
        print(f"worktree-remove: ERROR: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
