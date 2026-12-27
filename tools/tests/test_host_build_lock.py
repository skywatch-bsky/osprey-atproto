
import array
import fcntl
import importlib.util
import json
import os
import pathlib
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[2]
HELPER = ROOT / "tools" / "host-build-lock.py"
GUARD_ENV = "POLYTOKEN_HOST_BUILD_LOCK"
PATH_ENV = "POLYTOKEN_HOST_BUILD_LOCK_PATH"
DEADLINE_SECONDS = 60
LOCK_CTX_ENV = "POLYTOKEN_HOST_BUILD_LOCK_LOCK"
OWNER_CTX_ENV = "POLYTOKEN_HOST_BUILD_LOCK_OWNER"
SERVER_CTX_ENV = "POLYTOKEN_HOST_BUILD_LOCK_SERVER"
SEAM_ENV = "POLYTOKEN_HOST_BUILD_LOCK_TEST_PAUSE_FIFO"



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

DEAD_SERVER = "polytoken-host-build-lock-" + "0" * 16 + "-999999"
HAVE_PROC = os.path.exists("/proc/self/stat")
PROC_REQUIRED = unittest.skipUnless(HAVE_PROC, "the host build lock needs /proc")
LINUX_REQUIRED = unittest.skipUnless(sys.platform.startswith("linux"), "abstract Unix sockets are Linux-only")



WAITER = """#!/usr/bin/env bash
set -u
printf '%s\\n' "$$" >"$WAITER_PID_FILE"
for _ in $(seq 1 1200); do
  [[ -e "$WAITER_RELEASE_FILE" ]] && exit 0
  sleep 0.05
done
exit 3
"""


HOOK_LOGGER = """#!/usr/bin/env bash
set -u
printf 'cmd%s owner=%s lock=%s server=%s\\n' "$1" \\
  "${POLYTOKEN_HOST_BUILD_LOCK_OWNER:-}" \\
  "${POLYTOKEN_HOST_BUILD_LOCK_LOCK:-}" \\
  "${POLYTOKEN_HOST_BUILD_LOCK_SERVER:-}"
"""


def starttime(pid):
    with open(f"/proc/{pid}/stat", "rb") as handle:
        text = handle.read().decode("utf-8", "replace")
    return int(text[text.rfind(")") + 2 :].split()[19])


def gone(pid, start):
    try:
        with open(f"/proc/{pid}/stat", "rb") as handle:
            text = handle.read().decode("utf-8", "replace")
    except OSError:
        return True
    fields = text[text.rfind(")") + 2 :].split()
    return fields[0] == "Z" or int(fields[19]) != start


def alive(pid, start):
    return not gone(pid, start)


def lock_descriptors(pid, lock):
    identity = (os.stat(lock).st_dev, os.stat(lock).st_ino)
    found = []
    for entry in os.listdir(f"/proc/{pid}/fd"):
        try:
            info = os.stat(f"/proc/{pid}/fd/{entry}")
        except OSError:
            continue
        if (info.st_dev, info.st_ino) == identity:
            found.append(entry)
    return found


def probe(lock):
    try:
        fd = os.open(str(lock), os.O_RDWR)
    except FileNotFoundError:
        return "free"
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return "free"
    except OSError:
        return "held"
    finally:
        os.close(fd)


def wait_until(predicate, message, timeout=DEADLINE_SECONDS):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError(f"{message} (not observed within {timeout}s)")


def read_log(path):
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return ""


def load_helper():
    return load_module("host_build_lock_under_test", HELPER)


def load_coordinator():
    return load_module("merge_coordinator_under_test", ROOT / "tools" / "merge-coordinator.py")


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous
    return module


def read_frame(sock):
    buffered = b""
    poller = select.poll()
    poller.register(sock, select.POLLIN)
    while b"\n" not in buffered:
        if not poller.poll(DEADLINE_SECONDS * 1000):
            raise AssertionError(f"no complete frame arrived (buffered {buffered!r})")
        data, ancillary, flags, _address = sock.recvmsg(65536, socket.CMSG_SPACE(4 * 64))
        if not data and not ancillary:
            raise AssertionError(f"the channel closed mid-frame (buffered {buffered!r})")
        buffered += data
    line = buffered.split(b"\n", 1)[0]
    fds = [fd for level, kind, payload in ancillary for fd in array.array("i", payload)
           if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS]
    return json.loads(line.decode("utf-8")), fds, bool(flags & socket.MSG_CTRUNC)


def open_lock_descriptors(lock):
    found = []
    for entry in os.listdir("/proc/self/fd"):
        try:
            target = os.readlink(f"/proc/self/fd/{entry}")
        except OSError:
            continue
        if target == str(lock):
            found.append(int(entry))
    return sorted(found)


def close_fd(fd):
    try:
        os.close(fd)
    except OSError:
        pass


