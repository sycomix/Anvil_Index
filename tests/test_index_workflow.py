"""Index update/check/repair against a local fixture git repository."""
import shutil
import unittest
from pathlib import Path
from unittest import mock

from anvil import RepoIndex
from scripts import update_index
from tests.helpers import TempAnvilRoot, git_available, init_git_repo


@unittest.skipUnless(git_available(), "git is required for the index workflow test")
class TestLocalIndexWorkflow(unittest.TestCase):
    def setUp(self) -> None:
        self.anvil = TempAnvilRoot(self)
        self.central = self.anvil.tmp / "central"
        self.central.mkdir()
        update_index.init_db(self.central / "index.db").close()
        (self.central / "submissions").mkdir()
        (self.central / "scripts").mkdir()
        (self.central / "README.md").write_text("fixture\n", encoding="utf-8")
        init_git_repo(self.central)
        self.url = self.central.as_uri()

    def test_update_check_repair_round_trip(self) -> None:
        with mock.patch("anvil.INDEX_REPO_URL", self.url):
            index = RepoIndex()
            index.update()
            self.assertTrue((self.anvil.index / ".git").exists())
            ok, issues = index.check()
            self.assertTrue(ok, issues)

            (self.anvil.index / "junk.txt").write_text("junk", encoding="utf-8")
            ok, issues = index.check()
            self.assertFalse(ok)
            self.assertTrue(any("junk.txt" in issue for issue in issues))

            index.repair()
            ok, issues = index.check()
            self.assertTrue(ok, issues)
            self.assertFalse((self.anvil.index / "junk.txt").exists())

    def test_update_pulls_from_fixture(self) -> None:
        with mock.patch("anvil.INDEX_REPO_URL", self.url):
            index = RepoIndex()
            index.repair()
            (self.central / "README.md").write_text("updated\n", encoding="utf-8")
            import subprocess

            subprocess.run(
                ["git", "-c", "user.email=test@example.invalid", "-c", "user.name=Anvil Test", "add", "-A"],
                cwd=self.central, check=True, capture_output=True, text=True,
            )
            subprocess.run(
                ["git", "-c", "user.email=test@example.invalid", "-c", "user.name=Anvil Test", "commit", "-m", "update"],
                cwd=self.central, check=True, capture_output=True, text=True,
            )
            index.update()
            self.assertEqual((self.anvil.index / "README.md").read_text(encoding="utf-8"), "updated\n")


if __name__ == "__main__":
    unittest.main()
