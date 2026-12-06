"""Real binary-link behaviour for the host platform (no platform patching)."""
import os
import subprocess
import unittest
from pathlib import Path

from anvil import Anvil
from tests.helpers import TempAnvilRoot


@unittest.skipIf(os.name == "nt", "requires a POSIX host; Windows uses .bat shims")
class TestUnixLinking(unittest.TestCase):
    def setUp(self) -> None:
        self.anvil = TempAnvilRoot(self)
        self.a = Anvil(root=self.anvil.root)
        self.src = self.anvil.make_install_bin("tool")

    def test_creates_real_symlink(self) -> None:
        self.a._link_binaries(self.anvil.install / "demo", [])
        dest = self.anvil.bin / "tool"
        self.assertTrue(dest.is_symlink())
        self.assertEqual(dest.resolve(), self.src.resolve())

    def test_replaces_stale_symlink(self) -> None:
        dest = self.anvil.bin / "tool"
        stale = self.anvil.tmp / "stale"
        stale.write_text("stale", encoding="utf-8")
        os.symlink(str(stale), str(dest))
        self.a._link_binaries(self.anvil.install / "demo", [])
        self.assertTrue(dest.is_symlink())
        self.assertEqual(dest.resolve(), self.src.resolve())

    def test_refuses_to_replace_a_directory(self) -> None:
        dest = self.anvil.bin / "tool"
        dest.mkdir()
        self.a._link_binaries(self.anvil.install / "demo", [])
        self.assertTrue(dest.is_dir())
        self.assertFalse(dest.is_symlink())


@unittest.skipUnless(os.name == "nt", "requires Windows .bat shims")
class TestWindowsShim(unittest.TestCase):
    def setUp(self) -> None:
        self.anvil = TempAnvilRoot(self)
        self.a = Anvil(root=self.anvil.root)
        self.src = self.anvil.make_install_bin(
            "tool with space.bat", content="@echo off\r\necho ok\r\n"
        )

    def test_shim_quotes_target_and_runs(self) -> None:
        self.a._link_binaries(self.anvil.install / "demo", [])
        shim = self.anvil.bin / "tool with space.bat"
        self.assertTrue(shim.exists())
        content = shim.read_text(encoding="utf-8")
        self.assertIn("@echo off", content)
        self.assertIn(f'"{self.src.resolve()}" %*', content)
        completed = subprocess.run(["cmd", "/c", str(shim)], capture_output=True, text=True)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("ok", completed.stdout)

    def test_shim_replaces_stale_file(self) -> None:
        shim = self.anvil.bin / "tool with space.bat"
        shim.write_text("old shim", encoding="utf-8")
        self.a._link_binaries(self.anvil.install / "demo", [])
        content = shim.read_text(encoding="utf-8")
        self.assertIn("%*", content)
        self.assertNotIn("old shim", content)

    def test_refuses_to_replace_a_directory(self) -> None:
        shim = self.anvil.bin / "tool with space.bat"
        shim.mkdir()
        self.a._link_binaries(self.anvil.install / "demo", [])
        self.assertTrue(shim.is_dir())
        self.assertFalse(shim.is_file())


if __name__ == "__main__":
    unittest.main()
