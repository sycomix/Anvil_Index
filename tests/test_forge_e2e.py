"""End-to-end fixture forge, search, link and uninstall test."""
import os
import subprocess
import unittest

from anvil import Anvil
from tests.helpers import TempAnvilRoot, write_formula_project


class TestForgeEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self.anvil = TempAnvilRoot(self)
        self.project = self.anvil.tmp / "hello"
        write_formula_project(self.project, name="hello")

    def test_forge_search_run_uninstall(self) -> None:
        a = Anvil(root=self.anvil.root)
        a.auto_submit = False
        a.forge(str(self.project), check_release=False)

        install_path = self.anvil.install / "hello"
        self.assertTrue(install_path.exists())
        if os.name == "nt":
            link = self.anvil.bin / "hello.bat"
        else:
            link = self.anvil.bin / "hello"
        self.assertTrue(link.exists(), f"expected link at {link}")

        if os.name == "nt":
            completed = subprocess.run(["cmd", "/c", str(link)], capture_output=True, text=True)
        else:
            completed = subprocess.run([str(link)], capture_output=True, text=True)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("hello-from-anvil", completed.stdout)

        a.index.add_local("hello", "https://example.com/hello.git")
        self.assertTrue(any(row[0] == "hello" for row in a.index.search("hello")))

        a.uninstall("hello")
        self.assertFalse(install_path.exists())
        self.assertFalse(link.exists())

    def test_uninstall_traversal_is_refused(self) -> None:
        outside = self.anvil.tmp / "outside"
        outside.mkdir()
        a = Anvil(root=self.anvil.root)
        a.uninstall("../outside")
        self.assertTrue(outside.exists())


if __name__ == "__main__":
    unittest.main()
