"""Production native GPU full-length H264 -> MP4 mux boundary tests.

These tests exercise the actual FFmpeg export finalizer with synthetic *test*
bitstreams (no GPU claims). The user-facing native producer is a separate
milestone. A six-frame diagnostic report MUST NOT pass this production gate.
"""
from __future__ import annotations

from pathlib import Path
from concurrent.futures import CancelledError
import json
from fractions import Fraction
from hashlib import sha256
import math
import os
import subprocess
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
import wave

from app.models.playlist import PlaylistTrack
from app.renderer.ffmpeg_renderer import (
    ExportMetadata, FFmpegRenderer, PreparedVideoInput,
    RenderCancelledError, RenderError, RenderSettings,
    RenderResult,
)
from app.renderer.native_gpu_export import (
    PRODUCTION_NATIVE_SCOPE, finalize_native_gpu_mp4,
)
from app.timeline.compiler import compile_playlist


def _real_ffmpeg():
    configured = os.environ.get("PLAYLIST_CANVAS_TEST_FFMPEG")
    ffmpeg = Path(configured) if configured else None
    if ffmpeg is None or not ffmpeg.is_file():
        from shutil import which
        found = which("ffmpeg")
        ffmpeg = Path(found) if found else None
    if ffmpeg is None or not ffmpeg.is_file():
        return None, None
    ffprobe = ffmpeg.with_name("ffprobe.exe" if os.name == "nt" else "ffprobe")
    if not ffprobe.is_file():
        from shutil import which
        found = which("ffprobe")
        ffprobe = Path(found) if found else None
    if ffprobe is None or not ffprobe.is_file():
        return None, None
    return ffmpeg, ffprobe


