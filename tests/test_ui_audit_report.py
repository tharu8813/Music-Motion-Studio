"""Audit reports must not silently accept missing or failed captures."""
import unittest

from tools.capture_ui_audit import PHASE7_SCREENS, audit_failed, audit_report


class UIAuditReportTests(unittest.TestCase):
    def test_all_phase7_states_have_distinct_names(self):
        expected = {f"{locale}-{screen}" for locale in ("ko", "en") for screen in PHASE7_SCREENS}
        self.assertEqual(len(expected), 12)
        results = [{"screen": name, "size": [100, 100]} for name in expected]
        self.assertFalse(audit_failed(audit_report(results, expected, expected)))

    def test_missing_capture_fails(self):
        report = audit_report([], {"ko-inspector-search"}, set())
        self.assertEqual(report["missing"], ["ko-inspector-search"])
        self.assertTrue(audit_failed(report))

    def test_error_fails_even_if_dialog_was_captured(self):
        failure = {"screen": "settings-tab", "error": "RuntimeError: capture failed"}
        report = audit_report([failure], {"settings"}, {"settings"})
        self.assertEqual(report["errors"], [failure])
        self.assertTrue(audit_failed(report))


if __name__ == "__main__":
    unittest.main()
