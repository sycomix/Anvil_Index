"""RepoIndex normalization, schema migration and real health-check tests."""
import shutil
import sqlite3
import subprocess
import unittest

import anvil
from anvil import RepoIndex
from tests.helpers import TempAnvilRoot, git_available


class TestNormalizeUrl(unittest.TestCase):
    def test_https_ssh_git_suffix_slash_and_host_case(self) -> None:
        cases = {
            "https://github.com/User/Repo.git": "https://github.com/user/repo",
            "https://GitHub.com/User/Repo/": "https://github.com/user/repo",
            "https://github.com/User/Repo.git/": "https://github.com/user/repo",
            "git@GitHub.com:User/Repo.git": "https://github.com/user/repo",
            "ssh://git@GitHub.com/User/Repo.git": "https://github.com/user/repo",
            "http://GitHub.com/User/Repo": "https://github.com/user/repo",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(RepoIndex.normalize_url(raw), expected)

    def test_empty_url_is_returned_unchanged(self) -> None:
        self.assertIsNone(RepoIndex.normalize_url(None))
        self.assertEqual(RepoIndex.normalize_url(""), "")


@unittest.skipUnless(git_available(), "git is required for index health tests")
class TestIndexHealth(unittest.TestCase):
    def setUp(self) -> None:
        self.anvil = TempAnvilRoot(self)
        self.index = RepoIndex(index_dir=self.anvil.index)
        subprocess.run(["git", "init"], cwd=self.anvil.index, check=True, capture_output=True, text=True)

    def test_faithful_clone_layout_is_healthy(self) -> None:
        for name in ("submissions", "scripts", "tests", "examples", ".github"):
            (self.anvil.index / name).mkdir(exist_ok=True)
        for name in (
            "README.md", "anvil.py", "install.sh", "install.bat", "requirements.txt",
            "requirements-dev.txt", "mypy.ini", ".gitignore",
        ):
            (self.anvil.index / name).write_text("fixture\n", encoding="utf-8")
        ok, issues = self.index.check()
        self.assertTrue(ok, issues)

    def test_missing_git_is_reported(self) -> None:
        shutil.rmtree(self.anvil.index / ".git")
        ok, issues = self.index.check()
        self.assertFalse(ok)
        self.assertTrue(any(".git" in issue for issue in issues))

    def test_missing_database_is_reported(self) -> None:
        (self.anvil.index / "index.db").unlink()
        ok, issues = self.index.check()
        self.assertFalse(ok)
        self.assertTrue(any("index.db" in issue for issue in issues))

    def test_corrupt_database_is_reported(self) -> None:
        (self.anvil.index / "index.db").write_bytes(b"not a sqlite database")
        ok, issues = self.index.check()
        self.assertFalse(ok)
        self.assertTrue(any("index.db" in issue for issue in issues))

    def test_unexpected_top_level_entry_is_reported(self) -> None:
        (self.anvil.index / "junk.txt").write_text("junk", encoding="utf-8")
        ok, issues = self.index.check()
        self.assertFalse(ok)
        self.assertTrue(any("junk.txt" in issue for issue in issues))

    def test_non_work_tree_is_reported(self) -> None:
        bad = self.anvil.tmp / "not-a-work-tree"
        bad.mkdir()
        (bad / ".git").write_text("this is not a git directory\n", encoding="utf-8")
        index = RepoIndex(index_dir=bad)
        ok, issues = index.check()
        self.assertFalse(ok)
        self.assertTrue(
            any("rev-parse" in issue or "work tree" in issue for issue in issues),
            issues,
        )


class TestLocalAddIntegrity(unittest.TestCase):
    def setUp(self) -> None:
        self.anvil = TempAnvilRoot(self)
        self.index = RepoIndex(index_dir=self.anvil.index)

    def test_new_entry_is_added_once(self) -> None:
        self.assertTrue(self.index.add_local("hello", "https://github.com/user/hello.git"))
        self.assertFalse(self.index.add_local("hello", "git@github.com:user/hello.git"))
        self.assertFalse(self.index.add_local("alias", "https://github.com/user/hello"))
        self.assertEqual(self.index.get_url("hello"), "https://github.com/user/hello.git")

    def test_existing_name_with_different_url_is_refused(self) -> None:
        self.assertTrue(self.index.add_local("hello", "https://github.com/user/hello"))
        with self.assertRaises(anvil.ValidationError):
            self.index.add_local("hello", "https://github.com/attacker/evil")
        self.assertEqual(self.index.get_url("hello"), "https://github.com/user/hello")


class TestSchemaMigration(unittest.TestCase):
    def test_old_schema_is_migrated_with_normalized_url_and_index(self) -> None:
        holder = TempAnvilRoot(self)
        db_path = holder.index / "index.db"
        conn = sqlite3.connect(db_path)
        conn.execute("CREATE TABLE repositories (name text PRIMARY KEY, url text, description text)")
        conn.execute(
            "INSERT INTO repositories VALUES ('katana', 'https://github.com/projectdiscovery/katana.git', 'x')"
        )
        conn.commit()
        conn.close()

        RepoIndex(index_dir=holder.index)

        conn = sqlite3.connect(db_path)
        columns = [row[1] for row in conn.execute("PRAGMA table_info(repositories)").fetchall()]
        self.assertIn("normalized_url", columns)
        row = conn.execute("SELECT normalized_url FROM repositories WHERE name='katana'").fetchone()
        self.assertEqual(row[0], "https://github.com/projectdiscovery/katana")
        indexes = [row[1] for row in conn.execute("PRAGMA index_list(repositories)").fetchall()]
        self.assertIn("idx_repositories_normalized_url", indexes)
        conn.close()


if __name__ == "__main__":
    unittest.main()
