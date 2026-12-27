#!/usr/bin/env python3

from __future__ import annotations

import argparse
import array
import ctypes
import datetime
import errno
import fcntl
import hashlib
import importlib.util
import json
import math
import os
import pathlib
import random
import re
import secrets
import select
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse

DEFAULT_REDIS_URL = "redis://broker:6379"
ENV_REDIS_URL = "POLYTOKEN_MERGE_REDIS_URL"
LEASE_KEY = "osprey-atproto:merge-coordinator:main"
DEFAULT_LEASE_TTL_MS = 180_000
DEFAULT_ACQUIRE_TIMEOUT_S = 86_400.0
SOCKET_RECORD_NAME = "socket-path"
MAX_REQUEST_BYTES = 1 << 20
MAX_REPLY_BYTES = 2 << 20
OUTPUT_TAIL_BYTES = 8192
EXEC_REPLY_TAIL_BYTES = 16384
STREAM_TAIL_BYTES = 65536
ACCEPT_POLL_S = 0.5
REQUEST_READ_TIMEOUT_S = 30.0
CHILD_REAP_TIMEOUT_S = 20.0
GHOST_SWEEP_INTERVAL_S = 5.0
PROC_ROOT = pathlib.Path("/proc")
BAZEL_SERVER_MARKERS = ("devtools.build.lib", "javalog.properties")
HOST_BUILD_LOCK = pathlib.Path(__file__).resolve().parent / "host-build-lock.py"
PROC_STAT = pathlib.Path("/proc/self/stat")
HOLD_STARTUP_S = 60.0
HOLD_REAP_S = 5.0
HOLD_POLL_S = 0.2
HOLD_FRAME_BYTES = 65536
HOLD_CHANNEL_FDS = 8
HOLD_LOCK_ENV = "POLYTOKEN_HOST_BUILD_LOCK_PATH"
HOLD_LOCK_CTX_ENV = "POLYTOKEN_HOST_BUILD_LOCK_LOCK"
HOLD_OWNER_CTX_ENV = "POLYTOKEN_HOST_BUILD_LOCK_OWNER"
HOLD_SERVER_CTX_ENV = "POLYTOKEN_HOST_BUILD_LOCK_SERVER"

QUEUE_PREFIX = "osprey-atproto:merge-queue:"
QUEUE_REGULAR_KEY = QUEUE_PREFIX + "regular"
QUEUE_PRIORITY_KEY = QUEUE_PREFIX + "priority"
QUEUE_ENTRY_PREFIX = QUEUE_PREFIX + "entry:"
QUEUE_ACTIVE_PREFIX = QUEUE_PREFIX + "active:"
QUEUE_REQUEST_PREFIX = QUEUE_PREFIX + "request:"
QUEUE_REDEMPTION_PREFIX = QUEUE_PREFIX + "redemption:"
QUEUE_EVENTS_KEY = QUEUE_PREFIX + "events"
QUEUE_PRESENCE_TTL_MS = 30_000


def _env_positive_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if not math.isfinite(value) or value <= 0:
        return default
    return value


QUEUE_RENEW_INTERVAL_S = min(
    _env_positive_float("POLYTOKEN_MERGE_QUEUE_RENEW_INTERVAL_S", 10.0),
    QUEUE_PRESENCE_TTL_MS / 3000.0,
)
QUEUE_WAIT_POLL_S = 0.5
QUEUE_FLOCK_SLICE_S = 0.5
QUEUE_EVENT_CAP = 1000
QUEUE_SCAN_CAP = 10_000
REDEMPTION_TTL_MS = 24 * 60 * 60 * 1000
HOLDER_CLASSES = ("merge", "release", "diagnostic")
PREEMPTABLE_CLASSES = ("merge",)
REDEMPTION_NONCE_BYTES = 16

RENEW_LUA = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('pexpire', KEYS[1], ARGV[2]) end return 0"
)
RELEASE_LUA = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('del', KEYS[1]) end return 0"
)

EXIT_OK = 0
EXIT_REFUSAL = 2
EXIT_FAILURE = 1
EXIT_EXEC_TIMEOUT = 124
EXIT_EXEC_KILLED = 125


class TimeSource:

    def __init__(self) -> None:
        self.monotonic = time.monotonic
        self.sleep = time.sleep


TIME = TimeSource()


class CoordinatorError(Exception):

    def __init__(self, stage: str, message: str) -> None:
        super().__init__(message)
        self.stage = stage
        self.message = message


class _Cancel(Exception):
    pass


class SupervisorStopped(CoordinatorError):
    def __init__(self) -> None:
        super().__init__("aborted", "supervisor is stopping; refusing spawn")


class RedisError(Exception):
    pass


def now_utc() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def _tail(data: bytes, limit: int) -> str:
    text = data.decode("utf-8", errors="replace")
    if len(text) > limit:
        return "...[truncated]..." + text[-limit:]
    return text


def _oneline(value: object, limit: int = 400) -> str:
    text = re.sub(r"\s+", " ", str(value)).strip()
    return text[:limit]


def _safe_label(label: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", label)[:48] or "op"


def emit_marker(**fields: object) -> None:
    parts = ["agent-notification", "merge-coordinator"]
    for key, value in fields.items():
        parts.append(f"{key}={_oneline(value)}")
    print(" ".join(parts), flush=True)


_EMITTED_MARKER_KEYS: set[str] = set()


def emit_state_marker(event: str, dedupe_key: str | None = None,
                      **fields: object) -> None:
    key = dedupe_key or event
    if key in _EMITTED_MARKER_KEYS:
        return
    _EMITTED_MARKER_KEYS.add(key)
    parts = ["agent-notification", "merge-coordinator", f"event={event}"]
    for name, value in fields.items():
        parts.append(f"{name}={_oneline(value)}")
    print(" ".join(parts), flush=True)


def _proc_scan_available() -> bool:
    return sys.platform.startswith("linux")


def is_bazel_server(cmdline: list[str]) -> bool:
    return bool(
        cmdline
        and cmdline[0].startswith("bazel(")
        and any(marker in token for token in cmdline for marker in BAZEL_SERVER_MARKERS)
    )


def _proc_cmdline(path: pathlib.Path) -> list[str]:
    raw = path.read_bytes()
    return [part.decode("utf-8", errors="replace") for part in raw.split(b"\x00") if part]


def _proc_identity(path: pathlib.Path) -> dict[str, object]:
    identity: dict[str, object] = {"proc_inode": os.stat(path).st_ino}
    stat_bytes = (path / "stat").read_bytes()
    closing = stat_bytes.rfind(b")")
    if closing < 0:
        raise OSError("malformed proc stat")
    fields = stat_bytes[closing + 2 :].split()
    if len(fields) <= 19:
        raise OSError("incomplete proc stat")
    identity["start_time"] = fields[19].decode("ascii", errors="replace")
    return identity


def _same_proc_identity(path: pathlib.Path, identity: dict[str, object]) -> bool:
    try:
        current = _proc_identity(path)
    except (FileNotFoundError, ProcessLookupError, PermissionError, OSError):
        return False
    return current == identity


def _proc_state(path: pathlib.Path) -> str:
    stat_bytes = (path / "stat").read_bytes()
    closing = stat_bytes.rfind(b")")
    if closing < 0:
        raise OSError("malformed proc stat")
    fields = stat_bytes[closing + 2 :].split()
    if not fields:
        raise OSError("incomplete proc stat")
    return fields[0].decode("ascii", errors="replace")


def _proc_exited(path: pathlib.Path, identity: dict[str, object]) -> bool:
    if not _same_proc_identity(path, identity):
        return True
    try:
        return _proc_state(path) == "Z"
    except (FileNotFoundError, ProcessLookupError, PermissionError, OSError):
        return True


def _proc_uid(path: pathlib.Path) -> int | None:
    try:
        text = (path / "status").read_text(errors="replace")
    except (FileNotFoundError, ProcessLookupError, PermissionError, OSError):
        return None
    for line in text.splitlines():
        if line.startswith("Uid:"):
            fields = line.split()
            if len(fields) >= 2:
                try:
                    return int(fields[1])
                except ValueError:
                    return None
            return None
    return None


def _scan_lock_fd_processes(
    lock_path: pathlib.Path | str,
    exclude_fd: int | None = None,
    proc_root: pathlib.Path | str | None = None,
) -> tuple[list[dict[str, object]], list[dict[str, object]]] | None:
    if not _proc_scan_available():
        return None
    root = pathlib.Path(proc_root) if proc_root is not None else PROC_ROOT
    try:
        lock_stat = os.stat(lock_path)
        lock_inode = (lock_stat.st_dev, lock_stat.st_ino)
        process_dirs = list(os.scandir(root))
    except (FileNotFoundError, ProcessLookupError, PermissionError, OSError):
        return None

    holders: list[dict[str, object]] = []
    inspected: list[dict[str, object]] = []
    own_uid = os.getuid()
    for process_entry in process_dirs:
        if not process_entry.name.isdigit():
            continue
        pid = int(process_entry.name)
        process_path = root / process_entry.name
        uid = _proc_uid(process_path)
        foreign = uid is not None and uid != own_uid
        record: dict[str, object] = {
            "pid": pid,
            "fd_dir_unreadable": False,
            "fd_entry_vanished": False,
            "cmdline_unreadable": False,
            "uid": uid,
        }
        try:
            identity = _proc_identity(process_path)
            fd_entries = list(os.scandir(process_path / "fd"))
        except (FileNotFoundError, ProcessLookupError, PermissionError, OSError):
            if foreign:
                continue
            try:
                os.stat(process_path / "stat")
            except (FileNotFoundError, ProcessLookupError):
                continue
            except OSError:
                pass
            record["fd_dir_unreadable"] = True
            try:
                record["hidden_cmdline"] = _proc_cmdline(process_path / "cmdline")
            except (FileNotFoundError, ProcessLookupError, PermissionError, OSError):
                record["hidden_cmdline"] = []
                record["cmdline_unreadable"] = True
            inspected.append(record)
            continue
        if foreign:
            continue
        holder_fds: list[int] = []
        for fd_entry in fd_entries:
            if not fd_entry.name.isdigit():
                continue
            fd = int(fd_entry.name)
            if pid == os.getpid() and exclude_fd is not None and fd == exclude_fd:
                continue
            fd_path = process_path / "fd" / fd_entry.name
            try:
                fd_stat = os.stat(fd_path)
            except (FileNotFoundError, ProcessLookupError, PermissionError, OSError):
                record["fd_entry_vanished"] = True
                continue
            if (fd_stat.st_dev, fd_stat.st_ino) == lock_inode:
                holder_fds.append(fd)
        cmdline: list[str] = []
        try:
            cmdline = _proc_cmdline(process_path / "cmdline")
        except (FileNotFoundError, ProcessLookupError, PermissionError, OSError):
            record["cmdline_unreadable"] = True
        record["hidden_cmdline"] = cmdline
        if record["fd_entry_vanished"] or record["cmdline_unreadable"]:
            inspected.append(record)
        for fd in holder_fds:
            holders.append(
                {
                    "pid": pid,
                    "fd": fd,
                    "cmdline": cmdline,
                    "cmdline_head": cmdline[:3],
                    "process_identity": identity,
                }
            )
    return holders, inspected


def lock_fd_survivors(
    lock_path: pathlib.Path | str,
    exclude_fd: int | None = None,
    proc_root: pathlib.Path | str | None = None,
) -> list[dict[str, object]] | None:
    scanned = _scan_lock_fd_processes(lock_path, exclude_fd, proc_root)
    if scanned is None:
        return None
    return scanned[0]


def _proc_ppid(path: pathlib.Path) -> int:
    stat_bytes = (path / "stat").read_bytes()
    closing = stat_bytes.rfind(b")")
    if closing < 0:
        raise OSError("malformed proc stat")
    fields = stat_bytes[closing + 2 :].split()
    if len(fields) <= 1:
        raise OSError("incomplete proc stat")
    return int(fields[1])


def parse_flock_holders(
    locks_text: str, lock_identity: dict[str, object]
) -> list[dict[str, object]]:
    want_dev = str(lock_identity["dev"])
    want_ino = int(str(lock_identity["ino"]))
    holders: list[dict[str, object]] = []
    for raw_line in locks_text.splitlines():
        fields = raw_line.split()
        if len(fields) < 6 or fields[1] != "FLOCK":
            continue
        pid_text = fields[4]
        if not pid_text.isdigit():
            continue
        dev_ino = fields[5].split(":")
        if len(dev_ino) != 3:
            continue
        dev = f"{dev_ino[0]}:{dev_ino[1]}"
        ino = dev_ino[2]
        if not ino.isdigit():
            continue
        if dev != want_dev or int(ino) != want_ino:
            continue
        holders.append(
            {
                "pid": int(pid_text),
                "mode": fields[3],
                "dev": dev,
                "inode": int(ino),
                "raw": raw_line,
            }
        )
    return holders


def resolve_flock_lock_identity(
    lock_path: pathlib.Path | str,
) -> dict[str, object] | None:
    if not _proc_scan_available():
        return None
    try:
        stat_result = os.stat(lock_path)
    except (FileNotFoundError, ProcessLookupError, PermissionError, OSError):
        return None
    return {
        "dev": (
            f"{os.major(stat_result.st_dev):02x}:"
            f"{os.minor(stat_result.st_dev):02x}"
        ),
        "ino": stat_result.st_ino,
    }


def collect_flock_holder_records(
    lock_path: pathlib.Path | str,
) -> list[dict[str, object]] | None:
    lock_identity = resolve_flock_lock_identity(lock_path)
    if lock_identity is None:
        return None
    try:
        locks_text = (PROC_ROOT / "locks").read_text(errors="replace")
    except (FileNotFoundError, ProcessLookupError, PermissionError, OSError):
        return None
    records: list[dict[str, object]] = []
    for entry in parse_flock_holders(locks_text, lock_identity):
        pid = int(str(entry["pid"]))
        process_path = PROC_ROOT / str(pid)
        try:
            cmdline = _proc_cmdline(process_path / "cmdline")
        except (FileNotFoundError, ProcessLookupError, PermissionError, OSError):
            cmdline = []
        try:
            ppid = _proc_ppid(process_path)
        except (FileNotFoundError, ProcessLookupError, PermissionError, OSError, ValueError):
            ppid = None
        records.append({
            "pid": pid,
            "cmdline": [_cap_cmdline_token(token) for token in cmdline],
            "ppid": ppid,
        })
    return records


def _lock_fd_still_matches(
    process_path: pathlib.Path,
    fd: int,
    lock_inode: tuple[int, int],
    identity: dict[str, object],
) -> bool:
    try:
        fd_path = process_path / "fd" / str(fd)
        fd_stat = os.stat(fd_path)
    except (FileNotFoundError, ProcessLookupError, PermissionError, OSError):
        return False
    return (
        (fd_stat.st_dev, fd_stat.st_ino) == lock_inode
        and _same_proc_identity(process_path, identity)
    )


class SweepResult:

    def __init__(
        self,
        terminated: list[dict[str, object]],
        remaining: list[dict[str, object]],
        diagnostic: list[dict[str, object]],
        *,
        indeterminate: bool = False,
        error: str | None = None,
    ) -> None:
        self.terminated = terminated
        self.remaining = remaining
        self.diagnostic = diagnostic
        self.indeterminate = indeterminate
        self.error = error

    def __iter__(self):
        yield self.terminated
        yield self.remaining
        yield self.diagnostic


def _pidfd_send_signal(pidfd: int, signum: int) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    result = libc.syscall(424, pidfd, signum, 0, 0)
    if result != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def _signal_process(
    pid: int,
    process_path: pathlib.Path,
    identity: dict[str, object],
    *,
    pidfd_open=None,
    pidfd_send_signal=None,
    pidfd_close=None,
) -> bool:
    if pidfd_open is None:
        pidfd_open = getattr(os, "pidfd_open", None)
    if pidfd_send_signal is None:
        pidfd_send_signal = _pidfd_send_signal
    if pidfd_close is None:
        pidfd_close = os.close

    if pidfd_open is None:
        return False
    try:
        pidfd = pidfd_open(pid)
    except OSError as exc:
        if exc.errno in (errno.ESRCH, errno.EINVAL, errno.ENOSYS):
            return False
        raise
    if pidfd is None:
        return False
    try:
        if not _same_proc_identity(process_path, identity):
            return False
        try:
            pidfd_send_signal(pidfd, signal.SIGTERM)
            return True
        except OSError as exc:
            if exc.errno in (errno.ESRCH, errno.EINVAL, errno.ENOSYS):
                return False
            raise
    finally:
        try:
            pidfd_close(pidfd)
        except OSError:
            pass


def reclaim_bazel_lock_survivors(
    lock_path: pathlib.Path | str,
    exclude_fd: int | None = None,
    proc_root: pathlib.Path | str | None = None,
    classifier=is_bazel_server,
    timeout_s: float = CHILD_REAP_TIMEOUT_S,
    signaler=None,
    only_holders: set[tuple[int, str]] | None = None,
) -> SweepResult | None:
    if not _proc_scan_available():
        return None
    initial = lock_fd_survivors(lock_path, exclude_fd, proc_root)
    if initial is None:
        return None
    actionable: list[dict[str, object]] = []
    diagnostic: list[dict[str, object]] = []
    for holder in initial:
        (actionable if classifier(holder["cmdline"]) else diagnostic).append(holder)
    try:
        lock_stat = os.stat(lock_path)
    except (FileNotFoundError, ProcessLookupError, PermissionError, OSError):
        return None
    lock_inode = (lock_stat.st_dev, lock_stat.st_ino)
    terminated: list[dict[str, object]] = []
    signaled_pids: set[int] = set()
    process_root = pathlib.Path(proc_root) if proc_root is not None else PROC_ROOT
    signaler = _signal_process if signaler is None else signaler
    post_signal = False

    def indeterminate_result(error: str) -> SweepResult:
        unconfirmed: list[dict[str, object]] = []
        seen_pids: set[int] = set()
        for holder in terminated:
            pid = int(holder["pid"])
            if pid not in seen_pids:
                seen_pids.add(pid)
                unconfirmed.append(holder)
        return SweepResult(
            terminated,
            unconfirmed,
            diagnostic,
            indeterminate=True,
            error=error,
        )

    try:
        for holder in actionable:
            pid = int(holder["pid"])
            fd = int(holder["fd"])
            process_path = process_root / str(pid)
            identity = holder["process_identity"]
            if only_holders is not None and _holder_pin(holder) not in only_holders:
                continue
            if not _lock_fd_still_matches(process_path, fd, lock_inode, identity):
                continue
            if not _same_proc_identity(process_path, identity):
                continue
            if pid not in signaled_pids:
                try:
                    if not signaler(pid, process_path, identity):
                        continue
                except Exception:
                    if post_signal:
                        raise
                    continue
                post_signal = True
                signaled_pids.add(pid)
                terminated.append(holder)

        deadline = TIME.monotonic() + timeout_s
        signaled_identities = {
            int(holder["pid"]): holder["process_identity"]
            for holder in terminated
        }
        while signaled_pids and TIME.monotonic() < deadline:
            if all(
                _proc_exited(
                    process_root / str(pid),
                    signaled_identities[pid],
                )
                for pid in signaled_pids
            ):
                break
            TIME.sleep(0.02)
        remaining_scan = lock_fd_survivors(lock_path, exclude_fd, proc_root)
        if remaining_scan is None:
            if not terminated:
                return None
            return indeterminate_result(
                "final procfs scan unavailable after SIGTERM; survivor state is indeterminate"
            )
        remaining = [
            holder
            for holder in remaining_scan
            if classifier(holder["cmdline"])
            and (only_holders is None or _holder_pin(holder) in only_holders)
        ]
        return SweepResult(terminated, remaining, diagnostic)
    except Exception as exc:
        if not post_signal:
            raise
        return indeterminate_result(
            "post-signal survivor sweep failed after SIGTERM; "
            f"survivor state is indeterminate: {_oneline(exc)}"
        )


def _holder_pin(holder: dict[str, object]) -> tuple[int, str]:
    identity = holder["process_identity"]
    return (int(holder["pid"]), str(identity["start_time"]))


_MUTATION_CMDLINE_MARKERS = frozenset(
    {"just", "git", "cargo", "merge-coordinator", "merge-coordinator.py", "bazel"}
)


def _cmdline_looks_mutation_related(
    cmdline: list[str], lock_path: pathlib.Path | str
) -> bool:
    if not cmdline:
        return True
    workspace = str(pathlib.Path(lock_path).parent)
    for token in cmdline:
        if pathlib.PurePath(token).name in _MUTATION_CMDLINE_MARKERS:
            return True
        if "bazel" in token or workspace in token:
            return True
    return False


def _live_coordinator_pids(
    proc_root: pathlib.Path | str, caller_pid: int
) -> set[int] | None:
    root = pathlib.Path(proc_root)
    try:
        entries = list(os.scandir(root))
    except (FileNotFoundError, ProcessLookupError, PermissionError, OSError):
        return None
    found: set[int] = set()
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == caller_pid:
            continue
        try:
            cmdline = _proc_cmdline(root / entry.name / "cmdline")
        except (FileNotFoundError, ProcessLookupError):
            continue
        except (PermissionError, OSError):
            return None
        for token in cmdline:
            if pathlib.PurePath(token).name in ("merge-coordinator.py", "merge-coordinator"):
                found.add(pid)
                break
    return found


def reap_unowned_bazel_lock_holders(
    lock_path: pathlib.Path | str,
    proc_root: pathlib.Path | str | None = None,
    locks_path: pathlib.Path | str | None = None,
    classifier=is_bazel_server,
    signaler=None,
    caller_pid: int | None = None,
    timeout_s: float = CHILD_REAP_TIMEOUT_S,
) -> tuple[str, int] | None:
    if not _proc_scan_available():
        return None
    caller = caller_pid if caller_pid is not None else os.getpid()
    process_root = pathlib.Path(proc_root) if proc_root is not None else PROC_ROOT
    scanned = _scan_lock_fd_processes(
        lock_path, exclude_fd=None, proc_root=process_root
    )
    if scanned is None:
        return None
    raw_holders, inspected = scanned
    holders = [holder for holder in raw_holders if int(holder["pid"]) != caller]

    complete = True
    for record in inspected:
        if not (record["fd_dir_unreadable"] or record["fd_entry_vanished"]):
            continue
        if record["cmdline_unreadable"]:
            complete = False
            break
        if _cmdline_looks_mutation_related(
            [str(token) for token in record["hidden_cmdline"]], lock_path
        ):
            complete = False
            break
    if not complete:
        return ("incomplete", 0)

    lock_identity = resolve_flock_lock_identity(lock_path)
    if lock_identity is None:
        return ("incomplete", 0)
    locks_file = (
        pathlib.Path(locks_path) if locks_path is not None else process_root / "locks"
    )
    try:
        locks_text = locks_file.read_text(errors="replace")
    except (FileNotFoundError, ProcessLookupError, PermissionError, OSError):
        return ("incomplete", 0)
    for entry in parse_flock_holders(locks_text, lock_identity):
        holder_pid = int(entry["pid"])
        if holder_pid <= 0:
            continue
        holder_path = process_root / str(holder_pid)
        try:
            _proc_identity(holder_path)
            return ("origin_alive", 0)
        except (FileNotFoundError, ProcessLookupError):
            continue
        except OSError:
            return ("origin_alive", 0)

    coordinator_pids = _live_coordinator_pids(process_root, caller)
    if coordinator_pids is None:
        return ("incomplete", 0)

    bazel_holders = [
        holder for holder in holders if classifier(holder["cmdline"])
    ]
    if len(bazel_holders) != len(holders):
        return ("present_but_owned", 0)
    if coordinator_pids:
        return ("coordinator_alive", 0)
    pinned = {_holder_pin(holder) for holder in bazel_holders}
    sweep = reclaim_bazel_lock_survivors(
        lock_path,
        exclude_fd=None,
        proc_root=proc_root,
        classifier=classifier,
        signaler=signaler,
        only_holders=pinned,
        timeout_s=timeout_s,
    )
    if sweep is None:
        return None
    return ("reaped", len(sweep.terminated))




def prepare_attempt_dir(raw: str) -> pathlib.Path:
    path = pathlib.Path(raw)
    try:
        path.mkdir(parents=True, exist_ok=False)
    except FileExistsError as exc:
        raise CoordinatorError(
            "attempt-dir",
            "attempt directory already exists (previous attempt or collision); "
            "a known attempt never replays. Create a new unique attempt "
            "directory and recover explicitly.",
        ) from exc
    except FileNotFoundError as exc:
        raise CoordinatorError(
            "attempt-dir", f"parent of attempt directory missing: {exc}"
        ) from exc
    os.chmod(path, 0o700)
    return path


def _identity_component(raw: str, limit: int = 40) -> str:
    cleaned = "".join(
        ch if ch.isascii() and (ch.isalnum() or ch in "._-") else "_"
        for ch in raw
    )
    cleaned = cleaned.strip("._-")[:limit].strip("._-")
    return cleaned or "unknown"


def write_token(attempt_dir: pathlib.Path, branch: str | None = None) -> str:
    branch_id = _identity_component(branch or "unspecified")
    machine_id = _identity_component(socket.gethostname() or "unknown")
    token = f"{branch_id}@{machine_id}-{secrets.token_hex(8)}"
    token_path = attempt_dir / "token"
    with open(token_path, "x", encoding="ascii") as handle:
        handle.write(token + "\n")
    os.chmod(token_path, 0o600)
    return token


def write_json_atomic(path: pathlib.Path, payload: object) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=1, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def write_state(attempt_dir: pathlib.Path, state: dict) -> None:
    state = dict(state)
    state["updated_utc"] = now_utc()
    write_json_atomic(attempt_dir / "state.json", state)


_CMDLINE_HEAD_TOKEN_CAP = 200


def _cap_cmdline_token(token: str) -> str:
    if len(token) <= _CMDLINE_HEAD_TOKEN_CAP:
        return token
    return token[: _CMDLINE_HEAD_TOKEN_CAP - 3] + "..."


def _durable_holder_projection(holder: dict[str, object]) -> dict[str, object]:
    head = holder.get("cmdline_head")
    if head is None:
        head = list(holder.get("cmdline", []))[:3]
    return {
        "pid": holder["pid"],
        "fd": holder["fd"],
        "cmdline_head": [_cap_cmdline_token(token) for token in head],
        "process_identity": holder.get("process_identity"),
    }


def write_result(attempt_dir: pathlib.Path, result: dict) -> bool:
    result = dict(result)
    result.setdefault("finished_utc", now_utc())
    path = attempt_dir / "result.json"
    if path.exists():
        return False
    write_json_atomic(path, result)
    return True


def read_result(attempt_dir: pathlib.Path) -> dict | None:
    path = attempt_dir / "result.json"
    if not path.exists():
        return None
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)




