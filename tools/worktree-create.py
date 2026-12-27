#!/usr/bin/env python3
from __future__ import annotations

import argparse
import pathlib
import sys

TOOLS_DIR = pathlib.Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from worktree_lib import (  # noqa: E402
    WorktreeError,
    bootstrap_report,
    branch_exists,
    claim_cache,
    create_worktree_detached,
    dev_cache,
    git_toplevel,
    inside_linked_worktree,
    registered_worktree_paths,
    require_clean_tree,
    require_main_checkout,
    source_head,
    sync_python,
    validate_branch_name,
    worktree_leaf,
    worktree_path_for,
)


def refuse_collisions(root: pathlib.Path, worktree_abs: pathlib.Path, branch: str) -> None:
    if worktree_abs.exists() or worktree_abs.is_symlink():
        raise WorktreeError(f"Worktree already exists at {worktree_abs}")
    if any(path == worktree_abs for path in registered_worktree_paths(root)):
        raise WorktreeError(f"Worktree already registered at {worktree_abs}")
    if branch_exists(root, branch):
        raise WorktreeError(f"Branch already exists: {branch}")


def run(args: argparse.Namespace) -> int:
    branch = args.branch
    validate_branch_name(branch)
    cwd = pathlib.Path.cwd()
    if args.team:
        main_root, _leaf = worktree_leaf(cwd)
        require_clean_tree(cwd)
        source = git_toplevel(cwd)
    else:
        if inside_linked_worktree(cwd):
            raise WorktreeError(
                "Cwd is inside a linked worktree; run from the main checkout, "
                "or use --team from an epic worktree root."
            )
        main_root = git_toplevel(cwd)
        require_main_checkout(main_root)
        source = main_root
    worktree_abs = worktree_path_for(main_root, branch)
    refuse_collisions(main_root, worktree_abs, branch)

    cache_env = claim_cache(worktree_abs, source, branch)
    try:
        create_worktree_detached(main_root, worktree_abs, source_head(source) if args.team else None, branch)
    except Exception:
        try:
            dev_cache.reclaim(worktree_abs, branch, cache_root=pathlib.Path(cache_env["POLYTOKEN_DEV_WORKTREE_CACHE"]).parent)
            print("note: reclaimed the fresh development cache claim", file=sys.stderr)
        except dev_cache.DevCacheError as error:
            print(f"note: could not reclaim the fresh development cache claim: {error}", file=sys.stderr)
        raise

    for note in bootstrap_report(worktree_abs):
        print(f"==> {note}")
    if args.sync:
        for note in sync_python(worktree_abs, cache_env):
            print(f"==> {note}")
    print(f"==> Worktree ready at: {worktree_abs}")
    print(f"==> Branch: {branch} (created inside the worktree)")
    print(f"==> Development cache: {cache_env['POLYTOKEN_DEV_WORKTREE_CACHE']}")
    print("==> direnv allow / mise trust are not run automatically; review and run them yourself.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create an isolated worktree at .worktrees/<branch>.")
    parser.add_argument("branch")
    parser.add_argument("--team", action="store_true", help="create an agent-team task worktree from inside an epic worktree")
    parser.add_argument("--sync", action="store_true", help="run 'uv sync' when the checked-out tree has pyproject.toml/uv.lock")
    args = parser.parse_args(argv)
    try:
        return run(args)
    except (WorktreeError, dev_cache.DevCacheError) as error:
        print(f"worktree-create: ERROR: {error}", file=sys.stderr)
        return 1
    except OSError as error:
        print(f"worktree-create: ERROR: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
