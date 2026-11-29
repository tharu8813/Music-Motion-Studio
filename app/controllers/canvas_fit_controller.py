"""Coalesced canvas refits after workspace and major window-state changes."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, Qt, QTimer

if TYPE_CHECKING:
    from app.ui.main_window import MainWindow


class CanvasFitController(QObject):
    """Own the pending refit and its GUI-thread, window-bound timer."""

    def __init__(self, window: MainWindow) -> None:
        super().__init__(window)
        self.window = window
        self.pending = False
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.apply_pending)

    def window_state_changed(self, old_state: Qt.WindowState, new_state: Qt.WindowState) -> None:
        """Fit after maximize/restore without resetting zoom on ordinary resizes."""
        was_minimized = bool(old_state & Qt.WindowState.WindowMinimized)
        is_minimized = bool(new_state & Qt.WindowState.WindowMinimized)
        maximize_changed = bool(
            old_state & Qt.WindowState.WindowMaximized
        ) != bool(new_state & Qt.WindowState.WindowMaximized)
        fullscreen_changed = bool(
            old_state & Qt.WindowState.WindowFullScreen
        ) != bool(new_state & Qt.WindowState.WindowFullScreen)
        if is_minimized:
            self.pending = True
            self.timer.stop()
            return
        if was_minimized or maximize_changed or fullscreen_changed:
            self.schedule(100)

    def schedule(self, delay_ms: int = 0) -> None:
        """Coalesce layout-driven fit requests until the Canvas is usable."""
        self.pending = True
        if self.window.isMinimized():
            self.timer.stop()
            return
        self.timer.start(max(0, int(delay_ms)))

    def apply_pending(self) -> None:
        """Apply one pending fit without making the project look edited."""
        if not self.pending:
            return
        window = self.window
        if window.isMinimized() or window._inline_preview is not None:
            return
        self.pending = False
        with window.project_session.suspend_changes():
            window.canvas.refit_artboard()
