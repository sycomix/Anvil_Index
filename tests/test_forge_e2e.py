"""End-to-end fixture forge, search, link and uninstall test."""
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

from anvil import Anvil, shell_quote
from tests.helpers import TempAnvilRoot


MAKE_BIN_SCRIPT = '''\
import os
import stat
import sys
from pathlib import Path

prefix = Path(sys.argv[1])
bin_dir = prefix / "bin"
bin_dir.mkdir(parents=True, exist_ok=True)
if os.name == "nt":
    target = bin_dir / "hello.bat"
    target.write_text("@echo off\\necho hello-from-anvil\\n", encoding="utf-8")
else:
    target = bin_dir / "hello"
    target.write_text("#!/bin/sh\\necho hello-from-anvil\\n", encoding="utf-8")
    target.chmod(target.stat().st_mode | stat.S_IXUSR)
'''


class TestForgeEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self.anvil = TempAnvilRoot(self)
        self.project = self.anvil.tmp / "hello"
        self.project.mkdir()
        (self.project / "make_bin.py").write_text(MAKE_BIN_SCRIPT, encoding="utf-8")
        (self.project / "anvil.json").write_text(
            json.dumps({
                "name": "hello",
                "binaries": ["hello"],
                "build": {
                    "common": [
                        f"{shell_quote(sys.executable)} make_bin.py {{PREFIX}}",
                    ]
                },
            }),
            encoding="utf-8",
        )

    def test_forge_search_run_uninstall(self) -> None:
        a = Anvil()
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
        a = Anvil()
        a.uninstall("../outside")
        self.assertTrue(outside.exists())


if __name__ == "__main__":
    unittest.main()
