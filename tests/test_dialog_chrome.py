"""Contracts for the shared dialog chrome applied to every dialog on first show."""

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QFontMetrics
from PySide6.QtWidgets import (
    QApplication, QDialog, QDialogButtonBox, QFormLayout, QGroupBox, QLabel,
    QLineEdit, QListWidget, QMessageBox, QPushButton, QStyle, QVBoxLayout,
)

from app.ui.design_system import apply_studio_style
from app.ui.dialog_chrome import (
    DIALOG_MARGINS, add_window_title_header, is_primary, polish_dialog,
)
from app.ui.studio_icons import StudioIconStyle


def _dialog(margins=(9, 9, 9, 9), buttons=None):
    dialog = QDialog()
    layout = QVBoxLayout(dialog)
    layout.setContentsMargins(*margins)
    form = QFormLayout()
    field = QLineEdit("kept")
    form.addRow("Name", field)
    layout.addLayout(form)
    box = QDialogButtonBox(buttons or (QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel))
    layout.addWidget(box)
    return dialog, layout, form, field, box


class DialogChromeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_loose_margins_forms_and_affirmative_action_are_standardized(self):
        dialog, layout, form, field, box = _dialog()
        self.addCleanup(dialog.deleteLater)
        polish_dialog(dialog)
        margins = layout.contentsMargins()
        self.assertEqual(
            (margins.left(), margins.top(), margins.right(), margins.bottom()), DIALOG_MARGINS,
        )
        self.assertEqual(form.verticalSpacing(), 10)
        self.assertEqual(field.text(), "kept")
        self.assertEqual(box.objectName(), "dialogActions")
        self.assertTrue(is_primary(box.button(QDialogButtonBox.StandardButton.Ok)))
        self.assertFalse(is_primary(box.button(QDialogButtonBox.StandardButton.Cancel)))

    def test_designed_dialogs_keep_their_own_choices(self):
        full_bleed, layout, *_rest, box = _dialog(margins=(0, 0, 0, 0))
        self.addCleanup(full_bleed.deleteLater)
        polish_dialog(full_bleed)
        self.assertEqual(layout.contentsMargins().left(), 0)

        chosen, _layout, _form, _field, box = _dialog()
        self.addCleanup(chosen.deleteLater)
        own = QPushButton("Own primary", chosen)
        own.setProperty("primary", True)
        polish_dialog(chosen)
        self.assertFalse(is_primary(box.button(QDialogButtonBox.StandardButton.Ok)))

        opted_out, _layout, *_rest, box = _dialog()
        self.addCleanup(opted_out.deleteLater)
        opted_out.setProperty("studioChrome", False)
        polish_dialog(opted_out)
        self.assertFalse(is_primary(box.button(QDialogButtonBox.StandardButton.Ok)))

    def test_danger_accept_button_is_never_highlighted(self):
        dialog, _layout, _form, _field, box = _dialog()
        self.addCleanup(dialog.deleteLater)
        box.button(QDialogButtonBox.StandardButton.Ok).setObjectName("dangerButton")
        polish_dialog(dialog)
        self.assertFalse(is_primary(box.button(QDialogButtonBox.StandardButton.Ok)))

    def test_dialog_is_never_smaller_than_its_layout_needs(self):
        dialog = QDialog()
        self.addCleanup(dialog.deleteLater)
        dialog.setMinimumSize(300, 120)
        dialog.resize(300, 120)
        layout = QVBoxLayout(dialog)
        group = QGroupBox("Videos")
        group_layout = QVBoxLayout(group)
        media = QListWidget()
        media.setMinimumHeight(240)
        group_layout.addWidget(media)
        layout.addWidget(group)
        polish_dialog(dialog)
        self.assertGreaterEqual(dialog.height(), 240)
        self.assertGreaterEqual(dialog.minimumHeight(), 240)

    def test_window_title_header_follows_retranslation(self):
        dialog = QDialog()
        self.addCleanup(dialog.deleteLater)
        layout = QVBoxLayout(dialog)
        intro = QLabel("Intro")
        layout.addWidget(QLineEdit())
        layout.addWidget(intro)
        dialog.setWindowTitle("설정")
        title = add_window_title_header(dialog, layout, intro)
        self.assertEqual(title.objectName(), "dialogTitle")
        self.assertIs(layout.itemAt(0).widget(), title)
        self.assertIs(layout.itemAt(1).widget(), intro)
        self.assertEqual(intro.objectName(), "dialogSubtitle")
        dialog.setWindowTitle("Settings")
        self.assertEqual(title.text(), "Settings")

    def test_footer_order_puts_apply_before_cancel(self):
        style = StudioIconStyle("Fusion")
        self.assertEqual(
            style.styleHint(QStyle.StyleHint.SH_DialogButtonLayout),
            QDialogButtonBox.ButtonLayout.KdeLayout.value,
        )

    def test_message_box_does_not_clip_korean_or_long_text(self):
        apply_studio_style(self.app)
        messages = (
            "프로젝트 저장과 작업 정리를 건너뛰고 즉시 종료합니다.\n"
            "저장되지 않은 변경 사항은 사라집니다. 정말 강제 종료할까요?",
            "아주 긴 한 줄 안내 메시지가 팝업창에 표시될 때도 오른쪽 글자가 짤리지 않고 "
            "자동으로 줄바꿈되거나 창 너비가 충분히 확보되어야 합니다.",
        )
        for text in messages:
            box = QMessageBox()
            self.addCleanup(box.deleteLater)
            box.setIcon(QMessageBox.Icon.Warning)
            box.setWindowTitle("강제 종료 확인")
            box.setText(text)
            box.setStandardButtons(
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
            )
            box.show()
            self.app.processEvents()
            label = box.findChild(QLabel, "qt_msgbox_label")
            self.assertIsNotNone(label)
            metrics = QFontMetrics(label.font())
            widest_line = max(metrics.horizontalAdvance(line) for line in text.splitlines())
            if not label.wordWrap():
                self.assertGreaterEqual(label.width(), widest_line)
            needed_height = (
                label.heightForWidth(label.width())
                if label.hasHeightForWidth()
                else label.sizeHint().height()
            )
            self.assertGreaterEqual(label.height(), needed_height)
            box.close()


if __name__ == "__main__":
    unittest.main()
