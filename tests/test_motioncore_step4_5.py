"""Targeted STEP 4 (device/encoder separation) and STEP 5 (D3D11 WARP CPU fallback) tests."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from threading import Event
import unittest

from app.preview.native_canvas_layer_packets import NativeCanvasBgraLayer, NativeCanvasFrame
from app.renderer.ffmpeg_renderer import RenderSettings
from app.renderer.motioncore_capabilities import (
    EncoderProbeResult, choose_encoder, parse_adapter_list, probe_ffmpeg_encoders, vendor_label,
)
from app.renderer.native_gpu_stream import (
    NativeGpuPreflightError, probe_native_gpu, stream_native_canvas_h264,
)


def _worker_path() -> Path | None:
    candidate = Path(__file__).resolve().parents[1] / "native/gpu_export_core/target/release/MusicMotionRenderEngine.exe"
    return candidate if candidate.is_file() else None


class MotionCoreStep4CapabilitiesTests(unittest.TestCase):
    def test_adapter_parsing_and_vendor_labels_support_multi_gpu_and_warp(self):
        adapters = parse_adapter_list([
            {"name": "NVIDIA GeForce RTX 5060", "vendor_id": 0x10DE, "device_id": 1, "luid": 100, "dedicated_video_memory_mb": 8192},
            {"name": "Intel(R) UHD Graphics 770", "vendor_id": 0x8086, "device_id": 2, "luid": 200, "dedicated_video_memory_mb": 128},
            {"name": "AMD Radeon RX 7800 XT", "vendor_id": 0x1002, "device_id": 3, "luid": 300, "dedicated_video_memory_mb": 16384},
        ])
        self.assertEqual([a.vendor_name for a in adapters], ["NVIDIA", "Intel", "AMD"])
        self.assertEqual(vendor_label(0x1414), "Microsoft WARP")

    def test_choose_encoder_auto_vs_explicit_never_substitutes_explicit(self):
        probes = (
            EncoderProbeResult("h264_nvenc", False, "no nvidia"),
            EncoderProbeResult("h264_qsv", False, "no intel"),
            EncoderProbeResult("h264_amf", False, "no amd"),
            EncoderProbeResult("libx264", True, None),
            EncoderProbeResult("libx265", True, None),
        )
        # Auto falls back cleanly to verified CPU libx264
        self.assertEqual(choose_encoder(probes, selection_mode="auto"), "libx264")
        # Explicit selection NEVER silently substitutes libx264
        with self.assertRaisesRegex(RuntimeError, "h264_amf"):
            choose_encoder(probes, requested_codec="h264_amf", selection_mode="explicit")
        self.assertEqual(
            choose_encoder(probes, requested_codec="libx265", selection_mode="explicit"),
            "libx265",
        )

    def test_real_ffmpeg_encoder_probe_reports_cpu_encoders(self):
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            self.skipTest("FFmpeg is required")
        probes = probe_ffmpeg_encoders(ffmpeg, codecs=("libx264", "libx265"))
        by_name = {p.codec: p.available for p in probes}
        self.assertTrue(by_name["libx264"])


class MotionCoreStep5WarpFeasibilityTests(unittest.TestCase):
    def test_real_d3d11_warp_probe_and_short_libx264_output(self):
        worker = _worker_path()
        ffmpeg = shutil.which("ffmpeg")
        ffprobe = shutil.which("ffprobe")
        if not worker or not ffmpeg or not ffprobe:
            self.skipTest("Built MusicMotionRenderEngine.exe, FFmpeg, and FFprobe are required")

        settings = RenderSettings(
            fps=30, video_codec="libx264", crf=23, preset="veryfast",
            output_width=320, output_height=180,
        )
        encoder_info: dict = {}
        adapter_luid = probe_native_gpu(
            worker, settings, cancel_event=Event(),
            ffmpeg=ffmpeg, encoder=encoder_info,
            selection="explicit", compositor_backend="warp",
        )
        self.assertEqual(adapter_luid, 0)
        self.assertEqual(encoder_info.get("compositor_backend"), "warp")
        self.assertEqual(encoder_info.get("name"), "ffmpeg:libx264")
        self.assertIn("Microsoft Basic Render Driver", encoder_info.get("adapter_name", ""))

        # Verify NVENC is explicitly rejected on WARP
        with self.assertRaises(NativeGpuPreflightError):
            probe_native_gpu(
                worker, RenderSettings(fps=30, video_codec="h264_nvenc", output_width=320, output_height=180),
                cancel_event=Event(), ffmpeg=ffmpeg, selection="nvenc", compositor_backend="warp",
            )

        # Real short 15-frame WARP software composition -> libx264 output
        with TemporaryDirectory(prefix="mms-warp-feasibility-") as raw:
            root = Path(raw)
            h264_path = root / "warp_out.h264"
            report_path = root / "warp_report.json"
            # Solid blue BGRA frame (B=200, G=80, R=40, A=255)
            bgra = bytes([200, 80, 40, 255]) * (320 * 180)
            frames = [
                NativeCanvasFrame(
                    width=320, height=180, schema=2,
                    layers=(NativeCanvasBgraLayer("base", 320, 180, bgra),),
                )
                for _ in range(15)
            ]
            report = stream_native_canvas_h264(
                frames,
                executable=worker,
                video_path=h264_path,
                report_path=report_path,
                width=320, height=180, fps=30, duration_seconds=0.5,
                expected_frames=15,
                encoder_arguments=encoder_info["arguments"],
            )
            self.assertEqual(report.get("compositor_backend"), "warp")
            self.assertEqual(report.get("frames_encoded"), 15)
            self.assertTrue(h264_path.is_file() and h264_path.stat().st_size > 0)

            # Verify full decode and exact frame count via FFmpeg/FFprobe
            decoded = subprocess.run(
                [ffmpeg, "-v", "error", "-i", str(h264_path), "-f", "null", "-"],
                capture_output=True,
            )
            self.assertEqual(decoded.returncode, 0, decoded.stderr.decode("utf-8", "replace"))
            probed = subprocess.run(
                [
                    ffprobe, "-v", "error", "-count_frames", "-select_streams", "v:0",
                    "-show_entries", "stream=width,height,nb_read_frames",
                    "-of", "json", str(h264_path),
                ],
                capture_output=True, check=True,
            )
            stream = json.loads(probed.stdout)["streams"][0]
            self.assertEqual((stream["width"], stream["height"]), (320, 180))
            self.assertEqual(int(stream["nb_read_frames"]), 15)


if __name__ == "__main__":
    unittest.main()
