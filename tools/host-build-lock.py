#!/usr/bin/env python3

import fcntl
import hashlib
import json
import os
import pathlib
import select
import shlex
import socket
import struct
import subprocess
import sys
import threading
import time

LOCK_NAME = "polytoken-build-test.lock"
GUARD_ENV = "POLYTOKEN_HOST_BUILD_LOCK"
PATH_ENV = "POLYTOKEN_HOST_BUILD_LOCK_PATH"
LOCK_CTX_ENV = "POLYTOKEN_HOST_BUILD_LOCK_LOCK"
OWNER_CTX_ENV = "POLYTOKEN_HOST_BUILD_LOCK_OWNER"
SERVER_CTX_ENV = "POLYTOKEN_HOST_BUILD_LOCK_SERVER"
SO_PEERCRED = getattr(socket, "SO_PEERCRED", 17)
PEERCRED_STRUCT = struct.calcsize("3i")
SERVER_TIMEOUT_SECONDS = 2.0
READY_TIMEOUT_SECONDS = 60.0
WAIT_LINE_INTERVAL_SECONDS = 60.0
RECORD_SUFFIX = ".holder.json"
MERGE_PENDING_SUFFIX = ".merge-pending.d"
TEST_PAUSE_FIFO_ENV = "POLYTOKEN_HOST_BUILD_LOCK_TEST_PAUSE_FIFO"
HOLD_POLL_SECONDS = 0.25
ORPHANED_LINE = "host-build-lock: the hold that admitted this tree is gone; refusing to run"
PROC_ROOT = pathlib.Path("/proc")

SCRUBBED_GIT_VARS = [
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_COMMON_DIR",
    "GIT_INDEX_VERSION",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
    "GIT_SUPER_PREFIX",
]



def git_env():
    env = dict(os.environ)
    for name in SCRUBBED_GIT_VARS:
        env.pop(name, None)
    return env


