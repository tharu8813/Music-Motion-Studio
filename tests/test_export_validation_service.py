import json
from concurrent.futures import CancelledError
from subprocess import CompletedProcess
from threading import Event
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.services.export_validation_service import (
    EXPORT_FPS_OPTIONS,
    select_export_work_mode,
    validate_audio_export_output,
    validate_export_output,
)


class ExportValidationServiceTests(unittest.TestCase):
    def test_video_and_audio_codec_expectations_are_advisory(self):
        from app.services.export_policy import ExportPolicy
        for encoder, expected, actual, audio, passed in (
            ("libx264", "h264", "h264", "aac", True),
            ("h264_nvenc", "h264", "h264", "aac", True),
            ("h264_qsv", "h264", "h264", "aac", True),
            ("h264_amf", "h264", "h264", "aac", True),
            ("h264_mf", "h264", "h264", "aac", True),
            ("libx265", "hevc", "hevc", "aac", True),
            ("hevc_nvenc", "hevc", "hevc", "aac", True),
            ("hevc_qsv", "hevc", "hevc", "aac", True),
            ("hevc_amf", "hevc", "hevc", "aac", True),
            ("libx265", "hevc", "h264", "aac", False),
            ("h264_nvenc", "h264", "hevc", "aac", False),
            ("libx264", "h264", "", "aac", False),
            ("libx264", "h264", "h264", "opus", False),
            ("libx264", "h264", "h264", "", False),
            ("libx264", "h264", "h264", None, False),
        ):
            with self.subTest(encoder=encoder, video=actual, audio=audio):
                streams = [{"codec_type": "video", "codec_name": actual,
                            "width": 64, "height": 64, "avg_frame_rate": "30/1",
                            "duration": "1.0", "nb_frames": "30"}]
                if audio is not None:
                    streams.append({"codec_type": "audio", "codec_name": audio, "duration": "1.0"})
                payload = {"streams": streams, "format": {"duration": "1.0"}}
                completed = CompletedProcess([], 0, json.dumps(payload), "")
                with (
                    patch("app.services.export_validation_service._find_ffprobe", return_value=Path("ffprobe")),
                    patch("app.services.export_validation_service.subprocess.run", return_value=completed),
                ):
                    result = ExportPolicy.validate_output(
                        "video.mp4", width=64, height=64, fps=30,
                        duration_seconds=1, ffmpeg_executable=None, video_encoder=encoder,
                    )
                self.assertTrue(result.available)
                self.assertEqual(result.passed, passed)
                self.assertEqual(result.codec, actual)
                if expected != actual:
                    self.assertTrue(any(f"expected {expected}" in msg for msg in result.warnings))
                if audio is not None and audio != "aac":
                    self.assertTrue(any("expected aac" in msg for msg in result.warnings))
                if audio is None:
                    self.assertIn("No audio stream was found.", result.warnings)

    def test_cancellation_is_not_reported_as_unavailable_metadata(self):
        with patch("app.services.export_validation_service._find_ffprobe", return_value=Path("ffprobe")), \
             patch("app.services.export_validation_service.run_probe", side_effect=CancelledError()):
            with self.assertRaises(CancelledError):
                validate_export_output("video.mp4", expected_width=64, expected_height=64,
                                       expected_fps=30, cancel_event=Event())

    def test_audio_probe_supports_cancellation_and_binary_results(self):
        cancel = Event()
        payload = {"streams": [{"codec_type": "audio", "codec_name": "flac"}],
                   "format": {"duration": "2.0"}}
        with (
            patch("app.services.export_validation_service._find_ffprobe", return_value=Path("ffprobe")),
            patch("app.services.export_validation_service.subprocess.run") as blocking,
            patch("app.services.export_validation_service.run_probe",
                  return_value=CompletedProcess([], 0, json.dumps(payload).encode(), b"")) as probe,
        ):
            result = validate_audio_export_output("audio.flac", 2, cancel_event=cancel)
            self.assertTrue(result.passed)
            self.assertTrue(result.audio_only)
            self.assertEqual(result.codec, "flac")
            self.assertEqual(result.duration_seconds, 2.0)
            self.assertEqual(probe.call_args.kwargs, {"cancel_event": cancel, "timeout": 15})
            blocking.assert_not_called()
            probe.side_effect = CancelledError()
            with self.assertRaises(CancelledError):
                validate_audio_export_output("audio.flac", 2, cancel_event=cancel)
            blocking.assert_not_called()

    def test_fps_options_are_playlist_friendly(self) -> None:
        self.assertEqual(EXPORT_FPS_OPTIONS, (24, 30, 50, 60))

    def test_work_mode_scales_with_export_cost(self) -> None:
        with patch("app.services.export_validation_service.os.cpu_count", return_value=8):
            self.assertEqual(select_export_work_mode(3840, 2160, 60), "stable")
            self.assertEqual(select_export_work_mode(1920, 1080, 30), "max_speed")
        with patch("app.services.export_validation_service.os.cpu_count", return_value=4):
            self.assertEqual(select_export_work_mode(1920, 1080, 30), "auto")

    def test_probe_reports_mismatch_without_reencoding(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            output = Path(raw) / "video.mp4"
            output.touch()
            payload = {
                "streams": [{
                    "width": 1920, "height": 1080, "avg_frame_rate": "60/1",
                    "nb_frames": "120", "codec_name": "h264", "pix_fmt": "yuv420p",
                }],
                "format": {"duration": "2.0"},
            }
            completed = type("Completed", (), {
                "stdout": json.dumps(payload), "stderr": "", "returncode": 0,
            })()
            with patch("app.services.export_validation_service._find_ffprobe", return_value=Path("ffprobe")), \
                 patch("app.services.export_validation_service.subprocess.run", return_value=completed):
                result = validate_export_output(
                    output, expected_width=1920, expected_height=1080,
                    expected_fps=30, expected_duration_seconds=2.0,
                )
        self.assertTrue(result.available)
        self.assertFalse(result.passed)
        self.assertIn("FPS", result.warnings[0])

    def test_video_export_requires_audio_and_checks_individual_stream_durations(self):
        video = {"codec_type": "video", "width": 640, "height": 360,
                 "avg_frame_rate": "30/1", "duration": "5.0"}
        audio = {"codec_type": "audio", "duration": "5.0"}
        for streams, warning in (
            ([audio, video], None),
            ([video], "No audio stream"),
            ([video, {**audio, "duration": "2.0"}], "audio stream duration"),
            ([{**video, "duration": "2.0"}, audio], "video stream duration"),
            ([{**video, "duration": "N/A"}, {**audio, "duration": "N/A"}], None),
        ):
            with self.subTest(streams=streams):
                completed = CompletedProcess([], 0, json.dumps({
                    "streams": streams, "format": {"duration": "5.0"},
                }), "")
                with patch("app.services.export_validation_service._find_ffprobe", return_value=Path("ffprobe")), \
                     patch("app.services.export_validation_service.subprocess.run", return_value=completed) as probe:
                    result = validate_export_output(
                        "video.mp4", expected_width=640, expected_height=360,
                        expected_fps=30, expected_duration_seconds=5.0, require_audio=True,
                    )
                self.assertNotIn("-select_streams", probe.call_args.args[0])
                self.assertEqual(result.passed, warning is None)
                if warning:
                    self.assertTrue(any(warning in value for value in result.warnings))

    def test_video_probe_uses_nominal_rate_when_average_or_frame_count_is_unavailable(self):
        payload = {
            "streams": [{"width": 640, "height": 360, "avg_frame_rate": "0/0",
                         "r_frame_rate": "30000/1001", "nb_frames": "N/A"}],
            "format": {"duration": "2.0"},
        }
        completed = CompletedProcess([], 0, json.dumps(payload), "")
        with patch("app.services.export_validation_service._find_ffprobe", return_value=Path("ffprobe")), \
             patch("app.services.export_validation_service.subprocess.run", return_value=completed):
            result = validate_export_output(
                "video.mkv", expected_width=640, expected_height=360, expected_fps=30,
                expected_duration_seconds=2,
            )
        self.assertTrue(result.passed)
        self.assertAlmostEqual(result.fps, 30000 / 1001)
        self.assertEqual(result.frame_count, 0)

    def test_video_probe_rejects_missing_or_malformed_video_streams(self):
        for streams in ([], [{}], {"unexpected": "shape"}, None):
            with self.subTest(streams=streams):
                payload = {"streams": streams, "format": {"duration": "2.0"}}
                completed = CompletedProcess([], 0, json.dumps(payload), "")
                with patch("app.services.export_validation_service._find_ffprobe", return_value=Path("ffprobe")), \
                     patch("app.services.export_validation_service.subprocess.run", return_value=completed):
                    result = validate_export_output(
                        "no-video.mp4", expected_width=640, expected_height=360,
                        expected_fps=30, expected_duration_seconds=2,
                    )
                self.assertFalse(result.available)
                self.assertFalse(result.passed)
                self.assertEqual(result.error, "FFprobe found no video stream.")

    def test_video_probe_rejects_unexpected_json_root(self):
        completed = CompletedProcess([], 0, "[]", "")
        with patch("app.services.export_validation_service._find_ffprobe", return_value=Path("ffprobe")), \
             patch("app.services.export_validation_service.subprocess.run", return_value=completed):
            result = validate_export_output("bad-video.mp4", expected_width=640,
                                            expected_height=360, expected_fps=30)
        self.assertFalse(result.available)
        self.assertEqual(result.error, "FFprobe returned invalid video metadata.")

    def test_video_probe_normalizes_invalid_container_duration(self):
        video = {"codec_type": "video", "width": 640, "height": 360,
                 "avg_frame_rate": "30/1", "nb_frames": "60"}
        audio = {"codec_type": "audio"}
        for duration in (None, "", "N/A", "NaN", "inf", "-inf", float("nan"),
                         float("inf"), 0, -1, True, False, {}, [], 10**400):
            with self.subTest(duration=duration):
                completed = CompletedProcess([], 0, json.dumps({
                    "streams": [video, audio], "format": {"duration": duration},
                }), "")
                with (
                    patch("app.services.export_validation_service._find_ffprobe",
                          return_value=Path("ffprobe")),
                    patch("app.services.export_validation_service.subprocess.run", return_value=completed),
                ):
                    result = validate_export_output(
                        "video.mp4", expected_width=640, expected_height=360,
                        expected_fps=30, expected_duration_seconds=2, require_audio=True,
                    )
                self.assertTrue(result.available)
                self.assertFalse(result.passed)
                self.assertEqual(result.duration_seconds, 0.0)
                self.assertIn("Container duration is unavailable or invalid.", result.warnings)

    def test_video_probe_rejects_invalid_integer_fields(self):
        video = {"codec_type": "video", "width": 640, "height": 360,
                 "avg_frame_rate": "30/1", "nb_frames": "60"}
        for field in ("width", "height", "nb_frames"):
            for invalid in (True, False, -1, 640.5, float("nan"), float("inf"), [], {}, "bad"):
                with self.subTest(field=field, invalid=invalid):
                    completed = CompletedProcess([], 0, json.dumps({
                        "streams": [{**video, field: invalid}], "format": {"duration": "2.0"},
                    }), "")
                    with (
                        patch("app.services.export_validation_service._find_ffprobe",
                              return_value=Path("ffprobe")),
                        patch("app.services.export_validation_service.subprocess.run", return_value=completed),
                    ):
                        result = validate_export_output(
                            "video.mp4", expected_width=640, expected_height=360,
                            expected_fps=30, expected_duration_seconds=2,
                        )
                    self.assertTrue(result.available)
                    self.assertFalse(result.passed)
                    self.assertEqual(getattr(result, "frame_count" if field == "nb_frames" else field), 0)
                    self.assertTrue(any(
                        ("frame count" if field == "nb_frames" else "resolution") in warning
                        for warning in result.warnings
                    ))

    def test_video_probe_rejects_invalid_rate_operands_but_keeps_nominal_fallback(self):
        for invalid in ("-30/-1", "30/", "30/0", "inf/inf", "30/inf", "NaN/1"):
            for nominal in ("30/1", "0/0"):
                with self.subTest(invalid=invalid, nominal=nominal):
                    completed = CompletedProcess([], 0, json.dumps({
                        "streams": [{"width": "640", "height": "360",
                                     "avg_frame_rate": invalid, "r_frame_rate": nominal,
                                     "nb_frames": "60"}],
                        "format": {"duration": "2.0"},
                    }), "")
                    with (
                        patch("app.services.export_validation_service._find_ffprobe",
                              return_value=Path("ffprobe")),
                        patch("app.services.export_validation_service.subprocess.run", return_value=completed),
                    ):
                        result = validate_export_output(
                            "video.mp4", expected_width=640, expected_height=360,
                            expected_fps=30, expected_duration_seconds=2,
                        )
                    self.assertEqual(result.passed, nominal == "30/1")
                    self.assertEqual(result.fps, 30 if nominal == "30/1" else 0)
                    self.assertEqual(result.frame_count, 60)

    def test_video_probe_rejects_malformed_mixed_streams_and_format(self):
        video = {"codec_type": "video", "width": 640, "height": 360,
                 "avg_frame_rate": "30/1"}
        for streams, format_data in (([video, None], {"duration": "2.0"}),
                                     ([video, 1], {"duration": "2.0"}),
                                     ([video], []), ([video], "bad")):
            with self.subTest(streams=streams, format_data=format_data):
                completed = CompletedProcess([], 0, json.dumps({
                    "streams": streams, "format": format_data,
                }).encode(), b"")
                with (
                    patch("app.services.export_validation_service._find_ffprobe",
                          return_value=Path("ffprobe")),
                    patch("app.services.export_validation_service.run_probe", return_value=completed),
                ):
                    result = validate_export_output(
                        "video.mp4", expected_width=640, expected_height=360,
                        expected_fps=30, cancel_event=Event(),
                    )
                self.assertFalse(result.available)
                self.assertFalse(result.passed)
                self.assertEqual(result.error, "FFprobe returned invalid video metadata.")

    def test_audio_probe_rejects_malformed_metadata_shapes(self):
        audio = {"codec_type": "audio", "codec_name": "flac"}
        for payload in (
            [], None, "unexpected", 3,
            {"streams": {"unexpected": "shape"}},
            {"streams": "audio"},
            {"streams": [audio, None]},
            {"streams": [audio, 3]},
            {"streams": [audio], "format": []},
            {"streams": [audio], "format": "bad"},
        ):
            for cancellable in (False, True):
                with self.subTest(payload=payload, cancellable=cancellable):
                    cancel = Event() if cancellable else None
                    stdout = json.dumps(payload)
                    completed = CompletedProcess([], 0, stdout.encode() if cancellable else stdout,
                                                 b"" if cancellable else "")
                    with (
                        patch("app.services.export_validation_service._find_ffprobe",
                              return_value=Path("ffprobe")),
                        patch("app.services.export_validation_service.run_probe", return_value=completed),
                        patch("app.services.export_validation_service.subprocess.run", return_value=completed),
                    ):
                        result = validate_audio_export_output("audio.flac", 2, cancel_event=cancel)
                    self.assertFalse(result.available)
                    self.assertFalse(result.passed)
                    self.assertTrue(result.audio_only)
                    self.assertEqual(result.error, "FFprobe returned invalid audio metadata.")

    def test_audio_probe_rejects_invalid_duration_without_nonfinite_result(self):
        audio = {"codec_type": "audio", "codec_name": "flac"}
        for duration in (None, "", "N/A", "NaN", "inf", "-inf", float("nan"),
                         float("inf"), 0, -1, True, False, {}, [], 10**400):
            with self.subTest(duration=duration):
                payload = {"streams": [audio], "format": {"duration": duration}}
                completed = CompletedProcess([], 0, json.dumps(payload), "")
                with (
                    patch("app.services.export_validation_service._find_ffprobe",
                          return_value=Path("ffprobe")),
                    patch("app.services.export_validation_service.subprocess.run", return_value=completed),
                ):
                    result = validate_audio_export_output("audio.flac", 2)
                self.assertTrue(result.available)
                self.assertFalse(result.passed)
                self.assertEqual(result.duration_seconds, 0.0)
                self.assertIn("Container duration is unavailable or invalid.", result.warnings)

    def test_audio_probe_preserves_valid_duration_and_stream_warning_policy(self):
        audio = {"codec_type": "audio", "codec_name": "flac"}
        for streams, duration, warning in (
            ([audio], "2.0", None),
            ([audio], 2.0, None),
            ([audio], "2.1", None),
            ([audio], "2.2", "duration"),
            ([], "2.0", "No audio stream"),
            ([audio, {"codec_type": "video"}], "2.0", "unexpected video"),
        ):
            with self.subTest(streams=streams, duration=duration):
                completed = CompletedProcess([], 0, json.dumps({
                    "streams": streams, "format": {"duration": duration},
                }), "")
                with (
                    patch("app.services.export_validation_service._find_ffprobe",
                          return_value=Path("ffprobe")),
                    patch("app.services.export_validation_service.subprocess.run", return_value=completed),
                ):
                    result = validate_audio_export_output("audio.flac", 2)
                self.assertEqual(result.passed, warning is None)
                self.assertEqual(result.duration_seconds, float(duration))
                if warning:
                    self.assertTrue(any(warning in value for value in result.warnings))

    def test_failed_probe_surfaces_its_error_for_video_and_audio(self):
        completed = CompletedProcess([], 1, "{}", "Invalid data found\n")
        with patch("app.services.export_validation_service._find_ffprobe", return_value=Path("ffprobe")), \
             patch("app.services.export_validation_service.subprocess.run", return_value=completed):
            video = validate_export_output(
                "video.mp4", expected_width=640, expected_height=360, expected_fps=30,
            )
            audio = validate_audio_export_output("audio.mp3", 2)
        for result in (video, audio):
            self.assertFalse(result.available)
            self.assertEqual(result.error, "Invalid data found")


if __name__ == "__main__":
    unittest.main()
