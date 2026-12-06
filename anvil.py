#!/usr/bin/env python3
"""Anvil - a small source-based package manager (forging packages from source and managing an index)."""
import os
import sys
import json
import re
import shutil
import subprocess
import argparse
import platform
import urllib.request
import urllib.parse
import urllib.error
import hashlib
import shlex
import tarfile
import tempfile
import zipfile
import sqlite3
from pathlib import Path
import stat
import time
import logging
from typing import Optional, List, Dict, Tuple, Union, Callable, Any, Set, Sequence
# Setup logger for Anvil; level can be overridden via ANVIL_LOG_LEVEL
log_level = os.environ.get('ANVIL_LOG_LEVEL', 'INFO').upper()
numeric_level = getattr(logging, log_level, logging.INFO)
logging.basicConfig(level=numeric_level, format='%(asctime)s %(levelname)s %(message)s')
logger = logging.getLogger('anvil')

# --- Configuration & Constants ---
HOME = Path.home()
ANVIL_ROOT = HOME / ".anvil"
INDEX_DIR = ANVIL_ROOT / "index"
BUILD_DIR = ANVIL_ROOT / "build"
INSTALL_DIR = ANVIL_ROOT / "opt"
BIN_DIR = ANVIL_ROOT / "bin"

# The central registry of sources
INDEX_REPO_URL = "https://github.com/sycomix/Anvil_Index.git"

# Conservative names that are safe to use as a single path component.
PACKAGE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
DEPENDENCY_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9+._-]*$")
ALLOWED_REPO_SCHEMES = frozenset({"https", "http", "ssh", "git", "file"})

# Top-level entries a faithful clone of the central index may contain.
# Anything outside this set is treated as possible corruption by RepoIndex.check.
EXPECTED_INDEX_ENTRIES = frozenset({
    ".git", ".github", ".gitignore", "LICENSE", "README.md", "anvil.py",
    "index.db", "install.bat", "install.sh", "mypy.ini", "requirements.txt",
    "requirements-dev.txt", "scripts", "submissions", "tests", "examples",
})


class ValidationError(ValueError):
    """Raised when user-controlled input is not safe to use in a path or command."""


def validate_package_name(name: Any) -> str:
    """Return a validated single-component package name.

    The name is used to build paths below BUILD_DIR, INSTALL_DIR and BIN_DIR, so
    it must never contain a path separator, be absolute, be ``.``/``..`` or
    start with an option marker that a command could interpret as a flag.
    """
    if not isinstance(name, str):
        raise ValidationError("package name must be a string")
    name = name.strip()
    if not name:
        raise ValidationError("package name must not be empty")
    if name in (".", ".."):
        raise ValidationError(f"invalid package name: {name!r}")
    if name.startswith("-"):
        raise ValidationError(f"package name must not start with '-': {name!r}")
    if "/" in name or "\\" in name or "\x00" in name:
        raise ValidationError(f"package name must not contain path separators: {name!r}")
    if Path(name).is_absolute() or re.match(r"^[A-Za-z]:", name):
        raise ValidationError(f"package name must be relative: {name!r}")
    if not PACKAGE_NAME_RE.fullmatch(name):
        raise ValidationError(
            f"package name may only contain letters, digits, '.', '_', '+' and '-': {name!r}"
        )
    return name


def is_valid_package_name(name: Any) -> bool:
    """Return True when ``name`` passes :func:`validate_package_name`."""
    try:
        validate_package_name(name)
        return True
    except ValidationError:
        return False


def validate_dependency_name(name: Any) -> str:
    """Return a validated build-dependency name suitable for a package manager."""
    if not isinstance(name, str):
        raise ValidationError("dependency name must be a string")
    name = name.strip()
    if not name:
        raise ValidationError("dependency name must not be empty")
    if name.startswith("-"):
        raise ValidationError(f"dependency name must not start with '-': {name!r}")
    if not DEPENDENCY_NAME_RE.fullmatch(name):
        raise ValidationError(
            f"dependency name contains unsupported characters: {name!r}"
        )
    return name


def validate_repo_url(url: Any) -> str:
    """Return a repository URL Anvil is willing to pass to git.

    Accepted forms are http(s)://, ssh://, git://, file:// and the scp-like
    ``git@host:path`` syntax.  Values that could be mistaken for a git option,
    contain whitespace/control characters, or use an unknown scheme are
    rejected before they reach subprocess.
    """
    if not isinstance(url, str):
        raise ValidationError("repository URL must be a string")
    url = url.strip()
    if not url:
        raise ValidationError("repository URL must not be empty")
    if url.startswith("-"):
        raise ValidationError(f"repository URL must not start with '-': {url!r}")
    if any(ch.isspace() or ord(ch) < 0x20 for ch in url):
        raise ValidationError(f"repository URL contains whitespace or control characters: {url!r}")
    forbidden = set(";|<>$`(){}[]*!\n\r")
    if any(ch in forbidden for ch in url):
        raise ValidationError(f"repository URL contains shell metacharacters: {url!r}")
    if url.startswith("git@"):
        if not re.fullmatch(r"git@[A-Za-z0-9.-]+:[^\s]+", url):
            raise ValidationError(f"invalid scp-like git URL: {url!r}")
        return url
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() not in ALLOWED_REPO_SCHEMES:
        raise ValidationError(f"unsupported repository URL scheme: {parsed.scheme!r}")
    if parsed.scheme.lower() == "file":
        if not parsed.path:
            raise ValidationError(f"file URL has no path: {url!r}")
        return url
    if not parsed.hostname:
        raise ValidationError(f"repository URL has no host: {url!r}")
    if not parsed.path or parsed.path == "/":
        raise ValidationError(f"repository URL has no path: {url!r}")
    return url


def is_within(parent: Path, child: Path) -> bool:
    """Return True when ``child`` resolves strictly inside ``parent``."""
    try:
        parent_resolved = parent.resolve()
        child_resolved = child.resolve()
    except (OSError, RuntimeError):
        return False
    if child_resolved == parent_resolved:
        return False
    try:
        child_resolved.relative_to(parent_resolved)
        return True
    except ValueError:
        return False


def shell_quote(value: Union[str, Path]) -> str:
    """Quote a value for the shell Anvil uses for package-author build steps."""
    text = str(value)
    if os.name == 'nt':
        # list2cmdline implements the Windows CommandLineToArgvW rules.
        return subprocess.list2cmdline([text])
    return shlex.quote(text)


class Colors:
    """Console color helpers used for printing status messages."""
    HEADER = '\033[95m'
    OKBLUE = '\033[94m'
    OKGREEN = '\033[92m'
    WARNING = '\033[93m'
    FAIL = '\033[91m'
    ENDC = '\033[0m'
    BOLD = '\033[1m'

    @staticmethod
    def print(msg: str, color: str = ENDC, prefix: str = "[ANVIL]") -> None:
        # Use module-level logger for structured logs and Colors for terminal output
        # Do not rebind to avoid shadowing the module-level 'logger'
        # Default INFO level; warnings and errors mapped by color
        if color == Colors.FAIL:
            log_method = logger.error
        elif color == Colors.WARNING:
            log_method = logger.warning
        else:
            log_method = logger.info

        try:
            log_method("%s %s", prefix, msg)
        except (ValueError, TypeError, OSError, UnicodeEncodeError):
            # Ensure that logging errors (encoding, type, OS issues) don't prevent console output
            pass
        if os.name == 'nt':
            print(f"{prefix} {msg}")
        else:
            print(f"{color}{prefix} {msg}{Colors.ENDC}")

# --- Utilities ---
def _display_command(command: Union[str, Sequence[str]]) -> str:
    if isinstance(command, str):
        return command
    return " ".join(str(part) for part in command)


