"""Targeted STEP 3 regressions for MotionCore legacy feature migration."""
from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from threading import Event
import unittest

from app.models.playlist import PlaylistTrack
from app.models.project import ProjectDocument
from app.models.source import Source, SourceType
from app.renderer.ffmpeg_renderer import RenderError
from app.renderer.native_project_support import resolve_project_frame, validate_project_for_gpu_capture
from app.renderer.native_project_video import (
    _contain_inner_rect, native_video_setting_issues, prepare_native_video_sources,
)
from app.renderer.native_video_sw_decoder import (
    _is_hdr_or_high_bit_depth, _is_vfr, normalize_video_to_sdr_cfr_h264, probe_video_stream,
)
from app.timeline.compiler import compile_playlist
from fractions import Fraction


class MotionCoreStep3Tests(unittest.TestCase):
    def test_presentation_gap_between_tracks_resolves_held_outgoing_track(self):
        project = ProjectDocument()
        project.sources = [Source(id="bg", name="BG", source_type=SourceType.BACKGROUND, x=0, y=0, width=320, height=180)]
        t1 = PlaylistTrack(id="t1", title="One", file_path="a.mp3", duration_seconds=2.0, start_time_seconds=0.0)
        t2 = PlaylistTrack(id="t2", title="Two", file_path="b.mp3", duration_seconds=2.0, start_time_seconds=3.0)
        project.playlist = [t1, t2]
        plan = compile_playlist(project.playlist, enabled_only=True)
        frame = resolve_project_frame(project, 2.5, plan=plan)
        self.assertEqual(frame["track"].id, "t1")
        self.assertAlmostEqual(frame["track_elapsed_seconds"], 2.0)
        self.assertIsNone(frame["junction"])

    def test_contain_fit_mode_supported_for_plain_video_and_preserves_aspect_ratio(self):
        plain = Source(
            id="v1", name="Video", source_type=SourceType.VIDEO,
            x=0, y=0, width=400, height=400, video_paths=["clip.mp4"],
            image_fit_mode="contain",
        )
        self.assertEqual(native_video_setting_issues(plain), ())
        # 16:9 inside 400x400 -> 400x225 centered vertically
        self.assertEqual(_contain_inner_rect((0, 0, 400, 400), 1920, 1080), (0, 88, 400, 225))
        # 9:16 inside 400x400 -> 225x400 centered horizontally
        self.assertEqual(_contain_inner_rect((0, 0, 400, 400), 1080, 1920), (88, 0, 225, 400))

        # Contain + mask/frame/blur/shadow/gradient/outline/personal_color are now supported in HLSL.
        masked = Source(
            id="v2", name="Masked", source_type=SourceType.VIDEO,
            x=0, y=0, width=400, height=400, video_paths=["clip.mp4"],
            image_fit_mode="contain", mask_shape="circle",
            frame_width=4.0, outline_width=4.0, blur=4.0,
            personal_color_enabled=True,
        )
        masked.gradient.enabled = True
        masked.shadow.enabled = True
        self.assertEqual(native_video_setting_issues(masked), ())

    def test_hdr_and_high_bit_depth_inputs_are_explicitly_rejected(self):
        self.assertTrue(_is_hdr_or_high_bit_depth("yuv420p10le", "bt709", "bt709", "bt709"))
        self.assertTrue(_is_hdr_or_high_bit_depth("p010le", None, None, None))
        self.assertTrue(_is_hdr_or_high_bit_depth("yuv420p", "bt709", "smpte2084", "bt709"))
        self.assertTrue(_is_hdr_or_high_bit_depth("yuv420p", "bt709", "arib-std-b67", "bt709"))
        self.assertTrue(_is_hdr_or_high_bit_depth("yuv420p", "bt2020nc", "bt709", "bt2020"))
        self.assertFalse(_is_hdr_or_high_bit_depth("yuv420p", "bt709", "bt709", "bt709"))
        self.assertFalse(_is_hdr_or_high_bit_depth("yuv444p", None, None, None))

    def test_vfr_detection_distinguishes_cfr_from_vfr(self):
        self.assertFalse(_is_vfr(Fraction(30, 1), Fraction(30, 1)))
        self.assertFalse(_is_vfr(Fraction(30000, 1001), Fraction(30000, 1001)))
        self.assertTrue(_is_vfr(Fraction(60, 1), Fraction(29, 1)))

    def test_sw_video_decoder_normalizes_non_h264_mkv_to_sdr_cfr_h264_in_staging(self):
        ffmpeg = shutil.which("ffmpeg")
        ffprobe = shutil.which("ffprobe")
        if not ffmpeg or not ffprobe:
            self.skipTest("FFmpeg and FFprobe are required")
        with TemporaryDirectory(prefix="mms-step3-sw-") as raw:
            root = Path(raw)
            src = root / "sample.mkv"
            staging = root / "staging"
            subprocess.run(
                [
                    ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "color=c=red:s=160x90:r=24:d=0.5",
                    "-c:v", "mpeg4", "-pix_fmt", "yuv420p", str(src),
                ],
                check=True,
            )
            info = probe_video_stream(ffprobe, src, Event())
            self.assertEqual(info.codec_name, "mpeg4")
            self.assertFalse(info.is_direct_dxva_compatible)
            self.assertFalse(info.is_hdr_or_high_bit_depth)
            staged = normalize_video_to_sdr_cfr_h264(
                ffmpeg, info, staging, target_fps=30, cancel=Event(),
            )
            self.assertTrue(staged.is_file())
            normalized = probe_video_stream(ffprobe, staged, Event())
            self.assertEqual(normalized.codec_name, "h264")
            self.assertTrue(normalized.is_direct_dxva_compatible)
            self.assertEqual((normalized.width, normalized.height), (160, 90))
            # Calling again reuses the exact deduplicated staging file without re-encoding
            mtime_before = staged.stat().st_mtime_ns
            staged_again = normalize_video_to_sdr_cfr_h264(
                ffmpeg, info, staging, target_fps=30, cancel=Event(),
            )
            self.assertEqual(staged_again, staged)
            self.assertEqual(staged_again.stat().st_mtime_ns, mtime_before)

    def test_sw_video_decoder_normalizes_hevc_vp9_and_nonzero_start_and_cancellation(self):
        ffmpeg = shutil.which("ffmpeg")
        ffprobe = shutil.which("ffprobe")
        if not ffmpeg or not ffprobe:
            self.skipTest("FFmpeg and FFprobe are required")
        with TemporaryDirectory(prefix="mms-step3-codecs-") as raw:
            root = Path(raw)
            staging = root / "staging"
            for name, ext, codec_args in (
                ("hevc", ".mp4", ["-c:v", "libx265", "-pix_fmt", "yuv420p"]),
                ("vp9", ".webm", ["-c:v", "libvpx-vp9", "-pix_fmt", "yuv420p", "-deadline", "realtime"]),
                ("nonzero_start", ".mp4", ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-output_ts_offset", "1.5"]),
            ):
                src = root / f"{name}{ext}"
                gen = subprocess.run(
                    [
                        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                        "-f", "lavfi", "-i", "color=c=green:s=160x90:r=24:d=0.4",
                        *codec_args, str(src),
                    ],
                    capture_output=True,
                )
                if gen.returncode != 0:
                    continue
                info = probe_video_stream(ffprobe, src, Event())
                self.assertFalse(info.is_direct_dxva_compatible, f"{name} should require SW normalization")
                staged = normalize_video_to_sdr_cfr_h264(
                    ffmpeg, info, staging, target_fps=30, cancel=Event(),
                )
                norm = probe_video_stream(ffprobe, staged, Event())
                self.assertTrue(norm.is_direct_dxva_compatible, f"{name} normalized output should be DXVA-ready")
                self.assertAlmostEqual(norm.start_time, 0.0, places=3)

            # Verify pre-cancelled normalization cleans up and raises RenderCancelledError
            from app.renderer.ffmpeg_renderer import RenderCancelledError
            cancel_src = root / "cancel.mkv"
            subprocess.run(
                [
                    ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "color=c=yellow:s=160x90:r=24:d=0.4",
                    "-c:v", "mpeg4", "-pix_fmt", "yuv420p", str(cancel_src),
                ],
                check=True,
            )
            cancel_info = probe_video_stream(ffprobe, cancel_src, Event())
            cancel_event = Event()
            cancel_event.set()
            cancel_staging = root / "cancel_staging"
            with self.assertRaises(RenderCancelledError):
                normalize_video_to_sdr_cfr_h264(
                    ffmpeg, cancel_info, cancel_staging, target_fps=30, cancel=cancel_event,
                )
            self.assertEqual(list(cancel_staging.glob("*.mp4")), [])

    def test_sw_video_decoder_distinguishes_sdr_10bit_from_hdr(self):
        ffmpeg = shutil.which("ffmpeg")
        ffprobe = shutil.which("ffprobe")
        if not ffmpeg or not ffprobe:
            self.skipTest("FFmpeg and FFprobe are required")
        with TemporaryDirectory(prefix="mms-step3-10bit-") as raw:
            root = Path(raw)
            staging = root / "staging"
            # 1. SDR 10-bit (BT.709) -> cleanly normalized to SDR 8-bit yuv420p
            sdr10 = root / "sdr10.mkv"
            result = subprocess.run(
                [
                    ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "color=c=blue:s=160x90:r=24:d=0.25",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p10le",
                    "-colorspace", "bt709", "-color_trc", "bt709", "-color_primaries", "bt709",
                    str(sdr10),
                ],
                capture_output=True,
            )
            if result.returncode == 0:
                info = probe_video_stream(ffprobe, sdr10, Event())
                self.assertFalse(info.is_hdr)
                self.assertTrue(info.is_high_bit_depth)
                staged = normalize_video_to_sdr_cfr_h264(
                    ffmpeg, info, staging, target_fps=30, cancel=Event(),
                )
                norm = probe_video_stream(ffprobe, staged, Event())
                self.assertTrue(norm.is_direct_dxva_compatible)
                self.assertEqual(norm.pix_fmt, "yuv420p")

            # 2. PQ / BT.2020 HDR -> explicit Hable tone-mapping to BT.709 SDR 8-bit
            hdr = root / "hdr_pq.mp4"
            hdr_gen = subprocess.run(
                [
                    ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "color=c=blue:s=160x90:r=24:d=0.25",
                    "-c:v", "libx265", "-pix_fmt", "yuv420p10le",
                    "-x265-params", "colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc",
                    "-colorspace", "bt2020nc", "-color_trc", "smpte2084", "-color_primaries", "bt2020",
                    str(hdr),
                ],
                capture_output=True,
            )
            if hdr_gen.returncode == 0:
                hdr_info = probe_video_stream(ffprobe, hdr, Event())
                self.assertTrue(hdr_info.is_hdr)
                toned = normalize_video_to_sdr_cfr_h264(
                    ffmpeg, hdr_info, staging, target_fps=30, cancel=Event(),
                )
                toned_info = probe_video_stream(ffprobe, toned, Event())
                self.assertTrue(toned_info.is_direct_dxva_compatible)
                self.assertEqual(toned_info.pix_fmt, "yuv420p")
                self.assertEqual(toned_info.color_transfer, "bt709")

            # 3. Unsupported HDR transfer (log / unknown BT.2020) -> explicitly rejected
            bad_hdr = root / "bad_hdr.mkv"
            bad_gen = subprocess.run(
                [
                    ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "color=c=blue:s=160x90:r=24:d=0.25",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p10le",
                    "-colorspace", "bt2020nc", "-color_primaries", "bt2020",
                    str(bad_hdr),
                ],
                capture_output=True,
            )
            if bad_gen.returncode == 0:
                bad_info = probe_video_stream(ffprobe, bad_hdr, Event())
                self.assertTrue(bad_info.is_hdr)
                with self.assertRaisesRegex(RenderError, "Unsupported HDR video metadata"):
                    normalize_video_to_sdr_cfr_h264(
                        ffmpeg, bad_info, staging, target_fps=30, cancel=Event(),
                    )


if __name__ == "__main__":
    unittest.main()
