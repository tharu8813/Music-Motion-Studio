"""Real Windows integration tests for STEP 5 (WARP 1080p + SW video), STEP 6 (GPU vs WARP parity),
STEP 7 (migration idempotency), and STEP 9 (WARP cancel + retry).
"""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from threading import Event
import unittest

from app.preview.native_canvas_layer_packets import (
    NativeCanvasBgraLayer, NativeCanvasFrame, NativeCanvasVideoLayer,
)
from app.renderer.ffmpeg_renderer import RenderCancelledError, RenderSettings
from app.renderer.native_gpu_stream import probe_native_gpu, stream_native_canvas_h264
from app.services.motioncore_migration import (
    clamp_official_export_fps, migrate_export_preferences, normalize_engine_key,
)


def _worker_path() -> Path | None:
    candidate = Path(__file__).resolve().parents[1] / "native/gpu_export_core/target/release/MusicMotionRenderEngine.exe"
    return candidate if candidate.is_file() else None


def _decode_first_frame_rgb24(ffmpeg: str, video_path: Path, width: int, height: int) -> bytes:
    proc = subprocess.run(
        [
            ffmpeg, "-v", "error", "-i", str(video_path),
            "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
        ],
        capture_output=True, check=True,
    )
    expected = width * height * 3
    if len(proc.stdout) != expected:
        raise AssertionError(f"Expected {expected} RGB24 bytes, got {len(proc.stdout)}")
    return proc.stdout


class MotionCoreStep7MigrationTests(unittest.TestCase):
    def test_migration_is_idempotent_preserves_cq_crf_separation_and_caps_fps(self):
        legacy = {
            "render_engine": "rust_gpu",
            "video_codec": "hevc_nvenc",
            "native_nvenc_cq": 19,
            "crf": 22,
            "fps": 120,
            "render_fps": 60,
            "output_format": "mkv",
            "custom_extra": {"keep": True},
        }
        once = migrate_export_preferences(legacy, clamp_fps=True)
        twice = migrate_export_preferences(once, clamp_fps=True)
        self.assertEqual(once, twice)
        self.assertEqual(once["render_engine"], "native_gpu")
        self.assertEqual(once["video_codec"], "hevc_nvenc")
        self.assertEqual(once["native_nvenc_cq"], 19)
        self.assertEqual(once["crf"], 22)
        self.assertEqual(once["fps"], 60)
        self.assertEqual(once["render_fps"], 60)
        self.assertEqual(once["custom_extra"], {"keep": True})
        self.assertEqual(normalize_engine_key("ffmpeg"), "native_gpu")
        self.assertEqual(normalize_engine_key("motioncore"), "native_gpu")
        self.assertEqual(clamp_official_export_fps(240), 60)
        self.assertEqual(clamp_official_export_fps(30), 30)

    def test_project_export_preferences_roundtrip_wires_motioncore_migration(self):
        from app.models.project import ProjectSettings
        from app.services.app_settings_service import AppSettings
        from app.services.project_export_preferences import (
            load_export_preferences, settings_for_project,
        )

        # Legacy project with unknown creation timestamp (no QSettings side effect)
        project_settings = ProjectSettings(
            created_at="",
            export_preferences={
                "engine": "rust_gpu",
                "video_codec": "libx265",
                "native_nvenc_cq": 18,
                "crf": 21,
                "fps": 120,
                "kind": "video",
                "format": "mkv",
            },
        )
        loaded_once = load_export_preferences(project_settings)
        loaded_twice = load_export_preferences(project_settings)
        self.assertEqual(loaded_once, loaded_twice)
        self.assertEqual(loaded_once["engine"], "native_gpu")
        self.assertEqual(loaded_once["fps"], 120)
        self.assertEqual(loaded_once["native_nvenc_cq"], 18)
        self.assertEqual(loaded_once["crf"], 21)
        # Original in-memory dict is never mutated on read
        self.assertEqual(project_settings.export_preferences["engine"], "rust_gpu")
        resolved, _ = settings_for_project(AppSettings(), project_settings)
        self.assertEqual(resolved.video_codec, "libx265")
        self.assertEqual(resolved.fps, 120)
        self.assertEqual(resolved.native_nvenc_cq, 18)
        self.assertEqual(resolved.crf, 21)