def run_cmd(command: str, cwd: Optional[Union[str, Path]] = None, shell: bool = True, verbose: bool = True, env: Optional[Dict[str, str]] = None) -> str:
    """Run a shell command and return its stdout on success.

    This is reserved for package-author build steps (anvil.json, Makefiles,
    CMake, etc.) where shell syntax is an intentional part of the contract.
    Anvil-internal operations must use :func:`run_argv` instead.

    On failure, raises CommandExecutionError for command-specific failures or
    exits the process for non-git related OS/subprocess errors (legacy behavior).
    """
    cwd_str = str(cwd) if cwd is not None else None
    try:
        # Use run to capture output for diagnostics (esp. linker errors)
        cp = subprocess.run(command, cwd=cwd_str, shell=shell, check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
        if cp.returncode == 0:
            if verbose:
                # Print the command executed in verbose mode
                Colors.print(f"Command succeeded: {command}")
            return cp.stdout
        # Failure: raise a specialized error with captured output
        raise CommandExecutionError(command, cp.returncode, cp.stdout, cp.stderr)
    except (OSError, ValueError, TypeError, subprocess.SubprocessError) as e:
        # Generic fallback for known exception types (avoid catching BaseException/Exception)
        Colors.print(f"Command failed: {command} ({e})", Colors.FAIL)
        # Preserve original behavior for git commands (caller expects an exception)
        if isinstance(command, str) and "git" in command:
            raise
        # Keep previous behavior: exit on failure for non-git commands
        sys.exit(1)


def run_argv(argv: Sequence[str], cwd: Optional[Union[str, Path]] = None, verbose: bool = True, env: Optional[Dict[str, str]] = None) -> str:
    """Run an Anvil-internal command as an argv list, without a shell.

    Arguments are passed verbatim to the child process.  No quoting,
    metacharacter expansion, globbing or command substitution takes place.
    """
    if not argv:
        raise ValueError("argv must not be empty")
    args = [str(part) for part in argv]
    cwd_str = str(cwd) if cwd is not None else None
    display = _display_command(args)
    try:
        cp = subprocess.run(args, cwd=cwd_str, shell=False, check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
        if cp.returncode == 0:
            if verbose:
                Colors.print(f"Command succeeded: {display}")
            return cp.stdout
        raise CommandExecutionError(display, cp.returncode, cp.stdout, cp.stderr)
    except (OSError, ValueError, TypeError, subprocess.SubprocessError) as e:
        raise CommandExecutionError(display, -1, "", str(e)) from e


def run_cmd_output(command: Union[str, Sequence[str]], cwd: Optional[Union[str, Path]] = None, shell: bool = True, env: Optional[Dict[str, str]] = None) -> Optional[str]:
    """Run a command and return its stdout or None if the command fails.

    This function is a convenience wrapper around subprocess.check_output,
    returning None on failure so callers can detect absence of output.
    """
    cwd_str = str(cwd) if cwd is not None else None
    try:
        out = subprocess.check_output(command, cwd=cwd_str, shell=shell, stderr=subprocess.DEVNULL, env=env)
        return out.decode('utf-8').strip()
    except subprocess.CalledProcessError:
        return None


class CommandExecutionError(Exception):
    """Raised when a command executed via run_cmd/run_argv fails.

    Carries stdout/stderr to aid diagnostic analysis.
    """
    def __init__(self, command: Union[str, Sequence[str]], returncode: int, stdout: str, stderr: str) -> None:
        super().__init__(f"Command '{command}' failed with return code {returncode}")
        self.command = command
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def detect_lnk_and_pic_issues(stderr: str) -> List[str]:
    """Scan output for LNK2038 (RuntimeLibrary mismatch) or PIC errors and return suggestions.

    Returns a list of suggestion strings to apply in order to fix the issue.
    """
    suggestions: List[str] = []
    if not stderr:
        return suggestions
    text = stderr
    # Detect MSVC Runtime mismatch LNK2038
    if 'LNK2038' in text and 'RuntimeLibrary' in text:
        # Extract the two settings if possible
        # Example substring: "value 'MD_DynamicRelease' doesn't match value 'MT_StaticRelease'"
        try:
            m = re.search(r"value '([A-Z]+)_.*?' doesn't match value '([A-Z]+)_.*?'", text)
            if m:
                left = m.group(1)
                right = m.group(2)
                suggestions.append(f"Detected MSVC runtime mismatch between {left} and {right}. Consider building with a consistent C runtime.")
        except (re.error, IndexError, TypeError):
            suggestions.append("Detected MSVC runtime mismatch (LNK2038). Consider building with consistent /MD or /MT options.")
        suggestions.append("Fix options to try:")
        suggestions.append(" - Set environment variable ANVIL_MSVC_RUNTIME=MD (default dynamic CRT) or ANVIL_MSVC_RUNTIME=MT (static CRT)")
        suggestions.append(" - For per-formula control, add 'msvc_runtime': 'MD' or 'MT' to anvil.json in the project")
        suggestions.append(" - For CMake projects, add '-DCMAKE_MSVC_RUNTIME_LIBRARY=MultiThreadedDLL' or 'MultiThreaded' depending on your choice")

    # Detect PIC-related errors (relocation errors on Linux/macOS)
    if 'recompile with -fPIC' in text or 'relocation' in text and 'R_X86_64' in text:
        suggestions.append("Detected link-time relocation errors suggesting -fPIC is required for shared libraries.")
        suggestions.append("Fix options to try:")
        suggestions.append(" - Set environment variable ANVIL_FORCE_PIC=1 to add -fPIC to CFLAGS/CXXFLAGS when building.")
        suggestions.append(" - Add 'force_pic': true to the project's anvil.json to force PIC for that formula")

    return suggestions


def default_build_env(msvc_runtime_override: Optional[str] = None, force_pic_override: Optional[bool] = None) -> Dict[str, str]:
    """Return a default environment dictionary for build commands.

    On Windows with MSVC we force the compiler runtime to use the dynamic CRT
    (i.e. /MD / MultiThreadedDLL) to avoid linker mismatches across multi-stage
    builds that include both rust/cargo cmake and C/C++ build steps.
    """
    env: Dict[str, str] = os.environ.copy()
    if os.name == 'nt':
        # Ensure we request the dynamic CRT. Prefer /MD over /MT.
        # Allow overriding via ANVIL_MSVC_RUNTIME: 'MD' (dll) or 'MT' (static)
        requested = os.environ.get('ANVIL_MSVC_RUNTIME', '').strip().upper()
        if msvc_runtime_override:
            requested = str(msvc_runtime_override).strip().upper()
        if requested == 'MT':
            cl_flag = '/MT'
            cmake_flag = 'MultiThreaded'
        else:
            # Default to dynamic CRT
            cl_flag = '/MD'
            cmake_flag = 'MultiThreadedDLL'

        cl = env.get('CL', '')
        # If CL contains either prefix, replace it with our chosen flag; otherwise prepend
        if '/MT' in cl or '/MD' in cl:
            env['CL'] = cl.replace('/MT', cl_flag).replace('/MD', cl_flag)
        else:
            env['CL'] = f"{cl_flag} {cl}".strip()

        # Make CMake default to the matching MSVC runtime
        env['CMAKE_MSVC_RUNTIME_LIBRARY'] = cmake_flag
    # Handle POSIX-specific optional flags (Linux, macOS): allow user to
    # force -fPIC for libraries with ANVIL_FORCE_PIC=1 to avoid reloc issues
    # when creating shared libraries copied into install prefixes.
    # When not requested, do not modify the user's CFLAGS/CXXFLAGS.
    if os.name != 'nt':
        # Respect explicit override; otherwise look at env var
        force_pic = False
        if force_pic_override is not None:
            force_pic = bool(force_pic_override)
        else:
            force_pic = os.environ.get('ANVIL_FORCE_PIC', '').strip() in ('1', 'true', 'True', 'TRUE')
        if force_pic:
            cflags = env.get('CFLAGS', '')
            if '-fPIC' not in cflags:
                env['CFLAGS'] = (cflags + ' -fPIC').strip()
            cxxflags = env.get('CXXFLAGS', '')
            if '-fPIC' not in cxxflags:
                env['CXXFLAGS'] = (cxxflags + ' -fPIC').strip()

    return env


# --- GitHub release check helpers ---
_OS_TOKEN_GROUPS = {
    'windows': frozenset({'windows', 'win', 'win32', 'win64'}),
    'darwin': frozenset({'darwin', 'macos', 'mac', 'osx'}),
    'linux': frozenset({'linux'}),
    'android': frozenset({'android'}),
}
_ARCH_TOKEN_GROUPS = {
    'x86_64': frozenset({'x86_64', 'x64', 'amd64'}),
    'aarch64': frozenset({'aarch64', 'arm64'}),
    'armv7': frozenset({'armv7', 'armv7l', 'armhf'}),
    'i386': frozenset({'i386', 'i686', 'x86'}),
    'ppc64le': frozenset({'ppc64le', 'ppc64'}),
    's390x': frozenset({'s390x'}),
    'riscv64': frozenset({'riscv64'}),
}
_UNIVERSAL_ARCH_TOKENS = frozenset({'universal', 'universal2', 'all', 'noarch'})


def _host_os_group(system: Optional[str] = None) -> Optional[str]:
    system = (system or platform.system()).lower()
    if system.startswith('win') or system in ('windows', 'win32', 'win64'):
        return 'windows'
    if system in ('darwin', 'mac', 'macos') or 'darwin' in system or 'mac' in system:
        return 'darwin'
    if 'android' in system:
        return 'android'
    if 'linux' in system:
        return 'linux'
    return None


def _host_arch_group(machine: Optional[str] = None) -> Optional[str]:
    machine = (machine or platform.machine()).lower()
    if machine in ('x86_64', 'amd64', 'x64'):
        return 'x86_64'
    if machine in ('aarch64', 'arm64'):
        return 'aarch64'
    if machine.startswith('armv7') or machine in ('armhf', 'arm'):
        return 'armv7'
    if machine in ('i386', 'i686', 'x86', 'i86pc'):
        return 'i386'
    if machine in ('ppc64le', 'ppc64'):
        return 'ppc64le'
    if machine == 's390x':
        return 's390x'
    if machine == 'riscv64':
        return 'riscv64'
    return None


def _asset_tokens(asset_name: str) -> Set[str]:
    # Protect multi-part architecture tokens (x86_64, armv7l, ...) before
    # splitting so ``x86_64`` does not also produce a conflicting ``x86`` token.
    lower = asset_name.lower()
    known = sorted(
        {tok for group in _ARCH_TOKEN_GROUPS.values() for tok in group},
        key=len,
        reverse=True,
    )
    placeholders: Dict[str, str] = {}
    working = lower
    for index, token in enumerate(known):
        pattern = re.compile(r'(?<![a-z0-9])' + re.escape(token) + r'(?![a-z0-9])')
        if pattern.search(working):
            placeholder = f"zztoken{index}zz"
            working = pattern.sub(f" {placeholder} ", working)
            placeholders[placeholder] = token
    tokens = {tok for tok in re.split(r'[^a-z0-9]+', working) if tok}
    return {placeholders.get(tok, tok) for tok in tokens}


def _platform_asset_tokens() -> Set[str]:
    """Return compatibility tokens for this platform (kept for callers/tests)."""
    tokens: Set[str] = set()
    os_group = _host_os_group()
    arch_group = _host_arch_group()
    if os_group:
        tokens.update(_OS_TOKEN_GROUPS[os_group])
    if arch_group:
        tokens.update(_ARCH_TOKEN_GROUPS[arch_group])
    tokens.add(platform.machine().lower())
    return tokens


def _asset_name_matches_platform(asset_name: str, system: Optional[str] = None, machine: Optional[str] = None) -> bool:
    """Return True only when the asset advertises this exact OS and architecture.

    Matching is token-based: a token belonging to a different architecture or
    OS rejects the asset even when another token happens to match.
    """
    if not asset_name:
        return False
    tokens = _asset_tokens(asset_name)
    if not tokens:
        return False
    os_group = _host_os_group(system)
    arch_group = _host_arch_group(machine)
    if not os_group or not arch_group:
        return False

    if not (tokens & _OS_TOKEN_GROUPS[os_group]):
        return False
    for other_os, other_tokens in _OS_TOKEN_GROUPS.items():
        if other_os != os_group and (tokens & other_tokens):
            return False

    if not (tokens & _ARCH_TOKEN_GROUPS[arch_group]) and not (tokens & _UNIVERSAL_ARCH_TOKENS):
        return False
    for other_arch, other_tokens in _ARCH_TOKEN_GROUPS.items():
        if other_arch != arch_group and (tokens & other_tokens):
            return False
    return True


def _normalize_github_owner_repo(target: str) -> Optional[str]:
    """Try to extract 'owner/repo' from a URL or 'owner/repo' string."""
    if not target:
        return None
    # already in owner/repo form
    if '/' in target and target.count('/') == 1 and not target.startswith('http'):
        return target
    # https://github.com/owner/repo(.git)?
    m = re.search(r'github\.com[:/]+([^/]+)/([^/\.]+)', target)
    if m:
        return f"{m.group(1)}/{m.group(2)}"
    return None


def _parse_checksum_text(text: str, asset_name: str) -> Optional[Tuple[str, str]]:
    """Return (algorithm, hex digest) for ``asset_name`` from a checksum file."""
    for line in text.splitlines():
        parts = line.replace('*', ' ').split()
        if len(parts) < 2:
            continue
        digest = parts[0].lower()
        filename = parts[-1].lstrip('./')
        if filename != asset_name:
            continue
        if re.fullmatch(r'[0-9a-f]{64}', digest):
            return 'sha256', digest
        if re.fullmatch(r'[0-9a-f]{128}', digest):
            return 'sha512', digest
    return None


def _checksum_from_digest(asset: Dict[str, Any]) -> Optional[Tuple[str, str]]:
    digest = asset.get('digest')
    if not isinstance(digest, str) or ':' not in digest:
        return None
    algorithm, value = digest.split(':', 1)
    algorithm = algorithm.lower()
    value = value.lower()
    if algorithm in ('sha256', 'sha512') and re.fullmatch(r'[0-9a-f]+', value):
        return algorithm, value
    return None


def _fetch_checksum_for_asset(asset: Dict[str, Any], assets: List[Dict[str, Any]]) -> Optional[Tuple[str, str]]:
    """Find a published checksum for ``asset`` via digest or checksum asset."""
    direct = _checksum_from_digest(asset)
    if direct:
        return direct
    asset_name = asset.get('name') or ''
    if not asset_name:
        return None
    checksum_names = (
        'sha256sums', 'sha256sums.txt', 'sha256sum.txt', 'checksums.txt',
        'checksums', 'sha256sums.txt', f'{asset_name}.sha256', f'{asset_name}.sha512',
    )
    for candidate in assets:
        name = (candidate.get('name') or '').lower()
        if name not in checksum_names:
            continue
        url = candidate.get('browser_download_url')
        if not url:
            continue
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'anvil-release-check/1.0'})
            with urllib.request.urlopen(req, timeout=5) as resp:
                text = resp.read().decode('utf-8', errors='replace')
            parsed = _parse_checksum_text(text, asset_name)
            if parsed:
                return parsed
        except (urllib.error.HTTPError, urllib.error.URLError, OSError, UnicodeDecodeError) as e:
            logger.warning("Failed to read checksum asset %s: %s", candidate.get('name'), e)
    return None


