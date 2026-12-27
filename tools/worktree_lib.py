#!/usr/bin/env python3
from __future__ import annotations

import os
import pathlib
import shutil
import stat
import subprocess
import sys

TOOLS_DIR = pathlib.Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))


def _load_dev_cache():
    import importlib.util

    spec = importlib.util.spec_from_file_location("dev_cache", TOOLS_DIR / "dev-cache.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["dev_cache"] = module
    spec.loader.exec_module(module)
    return module


dev_cache = _load_dev_cache()

WORKTREES_DIRNAME = ".worktrees"

GIT_ENV_SCRUB = dev_cache.GIT_ENV_SCRUB


class WorktreeError(Exception):
    pass


def git_env() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if key not in GIT_ENV_SCRUB}


def run_git(arguments: list[str], cwd: pathlib.Path, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["git", *arguments],
        cwd=cwd,
        env=git_env(),
        check=False,
        capture_output=True,
        text=True,
    )
    if check and result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise WorktreeError(f"git {' '.join(arguments)} failed: {detail}")
    return result


def git_toplevel(cwd: pathlib.Path) -> pathlib.Path:
    result = run_git(["rev-parse", "--show-toplevel"], cwd)
    return pathlib.Path(result.stdout.strip()).resolve(strict=True)


def _abs_git_path(cwd: pathlib.Path, argument: str) -> pathlib.Path:
    result = run_git(["rev-parse", argument], cwd)
    raw = pathlib.Path(result.stdout.strip())
    if not raw.is_absolute():
        raw = cwd / raw
    return raw.resolve(strict=False)


def inside_linked_worktree(cwd: pathlib.Path) -> bool:
    git_dir = _abs_git_path(cwd, "--git-dir")
    common_dir = _abs_git_path(cwd, "--git-common-dir")
    return git_dir != common_dir


def registered_worktree_paths(root: pathlib.Path) -> list[pathlib.Path]:
    result = run_git(["worktree", "list", "--porcelain"], root)
    paths: list[pathlib.Path] = []
    for line in result.stdout.splitlines():
        if line.startswith("worktree "):
            paths.append(pathlib.Path(line[len("worktree "):]).resolve(strict=False))
    return paths


def validate_branch_name(branch: str) -> None:
    if not branch:
        raise WorktreeError("branch name must not be empty")
    if branch in {"main", "."} or branch.startswith("-"):
        raise WorktreeError(f"refusing branch name: {branch!r}")
    if "/" in branch or "\\" in branch:
        raise WorktreeError(f"branch name must not contain a path separator: {branch!r}")
    if branch != branch.strip() or any(character.isspace() for character in branch):
        raise WorktreeError(f"branch name must not contain whitespace: {branch!r}")
    forbidden = ("..", "~", "^", ":", "?", "*", "[", "@{")
    if any(token in branch for token in forbidden) or branch.startswith(".") or branch.endswith(".") or branch.endswith(".lock") or branch == "@":
        raise WorktreeError(f"branch name is not a valid git ref: {branch!r}")
    if any(ord(character) < 32 or ord(character) == 127 for character in branch):
        raise WorktreeError(f"branch name must not contain control characters: {branch!r}")


def worktree_path_for(root: pathlib.Path, branch: str) -> pathlib.Path:
    return root / WORKTREES_DIRNAME / branch


def branch_exists(root: pathlib.Path, branch: str) -> bool:
    return run_git(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], root, check=False).returncode == 0


def worktree_leaf(cwd: pathlib.Path) -> tuple[pathlib.Path, str]:
    if not inside_linked_worktree(cwd):
        raise WorktreeError("Cwd is the main repo, not a worktree. Run from inside an epic worktree.")
    common_dir = _abs_git_path(cwd, "--git-common-dir")
    main_root = common_dir.parent.resolve(strict=False)
    cwd_abs = cwd.resolve(strict=True)
    try:
        relative = cwd_abs.relative_to(main_root)
    except ValueError as error:
        raise WorktreeError(f"Cwd ({cwd_abs}) is not under the main repo root ({main_root})") from error
    parts = relative.parts
    if len(parts) != 2 or parts[0] != WORKTREES_DIRNAME:
        raise WorktreeError(f"Cwd must be exactly a worktree root (not a descendant); got: {relative.as_posix()}")
    return main_root, parts[1]


