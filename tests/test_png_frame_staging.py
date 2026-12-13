from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import Mock, patch

from PySide6.QtGui import QColor, QImage

from app.renderer.png_frame_staging import (
    PngFrameStagingPipeline, PngFrameStagingError, PngFrameStagingCancelled,
    PngFrameStagingStartupError,
)
from app.renderer.bounded_pipeline import ExportPipelineCancelledError, ExportPipelineTimeoutError


class PngFrameStagingPipelineTests(unittest.TestCase):
    def test_partial_start_failure_retains_attempted_writers_for_retry(self):
        with patch("app.renderer.png_frame_staging.BoundedExportPipeline") as factory:
            first, second, third = Mock(), Mock(), Mock()
            factory.side_effect = [first, second, third]
            second.start.side_effect = RuntimeError("thread startup failed")
            first.finish.side_effect = [
                ExportPipelineTimeoutError("still alive"),
                ExportPipelineCancelledError("stopped"),
            ]
            second.finish.side_effect = ExportPipelineCancelledError("stopped")
            pipeline = PngFrameStagingPipeline(
                Mock(), cancel_event=threading.Event(), queue_capacity=3,
                worker_count=3, defer_start=True,
            )
            first.start.assert_not_called()
            with self.assertRaisesRegex(PngFrameStagingError, "not been started"):
                pipeline.finish()
            with self.assertRaisesRegex(PngFrameStagingError, "thread startup failed"):
                pipeline.start()
            self.assertEqual(pipeline._pending_shutdown, [first, second])
            third.start.assert_not_called()
            with self.assertRaisesRegex(PngFrameStagingError, "already attempted"):
                pipeline.start()
            with self.assertRaisesRegex(PngFrameStagingError, "shutdown could not be confirmed"):
                pipeline.cancel()
            self.assertEqual(pipeline._pending_shutdown, [first])
            pipeline.cancel()
            self.assertTrue(pipeline._shutdown_complete)
            third.cancel.assert_not_called()
            third.finish.assert_not_called()

    def test_eager_partial_start_failure_reaps_real_started_thread(self):
        real_start = threading.Thread.start
        started = []

        def start(thread):
            if thread.name == "png-frame-writer-2":
                raise RuntimeError("thread startup failed")
            real_start(thread)
            started.append(thread)

        with patch.object(threading.Thread, "start", start):
            with self.assertRaisesRegex(PngFrameStagingError, "thread startup failed"):
                PngFrameStagingPipeline(
                    Mock(), cancel_event=threading.Event(), queue_capacity=2, worker_count=2,
                )
        self.assertEqual(len(started), 1)
        self.assertFalse(started[0].is_alive())

    def test_eager_cleanup_failure_exposes_owned_pipeline(self):
        with patch("app.renderer.png_frame_staging.BoundedExportPipeline") as factory:
            first, second = Mock(), Mock()
            factory.side_effect = [first, second]
            second.start.side_effect = RuntimeError("thread startup failed")
            first.finish.side_effect = [
                ExportPipelineTimeoutError("still alive"),
                ExportPipelineCancelledError("stopped"),
            ]
            with self.assertRaises(PngFrameStagingStartupError) as failure:
                PngFrameStagingPipeline(
                    Mock(), cancel_event=threading.Event(), queue_capacity=2, worker_count=2,
                )
            pipeline = failure.exception.pipeline
            self.assertEqual(pipeline._pending_shutdown, [first])
            pipeline.cancel()
            self.assertTrue(pipeline._shutdown_complete)

    def test_deferred_precancelled_start_never_spawns(self):
        cancel = threading.Event()
        with patch("app.renderer.png_frame_staging.BoundedExportPipeline") as factory:
            pipeline = PngFrameStagingPipeline(
                Mock(), cancel_event=cancel, queue_capacity=1, defer_start=True,
            )
            cancel.set()
            with self.assertRaises(PngFrameStagingCancelled):
                pipeline.start()
            factory.return_value.start.assert_not_called()
            pipeline.cancel()
            factory.return_value.cancel.assert_not_called()
            self.assertTrue(pipeline._shutdown_complete)

    def test_cancel_timeout_retains_only_unconfirmed_writers(self):
        with patch("app.renderer.png_frame_staging.BoundedExportPipeline") as factory:
            first, second = Mock(), Mock()
            factory.side_effect = [first, second]
            first.finish.side_effect = [
                ExportPipelineTimeoutError("still writing"),
                ExportPipelineCancelledError("stopped"),
            ]
            second.finish.side_effect = ExportPipelineCancelledError("stopped")
            shutdown_pump = Mock()
            producer_pump = Mock()
            pipeline = PngFrameStagingPipeline(
                Mock(), cancel_event=threading.Event(), queue_capacity=2, worker_count=2,
                wait_callback=producer_pump, shutdown_wait_callback=shutdown_pump,
            )
            with self.assertRaisesRegex(PngFrameStagingError, "shutdown could not be confirmed"):
                pipeline.cancel()
            self.assertEqual(pipeline._pending_shutdown, [first])
            self.assertFalse(pipeline._shutdown_complete)
            first.finish.assert_called_once_with(timeout_seconds=5.0, wait_callback=shutdown_pump)
            second.finish.assert_called_once_with(timeout_seconds=5.0, wait_callback=shutdown_pump)
            producer_pump.assert_not_called()
            pipeline.cancel()
            self.assertTrue(pipeline._shutdown_complete)
            self.assertEqual(pipeline._pending_shutdown, [])
            second.cancel.assert_called_once()
            second.finish.assert_called_once()
            pipeline.cancel()
            self.assertEqual(first.finish.call_count, 2)

    def test_cancel_during_normal_drain_keeps_pending_writers_for_cleanup(self):
        cancel = threading.Event()
        with patch("app.renderer.png_frame_staging.BoundedExportPipeline") as factory:
            first, second = Mock(), Mock()
            factory.side_effect = [first, second]
            pipeline = PngFrameStagingPipeline(
                Mock(), cancel_event=cancel, queue_capacity=2, worker_count=2,
                wait_callback=cancel.set,
            )
            first.finish.side_effect = lambda *, wait_callback: wait_callback()
            with self.assertRaises(PngFrameStagingCancelled):
                pipeline.finish()
            self.assertEqual(pipeline._pending_shutdown, [first, second])
            self.assertFalse(pipeline._shutdown_complete)
            first.cancel.assert_called_once()
            second.cancel.assert_called_once()
            first.finish.side_effect = ExportPipelineCancelledError("stopped")
            second.finish.side_effect = ExportPipelineCancelledError("stopped")
            pipeline.cancel()
            self.assertTrue(pipeline._shutdown_complete)
            self.assertEqual(pipeline._pending_shutdown, [])

    def test_capture_producer_can_continue_while_png_writer_is_busy(self) -> None:
        writer_started = threading.Event()
        release_writer = threading.Event()
        written: list[tuple[str, int]] = []

        class BlockingWriter:
            def __init__(self, path: str, _format: bytes) -> None:
                self.path = Path(path)

            def setCompression(self, _level: int) -> None:  # noqa: N802
                pass

            def setOptimizedWrite(self, _enabled: bool) -> None:  # noqa: N802
                pass

            def write(self, _image: QImage) -> bool:
                writer_started.set()
                if not release_writer.wait(2.0):
                    return False
                self.path.write_bytes(b"png-test")
                return True

            def errorString(self) -> str:  # noqa: N802
                return "blocked writer failed"

        with TemporaryDirectory(prefix="pvs-png-pipeline-") as raw_directory:
            path = Path(raw_directory) / "frame.png"
            image = QImage(32, 24, QImage.Format.Format_ARGB32)
            image.fill(QColor("#336699"))
            cancel = threading.Event()
            with patch(
                "app.renderer.png_frame_staging.QImageWriter", BlockingWriter,
            ):
                pipeline = PngFrameStagingPipeline(
                    lambda key, _image, size: written.append((key, size)),
                    cancel_event=cancel,
                    queue_capacity=2,
                    worker_count=1,
                )
                pipeline.submit(image, path, "base")
                self.assertTrue(writer_started.wait(1.0))
                # submit() has returned although compression/write is still
                # blocked in the consumer, proving capture and staging overlap.
                self.assertFalse(path.exists())
                release_writer.set()
                pipeline.finish()

            self.assertEqual(path.read_bytes(), b"png-test")
            self.assertEqual(written, [("base", len(b"png-test"))])
            self.assertLessEqual(pipeline.peak_buffered_frames, 2)

    def test_two_writers_compress_independent_frames_in_parallel(self) -> None:
        both_started = threading.Event()
        release_writers = threading.Event()
        active_lock = threading.Lock()
        active_writers = 0

        class ParallelWriter:
            def __init__(self, path: str, _format: bytes) -> None:
                self.path = Path(path)

            def setCompression(self, _level: int) -> None:  # noqa: N802
                pass

            def setOptimizedWrite(self, _enabled: bool) -> None:  # noqa: N802
                pass

            def write(self, _image: QImage) -> bool:
                nonlocal active_writers
                with active_lock:
                    active_writers += 1
                    if active_writers >= 2:
                        both_started.set()
                if not release_writers.wait(2.0):
                    return False
                self.path.write_bytes(b"png-parallel")
                return True

            def errorString(self) -> str:  # noqa: N802
                return "parallel writer failed"

        with TemporaryDirectory(prefix="pvs-png-parallel-") as raw_directory:
            root = Path(raw_directory)
            image = QImage(32, 24, QImage.Format.Format_ARGB32)
            image.fill(QColor("#336699"))
            cancel = threading.Event()
            with patch(
                "app.renderer.png_frame_staging.QImageWriter", ParallelWriter,
            ):
                pipeline = PngFrameStagingPipeline(
                    lambda _key, _image, _size: None,
                    cancel_event=cancel,
                    queue_capacity=2,
                    worker_count=2,
                )
                pipeline.submit(image, root / "frame-1.png", "base")
                pipeline.submit(image, root / "frame-2.png", "layer:0")
                self.assertTrue(both_started.wait(1.0))
                self.assertEqual(pipeline.worker_count, 2)
                release_writers.set()
                pipeline.finish()

            self.assertEqual((root / "frame-1.png").read_bytes(), b"png-parallel")
            self.assertEqual((root / "frame-2.png").read_bytes(), b"png-parallel")
            self.assertLessEqual(pipeline.peak_buffered_frames, 2)


if __name__ == "__main__":
    unittest.main()