def git_out(*args):
    result = subprocess.run(
        ["git", *args],
        env=git_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if result.returncode != 0:
        return None
    return result.stdout


def current_attempt():
    pid = os.getpid()
    seen = set()
    while pid > 0 and pid not in seen:
        seen.add(pid)
        try:
            with open(PROC_ROOT / str(pid) / "stat", "rb") as handle:
                stat = handle.read().decode("utf-8", "replace")
        except OSError:
            return None
        open_paren = stat.find("(")
        close_paren = stat.rfind(")")
        if open_paren < 0 or close_paren < 0:
            return None
        comm = stat[open_paren + 1 : close_paren]
        fields = stat[close_paren + 2 :].split()
        if len(fields) < 20:
            return None
        if comm == "git":
            try:
                return {"pid": pid, "starttime": int(fields[19])}
            except ValueError:
                return None
        try:
            pid = int(fields[1])
        except ValueError:
            return None
        if pid <= 1:
            return None
    return None



def proc_available():
    try:
        with open(PROC_ROOT / "self" / "stat", "rb"):
            pass
    except OSError:
        return False
    return True


def proc_stat(pid):
    with open(PROC_ROOT / str(pid) / "stat", "rb") as handle:
        stat = handle.read().decode("utf-8", "replace")
    return stat[stat.rfind(")") + 2 :].split()


def proc_starttime(pid):
    fields = proc_stat(pid)
    if len(fields) < 20:
        raise OSError(f"/proc/{pid}/stat is too short")
    return int(fields[19])


def proc_state(pid):
    fields = proc_stat(pid)
    if not fields:
        raise OSError(f"/proc/{pid}/stat is too short")
    return fields[0]


def process_identity_gone(pid, start):
    try:
        return proc_state(pid) == "Z" or proc_starttime(pid) != start
    except OSError:
        return True



def resolve_lock_path():
    override = os.environ.get(PATH_ENV)
    if override:
        if not pathlib.Path(override).is_absolute():
            fail(
                "host-build-lock: POLYTOKEN_HOST_BUILD_LOCK_PATH must be absolute so every "
                f"process names one lock file, got {override!r}"
            )
        return pathlib.Path(override)
    common = git_out("rev-parse", "--path-format=absolute", "--git-common-dir")
    if common is None or not common.strip():
        fail("host-build-lock: cannot resolve the git common directory for the lock path")
    return pathlib.Path(common.strip()) / LOCK_NAME


def lock_hash(lock):
    return hashlib.sha256(str(lock).encode("utf-8")).hexdigest()[:16]


def server_name(hash_value, pid):
    return f"polytoken-host-build-lock-{hash_value}-{pid}"


def abstract_address(name):
    return b"\0" + name.encode("utf-8")


def resolve_owner(owner_pid):
    if owner_pid is not None:
        try:
            start = proc_starttime(owner_pid)
        except OSError as error:
            fail(f"host-build-lock: owner pid {owner_pid} has no readable /proc stat: {error}")
        return f"pid:{owner_pid}:{start}", "keeper", (owner_pid, start)
    attempt = current_attempt()
    if attempt is not None:
        owner = f"commit:{attempt['pid']}:{attempt['starttime']}"
        return owner, "keeper", (attempt["pid"], attempt["starttime"])
    pid = os.getpid()
    return f"self:{pid}:{proc_starttime(pid)}", "self", None



def record_path(lock):
    return lock.with_name(lock.name + RECORD_SUFFIX)


def read_record(lock):
    try:
        raw = record_path(lock).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    try:
        record = json.loads(raw)
    except ValueError:
        return None
    return record if isinstance(record, dict) else None


def write_record(lock, fields):
    path = record_path(lock)
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    tmp.write_text(json.dumps(fields, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def remove_record(lock):
    try:
        record_path(lock).unlink()
    except FileNotFoundError:
        pass



class Server:

    def __init__(self, name, owner, hash_value, fd):
        self.name = name
        self.owner = owner
        self.hash_value = hash_value
        self.fd = fd
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(abstract_address(name))
        self.sock.listen(16)
        self.sock.settimeout(0.25)
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._loop, daemon=True)

    def start(self):
        self.thread.start()

    def stop(self):
        self._stop.set()
        self.thread.join(timeout=2.0)
        try:
            self.sock.close()
        except OSError:
            pass

    def _loop(self):
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self._serve(conn)

    def _serve(self, conn):
        try:
            conn.settimeout(SERVER_TIMEOUT_SECONDS)
            creds = conn.getsockopt(socket.SOL_SOCKET, SO_PEERCRED, PEERCRED_STRUCT)
            _pid, uid, _gid = struct.unpack("3i", creds)
            if uid != os.geteuid():
                return
            line = read_line(conn)
            if line is None:
                return
            try:
                claim = json.loads(line)
            except ValueError:
                return
            if not isinstance(claim, dict):
                return
            if claim.get("owner") != self.owner or claim.get("lock") != self.hash_value:
                return
            socket.send_fds(conn, [b"ok"], [self.fd])
        except OSError:
            return
        except Exception as error:
            print(f"host-build-lock: request could not be served: {error!r}", file=sys.stderr, flush=True)
            return
        finally:
            try:
                conn.close()
            except OSError:
                pass


def read_line(conn, cap=512):
    chunks = bytearray()
    while True:
        byte = conn.recv(1)
        if not byte:
            return None
        if byte == b"\n":
            return bytes(chunks).decode("utf-8", "replace")
        chunks += byte
        if len(chunks) > cap:
            return None



def validate_descriptor(fd, lock):
    try:
        target = os.stat(lock)
        opened = os.fstat(fd)
        if (opened.st_dev, opened.st_ino) != (target.st_dev, target.st_ino):
            return False
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def request_descriptor_outcome(server, owner, hash_value, lock):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(SERVER_TIMEOUT_SECONDS)
        try:
            sock.connect(abstract_address(server))
        except ConnectionRefusedError:
            return None, "refused"
        except socket.timeout:
            return None, "timeout"
        creds = sock.getsockopt(socket.SOL_SOCKET, SO_PEERCRED, PEERCRED_STRUCT)
        _pid, uid, _gid = struct.unpack("3i", creds)
        if uid != os.geteuid():
            return None, "rejected"
        claim = json.dumps({"owner": owner, "lock": hash_value}) + "\n"
        sock.sendall(claim.encode("utf-8"))
        data, fds, _flags, _addr = socket.recv_fds(sock, 64, 2)
    except socket.timeout:
        return None, "timeout"
    except (OSError, ValueError):
        return None, "rejected"
    finally:
        try:
            sock.close()
        except OSError:
            pass
    if data != b"ok" or len(fds) != 1:
        for fd in fds:
            close_quietly(fd)
        return None, "rejected"
    fd = fds[0]
    if not validate_descriptor(fd, lock):
        close_quietly(fd)
        return None, "rejected"
    return fd, "served"


def request_descriptor(server, owner, hash_value, lock):
    return request_descriptor_outcome(server, owner, hash_value, lock)[0]



def try_lock(lock):
    try:
        fd = os.open(str(lock), os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    except OSError as error:
        fail(f"host-build-lock: cannot open the lock file {lock}: {error}")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def waiting_line(record):
    owner = "unknown"
    cwd = "unknown"
    since = "unknown"
    detail = ""
    if record:
        owner = str(record.get("owner") or "unknown")
        cwd = str(record.get("cwd") or "unknown")
        since = str(record.get("since") or "unknown")
        if record.get("command"):
            detail = f" ({record['command']})"
    return f"host-build-lock: waiting for {owner} in {cwd} since {since}{detail}"



def merge_pending_dir(lock):
    return lock.with_name(lock.name + MERGE_PENDING_SUFFIX)


def merge_marker_path(lock, pid, start):
    return merge_pending_dir(lock) / f"{pid}-{start}"


def marker_creator(path):
    try:
        pid, start = (int(part) for part in pathlib.Path(path).name.rsplit("-", 1))
    except ValueError:
        return None
    return pid, start


def merge_pending(lock):
    try:
        entries = list(os.scandir(merge_pending_dir(lock)))
    except OSError:
        return None
    pending = None
    for entry in entries:
        creator = marker_creator(entry.path)
        if creator is not None and not process_identity_gone(*creator):
            pending = creator[0]
        else:
            try:
                os.unlink(entry.path)
            except OSError:
                pass
    return pending


def write_merge_marker(lock, pid, start):
    path = merge_marker_path(lock, pid, start)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"pid": pid, "start": start, "since": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())}) + "\n",
        encoding="utf-8",
    )
    return path


