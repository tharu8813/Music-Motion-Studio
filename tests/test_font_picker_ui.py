"""UI tests for FontFamilyCombo recent fonts and OnlineFontDialog list previews."""

from __future__ import annotations

import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PySide6.QtCore import QSettings, Qt
from PySide6.QtGui import QFont, QFontDatabase
from PySide6.QtWidgets import QApplication

from app.dialogs.online_font_dialog import OnlineFontDialog
from app.inspector.font_family_combo import FontFamilyCombo, _RECENT_SETTINGS_KEY
from app.services.online_fonts import OnlineFont


class FontPickerUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._prev_recent = QSettings().value(_RECENT_SETTINGS_KEY)
        QSettings().remove(_RECENT_SETTINGS_KEY)
        self.addCleanup(self._restore_settings)

    def _restore_settings(self):
        if self._prev_recent is None:
            QSettings().remove(_RECENT_SETTINGS_KEY)
        else:
            QSettings().setValue(_RECENT_SETTINGS_KEY, self._prev_recent)

    def test_recent_fonts_appear_at_top_with_separator_and_persist(self):
        fake_families = ["Arial", "Malgun Gothic", "Noto Sans KR", "Pretendard"]
        chosen_first = "Pretendard"
        chosen_second = "Noto Sans KR"

        with patch("app.inspector.font_family_combo.QFontDatabase.families", return_value=fake_families):
            combo = FontFamilyCombo()
            combo.record_recent(chosen_first)
            combo.record_recent(chosen_second)
            combo.record_recent("NonExistentFont_12345")
            combo.showPopup()

            self.assertEqual(combo.itemText(0), chosen_second)
            self.assertEqual(combo.itemText(1), chosen_first)
            self.assertEqual(combo._separator_row, 2)
            self.assertEqual(combo.recent_families(), (chosen_second, chosen_first))
            # No duplicate in the remaining section.
            remaining = [combo.itemText(row) for row in range(3, combo.count())]
            self.assertEqual(remaining, ["Arial", "Malgun Gothic"])
            combo.hidePopup()

            # Re-selecting an earlier recent font moves it back to the very top.
            combo.record_recent(chosen_first)
            combo.showPopup()
            self.assertEqual(combo.itemText(0), chosen_first)
            self.assertEqual(combo.itemText(1), chosen_second)
            combo.hidePopup()

            # New instance loads persisted recent fonts from QSettings.
            reopened = FontFamilyCombo()
            self.assertEqual(reopened.itemText(0), chosen_first)
            self.assertEqual(reopened.itemText(1), chosen_second)
            self.assertEqual(reopened._separator_row, 2)

    def test_online_dialog_filters_sources_and_applies_list_item_font_preview(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        sample_google = OnlineFont("Alpha Google", "google/alpha.ttf", "e", source="google")
        sample_share = OnlineFont(
            "Beta Share", "fontshare/beta.ttf", "e",
            source="fontshare", download_url="https://cdn.fontshare.com/wf/beta.ttf",
        )
        sample_kr = OnlineFont(
            "Pretendard", "community/pretendard/Pretendard-Regular.otf", "ke",
            source="community", korean_name="프리텐다드",
        )
        catalog = (sample_google, sample_share, sample_kr)

        with (
            patch("app.services.online_fonts.QStandardPaths.writableLocation", return_value=folder.name),
            patch("app.dialogs.online_font_dialog.load_cached_catalog", return_value=(catalog, True)),
            patch("app.dialogs.online_font_dialog.QFontDatabase.addApplicationFontFromData", return_value=77),
            patch("app.dialogs.online_font_dialog.QFontDatabase.applicationFontFamilies", return_value=["Alpha Google"]),
            patch("app.dialogs.online_font_dialog.QFontDatabase.removeApplicationFont") as mock_remove,
        ):
            dialog = OnlineFontDialog(None, korean=True, language=0, auto_fetch_remote=False)
            self.assertEqual(dialog.listing.count(), 3)

            # Registering list preview data applies FontRole to the matching list item.
            family = dialog._register_list_preview(sample_google, b"\x00\x01\x00\x00" + b"\x00" * 128, is_subset=True)
            self.assertEqual(family, "Alpha Google")
            item = dialog._font_to_item[sample_google]
            font_role = item.data(Qt.ItemDataRole.FontRole)
            self.assertIsInstance(font_role, QFont)
            self.assertEqual(font_role.family(), "Alpha Google")

            # Filtering by source shows only fonts from that provider.
            fsh_index = dialog.source_combo.findData("fontshare")
            self.assertGreaterEqual(fsh_index, 0)
            dialog.source_combo.setCurrentIndex(fsh_index)
            self.assertEqual(dialog.listing.count(), 1)
            self.assertEqual(dialog.listing.item(0).text(), "Beta Share")

            # Closing dialog releases temporary list-preview application fonts.
            dialog.done(0)
            mock_remove.assert_called_with(77)


if __name__ == "__main__":
    unittest.main()
