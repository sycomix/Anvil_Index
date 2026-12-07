"""CLI surface checks used to keep README and argparse in sync."""
import subprocess
import sys
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent
ANVIL = REPO_ROOT / "anvil.py"


class TestCliSurface(unittest.TestCase):
    def run_help(self, *args: str) -> str:
        completed = subprocess.run(
            [sys.executable, str(ANVIL), *args, "--help"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return completed.stdout

    def test_documented_commands_exist(self) -> None:
        help_text = self.run_help()
        for command in (
            "forge", "submit", "search", "uninstall", "update", "list",
            "index", "housekeeping",
        ):
            self.assertIn(command, help_text)

    def test_forge_flags_exist(self) -> None:
        help_text = self.run_help("forge")
        for flag in ("--msvc-runtime", "--force-pic", "--prebuilt-release", "--no-release-check"):
            self.assertIn(flag, help_text)

    def test_index_subcommands_exist(self) -> None:
        help_text = self.run_help("index")
        self.assertIn("repair", help_text)
        self.assertIn("check", help_text)


if __name__ == "__main__":
    unittest.main()
