"""Prebuilt release opt-in, matching, integrity and extraction tests.

The network path is exercised against a real local HTTP server serving release
metadata and assets; no urllib calls are mocked.
"""
import hashlib
import io
import json
import platform
import tarfile
import tempfile
import threading
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, List

from anvil import (
    Anvil,
    _asset_name_matches_platform,
    _parse_checksum_text,
    _safe_extract_archive,
    _verify_file_checksum,
    check_for_release,
)
from tests.helpers import TempAnvilRoot, write_formula_project


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - http.server API
        self.server.requests.append(self.path)  # type: ignore[attr-defined]
        body = self.server.routes.get(self.path)  # type: ignore[attr-defined]
        if body is None:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        return


class ReleaseServer:
    """A real local HTTP server whose routes can be filled after binding."""

    def __init__(self) -> None:
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.httpd.routes = {}  # type: ignore[attr-defined]
        self.httpd.requests = []  # type: ignore[attr-defined]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self) -> str:
        host, port = self.httpd.server_address[:2]
        return f"http://{host}:{port}"

    @property
    def requests(self) -> List[str]:
        return self.httpd.requests  # type: ignore[attr-defined]

    def route(self, path: str, body: bytes) -> None:
        self.httpd.routes[path] = body  # type: ignore[attr-defined]

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


def host_asset_name(name: str = "tool") -> str:
    system = platform.system().lower()
    if system.startswith("win"):
        os_token = "windows"
    elif system == "darwin":
        os_token = "darwin"
    else:
        os_token = "linux"
    machine = platform.machine().lower()
    arch_token = "aarch64" if machine in ("aarch64", "arm64") else "x86_64"
    return f"{name}-{os_token}-{arch_token}.zip"