def remove_merge_marker(lock, pid, start):
    try:
        merge_marker_path(lock, pid, start).unlink()
    except OSError:
        pass


_SEAM_PASSED = False


def pause_at_test_seam():
    global _SEAM_PASSED
    fifo = os.environ.get(TEST_PAUSE_FIFO_ENV)
    if fifo and not _SEAM_PASSED:
        _SEAM_PASSED = True
        with open(fifo, "r", encoding="utf-8") as handle:
            handle.readline()


def holder_record_gone(record):
    if not record:
        return True
    try:
        pid = int(record["holder_pid"])
        start = int(record["holder_start"])
    except (KeyError, TypeError, ValueError):
        return True
    return process_identity_gone(pid, start)


def acquire(lock, claim, hash_value):
    endpoint = os.environ.get(SERVER_CTX_ENV)
    inherited_lock = os.environ.get(LOCK_CTX_ENV)
    if inherited_lock != str(lock) or not endpoint:
        endpoint = None
    printed_at = None
    while True:
        pending = merge_pending(lock)
        pause_at_test_seam()
        fd = None if pending is not None else try_lock(lock)
        if fd is not None:
            pending = merge_pending(lock)
            if pending is not None:
                close_quietly(fd)
                fd = None
            else:
                return fd, True
        endpoint_outcome = None
        if endpoint is not None:
            fd, endpoint_outcome = request_descriptor_outcome(endpoint, claim, hash_value, lock)
        record = read_record(lock)
        if fd is None and record and record.get("owner") == claim:
            record_server = record.get("server")
            if record_server:
                fd = request_descriptor(str(record_server), claim, hash_value, lock)
        if fd is not None:
            return fd, False
        if endpoint is not None and endpoint_outcome == "refused" and holder_record_gone(record):
            fail(ORPHANED_LINE)
        now = time.monotonic()
        if printed_at is None or now - printed_at >= WAIT_LINE_INTERVAL_SECONDS:
            if pending is not None:
                print(f"host-build-lock: merge pending ({pending}); waiting", file=sys.stderr, flush=True)
            else:
                print(waiting_line(record), file=sys.stderr, flush=True)
            printed_at = now
        time.sleep(1.0)



