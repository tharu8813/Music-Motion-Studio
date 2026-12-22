"""Parallel Qt Canvas production: worker sizing, exact strided overlays, and
the zero-copy shared-memory handoff to the native transport."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from collections import deque
from dataclasses import replace
import hashlib
import multiprocessing
from multiprocessing import shared_memory
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace as NS
from time import monotonic
import unittest
from unittest.mock import Mock, patch

import numpy as np
from PySide6.QtWidgets import QApplication

from app.preview.native_canvas_layer_packets import NativeCanvasBgraLayer, NativeCanvasFrame
from app.renderer import native_parallel_frames as parallel
from app.renderer.ffmpeg_renderer import VisualizerOverlay
from app.renderer.native_frame_transport import FrameReuseState, frame_chunks
from app.renderer.native_gpu_optimizations import NativeGpuOptimizations
from app.renderer.native_particle_layers import particle_layers
from app.renderer.native_radial_layers import radial_layers
from app.renderer.python_visualizer import PythonVisualizerRenderer


GIB = 1 << 30


class WorkerCountTests(unittest.TestCase):
    def choose(self, requested=-1, **overrides):
        options = dict(total_frames=60 * 60, fps=60, width=1920, height=1080, layer_count=4,
                       cpu_count=20, available_memory=32 * GIB)
        options.update(overrides)
        with patch.dict(os.environ, {parallel._ENVIRONMENT_OVERRIDE: ""}):
            return parallel.choose_canvas_worker_count(requested, **options)

    def test_automatic_leaves_cores_for_sender_receiver_and_system(self):
        self.assertEqual(self.choose(cpu_count=20), parallel._AUTOMATIC_MAX_WORKERS)
        self.assertEqual(self.choose(cpu_count=12), 4)
        self.assertEqual(self.choose(cpu_count=8), 2)
        # Fewer than two workers would only add process overhead.
        self.assertEqual(self.choose(cpu_count=6), 0)

    def test_off_short_exports_and_explicit_counts(self):
        self.assertEqual(self.choose(0), 0)
        self.assertEqual(self.choose(total_frames=60), 0, "short exports stay in-process")
        self.assertEqual(self.choose(3), 3)
        self.assertEqual(self.choose(64), parallel._MAX_WORKERS)
        self.assertEqual(self.choose(1), 0)

    def test_memory_budget_limits_workers(self):
        per_worker = parallel._SLOTS_PER_WORKER * 1920 * 1080 * 4 * 4
        budget = int(3 * per_worker / parallel._MEMORY_FRACTION) + 1
        self.assertEqual(self.choose(available_memory=budget), 3)
        self.assertEqual(self.choose(available_memory=per_worker), 0)

    def test_environment_override_wins_and_invalid_values_are_ignored(self):
        options = dict(total_frames=3600, fps=60, width=640, height=360, layer_count=1,
                       cpu_count=20, available_memory=32 * GIB)
        with patch.dict(os.environ, {parallel._ENVIRONMENT_OVERRIDE: "0"}):
            self.assertEqual(parallel.choose_canvas_worker_count(-1, **options), 0)
        with patch.dict(os.environ, {parallel._ENVIRONMENT_OVERRIDE: "5"}):
            self.assertEqual(parallel.choose_canvas_worker_count(0, **options), 5)
        with patch.dict(os.environ, {parallel._ENVIRONMENT_OVERRIDE: "many"}):
            self.assertEqual(parallel.choose_canvas_worker_count(-1, **options),
                             parallel._AUTOMATIC_MAX_WORKERS)

    def test_automatic_profile_enables_workers_and_early_ack_only(self):
        automatic = NativeGpuOptimizations.for_profile("automatic")
        self.assertEqual((automatic.canvas_workers, automatic.early_packet_ack), (-1, True))
        for profile in ("standard", "accelerated", "cpu_parallel"):
            options = NativeGpuOptimizations.for_profile(profile)
            self.assertEqual((options.canvas_workers, options.early_packet_ack), (0, False))


class ParallelShutdownTests(unittest.TestCase):
    def test_reap_escalates_and_retries_until_child_exit(self):
        process = Mock(pid=123)
        process.is_alive.return_value = True
        process.terminate.side_effect = OSError("terminate denied")

        def kill():
            if process.kill.call_count == 1:
                raise OSError("kill denied")
            if process.kill.call_count == 3:
                process.is_alive.return_value = False

        process.kill.side_effect = kill
        with patch.object(parallel, "sleep") as pause:
            with self.assertLogs(parallel.LOGGER, level="ERROR") as logs:
                parallel._reap_parallel_worker(process)
        process.terminate.assert_called_once()
        self.assertEqual(process.kill.call_count, 3)
        self.assertEqual(process.join.call_count, 3)
        self.assertTrue(all(call.kwargs == {"timeout": 5.0} for call in process.join.call_args_list))
        self.assertEqual(pause.call_count, 2)
        self.assertEqual(len(logs.records), 1)
        self.assertFalse(process.is_alive())

    def test_unstarted_worker_does_not_join_or_terminate(self):
        process = Mock(pid=None)
        parallel._reap_parallel_worker(None)
        parallel._reap_parallel_worker(process)
        process.join.assert_not_called()
        process.terminate.assert_not_called()
        process.kill.assert_not_called()

    def test_close_reaps_all_workers_before_releasing_shared_views(self):
        source = parallel.ParallelProjectFrameSource.__new__(parallel.ParallelProjectFrameSource)
        source._closed = False
        source._next_index, source.total_frames, source.worker_count = 0, 2, 2
        source.cancel_event = None
        source._stop = NS(value=0)
        source._unreleased = deque()
        source._previous, source._retired = [], []
        source._first_frame_at = None
        source._wait_seconds = source._receive_seconds = 0
        source._shared_view_bytes = source._digest_reused_bytes = 0
        source.raster_counters = {}
        memories = [Mock(), Mock()]
        source._workers = [
            parallel._ParentWorker(Mock(pid=i + 1), Mock(), Mock(), {0: memory}, Mock())
            for i, memory in enumerate(memories)
        ]
        for worker in source._workers:
            for channel in (worker.jobs, worker.results, worker.releases):
                channel._thread = None
        order = []

        def reap(process):
            self.assertEqual(source._stop.value, 1)
            self.assertFalse(source._closed)
            self.assertTrue(all(worker.attached for worker in source._workers))
            order.append(("process", process.pid))

        def close_view(memory):
            self.assertEqual(order[:2], [("process", 1), ("process", 2)])
            order.append(("view", memory))

        with patch.object(parallel, "_reap_parallel_worker", side_effect=reap), patch.object(
                parallel, "_close_shared_view", side_effect=close_view):
            source.close()
            source.close()
        self.assertEqual(order, [("process", 1), ("process", 2),
                                 ("view", memories[0]), ("view", memories[1])])
        self.assertTrue(source._closed)
        for worker in source._workers:
            self.assertFalse(worker.attached)
            for channel in (worker.jobs, worker.results, worker.releases):
                channel.close.assert_called_once()
                channel._reader.close.assert_called_once()
                channel._writer.close.assert_called_once()

    def test_unused_queue_closes_both_endpoints(self):
        channel = multiprocessing.get_context("spawn").Queue()
        reader, writer = channel._reader, channel._writer
        try:
            self.assertIsNone(channel._thread)
            parallel._close_parallel_channel(channel)
            self.assertTrue(reader.closed)
            self.assertTrue(writer.closed)
        finally:
            reader.close()
            writer.close()

    def test_queue_feeder_is_joined_before_writer_close(self):
        channel = Mock()
        feeder = channel._thread
        feeder.is_alive.side_effect = [True, False]

        def verify_join(*, timeout):
            self.assertEqual(timeout, 1.0)
            channel._writer.close.assert_not_called()

        feeder.join.side_effect = verify_join
        with self.assertLogs(parallel.LOGGER, level="WARNING") as logs:
            parallel._close_parallel_channel(channel)
        self.assertEqual(feeder.join.call_count, 2)
        channel._writer.close.assert_called_once()
        self.assertEqual(len(logs.records), 1)

    def test_partial_queue_allocation_failure_closes_owned_endpoints(self):
        for fail_at in (2, 3):
            with self.subTest(fail_at=fail_at):
                context = multiprocessing.get_context("spawn")
                created = []

                def allocate():
                    if len(created) + 1 == fail_at:
                        raise OSError("queue allocation denied")
                    queue = context.Queue()
                    created.append(queue)
                    return queue

                fake_context = NS(RawValue=context.RawValue, Queue=allocate)
                with patch.object(parallel.multiprocessing, "get_context", return_value=fake_context):
                    with self.assertRaisesRegex(parallel.ParallelCanvasStartupError, "allocation denied"):
                        parallel.ParallelProjectFrameSource(
                            None, fps=30, scale=1, worker_count=2, total_frames=2,
                            prepared_audio=Path("unused"), ffmpeg="unused",
                            analysis=None, instrumental_by_track={}, track_tempos={},
                            optimizations=None, video_sources={},
                        )
                self.assertEqual(len(created), fail_at - 1)
                self.assertTrue(all(queue._reader.closed and queue._writer.closed for queue in created))


class ParallelReceiveTests(unittest.TestCase):
    def test_partial_result_receive_does_not_block_timeout_or_cancel(self):
        source = parallel.ParallelProjectFrameSource.__new__(parallel.ParallelProjectFrameSource)
        source._first_frame_at = None
        source.startup_timeout = 0.15
        source.cancel_event = Event()
        source._wait_seconds = 0.0
        entered, release = Event(), Event()

        def partial_receive(*, timeout):
            entered.set()
            release.wait()
            raise EOFError("partial result")

        process = Mock()
        process.is_alive.return_value = True
        worker = parallel._ParentWorker(process, NS(get=partial_receive), None, {})
        worker.reader = Thread(target=parallel._read_parallel_results, args=(worker,), daemon=True)
        worker.reader.start()
        try:
            self.assertTrue(entered.wait(2))
            started = monotonic()
            with self.assertRaisesRegex(parallel.ParallelCanvasStartupError, "Timed out"):
                source._receive(worker, 0)
            self.assertLess(monotonic() - started, 2)
            source.cancel_event.set()
            with self.assertRaises(parallel.RenderCancelledError):
                source._receive(worker, 0)
        finally:
            worker.reader_stop.set()
            release.set()
            parallel._join_parallel_reader(worker)

    def test_result_transport_error_preserves_frame_order_and_error_class(self):
        source = parallel.ParallelProjectFrameSource.__new__(parallel.ParallelProjectFrameSource)
        source._first_frame_at = None
        source.startup_timeout = source.frame_timeout = 1.0
        source.cancel_event = Event()
        source._wait_seconds = 0.0
        process = Mock()
        process.is_alive.return_value = False
        frame = ("frame", 0)
        worker = parallel._ParentWorker(
            process, Mock(get=Mock(side_effect=[frame, EOFError("truncated")])), None, {},
        )
        parallel._read_parallel_results(worker)
        self.assertEqual(source._receive(worker, 0), frame)
        source._first_frame_at = monotonic()
        with self.assertRaisesRegex(parallel.RenderError, "result transport failed") as caught:
            source._receive(worker, 1)
        self.assertNotIsInstance(caught.exception, parallel.ParallelCanvasStartupError)


class StridedOverlayTests(unittest.TestCase):
    """Worker k renders frames k, k+K, ...; each must equal the serial frame."""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_particle_layers_with_step_match_every_serial_frame(self):
        overlay = VisualizerOverlay(4, 6, 120, 80, "bars", "#e0603a", kind="particles",
                                    density=40, particle_min_size=2, particle_max_size=8)
        serial = list(particle_layers(overlay, 0, 24, 60, Event()))
        for start, step in ((0, 3), (2, 3), (5, 4)):
            with self.subTest(start=start, step=step):
                strided = list(particle_layers(overlay, start, 24, 60, Event(), step))
                self.assertEqual(strided, serial[start::step])

    def test_radial_layers_with_step_match_every_serial_frame(self):
        overlay = VisualizerOverlay(10, 10, 160, 120, "radial", "#E0603A", bar_count=48,
                                    line_width=4.0, personal_colors=("#F5D0FE", "#1AD6FE"))
        levels = np.tile(np.linspace(0.1, 0.9, 48, dtype=np.float32), (30, 1))
        levels[10:20] *= 0.4
        windows = ((0.0, 0.5), (0.5, 1.0))
        serial = list(radial_layers(overlay, levels, 0, 30, windows, Event(), output_size=(256, 192)))
        for start, step in ((0, 2), (1, 4), (7, 5)):
            with self.subTest(start=start, step=step):
                strided = list(radial_layers(overlay, levels, start, 30, windows, Event(),
                                             output_size=(256, 192), step=step))
                self.assertEqual(strided, serial[start::step])

    def test_python_visualizer_layer_frames_with_step_match_serial_frames(self):
        renderer = PythonVisualizerRenderer(Path("ffmpeg"))
        levels = np.full((40, 24), 0.05, dtype=np.float32)
        levels[8:20, :8] = 0.8
        stereo = (np.linspace(0.1, 0.9, 40, dtype=np.float32),
                  np.linspace(0.9, 0.1, 40, dtype=np.float32))
        windows = ((0.0, 0.8), (0.8, 1.4))
        for kind in ("visualizer", "waveform", "level_meter"):
            overlay = VisualizerOverlay(x=0, y=0, width=96, height=48, style="bars",
                                        color="#FFFFFF", kind=kind)
            serial = [bytes(image.constBits()) for image in renderer._layer_frames(
                overlay, levels, 30, Event(), None, stereo, windows)]
            for start, step in ((0, 3), (4, 3)):
                with self.subTest(kind=kind, start=start, step=step):
                    strided = [bytes(image.constBits()) for image in renderer._layer_frames(
                        overlay, levels, 30, Event(), None, stereo, windows,
                        start_frame=start, frame_step=step)]
                    self.assertEqual(strided, serial[start::step])
        with self.assertRaises(ValueError):
            next(renderer._layer_frames(overlay, levels, 30, Event(), None, stereo, windows,
                                        frame_step=0))


def _layer(key, pixel, width=4, height=4):
    return NativeCanvasBgraLayer(key, width, height, bytes(pixel) * width * height)


class DigestHandoffTests(unittest.TestCase):
    def test_frame_validates_precomputed_digests(self):
        base, top = _layer("base", (1, 2, 3, 255)), _layer("layer:0", (4, 5, 6, 128))
        digest = hashlib.sha256(base.pixels).hexdigest()
        NativeCanvasFrame(4, 4, (base, top), 2, layer_digests=(digest, None))
        for invalid in ((digest,), (digest, "short"), (digest, 7)):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                NativeCanvasFrame(4, 4, (base, top), 2, layer_digests=invalid)

    def test_precomputed_digests_produce_identical_wire_bytes(self):
        frames = [
            (_layer("base", (1, 2, 3, 255)), _layer("layer:0", (4, 5, 6, 128))),
            (_layer("base", (1, 2, 3, 255)), _layer("layer:0", (9, 9, 9, 64))),
            (_layer("base", (7, 7, 7, 255)), _layer("layer:0", (9, 9, 9, 64))),
        ]
        for v3 in (False, True):
            computed_state, precomputed_state, stats = FrameReuseState(), FrameReuseState(), {}
            for index, layers in enumerate(frames):
                with self.subTest(v3=v3, frame=index):
                    plain = NativeCanvasFrame(4, 4, layers, 2)
                    # The parallel source hands over shared-memory views, not bytes.
                    views = tuple(replace(layer, pixels=memoryview(bytearray(layer.pixels)))
                                  for layer in layers)
                    digests = tuple(hashlib.sha256(layer.pixels).hexdigest() for layer in layers)
                    known = NativeCanvasFrame(4, 4, views, 2, layer_digests=digests)
                    expected = b"".join(bytes(chunk) for chunk in frame_chunks(
                        plain, index, reuse_state=computed_state, v3_wire=v3))
                    actual = b"".join(bytes(chunk) for chunk in frame_chunks(
                        known, index, reuse_state=precomputed_state, v3_wire=v3, timings=stats))
                    self.assertEqual(actual, expected)
            self.assertGreater(stats["sha256_precomputed_bytes"], 0)


class SharedSlotLifetimeTests(unittest.TestCase):
    def test_skip_only_resident_immutable_planes_at_same_offset(self):
        slots = [parallel._WorkerSlot() for _ in range(3)]
        for slot in slots:
            self.addCleanup(slot.close)
        token = object()
        pixels = b"abcd"

        def write(slot, planes, capacity=32):
            memory = slot.ensure(capacity)
            layout, writes, offset = {}, [], 0
            for data, identity in planes:
                writes.append(slot.publish(offset, data, identity, layout))
                offset += len(data)
            slot.commit_layout(layout)
            self.assertEqual(bytes(memory.buf[:offset]), b"".join(p[0] for p in planes))
            return writes

        for slot in slots:
            self.assertEqual(write(slot, [(pixels, token)]), [True])
        for slot in slots:
            self.assertEqual(write(slot, [(pixels, token)]), [False])
        slot = slots[0]
        mutable = bytearray(b"xx")
        self.assertEqual(write(slot, [(mutable, None), (pixels, token)]), [True, True])
        mutable[:] = b"yy"
        self.assertEqual(write(slot, [(mutable, None), (pixels, token)]), [True, False])
        self.assertEqual(write(slot, [(pixels, token)]), [True])
        self.assertEqual(write(slot, [(pixels, token)], slot.memory.size + 1), [True])
        self.assertEqual(write(slot, [(b"efgh", object())]), [True])
        self.assertEqual(write(slot, [(pixels, token)]), [True])

    def source(self):
        source = parallel.ParallelProjectFrameSource.__new__(parallel.ParallelProjectFrameSource)
        source._unreleased = deque()
        return source

    def test_slots_return_only_after_the_transport_finished_writing(self):
        source = self.source()
        released = []
        worker = NS(releases=NS(put=released.append))
        for index in range(6):
            source._unreleased.append((index, worker, f"slot-{index}"))
            source._release_written(index)
            # Frames N-1 and N may still be read by the sender threads.
            self.assertEqual(released, [f"slot-{i}" for i in range(index - 1)])

    def test_shared_handles_close_once_views_are_gone(self):
        memory = shared_memory.SharedMemory(create=True, size=4096)
        try:
            view = memory.buf[0:16]
            parallel._close_shared_view(memory)
            self.assertIn(memory, parallel._PENDING_CLOSE)
            view.release()
            other = shared_memory.SharedMemory(create=True, size=4096)
            try:
                parallel._close_shared_view(other)
                self.assertNotIn(memory, parallel._PENDING_CLOSE)
                self.assertNotIn(other, parallel._PENDING_CLOSE)
            finally:
                other.unlink()
        finally:
            memory.unlink()

    def test_layer_metadata_excludes_pixel_owner_and_preserves_premultiplied(self):
        import pickle
        from PySide6.QtGui import QImage

        owner = QImage(4, 4, QImage.Format.Format_ARGB32_Premultiplied)
        owner.fill(0x80402010)
        layer = NativeCanvasBgraLayer(
            "layer:0", 4, 4, owner.constBits(), premultiplied=True, pixel_owner=owner,
        )
        kind, values = parallel._layer_metadata(layer)
        self.assertEqual(kind, "NativeCanvasBgraLayer")
        self.assertNotIn("pixels", values)
        self.assertNotIn("pixel_owner", values)
        self.assertIs(values["premultiplied"], True)
        # Must be picklable across spawned worker processes.
        self.assertEqual(pickle.loads(pickle.dumps((kind, values))), (kind, values))


if __name__ == "__main__":
    unittest.main()
