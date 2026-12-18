from hashlib import sha256
from io import BytesIO
import json
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from app.services.online_fonts import (
    CATALOG,
    OnlineFont,
    download_font,
    fetch_font_data,
    fetch_preview_font_data,
    fetch_remote_catalog,
    iter_downloaded_fonts,
    load_cached_catalog,
)


_FAKE_TTF = b"\x00\x01\x00\x00" + b"\x00" * 256


class OnlineFontTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        location = patch("app.services.online_fonts.QStandardPaths.writableLocation", return_value=folder.name)
        location.start()
        self.addCleanup(location.stop)
        self.font = OnlineFont("Test", "test/Test.ttf", "e", 4, sha256(b"font").hexdigest())
        self.license = BytesIO(b"SIL OPEN FONT LICENSE")

    @patch("app.services.online_fonts.urlopen")
    def test_preview_stays_in_memory_and_apply_reuses_data(self, request):
        request.side_effect = [BytesIO(b"font"), self.license]
        data = fetch_font_data(self.font, Event())
        self.assertEqual(data, b"font")
        self.assertFalse(self.font.path.parent.exists())
        path = download_font(self.font, Event(), data)
        self.assertEqual(path.read_bytes(), data)
        self.assertEqual(request.call_count, 2)

    @patch("app.services.online_fonts.urlopen")
    def test_save_with_license_and_reuse_offline(self, request):
        request.side_effect = [self.license, BytesIO(b"font")]
        path = download_font(self.font, Event())
        self.assertEqual(path.read_bytes(), b"font")
        self.assertTrue(path.with_name("OFL.txt").exists())
        self.assertEqual(download_font(self.font, Event()), path)
        self.assertEqual(request.call_count, 2)

    @patch("app.services.online_fonts.urlopen")
    def test_corrupt_font_is_not_saved(self, request):
        request.side_effect = [self.license, BytesIO(b"oops")]
        with self.assertRaises(ValueError):
            download_font(self.font, Event())
        self.assertFalse(self.font.path.exists())

    @patch("app.services.online_fonts.urlopen")
    def test_cancel_before_font_transfer(self, request):
        request.return_value = self.license
        cancelled = Event()
        cancelled.set()
        self.assertIsNone(download_font(self.font, cancelled))
        request.assert_not_called()
        self.assertFalse(self.font.path.exists())

    @patch("app.services.online_fonts.urlopen")
    def test_remote_catalog_merges_fontsource_and_fontshare_and_caches(self, request):
        fs_payload = json.dumps([
            {
                "id": "orbit",
                "family": "Orbit",
                "subsets": ["korean", "latin"],
                "weights": [400],
                "type": "google",
                "license": "OFL-1.1",
            },
            {
                "id": "d2coding",
                "family": "D2Coding",
                "subsets": ["korean"],
                "weights": [400, 700],
                "type": "other",
                "license": "OFL-1.1",
            },
            {
                "id": "bagel-fat-one",
                "family": "Bagel Fat One",
                "subsets": ["korean", "latin"],
                "weights": [400],
                "type": "google",
                "license": "OFL-1.1",
            },
        ]).encode("utf-8")
        fsh_payload = json.dumps({
            "fonts": [
                {
                    "name": "Satoshi",
                    "slug": "satoshi",
                    "styles": [
                        {
                            "default": True,
                            "weight": {"number": 400},
                            "file": "//cdn.fontshare.com/wf/ABC/DEF/GHI",
                        }
                    ],
                }
            ]
        }).encode("utf-8")
        request.side_effect = [BytesIO(fs_payload), BytesIO(fsh_payload)]

        merged = fetch_remote_catalog(Event())
        by_name = {font.name: font for font in merged}

        self.assertIn("Orbit", by_name)
        self.assertEqual(by_name["Orbit"].source, "google")
        self.assertEqual(by_name["Orbit"].languages, "ke")
        self.assertIn("D2Coding", by_name)
        self.assertEqual(by_name["D2Coding"].source, "fontsource")
        self.assertIn("Satoshi", by_name)
        self.assertEqual(by_name["Satoshi"].source, "fontshare")
        self.assertTrue(by_name["Satoshi"].download_url.endswith(".ttf"))
        # Built-in pinned Google font should remain authoritative over remote duplicate.
        self.assertTrue(by_name["Bagel Fat One"].is_pinned_google)
        # Curated Korean open-source fonts should be in built-in catalog.
        self.assertIn("Pretendard", {font.name for font in CATALOG})

        cached, is_fresh = load_cached_catalog()
        self.assertTrue(is_fresh)
        self.assertIn("Satoshi", {font.name for font in cached})

    @patch("app.services.online_fonts.urlopen")
    def test_google_subset_preview_uses_css2_and_disk_cache(self, request):
        css = b"@font-face { src: url(https://fonts.gstatic.com/l/font?kit=abc) format('truetype'); }"
        request.side_effect = [BytesIO(css), BytesIO(_FAKE_TTF)]
        font = OnlineFont("Orbit", "google/orbit.ttf", "ke", source="google")

        data, is_subset = fetch_preview_font_data(font, "오르빗 · Orbit", Event())
        self.assertEqual(data, _FAKE_TTF)
        self.assertTrue(is_subset)
        self.assertEqual(request.call_count, 2)

        # Second call hits disk cache with no network request.
        cached_data, cached_subset = fetch_preview_font_data(font, "오르빗 · Orbit", Event())
        self.assertEqual(cached_data, _FAKE_TTF)
        self.assertTrue(cached_subset)
        self.assertEqual(request.call_count, 2)
        # Previews are excluded from downloaded fonts scan.
        self.assertEqual(iter_downloaded_fonts(), [])

    @patch("app.services.online_fonts.urlopen")
    def test_fontshare_and_fontsource_download_and_scan(self, request):
        fsh_font = OnlineFont(
            "Satoshi",
            "fontshare/satoshi.ttf",
            "e",
            source="fontshare",
            download_url="https://cdn.fontshare.com/wf/ABC.ttf",
            license_name="ITF Free Font",
        )
        fs_font = OnlineFont(
            "D2Coding",
            "fontsource/d2coding.ttf",
            "k",
            source="fontsource",
            source_id="d2coding",
            license_name="OFL-1.1",
        )
        fs_detail = json.dumps({
            "defSubset": "korean",
            "variants": {
                "400": {
                    "normal": {
                        "korean": {"url": {"ttf": "https://cdn.jsdelivr.net/fontsource/fonts/d2coding/korean-400-normal.ttf"}}
                    }
                }
            },
        }).encode("utf-8")
        request.side_effect = [BytesIO(_FAKE_TTF), BytesIO(fs_detail), BytesIO(_FAKE_TTF)]

        p1 = download_font(fsh_font, Event())
        p2 = download_font(fs_font, Event())
        self.assertTrue(p1.is_file())
        self.assertTrue(p2.is_file())
        downloaded = set(iter_downloaded_fonts())
        self.assertEqual(downloaded, {p1, p2})
