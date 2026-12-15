"""STEP 6 & STEP 9 representative composite project E2E verification for MotionCore.

Runs a reproducible multi-track project (2 audio tracks with Crossfade, album art,
background image, 2 video sources including cover+mask/border/shadow/blur and
contain, lyrics cascade, visualizer, keyframes, loop motion) through the REAL
production ``export_project_document`` pipeline across GPU (NVENC/libx264) and
WARP (libx264/libx265) and MP4/MOV/MKV containers.

Measures frame count, PTS, audio/video durations, full decode status, global and
ROI RGB24 pixel parity (GPU vs WARP), and process RSS / child process cleanup.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication

from app.animation.keyframes import Keyframe, KeyframeAnimation
from app.models.playlist import PlaylistTrack
from app.models.project import CanvasSettings, ProjectDocument, ProjectSettings
from app.models.source import Shadow, Source, SourceType
from app.renderer.native_gpu_optimizations import NativeGpuOptimizations
from app.renderer.native_project_export import export_project_document


def _make_media(root: Path, ffmpeg: str) -> dict[str, Path]:
    audio1 = root / "track1.wav"
    audio2 = root / "track2.wav"
    for path, freq in ((audio1, 440), (audio2, 660)):
        subprocess.run(
            [
                ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate=48000:duration=2.0",
                "-ac", "2", str(path),
            ],
            check=True,
        )
    vid1 = root / "clip_red.mp4"
    vid2 = root / "clip_green.mkv"
    subprocess.run(
        [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "color=c=red:s=320x180:r=30:d=1.0",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(vid1),
        ],
        check=True,
    )
    # Non-H.264 MKV to exercise SW video normalization in the composite project too
    subprocess.run(
        [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "color=c=green:s=320x180:r=24:d=1.0",
            "-c:v", "mpeg4", "-pix_fmt", "yuv420p", str(vid2),
        ],
        check=True,
    )
    bg_img = root / "bg.png"
    cover1 = root / "cover1.png"
    cover2 = root / "cover2.png"
    for path, color in ((bg_img, "#18243D"), (cover1, "#D97706"), (cover2, "#059669")):
        img = QImage(320, 180, QImage.Format.Format_ARGB32)
        img.fill(QColor(color))
        img.save(str(path))
    lrc1 = root / "track1.lrc"
    lrc1.write_text("[00:00.00]First line MotionCore\n[00:00.80]Second line cascade\n", encoding="utf-8")
    lrc2 = root / "track2.lrc"
    lrc2.write_text("[00:00.00]Track two chorus\n[00:00.80]Final line verify\n", encoding="utf-8")
    return {
        "audio1": audio1, "audio2": audio2,
        "vid1": vid1, "vid2": vid2,
        "bg": bg_img, "cover1": cover1, "cover2": cover2,
        "lrc1": lrc1, "lrc2": lrc2,
    }


def _build_composite_project(media: dict[str, Path]) -> ProjectDocument:
    project = ProjectDocument(
        canvas=CanvasSettings(width=1920, height=1080),
        settings=ProjectSettings(
            transition_mode="crossfade",
            crossfade_seconds=0.5,
        ),
        playlist=[
            PlaylistTrack(
                id="t1", title="Track One", artist="MotionCore",
                file_path=str(media["audio1"]), duration_seconds=2.0,
                cover_path=str(media["cover1"]), lyrics_path=str(media["lrc1"]),
            ),
            PlaylistTrack(
                id="t2", title="Track Two", artist="MotionCore",
                file_path=str(media["audio2"]), duration_seconds=2.0,
                cover_path=str(media["cover2"]), lyrics_path=str(media["lrc2"]),
            ),
        ],
    )
    kf = KeyframeAnimation(
        mode="global",
        global_curves={
            "x": [Keyframe(0.0, 100.0, "linear"), Keyframe(3.5, 220.0, "linear")],
        },
    )
    project.sources = [
        Source(
            id="bg", name="Background", source_type=SourceType.BACKGROUND,
            z_index=0, x=0, y=0, width=1920, height=1080,
            background_mode="image", content_path=str(media["bg"]),
            background_bass_reactive=True, background_bass_strength=0.05,
        ),
        Source(
            id="vid1", name="VideoCoverMask", source_type=SourceType.VIDEO,
            z_index=1, x=120, y=140, width=480, height=270,
            video_paths=[str(media["vid1"])], video_repeat_mode="loop_one",
            image_fit_mode="cover", mask_shape="circle",
            frame_width=6.0, frame_color="#FFFFFF",
            blur=2.0,
            shadow=Shadow(enabled=True, offset_x=6, offset_y=6, blur_radius=8, opacity=0.5),
            keyframes=kf,
        ),
        Source(
            id="vid2", name="VideoContainMkv", source_type=SourceType.VIDEO,
            z_index=2, x=1280, y=140, width=480, height=360,
            video_paths=[str(media["vid2"])], video_repeat_mode="loop_one",
            image_fit_mode="contain",
        ),
        Source(
            id="cover", name="AlbumCover", source_type=SourceType.ALBUM_COVER,
            z_index=3, x=800, y=140, width=320, height=320,
            loop_motion="breathe", loop_motion_amount=0.5, loop_motion_period=2.0,
        ),
        Source(
            id="viz", name="Visualizer", source_type=SourceType.AUDIO_VISUALIZER,
            z_index=4, x=260, y=820, width=1400, height=180,
            visualizer_style="bars", visualizer_bars=32,
        ),
        Source(
            id="lyrics", name="Lyrics", source_type=SourceType.LYRICS,
            z_index=5, x=260, y=540, width=1400, height=220,
            font_size=44,
        ),
    ]
    return project


def _probe_output(ffprobe: str, ffmpeg: str, path: Path) -> dict:
    decoded = subprocess.run(
        [ffmpeg, "-v", "error", "-i", str(path), "-f", "null", "-"],
        capture_output=True,
    )
    probed = subprocess.run(
        [
            ffprobe, "-v", "error", "-count_frames",
            "-show_entries", "stream=codec_type,codec_name,width,height,nb_read_frames,duration:format=duration",
            "-of", "json", str(path),
        ],
        capture_output=True, check=True,
    )
    payload = json.loads(probed.stdout)
    v = next(s for s in payload["streams"] if s["codec_type"] == "video")
    a = next(s for s in payload["streams"] if s["codec_type"] == "audio")
    return {
        "decode_exit": decoded.returncode,
        "width": int(v["width"]),
        "height": int(v["height"]),
        "video_codec": v["codec_name"],
        "video_frames": int(v["nb_read_frames"]),
        "video_duration": float(v.get("duration") or payload["format"]["duration"]),
        "audio_duration": float(a.get("duration") or payload["format"]["duration"]),
        "bytes": path.stat().st_size,
    }


def _decode_frame_rgb24(ffmpeg: str, path: Path, timestamp: float, width: int, height: int) -> bytes:
    proc = subprocess.run(
        [
            ffmpeg, "-v", "error", "-ss", f"{timestamp:.3f}", "-i", str(path),
            "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
        ],
        capture_output=True, check=True,
    )
    return proc.stdout


def _roi_mae(rgb_a: bytes, rgb_b: bytes, width: int, x0: int, y0: int, x1: int, y1: int) -> tuple[float, int]:
    total = 0
    count = 0
    max_diff = 0
    for y in range(y0, y1):
        row = y * width * 3
        for x in range(x0 * 3, x1 * 3):
            diff = abs(rgb_a[row + x] - rgb_b[row + x])
            total += diff
            if diff > max_diff:
                max_diff = diff
            count += 1
    return total / max(1, count), max_diff


def _rss_mb() -> float:
    try:
        import psutil
        return psutil.Process(os.getpid()).memory_info().rss / (1024 * 1024)
    except Exception:
        return -1.0


def main() -> int:
    app = QApplication.instance() or QApplication([])
    worker = ROOT / "native/gpu_export_core/target/release/MusicMotionRenderEngine.exe"
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not worker.is_file() or not ffmpeg or not ffprobe:
        print("Missing MusicMotionRenderEngine.exe, ffmpeg, or ffprobe", file=sys.stderr)
        return 2

    results: dict[str, dict] = {}
    with TemporaryDirectory(prefix="mms-composite-e2e-") as raw:
        root = Path(raw)
        media = _make_media(root, ffmpeg)
        project = _build_composite_project(media)
        opt = NativeGpuOptimizations.for_profile("automatic")

        cases = [
            ("gpu_nvenc_1080p30_mp4", "gpu", "h264_nvenc", "nvenc", 30, 1.0, "out_gpu_1080p30.mp4"),
            ("gpu_libx264_1080p30_mov", "gpu", "libx264", "explicit", 30, 1.0, "out_gpu_1080p30.mov"),
            ("warp_libx264_1080p30_mp4", "warp", "libx264", "explicit", 30, 1.0, "out_warp_1080p30.mp4"),
            ("warp_libx265_1080p30_mkv", "warp", "libx265", "explicit", 30, 1.0, "out_warp_1080p30.mkv"),
            ("warp_libx264_1080p60_mp4", "warp", "libx264", "explicit", 60, 1.0, "out_warp_1080p60.mp4"),
            ("gpu_nvenc_4k60_mp4", "gpu", "h264_nvenc", "nvenc", 60, 2.0, "out_gpu_4k60.mp4"),
        ]
        outputs: dict[str, Path] = {}
        for label, backend, codec, selection, fps, scale, filename in cases:
            out_path = root / filename
            rss_before = _rss_mb()
            t0 = monotonic()
            runtime_seen: list[dict] = []
            export_project_document(
                project, out_path, fps=fps, scale=scale,
                ffmpeg=ffmpeg, native_exe=worker,
                cancel_event=Event(), optimizations=opt,
                video_codec=codec, encoder_selection=selection,
                crf=24, preset="ultrafast",
                compositor_backend=backend,
                runtime_info_callback=runtime_seen.append,
            )
            elapsed = monotonic() - t0
            rss_after = _rss_mb()
            probe = _probe_output(ffprobe, ffmpeg, out_path)
            if not runtime_seen or runtime_seen[-1].get("compositor_backend") != backend:
                raise AssertionError(
                    f"{label}: expected compositor_backend={backend!r}, got {runtime_seen!r}"
                )
            results[label] = {
                **probe,
                "elapsed_seconds": round(elapsed, 2),
                "effective_fps": round(probe["video_frames"] / max(0.001, elapsed), 2),
                "rss_before_mb": round(rss_before, 1),
                "rss_after_mb": round(rss_after, 1),
                "runtime_info": runtime_seen[-1] if runtime_seen else {},
            }
            outputs[label] = out_path

        # GPU vs WARP pixel parity at t=0.5s (track 1) and t=2.2s (track 2 after crossfade)
        parity = {}
        for tag, ts in (("t0.5_track1", 0.5), ("t2.2_track2", 2.2)):
            gpu_rgb = _decode_frame_rgb24(ffmpeg, outputs["gpu_nvenc_1080p30_mp4"], ts, 1920, 1080)
            warp_rgb = _decode_frame_rgb24(ffmpeg, outputs["warp_libx264_1080p30_mp4"], ts, 1920, 1080)
            global_mae, global_max = _roi_mae(gpu_rgb, warp_rgb, 1920, 0, 0, 1920, 1080)
            vid_mae, vid_max = _roi_mae(gpu_rgb, warp_rgb, 1920, 120, 140, 600, 410)
            lyrics_mae, lyrics_max = _roi_mae(gpu_rgb, warp_rgb, 1920, 260, 540, 1660, 760)
            parity[tag] = {
                "global_mae": round(global_mae, 3), "global_max": global_max,
                "video_roi_mae": round(vid_mae, 3), "video_roi_max": vid_max,
                "lyrics_roi_mae": round(lyrics_mae, 3), "lyrics_roi_max": lyrics_max,
            }
        results["gpu_vs_warp_parity"] = parity

    print(json.dumps(results, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
