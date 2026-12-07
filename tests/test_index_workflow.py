"""Index update/check/repair against a real local fixture git repository."""
import unittest
from pathlib import Path

from anvil import RepoIndex
from scripts import update_index
from tests.helpers import TempAnvilRoot, commit_all, git_available, init_git_repo


@unittest.skipUnless(git_available(), "git is required for the index workflow test")
class TestLocalIndexWorkflow(unittest.TestCase):
    def setUp(self) -> None:
        self.anvil = TempAnvilRoot(self)
        self.central = self.anvil.tmp / "central"
        self.central.mkdir()
        update_index.init_db(self.central / "index.db").close()
        (self.central / "submissions").mkdir()
        (self.central / "scripts").mkdir()
        (self.central / "tests").mkdir()
        (self.central / "examples").mkdir()
        (self.central / ".github").mkdir()
        (self.central / "README.md").write_text("fixture\n", encoding="utf-8")
        init_git_repo(self.central)
        self.url = self.central.as_uri()

    def make_index(self) -> RepoIndex:
        return RepoIndex(index_dir=self.anvil.index, repo_url=self.url)

    def test_update_check_repair_round_trip(self) -> None:
        index = self.make_index()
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
        index = self.make_index()
        index.repair()
        (self.central / "README.md").write_text("updated\n", encoding="utf-8")
        commit_all(self.central, "update")
        index.update()
        self.assertEqual((self.anvil.index / "README.md").read_text(encoding="utf-8"), "updated\n")


if __name__ == "__main__":
    unittest.main()
