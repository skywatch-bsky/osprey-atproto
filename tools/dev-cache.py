#!/usr/bin/env python3
"""Resolve, claim, and reclaim per-checkout development cache subtrees."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import pathlib
import shlex
import shutil
import stat
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from typing import Iterator

OWNER_NAME = ".dev-cache-owner.json"
ENVRC_BEGIN = "# --- polytoken-dev-cache begin ---"
ENVRC_END = "# --- polytoken-dev-cache end ---"
LEGACY_ENVRC_BEGIN = "# --- polytoken-build-tmp begin ---"
LEGACY_ENVRC_END = "# --- polytoken-build-tmp end ---"
OWNER_VERSION = "DevCacheOwnerV1"




WORKTREE_DIRS = (
    "tmp",
    "pycache",
    "cargo-target",
    "scratch",
)



GIT_ENV_SCRUB = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_INDEX_VERSION",
    "GIT_NAMESPACE",
    "GIT_SUPER_PREFIX",
)

_SKIP_NOTE_PRINTED = False


class DevCacheError(Exception):
    pass


def _git_env() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if key not in GIT_ENV_SCRUB}


@dataclass(frozen=True)
class DevCacheOwnerV1:
    schema: str
    source: str
    worktree_name: str

    def __post_init__(self) -> None:
        if self.schema != OWNER_VERSION or not pathlib.Path(self.source).is_absolute() or not valid_name(self.worktree_name):
            raise DevCacheError("owner record requires an absolute source and valid worktree name")


def valid_name(value: str) -> bool:
    return bool(value) and value not in {".", "..", ".locks"} and "/" not in value and "\x00" not in value


def source_root(source: pathlib.Path | None = None) -> pathlib.Path:
    cwd = source or pathlib.Path.cwd()
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=cwd,
            env=_git_env(),
            check=True,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError) as error:
        raise DevCacheError("cannot resolve checkout root from Git") from error
    return pathlib.Path(result.stdout.strip()).resolve(strict=True)


def branch_name(root: pathlib.Path) -> str:
    try:
        result = subprocess.run(
            ["git", "symbolic-ref", "--quiet", "--short", "HEAD"],
            cwd=root,
            env=_git_env(),
            check=True,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError) as error:
        raise DevCacheError("detached checkout has no development cache name") from error
    branch = result.stdout.strip()
    if not branch:
        raise DevCacheError("detached checkout has no development cache name")
    return branch


def worktree_name(root: pathlib.Path, explicit: str | None = None) -> str:
    if explicit is not None:
        name = explicit
    elif root.parent.name == ".worktrees":
        name = root.name
    else:
        name = branch_name(root).replace("/", "_")
    if not valid_name(name):
        raise DevCacheError(f"invalid development cache name: {name!r}")
    return name


def cache_base(env: dict[str, str] | os._Environ[str]) -> pathlib.Path:
    override = env.get("POLYTOKEN_DEV_CACHE_ROOT")
    if override is not None:
        if not override:
            raise DevCacheError("POLYTOKEN_DEV_CACHE_ROOT must not be empty")
        path = pathlib.Path(override)
        if not path.is_absolute():
            raise DevCacheError("POLYTOKEN_DEV_CACHE_ROOT must resolve to an absolute path")
        try:
            return path.resolve(strict=False)
        except (OSError, RuntimeError) as error:
            raise DevCacheError(f"cannot resolve development cache root {path}: {error}") from error
    xdg = env.get("XDG_CACHE_HOME")
    if xdg:
        base = pathlib.Path(xdg)
    else:
        home = env.get("HOME")
        if not home:
            raise DevCacheError("HOME must be set when POLYTOKEN_DEV_CACHE_ROOT and XDG_CACHE_HOME are unset")
        base = pathlib.Path(home).expanduser() / ".cache"
    return base / "osprey-atproto" / "dev"


def cache_namespace(source: pathlib.Path, env: dict[str, str] | os._Environ[str]) -> str:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=source,
            env=_git_env(),
            check=True,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError) as error:
        raise DevCacheError("cannot resolve the git common dir for cache namespacing") from error
    common = pathlib.Path(result.stdout.strip())
    if not common.is_absolute():
        common = source / common
    return hashlib.sha256(str(common.resolve(strict=False)).encode()).hexdigest()[:12]


def configured_root(env: dict[str, str] | os._Environ[str], source: pathlib.Path | None = None) -> pathlib.Path:
    base = cache_base(env)
    if env.get("POLYTOKEN_DEV_CACHE_ROOT") is not None:
        return base
    if source is None:
        raise DevCacheError("a source checkout is required to derive the default development cache root")
    return base / cache_namespace(source, env)


def candidate_roots(env: dict[str, str] | os._Environ[str]) -> list[pathlib.Path]:
    if env.get("POLYTOKEN_DEV_CACHE_ROOT") is not None:
        return [cache_base(env)]
    dev_dir = cache_base(env)
    if not dev_dir.is_dir():
        return []
    return sorted(entry for entry in dev_dir.iterdir() if entry.is_dir() and not entry.is_symlink())


def _mkdir_private(path: pathlib.Path) -> None:
    if path.is_symlink():
        raise DevCacheError(f"cache directory must not be a symlink: {path}")
    if path.exists() and not path.is_dir():
        raise DevCacheError(f"cache path is not a directory: {path}")
    try:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError as error:
        raise DevCacheError(f"cannot create cache directory {path}: {error}") from error
    if path.is_symlink() or not path.is_dir():
        raise DevCacheError(f"cache path is not a regular directory: {path}")
    try:
        os.chmod(path, stat.S_IMODE(path.stat().st_mode) & ~0o077)
    except OSError as error:
        raise DevCacheError(f"cannot secure cache directory {path}: {error}") from error


def _owner_payload(source: pathlib.Path, name: str) -> dict[str, str]:
    return asdict(DevCacheOwnerV1(OWNER_VERSION, str(source), name))


def _write_owner(path: pathlib.Path, source: pathlib.Path, name: str) -> None:
    payload = _owner_payload(source, name)
    target = path / OWNER_NAME
    temporary = path / f"{OWNER_NAME}.tmp-{os.getpid()}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    descriptor = os.open(temporary, flags, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _verify_or_claim_worktree_cache(path: pathlib.Path, source: pathlib.Path, name: str) -> None:
    expected = _owner_payload(source, name)
    if path.is_symlink():
        raise DevCacheError(f"worktree cache must not be a symlink: {path}")
    if path.exists():
        marker_path = path / OWNER_NAME
        try:
            actual = json.loads(marker_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise DevCacheError(f"refusing to adopt cache without a valid owner record: {path}") from error
        if actual != expected:
            raise DevCacheError(f"cache owner does not match this worktree: {path}")
        return
    _mkdir_private(path)
    _write_owner(path, source, name)


def _derived_name(source: pathlib.Path, explicit: str | None) -> str | None:
    if explicit is not None:
        if not valid_name(explicit):
            raise DevCacheError(f"invalid development cache name: {explicit!r}")
        return explicit
    root = source.resolve(strict=False)
    try:
        return worktree_name(root)
    except DevCacheError:
        return None


@contextmanager
def _lifecycle_lock(cache_root: pathlib.Path, name: str) -> Iterator[None]:
    lock_root = cache_root / ".locks"
    _mkdir_private(lock_root)
    lock_path = lock_root / f"{hashlib.sha256(name.encode()).hexdigest()}.lock"
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def _process_holders(root: pathlib.Path) -> list[str]:
    global _SKIP_NOTE_PRINTED
    if sys.platform.startswith("linux"):
        proc = pathlib.Path("/proc")
        if not proc.is_dir() or not os.access(proc, os.R_OK | os.X_OK):
            raise DevCacheError("Linux process inventory is unavailable")
        uid = os.getuid()
        holders: list[str] = []
        skipped = 0
        try:
            entries = list(proc.iterdir())
        except OSError as error:
            raise DevCacheError(f"cannot enumerate Linux process inventory: {error}") from error
        for entry in entries:
            if not entry.name.isdigit():
                continue
            try:
                if entry.stat().st_uid != uid:
                    continue
                links = [entry / "cwd"]
                fd_dir = entry / "fd"
                try:
                    links.extend(fd_dir.iterdir())
                except FileNotFoundError:
                    continue
                except PermissionError:
                    if fd_dir.is_dir():
                        skipped += 1
                    continue
                for link in links:
                    try:
                        target = pathlib.Path(os.readlink(link))
                    except FileNotFoundError:
                        continue
                    except PermissionError:
                        if os.path.lexists(link):
                            skipped += 1
                        continue
                    try:
                        target.relative_to(root)
                    except ValueError:
                        continue
                    holders.append(f"{entry.name}:{link.name}:{target}")
                    break
            except FileNotFoundError:
                continue
            except PermissionError as error:
                raise DevCacheError(f"cannot inspect process {entry.name}: permission denied") from error
        if skipped and not _SKIP_NOTE_PRINTED:
            _SKIP_NOTE_PRINTED = True
            print(f"note: {skipped} same-uid pid(s) had an unreadable fd/ or cwd and were skipped", file=sys.stderr)
        return holders
    if sys.platform == "darwin":
        try:
            result = subprocess.run(["lsof", "-t", "+D", str(root)], capture_output=True, text=True)
        except OSError as error:
            raise DevCacheError(f"cannot inspect processes holding {root}: {error}") from error
        if result.returncode not in (0, 1) or result.stderr:
            raise DevCacheError(f"lsof could not complete process inspection: {result.stderr.strip()}")
        return [f"pid:{line}" for line in result.stdout.splitlines() if line.strip()]
    raise DevCacheError(f"process liveness inspection unsupported on {sys.platform}")


def _remove_tree(root: pathlib.Path) -> None:

    def retry(func, path, error):
        error = error[1] if isinstance(error, tuple) else error
        if not isinstance(error, PermissionError):
            raise error
        candidates = [os.path.dirname(path)]
        if not os.path.islink(path) and os.path.isdir(path):
            candidates.append(path)
        for candidate in candidates:
            if candidate != str(root) and not candidate.startswith(f"{root}{os.sep}"):
                continue
            descriptor = os.open(candidate, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                os.fchmod(descriptor, stat.S_IMODE(os.fstat(descriptor).st_mode) | stat.S_IRWXU)
            finally:
                os.close(descriptor)
        func(path)

    if sys.version_info >= (3, 12):
        shutil.rmtree(root, onexc=retry)
    else:
        shutil.rmtree(root, onerror=retry)


def reclaim(
    source: pathlib.Path,
    name: str | None = None,
    env: dict[str, str] | os._Environ[str] = os.environ,
    cache_root: pathlib.Path | None = None,
) -> bool:
    if not source.is_absolute():
        raise DevCacheError("reclamation requires an absolute source path")
    name = _derived_name(source, name)
    if name is None:
        return False
    if cache_root is None:
        cache_root = configured_root(env, source)
    cache_root = cache_root.resolve(strict=False)
    target = cache_root / name
    with _lifecycle_lock(cache_root, name):
        if target.is_symlink():
            raise DevCacheError(f"refusing to follow worktree cache symlink: {target}")
        if not target.exists():
            return False
        try:
            resolved_target = target.resolve(strict=True)
            resolved_target.relative_to(cache_root)
        except (OSError, ValueError) as error:
            raise DevCacheError(f"cache subtree is outside the resolved managed root: {target}") from error
        marker_path = target / OWNER_NAME
        try:
            marker = json.loads(marker_path.read_text(encoding="utf-8"))
            owner = DevCacheOwnerV1(**marker)
        except (OSError, ValueError, TypeError) as error:
            raise DevCacheError(f"cache subtree has no valid ownership record: {target}") from error
        expected = DevCacheOwnerV1(OWNER_VERSION, str(source.resolve(strict=False)), name)
        if owner != expected:
            raise DevCacheError(f"cache ownership does not match the selected worktree: {target}")
        holders = _process_holders(resolved_target)
        if holders:
            raise DevCacheError(f"worktree cache has live process holders: {', '.join(holders)}")
        for current, directories, files in os.walk(target, topdown=True, followlinks=False):
            current_path = pathlib.Path(current)
            for entry in [*directories, *files]:
                item = current_path / entry
                if item.is_symlink():
                    continue
                try:
                    item.resolve(strict=True).relative_to(cache_root)
                except (OSError, ValueError) as error:
                    raise DevCacheError(f"cache entry escaped the resolved managed root: {item}") from error
            directories[:] = [entry for entry in directories if not (current_path / entry).is_symlink()]
        for child in target.iterdir():
            if child.name == OWNER_NAME:
                continue
            if child.is_dir() and not child.is_symlink():
                _remove_tree(child)
            else:
                child.unlink()
        marker_path.unlink()
        target.rmdir()
        if target.exists() or target.is_symlink():
            raise DevCacheError(f"worktree cache subtree remains after removal: {target}")
        return True


def verify_quiet(
    source: pathlib.Path,
    name: str | None = None,
    env: dict[str, str] | os._Environ[str] = os.environ,
    cache_root: pathlib.Path | None = None,
) -> None:
    if not source.is_absolute():
        raise DevCacheError("verification requires an absolute source path")
    name = _derived_name(source, name)
    if name is None:
        return
    if cache_root is None:
        cache_root = configured_root(env, source)
    cache_root = cache_root.resolve(strict=False)
    target = cache_root / name
    if target.is_symlink() or not target.exists():
        return
    holders = _process_holders(target.resolve(strict=True))
    if holders:
        raise DevCacheError(f"worktree cache has live process holders: {', '.join(holders)}")


def environment(
    source: pathlib.Path | None = None,
    explicit_name: str | None = None,
    env: dict[str, str] | os._Environ[str] = os.environ,
    initialize: bool = False,
    owner_source: pathlib.Path | None = None,
) -> dict[str, str]:
    root = source_root(source)
    name = worktree_name(root, explicit_name)
    owner = (owner_source or root).resolve(strict=False)
    cache_root = configured_root(env, root)
    worktree_cache = cache_root / name
    paths = {
        key: str(worktree_cache / relative)
        for key, relative in {
            "TMPDIR": "tmp",
            "CARGO_TARGET_DIR": "cargo-target",
            "PYTHONPYCACHEPREFIX": "pycache",
            "POLYTOKEN_DEV_SCRATCH_DIR": "scratch",
        }.items()
    }
    result = {
        "POLYTOKEN_DEV_CACHE_ROOT": str(cache_root),
        "POLYTOKEN_DEV_WORKTREE_CACHE": str(worktree_cache),
        "POLYTOKEN_DEV_WORKTREE_NAME": name,
        "POLYTOKEN_DEV_SOURCE_ROOT": str(root),
        **paths,
        "TMP": paths["TMPDIR"],
        "TEMP": paths["TMPDIR"],
    }
    if initialize:
        _mkdir_private(cache_root)
        with _lifecycle_lock(cache_root, name):
            if worktree_cache.is_symlink():
                raise DevCacheError(f"worktree cache must not be a symlink: {worktree_cache}")
            _verify_or_claim_worktree_cache(worktree_cache, owner, name)
            for relative in WORKTREE_DIRS:
                managed = worktree_cache / relative
                if managed.exists() or managed.is_symlink():
                    if managed.is_symlink() or not managed.is_dir():
                        raise DevCacheError(f"managed worktree cache path is not a directory: {managed}")
                _mkdir_private(managed)
    return result


def rewrite_envrc(path: pathlib.Path) -> None:
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        raise DevCacheError(f"refusing to rewrite missing or symlinked envrc: {path}")
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as error:
        raise DevCacheError(f"cannot read envrc {path}: {error}") from error
    retained: list[str] = []
    inside = False
    for line in lines:
        if line in (ENVRC_BEGIN, LEGACY_ENVRC_BEGIN):
            if inside:
                raise DevCacheError(f"nested managed environment block in {path}")
            inside = True
            continue
        if line in (ENVRC_END, LEGACY_ENVRC_END):
            if not inside:
                raise DevCacheError(f"unmatched managed environment end marker in {path}")
            inside = False
            continue
        if inside or line.startswith("export TMPDIR="):
            continue
        retained.append(line)
    if inside:
        raise DevCacheError(f"unterminated managed environment block in {path}")
    block = [
        ENVRC_BEGIN,
        'source "$(git rev-parse --show-toplevel)/tools/dev-cache-env.sh"',
        "polytoken_dev_cache_init",
        ENVRC_END,
    ]
    temporary = path.with_name(f"{path.name}.rewrite-{os.getpid()}")
    try:
        temporary.write_text("\n".join([*retained, "", *block, ""]), encoding="utf-8")
        os.chmod(temporary, stat.S_IMODE(path.stat().st_mode))
        os.replace(temporary, path)
    except OSError as error:
        temporary.unlink(missing_ok=True)
        raise DevCacheError(f"cannot update envrc {path}: {error}") from error


def _registered_checkout(path: pathlib.Path) -> bool:
    try:
        result = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--is-inside-work-tree"],
            check=False,
            env=_git_env(),
            capture_output=True,
            text=True,
        )
    except OSError:
        return False
    return result.returncode == 0 and result.stdout.strip() == "true"


def _subtree_status(entry: pathlib.Path) -> dict[str, object]:
    try:
        marker = json.loads((entry / OWNER_NAME).read_text(encoding="utf-8"))
        owner = DevCacheOwnerV1(**marker)
    except (OSError, ValueError, TypeError):
        return {"status": "unverified", "eligible": False}
    source = pathlib.Path(owner.source)
    status = "live" if _registered_checkout(source) else "orphan"
    holders = _process_holders(entry.resolve(strict=True))
    return {
        "status": status,
        "source": str(source),
        "worktree_name": owner.worktree_name,
        "holders": holders,
        "eligible": status == "orphan" and not holders,
    }


def _directory_size(path: pathlib.Path) -> int:
    total = 0
    for current, directories, files in os.walk(path, followlinks=False):
        current_path = pathlib.Path(current)
        directories[:] = [entry for entry in directories if not (current_path / entry).is_symlink()]
        for entry in [*directories, *files]:
            try:
                total += (current_path / entry).lstat().st_size
            except (FileNotFoundError, OSError):
                continue
    return total


def collect_garbage(env: dict[str, str] | os._Environ[str] = os.environ, write: bool = False) -> dict[str, object]:
    roots = candidate_roots(env)
    report: dict[str, object] = {"root": str(cache_base(env)), "subtrees": [], "reclaimed": [], "skipped": []}
    subtrees: list[dict[str, object]] = []
    for cache_root in roots:
        for entry in sorted(cache_root.iterdir()):
            if entry.name == ".locks" or entry.is_symlink() or not entry.is_dir():
                continue
            status = _subtree_status(entry)
            status.update({"path": str(entry), "size_bytes": _directory_size(entry)})
            subtrees.append(status)
    report["subtrees"] = subtrees
    if write:
        for status in subtrees:
            if not status["eligible"]:
                continue
            try:
                reclaim(
                    pathlib.Path(str(status["source"])),
                    str(status["worktree_name"]),
                    env,
                    cache_root=pathlib.Path(str(status["path"])).parent,
                )
                report["reclaimed"].append(str(status["path"]))
            except DevCacheError as error:
                report["skipped"].append({"path": str(status["path"]), "reason": str(error)})
    return report


def _print_garbage(report: dict[str, object]) -> None:
    def gigabytes(value: object) -> str:
        return f"{int(value) / (1 << 30):.2f} GiB" if isinstance(value, int) else "unknown"

    print(f"dev-cache root: {report['root']}")
    for status in report["subtrees"]:
        detail = f"source={status.get('source', 'unverified')}"
        if status.get("holders"):
            detail += f" holders={len(status['holders'])}"
        print(f"  {status['status']:<10} {'eligible' if status['eligible'] else 'kept':<9} {gigabytes(status['size_bytes']):>12}  {status['path']}  ({detail})")
    for path in report["reclaimed"]:
        print(f"reclaimed: {path}")
    for item in report["skipped"]:
        print(f"not reclaimed: {item['path']}: {item['reason']}")


def _print_shell_environment(values: dict[str, str]) -> None:
    for key, value in values.items():
        print(f"export {key}={shlex.quote(value)}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    subparsers = parser.add_subparsers(dest="command", required=True)
    init_parser = subparsers.add_parser("init", help="claim this checkout's cache and print its environment")
    init_parser.add_argument("--source")
    init_parser.add_argument("--worktree-name")
    init_parser.add_argument("--owner-source")
    init_parser.add_argument("--shell", action="store_true")
    resolve_parser = subparsers.add_parser("resolve", help="print the cache environment without claiming")
    resolve_parser.add_argument("--source")
    resolve_parser.add_argument("--worktree-name")
    resolve_parser.add_argument("--shell", action="store_true")
    path_parser = subparsers.add_parser("worktree-cache", help="print this checkout's cache subtree path")
    path_parser.add_argument("--source", required=True)
    path_parser.add_argument("--worktree-name")
    check_parser = subparsers.add_parser("check", help="fail if a live process holds the cache; remove nothing")
    check_parser.add_argument("--source", required=True)
    check_parser.add_argument("--worktree-name")
    reclaim_parser = subparsers.add_parser("reclaim", help="remove one worktree's cache subtree")
    reclaim_parser.add_argument("--source", required=True)
    reclaim_parser.add_argument("--worktree-name")
    gc_parser = subparsers.add_parser("gc", help="preview or reclaim orphaned cache subtrees")
    gc_parser.add_argument("--write", action="store_true")
    gc_parser.add_argument("--json", action="store_true")
    envrc_parser = subparsers.add_parser("rewrite-envrc", help="install the managed environment block in an .envrc")
    envrc_parser.add_argument("--path", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "reclaim":
            if reclaim(pathlib.Path(args.source), args.worktree_name):
                print(
                    "removed development cache subtree: "
                    f"{configured_root(os.environ, pathlib.Path(args.source)) / _derived_name(pathlib.Path(args.source), args.worktree_name)}"
                )
        elif args.command == "worktree-cache":
            name = _derived_name(pathlib.Path(args.source), args.worktree_name)
            if name is None:
                raise DevCacheError("checkout has no development cache name (detached HEAD outside .worktrees)")
            print(configured_root(os.environ, pathlib.Path(args.source)) / name)
        elif args.command == "check":
            verify_quiet(pathlib.Path(args.source), args.worktree_name)
        elif args.command == "gc":
            report = collect_garbage(os.environ, write=args.write)
            if args.json:
                print(json.dumps(report, sort_keys=True))
            else:
                _print_garbage(report)
        elif args.command == "rewrite-envrc":
            rewrite_envrc(pathlib.Path(args.path))
        else:
            values = environment(
                pathlib.Path(args.source) if args.source else None,
                args.worktree_name,
                initialize=args.command == "init",
                owner_source=pathlib.Path(args.owner_source) if args.command == "init" and args.owner_source else None,
            )
            if args.shell:
                _print_shell_environment(values)
            else:
                print(json.dumps(values, sort_keys=True))
    except DevCacheError as error:
        print(f"dev-cache: ERROR: {error}", file=sys.stderr)
        return 2
    except subprocess.CalledProcessError as error:
        print(f"dev-cache: ERROR: command failed: {error.cmd}: {error}", file=sys.stderr)
        return 2
    except OSError as error:
        print(f"dev-cache: ERROR: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