def fixture(root: Path, *, duration: float = 1.0, fps: int = 30):
    audio = root / "original.wav"
    with wave.open(str(audio), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(8000)
        wav.writeframes(b"\0\0" * round(8000 * duration))
    track = PlaylistTrack(str(audio), "Native mux", duration_seconds=duration)
    plan = compile_playlist([track])
    video = root / "native.h264"
    video.write_bytes(b"TEST-BITSTREAM")
    prepared = root / "prepared.m4a"
    prepared.write_bytes(b"TEST-AAC")
    settings = RenderSettings(
        fps=fps, output_width=64, output_height=64,
        video_codec="h264_nvenc",
    )
    report = {
        "production_export_scope": PRODUCTION_NATIVE_SCOPE,
        "production_export_changed": True,
        "source": "real_qt_canvas_snapshot_cpu_raster_packets",
        "status": "measured",
        "d3d11_alpha_composition_on_gpu": True,
        "nvenc_output_synchronously_completed": True,
        "gpu_nv12_to_cpu_readbacks": 0,
        "resolution": [64, 64],
        "fps": fps,
        "frames_encoded": math.ceil(plan.duration_seconds * fps - 1e-9),
        "expected_frames": math.ceil(plan.duration_seconds * fps - 1e-9),
        "duration_seconds": plan.duration_seconds,
        "pts_monotonic": True,
        "h264_file": str(video),
    }
    report_path = root / "production-gpu-report.json"
    report_path.write_text(json.dumps(report), encoding="utf8")
    return video, prepared, report_path, report, track, plan, settings


def fake_ffprobe(fps: int = 30, frames: int = 30, *, packets: bool = False):
    return SimpleNamespace(returncode=0, stdout=json.dumps({
        "streams": [{
            "codec_name": "h264", "width": 64, "height": 64,
            "has_b_frames": 0, "nb_read_packets" if packets else "nb_read_frames": str(frames),
        }],
    }).encode(), stderr=b"")


def fake_mp4_probe():
    return SimpleNamespace(returncode=0, stdout=json.dumps({
        "format": {
            "format_name": "mov,mp4,m4a,3gp,3g2,mj2",
            "duration": "1.0",
            "tags": {"major_brand": "isom"},
        },
        "streams": [
            {"codec_type": "video", "codec_name": "h264", "width": 64, "height": 64,
             "pix_fmt": "yuv420p", "nb_frames": "30", "avg_frame_rate": "30/1",
             "start_time": "0.0", "duration": "1.0", "has_b_frames": 0},
            {"codec_type": "audio", "codec_name": "aac", "start_time": "0.0", "duration": "1.0"},
        ],
    }).encode(), stderr=b"")


class ContainerMuxArgumentTests(unittest.TestCase):
    def test_each_suffix_selects_its_muxer(self):
        from app.services.export_formats import video_container_arguments
        self.assertEqual(video_container_arguments("clip.mp4"), ["-f", "mp4", "-movflags", "+faststart"])
        self.assertEqual(video_container_arguments("clip.mov"), ["-f", "mov", "-movflags", "+faststart"])
        self.assertEqual(video_container_arguments("clip.mkv"), ["-f", "matroska"])
        with self.assertRaises(ValueError):
            video_container_arguments("clip.avi")


class NativeGpuProductionFinalizerTests(unittest.TestCase):
    def _call(self, root, *, report_update=None, probe=None, mux_probe=None, progress=None,
              integrity=False, corrupt=None, duration=1.0, cancel_event=None,
              staging_job_id=None, storage_path_callback=None, codec=None,
              output_name="final.mp4", extra_probes=()):
        params = fixture(root, duration=duration)
        video, prepared, report_file, report, track, plan, settings = params
        if codec:
            settings = RenderSettings(
                fps=settings.fps, output_width=64, output_height=64, video_codec=codec,
            )
        if integrity:
            original = video.read_bytes()
            report.update(h264_sha256=sha256(original).hexdigest(), compressed_h264_bytes=len(original))
        if corrupt is not None:
            video.write_bytes(corrupt)
        if report_update:
            report.update(report_update)
        if integrity or report_update:
            report_file.write_text(json.dumps(report), encoding="utf8")
        renderer = MagicMock(spec=FFmpegRenderer)
        def mux(video, tracks, output, settings, **kwargs):
            kwargs["progress_callback"]("Preparing export", .005, "Validating lossless Canvas stream")
            kwargs["progress_callback"]("Finalizing export", .99, "Finishing the MP4 file")
            kwargs["progress_callback"]("Complete", 1.0, "Export completed")
            output.write_bytes(b"TEST-MP4")
            return RenderResult(output, 1)
        renderer.render.side_effect = mux
        probes = iter([
            probe if probe is not None else fake_ffprobe(packets=integrity),
            fake_mp4_probe() if mux_probe is None else mux_probe,
            *extra_probes,
        ])
        def run_probe(args, **kwargs):
            if "-f" in args:
                self.assertIn("-count_packets" if integrity else "-count_frames", args)
            if progress is not None:
                progress("probe", None, "H.264" if "-f" in args else "MP4")
            result = next(probes)
            if isinstance(result, BaseException):
                raise result
            return result
        with patch("app.renderer.native_gpu_export.run_probe", side_effect=run_probe):
            result = finalize_native_gpu_mp4(
                renderer, h264_path=video, gpu_report_path=report_file,
                prepared_audio_path=prepared, tracks=[track],
                compiled_plan=plan, output_path=root / output_name,
                settings=settings, metadata=ExportMetadata(title="My Playlist"),
                progress_callback=progress, cancel_event=cancel_event,
                staging_job_id=staging_job_id, storage_path_callback=storage_path_callback,
            )
        return result, renderer, params

    def test_full_native_stream_is_muxed_using_actual_production_renderer(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            result, renderer, params = self._call(root)
            self.assertEqual(result.output_path, root / "final.mp4")
            args, kwargs = renderer.render.call_args
            self.assertIsInstance(args[0], PreparedVideoInput)
            self.assertTrue(args[0].ready_for_mux)
            self.assertEqual(args[0].encoded_codec, "h264_nvenc")
            self.assertEqual(args[0].duration_seconds, params[5].duration_seconds)
            self.assertEqual(args[2].name, "complete.mp4")
            self.assertEqual((root / "final.mp4").read_bytes(), b"TEST-MP4")
            self.assertEqual(kwargs["metadata"].title, "My Playlist")
            self.assertEqual(kwargs["prepared_audio_path"], params[1])
            self.assertEqual(kwargs["visualizers"], [])
            self.assertEqual(kwargs["static_layers"], [])
            self.assertEqual(kwargs["video_clips"], [])

    def test_mux_marker_uses_supplied_job_id(self):
        from app.utils.native_staging_owner import native_staging_job_id

        with TemporaryDirectory() as temp:
            job_id = "a" * 32
            seen = []

            def storage(kind, path):
                self.assertEqual(kind, "output")
                seen.append((path, native_staging_job_id(path)))

            # Mock Windows identity to keep this diagnostic test platform independent.
            with patch("app.utils.native_staging_owner._windows_process_identity",
                       return_value=(12345, "running")):
                self._call(Path(temp), staging_job_id=job_id, storage_path_callback=storage)
            self.assertEqual(len(seen), 1)
            self.assertEqual(seen[0][1], job_id)
            self.assertFalse(seen[0][0].exists())

    def test_finalization_reports_checks_before_running_them(self):
        with TemporaryDirectory() as temp:
            events = []
            self._call(Path(temp), progress=lambda *event: events.append(event))
        self.assertEqual([stage for stage, _, _ in events], [
            "Checking H.264 video", "probe", "Saving MP4", "Saving MP4",
            "Checking MP4", "probe", "Complete",
        ])
        self.assertEqual([message for stage, _, message in events if stage == "probe"], ["H.264", "MP4"])
        fractions = [fraction for _, fraction, _ in events if fraction is not None]
        self.assertEqual(fractions, sorted(fractions))

    def test_ffmpeg_encoded_report_requires_one_readback_per_frame(self):
        # AMD/Intel GPUs: composited on the GPU, encoded by FFmpeg from NV12.
        frames = math.ceil(1.0 * 30 - 1e-9)
        ffmpeg = {"video_encoder": "ffmpeg:h264_qsv", "nvenc_output_synchronously_completed": False,
                  "gpu_nv12_to_cpu_readbacks": frames}
        with TemporaryDirectory() as temp:
            result, _renderer, _params = self._call(
                Path(temp), report_update=ffmpeg, codec="h264_qsv",
            )
            self.assertEqual(result.output_path, Path(temp) / "final.mp4")
        for diff in ({"gpu_nv12_to_cpu_readbacks": frames - 1}, {"video_encoder": "vaapi"},
                     {"video_encoder": "nvenc"}):
            with self.subTest(diff=diff), TemporaryDirectory() as temp, self.assertRaises(RenderError):
                self._call(Path(temp), report_update={**ffmpeg, **diff})

    def test_diagnostic_report_is_strictly_rejected(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            for diff in (
                {"production_export_scope": "dynamic_overlay_audio_diagnostic"},
                {"production_export_changed": False},
                {"status": "nvenc_library_unavailable"},
                {"frames_encoded": 6},
                {"pts_monotonic": False},
                {"gpu_nv12_to_cpu_readbacks": 1},
            ):
                with self.subTest(diff=diff), self.assertRaises(RenderError):
                    self._call(root, report_update=diff)
                # _call rewrites the report with a clean fixture each time.

    def test_verified_h264_uses_packet_count_and_rejects_damage(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            noisy = fake_ffprobe(packets=True)
            noisy.stderr = b"invalid NAL unit"
            for expected, options in (
                ("size differs", {"corrupt": b"TEST"}),
                ("checksum differs", {"corrupt": b"TEST-BITSTREAX"}),
                ("invalid H264 checksum", {"report_update": {"h264_sha256": None}}),
                ("complete playlist", {"probe": fake_ffprobe(frames=29, packets=True)}),
                ("invalid NAL unit", {"probe": noisy}),
            ):
                with self.subTest(expected=expected), self.assertRaisesRegex(RenderError, expected):
                    self._call(root, integrity=True, **options)
                self.assertFalse((root / "final.mp4").exists())
            self._call(root, integrity=True)

    def test_fractional_final_frame_covers_audio_end(self):
        with TemporaryDirectory() as temp:
            mp4 = fake_mp4_probe()
            payload = json.loads(mp4.stdout)
            payload["streams"][0].update(nb_frames="31", duration="1.033333")
            payload["streams"][1]["duration"] = "1.015"
            mp4.stdout = json.dumps(payload).encode()
            self._call(Path(temp), integrity=True, duration=1.015,
                       probe=fake_ffprobe(frames=31, packets=True), mux_probe=mp4)

    def test_valid_mux_never_overwrites_a_destination_created_during_export(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            target = root / "final.mp4"
            target.write_bytes(b"KEEP")
            with self.assertRaises(RenderError):
                self._call(root)
            self.assertEqual(target.read_bytes(), b"KEEP")
            self.assertFalse(list(root.glob(".mms-native-mux-*")))

    def test_missing_or_short_h264_is_rejected_before_final_mux(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            with self.assertRaisesRegex(RenderError, "complete playlist"):
                self._call(root, probe=fake_ffprobe(frames=6))
            result, renderer, data = self._call(root)
            data[0].unlink()
            with self.assertRaisesRegex(RenderError, "complete .h264"):
                finalize_native_gpu_mp4(
                    renderer, h264_path=data[0], gpu_report_path=data[2],
                    prepared_audio_path=data[1], tracks=[data[4]],
                    compiled_plan=data[5], output_path=root / "end.mp4",
                    settings=data[6],
                )

    def test_b_frame_reordering_is_rejected_before_native_mp4_mux(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            contaminated = fake_ffprobe()
            stream = json.loads(contaminated.stdout)
            stream["streams"][0]["has_b_frames"] = 2
            contaminated.stdout = json.dumps(stream).encode()
            with self.assertRaisesRegex(RenderError, "complete playlist"):
                self._call(root, probe=contaminated)

    def test_cancelled_export_never_launches_mux(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            video, audio, report_file, _, track, plan, settings = fixture(root)
            renderer = MagicMock(spec=FFmpegRenderer)
            cancelled = Event()
            cancelled.set()
            with self.assertRaises(RenderCancelledError):
                finalize_native_gpu_mp4(
                    renderer, h264_path=video, gpu_report_path=report_file,
                    prepared_audio_path=audio, tracks=[track], compiled_plan=plan,
                    output_path=root / "cancelled.mp4", settings=settings,
                    cancel_event=cancelled,
                )
            renderer.render.assert_not_called()

    def test_cancel_before_mux_or_probe_preserves_destination_and_cleans_staging(self):
        for boundary in ("Saving MP4", "Checking MP4", "probe"):
            with self.subTest(boundary=boundary), TemporaryDirectory() as temp:
                root = Path(temp)
                target = root / "final.mp4"
                target.write_bytes(b"KEEP")
                cancelled = Event()
                events = []

                def progress(stage, fraction, message):
                    events.append((stage, message))
                    if stage == boundary and (stage != "probe" or message == "MP4"):
                        cancelled.set()

                with self.assertRaises(RenderCancelledError):
                    self._call(root, progress=progress, cancel_event=cancelled)
                self.assertEqual(target.read_bytes(), b"KEEP")
                self.assertFalse(list(root.glob(".mms-native-mux-*")))
                self.assertNotIn(("Complete", "Export completed"), events)
                if boundary == "Saving MP4":
                    self.assertNotIn(("Checking MP4", "Checking video and audio timing before publishing the file"), events)
                    self.assertEqual(sum(stage == "Saving MP4" for stage, _ in events), 1)
                if boundary == "Checking MP4":
                    self.assertNotIn(("probe", "MP4"), events)

    def test_cancel_in_publication_race_keeps_committed_output(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            cancelled = Event()
            target = root / "final.mp4"
            if os.name == "nt":
                original = Path.rename

                def publish(staged, destination):
                    cancelled.set()
                    return original(staged, destination)

                context = patch.object(Path, "rename", autospec=True, side_effect=publish)
            else:
                original = os.link

                def publish(staged, destination):
                    cancelled.set()
                    return original(staged, destination)

                context = patch("app.renderer.native_gpu_export.os.link", side_effect=publish)
            with context:
                result, _, _ = self._call(root, cancel_event=cancelled)
            self.assertTrue(cancelled.is_set())
            self.assertEqual(result.output_path, target)
            self.assertEqual(target.read_bytes(), b"TEST-MP4")
            self.assertFalse(list(root.glob(".mms-native-mux-*")))

    def test_completion_notification_failure_cannot_turn_committed_mp4_into_failure(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            cancelled = Event()

            def progress(stage, fraction, message):
                if stage == "Complete":
                    cancelled.set()
                    raise RenderCancelledError("too late to cancel")

            with self.assertLogs("app.renderer.native_gpu_export", level="ERROR") as logs:
                result, _, _ = self._call(root, progress=progress, cancel_event=cancelled)
            self.assertTrue(cancelled.is_set())
            self.assertIn("completion notification failed", logs.output[0])
            self.assertEqual(result.output_path, root / "final.mp4")
            self.assertEqual(result.output_path.read_bytes(), b"TEST-MP4")
            self.assertFalse(list(root.glob(".mms-native-mux-*")))

    def test_bad_mux_or_cancel_keeps_existing_destination_and_removes_staging(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            target = root / "final.mp4"
            target.write_bytes(b"KEEP-EXISTING")
            for field, value in (("nb_frames", "29"), ("avg_frame_rate", "60/1"),
                                 ("duration", "2.0")):
                probe = fake_mp4_probe()
                payload = json.loads(probe.stdout)
                payload["streams"][0][field] = value
                probe.stdout = json.dumps(payload).encode()
                with self.subTest(field=field), self.assertRaises(RenderError):
                    self._call(root, mux_probe=probe)
                self.assertEqual(target.read_bytes(), b"KEEP-EXISTING")
                self.assertFalse(list(root.glob(".mms-native-mux-*")))
            probe = fake_mp4_probe()
            payload = json.loads(probe.stdout)
            payload["streams"][1]["duration"] = "0.5"
            probe.stdout = json.dumps(payload).encode()
            with self.assertRaises(RenderError):
                self._call(root, mux_probe=probe)
            with self.assertRaises(RenderCancelledError):
                self._call(root, mux_probe=CancelledError())
            self.assertEqual(target.read_bytes(), b"KEEP-EXISTING")
            self.assertFalse(list(root.glob(".mms-native-mux-*")))

    def test_mp4_probe_error_output_rejects_even_valid_metadata(self):
        for code, stderr, expected in (
            (0, b"invalid NAL unit", "invalid NAL unit"),
            (1, b"", "exit code 1"),
        ):
            with self.subTest(code=code, stderr=stderr), TemporaryDirectory() as temp:
                root = Path(temp)
                probe = fake_mp4_probe()
                probe.returncode = code
                probe.stderr = stderr
                with self.assertRaisesRegex(RenderError, expected):
                    self._call(root, mux_probe=probe)
                self.assertFalse((root / "final.mp4").exists())
                self.assertFalse(list(root.glob(".mms-native-mux-*")))

    def test_short_mp4_requires_positive_stream_durations(self):
        # Both zero and tiny negative values can fall inside the usual
        # duration tolerance for a sub-frame playlist.
        for stream_index in (0, 1):
            for invalid in ("0", "-0.001"):
                with self.subTest(stream=stream_index, duration=invalid), TemporaryDirectory() as temp:
                    root = Path(temp)
                    probe = fake_mp4_probe()
                    payload = json.loads(probe.stdout)
                    payload["streams"][0].update(nb_frames="1", duration="0.033333")
                    payload["streams"][1]["duration"] = "0.015"
                    payload["streams"][stream_index]["duration"] = invalid
                    probe.stdout = json.dumps(payload).encode()
                    with self.assertRaisesRegex(RenderError, "CFR video/audio timeline"):
                        self._call(root, duration=0.015, probe=fake_ffprobe(frames=1), mux_probe=probe)
                    self.assertFalse((root / "final.mp4").exists())
                    self.assertFalse(list(root.glob(".mms-native-mux-*")))

    def test_native_mux_requires_exactly_one_video_and_audio_stream(self):
        for kinds in ((0,), (1,), (0, 1, 1), (0, 0, 1)):
            with self.subTest(kinds=kinds), TemporaryDirectory() as temp:
                root = Path(temp)
                probe = fake_mp4_probe()
                payload = json.loads(probe.stdout)
                payload["streams"] = [payload["streams"][index] for index in kinds]
                probe.stdout = json.dumps(payload).encode()
                with self.assertRaises(RenderError):
                    self._call(root, mux_probe=probe)
                self.assertFalse((root / "final.mp4").exists())
                self.assertFalse(list(root.glob(".mms-native-mux-*")))

    def test_shifted_or_unknown_av_starts_are_rejected_without_publication(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            for index, value in ((0, "0.1"), (1, "0.25"), (1, "-0.25"),
                                 (0, "nan"), (1, "inf"), (1, "N/A"), (1, None)):
                probe = fake_mp4_probe()
                payload = json.loads(probe.stdout)
                if value is None:
                    del payload["streams"][index]["start_time"]
                else:
                    payload["streams"][index]["start_time"] = value
                probe.stdout = json.dumps(payload).encode()
                with self.subTest(index=index, value=value), self.assertRaises(RenderError):
                    self._call(root, mux_probe=probe)
                self.assertFalse((root / "final.mp4").exists())
                self.assertFalse(list(root.glob(".mms-native-mux-*")))

    def test_aac_priming_is_allowed_but_shifted_endpoint_is_rejected(self):
        for duration, accepted in (("1.0", True), ("1.1", False)):
            with self.subTest(duration=duration), TemporaryDirectory() as temp:
                root = Path(temp)
                probe = fake_mp4_probe()
                payload = json.loads(probe.stdout)
                payload["streams"][1].update(start_time="0.04", duration=duration)
                probe.stdout = json.dumps(payload).encode()
                if accepted:
                    self._call(root, mux_probe=probe)
                    self.assertTrue((root / "final.mp4").exists())
                else:
                    with self.assertRaises(RenderError):
                        self._call(root, mux_probe=probe)
                    self.assertFalse((root / "final.mp4").exists())

    def test_real_ffmpeg_produces_final_mp4_with_audio_without_video_reencode(self):
        configured = os.environ.get("PLAYLIST_CANVAS_TEST_FFMPEG")
        if not configured or not Path(configured).is_file():
            self.skipTest("Verified FFmpeg required for production mux integration")
        ffmpeg = Path(configured)
        ffprobe = ffmpeg.with_name("ffprobe.exe" if os.name == "nt" else "ffprobe")
        if not ffprobe.is_file():
            self.fail("Verified FFmpeg installation must also ship FFprobe")
        with TemporaryDirectory() as temp:
            root = Path(temp)
            video, prepared, report_file, report, track, plan, settings = fixture(root)
            video.unlink()
            prepared.unlink()
            subprocess.run([
                str(ffmpeg), "-v", "error", "-f", "lavfi", "-i",
                "color=c=blue:s=64x64:r=30", "-frames:v", "30",
                "-c:v", "libx264", "-bf", "0", "-tune", "zerolatency",
                "-pix_fmt", "yuv420p", "-f", "h264",
                str(video),
            ], check=True, timeout=40)
            subprocess.run([
                str(ffmpeg), "-v", "error", "-f", "lavfi", "-i",
                "anullsrc=channel_layout=stereo:sample_rate=44100",
                "-t", "1", "-c:a", "aac", "-b:a", "192k", str(prepared),
            ], check=True, timeout=40)
            renderer = FFmpegRenderer(ffmpeg)
            contents = video.read_bytes()
            report.update(h264_sha256=sha256(contents).hexdigest(), compressed_h264_bytes=len(contents))
            report_file.write_text(json.dumps(report), encoding="utf8")
            output = root / "complete.mp4"
            result = finalize_native_gpu_mp4(
                renderer, h264_path=video, gpu_report_path=report_file,
                prepared_audio_path=prepared, tracks=[track],
                compiled_plan=plan, output_path=output, settings=settings,
                ffprobe=ffprobe,
                metadata=ExportMetadata(title="GPU completed video"),
            )
            self.assertEqual(result.output_path, output)
            self.assertTrue(output.is_file())
            probe = subprocess.run([
                str(ffprobe), "-v", "error",
                "-show_entries", "stream=codec_name,nb_frames,avg_frame_rate",
                "-of", "json", str(output),
            ], capture_output=True, check=True, timeout=40)
            streams = json.loads(probe.stdout)["streams"]
            self.assertIn("h264", [x["codec_name"] for x in streams])
            self.assertIn("aac", [x["codec_name"] for x in streams])
            video_stream = next(x for x in streams if x["codec_name"] == "h264")
            self.assertEqual(video_stream["nb_frames"], "30")
            self.assertEqual(Fraction(video_stream["avg_frame_rate"]), 30)

    def test_quicktime_brand_is_not_accepted_as_mp4(self):
        with TemporaryDirectory() as temp:
            probe = fake_mp4_probe()
            payload = json.loads(probe.stdout)
            payload["format"]["tags"]["major_brand"] = "qt"
            probe.stdout = json.dumps(payload).encode()
            with self.assertRaisesRegex(RenderError, r"does not match \.mp4"):
                self._call(Path(temp), mux_probe=probe)

    def test_mkv_without_nb_frames_uses_decoded_frames_and_packet_timestamps(self):
        container = fake_mp4_probe()
        payload = json.loads(container.stdout)
        payload["format"] = {"format_name": "matroska,webm", "duration": "1.0", "tags": {}}
        payload["streams"][0]["nb_frames"] = "N/A"
        payload["streams"][0]["avg_frame_rate"] = "0/0"
        container.stdout = json.dumps(payload).encode()
        decoded = SimpleNamespace(returncode=0, stderr=b"", stdout=json.dumps({"streams": [{
            "nb_read_frames": "30", "nb_read_packets": "30",
            "avg_frame_rate": "0/0", "start_time": "0.000000", "duration": "1.000000",
            "start_pts": "0", "duration_ts": "30", "time_base": "1/30",
        }]}).encode())
        packets = SimpleNamespace(returncode=0, stderr=b"", stdout=json.dumps({
            "packets": [{"pts_time": "0.000000", "dts_time": "0.000000"}],
        }).encode())
        with TemporaryDirectory() as temp:
            root = Path(temp)
            result, renderer, _params = self._call(
                root, mux_probe=container, output_name="final.mkv",
                extra_probes=(decoded, packets),
            )
            self.assertEqual(result.output_path, root / "final.mkv")
            self.assertEqual(renderer.render.call_args.args[2].suffix, ".mkv")
        shifted = SimpleNamespace(returncode=0, stderr=b"", stdout=json.dumps({
            "packets": [{"pts_time": "0.033333", "dts_time": "0.000000"}],
        }).encode())
        with TemporaryDirectory() as temp, self.assertRaisesRegex(RenderError, "PTS/DTS"):
            self._call(
                Path(temp), mux_probe=container, output_name="final.mkv",
                extra_probes=(decoded, shifted),
            )

    def test_real_ffmpeg_muxes_mp4_mov_and_mkv_without_reencoding(self):
        ffmpeg, ffprobe = _real_ffmpeg()
        if ffmpeg is None:
            self.skipTest("FFmpeg and FFprobe are required for container mux verification")
        with TemporaryDirectory() as temp:
            root = Path(temp)
            video, prepared, report_file, report, track, plan, settings = fixture(root)
            video.unlink()
            prepared.unlink()
            subprocess.run([
                str(ffmpeg), "-v", "error", "-f", "lavfi", "-i",
                "color=c=blue:s=64x64:r=30", "-frames:v", "30",
                "-c:v", "libx264", "-bf", "0", "-pix_fmt", "yuv420p", "-f", "h264",
                str(video),
            ], check=True, timeout=40)
            subprocess.run([
                str(ffmpeg), "-v", "error", "-f", "lavfi", "-i",
                "anullsrc=channel_layout=stereo:sample_rate=44100",
                "-t", "1", "-c:a", "aac", "-b:a", "192k", str(prepared),
            ], check=True, timeout=40)
            contents = video.read_bytes()
            report.update(h264_sha256=sha256(contents).hexdigest(), compressed_h264_bytes=len(contents))
            report_file.write_text(json.dumps(report), encoding="utf8")
            renderer = FFmpegRenderer(ffmpeg)
            for suffix, format_marker, brand in (
                ("mp4", "mp4", "isom"),
                ("mov", "mov", "qt"),
                ("mkv", "matroska", None),
            ):
                with self.subTest(container=suffix):
                    output = root / f"playlist.{suffix}"
                    result = finalize_native_gpu_mp4(
                        renderer, h264_path=video, gpu_report_path=report_file,
                        prepared_audio_path=prepared, tracks=[track],
                        compiled_plan=plan, output_path=output, settings=settings,
                        ffprobe=ffprobe,
                    )
                    self.assertEqual(result.output_path, output)
                    described = json.loads(subprocess.run([
                        str(ffprobe), "-v", "error", "-show_entries",
                        "format=format_name:format_tags=major_brand",
                        "-of", "json", str(output),
                    ], capture_output=True, check=True, timeout=40).stdout)
                    self.assertIn(format_marker, described["format"]["format_name"])
                    if brand is not None:
                        self.assertEqual(str(described["format"]["tags"]["major_brand"]).strip().lower(), brand)
                    decoded = subprocess.run([
                        str(ffprobe), "-v", "error", "-count_frames", "-select_streams", "v:0",
                        "-show_entries", "stream=nb_read_frames,codec_name",
                        "-of", "json", str(output),
                    ], capture_output=True, check=True, timeout=40)
                    stream = json.loads(decoded.stdout)["streams"][0]
                    self.assertEqual(stream["codec_name"], "h264")
                    self.assertEqual(stream["nb_read_frames"], "30")
            hevc = root / "native.hevc"
            encoded = subprocess.run([
                str(ffmpeg), "-v", "error", "-f", "lavfi", "-i",
                "color=c=green:s=64x64:r=30", "-frames:v", "30",
                "-c:v", "libx265", "-x265-params", "bframes=0", "-tag:v", "hvc1",
                "-pix_fmt", "yuv420p", "-f", "hevc", str(hevc),
            ], capture_output=True, timeout=60)
            if encoded.returncode != 0:
                self.skipTest("libx265 is not available for the HEVC mux check")
            hevc_settings = RenderSettings(
                fps=30, output_width=64, output_height=64, video_codec="libx265",
            )
            hevc_report = dict(report)
            hevc_report.update(
                h264_file=str(hevc), video_encoder="ffmpeg:libx265",
                h264_sha256=sha256(hevc.read_bytes()).hexdigest(),
                compressed_h264_bytes=hevc.stat().st_size,
                gpu_nv12_to_cpu_readbacks=report["expected_frames"],
                nvenc_output_synchronously_completed=False,
            )
            hevc_report_path = root / "hevc-report.json"
            hevc_report_path.write_text(json.dumps(hevc_report), encoding="utf8")
            for suffix, format_marker, brand in (
                ("mp4", "mp4", "isom"), ("mov", "mov", "qt"), ("mkv", "matroska", None),
            ):
                with self.subTest(codec="hevc", container=suffix):
                    hevc_output = root / f"playlist-hevc.{suffix}"
                    result = finalize_native_gpu_mp4(
                        renderer, h264_path=hevc, gpu_report_path=hevc_report_path,
                        prepared_audio_path=prepared, tracks=[track], compiled_plan=plan,
                        output_path=hevc_output, settings=hevc_settings, ffprobe=ffprobe,
                    )
                    self.assertEqual(result.output_path, hevc_output)
                    described = json.loads(subprocess.run([
                        str(ffprobe), "-v", "error", "-count_frames",
                        "-show_entries", "stream=codec_type,nb_read_frames,codec_name,avg_frame_rate:"
                        "format=format_name:format_tags=major_brand",
                        "-of", "json", str(hevc_output),
                    ], capture_output=True, check=True, timeout=40).stdout)
                    self.assertIn(format_marker, described["format"]["format_name"])
                    if brand is not None:
                        self.assertEqual(str(described["format"]["tags"]["major_brand"]).strip().lower(), brand)
                    video_stream, = [s for s in described["streams"] if s["codec_type"] == "video"]
                    audio_stream, = [s for s in described["streams"] if s["codec_type"] == "audio"]
                    self.assertEqual(video_stream["codec_name"], "hevc")
                    self.assertEqual(video_stream["nb_read_frames"], "30")
                    self.assertEqual(video_stream["avg_frame_rate"], "30/1")
                    self.assertEqual(audio_stream["codec_name"], "aac")


if __name__ == "__main__":
    unittest.main()
