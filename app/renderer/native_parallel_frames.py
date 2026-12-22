"""Parallel Qt Canvas frame production for the Rust GPU export engine.

The single-process producer paints every Canvas band of every frame on one
QApplication thread, then hashes the BGRA planes on the sender thread. On a
typical 1080p60 project that single thread is the export bottleneck while
most CPU cores stay idle.

This module runs ``produce_complete_project_frames`` in several *spawned*
worker processes, each with its own QApplication and scene. Worker ``k`` of
``K`` renders the frames ``k, k + K, k + 2K, ...``. Every frame is evaluated
from its absolute timeline position, so the packets are exactly the packets
of the sequential producer. Each worker also converts the planes to straight
BGRA and computes their SHA-256 digests, then publishes the large planes in
its own bounded shared-memory slots. The parent only reorders frames,
reuses planes whose digest equals the previous frame's plane, and forwards
them to the existing Rust transport, which still validates every digest.

Large pixel planes never travel through a pickle pipe. At most ``slots``
frames per worker are in flight; the parent copies a plane out of shared
memory before releasing its slot back to the worker.
"""
from __future__ import annotations

from collections import deque
import ctypes
from dataclasses import dataclass, field, fields
import hashlib
import logging
import multiprocessing
from multiprocessing import shared_memory
import os
from pathlib import Path
from queue import Empty, Full, Queue
import threading
from time import monotonic, sleep

from app.preview.native_canvas_layer_packets import (
    DeferredNativeCanvasFrame, NativeCanvasBgraLayer, NativeCanvasFrame,
    NativeCanvasParticleLayer, NativeCanvasRadialLayer, NativeCanvasRoundedRectLayer,
    NativeCanvasTextLayer, NativeCanvasVideoLayer,
)
from app.renderer.ffmpeg_renderer import RenderCancelledError, RenderError
from app.renderer.native_frame_transport import fast_plane_digest


LOGGER = logging.getLogger(__name__)

# Planes at least this large go through shared memory; smaller sprite, radial,
# text-quad and video request payloads are cheap to pickle with the metadata.
_SHARED_PLANE_MIN_BYTES = 64 * 1024
_SLOTS_PER_WORKER = 3
_MAX_WORKERS = 8
# Automatic mode stops here. With backgrounds, particles and visualizers drawn
# by the GPU, a 20-thread RTX PC reaches ~104 FPS with 4 workers and the same
# with 8 while CPU load rises from ~38% to ~58%: more workers only add heat.
_AUTOMATIC_MAX_WORKERS = 4
# Shared-memory slots for all workers must fit this fraction of free RAM.
_MEMORY_FRACTION = 0.25
# A parallel start costs one Qt/PySide import per worker (~1-2 s). Shorter
# exports keep the in-process producer.
MIN_PARALLEL_SECONDS = 4.0
_ENVIRONMENT_OVERRIDE = "PLAYLIST_CANVAS_NATIVE_CANVAS_WORKERS"
# Frames the transport may still be writing when the next one is requested.
_TRANSPORT_LAG = 2
# Parent handles whose views were still referenced when an export closed.
# Closed on a later attempt; the worker already unlinked the name.
_PENDING_CLOSE: list = []


def _close_shared_view(memory) -> None:
    """Close a parent handle now, or later once no view references it."""
    for pending in list(_PENDING_CLOSE):
        try:
            pending.close()
            _PENDING_CLOSE.remove(pending)
        except BufferError:
            pass
        except OSError:
            _PENDING_CLOSE.remove(pending)
    try:
        memory.close()
    except BufferError:
        _PENDING_CLOSE.append(memory)
    except OSError:
        pass

_LAYER_TYPES = {
    cls.__name__: cls for cls in (
        NativeCanvasBgraLayer, NativeCanvasParticleLayer, NativeCanvasRadialLayer,
        NativeCanvasRoundedRectLayer, NativeCanvasTextLayer, NativeCanvasVideoLayer,
    )
}


