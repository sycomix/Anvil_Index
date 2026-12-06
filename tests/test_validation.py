"""Package-name, URL, containment and safe-deletion tests."""
import unittest
from pathlib import Path

import anvil
from anvil import (
    HOME,
    ValidationError,
    is_within,
    safe_rmtree,
    validate_dependency_name,
    validate_package_name,
    validate_repo_url,
)
from tests.helpers import TempAnvilRoot


class TestPackageNameValidation(unittest.TestCase):
    def test_accepts_normal_package_names(self) -> None:
        for name in ("hello", "Tensor-Engine", "nvm-windows", "pkg_1", "c++", "a.b"):
            self.assertEqual(validate_package_name(name), name)

    def test_rejects_traversal_absolute_and_separator_names(self) -> None:
        for name in (
            "", "   ", ".", "..", "../outside", "a/b", "a\\b", "/absolute",
            "C:\\absolute", "-option", "a\x00b",
        ):
            with self.subTest(name=name):
                with self.assertRaises(ValidationError):
                    validate_package_name(name)

    def test_dependency_names_reject_shell_metacharacters(self) -> None:
        for name in ("ncurses", "pkg-config", "g++", "python3.12"):
            self.assertEqual(validate_dependency_name(name), name)
        for name in ("pkg;rm", "pkg && rm", "-y", "pkg/name", "pkg name", "$(x)"):
            with self.subTest(name=name):
                with self.assertRaises(ValidationError):
                    validate_dependency_name(name)


class TestRepoUrlValidation(unittest.TestCase):
    def test_accepts_intended_schemes(self) -> None:
        for url in (
            "https://github.com/user/repo.git",
            "http://example.com/user/repo",
            "ssh://git@example.com/user/repo.git",
            "git://example.com/user/repo.git",
            "git@github.com:user/repo.git",
            "file:///tmp/repo",
        ):
            with self.subTest(url=url):
                self.assertEqual(validate_repo_url(url), url)

    def test_rejects_option_like_and_unknown_schemes(self) -> None:
        for url in (
            "--upload-pack=evil",
            "https://example.com/repo.git;rm -rf /",
            "javascript:alert(1)",
            "ftp://example.com/repo",
            "https:///no-host",
            "https://example.com",
            "git@github.com:",
        ):
            with self.subTest(url=url):
                with self.assertRaises(ValidationError):
                    validate_repo_url(url)


class TestContainment(unittest.TestCase):
    def setUp(self) -> None:
        self.anvil = TempAnvilRoot(self)

    def test_is_within_is_strict(self) -> None:
        parent = self.anvil.tmp / "parent"
        child = parent / "child"
        outside = self.anvil.tmp / "outside"
        child.mkdir(parents=True)
        outside.mkdir()
        self.assertTrue(is_within(parent, child))
        self.assertFalse(is_within(parent, parent))
        self.assertFalse(is_within(parent, outside))
        self.assertFalse(is_within(parent, parent / ".." / "outside"))

    def test_safe_rmtree_refuses_critical_paths(self) -> None:
        sentinel = self.anvil.root / "DO_NOT_DELETE"
        sentinel.write_text("keep", encoding="utf-8")
        safe_rmtree(self.anvil.root)
        self.assertTrue(sentinel.exists())
        safe_rmtree(HOME)
        self.assertTrue(HOME.exists())
        safe_rmtree(Path("/"))
        self.assertTrue(Path("/").exists())

    def test_safe_rmtree_requires_allowed_parent(self) -> None:
        parent = self.anvil.tmp / "allowed"
        inside = parent / "inside"
        outside = self.anvil.tmp / "outside"
        parent.mkdir()
        inside.mkdir()
        outside.mkdir()
        safe_rmtree(outside, allowed_parent=parent)
        self.assertTrue(outside.exists())
        safe_rmtree(inside, allowed_parent=parent)
        self.assertFalse(inside.exists())
        safe_rmtree(parent, allowed_parent=parent)
        self.assertTrue(parent.exists())


if __name__ == "__main__":
    unittest.main()
