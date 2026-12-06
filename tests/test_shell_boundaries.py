"""Real subprocess checks for Anvil-internal argv execution and build shells."""
import os
import sys
import unittest

from anvil import (
    Anvil,
    AutoBuilder,
    ValidationError,
    run_argv,
    run_cmd,
    validate_repo_url,
)
from tests.helpers import TempAnvilRoot, init_git_repo, write_formula_project


class TestExecutionBoundaries(unittest.TestCase):
    def test_run_argv_passes_metacharacters_literally(self) -> None:
        payload = "value; touch SHOULD_NOT_EXIST && echo pwned"
        output = run_argv(
            [sys.executable, "-c", "import sys; print(sys.argv[1])", payload],
            verbose=False,
        )
        self.assertIn(payload, output)

    def test_run_cmd_is_explicitly_the_shell_path_for_build_steps(self) -> None:
        output = run_cmd("echo anvil-shell", verbose=False)
        self.assertIn("anvil-shell", output)

    def test_forge_clones_a_real_git_repository(self) -> None:
        holder = TempAnvilRoot(self)
        repo = holder.tmp / "cloned-project"
        write_formula_project(repo, name="cloned-project")
        init_git_repo(repo)

        a = Anvil(root=holder.root)
        a.auto_submit = False
        a.forge(repo.as_uri())

        install_path = holder.install / "cloned-project"
        self.assertTrue(install_path.exists())
        if os.name == "nt":
            link = holder.bin / "hello.bat"
        else:
            link = holder.bin / "hello"
        self.assertTrue(link.exists())


class TestDependencyValidation(unittest.TestCase):
    def test_shell_metacharacters_are_rejected_before_any_command(self) -> None:
        with self.assertRaises(ValidationError):
            AutoBuilder.dependency_commands("Linux", ["ncurses; rm -rf /"])

    def test_option_like_dependency_is_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            AutoBuilder.dependency_commands("Linux", ["-y"])

    def test_valid_dependencies_become_separate_argv_entries(self) -> None:
        commands = AutoBuilder.dependency_commands("Linux", ["ncurses", "pkg-config"])
        self.assertEqual(commands[0], ["sudo", "apt-get", "update"])
        self.assertEqual(
            commands[1],
            ["sudo", "apt-get", "install", "-y", "ncurses", "pkg-config"],
        )
        self.assertEqual(
            AutoBuilder.dependency_commands("Darwin", ["ncurses"]),
            [["brew", "install", "ncurses"]],
        )
        self.assertEqual(
            AutoBuilder.dependency_commands("Windows", ["ncurses"]),
            [["choco", "install", "-y", "ncurses"]],
        )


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
