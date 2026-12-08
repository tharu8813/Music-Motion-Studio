"""Consistent chrome for every dialog in the studio.

Installed once on the application by ``apply_studio_style``. The first time a
dialog is shown it receives the shared outer margins, form rhythm and footer
treatment, and its affirmative action is highlighted when the dialog did not
choose a primary button itself.

This module is presentation-only: it never connects signals, changes button
roles, reorders widgets or alters any value. A dialog opts out with
``dialog.setProperty("studioChrome", False)``.
"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtWidgets import (
    QAbstractButton, QApplication, QDialog, QDialogButtonBox, QFileDialog,
    QFormLayout, QLabel, QLayout, QMessageBox, QPushButton, QVBoxLayout, QWidget,
)

from app.ui.form_layout import style_dialog_actions, style_form

#: Outer padding of a standard dialog (left, top, right, bottom).
DIALOG_MARGINS = (20, 18, 20, 16)
#: Margins up to this size are treated as "not deliberately designed".
_LOOSE_MARGIN_LIMIT = 12
#: Roles that may carry the accent, in order of preference.
_AFFIRMATIVE_ROLES = (
    QDialogButtonBox.ButtonRole.AcceptRole,
    QDialogButtonBox.ButtonRole.YesRole,
    QDialogButtonBox.ButtonRole.ApplyRole,
)


def is_primary(button: QAbstractButton) -> bool:
    return bool(button.property("primary")) or button.objectName() in {"primaryButton", "exportButton"}


def _is_danger(button: QAbstractButton) -> bool:
    return bool(button.property("danger")) or button.objectName() == "dangerButton"


def _repolish(widget: QWidget) -> None:
    style = widget.style()
    style.unpolish(widget)
    style.polish(widget)
    widget.update()


def mark_primary(button: QAbstractButton, primary: bool = True) -> None:
    """Give one action the accent treatment (presentation only)."""
    button.setProperty("primary", primary)
    _repolish(button)


def add_dialog_header(
    layout: QVBoxLayout, title: str, subtitle: str = "", *, index: int = 0,
) -> tuple[QLabel, QLabel]:
    """Insert the shared title/subtitle pair at the top of ``layout``."""
    title_label = QLabel(title)
    title_label.setObjectName("dialogTitle")
    title_label.setWordWrap(True)
    subtitle_label = QLabel(subtitle)
    subtitle_label.setObjectName("dialogSubtitle")
    subtitle_label.setWordWrap(True)
    subtitle_label.setVisible(bool(subtitle))
    layout.insertWidget(index, title_label)
    layout.insertWidget(index + 1, subtitle_label)
    return title_label, subtitle_label


def add_window_title_header(
    dialog: QWidget, layout: QVBoxLayout, subtitle: QLabel | None = None, *, index: int = 0,
) -> QLabel:
    """Insert a title that mirrors ``dialog.windowTitle()``.

    Dialogs already retranslate their window title, so the visible heading
    follows language changes without extra wiring. An existing description
    label passed as ``subtitle`` is moved right below the title and restyled.
    """
    title_label = QLabel(dialog.windowTitle())
    title_label.setObjectName("dialogTitle")
    # Window titles are short; a wrapping label would change height with the
    # dialog width and nudge everything below it while resizing.
    dialog.windowTitleChanged.connect(title_label.setText)
    layout.insertWidget(index, title_label)
    if subtitle is not None:
        layout.removeWidget(subtitle)
        layout.insertWidget(index + 1, subtitle)
        set_header_role(subtitle=subtitle)
    return title_label


def set_header_role(title: QLabel | None = None, subtitle: QLabel | None = None) -> None:
    """Restyle existing labels as the dialog's title/subtitle."""
    for label, name in ((title, "dialogTitle"), (subtitle, "dialogSubtitle")):
        if label is not None:
            label.setObjectName(name)
            label.setWordWrap(True)
            _repolish(label)


def _respect_layout_minimum(dialog: QDialog) -> None:
    """Never open a dialog smaller than its layout can lay out without clipping.

    An explicit ``setMinimumSize`` stops Qt from applying the layout minimum,
    so groups were squeezed until their contents overlapped. The result stays
    within the available screen area; larger forms scroll (``AdaptiveDialog``).
    """
    layout = dialog.layout()
    if layout is None or layout.sizeConstraint() != QLayout.SizeConstraint.SetDefaultConstraint:
        return
    layout.activate()
    needed = layout.totalMinimumSize()
    screen = dialog.screen()
    if screen is None or needed.isEmpty():
        return
    area = screen.availableGeometry()
    width = min(max(dialog.minimumWidth(), needed.width()), max(1, area.width() - 40))
    height = min(max(dialog.minimumHeight(), needed.height()), max(1, area.height() - 60))
    if width > dialog.minimumWidth() or height > dialog.minimumHeight():
        dialog.setMinimumSize(width, height)
    if dialog.width() < width or dialog.height() < height:
        dialog.resize(max(dialog.width(), width), max(dialog.height(), height))


def polish_dialog(dialog: QDialog) -> None:
    """Apply the shared chrome once. Safe to call repeatedly."""
    if dialog.property("studioChromeApplied") or dialog.property("studioChrome") is False:
        return
    dialog.setProperty("studioChromeApplied", True)
    if isinstance(dialog, (QFileDialog, QMessageBox)):
        return
    if dialog.windowFlags() & Qt.WindowType.Popup == Qt.WindowType.Popup:
        return
    layout = dialog.layout()
    if layout is not None:
        margins = layout.contentsMargins()
        values = (margins.left(), margins.top(), margins.right(), margins.bottom())
        # Zero margins mark full-bleed, custom-chrome windows; leave those alone.
        if any(values) and max(values) <= _LOOSE_MARGIN_LIMIT:
            layout.setContentsMargins(*DIALOG_MARGINS)
            if layout.spacing() < 10:
                layout.setSpacing(10)
    _respect_layout_minimum(dialog)
    for form in dialog.findChildren(QFormLayout):
        # Only forms that kept Qt's default spacing; compact editors set theirs.
        if form.horizontalSpacing() < 0 and form.verticalSpacing() < 0:
            style_form(form)
    boxes = dialog.findChildren(QDialogButtonBox)
    for box in boxes:
        if not box.objectName():
            style_dialog_actions(box)
    buttons = dialog.findChildren(QPushButton)
    if any(is_primary(button) for button in buttons):
        return
    for role in _AFFIRMATIVE_ROLES:
        for box in boxes:
            for button in box.buttons():
                if box.buttonRole(button) == role and not _is_danger(button):
                    mark_primary(button)
                    return


class DialogChromeFilter(QObject):
    """Application-wide event filter that polishes dialogs on first show."""

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt API
        if event.type() == QEvent.Type.Show and isinstance(watched, QDialog):
            try:
                polish_dialog(watched)
            except RuntimeError:  # Deleted C++ object while closing.
                pass
        return False


def install_dialog_chrome(application: QApplication) -> None:
    if application.property("studioDialogChrome"):
        return
    chrome = DialogChromeFilter(application)
    application.installEventFilter(chrome)
    application.setProperty("studioDialogChrome", True)
