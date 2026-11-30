from __future__ import annotations

from dataclasses import replace
import io
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import subprocess
import sys
import tracemalloc
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

import numpy as np

from app.models.playlist import PlaylistTrack
from app.models.project import ProjectDocument
from app.models.source import Source, SourceType
from app.preview.export_canvas_capture import ExportCanvasCapturer
from app.renderer.export_timeline import ExportFrameSample, ExportTimelinePlanner
from app.renderer.ffmpeg_renderer import VisualizerOverlay
from app.renderer.python_visualizer import PythonVisualizerRenderer, PythonVisualizerError
from app.utils.native_staging_owner import native_child_scope, record_scoped_process
from app.services.history_service import HistoryService
from app.services.project_service import ProjectLoadCancelled, ProjectService


class AudioOptimizationTests(unittest.TestCase):
    def test_non_spectral_layers_skip_fft_without_changing_pixels(self):
        renderer = PythonVisualizerRenderer(Path("unused"))
        cancel = threading.Event()
        samples = np.sin(np.arange(2400, dtype=np.float32) * 0.15) * 0.3
        stereo = np.column_stack((samples, samples * 0.6))
        overlay = VisualizerOverlay(0, 0, 16, 16, "bars", "#22CCFF", bar_count=8)
        for kind in ("particles", "level_meter", "waveform"):
            with self.subTest(kind=kind), patch.object(renderer, "_decode_mono_audio", return_value=samples), \
                 patch.object(renderer, "_decode_stereo_audio", return_value=stereo):
                selected = replace(overlay, kind=kind)
                mono = np.mean(stereo, axis=1, dtype=np.float32) if kind == "level_meter" else samples
                original_levels = renderer._analyze_levels(mono, 10, 8, cancel)
                with patch.object(renderer, "_analyze_levels", side_effect=AssertionError("Unused FFT")):
                    levels, waveform, meters = renderer._audio_levels(Path("unused"), [selected], 10, cancel, None)
                expected = waveform if kind == "waveform" else original_levels
                actual = waveform if kind == "waveform" else levels
                before = [bytes(image.constBits()) for image in renderer._layer_frames(
                    selected, expected, 10, cancel, None, meters)]
                after = [bytes(image.constBits()) for image in renderer._layer_frames(
                    selected, actual, 10, cancel, None, meters)]
                self.assertEqual(before, after)

    def test_frequency_visualizer_still_analyzes_the_audio(self):
        renderer = PythonVisualizerRenderer(Path("unused"))
        overlay = VisualizerOverlay(0, 0, 16, 16, "bars", "white")
        with patch.object(renderer, "_decode_mono_audio", return_value=np.zeros(8000, dtype=np.float32)), \
             patch.object(renderer, "_analyze_levels", wraps=renderer._analyze_levels) as fft:
            levels, _, _ = renderer._audio_levels(Path("unused"), [overlay], 30, threading.Event(), None)
        self.assertEqual(levels.shape, (30, 32))
        fft.assert_called_once()

    def test_optional_child_diagnostics_does_not_require_pid_outside_scope(self):
        class NoPidAccess:
            @property
            def pid(self):
                raise AssertionError("PID must not be accessed outside scope")

        record_scoped_process(NoPidAccess(), "ffmpeg")

    def test_pcm_decode_survives_missing_scoped_child_identity(self):
        renderer = PythonVisualizerRenderer(Path("unused"))
        values = np.array([-32768, 0, 32767], dtype="<i2")
        process = SimpleNamespace(stdout=io.BytesIO(values.tobytes()),
                                  stderr=io.BytesIO(), poll=lambda: 0, wait=lambda: 0)
        with TemporaryDirectory() as raw, native_child_scope(Path(raw), "a" * 32):
            with (patch("app.renderer.python_visualizer.subprocess.Popen", return_value=process),
                  self.assertLogs("app.utils.native_staging_owner", level="WARNING") as logs):
                decoded = renderer._decode_pcm(Path("unused"), 1, threading.Event())
            np.testing.assert_array_equal(decoded, values.astype(np.float32) / 32768.0)
            self.assertIn("Cannot record scoped child process identity", logs.output[0])
            self.assertEqual(list(Path(raw).iterdir()), [])
        self.assertTrue(process.stdout.closed)
        self.assertTrue(process.stderr.closed)

    def test_pcm_scaling_preserves_signed_extremes(self):
        renderer = PythonVisualizerRenderer(Path("unused"))
        values = np.array([-32768, -1, 0, 1, 32767], dtype="<i2")
        process = SimpleNamespace(stdout=io.BytesIO(values.tobytes()), stderr=io.BytesIO(), poll=lambda: 0, wait=lambda: 0)
        with patch("app.renderer.python_visualizer.subprocess.Popen", return_value=process):
            decoded = renderer._decode_pcm(Path("unused"), 1, threading.Event())
        np.testing.assert_array_equal(decoded, values.astype(np.float32) / 32768.0)

    def test_pcm_decoder_drains_large_stderr_before_pcm(self):
        renderer = PythonVisualizerRenderer(Path("unused"))
        actual_popen = subprocess.Popen
        values = np.array([-32768, 0, 32767, 1024], dtype="<i2")
        command = [
            sys.executable, "-c",
            "import sys; sys.stderr.buffer.write(b'x'*200000); "
            "sys.stderr.flush(); sys.stdout.buffer.write(bytes.fromhex(sys.argv[1]))",
            values.tobytes().hex(),
        ]
        cancel = threading.Event()
        watchdog = threading.Timer(10, cancel.set)
        watchdog.start()
        try:
            with patch("app.renderer.python_visualizer.subprocess.Popen",
                       side_effect=lambda _, **kwargs: actual_popen(command, **kwargs)):
                decoded = renderer._decode_pcm(Path("unused"), 2, cancel)
            np.testing.assert_array_equal(decoded, values.astype(np.float32) / 32768)
        finally:
            watchdog.cancel()
            watchdog.join()

    def test_pcm_decoder_cancels_quiet_child_and_reaps_it(self):
        renderer = PythonVisualizerRenderer(Path("unused"))
        actual_popen = subprocess.Popen
        cancel = threading.Event()
        children = []
        timers = []

        def launch(_, **kwargs):
            process = actual_popen([sys.executable, "-c", "import time; time.sleep(30)"], **kwargs)
            children.append(process)
            timer = threading.Timer(0.2, cancel.set)
            timers.append(timer)
            timer.start()
            return process

        try:
            with patch("app.renderer.python_visualizer.subprocess.Popen", side_effect=launch):
                with self.assertRaisesRegex(PythonVisualizerError, "cancelled"):
                    renderer._decode_pcm(Path("unused"), 1, cancel)
            self.assertEqual(len(children), 1)
            self.assertIsNotNone(children[0].poll())
            self.assertTrue(children[0].stdout.closed)
            self.assertTrue(children[0].stderr.closed)
        finally:
            for timer in timers:
                timer.cancel()
                timer.join()
            for child in children:
                if child.poll() is None:
                    child.kill()
                    child.wait()

    def test_pcm_decoder_rejects_partial_frames_and_pre_cancel(self):
        renderer = PythonVisualizerRenderer(Path("unused"))
        for channels, raw in ((1, b"x"), (2, b"xx"), (2, b"xxx")):
            with self.subTest(channels=channels, size=len(raw)):
                process = SimpleNamespace(stdout=io.BytesIO(raw), stderr=io.BytesIO(),
                                          poll=lambda: 0, wait=lambda: 0)
                with patch("app.renderer.python_visualizer.subprocess.Popen", return_value=process):
                    with self.assertRaisesRegex(PythonVisualizerError, "incomplete PCM frame"):
                        renderer._decode_pcm(Path("unused"), channels, threading.Event())
                self.assertTrue(process.stdout.closed)
                self.assertTrue(process.stderr.closed)
        cancel = threading.Event()
        cancel.set()
        with patch("app.renderer.python_visualizer.subprocess.Popen") as launch:
            with self.assertRaisesRegex(PythonVisualizerError, "cancelled"):
                renderer._decode_pcm(Path("unused"), 1, cancel)
            launch.assert_not_called()


    def test_layer_encoder_drains_large_stderr_before_reading_frames(self):
        renderer = PythonVisualizerRenderer(Path("unused"))
        actual_popen = subprocess.Popen
        overlay = VisualizerOverlay(0, 0, 256, 256, "bars", "white")
        payload = bytes(range(256)) * 1024
        frame = SimpleNamespace(constBits=lambda: payload)
        cancel = threading.Event()
        with TemporaryDirectory() as folder:
            target = Path(folder) / "captured.bin"
            command = [
                sys.executable, "-c",
                "import sys; from pathlib import Path; "
                "sys.stderr.buffer.write(b'x'*200000); sys.stderr.flush(); "
                "Path(sys.argv[1]).write_bytes(sys.stdin.buffer.read())",
                str(target),
            ]
            watchdog = threading.Timer(10, cancel.set)
            watchdog.start()
            try:
                with (
                    patch("app.renderer.python_visualizer.subprocess.Popen",
                          side_effect=lambda _, **kwargs: actual_popen(command, **kwargs)),
                    patch.object(renderer, "_layer_frames", return_value=iter((frame, frame))),
                ):
                    renderer._encode_layer(target, overlay, np.zeros((2, 4)), 30, cancel, None)
                self.assertEqual(target.read_bytes(), payload * 2)
            finally:
                watchdog.cancel()
                watchdog.join()

    def test_layer_encoder_cancel_interrupts_blocked_frame_write(self):
        renderer = PythonVisualizerRenderer(Path("unused"))
        actual_popen = subprocess.Popen
        overlay = VisualizerOverlay(0, 0, 1024, 1024, "bars", "white")
        frame = SimpleNamespace(constBits=lambda: bytes(4 * 1024 * 1024))
        cancel = threading.Event()
        children = []
        timers = []

        def launch(_, **kwargs):
            process = actual_popen([sys.executable, "-c", "import time; time.sleep(30)"], **kwargs)
            children.append(process)
            timer = threading.Timer(0.2, cancel.set)
            timers.append(timer)
            timer.start()
            return process

        try:
            with (
                patch("app.renderer.python_visualizer.subprocess.Popen", side_effect=launch),
                patch.object(renderer, "_layer_frames", return_value=iter((frame,))),
            ):
                with self.assertRaisesRegex(PythonVisualizerError, "cancelled"):
                    renderer._encode_layer(Path("unused.mov"), overlay, np.zeros((1, 4)),
                                           30, cancel, None)
            self.assertEqual(len(children), 1)
            self.assertIsNotNone(children[0].poll())
            self.assertTrue(children[0].stdin.closed)
            self.assertTrue(children[0].stderr.closed)
        finally:
            for timer in timers:
                timer.cancel()
                timer.join()
            for child in children:
                if child.poll() is None:
                    child.kill()
                    child.wait()

    def test_layer_encoder_pre_cancel_and_nonzero_exit(self):
        renderer = PythonVisualizerRenderer(Path("unused"))
        overlay = VisualizerOverlay(0, 0, 16, 16, "bars", "white")
        cancel = threading.Event()
        cancel.set()
        with patch("app.renderer.python_visualizer.subprocess.Popen") as launch:
            with self.assertRaisesRegex(PythonVisualizerError, "cancelled"):
                renderer._encode_layer(Path("unused.mov"), overlay, np.zeros((1, 4)),
                                       30, cancel, None)
            launch.assert_not_called()
        cancel.clear()
        process = SimpleNamespace(stdin=io.BytesIO(), stderr=io.BytesIO(b"x"*70000+b"encoder error"),
                                  poll=lambda: 1, wait=lambda: 1)
        with (
            patch("app.renderer.python_visualizer.subprocess.Popen", return_value=process),
            patch.object(renderer, "_layer_frames", return_value=iter(())),
        ):
            with self.assertRaisesRegex(PythonVisualizerError, "encoder error") as raised:
                renderer._encode_layer(Path("unused.mov"), overlay, np.zeros((1, 4)),
                                       30, cancel, None)
        self.assertLessEqual(len(str(raised.exception)), 65536)
        self.assertTrue(process.stdin.closed)
        self.assertTrue(process.stderr.closed)

    def test_stop_process_tolerates_exit_between_poll_and_terminate(self):
        from unittest.mock import Mock

        process = SimpleNamespace(poll=Mock(side_effect=[None, 0]),
                                  terminate=Mock(side_effect=ProcessLookupError()),
                                  wait=Mock(return_value=0))
        PythonVisualizerRenderer._stop_process(process)
        process.wait.assert_called_once_with(timeout=3)