def require_clean_tree(cwd: pathlib.Path) -> None:
    result = run_git(["status", "--porcelain"], cwd)
    if result.stdout.strip():
        raise WorktreeError(
            "Working tree is dirty. Commit, stash, or clean before creating a team worktree.\n"
            + "\n".join(result.stdout.splitlines()[:20])
        )


def create_worktree_detached(root: pathlib.Path, worktree_abs: pathlib.Path, base: str | None, branch: str) -> None:
    run_git(["worktree", "add", "--detach", worktree_abs.as_posix(), *( [base] if base else [] )], root)
    run_git(["switch", "-c", branch], worktree_abs)


def claim_cache(worktree_abs: pathlib.Path, source: pathlib.Path, name: str, env: dict[str, str] | None = None) -> dict[str, str]:
    return dev_cache.environment(
        source=source,
        explicit_name=name,
        env=env if env is not None else os.environ,
        initialize=True,
        owner_source=worktree_abs,
    )


def require_main_checkout(root: pathlib.Path) -> None:
    result = run_git(["symbolic-ref", "--quiet", "--short", "HEAD"], root, check=False)
    if result.returncode == 0 and result.stdout.strip() == "main":
        return
    head = run_git(["rev-parse", "HEAD"], root).stdout.strip()
    main = run_git(["rev-parse", "--verify", "--quiet", "refs/heads/main"], root, check=False).stdout.strip()
    if main and head == main:
        return
    raise WorktreeError(
        "top-level worktree-create must run from the main checkout: branch 'main' "
        "or a detached HEAD exactly at refs/heads/main"
    )


def source_head(root: pathlib.Path) -> str:
    return run_git(["rev-parse", "HEAD"], root).stdout.strip()


def preflight_worktree_deletion(workspace: pathlib.Path) -> list[str]:
    uid = os.geteuid()
    foreign: list[pathlib.Path] = []
    readonly: list[pathlib.Path] = []
    unreadable = False
    for current, directories, files in os.walk(workspace, topdown=True, followlinks=False):
        current_path = pathlib.Path(current)
        for entry in [*directories, *files]:
            item = current_path / entry
            try:
                info = item.lstat()
            except FileNotFoundError:
                continue
            except OSError:
                unreadable = True
                continue
            if info.st_uid != uid:
                foreign.append(item)
            elif stat.S_ISDIR(info.st_mode) and not info.st_mode & stat.S_IWUSR:
                readonly.append(item)
    if unreadable and not foreign:
        raise WorktreeError(
            f"the ownership scan of {workspace} could not traverse the whole tree; "
            "worktree removal was not attempted. Registration and the branch are preserved."
        )
    if foreign:
        listing = "\n".join(f"foreign-owned: {item}" for item in foreign[:20])
        raise WorktreeError(
            f"{workspace} contains {len(foreign)} entries not owned by the current user; "
            f"worktree removal was not attempted. Registration and the branch are preserved.\n{listing}"
        )
    notes: list[str] = []
    for item in readonly:
        try:
            os.chmod(item, stat.S_IMODE(item.lstat().st_mode) | stat.S_IWUSR)
        except OSError as error:
            raise WorktreeError(
                f"failed to make read-only directory writable: {item}: {error}. "
                "Worktree removal was not attempted; fix permissions manually."
            ) from error
    if readonly:
        notes.append(f"made {len(readonly)} read-only director{'y' if len(readonly) == 1 else 'ies'} writable")
    return notes


