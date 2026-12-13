from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
import os
import json
import sys
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import threading
from time import monotonic
import unittest
from unittest.mock import patch
import wave

import numpy as np
from PySide6.QtGui import QColor, QImage

from app.models.playlist import PlaylistTrack
from app.renderer.canvas_pipe import piped_export_supported
from app.renderer.ffmpeg_renderer import (
    FFmpegRenderer, RenderCancelledError, RenderError, RenderSettings, VisualizerOverlay,
)
from app.renderer.python_visualizer import PythonVisualizerError, PythonVisualizerRenderer
from app.timeline.compiler import compile_playlist
from app.utils.subprocess_utils import hidden_process_kwargs
from app.utils.native_staging_owner import native_child_scope, record_native_staging_process


def _threads() -> set[str]:
    return {thread.name for thread in threading.enumerate()
            if thread.name.startswith(("visualizer-stream-", "canvas-pipe-visualizer"))}


class VisualizerChildRecordTests(unittest.TestCase):
    def test_pcm_decoder_records_scoped_child_without_changing_samples(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            job = "a" * 32
            renderer = PythonVisualizerRenderer(Path("unused-ffmpeg"))
            original = subprocess.Popen
            children = []

            def launch(_command, **kwargs):
                process = original([sys.executable, "-c",
                                    "import sys,struct; sys.stdout.buffer.write(struct.pack('<3h', -32768, 0, 16384))"],
                                   **kwargs)
                children.append(process)
                return process

            with (patch("app.renderer.python_visualizer.subprocess.Popen", side_effect=launch),
                  patch("app.utils.native_staging_owner._windows_process_identity",
                        return_value=(12345, "running"))):
                record_native_staging_process(root, job_id=job)
                with native_child_scope(root, job):
                    samples = renderer._decode_mono_audio(root / "test.wav", threading.Event())
                outside = renderer._decode_mono_audio(root / "test.wav", threading.Event())
            np.testing.assert_array_equal(samples, [-1.0, 0.0, 0.5])
            np.testing.assert_array_equal(outside, samples)
            marker, = root.glob(".mms-child-*.json")
            payload = json.loads(marker.read_text())
            self.assertEqual(payload["job_id"], job)
            self.assertEqual(payload["pid"], children[0].pid)
            self.assertEqual(payload["role"], "ffmpeg")
            self.assertTrue(all(child.poll() == 0 for child in children))

    def test_parallel_visualizer_layers_keep_native_scope(self):
        from app.utils.native_staging_owner import record_scoped_child

        with TemporaryDirectory() as raw:
            root = Path(raw)
            job = "b" * 32
            renderer = PythonVisualizerRenderer(Path("unused-ffmpeg"))
            overlays = [VisualizerOverlay(0, 0, 16, 16, "bars", "#FF0000", bar_count=8)] * 2

            def encode(*args):
                record_scoped_child(os.getpid(), "ffmpeg")

            with (patch.object(renderer, "_audio_levels",
                               return_value=(np.zeros((1, 8), dtype=np.float32), None, None)),
                  patch.object(renderer, "_encode_layer", side_effect=encode),
                  patch("app.utils.native_staging_owner._windows_process_identity",
                        return_value=(12345, "running"))):
                record_native_staging_process(root, job_id=job)
                with native_child_scope(root, job):
                    paths = renderer.render_layers(root / "test.wav", overlays, 30, root, threading.Event())
                renderer.render_layers(root / "test.wav", overlays, 30, root, threading.Event())
            self.assertEqual(paths, [root / "python_visualizer_00.mov", root / "python_visualizer_01.mov"])
            records = list(root.glob(".mms-child-*.json"))
            self.assertEqual(len(records), 2)
            self.assertTrue(all(json.loads(path.read_text())["job_id"] == job for path in records))

    def test_parallel_layer_failure_stops_siblings_without_user_cancel(self):
        renderer = PythonVisualizerRenderer(Path("unused-ffmpeg"))
        overlay = VisualizerOverlay(0, 0, 16, 16, "bars", "white")
        cancel = threading.Event()
        sibling_started = threading.Event()
        sibling_stopped = threading.Event()
        started = []
        lock = threading.Lock()
        root_error = PythonVisualizerError("first encoder failed")

        def encode(path, _overlay, _levels, _fps, local_cancel, *_):
            with lock:
                started.append(path.name)
            if path.name == "python_visualizer_00.mov":
                if not sibling_started.wait(3):
                    raise AssertionError("second encoder never started")
                raise root_error
            if path.name == "python_visualizer_01.mov":
                sibling_started.set()
                deadline = monotonic() + 3
                while not local_cancel.is_set() and monotonic() < deadline:
                    threading.Event().wait(0.01)
                if not local_cancel.is_set():
                    raise AssertionError("sibling did not receive failure stop")
                sibling_stopped.set()
                raise PythonVisualizerError("Rendering was cancelled.")
            raise AssertionError("queued layer must not start after failure")

        progress = []
        with (
            TemporaryDirectory() as folder,
            patch("app.renderer.python_visualizer.os.cpu_count", return_value=8),
            patch.object(renderer, "_audio_levels",
                         return_value=(np.zeros((1, 8), dtype=np.float32), None, None)),
            patch.object(renderer, "_encode_layer", side_effect=encode),
        ):
            with self.assertRaises(PythonVisualizerError) as raised:
                renderer.render_layers(Path("unused.wav"), [overlay]*4, 30, Path(folder),
                                       cancel, lambda fraction, message: progress.append((fraction, message)))
        self.assertIs(raised.exception, root_error)
        self.assertTrue(sibling_stopped.is_set())
        self.assertCountEqual(started, ["python_visualizer_00.mov", "python_visualizer_01.mov"])
        self.assertFalse(cancel.is_set())
        self.assertFalse(any(message == "Visualizer frames complete" for _, message in progress))

    def test_parallel_layers_forward_user_cancel_without_completion(self):
        renderer = PythonVisualizerRenderer(Path("unused-ffmpeg"))
        overlay = VisualizerOverlay(0, 0, 16, 16, "bars", "white")
        cancel = threading.Event()
        progress = []

        def encode(_path, _overlay, _levels, _fps, local_cancel, *_):
            cancel.set()
            self.assertTrue(local_cancel.is_set())

        with (
            TemporaryDirectory() as folder,
            patch("app.renderer.python_visualizer.os.cpu_count", return_value=2),
            patch.object(renderer, "_audio_levels",
                         return_value=(np.zeros((1, 8), dtype=np.float32), None, None)),
            patch.object(renderer, "_encode_layer", side_effect=encode),
        ):
            with self.assertRaisesRegex(PythonVisualizerError, "cancelled"):
                renderer.render_layers(Path("unused.wav"), [overlay], 30, Path(folder),
                                       cancel, lambda fraction, message: progress.append((fraction, message)))
        self.assertTrue(cancel.is_set())
        self.assertFalse(any(message == "Visualizer frames complete" for _, message in progress))



@unittest.skipUnless(piped_export_supported(), "named pipes unavailable")
class VisualizerStreamingTests(unittest.TestCase):
    def setUp(self):
        self.renderer = PythonVisualizerRenderer(Path("unused-ffmpeg"))
        self.levels = np.linspace(0, 1, 120, dtype=np.float32).reshape(15, 8)
        self.overlay = VisualizerOverlay(0, 0, 16, 16, "bars", "#FF0000", bar_count=8)

    def test_multiple_inputs_preserve_every_rgba_frame_without_movies(self):
        overlays = [
            replace(self.overlay, opacity=0.5, timeline_start=0.2,
                    personal_colors=("#00FF00", "#0000FF")),
            replace(self.overlay, kind="waveform"),
            replace(self.overlay, kind="level_meter"),
            replace(self.overlay, kind="particles"),
        ]
        windows = ((0, 0.7), (0.7, 1.5))
        expected = [b"".join(bytes(frame.constBits()) for frame in self.renderer._layer_frames(
            overlay, self.levels, 10, threading.Event(), None, None, windows,
        )) for overlay in overlays]
        received = [bytearray() for _ in overlays]
        readers = []

        def read(index, path):
            with open(path, "rb") as stream:
                while block := stream.read(65536):
                    received[index].extend(block)

        with TemporaryDirectory() as raw, patch.object(
            self.renderer, "_audio_levels", return_value=(self.levels, self.levels, None),
        ), patch.object(self.renderer, "_encode_layer", side_effect=AssertionError("No MOV encoder needed")):
            with self.renderer.stream_layers(
                Path("unused-audio"), overlays, 10, Path(raw), threading.Event(), track_windows=windows,
            ) as inputs:
                for index, arguments in enumerate(inputs):
                    reader = threading.Thread(target=read, args=(index, arguments[-1]))
                    reader.start()
                    readers.append(reader)
            for reader in readers:
                reader.join(timeout=5)
            self.assertEqual(list(Path(raw).iterdir()), [])
        self.assertTrue(all(not reader.is_alive() for reader in readers))
        self.assertEqual([bytes(value) for value in received], expected)
        self.assertEqual(_threads(), set())

    def test_producer_failure_stops_unconnected_sibling_without_user_cancel(self):
        for sibling_frames in (1, 15):
            with self.subTest(sibling_frames=sibling_frames):
                cancel = threading.Event()
                fail = threading.Event()
                sibling_started = threading.Event()
                image = QImage(16, 16, QImage.Format.Format_RGBA8888)
                image.fill(QColor("blue"))
                broken = replace(self.overlay, kind="waveform")
                root_error = PythonVisualizerError("original drawing failure")

                def frames(overlay, *_args, **_kwargs):
                    yield image
                    if overlay.kind == "waveform":
                        if not fail.wait(3):
                            raise AssertionError("test did not release failing producer")
                        raise root_error
                    sibling_started.set()
                    for _ in range(sibling_frames - 1):
                        yield image

                watchdog = threading.Timer(5, cancel.set)
                watchdog.start()
                try:
                    with (
                        TemporaryDirectory() as raw,
                        patch.object(self.renderer, "_audio_levels",
                                     return_value=(self.levels, self.levels, None)),
                        patch.object(self.renderer, "_layer_frames", side_effect=frames),
                    ):
                        with self.assertRaisesRegex(PythonVisualizerError, "original drawing failure") as raised:
                            with self.renderer.stream_layers(
                                Path("unused"), [broken, self.overlay], 10, Path(raw), cancel,
                            ):
                                # No encoder connects. The sibling is either
                                # finishing or waiting for bounded queue space.
                                try:
                                    self.assertTrue(sibling_started.wait(3))
                                finally:
                                    fail.set()
                        self.assertIs(raised.exception.__cause__, root_error)
                        self.assertEqual(list(Path(raw).iterdir()), [])
                    self.assertFalse(cancel.is_set())
                    self.assertEqual(_threads(), set())
                finally:
                    fail.set()
                    watchdog.cancel()
                    watchdog.join()

    def test_abandoned_encoder_stops_blocked_writers(self):
        started = monotonic()
        with TemporaryDirectory() as raw, patch.object(
            self.renderer, "_audio_levels", return_value=(self.levels, None, None),
        ):
            with self.assertRaisesRegex(RenderError, "encoder failed"):
                with self.renderer.stream_layers(
                    Path("unused"), [self.overlay] * 3, 10, Path(raw), threading.Event(),
                ):
                    raise RenderError("encoder failed")
            self.assertEqual(list(Path(raw).iterdir()), [])
        self.assertLess(monotonic() - started, 5)
        self.assertEqual(_threads(), set())

    def test_cancel_before_encoder_connects_stops_all_producers(self):
        cancel = threading.Event()
        started = monotonic()
        with TemporaryDirectory() as raw, patch.object(
            self.renderer, "_audio_levels", return_value=(self.levels, None, None),
        ):
            with self.assertRaises(PythonVisualizerError):
                with self.renderer.stream_layers(Path("unused"), [self.overlay] * 3, 10, Path(raw), cancel):
                    cancel.set()
        self.assertLess(monotonic() - started, 5)
        self.assertEqual(_threads(), set())


@unittest.skipUnless(os.environ.get("PLAYLIST_CANVAS_TEST_FFMPEG") and piped_export_supported(),
                     "Set PLAYLIST_CANVAS_TEST_FFMPEG for real encoding")
class VisualizerStreamingIntegrationTests(unittest.TestCase):
    def test_cancel_while_encoder_reads_keeps_existing_output(self):
        executable = Path(os.environ["PLAYLIST_CANVAS_TEST_FFMPEG"])
        with TemporaryDirectory() as raw:
            root = Path(raw)
            audio_path = root / "audio.wav"
            with wave.open(str(audio_path), "wb") as audio:
                audio.setnchannels(2)
                audio.setsampwidth(2)
                audio.setframerate(48000)
                audio.writeframes(b"\0" * 48000 * 4)
            tracks = [PlaylistTrack(str(audio_path), "Track", duration_seconds=1)]
            output = root / "existing.mp4"
            output.write_bytes(b"original")
            image = QImage(16, 16, QImage.Format.Format_RGB32)
            image.fill(QColor("blue"))
            cancel = threading.Event()

            def cancelled_frames(*args, **kwargs):
                for index in range(24):
                    # More than the bounded queues hold: FFmpeg must have
                    # started consuming frames before cancellation is requested.
                    if index == 10:
                        cancel.set()
                    yield image

            started = monotonic()
            with patch.object(PythonVisualizerRenderer, "_layer_frames", cancelled_frames):
                with self.assertRaises(RenderCancelledError):
                    FFmpegRenderer(executable).render(
                        image, tracks, output,
                        RenderSettings(output_width=16, output_height=16, fps=24),
                        visualizers=[VisualizerOverlay(0, 0, 16, 16, "bars", "white")],
                        compiled_plan=compile_playlist(tracks), prepared_audio_path=audio_path,
                        cancel_event=cancel,
                    )
            self.assertLess(monotonic() - started, 5)
            self.assertEqual(output.read_bytes(), b"original")
            self.assertEqual(list(root.glob("*.rendering.mp4")), [])
        self.assertEqual(_threads(), set())

    def test_cancel_from_finalizing_callback_preserves_existing_output(self):
        executable = Path(os.environ["PLAYLIST_CANVAS_TEST_FFMPEG"])
        for mode in ("none", "movie", "pipe"):
            with self.subTest(mode=mode), TemporaryDirectory() as raw:
                root = Path(raw)
                audio_path = root / "audio.wav"
                with wave.open(str(audio_path), "wb") as audio:
                    audio.setnchannels(2)
                    audio.setsampwidth(2)
                    audio.setframerate(48000)
                    audio.writeframes(b"\0" * 48000 * 4)
                tracks = [PlaylistTrack(str(audio_path), "Track", duration_seconds=1)]
                image = QImage(64, 64, QImage.Format.Format_RGB32)
                image.fill(QColor("blue"))
                target = root / "existing.mp4"
                target.write_bytes(b"original")
                cancel = threading.Event()
                stages = []
                renderer = FFmpegRenderer(executable)

                def progress(stage, fraction, message):
                    stages.append(stage)
                    if message == "Moving the completed video to the selected location":
                        cancel.set()

                overlays = [] if mode == "none" else [
                    VisualizerOverlay(0, 0, 16, 16, "bars", "white")
                ]
                with (
                    patch("app.renderer.python_visualizer.piped_export_supported",
                          return_value=mode == "pipe"),
                    patch.object(renderer, "_publish_output", wraps=renderer._publish_output) as publish,
                ):
                    with self.assertRaises(RenderCancelledError):
                        renderer.render(
                            image, tracks, target,
                            RenderSettings(output_width=64, output_height=64, fps=24),
                            visualizers=overlays, compiled_plan=compile_playlist(tracks),
                            prepared_audio_path=audio_path, cancel_event=cancel,
                            progress_callback=progress,
                        )
                    publish.assert_not_called()
                self.assertTrue(cancel.is_set())
                self.assertIn("Finalizing export", stages)
                self.assertNotIn("Complete", stages)
                self.assertEqual(target.read_bytes(), b"original")
                self.assertEqual(list(root.glob("*.rendering.mp4")), [])
                self.assertEqual(_threads(), set())

    def test_staged_video_validation_precedes_publication(self):
        from concurrent.futures import CancelledError
        from app.services.export_policy import ExportPolicy
        from app.services.export_validation_service import ExportValidationResult

        executable = Path(os.environ["PLAYLIST_CANVAS_TEST_FFMPEG"])
        original_probe = ExportPolicy.validate_output
        for outcome in ("pass", "codec_warning", "warning", "unavailable", "cancel", "late_cancel"):
            with self.subTest(outcome=outcome), TemporaryDirectory() as raw:
                root = Path(raw)
                audio_path = root / "audio.wav"
                with wave.open(str(audio_path), "wb") as audio:
                    audio.setnchannels(2)
                    audio.setsampwidth(2)
                    audio.setframerate(48000)
                    audio.writeframes(b"\0" * 48000 * 4)
                tracks = [PlaylistTrack(str(audio_path), "Track", duration_seconds=1)]
                image = QImage(64, 64, QImage.Format.Format_RGB32)
                image.fill(QColor("blue"))
                target = root / "existing.mp4"
                target.write_bytes(b"original")
                renderer = FFmpegRenderer(executable)
                cancel = threading.Event()
                settings = RenderSettings(output_width=64, output_height=64, fps=24)
                # Production video export copies already encoded AAC. Keep
                # the WAV only for the intentional wrong-codec case.
                prepared = (audio_path if outcome == "codec_warning" else
                            renderer.prepare_playlist_audio(tracks, root, settings, cancel_event=cancel))
                stages = []
                observed = []

                def validate(path, **kwargs):
                    staged = Path(path)
                    self.assertNotEqual(staged, target)
                    self.assertEqual(staged.parent, target.parent)
                    self.assertGreater(staged.stat().st_size, 0)
                    self.assertEqual(target.read_bytes(), b"original")
                    observed.append(staged)
                    if outcome == "cancel":
                        cancel.set()
                        raise CancelledError()
                    if outcome == "late_cancel":
                        cancel.set()
                    if outcome == "warning":
                        return ExportValidationResult(True, warnings=("diagnostic warning",))
                    if outcome == "unavailable":
                        return ExportValidationResult(False, error="FFprobe was not found.")
                    if outcome == "late_cancel":
                        return ExportValidationResult(True)
                    return original_probe(path, **kwargs)

                def render():
                    return renderer.render(
                        image, tracks, target,
                        settings,
                        compiled_plan=compile_playlist(tracks), prepared_audio_path=prepared,
                        cancel_event=cancel,
                        progress_callback=lambda stage, *_: stages.append(stage),
                    )

                with (
                    patch.object(ExportPolicy, "validate_output", side_effect=validate),
                    patch.object(renderer, "_publish_output", wraps=renderer._publish_output) as publish,
                ):
                    if outcome in ("cancel", "late_cancel"):
                        with self.assertRaises(RenderCancelledError):
                            render()
                        publish.assert_not_called()
                        self.assertEqual(target.read_bytes(), b"original")
                        self.assertNotIn("Complete", stages)
                    else:
                        result = render()
                        publish.assert_called_once_with(observed[0], target)
                        self.assertEqual(result.output_path, target)
                        self.assertNotEqual(target.read_bytes(), b"original")
                        self.assertIn("Complete", stages)
                        self.assertEqual(result.validation.passed, outcome == "pass", result.validation)
                        if outcome == "codec_warning":
                            self.assertTrue(any("expected aac" in message for message in result.validation.warnings),
                                            result.validation)
                self.assertEqual(len(observed), 1)
                self.assertFalse(observed[0].exists())
                self.assertEqual(list(root.glob("*.rendering.mp4")), [])

    def test_final_video_and_audio_match_movie_path(self):
        executable = Path(os.environ["PLAYLIST_CANVAS_TEST_FFMPEG"])
        with TemporaryDirectory() as raw:
            root = Path(raw)
            audio_path = root / "audio.wav"
            with wave.open(str(audio_path), "wb") as audio:
                audio.setnchannels(2)
                audio.setsampwidth(2)
                audio.setframerate(48000)
                audio.writeframes(b"\x00\x10\x00\x20" * 48000)
            tracks = [PlaylistTrack(str(audio_path), "Track", duration_seconds=1)]
            canvas = QImage(64, 64, QImage.Format.Format_RGB32)
            canvas.fill(QColor("#203040"))
            overlay = VisualizerOverlay(8, 8, 48, 48, "bars", "#22CCFF", opacity=0.6,
                                        animation_in="fade", animation_in_duration=0.3)
            overlays = [overlay, replace(overlay, kind="particles", z_index=2),
                        replace(overlay, kind="waveform", z_index=3)]
            decoded = []
            for movie in (True, False):
                output = root / f"{movie}.mp4"
                renderer = FFmpegRenderer(executable)
                with (patch("app.renderer.python_visualizer.piped_export_supported", return_value=False)
                      if movie else nullcontext()):
                    result = renderer.render(
                        canvas, tracks, output,
                        RenderSettings(output_width=64, output_height=64, fps=24, crf=0, preset="ultrafast"),
                        visualizers=overlays,
                    )
                self.assertTrue(result.validation.passed, result.validation)
                hashes = []
                for stream in ("0:v", "0:a"):
                    completed = subprocess.run(
                        [str(executable), "-v", "error", "-i", str(output), "-map", stream,
                         "-f", "framemd5", "-"], capture_output=True, check=True, **hidden_process_kwargs(),
                    )
                    hashes.append(completed.stdout)
                decoded.append(hashes)
            self.assertEqual(decoded[0], decoded[1])
        self.assertEqual(_threads(), set())

    def test_drawing_failure_keeps_existing_output_and_releases_streams(self):
        executable = Path(os.environ["PLAYLIST_CANVAS_TEST_FFMPEG"])
        with TemporaryDirectory() as raw:
            root = Path(raw)
            audio_path = root / "audio.wav"
            with wave.open(str(audio_path), "wb") as audio:
                audio.setnchannels(2)
                audio.setsampwidth(2)
                audio.setframerate(48000)
                audio.writeframes(b"\0" * 48000 * 4)
            tracks = [PlaylistTrack(str(audio_path), "Track", duration_seconds=1)]
            output = root / "existing.mp4"
            output.write_bytes(b"original")
            image = QImage(16, 16, QImage.Format.Format_RGB32)
            image.fill(QColor("blue"))

            def broken_frames(*args, **kwargs):
                yield image
                raise PythonVisualizerError("drawing failed")

            started = monotonic()
            with patch.object(PythonVisualizerRenderer, "_layer_frames", broken_frames):
                with self.assertRaises(RenderError):
                    FFmpegRenderer(executable).render(
                        image, tracks, output,
                        RenderSettings(output_width=16, output_height=16, fps=24),
                        visualizers=[VisualizerOverlay(0, 0, 16, 16, "bars", "white")],
                        compiled_plan=compile_playlist(tracks), prepared_audio_path=audio_path,
                    )
            self.assertLess(monotonic() - started, 10)
            self.assertEqual(output.read_bytes(), b"original")
            self.assertEqual(list(root.glob("*.rendering.mp4")), [])
        self.assertEqual(_threads(), set())


if __name__ == "__main__":
    unittest.main()