def _verify_file_checksum(path: Path, algorithm: str, expected: str) -> bool:
    hasher = hashlib.new(algorithm)
    with open(path, 'rb') as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b''):
            hasher.update(chunk)
    return hasher.hexdigest().lower() == expected.lower()


def _contained_extract_path(destination: Path, member_name: str) -> Optional[Path]:
    """Resolve an archive member inside ``destination`` or return None."""
    if not member_name:
        return None
    normalized = member_name.replace('\\', '/')
    if normalized.startswith('/') or re.match(r'^[A-Za-z]:', normalized):
        return None
    parts = [part for part in normalized.split('/') if part not in ('', '.')]
    if any(part == '..' for part in parts):
        return None
    destination_resolved = destination.resolve()
    target = (destination / Path(*parts)).resolve()
    try:
        target.relative_to(destination_resolved)
    except ValueError:
        return None
    return target


def _safe_extract_zip(archive: Path, destination: Path) -> None:
    with zipfile.ZipFile(archive) as zf:
        for info in zf.infolist():
            target = _contained_extract_path(destination, info.filename)
            if target is None:
                raise ValueError(f"archive entry escapes destination: {info.filename!r}")
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode):
                raise ValueError(f"archive contains a symlink entry: {info.filename!r}")
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, open(target, 'wb') as dst:
                shutil.copyfileobj(src, dst)


def _safe_extract_tar(archive: Path, destination: Path) -> None:
    with tarfile.open(archive) as tf:
        for member in tf.getmembers():
            target = _contained_extract_path(destination, member.name)
            if target is None:
                raise ValueError(f"archive entry escapes destination: {member.name!r}")
            if member.issym() or member.islnk():
                raise ValueError(f"archive contains a link entry: {member.name!r}")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            if not member.isfile():
                # Devices, FIFOs and other special entries are not installed.
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            src = tf.extractfile(member)
            if src is None:
                continue
            with src, open(target, 'wb') as dst:
                shutil.copyfileobj(src, dst)
            try:
                target.chmod(member.mode & 0o777)
            except OSError:
                pass


def _safe_extract_archive(archive: Path, destination: Path) -> None:
    """Extract a zip/tar archive, rejecting entries that escape ``destination``."""
    destination.mkdir(parents=True, exist_ok=True)
    if zipfile.is_zipfile(archive):
        _safe_extract_zip(archive, destination)
        return
    if tarfile.is_tarfile(archive):
        _safe_extract_tar(archive, destination)
        return
    raise shutil.ReadError(f"unsupported archive format: {archive}")


def check_for_release(
    target: str,
    system: Optional[str] = None,
    machine: Optional[str] = None,
    install_dir: Optional[Path] = None,
    api_base: Optional[str] = None,
) -> bool:
    """Install a prebuilt GitHub release asset for ``target`` when explicitly allowed.

    This helper is only called by ``Anvil.forge(..., check_release=True)``.
    It never raises on network errors.  Source builds remain the default.

    ``system``, ``machine``, ``install_dir`` and ``api_base`` are injectable so
    tests can exercise the real download/extract path against a local HTTP
    server and a temporary install prefix instead of mocking urllib.
    """
    owner_repo = _normalize_github_owner_repo(target) if isinstance(target, str) else None
    if owner_repo:
        name = owner_repo.split('/')[-1]
    else:
        # If target is a local path like ./foo or absolute, use basename
        name = os.path.basename(str(target)).replace('.git', '')
    try:
        name = validate_package_name(name)
    except ValidationError:
        return False

    target_install_dir = Path(install_dir) if install_dir is not None else INSTALL_DIR
    install_path = target_install_dir / name
    # If already installed locally, skip build
    if install_path.exists() and any(install_path.iterdir()):
        Colors.print(f"Found existing installation for {name}; skipping release check.", Colors.OKGREEN)
        return True

    # If we cannot determine a GitHub owner/repo, bail out
    if not owner_repo:
        return False

    api_root = api_base or os.environ.get('ANVIL_GITHUB_API_BASE') or 'https://api.github.com'
    api_url = f"{api_root.rstrip('/')}/repos/{owner_repo}/releases/latest"
    try:
        headers = {'User-Agent': 'anvil-release-check/1.0'}
        token = os.environ.get('GITHUB_TOKEN') or os.environ.get('GH_TOKEN')
        if token:
            headers['Authorization'] = f"token {token}"
        req = urllib.request.Request(api_url, headers=headers)
        with urllib.request.urlopen(req, timeout=5) as resp:
            status = getattr(resp, 'status', None) or resp.getcode()
            if status != 200:
                logger.warning("GitHub API returned status %s for %s", status, api_url)
                return False
            data = json.load(resp)
    except (urllib.error.HTTPError, urllib.error.URLError, json.JSONDecodeError, OSError) as e:
        logger.warning("Release check network/parsing error for %s: %s", api_url, e)
        return False

    assets = data.get('assets', []) or []
    for asset in assets:
        asset_name = asset.get('name') or ''
        if not _asset_name_matches_platform(asset_name, system, machine):
            continue
        download_url = asset.get('browser_download_url')
        if not download_url:
            continue
        try:
            checksum = _fetch_checksum_for_asset(asset, assets)
            if checksum:
                algorithm, expected = checksum
                Colors.print(f"Integrity data found for {asset_name} ({algorithm}).", Colors.OKBLUE)
            else:
                Colors.print(
                    f"WARNING: no checksum or digest is published for {asset_name}; "
                    "integrity cannot be verified. Proceeding because prebuilt release "
                    "installation was explicitly requested.",
                    Colors.WARNING,
                )
            with tempfile.TemporaryDirectory(prefix='anvil-release-') as tmp:
                tmp_path = Path(tmp)
                tmp_file = tmp_path / asset_name
                Colors.print(f"Downloading prebuilt release asset: {asset_name}", Colors.OKBLUE)
                urllib.request.urlretrieve(download_url, str(tmp_file))
                if checksum and not _verify_file_checksum(tmp_file, algorithm, expected):
                    Colors.print(
                        f"Checksum mismatch for {asset_name}; refusing to install.",
                        Colors.FAIL,
                    )
                    return False
                if checksum:
                    Colors.print(f"Integrity verified for {asset_name}.", Colors.OKGREEN)
                staging = tmp_path / 'staging'
                try:
                    _safe_extract_archive(tmp_file, staging)
                    install_path.mkdir(parents=True, exist_ok=True)
                    shutil.copytree(staging, install_path, dirs_exist_ok=True)
                except shutil.ReadError:
                    # Not an archive — copy to bin.  ValueError (traversal or
                    # malformed entries) propagates and aborts the install.
                    bin_dir = install_path / 'bin'
                    bin_dir.mkdir(parents=True, exist_ok=True)
                    dest = bin_dir / asset_name
                    shutil.copy2(str(tmp_file), str(dest))
                    if os.name != 'nt':
                        dest.chmod(dest.stat().st_mode | stat.S_IXUSR)
                Colors.print(f"Installed prebuilt release for {name}", Colors.OKGREEN)
                return True
        except (urllib.error.HTTPError, urllib.error.URLError, OSError, shutil.ReadError, ValueError, tarfile.TarError, zipfile.BadZipFile) as e:
            logger.warning("Failed to download/install release asset %s: %s", asset_name, e)
            return False

    return False


def _on_rm_error(func: Callable[[str], None], path: str, exc_info: Any) -> None:
    """Error handler for shutil.rmtree to handle read-only files on Windows.
    Tries to make file writable and retries the operation.
    """
    # Only handle permission errors
    if not os.access(path, os.W_OK):
        try:
            os.chmod(path, stat.S_IWRITE)
            func(path)
        except OSError as e:
            Colors.print(f"Failed to remove {path}: {exc_info} ({e})", Colors.FAIL)
    else:
        # Raise if it's a different error - re-raise the original exception object
        raise exc_info[1]


def safe_rmtree(path: Path, retries: int = 3, delay: float = 0.5, allowed_parent: Optional[Path] = None) -> None:
    """Remove files or directory trees safely, dealing with Windows read-only attributes.

    - If `path` is a file or symlink, unlink it (with retries).
    - If `path` is a directory, call shutil.rmtree with an onerror handler.

    SAFETY: refuse to remove the Anvil root, the user's HOME, the filesystem
    root, or any of Anvil's top-level directories.  When ``allowed_parent`` is
    supplied the resolved target must also be strictly inside that directory;
    this is the containment check used by forge, uninstall, housekeeping and
    index repair before any recursive deletion.
    """
    if not path.exists() and not path.is_symlink():
        return

    # Safety guards: never remove the repository/home/root directories
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError) as e:
        # If resolution fails for expected OS/runtime issues, refuse to remove the path
        Colors.print(f"Refusing to remove path (unable to resolve): {path} ({e})", Colors.FAIL)
        return

    if allowed_parent is not None and not is_within(allowed_parent, path):
        Colors.print(
            f"Refusing to remove {path}: not inside {allowed_parent}",
            Colors.FAIL,
        )
        return

    dangerous_targets = {
        ANVIL_ROOT.resolve(), HOME.resolve(), Path('/').resolve(),
        BUILD_DIR.resolve(), INSTALL_DIR.resolve(), BIN_DIR.resolve(),
        INDEX_DIR.resolve(),
    }
    if resolved in dangerous_targets:
        Colors.print(f"Refusing to remove critical path: {path}", Colors.FAIL)
        return

    # If it's a file or a symlink, remove via unlink (handle permissions and retries)
    if resolved.is_file() or path.is_symlink():
        attempt = 0
        last_err: Optional[OSError] = None
        while attempt < retries:
            try:
                # Make writable if necessary (Windows read-only files)
                if not os.access(path, os.W_OK):
                    os.chmod(path, stat.S_IWRITE)
                path.unlink()
                return
            except OSError as e:
                last_err = e
                Colors.print(f"Retrying removal of {path}: {e}", Colors.WARNING)
                time.sleep(delay)
                attempt += 1
        Colors.print(f"Could not remove path {path} after {retries} attempts: {last_err}", Colors.FAIL)
        return

    # Otherwise treat as directory tree
    attempt = 0
    dir_err: Optional[OSError] = None
    while attempt < retries:
        try:
            shutil.rmtree(path, onerror=_on_rm_error)
            return
        except OSError as e:
            dir_err = e
            Colors.print(f"Retrying removal of {path}: {e}", Colors.WARNING)
            time.sleep(delay)
            attempt += 1
    Colors.print(f"Could not remove path {path} after {retries} attempts: {dir_err}", Colors.FAIL)

