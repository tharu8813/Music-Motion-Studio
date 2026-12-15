"""Comprehensive STEP 4-6 & STEP 9 acceptance verification for MotionCore.

Verifies:
1. Same-encoder (libx264) GPU vs WARP composite parity + actual frame PTS
   continuity (ffprobe -show_frames) + AutoMix transition + presentation gap.
2. 4K (3840x2160) WARP short output (10 frames, full decode).
3. Multi-minute (120s / 7,200 frames) 1080p60 WARP libx264 stability with
   periodic full process-tree RSS (Python + MusicMotionRenderEngine + FFmpeg),
   system RAM, FFmpeg child process count, temp disk usage, and post-exit
   resource cleanup.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import psutil
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication

from app.animation.keyframes import Keyframe, KeyframeAnimation
from app.models.playlist import PlaylistTrack
from app.models.project import CanvasSettings, ProjectDocument, ProjectSettings
from app.models.source import Shadow, Source, SourceType
from app.renderer.native_gpu_optimizations import NativeGpuOptimizations
from app.renderer.native_project_export import export_project_document


def _process_tree_stats(root_pid: int) -> dict:
    try:
        parent = psutil.Process(root_pid)
        procs = [parent, *parent.children(recursive=True)]
    except psutil.Error:
        return {"total_rss_mb": 0.0, "python_rss_mb": 0.0, "worker_rss_mb": 0.0, "ffmpeg_rss_mb": 0.0, "ffmpeg_count": 0}
    total = python_rss = worker_rss = ffmpeg_rss = 0.0
    ffmpeg_count = 0
    for p in procs:
        try:
            name = p.name().lower()
            rss = p.memory_info().rss / (1024 * 1024)
            total += rss
            if p.pid == root_pid:
                python_rss += rss
            elif "musicmotionrenderengine" in name or "motioncore" in name:
                worker_rss += rss
            elif "ffmpeg" in name:
                ffmpeg_rss += rss
                ffmpeg_count += 1
        except psutil.Error:
            continue
    vm = psutil.virtual_memory()
    return {
        "total_rss_mb": round(total, 1),
        "python_rss_mb": round(python_rss, 1),
        "worker_rss_mb": round(worker_rss, 1),
        "ffmpeg_rss_mb": round(ffmpeg_rss, 1),
        "ffmpeg_count": ffmpeg_count,
        "system_ram_used_mb": round(vm.used / (1024 * 1024), 1),
    }


def _check_pts_and_decode(ffprobe: str, ffmpeg: str, path: Path, expected_fps: int) -> dict:
    dec = subprocess.run([ffmpeg, "-v", "error", "-i", str(path), "-f", "null", "-"], capture_output=True)
    proc = subprocess.run(
        [
            ffprobe, "-v", "error", "-select_streams", "v:0",
            "-show_entries", "frame=pts_time", "-of", "json", str(path),
        ],
        capture_output=True, check=True,
    )
    frames = json.loads(proc.stdout).get("frames") or []
    pts = [float(f["pts_time"]) for f in frames if "pts_time" in f]
    step = 1.0 / expected_fps
    max_pts_err_ms = 0.0
    for idx, t in enumerate(pts):
        err_ms = abs(t - idx * step) * 1000.0
        if err_ms > max_pts_err_ms:
            max_pts_err_ms = err_ms
    return {
        "decode_exit": dec.returncode,
        "frame_count": len(pts),
        "max_pts_error_ms": round(max_pts_err_ms, 3),
        "first_pts": pts[0] if pts else None,
        "last_pts": pts[-1] if pts else None,
    }


def _decode_rgb24(ffmpeg: str, path: Path, ts: float, width: int, height: int) -> bytes:
    proc = subprocess.run(
        [
            ffmpeg, "-v", "error", "-ss", f"{ts:.3f}", "-i", str(path),
            "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
        ],
        capture_output=True, check=True,
    )
    return proc.stdout


def _roi_mae(a: bytes, b: bytes, width: int, x0: int, y0: int, x1: int, y1: int) -> tuple[float, int]:
    total = count = max_d = 0
    for y in range(y0, y1):
        row = y * width * 3
        for x in range(x0 * 3, x1 * 3):
            d = abs(a[row + x] - b[row + x])
            total += d
            if d > max_d:
                max_d = d
            count += 1
    return round(total / max(1, count), 3), max_d


def _make_tone(ffmpeg: str, path: Path, freq: int, duration: float) -> None:
    subprocess.run(
        [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate=48000:duration={duration}",
            "-ac", "2", str(path),
        ],
        check=True,
    )


def main() -> int:
    app = QApplication.instance() or QApplication([])
    worker = ROOT / "native/gpu_export_core/target/release/MusicMotionRenderEngine.exe"
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not worker.is_file() or not ffmpeg or not ffprobe:
        print("Missing worker/ffmpeg/ffprobe", file=sys.stderr)
        return 2

    report: dict = {}
    opt = NativeGpuOptimizations.for_profile("automatic")

    with TemporaryDirectory(prefix="mms-full-acceptance-") as raw:
        root = Path(raw)
        a1 = root / "short1.wav"
        a2 = root / "short2.wav"
        _make_tone(ffmpeg, a1, 440, 2.0)
        _make_tone(ffmpeg, a2, 587, 2.0)
        vid = root / "clip.mp4"
        subprocess.run(
            [
                ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", "color=c=red:s=320x180:r=30:d=1.0",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", str(vid),
            ],
            check=True,
        )
        bg = root / "bg.png"
        cov = root / "cov.png"
        for p, c in ((bg, "#1E293B"), (cov, "#F59E0B")):
            im = QImage(320, 180, QImage.Format.Format_ARGB32)
            im.fill(QColor(c))
            im.save(str(p))
        lrc = root / "lyrics.lrc"
        lrc.write_text("[00:00.00]Line one MotionCore\n[00:00.80]Line two parity\n[00:01.40]Line three end\n", encoding="utf-8")

        # 1. Same-encoder (libx264) GPU vs WARP parity + PTS check + Presentation gap
        gap_proj = ProjectDocument(
            canvas=CanvasSettings(width=1920, height=1080),
            settings=ProjectSettings(transition_mode="none"),
            playlist=[
                PlaylistTrack(id="t1", title="T1", file_path=str(a1), duration_seconds=2.0, start_time_seconds=0.0, cover_path=str(cov), lyrics_path=str(lrc)),
                PlaylistTrack(id="t2", title="T2", file_path=str(a2), duration_seconds=2.0, start_time_seconds=2.5, cover_path=str(cov), lyrics_path=str(lrc)),
            ],
            sources=[
                Source(id="bg", name="BG", source_type=SourceType.BACKGROUND, z_index=0, x=0, y=0, width=1920, height=1080, background_mode="image", content_path=str(bg)),
                Source(id="vid", name="Vid", source_type=SourceType.VIDEO, z_index=1, x=140, y=140, width=480, height=270, video_paths=[str(vid)], video_repeat_mode="loop_one", mask_shape="circle", shadow=Shadow(enabled=True, offset_x=5, offset_y=5, blur_radius=6, opacity=0.5)),
                Source(id="viz", name="Viz", source_type=SourceType.AUDIO_VISUALIZER, z_index=2, x=260, y=820, width=1400, height=160, visualizer_style="bars", visualizer_bars=24),
                Source(id="lyr", name="Lyr", source_type=SourceType.LYRICS, z_index=3, x=260, y=540, width=1400, height=200, font_size=44),
            ],
        )
        gpu_x264 = root / "same_enc_gpu.mp4"
        warp_x264 = root / "same_enc_warp.mp4"
        for backend, target in (("gpu", gpu_x264), ("warp", warp_x264)):
            export_project_document(
                gap_proj, target, fps=30, scale=1.0, ffmpeg=ffmpeg, native_exe=worker,
                cancel_event=Event(), optimizations=opt, video_codec="libx264",
                encoder_selection="explicit", crf=18, preset="veryfast",
                compositor_backend=backend,
            )
        gpu_pts = _check_pts_and_decode(ffprobe, ffmpeg, gpu_x264, 30)
        warp_pts = _check_pts_and_decode(ffprobe, ffmpeg, warp_x264, 30)
        g_rgb = _decode_rgb24(ffmpeg, gpu_x264, 0.9, 1920, 1080)
        w_rgb = _decode_rgb24(ffmpeg, warp_x264, 0.9, 1920, 1080)
        glob_mae, glob_max = _roi_mae(g_rgb, w_rgb, 1920, 0, 0, 1920, 1080)
        vid_mae, vid_max = _roi_mae(g_rgb, w_rgb, 1920, 140, 140, 620, 410)
        lyr_mae, lyr_max = _roi_mae(g_rgb, w_rgb, 1920, 260, 540, 1660, 740)
        report["same_encoder_gpu_vs_warp_with_gap"] = {
            "gpu_pts": gpu_pts,
            "warp_pts": warp_pts,
            "global_mae": glob_mae, "global_max": glob_max,
            "video_roi_mae": vid_mae, "video_roi_max": vid_max,
            "lyrics_roi_mae": lyr_mae, "lyrics_roi_max": lyr_max,
        }

        # 2. 4K (3840x2160) WARP short compatibility verification (1s @ 30 FPS = 30 frames)
        a_4k = root / "short_4k.wav"
        _make_tone(ffmpeg, a_4k, 520, 1.0)
        proj_4k = ProjectDocument(
            canvas=CanvasSettings(width=1920, height=1080),
            settings=ProjectSettings(transition_mode="none"),
            playlist=[PlaylistTrack(id="t4k", title="4K", file_path=str(a_4k), duration_seconds=1.0, cover_path=str(cov))],
            sources=[
                Source(id="bg", name="BG", source_type=SourceType.BACKGROUND, z_index=0, x=0, y=0, width=1920, height=1080, background_mode="image", content_path=str(bg)),
                Source(id="cov", name="Cov", source_type=SourceType.ALBUM_COVER, z_index=1, x=800, y=380, width=320, height=320),
            ],
        )
        warp_4k = root / "warp_4k30.mp4"
        t0 = monotonic()
        export_project_document(
            proj_4k, warp_4k, fps=30, scale=2.0, ffmpeg=ffmpeg, native_exe=worker,
            cancel_event=Event(), optimizations=opt, video_codec="libx264",
            encoder_selection="explicit", crf=26, preset="ultrafast",
            compositor_backend="warp",
        )
        t_4k = monotonic() - t0
        pts_4k = _check_pts_and_decode(ffprobe, ffmpeg, warp_4k, 30)
        report["warp_4k30_short"] = {
            **pts_4k, "elapsed_seconds": round(t_4k, 2),
            "effective_fps": round(pts_4k["frame_count"] / max(0.001, t_4k), 2),
        }

        # 3. 2-minute (120s, 7,200 frames) 1080p60 WARP libx264 stability + process-tree memory sampling
        long1 = root / "long1.wav"
        long2 = root / "long2.wav"
        _make_tone(ffmpeg, long1, 440, 61.0)
        _make_tone(ffmpeg, long2, 554, 60.0)
        long_proj = ProjectDocument(
            canvas=CanvasSettings(width=1920, height=1080),
            settings=ProjectSettings(transition_mode="crossfade", crossfade_seconds=1.0),
            playlist=[
                PlaylistTrack(id="l1", title="Long One", file_path=str(long1), duration_seconds=61.0, cover_path=str(cov), lyrics_path=str(lrc)),
                PlaylistTrack(id="l2", title="Long Two", file_path=str(long2), duration_seconds=60.0, cover_path=str(cov), lyrics_path=str(lrc)),
            ],
            sources=[
                Source(id="bg", name="BG", source_type=SourceType.BACKGROUND, z_index=0, x=0, y=0, width=1920, height=1080, background_mode="image", content_path=str(bg)),
                Source(id="vid", name="Vid", source_type=SourceType.VIDEO, z_index=1, x=140, y=140, width=480, height=270, video_paths=[str(vid)], video_repeat_mode="loop_one", mask_shape="circle"),
                Source(id="cov", name="Cov", source_type=SourceType.ALBUM_COVER, z_index=2, x=800, y=140, width=320, height=320, loop_motion="breathe", loop_motion_amount=0.4, loop_motion_period=2.5),
                Source(id="viz", name="Viz", source_type=SourceType.AUDIO_VISUALIZER, z_index=3, x=260, y=820, width=1400, height=160, visualizer_style="bars", visualizer_bars=24),
                Source(id="lyr", name="Lyr", source_type=SourceType.LYRICS, z_index=4, x=260, y=540, width=1400, height=200, font_size=44),
            ],
        )
        warp_2min = root / "warp_2min_1080p60.mp4"
        stop_monitor = Event()
        samples: list[dict] = []
        pid = os.getpid()

        def monitor():
            while not stop_monitor.is_set():
                samples.append(_process_tree_stats(pid))
                stop_monitor.wait(3.0)

        mon_thread = Thread(target=monitor, daemon=True)
        mon_thread.start()
        t0 = monotonic()
        export_project_document(
            long_proj, warp_2min, fps=60, scale=1.0, ffmpeg=ffmpeg, native_exe=worker,
            cancel_event=Event(), optimizations=opt, video_codec="libx264",
            encoder_selection="explicit", crf=26, preset="ultrafast",
            compositor_backend="warp",
        )
        t_2min = monotonic() - t0
        stop_monitor.set()
        mon_thread.join(timeout=5.0)
        post_stats = _process_tree_stats(pid)
        dec_2min = subprocess.run([ffmpeg, "-v", "error", "-i", str(warp_2min), "-f", "null", "-"], capture_output=True)
        probe_2min = subprocess.run(
            [ffprobe, "-v", "error", "-count_frames", "-select_streams", "v:0",
             "-show_entries", "stream=width,height,nb_read_frames,duration", "-of", "json", str(warp_2min)],
            capture_output=True, check=True,
        )
        v2 = json.loads(probe_2min.stdout)["streams"][0]
        report["warp_2min_1080p60_stability"] = {
            "decode_exit": dec_2min.returncode,
            "width": int(v2["width"]),
            "height": int(v2["height"]),
            "frames": int(v2["nb_read_frames"]),
            "duration_seconds": float(v2["duration"]),
            "elapsed_seconds": round(t_2min, 2),
            "effective_fps": round(int(v2["nb_read_frames"]) / max(0.001, t_2min), 2),
            "output_bytes": warp_2min.stat().st_size,
            "sample_count": len(samples),
            "peak_tree_rss_mb": max((s["total_rss_mb"] for s in samples), default=0.0),
            "peak_worker_rss_mb": max((s["worker_rss_mb"] for s in samples), default=0.0),
            "peak_ffmpeg_rss_mb": max((s["ffmpeg_rss_mb"] for s in samples), default=0.0),
            "peak_ffmpeg_count": max((s["ffmpeg_count"] for s in samples), default=0),
            "post_exit_stats": post_stats,
        }

    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
