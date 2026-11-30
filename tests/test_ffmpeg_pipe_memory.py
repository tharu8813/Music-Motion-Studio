import unittest
from threading import Event
from unittest.mock import Mock, call
from scripts.benchmark_ffmpeg_pipe_memory import feed_stream, validate_media


class PipeMemoryValidationTests(unittest.TestCase):
    def test_independent_producer_supplies_its_own_cfr_targets_and_eof(self):
        stream = Mock()
        cancelled = Event()
        result = feed_stream(stream, ["first", "second"], 2, 2, cancelled)
        self.assertEqual(stream.submit.call_args_list, [
            call("first", 0.5, target_frame_count=2),
            call("second", 0.5, target_frame_count=3),
            call("second", 0.5, target_frame_count=4),
        ])
        stream.finish.assert_called_once()
        self.assertIs(result, stream.finish.return_value)

    def test_cancelled_producer_does_not_submit_or_finish(self):
        stream = Mock()
        cancelled = Event()
        cancelled.set()
        with self.assertRaisesRegex(RuntimeError, "cancelled"):
            feed_stream(stream, ["first", "second"], 2, 2, cancelled)
        stream.submit.assert_not_called()
        stream.finish.assert_not_called()

    def test_media_requires_decoded_frames_fps_dimensions_and_audio_duration(self):
        video = {"codec_type": "video", "width": 1920, "height": 1080,
                 "avg_frame_rate": "60/1", "nb_read_frames": "1800", "duration": "30"}
        audio = {"codec_type": "audio", "duration": "30.01"}
        validate_media({"streams": [video, audio]}, 1920, 1080, 1800, 60)
        for streams in ([video], [video, {**audio, "duration": "29"}],
                        [{**video, "nb_read_frames": "1799"}, audio],
                        [{**video, "avg_frame_rate": "30/1"}, audio],
                        [{**video, "width": 1280}, audio],
                        [video, {**audio, "duration": "NaN"}]):
            with self.subTest(streams=streams), self.assertRaises(RuntimeError):
                validate_media({"streams": streams}, 1920, 1080, 1800, 60)


if __name__ == "__main__":
    unittest.main()