def runtime_socket_dir() -> pathlib.Path:
    return pathlib.Path(os.environ.get("XDG_RUNTIME_DIR") or "/tmp")


def socket_path_for(attempt_dir: pathlib.Path, token: str) -> pathlib.Path:
    digest = hashlib.sha256(
        f"{attempt_dir.resolve()}|{token}".encode("utf-8")
    ).hexdigest()[:24]
    path = runtime_socket_dir() / f"merge-coordinator-{digest}.sock"
    if len(str(path).encode()) >= 104:
        raise CoordinatorError(
            "socket", f"derived socket path still too long: {path}"
        )
    return path


def write_socket_record(attempt_dir: pathlib.Path, path: pathlib.Path) -> None:
    record = attempt_dir / SOCKET_RECORD_NAME
    tmp = record.with_name(record.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(str(path) + "\n")
    os.replace(tmp, record)


def read_socket_record(attempt_dir: str | pathlib.Path) -> pathlib.Path:
    record = pathlib.Path(attempt_dir) / SOCKET_RECORD_NAME
    if not record.is_file():
        raise CoordinatorError(
            "connect",
            f"no socket record in attempt dir {record.parent}: the holder is "
            "either not started or already finished",
        )
    return pathlib.Path(record.read_text(encoding="utf-8").strip())




MAX_REDIS_LINE_BYTES = 512
MAX_REDIS_BULK_BYTES = 1 << 20
MAX_REDIS_ARRAY_DEPTH = 4
MAX_REDIS_ARRAY_ITEMS = 1024


def redact_redis_url(url: str) -> str:
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return "<invalid-redis-url>"
    if parsed.username or parsed.password:
        host = parsed.hostname or ""
        port = f":{parsed.port}" if parsed.port else ""
        return f"redis://***@{host}{port}{parsed.path}"
    return url


def parse_redis_url(url: str) -> tuple[str, int, int, str | None]:
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError as exc:
        raise CoordinatorError(
            "redis-url", f"invalid Redis URL: {redact_redis_url(url)}"
        ) from exc
    if parsed.scheme != "redis":
        raise CoordinatorError(
            "redis-url",
            f"unsupported Redis URL scheme {parsed.scheme!r} in "
            f"{redact_redis_url(url)}; only redis://host:port[/db] is "
            "supported by the minimal client",
        )
    username = (
        urllib.parse.unquote(parsed.username) if parsed.username else None
    )
    if username not in (None, ""):
        raise CoordinatorError(
            "redis-url",
            "explicit ACL usernames are not supported by the minimal client; "
            "use a default-user credential URL (redis://:password@host:port) "
            f"(received {redact_redis_url(url)})",
        )
    host = parsed.hostname or "127.0.0.1"
    try:
        explicit_port = parsed.port
    except ValueError as exc:
        raise CoordinatorError(
            "redis-url",
            f"invalid port in Redis URL {redact_redis_url(url)}",
        ) from exc
    port = 6379 if explicit_port is None else explicit_port
    if not (1 <= port <= 65535):
        raise CoordinatorError(
            "redis-url",
            f"port out of range in Redis URL {redact_redis_url(url)}",
        )
    password = (
        urllib.parse.unquote(parsed.password) if parsed.password else None
    )
    database = 0
    if parsed.path not in ("", "/"):
        try:
            database = int(parsed.path.lstrip("/"))
        except ValueError as exc:
            raise CoordinatorError(
                "redis-url", f"invalid database in Redis URL {redact_redis_url(url)}"
            ) from exc
        if database < 0:
            raise CoordinatorError(
                "redis-url", f"negative database in Redis URL {redact_redis_url(url)}"
            )
    return host, port, database, password


def _encode_command(parts: list[bytes]) -> bytes:
    chunks = [b"*%d\r\n" % len(parts)]
    for part in parts:
        chunks.append(b"$%d\r\n%s\r\n" % (len(part), part))
    return b"".join(chunks)


class RedisConnection:

    def __init__(self, url: str, timeout_s: float = 5.0) -> None:
        self.host, self.port, self.database, self.password = parse_redis_url(url)
        self.timeout_s = timeout_s

    def command(self, *parts: str) -> object:
        encoded = _encode_command([str(part).encode("utf-8") for part in parts])
        try:
            with socket.create_connection(
                (self.host, self.port), timeout=self.timeout_s
            ) as sock:
                sock.settimeout(self.timeout_s)
                reader = sock.makefile("rb")
                try:
                    if self.password is not None:
                        sock.sendall(
                            _encode_command(
                                [b"AUTH", self.password.encode("utf-8")]
                            )
                        )
                        self._read_reply(reader)
                    if self.database:
                        sock.sendall(
                            _encode_command(
                                [b"SELECT", str(self.database).encode()]
                            )
                        )
                        self._read_reply(reader)
                    sock.sendall(encoded)
                    return self._read_reply(reader)
                finally:
                    try:
                        reader.close()
                    except OSError:
                        pass
        except RedisError:
            raise
        except CoordinatorError:
            raise
        except OSError as exc:
            raise RedisError(f"redis transport error: {exc}") from exc

    @staticmethod
    def _read_reply(
        reader, depth: int = 0, budget: "list[int] | None" = None
    ) -> object:
        if budget is None:
            budget = [MAX_REDIS_BULK_BYTES]
        line = reader.readline(MAX_REDIS_LINE_BYTES + 2)
        if not line or len(line) < 2 or line[-2:] != b"\r\n":
            raise RedisError("malformed reply line (missing CRLF or overlong)")
        kind, body = line[:1], line[1:-2]
        if kind == b"+":
            return body.decode("utf-8", errors="replace")
        if kind == b"-":
            raise RedisError(body.decode("utf-8", errors="replace"))
        if kind == b":":
            try:
                return int(body)
            except ValueError as exc:
                raise RedisError(f"malformed integer reply {body!r}") from exc
        if kind == b"$":
            try:
                length = int(body)
            except ValueError as exc:
                raise RedisError(f"malformed bulk length {body!r}") from exc
            if length == -1:
                return None
            if length < 0 or length > MAX_REDIS_BULK_BYTES:
                raise RedisError(f"bulk reply length out of bounds: {length}")
            budget[0] -= length
            if budget[0] < 0:
                raise RedisError("aggregate reply byte budget exceeded")
            data = reader.read(length + 2)
            if data is None or len(data) != length + 2 or data[-2:] != b"\r\n":
                raise RedisError("truncated bulk reply")
            return data[:-2].decode("utf-8", errors="replace")
        if kind == b"*":
            if depth >= MAX_REDIS_ARRAY_DEPTH:
                raise RedisError(
                    f"array reply nested beyond depth {MAX_REDIS_ARRAY_DEPTH}"
                )
            try:
                count = int(body)
            except ValueError as exc:
                raise RedisError(f"malformed array length {body!r}") from exc
            if count == -1:
                return None
            if count < 0 or count > MAX_REDIS_ARRAY_ITEMS:
                raise RedisError(f"array reply length out of bounds: {count}")
            return [
                RedisConnection._read_reply(reader, depth + 1, budget)
                for _ in range(count)
            ]
        raise RedisError(f"unsupported reply type {kind!r}")


class RedisLease:

    def __init__(self, url: str, key: str, token: str, ttl_ms: int) -> None:
        self.url = url
        self.key = key
        self.token = token
        self.ttl_ms = ttl_ms
        self.conn = RedisConnection(url)

    def acquire(self) -> bool:
        reply = self.conn.command(
            "SET", self.key, self.token, "NX", "PX", str(self.ttl_ms)
        )
        return reply == "OK"

    def renew(self) -> int:
        reply = self.conn.command(
            "EVAL", RENEW_LUA, "1", self.key, self.token, str(self.ttl_ms)
        )
        if not isinstance(reply, int):
            raise RedisError(f"unexpected renew reply {reply!r}")
        return reply

    def release(self) -> int:
        reply = self.conn.command("EVAL", RELEASE_LUA, "1", self.key, self.token)
        if not isinstance(reply, int):
            raise RedisError(f"unexpected release reply {reply!r}")
        return reply




_Q_ENQUEUE_LUA = """local function list_pos(list, token, cap)
  local members = redis.call('lrange', list, 0, cap - 1)
  for i, member in ipairs(members) do
    if member == token then return i end
  end
  return nil
end
if redis.call('exists', KEYS[4]) == 1 then
  return {2, 0}
end
local list = KEYS[1]
if ARGV[3] == 'priority' then list = KEYS[2] end
if redis.call('exists', KEYS[3]) == 1 then
  local pos = list_pos(list, ARGV[1], tonumber(ARGV[5]))
  if pos then return {1, pos} end
  local other = KEYS[2]
  if ARGV[3] == 'priority' then other = KEYS[1] end
  local other_pos = list_pos(other, ARGV[1], tonumber(ARGV[5]))
  if other_pos then return {1, other_pos} end
  local len = redis.call('llen', list)
  if len >= tonumber(ARGV[5]) then
    return {3, 0}
  end
  redis.call('lrem', KEYS[1], 1, ARGV[1])
  redis.call('lrem', KEYS[2], 1, ARGV[1])
  redis.call('rpush', list, ARGV[1])
  return {1, redis.call('llen', list)}
end
redis.call('set', KEYS[3], ARGV[2], 'PX', ARGV[4])
redis.call('lrem', KEYS[1], 1, ARGV[1])
redis.call('lrem', KEYS[2], 1, ARGV[1])
redis.call('rpush', list, ARGV[1])
return {0, redis.call('llen', list)}
"""


_Q_PEEK_LUA = """local function prune(list)
  for _ = 1, 3 do
    local head = redis.call('lindex', list, 0)
    if not head then return end
    if redis.call('exists', KEYS[3] .. head) == 1 then return end
    redis.call('lpop', list)
    redis.call('lpush', KEYS[4],
      cjson.encode({event='stale-head-pruned', token=head}))
    redis.call('ltrim', KEYS[4], 0, tonumber(ARGV[1]) - 1)
  end
end
prune(KEYS[2])
local head = redis.call('lindex', KEYS[2], 0)
if head then return {'head', 'priority', head} end
prune(KEYS[1])
head = redis.call('lindex', KEYS[1], 0)
if head then return {'head', 'regular', head} end
return {'empty', 'none', ''}
"""


_Q_ADMIT_LUA = """local function prune(list)
  for _ = 1, 3 do
    local head = redis.call('lindex', list, 0)
    if not head then return end
    if redis.call('exists', ARGV[6] .. head) == 1 then return end
    redis.call('lpop', list)
    redis.call('lpush', KEYS[6],
      cjson.encode({event='stale-head-pruned', token=head}))
    redis.call('ltrim', KEYS[6], 0, tonumber(ARGV[5]) - 1)
  end
end
prune(KEYS[2])
local head = redis.call('lindex', KEYS[2], 0)
local head_class = 'priority'
if not head then
  prune(KEYS[1])
  head = redis.call('lindex', KEYS[1], 0)
  head_class = 'regular'
end
if not head or head ~= ARGV[1] then
  return {-1, head or '', head_class}
end
if redis.call('exists', KEYS[3]) ~= 1 then
  return {-2, '', head_class}
end
if redis.call('set', KEYS[5], ARGV[2], 'NX', 'PX', ARGV[3]) == false then
  return {-3, '', head_class}
end
redis.call('lrem', KEYS[2], 1, ARGV[1])
redis.call('lrem', KEYS[1], 1, ARGV[1])
redis.call('rename', KEYS[3], KEYS[4])
redis.call('pexpire', KEYS[4], ARGV[4])
redis.call('lpush', KEYS[6],
  cjson.encode({event='admitted', token=ARGV[1], class=head_class}))
redis.call('ltrim', KEYS[6], 0, tonumber(ARGV[5]) - 1)
return {1, '', head_class}
"""


_Q_RENEW_LUA = """if redis.call('exists', KEYS[2]) == 1 then
  redis.call('pexpire', KEYS[2], ARGV[1])
  return {1, 2}
end
if redis.call('exists', KEYS[1]) == 1 then
  redis.call('pexpire', KEYS[1], ARGV[1])
  return {1, 1}
end
return {0, 0}
"""


_Q_PROMOTE_LUA = """local function list_pos(list, token, cap)
  local members = redis.call('lrange', list, 0, cap - 1)
  for i, member in ipairs(members) do
    if member == token then return i end
  end
  return nil
end
if redis.call('exists', KEYS[3]) ~= 1 then
  return {-1, 0}
end
local pos = list_pos(KEYS[2], ARGV[1], tonumber(ARGV[4]))
if pos then
  return {1, pos}
end
redis.call('lrem', KEYS[1], 1, ARGV[1])
redis.call('rpush', KEYS[2], ARGV[1])
local ttl = redis.call('pttl', KEYS[3])
if ttl < 0 then ttl = tonumber(ARGV[2]) end
local meta = cjson.decode(redis.call('get', KEYS[3]))
meta['queue_class'] = 'priority'
redis.call('set', KEYS[3], cjson.encode(meta), 'PX', ttl)
redis.call('lpush', KEYS[4], cjson.encode({event='promoted', token=ARGV[1]}))
redis.call('ltrim', KEYS[4], 0, tonumber(ARGV[3]) - 1)
return {0, redis.call('llen', KEYS[2])}
"""


_Q_CANCEL_LUA = """local removed = redis.call('lrem', KEYS[2], 1, ARGV[1])
  + redis.call('lrem', KEYS[1], 1, ARGV[1])
local presence = 0
if redis.call('del', KEYS[3]) == 1 then presence = presence + 1 end
if redis.call('del', KEYS[4]) == 1 then presence = presence + 1 end
redis.call('del', KEYS[5])
if removed > 0 or presence > 0 then
  redis.call('lpush', KEYS[6], cjson.encode({event='canceled', token=ARGV[1]}))
  redis.call('ltrim', KEYS[6], 0, tonumber(ARGV[2]) - 1)
end
return {removed, presence}
"""


_Q_REQUEST_YIELD_LUA = """local function list_pos(list, token, cap)
  local members = redis.call('lrange', list, 0, cap - 1)
  for i, member in ipairs(members) do
    if member == token then return i end
  end
  return nil
end
if redis.call('get', KEYS[1]) ~= ARGV[1] then
  return 'target-changed'
end
if redis.call('exists', KEYS[2]) ~= 1 then
  return 'refused-unknown-holder'
end
local active_meta = cjson.decode(redis.call('get', KEYS[2]))
local holder_class = active_meta['holder_class'] or 'merge'
if holder_class ~= 'merge' then
  return 'refused-nonpreemptible'
end
if redis.call('exists', KEYS[4]) ~= 1
   or not list_pos(KEYS[5], ARGV[2], tonumber(ARGV[7])) then
  return 'no-priority-presence'
end
if redis.call('exists', KEYS[3]) == 1 then
  return 'coalesced'
end
redis.call('set', KEYS[3], cjson.encode({
  request_id=ARGV[3], holder=ARGV[1], preemptor=ARGV[2],
  reason=ARGV[4], issued_at=ARGV[5], status='requested'}))
redis.call('lpush', KEYS[6], cjson.encode(
  {event='yield-requested', holder=ARGV[1], preemptor=ARGV[2]}))
redis.call('ltrim', KEYS[6], 0, tonumber(ARGV[6]) - 1)
return 'requested'
"""


_Q_CHECK_YIELD_LUA = """if redis.call('get', KEYS[1]) ~= ARGV[1] then
  return {'lease-lost', ''}
end
local request_json = redis.call('get', KEYS[2])
if not request_json then
  return {'absent', ''}
end
local request = cjson.decode(request_json)
local alive = false
if redis.call('exists', ARGV[4] .. request['preemptor']) == 1 then
  local members = redis.call('lrange', KEYS[3], 0, tonumber(ARGV[3]) - 1)
  for _, member in ipairs(members) do
    if member == request['preemptor'] then
      alive = true
      break
    end
  end
end
if not alive then
  redis.call('del', KEYS[2])
  redis.call('lpush', KEYS[4], cjson.encode(
    {event='yield-dropped', holder=ARGV[1], reason='preemptor-gone'}))
  redis.call('ltrim', KEYS[4], 0, tonumber(ARGV[2]) - 1)
  return {'preemptor-gone', ''}
end
return {'valid', request_json}
"""


_Q_RESOLVE_REQUEST_LUA = """local request_json = redis.call('get', KEYS[1])
if not request_json then
  return 0
end
local request = cjson.decode(request_json)
request['status'] = ARGV[2]
if ARGV[4] == '1' then
  redis.call('del', KEYS[1])
else
  redis.call('set', KEYS[1], cjson.encode(request))
end
redis.call('lpush', KEYS[2], cjson.encode(
  {event='yield-disposition', holder=ARGV[1], status=ARGV[2]}))
redis.call('ltrim', KEYS[2], 0, tonumber(ARGV[3]) - 1)
return 1
"""


_Q_MINT_REDEEM_LUA = """if redis.call('set', KEYS[1], ARGV[1], 'PX', ARGV[2], 'NX') then
  return 1
end
return 0
"""


_Q_REDEEM_LUA = """local function list_pos(list, token, cap)
  local members = redis.call('lrange', list, 0, cap - 1)
  for i, member in ipairs(members) do
    if member == token then return i end
  end
  return nil
end
if redis.call('exists', KEYS[5]) == 1 then
  return {'active', 0, 0}
end
if redis.call('exists', KEYS[4]) == 1 then
  local pos = list_pos(KEYS[3], ARGV[1], tonumber(ARGV[9]))
  if not pos then pos = list_pos(KEYS[2], ARGV[1], tonumber(ARGV[9])) end
  if pos then return {'already', pos, 1} end
  return {'already', 0, 1}
end
local restored = 0
local payload = redis.call('get', KEYS[1])
if payload then
  local entitlement = cjson.decode(payload)
  if entitlement['token'] ~= ARGV[4]
     or entitlement['branch'] ~= ARGV[5]
     or entitlement['scope'] ~= ARGV[6] then
    return {'lineage', 0, 0}
  end
  redis.call('del', KEYS[1])
  restored = 1
end
local meta = cjson.decode(ARGV[2])
if restored == 1 then
  meta['redeemed_from'] = ARGV[4]
end
redis.call('set', KEYS[4], cjson.encode(meta), 'PX', ARGV[3])
redis.call('lrem', KEYS[2], 1, ARGV[1])
redis.call('lrem', KEYS[3], 1, ARGV[1])
local at_head = 0
local head = redis.call('lindex', KEYS[2], 0)
local head_restored = false
if head then
  local head_json = redis.call('get', ARGV[8] .. head)
  if head_json then
    local head_meta = cjson.decode(head_json)
    head_restored = head_meta['redeemed_from'] ~= nil
  end
end
if restored == 1 and not head_restored then
  redis.call('lpush', KEYS[2], ARGV[1])
  at_head = 1
else
  redis.call('rpush', KEYS[2], ARGV[1])
end
redis.call('lpush', KEYS[6], cjson.encode(
  {event='redeemed', token=ARGV[1], restored=restored, at_head=at_head}))
redis.call('ltrim', KEYS[6], 0, tonumber(ARGV[7]) - 1)
local pos = list_pos(KEYS[2], ARGV[1], tonumber(ARGV[9]))
return {'queued', pos or 0, restored}
"""


class QueueClient:

    def __init__(self, url: str, timeout_s: float = 5.0,
                 prefix: str = QUEUE_PREFIX,
                 lease_key: str = LEASE_KEY) -> None:
        self.url = url
        self.lease_key = lease_key
        self.regular_key = prefix + "regular"
        self.priority_key = prefix + "priority"
        self.entry_prefix = prefix + "entry:"
        self.active_prefix = prefix + "active:"
        self.request_prefix = prefix + "request:"
        self.redemption_prefix = prefix + "redemption:"
        self.events_key = prefix + "events"
        self.conn = RedisConnection(url, timeout_s)

    def _eval_array(self, script: str, keys: list[str], args: list[str],
                    what: str) -> list:
        reply = self.conn.command("EVAL", script, str(len(keys)), *keys, *args)
        if not isinstance(reply, list):
            raise RedisError(f"unexpected {what} reply {reply!r}")
        return reply

    def enqueue(self, token: str, meta_json: str, queue_class: str,
                ttl_ms: int = QUEUE_PRESENCE_TTL_MS) -> dict:
        reply = self._eval_array(
            _Q_ENQUEUE_LUA,
            [self.regular_key, self.priority_key,
             self.entry_prefix + token, self.active_prefix + token],
            [token, meta_json, queue_class, str(ttl_ms), str(QUEUE_SCAN_CAP)],
            "enqueue",
        )
        if len(reply) != 2 or not all(isinstance(item, int) for item in reply):
            raise RedisError(f"malformed enqueue reply {reply!r}")
        return {"status": reply[0], "position": reply[1]}

    def redeem(self, nonce: str, token: str, meta_json: str,
               lineage: dict, ttl_ms: int = QUEUE_PRESENCE_TTL_MS) -> dict:
        reply = self._eval_array(
            _Q_REDEEM_LUA,
            [self.redemption_prefix + nonce, self.regular_key,
             self.priority_key, self.entry_prefix + token,
             self.active_prefix + token, self.events_key],
            [token, meta_json, str(ttl_ms),
             lineage["token"], lineage["branch"], lineage["scope"],
             str(QUEUE_EVENT_CAP), self.entry_prefix, str(QUEUE_SCAN_CAP)],
            "redeem",
        )
        if (len(reply) != 3 or not isinstance(reply[1], int)
                or not isinstance(reply[2], int)
                or not isinstance(reply[0], str)):
            raise RedisError(f"malformed redeem reply {reply!r}")
        return {"status": reply[0], "position": reply[1], "restored": reply[2]}

    def peek(self) -> dict:
        reply = self._eval_array(
            _Q_PEEK_LUA,
            [self.regular_key, self.priority_key, self.entry_prefix,
             self.events_key],
            [str(QUEUE_EVENT_CAP)],
            "peek",
        )
        if (len(reply) != 3 or not all(isinstance(item, str) for item in reply)):
            raise RedisError(f"malformed peek reply {reply!r}")
        return {"status": reply[0], "queue_class": reply[1], "token": reply[2]}

    def admit(self, token: str, lease_ttl_ms: int,
              presence_ttl_ms: int = QUEUE_PRESENCE_TTL_MS) -> dict:
        reply = self._eval_array(
            _Q_ADMIT_LUA,
            [self.regular_key, self.priority_key, self.entry_prefix + token,
             self.active_prefix + token, self.lease_key, self.events_key],
            [token, token, str(lease_ttl_ms), str(presence_ttl_ms),
             str(QUEUE_EVENT_CAP), self.entry_prefix],
            "admit",
        )
        if (len(reply) != 3 or not isinstance(reply[0], int)
                or not isinstance(reply[1], str)
                or not isinstance(reply[2], str)):
            raise RedisError(f"malformed admit reply {reply!r}")
        return {"status": reply[0], "head": reply[1], "queue_class": reply[2]}

    def renew(self, token: str,
              ttl_ms: int = QUEUE_PRESENCE_TTL_MS) -> tuple[int, int]:
        reply = self._eval_array(
            _Q_RENEW_LUA,
            [self.entry_prefix + token, self.active_prefix + token],
            [str(ttl_ms)],
            "renew",
        )
        if len(reply) != 2 or not all(isinstance(item, int) for item in reply):
            raise RedisError(f"malformed renew reply {reply!r}")
        return reply[0], reply[1]

    def promote(self, token: str,
                ttl_ms: int = QUEUE_PRESENCE_TTL_MS) -> dict:
        reply = self._eval_array(
            _Q_PROMOTE_LUA,
            [self.regular_key, self.priority_key, self.entry_prefix + token,
             self.events_key],
            [token, str(ttl_ms), str(QUEUE_EVENT_CAP), str(QUEUE_SCAN_CAP)],
            "promote",
        )
        if len(reply) != 2 or not all(isinstance(item, int) for item in reply):
            raise RedisError(f"malformed promote reply {reply!r}")
        return {"status": reply[0], "position": reply[1]}

    def cancel(self, token: str) -> dict:
        reply = self._eval_array(
            _Q_CANCEL_LUA,
            [self.regular_key, self.priority_key, self.entry_prefix + token,
             self.active_prefix + token, self.request_prefix + token,
             self.events_key],
            [token, str(QUEUE_EVENT_CAP)],
            "cancel",
        )
        if len(reply) != 2 or not all(isinstance(item, int) for item in reply):
            raise RedisError(f"malformed cancel reply {reply!r}")
        return {"removed": reply[0], "presence": reply[1]}

    def request_yield(self, holder_token: str, preemptor_token: str,
                      request_id: str, reason: str, issued_at: str) -> str:
        reply = self.conn.command(
            "EVAL", _Q_REQUEST_YIELD_LUA, "6",
            self.lease_key, self.active_prefix + holder_token,
            self.request_prefix + holder_token,
            self.entry_prefix + preemptor_token, self.priority_key,
            self.events_key,
            holder_token, preemptor_token, request_id, reason, issued_at,
            str(QUEUE_EVENT_CAP), str(QUEUE_SCAN_CAP),
        )
        if not isinstance(reply, str):
            raise RedisError(f"unexpected request-yield reply {reply!r}")
        return reply

    def check_yield(self, holder_token: str) -> tuple[str, dict | None]:
        reply = self._eval_array(
            _Q_CHECK_YIELD_LUA,
            [self.lease_key, self.request_prefix + holder_token,
             self.priority_key, self.events_key],
            [holder_token, str(QUEUE_EVENT_CAP), str(QUEUE_SCAN_CAP),
             self.entry_prefix],
            "check-yield",
        )
        if (len(reply) != 2 or not isinstance(reply[0], str)
                or not isinstance(reply[1], str)):
            raise RedisError(f"malformed check-yield reply {reply!r}")
        return reply[0], (json.loads(reply[1]) if reply[1] else None)

    def resolve_request(self, holder_token: str, status: str,
                        terminal: bool) -> int:
        reply = self.conn.command(
            "EVAL", _Q_RESOLVE_REQUEST_LUA, "2",
            self.request_prefix + holder_token, self.events_key,
            holder_token, status, str(QUEUE_EVENT_CAP),
            "1" if terminal else "0",
        )
        if not isinstance(reply, int):
            raise RedisError(f"unexpected resolve-request reply {reply!r}")
        return reply

    def mint_redemption(self, nonce: str, payload_json: str,
                        ttl_ms: int = REDEMPTION_TTL_MS) -> bool:
        reply = self.conn.command(
            "EVAL", _Q_MINT_REDEEM_LUA, "1",
            self.redemption_prefix + nonce, payload_json, str(ttl_ms),
        )
        if not isinstance(reply, int):
            raise RedisError(f"unexpected mint-redeem reply {reply!r}")
        return reply == 1

    def lease_value(self) -> str | None:
        reply = self.conn.command("GET", self.lease_key)
        if reply is not None and not isinstance(reply, str):
            raise RedisError(f"unexpected lease value {reply!r}")
        return reply

    def membership(self, token: str) -> str:
        if self.conn.command("EXISTS", self.active_prefix + token):
            return "active"
        if self.conn.command("EXISTS", self.entry_prefix + token):
            return "queued"
        return "none"

    def admission_state(self, token: str) -> str:
        value = self.lease_value()
        if value == token:
            return "lease"
        return self.membership(token)

    def entry_meta(self, token: str) -> dict | None:
        for key in (self.entry_prefix + token, self.active_prefix + token):
            reply = self.conn.command("GET", key)
            if isinstance(reply, str):
                return json.loads(reply)
        return None

    def pending_request(self, holder_token: str) -> dict | None:
        reply = self.conn.command("GET", self.request_prefix + holder_token)
        if not isinstance(reply, str):
            return None
        return json.loads(reply)

    def events(self, count: int = 50) -> list:
        reply = self.conn.command(
            "LRANGE", self.events_key, "0", str(count - 1))
        if not isinstance(reply, list):
            raise RedisError(f"unexpected events reply {reply!r}")
        return [json.loads(item) if isinstance(item, str) else item
                for item in reply]

    def list_class(self, queue_class: str) -> list[str]:
        key = self.priority_key if queue_class == "priority" \
            else self.regular_key
        reply = self.conn.command(
            "LRANGE", key, "0", str(MAX_REDIS_ARRAY_ITEMS - 2))
        if not isinstance(reply, list):
            raise RedisError(f"unexpected list reply {reply!r}")
        return [item for item in reply if isinstance(item, str)]

    def record_event(self, event: str, **fields: object) -> None:
        payload = {"event": event, **fields}
        self.conn.command(
            "LPUSH", self.events_key, json.dumps(payload, sort_keys=True)
        )
        self.conn.command(
            "LTRIM", self.events_key, "0", str(QUEUE_EVENT_CAP - 1)
        )

    def pending_requests(self) -> list[dict]:
        reply = self.conn.command("KEYS", self.request_prefix + "*")
        if not isinstance(reply, list):
            raise RedisError(f"unexpected keys reply {reply!r}")
        requests = []
        for key in reply:
            if not isinstance(key, str) \
                    or not key.startswith(self.request_prefix):
                continue
            value = self.conn.command("GET", key)
            if isinstance(value, str):
                requests.append(json.loads(value))
        return requests


class LeaseDeadline:

    def __init__(self, ttl_s: float) -> None:
        self.ttl_s = ttl_s
        self.margin_s = min(15.0, ttl_s / 3.0)
        self.expires_at: float | None = None

    def acquired(self, sent_at: float) -> None:
        self.renewed(sent_at)

    def renewed(self, sent_at: float) -> None:
        self.expires_at = sent_at + self.ttl_s - self.margin_s

    def expired(self, now: float) -> bool:
        if self.expires_at is None:
            return True
        return now >= self.expires_at


def sleep_stoppable(seconds: float, stopper: "Stopper | None") -> bool:
    end = TIME.monotonic() + seconds
    while True:
        if stopper is not None and stopper.triggered:
            return True
        remaining = end - TIME.monotonic()
        if remaining <= 0:
            return False
        TIME.sleep(min(0.2, remaining))


def acquire_with_backoff(
    attempt,
    timeout_s: float,
    stopper: "Stopper | None",
    sent_at: list[float],
) -> tuple[str, Exception | None]:
    start = TIME.monotonic()
    delay = 0.05
    last_error: Exception | None = None
    while True:
        sent_at[0] = TIME.monotonic()
        try:
            if attempt():
                return "acquired", None
        except RedisError as exc:
            last_error = exc
        if stopper is not None and stopper.triggered:
            return "canceled", last_error
        if timeout_s <= 0 or TIME.monotonic() - start >= timeout_s:
            return "timeout", last_error
        if sleep_stoppable(delay * random.uniform(0.5, 1.5), stopper):
            return "canceled", last_error
        delay = min(delay * 2, 1.0)



_BUILD_LOCK_MODULE = None


def build_lock_module():
    global _BUILD_LOCK_MODULE
    if _BUILD_LOCK_MODULE is None:
        spec = importlib.util.spec_from_file_location(
            "polytoken_merge_coordinator_build_lock", HOST_BUILD_LOCK
        )
        module = importlib.util.module_from_spec(spec)
        previous = sys.dont_write_bytecode
        sys.dont_write_bytecode = True
        try:
            spec.loader.exec_module(module)
        finally:
            sys.dont_write_bytecode = previous
        _BUILD_LOCK_MODULE = module
    return _BUILD_LOCK_MODULE


def host_build_lock_path(target: pathlib.Path) -> pathlib.Path:
    try:
        result = subprocess.run(
            [sys.executable, str(HOST_BUILD_LOCK), "lock-path"],
            cwd=str(target),
            env=_git_env(read_only=True),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30.0,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CoordinatorError(
            "acquire-local-lock", f"cannot resolve the host build lock path: {exc}"
        ) from exc
    if result.returncode != 0 or not result.stdout.strip():
        detail = result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}"
        raise CoordinatorError(
            "acquire-local-lock", f"cannot resolve the host build lock path: {detail}"
        )
    return pathlib.Path(result.stdout.strip())


def proc_stat_readable() -> bool:
    try:
        with open(PROC_STAT, "rb"):
            pass
    except OSError:
        return False
    return True


def close_descriptor(fd: int | None) -> None:
    if fd is None:
        return
    try:
        os.close(fd)
    except OSError:
        pass


_HOLD_CONTEXT: dict[str, str] = {}


def _publish_hold_context(hold: "LocalHold | None") -> None:
    global _HOLD_CONTEXT
    if hold is not None and hold.fd is not None:
        _HOLD_CONTEXT = {
            HOLD_LOCK_ENV: str(hold.path),
            HOLD_LOCK_CTX_ENV: str(hold.path),
            HOLD_OWNER_CTX_ENV: str(hold.owner),
            HOLD_SERVER_CTX_ENV: str(hold.server),
        }
    else:
        _HOLD_CONTEXT = {}


class _HelperGone(Exception):
    pass


class LocalHold:

    def __init__(self, path: pathlib.Path, label: str = "merge-coordinator") -> None:
        self.path = pathlib.Path(path)
        self.label = label
        self.fd: int | None = None
        self.owner: str | None = None
        self.server: str | None = None
        self.state = "idle"
        self._helper: subprocess.Popen | None = None
        self._channel: socket.socket | None = None
        self._stop_write: int | None = None
        self._marker: tuple[int, int] | None = None
        self._buffered = b""
        self._buffered_fds: list[int] = []
        self._buffered_truncated = False


    def acquire(self, timeout_s: float, stopper: "Stopper | None" = None) -> str:
        if self.fd is not None:
            return "acquired"
        if self.state == "idle":
            if not proc_stat_readable():
                status = self._acquire_plain(timeout_s, stopper)
                if status == "acquired":
                    self.state = "plain"
                return status
            self._start_helper()
        return self._await_handoff(timeout_s, stopper)

    def _acquire_plain(self, timeout_s: float, stopper: "Stopper | None") -> str:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        start = TIME.monotonic()
        delay = 0.05
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.fd = fd
                return "acquired"
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    close_descriptor(fd)
                    raise
            if stopper is not None and stopper.triggered:
                close_descriptor(fd)
                return "canceled"
            if timeout_s <= 0 or TIME.monotonic() - start >= timeout_s:
                close_descriptor(fd)
                return "timeout"
            if sleep_stoppable(delay, stopper):
                close_descriptor(fd)
                return "canceled"
            delay = min(delay * 2, 1.0)

    def _start_helper(self) -> None:
        module = build_lock_module()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        pid = os.getpid()
        start = module.proc_starttime(pid)
        module.write_merge_marker(self.path, pid, start)
        self._marker = (pid, start)
        channel, child_end = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        stop_read, stop_write = os.pipe()
        argv = [
            sys.executable, str(HOST_BUILD_LOCK), "hold",
            "--lock", str(self.path),
            "--owner-pid", str(pid),
            "--owner-start", str(start),
            "--ready", str(child_end.fileno()),
            "--stop", str(stop_read),
            "--label", self.label,
        ]
        try:
            helper = self._spawn(argv, (child_end.fileno(), stop_read))
        except OSError as exc:
            child_end.close()
            close_descriptor(stop_read)
            channel.close()
            close_descriptor(stop_write)
            self._remove_marker()
            raise CoordinatorError(
                "acquire-local-lock",
                f"cannot start the hold helper for {self.path}: {exc}",
            ) from exc
        child_end.close()
        close_descriptor(stop_read)
        channel.setblocking(False)
        self._helper = helper
        self._channel = channel
        self._stop_write = stop_write
        self.state = "waiting"

    def _spawn(self, argv: list[str], pass_fds: tuple[int, ...]) -> subprocess.Popen:
        return subprocess.Popen(
            argv,
            pass_fds=pass_fds,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )

    def _await_handoff(self, timeout_s: float, stopper: "Stopper | None") -> str:
        deadline = TIME.monotonic() + (HOLD_STARTUP_S if timeout_s <= 0 else timeout_s)
        while True:
            if stopper is not None and stopper.triggered:
                self.release()
                return "canceled"
            remaining = deadline - TIME.monotonic()
            if remaining <= 0:
                return "timeout"
            try:
                frame = self._read_frame(min(remaining, HOLD_POLL_S))
            except _HelperGone:
                return self._helper_exited(timeout_s, stopper)
            if frame is None:
                continue
            if self._accept(*frame) == "acquired":
                return "acquired"
            if timeout_s <= 0:
                return "timeout"

    def _read_frame(self, budget: float):
        poller = select.poll()
        poller.register(self._channel.fileno(), select.POLLIN)
        control = socket.CMSG_SPACE(array.array("i").itemsize * HOLD_CHANNEL_FDS)
        while True:
            if b"\n" in self._buffered:
                line, _, self._buffered = self._buffered.partition(b"\n")
                fds, self._buffered_fds = self._buffered_fds, []
                truncated, self._buffered_truncated = self._buffered_truncated, False
                return line, fds, truncated
            if budget <= 0:
                return None
            slice_s = min(budget, 0.1)
            if not poller.poll(max(1, int(slice_s * 1000))):
                budget -= slice_s
                continue
            try:
                data, ancillary, flags, _addr = self._channel.recvmsg(HOLD_FRAME_BYTES, control)
            except BlockingIOError:
                continue
            if not data and not ancillary:
                raise _HelperGone
            self._buffered += data
            for level, kind, payload in ancillary:
                if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                    self._buffered_fds.extend(array.array("i", payload))
            if flags & socket.MSG_CTRUNC:
                self._buffered_truncated = True

    def _accept(self, line: bytes, fds: list[int], truncated: bool) -> str:
        try:
            frame = json.loads(line.decode("utf-8"))
        except ValueError:
            frame = None
        state = frame.get("state") if isinstance(frame, dict) else None
        if state == "waiting" and not fds and not truncated:
            return "waiting"
        if (
            state == "held"
            and not truncated
            and len(fds) == 1
            and isinstance(frame.get("owner"), str)
            and isinstance(frame.get("server"), str)
            and build_lock_module().validate_descriptor(fds[0], self.path)
        ):
            self.fd = fds[0]
            self.owner = frame["owner"]
            self.server = frame["server"]
            self._remove_marker()
            _publish_hold_context(self)
            self.state = "held"
            return "acquired"
        for fd in fds:
            close_descriptor(fd)
        self.release()
        raise CoordinatorError(
            "acquire-local-lock",
            "the hold helper for "
            f"{self.path} announced the lock in a shape this coordinator cannot accept",
        )

    def _helper_exited(self, timeout_s: float, stopper: "Stopper | None") -> str:
        status = self._reap_helper()
        self.release()
        if status == 3:
            status = self._acquire_plain(timeout_s, stopper)
            if status == "acquired":
                self.state = "plain"
            return status
        raise CoordinatorError(
            "acquire-local-lock",
            f"the hold helper for {self.path} exited {status} before handing over the lock",
        )


    def stop_server(self) -> None:
        self._stop_helper()

    def server_lost(self) -> bool:
        return (
            self.state == "held"
            and self._helper is not None
            and self._helper.poll() is not None
        )

    def release(self) -> None:
        self._stop_helper()
        self._drop_record()
        for fd in self._buffered_fds:
            close_descriptor(fd)
        self._buffered_fds = []
        self._buffered = b""
        self._buffered_truncated = False
        close_descriptor(self.fd)
        self.fd = None
        self._remove_marker()
        _publish_hold_context(None)
        self.owner = None
        self.server = None
        self.state = "idle"
        self._helper = None

    def _stop_helper(self) -> None:
        if self._stop_write is not None:
            try:
                os.write(self._stop_write, b"s")
            except OSError:
                pass
            close_descriptor(self._stop_write)
            self._stop_write = None
        self._reap_helper()
        if self._channel is not None:
            try:
                self._channel.close()
            except OSError:
                pass
            self._channel = None

    def _reap_helper(self) -> int | None:
        helper = self._helper
        if helper is None:
            return None
        try:
            return helper.wait(timeout=HOLD_REAP_S)
        except subprocess.TimeoutExpired:
            helper.kill()
            try:
                return helper.wait(timeout=HOLD_REAP_S)
            except subprocess.TimeoutExpired:
                return None

    def _drop_record(self) -> None:
        if self.server is None:
            return
        module = build_lock_module()
        record = module.read_record(self.path)
        if record and record.get("server") == self.server:
            module.remove_record(self.path)

    def _remove_marker(self) -> None:
        if self._marker is not None:
            build_lock_module().remove_merge_marker(self.path, *self._marker)
            self._marker = None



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


def scrub_git_env(env: dict) -> dict:
    for var in GIT_ENV_SCRUB:
        env.pop(var, None)
    return env


def prepare_child_env(env: dict) -> dict:
    env = scrub_git_env(env)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["SSH_ASKPASS_REQUIRE"] = "never"
    env["GIT_ASKPASS"] = "/bin/false"
    for name in (HOLD_LOCK_CTX_ENV, HOLD_OWNER_CTX_ENV, HOLD_SERVER_CTX_ENV):
        env.pop(name, None)
    env.update(_HOLD_CONTEXT)
    return env


def _git_env(read_only: bool) -> dict:
    env = prepare_child_env(os.environ.copy())
    if read_only:
        env["GIT_OPTIONAL_LOCKS"] = "0"
    return env


class ProcResult:
    def __init__(
        self,
        argv: list[str],
        label: str,
        returncode: int,
        stdout_tail: bytes,
        stderr_tail: bytes,
        timed_out: bool,
        log_path: pathlib.Path | None,
    ) -> None:
        self.argv = argv
        self.label = label
        self.returncode = returncode
        self.stdout_tail = stdout_tail
        self.stderr_tail = stderr_tail
        self.timed_out = timed_out
        self.log_path = log_path

    def describe(self) -> str:
        detail = f"command {self.label} exited {self.returncode}"
        if self.timed_out:
            detail = f"command {self.label} timed out"
        if self.log_path is not None:
            detail += f"; full log: {self.log_path}"
        if self.stdout_tail.strip() or self.stderr_tail.strip():
            detail += (
                f"; stdout: {_tail(self.stdout_tail, OUTPUT_TAIL_BYTES)}"
                f"; stderr: {_tail(self.stderr_tail, OUTPUT_TAIL_BYTES)}"
            )
        return detail


class _ChildRun:
    def __init__(self, proc: subprocess.Popen, label: str,
                 log_path: pathlib.Path | None) -> None:
        self.proc = proc
        self.label = label
        self.log_path = log_path
        self.threads: list[threading.Thread] = []
        self.timed_out = False


class SubprocessSupervisor:

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._children: dict[subprocess.Popen, _ChildRun] = {}
        self._stopped = False
        self._inherit_fds: tuple[int, ...] = ()
        self._logs_dir: pathlib.Path | None = None
        self._op_counter = 0

    def set_logs_dir(self, attempt_dir: pathlib.Path | None) -> None:
        with self._lock:
            self._logs_dir = attempt_dir / "logs" if attempt_dir else None
            if self._logs_dir is not None:
                self._logs_dir.mkdir(parents=True, exist_ok=True)

    def set_inherit_fds(self, fds: tuple[int, ...]) -> None:
        with self._lock:
            self._inherit_fds = tuple(fds)

    @property
    def stopped(self) -> bool:
        with self._lock:
            return self._stopped

    def run(
        self,
        argv: list[str],
        cwd: str | pathlib.Path | None = None,
        timeout_s: float | None = None,
        label: str | None = None,
        env: dict | None = None,
        gate=None,
    ) -> ProcResult:
        if not argv:
            raise ValueError("argv must be non-empty")
        if gate is not None:
            gate()
        name = label or argv[0]
        with self._lock:
            if self._stopped:
                raise SupervisorStopped()
            self._op_counter += 1
            index = self._op_counter
            log_base = (
                self._logs_dir / f"{index:04d}-{_safe_label(name)}"
                if self._logs_dir is not None
                else None
            )
            proc = subprocess.Popen(
                argv,
                cwd=None if cwd is None else str(cwd),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
                pass_fds=self._inherit_fds,
                env=prepare_child_env(
                    env if env is not None else os.environ.copy()
                ),
            )
            child = _ChildRun(proc, name, log_base)
            self._children[proc] = child
        self._attach_streams(child)
        self._wait_child(child, timeout_s)
        return ProcResult(
            list(argv),
            name,
            child.proc.returncode,
            child.out_tail,
            child.err_tail,
            child.timed_out,
            child.log_path.with_suffix(".out") if child.log_path else None,
        )

    def _attach_streams(self, child: _ChildRun) -> None:
        child.out_tail = bytearray()
        child.err_tail = bytearray()

        def pump(stream, mirror, path, tail_name) -> None:
            handle = open(path, "wb") if path is not None else None
            try:
                while True:
                    chunk = stream.read1(65536)
                    if not chunk:
                        break
                    if handle is not None:
                        handle.write(chunk)
                        handle.flush()
                    tail = getattr(child, tail_name)
                    tail.extend(chunk)
                    if len(tail) > STREAM_TAIL_BYTES:
                        del tail[: len(tail) - STREAM_TAIL_BYTES]
                    if mirror is not None:
                        try:
                            mirror.write(chunk)
                            mirror.flush()
                        except (OSError, ValueError):
                            mirror = None
            finally:
                if handle is not None:
                    handle.close()

        out_path = child.log_path.with_suffix(".out") if child.log_path else None
        err_path = child.log_path.with_suffix(".err") if child.log_path else None
        for stream, mirror, path, attr in (
            (child.proc.stdout, sys.stdout.buffer, out_path, "out_tail"),
            (child.proc.stderr, sys.stderr.buffer, err_path, "err_tail"),
        ):
            thread = threading.Thread(
                target=pump, args=(stream, mirror, path, attr), daemon=True
            )
            child.threads.append(thread)
            thread.start()

    def _wait_child(self, child: _ChildRun, timeout_s: float | None) -> None:
        proc = child.proc
        started = TIME.monotonic()
        while True:
            try:
                proc.wait(timeout=0.2)
                break
            except subprocess.TimeoutExpired:
                now = TIME.monotonic()
                if timeout_s is not None and now - started >= timeout_s:
                    self._kill(proc)
                    child.timed_out = True
                if self.stopped and proc.poll() is None:
                    self._kill(proc)
        group_empty = self._reap_group(child, TIME.monotonic() + 5.0)
        self._join_reader_threads(child)
        if group_empty:
            self._retire(child)

    @staticmethod
    def _group_alive(pgid: int) -> bool:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
        return True

    def _reap_group(self, child: _ChildRun, deadline: float) -> bool:
        while TIME.monotonic() < deadline:
            if not self._group_alive(child.proc.pid):
                return True
            self._kill(child.proc)
            TIME.sleep(0.02)
        return not self._group_alive(child.proc.pid)

    def _join_reader_threads(self, child: _ChildRun) -> None:
        joined = True
        for thread in child.threads:
            thread.join(timeout=5.0)
            if thread.is_alive():
                joined = False
        if joined:
            for stream in (child.proc.stdout, child.proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except (OSError, ValueError):
                        pass

    def _retire(self, child: _ChildRun) -> None:
        with self._lock:
            self._children.pop(child.proc, None)

    @staticmethod
    def _kill(proc: subprocess.Popen) -> None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            try:
                proc.kill()
            except ProcessLookupError:
                pass

    def terminate_all(self, timeout_s: float = CHILD_REAP_TIMEOUT_S) -> tuple[bool, list[str]]:
        with self._lock:
            self._stopped = True
            children = list(self._children.values())
        for child in children:
            self._kill(child.proc)
        deadline = TIME.monotonic() + timeout_s
        live: list[str] = []
        for child in children:
            try:
                child.proc.wait(timeout=max(0.0, deadline - TIME.monotonic()))
            except subprocess.TimeoutExpired:
                pass
            group_empty = self._reap_group(child, deadline)
            self._join_reader_threads(child)
            if group_empty and child.proc.poll() is not None:
                self._retire(child)
            else:
                live.append(child.label)
        return (not live, live)


class Stopper:

    def __init__(self, supervisor: SubprocessSupervisor) -> None:
        self.event = threading.Event()
        self.reason: str | None = None
        self.canceled = False
        self._supervisor = supervisor
        self._watcher = threading.Thread(target=self._watch, daemon=True)

    def _watch(self) -> None:
        self.event.wait()
        self._supervisor.terminate_all()

    def start(self) -> None:
        self._watcher.start()

    def request_stop(self, reason: str, canceled: bool) -> None:
        self.reason = reason
        self.canceled = canceled
        self.event.set()

    def shutdown(self, join_s: float = 5.0) -> None:
        self.event.set()
        self._watcher.join(join_s)

    @property
    def triggered(self) -> bool:
        return self.event.is_set()


class LeaseKeeper(threading.Thread):

    daemon = True

    def __init__(
        self,
        lease: RedisLease,
        deadline: LeaseDeadline,
        interval_s: float,
        stopper: Stopper,
    ) -> None:
        super().__init__(name="lease-keeper")
        self.lease = lease
        self.deadline = deadline
        self.interval_s = interval_s
        self.stopper = stopper
        self.stop_event = threading.Event()
        self.fatal_reason: str | None = None

    def run(self) -> None:
        while not self.stop_event.wait(self.interval_s):
            now = TIME.monotonic()
            if self.deadline.expired(now):
                self.fatal_reason = "lease-expired-local"
                self.stopper.request_stop(self.fatal_reason, canceled=False)
                return
            sent_at = TIME.monotonic()
            try:
                code = self.lease.renew()
            except RedisError as exc:
                self.fatal_reason = f"lease-renew-uncertain: {_oneline(exc)}"
                self.stopper.request_stop(self.fatal_reason, canceled=False)
                return
            if code != 1:
                self.fatal_reason = "lease-ownership-lost"
                self.stopper.request_stop(self.fatal_reason, canceled=False)
                return
            self.deadline.renewed(sent_at)

    def stop(self, join_s: float) -> bool:
        self.stop_event.set()
        self.join(join_s)
        return not self.is_alive()


class QueueKeeper(threading.Thread):

    daemon = True

    def __init__(
        self,
        queue: QueueClient,
        token: str,
        ttl_ms: int,
        interval_s: float,
        admitted_event: threading.Event,
    ) -> None:
        super().__init__(name="queue-keeper")
        self.queue = queue
        self.token = token
        self.ttl_ms = ttl_ms
        self.interval_s = interval_s
        self.admitted_event = admitted_event
        self.stop_event = threading.Event()
        self.presence_lost = False
        self.saw_active_while_waiting = False
        self.active_presence_lost = False
        self.latched_request: dict | None = None
        self.latched_request_at: float | None = None
        self.renew_uncertain: str | None = None

    @property
    def _failure_budget(self) -> int:
        margin_s = 5.0
        return max(2, math.ceil((self.ttl_ms / 1000.0 + margin_s)
                                / max(self.interval_s, 0.001)))

    def _classify_loss(self) -> None:
        if self.admitted_event.is_set():
            self.active_presence_lost = True
        else:
            self.presence_lost = True

    def run(self) -> None:
        failures = 0
        while not self.stop_event.wait(self.interval_s):
            try:
                renewed, kind = self.queue.renew(self.token, self.ttl_ms)
                failures = 0
            except RedisError as exc:
                failures += 1
                self.renew_uncertain = _oneline(exc)
                if failures >= self._failure_budget:
                    self._classify_loss()
                    return
                continue
            if self.admitted_event.is_set():
                if kind != 2:
                    self.active_presence_lost = True
                self._detect_request()
                continue
            if renewed == 1 and kind == 2:
                self.saw_active_while_waiting = True
                continue
            if renewed == 0:
                state = "none"
                try:
                    state = self.queue.admission_state(self.token)
                except RedisError:
                    pass
                if state in ("lease", "active"):
                    self.saw_active_while_waiting = True
                else:
                    self.presence_lost = True
                return

    def _detect_request(self) -> None:
        try:
            request = self.queue.pending_request(self.token)
        except RedisError:
            return
        if request is not None and self.latched_request is None:
            self.latched_request = request
            self.latched_request_at = TIME.monotonic()
            emit_state_marker(
                "preempt_requested",
                dedupe_key=f"preempt_requested:{self.token}",
                reason=_safe_label(str(request.get("reason") or "")),
                preemptor=_safe_label(str(request.get("preemptor") or "")),
            )

    def stop(self, join_s: float) -> bool:
        self.stop_event.set()
        self.join(join_s)
        return not self.is_alive()




def run_git(
    supervisor: SubprocessSupervisor,
    cwd: pathlib.Path,
    *args: str,
    label: str | None = None,
    check: bool = True,
    read_only: bool = False,
    timeout_s: float | None = None,
    gate=None,
) -> ProcResult:
    result = supervisor.run(
        ["git", *args],
        cwd=cwd,
        label=label or f"git {args[0]}",
        env=_git_env(read_only),
        timeout_s=timeout_s,
        gate=gate,
    )
    if check and result.returncode != 0:
        raise CoordinatorError(label or f"git {args[0]}", result.describe())
    return result


def git_text(
    supervisor: SubprocessSupervisor, cwd: pathlib.Path, *args: str
) -> str:
    return run_git(supervisor, cwd, *args, read_only=True).stdout_tail.decode(
        "utf-8", errors="replace"
    ).strip()


class Preflight:
    def __init__(
        self,
        target: pathlib.Path,
        toplevel: pathlib.Path,
        common_dir: pathlib.Path,
        git_dir: pathlib.Path,
        primary: pathlib.Path,
        branch_ref: str,
    ) -> None:
        self.target = target
        self.toplevel = toplevel
        self.common_dir = common_dir
        self.git_dir = git_dir
        self.primary = primary
        self.branch_ref = branch_ref


def parse_worktree_list(text: str) -> list[dict]:
    entries: list[dict] = []
    current: dict | None = None
    for line in text.splitlines():
        if not line.strip():
            current = None
            continue
        key, _, value = line.partition(" ")
        if key == "worktree":
            current = {"worktree": value}
            entries.append(current)
        elif current is not None:
            current[key] = value
    return entries


def current_branch_ref(
    supervisor: SubprocessSupervisor, target: pathlib.Path
) -> str:
    return git_text(supervisor, target, "rev-parse", "--symbolic-full-name", "HEAD")


def preflight(target_raw: str) -> Preflight:
    stage = "preflight"
    for var in ("GIT_DIR", "GIT_WORK_TREE"):
        if os.environ.get(var):
            raise CoordinatorError(
                stage,
                f"{var} is set in the environment; unset it and run the "
                "coordinator from a normal checkout so Git paths resolve "
                "predictably",
            )
    target = pathlib.Path(target_raw).resolve()
    if not target.is_dir():
        raise CoordinatorError(stage, f"target checkout does not exist: {target}")

    probe = SubprocessSupervisor()
    bare = git_text(probe, target, "rev-parse", "--is-bare-repository")
    if bare == "true":
        raise CoordinatorError(
            stage,
            "target repository is bare; the coordinator only integrates into "
            "a real working checkout (never set core.bare on this repository)",
        )
    toplevel_raw = git_text(probe, target, "rev-parse", "--show-toplevel")
    toplevel = pathlib.Path(toplevel_raw).resolve()
    if toplevel != target:
        raise CoordinatorError(
            stage,
            f"target {target} is not the worktree root {toplevel}; pass the "
            "checkout root as --target",
        )
    common_raw = git_text(probe, target, "rev-parse", "--git-common-dir")
    common_dir = pathlib.Path(
        common_raw if os.path.isabs(common_raw) else target / common_raw
    ).resolve()
    git_dir_raw = git_text(probe, target, "rev-parse", "--git-dir")
    git_dir = pathlib.Path(
        git_dir_raw if os.path.isabs(git_dir_raw) else target / git_dir_raw
    ).resolve()

    entries = parse_worktree_list(
        git_text(probe, target, "worktree", "list", "--porcelain")
    )
    if not entries:
        raise CoordinatorError(
            stage, "git worktree list returned no entries; repository ambiguous"
        )
    main_entry = entries[0]
    if main_entry.get("bare"):
        raise CoordinatorError(stage, "primary worktree is bare; refusing")
    if "branch" not in main_entry or "worktree" not in main_entry:
        raise CoordinatorError(
            stage,
            "primary worktree is detached or ambiguous (no branch); check out "
            "main in the primary checkout first",
        )
    primary = pathlib.Path(main_entry["worktree"]).resolve()

    branch = current_branch_ref(probe, target)
    if not branch.startswith("refs/heads/"):
        raise CoordinatorError(
            stage,
            "target checkout is in a detached HEAD state; check out a branch "
            "before coordinating a merge",
        )
    return Preflight(target, toplevel, common_dir, git_dir, primary, branch)


def resolve_branch_sha(
    supervisor: SubprocessSupervisor, target: pathlib.Path, branch: str
) -> str:
    result = run_git(
        supervisor,
        target,
        "rev-parse",
        "--verify",
        "--quiet",
        f"refs/heads/{branch}",
        label="resolve-source",
        check=False,
        read_only=True,
    )
    sha = result.stdout_tail.decode("utf-8", errors="replace").strip()
    if result.returncode != 0 or not sha:
        raise CoordinatorError(
            "resolve-source",
            f"source branch {branch!r} not found in the target repository's "
            "refs; push or fetch it into this repository first",
        )
    return sha


def resolve_exec_cwd(target: pathlib.Path, relative: str | None) -> pathlib.Path:
    base = target.resolve()
    if not relative:
        return base
    pure = pathlib.PurePath(relative)
    if pure.is_absolute():
        raise CoordinatorError(
            "exec-cwd", "exec cwd must be relative to the target checkout"
        )
    candidate = (base / pure).resolve()
    if candidate != base and base not in candidate.parents:
        raise CoordinatorError(
            "exec-cwd", f"exec cwd escapes the target checkout: {relative}"
        )
    if not candidate.is_dir():
        raise CoordinatorError("exec-cwd", f"exec cwd is not a directory: {relative}")
    return candidate


def classify_publication(
    push_rc: int, remote_sha: str, candidate: str, base_sha: str = ""
) -> tuple[str, str]:
    if remote_sha == candidate:
        if push_rc == 0:
            return "verified", "remote matches candidate"
        return (
            "ambiguous-landed",
            "push reported failure but remote matches candidate; treated as "
            "published with the ambiguity recorded",
        )
    if base_sha and remote_sha == base_sha:
        return (
            "push-failed",
            f"push exited {push_rc} and remote still sits at the base "
            f"{base_sha}; candidate {candidate} is not published",
        )
    if remote_sha:
        return (
            "remote-diverged",
            f"remote is {remote_sha}, candidate is {candidate}; competing "
            "publication or foreign history — refusing to force",
        )
    return (
        "push-failed",
        f"push exited {push_rc} and remote state is unknown; candidate "
        f"{candidate} is not confirmed published",
    )




class LockSession:

    def __init__(
        self,
        flock: LocalHold,
        lease: RedisLease | None,
        deadline: LeaseDeadline | None,
        keeper: LeaseKeeper | None,
        stopper: Stopper,
        queue: "QueueClient | None" = None,
        queue_token: str | None = None,
        queue_keeper: "QueueKeeper | None" = None,
    ) -> None:
        self.flock = flock
        self.lease = lease
        self.deadline = deadline
        self.keeper = keeper
        self.stopper = stopper
        self.queue = queue
        self.queue_token = queue_token
        self.queue_keeper = queue_keeper
        self.keeper_stopped_cleanly = lease is None

    def mutation_gate(self):

        def gate() -> None:
            if self.stopper.triggered:
                if self.stopper.canceled:
                    raise _Cancel(self.stopper.reason or "canceled")
                raise CoordinatorError(
                    "aborted", self.stopper.reason or "coordinator stopped"
                )
            if self.keeper is not None and self.keeper.fatal_reason:
                raise CoordinatorError("aborted", self.keeper.fatal_reason)
            if self.deadline is not None and self.deadline.expired(TIME.monotonic()):
                raise CoordinatorError(
                    "aborted", "lease-expired-local (conservative deadline)"
                )
            if self.flock.server_lost():
                raise CoordinatorError("aborted", "local hold lost its server")

        return gate

    def ownership_certain(self) -> bool:
        if self.lease is None:
            return True
        if self.keeper is not None and self.keeper.fatal_reason:
            return False
        if self.deadline is None or self.deadline.expired(TIME.monotonic()):
            return False
        return self.keeper_stopped_cleanly

    def stop_keeper(self) -> None:
        if self.keeper is not None:
            self.keeper_stopped_cleanly = self.keeper.stop(join_s=7.0)
        if self.queue_keeper is not None:
            self.queue_keeper.stop(join_s=2.0)

    def release(self, children_reaped: bool = True) -> dict:
        info: dict = {
            "ownership_certain": self.ownership_certain(),
            "children_reaped": children_reaped,
        }
        if self.queue is not None and self.queue_token is not None:
            try:
                info["queue_release"] = self.queue.cancel(self.queue_token)
            except RedisError as exc:
                info["queue_cancel_error"] = _oneline(exc)
        if self.lease is not None and info["ownership_certain"] and children_reaped:
            try:
                info["release_return"] = self.lease.release()
            except RedisError as exc:
                info["release_error"] = _oneline(exc)
        self.flock.release()
        return info


def install_signal_handlers(stopper: Stopper) -> None:
    def handler(signum: int, _frame: object) -> None:
        stopper.request_stop(f"canceled-signal-{signum}", canceled=True)

    signal.signal(signal.SIGINT, handler)
    signal.signal(signal.SIGTERM, handler)


def base_result(mode: str, args: argparse.Namespace, token: str) -> dict:
    return {
        "schema": 1,
        "mode": mode,
        "scope": getattr(args, "scope", "main"),
        "outcome": None,
        "stage": None,
        "error": None,
        "canceled": False,
        "attempt_dir": str(pathlib.Path(args.attempt_dir).resolve()),
        "token": token,
        "target": str(pathlib.Path(args.target).resolve())
        if getattr(args, "target", None)
        else None,
        "branch": getattr(args, "branch", None),
        "operations": [],
        "started_utc": now_utc(),
        "pid": os.getpid(),
    }


class RunnerBase:

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.attempt_dir: pathlib.Path | None = None
        self.token: str | None = None
        self.result: dict | None = None
        self.supervisor = SubprocessSupervisor()
        self.stopper = Stopper(self.supervisor)
        self.session: LockSession | None = None
        self.preflight: Preflight | None = None
        self._gate = None
        self._state_base: dict = {}
        self._state_fields: dict = {}
        self._state_stage: str | None = None
        self._nonpreemptible = False
        self._ghost_sweep_next_at: float = 0.0

    def _record(self, label: str, argv: list[str], result: ProcResult) -> None:
        if self.result is not None:
            self.result["operations"].append(
                {
                    "label": label,
                    "argv": argv,
                    "returncode": result.returncode,
                    "timed_out": result.timed_out,
                    "log": str(result.log_path) if result.log_path else None,
                }
            )

    def _progress(self, stage: str, **fields) -> None:
        self._state_fields.update(fields)
        self._state_stage = stage
        if self.result is not None:
            self.result.update(fields)
        if self.attempt_dir is not None:
            write_state(
                self.attempt_dir,
                {**self._state_base, **self._state_fields, "stage": stage},
            )

    def _git(self, *args: str, label: str | None = None, check: bool = True,
             read_only: bool = False) -> ProcResult:
        assert self.preflight is not None
        result = run_git(
            self.supervisor,
            self.preflight.target,
            *args,
            label=label,
            check=False,
            read_only=read_only,
            gate=None if read_only else self._gate,
        )
        self._record(label or f"git {args[0]}", ["git", *args], result)
        if check and result.returncode != 0:
            raise CoordinatorError(label or f"git {args[0]}", result.describe())
        return result

    def _shutdown(
        self,
        outcome: str,
        stage: str,
        error: str | None,
        classifier=is_bazel_server,
    ) -> int:
        if self.result is not None:
            self.result["outcome"] = outcome
            self.result["stage"] = stage
            self.result["error"] = None if error is None else _oneline(error, 1500)
            self.result["canceled"] = outcome == "canceled"
        if self.session is not None:
            self.session.stop_keeper()
        reaped, live = self.supervisor.terminate_all()
        self.stopper.shutdown(join_s=2.0)
        if self.session is not None:
            self.session.flock.stop_server()
        remaining_actionable: list[dict[str, object]] = []
        sweep_indeterminate = False
        if self.session is not None:
            try:
                sweep = reclaim_bazel_lock_survivors(
                    self.session.flock.path,
                    exclude_fd=self.session.flock.fd,
                    classifier=classifier,
                )
                if sweep is None:
                    if _proc_scan_available():
                        emit_state_marker(
                            "lock-fd-sweep-failed",
                            dedupe_key=f"lock-fd-sweep-failed:{self.attempt_dir}",
                            error="procfs scan unavailable before signaling; "
                            "survivor cleanup skipped",
                        )
                else:
                    terminated, remaining_actionable, diagnostic = sweep
                    sweep_indeterminate = bool(getattr(sweep, "indeterminate", False))
                    if self.result is not None and terminated:
                        self.result["bazel_survivors_terminated"] = [
                            _durable_holder_projection(holder) for holder in terminated
                        ]
                    if self.result is not None and diagnostic:
                        self.result["lock_fd_openers_other"] = [
                            _durable_holder_projection(holder) for holder in diagnostic
                        ]
                    notified_pids: set[object] = set()
                    for holder in terminated:
                        pid = holder["pid"]
                        if pid in notified_pids:
                            continue
                        notified_pids.add(pid)
                        emit_state_marker(
                            "bazel-survivor-terminated",
                            dedupe_key=f"bazel-survivor-terminated:{self.attempt_dir}:{pid}",
                            pid=pid,
                        )
                    if sweep_indeterminate:
                        emit_state_marker(
                            "lock-fd-sweep-failed",
                            dedupe_key=f"lock-fd-sweep-failed:{self.attempt_dir}",
                            error=(
                                "final survivor re-scan indeterminate after "
                                f"signaling; result may under-report: {sweep.error}"
                                if sweep.error
                                else "final survivor re-scan indeterminate "
                                "after signaling; result may under-report"
                            ),
                        )
            except Exception as exc:
                sweep_indeterminate = bool(locals().get("terminated"))
                emit_state_marker(
                    "lock-fd-sweep-failed",
                    dedupe_key=f"lock-fd-sweep-failed:{self.attempt_dir}",
                    error=f"survivor sweep raised during teardown: {_oneline(exc)}",
                )
        lease_info: dict = {}
        if self.session is not None:
            if remaining_actionable:
                lease_info["bazel_survivors_remaining"] = sorted(
                    {int(holder["pid"]) for holder in remaining_actionable}
                )
            lease_info = self.session.release(
                children_reaped=reaped
                and not remaining_actionable
                and not sweep_indeterminate
            ) | lease_info
        if live:
            lease_info["unreaped_children"] = live
            if outcome == "success":
                outcome = "failed"
                stage = "shutdown-unsafe"
                error = (
                    "publication was verified but child process group(s) "
                    f"survived shutdown ({', '.join(live)}); the local lock "
                    "stays held via inherited FDs pending operator cleanup"
                )
                if self.result is not None:
                    self.result["outcome"] = outcome
                    self.result["stage"] = stage
                    self.result["error"] = error
        if remaining_actionable:
            pids = sorted({int(holder["pid"]) for holder in remaining_actionable})
            survivor_detail = (
                "Bazel lock-FD survivor(s) remained after SIGTERM "
                f"({', '.join(map(str, pids))}); the local lock stays held "
                "pending operator cleanup"
            )
            was_success = outcome == "success"
            if was_success or sweep_indeterminate:
                prior_error = error
                outcome = "failed"
                stage = "shutdown-unsafe"
                prefix = "publication was verified but " if was_success else ""
                detail = f"{prefix}{survivor_detail}"
                if sweep_indeterminate:
                    detail = f"{detail}; survivor state is indeterminate"
                error = f"{prior_error}; {detail}" if prior_error and not was_success else detail
                if self.result is not None:
                    self.result["outcome"] = outcome
                    self.result["stage"] = stage
                    self.result["error"] = error
            elif stage == "shutdown-unsafe" and error:
                error = f"{error}; {survivor_detail}"
                if self.result is not None:
                    self.result["error"] = error
        if self.result is not None:
            self.result["lease"] = lease_info
        self._after_shutdown()
        if self.attempt_dir is not None and self.result is not None:
            write_result(self.attempt_dir, self.result)
        if self.result is not None:
            marker_fields: dict = dict(
                attempt=self.attempt_dir,
                outcome=outcome,
                stage=stage,
                candidate=self.result.get("candidate_sha"),
                error=error,
            )
            nonce = self.result.get("redemption_nonce")
            if nonce:
                marker_fields["redemption"] = nonce
                marker_fields["redeem_for"] = (
                    (self.result.get("redemption_payload") or {}).get("token")
                )
            emit_state_marker("completed", **marker_fields)
        elif outcome != "success":
            emit_marker(
                attempt=self.attempt_dir, outcome=outcome, stage=stage, error=error
            )
        return EXIT_OK

    def _after_shutdown(self) -> None:
        pass

    def _refusal(self, exc: CoordinatorError) -> int:
        emit_marker(
            attempt=self.args.attempt_dir, outcome="refused", stage=exc.stage,
            error=exc.message,
        )
        print(f"merge-coordinator: {exc.message}", file=sys.stderr)
        return EXIT_OK if exc.stage == "attempt-dir" else EXIT_REFUSAL

    def _validate_attempt_location(self, pre: Preflight) -> None:
        attempt = pathlib.Path(self.args.attempt_dir).resolve()
        if attempt == pre.target or pre.target in attempt.parents:
            raise CoordinatorError(
                "attempt-location",
                f"attempt directory {attempt} is inside the target checkout "
                f"{pre.target}; place it in a private runtime directory outside "
                "the target so it never dirties the tree",
            )

    def _check_legacy_merge_lock(self, pre: Preflight, when: str) -> None:
        marker = pre.toplevel / ".merge-lock"
        if marker.exists():
            raise CoordinatorError(
                "legacy-merge-lock",
                f"legacy .merge-lock present at {marker} ({when}): drain the "
                "legacy holder and complete the operator migration before "
                "coordinating main; the marker is never deleted or "
                "age-broken automatically",
            )

    def _record_local_lock_holders(self, lock_path: pathlib.Path) -> None:
        records = collect_flock_holder_records(lock_path)
        if records is None:
            return
        try:
            self._progress(
                "acquire-local-lock-holders",
                acquire_local_lock_holders=records,
            )
            if self.attempt_dir is not None:
                write_json_atomic(
                    self.attempt_dir / "acquire-local-lock-holders.json",
                    {
                        "lock_path": str(lock_path),
                        "holders": records,
                    },
                )
        except OSError as exc:
            print(
                f"merge-coordinator: holder-evidence persistence failed "
                f"(acquire-local-lock-holders.json, {exc})",
                file=sys.stderr,
            )

    def _record_local_lock_wait_evidence(
        self, flock: LocalHold, ghost_sweep: tuple[str, int] | None = None
    ) -> None:
        if getattr(self, "_local_lock_wait_evidence_done", False):
            return
        self._local_lock_wait_evidence_done = True
        records = collect_flock_holder_records(flock.path)
        if records is None or self.attempt_dir is None:
            return
        ghost_keys: dict = {}
        if ghost_sweep is not None:
            outcome, reaped = ghost_sweep
            if outcome == "reaped":
                ghost_keys["ghost_holders_reaped"] = reaped
            elif outcome == "present_but_owned":
                ghost_keys["ghost_holders_present_but_owned"] = 1
            elif outcome == "incomplete":
                ghost_keys["ghost_scan_incomplete"] = 1
            elif outcome == "origin_alive":
                ghost_keys["ghost_origin_alive"] = 1
            elif outcome == "coordinator_alive":
                ghost_keys["ghost_coordinator_alive"] = 1
        payload: dict = {
            "lock_path": str(flock.path),
            "holders": records,
        }
        if ghost_sweep is not None:
            payload["ghost_sweep"] = {
                "outcome": ghost_sweep[0],
                "reaped": ghost_sweep[1],
            }
        try:
            write_json_atomic(
                self.attempt_dir / "local-lock-wait-holders.json",
                payload,
            )
            self._progress(
                "local-lock-wait-holders",
                local_lock_wait_holders=len(records),
                **ghost_keys,
            )
        except OSError as exc:
            print(
                f"merge-coordinator: holder-evidence persistence failed "
                f"(local-lock-wait-holders.json, {exc})",
                file=sys.stderr,
            )

    def _sweep_ghost_holders(self, flock: LocalHold) -> tuple[str, int] | None:
        now = TIME.monotonic()
        if now < self._ghost_sweep_next_at:
            return None
        self._ghost_sweep_next_at = now + GHOST_SWEEP_INTERVAL_S
        return reap_unowned_bazel_lock_holders(flock.path)

    def acquire_ownership(self, pre: Preflight, scope: str,
                          args: argparse.Namespace) -> None:
        lock_path = host_build_lock_path(pre.target)
        label = " ".join(
            part for part in ("merge-coordinator", scope, getattr(args, "branch", None))
            if part
        )
        flock = LocalHold(lock_path, label=label)
        if scope != "main":
            self._acquire_epic(pre, args, flock)
            return
        if getattr(args, "recover_from", None):
            self._acquire_main_direct(pre, args, flock, lock_path)
            return
        self._acquire_main_queued(pre, args, flock, lock_path)

    def _acquire_epic(self, pre: Preflight, args: argparse.Namespace,
                      flock: LocalHold) -> None:
        emit_state_marker("waiting_local", attempt=self.attempt_dir,
                          scope="epic")
        status = flock.acquire(args.acquire_timeout, self.stopper)
        if status == "canceled":
            raise _Cancel(self.stopper.reason or "canceled")
        if status != "acquired":
            flock.release()
            self._record_local_lock_holders(flock.path)
            raise CoordinatorError(
                "acquire-local-lock",
                f"could not acquire local lock {flock.path} within "
                f"{args.acquire_timeout}s; another coordinator holds it",
            )
        self.supervisor.set_inherit_fds(
            (flock.fd,) if flock.fd is not None else ()
        )
        self.session = LockSession(flock, None, None, None, self.stopper)
        self._gate = self.session.mutation_gate()
        emit_state_marker("acquired", attempt=self.attempt_dir, scope="epic")
        branch_now = current_branch_ref(self.supervisor, pre.target)
        if branch_now == "refs/heads/main":
            raise CoordinatorError(
                "branch-revalidate",
                "checkout switched to main while acquiring the lock; Epic "
                "mode refuses to integrate into main",
            )

    def _acquire_main_direct(self, pre: Preflight, args: argparse.Namespace,
                             flock: LocalHold, lock_path: pathlib.Path) -> None:
        emit_state_marker("waiting_local", attempt=self.attempt_dir,
                          scope="main")
        status = flock.acquire(args.acquire_timeout, self.stopper)
        if status == "canceled":
            raise _Cancel(self.stopper.reason or "canceled")
        if status != "acquired":
            flock.release()
            self._record_local_lock_holders(lock_path)
            raise CoordinatorError(
                "acquire-local-lock",
                f"could not acquire local lock {lock_path} within "
                f"{args.acquire_timeout}s; another coordinator holds it",
            )
        self.supervisor.set_inherit_fds(
            (flock.fd,) if flock.fd is not None else ()
        )
        try:
            self._check_legacy_merge_lock(pre, "post-local-lock")
            emit_state_marker("waiting_global", attempt=self.attempt_dir,
                              scope="main")
            url = args.redis_url or os.environ.get(ENV_REDIS_URL) or DEFAULT_REDIS_URL
            ttl_ms = int(args.lease_ttl_ms)
            emit_state_marker(
                "queue-bypassed",
                dedupe_key=f"queue-bypassed:{self.attempt_dir}",
                attempt=self.attempt_dir, reason="recover-from",
            )
            try:
                QueueClient(url).record_event(
                    "queue-bypassed", token=self.token, reason="recover-from")
            except RedisError:
                pass
            lease = RedisLease(url, LEASE_KEY, self.token, ttl_ms)
            sent_at = [0.0]
            outcome, last = acquire_with_backoff(
                lease.acquire, args.acquire_timeout, self.stopper, sent_at
            )
            if outcome == "canceled":
                raise _Cancel(self.stopper.reason or "canceled")
            if outcome != "acquired":
                detail = (
                    f"could not acquire Redis lease {LEASE_KEY} at "
                    f"{redact_redis_url(url)}"
                )
                if last is not None:
                    detail += f" (last error: {_oneline(last)})"
                raise CoordinatorError("acquire-lease", detail)
            deadline = LeaseDeadline(ttl_ms / 1000.0)
            deadline.acquired(sent_at[0])
            keeper = LeaseKeeper(lease, deadline, ttl_ms / 3000.0, self.stopper)
            keeper.start()
        except BaseException:
            flock.release()
            self.supervisor.set_inherit_fds(())
            raise
        self.session = LockSession(flock, lease, deadline, keeper, self.stopper)
        self._gate = self.session.mutation_gate()
        emit_state_marker("acquired", attempt=self.attempt_dir, scope="main")
        self._revalidate_main_under_ownership(pre)

    def _revalidate_main_under_ownership(self, pre: Preflight) -> None:
        self._check_legacy_merge_lock(pre, "pre-mutation-recheck")
        branch_now = current_branch_ref(self.supervisor, pre.target)
        if branch_now != "refs/heads/main":
            raise CoordinatorError(
                "branch-revalidate",
                f"primary checkout switched to {branch_now} before the "
                "lock was acquired; refusing to mutate",
            )

    def _enqueue_or_redeem(self, queue: QueueClient,
                           args: argparse.Namespace) -> bool:
        queue_class = "priority" if getattr(args, "priority", False) \
            else "regular"
        meta = {
            "token": self.token,
            "branch": getattr(args, "branch", None),
            "scope": "main",
            "holder_class": getattr(args, "holder_class", "merge"),
            "queue_class": queue_class,
            "attempt_dir": str(self.attempt_dir) if self.attempt_dir else None,
            "pid": os.getpid(),
        }
        meta_json = json.dumps(meta, sort_keys=True)
        nonce = getattr(args, "redeem", None)
        if nonce:
            result = queue.redeem(
                nonce, self.token, meta_json,
                {
                    "token": getattr(args, "redeem_for", ""),
                    "branch": getattr(args, "branch", None),
                    "scope": "main",
                },
            )
            if result["status"] == "lineage":
                raise CoordinatorError(
                    "redeem-lineage",
                    "redemption nonce is bound to a different lineage; "
                    "pass the nonce and --redeem-for original token from "
                    "the preempted attempt's result on the same branch",
                )
        else:
            result = queue.enqueue(self.token, meta_json, queue_class)
            if result["status"] == 3:
                raise CoordinatorError(
                    "queue-membership",
                    "queue membership unresolvable beyond the scan bound; "
                    "failing closed",
                )
        position = result.get("position")
        emit_state_marker(
            "queue_enqueued",
            dedupe_key=f"queue_enqueued:{self.attempt_dir}",
            attempt=self.attempt_dir, position=position,
            queue_class=queue_class,
        )
        self._progress(
            "queued", queue_position=position, queue_class=queue_class,
        )
        return True

    def _acquire_main_queued(self, pre: Preflight, args: argparse.Namespace,
                             flock: LocalHold, lock_path: pathlib.Path) -> None:
        url = args.redis_url or os.environ.get(ENV_REDIS_URL) or DEFAULT_REDIS_URL
        ttl_ms = int(args.lease_ttl_ms)
        queue = QueueClient(url)
        self._check_legacy_merge_lock(pre, "pre-queue")
        sent_at = [0.0]
        outcome, last = acquire_with_backoff(
            lambda: self._enqueue_or_redeem(queue, args),
            args.acquire_timeout, self.stopper, sent_at,
        )
        if outcome == "canceled":
            raise _Cancel(self.stopper.reason or "canceled")
        if outcome != "acquired":
            detail = (
                f"could not reach the merge queue at "
                f"{redact_redis_url(url)}"
            )
            if last is not None:
                detail += f" (last error: {_oneline(last)})"
            raise CoordinatorError("acquire-lease", detail)
        emit_state_marker("waiting_global", attempt=self.attempt_dir,
                          scope="main")
        admitted_event = threading.Event()
        keeper = QueueKeeper(
            queue, self.token, QUEUE_PRESENCE_TTL_MS,
            QUEUE_RENEW_INTERVAL_S, admitted_event,
        )
        keeper.start()
        try:
            self._queue_wait_for_eligibility(queue, keeper, args)
            emit_state_marker(
                "queue_head_eligible",
                dedupe_key=f"queue_head_eligible:{self.attempt_dir}",
                attempt=self.attempt_dir,
            )
            emit_state_marker("waiting_local", attempt=self.attempt_dir,
                              scope="main")
            lease, deadline, lease_keeper = self._queue_admit(
                queue, keeper, flock, url, ttl_ms, args,
            )
        except BaseException:
            self._queue_abandon(queue, keeper, flock)
            raise
        admitted_event.set()
        self.session = LockSession(
            flock, lease, deadline, lease_keeper, self.stopper,
            queue=queue, queue_token=self.token, queue_keeper=keeper,
        )
        self._gate = self.session.mutation_gate()
        emit_state_marker(
            "queue_admitted",
            dedupe_key=f"queue_admitted:{self.attempt_dir}",
            attempt=self.attempt_dir,
        )
        emit_state_marker("acquired", attempt=self.attempt_dir, scope="main")
        self._revalidate_main_under_ownership(pre)

    def _queue_wait_for_eligibility(self, queue: QueueClient,
                                    keeper: QueueKeeper,
                                    args: argparse.Namespace) -> None:
        budget = getattr(args, "queue_wait", None)
        deadline_at = None if budget is None \
            else TIME.monotonic() + float(budget)
        while True:
            if self.stopper.triggered:
                raise _Cancel(self.stopper.reason or "canceled")
            if keeper.presence_lost:
                raise CoordinatorError(
                    "queue-presence",
                    "queue presence lost while waiting (presence TTL lapsed "
                    "or broker state lost); the line position is gone and "
                    "the attempt fails closed — start a fresh attempt to "
                    "re-enqueue",
                )
            if keeper.saw_active_while_waiting:
                try:
                    state = queue.admission_state(self.token)
                except RedisError:
                    state = "none"
                if state in ("lease", "active"):
                    return
                keeper.saw_active_while_waiting = False
            try:
                head = queue.peek()
            except RedisError:
                head = None
            if head is not None and head["token"] == self.token:
                return
            if deadline_at is not None and TIME.monotonic() >= deadline_at:
                raise CoordinatorError(
                    "queue-wait",
                    f"queue wait budget exhausted after {budget}s without "
                    "becoming the eligible head",
                )
            sleep_stoppable(QUEUE_WAIT_POLL_S, self.stopper)

    def _reconcile_admission(self, queue: QueueClient) -> str:
        try:
            state = queue.admission_state(self.token)
        except RedisError:
            return "unknown"
        if state in ("lease", "active"):
            return "admitted"
        return "queued" if state == "queued" else "lost"

    def _queue_admit(self, queue: QueueClient, keeper: QueueKeeper,
                     flock: LocalHold, url: str, ttl_ms: int,
                     args: argparse.Namespace) -> tuple:
        eligible_since: float | None = None
        already_admitted = False
        sent_at = TIME.monotonic()
        while True:
            if self.stopper.triggered:
                raise _Cancel(self.stopper.reason or "canceled")
            if keeper.presence_lost:
                raise CoordinatorError(
                    "queue-presence",
                    "queue presence lost while waiting for admission; "
                    "the attempt fails closed",
                )
            if keeper.saw_active_while_waiting and not already_admitted:
                if self._reconcile_admission(queue) == "admitted":
                    already_admitted = True
                    if eligible_since is None:
                        eligible_since = TIME.monotonic()
                else:
                    keeper.saw_active_while_waiting = False
            if not already_admitted:
                try:
                    head = queue.peek()
                except RedisError:
                    head = None
                if head is None or head["token"] != self.token:
                    flock.release()
                    self.supervisor.set_inherit_fds(())
                    eligible_since = None
                    self._queue_wait_for_eligibility(queue, keeper, args)
                    continue
                if eligible_since is None:
                    eligible_since = TIME.monotonic()
            if flock.fd is None:
                status = flock.acquire(QUEUE_FLOCK_SLICE_S, self.stopper)
                if status == "canceled":
                    raise _Cancel(self.stopper.reason or "canceled")
                if status == "timeout":
                    explicit_budget = getattr(
                        args, "acquire_timeout_explicit", False
                    )
                    if (explicit_budget
                            and eligible_since is not None
                            and TIME.monotonic() - eligible_since
                            >= args.acquire_timeout):
                        flock.release()
                        self.supervisor.set_inherit_fds(())
                        self._record_local_lock_holders(flock.path)
                        raise CoordinatorError(
                            "acquire-local-lock",
                            f"could not acquire local lock {flock.path} "
                            f"within {args.acquire_timeout}s; another "
                            "coordinator holds it",
                        )
                    ghost = self._sweep_ghost_holders(flock)
                    self._record_local_lock_wait_evidence(flock, ghost_sweep=ghost)
                    continue
                self.supervisor.set_inherit_fds(
                    (flock.fd,) if flock.fd is not None else ()
                )
            if already_admitted:
                break
            sent_at = TIME.monotonic()
            outcome: str | None = None
            for _ in range(3):
                try:
                    reply = queue.admit(self.token, ttl_ms)
                    outcome = {
                        1: "admitted",
                        -1: "not-head",
                        -2: "stale-membership",
                        -3: "lease-busy",
                    }.get(reply["status"], "unknown")
                    break
                except RedisError:
                    resolved = self._reconcile_admission(queue)
                    if resolved == "admitted":
                        outcome = "admitted"
                        break
                    if resolved == "lost":
                        raise CoordinatorError(
                            "queue-presence",
                            "queue membership lapsed before admission "
                            "(stale-membership); the attempt fails closed",
                        )
            if outcome == "admitted":
                break
            if outcome == "not-head" or outcome is None:
                flock.release()
                self.supervisor.set_inherit_fds(())
                eligible_since = None
                self._queue_wait_for_eligibility(queue, keeper, args)
                continue
            if outcome == "stale-membership":
                flock.release()
                self.supervisor.set_inherit_fds(())
                raise CoordinatorError(
                    "queue-presence",
                    "queue presence lapsed before admission; the attempt "
                    "fails closed",
                )
            if (eligible_since is not None and TIME.monotonic()
                    - eligible_since >= args.acquire_timeout):
                flock.release()
                self.supervisor.set_inherit_fds(())
                raise CoordinatorError(
                    "acquire-lease",
                    f"could not acquire Redis lease {LEASE_KEY} at "
                    f"{redact_redis_url(url)}: held by a legacy "
                    "(non-queued) holder",
                )
            if sleep_stoppable(QUEUE_WAIT_POLL_S, self.stopper):
                raise _Cancel(self.stopper.reason or "canceled")
        if already_admitted:
            sent_at = TIME.monotonic() - QUEUE_RENEW_INTERVAL_S
        deadline = LeaseDeadline(ttl_ms / 1000.0)
        deadline.acquired(sent_at)
        lease = RedisLease(url, LEASE_KEY, self.token, ttl_ms)
        lease_keeper = LeaseKeeper(
            lease, deadline, ttl_ms / 3000.0, self.stopper
        )
        lease_keeper.start()
        if keeper.saw_active_while_waiting:
            self._progress("queue-admitted-reconciled")
        return lease, deadline, lease_keeper

    def _queue_abandon(self, queue: QueueClient, keeper: QueueKeeper,
                       flock: LocalHold) -> None:
        flock.release()
        if keeper is not None:
            keeper.stop(join_s=2.0)
        try:
            queue.cancel(self.token)
        except RedisError:
            emit_state_marker(
                "queue-cancel-failed",
                dedupe_key=f"queue-cancel-failed:{self.attempt_dir}",
                attempt=self.attempt_dir,
                error="broker unreachable while canceling the queue "
                      "entry; the presence TTL reaps it",
            )

    def synchronize_main(self, pre: Preflight) -> None:
        status = self._git("status", "--porcelain", label="clean-check", read_only=True)
        if status.stdout_tail.strip():
            raise CoordinatorError(
                "clean-check",
                "target checkout is dirty before integration; refusing to "
                "touch it (a dirty main tree is only normal while another "
                "lock holder works; recovery uses serve --recover-from)",
            )
        self._git(
            "fetch", "--no-tags", "origin",
            "+refs/heads/main:refs/remotes/origin/main", label="fetch",
        )
        origin_main = self._git(
            "rev-parse", "refs/remotes/origin/main", label="origin-main",
            read_only=True,
        ).stdout_tail.decode().strip()
        self._progress("fetched", origin_main_before=origin_main)
        local_main = self._git(
            "rev-parse", "refs/heads/main", label="local-main", read_only=True
        ).stdout_tail.decode().strip()
        if local_main != origin_main:
            self._git("merge", "--ff-only", origin_main, label="sync-ff-only")
            synced = self._git(
                "rev-parse", "refs/heads/main", label="sync-verify",
                read_only=True,
            ).stdout_tail.decode().strip()
            if synced != origin_main:
                raise CoordinatorError(
                    "sync",
                    "ff-only sync did not land exactly on origin/main "
                    f"({synced} != {origin_main})",
                )
        self._progress("synced", local_main_after_sync=origin_main)
        if self.stopper.triggered:
            raise _Cancel(self.stopper.reason or "canceled")

    def _run_guarded(self) -> int:
        try:
            return self._run_inner()
        except _Cancel as exc:
            return self._shutdown("canceled", "canceled", str(exc))
        except CoordinatorError as exc:
            if self.result is None:
                return self._refusal(exc)
            if self.stopper.triggered and self.stopper.canceled:
                return self._shutdown(
                    "canceled", "canceled", self.stopper.reason or "canceled"
                )
            if self.stopper.triggered and not self.stopper.canceled:
                return self._shutdown(
                    "failed", "aborted", self.stopper.reason or "stopped"
                )
            return self._shutdown("failed", exc.stage, exc.message)
        except Exception as exc:
            if self.result is None:
                emit_marker(attempt=self.args.attempt_dir, outcome="refused",
                            stage="internal", error=repr(exc))
                print(f"merge-coordinator: internal error: {exc!r}",
                      file=sys.stderr)
                return EXIT_REFUSAL
            return self._shutdown("failed", "internal", repr(exc))




class LandRunner(RunnerBase):
    def _checkpoint_yield(self) -> bool:
        session = self.session
        if session is None or session.queue is None or self._nonpreemptible:
            return False
        try:
            status, request = session.queue.check_yield(session.queue_token)
        except RedisError:
            return False
        if status != "valid" or request is None:
            return False
        payload = {
            "token": session.queue_token,
            "branch": getattr(self.args, "branch", None),
            "scope": "main",
        }
        payload_json = json.dumps(payload, sort_keys=True)
        nonce = None
        for _ in range(3):
            candidate = secrets.token_hex(REDEMPTION_NONCE_BYTES)
            try:
                if session.queue.mint_redemption(candidate, payload_json):
                    nonce = candidate
                    break
            except RedisError:
                return False
        if nonce is None:
            return False
        self._progress(
            "yielding",
            redemption_nonce=nonce,
            redemption_payload=payload,
            preemption="preempted-pre-squash",
            preempt_request=request,
        )
        try:
            session.queue.resolve_request(
                session.queue_token, "yielded", terminal=True
            )
        except RedisError:
            pass
        if self.result is not None:
            self.result["redemption_nonce"] = nonce
            self.result["redemption_payload"] = payload
            self.result["preemption"] = "preempted-pre-squash"
            self.result["preempt_request"] = request
        print(
            f"merge-coordinator: yielded at pre-squash checkpoint "
            f"nonce={nonce} redeem_for={payload['token']}",
            flush=True,
        )
        return True

    def _annotate_published_before_yield(self) -> None:
        session = self.session
        if session is None or session.queue is None:
            return
        try:
            request = session.queue.pending_request(session.queue_token)
        except RedisError:
            return
        if request is None:
            return
        try:
            session.queue.resolve_request(
                session.queue_token, "published_before_yield", terminal=True
            )
        except RedisError:
            pass
        if self.result is not None:
            self.result["preemption"] = "published_before_yield"
            self.result["preempt_request"] = request

    def _run_inner(self) -> int:
        args = self.args
        scope = args.scope
        pre = preflight(args.target)
        self.preflight = pre

        if scope == "main":
            if pre.primary != pre.target:
                raise CoordinatorError(
                    "preflight",
                    "--scope main requires the primary checkout: target "
                    f"{pre.target} is not the primary worktree {pre.primary}",
                )
            if pre.branch_ref != "refs/heads/main":
                raise CoordinatorError(
                    "preflight",
                    "--scope main requires main checked out in the primary "
                    f"checkout; found {pre.branch_ref}",
                )
        if args.branch == "main":
            raise CoordinatorError(
                "preflight",
                "refusing to integrate main into itself; pass the source "
                "work branch (Epic mode explicitly refuses main)",
            )
        if scope == "epic" and pre.branch_ref == "refs/heads/main":
            raise CoordinatorError(
                "preflight",
                "Epic mode refuses to integrate into main: epic integration "
                "is local orchestrator-owned on an epic branch; main "
                "publication requires --scope main with the Redis lease",
            )

        message_file = pathlib.Path(args.message_file).resolve()
        if not message_file.is_file():
            raise CoordinatorError(
                "preflight", f"message file does not exist: {message_file}"
            )

        source_sha = resolve_branch_sha(self.supervisor, pre.target, args.branch)
        self._validate_attempt_location(pre)
        if scope == "main":
            parse_redis_url(
                args.redis_url or os.environ.get(ENV_REDIS_URL) or DEFAULT_REDIS_URL
            )

        self.attempt_dir = prepare_attempt_dir(args.attempt_dir)
        self.token = write_token(self.attempt_dir, args.branch)
        self.result = base_result("land", args, self.token)
        self.supervisor.set_logs_dir(self.attempt_dir)
        self._state_base = {
            "mode": "land",
            "scope": scope,
            "pid": os.getpid(),
            "target": str(pre.target),
            "branch": args.branch,
        }
        self._progress(
            "prepared",
            source_sha=source_sha,
            target_branch=pre.branch_ref,
            token=self.token,
        )

        self.stopper.start()
        install_signal_handlers(self.stopper)

        self.acquire_ownership(pre, scope, args)
        self._progress("locked")

        if scope == "main":
            self.synchronize_main(pre)
            if self._checkpoint_yield():
                return self._shutdown("preempted", "yielded-pre-squash", None)
            self._nonpreemptible = True
        else:
            status = self._git(
                "status", "--porcelain", label="clean-check", read_only=True
            )
            if status.stdout_tail.strip():
                raise CoordinatorError(
                    "clean-check",
                    "target checkout is dirty before integration; refusing "
                    "to touch it",
                )

        self._git("merge", "--squash", source_sha, label="squash")
        staged = self._git(
            "diff", "--cached", "--quiet", label="staged-check", check=False,
            read_only=True,
        )
        if staged.returncode == 0:
            raise CoordinatorError(
                "squash",
                f"squash of {args.branch}@{source_sha} staged no changes; "
                "nothing to integrate",
            )
        if staged.returncode != 1:
            raise CoordinatorError("squash", staged.describe())
        self._progress("squashed")

        commit = self.supervisor.run(
            ["direnv", "exec", ".", "git", "commit", "-F", str(message_file)],
            cwd=pre.target,
            label="commit",
            gate=self._gate,
        )
        self._record(
            "commit", ["direnv", "exec", ".", "git", "commit", "-F", "..."], commit
        )
        if commit.returncode != 0:
            raise CoordinatorError(
                "commit",
                "integration commit (hook gate) failed; tree preserved for "
                f"recovery. {commit.describe()}",
            )

        candidate = self._git(
            "rev-parse",
            "refs/heads/main" if scope == "main" else "HEAD",
            label="candidate",
            read_only=True,
        ).stdout_tail.decode().strip()
        self._progress("committed", candidate_sha=candidate)

        post = self._git(
            "status", "--porcelain", label="post-commit-clean-check",
            read_only=True,
        )
        if post.stdout_tail.strip():
            raise CoordinatorError(
                "post-commit-clean-check",
                "working tree is dirty after the integration commit (hook or "
                "tooling left changes); refusing to publish. Tree preserved. "
                f"Detail: {post.stdout_tail.decode(errors='replace').strip()!r}",
            )

        if scope == "main":
            push = self._git(
                "push", "origin", f"{candidate}:refs/heads/main", label="push",
                check=False,
            )
            remote = self._git(
                "ls-remote", "origin", "refs/heads/main", label="verify-remote",
                read_only=True,
            ).stdout_tail.decode().split()
            remote_main = remote[0] if remote else ""
            local_final = self._git(
                "rev-parse", "refs/heads/main", label="verify-local", read_only=True
            ).stdout_tail.decode().strip()
            classification, detail = classify_publication(
                push.returncode, remote_main, candidate,
                (self.result or {}).get("origin_main_before") or "",
            )
            self._progress(
                "pushed",
                push_returncode=push.returncode,
                remote_main_final=remote_main,
                local_main_final=local_final,
                origin_main_after=remote_main,
                publication=classification,
            )
            if classification in ("verified", "ambiguous-landed"):
                if local_final != candidate:
                    raise CoordinatorError(
                        "verify",
                        f"local main moved to {local_final} after commit; "
                        f"candidate was {candidate}",
                    )
            else:
                raise CoordinatorError("push", detail)
        else:
            self._progress(
                "landed", remote_main_final=None, local_main_final=candidate,
                publication="local-only",
            )

        if scope == "main":
            self._annotate_published_before_yield()
        if self.result is not None:
            self.result["outcome"] = "success"
            self.result["stage"] = "landed"
            self.result["error"] = None
        print(
            f"merge-coordinator: landed scope={scope} candidate={candidate}",
            flush=True,
        )
        return self._shutdown("success", "landed", None)




def read_request_line(conn: socket.socket, cap: int) -> str:
    buf = bytearray()
    while b"\n" not in buf:
        chunk = conn.recv(65536)
        if not chunk:
            break
        buf += chunk
        if len(buf) > cap:
            raise CoordinatorError("protocol", "request exceeds bounded line cap")
    if not buf:
        raise CoordinatorError("protocol", "empty request")
    line = bytes(buf).split(b"\n", 1)[0]
    return line.decode("utf-8", errors="strict")


class ServeRunner(RunnerBase):

    def __init__(self, args: argparse.Namespace) -> None:
        super().__init__(args)
        self.scope = getattr(args, "scope", "main")
        self.phase = "waiting"
        self.finished_outcome: str | None = None
        self._finish_triple: tuple[str, str, str | None] = (
            "failed", "internal", "finish triple unset",
        )
        self._exec_lock = threading.Lock()
        self._conn_threads: set[threading.Thread] = set()
        self.listener: socket.socket | None = None
        self.socket_path: pathlib.Path | None = None
        self.exec_count = 0
        self.recover_from: dict | None = None

    def _set_phase(self, phase: str) -> None:
        self.phase = phase
        if self.attempt_dir is not None:
            write_state(
                self.attempt_dir,
                {
                    **self._state_base,
                    **self._state_fields,
                    "phase": phase,
                    "stage": self._state_stage,
                    "socket": str(self.socket_path) if self.socket_path else None,
                    "recover_from": self.recover_from,
                },
            )

    def _held(self) -> bool:
        if self.phase != "serving" or self.stopper.triggered:
            return False
        if self.session is not None:
            try:
                self.session.mutation_gate()()
            except (_Cancel, CoordinatorError):
                return False
        return True

    def _after_shutdown(self) -> None:
        if self.listener is not None:
            try:
                self.listener.close()
            except OSError:
                pass
        for thread in list(self._conn_threads):
            thread.join(timeout=15)
        if self.attempt_dir is not None and self.socket_path is not None:
            try:
                self.socket_path.unlink()
            except FileNotFoundError:
                pass

    def _validate_recovery(self, pre: Preflight) -> None:
        raw = self.args.recover_from
        if not raw:
            return
        prior = pathlib.Path(raw)
        if not prior.is_dir() or not (prior / "token").is_file():
            raise CoordinatorError(
                "recover",
                f"prior attempt directory invalid (no token file): {prior}; "
                "pass the attempt dir of the failed/canceled/interrupted "
                "attempt",
            )
        prior_result = read_result(prior)
        if prior_result is not None:
            outcome = prior_result.get("outcome")
            if outcome not in ("failed", "canceled"):
                raise CoordinatorError(
                    "recover",
                    f"prior attempt outcome {outcome!r} is not recoverable; "
                    "only failed/canceled attempts support --recover-from",
                )
            prior_target = prior_result.get("target")
            kind = "terminal"
            extra = {
                "prior_outcome": outcome,
                "prior_stage": prior_result.get("stage"),
            }
        else:
            state_path = prior / "state.json"
            if not state_path.is_file():
                raise CoordinatorError(
                    "recover",
                    "prior attempt has neither result.json nor state.json; "
                    "nothing identifies it — inspect it explicitly",
                )
            with open(state_path, encoding="utf-8") as handle:
                prior_state = json.load(handle)
            prior_target = prior_state.get("target")
            kind = "interrupted"
            extra = {
                "prior_mode": prior_state.get("mode"),
                "prior_stage": prior_state.get("stage"),
                "prior_branch": prior_state.get("branch"),
            }
            prior_branch = prior_state.get("branch")
            if prior_branch:
                probe = SubprocessSupervisor()
                check = run_git(
                    probe, pre.target, "rev-parse", "--verify", "--quiet",
                    f"refs/heads/{prior_branch}", label="recover-branch",
                    check=False, read_only=True,
                )
                if check.returncode != 0:
                    raise CoordinatorError(
                        "recover",
                        f"prior attempt's source branch {prior_branch!r} no "
                        "longer exists in the target repository; refusing "
                        "interrupted recovery",
                    )
        if prior_target and pathlib.Path(prior_target).resolve() != pre.target:
            raise CoordinatorError(
                "recover",
                f"prior attempt targeted {prior_target}, not {pre.target}; "
                "refusing cross-target recovery",
            )
        self.recover_from = {"path": str(prior.resolve()), "prior_kind": kind, **extra}

    def _run_inner(self) -> int:
        args = self.args
        scope = getattr(args, "scope", "main")
        self.scope = scope
        pre = preflight(args.target)
        self.preflight = pre
        if scope == "main":
            if pre.primary != pre.target:
                raise CoordinatorError(
                    "preflight",
                    "serve --scope main requires the primary checkout: target "
                    f"{pre.target} is not the primary worktree {pre.primary}",
                )
            if pre.branch_ref != "refs/heads/main":
                raise CoordinatorError(
                    "preflight",
                    f"serve --scope main requires main checked out; found "
                    f"{pre.branch_ref}",
                )
        elif pre.branch_ref == "refs/heads/main":
            raise CoordinatorError(
                "preflight",
                "serve --scope epic refuses main: epic supervision is "
                "local-only on an epic branch and never touches main",
            )
        self._validate_recovery(pre)
        self._validate_attempt_location(pre)
        if scope == "main":
            parse_redis_url(
                args.redis_url or os.environ.get(ENV_REDIS_URL) or DEFAULT_REDIS_URL
            )

        self.attempt_dir = prepare_attempt_dir(args.attempt_dir)
        self.token = write_token(self.attempt_dir, args.branch)
        self.result = base_result("serve", args, self.token)
        self.result["target_branch"] = pre.branch_ref
        self.result["recover_from"] = self.recover_from
        self.supervisor.set_logs_dir(self.attempt_dir)
        self._state_base = {
            "mode": "serve",
            "scope": scope,
            "pid": os.getpid(),
            "target": str(pre.target),
            "socket": None,
        }
        self._progress("prepared", token=self.token)

        self.stopper.start()
        install_signal_handlers(self.stopper)

        self.acquire_ownership(pre, scope, args)
        self._set_phase("locked")
        if self.stopper.triggered:
            raise _Cancel(self.stopper.reason or "canceled")

        if self.recover_from is None:
            if scope == "main":
                self._set_phase("synchronizing")
                self.synchronize_main(pre)
        else:
            self._progress("recover-ready")

        self.socket_path = socket_path_for(self.attempt_dir, self.token)
        if self.socket_path.exists():
            raise CoordinatorError(
                "socket",
                f"refusing to overwrite existing socket path {self.socket_path}; "
                "stale runtime socket from a hash collision must be removed "
                "manually before serving",
            )
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(self.socket_path))
        os.chmod(self.socket_path, 0o600)
        write_socket_record(self.attempt_dir, self.socket_path)
        listener.listen(8)
        listener.settimeout(ACCEPT_POLL_S)
        self.listener = listener
        self._set_phase("serving")
        emit_state_marker("ready", attempt=self.attempt_dir, scope=scope)

        while not self.stopper.triggered and self.finished_outcome is None:
            self._prune_handlers()
            try:
                conn, _addr = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            thread = threading.Thread(
                target=self._serve_connection, args=(conn,), daemon=True
            )
            self._conn_threads.add(thread)
            thread.start()

        if self.finished_outcome is not None:
            outcome, stage, error = self._finish_triple
            return self._shutdown(outcome, stage, error)
        if self.stopper.canceled:
            return self._shutdown("canceled", "canceled", self.stopper.reason)
        return self._shutdown("failed", "aborted", self.stopper.reason or "stopped")


    def _prune_handlers(self) -> None:
        self._conn_threads = {
            thread for thread in self._conn_threads if thread.is_alive()
        }

    def _serve_connection(self, conn: socket.socket) -> None:
        with conn:
            try:
                conn.settimeout(REQUEST_READ_TIMEOUT_S)
                line = read_request_line(conn, MAX_REQUEST_BYTES)
                try:
                    payload = json.loads(line)
                except ValueError as exc:
                    self._reply(conn, {"ok": False, "error": f"invalid JSON: {exc}"})
                    return
                if not isinstance(payload, dict):
                    self._reply(conn, {"ok": False, "error": "request must be an object"})
                    return
                op = payload.get("op")
                if op in ("ping", "status"):
                    self._reply(conn, self._op_status(op == "ping"))
                    return
                if op in ("exec", "finish"):
                    with self._exec_lock:
                        self._reply(conn, self._run_mutation_op(op, payload))
                    return
                self._reply(conn, {"ok": False, "error": f"unknown op {op!r}"})
            except CoordinatorError as exc:
                try:
                    self._reply(conn, {"ok": False, "error": exc.message})
                except OSError:
                    pass
            except OSError:
                pass

    @staticmethod
    def _reply(conn: socket.socket, payload: dict) -> None:
        data = json.dumps(payload).encode("utf-8")
        if len(data) > MAX_REPLY_BYTES:
            data = json.dumps(
                {"ok": False, "error": "reply exceeds bounded cap"}
            ).encode("utf-8")
        conn.sendall(data + b"\n")

    def _op_status(self, ping: bool) -> dict:
        reply = {
            "ok": True,
            "pong": ping,
            "held": self._held(),
            "phase": self.phase,
            "pid": os.getpid(),
            "scope": self.scope,
        }
        if self.session is not None and self.session.queue_keeper is not None:
            keeper = self.session.queue_keeper
            if keeper.latched_request is not None:
                pending = dict(keeper.latched_request)
                if keeper.latched_request_at is not None:
                    pending["age_s"] = round(
                        TIME.monotonic() - keeper.latched_request_at, 3
                    )
                reply["preempt_pending"] = pending
            if keeper.active_presence_lost:
                reply["active_presence_lost"] = True
        if self.finished_outcome is not None:
            reply["finished"] = self.finished_outcome
        if self.stopper.triggered:
            reply["fatal"] = self.stopper.reason
        return reply

    def _run_mutation_op(self, op: str, payload: dict) -> dict:
        if self.finished_outcome is not None:
            return {
                "ok": False,
                "error": f"attempt already finished ({self.finished_outcome})",
            }
        if self.stopper.triggered or not self._held():
            reason = self.stopper.reason or f"holder not accepting work ({self.phase})"
            return {"ok": False, "error": f"refusing work: {reason}"}
        if op == "exec":
            return self._op_exec(payload)
        return self._op_finish(payload)

    def _op_exec(self, payload: dict) -> dict:
        argv = payload.get("argv")
        if not isinstance(argv, list) or not argv or not all(
            isinstance(part, str) for part in argv
        ):
            return {"ok": False, "error": "argv must be a non-empty string array"}
        timeout_raw = payload.get("timeout")
        if timeout_raw is not None and not isinstance(timeout_raw, (int, float)):
            return {"ok": False, "error": "timeout must be a number or null"}
        timeout_s = float(timeout_raw) if timeout_raw is not None else None
        try:
            cwd = resolve_exec_cwd(self.preflight.target, payload.get("cwd"))
        except CoordinatorError as exc:
            return {"ok": False, "error": exc.message, "stage": exc.stage}
        started = now_utc()
        try:
            result = self.supervisor.run(
                argv, cwd=cwd, timeout_s=timeout_s, label="exec", gate=self._gate
            )
        except (_Cancel, CoordinatorError) as exc:
            return {"ok": False, "error": _oneline(exc)}
        self.exec_count += 1
        self._record(f"exec[{self.exec_count}]", argv, result)
        if self.attempt_dir is not None:
            entry = {
                "index": self.exec_count,
                "argv": argv,
                "cwd": str(cwd),
                "returncode": result.returncode,
                "timed_out": result.timed_out,
                "started_utc": started,
                "finished_utc": now_utc(),
                "log": str(result.log_path.with_suffix(".out"))
                if result.log_path
                else None,
            }
            with open(self.attempt_dir / "exec-log.jsonl", "a", encoding="utf-8") as h:
                h.write(json.dumps(entry, sort_keys=True) + "\n")
            emit_state_marker(
                "exec_finished",
                dedupe_key=f"exec_finished:{self.exec_count}",
                attempt=self.attempt_dir,
                index=self.exec_count,
                outcome="success" if result.returncode == 0 else "failure",
                returncode=result.returncode,
            )
        return {
            "ok": True,
            "returncode": result.returncode,
            "timed_out": result.timed_out,
            "stdout_tail": _tail(result.stdout_tail, EXEC_REPLY_TAIL_BYTES),
            "stderr_tail": _tail(result.stderr_tail, EXEC_REPLY_TAIL_BYTES),
        }

    def _op_finish(self, payload: dict) -> dict:
        failed = bool(payload.get("failed"))
        if failed:
            self._finish_triple = (
                "failed",
                "finish-failed",
                "explicit failed finish accepted: state preserved, locks "
                "release after the durable result",
            )
            self.finished_outcome = "failed"
            return {
                "ok": True,
                "accepted": True,
                "outcome": "finishing",
                "note": "failed finish accepted; state preserved; "
                        "result.json is authoritative — inspect it with the "
                        "result command",
            }
        status = self._git(
            "status", "--porcelain", label="finish-clean-check", read_only=True
        )
        if status.stdout_tail.strip():
            self._finish_triple = (
                "failed",
                "finish-clean-check",
                "working tree is dirty at finish; refusing to declare success "
                "(state preserved)",
            )
            self.finished_outcome = "failed"
            return {"ok": False, "outcome": "failed",
                    "error": self._finish_triple[2]}
        if self.scope == "epic":
            head = self._git(
                "rev-parse", "HEAD", label="finish-epic-head", read_only=True
            ).stdout_tail.decode().strip()
            branch_ok = self._git(
                "rev-parse", "--verify", "HEAD^{commit}", label="finish-epic-verify",
                read_only=True,
            )
            if branch_ok.returncode != 0 or not head:
                self._finish_triple = (
                    "failed",
                    "finish-verify",
                    "epic finish could not verify the branch head commit",
                )
                self.finished_outcome = "failed"
                return {"ok": False, "outcome": "failed",
                        "error": self._finish_triple[2]}
            if self.result is not None:
                self.result["local_main_final"] = None
                self.result["remote_main_final"] = None
                self.result["candidate_sha"] = head
                self.result["publication"] = "local-only"
            self._finish_triple = ("success", "finish", None)
            self.finished_outcome = "success"
            return {"ok": True, "outcome": "success", "head": head}
        local_main = self._git(
            "rev-parse", "refs/heads/main", label="finish-local-main", read_only=True
        ).stdout_tail.decode().strip()
        push = self._git(
            "push", "origin", f"{local_main}:refs/heads/main", label="finish-push",
            check=False,
        )
        remote = self._git(
            "ls-remote", "origin", "refs/heads/main", label="finish-verify",
            read_only=True,
        ).stdout_tail.decode().split()
        remote_main = remote[0] if remote else ""
        classification, detail = classify_publication(
            push.returncode, remote_main, local_main,
            (self.result or {}).get("origin_main_before") or "",
        )
        if classification not in ("verified", "ambiguous-landed"):
            self._finish_triple = (
                "failed",
                "finish-verify",
                f"publication not verified ({classification}): {detail}",
            )
            self.finished_outcome = "failed"
            return {"ok": False, "outcome": "failed",
                    "error": self._finish_triple[2]}
        if self.result is not None:
            self.result["local_main_final"] = local_main
            self.result["remote_main_final"] = remote_main
            self.result["origin_main_after"] = remote_main
            self.result["candidate_sha"] = local_main
            self.result["publication"] = classification
        self._finish_triple = ("success", "finish", None)
        self.finished_outcome = "success"
        return {
            "ok": True,
            "accepted": True,
            "outcome": "finishing",
            "main": local_main,
            "note": "finish accepted and verified; inspect result.json with "
                    "the result command for the authoritative outcome",
        }




def request_reply(
    attempt_dir: str, payload: dict, connect_timeout_s: float,
    reply_timeout_s: float | None,
) -> dict:
    path = read_socket_record(attempt_dir)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(connect_timeout_s)
        sock.connect(str(path))
        sock.settimeout(reply_timeout_s)
        sock.sendall(json.dumps(payload).encode("utf-8") + b"\n")
        line = read_request_line(sock, MAX_REPLY_BYTES)
        reply = json.loads(line)
        if not isinstance(reply, dict):
            raise CoordinatorError("protocol", "reply was not an object")
        return reply
    except FileNotFoundError as exc:
        raise CoordinatorError(
            "connect", f"no coordinator socket at {path}: {exc}"
        ) from exc
    except ConnectionRefusedError as exc:
        raise CoordinatorError(
            "connect", f"coordinator socket refused connection: {exc}"
        ) from exc
    finally:
        sock.close()


def client_exec(args: argparse.Namespace) -> int:
    argv = list(args.argv)
    if argv and argv[0] == "--":
        argv = argv[1:]
    if not argv:
        print("merge-coordinator: exec requires a command after --", file=sys.stderr)
        return EXIT_REFUSAL
    payload: dict = {"op": "exec", "argv": argv}
    if args.cwd:
        payload["cwd"] = args.cwd
    if args.timeout is not None:
        payload["timeout"] = args.timeout
    try:
        reply = request_reply(args.attempt_dir, payload, 5.0, None)
    except CoordinatorError as exc:
        print(f"merge-coordinator: {exc.message}", file=sys.stderr)
        return EXIT_FAILURE
    print(json.dumps(reply, sort_keys=True))
    if not reply.get("ok"):
        return EXIT_FAILURE
    if reply.get("timed_out"):
        return EXIT_EXEC_TIMEOUT
    code = int(reply.get("returncode", 1))
    if code < 0:
        return EXIT_EXEC_KILLED
    return min(code, 255)


def client_finish(args: argparse.Namespace) -> int:
    payload = {"op": "finish"}
    if args.failed:
        payload["failed"] = True
    try:
        reply = request_reply(args.attempt_dir, payload, 5.0, 300.0)
    except CoordinatorError as exc:
        print(f"merge-coordinator: {exc.message}", file=sys.stderr)
        return EXIT_FAILURE
    print(json.dumps(reply, sort_keys=True))
    if not reply.get("ok"):
        return EXIT_FAILURE
    return EXIT_OK


def client_status(args: argparse.Namespace) -> int:
    payload: dict = {"running": False}
    try:
        reply = request_reply(args.attempt_dir, {"op": "status"}, 2.0, 5.0)
        payload = {"running": True, **reply}
    except (CoordinatorError, OSError, ValueError):
        result = read_result(pathlib.Path(args.attempt_dir))
        if result is not None:
            payload["result"] = {
                key: result.get(key)
                for key in ("outcome", "stage", "error", "mode", "scope")
            }
    print(json.dumps(payload, sort_keys=True))
    return EXIT_OK


def client_health(args: argparse.Namespace) -> int:
    try:
        reply = request_reply(args.attempt_dir, {"op": "ping"}, 2.0, 5.0)
        ready = bool(reply.get("ok") and reply.get("held"))
    except (CoordinatorError, OSError, ValueError):
        ready = False
    print(json.dumps({"ready": ready}, sort_keys=True))
    return EXIT_OK if ready else EXIT_FAILURE


def client_result(args: argparse.Namespace) -> int:
    result = read_result(pathlib.Path(args.attempt_dir))
    if result is None:
        print(json.dumps({"result": None}, sort_keys=True))
        print("merge-coordinator: no result.json in attempt dir", file=sys.stderr)
        return EXIT_FAILURE
    print(json.dumps(result, sort_keys=True))
    if result.get("outcome") in ("success", "preempted"):
        return EXIT_OK
    return EXIT_FAILURE


def client_queue_status(args: argparse.Namespace) -> int:
    url = args.redis_url or os.environ.get(ENV_REDIS_URL) or DEFAULT_REDIS_URL
    queue = QueueClient(url)
    try:
        owner = queue.lease_value()
        report: dict = {
            "queue": {
                "owner": owner,
                "owner_state": None,
                "priority": [],
                "regular": [],
                "requests": queue.pending_requests(),
            },
            "note": "priority entries are always admitted ahead of regular "
                    "entries; priority starvation is operator-gated",
        }
        if owner:
            owner_state = queue.membership(owner)
            report["queue"]["owner_state"] = (
                "active" if owner_state in ("active", "lease") else "unknown"
            )
        for queue_class in ("priority", "regular"):
            for token in queue.list_class(queue_class):
                if token == owner:
                    state = report["queue"]["owner_state"]
                else:
                    state = queue.membership(token)
                report["queue"][queue_class].append(
                    {"token": token, "state": state}
                )
    except RedisError as exc:
        print(json.dumps(
            {
                "queue": None,
                "error": "broker-unavailable",
                "detail": _oneline(exc),
            },
            sort_keys=True,
        ))
        return EXIT_FAILURE
    print(json.dumps(report, sort_keys=True))
    return EXIT_OK


def client_preempt(args: argparse.Namespace) -> int:
    attempt_dir = pathlib.Path(args.attempt_dir)
    token_path = attempt_dir / "token"
    report: dict = {"attempt_dir": str(attempt_dir)}
    try:
        token = token_path.read_text(encoding="ascii").strip()
    except OSError as exc:
        report["error"] = (
            f"no token at {attempt_dir}: preempt promotes an existing "
            f"queued attempt; start `land` first ({exc})"
        )
        print(json.dumps(report, sort_keys=True))
        return EXIT_FAILURE
    report["preemptor"] = token
    url = args.redis_url or os.environ.get(ENV_REDIS_URL) or DEFAULT_REDIS_URL
    queue = QueueClient(url)
    try:
        if queue.membership(token) != "queued":
            report["promoted"] = {
                "status": "not-queued",
                "membership": queue.membership(token),
            }
        else:
            report["promoted"] = queue.promote(token)
        holder = queue.lease_value()
        if holder is None:
            report["yield"] = {"status": "no-holder"}
        elif holder == token:
            report["yield"] = {"status": "self"}
        else:
            report["yield"] = {"status": queue.request_yield(
                holder,
                token,
                request_id=secrets.token_hex(8),
                reason=args.reason,
                issued_at=now_utc(),
            )}
    except RedisError as exc:
        report["error"] = f"broker-unavailable: {_oneline(exc)}"
        print(json.dumps(report, sort_keys=True))
        return EXIT_FAILURE
    print(json.dumps(report, sort_keys=True))
    return EXIT_OK




def _positive_float(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"{raw!r} is not a number") from exc
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError(
            f"{raw!r} must be a finite positive number"
        )
    return value


def _positive_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"{raw!r} is not an integer") from exc
    if value <= 0:
        raise argparse.ArgumentTypeError(f"{raw!r} must be a positive integer")
    return value


