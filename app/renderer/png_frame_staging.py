"""Bounded asynchronous PNG staging for the Canvas export fallback path."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import os
from pathlib import Path
import threading

from PySide6.QtGui import QImage, QImageWriter

from app.renderer.bounded_pipeline import (
    BoundedExportPipeline,
    ExportPipelineCancelledError,
    ExportPipelineError,
    ExportPipelineTimeoutError,
)


class PngFrameStagingError(RuntimeError):
    """Raised when an asynchronously staged PNG cannot be written safely."""


class PngFrameStagingCancelled(PngFrameStagingError):
    """Raised when the producer cancels PNG staging."""


class PngFrameStagingStartupError(PngFrameStagingError):
    """An eager caller must retain this pipeline for a failed cleanup retry."""

    def __init__(self, pipeline: PngFrameStagingPipeline) -> None:
        super().__init__("PNG staging startup failed and shutdown could not be confirmed.")
        self.pipeline = pipeline


@dataclass(frozen=True, slots=True)
class _PngWriteRequest:
    image: QImage
    path: Path
    stream_key: str


class PngFrameStagingPipeline:
    """Overlap Canvas capture with bounded parallel PNG compression and writes."""

    def __init__(
        self,
        on_written: Callable[[str, QImage, int], None],
        *,
        cancel_event: threading.Event,
        wait_callback: Callable[[], None] | None = None,
        shutdown_wait_callback: Callable[[], None] | None = None,
        queue_capacity: int = 3,
        worker_count: int | None = None,
        defer_start: bool = False,
    ) -> None:
        self._on_written = on_written
        self._cancel_event = cancel_event
        self._wait_callback = wait_callback
        self._shutdown_wait_callback = shutdown_wait_callback
        total_capacity = max(1, int(queue_capacity))
        resolved_workers = self._resolve_worker_count(
            total_capacity, worker_count,
        )
        base_capacity, remainder = divmod(total_capacity, resolved_workers)
        self._pipelines = [
            BoundedExportPipeline(
                self._write,
                capacity=base_capacity + (1 if index < remainder else 0),
                name=f"png-frame-writer-{index + 1}",
            )
            for index in range(resolved_workers)
        ]
        self._next_pipeline = 0
        self._peak_buffered_frames = 0
        self._finished = False
        self._shutdown_complete = False
        self._cleanup_in_progress = False
        self._pending_shutdown: list[BoundedExportPipeline[_PngWriteRequest]] = []
        self._start_attempted = False
        self._started = False
        if not defer_start:
            try:
                self.start()
            except Exception:
                try:
                    self.cancel()
                except Exception as cleanup_error:
                    # Standalone callers can recover ownership from the
                    # exception if their eager constructor could not clean up.
                    raise PngFrameStagingStartupError(self) from cleanup_error
                raise

    def start(self) -> None:
        """Start once; the deferred caller owns all attempted writers."""
        if self._start_attempted or self._finished:
            raise PngFrameStagingError("PNG staging startup was already attempted or closed.")
        self._start_attempted = True
        try:
            for pipeline in self._pipelines:
                if self._cancel_event.is_set():
                    raise PngFrameStagingCancelled("PNG frame staging was cancelled.")
                # Register before invoking Thread.start(), which may fail.
                # Never join a later writer that was not even attempted.
                self._pending_shutdown.append(pipeline)
                pipeline.start()
            self._started = True
        except Exception as error:
            self._finished = True
            if isinstance(error, PngFrameStagingError):
                raise
            raise PngFrameStagingError(f"Could not start PNG staging: {error}") from error

    @staticmethod
    def _resolve_worker_count(
        queue_capacity: int, worker_count: int | None,
    ) -> int:
        """Use a small CPU-aware pool without turning export into disk thrash."""
        if worker_count is None:
            cpu_count = os.cpu_count() or 2
            worker_count = 2 if cpu_count >= 4 and queue_capacity >= 2 else 1
        return max(1, min(3, queue_capacity, int(worker_count)))

    @property
    def worker_count(self) -> int:
        return len(self._pipelines)

    @property
    def peak_buffered_frames(self) -> int:
        return self._peak_buffered_frames

    @property
    def pending_frames(self) -> int:
        return sum(pipeline.pending_count for pipeline in self._pipelines)

    def submit(self, image: QImage, path: Path, stream_key: str) -> None:
        if self._finished:
            raise PngFrameStagingError("PNG frame staging has already finished.")
        if not self._started:
            raise PngFrameStagingError("PNG frame staging has not been started.")
        pipeline = self._select_pipeline()
        try:
            pipeline.submit(
                _PngWriteRequest(QImage(image), path, stream_key),
                producer_cancel_event=self._cancel_event,
                producer_wait_callback=self._wait_callback,
            )
            self._peak_buffered_frames = max(
                self._peak_buffered_frames, self.pending_frames,
            )
        except ExportPipelineCancelledError as error:
            self.cancel()
            raise PngFrameStagingCancelled("PNG frame staging was cancelled.") from error
        except ExportPipelineError as error:
            self.cancel()
            raise PngFrameStagingError(str(error)) from error

    def _select_pipeline(self) -> BoundedExportPipeline[_PngWriteRequest]:
        """Prefer the least queued writer while rotating ties across workers."""
        count = len(self._pipelines)
        ranked = [
            (
                pipeline.pending_count,
                (index - self._next_pipeline) % count,
                index,
                pipeline,
            )
            for index, pipeline in enumerate(self._pipelines)
        ]
        _pending, _rotation, index, pipeline = min(
            ranked, key=lambda entry: (entry[0], entry[1]),
        )
        self._next_pipeline = (index + 1) % count
        return pipeline

    def _finish_wait(self) -> None:
        if self._wait_callback is not None:
            self._wait_callback()
        if self._cancel_event.is_set():
            # Leave the normal drain and switch to bounded cancellation.
            raise PngFrameStagingCancelled("PNG frame staging was cancelled.")

    def finish(self) -> None:
        if self._cleanup_in_progress:
            raise PngFrameStagingError("PNG staging cleanup is already in progress.")
        if self._shutdown_complete:
            return
        if self._finished:
            raise PngFrameStagingError("PNG staging requires cleanup before reuse.")
        if not self._started:
            raise PngFrameStagingError("PNG frame staging has not been started.")
        self._finished = True
        self._cleanup_in_progress = True
        try:
            for pipeline in tuple(self._pending_shutdown):
                if self._cancel_event.is_set():
                    raise PngFrameStagingCancelled("PNG frame staging was cancelled.")
                try:
                    pipeline.finish(wait_callback=self._finish_wait)
                except ExportPipelineCancelledError as error:
                    raise PngFrameStagingCancelled("PNG frame staging was cancelled.") from error
                except ExportPipelineError as error:
                    raise PngFrameStagingError(str(error)) from error
                self._pending_shutdown.remove(pipeline)
            self._shutdown_complete = True
        except Exception:
            # Stop all remaining writers promptly. The owner retains this
            # pipeline and invokes bounded cancel even if this drain failed.
            for pending in self._pending_shutdown:
                pending.cancel()
            raise
        finally:
            self._cleanup_in_progress = False

    def cancel(self) -> None:
        if self._shutdown_complete:
            return
        if self._cleanup_in_progress:
            raise PngFrameStagingError("PNG staging cleanup is already in progress.")
        self._finished = True
        self._cleanup_in_progress = True
        failures = []
        try:
            for pipeline in self._pending_shutdown:
                try:
                    pipeline.cancel()
                except Exception as error:
                    failures.append(error)
            for pipeline in tuple(self._pending_shutdown):
                try:
                    pipeline.finish(timeout_seconds=5.0, wait_callback=self._shutdown_wait_callback)
                except ExportPipelineTimeoutError as error:
                    failures.append(error)
                    continue
                except ExportPipelineError:
                    # Cancellation and consumer errors follow a completed join.
                    pass
                except Exception as error:
                    failures.append(error)
                    continue
                self._pending_shutdown.remove(pipeline)
            if failures:
                raise PngFrameStagingError(
                    "PNG writer shutdown could not be confirmed."
                ) from failures[0]
            self._shutdown_complete = True
        finally:
            self._cleanup_in_progress = False

    def _write(self, request: _PngWriteRequest) -> None:
        if self._cancel_event.is_set():
            raise PngFrameStagingCancelled("PNG frame staging was cancelled.")
        writer = QImageWriter(str(request.path), b"png")
        # Low compression keeps pixels lossless while reducing preparation CPU.
        writer.setCompression(1)
        writer.setOptimizedWrite(False)
        if not writer.write(request.image):
            raise PngFrameStagingError(
                f"Could not stage an export frame on disk: {writer.errorString()}"
            )
        try:
            byte_count = request.path.stat().st_size
        except OSError:
            byte_count = 0
        self._on_written(request.stream_key, request.image, byte_count)
