"""Submission ingestion validation and overwrite-protection tests."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from scripts import update_index


class TestSubmissionIngestion(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="anvil-submissions-"))
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)
        self.subs = self.tmp / "submissions"
        self.subs.mkdir()
        self.db = self.tmp / "index.db"

    def write(self, name: str, payload: object) -> Path:
        path = self.subs / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def rows(self):
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute("SELECT name, url, normalized_url, description FROM repositories").fetchall()
        finally:
            conn.close()

    def test_valid_submission_is_ingested_and_removed(self) -> None:
        path = self.write("hello.json", {
            "name": "hello", "url": "https://github.com/user/hello.git", "description": "Hi",
        })
        self.assertEqual(update_index.process_submissions(self.subs, self.db), 1)
        self.assertFalse(path.exists())
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "hello")
        self.assertEqual(rows[0][2], "https://github.com/user/hello")

    def test_schema_matches_client(self) -> None:
        conn = update_index.init_db(self.db)
        columns = [row[1] for row in conn.execute("PRAGMA table_info(repositories)").fetchall()]
        self.assertEqual(columns, ["name", "url", "normalized_url", "description"])
        indexes = [row[1] for row in conn.execute("PRAGMA index_list(repositories)").fetchall()]
        self.assertIn("idx_repositories_normalized_url", indexes)
        conn.close()

    def test_same_name_same_url_updates_description(self) -> None:
        self.write("hello.json", {"name": "hello", "url": "https://github.com/user/hello", "description": "old"})
        update_index.process_submissions(self.subs, self.db)
        path = self.write("hello.json", {"name": "hello", "url": "git@github.com:user/hello.git", "description": "new"})
        self.assertEqual(update_index.process_submissions(self.subs, self.db), 1)
        self.assertFalse(path.exists())
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][3], "new")

    def test_same_name_different_url_cannot_overwrite(self) -> None:
        self.write("hello.json", {"name": "hello", "url": "https://github.com/user/hello"})
        update_index.process_submissions(self.subs, self.db)
        path = self.write("hello.json", {"name": "hello", "url": "https://github.com/attacker/evil"})
        self.assertEqual(update_index.process_submissions(self.subs, self.db), 0)
        self.assertTrue(path.exists())
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][1], "https://github.com/user/hello")

    def test_duplicate_url_under_different_name_is_rejected(self) -> None:
        self.write("hello.json", {"name": "hello", "url": "https://github.com/user/hello"})
        update_index.process_submissions(self.subs, self.db)
        path = self.write("alias.json", {"name": "alias", "url": "git@github.com:user/hello.git"})
        self.assertEqual(update_index.process_submissions(self.subs, self.db), 0)
        self.assertTrue(path.exists())
        self.assertEqual(len(self.rows()), 1)

    def test_malformed_url_stays_visible(self) -> None:
        path = self.write("bad.json", {"name": "bad", "url": "javascript:alert(1)"})
        self.assertEqual(update_index.process_submissions(self.subs, self.db), 0)
        self.assertTrue(path.exists())
        self.assertEqual(self.rows(), [])

    def test_traversal_name_stays_visible(self) -> None:
        path = self.write("evil.json", {"name": "../outside", "url": "https://github.com/user/repo"})
        self.assertEqual(update_index.process_submissions(self.subs, self.db), 0)
        self.assertTrue(path.exists())
        self.assertEqual(self.rows(), [])

    def test_invalid_json_stays_visible(self) -> None:
        path = self.subs / "broken.json"
        path.write_text("{not json", encoding="utf-8")
        self.assertEqual(update_index.process_submissions(self.subs, self.db), 0)
        self.assertTrue(path.exists())


if __name__ == "__main__":
    unittest.main()