class _AcquireTimeoutAction(argparse.Action):

    def __call__(self, parser, namespace, values, option_string=None):
        value = values if isinstance(values, (int, float)) \
            else _positive_float(values)
        namespace.acquire_timeout = value
        namespace.acquire_timeout_explicit = True


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="merge-coordinator",
        description="Local flock + Redis lease coordinator for squash merges "
        "to main and supervised release runs",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p: argparse.ArgumentParser, redis: bool = False) -> None:
        p.add_argument("--attempt-dir", required=True,
                       help="unique per-attempt directory (must not exist)")
        if redis:
            p.add_argument("--redis-url", default=None,
                           help=f"Redis URL (default ${ENV_REDIS_URL} or "
                                f"{DEFAULT_REDIS_URL})")
            p.add_argument("--acquire-timeout", type=_positive_float,
                           default=DEFAULT_ACQUIRE_TIMEOUT_S,
                           action=_AcquireTimeoutAction,
                           help="seconds to wait for locks before giving up "
                                "(default one full day; an explicit value "
                                "also bounds the queued head's local-flock "
                                "wait, which is otherwise unbounded while "
                                "the head stays alive)")
            p.set_defaults(acquire_timeout_explicit=False)
            p.add_argument("--lease-ttl-ms", type=_positive_int,
                           default=DEFAULT_LEASE_TTL_MS,
                           help="lease TTL in milliseconds")

    def add_queue_flags(p: argparse.ArgumentParser) -> None:
        p.add_argument("--priority", action="store_true",
                       help="operator-gated priority class: always next in "
                            "line; requires --reason")
        p.add_argument("--reason", default=None,
                       help="why this attempt may jump the line "
                            "(required with --priority)")
        p.add_argument("--redeem", default=None, metavar="NONCE",
                       help="consume a single-use redemption entitlement "
                            "minted by a preempted attempt at its "
                            "pre-squash yield")
        p.add_argument("--redeem-for", default=None, metavar="ORIG_TOKEN",
                       help="original attempt token the nonce is bound to "
                            "(required with --redeem)")
        p.add_argument("--queue-wait", type=_positive_float, default=None,
                       help="seconds to wait for queue eligibility before "
                            "giving up (default: unbounded until signaled)")
        p.add_argument("--holder-class", choices=HOLDER_CLASSES,
                       default="merge",
                       help="declared holder class; release/diagnostic "
                            "holders are never preemptable")

    land = sub.add_parser("land", help="automatic squash-merge to a checkout")
    land.add_argument("--target", required=True,
                      help="target checkout root (primary checkout for main scope)")
    land.add_argument("--branch", required=True, help="source work branch")
    land.add_argument("--message-file", required=True,
                      help="file with the integration commit message")
    land.add_argument("--scope", choices=("main", "epic"), default="main")
    add_common(land, redis=True)
    add_queue_flags(land)

    serve = sub.add_parser("serve", help="interactive supervised release holder")
    serve.add_argument("--target", required=True, help="primary checkout root")
    serve.add_argument("--scope", choices=("main", "epic"), default="main",
                       help="main: broker lease + remote publication; epic: "
                            "local-only supervision on an epic branch")
    serve.add_argument("--recover-from", default=None, metavar="PRIOR_ATTEMPT_DIR",
                       help="operator-authorized recovery: verify the prior "
                            "attempt is terminal on this target, then serve "
                            "supervision while preserving its dirty tree (no "
                            "initial clean check, fetch, or ff-only sync); "
                            "bypasses the merge queue")
    serve.add_argument("--branch", default=None,
                       help="source work branch recorded in the lease token "
                            "as <branch>@<machine>-<random> so a Redis GET "
                            "on the lease key identifies this holder; "
                            "informational only, never validated")
    add_common(serve, redis=True)
    add_queue_flags(serve)

    ex = sub.add_parser("exec", help="run one supervised command under the lease")
    ex.add_argument("--cwd", default=None,
                    help="relative working directory inside the target")
    ex.add_argument("--timeout", type=_positive_float, default=None,
                    help="per-command timeout in seconds")
    ex.add_argument("argv", nargs=argparse.REMAINDER,
                    help="command after --, e.g. -- just test")
    add_common(ex)

    fin = sub.add_parser("finish", help="verify published main and unlock")
    fin.add_argument("--failed", action="store_true",
                     help="explicit failed finish: preserve state, unlock")
    add_common(fin)

    status = sub.add_parser("status", help="read-only holder/result status")
    add_common(status)
    health = sub.add_parser("health", help="exit 0 iff the holder holds the lease")
    add_common(health)
    result = sub.add_parser("result", help="print the durable attempt result")
    add_common(result)
    qstatus = sub.add_parser(
        "queue-status",
        help="inspect the merge queue: lease owner, both class lists in "
             "order with liveness labels, pending yield requests",
    )
    qstatus.add_argument("--redis-url", default=None,
                         help=f"Redis URL (default ${ENV_REDIS_URL} or "
                              f"{DEFAULT_REDIS_URL})")
    preempt = sub.add_parser(
        "preempt",
        help="promote one of your own live queued attempts to the priority "
             "tail and ask the current holder to yield at its next "
             "checkpoint (cooperative; never interrupts a running merge)",
    )
    preempt.add_argument("--attempt-dir", required=True,
                         help="the caller's own queued attempt directory "
                              "(its token identifies the promotion target)")
    preempt.add_argument("--reason", required=True,
                         help="why the current holder should stand aside")
    preempt.add_argument("--redis-url", default=None,
                         help=f"Redis URL (default ${ENV_REDIS_URL} or "
                              f"{DEFAULT_REDIS_URL})")
    return parser


