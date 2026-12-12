"""The CI FFmpeg helper never skips verification or forgets GITHUB_ENV."""

from __future__ import annotations

import io
import os
import threading
from urllib.error import HTTPError
from urllib.parse import urlsplit, parse_qs
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from app.ffmpeg.managed_installer import (
    FFmpegInstallCancelled, FFmpegInstallError, ManagedFFmpegInstaller,
)
from scripts import setup_ci_ffmpeg


class TestCiFFmpegSetupTests(unittest.TestCase):
    def test_writes_path_of_verified_installation(self) -> None:
        with TemporaryDirectory() as raw:
            root = Path(raw)
            environment_file = root / "github-env"
            with patch.dict(os.environ, {"RUNNER_TEMP": raw, "GITHUB_ENV": str(environment_file), "GITHUB_PATH": ""}), \
                    patch.object(setup_ci_ffmpeg, "ManagedFFmpegInstaller") as installer:
                installer.return_value.install_release.return_value = SimpleNamespace(
                    executable=root / "ffmpeg" / "bin" / "ffmpeg.exe", version="9.0.2",
                )
                self.assertEqual(setup_ci_ffmpeg.main(), 0)
            self.assertEqual(
                environment_file.read_text(encoding="utf-8"),
                f"PLAYLIST_CANVAS_TEST_FFMPEG={root / 'ffmpeg' / 'bin' / 'ffmpeg.exe'}\n",
            )
            installer.assert_called_once_with(root / "ffmpeg-tests-attempt-1")
            installer.return_value.install_release.assert_called_once_with(setup_ci_ffmpeg.ci_release())

    def test_writes_verified_bin_to_optional_github_path(self) -> None:
        with TemporaryDirectory() as raw:
            root = Path(raw)
            env = root / "github-env"
            github_path = root / "github-path"
            binary = root / "bin" / "ffmpeg.exe"
            with patch.dict(os.environ, {"RUNNER_TEMP": raw, "GITHUB_ENV": str(env),
                                         "GITHUB_PATH": str(github_path)}), \
                    patch.object(setup_ci_ffmpeg, "ManagedFFmpegInstaller") as installer:
                installer.return_value.install_release.return_value = SimpleNamespace(
                    executable=binary, version="9.0.2")
                self.assertEqual(setup_ci_ffmpeg.main(), 0)
            self.assertEqual(github_path.read_text(encoding="utf-8"), f"{binary.parent}\n")

    def test_ci_release_uses_one_dated_series_and_checksum_manifest(self) -> None:
        release = setup_ci_ffmpeg.ci_release()
        self.assertEqual(release.series, "9.0")
        self.assertEqual(release.release_tag, "autobuild-2026-10-31-12-59")
        self.assertEqual(release.build, "n9.0.2-39-g7adfbe40dc")
        self.assertEqual(release.published_at, "2026-10-31")
        self.assertEqual(release.archive_name, "ffmpeg-n9.0.2-39-g7adfbe40dc-win64-gpl-9.0.zip")
        self.assertIn("/" + release.release_tag + "/", release.archive_url)
        self.assertTrue(release.archive_url.endswith(release.archive_name))
        self.assertEqual(release.checksum_url.rsplit("/", 1)[0],
                         release.archive_url.rsplit("/", 1)[0])
        self.assertTrue(release.checksum_url.endswith("/checksums.sha256"))

    def test_retry_uses_fresh_destination(self) -> None:
        with TemporaryDirectory() as raw:
            root = Path(raw)
            environment_file = root / "github-env"
            with patch.dict(os.environ, {"RUNNER_TEMP": raw, "GITHUB_ENV": str(environment_file), "GITHUB_PATH": ""}), \
                    patch.object(setup_ci_ffmpeg, "ManagedFFmpegInstaller") as installer, \
                    patch.object(setup_ci_ffmpeg.time, "sleep") as sleep:
                installer.return_value.install_release.side_effect = [
                    FFmpegInstallError("transient"),
                    SimpleNamespace(executable=root / "ffmpeg.exe", version="9.0.2"),
                ]
                self.assertEqual(setup_ci_ffmpeg.main(), 0)
            self.assertEqual(
                [call.args[0] for call in installer.call_args_list],
                [root / "ffmpeg-tests-attempt-1", root / "ffmpeg-tests-attempt-2"],
            )
            sleep.assert_called_once_with(5)
            self.assertEqual(installer.return_value.install_release.call_count, 2)
            self.assertTrue(all(call.args == (setup_ci_ffmpeg.ci_release(),)
                                for call in installer.return_value.install_release.call_args_list))


