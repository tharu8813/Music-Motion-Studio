from hashlib import sha256
from io import BytesIO
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from app.services.online_fonts import OnlineFont, download_font, fetch_font_data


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
