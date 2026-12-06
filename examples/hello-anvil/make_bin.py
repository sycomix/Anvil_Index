"""Create a tiny executable in the Anvil install prefix for the example formula."""
import os
import stat
import sys
from pathlib import Path

prefix = Path(sys.argv[1])
bin_dir = prefix / "bin"
bin_dir.mkdir(parents=True, exist_ok=True)
if os.name == "nt":
    target = bin_dir / "hello-anvil.bat"
    target.write_text("@echo off\necho hello from Anvil\n", encoding="utf-8")
else:
    target = bin_dir / "hello-anvil"
    target.write_text("#!/bin/sh\necho hello from Anvil\n", encoding="utf-8")
    target.chmod(target.stat().st_mode | stat.S_IXUSR)
