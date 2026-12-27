
from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

TOOLS = pathlib.Path(__file__).resolve().parent.parent
CREATE = TOOLS / "worktree-create.bash"
REMOVE = TOOLS / "worktree-remove.bash"
TEAM_CREATE = TOOLS / "worktree-create-for-team.bash"
TEAM_REMOVE = TOOLS / "worktree-remove-for-team.bash"
DEV_CACHE = TOOLS / "dev-cache.py"
SCRATCH = TOOLS / "dev-cache-scratch.sh"


class ToolTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = pathlib.Path(self._tmp.name)
        self.cache = self.tmp / "cache"
        self.xdg_cache = self.tmp / "xdg-cache"

    def env_with_cache_root(self) -> dict[str, str]:
        environment = dict(os.environ)
        environment["POLYTOKEN_DEV_CACHE_ROOT"] = str(self.cache)
        return environment

    def env_namespaced(self) -> dict[str, str]:
        environment = dict(os.environ)
        environment.pop("POLYTOKEN_DEV_CACHE_ROOT", None)
        environment["XDG_CACHE_HOME"] = str(self.xdg_cache)
        return environment

    def run_tool(self, script: pathlib.Path, arguments: list[str], cwd: pathlib.Path, environment: dict[str, str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(script), *arguments],
            cwd=cwd,
            env=environment,
            capture_output=True,
            text=True,
            timeout=120,
        )

    def git(self, *arguments: str, cwd: pathlib.Path) -> str:
        result = subprocess.run(["git", *arguments], cwd=cwd, capture_output=True, text=True, check=True)
        return result.stdout.strip()

    def git_silent(self, *arguments: str, cwd: pathlib.Path) -> int:
        return subprocess.run(["git", *arguments], cwd=cwd, capture_output=True, text=True).returncode

    def make_repo(self, name: str = "repo") -> pathlib.Path:
        root = self.tmp / name
        root.mkdir()
        self.git("init", "-b", "main", cwd=root)
        self.git("config", "user.name", "Test", cwd=root)
        self.git("config", "user.email", "test@example.com", cwd=root)
        (root / "seed.txt").write_text("seed\n", encoding="utf-8")
        self.git("add", ".", cwd=root)
        self.git("commit", "-m", "seed", cwd=root)
        return root

    def create_worktree(self, root: pathlib.Path, branch: str, environment: dict[str, str]) -> subprocess.CompletedProcess[str]:
        return self.run_tool(CREATE, [branch], root, environment)