def cmd_keep(args):
    fd = args.fd
    owner = args.owner
    owner_pid = args.owner_pid
    owner_start = args.owner_start
    lock = pathlib.Path(args.lock)
    ready = args.ready
    pidfd = None
    try:
        pidfd = os.pidfd_open(owner_pid)
    except (AttributeError, OSError):
        pidfd = None
    try:
        start = proc_starttime(owner_pid)
    except OSError:
        close_quietly(fd)
        close_quietly(pidfd)
        sys.exit(2)
    if start != owner_start:
        close_quietly(fd)
        close_quietly(pidfd)
        sys.exit(2)
    hash_value = lock_hash(lock)
    name = server_name(hash_value, os.getpid())
    server = Server(name, owner, hash_value, fd)
    server.start()
    write_record(
        lock,
        {
            "owner": owner,
            "holder_pid": os.getpid(),
            "holder_start": proc_starttime(os.getpid()),
            "server": name,
            "cwd": os.getcwd(),
            "command": "",
            "since": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
        },
    )
    try:
        os.write(ready, b"x")
    except OSError:
        pass
    close_quietly(ready)
    try:
        if pidfd is not None:
            poller = select.poll()
            poller.register(pidfd, select.POLLIN)
            while not poller.poll():
                pass
        else:
            while True:
                try:
                    exited = proc_state(owner_pid) == "Z" or proc_starttime(owner_pid) != owner_start
                except OSError:
                    break
                if exited:
                    break
                time.sleep(1.0)
    finally:
        server.stop()
        remove_record(lock)
        close_quietly(fd)
        close_quietly(pidfd)
    sys.exit(0)



def send_frame(sock, frame, fds=()):
    data = json.dumps(frame).encode("utf-8") + b"\n"
    if fds:
        socket.send_fds(sock, [data], list(fds))
    else:
        sock.sendall(data)


def hold_should_end(stop_read, pidfd, owner_pid, owner_start, timeout_s):
    if pidfd is None and timeout_s is None:
        timeout_s = HOLD_POLL_SECONDS
    poller = select.poll()
    poller.register(stop_read, select.POLLIN)
    if pidfd is not None:
        poller.register(pidfd, select.POLLIN)
    watched = (select.POLLIN | select.POLLHUP | select.POLLERR)
    events = poller.poll(-1 if timeout_s is None else int(timeout_s * 1000))
    if any(mask & watched for _fd, mask in events):
        return True
    return pidfd is None and process_identity_gone(owner_pid, owner_start)


def open_pidfd(pid):
    try:
        return os.pidfd_open(pid)
    except AttributeError:
        pass
    except OSError:
        return None
    return libc_pidfd_open(pid)


def libc_pidfd_open(pid):
    # Some CPython builds (for example the Clang-built uv-managed 3.14) ship
    # without os.pidfd_open; glibc exposes the same syscall directly.
    try:
        import ctypes

        pidfd_open = ctypes.CDLL(None, use_errno=True).pidfd_open
    except (OSError, AttributeError):
        return None
    pidfd_open.restype = ctypes.c_int
    pidfd_open.argtypes = [ctypes.c_int, ctypes.c_uint]
    descriptor = pidfd_open(pid, 0)
    if descriptor < 0:
        return None
    return descriptor


def cmd_hold(args):
    if not proc_available():
        sys.exit(3)
    lock = pathlib.Path(args.lock)
    owner = f"pid:{args.owner_pid}:{args.owner_start}"
    ready = socket.socket(fileno=args.ready)
    ready.settimeout(None)
    stop_read, pidfd = args.stop, None
    server = None
    fd = None
    wrote_record = False
    try:
        if process_identity_gone(args.owner_pid, args.owner_start):
            sys.exit(1)
        pidfd = open_pidfd(args.owner_pid)
        announced = False
        while True:
            fd = try_lock(lock)
            if fd is not None:
                break
            if not announced:
                send_frame(ready, {"state": "waiting"})
                announced = True
            if hold_should_end(stop_read, pidfd, args.owner_pid, args.owner_start, HOLD_POLL_SECONDS):
                sys.exit(0)
        hash_value = lock_hash(lock)
        name = server_name(hash_value, os.getpid())
        server = Server(name, owner, hash_value, fd)
        server.start()
        write_record(
            lock,
            {
                "owner": owner,
                "holder_pid": os.getpid(),
                "holder_start": proc_starttime(os.getpid()),
                "server": name,
                "cwd": os.getcwd(),
                "command": args.label,
                "since": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
            },
        )
        wrote_record = True
        send_frame(ready, {"state": "held", "owner": owner, "server": name}, [fd])
        while not hold_should_end(stop_read, pidfd, args.owner_pid, args.owner_start, None):
            pass
        sys.exit(0)
    except Exception as error:
        print(f"host-build-lock: hold failed: {error!r}", file=sys.stderr, flush=True)
        sys.exit(1)
    finally:
        if server is not None:
            server.stop()
        if wrote_record:
            remove_record(lock)
        close_quietly(fd)
        close_quietly(pidfd)
        close_quietly(stop_read)
        try:
            ready.close()
        except OSError:
            pass


