"""AutoBuilder precedence, platform sections and quoting tests."""
import json
import tempfile
import unittest
from pathlib import Path

import anvil
from anvil import AutoBuilder, shell_quote


class TestDetectionPrecedence(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="anvil-detect-"))
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)
        self.prefix = self.tmp / "prefix with space"

    def test_anvil_json_wins(self) -> None:
        (self.tmp / "anvil.json").write_text(
            json.dumps({"build": {"common": ["echo formula"]}}), encoding="utf-8"
        )
        (self.tmp / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
        steps, _, _ = AutoBuilder.detect(self.tmp, self.prefix, system="Linux")
        self.assertEqual(steps, ["echo formula"])

    def test_pyproject_wins_over_requirements(self) -> None:
        (self.tmp / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
        (self.tmp / "requirements.txt").write_text("requests\n", encoding="utf-8")
        steps, _, _ = AutoBuilder.detect(self.tmp, self.prefix, system="Linux")
        self.assertIn("pip install .", steps[0])
        self.assertNotIn("requirements.txt", steps[0])

    def test_setup_py_wins_over_requirements(self) -> None:
        (self.tmp / "setup.py").write_text("from setuptools import setup\n", encoding="utf-8")
        (self.tmp / "requirements.txt").write_text("requests\n", encoding="utf-8")
        steps, _, _ = AutoBuilder.detect(self.tmp, self.prefix, system="Linux")
        self.assertIn("pip install .", steps[0])
        self.assertNotIn("requirements.txt", steps[0])

    def test_cmake_wins_over_makefile(self) -> None:
        (self.tmp / "CMakeLists.txt").write_text("project(x)\n", encoding="utf-8")
        (self.tmp / "Makefile").write_text("all:\n\ttrue\n", encoding="utf-8")
        steps, _, _ = AutoBuilder.detect(self.tmp, self.prefix, system="Linux")
        self.assertTrue(any("cmake .." in str(step) for step in steps))
        self.assertNotIn("make", str(steps[0]))

    def test_install_prefix_with_spaces_is_quoted(self) -> None:
        (self.tmp / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
        steps, _, _ = AutoBuilder.detect(self.tmp, self.prefix, system="Linux")
        self.assertIn(shell_quote(self.prefix), steps[0])


class TestFormulaSections(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="anvil-formula-"))
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)
        self.prefix = self.tmp / "prefix"
        self.formula = {
            "build": {
                "common": ["echo common"],
                "windows": ["echo windows"],
                "linux": ["echo linux"],
            },
            "dependencies": ["ncurses"],
        }
        (self.tmp / "anvil.json").write_text(json.dumps(self.formula), encoding="utf-8")

    def test_platform_section_replaces_common(self) -> None:
        windows_steps, _, _ = AutoBuilder.detect(self.tmp, self.prefix, system="Windows")
        linux_steps, _, _ = AutoBuilder.detect(self.tmp, self.prefix, system="Linux")
        self.assertEqual(windows_steps, ["echo windows"])
        self.assertEqual(linux_steps, ["echo linux"])

    def test_unknown_platform_falls_back_to_common(self) -> None:
        steps, _, _ = AutoBuilder.detect(self.tmp, self.prefix, system="FreeBSD")
        self.assertEqual(steps, ["echo common"])

    def test_dependencies_are_warned_about_not_silently_ignored(self) -> None:
        with self.assertLogs("anvil", level="WARNING") as captured:
            AutoBuilder.detect(self.tmp, self.prefix, system="Linux")
        self.assertTrue(any("dependencies" in line for line in captured.output))


if __name__ == "__main__":
    unittest.main()
