from concurrent.futures import CancelledError
from pathlib import Path
import subprocess
from threading import Event
import unittest
from unittest.mock import patch

from app.ffmpeg.input_queue import adapt_rawvideo_input_queues


def pipe(path="canvas.fifo"):
    return ["-thread_queue_size", "4", "-probesize", "32",
            "-analyzeduration", "0", "-f", "rawvideo",
            "-pix_fmt", "bgr0", "-video_size", "16x16",
            "-framerate", "60", "-i", path]


def passed():
    return subprocess.CompletedProcess([], 0, b"0, 0, 0\n0, 1, 1\n0, 2, 2\n", b"")


def rejected():
    return subprocess.CompletedProcess([], 1, b"",
        b"Option thread_queue_size cannot be applied to input url fixture.")


class InputQueueCompatibilityTests(unittest.TestCase):
    def test_legacy_retains_explicit_queue_and_probes_once(self):
        args = pipe() + pipe(r"\\.\pipe\layer")
        with patch("app.ffmpeg.input_queue._probe", return_value=passed()) as probe:
            self.assertEqual(adapt_rawvideo_input_queues("ffmpeg", args), args)
        self.assertEqual(probe.call_count, 1)
        self.assertTrue(probe.call_args.args[2])

    def test_rejection_and_successful_default_removes_only_rawvideo_input_prefixes(self):
        first = pipe()
        second = pipe(r"\\.\pipe\layer")
        output = ["-thread_queue_size", "4", "-f", "mp4", "movie.mp4"]
        args = first + second + output
        with patch("app.ffmpeg.input_queue._probe", side_effect=[rejected(), passed()]) as probe:
            self.assertEqual(adapt_rawvideo_input_queues("ffmpeg", args),
                             first[2:] + second[2:] + output)
        self.assertEqual([call.args[2] for call in probe.call_args_list], [True, False])
        self.assertEqual(args[:2], ["-thread_queue_size", "4"])

    def test_no_matching_pipe_does_not_launch_probe(self):
        args = pipe("ordinary.raw") + ["-thread_queue_size", "4", "output.mp4"]
        with patch("app.ffmpeg.input_queue._probe") as probe:
            self.assertEqual(adapt_rawvideo_input_queues("ffmpeg", args), args)
        probe.assert_not_called()

    def test_inconclusive_and_failed_default_preserve_original(self):
        for results in ([subprocess.CompletedProcess([], 1, b"", b"missing codec")],
                        [rejected(), rejected()],
                        [subprocess.TimeoutExpired("ffmpeg", 5)],
                        [OSError("unavailable")]):
            with self.subTest(results=results), patch(
                "app.ffmpeg.input_queue._probe", side_effect=results
            ):
                self.assertEqual(adapt_rawvideo_input_queues("ffmpeg", pipe()), pipe())

    def test_cancellation_propagates_without_retry(self):
        event = Event()
        event.set()
        with patch("app.ffmpeg.input_queue._probe", side_effect=CancelledError) as probe:
            with self.assertRaises(CancelledError):
                adapt_rawvideo_input_queues("ffmpeg", pipe(), cancel_event=event)
        probe.assert_called_once()
        self.assertIs(probe.call_args.args[3], event)


if __name__ == "__main__":
    unittest.main()