def close_quietly(target):
    if target is None:
        return
    try:
        os.close(target)
    except (OSError, TypeError):
        pass



def guard_enabled():
    return os.environ.get(GUARD_ENV, "1") != "0"


def cmd_run(args):
    command = args.command
    if not guard_enabled():
        os.execvp(command[0], command)
    if not proc_available():
        if GUARD_ENV in os.environ:
            print("host-build-lock: no /proc on this host; running unguarded", file=sys.stderr, flush=True)
        os.execvp(command[0], command)

    lock = resolve_lock_path()
    hash_value = lock_hash(lock)
    owner, mode, keeper_target = resolve_owner(args.owner_pid)

    inherited_lock = os.environ.get(LOCK_CTX_ENV)
    inherited_server = os.environ.get(SERVER_CTX_ENV)
    if inherited_lock == str(lock) and inherited_server and os.environ.get(OWNER_CTX_ENV):
        claim = os.environ[OWNER_CTX_ENV]
        endpoint = inherited_server
    else:
        claim = owner
        endpoint = None
        os.environ.pop(SERVER_CTX_ENV, None)
        os.environ.pop(OWNER_CTX_ENV, None)
        os.environ.pop(LOCK_CTX_ENV, None)

    fd = None
    if endpoint is not None:
        fd = request_descriptor(endpoint, claim, hash_value, lock)
    if fd is None:
        record = read_record(lock)
        if record and record.get("owner") == claim and record.get("server"):
            fd = request_descriptor(str(record["server"]), claim, hash_value, lock)
    if fd is None:
        fd, acquired_here = acquire(lock, claim, hash_value)
    else:
        acquired_here = False

    wrote_record = False
    if acquired_here and mode == "keeper":
        keeper_pid, keeper_start = keeper_target
        ready_read, ready_write = os.pipe()
        os.set_inheritable(ready_write, True)
        try:
            keeper = subprocess.Popen(
                [
                    sys.executable,
                    str(pathlib.Path(__file__).resolve()),
                    "keep",
                    "--fd",
                    str(fd),
                    "--owner",
                    claim,
                    "--owner-pid",
                    str(keeper_pid),
                    "--owner-start",
                    str(keeper_start),
                    "--lock",
                    str(lock),
                    "--ready",
                    str(ready_write),
                ],
                pass_fds=(fd, ready_write),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
            )
        except OSError:
            close_quietly(ready_write)
            close_quietly(ready_read)
            os.close(fd)
            print("host-build-lock: cannot spawn the keeper; refusing to run unguarded", file=sys.stderr, flush=True)
            sys.exit(1)
        os.close(ready_write)
        admitted = False
        deadline = time.monotonic() + READY_TIMEOUT_SECONDS
        remaining = deadline - time.monotonic()
        if remaining > 0:
            readable, _, _ = select.select([ready_read], [], [], remaining)
            if readable:
                data = os.read(ready_read, 1)
                admitted = data == b"x"
        close_quietly(ready_read)
        if keeper.poll() is not None or not admitted:
            os.close(fd)
            print("host-build-lock: the keeper exited before signalling ready", file=sys.stderr, flush=True)
            sys.exit(1)
    elif acquired_here and mode == "self":
        write_record(
            lock,
            {
                "owner": claim,
                "holder_pid": os.getpid(),
                "holder_start": proc_starttime(os.getpid()),
                "server": server_name(hash_value, os.getpid()),
                "cwd": os.getcwd(),
                "command": shlex.join(command),
                "since": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
            },
        )
        wrote_record = True

    name = server_name(hash_value, os.getpid())
    server = Server(name, claim, hash_value, fd)
    server.start()
    env = dict(os.environ)
    env[LOCK_CTX_ENV] = str(lock)
    env[OWNER_CTX_ENV] = claim
    env[SERVER_CTX_ENV] = name
    status = 1
    try:
        try:
            result = subprocess.run(command, close_fds=True, env=env)
            status = result.returncode
            if status < 0:
                status = 128 - status
        except KeyboardInterrupt:
            status = 130
        except OSError as error:
            print(f"host-build-lock: cannot run {command[0]}: {error}", file=sys.stderr, flush=True)
            status = 127
    finally:
        server.stop()
        if wrote_record:
            remove_record(lock)
        try:
            os.close(fd)
        except OSError:
            pass
    sys.exit(status)


