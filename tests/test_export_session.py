from __future__ import annotations

import os
import threading
import unittest
from types import SimpleNamespace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QImage
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from app.models.playlist import PlaylistTrack
from app.models.source import Source, SourceType
from app.preview.export_plan import ExportPlan
from app.preview import export_session as export_session_module
from app.preview.export_session import (
    ExportSession,
    FinalRenderStoppedError,
    PngStaging,
)
from app.renderer.canvas_pipe import CanvasPipeError
from app.renderer.export_timeline import ExportFrameSample, ExportFrameSchedule
from app.renderer.ffmpeg_renderer import (
    PipedVideoInput,
    PreparedVideoInput,
    RenderCancelledError,
    RenderError,
    RenderFrame,
)
from app.renderer.static_video_stream import StaticVideoStreamResult
from app.renderer.python_visualizer import PythonVisualizerError

import numpy as np


def _samples(count: int = 2) -> list[ExportFrameSample]:
    track = PlaylistTrack("a.mp3", "A", duration_seconds=2.0)
    return [
        ExportFrameSample(
            track=track, track_number=1, track_start_seconds=0.0,
            duration_seconds=2.0 / count, elapsed_seconds=index * 0.5,
            timeline_seconds=index * 0.5,
        )
        for index in range(count)
    ]


class _CapturerStub:
    instances: list["_CapturerStub"] = []

    def __init__(self, *_args, **_kwargs) -> None:
        _CapturerStub.instances.append(self)
        self.output_scale = _kwargs.get("output_scale", 1.0)
        self.bass_fps = _kwargs.get("bass_fps")
        self.invariant_stream_keys: set[str] = set()
        self.captured: list[tuple[str, float]] = []
        self.full_frame_source_pixels = 100
        self.scene_render_source_pixels = 100
        self.partial_render_capture_count = 0
        self.skipped_cfr_captures = 0
        self._stage_frame = _kwargs.get("_stage") or (_args[5] if len(_args) > 5 else None)
        self._after_capture = _args[7] if len(_args) > 7 else _kwargs.get("_after")

    def iter_coalesced_samples(self, samples, _stream_key, _wait=None):
        return iter(samples)

    def capture_stream(self, sample, stream_key):
        image = QImage(2, 2, QImage.Format.Format_RGB32)
        rendered = self._stage_frame(image, sample.duration_seconds, stream_key)
        self._after_capture(sample.track_number, stream_key)
        return rendered

    def capture_invariant_stream(self, sample, stream_key, _duration):
        return self.capture_stream(sample, stream_key)

    def stream_origin(self, _stream_key):
        return (0.0, 0.0)

    def static_layers(self):
        return []


class _EncoderStub:
    def __init__(self, _executable, output_path, fps, **_kwargs) -> None:
        self.output_path = Path(output_path)
        self.fps = fps
        self.frame_count = 0
        self.submitted: list[float] = []

    def submit(self, _image, duration) -> None:
        self.submitted.append(duration)
        self.frame_count += 1

    def finish(self) -> StaticVideoStreamResult:
        self.output_path.touch()
        return StaticVideoStreamResult(
            self.output_path, sum(self.submitted) or 2.0, 4, 4, self.fps,
            self.output_path.name != "canvas-base.mkv", self.frame_count, 1,
        )

    def cancel(self) -> None:
        self.output_path.write_text("cancelled")


class _RendererStub:
    executable = Path("ffmpeg")

    def direct_encoding_profile(self, _settings):
        return None


class _StagingRecorder:
    def __init__(self) -> None:
        self.staged: list[str] = []
        self.started = False
        self.finished = False
        self.cancelled = False

    def staging(self) -> PngStaging:
        def stage(image, duration, key) -> RenderFrame:
            self.staged.append(key)
            return RenderFrame(Path(f"{key}.png"), max(0.001, duration))

        return PngStaging(
            stage_frame=stage,
            start_pipeline=lambda _cap: setattr(self, "started", True),
            finish_pipeline=lambda: setattr(self, "finished", True),
            cancel_pipeline=lambda: setattr(self, "cancelled", True),
            pending_frames=lambda: 0,
            queue_capacity=3,
        )


class _Settings:
    fps = 30
    output_width = 4
    output_height = 4
    video_codec = "libx264"