def dispatch(args: argparse.Namespace) -> int:
    if args.command == "land":
        raise CoordinatorError(
            "land-unavailable",
            "the land fast-lane is disabled in this repository: its "
            "hardcoded `direnv exec . git commit` pipeline relies on the "
            "upstream hook/just integration gate, which this repository "
            "does not ship or validate, so a land could publish an "
            "ungated commit to its target. Use the agent-driven serve "
            "holder (serve + exec + finish) instead; see "
            ".polytoken/skills/merge-lock",
        )
    if args.command in ("land", "serve"):
        if args.scope == "epic" and args.redis_url:
            raise CoordinatorError(
                "preflight", "--redis-url is meaningless with --scope epic"
            )
        if args.scope == "epic":
            epic_flags = []
            if getattr(args, "priority", False):
                epic_flags.append("--priority")
            if getattr(args, "reason", None):
                epic_flags.append("--reason")
            if getattr(args, "redeem", None):
                epic_flags.append("--redeem")
            if getattr(args, "redeem_for", None):
                epic_flags.append("--redeem-for")
            if getattr(args, "queue_wait", None) is not None:
                epic_flags.append("--queue-wait")
            if getattr(args, "holder_class", "merge") != "merge":
                epic_flags.append("--holder-class")
            if epic_flags:
                raise CoordinatorError(
                    "preflight",
                    f"{', '.join(epic_flags)} is meaningless with --scope "
                    "epic: epic integration is local-only and never queues",
                )
        if getattr(args, "priority", False) and not getattr(args, "reason", None):
            raise CoordinatorError(
                "preflight",
                "--priority requires --reason: priority jumps every queued "
                "contender and is operator-gated",
            )
        if getattr(args, "redeem", None) and getattr(args, "priority", False):
            raise CoordinatorError(
                "preflight",
                "--redeem and --priority are mutually exclusive: a redeemed "
                "retry is placed at the regular-queue head by its "
                "entitlement; request operator-gated priority in a fresh "
                "attempt instead",
            )
        if getattr(args, "redeem", None) and not getattr(args, "redeem_for", None):
            raise CoordinatorError(
                "preflight",
                "--redeem requires --redeem-for <original-attempt-token>: "
                "the entitlement is lineage-bound",
            )
    if args.command == "land":
        return LandRunner(args)._run_guarded()
    if args.command == "serve":
        return ServeRunner(args)._run_guarded()
    if args.command == "exec":
        return client_exec(args)
    if args.command == "finish":
        return client_finish(args)
    if args.command == "status":
        return client_status(args)
    if args.command == "health":
        return client_health(args)
    if args.command == "result":
        return client_result(args)
    if args.command == "queue-status":
        return client_queue_status(args)
    if args.command == "preempt":
        return client_preempt(args)
    raise CoordinatorError("cli", f"unknown command {args.command!r}")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return dispatch(args)
    except CoordinatorError as exc:
        if exc.stage == "attempt-dir":
            emit_marker(attempt=args.attempt_dir, outcome="refused",
                        stage=exc.stage, error=exc.message)
            print(f"merge-coordinator: {exc.message}", file=sys.stderr)
            return EXIT_OK
        print(f"merge-coordinator: {exc.message}", file=sys.stderr)
        return EXIT_REFUSAL
    except KeyboardInterrupt:
        return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
