"""Shared test helpers: isolate Anvil's directories under a temporary root."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


class TempAnvilRoot:
    """Create a real temporary Anvil installation root for one test."""

    def __init__(self, testcase: unittest.TestCase) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="anvil-test-"))
        testcase.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = self.tmp / ".anvil"
        self.index = self.root / "index"
        self.build = self.root / "build"
        self.install = self.root / "opt"
        self.bin = self.root / "bin"
        for directory in (self.root, self.index, self.build, self.install, self.bin):
            directory.mkdir(parents=True, exist_ok=True)

    def make_install_bin(self, name: str = "tool", content: str = "#!/bin/sh\necho ok\n") -> Path:
        package = self.install / "demo"
        bin_dir = package / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        target = bin_dir / name
        target.write_text(content, encoding="utf-8")
        if os.name != "nt":
            target.chmod(0o755)
        return target


def git_available() -> bool:
    return shutil.which("git") is not None


def init_git_repo(path: Path) -> None:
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


def write_formula_project(project: Path, name: str = "hello") -> None:
    """Write a runnable package-author build fixture into ``project``."""
    from anvil import shell_quote
    import sys

    import json

    project.mkdir(parents=True, exist_ok=True)
    (project / "make_bin.py").write_text(MAKE_BIN_SCRIPT, encoding="utf-8")
    (project / "anvil.json").write_text(
        json.dumps(
            {
                "name": name,
                "binaries": ["hello"],
                "build": {
                    "common": [f"{shell_quote(sys.executable)} make_bin.py {{PREFIX}}"],
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )


def commit_all(path: Path, message: str) -> None:
    subprocess.run(
        ["git", "-c", "user.email=test@example.invalid", "-c", "user.name=Anvil Test", "add", "-A"],
        cwd=path,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "-c", "user.email=test@example.invalid", "-c", "user.name=Anvil Test", "commit", "-m", message],
        cwd=path,
        check=True,
        capture_output=True,
        text=True,
    )