def _plan(*, streamed: bool, direct: bool, render_scale: float = 1.0,
          piped: bool = False, sample_count: int = 2) -> ExportPlan:
    return ExportPlan(
        z_bands=[(None, None)],
        dynamic_visualizer_ids=set(),
        direct_final_stream=direct,
        use_streamed_visuals=streamed,
        stream_timeline_samples={"base": _samples(sample_count)},
        animation_fps=30,
        playlist_duration=2.0,
        canvas_render_scale=render_scale,
        use_piped_visuals=piped,
    )


def _drain(path: str, sink: bytearray) -> None:
    with open(path, "rb") as reader:
        while chunk := reader.read(65536):
            sink.extend(chunk)


class ExportSessionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        _CapturerStub.instances.clear()

    def _session(self, plan: ExportPlan, staging_rec: _StagingRecorder,
                 stream_root: Path | None, cancel: threading.Event) -> ExportSession:
        return ExportSession(
            scene=object(), renderer=_RendererStub(), plan=plan,
            render_settings=_Settings(), active_tracks=[_samples()[0].track],
            stream_root=stream_root, preparation_cancel=cancel, korean=False,
            staging=staging_rec.staging(),
            layer_worker_count=lambda count: 2,
            report_progress=lambda _f, _d: None,
            pump_ui=lambda: None,
        )

    def test_streamed_path_returns_prepared_video_input(self) -> None:
        with (
            TemporaryDirectory() as directory,
            patch("app.preview.export_session.ExportCanvasCapturer", _CapturerStub),
            patch("app.preview.export_session.StaticVideoStreamEncoder", _EncoderStub),
        ):
            recorder = _StagingRecorder()
            session = self._session(
                _plan(streamed=True, direct=True, render_scale=1.5), recorder,
                Path(directory), threading.Event(),
            )
            artifacts = session.run()
        self.assertIsInstance(artifacts.frames, PreparedVideoInput)
        self.assertTrue(artifacts.frames.ready_for_mux)
        self.assertEqual(artifacts.static_layers, [])
        self.assertEqual(session.capture_count, 2)
        # The plan's output/artboard ratio must reach the Canvas capturer.
        self.assertEqual(_CapturerStub.instances[0].output_scale, 1.5)
        self.assertEqual(_CapturerStub.instances[0].bass_fps, 60)

    def test_png_fallback_path_returns_render_frames(self) -> None:
        with (
            patch("app.preview.export_session.ExportCanvasCapturer", _CapturerStub),
            patch("app.preview.export_session.StaticVideoStreamEncoder", _EncoderStub),
        ):
            recorder = _StagingRecorder()
            session = self._session(
                _plan(streamed=False, direct=False), recorder, None,
                threading.Event(),
            )
            artifacts = session.run()
        self.assertIsInstance(artifacts.frames, list)
        self.assertTrue(all(isinstance(f, RenderFrame) for f in artifacts.frames))
        self.assertTrue(recorder.started and recorder.finished)
        self.assertEqual(recorder.staged, ["base", "base"])

    def test_lazy_plan_can_be_reused_by_streamed_and_png_sessions(self) -> None:
        samples = _samples()
        schedule = ExportFrameSchedule(lambda: iter(samples))
        for streamed in (True, False):
            with self.subTest(streamed=streamed), TemporaryDirectory() as directory, \
                 patch("app.preview.export_session.ExportCanvasCapturer", _CapturerStub), \
                 patch("app.preview.export_session.StaticVideoStreamEncoder", _EncoderStub):
                plan = _plan(streamed=streamed, direct=True)
                plan.stream_timeline_samples["base"] = schedule
                for _ in range(2):
                    session = self._session(plan, _StagingRecorder(), Path(directory), threading.Event())
                    session.run()
                    self.assertEqual(session.capture_count, len(samples))
                    self.assertEqual(session._capture_fraction(), 1.0)
                    self.assertIs(plan.stream_timeline_samples["base"], schedule)

    def test_cleanup_attempts_all_streams_and_retries_only_failed_resources(self):
        from dataclasses import replace
        from unittest.mock import Mock
        from app.controllers.export_controller import ExportOrchestrator

        recorder = _StagingRecorder()
        session = self._session(_plan(streamed=True, direct=True), recorder, None, threading.Event())
        calls = []

        def fail_once(label):
            def cancel():
                calls.append(label)
                if calls.count(label) == 1:
                    raise OSError(f"{label} shutdown error")
            return cancel

        bad_encoder = Mock(cancel=fail_once("bad encoder"))
        good_encoder = Mock(cancel=lambda: calls.append("good encoder"))
        bad_pipe = Mock(connected=True, cancel=fail_once("bad pipe"))
        good_pipe = Mock(connected=False, cancel=lambda: calls.append("good pipe"))
        session._active_encoders = {"bad": bad_encoder, "good": good_encoder}
        session._pipes = {"bad": bad_pipe, "good": good_pipe}
        session._staging = replace(session._staging, cancel_pipeline=fail_once("PNG"))
        window = SimpleNamespace(_active_export_session=session)
        controller = SimpleNamespace(window=window)

        with self.assertLogs(export_session_module.LOGGER, level="ERROR"):
            with self.assertRaisesRegex(RenderError, "cleanup could not be confirmed"):
                ExportOrchestrator.cancel_active_session(controller)
        self.assertEqual(calls, ["bad encoder", "good encoder", "bad pipe", "good pipe", "PNG"])
        self.assertEqual(session._active_encoders, {"bad": bad_encoder})
        self.assertEqual(session._pipes, {"bad": bad_pipe})
        self.assertTrue(session.live_encoder_reached)
        self.assertIs(window._active_export_session, session)

        ExportOrchestrator.cancel_active_session(controller)
        self.assertEqual(calls[-3:], ["bad encoder", "bad pipe", "PNG"])
        self.assertEqual(calls.count("good encoder"), 1)
        self.assertEqual(calls.count("good pipe"), 1)
        self.assertFalse(session._active_encoders)
        self.assertFalse(session._pipes)
        self.assertIsNone(window._active_export_session)

    def test_cancel_during_capture_stops_streams(self) -> None:
        cancel = threading.Event()

        class _CancellingCapturer(_CapturerStub):
            def capture_stream(self, sample, stream_key):
                cancel.set()
                super().capture_stream(sample, stream_key)

        with (
            TemporaryDirectory() as directory,
            patch("app.preview.export_session.ExportCanvasCapturer", _CancellingCapturer),
            patch("app.preview.export_session.StaticVideoStreamEncoder", _EncoderStub),
        ):
            recorder = _StagingRecorder()
            session = self._session(
                _plan(streamed=True, direct=True), recorder,
                Path(directory), cancel,
            )
            with self.assertRaises(RenderCancelledError):
                session.run()
            session.cancel_streams()
        self.assertTrue(recorder.cancelled)

    def test_bass_preparation_keeps_ui_alive_and_caches_unchanged_output(self) -> None:
        session = self._session(_plan(streamed=False, direct=False), _StagingRecorder(), None, threading.Event())
        main_thread = threading.get_ident()
        worker_threads = []
        progress_threads = []
        pulses = []
        session._scene = SimpleNamespace(items=lambda: [SimpleNamespace(source=Source(
            SourceType.TEXT, "Title", music_reactive_enabled=True,
        ))])
        session._pump_ui = self.app.processEvents
        session._report_progress = lambda *_: progress_threads.append(threading.get_ident())
        levels = np.ones((2, 24), dtype=np.float32)

        def decode(_path, cancel):
            worker_threads.append(threading.get_ident())
            cancel.wait(0.15)
            return np.ones(10, dtype=np.float32)

        timer = QTimer()
        timer.setInterval(10)
        timer.timeout.connect(lambda: pulses.append(True))
        timer.start()
        try:
            with patch.object(export_session_module.PythonVisualizerRenderer, "_decode_mono_audio", side_effect=decode) as decoded, patch.object(export_session_module.PythonVisualizerRenderer, "_analyze_levels", return_value=levels):
                result = session._prepare_bass_envelopes()
                self.assertIs(session._prepare_bass_envelopes(), result)
            self.assertEqual(decoded.call_count, 1)
        finally:
            timer.stop()
        self.assertGreaterEqual(len(pulses), 3)
        self.assertTrue(worker_threads and all(thread != main_thread for thread in worker_threads))
        self.assertTrue(progress_threads and all(thread == main_thread for thread in progress_threads))
        np.testing.assert_array_equal(result[session._tracks[0].id], export_session_module.PythonVisualizerRenderer.bass_envelope(levels))

    def test_cancel_during_bass_decode_finishes_worker_before_returning(self) -> None:
        cancel = threading.Event()
        session = self._session(_plan(streamed=False, direct=False), _StagingRecorder(), None, cancel)
        session._scene = SimpleNamespace(items=lambda: [SimpleNamespace(source=Source(
            SourceType.BACKGROUND, "Background", background_bass_reactive=True,
        ))])
        session._pump_ui = self.app.processEvents
        started = threading.Event()
        finished = threading.Event()

        def decode(_path, cancellation):
            started.set()
            cancellation.wait(0.5)
            finished.set()
            raise PythonVisualizerError("Rendering was cancelled.")

        timer = QTimer()
        timer.timeout.connect(lambda: cancel.set() if started.is_set() else None)
        timer.start(10)
        try:
            with patch.object(export_session_module.PythonVisualizerRenderer, "_decode_mono_audio", side_effect=decode):
                with self.assertRaises(RenderCancelledError):
                    session._prepare_bass_envelopes()
        finally:
            timer.stop()
        self.assertTrue(finished.is_set())
        self.assertIsNone(session._bass_envelopes)
        self.assertFalse(any(thread.name.startswith("export-bass") for thread in threading.enumerate()))

    def test_canvas_reaction_fft_is_independent_of_output_fps(self):
        from app.renderer.python_visualizer import CANVAS_REACTION_FPS, PythonVisualizerRenderer
        from app.renderer.native_dynamic_layers import prepare_project_frame_audio
        from app.dialogs.export_preview_dialog import PREVIEW_SAMPLE_FPS

        self.assertEqual(CANVAS_REACTION_FPS, PREVIEW_SAMPLE_FPS)
        source = Source(SourceType.TEXT, "Reaction", music_reactive_enabled=True)
        seconds = np.arange(16000, dtype=np.float32) / 8000
        pcm = (np.sin(2 * np.pi * 80 * seconds) * (.2 + .15 * np.sin(2 * np.pi * 3 * seconds))
               + .1 * np.sin(2 * np.pi * 600 * seconds)).astype(np.float32)
        renderer = PythonVisualizerRenderer(None)
        levels = renderer._analyze_levels(pcm, CANVAS_REACTION_FPS, 24, threading.Event())
        expected_bass = renderer.bass_envelope(levels, CANVAS_REACTION_FPS)
        expected_music = renderer.music_envelope(
            levels, CANVAS_REACTION_FPS, source.music_reaction_profile, threading.Event(),
        )
        for fps in (30, 60, 120):
            with self.subTest(fps=fps):
                session = self._session(_plan(streamed=False, direct=False), _StagingRecorder(),
                                        None, threading.Event())
                session._settings = SimpleNamespace(fps=fps)
                session._scene = SimpleNamespace(items=lambda: [SimpleNamespace(source=source)])
                with patch.object(PythonVisualizerRenderer, "_decode_mono_audio", return_value=pcm):
                    result = session._prepare_bass_envelopes()
                track = session._tracks[0]
                np.testing.assert_array_equal(result[track.id], expected_bass)
                np.testing.assert_array_equal(result[(track.id, source.music_reaction_profile)], expected_music)
                self.assertEqual(len(result[track.id]), 120)

                # Native preparation must keep mixed visualizer analysis at
                # output FPS while requesting Canvas envelopes at the fixed rate.
                project = SimpleNamespace(playlist=[track], sources=[source])
                with patch("app.renderer.native_project_overlays.project_visualizers", return_value=[object()]), \
                     patch("app.renderer.native_dynamic_layers.FFmpegRenderer",
                           return_value=SimpleNamespace(executable=Path("ffmpeg"))), \
                     patch.object(PythonVisualizerRenderer, "_audio_levels",
                                  return_value=(None, None, None)) as mixed, \
                     patch("app.renderer.native_dynamic_layers.analyze_reactive_canvas_tracks",
                           return_value=result) as reactive:
                    prepared = prepare_project_frame_audio(project, None, fps=fps, scale=1,
                        prepared_audio=Path("mix.wav"), ffmpeg=None, cancel_event=threading.Event())
                self.assertIs(prepared.envelopes, result)
                self.assertEqual(mixed.call_args.args[2], fps)
                self.assertEqual(reactive.call_args.kwargs["fps"], CANVAS_REACTION_FPS)

    def test_preview_reaction_cache_reused_only_for_matching_export_contract(self):
        from app.preview.audio_reaction_cache import AudioReactionCache
        from app.renderer.native_dynamic_layers import analyze_reactive_canvas_tracks
        from app.renderer.python_visualizer import CANVAS_REACTION_FPS, PythonVisualizerRenderer

        with TemporaryDirectory() as directory:
            root = Path(directory)
            audio, exe = root / "track.wav", root / "ffmpeg.exe"
            audio.write_bytes(b"test input")
            exe.write_bytes(b"decoder version")
            session = self._session(_plan(streamed=False, direct=False), _StagingRecorder(),
                                    None, threading.Event())
            track = session._tracks[0]
            track.file_path = str(audio)
            session._renderer = SimpleNamespace(executable=exe)
            source = Source(SourceType.TEXT, "Reactive", music_reactive_enabled=True)
            profile = source.music_reaction_profile
            session._scene = SimpleNamespace(items=lambda: [SimpleNamespace(source=source)])
            cache = AudioReactionCache()
            provenance = cache.provenance(track, exe)
            self.assertIsNotNone(provenance)
            bass = np.linspace(0, 1, 60, dtype=np.float32)
            music = bass[::-1].copy()
            payload = {"bass": bass, "music_envelopes": {profile: music},
                       "reaction_ffmpeg_mono": True, "reaction_provenance": provenance}
            cache.store(track, CANVAS_REACTION_FPS, payload)
            self.assertIsNone(cache.get_export(track, exe, 30, {profile}))
            self.assertIsNone(cache.get_export(track, exe, CANVAS_REACTION_FPS, {("missing",)}))
            with patch("app.preview.audio_reaction_cache.REACTION_CACHE", cache), \
                 patch.object(PythonVisualizerRenderer, "_decode_mono_audio",
                              side_effect=AssertionError("Redecoded preview PCM")) as decode, \
                 patch("app.renderer.native_dynamic_layers.FFmpegRenderer",
                       return_value=SimpleNamespace(executable=exe)):
                result = session._prepare_bass_envelopes()
                native = analyze_reactive_canvas_tracks(SimpleNamespace(sources=[source]),
                    [track], fps=CANVAS_REACTION_FPS)
            decode.assert_not_called()
            for result in (result, native):
                self.assertIs(result[track.id], bass)
                self.assertIs(result[(track.id, profile)], music)
            exe.write_bytes(b"updated decoder version")
            self.assertIsNone(cache.get_export(track, exe, CANVAS_REACTION_FPS, {profile}))
            audio.write_bytes(b"modified input")
            # Simulate a result delivered after the file changed.
            cache.store(track, CANVAS_REACTION_FPS, payload)
            self.assertIsNone(cache.get_export(track, exe, CANVAS_REACTION_FPS, {profile}))
            cache.store(track, CANVAS_REACTION_FPS, {"bass": bass, "music_envelopes": {profile: music}})
            self.assertIsNone(cache.get_export(track, exe, CANVAS_REACTION_FPS, {profile}))

    def test_repeated_audio_is_analyzed_once_and_reused_by_a_fallback_session(self) -> None:
        session = self._session(_plan(streamed=False, direct=False), _StagingRecorder(), None, threading.Event())
        session._scene = SimpleNamespace(items=lambda: [SimpleNamespace(source=Source(
            SourceType.TEXT, "Title", music_reactive_enabled=True,
        ))])
        session._tracks.append(PlaylistTrack("./a.mp3", "Repeated", duration_seconds=2))
        levels = np.ones((2, 24), dtype=np.float32)
        with patch.object(export_session_module.PythonVisualizerRenderer, "_decode_mono_audio",
                          return_value=np.ones(10, dtype=np.float32)) as decode, \
             patch.object(export_session_module.PythonVisualizerRenderer, "_analyze_levels", return_value=levels):
            prepared = session._prepare_bass_envelopes()
        decode.assert_called_once()
        first, second = session._tracks
        self.assertIs(prepared[first.id], prepared[second.id])
        fallback = ExportSession(
            scene=session._scene, renderer=session._renderer, plan=session._plan,
            render_settings=session._settings, active_tracks=session._tracks, stream_root=None,
            preparation_cancel=threading.Event(), korean=False, staging=session._staging,
            layer_worker_count=lambda _count: 1, report_progress=lambda *_: None,
            pump_ui=lambda: None, bass_envelopes=session.bass_envelopes,
        )
        with patch.object(export_session_module, "ThreadPoolExecutor") as executor:
            self.assertIs(fallback._prepare_bass_envelopes(), prepared)
        executor.assert_not_called()

    def test_bass_failure_keeps_other_tracks_and_invisible_background_skips_work(self) -> None:
        session = self._session(_plan(streamed=False, direct=False), _StagingRecorder(), None, threading.Event())
        background = Source(SourceType.BACKGROUND, "Background", background_bass_reactive=True, visible=False)
        session._scene = SimpleNamespace(items=lambda: [SimpleNamespace(source=background)])
        with patch.object(export_session_module, "ThreadPoolExecutor") as executor:
            self.assertEqual(session._prepare_bass_envelopes(), {})
            executor.assert_not_called()

        session = self._session(_plan(streamed=False, direct=False), _StagingRecorder(), None, threading.Event())
        background.visible = True
        session._scene = SimpleNamespace(items=lambda: [SimpleNamespace(source=background)])
        good_track = PlaylistTrack("good.wav", "Good", duration_seconds=2)
        session._tracks.append(good_track)
        levels = np.ones((2, 24), dtype=np.float32)
        with patch.object(export_session_module.PythonVisualizerRenderer, "_decode_mono_audio", side_effect=[PythonVisualizerError("Bad file"), np.ones(10, dtype=np.float32)]), patch.object(export_session_module.PythonVisualizerRenderer, "_analyze_levels", return_value=levels), self.assertLogs(export_session_module.LOGGER, level="WARNING"):
            result = session._prepare_bass_envelopes()
        self.assertEqual(set(result), {good_track.id})