# --- Auto-Discovery Build Engine ---

class AutoBuilder:
    """
    Inspects a source directory and generates a build plan
    without requiring a formula file.
    """
    @staticmethod
    def _get_parallel_jobs() -> str:
        """Return the number of parallel jobs to use for builds (e.g. -j4)."""
        count = os.cpu_count()
        if not count or count < 1:
            return "1"
        return str(count)

    @staticmethod
    def _platform_keys(system: Optional[str] = None) -> List[str]:
        """Return anvil.json build-section keys for the current/simulated platform."""
        if system is None:
            if sys.platform.startswith('android') or os.environ.get('ANDROID_ROOT'):
                system = 'android'
            else:
                system = platform.system()
        value = str(system).lower()
        if value.startswith('win') or value in ('windows', 'win32', 'win64'):
            return ['windows', 'win']
        if value in ('darwin', 'mac', 'macos') or 'darwin' in value or 'mac' in value:
            return ['macos', 'darwin', 'mac', 'osx']
        if 'android' in value:
            return ['android', 'linux']
        if 'linux' in value:
            return ['linux']
        if 'freebsd' in value or 'bsd' in value:
            return ['freebsd', 'bsd']
        return [value]

    @staticmethod
    def _formula_steps(data: Dict[str, Any], system: Optional[str] = None) -> List[Union[str, Callable[[Path, Path], None]]]:
        """Select platform steps, falling back to ``build.common``.

        A matching platform section replaces ``common``; it does not extend it.
        """
        build = data.get('build', [])
        if isinstance(build, list):
            return [str(step) for step in build]
        if not isinstance(build, dict):
            return []
        for key in AutoBuilder._platform_keys(system):
            section = build.get(key)
            if isinstance(section, list) and section:
                Colors.print(f"Using anvil.json build section '{key}'.", Colors.OKBLUE)
                return [str(step) for step in section]
        common = build.get('common', [])
        if isinstance(common, list):
            return [str(step) for step in common]
        return []

    @staticmethod
    def _warn_formula_dependencies(data: Dict[str, Any]) -> None:
        """Warn instead of silently ignoring the documented ``dependencies`` field."""
        dependencies = data.get('dependencies')
        if not dependencies:
            return
        if not isinstance(dependencies, list):
            Colors.print("WARNING: anvil.json 'dependencies' must be a list; ignoring.", Colors.WARNING)
            return
        names = [str(dep) for dep in dependencies]
        Colors.print(
            "WARNING: anvil.json 'dependencies' are not resolved or installed automatically: "
            + ", ".join(names)
            + ". Install them with your system package manager, or declare 'build_dependencies'.",
            Colors.WARNING,
        )

    @staticmethod
    def _extract_archive_step(archive: Path) -> Callable[[Path, Path], None]:
        def _extract(_build_path: Path, install_path: Path) -> None:
            Colors.print(f"Extracting archive {archive.name}...", Colors.OKBLUE)
            _safe_extract_archive(archive, install_path)
        return _extract

    @staticmethod
    def _pip_install_step(install_prefix: Path) -> str:
        return (
            f"{shell_quote(sys.executable)} -m pip install . "
            f"--target {shell_quote(install_prefix)} --upgrade"
        )

    @staticmethod
    def detect(source_path: Path, install_prefix: Path, system: Optional[str] = None) -> Tuple[List[Union[str, Callable[[Path, Path], None]]], List[str], Dict[str, Any]]:
        steps: List[Union[str, Callable[[Path, Path], None]]] = []
        metadata: Dict[str, Any] = {}
        # 1. Explicit formula wins over every heuristic.
        if (source_path / "anvil.json").exists():
            with open(source_path / "anvil.json", encoding='utf-8') as f:
                data = json.load(f)
                build_deps = data.get("build_dependencies", [])
                if build_deps:
                    AutoBuilder.install_build_dependencies(build_deps)
                AutoBuilder._warn_formula_dependencies(data)
                metadata['msvc_runtime'] = data.get('msvc_runtime')
                metadata['force_pic'] = data.get('force_pic')
                return AutoBuilder._formula_steps(data, system), data.get("binaries", []), metadata

        # 2. Python packaging metadata before a bare requirements.txt.
        if (source_path / "pyproject.toml").exists():
            Colors.print("Detected Python project (pyproject.toml)", Colors.OKBLUE)
            return [AutoBuilder._pip_install_step(install_prefix)], [], metadata
        if (source_path / "setup.py").exists():
            Colors.print("Detected Python project (setup.py)", Colors.OKBLUE)
            return [AutoBuilder._pip_install_step(install_prefix)], [], metadata
        if (source_path / "requirements.txt").exists():
            Colors.print("Detected Python requirements", Colors.OKBLUE)
            return [
                f"{shell_quote(sys.executable)} -m pip install -r requirements.txt "
                f"--target {shell_quote(install_prefix)}"
            ], [], metadata

        # 3. CMake before a possibly-generated Makefile.
        if (source_path / "CMakeLists.txt").exists():
            Colors.print("Detected CMake project", Colors.OKBLUE)
            cmake_args = f"-DCMAKE_INSTALL_PREFIX={shell_quote(install_prefix)}"
            if os.name == 'nt':
                requested = os.environ.get('ANVIL_MSVC_RUNTIME', '').strip().upper()
                requested = metadata.get('msvc_runtime', requested) if metadata else requested
                cmake_flag = 'MultiThreaded' if requested == 'MT' else 'MultiThreadedDLL'
                cmake_args += f" -DCMAKE_MSVC_RUNTIME_LIBRARY={cmake_flag} -A x64"
            steps = [
                "mkdir -p build",
                f"cd build && cmake .. {cmake_args}",
                f"cd build && make -j{AutoBuilder._get_parallel_jobs()}",
                "cd build && make install",
            ]
            return steps, [], metadata

        # 4. Autotools configure.
        if (source_path / "configure").exists():
            Colors.print("Detected Autotools project (configure)", Colors.OKBLUE)
            steps = [
                f"./configure --prefix={shell_quote(install_prefix)}",
                f"make -j{AutoBuilder._get_parallel_jobs()}",
                "make install",
            ]
            return steps, [], metadata

        # 5. Makefile variants.
        if any((source_path / name).exists() for name in ("Makefile", "GNUmakefile", "makefile")):
            Colors.print("Detected Makefile", Colors.OKBLUE)
            make_bin = shutil.which("make") or shutil.which("gmake") or shutil.which("mingw32-make") or shutil.which("nmake")
            if not make_bin:
                Colors.print("Make not found on PATH. Please install build tools or use anvil.json.", Colors.WARNING)
                return [], [], metadata

            jobs = f"-j{AutoBuilder._get_parallel_jobs()}"
            if "nmake" in make_bin:
                jobs = ""

            install_target = False
            for name in ("Makefile", "GNUmakefile", "makefile"):
                mf = source_path / name
                if mf.exists():
                    try:
                        content = mf.read_text(encoding='utf-8')
                        if "\ninstall:" in content or content.startswith("install:"):
                            install_target = True
                            break
                    except (OSError, UnicodeDecodeError):
                        install_target = False
            make_cmd = shell_quote(make_bin)
            steps = [f"{make_cmd} {jobs}".strip()]
            if install_target:
                steps.extend([
                    f"{make_cmd} install PREFIX={shell_quote(install_prefix)}",
                    f"{make_cmd} install DESTDIR={shell_quote(install_prefix)}",
                ])
            else:
                if (source_path / 'go.mod').exists():
                    bin_name = source_path.name
                    steps.append(f"go build -o {shell_quote(install_prefix / 'bin' / bin_name)} ./...")
                    return steps, [bin_name], metadata
                steps.append(AutoBuilder._copy_build_bins)
            return steps, [], metadata

        if (source_path / "Cargo.toml").exists():
            Colors.print("Detected Rust project", Colors.OKBLUE)
            is_virtual_workspace = False
            try:
                with open(source_path / "Cargo.toml", 'r', encoding='utf-8') as f:
                    content = f.read()
                    if "[workspace]" in content and "[package]" not in content:
                        is_virtual_workspace = True
            except (OSError, UnicodeDecodeError):
                pass
            if is_virtual_workspace:
                Colors.print("Detected Cargo Workspace. Building release target...", Colors.OKBLUE)
                steps = [
                    "cargo build --release",
                    AutoBuilder._copy_cargo_bins,
                    AutoBuilder._copy_cargo_libs,
                ]
            else:
                if AutoBuilder._has_cargo_binary(source_path):
                    steps = [f"cargo install --path . --root {shell_quote(install_prefix)}"]
                else:
                    Colors.print("Detected Rust library crate. Building release and copying library artifacts...", Colors.OKBLUE)
                    steps = [
                        "cargo build --release",
                        AutoBuilder._copy_cargo_libs,
                    ]
            return steps, [], metadata

        if (source_path / "go.mod").exists() or (source_path / "main.go").exists() or any(source_path.glob("*.go")):
            Colors.print("Detected Go project (go.mod)", Colors.OKBLUE)
            if (source_path / 'main.go').exists() or ((source_path / 'cmd').exists() and any((source_path / 'cmd').rglob('*.go'))):
                binary_name = source_path.name
                steps = [
                    f"go build -o {shell_quote(install_prefix / 'bin' / binary_name)}",
                ]
                return steps, [binary_name], metadata
            Colors.print('No Go binary found (library-only module). Skipping direct build.', Colors.WARNING)
            return [], [], metadata

        if (source_path / "package.json").exists():
            Colors.print("Detected Node.js project (package.json)", Colors.OKBLUE)
            steps = [
                "npm install",
                "npm run build || true",
            ]
            return steps, [], metadata

        if (source_path / "build.ninja").exists():
            Colors.print("Detected Ninja project (build.ninja)", Colors.OKBLUE)
            steps = [
                f"ninja -j{AutoBuilder._get_parallel_jobs()}",
                "ninja install || true",
            ]
            return steps, [], metadata

        if (source_path / "meson.build").exists():
            Colors.print("Detected Meson project (meson.build)", Colors.OKBLUE)
            steps = [
                "meson setup build",
                "ninja -C build",
                f"ninja -C build install --destdir={shell_quote(install_prefix)} || true",
            ]
            return steps, [], metadata

        if any(source_path.glob("*.gemspec")):
            Colors.print("Detected Ruby project (*.gemspec)", Colors.OKBLUE)
            gem = next(source_path.glob("*.gemspec"))
            steps = [
                f"gem build {shell_quote(gem.name)}",
                f"gem install *.gem --install-dir {shell_quote(install_prefix)} "
                f"--bindir {shell_quote(install_prefix / 'bin')} --no-document",
            ]
            return steps, [], metadata

        if (source_path / "Package.swift").exists():
            Colors.print("Detected Swift project (Package.swift)", Colors.OKBLUE)
            steps = [
                "swift build -c release",
                AutoBuilder._copy_swift_artifacts,
            ]
            return steps, [], metadata

        if (source_path / "SConstruct").exists():
            Colors.print("Detected SCons project (SConstruct)", Colors.OKBLUE)
            steps = [
                f"scons PREFIX={shell_quote(install_prefix)}",
                f"scons install PREFIX={shell_quote(install_prefix)} || true",
            ]
            return steps, [], metadata

        if (source_path / "build.gradle").exists() or (source_path / "gradlew").exists():
            Colors.print("Detected Gradle project (build.gradle)", Colors.OKBLUE)
            gradle_cmd = "./gradlew" if (source_path / "gradlew").exists() else "gradle"
            steps = [
                f"{gradle_cmd} build",
                AutoBuilder._copy_gradle_artifacts,
            ]
            return steps, [], metadata

        if (source_path / "WORKSPACE").exists() or (source_path / "BUILD").exists():
            Colors.print("Detected Bazel project (WORKSPACE/BUILD)", Colors.OKBLUE)
            steps = [
                "bazel build //...",
                AutoBuilder._copy_bazel_artifacts,
            ]
            return steps, [], metadata

        if any(source_path.glob('*.csproj')):
            Colors.print("Detected .NET project (csproj)", Colors.OKBLUE)
            steps = [
                f"dotnet publish -c Release -o {shell_quote(install_prefix)}",
            ]
            return steps, [], metadata

        if (source_path / "build.zig").exists() or (source_path / "zig.toml").exists():
            Colors.print("Detected Zig project (build.zig)", Colors.OKBLUE)
            steps = [
                "zig build -Drelease-safe",
                AutoBuilder._copy_zig_artifacts,
            ]
            return steps, [], metadata

        if (source_path / "pom.xml").exists():
            Colors.print("Detected Java project (pom.xml)", Colors.OKBLUE)
            steps = [
                "mvn package",
                AutoBuilder._copy_maven_artifacts,
            ]
            return steps, [], metadata

        # Archives (.tar.xz, .7z, etc.)
        for ext in [".tar.xz", ".7z", ".tar.bz2", ".tar.gz", ".tgz", ".tar", ".zip"]:
            for file in source_path.glob(f"*{ext}"):
                Colors.print(f"Detected archive: {file.name}", Colors.OKBLUE)
                return [AutoBuilder._extract_archive_step(file)], [], metadata

        if (source_path / ".hg").exists():
            Colors.print("Detected Mercurial repository", Colors.OKBLUE)
            steps = ["hg pull", "hg update"]
            return steps, [], metadata

        if (source_path / ".svn").exists():
            Colors.print("Detected SVN repository", Colors.OKBLUE)
            steps = ["svn update"]
            return steps, [], metadata

        Colors.print("No build system detected. Copying files as-is.", Colors.WARNING)
        return [AutoBuilder._copy_all], [], metadata

    @staticmethod
    def dependency_commands(system: str, deps: Sequence[str]) -> List[List[str]]:
        """Return the exact argv commands used to install build dependencies.

        Names are validated before any command is produced so a formula cannot
        inject a second command or pass an option-like value to apt/brew/choco.
        """
        validated = [validate_dependency_name(dep) for dep in deps]
        if not validated:
            return []
        if system == "Linux":
            return [
                ["sudo", "apt-get", "update"],
                ["sudo", "apt-get", "install", "-y", *validated],
            ]
        if system == "Darwin":
            return [["brew", "install", *validated]]
        if system == "Windows":
            return [["choco", "install", "-y", *validated]]
        return []

    @staticmethod
    def install_build_dependencies(deps: Sequence[str], system: Optional[str] = None) -> None:
        """Install build dependencies through argv-based package-manager calls.

        Names are validated first so a formula cannot inject a second command
        or pass an option-like value to apt/brew/choco.
        """
        if not deps:
            return
        target_system = system or platform.system()
        commands = AutoBuilder.dependency_commands(target_system, deps)
        validated = [validate_dependency_name(dep) for dep in deps]
        Colors.print(f"Installing build dependencies: {', '.join(validated)}", Colors.OKBLUE)
        if not commands:
            Colors.print("Unknown platform for dependency installation.", Colors.WARNING)
            return
        for command in commands:
            run_argv(command)

    # Removed from AutoBuilder; housekeeping belongs on the Anvil instance

    @staticmethod
    def _copy_cargo_bins(build_path: Path, install_path: Path) -> None:
        """Helper to find and copy compiled Rust binaries."""
        release_dir = build_path / "target" / "release"
        bin_dir = install_path / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)

        if not release_dir.exists():
            Colors.print(f"Build failed: {release_dir} does not exist", Colors.FAIL)
            return

        count = 0
        for item in release_dir.iterdir():
            if not item.is_file():
                continue

            # Windows: Check for .exe
            if os.name == 'nt':
                if item.suffix == '.exe':
                    Colors.print(f"Copying {item.name}...", Colors.OKBLUE)
                    shutil.copy(item, bin_dir)
                    count += 1
            # Unix: Check for executable permission and no extension (usually)
            else:
                if os.access(item, os.X_OK) and '.' not in item.name:
                    Colors.print(f"Copying {item.name}...", Colors.OKBLUE)
                    shutil.copy(item, bin_dir)
                    count += 1

        if count == 0:
            Colors.print("Warning: No executables found in target/release", Colors.WARNING)

    @staticmethod
    def _copy_build_bins(build_path: Path, install_path: Path) -> None:

        """Generic helper to find and copy executables produced by a build.

        Searches common locations (bin, build, dist, top-level) for executables
        and copies them into install_path/bin.
        """
        bin_dir = install_path / 'bin'
        bin_dir.mkdir(parents=True, exist_ok=True)
        locations = [build_path, build_path / 'bin', build_path / 'build', build_path / 'dist', build_path / 'target' / 'release', build_path / 'cmd']
        found = 0
        probable_names = {build_path.name, install_path.name}
        probable_names.add(f"{build_path.name}.exe")
        probable_names.add(f"{install_path.name}.exe")

        for loc in locations:
            if not loc.exists():
                continue
            for item in loc.rglob('*'):
                if not item.is_file():
                    continue
                # Windows: check for .exe, else check unix executable bit and skip typical extensions
                try:
                    if os.name == 'nt':
                        if item.suffix.lower() == '.exe' or item.name in probable_names:
                            Colors.print(f"Copying build artifact {item.name}...", Colors.OKBLUE)
                            shutil.copy(item, bin_dir)
                            found += 1
                    else:
                        if os.access(item, os.X_OK) or item.name in probable_names:
                            # Avoid copying common archive files or scripts with extensions
                            if item.suffix in ['.py', '.sh', '.txt', '.md', '.c', '.h', '.o', '.a', '.so', '.dll', '.dylib']:
                                continue
                            Colors.print(f"Copying build artifact {item.name}...", Colors.OKBLUE)
                            shutil.copy(item, bin_dir)
                            found += 1
                except OSError:
                    # ignore copy errors for individual files
                    pass
        if found == 0:
            Colors.print("Warning: No build artifacts found to copy", Colors.WARNING)

    @staticmethod
    def _copy_cargo_libs(build_path: Path, install_path: Path) -> None:
        """Helper to find and copy compiled Rust library artifacts.
        Copies .rlib, static and shared library artifacts into <install_prefix>/lib.
        """
        release_dir = build_path / "target" / "release"
        lib_dir = install_path / "lib"
        lib_dir.mkdir(parents=True, exist_ok=True)

        if not release_dir.exists():
            Colors.print(f"Build failed: {release_dir} does not exist", Colors.FAIL)
            return

        patterns = ["*.rlib", "*.a", "*.so", "*.dll", "*.dylib"]
        count = 0
        for pat in patterns:
            for item in release_dir.glob(pat):
                if item.is_file():
                    Colors.print(f"Copying lib {item.name}...", Colors.OKBLUE)
                    shutil.copy(item, lib_dir)
                    count += 1

        if count == 0:
            Colors.print("Warning: No library artifacts found in target/release", Colors.WARNING)

    @staticmethod
    def _copy_all(build_path: Path, install_path: Path) -> None:
        """Copy all files from build_path to install_path."""
        Colors.print(f"Copying all files to {install_path}...", Colors.OKBLUE)
        shutil.copytree(build_path, install_path, dirs_exist_ok=True)

    @staticmethod
    def _copy_gradle_artifacts(build_path: Path, install_path: Path) -> None:
        src = build_path / "build" / "libs"
        if not src.exists():
            return
        for item in src.iterdir():
            shutil.copy2(item, install_path)

    @staticmethod
    def _copy_bazel_artifacts(build_path: Path, install_path: Path) -> None:
        src = build_path / "bazel-bin"
        if not src.exists():
            return
        shutil.copytree(src, install_path, dirs_exist_ok=True)

    @staticmethod
    def _copy_zig_artifacts(build_path: Path, install_path: Path) -> None:
        src = build_path / "zig-out" / "bin"
        dest = install_path / "bin"
        dest.mkdir(parents=True, exist_ok=True)
        if not src.exists(): return
        for item in src.iterdir():
            shutil.copy2(item, dest)

    @staticmethod
    def _copy_maven_artifacts(build_path: Path, install_path: Path) -> None:
        src = build_path / "target"
        if not src.exists():
            return
        for item in src.glob("*.jar"):
            shutil.copy2(item, install_path)

    @staticmethod
    def _copy_swift_artifacts(build_path: Path, install_path: Path) -> None:
        src = build_path / ".build" / "release"
        dest = install_path / "bin"
        dest.mkdir(parents=True, exist_ok=True)
        if not src.exists():
            return
        for item in src.iterdir():
            if item.is_file() and os.access(item, os.X_OK):
                shutil.copy2(item, dest)
            elif os.name == 'nt' and item.suffix == '.exe':
                shutil.copy2(item, dest)

    @staticmethod
    def _has_cargo_binary(source_path: Path) -> bool:
        """Return True if this Cargo package has any binary targets (bins or src/main.rs).
        Uses heuristics: existence of src/main.rs, src/bin/*, or [[bin]] in Cargo.toml.
        """
        # 1. main.rs
        if (source_path / "src" / "main.rs").exists():
            return True
        # 2. src/bin directory exists and has files
        bin_dir = source_path / "src" / "bin"
        if bin_dir.exists() and any(bin_dir.iterdir()):
            return True
        # 3. explicit [[bin]] entries in Cargo.toml
        try:
            toml_path = source_path / "Cargo.toml"
            if toml_path.exists():
                content = toml_path.read_text(encoding='utf-8')
                if "[[bin]]" in content:
                    return True
        except (OSError, UnicodeDecodeError):
            # File not found or decode error - treat as no explicit [[bin]] entries
            pass
        return False


