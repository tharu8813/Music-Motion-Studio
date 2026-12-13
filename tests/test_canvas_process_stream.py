from __future__ import annotations

import os
from queue import Empty, Full, Queue
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import threading
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, PropertyMock, patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtWidgets import QApplication
from PySide6.QtGui import QImage, QTransform

from app.canvas.live_canvas import CanvasScene
from app.canvas.source_item import SourceItem
from app.models.playlist import PlaylistTrack
from app.models.source import Source, SourceType
from app.preview.canvas_process_stream import CanvasProcessStream, parallel_canvas_supported
from app.preview.export_canvas_capture import ExportCanvasCapturer
from app.renderer.canvas_pipe import CanvasPipeCancelledError, CanvasPipeError, piped_export_supported
from app.renderer.export_timeline import ExportFrameSample
from app.renderer.ffmpeg_renderer import RenderFrame
from app.ui.design_system import apply_studio_style
from app.utils.subprocess_utils import hidden_process_kwargs


class CanvasProcessStreamTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])
        apply_studio_style(cls.application)

    def setUp(self):
        self.scene = CanvasScene()
        self.scene.set_artboard_size(96, 80)
        self.scene.addItem(SourceItem(Source(
            SourceType.SHAPE, 'Background', width=96, height=80,
            fill_color='#24383c', z_index=0,
        )))
        self.scene.addItem(SourceItem(Source(
            SourceType.TEXT, 'Text', text='IVY 한글', font_size=13,
            width=86, height=50, x=4.25, y=5.5, rotation=4, z_index=1,
            fill_color='#dfd8cc', animation_in='fade',
        )))
        self.track = PlaylistTrack('unused.wav', 'Track', duration_seconds=6)
        self.cancel = threading.Event()
        self.captured = []
        self.capturer = ExportCanvasCapturer(
            self.scene, [self.track], 6, set(), [(None, 0), (1, None)],
            self.stage, lambda: None, lambda *_: None,
            retain_static_frames=False, output_fps=24,
        )

    def tearDown(self):
        self.scene.clear()

    def stage(self, image, seconds, _key):
        self.captured.append(QImage(image))
        return RenderFrame(image, seconds)

    def sample(self, index=0):
        return ExportFrameSample(
            self.track, 1, 0, 1 / 24, index / 24, index / 24,
            animation_phase='in', animation_progress=index / 6,
            animation_phase_duration=.25,
        )

    def stream(self, root, key='base', wait=None):
        return CanvasProcessStream(
            Path(root), key, 24, capturer=self.capturer,
            producer_cancel_event=self.cancel,
            producer_wait_callback=wait or self.application.processEvents,
        )

    def test_parallel_selection_is_bounded(self):
        with patch('app.preview.canvas_process_stream.os.cpu_count', return_value=8):
            self.assertTrue(parallel_canvas_supported(self.capturer, 2))
            self.assertFalse(parallel_canvas_supported(self.capturer, 1))
            self.assertFalse(parallel_canvas_supported(self.capturer, 5))
            self.capturer.playlist_duration = 1
            self.assertFalse(parallel_canvas_supported(self.capturer, 2))
            with patch('app.preview.canvas_process_stream.os.cpu_count', return_value=2):
                self.assertFalse(parallel_canvas_supported(self.capturer, 2))

    def test_final_reply_is_read_after_process_exit_before_receiver_finishes(self):
        stream = CanvasProcessStream.__new__(CanvasProcessStream)
        stream.stream_key = 'base'
        stream._result = None
        stream._process = Mock(exitcode=0)
        stream._replies = Queue()
        stream._reply_done = threading.Event()
        stream._reply_exit_seen_at = None
        result = object()
        stream._poll()
        self.assertIsNone(stream._result)
        stream._replies.put(('done', (result, {})))
        stream._reply_done.set()
        stream._poll()
        self.assertIs(stream._result, result)

    def test_reply_receive_does_not_block_poll_or_release_live_reader(self):
        with TemporaryDirectory() as root:
            stream = CanvasProcessStream(
                Path(root), 'base', 24, capturer=self.capturer,
                producer_cancel_event=self.cancel,
                producer_wait_callback=self.application.processEvents,
                defer_start=True,
            )
            stream._reply_reader.close()
            entered = threading.Event()
            release = threading.Event()
            reader = Mock()

            def recv():
                entered.set()
                release.wait(5.0)
                raise EOFError()

            reader.poll.return_value = True
            reader.recv.side_effect = recv
            stream._reply_reader = reader
            stream._reply_thread = threading.Thread(target=stream._read_replies, daemon=True)
            stream._reply_thread.start()
            try:
                self.assertTrue(entered.wait(1.0))
                started = monotonic()
                stream._poll()
                self.assertLess(monotonic() - started, 0.5)
                # A reader that has not stopped must retain its receive handle.
                with patch('app.preview.canvas_process_stream._join_with_shutdown_pump'):
                    with self.assertRaisesRegex(CanvasPipeError, "queue shutdown could not be confirmed"):
                        stream.cancel()
                reader.close.assert_not_called()
                self.assertFalse(stream._closed)
                self.assertTrue(stream._reply_thread.is_alive())
            finally:
                release.set()
                stream.cancel()
            self.assertTrue(stream._reply_done.is_set())
            reader.close.assert_called_once()
            self.assertTrue(stream._closed)

    def test_idle_reply_reader_stops_without_pipe_eof(self):
        with TemporaryDirectory() as root:
            stream = CanvasProcessStream(
                Path(root), 'base', 24, capturer=self.capturer,
                producer_cancel_event=self.cancel,
                producer_wait_callback=self.application.processEvents,
                defer_start=True,
            )
            # Model Windows spawn leaving a send handle open after the child
            # dies before importing its target. No incoming data or EOF.
            stream._reply_reader.close()
            entered = threading.Event()
            reader = Mock()

            def poll(timeout):
                entered.set()
                self.assertLessEqual(timeout, 0.05)
                stream._reply_stop.wait(timeout)
                return False

            reader.poll.side_effect = poll
            stream._reply_reader = reader
            stream._reply_thread = threading.Thread(target=stream._read_replies, daemon=True)
            stream._reply_thread.start()
            try:
                self.assertTrue(entered.wait(1.0))
                stream.cancel()
                self.assertTrue(stream._reply_stop.is_set())
                self.assertTrue(stream._reply_done.is_set())
                self.assertFalse(stream._reply_thread.is_alive())
                self.assertTrue(stream._closed)
                reader.recv.assert_not_called()
                reader.close.assert_called_once()
            finally:
                stream._reply_stop.set()
                stream.cancel()

    def test_exited_worker_reply_drain_has_bounded_grace(self):
        stream = CanvasProcessStream.__new__(CanvasProcessStream)
        stream.stream_key = 'base'
        stream._result = None
        stream._process = Mock(exitcode=-9)
        stream._replies = Queue()
        stream._reply_done = threading.Event()
        stream._reply_exit_seen_at = None
        with patch('app.preview.canvas_process_stream.monotonic', side_effect=[10.0, 12.0]):
            stream._poll()
            with self.assertRaisesRegex(CanvasPipeError, "reply drain timed out"):
                stream._poll()

    def test_windows_broken_pipe_during_poll_requires_complete_final_reply(self):
        for completed in (True, False):
            with self.subTest(completed=completed):
                stream = CanvasProcessStream.__new__(CanvasProcessStream)
                stream.stream_key = 'base'
                stream._result = None
                stream._process = Mock(exitcode=0 if completed else -9)
                stream._replies = Queue()
                stream._reply_done = threading.Event()
                stream._reply_stop = threading.Event()
                stream._reply_reader = Mock()
                broken = BrokenPipeError('pipe ended')
                broken.winerror = 109
                result = object()
                stream._reply_reader.poll.side_effect = [True, broken] if completed else [broken]
                stream._reply_reader.recv.return_value = ('done', (result, {}))
                stream._read_replies()
                self.assertTrue(stream._reply_done.is_set())
                if completed:
                    stream._poll()
                    self.assertIs(stream._result, result)
                    stream._reply_reader.recv.assert_called_once()
                else:
                    with self.assertRaisesRegex(CanvasPipeError, 'stopped sending replies'):
                        stream._poll()
                    self.assertIsNone(stream._result)
                    stream._reply_reader.recv.assert_not_called()

    def test_windows_broken_pipe_during_receive_remains_transport_error(self):
        stream = CanvasProcessStream.__new__(CanvasProcessStream)
        stream.stream_key = 'base'
        stream._result = None
        stream._process = Mock(exitcode=-9)
        stream._replies = Queue()
        stream._reply_done = threading.Event()
        stream._reply_stop = threading.Event()
        stream._reply_reader = Mock()
        stream._reply_reader.poll.return_value = True
        broken = BrokenPipeError('incomplete receive')
        broken.winerror = 109
        stream._reply_reader.recv.side_effect = broken
        stream._read_replies()
        with self.assertRaisesRegex(CanvasPipeError, 'Reply transport failed'):
            stream._poll()
        self.assertIsNone(stream._result)

    def test_truncated_reply_is_reported_without_success(self):
        stream = CanvasProcessStream.__new__(CanvasProcessStream)
        stream.stream_key = 'base'
        stream._result = None
        stream._process = Mock(exitcode=-9)
        stream._replies = Queue()
        stream._reply_done = threading.Event()
        stream._reply_stop = threading.Event()
        stream._reply_reader = Mock()
        stream._reply_reader.poll.return_value = True
        stream._reply_reader.recv.side_effect = OSError("incomplete message")
        stream._read_replies()
        self.assertTrue(stream._reply_done.is_set())
        with self.assertRaisesRegex(CanvasPipeError, "Reply transport failed"):
            stream._poll()
        self.assertIsNone(stream._result)

    def test_worker_eof_request_is_idempotent_and_finish_does_not_repeat_it(self):
        stream = CanvasProcessStream.__new__(CanvasProcessStream)
        stream._finish_requested = False
        stream._result = object()
        stream._process = Mock()
        with (
            patch.object(stream, "submit_sample") as submit,
            patch.object(stream, "cancel") as cancel,
        ):
            stream.request_finish()
            stream.request_finish()
            expected = stream._result
            self.assertIs(stream.finish(), expected)
        submit.assert_called_once_with(None)
        cancel.assert_called_once()
        self.assertTrue(stream._finish_requested)

    def test_worker_eof_request_can_be_retried_after_queue_failure(self):
        stream = CanvasProcessStream.__new__(CanvasProcessStream)
        stream._finish_requested = False
        with patch.object(stream, "submit_sample", side_effect=[
            CanvasPipeError("queue full"), None,
        ]) as submit:
            with self.assertRaises(CanvasPipeError):
                stream.request_finish()
            self.assertFalse(stream._finish_requested)
            stream.request_finish()
        self.assertEqual(submit.call_count, 2)
        self.assertTrue(stream._finish_requested)

    def test_parent_queue_backpressure_counts_full_waits_separately(self):
        stream = CanvasProcessStream.__new__(CanvasProcessStream)
        stream._arguments = ["-i", "mock-pipe"]
        stream._queue_put_wall_seconds = 0.0
        stream._queue_full_events = 0
        stream._queue_submit_count = 0
        stream._jobs = Mock()
        stream._jobs.put.side_effect = [Full(), None]
        stream._track_indexes = {}
        with (
            patch("app.preview.canvas_process_stream.PROFILE_ENABLED", True),
            patch.object(stream, "_check"),
            patch.object(stream, "_wait") as waited,
        ):
            stream.submit_sample(None)
        waited.assert_called_once()
        self.assertEqual(stream._jobs.put.call_count, 2)
        metrics = stream.job_queue_diagnostics()
        self.assertEqual(metrics["full_events"], 1)
        self.assertEqual(metrics["submit_count"], 1)
        self.assertGreaterEqual(metrics["put_wall_seconds"], 0.0)

    def test_equal_z_or_transient_qt_pose_keeps_existing_capture_path(self):
        with patch('app.preview.canvas_process_stream.os.cpu_count', return_value=8):
            self.assertTrue(parallel_canvas_supported(self.capturer, 2))
            overlay = SourceItem(Source(SourceType.SHAPE, 'Same Z', z_index=1))
            self.scene.addItem(overlay)
            self.assertFalse(parallel_canvas_supported(self.capturer, 2))
            self.scene.removeItem(overlay)
            item = self.scene.items()[0]
            item.setOpacity(.7)
            self.assertFalse(parallel_canvas_supported(self.capturer, 2))
            item.setOpacity(1)
            item.setTransform(QTransform().shear(.1, .05))
            self.assertFalse(parallel_canvas_supported(self.capturer, 2))

    def test_cancel_keeps_unterminated_child_and_queues_available_for_retry(self):
        stream = CanvasProcessStream.__new__(CanvasProcessStream)
        stream.stream_key = "base"
        stream._closed = False
        stream._shutdown_started = False
        stream._shutdown_in_progress = False
        stream._shutdown_wait_callback = None
        stream._stop = threading.Event()
        stream._cancel = threading.Event()
        stream._process = Mock(pid=123)
        stream._process.is_alive.return_value = True
        stream._process.terminate.side_effect = OSError("terminate denied")
        stream._process.kill.side_effect = OSError("kill denied")
        stream._jobs = Mock()
        stream._jobs._thread = None
        stream._reply_reader = Mock()
        stream._reply_writer = Mock()
        stream._reply_thread = None
        with self.assertRaisesRegex(CanvasPipeError, "worker base shutdown could not be confirmed"):
            stream.cancel()
        self.assertTrue(stream._shutdown_started)
        self.assertTrue(stream._stop.is_set())
        self.assertFalse(stream._closed)
        stream._process.terminate.assert_called_once()
        stream._process.kill.assert_called_once()
        stream._jobs.close.assert_not_called()
        stream._reply_reader.close.assert_not_called()
        stream._reply_writer.close.assert_not_called()
        with self.assertRaises(CanvasPipeCancelledError):
            stream._check()

        stream._process.kill.side_effect = lambda: setattr(
            stream._process.is_alive, "return_value", False,
        )
        stream.cancel()
        self.assertTrue(stream._closed)
        self.assertEqual(stream._process.kill.call_count, 2)
        stream._jobs.close.assert_called_once()
        stream._reply_reader.close.assert_called_once()
        stream._reply_writer.close.assert_called_once()
        stream.cancel()
        stream._jobs.close.assert_called_once()

    def test_cancel_reports_live_queue_feeder_and_retries(self):
        stream = CanvasProcessStream.__new__(CanvasProcessStream)
        stream.stream_key = "layer:0"
        stream._closed = False
        stream._shutdown_started = False
        stream._shutdown_in_progress = False
        stream._shutdown_wait_callback = None
        stream._stop = threading.Event()
        stream._process = Mock(pid=123)
        stream._process.is_alive.return_value = False
        stream._jobs = Mock()
        stream._reply_reader = Mock()
        stream._reply_writer = Mock()
        stream._reply_thread = None
        feeder = stream._jobs._thread
        feeder.is_alive.side_effect = [True, False]
        with self.assertRaisesRegex(CanvasPipeError, "queue shutdown could not be confirmed"):
            stream.cancel()
        self.assertFalse(stream._closed)
        stream._jobs.close.assert_called_once()
        stream._jobs._reader.close.assert_not_called()
        stream._jobs._writer.close.assert_not_called()
        stream._reply_reader.close.assert_called_once()
        stream._reply_writer.close.assert_called_once()
        stream.cancel()
        self.assertTrue(stream._closed)
        stream._jobs._reader.close.assert_called_once()
        stream._jobs._writer.close.assert_called_once()
        self.assertEqual(feeder.join.call_count, 2)
        stream._process.terminate.assert_not_called()
        stream._process.kill.assert_not_called()

    def test_cancel_deferred_worker_closes_unused_job_pipe_endpoints(self):
        with TemporaryDirectory() as root:
            stream = CanvasProcessStream(
                Path(root), 'base', 24, capturer=self.capturer,
                producer_cancel_event=self.cancel,
                producer_wait_callback=self.application.processEvents,
                defer_start=True,
            )
            reader, writer = stream._jobs._reader, stream._jobs._writer
            try:
                self.assertIsNone(stream._jobs._thread)
                self.assertFalse(reader.closed)
                self.assertFalse(writer.closed)
                stream.cancel()
                self.assertTrue(reader.closed)
                self.assertTrue(writer.closed)
                self.assertTrue(stream._closed)
            finally:
                stream.cancel()

    def test_failed_job_endpoint_close_keeps_cleanup_retryable(self):
        with TemporaryDirectory() as root:
            stream = CanvasProcessStream(
                Path(root), 'base', 24, capturer=self.capturer,
                producer_cancel_event=self.cancel,
                producer_wait_callback=self.application.processEvents,
                defer_start=True,
            )
            reader, writer = stream._jobs._reader, stream._jobs._writer
            try:
                with patch.object(reader, 'close', side_effect=OSError('close denied')):
                    with self.assertRaisesRegex(CanvasPipeError, 'queue shutdown could not be confirmed'):
                        stream.cancel()
                self.assertFalse(reader.closed)
                self.assertTrue(writer.closed)
                self.assertFalse(stream._closed)
                stream.cancel()
                self.assertTrue(reader.closed)
                self.assertTrue(stream._closed)
            finally:
                stream.cancel()

    def test_shutdown_wait_pumps_only_dedicated_callback_and_retains_ownership(self):
        with TemporaryDirectory() as root:
            pulses = []
            producer_wait = Mock(side_effect=AssertionError("producer watchdog during shutdown"))
            stream = CanvasProcessStream(
                Path(root), 'base', 24, capturer=self.capturer,
                producer_cancel_event=self.cancel,
                producer_wait_callback=producer_wait,
                defer_start=True,
                shutdown_wait_callback=lambda: pump(),
            )
            process = Mock(pid=123)
            process.is_alive.return_value = True
            stream._process = process

            def pump():
                pulses.append(True)
                self.assertTrue(stream._shutdown_started)
                self.assertFalse(stream._closed)
                with self.assertRaisesRegex(CanvasPipeError, "already in progress"):
                    stream.cancel()
                process.is_alive.return_value = False

            try:
                stream.cancel()
                self.assertEqual(pulses, [True])
                self.assertTrue(stream._closed)
                self.assertFalse(stream._shutdown_in_progress)
                self.assertLessEqual(process.join.call_args.args[0], 0.05)
                process.terminate.assert_not_called()
                process.kill.assert_not_called()
                producer_wait.assert_not_called()
            finally:
                process.is_alive.return_value = False
                stream.cancel()

    def test_worker_status_and_stop_flag_have_no_process_shared_lock(self):
        with TemporaryDirectory() as root:
            stream = CanvasProcessStream(
                Path(root), 'base', 24, capturer=self.capturer,
                producer_cancel_event=self.cancel,
                producer_wait_callback=self.application.processEvents,
                defer_start=True,
            )
            try:
                # Both are accessed even during a failed child shutdown.
                # Synchronized Array or Event would permit a dead child to
                # strand the parent's next read/set indefinitely.
                self.assertFalse(hasattr(stream._status, "get_lock"))
                self.assertFalse(hasattr(stream._stop._value, "get_lock"))
                self.assertFalse(stream._stop.is_set())
                stream._status[:] = (12.5, 1, 0, 3)
                self.assertTrue(stream.connected)
                self.assertFalse(stream.reader_closed)
                self.assertEqual(stream.last_activity, 12.5)
                self.assertEqual(stream.pending_frames, 3)
                stream._stop.set()
                stream._stop.set()
                self.assertTrue(stream._stop.is_set())
            finally:
                stream.cancel()
            self.assertTrue(stream._closed)

    def test_deferred_worker_does_not_spawn_until_registered(self):
        with TemporaryDirectory() as root:
            stream = CanvasProcessStream(
                Path(root), 'base', 24, capturer=self.capturer,
                producer_cancel_event=self.cancel,
                producer_wait_callback=self.application.processEvents,
                defer_start=True,
            )
            try:
                self.assertIsNone(stream._process.pid)
                self.cancel.set()
                with self.assertRaises(CanvasPipeCancelledError):
                    stream.start()
                self.assertIsNone(stream._process.pid)
            finally:
                stream.cancel()
            self.assertTrue(stream._closed)

    @unittest.skipUnless(piped_export_supported(), 'Video pipes are unavailable')
    def test_session_retains_worker_when_startup_and_shutdown_both_fail(self):
        from app.preview import export_session as session_module
        from app.preview.export_plan import ExportPlan
        from app.preview.export_session import ExportSession, PngStaging
        from app.renderer.export_timeline import ExportTimelinePlanner
        from app.renderer.ffmpeg_renderer import RenderError, RenderSettings

        for item in self.scene.items():
            item.source.loop_motion = 'float'
        sources = [item.source for item in self.scene.items()]
        bands = [(None, 0), (1, None)]
        plan = ExportPlan(
            bands, set(), False, True,
            ExportTimelinePlanner.build_by_z_band([self.track], sources, set(), bands, 6, lazy=True),
            6, 6, use_piped_visuals=True,
        )
        workers = []
        class FailingStartupStream(CanvasProcessStream):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                workers.append(self)
                self._process = Mock(pid=123)
                self._process.is_alive.return_value = True
                self._process.terminate.side_effect = OSError("terminate denied")
                self._process.kill.side_effect = OSError("kill denied")
                self._jobs.put = Mock(side_effect=OSError("startup packet failed"))

        with TemporaryDirectory() as root:
            session = ExportSession(
                scene=self.scene, renderer=SimpleNamespace(executable=Path('unused')),
                plan=plan, render_settings=RenderSettings(fps=6), active_tracks=[self.track],
                stream_root=Path(root), preparation_cancel=self.cancel, korean=False,
                staging=PngStaging(self.stage, lambda *_: None, lambda: None,
                                   lambda: None, lambda: 0, 2),
                layer_worker_count=lambda _: 2, report_progress=lambda *_: None,
                pump_ui=self.application.processEvents,
            )
            final_start = Mock()
            try:
                with patch.object(session_module, 'CanvasProcessStream', FailingStartupStream), patch(
                    'app.preview.canvas_process_stream.os.cpu_count', return_value=8,
                ):
                    with self.assertRaisesRegex(RenderError, "cleanup could not be confirmed"):
                        session.run_piped(final_start, lambda: None)
                self.assertEqual(len(workers), 1)
                worker = workers[0]
                self.assertIs(session._pipes[worker.stream_key], worker)
                worker._process.start.assert_called_once()
                worker._jobs.put.assert_called_once()
                self.assertFalse(worker._closed)
                final_start.assert_not_called()
                with self.assertRaises(RenderError):
                    session.cancel_streams()
                self.assertIs(session._pipes[worker.stream_key], worker)
            finally:
                for worker in workers:
                    worker._process.is_alive.return_value = False
                session.cancel_streams()
            self.assertEqual(session._pipes, {})
            self.assertTrue(workers[0]._closed)

    def test_cancel_interrupts_startup_or_full_queue_and_reaps_child(self):
        import numpy as np

        self.capturer.bass_envelopes = {self.track.id: np.zeros(1_000_000, dtype=np.float32)}
        waits = 0
        def wait():
            nonlocal waits
            waits += 1
            if waits >= 3:
                self.cancel.set()
        with TemporaryDirectory() as root:
            start = monotonic()
            stream = self.stream(root, wait=wait)
            try:
                with self.assertRaises(CanvasPipeCancelledError):
                    for index in range(30):
                        stream.submit_sample(self.sample(index))
            finally:
                stream.cancel()
            self.assertFalse(stream._process.is_alive())
            feeder = stream._jobs._thread
            if feeder is not None:
                feeder.join(1)
                self.assertFalse(feeder.is_alive())
            self.assertLess(monotonic() - start, 8)

    def test_worker_crash_is_reported_instead_of_blocking(self):
        with TemporaryDirectory() as root:
            stream = self.stream(root)
            try:
                stream._process.terminate()
                stream._process.join(3)
                with self.assertRaises(CanvasPipeError):
                    stream.submit_sample(self.sample())
            finally:
                stream.cancel()
            self.assertFalse(stream._process.is_alive())
            self.assertFalse(stream._reply_thread.is_alive())
            self.assertTrue(stream._reply_done.is_set())

    @unittest.skipUnless(piped_export_supported(), 'Video pipes are unavailable')
    def test_session_reaps_all_workers_on_cancel_or_encoder_failure(self):
        from app.preview import export_session as session_module
        from app.preview.export_plan import ExportPlan
        from app.preview.export_session import ExportSession, FinalRenderStoppedError, PngStaging
        from app.renderer.export_timeline import ExportTimelinePlanner
        from app.renderer.ffmpeg_renderer import RenderCancelledError, RenderSettings

        for item in self.scene.items():
            item.source.loop_motion = 'float'
        sources = [item.source for item in self.scene.items()]
        bands = [(None, 0), (1, None)]
        plan = ExportPlan(
            bands, set(), False, True,
            ExportTimelinePlanner.build_by_z_band([self.track], sources, set(), bands, 6, lazy=True),
            6, 6, use_piped_visuals=True,
        )
        for cancel in (True, False):
            with self.subTest(cancel=cancel), TemporaryDirectory() as root:
                self.cancel.clear()
                workers = []
                class RecordingStream(CanvasProcessStream):
                    def __init__(self, *args, **kwargs):
                        super().__init__(*args, **kwargs)
                        workers.append(self)
                session = ExportSession(
                    scene=self.scene, renderer=SimpleNamespace(executable=Path('unused')),
                    plan=plan, render_settings=RenderSettings(fps=6), active_tracks=[self.track],
                    stream_root=Path(root), preparation_cancel=self.cancel, korean=False,
                    staging=PngStaging(self.stage, lambda *_: None, lambda: None,
                                       lambda: None, lambda: 0, 2),
                    layer_worker_count=lambda _: 2, report_progress=lambda *_: None,
                    pump_ui=self.application.processEvents,
                )
                started = False
                def start(_artifacts):
                    nonlocal started
                    started = True
                    if cancel:
                        self.cancel.set()
                with patch.object(session_module, 'CanvasProcessStream', RecordingStream), patch(
                    'app.preview.canvas_process_stream.os.cpu_count', return_value=8,
                ):
                    with self.assertRaises(RenderCancelledError if cancel else FinalRenderStoppedError):
                        session.run_piped(start, lambda: 'Encoder failed' if started and not cancel else None)
                self.assertTrue(started)
                self.assertEqual(len(workers), 2)
                self.assertTrue(all(not worker._process.is_alive() for worker in workers))
                self.assertEqual(session._pipes, {})

    @unittest.skipUnless(os.environ.get('PLAYLIST_CANVAS_TEST_FFMPEG') and piped_export_supported(),
                         'Real FFmpeg pipe test is opt-in')
    def test_live_three_input_low_fps_ffmpeg_eof_and_exact_final_frame_count(self):
        """Exercise the actual spawn workers, raw pipe inputs and FFmpeg EOF.

        A 12-FPS overlay feeds a 60-FPS composite together with two full-rate
        inputs. No parent waits for a worker to finish until all EOF packets
        have been sent, including the terminal low-FPS alpha frame.
        """
        from app.renderer.ffmpeg.filter_graph import layered_filter_graph
        from app.ffmpeg.input_queue import adapt_rawvideo_input_queues
        from app.preview.export_session import ExportSession

        fps, count, step = 60, 360, 5
        duration = count / fps
        self.scene.addItem(SourceItem(Source(
            SourceType.SHAPE, "Floating alpha band",
            x=20, y=22, width=31, height=22, z_index=2,
            fill_color="#55AACC",
        )))
        bands = [(None, 0), (0, 1), (1, None)]
        capturer = ExportCanvasCapturer(
            self.scene, [self.track], duration, set(), bands,
            self.stage, lambda: None, lambda *_: None,
            retain_static_frames=False, output_fps=fps,
        )
        streams: dict[str, CanvasProcessStream] = {}
        encoder = None
        started_at = monotonic()
        deadline = started_at + 35.0

        def pump() -> None:
            self.application.processEvents()
            if encoder is not None and encoder.poll() not in (None, 0):
                _stdout, stderr = encoder.communicate()
                raise CanvasPipeError(
                    f"FFmpeg exited before Canvas EOF ({encoder.returncode}): "
                    + stderr.decode("utf-8", "replace")
                )
            if monotonic() > deadline:
                raise CanvasPipeError(
                    "Timed out waiting for FFmpeg stream EOF: "
                    + repr({key: stream.diagnostics() for key, stream in streams.items()})
                )

        def sample(index: int, rate: int, step_size: int) -> ExportFrameSample:
            return ExportFrameSample(
                self.track, 1, 0.0, 1.0 / rate,
                index / rate, index / rate,
                cfr_target_frame_count=(index + 1) * step_size,
            )

        with TemporaryDirectory(prefix="canvas-ffmpeg-eof-") as root:
            try:
                for key, multiplier in (("base", 1), ("layer:0", 1), ("layer:1", step)):
                    stream = CanvasProcessStream(
                        Path(root), key, fps, capturer=capturer,
                        producer_cancel_event=self.cancel, producer_wait_callback=pump,
                        pipe_frame_step=multiplier,
                    )
                    streams[key] = stream
                    stream.submit_sample(sample(0, fps // multiplier, multiplier))

                graph = layered_filter_graph(
                    [], [(1.0, Path("layer0"), "pipe", 0, 0),
                         (2.0, Path("layer1"), "pipe", 0, 0)],
                    fps, 96, 80, base_already_sized=True, base_is_cfr=True,
                    optimize_constant_overlays=True,
                    pipe_input_fps={1: fps // step},
                )
                output = Path(root) / "eof-output.framemd5"
                command = [
                    os.environ["PLAYLIST_CANVAS_TEST_FFMPEG"],
                    "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                    "-filter_complex_threads", "1",
                    *streams["base"].input_arguments(),
                    "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
                    *streams["layer:0"].input_arguments(),
                    *streams["layer:1"].input_arguments(),
                    "-filter_complex", graph,
                    "-map", "[vout]", "-frames:v", str(count),
                    "-fps_mode", "cfr", "-r", str(fps), "-pix_fmt", "yuv420p",
                    "-f", "framemd5", str(output),
                ]
                command = [command[0], *adapt_rawvideo_input_queues(
                    command[0], command[1:], cancel_event=self.cancel,
                )]
                encoder = subprocess.Popen(
                    command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                    **hidden_process_kwargs(),
                )
                for index in range(1, count):
                    streams["base"].submit_sample(sample(index, fps, 1))
                    streams["layer:0"].submit_sample(sample(index, fps, 1))
                    if index % step == 0:
                        low_index = index // step
                        streams["layer:1"].submit_sample(
                            sample(low_index, fps // step, step),
                        )
                # Exercise the real ExportSession fan-out, not a duplicate
                # ordering rule in the test. All calls stay on the Qt thread.
                session = ExportSession.__new__(ExportSession)
                session._pipes = streams
                session._request_worker_eofs(["base", "layer:0", "layer:1"])
                results = {
                    key: streams[key].finish()
                    for key in ("base", "layer:0", "layer:1")
                }
                self.assertEqual(results["base"].frame_count, count)
                self.assertEqual(results["layer:0"].frame_count, count)
                self.assertEqual(results["layer:1"].frame_count, count // step)
                for result in results.values():
                    self.assertAlmostEqual(result.duration_seconds, duration, places=4)
                _stdout, stderr = encoder.communicate(timeout=15)
                self.assertEqual(encoder.returncode, 0, stderr.decode("utf-8", "replace"))
                md5_frames = [
                    line for line in output.read_text(encoding="utf-8").splitlines()
                    if line.strip() and not line.startswith("#")
                ]
                self.assertEqual(len(md5_frames), count)
                self.assertLess(monotonic() - started_at, 35)
            finally:
                for stream in streams.values():
                    stream.cancel()
                if encoder is not None:
                    if encoder.poll() is None:
                        encoder.kill()
                    encoder.communicate()

    @unittest.skipUnless(os.environ.get('PLAYLIST_CANVAS_TEST_FFMPEG') and piped_export_supported(),
                         'Real FFmpeg pipe test is opt-in')
    def test_opaque_and_alpha_streams_match_serial_pixels_including_fonts(self):
        from app.animation.keyframes import Keyframe
        self.track.lyrics = [
            {"start": index / 24, "end": (index + 1) / 24,
             "text": f"{index}: 가사 / lyrics"} for index in range(12)
        ]
        self.scene.addItem(SourceItem(Source(
            SourceType.LYRICS, 'Transported lyrics', x=2, y=45, width=90, height=30,
            font_size=10, z_index=2, subtitle_animation='none',
            subtitle_context_lines=0, subtitle_next_lines=0, fill_color='#00000000',
        )))
        # Exercise serialization into the independent Qt renderer, including
        # custom handles and nested properties, on opaque and alpha bands.
        for item in self.scene.items():
            if not isinstance(item, SourceItem):
                continue
            source = item.source
            source.shadow.enabled = True
            endpoints = {"width": (source.width, source.width * .7),
                         "border_radius": (0, 20), "shadow.offset_x": (-3, 8),
                         "shadow.opacity": (.15, .8)}
            if source.source_type is SourceType.TEXT:
                endpoints["font_size"] = (13, 26)
            else:
                endpoints["outline_width"] = (0, 6)
            source.keyframes.global_curves = {
                name: [Keyframe(0, start, "bezier", (.2, -.4, .7, 1.5)), Keyframe(.25, end)]
                for name, (start, end) in endpoints.items()
            }
        # Prepare invariant/crop decisions after the animated project exists,
        # as ExportSession does before it starts either rendering path.
        self.capturer = ExportCanvasCapturer(
            self.scene, [self.track], 6, set(), [(None, 0), (1, None)],
            self.stage, lambda: None, lambda *_: None,
            retain_static_frames=False, output_fps=24,
        )
        for key in ('base', 'layer:0'):
            with self.subTest(key=key), TemporaryDirectory() as root:
                self.captured.clear()
                for index in range(6):
                    self.capturer.capture_stream(self.sample(index), key)
                image_format = (QImage.Format.Format_RGB32 if key == 'base'
                                else QImage.Format.Format_RGBA8888)
                expected_frames = []
                for image in self.captured:
                    prepared = image.convertToFormat(image_format)
                    expected_frames.append(bytes(prepared.constBits()))
                expected = b''.join(expected_frames)
                stream = self.stream(root, key)
                reader = None
                try:
                    stream.submit_sample(self.sample())
                    reader = subprocess.Popen([
                        os.environ['PLAYLIST_CANVAS_TEST_FFMPEG'], '-v', 'error',
                        *stream.input_arguments(), '-frames:v', '6', '-an',
                        '-c:v', 'copy', '-f', 'rawvideo', 'pipe:1',
                    ], stdout=subprocess.PIPE, stderr=subprocess.PIPE, **hidden_process_kwargs())
                    for index in range(1, 6):
                        stream.submit_sample(self.sample(index))
                    result = stream.finish()
                    actual, error = reader.communicate(timeout=15)
                    self.assertEqual(reader.returncode, 0, error)
                    self.assertEqual(result.frame_count, 6)
                    self.assertAlmostEqual(result.duration_seconds, .25)
                    self.assertEqual(actual, expected)
                    self.assertFalse(stream._process.is_alive())
                finally:
                    stream.cancel()
                    if reader is not None:
                        if reader.poll() is None:
                            reader.kill()
                        reader.communicate()


    @unittest.skipUnless(os.environ.get('PLAYLIST_CANVAS_TEST_FFMPEG') and piped_export_supported(),
                         'Real FFmpeg pipe test is opt-in')
    def test_parallel_lyric_session_matches_serial_final_mp4(self):
        """Exercise actual session scheduling, spawned bands and the final MP4."""
        self._assert_lyric_session_mp4_parity(reduced_overlay=False)

    @unittest.skipUnless(os.environ.get('PLAYLIST_CANVAS_TEST_FFMPEG') and piped_export_supported(),
                         'Real FFmpeg pipe test is opt-in')
    def test_low_rate_overlay_session_matches_full_rate_lyric_mp4(self):
        """A proven 12-FPS overlay must retain 60-FPS output picture ownership."""
        self._assert_lyric_session_mp4_parity(reduced_overlay=True)

    @unittest.skipUnless(os.environ.get('PLAYLIST_CANVAS_TEST_FFMPEG') and piped_export_supported(),
                         'Real FFmpeg pipe test is opt-in')
    def test_rust_bgr24_parallel_lyric_session_matches_bgr0_mp4(self):
        """Exercise the opaque native transport with live RGBA lyric/12-FPS bands."""
        import importlib.util
        from app.renderer.native_export import RUST_BGR24_PIPE_ENV, native_bgr24_packer

        if importlib.util.find_spec("music_motion_native") is None:
            self.skipTest("Optional Rust extension not installed")
        with patch.dict(os.environ, {RUST_BGR24_PIPE_ENV: "1"}):
            packer = native_bgr24_packer()
            self.assertIsNotNone(packer, "Installed Rust packer did not activate")
            # Test the real extension directly on a multi-row, non-grey RGB32
            # buffer with distinct channel values and ignored fourth bytes.
            pixels = bytes((3, 51, 231, 255, 19, 77, 9, 0,
                            213, 7, 88, 127, 5, 201, 43, 255))
            self.assertEqual(packer(memoryview(pixels), 2, 2),
                             bytes((3, 51, 231, 19, 77, 9, 213, 7, 88, 5, 201, 43)))
        self._assert_lyric_session_mp4_parity(reduced_overlay=True, native_transport=True)

    @unittest.skipUnless(os.environ.get('PLAYLIST_CANVAS_TEST_FFMPEG') and piped_export_supported(),
                         'Real FFmpeg pipe test is opt-in')
    def test_imported_ttml_gap_and_short_final_words_match_parallel_mp4(self):
        """Exercise a real imported word-timed cue after a long empty interval."""
        self._assert_lyric_session_mp4_parity(reduced_overlay=False, imported_gap=True)

    @unittest.skipUnless(os.environ.get('PLAYLIST_CANVAS_TEST_FFMPEG') and piped_export_supported(),
                         'Real FFmpeg pipe test is opt-in')
    def test_gapless_lyric_handoff_matches_serial_final_mp4(self):
        """Audio-derived track boundary interrupts a still-moving final lyric."""
        self._assert_lyric_session_mp4_parity(
            reduced_overlay=False, imported_gap=True, gapless=True,
        )

    @unittest.skipUnless(os.environ.get('PLAYLIST_CANVAS_TEST_FFMPEG') and piped_export_supported(),
                         'Real FFmpeg pipe test is opt-in')
    def test_crossfade_lyric_handoff_matches_serial_final_mp4(self):
        """Use the resolved mix midpoint, not the incoming audio start, for Canvas."""
        self._assert_lyric_session_mp4_parity(
            reduced_overlay=False, imported_gap=True, crossfade=True,
        )

    @unittest.skipUnless(os.environ.get('PLAYLIST_CANVAS_TEST_FFMPEG') and piped_export_supported(),
                         'Real FFmpeg pipe test is opt-in')
    def test_automix_tempo_lyric_handoff_matches_serial_final_mp4(self):
        """Deterministic AutoMix plan, actual audio processing and final MP4."""
        self._assert_lyric_session_mp4_parity(
            reduced_overlay=False, imported_gap=True, automix=True,
        )

    @unittest.skipUnless(os.environ.get('PLAYLIST_CANVAS_TEST_FFMPEG') and piped_export_supported(),
                         'Real FFmpeg pipe test is opt-in')
    def test_automix_ramped_lyric_tail_matches_serial_final_mp4(self):
        """Real ramped outgoing audio, final imported TTML and live Canvas."""
        self._assert_lyric_session_mp4_parity(
            reduced_overlay=False, imported_gap=True, automix=True, ramped=True,
        )

    def _assert_lyric_session_mp4_parity(
        self, *, reduced_overlay, native_transport=False, imported_gap=False,
        gapless=False, crossfade=False, automix=False, ramped=False,
    ):
        import wave
        from hashlib import sha256
        import numpy as np
        from app.preview import export_session as session_module
        from app.preview.export_plan import ExportPlan
        from app.preview.export_session import ExportSession, PngStaging
        from app.renderer.export_timeline import ExportTimelinePlanner
        from app.renderer.ffmpeg_renderer import (
            FFmpegRenderer, PipedStaticOverlayLayer, PipedVideoInput, RenderSettings,
        )
        from app.services.export_validation_service import validate_export_output

        executable = Path(os.environ["PLAYLIST_CANVAS_TEST_FFMPEG"])
        self.assertTrue(executable.is_file())
        self.assertLessEqual(sum((gapless, crossfade, automix)), 1)
        mixed = crossfade or automix
        multi_track = gapless or mixed
        fps, width, height = 60, 192, 108
        self.assertFalse(ramped and not automix)
        # Two equal source slices of 1.2075s at 1.05x and 1.15x
        # take 1.15s and 1.05s on screen. The 1.44s tail at
        # 1.2x takes 1.2s, so 5.855s source maps to 5.4s.
        split = 5.855 if ramped else 5.5
        outgoing_duration = 5.4 if ramped else split
        incoming_rate = 1.2 if automix and not ramped else 1.0
        incoming_duration = 1.5*incoming_rate
        source_duration = split+incoming_duration if multi_track else 6.0
        overlap = .2 if mixed else 0.0
        duration = outgoing_duration+1.5-overlap if multi_track else source_duration
        audio_start = outgoing_duration-overlap
        boundary = outgoing_duration-overlap/2

        def ramp_timeline(local):
            if local <= 2:
                return local
            if local <= 3.2075:
                return 2+(local-2)/1.05
            if local <= 4.415:
                return 3.15+(local-3.2075)/1.15
            return 4.2+(local-4.415)/1.2

        def ramp_source(seconds):
            if seconds <= 2:
                return seconds
            if seconds <= 3.15:
                return 2+(seconds-2)*1.05
            if seconds <= 4.2:
                return 3.2075+(seconds-3.15)*1.15
            return 4.415+(seconds-4.2)*1.2
        if multi_track:
            self.assertTrue(imported_gap)
            self.assertFalse(reduced_overlay or native_transport)
        settings = RenderSettings(fps=fps, output_width=width, output_height=height)
        bands = ([(None, 0), (1, 1), (2, None)] if reduced_overlay
                 else [(None, 0), (1, None)])
        # Keep the lyric band at full rate. Only the separate progress overlay
        # gets a uniform held-picture schedule: 72 pictures, five repeats each.
        if native_transport:
            self.assertTrue(reduced_overlay)
            routes = (("bgr0", True, True, False), ("rust-bgr24", True, True, True))
        elif reduced_overlay:
            routes = (("full-rate", True, False, False), ("reduced-rate", True, True, False))
        else:
            routes = (("serial", False, False, False), ("parallel", True, False, False))
        markers = ((.4, .6), (5.2, 5.3), (5.6, 5.8)) if multi_track else ((.4, .6), (5.2, 5.3))
        source_markers = (*markers[:-1], tuple(
            split+(seconds-audio_start)*incoming_rate if multi_track else seconds
            for seconds in markers[-1]
        ))
        if ramped:
            # Independent source markers in the unmodified, ramp and final
            # constant-rate spans, plus a marker in the incoming track.
            source_markers = ((.4, .6), (3.5, 3.7), (5.2, 5.3),
                              (split+.3, split+.5))
            markers = tuple(tuple(ramp_timeline(s) for s in pair)
                            for pair in source_markers[:-1]) + ((5.5, 5.7),)
        rate = 48000

        def unexpected_staging(*_args):
            self.fail("Every animated band must be a live pipe")

        outputs = []
        prepared_reference = None
        incoming_id = None
        preparation_digests = []

        def decode_audio(path):
            return subprocess.run([
                str(executable), "-v", "error", "-i", str(path),
                "-map", "0:a:0", "-ac", "1", "-ar", str(rate),
                "-f", "f32le", "pipe:1",
            ], capture_output=True, check=True, timeout=30,
                **hidden_process_kwargs()).stdout

        def verify_audio(audio):
            samples = np.frombuffer(audio, dtype="<f4")
            self.assertTrue(np.isfinite(samples).all())
            self.assertLessEqual(abs(len(samples) - round(duration*rate)), 2048)
            block = rate // 100
            rms = np.sqrt(np.mean(
                samples[:len(samples)//block*block].reshape(-1, block)**2, axis=1))
            active = np.flatnonzero(rms > .08)
            groups = np.split(active, np.flatnonzero(np.diff(active) > 1) + 1)
            self.assertEqual(len(groups), len(markers))
            for group, (first, last) in zip(groups, markers, strict=True):
                self.assertGreater(len(group), 0)
                self.assertAlmostEqual(group[0] / 100, first, delta=.03)
                self.assertAlmostEqual((group[-1] + 1) / 100, last, delta=.03)

        with TemporaryDirectory(prefix="parallel-lyric-session-") as folder:
            root = Path(folder)
            audio_path = root / "markers.wav"
            pcm = np.zeros(round(rate * source_duration), dtype="<i2")
            for start, stop in source_markers:
                first, last = round(start * rate), round(stop * rate)
                t = np.arange(last - first, dtype=np.float64) / rate
                pcm[first:last] = np.round(12000 * np.sin(2 * np.pi * 1000 * t)).astype("<i2")
            def write_audio(path, samples):
                with wave.open(str(path), "wb") as audio:
                    audio.setnchannels(1)
                    audio.setsampwidth(2)
                    audio.setframerate(rate)
                    audio.writeframes(samples.tobytes())

            if multi_track:
                cut = round(split*rate)
                incoming_path = root / "incoming.wav"
                write_audio(audio_path, pcm[:cut])
                write_audio(incoming_path, pcm[cut:])
            else:
                write_audio(audio_path, pcm)

            if imported_gap:
                from app.services.lyrics_service import LyricsService
                from app.preview.frame_state import resolve_lyrics_cue_state
                # Deliberately synthetic Apple-style TTML, never the user's
                # actual lyrics or project. Times are absolute in this profile.
                lyric_path = root / "gap.ttml"
                lyric_path.write_text(
                    '<tt xmlns="http://www.w3.org/ns/ttml" '
                    'xmlns:i="http://itunes.apple.com/lyric-ttml-extensions" i:timing="Word">'
                    '<body><div><p begin="0.2s" end="1.4s">'
                    '<span begin="0.2s" end="1.4s">처음</span></p>'
                    '<p begin="1.4s" end="2.0s">'
                    '<span begin="1.4s" end="2.0s">다시</span></p>'
                    '<p begin="5.2s" end="5.3s">'
                    '<span begin="5.2s" end="5.23s">마지막</span> '
                    '<span begin="5.23s" end="5.26s">한</span> '
                    '<span begin="5.26s" end="5.3s">줄</span></p>'
                    '</div></body></tt>', encoding="utf-8",
                )
                imported = LyricsService.load(lyric_path)
                self.assertEqual([(cue["start"], cue["end"]) for cue in imported],
                                 [(.2, 1.4), (1.4, 2.0), (5.2, 5.3)])
                self.assertEqual(imported[-1]["text"], "마지막 한 줄")
                self.assertEqual(
                    [(word["start"], word["end"], word["offset"]) for word in imported[-1]["words"]],
                    [(5.2, 5.23, 0), (5.23, 5.26, 4), (5.26, 5.3, 6)],
                )
                fixture_track = PlaylistTrack(str(audio_path), "Imported timing markers",
                    duration_seconds=duration, lyrics_path=str(lyric_path), lyrics=imported)
                restored = PlaylistTrack.from_dict(fixture_track.to_dict())
                self.assertEqual(restored.lyrics, imported)

                def state(seconds):
                    return resolve_lyrics_cue_state(
                        restored, seconds, 0, 0, "cascade", .6, whole_lines=True,
                    )

                self.assertEqual(state(4.0).active_cue_indices, ())
                self.assertEqual(state(4.0).held_cue_indices, (1,))
                self.assertEqual(state(5.199).held_cue_indices, (1,))
                self.assertEqual(state(5.2).active_cue_indices, (2,))
                self.assertEqual(state(5.25).active_cue_indices, (2,))
                self.assertEqual(state(5.301).held_cue_indices, (2,))
                # Resolve the same active state before and after a reverse seek.
                active_state = state(5.25)
                state(5.8)
                state(4.0)
                self.assertEqual(state(5.25), active_state)
            for route, parallel, low_rate, rust_bgr24 in routes:
                with self.subTest(route=route):
                    scene = CanvasScene()
                    scene.set_artboard_size(width, height)
                    sources = [
                        Source(SourceType.PROGRESS_BAR, "Moving base", x=8, y=92,
                               width=176, height=8, z_index=0),
                        Source(SourceType.LYRICS, "TTML alpha band", x=8, y=4,
                               width=176, height=84, font_size=18, z_index=1,
                               subtitle_animation="cascade",
                               subtitle_animation_duration=.6,
                               subtitle_flow_direction="up",
                               subtitle_context_lines=1, subtitle_next_lines=1,
                               subtitle_intro_enabled=False,
                               subtitle_intro_midtrack=False,
                               subtitle_karaoke_enabled=True),
                    ]
                    if native_transport:
                        # Exercise distinct B/G/R channels throughout the
                        # opaque band, not only a grey/black background.
                        sources[0].fill_color = "#D35A19"
                        sources[0].progress_track_color = "#194CB3"
                    if reduced_overlay:
                        sources.append(Source(
                            SourceType.PROGRESS_BAR, "Uniform low-rate overlay",
                            x=8, y=102, width=176, height=4, z_index=2,
                        ))
                    for source in sources:
                        scene.addItem(SourceItem(source))
                    lyrics = [
                        {"start": start, "end": end, "text": label, "format": "ttml",
                         "words": [{"start": start, "end": end, "text": label, "offset": 0}]}
                        for start, end, label in ((.2, 1.5, "First"),
                                                  (1.5, 5.2, "Repeat"),
                                                  (5.2, 5.3, "Final"))
                    ]
                    if imported_gap:
                        track = PlaylistTrack.from_dict(restored.to_dict())
                        before_track = track.to_dict()
                        # Both word and scroll clocks are checked independently
                        # of the renderer and the FFmpeg frame hashes.
                        from app.preview.frame_state import resolve_lyrics_word_reveal
                        source = sources[1]
                        reveals = [resolve_lyrics_word_reveal(
                            track, source, seconds, state(seconds), None,
                        ) for seconds in (5.215, 5.245, 5.28)]
                        self.assertEqual([len(value) for value in reveals], [1, 1, 1])
                        self.assertTrue(0 < reveals[0][0] < reveals[1][0] < reveals[2][0])
                    else:
                        track = PlaylistTrack(str(audio_path), "Timing markers",
                                              duration_seconds=duration, lyrics=lyrics)
                    directory = root / route
                    directory.mkdir()
                    renderer = FFmpegRenderer(executable)
                    cancel = threading.Event()
                    tracks = [track]
                    compiled = prepared = None
                    if multi_track:
                        # Gapless deliberately has stale metadata; fixed crossfade
                        # uses the actual authored lengths for its overlap plan.
                        track.duration_seconds = split + (.03 if gapless else 0.0)
                        incoming = PlaylistTrack(str(incoming_path), "Incoming",
                            duration_seconds=source_duration-split+(.03 if gapless else 0.0), lyrics=[
                                {"start": 0.0, "end": .9, "text": "Incoming",
                                 "format": "ttml", "words": [
                                     {"start": 0.0, "end": .9, "text": "Incoming", "offset": 0},
                                 ]},
                            ])
                        if ramped:
                            # Both preparations and both Canvas routes must
                            # describe the same immutable track identities.
                            if incoming_id is None:
                                incoming_id = incoming.id
                            else:
                                incoming.id = incoming_id
                        tracks.append(incoming)
                        before_track = track.to_dict()
                        before_incoming = incoming.to_dict()
                        audio_work = directory / "prepared"
                        audio_work.mkdir()
                        resolved = []
                        if automix:
                            from app.timeline.render_plan import (
                                AudioRenderClip, AudioRenderPlan, AudioRenderTransition,
                                CompiledRenderPlan, TempoRamp, TransitionDsp, build_presentation_and_metadata,
                            )
                            from app.timeline.models import TransitionType
                            from app.automix.analysis.service import AnalysisBatchResult

                            # Control only analysis and plan selection; exercise
                            # real AutoMix render_parts, finish_parts, loudness,
                            # audio encoding, resolved-plan callback and mux.
                            clips = (
                                AudioRenderClip("out", track.id, 0.0, 0.0, split,
                                                tempo_ramp=TempoRamp(2, 4.415, 1.2, steps=2)
                                                if ramped else None),
                                AudioRenderClip("in", incoming.id, audio_start, 0.0,
                                                incoming_duration, playback_rate=incoming_rate),
                            )
                            transition = AudioRenderTransition(
                                "out", "in", audio_start, overlap, TransitionType.EQUAL_POWER,
                                TransitionDsp.SHORT_FADE,
                            )
                            presentation, metadata, planned_duration = build_presentation_and_metadata(clips)
                            selected = CompiledRenderPlan(
                                AudioRenderPlan(clips, (transition,)),
                                presentation, metadata, planned_duration,
                            )
                            with (
                                patch("app.automix.analysis.registry.create_analysis_provider"),
                                patch("app.automix.workflow.AutoMixWorkflow.analyze",
                                      return_value=AnalysisBatchResult(analyses={}, failures={})),
                                patch("app.automix.structure.sonara.sonara_available", return_value=False),
                                patch("app.automix.planner.compile_automix", return_value=selected) as compiler,
                            ):
                                prepared = renderer.prepare_playlist_audio(
                                    tracks, audio_work, settings, transition_mode="automix",
                                    crossfade_seconds=overlap, cancel_event=cancel,
                                    plan_callback=resolved.append,
                                )
                                compiler.assert_called_once()
                        else:
                            prepared = renderer.prepare_playlist_audio(
                                tracks, audio_work, settings,
                                transition_mode="crossfade" if crossfade else "none",
                                crossfade_seconds=overlap,
                                cancel_event=cancel, plan_callback=resolved.append,
                            )
                        self.assertEqual(len(resolved), 1)
                        compiled = resolved[0]
                        self.assertAlmostEqual(compiled.duration_seconds, duration, places=9)
                        self.assertAlmostEqual(compiled.audio.clips[1].timeline_start, audio_start, places=9)
                        self.assertAlmostEqual(compiled.presentation.windows[1].timeline_start,
                                               audio_start, places=9)
                        if mixed:
                            from app.timeline.render_plan import visual_segments
                            self.assertEqual(len(compiled.audio.transitions), 1)
                            transition = compiled.audio.transitions[0]
                            self.assertAlmostEqual(transition.timeline_start, audio_start, places=9)
                            self.assertAlmostEqual(transition.duration, overlap, places=9)
                            segments = visual_segments(compiled)
                            self.assertEqual([segment.track_id for segment in segments],
                                             [track.id, incoming.id])
                            self.assertAlmostEqual(segments[0].end, boundary, places=9)
                            self.assertAlmostEqual(segments[1].start, boundary, places=9)
                            self.assertTrue(segments[0].mixed_out and segments[1].mixed_in)
                            self.assertAlmostEqual(segments[1].mix_in_seconds, overlap/2, places=9)
                            self.assertEqual(compiled.presentation.track_at(audio_start+.001), incoming.id)
                            self.assertAlmostEqual(compiled.presentation.local_time(boundary),
                                                   overlap/2*incoming_rate)
                            self.assertAlmostEqual(compiled.audio.clips[1].playback_rate, incoming_rate)
                            if automix:
                                self.assertEqual(transition.dsp, TransitionDsp.SHORT_FADE)
                                self.assertEqual(compiled.audio.clips, selected.audio.clips)
                                if ramped:
                                    self.assertIsNotNone(compiled.audio.clips[0].tempo_ramp)
                                    self.assertAlmostEqual(compiled.audio.clips[0].timeline_end,
                                                           outgoing_duration, places=9)
                                    self.assertAlmostEqual(
                                        compiled.presentation.windows[0].source_at(boundary),
                                        ramp_source(boundary), places=9)
                                    # Test both independent actual preparations
                                    # for sample length and absolute marker
                                    # timing. A fresh stretcher/normalization/
                                    # AAC run is NOT the variable under test
                                    # in a Canvas transport A/B comparison.
                                    independent_audio = decode_audio(prepared)
                                    verify_audio(independent_audio)
                                    preparation_digests.append(sha256(independent_audio).hexdigest())
                                    if prepared_reference is None:
                                        prepared_reference = (
                                            prepared, compiled, sha256(prepared.read_bytes()).digest(),
                                        )
                                    else:
                                        reference_path, reference_plan, reference_digest = prepared_reference
                                        self.assertEqual(compiled, reference_plan)
                                        self.assertEqual(sha256(reference_path.read_bytes()).digest(),
                                                         reference_digest)
                                        self.assertNotEqual(prepared, reference_path)
                                        # Keep exact decoded PCM parity: both
                                        # real muxes receive the same prepared
                                        # AAC and the same resolved plan.
                                        prepared, compiled = reference_path, reference_plan
                        else:
                            self.assertEqual(compiled.presentation.track_at(boundary-1/fps), track.id)
                            self.assertEqual(compiled.presentation.track_at(boundary), incoming.id)
                            self.assertAlmostEqual(compiled.presentation.local_time(boundary), 0.0)
                    schedules = ExportTimelinePlanner.build_by_z_band(
                        tracks, sources, set(), bands, fps, compiled, lazy=True,
                    )
                    if multi_track:
                        from app.renderer.cfr_sample_pruning import iter_cfr_emitting_samples
                        # Require actual CFR ownership in both independently
                        # scheduled bands at the resolved visual boundary.
                        for key, schedule in schedules.items():
                            owners = []
                            final_cue_frames = 0
                            for sample in iter_cfr_emitting_samples(schedule, fps):
                                repeats = sample.cfr_target_frame_count-len(owners)
                                if ramped and sample.track.id == track.id:
                                    self.assertAlmostEqual(sample.elapsed_seconds,
                                                           ramp_source(sample.timeline_seconds), places=8)
                                    if 5.2 <= sample.elapsed_seconds < 5.3:
                                        final_cue_frames += repeats
                                owners.extend([sample.track.id] *
                                              (sample.cfr_target_frame_count-len(owners)))
                                if mixed:
                                    self.assertIsNotNone(sample.junction)
                                    if sample.track.id == incoming.id:
                                        self.assertGreaterEqual(sample.elapsed_seconds,
                                                                overlap/2*incoming_rate-1e-9)
                                        self.assertAlmostEqual(
                                            sample.timeline_seconds-sample.elapsed_seconds/incoming_rate,
                                            audio_start, places=9)
                            self.assertEqual(owners, [track.id]*round(boundary*fps)
                                + [incoming.id]*round((duration-boundary)*fps), key)
                            if ramped and key == "layer:0":
                                self.assertGreaterEqual(final_cue_frames, 3)
                    if reduced_overlay:
                        from app.renderer.cfr_sample_pruning import uniform_cfr_frame_step
                        # Inject an explicitly uniform source schedule, not a
                        # mocked transport decision. ExportSession must still
                        # prove cadence after its real state coalescer.
                        overlay_samples = [
                            ExportFrameSample(track, 1, 0.0, 1/12, i/12, i/12)
                            for i in range(round(duration * 12))
                        ]
                        self.assertEqual(uniform_cfr_frame_step(overlay_samples, fps), 5)
                        schedules["layer:1"] = overlay_samples
                    plan = ExportPlan(
                        bands, set(), False, True, schedules,
                        fps, duration, use_piped_visuals=True, compiled_plan=compiled,
                    )
                    output = directory / "lyrics.mp4"
                    errors = []
                    workers = []
                    drained = {}
                    started = []
                    encoder = None

                    class RecordingStream(CanvasProcessStream):
                        def __init__(self, *args, **kwargs):
                            super().__init__(*args, **kwargs)
                            workers.append(self)

                        def finish(self):
                            result = super().finish()
                            drained[self.stream_key] = result
                            return result

                    def start(artifacts):
                        nonlocal encoder
                        self.assertIsInstance(artifacts.frames, PipedVideoInput)
                        self.assertEqual(len(artifacts.static_layers), len(bands)-1)
                        self.assertEqual(artifacts.frames.fps, fps)
                        base_args = artifacts.frames.input_arguments
                        self.assertEqual(base_args[base_args.index("-pix_fmt") + 1],
                                         "bgr24" if rust_bgr24 else "bgr0")
                        for index, layer in enumerate(artifacts.static_layers):
                            self.assertIsInstance(layer, PipedStaticOverlayLayer)
                            self.assertEqual(layer.video.fps, 12 if low_rate and index == 1 else fps)
                            layer_args = layer.video.input_arguments
                            self.assertEqual(layer_args[layer_args.index("-pix_fmt") + 1], "rgba")
                        started.append(artifacts)

                        def render():
                            try:
                                renderer.render(
                                    artifacts.frames, tracks, output, settings,
                                    static_layers=artifacts.static_layers,
                                    cancel_event=cancel, compiled_plan=compiled,
                                    prepared_audio_path=prepared,
                                )
                            except BaseException as error:
                                errors.append(error)
                                cancel.set()

                        encoder = threading.Thread(target=render, daemon=True)
                        encoder.start()

                    session = ExportSession(
                        scene=scene, renderer=renderer, plan=plan,
                        render_settings=settings, active_tracks=tracks,
                        stream_root=directory, preparation_cancel=cancel, korean=False,
                        staging=PngStaging(unexpected_staging, unexpected_staging,
                                           unexpected_staging, lambda: None, lambda: 0, 2),
                        layer_worker_count=lambda _: 2, report_progress=lambda *_: None,
                        pump_ui=self.application.processEvents,
                    )
                    # Force only the CPU-count eligibility input, not the
                    # actual worker selection. Serial is the comparison route.
                    selector = (parallel_canvas_supported if parallel else lambda *_: False)
                    watchdog = threading.Timer(90, cancel.set)
                    watchdog.daemon = True
                    watchdog.start()
                    try:
                        with (
                            patch.object(session_module, "CanvasProcessStream", RecordingStream),
                            patch.object(session_module, "parallel_canvas_supported", selector),
                            patch("app.preview.canvas_process_stream.os.cpu_count", return_value=8),
                            patch.dict(os.environ, {
                                "PLAYLIST_CANVAS_DISABLE_CFR_SAMPLE_PRUNING": "0",
                                "PLAYLIST_CANVAS_ENABLE_LOW_FPS_OVERLAY_PIPE": "1" if low_rate else "0",
                                "PLAYLIST_CANVAS_DISABLE_LOW_FPS_OVERLAY_PIPE": "0" if low_rate else "1",
                                "PLAYLIST_CANVAS_RUST_BGR24_PIPE": "1" if rust_bgr24 else "0",
                            }),
                        ):
                            artifacts = session.run_piped(
                                start, lambda: repr(errors[0]) if errors else None,
                            )
                            self.assertIsNotNone(artifacts)
                            self.assertEqual(len(started), 1)
                            self.assertIsNotNone(encoder)
                            encoder.join(timeout=45)
                            self.assertFalse(encoder.is_alive(), "Final encoder did not finish")
                            self.assertFalse(errors, repr(errors))
                        self.assertEqual(len(workers), len(bands) if parallel else 0)
                        self.assertTrue(all(not worker._process.is_alive() for worker in workers))
                        if reduced_overlay:
                            self.assertEqual(set(drained), {"base", "layer:0", "layer:1"})
                            self.assertEqual(drained["layer:1"].frame_count,
                                             round(duration * (12 if low_rate else fps)))
                            self.assertAlmostEqual(drained["layer:1"].duration_seconds, duration)
                            if native_transport:
                                self.assertEqual(drained["base"].frame_count, round(duration * fps))
                                self.assertAlmostEqual(drained["base"].duration_seconds, duration)
                            self.assertEqual(
                                {worker.stream_key: worker.pipe_frame_step for worker in workers},
                                {"base": 1, "layer:0": 1, "layer:1": 5 if low_rate else 1},
                            )
                        self.assertEqual(session._pipes, {})
                        if imported_gap:
                            self.assertEqual(track.to_dict(), before_track)
                        if multi_track:
                            self.assertEqual(incoming.to_dict(), before_incoming)
                    finally:
                        watchdog.cancel()
                        cancel.set()
                        session.cancel_streams()
                        if encoder is not None:
                            encoder.join(timeout=5)
                        scene.clear()

                    validation = validate_export_output(
                        output, expected_width=width, expected_height=height,
                        expected_fps=fps, expected_duration_seconds=duration,
                        ffmpeg_executable=executable, require_audio=True,
                    )
                    self.assertTrue(validation.passed, (validation.error, validation.warnings))
                    self.assertEqual(validation.codec, "h264")
                    self.assertEqual(validation.frame_count, round(duration * fps))

                    def decode(*arguments):
                        return subprocess.run([
                            str(executable), "-v", "error", "-i", str(output),
                            *arguments, "pipe:1",
                        ], capture_output=True, check=True, timeout=30,
                           **hidden_process_kwargs()).stdout

                    video = decode("-map", "0:v:0", "-fps_mode", "passthrough",
                                   "-pix_fmt", "rgb24", "-f", "rawvideo")
                    size = width * height * 3
                    self.assertEqual(len(video), size * round(duration * fps))
                    hashes = [sha256(video[i:i+size]).digest()
                              for i in range(0, len(video), size)]
                    # Only the lyric region counts for release motion; the
                    # independently moving progress bar must not satisfy it.
                    pictures = np.frombuffer(video, dtype=np.uint8).reshape(-1, height, width, 3)
                    tail_start = ramp_timeline(5.3)+1/fps if ramped else (5.32 if mixed else 5.35)
                    tail_hashes = {sha256(frame[4:88, 8:184].tobytes()).digest()
                                   for frame in pictures[round(tail_start*fps):
                                                          round((boundary if multi_track else 5.75)*fps)]}
                    self.assertGreater(len(tail_hashes), 2)
                    if imported_gap:
                        # Contrast a settled gap frame with the final cue and
                        # release interval; exclude the moving progress bar.
                        gap = pictures[round(4.0*fps), 4:88, 8:184]
                        active_time = ramp_timeline(5.25) if ramped else 5.25
                        active = pictures[round(active_time*fps), 4:88, 8:184]
                        self.assertFalse(np.array_equal(gap, active))
                    if multi_track:
                        # The outgoing scroll must not persist on the incoming
                        # track. Compare actual pictures on either side of the cut.
                        before_cut = pictures[round(boundary*fps)-1, 4:88, 8:184]
                        after_cut = pictures[round(boundary*fps), 4:88, 8:184]
                        self.assertFalse(np.array_equal(before_cut, after_cut))
                    if native_transport:
                        # The opaque progress band contains non-neutral colors,
                        # so swapping red and blue cannot pass on a grey fixture.
                        base_pixels = pictures[:, 92:100, 8:184].astype(np.int16)
                        self.assertGreater(int(np.max(np.abs(
                            base_pixels[..., 0] - base_pixels[..., 2]))), 30)
                    if reduced_overlay:
                        # The small third band must be visible and change,
                        # rather than silently disappearing in both routes.
                        overlay_hashes = {
                            sha256(frame[102:106, 8:184].tobytes()).digest()
                            for frame in pictures
                        }
                        self.assertGreater(len(overlay_hashes), 2)
                    audio = decode_audio(output)
                    verify_audio(audio)
                    if ramped:
                        reference_path, _, reference_digest = prepared_reference
                        self.assertEqual(prepared, reference_path)
                        self.assertEqual(sha256(reference_path.read_bytes()).digest(), reference_digest)
                    outputs.append((hashes, sha256(audio).digest()))

        self.assertEqual(len(outputs), 2)
        different = [i for i, (serial, parallel) in enumerate(
            zip(outputs[0][0], outputs[1][0], strict=True)) if serial != parallel]
        self.assertFalse(different, f"{routes[1][0]} final MP4 differs at frames {different[:20]}")
        if ramped:
            self.assertEqual(len(preparation_digests), 2)
        self.assertEqual(outputs[0][1], outputs[1][1],
                         f"Final mux PCM differs; independent prepared PCM hashes: {preparation_digests}")


if __name__ == '__main__':
    unittest.main()