class CanvasWorkerEofOrderingTests(unittest.TestCase):
    """Cross-platform worker EOF scheduling; runs on Windows CI too."""

    def test_parallel_worker_eofs_are_signalled_before_any_pipe_finish(self) -> None:
        calls: list[tuple[str, str]] = []

        class _WorkerPipe:
            def __init__(self, key: str, fps: int) -> None:
                self.stream_key = key
                self.pipe_fps = fps
                self.eof_sent = False

            def request_finish(self) -> None:
                calls.append(("request", self.stream_key))
                self.eof_sent = True

            def finish(self) -> None:
                # Simulates FFmpeg fps framesync waiting for the 12-FPS
                # alpha stream's EOF before a 60-FPS base can drain.
                self.assert_all_signalled()
                calls.append(("finish", self.stream_key))

            def assert_all_signalled(self) -> None:
                if not all(pipe.eof_sent for pipe in pipes.values()):
                    raise RuntimeError("A stream was drained before all EOF packets")

        session = ExportSession.__new__(ExportSession)
        pipes = {
            "base": _WorkerPipe("base", 60),
            "layer:0": _WorkerPipe("layer:0", 60),
            "layer:1": _WorkerPipe("layer:1", 12),
        }
        session._pipes = pipes
        with patch.object(export_session_module, "CanvasProcessStream", _WorkerPipe):
            session._request_worker_eofs(["base", "layer:0", "layer:1"])
            for key in ("base", "layer:0", "layer:1"):
                pipes[key].finish()
        self.assertEqual(
            calls[:3],
            [("request", "layer:1"), ("request", "base"), ("request", "layer:0")],
        )
        self.assertEqual(calls[3:6], [
            ("finish", "base"), ("finish", "layer:0"), ("finish", "layer:1"),
        ])

    def test_serial_pipes_are_not_given_worker_eof_packets(self) -> None:
        session = ExportSession.__new__(ExportSession)
        legacy = SimpleNamespace(pipe_fps=60)
        session._pipes = {"base": legacy}
        class _WorkerPipe:
            pass

        with patch.object(export_session_module, "CanvasProcessStream", _WorkerPipe):
            # The legacy serial pipe has no request_finish() method.
            # A mistaken call would raise instead of silently succeeding.
            session._request_worker_eofs(["base"])