class ParallelCanvasStartupError(RenderError):
    """Workers could not start; the caller may use the in-process producer."""


def _available_memory_bytes() -> int | None:
    if os.name != "nt":
        try:
            return os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
        except (AttributeError, OSError, ValueError):
            return None

    class _MemoryStatus(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    status = _MemoryStatus()
    status.dwLength = ctypes.sizeof(_MemoryStatus)
    try:
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return int(status.ullAvailPhys)
    except (AttributeError, OSError):
        pass
    return None


def choose_canvas_worker_count(
    requested: int, *, total_frames: int, fps: int, width: int, height: int,
    layer_count: int, cpu_count: int | None = None, available_memory: int | None = None,
) -> int:
    """Return 0 for the in-process producer, otherwise the worker count.

    ``requested`` is 0 (off), a positive explicit count, or -1 (automatic).
    The developer environment variable overrides the requested value.
    """
    override = os.environ.get(_ENVIRONMENT_OVERRIDE, "").strip()
    if override:
        try:
            requested = int(override)
        except ValueError:
            LOGGER.warning("Ignoring invalid %s=%r", _ENVIRONMENT_OVERRIDE, override)
    if requested == 0 or total_frames < max(2, round(MIN_PARALLEL_SECONDS * fps)):
        return 0
    cpus = cpu_count if cpu_count is not None else (os.cpu_count() or 1)
    if requested < 0:
        # Leave cores for the parent sender, the Rust receiver and Windows.
        workers = min(_AUTOMATIC_MAX_WORKERS, (cpus - 4) // 2)
    else:
        workers = min(requested, _MAX_WORKERS, max(1, cpus - 1))
    memory = available_memory if available_memory is not None else _available_memory_bytes()
    if memory is not None:
        per_worker = _SLOTS_PER_WORKER * width * height * 4 * max(1, layer_count)
        workers = min(workers, int(memory * _MEMORY_FRACTION) // max(1, per_worker))
    workers = min(workers, total_frames)
    return workers if workers >= 2 else 0


# --------------------------------------------------------------------------
# Worker process


def _layer_metadata(layer) -> tuple[str, dict]:
    values = {field.name: getattr(layer, field.name)
              for field in fields(layer) if field.name not in ("pixels", "pixel_owner")}
    return type(layer).__name__, values


class _WorkerSlot:
    """One growable shared-memory buffer owned by a worker."""

    def __init__(self):
        self.memory: shared_memory.SharedMemory | None = None
        # Tokens retain no pixel buffers. Only the last complete layout of this
        # slot is valid, even when other slots have already published a frame.
        self._resident: dict[int, object] = {}

    def publish(self, offset, pixels, token, layout):
        """Write sequential, non-overlapping planes after the slot is released."""
        if token is not None:
            layout[offset] = token
            if self._resident.get(offset) is token:
                return False
        self.memory.buf[offset:offset + len(pixels)] = pixels
        return True

    def commit_layout(self, layout):
        self._resident = layout

    def ensure(self, size: int) -> shared_memory.SharedMemory:
        if self.memory is None or self.memory.size < size:
            self.close()
            # Round up so small per-frame variations do not reallocate.
            capacity = max(size, 1) + (1 << 20)
            self.memory = shared_memory.SharedMemory(create=True, size=capacity)
        return self.memory

    def close(self) -> None:
        self._resident.clear()
        if self.memory is not None:
            try:
                self.memory.close()
                self.memory.unlink()
            except (FileNotFoundError, OSError, BufferError):
                pass
            self.memory = None


def _worker_main(jobs, results, releases, stop) -> None:
    """Render this worker's strided frames and publish them in order."""
    slots: list[_WorkerSlot] = []
    iterator = None
    try:
        # The child only reads jobs/releases and writes results. Drop
        # duplicate endpoints so a dead peer can actually produce EOF/EPIPE.
        jobs._writer.close()
        releases._writer.close()
        results._reader.close()
        results._ignore_epipe = True
        # Large analysis arrays use the queue feeder thread, never the
        # synchronous spawn bootstrap pipe, which blocks the parent.
        while True:
            try:
                config = jobs.get(timeout=0.1)
                break
            except Empty:
                if stop.value:
                    return
        from PySide6.QtGui import QFont
        from PySide6.QtWidgets import QApplication
        from app.preview.album_art import enable_ambient_lookahead
        from app.renderer.native_project_frames import produce_complete_project_frames
        from app.utils.font_loader import load_application_font

        parent = multiprocessing.parent_process()
        application = QApplication.instance() or QApplication(["mms-native-canvas-worker"])
        for path in config["fonts"]:
            load_application_font(path)
        if config["app_font"]:
            font = QFont()
            if font.fromString(config["app_font"]):
                application.setFont(font)

        # Producers expect a threading.Event; mirror the cross-process stop
        # flag and the parent's liveness into one from a watcher thread.
        local_cancel = threading.Event()

        def watch() -> None:
            # Poll a lock-free flag: a multiprocessing.Event waiter that exits
            # mid-wait leaves a stale count that deadlocks the parent's set().
            while not local_cancel.is_set():
                if stop.value or (parent is not None and not parent.is_alive()):
                    local_cancel.set()
                    return
                local_cancel.wait(0.05)

        threading.Thread(target=watch, name="mms-canvas-worker-stop", daemon=True).start()

        def cancelled() -> bool:
            return local_cancel.is_set()

        enable_ambient_lookahead(config["worker_count"] / max(1, config["fps"]))
        counters: dict = {}
        iterator = produce_complete_project_frames(
            config["project"], fps=config["fps"], scale=config["scale"],
            prepared_audio=Path(config["prepared_audio"]), ffmpeg=config["ffmpeg"],
            cancel_event=local_cancel, analysis=config["analysis"],
            instrumental_by_track=config["instrumental_by_track"],
            track_tempos=config["track_tempos"], raster_counters=counters,
            optimizations=config["optimizations"], video_sources=config["video_sources"],
            frame_start=config["worker_index"], frame_step=config["worker_count"],
            **({"compiled_plan": config["compiled_plan"]}
               if config["compiled_plan"] is not None else {}),
        )
        slots = [_WorkerSlot() for _ in range(_SLOTS_PER_WORKER)]
        free = deque(range(_SLOTS_PER_WORKER))
        # Pixels object -> digest for this worker's previous frame. Cached
        # layers repeat the *same* immutable bytes object; never hash twice.
        previous: dict[int, tuple[bytes, str, object]] = {}
        opt = config["optimizations"]
        use_fast_digest = bool(
            opt is not None and opt.fast_shared_digest and opt.shared_packet_transport
        )
        skipped_copy_bytes = 0
        produced = 0
        render_seconds = hash_seconds = copy_seconds = wait_seconds = 0.0
        frame_index = config["worker_index"]
        render_started = monotonic()
        for frame in iterator:
            if isinstance(frame, DeferredNativeCanvasFrame):
                frame = frame.resolve()
            render_seconds += monotonic() - render_started
            waiting = monotonic()
            while not free:
                try:
                    free.append(releases.get(timeout=0.05))
                except Empty:
                    if cancelled():
                        return
            wait_seconds += monotonic() - waiting
            slot = free.popleft()
            shared_size = sum(len(layer.pixels) for layer in frame.layers
                              if len(layer.pixels) >= _SHARED_PLANE_MIN_BYTES)
            memory = slots[slot].ensure(shared_size) if shared_size else None
            layout = {}
            offset = 0
            layers = []
            digests = []
            current: dict[int, tuple[bytes, str, object]] = {}
            for position, layer in enumerate(frame.layers):
                pixels = layer.pixels
                known = previous.get(position)
                started = monotonic()
                token = None
                if known is not None and known[0] is pixels:
                    digest, token = known[1], known[2]
                elif use_fast_digest:
                    digest = fast_plane_digest(pixels)
                else:
                    digest = hashlib.sha256(pixels).hexdigest()
                hash_seconds += monotonic() - started
                if type(pixels) is bytes:
                    # Strong identity in previous proves the bytes are unchanged.
                    # Never infer slot contents from a digest or a recycled id().
                    if token is None:
                        token = object()
                    current[position] = (pixels, digest, token)
                digests.append(digest)
                kind, values = _layer_metadata(layer)
                size = len(pixels)
                if size >= _SHARED_PLANE_MIN_BYTES:
                    started = monotonic()
                    if not slots[slot].publish(offset, pixels, token, layout):
                        skipped_copy_bytes += size
                    copy_seconds += monotonic() - started
                    layers.append((kind, values, (offset, size), None))
                    offset += size
                else:
                    layers.append((kind, values, None, bytes(pixels)))
            slots[slot].commit_layout(layout)
            previous = current
            results.put((
                "frame", frame_index, slot, memory.name if memory is not None else None,
                frame.width, frame.height, frame.schema, tuple(layers), tuple(digests),
            ))
            produced += 1
            frame_index += config["worker_count"]
            if cancelled():
                return
            render_started = monotonic()
        counters.update(
            parallel_worker_frames=produced,
            parallel_worker_render_seconds=render_seconds,
            parallel_worker_sha256_seconds=hash_seconds,
            parallel_worker_copy_seconds=copy_seconds,
            parallel_worker_skipped_copy_bytes=skipped_copy_bytes,
            parallel_worker_slot_wait_seconds=wait_seconds,
        )
        # Keep slots alive until the parent has copied the last planes out.
        results.put(("done", counters))
        deadline = monotonic() + 120
        while len(free) < _SLOTS_PER_WORKER and not cancelled() and monotonic() < deadline:
            try:
                free.append(releases.get(timeout=0.05))
            except Empty:
                pass
    except BaseException as error:  # Report everything, including cancellation.
        cancelled_error = isinstance(error, RenderCancelledError) or bool(stop.value)
        try:
            results.put(("cancelled" if cancelled_error else "error",
                         f"{type(error).__name__}: {error}"))
        except Exception:
            pass
    finally:
        if iterator is not None:
            try:
                iterator.close()
            except Exception:
                pass
        for slot in slots:
            slot.close()


# --------------------------------------------------------------------------
# Parent side


@dataclass
class _ParentWorker:
    process: multiprocessing.Process | None
    results: object
    releases: object
    attached: dict
    jobs: object = None
    done: bool = False
    mailbox: Queue = field(default_factory=lambda: Queue(maxsize=_SLOTS_PER_WORKER + 1))
    reader_stop: threading.Event = field(default_factory=threading.Event)
    reader: threading.Thread | None = None


def _read_parallel_results(worker: _ParentWorker) -> None:
    """Keep a partial multiprocessing message off the render consumer."""
    while not worker.reader_stop.is_set():
        try:
            message = worker.results.get(timeout=0.05)
        except Empty:
            continue
        except Exception as error:
            message = ("transport_error", f"{type(error).__name__}: {error}")
        while not worker.reader_stop.is_set():
            try:
                worker.mailbox.put(message, timeout=0.05)
                break
            except Full:
                continue
        if message[0] in {"done", "error", "cancelled", "transport_error"}:
            return


def _join_parallel_reader(worker: _ParentWorker) -> None:
    reader = worker.reader
    if reader is None or reader.ident is None:
        return
    warned = False
    while True:
        reader.join(timeout=1.0)
        if not reader.is_alive():
            return
        if not warned:
            LOGGER.warning("Parallel Canvas result reader still active; retaining queue")
            warned = True


def _reap_parallel_worker(process) -> None:
    """Do not release frame storage or permit fallback before child exit."""
    if process is None or process.pid is None:
        return  # Allocation or spawn may never have succeeded.

    def attempt(action):
        try:
            if action is not None:
                action()
            process.join(timeout=5.0)
        except OSError:
            # Stop and join can race with a normal exit. Verify below.
            pass

    attempt(None)
    if process.is_alive():
        attempt(process.terminate)
    warned = False
    while process.is_alive():
        attempt(process.kill)
        if not process.is_alive():
            break
        if not warned:
            LOGGER.error("Parallel Canvas PID %s shutdown unconfirmed; retaining frame storage",
                         process.pid)
            warned = True
        sleep(0.25)


def _close_parallel_channel(channel) -> None:
    """Close a parent-owned queue only after its child has exited."""
    if channel is None:
        return
    channel.cancel_join_thread()
    channel.close()
    feeder = channel._thread
    if feeder is not None:
        # The child is gone. The parent never receives on a feeder-owned
        # jobs/releases channel; drop its unused read endpoint so a pending
        # write cannot wait for a reader that will never consume it.
        channel._reader.close()
        warned = False
        while True:
            feeder.join(timeout=1.0)
            if not feeder.is_alive():
                break
            if not warned:
                LOGGER.warning("Parallel Canvas queue feeder still active; retaining ownership")
                warned = True
    # An unused queue or EPIPE-aborted feeder may not run its finalizer.
    channel._reader.close()
    channel._writer.close()


class ParallelProjectFrameSource:
    """Iterate complete native frames produced by Canvas worker processes.

    Create on the render worker after audio preparation. The object is not
    thread-safe: one consumer thread iterates and then calls ``close``.
    """

    def __init__(
        self, project, *, fps: int, scale: float, worker_count: int, total_frames: int,
        prepared_audio: Path, ffmpeg: str, analysis, instrumental_by_track, track_tempos,
        optimizations, video_sources, compiled_plan=None, cancel_event=None,
        startup_timeout: float = 120.0, frame_timeout: float = 90.0,
    ):
        if worker_count < 2:
            raise ValueError("Parallel Canvas export needs at least two workers")
        if not isinstance(total_frames, int) or total_frames < worker_count:
            raise ValueError("Parallel Canvas export needs at least one frame per worker")
        self.fps, self.scale = fps, scale
        self.worker_count = worker_count
        self.total_frames = total_frames
        self.cancel_event = cancel_event
        self.startup_timeout = startup_timeout
        self.frame_timeout = frame_timeout
        self.raster_counters: dict = {}
        self._next_index = 0
        self._closed = False
        self._previous: list[tuple[str, bytes] | None] = []
        self._receive_seconds = 0.0
        self._wait_seconds = 0.0
        self._shared_view_bytes = 0
        self._digest_reused_bytes = 0
        self._unreleased: deque = deque()
        self._retired: list = []
        self._started_at = monotonic()
        self._first_frame_at: float | None = None
        context = multiprocessing.get_context("spawn")
        self._stop = context.RawValue("b", 0)
        self._workers: list[_ParentWorker] = []
        app_font, fonts = "", ()
        try:
            from PySide6.QtWidgets import QApplication
            from app.utils.font_loader import application_font_paths
            application = QApplication.instance()
            if application is not None:
                app_font = application.font().toString()
            fonts = tuple(application_font_paths())
        except Exception:  # Fonts are best effort; Qt will report missing glyphs.
            LOGGER.debug("Could not read parent Qt font configuration", exc_info=True)
        base = dict(
            project=project, fps=fps, scale=scale,
            prepared_audio=str(prepared_audio), ffmpeg=str(ffmpeg),
            analysis=analysis, instrumental_by_track=instrumental_by_track,
            track_tempos=track_tempos, optimizations=optimizations,
            video_sources=video_sources, compiled_plan=compiled_plan,
            worker_count=worker_count, fonts=fonts, app_font=app_font,
        )
        try:
            for index in range(worker_count):
                # Register each resource as soon as it is allocated, even
                # before all three queues or the process object exist.
                worker = _ParentWorker(None, None, None, {})
                self._workers.append(worker)
                worker.jobs = context.Queue()
                worker.results = context.Queue()
                worker.releases = context.Queue()
                worker.jobs._ignore_epipe = True
                worker.releases._ignore_epipe = True
                worker.process = context.Process(
                    target=_worker_main,
                    args=(worker.jobs, worker.results, worker.releases, self._stop),
                    name=f"mms-native-canvas-{index}", daemon=True,
                )
                worker.process.start()
                # Spawn has transferred the handles. The parent only sends
                # jobs/releases and only receives results.
                worker.jobs._reader.close()
                worker.releases._reader.close()
                worker.results._writer.close()
                worker.reader = threading.Thread(
                    target=_read_parallel_results, args=(worker,),
                    name=f"mms-native-canvas-results-{index}", daemon=True,
                )
                worker.reader.start()
                worker.jobs.put(dict(base, worker_index=index))
        except Exception as error:
            self.close()
            raise ParallelCanvasStartupError(f"Could not start Canvas workers: {error}") from error

    @property
    def started_any_frame(self) -> bool:
        return self._first_frame_at is not None

    def __iter__(self):
        return self

    def _cancelled(self) -> bool:
        return self.cancel_event is not None and self.cancel_event.is_set()

    def _receive(self, worker: _ParentWorker, frame_index: int):
        started = monotonic()
        timeout = self.startup_timeout if self._first_frame_at is None else self.frame_timeout
        deadline = started + timeout
        exit_deadline = None
        while True:
            if self._cancelled():
                raise RenderCancelledError("Native GPU export was cancelled.")
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise self._failure(f"Timed out waiting for Canvas frame {frame_index}")
            try:
                # This is an in-process Queue. Its timeout covers the whole
                # wait even if the IPC reader is blocked on a partial packet.
                message = worker.mailbox.get(timeout=min(0.05, remaining))
                break
            except Empty:
                if not worker.process.is_alive():
                    # Give the reader a bounded chance to deliver final data.
                    if exit_deadline is None:
                        exit_deadline = monotonic() + 0.5
                    elif monotonic() >= exit_deadline:
                        raise self._failure(f"Canvas worker exited with code {worker.process.exitcode}")
        self._wait_seconds += monotonic() - started
        kind = message[0]
        if kind == "frame":
            return message
        if kind == "cancelled":
            if self._cancelled():
                raise RenderCancelledError("Native GPU export was cancelled.")
            raise self._failure(f"Canvas worker stopped: {message[1]}")
        if kind == "error":
            raise self._failure(f"Canvas worker failed: {message[1]}")
        if kind == "transport_error":
            raise self._failure(f"Canvas worker result transport failed: {message[1]}")
        raise self._failure(f"Canvas worker sent an unexpected {kind!r} message")

    def _failure(self, message: str) -> RenderError:
        if self._first_frame_at is None:
            return ParallelCanvasStartupError(message)
        return RenderError(message)

    def __next__(self) -> NativeCanvasFrame:
        if self._closed:
            raise StopIteration
        index = self._next_index
        if index >= self.total_frames:
            raise StopIteration
        worker = self._workers[index % self.worker_count]
        message = self._receive(worker, index)
        received = monotonic()
        _kind, frame_index, slot, memory_name, width, height, schema, layers, digests = message
        if frame_index != index:
            raise RenderError(f"Canvas worker returned frame {frame_index}, expected {index}")
        memory = None
        if memory_name is not None:
            memory = worker.attached.get(slot)
            if memory is None or memory.name != memory_name:
                if memory is not None:
                    # Older frames may still reference the retired view.
                    self._retired.append(memory)
                memory = shared_memory.SharedMemory(name=memory_name)
                worker.attached[slot] = memory
        if len(self._previous) != len(layers):
            self._previous = [None] * len(layers)
        built = []
        for position, ((kind, values, location, inline), digest) in enumerate(
                zip(layers, digests, strict=True)):
            cls = _LAYER_TYPES.get(kind)
            if cls is None:
                raise RenderError(f"Unknown Canvas worker layer type {kind!r}")
            prior = self._previous[position]
            identity = (digest, kind, values.get("width"), values.get("height"),
                        values.get("premultiplied", False))
            if location is None:
                pixels = inline
            elif prior is not None and prior[0] == identity and len(prior[1]) == location[1]:
                # Equal SHA-256, type and geometry: the transport sends a
                # previous-plane reference and never reads these bytes again.
                pixels = prior[1]
                self._digest_reused_bytes += location[1]
            else:
                offset, size = location
                if memory is None or offset + size > memory.size:
                    raise RenderError("Canvas worker plane exceeds its shared slot")
                # Zero-copy: the transport copies straight from the worker's
                # slot into the Rust view. The slot stays reserved until the
                # transport has finished writing this frame (see _release_written).
                pixels = memory.buf[offset:offset + size]
                self._shared_view_bytes += size
            self._previous[position] = (identity, pixels)
            built.append(cls(**values, pixels=pixels))
        self._unreleased.append((index, worker, slot))
        self._release_written(index)
        frame = NativeCanvasFrame(
            width=width, height=height, layers=tuple(built), schema=schema,
            layer_digests=tuple(digests),
        )
        self._next_index += 1
        if self._first_frame_at is None:
            self._first_frame_at = monotonic()
        self._receive_seconds += monotonic() - received
        return frame

    def _release_written(self, current: int) -> None:
        """Return slots of frames the transport has finished writing.

        The Rust stream requests frame N only after the sender of frame N-2
        completed (it waits for N-1's sender before starting N), so planes
        of frames <= N-2 are no longer read.
        """
        while self._unreleased and self._unreleased[0][0] <= current - _TRANSPORT_LAG:
            _index, worker, slot = self._unreleased.popleft()
            worker.releases.put(slot)

    def _collect_worker_counters(self) -> None:
        totals: dict = {}
        for worker in self._workers:
            if worker.done:
                continue
            deadline = monotonic() + 5.0
            while monotonic() < deadline:
                try:
                    message = worker.mailbox.get(timeout=0.05)
                except Empty:
                    if worker.reader is None or not worker.reader.is_alive():
                        break
                    continue
                if message[0] == "done":
                    worker.done = True
                    for key, value in message[1].items():
                        if isinstance(value, bool) or not isinstance(value, (int, float)):
                            totals.setdefault(key, value)
                        elif key.startswith("peak_") or key.endswith("_peak_workers"):
                            totals[key] = max(totals.get(key, 0), value)
                        else:
                            totals[key] = totals.get(key, 0) + value
                    break
                if message[0] in {"error", "cancelled", "transport_error"}:
                    break
        self.raster_counters.update(totals)

    def close(self) -> None:
        if self._closed:
            return
        completed = self._next_index >= self.total_frames and not self._cancelled()
        try:
            if completed:
                self._collect_worker_counters()
        finally:
            self._stop.value = 1
            for worker in self._workers:
                worker.reader_stop.set()
            # Signal every worker before waiting for any one of them. Never
            # release attached slots or return to the fallback caller while
            # an owned process can still write into them.
            for worker in self._workers:
                _reap_parallel_worker(worker.process)
            # A dead child closes its result writer. Wait for any partial
            # receive to unwind before releasing the queue's read endpoint.
            for worker in self._workers:
                _join_parallel_reader(worker)
            self._unreleased.clear()
            self._previous = []
            for worker in self._workers:
                self._retired.extend(worker.attached.values())
                worker.attached.clear()
            for memory in self._retired:
                _close_shared_view(memory)
            self._retired = []
            for worker in self._workers:
                for channel in (worker.jobs, worker.results, worker.releases):
                    _close_parallel_channel(channel)
            self.raster_counters.update(
                parallel_canvas_workers=self.worker_count,
                parallel_canvas_frames=self._next_index,
                parallel_canvas_startup_seconds=(
                    (self._first_frame_at - self._started_at)
                    if self._first_frame_at is not None else None
                ),
                parallel_canvas_wait_seconds=self._wait_seconds,
                parallel_canvas_receive_seconds=self._receive_seconds,
                parallel_canvas_shared_view_bytes=self._shared_view_bytes,
                parallel_canvas_digest_reused_bytes=self._digest_reused_bytes,
            )
            self._closed = True
