"""Read-only recovery dialog contracts with a real GUI event loop."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from threading import Event, get_ident
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from PySide6.QtWidgets import QApplication
from app.dialogs.native_staging_dialog import NativeStagingDialog


class NativeStagingDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def pump_until(self, predicate):
        deadline = monotonic() + 5
        while not predicate() and monotonic() < deadline:
            self.app.processEvents()
            sleep(.005)
        self.app.processEvents()
        self.assertTrue(predicate())

    def test_background_scan_and_partial_report(self):
        release, started = Event(), Event()
        gui_id = get_ident()
        threads = []

        def scan():
            threads.append(get_ident())
            started.set()
            if not release.wait(5):
                raise RuntimeError("test timed out")
            return {
                "jobs": [{"job_id": "a" * 32, "status": "running_observed", "members": [
                    {"directory": "example/staging", "stale": True, "logical_bytes": 1048576,
                     "files": 2, "size_complete": False},
                ]}],
                "observed_logical_bytes": 1048576, "observed_size_complete": False,
            }

        with patch("app.dialogs.native_staging_dialog.build_native_staging_report", side_effect=scan) as build:
            dialog = NativeStagingDialog(korean=False)
            try:
                self.pump_until(started.is_set)
                self.assertFalse(dialog.refresh_button.isEnabled())
                self.assertNotEqual(threads, [gui_id])
                dialog.refresh()
                build.assert_called_once()
                release.set()
                self.pump_until(dialog.refresh_button.isEnabled)
                self.assertIn("partial size scan", dialog.summary.text())
                self.assertIn("Running process observed", dialog.details.toPlainText())
                self.assertIn("1.00 MiB", dialog.details.toPlainText())
                self.assertTrue(dialog.details.isReadOnly())
            finally:
                release.set()
                dialog.reject()
                dialog.deleteLater()

    def test_close_discards_scan_without_waiting_or_touching_widgets(self):
        release, started, done = Event(), Event(), Event()

        def scan():
            started.set()
            try:
                release.wait(5)
                return {}
            finally:
                done.set()

        with patch("app.dialogs.native_staging_dialog.build_native_staging_report", side_effect=scan):
            dialog = NativeStagingDialog()
            try:
                self.pump_until(started.is_set)
                dialog.reject()
                self.assertFalse(done.is_set())
                self.assertIsNone(dialog._queue)
                self.assertFalse(dialog._timer.isActive())
                release.set()
                self.pump_until(done.is_set)
                self.assertEqual(dialog.details.toPlainText(), "")
            finally:
                release.set()
                dialog.deleteLater()

    def test_scan_failure_can_be_retried(self):
        with patch("app.dialogs.native_staging_dialog.build_native_staging_report",
                   side_effect=[OSError("unavailable"), {"root_unavailable": True}]):
            dialog = NativeStagingDialog()
            try:
                self.pump_until(dialog.refresh_button.isEnabled)
                self.assertEqual(dialog.summary.text(), "Scan failed")
                self.assertEqual(dialog.details.toPlainText(), "unavailable")
                dialog.refresh_button.click()
                self.pump_until(dialog.refresh_button.isEnabled)
                self.assertIn("unavailable", dialog.summary.text())
            finally:
                dialog.reject()
                dialog.deleteLater()


if __name__ == "__main__":
    unittest.main()