# --- Index Management ---

class RepoIndex:
    """Manage the local sqlite index of repository metadata and sync with the central index."""
    def __init__(self, index_dir: Optional[Path] = None, repo_url: Optional[str] = None) -> None:
        self.index_dir = Path(index_dir) if index_dir is not None else INDEX_DIR
        self.repo_url = repo_url or INDEX_REPO_URL
        self.db_path = self.index_dir / "index.db"
        self._ensure_exists()

    def _ensure_exists(self) -> None:
        if not self.index_dir.exists():
            self.index_dir.mkdir(parents=True, exist_ok=True)
            try:
                # Try to clone index, but don't fail if offline/empty
                validate_repo_url(self.repo_url)
                run_argv(["git", "clone", self.repo_url, "."], cwd=self.index_dir, verbose=False)
            except (CommandExecutionError, ValidationError, OSError):
                # Ignore clone errors (no network or git missing)
                pass

        if not self.db_path.exists():
            self._create_bootstrap_db()
        else:
            # If the DB already exists, ensure schema is migrated if necessary.
            try:
                self._migrate_schema()
            except sqlite3.Error:
                # If migration fails, ignore and continue; DB is likely in usable state.
                pass

    def _create_bootstrap_db(self) -> None:
        conn = sqlite3.connect(self.db_path)
        c = conn.cursor()
        c.execute('''CREATE TABLE IF NOT EXISTS repositories
                     (name text PRIMARY KEY, url text, normalized_url text, description text)''')
        # Simple bootstrap
        normalized_init = RepoIndex.normalize_url('https://github.com/sycomix/anvil-core.git')
        c.execute("INSERT OR IGNORE INTO repositories (name, url, normalized_url, description) VALUES ('anvil-core', 'https://github.com/sycomix/anvil-core.git', ?, 'Anvil Core')", (normalized_init,))
        c.execute("CREATE INDEX IF NOT EXISTS idx_repositories_normalized_url ON repositories(normalized_url)")
        conn.commit()
        conn.close()

    def _migrate_schema(self) -> None:
        """Add normalized_url column if missing and populate existing records."""
        conn = sqlite3.connect(self.db_path)
        c = conn.cursor()
        try:
            c.execute("PRAGMA table_info(repositories)")
            cols = [row[1] for row in c.fetchall()]
            if 'normalized_url' not in cols:
                c.execute("ALTER TABLE repositories ADD COLUMN normalized_url text")
                # Populate normalized_url for existing rows
                c.execute("SELECT name, url FROM repositories")
                rows = c.fetchall()
                for name, url in rows:
                    normalized = RepoIndex.normalize_url(url) if url else None
                    c.execute("UPDATE repositories SET normalized_url=? WHERE name=?", (normalized, name))
                conn.commit()
                # Create an index on normalized_url for fast lookups
                c.execute("CREATE INDEX IF NOT EXISTS idx_repositories_normalized_url ON repositories(normalized_url)")
                conn.commit()
        finally:
            conn.close()

    def ensure_db(self) -> None:
        """Public helper to ensure the DB and schema exist.

        Tests and external callers can use this to make the index DB ready for use.
        """
        self._ensure_exists()

    def get_url(self, name: str) -> Optional[str]:
        try:
            validated = validate_package_name(name)
        except ValidationError:
            return None
        with sqlite3.connect(self.db_path) as conn:
            c = conn.cursor()
            c.execute("SELECT url FROM repositories WHERE name=?", (validated,))
            result = c.fetchone()
            return result[0] if result else None

    def has_url(self, url: str) -> bool:
        """Return True if the given URL is already present in the index DB."""
        if not url:
            return False
        normalized = RepoIndex.normalize_url(url)
        with sqlite3.connect(self.db_path) as conn:
            c = conn.cursor()
            c.execute("SELECT normalized_url, url FROM repositories")
            rows = c.fetchall()
            for (row_norm, row_url) in rows:
                if row_norm and row_norm == normalized:
                    return True
                if row_url and RepoIndex.normalize_url(row_url) == normalized:
                    return True
            return False

    def add_local(self, name: str, url: str) -> bool:
        """Insert a repository into the local index.

        Returns True when a new row was added.  A duplicate URL (under any
        name) returns False.  Reusing an existing name with a different URL is
        refused with ValidationError so a submission cannot hijack a package.
        """
        # Normalize url before adding to avoid duplicates across formats
        validated_name = validate_package_name(name)
        if not url:
            raise ValidationError("URL cannot be empty when adding to index")
        validate_repo_url(url)
        normalized = RepoIndex.normalize_url(url) or url
        with sqlite3.connect(self.db_path) as conn:
            c = conn.cursor()
            existing = c.execute(
                "SELECT url, normalized_url FROM repositories WHERE name=?",
                (validated_name,),
            ).fetchone()
            if existing:
                existing_url, existing_norm = existing
                existing_norm = existing_norm or RepoIndex.normalize_url(existing_url) or existing_url
                if existing_norm == normalized:
                    return False
                raise ValidationError(
                    f"package '{validated_name}' already exists with a different URL "
                    f"({existing_url})"
                )
            duplicate = c.execute(
                "SELECT name FROM repositories WHERE normalized_url=? AND name<>?",
                (normalized, validated_name),
            ).fetchone()
            if duplicate:
                return False
            c.execute(
                "INSERT INTO repositories (name, url, normalized_url, description) VALUES (?, ?, ?, ?)",
                (validated_name, url, normalized, "User added"),
            )
            conn.commit()
        return True

    @staticmethod
    def normalize_url(url: Optional[str]) -> Optional[str]:
        """Return a canonical normalized URL for easier comparison.

        Normalizes forms like git@host:user/repo.git -> https://host/user/repo,
        strips trailing .git and trailing slashes, and lower-cases the URL so
        host-case and path-case variants compare equal.
        """
        if not url:
            return url
        url = url.strip()
        # ssh style: git@host:user/repo.git
        if url.startswith('git@'):
            # Split into host and path
            try:
                user_host, path = url.split(':', 1)
                host = user_host.split('@', 1)[1]
                url = f"https://{host}/{path}"
            except (ValueError, IndexError):
                # Fallback to original
                pass
        # Replace ssh://git@host/ -> https://host/
        if url.startswith('ssh://'):
            parsed = urllib.parse.urlparse(url)
            host = parsed.hostname or parsed.netloc
            path = parsed.path
            url = f"https://{host}{path}"
        # For http/https parse and reconstruct canonical form
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme in ('http', 'https') and parsed.netloc:
            host = parsed.netloc.lower()
            path = parsed.path.rstrip('/')
            # strip .git suffix
            if path.endswith('.git'):
                path = path[:-4]
            url = f"https://{host}{path}"
        # Ensure no trailing slash
        if url.endswith('/'):
            url = url[:-1]
        return url.lower()

    def search(self, query: str) -> List[Tuple[str, str, str]]:
        """Search for repositories matching the query in name or description."""
        with sqlite3.connect(self.db_path) as conn:
            c = conn.cursor()
            pattern = f"%{query}%"
            c.execute("SELECT name, description, url FROM repositories WHERE name LIKE ? OR description LIKE ?", (pattern, pattern))
            rows = c.fetchall()
            return [(str(row[0]), str(row[1]), str(row[2])) for row in rows]

    def repair(self) -> None:
        """Attempt to repair the local index by removing contents and recloning.

        This is an explicit repair action that callers (or the CLI) can invoke.
        It logs user-facing messages and treats failures as non-fatal.
        """
        Colors.print("Repairing local index (reclone)...", Colors.HEADER)
        try:
            validate_repo_url(self.repo_url)
            for p in self.index_dir.iterdir():
                safe_rmtree(p, allowed_parent=self.index_dir)
            run_argv(["git", "clone", self.repo_url, "."], cwd=self.index_dir, verbose=False)
            Colors.print("Local index repaired (recloned).", Colors.OKGREEN)
        except (OSError, CommandExecutionError, ValidationError) as e:
            logger.warning("Index repair failed: %s", getattr(e, 'stderr', str(e)))
            Colors.print("Index repair failed. You can manually remove ~/.anvil/index and run `anvil update`.", Colors.WARNING)

    def _check_database(self, issues: List[str]) -> None:
        db_path = self.index_dir / "index.db"
        if not db_path.exists():
            issues.append("index.db is missing")
            return
        try:
            conn = sqlite3.connect(db_path)
            try:
                integrity = conn.execute("PRAGMA integrity_check").fetchone()
                if not integrity or str(integrity[0]).lower() != 'ok':
                    issues.append(f"index.db integrity check failed: {integrity}")
                    return
                table = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='repositories'"
                ).fetchone()
                if not table:
                    issues.append("index.db has no repositories table")
                    return
                columns = [row[1] for row in conn.execute("PRAGMA table_info(repositories)").fetchall()]
                if 'normalized_url' not in columns:
                    issues.append("index.db schema is missing normalized_url")
            finally:
                conn.close()
        except sqlite3.Error as e:
            issues.append(f"index.db is unreadable: {e}")

    def check(self) -> Tuple[bool, List[str]]:
        """Return (ok, issues) describing the local index health.

        - ok == True when the index is a valid git worktree with the expected
          central-index layout and a readable database.
        - issues is a list of human-readable diagnostic strings.
        """
        issues: List[str] = []
        if not self.index_dir.exists():
            issues.append(f"Index directory missing: {self.index_dir}")
            return False, issues

        git_dir = self.index_dir / '.git'
        if not git_dir.exists():
            issues.append(".git directory missing — index not cloned")
        else:
            try:
                out = run_argv(["git", "rev-parse", "--is-inside-work-tree"], cwd=self.index_dir, verbose=False)
                if str(out).strip().lower() != 'true':
                    issues.append("Git reports this is not a work tree")
            except (CommandExecutionError, subprocess.CalledProcessError, OSError) as e:
                issues.append(f"git rev-parse failed: {getattr(e, 'stderr', str(e))}")

        self._check_database(issues)

        # Report unexpected top-level files which often indicate corruption.
        top_entries = [p.name for p in self.index_dir.iterdir() if p.name != '.git']
        unexpected = sorted(set(top_entries) - EXPECTED_INDEX_ENTRIES)
        if unexpected:
            issues.append(f"Unexpected top-level entries in index: {', '.join(unexpected)}")

        ok = len(issues) == 0
        return ok, issues

    def update(self) -> None:
        """Ensure the local index is synced with the central index.

        If the index folder is missing a valid .git repository we attempt an
        automatic recovery by calling repair(). Failures are logged but do not
        raise to callers (installer must continue even when offline or when
        index is corrupted).
        """
        Colors.print("Syncing Central Index...", Colors.HEADER)

        git_dir = self.index_dir / ".git"
        if git_dir.exists():
            # Verify the index dir is a valid git working tree
            try:
                out = run_argv(["git", "rev-parse", "--is-inside-work-tree"], cwd=self.index_dir, verbose=False)
                if str(out).strip().lower() != 'true':
                    raise CommandExecutionError('git rev-parse', 1, out, 'not a work tree')
            except (CommandExecutionError, subprocess.CalledProcessError, OSError) as e:
                logger.warning("Local index appears invalid: %s — attempting repair", getattr(e, 'stderr', str(e)))
                Colors.print("Local index appears corrupted — Anvil will attempt automatic repair (reclone). If this persists, remove your index directory and re-run `anvil update`.", Colors.WARNING)
                self.repair()
                return

            # If valid, perform a pull
            try:
                run_argv(["git", "pull"], cwd=self.index_dir, verbose=False)
            except (CommandExecutionError, subprocess.CalledProcessError, OSError) as e:
                logger.warning("Central index sync failed: %s", getattr(e, 'stderr', str(e)))
                Colors.print("Could not sync central index (network/auth error). This is non-fatal — you can retry later with `anvil update`.", Colors.WARNING)
                return

        else:
            # No .git present — try repair (clone)
            self.repair()