@unittest.skipUnless(hasattr(os, "mkfifo"), "POSIX FIFO checks")
class PipedExportSessionTests(unittest.TestCase):
    """Live capture into the final encoder (the encoder is a reader thread)."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def _session(self, plan: ExportPlan, root: Path, cancel: threading.Event,
                 recorder: _StagingRecorder | None = None) -> ExportSession:
        return ExportSession(
            scene=object(), renderer=_RendererStub(), plan=plan,
            render_settings=_Settings(), active_tracks=[_samples()[0].track],
            stream_root=root, preparation_cancel=cancel, korean=False,
            staging=(recorder or _StagingRecorder()).staging(),
            layer_worker_count=lambda count: 2,
            report_progress=lambda _f, _d: None,
            pump_ui=lambda: None,
        )

    def test_final_render_starts_with_pipe_inputs_and_receives_every_frame(self) -> None:
        received = bytearray()
        readers: list[threading.Thread] = []
        started: list[object] = []

        def start_final_render(artifacts) -> None:
            started.append(artifacts)
            path = artifacts.frames.input_arguments[-1]
            reader = threading.Thread(target=_drain, args=(path, received))
            reader.start()
            readers.append(reader)

        with (
            TemporaryDirectory() as directory,
            patch("app.preview.export_session.ExportCanvasCapturer", _CapturerStub),
        ):
            session = self._session(
                _plan(streamed=True, direct=True, piped=True), Path(directory),
                threading.Event(),
            )
            artifacts = session.run_piped(start_final_render, lambda: None)
            readers[0].join(timeout=5.0)
            leftovers = list(Path(directory).rglob("*.fifo"))

        self.assertEqual(len(started), 1)
        self.assertIsInstance(artifacts.frames, PipedVideoInput)
        self.assertEqual(artifacts.frames.width, 2)
        self.assertIn("bgr0", artifacts.frames.input_arguments)
        # 2.0 s at 30 FPS of a 2x2 bgr0 image.
        self.assertEqual(len(received), 60 * 2 * 2 * 4)
        self.assertTrue(session.live_encoder_reached)
        self.assertEqual(leftovers, [])

    def test_failed_parallel_start_keeps_session_owned_worker_until_cleanup_succeeds(self):
        from unittest.mock import Mock

        recorder = _StagingRecorder()
        with TemporaryDirectory() as directory:
            session = self._session(
                _plan(streamed=True, direct=True, piped=True), Path(directory),
                threading.Event(), recorder,
            )
            worker = Mock(connected=False)
            def fail_start():
                self.assertIs(session._pipes['base'], worker)
                raise CanvasPipeError('worker startup failed')
            worker.start.side_effect = fail_start
            worker.cancel.side_effect = OSError('worker still alive')
            start_final = Mock()
            with (
                patch.object(export_session_module, 'ExportCanvasCapturer', _CapturerStub),
                patch.object(export_session_module, 'parallel_canvas_supported', return_value=True),
                patch.object(export_session_module, 'CanvasProcessStream', return_value=worker) as factory,
                self.assertLogs(export_session_module.LOGGER, level='ERROR'),
                self.assertRaisesRegex(RenderError, 'cleanup could not be confirmed'),
            ):
                session.run_piped(start_final, lambda: None)
            self.assertTrue(factory.call_args.kwargs['defer_start'])
            self.assertIs(session._pipes['base'], worker)
            self.assertTrue(recorder.cancelled)
            start_final.assert_not_called()
            worker.cancel.side_effect = None
            session.cancel_streams()
            self.assertFalse(session._pipes)
            self.assertEqual(worker.cancel.call_count, 2)

    def test_failed_final_render_stops_capture(self) -> None:
        failure: list[str] = []

        def start_final_render(_artifacts) -> None:
            failure.append("Conversion failed!")

        with (
            TemporaryDirectory() as directory,
            patch("app.preview.export_session.ExportCanvasCapturer", _CapturerStub),
        ):
            session = self._session(
                _plan(streamed=True, direct=False, piped=True, sample_count=8),
                Path(directory), threading.Event(),
            )
            with self.assertRaises(FinalRenderStoppedError) as raised:
                session.run_piped(
                    start_final_render, lambda: failure[0] if failure else None,
                )
            leftovers = list(Path(directory).rglob("*.fifo"))

        self.assertIn("Conversion failed", str(raised.exception))
        self.assertFalse(session.live_encoder_reached)
        self.assertEqual(leftovers, [])

    def test_encoder_that_stops_reading_is_reported_as_a_stall(self) -> None:
        class _LargeCapturer(_CapturerStub):
            def capture_stream(self, sample, stream_key):
                image = QImage(256, 256, QImage.Format.Format_RGB32)
                rendered = self._stage_frame(image, sample.duration_seconds, stream_key)
                self._after_capture(sample.track_number, stream_key)
                return rendered

        opened: list[object] = []

        def start_final_render(artifacts) -> None:
            # Connect like FFmpeg, then never read: the pipe fills up.
            opened.append(open(artifacts.frames.input_arguments[-1], "rb"))

        with (
            TemporaryDirectory() as directory,
            patch("app.preview.export_session.ExportCanvasCapturer", _LargeCapturer),
            patch.object(export_session_module, "PIPE_STALL_SECONDS", 0.3),
        ):
            session = self._session(
                _plan(streamed=True, direct=False, piped=True, sample_count=40),
                Path(directory), threading.Event(),
            )
            try:
                with self.assertRaises(CanvasPipeError) as raised:
                    session.run_piped(start_final_render, lambda: None)
            finally:
                for reader in opened:
                    reader.close()

        self.assertIn("stopped reading", str(raised.exception))
        self.assertTrue(session.live_encoder_reached)

    def test_a_busy_pipe_stall_is_not_hidden_by_another_active_pipe(self) -> None:
        class _Pipe:
            def __init__(self, key: str, pending: int, last_activity: float) -> None:
                self.stream_key = key
                self.started = True
                self.connected = True
                self.reader_closed = False
                self.pending_frames = pending
                self.last_activity = last_activity

        with TemporaryDirectory() as directory:
            session = self._session(
                _plan(streamed=True, direct=False, piped=True), Path(directory),
                threading.Event(),
            )
            now = export_session_module.monotonic()
            session._pipes = {
                "base": _Pipe("base", 3, now - 500.0),
                "layer:0": _Pipe("layer:0", 0, now),
            }
            session._check_piped_state()  # FFmpeg reached its pipes just now
            session._encoder_reached_at = now - 500.0
            with self.assertRaises(CanvasPipeError) as raised:
                session._check_piped_state()
        self.assertIn("base=3", str(raised.exception))

    def test_cancel_during_live_capture_stops_pipes(self) -> None:
        cancel = threading.Event()
        received = bytearray()

        class _CancellingCapturer(_CapturerStub):
            calls = 0

            def capture_stream(self, sample, stream_key):
                _CancellingCapturer.calls += 1
                if _CancellingCapturer.calls == 3:
                    cancel.set()
                return super().capture_stream(sample, stream_key)

        def start_final_render(artifacts) -> None:
            threading.Thread(
                target=_drain, args=(artifacts.frames.input_arguments[-1], received),
                daemon=True,
            ).start()

        with (
            TemporaryDirectory() as directory,
            patch("app.preview.export_session.ExportCanvasCapturer", _CancellingCapturer),
        ):
            session = self._session(
                _plan(streamed=True, direct=False, piped=True, sample_count=8),
                Path(directory), cancel,
            )
            with self.assertRaises(RenderCancelledError):
                session.run_piped(start_final_render, lambda: None)
            session.cancel_streams()
            leftovers = list(Path(directory).rglob("*.fifo"))

        self.assertEqual(leftovers, [])

    def test_all_invariant_streams_leave_nothing_to_pipe(self) -> None:
        class _InvariantCapturer(_CapturerStub):
            def __init__(self, *args, **kwargs) -> None:
                super().__init__(*args, **kwargs)
                self.invariant_stream_keys = {"base"}

        started: list[object] = []
        with (
            TemporaryDirectory() as directory,
            patch("app.preview.export_session.ExportCanvasCapturer", _InvariantCapturer),
        ):
            recorder = _StagingRecorder()
            session = self._session(
                _plan(streamed=True, direct=True, piped=True), Path(directory),
                threading.Event(), recorder,
            )
            result = session.run_piped(started.append, lambda: None)

        self.assertIsNone(result)
        self.assertEqual(started, [])
        self.assertTrue(recorder.cancelled)


if __name__ == "__main__":
    unittest.main()
