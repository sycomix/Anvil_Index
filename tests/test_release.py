"""Prebuilt release opt-in, architecture matching, integrity and extraction tests."""
import hashlib
import io
import json
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import anvil
from anvil import (
    Anvil,
    _asset_name_matches_platform,
    _parse_checksum_text,
    _safe_extract_archive,
    _verify_file_checksum,
    check_for_release,
)
from tests.helpers import TempAnvilRoot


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


class TestReleaseOptIn(unittest.TestCase):
    def setUp(self) -> None:
        self.anvil = TempAnvilRoot(self)
        self.project = self.anvil.tmp / "project"
        self.project.mkdir()
        (self.project / "anvil.json").write_text(json.dumps({"build": {"common": []}}), encoding="utf-8")

    def test_plain_forge_never_consults_releases(self) -> None:
        a = Anvil()
        with mock.patch("anvil.check_for_release") as release:
            a.forge(str(self.project))
        release.assert_not_called()

    def test_opt_in_consults_releases(self) -> None:
        a = Anvil()
        with mock.patch("anvil.check_for_release", return_value=True) as release:
            a.forge(str(self.project), check_release=True)
        release.assert_called_once()
        self.assertFalse((self.anvil.install / "project").exists())


class TestReleaseDownload(unittest.TestCase):
    def setUp(self) -> None:
        self.anvil = TempAnvilRoot(self)

    def _api_response(self, assets):
        response = mock.MagicMock()
        response.status = 200
        response.read.return_value = json.dumps({"assets": assets}).encode("utf-8")
        context = mock.MagicMock()
        context.__enter__.return_value = response
        return context

    def test_checksum_mismatch_is_refused(self) -> None:
        asset = {
            "name": "tool-linux-x86_64.tar.gz",
            "browser_download_url": "https://example.com/tool.tar.gz",
            "digest": "sha256:" + "0" * 64,
        }
        with mock.patch("anvil.platform.system", return_value="Linux"), mock.patch(
            "anvil.platform.machine", return_value="x86_64"
        ), mock.patch("anvil.urllib.request.urlopen", return_value=self._api_response([asset])), mock.patch(
            "anvil.urllib.request.urlretrieve", side_effect=lambda url, path: Path(path).write_bytes(b"payload")
        ):
            self.assertFalse(check_for_release("https://github.com/user/tool"))
        self.assertFalse((self.anvil.install / "tool").exists())

    def test_wrong_architecture_asset_is_not_downloaded(self) -> None:
        asset = {
            "name": "tool-linux-aarch64.tar.gz",
            "browser_download_url": "https://example.com/tool.tar.gz",
        }
        with mock.patch("anvil.platform.system", return_value="Linux"), mock.patch(
            "anvil.platform.machine", return_value="x86_64"
        ), mock.patch("anvil.urllib.request.urlopen", return_value=self._api_response([asset])), mock.patch(
            "anvil.urllib.request.urlretrieve"
        ) as retrieve:
            self.assertFalse(check_for_release("https://github.com/user/tool"))
        retrieve.assert_not_called()

    def test_traversal_archive_is_rejected(self) -> None:
        asset = {
            "name": "tool-linux-x86_64.zip",
            "browser_download_url": "https://example.com/tool.zip",
        }

        def write_zip(url: str, path: str) -> None:
            with zipfile.ZipFile(path, "w") as zf:
                zf.writestr("../evil.txt", "pwned")

        with mock.patch("anvil.platform.system", return_value="Linux"), mock.patch(
            "anvil.platform.machine", return_value="x86_64"
        ), mock.patch("anvil.urllib.request.urlopen", return_value=self._api_response([asset])), mock.patch(
            "anvil.urllib.request.urlretrieve", side_effect=write_zip
        ):
            self.assertFalse(check_for_release("https://github.com/user/tool"))
        self.assertFalse((self.anvil.install / "tool").exists())


if __name__ == "__main__":
    unittest.main()
