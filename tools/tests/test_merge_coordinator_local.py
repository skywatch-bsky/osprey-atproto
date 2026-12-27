
import importlib.util
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
MODULE_PATH = ROOT / "tools" / "merge-coordinator.py"
HELPER_PATH = ROOT / "tools" / "host-build-lock.py"


def load_coordinator():
    spec = importlib.util.spec_from_file_location("merge_coordinator_under_test", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous
    return module


def wait_for(predicate, timeout=60.0, interval=0.05, description="condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(interval)
    raise AssertionError(f"{description} (not observed within {timeout}s)")


def probe_free(lock_path):
    import fcntl

    try:
        fd = os.open(str(lock_path), os.O_RDWR)
    except FileNotFoundError:
        return True
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


class CoordinatorLocalTest(unittest.TestCase):

    def setUp(self):
        self.module = load_coordinator()
        self.root = pathlib.Path(tempfile.mkdtemp(prefix="mclocal-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.home = self.root / "home"
        self.home.mkdir()
        runtime_root = os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
        self._runtime_dir = pathlib.Path(tempfile.mkdtemp(prefix="mcrt-", dir=runtime_root))
        self.addCleanup(shutil.rmtree, self._runtime_dir, ignore_errors=True)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self._write_direnv_stub()
        self.attempts = self.root / "attempts"
        self.attempts.mkdir()
        self.remote = self.root / "remote.git"
        self.git(self.root, "init", "--bare", "-b", "main", str(self.remote))
        self.target = self.root / "target"
        self.git(self.root, "init", "-b", "main", str(self.target))
        self.git(self.target, "remote", "add", "origin", str(self.remote))
        self.write_target_file("a.txt", "one\n")
        self.commit_target("initial")
        self.git(self.target, "push", "-u", "origin", "main")
        self._attempt_count = 0



    def git(self, cwd, *args, check=True, env=None):
        return subprocess.run(
            ["git", *args],
            cwd=None if cwd is None else str(cwd),
            capture_output=True,
            text=True,
            env=env or self.base_env(),
            check=check,
        )

    def base_env(self, extra=None):
        env = os.environ.copy()
        for var in self.module.GIT_ENV_SCRUB:
            env.pop(var, None)
        env.pop("POLYTOKEN_MERGE_REDIS_URL", None)
        for name in [name for name in env if name.startswith("POLYTOKEN_HOST_BUILD_LOCK")]:
            del env[name]
        env.update(
            {
                "HOME": str(self.home),
                "XDG_RUNTIME_DIR": str(self._runtime_dir),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": "/dev/null",
                "GIT_AUTHOR_NAME": "Tester",
                "GIT_AUTHOR_EMAIL": "t@example.com",
                "GIT_COMMITTER_NAME": "Tester",
                "GIT_COMMITTER_EMAIL": "t@example.com",
                "PATH": f"{self.bin}:{env.get('PATH', '')}",
            }
        )
        if extra:
            env.update(extra)
        return env

    def _write_direnv_stub(self):
        stub = self.bin / "direnv"
        stub.write_text(
            "#!/bin/sh\n[ \"$1\" = \"exec\" ] || exit 64\ncd \"$2\" || exit 66\n"
            "shift 2\nexec \"$@\"\n"
        )
        stub.chmod(0o755)

    def write_target_file(self, rel, content):
        path = self.target / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def commit_target(self, message):
        self.git(self.target, "add", "-A")
        return self.git(self.target, "commit", "-m", message)

    def attempt(self):
        self._attempt_count += 1
        return self.attempts / f"att-{self._attempt_count}"

    def mc(self, *args, env=None, timeout=120):
        return subprocess.run(
            [sys.executable, str(MODULE_PATH), *args],
            capture_output=True,
            text=True,
            env=env or self.base_env(),
            timeout=timeout,
        )

    def start_serve_epic(self, att, env_extra=None):
        argv = ["serve", "--target", str(self.target), "--scope", "epic",
                "--attempt-dir", str(att)]
        proc = subprocess.Popen(
            [sys.executable, str(MODULE_PATH), *argv],
            env=self.base_env(env_extra),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(self._reap, proc)
        return proc

    @staticmethod
    def _close_pipes(proc):
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass

    def _reap(self, proc):
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)
        self._close_pipes(proc)

    def wait_healthy(self, att):
        wait_for(
            lambda: self.mc("health", "--attempt-dir", str(att), timeout=30).returncode == 0,
            description="serve health ready",
        )

    def lock_path(self):
        common = self.git(self.target, "rev-parse", "--path-format=absolute",
                          "--git-common-dir").stdout.strip()
        return pathlib.Path(common) / "polytoken-build-test.lock"

    def remote_main(self):
        out = self.git(self.target, "ls-remote", "origin", "refs/heads/main").stdout
        return out.split()[0] if out.split() else ""

    def result_of(self, att):
        with open(pathlib.Path(att) / "result.json", encoding="utf-8") as handle:
            return json.load(handle)



    def test_land_is_refused_before_any_attempt_or_mutation(self):
        head_before = self.git(self.target, "rev-parse", "HEAD").stdout.strip()
        remote_before = self.remote_main()
        message = self.root / "msg.txt"
        message.write_text("integrate feature\n", encoding="utf-8")
        att = self.root / "never-created"
        for scope in ("main", "epic"):
            with self.subTest(scope=scope):
                proc = self.mc(
                    "land", "--target", str(self.target), "--branch", "feature",
                    "--message-file", str(message), "--scope", scope,
                    "--attempt-dir", str(att),
                    "--redis-url", "redis://127.0.0.1:9/0",
                    timeout=30,
                )
                self.assertEqual(proc.returncode, self.module.EXIT_REFUSAL, proc.stderr)
                self.assertIn("land fast-lane is disabled", proc.stderr)
                self.assertIn("serve", proc.stderr)
                self.assertFalse(att.exists(), "no attempt directory was created")
        self.assertEqual(
            self.git(self.target, "rev-parse", "HEAD").stdout.strip(),
            head_before,
            "the refused land left the target's HEAD untouched",
        )
        self.assertEqual(self.remote_main(), remote_before, "nothing was published")
        self.assertEqual(self.git(self.target, "status", "--porcelain").stdout, "",
                         "the refused land left no working-tree changes")

    def test_repo_default_keys_and_env_api(self):
        self.assertEqual(self.module.LEASE_KEY, "osprey-atproto:merge-coordinator:main")
        self.assertEqual(self.module.QUEUE_PREFIX, "osprey-atproto:merge-queue:")
        self.assertEqual(self.module.QUEUE_REGULAR_KEY, "osprey-atproto:merge-queue:regular")
        self.assertEqual(self.module.QUEUE_PRIORITY_KEY, "osprey-atproto:merge-queue:priority")
        self.assertEqual(self.module.QUEUE_ENTRY_PREFIX, "osprey-atproto:merge-queue:entry:")
        self.assertEqual(self.module.QUEUE_ACTIVE_PREFIX, "osprey-atproto:merge-queue:active:")
        self.assertEqual(self.module.QUEUE_REQUEST_PREFIX, "osprey-atproto:merge-queue:request:")
        self.assertEqual(self.module.QUEUE_REDEMPTION_PREFIX, "osprey-atproto:merge-queue:redemption:")
        self.assertEqual(self.module.QUEUE_EVENTS_KEY, "osprey-atproto:merge-queue:events")
        self.assertEqual(self.module.DEFAULT_REDIS_URL, "redis://broker:6379")
        self.assertEqual(self.module.ENV_REDIS_URL, "POLYTOKEN_MERGE_REDIS_URL")
        self.assertEqual(self.module.HOLD_LOCK_ENV, "POLYTOKEN_HOST_BUILD_LOCK_PATH")
        self.assertEqual(self.module.HOLD_LOCK_CTX_ENV, "POLYTOKEN_HOST_BUILD_LOCK_LOCK")
        self.assertEqual(self.module.HOLD_OWNER_CTX_ENV, "POLYTOKEN_HOST_BUILD_LOCK_OWNER")
        self.assertEqual(self.module.HOLD_SERVER_CTX_ENV, "POLYTOKEN_HOST_BUILD_LOCK_SERVER")
        self.assertEqual(self.module.HOST_BUILD_LOCK, HELPER_PATH)
        self.assertTrue(HELPER_PATH.is_file())

    def test_serve_epic_full_lifecycle_local_only(self):
        head_before = self.git(self.target, "rev-parse", "HEAD").stdout.strip()
        remote_before = self.remote_main()
        self.git(self.target, "switch", "-c", "epic/test")
        att = self.attempt()
        proc = self.start_serve_epic(att)
        self.wait_healthy(att)
        status = json.loads(self.mc("status", "--attempt-dir", str(att), timeout=30).stdout)
        self.assertEqual(status["scope"], "epic")

        exec_result = self.mc("exec", "--attempt-dir", str(att), "--",
                              "git", "commit", "--allow-empty", "-m", "epic work", timeout=120)
        self.assertEqual(exec_result.returncode, 0, exec_result.stderr)
        committed = self.git(self.target, "rev-parse", "HEAD").stdout.strip()
        self.assertNotEqual(committed, head_before, "the supervised exec committed on the epic target")

        finish = self.mc("finish", "--attempt-dir", str(att), timeout=120)
        self.assertEqual(finish.returncode, 0, finish.stderr)
        wait_for(lambda: proc.poll() is not None, description="the serve holder exited after finish")
        self.assertEqual(proc.returncode, 0, "a handled finish ends the holder with exit 0")

        result = self.result_of(att)
        self.assertEqual(result["outcome"], "success")
        self.assertEqual(result["scope"], "epic")
        self.assertEqual(result["publication"], "local-only")
        self.assertEqual(result["candidate_sha"], committed)
        self.assertEqual(self.remote_main(), remote_before, "an epic integration never publishes")

        lock = self.lock_path()
        self.assertTrue(probe_free(lock), "the host build lock was released")
        self.assertFalse(pathlib.Path(str(lock) + ".holder.json").exists(), "no holder record outlived the attempt")
        pending_dir = pathlib.Path(str(lock) + ".merge-pending.d")
        pending_entries = (
            [entry.name for entry in os.scandir(pending_dir)] if pending_dir.exists() else []
        )
        self.assertEqual(pending_entries, [], "no merge-pending marker outlived the attempt")

    def test_serve_epic_refuses_main_target(self):
        proc = self.mc(
            "serve", "--target", str(self.target), "--scope", "epic",
            "--attempt-dir", str(self.attempt()), timeout=60,
        )
        self.assertEqual(proc.returncode, self.module.EXIT_REFUSAL)
        self.assertIn("refuses main", proc.stderr)


if __name__ == "__main__":
    unittest.main()