def report_worktree_remove_failure(workspace: pathlib.Path, branch: str | None, root: pathlib.Path) -> str:
    uid = os.geteuid()
    foreign: list[str] = []
    scan_failed = False
    for current, directories, files in os.walk(workspace, topdown=True, followlinks=False):
        current_path = pathlib.Path(current)
        for entry in [*directories, *files]:
            item = current_path / entry
            try:
                if item.lstat().st_uid != uid:
                    foreign.append(str(item))
            except OSError:
                scan_failed = True
    lines: list[str] = []
    if scan_failed:
        lines.append(f"Obstruction: the ownership scan of {workspace} could not be completed; the inventory below may be incomplete.")
    if foreign:
        lines.append(f"Obstruction: {workspace} still contains {len(foreign)} entries not owned by the current user:")
        lines.extend(f"foreign-owned: {item}" for item in foreign[:20])
    elif not scan_failed:
        lines.append("Obstruction: no foreign-owned entries remain.")
    registered = any(path == workspace.resolve(strict=False) for path in registered_worktree_paths(root))
    if not registered:
        lines.append(f"git already unregistered {workspace}; the directory residue remains and branch {branch or '(detached)'} is preserved.")
        lines.append(f"Recovery: fix the obstruction above, rm -rf {workspace}, then git branch -D {branch}.")
    else:
        lines.append(f"worktree still registered; branch {branch or '(detached)'} preserved.")
    return "\n".join(lines)


def bootstrap_report(worktree_abs: pathlib.Path) -> list[str]:
    lines: list[str] = []
    has_cargo = (worktree_abs / "Cargo.toml").is_file()
    has_python = (worktree_abs / "pyproject.toml").is_file() or (worktree_abs / "uv.lock").is_file()
    if has_cargo:
        lines.append("==> Cargo.toml present (Rust workspace): no bootstrap commands were run.")
        lines.append("    Build artifacts divert to the dev-cache subtree via CARGO_TARGET_DIR when the dev-cache environment is active.")
        if (worktree_abs / "scripts" / "rust_gate.sh").is_file():
            lines.append("    Gate: ./scripts/rust_gate.sh (fmt, clippy, tests, isolated smoke); Postgres tests need Docker and fail clearly without it.")
        else:
            lines.append("    Gate: cargo fmt --all -- --check && cargo clippy --all-targets -- -D warnings")
        if (worktree_abs / "rust-toolchain.toml").is_file():
            lines.append("    rust-toolchain.toml pins the toolchain; the first cargo command may download it.")
        if (worktree_abs / "scripts" / "install-hooks.sh").is_file():
            lines.append("    Commit gate not installed automatically: run ./scripts/install-hooks.sh if you want it.")
    if has_python:
        lines.append("==> pyproject.toml present: bootstrap is 'uv sync'; run 'tools/worktree-create.py --sync ...' or 'uv sync' manually.")
    if not has_cargo and not has_python:
        lines.append("==> No Cargo.toml or pyproject.toml in this worktree; nothing to bootstrap.")
    return lines


def sync_python(worktree_abs: pathlib.Path, cache_env: dict[str, str] | None = None) -> list[str]:
    if not ((worktree_abs / "pyproject.toml").is_file() or (worktree_abs / "uv.lock").is_file()):
        return ["--sync given but no pyproject.toml/uv.lock in the worktree; nothing to sync."]
    environment = dict(os.environ)
    if cache_env:
        environment.update(cache_env)
    if not shutil.which("uv", path=environment.get("PATH")):
        return ["NOTE: pyproject.toml present but 'uv' is not on PATH; --sync skipped."]
    result = subprocess.run(
        ["uv", "sync"],
        cwd=worktree_abs,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise WorktreeError(
            "uv sync failed inside the worktree.\n"
            f"{result.stdout.strip()}\n{result.stderr.strip()}\n"
            f"Recovery: cd {worktree_abs} && uv sync"
        )
    return ["uv sync completed (worktree-local .venv)."]