def fail(message):
    print(message, file=sys.stderr, flush=True)
    sys.exit(2)



def parse_run(argv):
    owner_pid = None
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "--owner-pid":
            if index + 1 >= len(argv):
                fail("usage: host-build-lock.py run [--owner-pid PID] -- COMMAND [ARGS...]")
            owner_pid = parse_int(argv[index + 1], "--owner-pid")
            index += 2
        elif arg.startswith("--owner-pid="):
            owner_pid = parse_int(arg.split("=", 1)[1], "--owner-pid")
            index += 1
        elif arg == "--":
            index += 1
            break
        else:
            fail("usage: host-build-lock.py run [--owner-pid PID] -- COMMAND [ARGS...]")
    command = argv[index:]
    if not command:
        fail("usage: host-build-lock.py run [--owner-pid PID] -- COMMAND [ARGS...]")
    return owner_pid, command


def parse_int(text, flag):
    try:
        return int(text)
    except ValueError:
        fail(f"host-build-lock: {flag} needs an integer, got {text!r}")


def parse_flags(argv, spec, subcommand):
    usage = f"host-build-lock: {subcommand} needs " + " ".join(sorted(spec))
    parsed = {}
    index = 0
    while index < len(argv):
        arg = argv[index]
        entry = spec.get(arg)
        if entry is None or index + 1 >= len(argv) or entry[0] in parsed:
            fail(usage)
        key, integer = entry
        parsed[key] = parse_int(argv[index + 1], arg) if integer else argv[index + 1]
        index += 2
    missing = [flag for flag, (key, _integer) in spec.items() if key not in parsed]
    if missing:
        fail(f"host-build-lock: {subcommand} is missing {' '.join(sorted(missing))}")
    return parsed


def parse_keep(argv):
    return parse_flags(
        argv,
        {
            "--fd": ("fd", True),
            "--owner": ("owner", False),
            "--owner-pid": ("owner_pid", True),
            "--owner-start": ("owner_start", True),
            "--lock": ("lock", False),
            "--ready": ("ready", True),
        },
        "keep",
    )


def parse_hold(argv):
    return parse_flags(
        argv,
        {
            "--lock": ("lock", False),
            "--owner-pid": ("owner_pid", True),
            "--owner-start": ("owner_start", True),
            "--ready": ("ready", True),
            "--stop": ("stop", True),
            "--label": ("label", False),
        },
        "hold",
    )


def main(argv):
    usage = (
        "usage: host-build-lock.py run [--owner-pid PID] -- COMMAND [ARGS...] | lock-path"
        " | keep --fd N ... | hold --lock PATH ..."
    )
    if not argv:
        fail(usage)
    subcommand = argv[0]
    if subcommand == "run":
        owner_pid, command = parse_run(argv[1:])
        cmd_run(type("RunArgs", (), {"owner_pid": owner_pid, "command": command})())
    elif subcommand == "lock-path":
        print(resolve_lock_path())
    elif subcommand == "keep":
        cmd_keep(type("KeepArgs", (), parse_keep(argv[1:]))())
    elif subcommand == "hold":
        cmd_hold(type("HoldArgs", (), parse_hold(argv[1:]))())
    else:
        fail(f"host-build-lock: unknown subcommand {subcommand!r}")


if __name__ == "__main__":
    main(sys.argv[1:])
