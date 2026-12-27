from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


CHECKER = Path(__file__).resolve().parents[1] / "check-agents-md.sh"


class CheckAgentsTests(unittest.TestCase):
    def test_limits_inventory_and_scan_boundaries(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            tools = root / "tools"
            tools.mkdir()
            checker = tools / CHECKER.name
            shutil.copyfile(CHECKER, checker)
            instruction = tools / "AGENTS.md"
            instruction.write_text("**Table maintenance rule (binding):** Keep entries concise.\n| `check-agents-md.sh` | Check instructions. |\n")
            ignored = root / ".worktrees" / "task"
            ignored.mkdir(parents=True)
            (ignored / "AGENTS.md").write_text("line\n" * 401)
            document = root / "AGENTS.md"

            def run():
                return subprocess.run(["bash", str(checker)], cwd=temporary, capture_output=True, text=True, timeout=10)

            document.write_text("---\npolytoken: true\n---\n" + "line\n" * 400)
            result = run()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Checked 2 instruction", result.stdout)
            document.write_text("line\n" * 401)
            self.assertIn("401 body lines", run().stderr)
            document.write_text("---\nunclosed\n")
            self.assertIn("unclosed frontmatter", run().stderr)
            document.write_text("Valid\n")
            instruction.write_text("**Table maintenance rule (binding):** Keep entries concise.\n| `missing.sh` | Missing. |\n")
            self.assertIn("missing or out-of-scope inventory file", run().stderr)
            instruction.unlink()
            self.assertIn("Required instruction file missing", run().stderr)


if __name__ == "__main__":
    unittest.main()
