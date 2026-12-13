"""Developer-only RTX/DXVA/NVENC blur layout benchmark; never a CI GPU claim.

Run from a clean checkout with the matching native worker and FFmpeg on PATH.
All generated media and outputs are kept in a NEW user-specified directory.
"""
from __future__ import annotations

import argparse
from contextlib import nullcontext
from dataclasses import replace
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
FPS = 30
CANVAS = (1280, 720)
LAYOUTS = {"same": ((640, 360), (640, 360)),
           "mixed": ((640, 360), (360, 640))}


def run(*args, timeout=180):
    return subprocess.run([str(a) for a in args], cwd=ROOT, check=True,
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout).stdout.strip()


def case_order(repeats):
    """Alternate order to reduce systematic first-case warmup bias."""
    for index in range(repeats):
        for case in (("same", "mixed") if index % 2 == 0 else ("mixed", "same")):
            yield index, case


def build_benchmark_project(output, case, seconds):
    """Build the same real project for both cache modes, without generating media."""
    from app.models.playlist import PlaylistTrack
    from app.models.project import CanvasSettings, ProjectDocument
    from app.models.source import Source, SourceType

    sources = [Source(SourceType.BACKGROUND, "Canvas", width=CANVAS[0],
                      height=CANVAS[1], fill_color="#14233f", z_index=0)]
    for index, (w, h) in enumerate(LAYOUTS[case]):
        sources.append(Source(SourceType.VIDEO, f"Video {index}",
                              x=index*640, y=0, width=w, height=h, z_index=index+1,
                              blur=4, video_paths=[str(output / f"{case}-{index}.mp4")],
                              video_speed=1, image_fit_mode="stretch",
                              video_repeat_mode="loop_one", video_cycle_unlimited=True))
    return ProjectDocument(canvas=CanvasSettings(*CANVAS),
        playlist=[PlaylistTrack(str(output / "audio.wav"), "Tone", duration_seconds=seconds)],
        sources=sources)


def benchmark_optimizations(cache):
    from app.renderer.native_gpu_optimizations import NativeGpuOptimizations
    if cache not in ("single", "bounded_lru"):
        raise ValueError("Unknown blur cache mode")
    return replace(NativeGpuOptimizations.for_profile("automatic"), gpu_video=True,
                   experimental_video_blur_cache=cache == "bounded_lru")


def validate_report(report, frames, counted_frames):
    """Fail closed on missing frames, fallback or inconsistent counters."""
    if report.get("status") != "measured" or report.get("video_encoder") != "nvenc":
        raise RuntimeError("Expected a measured in-process NVENC export")
    if report.get("production_export_scope") != "production_complete_playlist":
        raise RuntimeError("Expected complete production playlist export")
    adapter = report.get("adapter_luid")
    if type(adapter) is not int or not 0 <= adapter < 2**64:
        raise RuntimeError("Missing or invalid GPU adapter identity")
    if report.get("frames_encoded") != frames or counted_frames != frames:
        raise RuntimeError("Encoded or probed frame count mismatch")
    video = report["d3d11_video_sources"]
    blur = report["d3d11_video_blur_scratch"]
    if video["composited_frames"] != 2 * frames:
        raise RuntimeError("A video layer was absent during the workload")
    if video["cpu_pixel_bytes"] or video["cpu_readbacks"]:
        raise RuntimeError("Unexpected CPU video transfer")
    if blur["filter_calls"] <= 0 or blur["filter_calls"] != video["placement_draws"]:
        raise RuntimeError("Incomplete video blur workload")
    if blur["filter_calls"] != blur["layout_allocations"] + blur["layout_reuses"]:
        raise RuntimeError("Inconsistent scratch layout counters")
    if blur["texture_allocations"] != blur["texture_releases"]:
        raise RuntimeError("Scratch allocations and releases disagree")
    if blur["retained_bytes_at_finish_estimate"] or blur["retained_textures_at_finish"]:
        raise RuntimeError("Scratch remains retained at export completion")
    return video, blur