class DevCacheTests(ToolTestCase):
    def test_explicit_cache_names_cannot_escape_or_select_lock_storage(self) -> None:
        root = self.make_repo()
        sentinel = self.tmp / "keep.txt"
        sentinel.write_text("keep", encoding="utf-8")
        for command in ("init", "check", "reclaim", "worktree-cache"):
            for name in ("../outside", ".locks", "..", "/absolute"):
                with self.subTest(command=command, name=name):
                    result = self.run_tool(
                        DEV_CACHE,
                        [command, "--source", str(root), "--worktree-name", name],
                        root,
                        self.env_with_cache_root(),
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("invalid development cache name", result.stderr)
                    self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep")

    def test_scratch_helper_initializes_private_dir_without_changing_checkout(self) -> None:
        root = self.make_repo()
        result = self.run_tool(SCRATCH, ["trial"], root, self.env_with_cache_root())
        self.assertEqual(result.returncode, 0, result.stderr)
        scratch = pathlib.Path(result.stdout.strip())
        self.assertEqual(scratch.parent, self.cache / "main" / "scratch")
        self.assertTrue(scratch.is_dir())
        self.assertEqual(self.git("rev-parse", "--show-toplevel", cwd=root), str(root))
        self.assertTrue((self.cache / "main" / ".dev-cache-owner.json").is_file())

    def test_init_claims_subtree_and_exports(self) -> None:
        root = self.make_repo()
        result = self.run_tool(DEV_CACHE, ["init", "--shell", "--source", str(root)], root, self.env_with_cache_root())
        self.assertEqual(result.returncode, 0, result.stderr)
        cache = self.cache / "main"
        self.assertTrue((cache / ".dev-cache-owner.json").is_file())
        for managed in ("tmp", "pycache", "cargo-target", "scratch"):
            self.assertTrue((cache / managed).is_dir(), managed)

    def test_default_root_is_namespaced_per_clone(self) -> None:
        root = self.make_repo()
        result = self.run_tool(DEV_CACHE, ["init", "--shell", "--source", str(root)], root, self.env_namespaced())
        self.assertEqual(result.returncode, 0, result.stderr)
        namespace_dir = self.xdg_cache / "osprey-atproto" / "dev"
        entries = [entry for entry in namespace_dir.iterdir() if entry.is_dir()]
        self.assertEqual(len(entries), 1)
        namespace = entries[0].name
        self.assertEqual(len(namespace), 12)
        self.assertTrue(all(character in "0123456789abcdef" for character in namespace))
        self.assertTrue((entries[0] / "main" / ".dev-cache-owner.json").is_file())

    def test_owner_mismatch_is_refused(self) -> None:
        root = self.make_repo()
        other = self.make_repo(name="other")
        first = self.run_tool(DEV_CACHE, ["init", "--shell", "--source", str(root), "--worktree-name", "shared"], root, self.env_with_cache_root())
        self.assertEqual(first.returncode, 0, first.stderr)
        second = self.run_tool(DEV_CACHE, ["init", "--shell", "--source", str(other), "--worktree-name", "shared"], other, self.env_with_cache_root())
        self.assertNotEqual(second.returncode, 0)
        self.assertIn("owner", second.stderr)

    def test_reclaim_refuses_live_holder(self) -> None:
        root = self.make_repo()
        name = "held"
        worktree = self.tmp / "held-tree"
        subprocess.run(["git", "worktree", "add", "--detach", str(worktree)], cwd=root, check=True, capture_output=True)
        claim = self.run_tool(
            DEV_CACHE,
            ["init", "--shell", "--source", str(worktree), "--worktree-name", name, "--owner-source", str(worktree)],
            root,
            self.env_with_cache_root(),
        )
        self.assertEqual(claim.returncode, 0, claim.stderr)
        cache = self.cache / name
        holder = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            cwd=str(cache / "tmp"),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            result = self.run_tool(DEV_CACHE, ["reclaim", "--source", str(worktree), "--worktree-name", name], root, self.env_with_cache_root())
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("holders", result.stderr)
            self.assertTrue(cache.is_dir(), "holder refusal must not remove the cache")
        finally:
            holder.terminate()
            holder.wait(timeout=10)
        result = self.run_tool(DEV_CACHE, ["reclaim", "--source", str(worktree), "--worktree-name", name], root, self.env_with_cache_root())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(cache.exists())

    def test_gc_reclaims_orphan_after_worktree_deleted(self) -> None:
        root = self.make_repo()
        created = self.create_worktree(root, "doomed", self.env_namespaced())
        self.assertEqual(created.returncode, 0, created.stderr)
        namespace_root = self.xdg_cache / "osprey-atproto" / "dev"
        namespace = next(entry for entry in namespace_root.iterdir() if entry.is_dir())
        doomed_cache = namespace / "doomed"
        self.assertTrue(doomed_cache.is_dir())
        shutil.rmtree(root / ".worktrees" / "doomed")
        preview = self.run_tool(DEV_CACHE, ["gc", "--json"], root, self.env_namespaced())
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertTrue(doomed_cache.is_dir(), "gc preview must delete nothing")
        written = self.run_tool(DEV_CACHE, ["gc", "--write", "--json"], root, self.env_namespaced())
        self.assertEqual(written.returncode, 0, written.stderr)
        self.assertFalse(doomed_cache.exists())


class WorktreeCreateTests(ToolTestCase):
    def test_top_level_happy_path(self) -> None:
        root = self.make_repo()
        result = self.create_worktree(root, "feature-x", self.env_with_cache_root())
        self.assertEqual(result.returncode, 0, result.stderr)
        worktree = root / ".worktrees" / "feature-x"
        self.assertTrue(worktree.is_dir())
        self.assertEqual(self.git("branch", "--show-current", cwd=worktree), "feature-x")
        self.assertFalse((worktree / ".envrc").exists(), "create must not write or copy .envrc")
        self.assertEqual(self.git("status", "--porcelain", cwd=worktree), "")
        self.assertTrue((self.cache / "feature-x" / ".dev-cache-owner.json").is_file())
        self.assertIn("nothing to bootstrap", result.stdout)

    def test_refuses_main_and_traversal(self) -> None:
        root = self.make_repo()
        for bad in ("main", "..", "../evil", "a/b", "-flag", ".hidden"):
            result = self.create_worktree(root, bad, self.env_with_cache_root())
            self.assertNotEqual(result.returncode, 0, bad)
            self.assertFalse((root / ".worktrees" / bad.replace("/", "_")).exists())

    def test_refuses_existing_branch_and_dir(self) -> None:
        root = self.make_repo()
        self.git("branch", "existing", cwd=root)
        result = self.create_worktree(root, "existing", self.env_with_cache_root())
        self.assertNotEqual(result.returncode, 0)
        first = self.create_worktree(root, "fresh", self.env_with_cache_root())
        self.assertEqual(first.returncode, 0, first.stderr)
        second = self.create_worktree(root, "fresh", self.env_with_cache_root())
        self.assertNotEqual(second.returncode, 0)

    def test_top_level_refused_inside_worktree(self) -> None:
        root = self.make_repo()
        created = self.create_worktree(root, "inside", self.env_with_cache_root())
        self.assertEqual(created.returncode, 0, created.stderr)
        result = self.create_worktree(root / ".worktrees" / "inside", "other", self.env_with_cache_root())
        self.assertNotEqual(result.returncode, 0)

    def test_top_level_requires_main_checkout(self) -> None:
        root = self.make_repo()
        self.git("switch", "-c", "diverged", cwd=root)
        (root / "diverged.txt").write_text("x\n", encoding="utf-8")
        self.git("add", ".", cwd=root)
        self.git("commit", "-m", "diverged", cwd=root)
        result = self.create_worktree(root, "nope", self.env_with_cache_root())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("main checkout", result.stderr)

    def test_tracked_envrc_left_untouched(self) -> None:
        root = self.make_repo()
        (root / ".envrc").write_text("export TRACKED_SENTINEL=yes\n", encoding="utf-8")
        self.git("add", ".envrc", cwd=root)
        self.git("commit", "-m", "tracked envrc", cwd=root)
        result = self.create_worktree(root, "envrc-keep", self.env_with_cache_root())
        self.assertEqual(result.returncode, 0, result.stderr)
        content = (root / ".worktrees" / "envrc-keep" / ".envrc").read_text(encoding="utf-8")
        self.assertEqual(content, "export TRACKED_SENTINEL=yes\n")

    def test_team_uses_epic_head_not_main(self) -> None:
        root = self.make_repo()
        epic = self.create_worktree(root, "epic-10", self.env_with_cache_root())
        self.assertEqual(epic.returncode, 0, epic.stderr)
        epic_path = root / ".worktrees" / "epic-10"
        (epic_path / "epic-work.txt").write_text("epic\n", encoding="utf-8")
        self.git("add", ".", cwd=epic_path)
        self.git("commit", "-m", "divergent epic work", cwd=epic_path)
        epic_head = self.git("rev-parse", "HEAD", cwd=epic_path)
        main_head = self.git("rev-parse", "main", cwd=root)
        self.assertNotEqual(epic_head, main_head)
        task = self.run_tool(TEAM_CREATE, ["epic-10-task-B"], epic_path, self.env_with_cache_root())
        self.assertEqual(task.returncode, 0, task.stderr)
        task_path = root / ".worktrees" / "epic-10-task-B"
        self.assertTrue(task_path.is_dir(), "team worktrees are created flat under the main root")
        self.assertEqual(self.git("branch", "--show-current", cwd=task_path), "epic-10-task-B")
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=task_path), epic_head)
        self.assertFalse((epic_path / ".worktrees").exists())

    def test_team_refuses_dirty_and_main(self) -> None:
        root = self.make_repo()
        epic = self.create_worktree(root, "epic-11", self.env_with_cache_root())
        self.assertEqual(epic.returncode, 0, epic.stderr)
        from_main = self.run_tool(TEAM_CREATE, ["task-x"], root, self.env_with_cache_root())
        self.assertNotEqual(from_main.returncode, 0)
        epic_path = root / ".worktrees" / "epic-11"
        (epic_path / "uncommitted.txt").write_text("dirty\n", encoding="utf-8")
        dirty = self.run_tool(TEAM_CREATE, ["task-x"], epic_path, self.env_with_cache_root())
        self.assertNotEqual(dirty.returncode, 0)
        self.assertIn("dirty", dirty.stderr)

    def test_team_refuses_existing_branch(self) -> None:
        root = self.make_repo()
        epic = self.create_worktree(root, "epic-12", self.env_with_cache_root())
        self.assertEqual(epic.returncode, 0, epic.stderr)
        self.git("branch", "epic-12-task", cwd=root)
        task = self.run_tool(TEAM_CREATE, ["epic-12-task"], root / ".worktrees" / "epic-12", self.env_with_cache_root())
        self.assertNotEqual(task.returncode, 0)
        self.assertIn("Branch already exists", task.stderr)
        self.assertFalse((root / ".worktrees" / "epic-12-task").exists())