# --- Main App ---

class Anvil:
    """Main CLI class responsible for forging packages, submitting repos, and housekeeping."""
    def __init__(self, root: Optional[Path] = None) -> None:
        self.root = Path(root) if root is not None else ANVIL_ROOT
        self.build_dir = self.root / "build"
        self.install_dir = self.root / "opt"
        self.bin_dir = self.root / "bin"
        self.index_dir = self.root / "index"
        self._setup_dirs()
        self._ensure_path()
        self.index = RepoIndex(index_dir=self.index_dir)
        # Auto-submit repositories to the central index unless disabled via env var
        val = os.environ.get('ANVIL_AUTO_SUBMIT', '1')
        self.auto_submit = str(val).strip().lower() not in ('0', 'false', 'no')

    def _setup_dirs(self) -> None:
        for p in [self.root, self.build_dir, self.install_dir, self.bin_dir, self.index_dir]:
            p.mkdir(parents=True, exist_ok=True)

    def _ensure_path(self) -> None:
        if str(self.bin_dir) not in os.environ.get("PATH", ""):
            Colors.print(f"WARNING: Add {self.bin_dir} to your PATH.", Colors.WARNING)

    @staticmethod
    def _name_from_repo_url(url: str) -> str:
        cleaned = url.rstrip('/')
        if cleaned.startswith('git@') and ':' in cleaned:
            base = cleaned.rsplit(':', 1)[-1]
        else:
            base = cleaned.rsplit('/', 1)[-1]
        if base.endswith('.git'):
            base = base[:-4]
        return base

    @staticmethod
    def _render_step(step: Union[str, Callable[[Path, Path], None]], install_path: Path) -> Union[str, Callable[[Path, Path], None]]:
        """Render ``{PREFIX}`` placeholders as a single quoted shell argument."""
        if not isinstance(step, str):
            return step
        quoted = shell_quote(install_path)
        return (
            step.replace('"{PREFIX}"', quoted)
            .replace("'{PREFIX}'", quoted)
            .replace("{PREFIX}", quoted)
        )

    def housekeeping(self) -> None:
        """Cleans up build directory contents and orphaned binaries.

        Safety: do NOT remove the Anvil root directory itself; only clear the
        contents of the build directory so accidental deletion of ~/.anvil is prevented.
        """
        Colors.print("Running housekeeping...", Colors.HEADER)

        # Clear contents of the build directory but keep the build dir itself intact
        if self.build_dir.exists():
            for child in self.build_dir.iterdir():
                try:
                    safe_rmtree(child, allowed_parent=self.build_dir)
                except (OSError, ValueError) as e:
                    Colors.print(f"Failed to remove build entry {child}: {e}", Colors.WARNING)
            Colors.print("Build directory cleaned.", Colors.OKGREEN)

        # Remove orphaned binaries (only remove files/symlinks, never directories)
        installed = {p.name for p in self.install_dir.iterdir() if p.is_dir()}
        if self.bin_dir.exists():
            for bin_file in self.bin_dir.iterdir():
                if bin_file.is_dir() and not bin_file.is_symlink():
                    continue
                # On Windows we have shims like <name>.bat -> installed files; check stem
                name = bin_file.stem
                # Only remove the shim if it does NOT correspond to any installed package
                if name not in installed:
                    try:
                        bin_file.unlink()
                        Colors.print(f"Removed orphaned binary: {bin_file.name}", Colors.OKBLUE)
                    except OSError as e:
                        Colors.print(f"Failed to remove binary: {bin_file.name} ({e})", Colors.WARNING)
        Colors.print("Housekeeping complete.", Colors.OKGREEN)

    def forge(
        self,
        target: str,
        msvc_runtime: Optional[str] = None,
        force_pic: Optional[bool] = None,
        check_release: bool = False,
        release_api_base: Optional[str] = None,
    ) -> None:
        """
        Target can be:
        1. A package name in the index (e.g., 'htop')
        2. A git URL (e.g., 'https://github.com/foo/bar')
        3. A local path (e.g., './my-project')

        check_release: opt in to a prebuilt GitHub release.  Source builds are
        the default; prebuilt assets are never substituted silently.
        """
        url: Optional[str] = None
        name: Optional[str] = None
        source_remote: Optional[str] = None
        is_local_source = False

        # 1. Check if it's a URL
        if target.startswith(("http://", "https://", "ssh://", "git://", "file://", "git@")):
            url = validate_repo_url(target)
            name = self._name_from_repo_url(url)
            Colors.print(f"Direct Forge: {name} from {url}", Colors.HEADER)

        # 2. Check if it's a local path
        elif os.path.exists(target) and os.path.isdir(target):
            src_path = Path(target)
            is_local_source = True
            name = src_path.name
            Colors.print(f"Local Forge: {name} from {src_path}", Colors.HEADER)
            # Detect git remote origin if present
            git_dir = src_path / '.git'
            if git_dir.exists():
                try:
                    remote = run_cmd_output(
                        ["git", "config", "--get", "remote.origin.url"],
                        cwd=str(src_path),
                        shell=False,
                    )
                    if remote:
                        source_remote = remote
                        url = remote
                except (FileNotFoundError, subprocess.CalledProcessError, OSError):
                    source_remote = None

        # 3. Check Index
        else:
            url = self.index.get_url(target)
            if not url:
                Colors.print(f"Package '{target}' not found in index.", Colors.FAIL)
                return
            name = target
            Colors.print(f"Index Forge: {name} from {url}", Colors.HEADER)

        if name is None:
            Colors.print("Could not determine a package name for this target.", Colors.FAIL)
            return
        try:
            name = validate_package_name(name)
        except ValidationError as e:
            Colors.print(f"Refusing unsafe package name: {e}", Colors.FAIL)
            return
        if url is not None:
            try:
                validate_repo_url(url)
            except ValidationError as e:
                Colors.print(f"Refusing unsafe repository URL: {e}", Colors.FAIL)
                return

        # Prebuilt releases are opt-in only.
        if check_release:
            release_target = url or name
            if check_for_release(
                release_target,
                install_dir=self.install_dir,
                api_base=release_api_base,
            ):
                Colors.print(f"Platform-matching release found for {name}; skipping build.", Colors.OKGREEN)
                return

        build_path = self.build_dir / name
        install_path = self.install_dir / name
        if not is_within(self.build_dir, build_path) or not is_within(self.install_dir, install_path):
            Colors.print(f"Refusing to use paths outside Anvil's directories for '{name}'.", Colors.FAIL)
            return

        if build_path.exists():
            safe_rmtree(build_path, allowed_parent=self.build_dir)
        build_path.mkdir(parents=True)

        # Fetch Source
        if is_local_source:
            # Local copy - use shutil for cross-platform copies instead of shell 'cp'
            Colors.print("Copying local source to build dir...", Colors.OKBLUE)
            src_path = Path(target)
            for item in src_path.iterdir():
                dest = build_path / item.name
                if item.is_dir():
                    shutil.copytree(item, dest)
                else:
                    shutil.copy2(item, dest)
        else:
            if not url:
                Colors.print("No repository URL available to clone.", Colors.FAIL)
                return
            # Git clone is an Anvil-internal operation: argv, no shell.
            Colors.print("Cloning source...", Colors.OKBLUE)
            run_argv(["git", "clone", "--depth", "1", url, "."], cwd=build_path)

        # Auto-Detect Build System
        steps, binaries, metadata = AutoBuilder.detect(build_path, install_path)

        # Build
        Colors.print("Forging (Building)...", Colors.OKBLUE)
        if install_path.exists():
            safe_rmtree(install_path, allowed_parent=self.install_dir)
        install_path.mkdir(parents=True, exist_ok=True)

        # Prepare a platform-sensitive build env for all build steps so
        # that different compilers used by multi-stage builds consistently
        # link against the same C runtime (particularly on Windows/MSVC).
        # Determine the overrides precedence: CLI args > per-formula metadata > environment
        msvc_override = msvc_runtime if msvc_runtime is not None else metadata.get('msvc_runtime')
        force_pic_override = force_pic if force_pic is not None else metadata.get('force_pic')
        build_env = default_build_env(msvc_runtime_override=msvc_override, force_pic_override=force_pic_override)
        # Post-process CMake steps to inject MSVC runtime choice (if detected) so cmake call uses -D flag
        if os.name == 'nt' and msvc_override:
            cmake_flag = 'MultiThreaded' if str(msvc_override).strip().upper() == 'MT' else 'MultiThreadedDLL'
            processed_steps: List[Union[str, Callable[[Path, Path], None]]] = []
            for step in steps:
                if isinstance(step, str) and 'cmake ' in step and 'CMAKE_MSVC_RUNTIME_LIBRARY' not in step:
                    step = step + f" -DCMAKE_MSVC_RUNTIME_LIBRARY={cmake_flag}"
                elif isinstance(step, str) and 'cmake ' in step and 'CMAKE_MSVC_RUNTIME_LIBRARY' in step:
                    # Replace existing flag
                    step = re.sub(r"-DCMAKE_MSVC_RUNTIME_LIBRARY=[^\s]+", f"-DCMAKE_MSVC_RUNTIME_LIBRARY={cmake_flag}", step)
                processed_steps.append(step)
            steps = processed_steps
        if os.name == 'nt':
            Colors.print(f"Enforcing MSVC runtime in build environment (CL='{build_env.get('CL','')}', CMAKE_MSVC_RUNTIME_LIBRARY='{build_env.get('CMAKE_MSVC_RUNTIME_LIBRARY','')}')", Colors.OKBLUE)

        for step in steps:
            # Step can be a string (package-author shell command) or a callable.
            if callable(step):
                step(build_path, install_path)
                continue
            rendered = self._render_step(step, install_path)
            Colors.print(f"Running: {rendered}")
            try:
                run_cmd(str(rendered), cwd=build_path, env=build_env)
            except CommandExecutionError as cee:
                # Analyze stderr for common link/runtime issues and provide suggestions
                suggestions = detect_lnk_and_pic_issues(getattr(cee, 'stderr', ''))
                if suggestions:
                    Colors.print("Build failed with suggestions:", Colors.WARNING)
                    for s in suggestions:
                        Colors.print(f"  {s}", Colors.WARNING)
                # Re-raise to keep existing behavior (exit or raise)
                raise

        # Link Binaries (Heuristic + Explicit)
        self._link_binaries(install_path, binaries)

        # Cleanup
        safe_rmtree(build_path, allowed_parent=self.build_dir)
        Colors.print(f"Successfully forged {name}!", Colors.OKGREEN)
        # If we installed from a git repo (URL or local git with a remote) and that remote
        # isn't in the local index yet, auto-submit it to produce a PR for maintainers.
        try:
            final_url = source_remote or url
            if self.auto_submit and final_url and not self.index.has_url(final_url):
                Colors.print(f"Repository {final_url} not found in index — submitting a PR to add it.", Colors.HEADER)
                self.submit(final_url)
        except (sqlite3.Error, subprocess.CalledProcessError, OSError, ValueError):
            Colors.print("Auto submission failed; continuing without PR", Colors.WARNING)

    @staticmethod
    def _remove_existing_link(dest: Path) -> bool:
        """Remove an existing file or symlink at ``dest`` without touching directories."""
        if dest.is_symlink() or dest.is_file():
            try:
                dest.unlink()
                return True
            except PermissionError:
                try:
                    os.chmod(dest, stat.S_IWRITE)
                    dest.unlink()
                    return True
                except OSError as e:
                    Colors.print(f"Could not remove old link {dest}: {e}", Colors.WARNING)
                    return False
            except OSError as e:
                Colors.print(f"Could not remove old link {dest}: {e}", Colors.WARNING)
                return False
        if dest.exists():
            Colors.print(f"Refusing to replace non-file path {dest}", Colors.WARNING)
            return False
        return True

    def _link_binaries(self, install_path: Path, explicit_binaries: Sequence[str]) -> None:
        """Link explicit binaries and obvious executables into BIN_DIR."""
        candidates: List[Path] = []

        # 1. Look in common bin folders
        for bin_folder in [install_path / "bin", install_path]:
            if bin_folder.exists():
                for f in bin_folder.iterdir():
                    if f.is_file() and os.access(f, os.X_OK):
                        candidates.append(f)
                    elif f.suffix.lower() in ['.exe', '.bat', '.py', '.sh']:
                        candidates.append(f)

        # 2. Add explicit ones: look for files whose stem matches explicit names
        for b in explicit_binaries:
            for f in install_path.rglob('*'):
                if f.is_file() and f.stem == b:
                    candidates.append(f)

        # 3. Link
        for src in sorted(set(candidates)):
            if src.name.startswith("."):
                continue

            dest = self.bin_dir / src.name
            Colors.print(f"Linking {src.name}...", Colors.OKBLUE)
            if os.name == 'nt':
                # Windows shim. Quote the target so paths containing spaces work.
                # Executables get a .bat shim named after the stem so the bare
                # command name resolves; extensionless targets keep their name.
                suffix = src.suffix.lower()
                if suffix in ('.exe', '.bat', '.cmd'):
                    bat_dest = self.bin_dir / (src.stem + ".bat")
                else:
                    bat_dest = Path(str(dest) + ".bat")
                if not self._remove_existing_link(bat_dest):
                    continue
                try:
                    with open(bat_dest, 'w', encoding='utf-8', newline='\n') as bat:
                        bat.write("@echo off\n")
                        bat.write(f'"{src.resolve()}" %*\n')
                except OSError as e:
                    Colors.print(f"Could not write shim {bat_dest}: {e}", Colors.WARNING)
            else:
                if not self._remove_existing_link(dest):
                    continue
                try:
                    os.symlink(str(src.resolve()), str(dest))
                except OSError as e:
                    Colors.print(f"Could not create symlink {dest}: {e}", Colors.WARNING)

    def submit(self, url: str) -> None:
        """Add a repository to the local index and print a PR link."""
        try:
            validate_repo_url(url)
            name = validate_package_name(self._name_from_repo_url(url))
        except ValidationError as e:
            Colors.print(f"Refusing invalid submission: {e}", Colors.FAIL)
            return

        # 1. Add Locally
        try:
            added = self.index.add_local(name, url)
        except ValidationError as e:
            Colors.print(f"Refusing submission: {e}", Colors.FAIL)
            return
        if added:
            Colors.print(f"Added '{name}' to local index.", Colors.OKGREEN)
        else:
            Colors.print(f"'{name}' or its URL is already present in the local index.", Colors.WARNING)

        # 2. Generate PR Link
        payload = {"name": name, "url": url}
        json_content = json.dumps(payload, indent=2)
        base = "https://github.com/sycomix/Anvil_Index/new/main"
        params = {
            "filename": f"submissions/{name}.json",
            "value": json_content,
            "message": f"Add {name}"
        }
        final_url = f"{base}?{urllib.parse.urlencode(params)}"

        Colors.print("\n=== Submit to Global Index ===", Colors.HEADER)
        print(f"{final_url}\n")
        Colors.print("Click link to track this repo in the global index.", Colors.OKBLUE)

    def search(self, query: str) -> None:
        """Search for packages."""
        results = self.index.search(query)
        if not results:
            Colors.print(f"No packages found matching '{query}'.", Colors.WARNING)
            return

        Colors.print(f"Found {len(results)} packages:", Colors.HEADER)
        for name, desc, url in results:
            print(f"{Colors.BOLD}{name}{Colors.ENDC} - {desc} ({url})")

    def uninstall(self, name: str) -> None:
        """Remove a package and its binaries."""
        try:
            validated = validate_package_name(name)
        except ValidationError as e:
            Colors.print(f"Refusing unsafe package name: {e}", Colors.FAIL)
            return
        install_path = self.install_dir / validated
        if not is_within(self.install_dir, install_path):
            Colors.print(f"Refusing to uninstall outside {self.install_dir}: {validated}", Colors.FAIL)
            return
        if not install_path.exists():
            Colors.print(f"Package '{validated}' is not installed.", Colors.FAIL)
            return

        Colors.print(f"Uninstalling {validated}...", Colors.HEADER)
        install_resolved = str(install_path.resolve())

        # 1. Remove linked binaries
        count = 0
        for bin_file in self.bin_dir.iterdir():
            if bin_file.is_dir() and not bin_file.is_symlink():
                continue

            should_remove = False
            try:
                # Windows .bat shim check
                if os.name == 'nt' and bin_file.suffix.lower() == '.bat' and bin_file.is_file():
                    content = bin_file.read_text(encoding='utf-8', errors='ignore')
                    if install_resolved in content:
                        should_remove = True
                # Unix symlink check
                elif bin_file.is_symlink():
                    target = bin_file.resolve()
                    if is_within(install_path, target):
                        should_remove = True

                if should_remove:
                    bin_file.unlink()
                    Colors.print(f"Removed shim/link: {bin_file.name}", Colors.OKBLUE)
                    count += 1

            except OSError as e:
                Colors.print(f"Error checking {bin_file.name}: {e}", Colors.WARNING)

        # 2. Remove package directory
        safe_rmtree(install_path, allowed_parent=self.install_dir)
        Colors.print(f"Successfully uninstalled {validated}.", Colors.OKGREEN)

