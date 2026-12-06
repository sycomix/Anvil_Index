"""Binary-link behaviour for Unix symlinks and Windows shims."""
import os
import unittest
from pathlib import Path
from unittest import mock

import anvil
from anvil import Anvil
from tests.helpers import TempAnvilRoot


class TestUnixLinking(unittest.TestCase):
    def setUp(self) -> None:
        self.anvil = TempAnvilRoot(self)
        self.a = Anvil()
        self.src = self.anvil.make_install_bin("tool")

    def test_creates_symlink_and_replaces_stale_file(self) -> None:
        dest = self.anvil.bin / "tool"
        dest.write_text("stale", encoding="utf-8")

        def fake_symlink(src: str, dst: str) -> None:
            Path(dst).write_text(f"link:{src}", encoding="utf-8")

        with mock.patch("anvil.os.name", "posix"), mock.patch(
            "anvil.os.symlink", side_effect=fake_symlink
        ) as symlink:
            self.a._link_binaries(self.anvil.install / "demo", [])
        self.assertTrue(dest.exists())
        self.assertEqual(dest.read_text(encoding="utf-8"), f"link:{self.src.resolve()}")
        symlink.assert_called_once_with(str(self.src.resolve()), str(dest))

    def test_refuses_to_replace_a_directory(self) -> None:
        dest = self.anvil.bin / "tool"
        dest.mkdir()
        with mock.patch("anvil.os.name", "posix"), mock.patch("anvil.os.symlink") as symlink:
            self.a._link_binaries(self.anvil.install / "demo", [])
        self.assertTrue(dest.is_dir())
        symlink.assert_not_called()

    @unittest.skipIf(os.name == "nt", "real symlinks require Unix privileges on Windows")
    def test_real_symlink_is_created(self) -> None:
        self.a._link_binaries(self.anvil.install / "demo", [])
        dest = self.anvil.bin / "tool"
        self.assertTrue(dest.is_symlink())
        self.assertEqual(dest.resolve(), self.src.resolve())


class TestWindowsShim(unittest.TestCase):
    def setUp(self) -> None:
        self.anvil = TempAnvilRoot(self)
        self.a = Anvil()
        self.src = self.anvil.make_install_bin("tool with space")

    def test_shim_quotes_target_and_forwards_args(self) -> None:
        with mock.patch("anvil.os.name", "nt"):
            self.a._link_binaries(self.anvil.install / "demo", [])
        shim = self.anvil.bin / "tool with space.bat"
        self.assertTrue(shim.exists())
        content = shim.read_text(encoding="utf-8")
        self.assertIn("@echo off", content)
        self.assertIn(f'"{self.src.resolve()}" %*', content)

    def test_shim_replaces_stale_file(self) -> None:
        shim = self.anvil.bin / "tool with space.bat"
        shim.write_text("old shim", encoding="utf-8")
        with mock.patch("anvil.os.name", "nt"):
            self.a._link_binaries(self.anvil.install / "demo", [])
        self.assertIn("%*", shim.read_text(encoding="utf-8"))
        self.assertNotIn("old shim", shim.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