class ManagedAssetRedirectTests(unittest.TestCase):
    @staticmethod
    def expired():
        return HTTPError("https://release-assets.githubusercontent.com/expired",
                         618, "jwt:expired", {}, io.BytesIO())

    @staticmethod
    def response(data):
        response = io.BytesIO(data)
        response.headers = {"Content-Length": str(len(data))}
        return response

    def test_checksum_retry_refreshes_original_dated_asset(self):
        url = setup_ci_ffmpeg.ci_release().checksum_url
        cancelled = Mock(spec=threading.Event)
        cancelled.is_set.return_value = False
        cancelled.wait.return_value = False
        with patch("app.ffmpeg.managed_installer.urlopen", side_effect=[
            self.expired(), self.expired(), self.response(b"verified manifest"),
        ]) as open_url:
            self.assertEqual(ManagedFFmpegInstaller()._download_text(url, cancelled),
                             "verified manifest")
        requests = [call.args[0] for call in open_url.call_args_list]
        self.assertEqual(requests[0].full_url, url)
        retries = [urlsplit(request.full_url) for request in requests[1:]]
        self.assertTrue(all(item.netloc == "github.com" and item.path == urlsplit(url).path
                            for item in retries))
        self.assertNotEqual(retries[0].query, retries[1].query)
        for request, item in zip(requests[1:], retries, strict=True):
            self.assertIn("_playlistcanvas_retry", parse_qs(item.query))
            self.assertEqual(request.get_header("Cache-control"), "no-cache")
        self.assertEqual([call.args[0] for call in cancelled.wait.call_args_list], [1, 3])

    def test_archive_uses_same_refresh_and_preserves_exact_bytes(self):
        url = setup_ci_ffmpeg.ci_release().archive_url
        cancelled = Mock(spec=threading.Event)
        cancelled.is_set.return_value = False
        cancelled.wait.return_value = False
        payload = b"archive payload"
        with TemporaryDirectory() as raw:
            destination = Path(raw) / "archive.zip"
            with patch("app.ffmpeg.managed_installer.urlopen", side_effect=[
                self.expired(), self.response(payload),
            ]) as open_url:
                ManagedFFmpegInstaller()._download_file(url, destination, None, cancelled)
            self.assertEqual(destination.read_bytes(), payload)
            self.assertEqual(open_url.call_count, 2)
            self.assertEqual(urlsplit(open_url.call_args.args[0].full_url).path,
                             urlsplit(url).path)

    def test_expired_redirect_retry_is_bounded(self):
        cancelled = Mock(spec=threading.Event)
        cancelled.is_set.return_value = False
        cancelled.wait.return_value = False
        with patch("app.ffmpeg.managed_installer.urlopen", side_effect=[
            self.expired(), self.expired(), self.expired(),
        ]) as open_url:
            with self.assertRaises(FFmpegInstallError) as raised:
                ManagedFFmpegInstaller()._download_text(
                    setup_ci_ffmpeg.ci_release().checksum_url, cancelled)
        self.assertEqual(open_url.call_count, 3)
        self.assertEqual(raised.exception.__cause__.code, 618)

    def test_cancellation_interrupts_retry_wait(self):
        cancelled = threading.Event()

        def cancel_during_wait(_delay):
            cancelled.set()
            return True

        with patch.object(cancelled, "wait", side_effect=cancel_during_wait), patch(
            "app.ffmpeg.managed_installer.urlopen", side_effect=self.expired(),
        ) as open_url:
            with self.assertRaises(FFmpegInstallCancelled):
                ManagedFFmpegInstaller()._download_text(
                    setup_ci_ffmpeg.ci_release().checksum_url, cancelled)
        open_url.assert_called_once()

    def test_other_http_errors_and_untrusted_urls_are_not_retried(self):
        for url, status in (
            (setup_ci_ffmpeg.ci_release().checksum_url, 404),
            ("https://example.org/checksums.sha256", 618),
            ("https://github.com/another/repo/releases/download/tag/checksums.sha256", 618),
        ):
            with self.subTest(url=url, status=status), patch(
                "app.ffmpeg.managed_installer.urlopen",
                side_effect=HTTPError(url, status, "failed", {}, io.BytesIO()),
            ) as open_url:
                with self.assertRaises(FFmpegInstallError):
                    ManagedFFmpegInstaller()._download_text(url, threading.Event())
                open_url.assert_called_once()


if __name__ == "__main__":
    unittest.main()