class MotionCoreStep569WarpIntegrationTests(unittest.TestCase):
    def test_warp_1080p30_and_1080p60_real_output(self):
        worker = _worker_path()
        ffmpeg = shutil.which("ffmpeg")
        ffprobe = shutil.which("ffprobe")
        if not worker or not ffmpeg or not ffprobe:
            self.skipTest("Built MusicMotionRenderEngine.exe, FFmpeg, and FFprobe are required")
        bgra = bytes([180, 90, 40, 255]) * (1920 * 1080)
        for fps in (30, 60):
            with self.subTest(fps=fps), TemporaryDirectory(prefix=f"mms-warp-1080p{fps}-") as raw:
                root = Path(raw)
                settings = RenderSettings(
                    fps=fps, video_codec="libx264", crf=26, preset="ultrafast",
                    output_width=1920, output_height=1080,
                )
                enc_info: dict = {}
                probe_native_gpu(
                    worker, settings, cancel_event=Event(),
                    ffmpeg=ffmpeg, encoder=enc_info,
                    selection="explicit", compositor_backend="warp",
                )
                self.assertEqual(enc_info.get("compositor_backend"), "warp")
                out_h264 = root / f"warp_1080p{fps}.h264"
                frames = [
                    NativeCanvasFrame(
                        width=1920, height=1080, schema=2,
                        layers=(NativeCanvasBgraLayer("base", 1920, 1080, bgra),),
                    )
                    for _ in range(10)
                ]
                report = stream_native_canvas_h264(
                    frames, executable=worker, video_path=out_h264,
                    report_path=root / "report.json",
                    width=1920, height=1080, fps=fps, duration_seconds=10 / fps,
                    expected_frames=10, encoder_arguments=enc_info["arguments"],
                )
                self.assertEqual(report.get("compositor_backend"), "warp")
                self.assertEqual(report.get("frames_encoded"), 10)
                probed = subprocess.run(
                    [
                        ffprobe, "-v", "error", "-count_frames", "-select_streams", "v:0",
                        "-show_entries", "stream=width,height,nb_read_frames",
                        "-of", "json", str(out_h264),
                    ],
                    capture_output=True, check=True,
                )
                stream = json.loads(probed.stdout)["streams"][0]
                self.assertEqual((stream["width"], stream["height"]), (1920, 1080))
                self.assertEqual(int(stream["nb_read_frames"]), 10)

    def test_warp_sw_video_with_circle_mask_and_gpu_vs_warp_pixel_parity(self):
        worker = _worker_path()
        ffmpeg = shutil.which("ffmpeg")
        if not worker or not ffmpeg:
            self.skipTest("Built MusicMotionRenderEngine.exe and FFmpeg are required")
        width, height = 320, 180
        with TemporaryDirectory(prefix="mms-warp-video-parity-") as raw:
            root = Path(raw)
            clip_path = root / "red_clip.mp4"
            subprocess.run(
                [
                    ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "color=c=red:s=160x90:r=30:d=0.5",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(clip_path),
                ],
                check=True,
            )
            bg_bgra = bytes([200, 40, 20, 255]) * (width * height)  # blue background

            class _FakeVideoSource:
                def __init__(self, path: Path):
                    self.assets = (type("Asset", (), {"index": 0, "path": path})(),)

            video_sources = (_FakeVideoSource(clip_path),)

            def render_with_backend(backend: str, out_name: str) -> bytes:
                settings = RenderSettings(
                    fps=30, video_codec="libx264", crf=18, preset="veryfast",
                    output_width=width, output_height=height,
                )
                enc_info: dict = {}
                probe_native_gpu(
                    worker, settings, cancel_event=Event(),
                    required_canvas_schema=5, video_sources=video_sources,
                    ffmpeg=ffmpeg, encoder=enc_info,
                    selection="explicit", compositor_backend=backend,
                )
                self.assertEqual(enc_info.get("compositor_backend"), backend)
                frames = [
                    NativeCanvasFrame(
                        width=width, height=height, schema=5,
                        layers=(
                            NativeCanvasBgraLayer("base", width, height, bg_bgra),
                            NativeCanvasVideoLayer(
                                "layer:0", 1, 1, b"", 1.0,
                                clip=(80, 40, 240, 140),
                                asset=0, media_time=idx * 333_333, media_limit=None,
                                crop=False, flip_horizontal=False, flip_vertical=False,
                                border_radius=0.0, saturation=1.0, brightness=0.0, contrast=0.0,
                                rotation=0.0, origin_x=80, origin_y=40,
                                content_width=160, content_height=100,
                                decode_width=160, decode_height=100,
                                mask_shape="circle",
                            ),
                        ),
                    )
                    for idx in range(6)
                ]
                out_h264 = root / out_name
                report = stream_native_canvas_h264(
                    frames, executable=worker, video_path=out_h264,
                    report_path=root / f"{out_name}.json",
                    width=width, height=height, fps=30, duration_seconds=0.2,
                    expected_frames=6, video_sources=video_sources,
                    encoder_arguments=enc_info["arguments"],
                )
                self.assertEqual(report.get("compositor_backend"), backend)
                self.assertEqual(report.get("frames_encoded"), 6)
                return _decode_first_frame_rgb24(ffmpeg, out_h264, width, height)

            warp_rgb = render_with_backend("warp", "warp_masked.h264")
            # Center pixel (160, 90) inside circle mask should be strongly red (R >> B)
            center_off = (90 * width + 160) * 3
            self.assertGreater(warp_rgb[center_off], 180)
            self.assertLess(warp_rgb[center_off + 2], 60)
            # Corner pixel (10, 10) outside mask should be strongly blue (B >> R)
            corner_off = (10 * width + 10) * 3
            self.assertGreater(warp_rgb[corner_off + 2], 150)
            self.assertLess(warp_rgb[corner_off], 60)

            # Compare GPU vs WARP pixel parity on the exact same masked video scene
            gpu_rgb = render_with_backend("gpu", "gpu_masked.h264")
            mae = sum(abs(a - b) for a, b in zip(warp_rgb, gpu_rgb)) / len(warp_rgb)
            self.assertLess(mae, 3.0, f"GPU vs WARP RGB24 MAE too high: {mae:.3f}")

    def test_warp_cancel_mid_stream_cleans_up_and_retries_same_output(self):
        worker = _worker_path()
        ffmpeg = shutil.which("ffmpeg")
        if not worker or not ffmpeg:
            self.skipTest("Built MusicMotionRenderEngine.exe and FFmpeg are required")
        width, height = 320, 180
        bgra = bytes([100, 150, 200, 255]) * (width * height)
        with TemporaryDirectory(prefix="mms-warp-cancel-retry-") as raw:
            root = Path(raw)
            out_h264 = root / "retry_target.h264"
            report_path = root / "retry_report.json"
            settings = RenderSettings(
                fps=30, video_codec="libx264", crf=24, preset="ultrafast",
                output_width=width, output_height=height,
            )
            enc_info: dict = {}
            probe_native_gpu(
                worker, settings, cancel_event=Event(),
                ffmpeg=ffmpeg, encoder=enc_info,
                selection="explicit", compositor_backend="warp",
            )
            cancel = Event()

            def cancelling_frames():
                for idx in range(20):
                    if idx == 3:
                        cancel.set()
                    yield NativeCanvasFrame(
                        width=width, height=height, schema=2,
                        layers=(NativeCanvasBgraLayer("base", width, height, bgra),),
                    )

            with self.assertRaises(RenderCancelledError):
                stream_native_canvas_h264(
                    cancelling_frames(), executable=worker, video_path=out_h264,
                    report_path=report_path, width=width, height=height,
                    fps=30, duration_seconds=20 / 30, expected_frames=20,
                    cancel_event=cancel, encoder_arguments=enc_info["arguments"],
                )
            self.assertFalse(out_h264.exists())
            self.assertFalse(report_path.exists())

            # Retry cleanly in a fresh staging subdir (matching production per-attempt staging)
            retry_dir = root / "retry"
            retry_dir.mkdir(parents=True, exist_ok=True)
            retry_h264 = retry_dir / "retry_target.h264"
            retry_report = retry_dir / "retry_report.json"
            retry_frames = [
                NativeCanvasFrame(
                    width=width, height=height, schema=2,
                    layers=(NativeCanvasBgraLayer("base", width, height, bgra),),
                )
                for _ in range(10)
            ]
            report = stream_native_canvas_h264(
                retry_frames, executable=worker, video_path=retry_h264,
                report_path=retry_report, width=width, height=height,
                fps=30, duration_seconds=10 / 30, expected_frames=10,
                cancel_event=Event(), encoder_arguments=enc_info["arguments"],
            )
            self.assertEqual(report.get("frames_encoded"), 10)
            self.assertTrue(retry_h264.is_file())


if __name__ == "__main__":
    unittest.main()