def main() -> None:
    parser = argparse.ArgumentParser(description="Anvil: Source Forge")
    subparsers = parser.add_subparsers(dest="command")

    # FORGE: The main tool. Accepts Name, URL, or Path.
    forge_parser = subparsers.add_parser("forge", help="Install from Index, URL, or Path")
    forge_parser.add_argument("target")
    forge_parser.add_argument("--msvc-runtime", choices=['MD', 'MT'], help="Override MSVC runtime used for builds (MD or MT)")
    forge_parser.add_argument("--force-pic", action='store_true', help="Force -fPIC on POSIX builds (overrides env/meta)")
    forge_parser.add_argument(
        "--prebuilt-release", "--release", dest="prebuilt_release", action="store_true",
        help="Opt in to a prebuilt GitHub release asset (default: build from source)",
    )
    forge_parser.add_argument(
        "--no-release-check", action="store_true",
        help="Deprecated compatibility flag; source builds are already the default",
    )

    # SUBMIT: Add to index
    subparsers.add_parser("submit", help="Add URL to index").add_argument("url")

    # SEARCH
    subparsers.add_parser("search", help="Search for packages").add_argument("query")

    # UNINSTALL
    subparsers.add_parser("uninstall", help="Uninstall a package").add_argument("name")

    subparsers.add_parser("update", help="Update index")
    subparsers.add_parser("list", help="List installed")

    # Index maintenance (repair/check)
    index_parser = subparsers.add_parser("index", help="Index maintenance commands")
    index_sub = index_parser.add_subparsers(dest="index_cmd")
    index_sub.add_parser("repair", help="Repair local index (reclone)")
    index_sub.add_parser("check", help="Check local index health and report issues")

    subparsers.add_parser("housekeeping", help="Clean up builds and binaries")

    args = parser.parse_args()
    anvil = Anvil()

    if args.command == "forge":
        check_release = bool(getattr(args, 'prebuilt_release', False)) and not getattr(args, 'no_release_check', False)
        anvil.forge(args.target, msvc_runtime=args.msvc_runtime, force_pic=args.force_pic, check_release=check_release)
    elif args.command == "submit":
        anvil.submit(args.url)
    elif args.command == "search":
        anvil.search(args.query)
    elif args.command == "uninstall":
        anvil.uninstall(args.name)
    elif args.command == "update":
        anvil.index.update()
    elif args.command == "index":
        if getattr(args, 'index_cmd', None) == 'repair':
            anvil.index.repair()
        elif getattr(args, 'index_cmd', None) == 'check':
            ok, issues = anvil.index.check()
            if ok:
                Colors.print("Local index looks healthy.", Colors.OKGREEN)
            else:
                Colors.print("Local index has issues:", Colors.WARNING)
                for i in issues:
                    Colors.print(f" - {i}", Colors.WARNING)
        else:
            parser.print_help()
    elif args.command == "list":
        for p in anvil.install_dir.iterdir():
            print(p.name)
    elif args.command == "housekeeping":
        anvil.housekeeping()
    else:
        parser.print_help()

if __name__ == "__main__":
    main()