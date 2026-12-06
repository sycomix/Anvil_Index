"""Shared test helpers: isolate Anvil's global directories in a temp root."""
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import anvil


class TempAnvilRoot:
    """Patch anvil's module-level directory constants for one test."""

    def __init__(self, testcase: unittest.TestCase) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="anvil-test-"))
        testcase.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = self.tmp / ".anvil"
        self.index = self.root / "index"
        self.build = self.root / "build"
        self.install = self.root / "opt"
        self.bin = self.root / "bin"
        patcher = mock.patch.multiple(
            anvil,
            ANVIL_ROOT=self.root,
            INDEX_DIR=self.index,
            BUILD_DIR=self.build,
            INSTALL_DIR=self.install,
            BIN_DIR=self.bin,
        )
        patcher.start()
        testcase.addCleanup(patcher.stop)
        for directory in (self.root, self.index, self.build, self.install, self.bin):
            directory.mkdir(parents=True, exist_ok=True)

    def make_install_bin(self, name: str = "tool", content: str = "#!/bin/sh\necho ok\n") -> Path:
        package = self.install / "demo"
        bin_dir = package / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        target = bin_dir / name
        target.write_text(content, encoding="utf-8")
        if __import__("os").name != "nt":
            target.chmod(0o755)
        return target


def git_available() -> bool:
    return shutil.which("git") is not None


def init_git_repo(path: Path) -> None:
    import subprocess

    subprocess.run(["git", "init"], cwd=path, check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "-c", "user.email=test@example.invalid", "-c", "user.name=Anvil Test", "add", "-A"],
        cwd=path,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "-c", "user.email=test@example.invalid", "-c", "user.name=Anvil Test", "commit", "-m", "fixture"],
        cwd=path,
        check=True,
        capture_output=True,
        text=True,
    )