class FakeHoldHelper:

    pid = 4_000_001

    def __init__(self, channel, script, exit_status=0):
        self.channel = channel
        self.exit_status = exit_status
        self.status = None
        self.thread = threading.Thread(target=self._play, args=(script,), daemon=True)
        self.thread.start()

    def _play(self, script):
        for step in script:
            step(self)

    def send(self, data, fds=()):
        if fds:
            socket.send_fds(self.channel, [data], list(fds))
        else:
            self.channel.sendall(data)

    def close(self):
        self.channel.close()

    def wait(self, timeout=None):
        self.thread.join(timeout)
        self.close()
        self.status = self.exit_status
        return self.status

    def poll(self):
        return self.status

    def kill(self):
        self.close()


class HostBuildLockCase(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="host-build-lock-selftest-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.lock = self.tmp / "lock"
        self.record_path = pathlib.Path(str(self.lock) + ".holder.json")
        self.started = []
        self.start_of = {}
        self.owned_fds = []
        self.addCleanup(self.close_owned_fds)
        self.addCleanup(self.kill_started_all)

    def close_owned_fds(self):
        for fd in self.owned_fds:
            close_fd(fd)

    def own_fd(self, fd):
        self.owned_fds.append(fd)
        return fd

    def close_owned(self, fd):
        self.owned_fds.remove(fd)
        os.close(fd)

    def kill_started_all(self):
        for pid, start, popen in reversed(self.started):
            if alive(pid, start):
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if popen is not None:
                try:
                    popen.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    pass
                for stream in (popen.stdout, popen.stderr):
                    if stream is not None:
                        stream.close()



    def env(self, *, guard=True, extra=None):
        env = {
            name: value
            for name, value in os.environ.items()
            if not name.startswith(GUARD_ENV)
            and name not in SCRUBBED_GIT_VARS
            and not name.startswith("GIT_CONFIG_")
        }
        if guard is not None:
            env[GUARD_ENV] = "1" if guard else "0"
        env[PATH_ENV] = str(self.lock)
        env["GIT_CONFIG_GLOBAL"] = "/dev/null"
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        if extra:
            env.update(extra)
        return env

    def start_process(self, argv, env, cwd=None, **kwargs):
        popen = subprocess.Popen(
            [str(part) for part in argv],
            cwd=str(cwd) if cwd else None,
            env=env,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            **kwargs,
        )
        start = starttime(popen.pid)
        self.started.append((popen.pid, start, popen))
        self.start_of[popen.pid] = start
        return popen

    def track(self, pid, start):
        self.started.append((pid, start, None))

    def kill_started(self, pid):
        self.kill(pid, self.start_of[pid])

    def kill(self, pid, start):
        if not alive(pid, start):
            raise AssertionError(f"pid {pid} is no longer the process this case started (start {start})")
        os.kill(pid, signal.SIGKILL)

    def log_file(self, name):
        path = self.tmp / name
        handle = open(path, "wb")
        self.addCleanup(handle.close)
        return handle

    def start_owner(self):
        return self.start_process(["sleep", "600"], self.env())

    def helper_argv(self, owner, command):
        argv = [sys.executable, HELPER, "run"]
        if owner is not None:
            argv += ["--owner-pid", str(owner.pid)]
        return argv + ["--", *command]

    def run_helper(self, owner, command, extra_env=None):
        process = self.start_process(
            self.helper_argv(owner, command), self.env(extra=extra_env), stdout=self.log_file("run.log"),
            stderr=subprocess.STDOUT,
        )
        self.assertEqual(process.wait(timeout=DEADLINE_SECONDS), 0, "a guarded run completes")
        return process

    def waiter_env(self, pid_file, release_file):
        return {"WAITER_PID_FILE": str(pid_file), "WAITER_RELEASE_FILE": str(release_file)}

    def record(self):
        try:
            return json.loads(self.record_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def keeper_of(self, owner_id):
        wait_until(lambda: (self.record() or {}).get("owner") == owner_id, f"a record names {owner_id}")
        record = self.record()
        keeper = (int(record["holder_pid"]), int(record["holder_start"]))
        self.assertTrue(alive(*keeper), "the record names a live keeper")
        self.track(*keeper)
        return keeper

    def write_executable(self, path, text):
        path.write_text(text, encoding="utf-8")
        path.chmod(0o755)



    @PROC_REQUIRED
    def test_exclusion_sibling_admission_and_kernel_backed_release(self):
        owner_a = self.start_owner()
        owner_b = self.start_owner()
        owner_c = self.start_owner()
        a_start, b_start = starttime(owner_a.pid), starttime(owner_b.pid)
        a_id = f"pid:{owner_a.pid}:{a_start}"
        b_id = f"pid:{owner_b.pid}:{b_start}"
        c_id = f"pid:{owner_c.pid}:{starttime(owner_c.pid)}"


        self.run_helper(owner_a, ["true"])
        self.keeper_of(a_id)
        self.assertEqual(probe(self.lock), "held", "owner A's keeper holds the lock")

        sibling = self.start_process(self.helper_argv(owner_a, ["true"]), self.env())
        self.assertEqual(sibling.wait(timeout=DEADLINE_SECONDS), 0, "a later process of owner A is served promptly")
        self.assertEqual(probe(self.lock), "held", "the lock stays with owner A")

        marker = self.tmp / "marker-b"
        owner_b_out = self.tmp / "owner-b.out"
        waiting = self.start_process(
            self.helper_argv(owner_b, ["touch", str(marker)]), self.env(),
            stdout=self.log_file("owner-b.out"), stderr=subprocess.STDOUT,
        )
        wait_until(
            lambda: "host-build-lock: waiting for" in read_log(self.tmp / "owner-b.out"),
            "owner B logs the waiting line",
        )
        waiting_lines = [line for line in read_log(self.tmp / "owner-b.out").splitlines() if "waiting for" in line]
        self.assertIn(f"waiting for {a_id} in ", waiting_lines[0], "the waiting line names the holder")
        self.assertFalse(marker.exists(), "owner B's command has not run while owner A holds the lock")

        self.kill_started(owner_a.pid)
        owner_a.wait(timeout=10)
        wait_until(marker.exists, "owner B is admitted once owner A exits")
        self.assertEqual(waiting.wait(timeout=DEADLINE_SECONDS), 0, "owner B's command ran")
        keeper_b = self.keeper_of(b_id)

        self.kill_started(owner_b.pid)
        owner_b.wait(timeout=10)
        wait_until(lambda: probe(self.lock) == "free", "the lock is free once owner B and its keeper exit")
        wait_until(lambda: gone(*keeper_b), "owner B's keeper has exited")
        self.assertIsNone(self.record(), "the keeper removed its record")



        self.run_helper(owner_c, ["true"])
        keeper_c = self.keeper_of(c_id)
        self.write_executable(self.tmp / "waiter.sh", WAITER)
        entered = self.tmp / "c-entered"
        release = self.tmp / "c-release"
        gated = self.start_process(
            self.helper_argv(owner_c, [str(self.tmp / "waiter.sh")]), self.env(extra=self.waiter_env(entered, release)),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        wait_until(entered.exists, "the gated sibling's command runs")
        self.kill(*keeper_c)
        wait_until(lambda: gone(*keeper_c), "the keeper has exited")
        self.assertEqual(probe(self.lock), "held", "the sibling's helper holds the lock while its command runs")
        release.touch()
        self.assertEqual(gated.wait(timeout=DEADLINE_SECONDS), 0, "the gated sibling ends after the gate")
        wait_until(lambda: probe(self.lock) == "free", "the lock is free once the gated sibling ends")



        successor = self.start_process(self.helper_argv(owner_c, ["true"]), self.env())
        self.assertEqual(successor.wait(timeout=DEADLINE_SECONDS), 0, "a same-owner successor is admitted after keeper loss")
        successor_keeper = self.keeper_of(c_id)
        self.assertNotEqual(successor_keeper, keeper_c, "a successor keeper holds for the same owner")

    @PROC_REQUIRED
    def test_command_children_do_not_hold_the_descriptor(self):
        owner_a = self.start_owner()
        self.write_executable(self.tmp / "waiter.sh", WAITER)
        pid_file = self.tmp / "child.pid"
        release = self.tmp / "child-release"
        helper = self.start_process(
            self.helper_argv(owner_a, [str(self.tmp / "waiter.sh")]), self.env(extra=self.waiter_env(pid_file, release)),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        wait_until(pid_file.exists, "the command identifies itself after exec")
        child = int(pid_file.read_text(encoding="utf-8").strip())
        child_start = starttime(child)
        self.track(child, child_start)
        keeper = self.keeper_of(f"pid:{owner_a.pid}:{starttime(owner_a.pid)}")

        self.assertEqual(lock_descriptors(child, self.lock), [], "the command holds no descriptor of the lock file")
        self.assertTrue(lock_descriptors(helper.pid, self.lock), "the helper supervising the command holds one")
        self.assertTrue(lock_descriptors(keeper[0], self.lock), "the keeper holds one")

        self.kill_started(helper.pid)
        self.kill_started(owner_a.pid)
        owner_a.wait(timeout=10)
        wait_until(lambda: probe(self.lock) == "free", "the lock is free once the helper and the owner are gone")
        self.assertTrue(alive(child, child_start), "the orphaned command is still alive")
        self.assertEqual(lock_descriptors(child, self.lock), [], "the orphan still holds no descriptor")

        release.touch()
        wait_until(lambda: gone(child, child_start), "the released command exits")

    @LINUX_REQUIRED
    def test_trust_checks_refuse_foreign_claims_and_descriptors(self):
        helper = load_helper()
        lock = self.tmp / "trust.lock"
        fd = helper.try_lock(lock)
        self.assertIsNotNone(fd, "the fixture takes the lock")
        self.addCleanup(os.close, fd)
        hash_value = helper.lock_hash(lock)
        server = helper.Server(helper.server_name(hash_value, os.getpid()), "owner-a", hash_value, fd)
        server.start()
        self.addCleanup(server.stop)

        self.assertIsNone(helper.request_descriptor(server.name, "owner-b", hash_value, lock),
                          "a claim for another owner is refused")
        self.assertIsNone(helper.request_descriptor(server.name, "owner-a", "0" * 16, lock),
                          "a claim for another lock is refused")
        served = helper.request_descriptor(server.name, "owner-a", hash_value, lock)
        self.assertIsNotNone(served, "the holder's own claim is served")
        os.close(served)

        other_path = self.tmp / "other"
        other_path.write_bytes(b"")
        other = os.open(other_path, os.O_RDWR)
        try:
            self.assertFalse(helper.validate_descriptor(other, lock), "a descriptor of another file is rejected")
        finally:
            os.close(other)
        fresh = os.open(str(lock), os.O_RDWR)
        try:
            self.assertFalse(helper.validate_descriptor(fresh, lock),
                             "an unlocked open of the lock file is rejected while the lock is held")
        finally:
            os.close(fresh)
        duplicate = os.dup(fd)
        try:
            self.assertTrue(helper.validate_descriptor(duplicate, lock), "a duplicate of the locked description is accepted")
        finally:
            os.close(duplicate)
        self.assertEqual(probe(lock), "held", "the refusals released nothing")

    @PROC_REQUIRED
    def test_real_git_commit_hook_shares_one_attempt_and_holds_across_commands(self):
        hook_log = self.tmp / "hook.log"
        logger = self.tmp / "hook-logger.sh"
        self.write_executable(logger, HOOK_LOGGER)
        hook = "\n".join([
            "#!/usr/bin/env bash",
            "set -u",
            f"HELPER={shlex.quote(sys.executable + ' ' + str(HELPER))}",
            f"LOGGER={shlex.quote(str(logger))}",
            f"HOOK_LOG={shlex.quote(str(hook_log))}",
            'for n in 1 2; do',
            '  $HELPER run -- bash "$LOGGER" "$n" >>"$HOOK_LOG" 2>&1',
            "done",
            "",
        ])
        repo = self.tmp / "hookrepo"
        repo.mkdir()
        init = subprocess.run(
            ["git", "init", "-q", "-b", "main", str(repo)],
            env=self.env(guard=False), capture_output=True, text=True, timeout=DEADLINE_SECONDS,
        )
        self.assertEqual(init.returncode, 0, init.stderr)
        hooks = repo / ".git" / "hooks"
        self.write_executable(hooks / "pre-commit", hook)
        (repo / "file.txt").write_text("hook fixture\n", encoding="utf-8")
        add = subprocess.run(["git", "add", "file.txt"], cwd=str(repo), env=self.env(guard=False),
                             capture_output=True, text=True, timeout=DEADLINE_SECONDS)
        self.assertEqual(add.returncode, 0, add.stderr)
        commit = subprocess.run(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.com",
             "-c", f"core.hooksPath={hooks}", "commit", "-m", "hook fixture"],
            cwd=str(repo), env=self.env(extra={"HOOK_LOG": str(hook_log)}),
            capture_output=True, text=True, timeout=DEADLINE_SECONDS,
        )
        self.assertEqual(commit.returncode, 0,
                         f"stdout:\n{commit.stdout}\nstderr:\n{commit.stderr}\n"
                         f"hook log:\n{read_log(hook_log)}")

        wait_until(lambda: len(read_log(hook_log).strip().splitlines()) >= 2, "both hook commands logged")
        lines = [line for line in read_log(hook_log).strip().splitlines() if line.startswith("cmd")]
        self.assertEqual(len(lines), 2, f"exactly two guarded commands ran: {lines}")
        owners = []
        for line in lines:
            fields = dict(part.split("=", 1) for part in line.split()[1:])
            owners.append(fields["owner"])
            self.assertTrue(fields["owner"].startswith("commit:"), f"the owner is the commit attempt: {line}")
            self.assertEqual(fields["lock"], str(self.lock), f"the command saw the test lock: {line}")
            self.assertTrue(fields["server"], f"the command inherited a hold context: {line}")
        self.assertEqual(owners[0], owners[1], "both hook commands resolved the same commit attempt")
        self.assertNotIn("host-build-lock: waiting for", read_log(hook_log),
                         "the second hook command was served, not queued behind the first")
        wait_until(lambda: probe(self.lock) == "free", "the commit's keeper released the lock")
        self.assertIsNone(self.record(), "the keeper removed its record after the commit")



    def hold_flock(self):
        state = {"fd": os.open(str(self.lock), os.O_RDWR | os.O_CREAT, 0o600)}
        fcntl.flock(state["fd"], fcntl.LOCK_EX)

        def release():
            if state["fd"] is not None:
                fcntl.flock(state["fd"], fcntl.LOCK_UN)
                os.close(state["fd"])
                state["fd"] = None

        self.addCleanup(release)
        return release

    def start_hold(self, owner_pid, owner_start, label="merge-coordinator main feature"):
        parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        stop_read, stop_write = os.pipe()
        self.hold_count = getattr(self, "hold_count", 0) + 1
        log = self.tmp / f"hold-{self.hold_count}.log"
        process = self.start_process(
            [sys.executable, HELPER, "hold", "--lock", str(self.lock),
             "--owner-pid", str(owner_pid), "--owner-start", str(owner_start),
             "--ready", str(child.fileno()), "--stop", str(stop_read), "--label", label],
            self.env(), pass_fds=(child.fileno(), stop_read),
            stdout=self.log_file(log.name), stderr=subprocess.STDOUT,
        )
        child.close()
        os.close(stop_read)
        self.addCleanup(parent.close)
        self.addCleanup(close_fd, stop_write)
        return process, parent, stop_write, log

    def ctx_env(self, owner, server):
        return {LOCK_CTX_ENV: str(self.lock), OWNER_CTX_ENV: owner, SERVER_CTX_ENV: server}

    def start_run(self, command, extra_env=None, name="run", owner=None):
        owner = owner or self.start_owner()
        log = self.tmp / f"{name}.out"
        process = self.start_process(
            self.helper_argv(owner, command), self.env(extra=extra_env),
            stdout=self.log_file(f"{name}.out"), stderr=subprocess.STDOUT,
        )
        return process, owner, log

    def markers(self, lock=None):
        try:
            return sorted(entry.name for entry in os.scandir(str(lock or self.lock) + ".merge-pending.d"))
        except OSError:
            return []

    def live_marker(self):
        owner = self.start_process(["sleep", "600"], self.env())
        name = f"{owner.pid}-{starttime(owner.pid)}"
        load_helper().write_merge_marker(self.lock, owner.pid, starttime(owner.pid))
        return owner, name

    def first_held(self, channels):
        poller = select.poll()
        for channel in channels:
            poller.register(channel, select.POLLIN)
        ready = poller.poll(DEADLINE_SECONDS * 1000)
        self.assertTrue(ready, "a waiting attempt is handed the lock")
        index = next(position for position, channel in enumerate(channels) if channel.fileno() == ready[0][0])
        frame, fds, _truncated = read_frame(channels[index])
        self.assertEqual(frame.get("state"), "held")
        return index, frame, fds

    def spawn_fake_helpers(self, scripts):
        def spawn(_argv, pass_fds):
            channel = socket.socket(fileno=os.dup(pass_fds[0]))
            channel.settimeout(None)
            return FakeHoldHelper(channel, *scripts.pop(0))
        return spawn

    @PROC_REQUIRED
    def test_hold_reports_waiting_then_held_hands_over_a_descriptor_and_ends_on_stop_or_owner_exit(self):
        helper = load_helper()
        release = self.hold_flock()
        owner = self.start_owner()
        owner_start = starttime(owner.pid)
        process, channel, stop_write, hold_log = self.start_hold(owner.pid, owner_start, label="integration feature -> epic")

        frame, fds, truncated = read_frame(channel)
        self.assertEqual((frame, fds, truncated), ({"state": "waiting"}, [], False), "the first frame announces the wait")
        self.assertIsNone(self.record(), "a waiting hold writes no holder record")

        release()
        frame, fds, truncated = read_frame(channel)
        self.assertEqual(frame["state"], "held")
        self.assertEqual(frame["owner"], f"pid:{owner.pid}:{owner_start}")
        self.assertEqual((len(fds), truncated), (1, False), "the held frame carries exactly one descriptor")
        record = self.record()
        self.assertEqual(
            (record["owner"], record["holder_pid"], record["command"]),
            (frame["owner"], process.pid, "integration feature -> epic"),
        )
        self.assertEqual(record["server"], frame["server"])
        self.assertTrue(helper.validate_descriptor(self.own_fd(fds[0]), self.lock), "the descriptor names the locked file")
        self.assertEqual(probe(self.lock), "held")


        os.write(stop_write, b"s")
        self.assertEqual(process.wait(timeout=DEADLINE_SECONDS), 0, read_log(hold_log))
        self.assertIsNone(self.record(), "a stopped hold removes its record")
        self.assertEqual(probe(self.lock), "held", "the duplicate still holds the lock")
        self.close_owned(fds[0])
        wait_until(lambda: probe(self.lock) == "free", "closing the duplicate releases the lock")


        self.hold_flock()
        second_owner = self.start_owner()
        process, channel, _stop_write, second_log = self.start_hold(second_owner.pid, starttime(second_owner.pid))
        frame, fds, _truncated = read_frame(channel)
        self.assertEqual((frame, fds), ({"state": "waiting"}, []))
        self.kill_started(second_owner.pid)
        second_owner.wait(timeout=10)
        self.assertEqual(process.wait(timeout=DEADLINE_SECONDS), 0, read_log(second_log))
        self.assertEqual(channel.recv(1), b"", "nothing was handed over")
        self.assertIsNone(self.record())
        self.assertEqual(probe(self.lock), "held", "the stand-in holder is untouched")

    @PROC_REQUIRED
    def test_hold_handoff_rejects_malformed_frames(self):
        coordinator = load_coordinator()
        lock = self.tmp / "handoff.lock"
        held_fd = os.open(str(lock), os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, held_fd)
        fcntl.flock(held_fd, fcntl.LOCK_EX)
        held = b'{"state": "held", "owner": "pid:1:1", "server": "srv"}\n'

        def refused(hold):
            self.assertEqual(hold.state, "idle")
            self.assertIsNone(hold.fd)
            self.assertEqual(self.markers(lock), [], "the refused hold left no marker")
            self.assertEqual(open_lock_descriptors(lock), [held_fd], "every received descriptor was closed")

        def held_with(count):
            def step(helper):
                fds = [os.dup(held_fd) for _ in range(count)]
                try:
                    helper.send(held, fds)
                finally:
                    for fd in fds:
                        os.close(fd)
            return step

        for name, count in (("two descriptors", 2), ("truncated control data", 4 * coordinator.HOLD_CHANNEL_FDS)):
            with self.subTest(name):
                script = [held_with(count)]
                hold = coordinator.LocalHold(lock, label="fixture")
                self.addCleanup(hold.release)
                with mock.patch.object(coordinator.LocalHold, "_spawn", side_effect=self.spawn_fake_helpers([(script, 0)])):
                    with self.assertRaises(coordinator.CoordinatorError) as caught:
                        hold.acquire(0)
                self.assertEqual(caught.exception.stage, "acquire-local-lock")
                refused(hold)

        with self.subTest("end of channel before any frame"):
            hold = coordinator.LocalHold(lock, label="fixture")
            self.addCleanup(hold.release)
            script = [FakeHoldHelper.close]
            with mock.patch.object(coordinator.LocalHold, "_spawn", side_effect=self.spawn_fake_helpers([(script, 1)])):
                with self.assertRaises(coordinator.CoordinatorError) as caught:
                    hold.acquire(0)
            self.assertEqual(caught.exception.stage, "acquire-local-lock")
            refused(hold)

        with self.subTest("a descriptor arriving with a partial frame is kept until the frame completes"):
            second_half = threading.Event()

            def first_half(helper):
                fd = os.dup(held_fd)
                try:
                    helper.send(held[:12], [fd])
                finally:
                    os.close(fd)

            script = [
                first_half,
                lambda _helper: second_half.wait(DEADLINE_SECONDS),
                lambda helper: helper.send(held[12:]),
            ]
            hold = coordinator.LocalHold(lock, label="fixture")
            self.addCleanup(hold.release)
            outcomes = []
            with mock.patch.object(coordinator.LocalHold, "_spawn", side_effect=self.spawn_fake_helpers([(script, 0)])):
                reader = threading.Thread(target=lambda: outcomes.append(hold.acquire(0)), daemon=True)
                reader.start()
                try:
                    wait_until(
                        lambda: (hold._buffered, len(hold._buffered_fds)) == (held[:12], 1),
                        "the partial frame and its descriptor are buffered",
                    )
                    self.assertEqual(len(open_lock_descriptors(lock)), 2, "the receiver keeps the descriptor alongside the partial frame")
                    second_half.set()
                    reader.join(DEADLINE_SECONDS)
                finally:
                    second_half.set()
                    reader.join(DEADLINE_SECONDS)
            self.assertEqual(outcomes, ["acquired"], "the frame is admitted exactly once, complete")
            self.assertEqual((hold.state, hold.owner, hold.server), ("held", "pid:1:1", "srv"))
            hold.release()
            self.assertEqual(open_lock_descriptors(lock), [held_fd], "release closed the handed-over descriptor")

    @PROC_REQUIRED
    def test_hold_fails_closed_when_it_cannot_serve(self):
        helper = load_helper()

        def hold_args():
            parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
            stop_read, stop_write = os.pipe()
            self.addCleanup(parent.close)
            self.addCleanup(close_fd, stop_write)


            return SimpleNamespace(
                lock=str(self.lock), owner_pid=os.getpid(), owner_start=starttime(os.getpid()),
                ready=child.detach(), stop=stop_read, label="fixture",
            )

        with mock.patch.object(helper, "PROC_ROOT", self.tmp / "no-proc"):
            with self.assertRaises(SystemExit) as caught:
                helper.cmd_hold(hold_args())
        self.assertEqual(caught.exception.code, 3)
        self.assertFalse(self.lock.exists(), "the no-/proc exit touches nothing")

        with mock.patch.object(helper, "Server", side_effect=OSError("bind refused")):
            with self.assertRaises(SystemExit) as caught:
                helper.cmd_hold(hold_args())
        self.assertNotEqual(caught.exception.code, 3, "a server failure is never the fallback signal")
        self.assertNotEqual(caught.exception.code, 0)
        self.assertEqual(probe(self.lock), "free", "a failed hold releases what it took")
        self.assertIsNone(self.record())

    @PROC_REQUIRED
    def test_merge_pending_gates_fresh_acquisition_only(self):
        helper = load_helper()


        self.write_executable(self.tmp / "waiter.sh", WAITER)
        other_entered, other_release = self.tmp / "other-entered", self.tmp / "other-release"
        other, other_owner, _other_log = self.start_run(
            [str(self.tmp / "waiter.sh")], self.waiter_env(other_entered, other_release), name="other",
        )
        wait_until(other_entered.exists, "the other owner's command runs under the lock")
        other_keeper = self.keeper_of(f"pid:{other_owner.pid}:{starttime(other_owner.pid)}")
        first, second = self.start_owner(), self.start_owner()
        starts = {process.pid: starttime(process.pid) for process in (first, second)}
        identities = {pid: f"pid:{pid}:{start}" for pid, start in starts.items()}
        for pid, start in starts.items():
            helper.write_merge_marker(self.lock, pid, start)
        holds = {pid: self.start_hold(pid, start) for pid, start in starts.items()}
        for _process, channel, _stop, _log in holds.values():
            self.assertEqual(read_frame(channel)[0], {"state": "waiting"})
        self.assertEqual(self.markers(), sorted(f"{pid}-{start}" for pid, start in starts.items()))


        fresh_ran = self.tmp / "fresh-ran"
        fresh, fresh_owner, fresh_log = self.start_run(["touch", str(fresh_ran)], name="fresh")
        wait_until(lambda: "merge pending (" in read_log(fresh_log), "the fresh caller reports the pending merge")
        self.assertRegex(read_log(fresh_log), rf"merge pending \(({first.pid}|{second.pid})\)")
        self.assertFalse(fresh_ran.exists())



        served = {}
        for process, name in ((first, "first"), (second, "second")):
            served[process.pid] = (name,) + self.start_run(
                ["touch", str(self.tmp / f"served-{name}-ran")],
                self.ctx_env(identities[process.pid], DEAD_SERVER), name=f"served-{name}", owner=process,
            )
        for process in (first, second):
            wait_until(
                lambda pid=process.pid: "merge pending (" in read_log(served[pid][3]),
                "a waiting owner's caller reaches the loop",
            )

        other_release.touch()
        self.assertEqual(other.wait(timeout=DEADLINE_SECONDS), 0)
        self.kill_started(other_owner.pid)
        other_owner.wait(timeout=10)
        wait_until(lambda: gone(*other_keeper), "the other owner's keeper released the lock")
        winner_index, frame, fds = self.first_held([holds[first.pid][1], holds[second.pid][1]])
        winner, loser = (first, second)[winner_index], (second, first)[winner_index]
        self.own_fd(fds[0])
        helper.remove_merge_marker(self.lock, winner.pid, starts[winner.pid])
        self.assertEqual(frame["owner"], identities[winner.pid])
        self.assertEqual(self.markers(), [f"{loser.pid}-{starts[loser.pid]}"], "the other attempt keeps its own marker")
        self.assertIsNone(fresh.poll(), "one live marker still gates a fresh caller")
        self.assertFalse(fresh_ran.exists())


        winner_name, served_process, _winner_run_owner, served_log = served[winner.pid]
        self.assertEqual(served_process.wait(timeout=DEADLINE_SECONDS), 0, read_log(served_log))
        self.assertTrue((self.tmp / f"served-{winner_name}-ran").exists())
        _loser_name, loser_caller, _loser_run_owner, _loser_log = served[loser.pid]
        self.assertIsNone(loser_caller.poll(), "the other owner's caller is still not admitted")


        self.kill_started(loser.pid)
        loser.wait(timeout=10)
        loser_marker = self.tmp / "lock.merge-pending.d" / f"{loser.pid}-{starts[loser.pid]}"
        self.assertTrue(loser_marker.exists(), "the dead writer's marker is still on disk")
        self.assertIsNone(helper.merge_pending(self.lock))
        self.assertFalse(loser_marker.exists())
        self.kill_started(loser_caller.pid)
        loser_caller.wait(timeout=10)

        winner_process, _channel, winner_stop, winner_log = holds[winner.pid]
        os.write(winner_stop, b"s")
        self.assertEqual(winner_process.wait(timeout=DEADLINE_SECONDS), 0, read_log(winner_log))
        self.close_owned(fds[0])
        self.assertEqual(fresh.wait(timeout=DEADLINE_SECONDS), 0, read_log(fresh_log))
        self.assertTrue(fresh_ran.exists(), "the fresh caller runs once no marker stands")


        self.kill_started(fresh_owner.pid)
        fresh_owner.wait(timeout=10)
        wait_until(lambda: probe(self.lock) == "free", "the fresh caller's keeper released the lock")




        fifo = self.tmp / "pause"
        os.mkfifo(fifo)
        recheck_ran = self.tmp / "recheck-ran"
        recheck, _recheck_owner, recheck_log = self.start_run(
            ["touch", str(recheck_ran)], {SEAM_ENV: str(fifo)}, name="recheck",
        )
        with open(fifo, "w", encoding="utf-8") as writer:
            owner, marker = self.live_marker()
            writer.write("go\n")
            writer.flush()
        wait_until(lambda: "merge pending (" in read_log(recheck_log), "the caller reports the marker that appeared after its check")
        self.assertFalse(recheck_ran.exists(), "the lock taken before the marker appeared was given back")
        self.assertEqual(self.markers(), [marker])
        self.kill_started(owner.pid)
        owner.wait(timeout=10)
        self.assertEqual(recheck.wait(timeout=DEADLINE_SECONDS), 0, read_log(recheck_log))
        self.assertTrue(recheck_ran.exists(), "the caller runs once the marker's writer is gone")
        self.assertEqual(self.markers(), [])

    @PROC_REQUIRED
    def test_orphan_fails_closed_when_its_hold_is_gone(self):
        helper = load_helper()
        ran = self.tmp / "orphan-ran"

        def fails_closed(process, log, waited=False):
            status = process.wait(timeout=DEADLINE_SECONDS)
            output = read_log(log)
            self.assertEqual(status, 2, output)
            self.assertIn(helper.ORPHANED_LINE, output)
            self.assertEqual("waiting" in output, waited, "it waited only while its server still listened")
            self.assertFalse(ran.exists(), "nothing ran")



        release = self.hold_flock()
        orphan, _run_owner, log = self.start_run(["touch", str(ran)], self.ctx_env("pid:1:1", DEAD_SERVER), name="orphan")
        fails_closed(orphan, log)


        owner = self.start_owner()
        process, channel, _stop_write, _log = self.start_hold(owner.pid, starttime(owner.pid))
        self.assertEqual(read_frame(channel)[0], {"state": "waiting"})
        release()
        frame, fds, _truncated = read_frame(channel)
        self.assertEqual(frame["state"], "held")
        self.own_fd(fds[0])
        self.kill_started(process.pid)
        process.wait(timeout=10)
        self.assertIsNotNone(self.record(), "the killed helper left its record behind")
        stale, _run_owner, log = self.start_run(["touch", str(ran)], self.ctx_env(frame["owner"], DEAD_SERVER), name="stale")
        fails_closed(stale, log)
        self.close_owned(fds[0])
        wait_until(lambda: probe(self.lock) == "free", "the stale record's duplicate is gone")



        release = self.hold_flock()
        waiter_owner = self.start_owner()
        waiter, waiter_channel, waiter_stop, waiter_log = self.start_hold(waiter_owner.pid, starttime(waiter_owner.pid))
        self.assertEqual(read_frame(waiter_channel)[0], {"state": "waiting"})
        helper.write_merge_marker(self.lock, waiter_owner.pid, starttime(waiter_owner.pid))
        pending, _run_owner, log = self.start_run(["touch", str(ran)], self.ctx_env("pid:1:1", DEAD_SERVER), name="pending-orphan")
        fails_closed(pending, log)
        release()
        frame, fds, _truncated = read_frame(waiter_channel)
        self.assertEqual(frame["state"], "held", "the pending attempt takes the lock once the ancestor's descriptor is gone")
        self.own_fd(fds[0])



        os.write(waiter_stop, b"s")
        self.assertEqual(waiter.wait(timeout=DEADLINE_SECONDS), 0, read_log(waiter_log))
        self.kill_started(waiter_owner.pid)
        waiter_owner.wait(timeout=10)
        self.close_owned(fds[0])
        release = self.hold_flock()
        late_server = "polytoken-host-build-lock-" + "f" * 16 + "-424242"
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(helper.abstract_address(late_server))
        listener.listen(4)
        late, _run_owner, log = self.start_run(["touch", str(ran)], self.ctx_env("pid:1:1", late_server), name="late")
        wait_until(lambda: "host-build-lock: waiting for" in read_log(log), "the caller waits while the server still listens")
        self.assertIsNone(late.poll())
        listener.close()
        fails_closed(late, log, waited=True)






        silent_server = "polytoken-host-build-lock-" + "e" * 16 + "-424243"
        silent = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        silent.bind(helper.abstract_address(silent_server))
        silent.listen(8)
        silent.setblocking(False)
        self.addCleanup(silent.close)
        accepted = []

        def close_accepted():
            for connection in accepted:
                try:
                    connection.close()
                except OSError:
                    pass

        self.addCleanup(close_accepted)

        def accept_connections():
            while True:
                try:
                    connection, _ = silent.accept()
                except BlockingIOError:
                    return len(accepted)
                accepted.append(connection)

        patient, _run_owner, log = self.start_run(["touch", str(ran)], self.ctx_env("pid:1:1", silent_server), name="patient")
        wait_until(lambda: accept_connections() >= 3, "the caller keeps asking the silent server")
        self.assertIsNone(patient.poll(), "a timeout is not a lost hold")
        self.assertNotIn(helper.ORPHANED_LINE, read_log(log))
        self.assertIn("waiting for", read_log(log))
        self.kill_started(patient.pid)
        patient.wait(timeout=10)
        silent.close()


        plain_ran = self.tmp / "plain-ran"
        plain, _run_owner, log = self.start_run(["touch", str(plain_ran)], name="plain")
        wait_until(lambda: "host-build-lock: waiting for" in read_log(log), "the caller waits for the holder")
        self.assertIsNone(plain.poll())
        self.assertFalse(plain_ran.exists())
        release()
        self.assertEqual(plain.wait(timeout=DEADLINE_SECONDS), 0, read_log(log))
        self.assertTrue(plain_ran.exists())

    def test_relative_lock_path_override_is_rejected(self):
        ran = self.tmp / "ran"
        env = self.env(extra={PATH_ENV: "relative.lock"})
        for argv in (["lock-path"], ["run", "--", "touch", str(ran)]):
            result = subprocess.run(
                [sys.executable, HELPER, *argv], cwd=str(self.tmp), env=env, capture_output=True,
                text=True, timeout=DEADLINE_SECONDS,
            )
            self.assertEqual(result.returncode, 2, f"{argv[0]} accepted a relative override")
            self.assertIn("must be absolute", result.stderr)
        self.assertFalse(ran.exists(), "a rejected path runs nothing")
        absolute = subprocess.run(
            [sys.executable, HELPER, "lock-path"], cwd=str(self.tmp), env=self.env(), capture_output=True,
            text=True, timeout=DEADLINE_SECONDS,
        )
        self.assertEqual((absolute.returncode, absolute.stdout.strip()), (0, str(self.lock)))


if __name__ == "__main__":
    unittest.main()
