"""Anvil-internal commands must use argv without a shell; build steps may use one."""
import unittest
from unittest import mock

import anvil
from anvil import Anvil, AutoBuilder, ValidationError, run_argv, run_cmd, validate_repo_url
from tests.helpers import TempAnvilRoot


class TestExecutionBoundaries(unittest.TestCase):
    def test_run_argv_never_uses_a_shell(self) -> None:
        completed = mock.Mock(returncode=0, stdout="")
        with mock.patch("anvil.subprocess.run", return_value=completed) as run:
            run_argv(["git", "clone", "https://example.com/repo;rm -rf /", "."], verbose=False)
        args, kwargs = run.call_args
        self.assertEqual(args[0], ["git", "clone", "https://example.com/repo;rm -rf /", "."])
        self.assertFalse(kwargs["shell"])

    def test_run_cmd_is_explicitly_the_package_author_shell_path(self) -> None:
        completed = mock.Mock(returncode=0, stdout="")
        with mock.patch("anvil.subprocess.run", return_value=completed) as run:
            run_cmd("echo hello && echo world", verbose=False)
        _, kwargs = run.call_args
        self.assertTrue(kwargs["shell"])

    def test_git_clone_uses_argv(self) -> None:
        holder = TempAnvilRoot(self)
        a = Anvil()
        with mock.patch("anvil.run_argv", return_value="") as run, mock.patch(
            "anvil.AutoBuilder.detect", return_value=([], [], {})
        ):
            a.forge("https://example.com/user/repo.git")
        clone_calls = [call for call in run.call_args_list if call.args and call.args[0][:2] == ["git", "clone"]]
        self.assertEqual(len(clone_calls), 1)
        self.assertEqual(clone_calls[0].args[0][-2:], ["https://example.com/user/repo.git", "."])
        self.assertFalse((holder.build / "repo").exists())


class TestDependencyValidation(unittest.TestCase):
    def test_shell_metacharacters_are_rejected_before_package_manager(self) -> None:
        with mock.patch("anvil.run_argv") as run:
            with self.assertRaises(ValidationError):
                AutoBuilder.install_build_dependencies(["ncurses; rm -rf /"])
        run.assert_not_called()

    def test_option_like_dependency_is_rejected(self) -> None:
        with mock.patch("anvil.run_argv") as run:
            with self.assertRaises(ValidationError):
                AutoBuilder.install_build_dependencies(["-y"])
        run.assert_not_called()

    def test_valid_dependencies_are_passed_as_separate_arguments(self) -> None:
        with mock.patch("anvil.platform.system", return_value="Linux"), mock.patch(
            "anvil.run_argv"
        ) as run:
            AutoBuilder.install_build_dependencies(["ncurses", "pkg-config"])
        install_call = [call for call in run.call_args_list if "install" in call.args[0]]
        self.assertEqual(install_call[0].args[0], ["sudo", "apt-get", "install", "-y", "ncurses", "pkg-config"])


class TestRepositoryUrlValidation(unittest.TestCase):
    def test_shell_injection_is_rejected(self) -> None:
        for url in (
            "https://example.com/repo.git; rm -rf /",
            "https://example.com/repo.git && whoami",
            "--upload-pack=touch /tmp/pwned",
            "https://example.com/$(whoami)",
        ):
            with self.subTest(url=url):
                with self.assertRaises(ValidationError):
                    validate_repo_url(url)


if __name__ == "__main__":
    unittest.main()
