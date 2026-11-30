import unittest

from scripts.diagnose_ffmpeg_input_queues import (
    queue_options, test_passed, without_explicit_input_queue,
)


class QueueDiagnosticTests(unittest.TestCase):
    def test_only_queue_like_advertised_options_are_probed(self):
        self.assertEqual(queue_options(
            "  -input_queue_size <int> input queue\n"
            "  -demux_queue_size <int> packets\n"
            "  -thread_queue_size <int> muxer queue\n"
            "  -audio_queue <int> unrelated\n"
            "  -threads <int> count\n"
        ), ["-demux_queue_size", "-input_queue_size", "-thread_queue_size"])

    def test_experiment_only_removes_known_rawvideo_input_prefix(self):
        args = ["-thread_queue_size", "4", "-f", "rawvideo", "-i", "pipe",
                "-thread_queue_size", "4"]
        self.assertEqual(without_explicit_input_queue(args), args[2:])
        self.assertEqual(args[:2], ["-thread_queue_size", "4"])
        for bad in ([], ["-thread_queue_size", "8", "-f", "rawvideo", "-i", "pipe"],
                    ["-thread_queue_size", "4", "-f", "mp4", "-i", "file"]):
            with self.assertRaises(ValueError):
                without_explicit_input_queue(bad)

    def test_skipped_timeout_and_failed_tests_are_not_passes(self):
        ok = {"returncode": 0, "timeout": False}
        self.assertTrue(test_passed(ok, "Ran 1 test in 1.0s\n\nOK\n"))
        self.assertFalse(test_passed(ok, "Ran 1 test in 1.0s\n\nOK (skipped=1)\n"))
        self.assertFalse(test_passed(ok, "Ran 0 tests in 0.0s\n\nOK\n"))
        self.assertFalse(test_passed({**ok, "returncode": 1}, "Ran 1 test\nOK\n"))
        self.assertFalse(test_passed({**ok, "timeout": True}, "Ran 1 test\nOK\n"))


if __name__ == "__main__":
    unittest.main()
