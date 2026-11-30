"""Windows real Canvas pipe + software MP4 encoding acceptance diagnostic.

Synthetic changing colors, two cropped alpha layers, audio, and production
queue adaptation. Not a full Qt project/GPU benchmark or a leak proof.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import ctypes
from dataclasses import asdict
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic

from app.ffmpeg.input_queue import adapt_rawvideo_input_queues
from app.renderer.canvas_pipe import PipedCanvasStream, piped_export_supported
from app.renderer.ffmpeg.filter_graph import layered_filter_graph
from app.utils.subprocess_utils import hidden_process_kwargs


class MemoryCounters(ctypes.Structure):
    _fields_ = [("cb", ctypes.c_ulong), ("PageFaultCount", ctypes.c_ulong),
                *[(name, ctypes.c_size_t) for name in (
                    "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage",
                    "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage",
                    "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage")]]


def read_memory(process: subprocess.Popen) -> tuple[int, int] | None:
    counters = MemoryCounters()
    counters.cb = ctypes.sizeof(counters)
    query = ctypes.WinDLL("psapi").GetProcessMemoryInfo
    query.argtypes = [ctypes.c_void_p, ctypes.POINTER(MemoryCounters), ctypes.c_ulong]
    query.restype = ctypes.c_int
    # Popen retains the Windows process handle until the object is released.
    if query(int(process._handle), ctypes.byref(counters), counters.cb):
        return counters.WorkingSetSize, counters.PeakWorkingSetSize
    return None


def validate_media(payload: dict, width: int, height: int, frames: int, fps: int) -> None:
    from fractions import Fraction
    video = [s for s in payload["streams"] if s.get("codec_type") == "video"]
    audio = [s for s in payload["streams"] if s.get("codec_type") == "audio"]
    if len(video) != 1 or len(audio) != 1:
        raise RuntimeError("Expected one video and one audio stream")
    v = video[0]
    if (v["width"], v["height"], int(v["nb_read_frames"]), Fraction(v["avg_frame_rate"])) != (
            width, height, frames, fps):
        raise RuntimeError("Unexpected video dimensions, decoded frame count or FPS")
    from math import isfinite
    for stream in (v, audio[0]):
        duration = float(stream["duration"])
        if not isfinite(duration) or abs(duration - frames / fps) > 0.12:
            raise RuntimeError("Unexpected stream duration")


def feed_stream(stream, images, rate: int, seconds: int, cancelled: Event):
    """Each synthetic stream supplies its own timeline and EOF independently."""
    for index in range(1, seconds * rate):
        if cancelled.is_set():
            raise RuntimeError("Synthetic producer cancelled")
        stream.submit(images[(index // rate) % 2], 1 / rate,
                      target_frame_count=index + 1)
    if cancelled.is_set():
        raise RuntimeError("Synthetic producer cancelled")
    return stream.finish()


def run_case(executable: Path, width: int, height: int, seconds: int,
             output: Path, *, timeout: int = 240, peak_limit_mib: int = 3072) -> dict:
    from PySide6.QtGui import QColor, QImage

    fps, step = 60, 5
    count = seconds * fps
    cancelled = Event()
    encoder = None
    pool = None
    streams = {}
    samples = []
    started = monotonic()
    last_sample = -1.0
    report = {"width": width, "height": height, "fps": fps, "frames": count,
              "seconds": seconds, "peak_limit_mib": peak_limit_mib,
              "memory_samples": samples, "passed": False}
    deadline = started + timeout

    def check_stop() -> None:
        if cancelled.is_set():
            raise RuntimeError("Synthetic producer cancelled")
        if monotonic() > deadline:
            raise RuntimeError("High-resolution pipe deadline exceeded")

    def pump() -> None:
        # One monitor on the controlling thread; producers never contend for it.
        nonlocal last_sample
        check_stop()
        now = monotonic()
        if encoder is None:
            return
        if encoder.poll() not in (None, 0):
            raise RuntimeError(f"FFmpeg exited with {encoder.returncode}")
        if now - last_sample >= 0.25:
            memory = read_memory(encoder)
            if memory is not None:
                rss, peak = memory
                samples.append({"elapsed_seconds": round(now - started, 3),
                                "rss_bytes": rss, "peak_working_set_bytes": peak})
                last_sample = now
                if peak > peak_limit_mib * 1024 ** 2:
                    raise RuntimeError("FFmpeg exceeded diagnostic peak working-set budget")

    # Full-resolution base and two half-size overlays, as in cropped Canvas bands.
    ow, oh = width // 2, height // 2
    with TemporaryDirectory(prefix="mms-queue-hd-") as folder:
        root = Path(folder)
        try:
            images = {}
            for key, rate, size, colors in (
                ("base", fps, (width, height), ((25, 40, 90, 255), (40, 65, 115, 255))),
                ("layer:0", fps, (ow, oh), ((230, 50, 20, 128), (200, 80, 40, 128))),
                ("layer:1", fps // step, (ow, oh), ((30, 230, 70, 128), (60, 180, 90, 128))),
            ):
                stream = PipedCanvasStream(root, key, rate, preserve_alpha=key != "base",
                    queue_capacity=3 if key == "base" else 2,
                    producer_cancel_event=cancelled, producer_wait_callback=check_stop)
                streams[key] = stream
                fmt = QImage.Format.Format_RGB32 if key == "base" else QImage.Format.Format_RGBA8888
                pair = [QImage(*size, fmt) for _ in colors]
                for image, color in zip(pair, colors):
                    image.fill(QColor(*color))
                images[key] = pair
                stream.submit(pair[0], 1 / rate, target_frame_count=1)

            graph = layered_filter_graph([], [
                (1.0, Path("layer0"), "pipe", 0, 0),
                (2.0, Path("layer1"), "pipe", width - ow, height - oh),
            ], fps, width, height, base_already_sized=True, base_is_cfr=True,
                optimize_constant_overlays=True, pipe_input_fps={1: fps // step})
            movie = root / "result.mp4"
            arguments = ["-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                "-filter_complex_threads", "1", "-filter_threads", "1",
                *streams["base"].input_arguments(),
                "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
                *streams["layer:0"].input_arguments(), *streams["layer:1"].input_arguments(),
                "-filter_complex", graph, "-map", "[vout]", "-map", "1:a:0",
                "-frames:v", str(count), "-t", str(seconds), "-fps_mode", "cfr",
                "-r", str(fps), "-c:v", "libx264", "-threads:v", "2",
                "-preset", "ultrafast", "-crf", "23", "-pix_fmt", "yuv420p",
                "-c:a", "aac", str(movie)]
            adapted = adapt_rawvideo_input_queues(executable, arguments, cancel_event=cancelled)
            report["explicit_queue_count"] = adapted.count("-thread_queue_size")
            with (output.parent / f"{width}x{height}-ffmpeg.log").open("wb") as log:
                encoder = subprocess.Popen([str(executable), *adapted],
                    stdout=subprocess.DEVNULL, stderr=log, **hidden_process_kwargs())
                # FFmpeg may probe inputs sequentially or request the next
                # low-rate sample while a full-rate queue is blocked.
                pool = ThreadPoolExecutor(max_workers=len(streams))
                pending = {
                    key: pool.submit(feed_stream, stream, images[key], stream.fps,
                                     seconds, cancelled)
                    for key, stream in streams.items()
                }
                report["streams"] = {}
                report["phase"] = "feed-and-eof"
                while pending or encoder.poll() is None:
                    pump()
                    for key, future in list(pending.items()):
                        if future.done():
                            report["streams"][key] = asdict(future.result())
                            del pending[key]
                    cancelled.wait(0.05)
                report["phase"] = "verify-media"
                if encoder.returncode:
                    raise RuntimeError(f"FFmpeg exited with {encoder.returncode}")
            if not samples:
                raise RuntimeError("No FFmpeg memory samples collected")
            final_memory = read_memory(encoder)
            if final_memory is not None:
                samples.append({"elapsed_seconds": round(monotonic() - started, 3),
                                "rss_bytes": final_memory[0],
                                "peak_working_set_bytes": final_memory[1]})
            peak = max(s["peak_working_set_bytes"] for s in samples)
            report["peak_working_set_bytes"] = peak
            if peak > peak_limit_mib * 1024 ** 2:
                raise RuntimeError("FFmpeg exceeded diagnostic peak working-set budget")
            probe = executable.with_name("ffprobe.exe")
            result = subprocess.run([str(probe), "-v", "error", "-count_frames",
                "-show_entries", "stream=codec_type,width,height,avg_frame_rate,nb_read_frames,duration",
                "-of", "json", str(movie)], capture_output=True, timeout=120, check=True,
                **hidden_process_kwargs())
            report["media"] = json.loads(result.stdout)
            validate_media(report["media"], width, height, count, fps)
            report["mp4_bytes"] = movie.stat().st_size
            report["passed"] = True
        except Exception as exc:
            report["error"] = repr(exc)
            report["failure_streams"] = {
                key: stream.diagnostics() for key, stream in streams.items()
            }
        finally:
            # Release blocked writes before joining producers.
            cancelled.set()
            if encoder is not None:
                if encoder.poll() is None:
                    encoder.kill()
                encoder.wait()
            if pool is not None:
                pool.shutdown(wait=True, cancel_futures=True)
            for stream in streams.values():
                stream.cancel()
            if samples:
                report["peak_working_set_bytes"] = max(
                    sample["peak_working_set_bytes"] for sample in samples)
            report["wall_seconds"] = round(monotonic() - started, 3)
            output.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--diagnostic", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--seconds-1080p", type=int, default=30)
    parser.add_argument("--seconds-4k", type=int, default=10)
    args = parser.parse_args()
    if os.name != "nt" or not piped_export_supported():
        parser.error("Windows named pipes required")
    if not all(1 <= n <= 120 for n in (args.seconds_1080p, args.seconds_4k)):
        parser.error("Durations must be 1..120 seconds")
    baseline = json.loads(args.diagnostic.read_text(encoding="utf-8"))
    executable = Path(baseline["executable"])
    args.output.mkdir(parents=True, exist_ok=False)
    results = []
    for width, height, seconds in ((1920, 1080, args.seconds_1080p),
                                   (3840, 2160, args.seconds_4k)):
        row = run_case(executable, width, height, seconds,
                       args.output / f"{width}x{height}.json")
        results.append(row["passed"])
        print(f"{baseline['series']} {width}x{height} {seconds}s: "
              f"passed={row['passed']} peak_bytes={row.get('peak_working_set_bytes')} "
              f"error={row.get('error', '')}", flush=True)
    return int(not all(results))


if __name__ == "__main__":
    raise SystemExit(main())