class HistoryOptimizationTests(unittest.TestCase):
    def test_shared_history_branches_do_not_escape_or_follow_live_edits(self):
        history = HistoryService()
        payload = {"sources": [{"id": "text", "x": 0}], "playlist": [
            {"id": "song", "lyrics": [{"text": "before", "start": 0, "end": 1}]}]}
        history.reset(payload)
        payload["sources"][0]["x"] = 10
        history.commit(payload)
        self.assertIs(history._snapshots[0]["playlist"], history._snapshots[1]["playlist"])
        payload["playlist"][0]["lyrics"][0]["text"] = "after"
        history.commit(payload)
        previous = history.undo()
        self.assertEqual(previous["playlist"][0]["lyrics"][0]["text"], "before")
        previous["playlist"][0]["lyrics"][0]["text"] = "external mutation"
        self.assertEqual(history.undo()["playlist"][0]["lyrics"][0]["text"], "before")
        self.assertEqual(history.redo()["sources"][0]["x"], 10)
        self.assertEqual(history.redo()["playlist"][0]["lyrics"][0]["text"], "after")


class ProjectCacheOptimizationTests(unittest.TestCase):
    def test_reopen_reuses_verified_cache_and_repairs_same_size_corruption(self):
        with TemporaryDirectory() as raw, patch("app.services.project_service.gettempdir", return_value=raw):
            root = Path(raw)
            media = root / "song.wav"
            original = b"original audio" * 100
            media.write_bytes(original)
            package = ProjectService.save(root / "project.pvsproj", ProjectDocument(
                playlist=[PlaylistTrack(str(media), "Song", duration_seconds=1)]))
            try:
                cached = Path(ProjectService.load(package).playlist[0].file_path)
                stamp = cached.stat().st_mtime_ns
                original_open = zipfile.ZipFile.open
                reads = []

                def opened(archive, name, mode="r", *args, **kwargs):
                    filename = name.filename if isinstance(name, zipfile.ZipInfo) else name
                    if filename.startswith("assets/"):
                        reads.append(filename)
                    return original_open(archive, name, mode, *args, **kwargs)

                with patch.object(zipfile.ZipFile, "open", opened), patch(
                    "app.services.project_service.shutil.disk_usage",
                    return_value=SimpleNamespace(free=0),
                ):
                    self.assertEqual(ProjectService.load(package).playlist[0].file_path, str(cached))
                self.assertEqual(reads, [])
                self.assertEqual(cached.stat().st_mtime_ns, stamp)
                cached.write_bytes(b"x" * len(original))
                with patch.object(zipfile.ZipFile, "open", opened):
                    ProjectService.load(package)
                self.assertEqual(len(reads), 1)
                self.assertEqual(cached.read_bytes(), original)
                cancel = threading.Event()
                cancel.set()
                with self.assertRaises(ProjectLoadCancelled):
                    ProjectService.load(package, cancel_event=cancel)
                cancel.clear()
                with self.assertRaises(ProjectLoadCancelled):
                    ProjectService.load(package, cancel_event=cancel,
                                        progress=lambda done, _total: cancel.set() if done else None)
                self.assertEqual(cached.read_bytes(), original)
            finally:
                ProjectService.release_cache_locks()