class WorktreeRemoveTests(ToolTestCase):
    def test_top_level_merged_branch(self) -> None:
        root = self.make_repo()
        created = self.create_worktree(root, "done", self.env_with_cache_root())
        self.assertEqual(created.returncode, 0, created.stderr)
        cache = self.cache / "done"
        self.assertTrue(cache.is_dir())
        removed = self.run_tool(REMOVE, ["done"], root, self.env_with_cache_root())
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertFalse((root / ".worktrees" / "done").exists())
        self.assertFalse(cache.exists())
        self.assertNotEqual(self.git_silent("rev-parse", "--verify", "--quiet", "refs/heads/done", cwd=root), 0)

    def test_preserves_squash_merged_branch(self) -> None:
        root = self.make_repo()
        created = self.create_worktree(root, "squashed", self.env_with_cache_root())
        self.assertEqual(created.returncode, 0, created.stderr)
        worktree = root / ".worktrees" / "squashed"
        (worktree / "feature.txt").write_text("feature\n", encoding="utf-8")
        self.git("add", ".", cwd=worktree)
        self.git("commit", "-m", "feature work", cwd=worktree)
        (root / "feature.txt").write_text("feature\n", encoding="utf-8")
        self.git("add", ".", cwd=root)
        self.git("commit", "-m", "squash landing", cwd=root)
        removed = self.run_tool(REMOVE, ["squashed"], root, self.env_with_cache_root())
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertIn("NOT deleted", removed.stdout)
        self.assertIn("git branch -D squashed", removed.stdout)
        self.assertTrue(self.git("rev-parse", "--verify", "refs/heads/squashed", cwd=root))

    def test_refuses_dirty_tracked_changes(self) -> None:
        root = self.make_repo()
        created = self.create_worktree(root, "dirty", self.env_with_cache_root())
        self.assertEqual(created.returncode, 0, created.stderr)
        worktree = root / ".worktrees" / "dirty"
        (worktree / "seed.txt").write_text("modified\n", encoding="utf-8")
        cache = self.cache / "dirty"
        removed = self.run_tool(REMOVE, ["dirty"], root, self.env_with_cache_root())
        self.assertNotEqual(removed.returncode, 0)
        self.assertIn("not clean", removed.stderr)
        self.assertEqual((worktree / "seed.txt").read_text(encoding="utf-8"), "modified\n")
        self.assertTrue(worktree.is_dir())
        self.assertTrue(cache.is_dir())

    def test_refuses_untracked_files(self) -> None:
        root = self.make_repo()
        created = self.create_worktree(root, "untracked", self.env_with_cache_root())
        self.assertEqual(created.returncode, 0, created.stderr)
        worktree = root / ".worktrees" / "untracked"
        (worktree / "notes.txt").write_text("keep\n", encoding="utf-8")
        cache = self.cache / "untracked"
        removed = self.run_tool(REMOVE, ["untracked"], root, self.env_with_cache_root())
        self.assertNotEqual(removed.returncode, 0)
        self.assertEqual((worktree / "notes.txt").read_text(encoding="utf-8"), "keep\n")
        self.assertTrue(worktree.is_dir())
        self.assertTrue(cache.is_dir())

    def test_team_leaves_branch(self) -> None:
        root = self.make_repo()
        epic = self.create_worktree(root, "epic-13", self.env_with_cache_root())
        self.assertEqual(epic.returncode, 0, epic.stderr)
        task = self.run_tool(TEAM_CREATE, ["epic-13-task"], root / ".worktrees" / "epic-13", self.env_with_cache_root())
        self.assertEqual(task.returncode, 0, task.stderr)
        removed = self.run_tool(TEAM_REMOVE, ["epic-13-task"], root / ".worktrees" / "epic-13", self.env_with_cache_root())
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertFalse((root / ".worktrees" / "epic-13-task").exists())
        self.assertTrue(self.git("rev-parse", "--verify", "refs/heads/epic-13-task", cwd=root))
        self.assertFalse((self.cache / "epic-13-task").exists())

    def test_team_refuses_self_removal(self) -> None:
        root = self.make_repo()
        epic = self.create_worktree(root, "epic-14", self.env_with_cache_root())
        self.assertEqual(epic.returncode, 0, epic.stderr)
        removed = self.run_tool(TEAM_REMOVE, ["epic-14"], root / ".worktrees" / "epic-14", self.env_with_cache_root())
        self.assertNotEqual(removed.returncode, 0)
        self.assertIn("epic worktree you are standing in", removed.stderr)
        self.assertTrue((root / ".worktrees" / "epic-14").is_dir())

    def test_refuses_unregistered_directory(self) -> None:
        root = self.make_repo()
        ghost = root / ".worktrees" / "ghost"
        ghost.mkdir(parents=True)
        (ghost / "data.txt").write_text("keep me\n", encoding="utf-8")
        removed = self.run_tool(REMOVE, ["ghost"], root, self.env_with_cache_root())
        self.assertNotEqual(removed.returncode, 0)
        self.assertTrue(ghost.is_dir())

    def test_team_refuses_from_main(self) -> None:
        root = self.make_repo()
        removed = self.run_tool(TEAM_REMOVE, ["nope"], root, self.env_with_cache_root())
        self.assertNotEqual(removed.returncode, 0)


if __name__ == "__main__":
    unittest.main()