def make_zip(entries: Dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buffer.getvalue()


class TestAssetMatching(unittest.TestCase):
    def test_exact_os_and_arch_tokens(self) -> None:
        self.assertTrue(_asset_name_matches_platform("tool-linux-x86_64.tar.gz", "Linux", "x86_64"))
        self.assertTrue(_asset_name_matches_platform("tool-windows-x64.zip", "Windows", "AMD64"))
        self.assertTrue(_asset_name_matches_platform("tool-darwin-arm64.tar.gz", "Darwin", "arm64"))
        self.assertTrue(_asset_name_matches_platform("tool-linux-universal.tar.gz", "Linux", "x86_64"))

    def test_wrong_architecture_never_matches(self) -> None:
        self.assertFalse(_asset_name_matches_platform("tool-linux-aarch64.tar.gz", "Linux", "x86_64"))
        self.assertFalse(_asset_name_matches_platform("tool-windows-arm64.zip", "Windows", "AMD64"))
        self.assertFalse(_asset_name_matches_platform("tool-linux.tar.gz", "Linux", "x86_64"))
        self.assertFalse(_asset_name_matches_platform("tool-darwin-x86_64.tar.gz", "Linux", "x86_64"))


class TestChecksums(unittest.TestCase):
    def test_parse_checksum_file(self) -> None:
        digest = "a" * 64
        self.assertEqual(
            _parse_checksum_text(f"{digest}  tool-linux-x86_64.tar.gz\n", "tool-linux-x86_64.tar.gz"),
            ("sha256", digest),
        )
        self.assertIsNone(_parse_checksum_text("garbage\n", "tool-linux-x86_64.tar.gz"))

    def test_verify_file_checksum(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "asset.bin"
            path.write_bytes(b"payload")
            digest = hashlib.sha256(b"payload").hexdigest()
            self.assertTrue(_verify_file_checksum(path, "sha256", digest))
            self.assertFalse(_verify_file_checksum(path, "sha256", "0" * 64))


class TestArchiveContainment(unittest.TestCase):
    def test_zip_traversal_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "bad.zip"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("../evil.txt", "pwned")
            with self.assertRaises(ValueError):
                _safe_extract_archive(archive, Path(tmp) / "dest")

    def test_tar_traversal_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "bad.tar"
            with tarfile.open(archive, "w") as tf:
                info = tarfile.TarInfo("../evil.txt")
                data = b"pwned"
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
            with self.assertRaises(ValueError):
                _safe_extract_archive(archive, Path(tmp) / "dest")

    def test_normal_archive_is_extracted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "good.zip"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("bin/tool", "ok")
            dest = Path(tmp) / "dest"
            _safe_extract_archive(archive, dest)
            self.assertEqual((dest / "bin" / "tool").read_text(encoding="utf-8"), "ok")


class TestReleaseDownload(unittest.TestCase):
    def setUp(self) -> None:
        self.anvil = TempAnvilRoot(self)
        self.server = ReleaseServer()
        self.addCleanup(self.server.close)
        self.install_dir = self.anvil.install
        self.api_path = "/repos/user/tool/releases/latest"

    def configure(self, assets: List[Dict[str, object]]) -> None:
        self.server.route(self.api_path, json.dumps({"assets": assets}).encode("utf-8"))

    def asset(self, name: str, body: bytes, **extra: object) -> Dict[str, object]:
        path = f"/assets/{name}"
        self.server.route(path, body)
        value: Dict[str, object] = {
            "name": name,
            "browser_download_url": f"{self.server.base_url}{path}",
        }
        value.update(extra)
        return value

    def test_checksum_mismatch_is_refused(self) -> None:
        asset = self.asset(
            "tool-linux-x86_64.tar.gz",
            b"payload",
            digest="sha256:" + "0" * 64,
        )
        self.configure([asset])
        self.assertFalse(
            check_for_release(
                "https://github.com/user/tool",
                system="Linux",
                machine="x86_64",
                install_dir=self.install_dir,
                api_base=self.server.base_url,
            )
        )
        self.assertFalse((self.install_dir / "tool").exists())

    def test_wrong_architecture_asset_is_not_downloaded(self) -> None:
        asset = self.asset("tool-linux-aarch64.tar.gz", b"payload")
        self.configure([asset])
        self.assertFalse(
            check_for_release(
                "https://github.com/user/tool",
                system="Linux",
                machine="x86_64",
                install_dir=self.install_dir,
                api_base=self.server.base_url,
            )
        )
        self.assertIn(self.api_path, self.server.requests)
        self.assertNotIn("/assets/tool-linux-aarch64.tar.gz", self.server.requests)
        self.assertFalse((self.install_dir / "tool").exists())

    def test_traversal_archive_is_rejected(self) -> None:
        asset = self.asset(
            "tool-linux-x86_64.zip",
            make_zip({"../evil.txt": b"pwned"}),
        )
        self.configure([asset])
        self.assertFalse(
            check_for_release(
                "https://github.com/user/tool",
                system="Linux",
                machine="x86_64",
                install_dir=self.install_dir,
                api_base=self.server.base_url,
            )
        )
        self.assertFalse((self.install_dir / "tool").exists())

    def test_verified_asset_installs(self) -> None:
        payload = make_zip({"bin/tool": b"working\n"})
        digest = hashlib.sha256(payload).hexdigest()
        asset = self.asset(
            "tool-linux-x86_64.zip",
            payload,
            digest=f"sha256:{digest}",
        )
        self.configure([asset])
        self.assertTrue(
            check_for_release(
                "https://github.com/user/tool",
                system="Linux",
                machine="x86_64",
                install_dir=self.install_dir,
                api_base=self.server.base_url,
            )
        )
        self.assertEqual(
            (self.install_dir / "tool" / "bin" / "tool").read_text(encoding="utf-8"),
            "working\n",
        )

    def test_unverified_asset_installs_after_warning(self) -> None:
        asset = self.asset("tool-linux-x86_64.zip", make_zip({"bin/tool": b"unverified\n"}))
        self.configure([asset])
        self.assertTrue(
            check_for_release(
                "https://github.com/user/tool",
                system="Linux",
                machine="x86_64",
                install_dir=self.install_dir,
                api_base=self.server.base_url,
            )
        )
        self.assertTrue((self.install_dir / "tool" / "bin" / "tool").exists())


class TestForgeReleaseOptIn(unittest.TestCase):
    def setUp(self) -> None:
        self.anvil = TempAnvilRoot(self)
        self.server = ReleaseServer()
        self.addCleanup(self.server.close)

    def test_plain_forge_never_consults_releases(self) -> None:
        project = self.anvil.tmp / "plain-project"
        write_formula_project(project, name="plain-project")
        a = Anvil(root=self.anvil.root)
        a.auto_submit = False
        a.forge(str(project), release_api_base=self.server.base_url)
        self.assertEqual(self.server.requests, [])
        self.assertTrue((self.anvil.install / "plain-project").exists())

    def test_opt_in_release_installs_without_cloning(self) -> None:
        asset_name = host_asset_name("tool")
        payload = make_zip({"bin/tool": b"prebuilt\n"})
        digest = hashlib.sha256(payload).hexdigest()
        self.server.route(
            "/repos/user/tool/releases/latest",
            json.dumps(
                {
                    "assets": [
                        {
                            "name": asset_name,
                            "browser_download_url": f"{self.server.base_url}/assets/{asset_name}",
                            "digest": f"sha256:{digest}",
                        }
                    ]
                }
            ).encode("utf-8"),
        )
        self.server.route(f"/assets/{asset_name}", payload)
        a = Anvil(root=self.anvil.root)
        a.auto_submit = False
        a.forge(
            "https://github.com/user/tool",
            check_release=True,
            release_api_base=self.server.base_url,
        )
        installed = self.anvil.install / "tool" / "bin" / "tool"
        self.assertTrue(installed.exists())
        self.assertEqual(installed.read_text(encoding="utf-8"), "prebuilt\n")
        self.assertIn(f"/assets/{asset_name}", self.server.requests)


if __name__ == "__main__":
    unittest.main()