class LazyTimelineTests(unittest.TestCase):
    def test_long_entrance_animation_is_generated_incrementally(self):
        track = PlaylistTrack("long.wav", "Long", duration_seconds=3600)
        source = Source(SourceType.TEXT, "Title", animation_in="fade", animation_in_duration=1800)
        tracemalloc.start()
        try:
            samples = list(islice(ExportTimelinePlanner.iter_build([track], [source], 60), 3))
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertEqual(len(samples), 3)
        self.assertEqual(samples[0].animation_progress, 0)
        self.assertLess(peak, 2 * 1024 * 1024)

    def test_long_ambient_gap_is_generated_incrementally(self):
        track = PlaylistTrack("long.wav", "Long", duration_seconds=1, start_time_seconds=3600)
        source = Source(SourceType.BACKGROUND, "Ambient", background_mode="album_art", background_ambient=True)
        tracemalloc.start()
        try:
            samples = list(islice(ExportTimelinePlanner.iter_build([track], [source], 60), 3))
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertEqual(len(samples), 3)
        self.assertLess(samples[-1].timeline_seconds, 3600)
        self.assertLess(peak, 2 * 1024 * 1024)

    def test_hour_long_schedule_retains_no_full_frame_list(self):
        track = PlaylistTrack("long.wav", "Long", duration_seconds=3600)
        source = Source(SourceType.TEXT, "Moving", loop_motion="float")
        tracemalloc.start()
        try:
            schedules = ExportTimelinePlanner.build_by_z_band(
                [track], [source], set(), [(None, None)], 60, lazy=True)
            self.assertTrue(schedules["base"])
            count = 0
            seconds = 0.0
            for sample in schedules["base"]:
                count += 1
                seconds += sample.duration_seconds
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertEqual(count, 216000)
        self.assertAlmostEqual(seconds, 3600, places=6)
        self.assertLess(peak, 2 * 1024 * 1024)
        self.assertEqual(next(iter(schedules["base"])).elapsed_seconds, 0.0005)

    def test_coalescing_keeps_only_one_lookahead_sample(self):
        track = PlaylistTrack("song.wav", "Song", duration_seconds=4)
        capturer = object.__new__(ExportCanvasCapturer)
        capturer._stream_state_key = lambda sample, _key: (sample.track_number,)
        seen = []

        def samples():
            for index, owner in enumerate((1, 1, 2, 3)):
                seen.append(index)
                yield ExportFrameSample(track, owner, 0, 1, index, index)

        merged = capturer.iter_coalesced_samples(samples(), "base")
        self.assertEqual(next(merged).duration_seconds, 2)
        self.assertEqual(seen, [0, 1, 2])
        self.assertEqual([sample.duration_seconds for sample in merged], [1, 1])

    def test_long_coalescing_runs_remain_cancellable(self):
        track = PlaylistTrack("song.wav", "Song", duration_seconds=1000)
        capturer = object.__new__(ExportCanvasCapturer)
        capturer._stream_state_key = lambda _sample, _key: ("unchanged",)
        cancel = threading.Event()

        def check_cancel():
            if cancel.is_set():
                raise RuntimeError("cancelled")

        capturer.ensure_not_cancelled = check_cancel
        samples = (ExportFrameSample(track, 1, 0, 1, index, index) for index in range(1000))
        with self.assertRaisesRegex(RuntimeError, "cancelled"):
            next(capturer.iter_coalesced_samples(samples, "base", cancel.set))


if __name__ == "__main__":
    unittest.main()
