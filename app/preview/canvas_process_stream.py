"""Render independent Canvas bands in their own Qt processes and video pipes."""

from __future__ import annotations

from dataclasses import fields
import multiprocessing
import os
from pathlib import Path
from queue import Empty, Full, Queue
import threading
from time import monotonic

from app.renderer.canvas_pipe import CanvasPipeCancelledError, CanvasPipeError, PipedCanvasStream
from app.renderer.export_timeline import ExportFrameSample
from app.utils.performance import ENABLED as PROFILE_ENABLED


_SAMPLE_FIELDS = tuple(field.name for field in fields(ExportFrameSample) if field.name != 'track')


def _pack_sample(sample: ExportFrameSample | None, track_indexes: dict[int, int]) -> tuple | None:
    """Tracks already belong to the worker configuration, not every frame job."""
    if sample is None:
        return None
    try:
        index = track_indexes[id(sample.track)]
    except KeyError as error:
        raise ValueError('Canvas sample references an unregistered track') from error
    return (index, *(getattr(sample, name) for name in _SAMPLE_FIELDS))


def _unpack_sample(packet: tuple | None, tracks) -> ExportFrameSample | None:
    if packet is None:
        return None
    return ExportFrameSample(tracks[packet[0]], *packet[1:])


def parallel_canvas_supported(capturer, stream_count: int) -> bool:
    from app.canvas.live_canvas import CanvasScene
    from app.canvas.source_item import SourceItem

    if not isinstance(getattr(capturer, 'scene', None), CanvasScene):
        return False
    if not 2 <= stream_count <= min(4, max(1, (os.cpu_count() or 1) // 2)):
        return False
    if capturer.playlist_duration < 5.0:
        return False
    # shortcut: equal-Z or transient Qt poses keep serial capture until pixel equivalence is proven.
    z_values = set()
    for item in capturer.scene.items():
        if not isinstance(item, SourceItem) or not item.isVisible() or not item.source.visible:
            continue
        source = item.source
        if (source.z_index in z_values or item.zValue() != source.z_index
                or item.x() != source.x or item.y() != source.y
                or item.scale() != source.scale or item.rotation() != source.rotation
                or item.opacity() != 1.0 or not item.transform().isIdentity()
                or item.transformOriginPoint().x() != source.width / 2
                or item.transformOriginPoint().y() != source.height / 2):
            return False
        z_values.add(source.z_index)
    return True


class _CanvasStopFlag:
    """One-way cancellation flag that a terminated child cannot lock forever.

    The parent only sets it; the child only polls it. A single shared byte
    suffices, with no cross-process Event condition/semaphore to abandon.
    """

    def __init__(self, context) -> None:
        self._value = context.RawValue('B', 0)

    def set(self) -> None:
        self._value.value = 1

    def is_set(self) -> bool:
        return bool(self._value.value)


def _render_band(jobs, replies, stop, status) -> None:
    """Only this process touches its scene; images go straight to FFmpeg."""
    pipe = None
    application = None
    scene = None
    worker_completed = False
    try:
        # Large analysis arrays use the queue feeder, keeping process.start() off the GUI hot path.
        while not stop.is_set():
            try:
                config = jobs.get(timeout=0.05)
                break
            except Empty:
                continue
        else:
            return
        from PySide6.QtCore import QRectF
        from PySide6.QtGui import QColor
        from PySide6.QtWidgets import QApplication
        from app.canvas.live_canvas import CanvasScene
        from app.canvas.source_item import SourceItem
        from app.models.source import Source
        from app.preview.export_canvas_capture import ExportCanvasCapturer
        from app.renderer.ffmpeg_renderer import RenderFrame
        from app.ui.design_system import apply_studio_style
        from app.utils.font_loader import load_application_font
        from app.utils.performance import set_profile_context

        # Worker files were previously identified only by an unrelated PID.
        # A stable stream key links Canvas scene timings to its FFmpeg input.
        set_profile_context(
            stream_key=config["key"], output_fps=config["fps"],
            pipe_fps=config.get("pipe_fps", config["fps"]),
        )
        application = QApplication([])
        apply_studio_style(application)
        for path in config['fonts']:
            load_application_font(path)
        scene = CanvasScene()
        scene.set_artboard_size(config['rect'][2], config['rect'][3])
        scene.artboard_rect = QRectF(*config['rect'])
        scene.placeholder_labels_korean = config['korean']
        for name, color in config['colors'].items():
            setattr(scene, name, QColor.fromRgba(color))
        # Scene.items() is top-first; restore bottom-first for equal-Z stacking.
        for source in reversed(config['sources']):
            scene.addItem(SourceItem(Source.from_dict(source)))

        def check():
            if stop.is_set():
                raise CanvasPipeCancelledError('Canvas rendering was cancelled.')

        def update_status():
            # Publish independently sampled watchdog hints. Completion and
            # process ownership are still verified by replies and process exit.
            status[:] = (pipe.last_activity, pipe.connected, pipe.reader_closed, pipe.pending_frames)
            check()

        pipe = PipedCanvasStream(
            Path(config['directory']), config['key'],
            config.get('pipe_fps', config['fps']),
            preserve_alpha=config['key'] != 'base', queue_capacity=2,
            producer_cancel_event=stop, producer_wait_callback=update_status,
        )

        current_frame_target: int | None = None

        frame_step = config.get("frame_step", 1)

        def stage(image, duration, _key):
            # The capture timeline remains at output FPS. Only a fully
            # uniform visual band is sent at a lower input FPS. Its exact
            # output-frame target must land on that lower-rate grid.
            pipe_target = current_frame_target
            if pipe_target is not None and frame_step != 1:
                if pipe_target % frame_step:
                    raise CanvasPipeError(
                        "A reduced-rate Canvas sample missed its frame grid."
                    )
                pipe_target //= frame_step
            pipe.submit(image, duration, target_frame_count=pipe_target)
            return RenderFrame(image, duration)

        capturer = ExportCanvasCapturer(
            scene, config['tracks'], config['duration'], config['dynamic'], config['bands'],
            stage, check, lambda *_: None, retain_static_frames=False,
            output_scale=config['scale'], bass_envelopes=config['bass'],
            bass_fps=config['bass_fps'], output_fps=config['fps'],
            instrumental_spans_by_track=config['instrumental'],
            track_tempos=config['tempos'],
            compiled_plan=config.get('compiled_plan'),
            # The worker owns an isolated serialized snapshot. There are no
            # mutable inspector edits while its export frames are rendered.
            frozen_worker_scene=(
                os.environ.get("PLAYLIST_CANVAS_DISABLE_WORKER_LYRIC_CACHE", "")
                .strip().lower() not in {"1", "true", "yes"}
            ),
        )
        ready = False
        while True:
            update_status()
            try:
                sample = _unpack_sample(jobs.get(timeout=0.05), config['tracks'])
            except Empty:
                continue
            if sample is None:
                result = pipe.finish()
                set_profile_context(
                    stream_width=pipe.width,
                    stream_height=pipe.height,
                    submitted_states=pipe.diagnostics()["submitted_states"],
                    written_frames=pipe.frame_count,
                    writer_io=pipe.io_diagnostics(),
                )
                update_status()
                metrics = {name: getattr(capturer, name) for name in (
                    'partial_render_capture_count', 'scene_render_source_pixels',
                    'full_frame_source_pixels', 'skipped_cfr_captures',
                )}
                replies.send(('done', (result, metrics)))
                worker_completed = True
                return
            current_frame_target = sample.cfr_target_frame_count
            capturer.capture_stream(sample, config['key'])
            update_status()
            if not ready:
                replies.send(('ready', (pipe.width, pipe.height, pipe.input_arguments())))
                ready = True
    except BaseException as error:
        replies.send(('error', f'{type(error).__name__}: {error}'))
    finally:
        # This is the only process that sends replies. Publish EOF even if
        # subsequent scene/pipe cleanup takes longer than normal.
        replies.close()
        if pipe is not None:
            pipe.cancel()
        if scene is not None:
            scene.clear()
        # Spawned multiprocessing workers may bypass Python's atexit hooks.
        # Flush opt-in timings explicitly, under their own worker PID filename.
        from app.utils.performance import (
            ENABLED as PROFILE_ENABLED,
            save as save_profile,
            set_profile_context,
        )
        if PROFILE_ENABLED:
            if pipe is not None:
                # A failed FFmpeg input can stall the writer and never reach
                # pipe.finish(). Preserve the partial bytes/call counts so
                # the root cause is visible instead of an empty writer_io.
                set_profile_context(
                    stream_width=pipe.width,
                    stream_height=pipe.height,
                    submitted_states=pipe.diagnostics()["submitted_states"],
                    written_frames=pipe.frame_count,
                    writer_io=pipe.io_diagnostics(),
                    worker_completed=worker_completed,
                )
            save_profile()


def _join_with_shutdown_pump(target, timeout: float, pump) -> None:
    """Wait in short slices, without invoking the producer's pipe watchdog."""
    if pump is None:
        target.join(timeout)
        return
    deadline = monotonic() + timeout
    while target.is_alive():
        remaining = deadline - monotonic()
        if remaining <= 0:
            return
        target.join(min(0.05, remaining))
        if target.is_alive():
            pump()


class CanvasProcessStream:
    """Bounded sample queue to one renderer, with the existing pipe diagnostics."""

    def __init__(self, directory, stream_key, fps, *, capturer,
                 producer_cancel_event, producer_wait_callback,
                 pipe_frame_step: int = 1, defer_start: bool = False,
                 shutdown_wait_callback=None) -> None:
        from app.canvas.source_item import SourceItem
        from app.models.source import SourceType
        from app.services.lyrics_intro_service import instrumental_spans
        from app.utils.font_loader import application_font_paths

        if (pipe_frame_step < 1 or fps % pipe_frame_step != 0
                or (pipe_frame_step > 1 and stream_key == "base")):
            raise ValueError("The Canvas pipe frame step is invalid.")
        self.stream_key = stream_key
        self.pipe_frame_step = pipe_frame_step
        self.pipe_fps = fps // pipe_frame_step
        self.width = self.height = 0
        self._arguments = None
        self._result = None
        self.capture_metrics = {}
        self._cancel = producer_cancel_event
        self._wait_callback = producer_wait_callback
        self._shutdown_wait_callback = shutdown_wait_callback
        self._shutdown_in_progress = False
        self._closed = False
        self._shutdown_started = False
        self._finish_requested = False
        self._eof_requested_at: float | None = None
        self._eof_finished_at: float | None = None
        self._queue_put_wall_seconds = 0.0
        self._queue_full_events = 0
        self._queue_submit_count = 0
        self._start_attempted = False
        scene = capturer.scene
        self._track_indexes = {id(track): index for index, track in enumerate(capturer.tracks)}
        sources = [item.source.to_dict() | {'visible': item.isVisible() and item.source.visible}
                   for item in scene.items() if isinstance(item, SourceItem)]
        config = dict(
            directory=str(directory), key=stream_key, fps=fps,
            pipe_fps=self.pipe_fps, frame_step=pipe_frame_step,
            rect=scene.artboard_rect.getRect(), korean=scene.placeholder_labels_korean,
            colors={name: getattr(scene, name).rgba() for name in (
                'workspace_color', 'artboard_color', 'artboard_border_color',
            )}, fonts=application_font_paths(), sources=sources,
            tracks=capturer.tracks, duration=capturer.playlist_duration,
            compiled_plan=getattr(capturer, 'compiled_plan', None),
            dynamic=capturer.dynamic_source_ids, bands=capturer.z_bands,
            scale=capturer.output_scale, bass=capturer.bass_envelopes, bass_fps=capturer.bass_fps,
            tempos=capturer.track_tempos,
            instrumental=(capturer.instrumental_spans_by_track
                          if capturer.instrumental_spans_by_track is not None else {
                track.id: {item.source.id: instrumental_spans(track, item.source)
                           for item in scene.items() if isinstance(item, SourceItem)
                           and item.source.source_type is SourceType.LYRICS and item.isVisible()}
                for track in capturer.tracks
            }),
        )
        context = multiprocessing.get_context('spawn')
        self._jobs = context.Queue(maxsize=2)
        self._jobs._ignore_epipe = True  # A cancelled reader can close during a queued write.
        # A multiprocessing Queue.get(timeout=...) can still block while
        # reading a partial message. Keep all IPC reads off the GUI thread.
        self._reply_reader, self._reply_writer = context.Pipe(duplex=False)
        self._replies = Queue()
        self._reply_done = threading.Event()
        self._reply_stop = threading.Event()
        self._reply_thread: threading.Thread | None = None
        self._reply_exit_seen_at: float | None = None
        self._stop = _CanvasStopFlag(context)
        # Single child writer, independent advisory fields (not a coherent
        # snapshot). A forcibly killed writer must not strand a shared lock
        # and block parent diagnostics or cancellation before process.join().
        self._status = context.RawArray('d', (monotonic(), 0, 0, 0))
        self._process = context.Process(
            target=_render_band, args=(self._jobs, self._reply_writer, self._stop, self._status),
            name=f'canvas-render-{stream_key}', daemon=True,
        )
        self._startup_config = config
        if not defer_start:
            # Compatibility for standalone callers. ExportSession uses deferred
            # start so it can retain ownership even when cleanup itself fails.
            try:
                self.start()
            except Exception:
                self.cancel()
                raise

    def start(self) -> None:
        """Start once, leaving failed shutdown to the already registered owner."""
        if self._shutdown_started or self._cancel.is_set():
            raise CanvasPipeCancelledError('Canvas rendering was cancelled.')
        if self._start_attempted:
            raise CanvasPipeError('Canvas worker startup was already attempted.')
        self._start_attempted = True
        try:
            self._process.start()
            # Only the child reads jobs; retaining a reader here strands the feeder after a crash.
            self._jobs._reader.close()
            # Close the parent's original sending handle. An early Windows
            # spawn failure can still leave an outstanding duplicated handle,
            # so receiver shutdown must not depend solely on EOF.
            self._reply_writer.close()
            self._reply_thread = threading.Thread(
                target=self._read_replies,
                name=f'canvas-replies-{self.stream_key}', daemon=True,
            )
            self._reply_thread.start()
            self._jobs.put(self._startup_config)
        except Exception as error:
            raise CanvasPipeError(f'Could not start Canvas worker: {error}') from error
        finally:
            self._startup_config = None

    @property
    def started(self):
        return self._arguments is not None

    @property
    def connected(self):
        return bool(self._status[1])

    @property
    def reader_closed(self):
        return bool(self._status[2])

    @property
    def last_activity(self):
        return self._status[0]

    @property
    def pending_frames(self):
        try:
            queued = self._jobs.qsize() if not self._shutdown_started else 0
        except NotImplementedError:
            queued = 0
        return int(self._status[3]) + queued

    def diagnostics(self):
        return dict(process=self._process.pid, connected=self.connected,
                    pending=self.pending_frames, idle_seconds=monotonic() - self.last_activity)

    def job_queue_diagnostics(self) -> dict[str, float | int]:
        """Producer-side wait for worker job-queue capacity, not pipe I/O."""
        elapsed = None
        started = getattr(self, "_eof_requested_at", None)
        finished = getattr(self, "_eof_finished_at", None)
        if started is not None and finished is not None:
            elapsed = max(0.0, finished - started)
        return {
            "submit_count": self._queue_submit_count,
            "full_events": self._queue_full_events,
            "put_wall_seconds": self._queue_put_wall_seconds,
            "eof_requested": getattr(self, "_finish_requested", False),
            "eof_drain_seconds": elapsed,
        }

    def _read_replies(self) -> None:
        """Receive off-GUI; idle waits must be interruptible even without EOF."""
        try:
            while not self._reply_stop.is_set():
                # An early Windows worker crash may leave a duplicated pipe
                # handle open. An unconditional recv would never observe EOF.
                try:
                    ready = self._reply_reader.poll(0.05)
                except OSError as error:
                    # Windows PeekNamedPipe may report ERROR_BROKEN_PIPE
                    # instead of readiness for EOF after the writer closes.
                    # No receive has started here. _poll still requires a
                    # complete done reply; a broken recv remains an error.
                    if getattr(error, 'winerror', None) == 109:
                        break
                    raise
                if not ready:
                    continue
                if self._reply_stop.is_set():
                    break
                # A partial receive can still block on a damaged transport.
                # Keep it on this thread and retain its handle on join failure.
                self._replies.put(self._reply_reader.recv())
        except EOFError:
            pass
        except Exception as error:
            self._replies.put(('error', f'Reply transport failed: {type(error).__name__}: {error}'))
        finally:
            self._reply_done.set()

    def _poll(self):
        # Snapshot completion *before* draining the local queue. If EOF is
        # published concurrently, the next poll will see every final reply.
        replies_done = self._reply_done.is_set()
        while True:
            try:
                kind, data = self._replies.get_nowait()
            except Empty:
                break
            if kind == 'error':
                raise CanvasPipeError(f'Canvas worker {self.stream_key}: {data}')
            if kind == 'ready':
                self.width, self.height, self._arguments = data
            elif kind == 'done':
                self._result, self.capture_metrics = data
        if self._result is not None:
            return
        exit_code = self._process.exitcode
        if replies_done:
            raise CanvasPipeError(
                f'Canvas worker {self.stream_key} stopped sending replies (exit {exit_code}).'
            )
        if exit_code is not None:
            # A successful final reply may still be in the receiving thread.
            # Allow a bounded drain grace period, without ever waiting on IPC
            # in the GUI thread or accepting an incomplete reply as success.
            now = monotonic()
            if self._reply_exit_seen_at is None:
                self._reply_exit_seen_at = now
            elif now - self._reply_exit_seen_at >= 2.0:
                raise CanvasPipeError(
                    f'Canvas worker {self.stream_key} reply drain timed out (exit {exit_code}).'
                )

    def _check(self):
        if self._shutdown_started or self._closed or self._cancel.is_set():
            raise CanvasPipeCancelledError('Canvas rendering was cancelled.')
        self._poll()

    def _wait(self):
        self._check()
        self._wait_callback()
        self._check()

    def submit_sample(self, sample):
        self._check()
        packet = _pack_sample(sample, self._track_indexes)
        while True:
            started = monotonic() if PROFILE_ENABLED else 0.0
            was_full = False
            try:
                self._jobs.put(packet, timeout=0.05)
            except Full:
                self._queue_full_events += 1
                was_full = True
            finally:
                if PROFILE_ENABLED:
                    # Only time spent inside Queue.put, not UI pumping in _wait.
                    self._queue_put_wall_seconds += monotonic() - started
            if not was_full:
                self._queue_submit_count += 1
                break
            self._wait()
        deadline = monotonic() + 30.0
        while not self.started:
            self._wait()
            if monotonic() >= deadline:
                raise CanvasPipeError(f'Canvas worker {self.stream_key} took too long to start.')
            self._process.join(0.01)

    def input_arguments(self):
        if not self.started:
            raise CanvasPipeError('Canvas worker has no frames yet.')
        return list(self._arguments)

    def request_finish(self) -> None:
        """Queue EOF without waiting for FFmpeg to drain this input.

        FFmpeg framesync may need EOF from a reduced-rate alpha layer to
        flush its final repeated frames before the full-rate base can drain.
        All worker EOF packets must therefore be queued before any one
        worker's finish() blocks waiting for the encoder.
        """
        if self._finish_requested:
            return
        self.submit_sample(None)
        self._finish_requested = True
        self._eof_requested_at = monotonic()

    def finish(self):
        # Legacy direct callers still have a one-call blocking API.
        self.request_finish()
        while self._result is None:
            self._wait()
            self._process.join(0.01)
        result = self._result
        self._eof_finished_at = monotonic()
        self.cancel()
        return result

    def cancel(self):
        if self._closed:
            return
        if self._shutdown_in_progress:
            raise CanvasPipeError(f'Canvas worker {self.stream_key} shutdown is already in progress.')
        self._shutdown_in_progress = True
        try:
            self._cancel_owned_resources()
        finally:
            self._shutdown_in_progress = False

    def _cancel_owned_resources(self):
        pump = self._shutdown_wait_callback
        # Stop accepting jobs immediately, but do not mark shutdown complete
        # until the child and the parent feeder have actually exited.
        self._shutdown_started = True
        self._startup_config = None
        self._stop.set()
        process = self._process
        if process.pid is not None:
            last_error = None
            try:
                _join_with_shutdown_pump(process, 2.0, pump)
            except OSError as error:
                last_error = error
            for stop_process in (process.terminate, process.kill):
                if not process.is_alive():
                    break
                try:
                    stop_process()
                    _join_with_shutdown_pump(process, 2.0, pump)
                except OSError as error:
                    last_error = error
            if process.is_alive():
                # Keep the transports intact while the child is still alive.
                # The owning export session can retry shutdown instead of
                # falsely reporting success and starting another capture.
                raise CanvasPipeError(
                    f'Canvas worker {self.stream_key} shutdown could not be confirmed.'
                ) from last_error

        errors = []
        try:
            self._jobs.cancel_join_thread()
        except Exception as error:
            errors.append(error)
        try:
            self._jobs.close()
        except Exception as error:
            errors.append(error)
        # Close the parent's send endpoint even when startup failed before
        # the normal close. Do not close a receive handle during recv().
        try:
            self._reply_writer.close()
        except Exception as error:
            errors.append(error)
        reader = self._reply_thread
        try:
            if reader is not None:
                # Cancellation has confirmed child exit. Stop an idle reader
                # even if the OS never delivers EOF; no more replies are needed.
                self._reply_stop.set()
            if reader is not None and reader.is_alive():
                _join_with_shutdown_pump(reader, 2.0, pump)
            if reader is not None and reader.is_alive():
                errors.append(RuntimeError('Canvas reply reader is still running.'))
            else:
                self._reply_reader.close()
        except Exception as error:
            errors.append(error)
        feeder = self._jobs._thread
        feeder_stopped = False
        try:
            if feeder is not None:
                _join_with_shutdown_pump(feeder, 2.0, pump)
                if feeder.is_alive():
                    raise RuntimeError('Canvas job feeder is still running.')
            feeder_stopped = True
        except Exception as error:
            errors.append(error)
        if feeder_stopped:
            # Queue.close() only signals its feeder finalizer. An unused
            # queue has no finalizer; an EPIPE-aborted feeder may also exit
            # without closing its endpoints. We own both after child and
            # feeder shutdown, so close them explicitly (and independently).
            for endpoint in (self._jobs._reader, self._jobs._writer):
                try:
                    endpoint.close()
                except Exception as error:
                    errors.append(error)
        if errors:
            raise CanvasPipeError(
                f'Canvas worker {self.stream_key} queue shutdown could not be confirmed.'
            ) from errors[0]
        self._closed = True
