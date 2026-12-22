"""Production Qt BGRA -> Rust NVENC binary transport, one frame per ACK.

No per-frame manifest or BGRA files are written. The native worker owns
persistent GPU resources; finalization reuses the existing audio/mux path.

The optional one-frame lookahead allows the *caller-owned Qt thread* to paint
frame N+1 while a dedicated I/O thread writes/ACKs frame N. Native frames
remain ordered, and Qt methods never run on that sender thread.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import replace
import json
import logging
import math
import mmap
import os
from pathlib import Path
from queue import Empty, Full, Queue
import subprocess
import tempfile
from threading import Event, Thread, Lock
from time import monotonic, sleep
from uuid import uuid4

from app.preview.native_canvas_layer_packets import DeferredNativeCanvasFrame, NativeCanvasFrame
from app.renderer.native_frame_transport import (AdaptiveCompressionBudget, FrameReuseState,
                                                 SHARED_PACKET_CAPACITY, write_frame,
                                                 supports_lz4_transport)
from app.renderer.ffmpeg_renderer import (
    ExportMetadata, FFmpegRenderer, RenderCancelledError, RenderError,
    RenderResult, RenderSettings,
)
from app.renderer.native_gpu_export import finalize_native_gpu_mp4
from app.renderer.native_project_video import native_video_asset_paths
from app.renderer.native_gpu_optimizations import NativeGpuOptimizations
from app.services.video_encoder_service import (
    DEFAULT_NATIVE_NVENC_PRESET, NATIVE_NVENC_PRESETS, elementary_stream_suffix,
)
from app.utils.cancellable_subprocess import run_probe
from app.utils.native_staging_owner import record_native_staging_process, native_child_scope


_DEFAULT_FRAME_SLOTS = 2


class NativeGpuPreflightError(RenderError):
    """The native worker cannot start an encoder with the selected settings."""


# Shared views the pipelined Rust reader rotates through. Two lets the
# producer write frame N+1 while frame N is decoded and validated.
_PIPELINED_PACKET_SLOTS = 2


def _encoding_arguments(width, height, fps, slots, preset, cq) -> list[str]:
    if preset not in NATIVE_NVENC_PRESETS or type(cq) is not int or not 0 <= cq <= 51:
        raise NativeGpuPreflightError("Invalid Rust GPU NVENC preset or quality value.")
    args = ["--width", str(width), "--height", str(height), "--fps", str(fps), "--slots", str(slots)]
    if preset != DEFAULT_NATIVE_NVENC_PRESET:
        args.extend(("--nvenc-preset", preset))
    if cq:
        args.extend(("--nvenc-cq", str(cq)))
    return args


_FORCE_ENCODER_ENVIRONMENT = "PLAYLIST_CANVAS_NATIVE_ENCODER"
_COMPOSITOR_ENVIRONMENT = "PLAYLIST_CANVAS_NATIVE_COMPOSITOR"
_COMPOSITOR_BACKEND_ENVIRONMENT = "PLAYLIST_CANVAS_NATIVE_COMPOSITOR_BACKEND"


def _resolve_compositor_backend(compositor_backend: str | None) -> str:
    value = (compositor_backend or os.environ.get(_COMPOSITOR_BACKEND_ENVIRONMENT, "") or "gpu").strip().lower()
    if value not in {"auto", "gpu", "warp"}:
        raise NativeGpuPreflightError(f"Unknown MotionCore compositor backend: {value}")
    return value


def probe_native_gpu(executable: Path, settings: RenderSettings, *, cancel_event: Event,
                     required_canvas_schema: int = 2, capabilities: dict | None = None,
                     video_sources=(), query_radial: bool = False,
                     query_bars: bool = False,
                     query_unpremultiply: bool = False,
                     query_fast_digest: bool = False,
                     ffmpeg: str | Path | None = None, encoder: dict | None = None,
                     selection: str = "auto",
                     compositor_backend: str | None = None) -> int:
    """Open the requested GPU pipeline and return its Windows adapter identity.

    ``selection="auto"`` tries in-process NVENC H.264 first, then the defined
    FFmpeg H.264 candidate list. ``selection="nvenc"`` uses only in-process
    NVENC and reports the reason when it cannot start. ``selection="explicit"``
    uses the encoder named by ``settings.video_codec`` and does not substitute
    another encoder. GPU composition stays on the same path either way.
    """
    if selection not in {"auto", "nvenc", "explicit"}:
        raise NativeGpuPreflightError(f"Unknown native encoder selection: {selection}")
    backend = _resolve_compositor_backend(compositor_backend)
    backend_args = ("--compositor-backend", backend) if backend != "gpu" else ()
    probe_kwargs = dict(
        required_canvas_schema=required_canvas_schema, capabilities=capabilities,
        video_sources=video_sources, query_radial=query_radial, query_bars=query_bars,
        query_unpremultiply=query_unpremultiply, query_fast_digest=query_fast_digest,
        encoder=encoder,
    )
    if selection == "explicit":
        if ffmpeg is None:
            raise NativeGpuPreflightError(
                f"The selected encoder '{settings.video_codec}' needs FFmpeg, but FFmpeg was not found."
            )
        from app.renderer.native_ffmpeg_encoder import explicit_ffmpeg_arguments
        try:
            extra = explicit_ffmpeg_arguments(ffmpeg, settings)
        except RuntimeError as error:
            raise NativeGpuPreflightError(str(error)) from error
        adapter = _probe_native_gpu(
            executable, settings, cancel_event=cancel_event,
            extra=(*extra, "--encoder", "ffmpeg", *backend_args), **probe_kwargs,
        )
        if encoder is not None:
            encoder["arguments"] = (*extra, "--encoder", "ffmpeg", *backend_args)
        return adapter
    try:
        # Developer diagnostic: exercise the non-NVENC path on an NVIDIA PC.
        # A directly selected NVENC encoder is not replaced by this override.
        if (selection == "auto" and ffmpeg is not None
                and (backend == "warp"
                     or os.environ.get(_FORCE_ENCODER_ENVIRONMENT, "").strip().lower() == "ffmpeg")):
            raise NativeGpuPreflightError("NVENC skipped for software/FFmpeg path.")
        return _probe_native_gpu(
            executable, settings, cancel_event=cancel_event, extra=backend_args, **probe_kwargs,
        )
    except NativeGpuPreflightError as nvenc_error:
        if selection == "nvenc" or ffmpeg is None:
            if selection == "nvenc":
                raise NativeGpuPreflightError(
                    "The selected encoder 'h264_nvenc' cannot be used on this PC. "
                    "Automatic fallback is disabled because this encoder was selected directly.\n"
                    f"{nvenc_error}"
                ) from nvenc_error
            raise
        from app.renderer.native_ffmpeg_encoder import ffmpeg_encoder_arguments
        try:
            extra = ffmpeg_encoder_arguments(
                ffmpeg, settings.native_nvenc_cq, width=settings.output_width,
                height=settings.output_height, fps=settings.fps,
            )
        except RuntimeError as error:
            raise NativeGpuPreflightError(f"{nvenc_error}\n{error}") from error
        try:
            adapter = _probe_native_gpu(
                executable, settings, cancel_event=cancel_event,
                extra=(*extra, "--encoder", "ffmpeg", *backend_args), **probe_kwargs,
            )
        except NativeGpuPreflightError as error:
            raise NativeGpuPreflightError(f"{nvenc_error}\n{error}") from error
        if encoder is not None:
            encoder["arguments"] = (*extra, "--encoder", "ffmpeg", *backend_args)
        return adapter


def _probe_native_gpu(executable: Path, settings: RenderSettings, *, cancel_event: Event,
                      required_canvas_schema: int, capabilities: dict | None,
                      video_sources, query_radial: bool, query_bars: bool,
                      query_unpremultiply: bool, query_fast_digest: bool,
                      extra, encoder: dict | None) -> int:
    arguments = [str(executable), "--probe", "1", *_encoding_arguments(
        settings.output_width, settings.output_height, settings.fps, _DEFAULT_FRAME_SLOTS,
        settings.native_nvenc_preset, settings.native_nvenc_cq,
    ), *extra]
    if not extra:
        arguments.extend(("--encoder", "nvenc"))
    for path in native_video_asset_paths(video_sources):
        arguments.extend(("--video-source", str(path)))
    try:
        result = run_probe(arguments, cancel_event=cancel_event, timeout=10, output_limit=8192)
    except CancelledError as exc:
        raise RenderCancelledError("Native GPU export was cancelled.") from exc
    except subprocess.TimeoutExpired as exc:
        raise NativeGpuPreflightError("Native GPU compatibility check timed out.") from exc
    except OSError as exc:
        raise NativeGpuPreflightError(f"Could not launch the native GPU compatibility check: {exc}") from exc
    if result.returncode:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise NativeGpuPreflightError(detail or f"GPU compatibility check exited with code {result.returncode}.")
    try:
        report = json.loads(result.stdout)
        adapter = report["adapter_luid"]
        if encoder is not None:
            encoder["name"] = report.get("video_encoder", "nvenc")
            encoder["adapter_name"] = report.get("adapter_name", "")
            encoder["compositor_backend"] = report.get("compositor_backend", "gpu")
            encoder["available_adapters"] = report.get("available_adapters", [])
        if report["status"] == "ready" and type(adapter) is int and 0 <= adapter < 2**64:
            if required_canvas_schema not in report.get("canvas_packet_schemas", (1, 2)):
                if required_canvas_schema == 5:
                    raise NativeGpuPreflightError("Native GPU worker needs an update for video decoding.")
                if required_canvas_schema == 8:
                    raise NativeGpuPreflightError("Native GPU worker needs an update for resident text atlases.")
                if required_canvas_schema == 4:
                    raise NativeGpuPreflightError("Native GPU worker needs an update for text drawing.")
                raise NativeGpuPreflightError("Native GPU worker needs an update for particle drawing.")
            if capabilities is not None:
                limit = report.get("canvas_layer_limit")
                if type(limit) is int and limit > 0:
                    capabilities["canvas_layer_limit"] = limit
                elif not (query_radial or query_bars or query_unpremultiply or query_fast_digest) or required_canvas_schema >= 4:
                    raise NativeGpuPreflightError("Native GPU worker did not report its Canvas layer limit.")
                if query_radial:
                    capabilities["gpu_radial"] = 6 in report.get("canvas_packet_schemas", ())
                if query_bars:
                    capabilities["gpu_bars"] = 7 in report.get("canvas_packet_schemas", ())
                if query_unpremultiply:
                    capabilities["gpu_unpremultiply"] = bool(report.get("gpu_unpremultiply", False))
                if report.get("qt_nearest") is True:
                    capabilities["qt_nearest"] = True
                if query_fast_digest:
                    capabilities["fast_shared_digest"] = bool(report.get("fast_shared_digest", False))
            return adapter
    except (ValueError, KeyError, TypeError):
        pass
    raise NativeGpuPreflightError("Native GPU worker returned an invalid compatibility result.")


def _abort_worker(worker: subprocess.Popen) -> None:
    """Keep native staging and shared mappings owned until actual exit."""
    def attempt(action):
        try:
            action()
            worker.wait(timeout=4)
        except (OSError, subprocess.TimeoutExpired):
            # Termination can race with ordinary exit. Verify via poll.
            pass

    if worker.poll() is not None:
        return
    attempt(worker.terminate)
    warned = False
    while worker.poll() is None:
        attempt(worker.kill)
        if worker.poll() is not None:
            break
        if not warned:
            logging.getLogger(__name__).error(
                "Native GPU PID %s shutdown unconfirmed; retaining resources and retrying", worker.pid,
            )
            warned = True
        sleep(0.25)


def _join_native_thread(thread: Thread | None) -> None:
    """Never release a pipe or shared mapping while its thread is active."""
    if thread is None or thread.ident is None:
        return  # Thread.start() may have failed before spawning.
    warned = False
    while True:
        thread.join(timeout=1.0)
        if not thread.is_alive():
            return
        if not warned:
            logging.getLogger(__name__).warning(
                "Native GPU thread %s still active; retaining resources", thread.name,
            )
            warned = True


def _frame_acknowledgement(
    events: Queue[str | None], worker: subprocess.Popen, index: int,
    cancel: Event, timeout: float,
) -> None:
    until = monotonic() + timeout
    expected = f"MMS_FRAME_ACCEPTED {index}"
    while True:
        if cancel.is_set():
            raise RenderCancelledError("Native GPU export was cancelled.")
        if monotonic() >= until:
            raise RenderError(f"Timed out waiting for native GPU frame {index} acceptance.")
        try:
            value = events.get(timeout=min(0.2, max(0.01, until - monotonic())))
        except Empty:
            if worker.poll() is not None:
                raise RenderError(f"Native GPU encoder stopped before accepting frame {index}.")
            continue
        if value is None:
            raise RenderError(f"Native GPU encoder closed its frame acceptance channel at {index}.")
        if value.rstrip("\r\n") != expected:
            raise RenderError(f"Unexpected native GPU frame acknowledgement: {value[:150]!r}")
        return


def _publish_enriched_report(report: Path, result: dict) -> None:
    """Replace the worker report only after the complete enriched JSON is durable.

    The production caller owns the report directory. This is atomic publication,
    not a compare-and-swap against unrelated writers to the same destination.
    """
    try:
        # A unique private staging directory on the same filesystem avoids
        # collisions with the Rust worker's fixed .json.part name.
        with tempfile.TemporaryDirectory(prefix=".mms-report-", dir=report.parent) as staging:
            temporary = Path(staging) / "report.json"
            with temporary.open("x", encoding="utf-8", newline="\n") as writer:
                json.dump(result, writer, ensure_ascii=False, indent=2)
                writer.write("\n")
                writer.flush()
                os.fsync(writer.fileno())
            os.replace(temporary, report)
    except (OSError, ValueError, TypeError) as exc:
        raise RenderError("Cannot publish enriched native GPU report.") from exc


def stream_native_canvas_h264(
    frames: Iterable[NativeCanvasFrame | DeferredNativeCanvasFrame], *,
    executable: Path, video_path: Path, report_path: Path,
    width: int, height: int, fps: int, duration_seconds: float,
    expected_frames: int, slots: int = _DEFAULT_FRAME_SLOTS, cancel_event: Event | None = None,
    progress_callback: Callable[[int, int], None] | None = None,
    acknowledgement_timeout: float = 90.0,
    optimizations: NativeGpuOptimizations | None = None,
    native_nvenc_preset: str = DEFAULT_NATIVE_NVENC_PRESET,
    native_nvenc_cq: int = 0,
    adapter_luid: int | None = None,
    video_sources=(),
    screen_effects: tuple[object, ...] = (),
    encoder_arguments: tuple[str, ...] = (),
    encoder_flush_callback: Callable[[], None] | None = None,
    staging_job_id: str | None = None,
) -> dict:
    """Stream CFR frames with bounded memory and an upload/submission ACK.

    A writer pump allows cancellation even when a worker stops reading stdin.
    The worker is terminated before pipe handles and source frames are released.
    The caller owns the output directory and must clean up abandoned staging
    after a forced termination. The production caller uses a private directory.
    """
    cancel = cancel_event or Event()
    exe = Path(executable)
    video = Path(video_path)
    report = Path(report_path)
    if cancel.is_set():
        raise RenderCancelledError("Native GPU export was cancelled.")
    if not exe.is_file() or exe.is_symlink():
        raise RenderError("The installed native D3D11 NVENC export executable is missing.")
    if os.name != "nt":
        raise RenderError("Native D3D11 GPU export requires Windows.")
    encoding_args = _encoding_arguments(width, height, fps, slots, native_nvenc_preset, native_nvenc_cq)
    if not (1 <= fps <= 240 and 64 <= width <= 3840 and 64 <= height <= 3840
            and width * height <= 3840 * 2160
            and width % 2 == 0 and height % 2 == 0 and 2 <= slots <= 8
            and isinstance(expected_frames, int)
            and isinstance(duration_seconds, (int, float))
            and math.isfinite(duration_seconds) and 0 < duration_seconds <= 86400
            and math.isfinite(acknowledgement_timeout) and acknowledgement_timeout > 0
            and math.ceil(duration_seconds * fps - 1e-9) == expected_frames):
        raise RenderError("Native GPU export settings do not match its complete CFR timeline.")
    if video.suffix.lower() not in {".h264", ".hevc"} or report.suffix.lower() != ".json":
        raise RenderError("Native export requires .h264 or .hevc and .json output paths.")
    if video == report or any(path.exists() or path.is_symlink()
                              for path in (video, report, video.with_name(video.name + ".part"),
                                           report.with_suffix(".json.part"))):
        raise RenderError("Native export refuses to replace existing output or report.")
    with tempfile.TemporaryDirectory(prefix="mms-native-stream-") as stream_directory, ExitStack() as resources:
        stream_root = Path(stream_directory)
        job_id = staging_job_id if staging_job_id is not None else uuid4().hex
        record_native_staging_process(stream_root, job_id=job_id)
        stream_started = monotonic()
        reuse_enabled = (
            optimizations.reuse_layers if optimizations is not None
            else os.environ.get(
                "PLAYLIST_CANVAS_NATIVE_LAYER_REUSE", "",
            ).strip().lower() in {"1", "true", "yes"}
        )
        reuse_state = FrameReuseState() if reuse_enabled else None
        # One automatic path: fast per-layer compression if the bundled LZ4
        # wheel is present, otherwise preserve tested binary-v2 semantics.
        compressed_transport = reuse_enabled and supports_lz4_transport()
        input_format = ("binary-v3" if compressed_transport
                        else "binary-v2" if reuse_enabled else "binary-v1")
        args = [
            str(exe), *encoding_args, "--expected-frames", str(expected_frames),
            "--duration-seconds", format(duration_seconds, ".17g"),
            "--video-output", str(video),
            "--output", str(report), "--input-format",
            input_format,
        ]
        if adapter_luid is not None:
            args.extend(("--adapter-luid", str(adapter_luid)))
        if screen_effects:
            if all(isinstance(entry, dict) for entry in screen_effects):
                args.extend(("--screen-effects", json.dumps(screen_effects, separators=(",", ":"))))
            else:
                args.extend(("--side-flash", json.dumps(screen_effects, separators=(",", ":"))))
        args.extend(encoder_arguments)
        if os.environ.get(_COMPOSITOR_ENVIRONMENT, "").strip().lower() == "shader":
            args.extend(("--compositor", "shader"))
        for path in native_video_asset_paths(video_sources):
            args.extend(("--video-source", str(path)))
        if optimizations is not None and optimizations.experimental_video_blur_cache:
            args.extend(("--experimental-video-blur-cache", "1"))
        shared_packets: list[mmap.mmap] = []
        if reuse_enabled and optimizations is not None and optimizations.parallel_packet_validation:
            args.extend(("--parallel-packet-validation", "1"))
        if optimizations is not None and optimizations.shared_packet_transport:
            mapping_name = f"Local\\MMS-Canvas-{uuid4().hex}"
            # The pipelined Rust reader (early ACK) owns decoded planes before
            # acknowledging, so the producer may fill another view meanwhile.
            # Views are sized for a complete uncompressed frame; only pages
            # actually written are committed by Windows.
            pipelined_reader = bool(optimizations.early_packet_ack and reuse_enabled)
            slot_count = _PIPELINED_PACKET_SLOTS if pipelined_reader else 1
            capacity = (max(SHARED_PACKET_CAPACITY, width * height * 4 * 8 + (1 << 20))
                        if pipelined_reader else SHARED_PACKET_CAPACITY)
            try:
                for slot in range(slot_count):
                    shared_packets.append(resources.enter_context(mmap.mmap(
                        -1, capacity,
                        tagname=mapping_name if slot_count == 1 else f"{mapping_name}.{slot}",
                    )))
            except OSError:
                logging.getLogger(__name__).warning("Shared Canvas packet mapping unavailable; using the pipe")
                shared_packets = []
            else:
                args.extend(("--shared-packet-map", mapping_name))
                if pipelined_reader:
                    args.extend(("--early-packet-ack", "1",
                                 "--shared-packet-slots", str(slot_count),
                                 "--shared-packet-capacity", str(capacity)))
        # Frames that may be written before the oldest is acknowledged.
        outstanding_limit = max(1, len(shared_packets))
        reader_stop = Event()
        output_reader = error_reader = sender = None
        packet_executor = source = None
        def cleanup_worker() -> None:
            reader_stop.set()
            _abort_worker(worker)
            _join_native_thread(sender)
            if packet_executor is not None:
                packet_executor.shutdown(wait=True, cancel_futures=True)
            # Join every started reader before closing any owned pipe or
            # allowing the surrounding ExitStack to release shared mappings.
            _join_native_thread(output_reader)
            _join_native_thread(error_reader)
            for stream in (worker.stdin, worker.stdout, worker.stderr):
                if stream is not None and not stream.closed:
                    try:
                        stream.close()
                    except OSError:
                        logging.getLogger(__name__).exception("Cannot close native worker pipe")
            if source is not None:
                close = getattr(source, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        logging.getLogger(__name__).exception("Cannot close native frame producer")
            # Output paths may belong to a competing owner. Only the
            # surrounding private staging owner may remove abandoned files.

        try:
            worker = subprocess.Popen(
                args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, bufsize=0,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as exc:
            raise RenderError(f"Could not launch native GPU exporter: {exc}") from exc
        # Register immediately after spawn, before recording ownership or
        # creating readers/executor. LIFO cleanup precedes mapping release.
        resources.callback(cleanup_worker)
        record_native_staging_process(stream_root, worker_pid=worker.pid, job_id=job_id)
        events: Queue[str | None] = Queue(maxsize=2)
        error_tail = ""
        error_lock = Lock()

        def collect_stderr() -> None:
            nonlocal error_tail
            assert worker.stderr is not None
            while chunk := worker.stderr.read(1024):
                with error_lock:
                    error_tail = (error_tail + chunk.decode("utf-8", "replace"))[-4096:]

        def enqueue(value: str | None) -> None:
            while not reader_stop.is_set():
                try:
                    events.put(value, timeout=0.1)
                    return
                except Full:
                    pass

        def collect_stdout() -> None:
            try:
                assert worker.stdout is not None
                for _ in range(expected_frames):
                    if reader_stop.is_set():
                        return
                    line = worker.stdout.readline(256)
                    if not line:
                        return
                    enqueue(line.decode("utf-8", "replace"))
                # The worker also prints its JSON report. No ACK consumer
                # remains after the last frame, so drain the pipe directly
                # until EOF. The report file is validated after process exit.
                while not reader_stop.is_set() and worker.stdout.read(65536):
                    pass
            finally:
                enqueue(None)

        output_reader = Thread(target=collect_stdout, daemon=True,
                               name="mms-native-gpu-output")
        output_reader.start()
        error_reader = Thread(target=collect_stderr, daemon=True,
                              name="mms-native-gpu-errors")
        error_reader.start()
        transport_bytes = 0
        transport_seconds = 0.0
        frame_production_seconds = 0.0
        frame_production_max_seconds = 0.0
        frame_pipe_write_seconds = 0.0
        cpu_parallel_bgra_frames = 0
        frame_ack_wait_seconds = 0.0
        frame_write_timings: dict[str, float | int | dict] = {}
        # Only immutable BGRA bytes run on this bounded CPU pool. No Qt calls
        # leave the thread that owns each QImage.
        packet_executor = ThreadPoolExecutor(max_workers=3,
                                             thread_name_prefix="mms-native-layer")
        compression_budget = AdaptiveCompressionBudget() if compressed_transport else None

        def send_packet(resolved: NativeCanvasFrame, index: int) -> int:
            # Always emit v3 when negotiated. It can send lossless raw planes
            # after the per-export latency probe rejects expensive compression.
            compress = (compression_budget.use_compression(index)
                        if compression_budget is not None else False)
            raw_before = frame_write_timings.get("raw_source_bytes", 0)
            begun = monotonic()
            written = write_frame(
                worker.stdin, resolved, index, reuse_state=reuse_state,
                timings=frame_write_timings, compress_planes=compress,
                v3_wire=compressed_transport, executor=packet_executor,
                shared_packet=shared_packets[index % len(shared_packets)] if shared_packets else None,
                reuse_equal_pixels=bool(optimizations is not None and optimizations.reuse_equal_pixels),
                digest_mode=("crc32q" if (shared_packets and optimizations is not None and optimizations.fast_shared_digest) else "sha256"),
            )
            if compression_budget is not None:
                compression_budget.record(
                    compress, monotonic() - begun,
                    frame_write_timings.get("raw_source_bytes", 0) - raw_before,
                )
            return written
        # Experimental, rollback-friendly optimization. A frame is never
        # painted on the sender thread, and at most two packets coexist.
        overlap_enabled = (
            optimizations.pipelined if optimizations is not None
            else os.environ.get(
                "PLAYLIST_CANVAS_NATIVE_PIPELINED", "",
            ).strip().lower() in {"1", "true", "yes"}
        )
        pending: tuple[int, Queue, Thread, float] | None = None

        def finish_pending() -> None:
            """Wait for previous native ACK without calling any Qt paint code."""
            nonlocal pending, transport_bytes, transport_seconds
            nonlocal frame_pipe_write_seconds, frame_ack_wait_seconds
            if pending is None:
                return
            accepted_index, completion, running_sender, send_started = pending
            while True:
                if cancel.is_set():
                    raise RenderCancelledError("Native GPU export was cancelled.")
                if monotonic() - send_started >= acknowledgement_timeout:
                    raise RenderError(
                        f"Timed out writing/acknowledging native GPU frame {accepted_index}."
                    )
                try:
                    written = completion.get(timeout=0.1)
                    break
                except Empty:
                    if worker.poll() is not None:
                        raise RenderError("Native GPU worker stopped during frame transfer.")
            if isinstance(written, Exception):
                if isinstance(written, (OSError, ValueError)):
                    raise RenderError(
                        f"Native D3D11/NVENC channel failed while submitting frame {accepted_index}."
                    ) from written
                raise written
            written_bytes, write_elapsed, ack_elapsed, frame_elapsed = written
            running_sender.join()
            transport_bytes += written_bytes
            frame_pipe_write_seconds += write_elapsed
            frame_ack_wait_seconds += ack_elapsed
            transport_seconds += frame_elapsed
            pending = None
            # With several shared views the sender of frame N consumed the
            # acknowledgement of frame N - K before overwriting its view.
            acknowledged = (accepted_index - outstanding_limit if outstanding_limit > 1
                            else accepted_index)
            if progress_callback is not None and acknowledged >= 0:
                # Maintain the original callback's caller-thread affinity.
                progress_callback(acknowledged + 1, expected_frames)

        def drain_outstanding_acknowledgements() -> None:
            """Accept the final K frames whose ACKs no sender consumed."""
            nonlocal frame_ack_wait_seconds
            for index in range(max(0, expected_frames - outstanding_limit), expected_frames):
                started = monotonic()
                _frame_acknowledgement(events, worker, index, cancel, acknowledgement_timeout)
                frame_ack_wait_seconds += monotonic() - started
                if progress_callback is not None:
                    progress_callback(index + 1, expected_frames)

        try:
            source = iter(frames)
            assert worker.stdin is not None
            for index in range(expected_frames):
                if cancel.is_set():
                    raise RenderCancelledError("Native GPU export was cancelled.")
                production_started = monotonic()
                try:
                    frame = next(source)
                except StopIteration as exc:
                    raise RenderError(
                        f"Canvas frame producer stopped at {index}/{expected_frames}"
                    ) from exc
                production_elapsed = monotonic() - production_started
                frame_production_seconds += production_elapsed
                frame_production_max_seconds = max(frame_production_max_seconds, production_elapsed)
                if cancel.is_set():
                    raise RenderCancelledError("Native GPU export was cancelled.")
                if not isinstance(frame, (NativeCanvasFrame, DeferredNativeCanvasFrame)) or (
                    frame.width, frame.height
                ) != (width, height):
                    raise RenderError(f"Native Canvas frame {index} has wrong geometry or type.")
                if isinstance(frame, DeferredNativeCanvasFrame):
                    cpu_parallel_bgra_frames += 1
                if overlap_enabled:
                    # Produce frame N+1 on the Qt owner thread while the sender
                    # writes frame N. Before scheduling another send, wait for
                    # its ACK, which caps live packet memory at two frames.
                    finish_pending()
                    completion: Queue = Queue(maxsize=1)
                    started = monotonic()

                    def send_and_ack(
                        frame=frame, index=index, started=started, completion=completion,
                    ) -> None:
                        try:
                            assert worker.stdin is not None
                            # Converters only touch their own immutable
                            # QImages; Rust input must receive complete,
                            # strictly ordered and validated BGRA packets.
                            resolved = (
                                frame.resolve() if isinstance(frame, DeferredNativeCanvasFrame)
                                else frame
                            )
                            if outstanding_limit > 1:
                                # Rotating views: free this frame's view first,
                                # then write without waiting for its own ACK.
                                ack_index = index - outstanding_limit
                                ack_started = monotonic()
                                if ack_index >= 0:
                                    _frame_acknowledgement(
                                        events, worker, ack_index, cancel, acknowledgement_timeout,
                                    )
                                ack_elapsed = monotonic() - ack_started
                                write_started = monotonic()
                                written_bytes = send_packet(resolved, index)
                                done = monotonic()
                                completion.put((
                                    written_bytes, done - write_started, ack_elapsed, done - started,
                                ))
                                return
                            written_bytes = send_packet(resolved, index)
                            wrote_at = monotonic()
                            _frame_acknowledgement(
                                events, worker, index, cancel,
                                max(0.001, acknowledgement_timeout - (wrote_at - started)),
                            )
                            accepted_at = monotonic()
                            completion.put((
                                written_bytes, wrote_at - started,
                                accepted_at - wrote_at, accepted_at - started,
                            ))
                        except Exception as exc:
                            completion.put(exc)

                    sender = Thread(
                        target=send_and_ack, name="mms-native-gpu-input", daemon=True,
                    )
                    pending = (index, completion, sender, started)
                    sender.start()
                    continue

                sent: Queue = Queue(maxsize=1)
                def send_frame(frame=frame, index=index):
                    try:
                        resolved = (
                            frame.resolve() if isinstance(frame, DeferredNativeCanvasFrame)
                            else frame
                        )
                        sent.put(send_packet(resolved, index))
                    except Exception as exc:
                        sent.put(exc)
                started = monotonic()
                sender = Thread(target=send_frame, name="mms-native-gpu-input", daemon=True)
                sender.start()
                try:
                    while True:
                        if cancel.is_set():
                            raise RenderCancelledError("Native GPU export was cancelled.")
                        if monotonic() - started >= acknowledgement_timeout:
                            raise RenderError(f"Timed out writing native GPU frame {index}.")
                        try:
                            written = sent.get(timeout=0.1)
                            break
                        except Empty:
                            if worker.poll() is not None:
                                raise RenderError("Native GPU worker stopped during frame transfer.")
                    if isinstance(written, Exception):
                        raise written
                    transport_bytes += written
                    sender.join()
                    frame_pipe_write_seconds += monotonic() - started
                    del send_frame
                    del frame
                    ack_started = monotonic()
                    _frame_acknowledgement(
                        events, worker, index, cancel,
                        max(0.001, acknowledgement_timeout - (monotonic() - started)),
                    )
                    frame_ack_wait_seconds += monotonic() - ack_started
                    transport_seconds += monotonic() - started
                except (OSError, ValueError) as exc:
                    raise RenderError(
                        f"Native D3D11/NVENC channel failed while submitting frame {index}."
                    ) from exc
                if progress_callback is not None:
                    progress_callback(index + 1, expected_frames)
            if overlap_enabled:
                finish_pending()
                if outstanding_limit > 1:
                    drain_outstanding_acknowledgements()
            # The final progress callback runs on the caller thread and may
            # request cancellation. Do not advance to encoder finalization.
            if cancel.is_set():
                raise RenderCancelledError("Native GPU export was cancelled.")
            if encoder_flush_callback is not None:
                encoder_flush_callback()
            if cancel.is_set():
                raise RenderCancelledError("Native GPU export was cancelled.")
            try:
                next(source)
            except StopIteration:
                pass
            else:
                raise RenderError("Canvas producer generated more frames than expected.")
            # Advancing the producer for its exhaustion check may run its
            # finalizer, which can also request cancellation.
            if cancel.is_set():
                raise RenderCancelledError("Native GPU export was cancelled.")
            worker.stdin.close()
            finalize_started = monotonic()
            until = monotonic() + 180.0
            while worker.poll() is None:
                if cancel.is_set():
                    raise RenderCancelledError("Native GPU export was cancelled.")
                if monotonic() >= until:
                    raise RenderError("Native GPU worker did not complete after end of frames.")
                cancel.wait(0.1)
            # Cancellation can arrive while poll() observes the exit. Prefer
            # cancellation over an encoder error at that boundary.
            if cancel.is_set():
                raise RenderCancelledError("Native GPU export was cancelled.")
            if worker.returncode:
                error_reader.join(timeout=2)
                raise RenderError(
                    "Native GPU export failed: "
                    + error_tail[-2200:]
                )
            if not video.is_file() or not report.is_file():
                raise RenderError("Native GPU encoder exited without both final outputs.")
            try:
                result = json.loads(report.read_text(encoding="utf-8"))
            except (ValueError, OSError) as exc:
                raise RenderError("Native GPU encoder wrote an unreadable final report.") from exc
            if (not isinstance(result, dict) or result.get("status") != "measured"
                    or result.get("production_export_scope") != "production_complete_playlist"
                    or result.get("frames_encoded") != expected_frames):
                raise RenderError("Native GPU producer did not complete the entire timeline.")
            if adapter_luid is not None and result.get("adapter_luid") != adapter_luid:
                raise RenderError("Native GPU worker used a different adapter than the compatibility check.")
            if cancel.is_set():
                raise RenderCancelledError("Native GPU export was cancelled.")
            # Phase counters measure wall-clock time, not hardware load.
            # When overlap is enabled, production and transport intentionally
            # run concurrently; their sums can exceed total elapsed time.
            stream_elapsed = monotonic() - stream_started
            result.update(
                frame_transport=input_format,
                frame_reuse_enabled=reuse_enabled,
                native_optimization_profile=(
                    "automatic" if optimizations is not None and optimizations.adaptive_bgra
                    else "cpu_parallel" if optimizations is not None and optimizations.parallel_bgra
                    else "accelerated" if optimizations is not None and optimizations == NativeGpuOptimizations.for_profile("accelerated")
                    else "standard" if optimizations is not None else "environment"
                ),
                cpu_parallel_bgra_frames=cpu_parallel_bgra_frames,
                frame_reused_planes=reuse_state.reused_planes if reuse_state is not None else 0,
                frame_reused_bytes=reuse_state.saved_bytes if reuse_state is not None else 0,
                frame_transport_bytes=transport_bytes,
                frame_transport_seconds=transport_seconds, bgra_disk_bytes=0,
                frame_production_seconds=frame_production_seconds,
                frame_production_max_seconds=frame_production_max_seconds,
                frame_pipe_write_seconds=frame_pipe_write_seconds,
                frame_sha256_seconds=frame_write_timings.get("sha256_seconds", 0.0),
                frame_sha256_wall_seconds=frame_write_timings.get("sha256_wall_seconds", 0.0),
                frame_sha256_layer_cost=frame_write_timings.get("sha256_layer_cost", {}),
                frame_sha256_bytes=frame_write_timings.get("sha256_bytes", 0),
                frame_sha256_reused_bytes=frame_write_timings.get("sha256_reused_bytes", 0),
                frame_sha256_equality_checks=frame_write_timings.get("sha256_equality_checks", 0),
                frame_sha256_equality_checked_bytes=frame_write_timings.get("sha256_equality_checked_bytes", 0),
                frame_sha256_equality_reused_bytes=frame_write_timings.get("sha256_equality_reused_bytes", 0),
                frame_sha256_equality_seconds=frame_write_timings.get("sha256_equality_seconds", 0.0),
                frame_pipe_syswrite_seconds=frame_write_timings.get("pipe_syswrite_seconds", 0.0),
                frame_pipe_syswrite_calls=frame_write_timings.get("pipe_syswrite_calls", 0),
                frame_shared_packet_enabled=bool(shared_packets),
                frame_shared_packet_slots=len(shared_packets),
                frame_shared_packet_bytes=frame_write_timings.get("shared_packet_bytes", 0),
                frame_shared_packet_frames=frame_write_timings.get("shared_packet_frames", 0),
                frame_shared_packet_write_seconds=frame_write_timings.get("shared_packet_write_seconds", 0.0),
                frame_shared_packet_fallback_frames=frame_write_timings.get("shared_packet_fallback_frames", 0),
                frame_lz4_cpu_seconds=frame_write_timings.get("lz4_cpu_seconds", 0.0),
                frame_lz4_wall_seconds=frame_write_timings.get("lz4_wall_seconds", 0.0),
                frame_lz4_planes=frame_write_timings.get("lz4_planes", 0),
                frame_lz4_layer_cost=frame_write_timings.get("lz4_layer_cost", {}),
                frame_lz4_auto_choice=(
                    compression_budget.decision if compression_budget else "not_available"
                ),
                frame_lz4_probe_samples=(
                    {str(key).lower(): len(values)
                     for key, values in compression_budget.samples.items()}
                    if compression_budget else {}
                ),
                frame_raw_source_bytes=frame_write_timings.get("raw_source_bytes", 0),
                frame_wire_payload_bytes=frame_write_timings.get("wire_payload_bytes", 0),
                frame_wire_saved_bytes=max(0,
                    frame_write_timings.get("raw_source_bytes", 0) -
                    frame_write_timings.get("wire_payload_bytes", 0)),
                frame_layer_transport=frame_write_timings.get("layer_transport", {}),
                frame_ack_wait_seconds=frame_ack_wait_seconds,
                native_worker_finalize_seconds=monotonic() - finalize_started,
                native_stream_elapsed_seconds=stream_elapsed,
                native_stream_wall_fps=expected_frames / stream_elapsed,
                timing_scope=(
                    "one_frame_qt_production_overlaps_native_write_and_ack"
                    if overlap_enabled else
                    "serial_qt_frame_production_pipe_write_and_native_ack"
                ),
                frame_pipeline_enabled=overlap_enabled,
                max_outstanding_frame_packets=2 if overlap_enabled else 1,
            )
            if cancel.is_set():
                raise RenderCancelledError("Native GPU export was cancelled.")
            _publish_enriched_report(report, result)
            if cancel.is_set():
                raise RenderCancelledError("Native GPU export was cancelled.")
            logging.getLogger(__name__).info("Native frame transport: %d bytes in %.3fs (including ACK)",
                                             transport_bytes, transport_seconds)
            return result
        except RenderCancelledError:
            raise
        except RenderError as exc:
            _abort_worker(worker)
            error_reader.join(timeout=2)
            with error_lock:
                detail = error_tail[-2200:].strip()
            if detail:
                raise RenderError(f"{exc}\nNative worker: {detail}") from exc
            raise


def render_native_gpu_playlist(
    renderer: FFmpegRenderer, frames: Iterable[NativeCanvasFrame], *,
    executable: Path, tracks: list, compiled_plan, prepared_audio_path: Path,
    output_path: Path, settings: RenderSettings, metadata: ExportMetadata | None = None,
    cancel_event: Event | None = None,
    progress_callback: Callable[[int, int], None] | None = None,
    mux_progress_callback: Callable[[str, float, str], None] | None = None,
    storage_path_callback=None,
    optimizations: NativeGpuOptimizations | None = None,
    adapter_luid: int | None = None,
    video_sources=(),
    staging_job_id: str | None = None,
    screen_effects: tuple[object, ...] = (),
    encoder_arguments: tuple[str, ...] = (),
) -> RenderResult:
    """Full native production hand-off: lazy frames -> H264 -> final AAC MP4.

    The Export dialog should call this only after its existing renderer
    has supplied full-timeline frames in original Z order.
    """
    count = math.ceil(compiled_plan.duration_seconds * settings.fps - 1e-9)

    def report_encoder_flush():
        if mux_progress_callback is not None:
            mux_progress_callback("Finishing GPU encoding", 0.0,
                                  "Writing the last encoded frames to H.264")

    job_id = staging_job_id if staging_job_id is not None else uuid4().hex
    with tempfile.TemporaryDirectory(prefix="mms-native-complete-") as staging, native_child_scope(Path(staging), job_id):
        root = Path(staging)
        record_native_staging_process(root, job_id=job_id)
        if storage_path_callback is not None:
            storage_path_callback("render", root)
        try:
            video = root / f"complete{elementary_stream_suffix(settings.video_codec)}"
        except ValueError as error:
            raise RenderError(str(error)) from error
        report = root / "complete.json"
        native_report = stream_native_canvas_h264(
            frames, executable=executable, video_path=video, report_path=report,
            width=settings.output_width, height=settings.output_height,
            fps=settings.fps, duration_seconds=compiled_plan.duration_seconds,
            expected_frames=count, cancel_event=cancel_event,
            progress_callback=progress_callback,
            optimizations=optimizations,
            native_nvenc_preset=settings.native_nvenc_preset,
            native_nvenc_cq=settings.native_nvenc_cq,
            adapter_luid=adapter_luid,
            encoder_arguments=encoder_arguments,
            screen_effects=screen_effects,
            encoder_flush_callback=report_encoder_flush,
            staging_job_id=job_id,
            **({"video_sources": video_sources} if video_sources else {}),
        )
        ffprobe = Path(renderer.executable).with_name(
            "ffprobe.exe" if os.name == "nt" else "ffprobe",
        )
        result = finalize_native_gpu_mp4(
            renderer, h264_path=video, gpu_report_path=report,
            prepared_audio_path=prepared_audio_path, tracks=tracks,
            compiled_plan=compiled_plan, output_path=output_path,
            settings=settings, ffprobe=ffprobe,
            metadata=metadata, cancel_event=cancel_event,
            progress_callback=mux_progress_callback,
            storage_path_callback=storage_path_callback, staging_job_id=job_id,
        )
        return replace(result, native_report=native_report)