def write_json(path, value):
    with path.open("x", encoding="utf-8") as out:
        json.dump(value, out, indent=2, ensure_ascii=False, allow_nan=False)
        out.write("\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True,
                        help="Must not already exist; keep outputs outside the checkout.")
    parser.add_argument("--seconds", type=int, default=10, choices=range(1, 1801))
    parser.add_argument("--repeats", type=int, default=3, choices=range(1, 11))
    parser.add_argument("--cache", choices=("single", "bounded_lru"), default="single")
    parser.add_argument("--memory-interval", type=float, default=None,
                        help="Opt-in RSS/whole-device VRAM sampling, seconds (0.5..60).")
    args = parser.parse_args()
    if os.name != "nt":
        parser.error("Actual DXVA/NVENC benchmark requires Windows")
    worker = args.worker.resolve(strict=True)
    if not worker.is_file():
        parser.error("--worker must be a file")
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        parser.error("FFmpeg and FFprobe must be on PATH")
    nvidia_smi = shutil.which("nvidia-smi")
    if not nvidia_smi:
        parser.error("nvidia-smi must be on PATH")
    if args.memory_interval is not None:
        import math
        if not math.isfinite(args.memory_interval) or not 0.5 <= args.memory_interval <= 60:
            parser.error("--memory-interval must be 0.5..60")
        try:
            import psutil
        except ImportError:
            parser.error("Memory sampling needs optional developer dependency: python -m pip install psutil")
    dirty = run("git", "status", "--porcelain")
    if dirty:
        parser.error("Use a clean checkout and a worker built from that checkout")
    output = args.output_dir.resolve()
    if output == ROOT or ROOT in output.parents:
        parser.error("Keep benchmark artifacts outside the checkout")
    output.mkdir(parents=True, exist_ok=False)
    os.environ["QT_QPA_PLATFORM"] = "windows"
    sys.path.insert(0, str(ROOT))
    from scripts.video_blur_memory_sampler import MemorySampler
    from PySide6.QtGui import QFontDatabase
    from PySide6.QtWidgets import QApplication
    from app.renderer.native_project_export import export_project_document
    from app.renderer.native_project_support import validate_project_for_gpu_capture

    application = QApplication.instance() or QApplication([])
    if not QFontDatabase.families():
        raise RuntimeError("Windows Qt font environment unavailable")
    with worker.open("rb") as data:
        worker_hash = hashlib.file_digest(data, "sha256").hexdigest()
    metadata = {
        "git_head": run("git", "rev-parse", "HEAD"),
        "worker": str(worker), "worker_sha256": worker_hash,
        "ffmpeg": run(ffmpeg, "-version").splitlines()[0],
        "ffprobe": run(ffprobe, "-version").splitlines()[0],
        "gpu": run(nvidia_smi, "--query-gpu=uuid,name,driver_version,memory.total",
                   "--format=csv"),
        "seconds": args.seconds, "fps": FPS, "canvas": CANVAS,
        "repeats": args.repeats, "layouts": LAYOUTS,
        "optimization_profile": "automatic", "encoder_selection": "nvenc",
        "cache_mode": args.cache,
        "memory_interval_seconds": args.memory_interval,
        "source_clip_seconds": min(args.seconds, 10),
        "memory_scope": "logical scratch payload; optional sampled whole-device memory and process-tree RSS",
        "comparison_scope": "compare same workload across cache modes; not pixel parity",
        "python_version": sys.version,
        "benchmark_schema": 2,
    }
    audio = output / "audio.wav"
    run(ffmpeg, "-v", "error", "-nostdin", "-f", "lavfi", "-i",
        f"sine=f=440:r=48000:d={args.seconds}", str(audio))
    projects = {}
    for case, sizes in LAYOUTS.items():
        for index, (w, h) in enumerate(sizes):
            path = output / f"{case}-{index}.mp4"
            run(ffmpeg, "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                f"testsrc2=s={w}x{h}:r={FPS}:d={min(args.seconds, 10)}", "-c:v", "libx264",
                "-bf", "0", "-g", "1", "-pix_fmt", "yuv420p",
                "-colorspace", "bt709", str(path))
        projects[case] = build_benchmark_project(output, case, args.seconds)
        validate_project_for_gpu_capture(projects[case], scale=1,
                                        source_policy="dynamic-audio", gpu_video=True)

    metadata["fixture_sha256"] = {}
    for fixture in (audio, *(output / f"{case}-{index}.mp4"
                             for case, sizes in LAYOUTS.items() for index in range(len(sizes)))):
        with fixture.open("rb") as data:
            metadata["fixture_sha256"][fixture.name] = hashlib.file_digest(data, "sha256").hexdigest()
    write_json(output / "metadata.json", metadata)

    frames = FPS * args.seconds
    samples = {"same": [], "mixed": []}
    for index, case in case_order(args.repeats):
        path = output / f"{index+1}-{case}.mp4"
        print(f"Run {index+1}/{args.repeats}: {case}", flush=True)
        sampler = (MemorySampler(args.memory_interval, nvidia_smi)
                   if args.memory_interval is not None else None)
        try:
            with sampler if sampler is not None else nullcontext():
                started = perf_counter()
                result = export_project_document(
                    projects[case], path, native_exe=worker, fps=FPS, scale=1,
                    ffmpeg=ffmpeg, encoder_selection="nvenc",
                    optimizations=benchmark_optimizations(args.cache),
                )
                elapsed = perf_counter() - started
        finally:
            if sampler is not None:
                write_json(path.with_suffix(".memory.json"), sampler.report())
        report = result.native_report
        # Preserve the raw report even if a correctness check fails.
        write_json(path.with_suffix(".native.json"), report)
        counted = int(run(ffprobe, "-v", "error", "-select_streams", "v:0",
                          "-count_frames", "-show_entries", "stream=nb_read_frames",
                          "-of", "default=noprint_wrappers=1:nokey=1", str(path),
                          timeout=max(180, args.seconds*2)))
        video, blur = validate_report(report, frames, counted)
        if blur.get("cache_mode") != args.cache:
            raise RuntimeError("Worker did not use the requested blur cache mode")
        if args.cache == "bounded_lru" and (blur["peak_cached_layouts"] > 2
                or blur["peak_reserved_bytes_estimate"] > 32 * 1024 * 1024
                or blur["peak_retained_bytes_estimate"] > blur["peak_reserved_bytes_estimate"]):
            raise RuntimeError("Experimental scratch budget exceeded")
        sample = {"case": case, "repeat": index+1, "seconds": elapsed,
                  "wall_fps": frames / elapsed, "frames": counted,
                  "video": video, "blur": blur, "native_report": path.with_suffix(".native.json").name}
        if sampler is not None:
            memory = sampler.report()["summary"]
            sample["memory"] = memory
            sample["memory_report"] = path.with_suffix(".memory.json").name
            if not memory["complete"] or memory["during_samples"] == 0:
                raise RuntimeError("Memory telemetry incomplete; raw samples preserved")
        write_json(path.with_suffix(".sample.json"), sample)
        samples[case].append(sample)
    summary = {case: {"median_seconds": statistics.median(s["seconds"] for s in runs),
                      "median_wall_fps": statistics.median(s["wall_fps"] for s in runs),
                      "samples": runs} for case, runs in samples.items()}
    write_json(output / "summary.json", {"metadata": metadata, "cases": summary})
    print(f"Results: {output / 'summary.json'}")
    return 0


if __name__ == "__main__":
    multiprocessing.freeze_support()
    raise SystemExit(main())
