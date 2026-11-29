"""Standard-library verification of the P1 full-frame Rust GPU benchmark."""

from __future__ import annotations

from argparse import Namespace
from fractions import Fraction
import hashlib
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tools import native_gpu_p1_benchmark as benchmark


def case(label: str, *, video: str = "same", audio: str = "same",
         pts: str = "same", wall: float = 40.0) -> dict:
    return {
        "label": label, "wall_seconds": wall,
        "media": {"width": 1920, "height": 1080, "fps": 60,
                  "frames": 1800, "pts_sha256": pts},
        "decoded_video_sha256": video,
        "decoded_pcm_sha256": audio, "stage_timings": {},
    }


class NativeGpuP1BenchmarkTests(unittest.TestCase):
    def test_transport_abba_compares_full_decoded_streams_and_wall(self) -> None:
        runs = [case("a1", wall=40), case("b1", wall=32),
                case("b2", wall=34), case("a2", wall=42)]
        report = benchmark._summarize(runs)
        self.assertEqual(report["verdict"], "pass")
        self.assertEqual(report["verdict_scope"], "decoded_video_audio_pts_parity_only")
        self.assertEqual(report["performance_verdict"], "faster")
        self.assertEqual(report["automatic_promotion_decision"],
                         "requires_second_project_confirmation")
        self.assertEqual(report["baseline_mean_seconds"], 41)
        self.assertEqual(report["candidate_mean_seconds"], 33)
        self.assertEqual(report["wall_time_reduction_percent"], 19.51)
        self.assertIn("overlap", report["timing_notice"])

    def test_rejects_video_audio_and_pts_mismatches(self) -> None:
        runs = [case("a1"), case("b1", video="changed"),
                case("b2", audio="changed"), case("a2", pts="changed")]
        report = benchmark._summarize(runs)
        self.assertEqual(report["verdict"], "fail")
        self.assertEqual(len(report["mismatches"]), 3)
        self.assertEqual(report["automatic_promotion_decision"], "reject")

    def test_parity_pass_cannot_hide_an_alpha_trim_performance_regression(self) -> None:
        # Measured RTX 5060 1080p60 A-B-B-A wall seconds, rounded.
        runs = [
            case("a1", wall=52.87653), case("b1", wall=63.73668),
            case("b2", wall=63.55592), case("a2", wall=57.16109),
        ]
        for row in runs:
            row["frame_transport_bytes"] = (
                23703103933 if row["label"].startswith("b")
                else 30626522968
            )
            row["alpha_trim_band_timing"] = (
                {"layer:0": {"scan_seconds": 7.0, "copy_seconds": 2.9}}
                if row["label"].startswith("b") else {}
            )
        report = benchmark._summarize(runs)
        self.assertEqual(report["verdict"], "pass")  # media parity, not speed
        self.assertEqual(report["performance_verdict"], "slower")
        self.assertEqual(report["automatic_promotion_decision"], "reject")
        self.assertEqual(report["wall_time_reduction_percent"], -15.68)
        self.assertAlmostEqual(report["candidate_mean_delta_seconds"], 8.6275, places=3)
        self.assertEqual(report["baseline_mean_transport_bytes"], 30626522968)
        self.assertEqual(report["candidate_mean_transport_bytes"], 23703103933)
        self.assertEqual(report["transport_reduction_percent"], 22.61)
        self.assertEqual(report["candidate_alpha_trim_scan_seconds_mean"], 7.0)
        self.assertEqual(report["candidate_alpha_trim_copy_seconds_mean"], 2.9)

    def test_equal_speed_does_not_recommend_promotion(self) -> None:
        report = benchmark._summarize([
            case("a1"), case("b1"), case("b2"), case("a2"),
        ])
        self.assertEqual(report["performance_verdict"], "equal")
        self.assertEqual(report["automatic_promotion_decision"], "reject")

    def test_zero_baseline_cannot_be_assessed(self) -> None:
        with self.assertRaisesRegex(ValueError, "Baseline wall time"):
            benchmark._summarize([
                case("a1", wall=0), case("b1"), case("b2"),
                case("a2", wall=0),
            ])

    def test_rejects_partial_or_misordered_benchmark(self) -> None:
        with self.assertRaisesRegex(ValueError, "four ordered"):
            benchmark._summarize([case("a1"), case("b1")])
        with self.assertRaisesRegex(ValueError, "four ordered"):
            benchmark._summarize([case("b1"), case("a1"), case("b2"), case("a2")])

    def test_command_keeps_same_project_profile_and_changes_only_ab_flags(self) -> None:
        args = Namespace(project=Path("project.pvsproj"),
                         native_exe=Path("gpu.exe"), output_dir=Path("new"),
                         fps=60, seconds=30, scale=1.5, ffmpeg="ffmpeg")
        before = benchmark.build_command(args, "a1")
        after = benchmark.build_command(args, "b1")
        self.assertIn("tools.native_gpu_full_export", before)
        self.assertIn("--no-gpu-shared-packet-transport", before)
        self.assertIn("--no-gpu-parallel-packet-validation", before)
        self.assertNotIn("--no-gpu-shared-packet-transport", after)
        self.assertNotIn("--no-gpu-parallel-packet-validation", after)
        for flag in ("--project", "--native-exe", "--fps", "--scale",
                     "--smoke-seconds", "--gpu-profile"):
            i, j = before.index(flag), after.index(flag)
            self.assertEqual(before[i + 1], after[j + 1])

    def test_alpha_trim_abba_preserves_all_other_gpu_settings(self) -> None:
        args = Namespace(project=Path("giggles.pvsproj"),
                         native_exe=Path("native.exe"), output_dir=Path("fresh"),
                         fps=60, seconds=30, scale=1.5,
                         ffmpeg="ffmpeg", experiment="alpha_trim")
        before = benchmark.build_command(args, "a1")
        after = benchmark.build_command(args, "b1")
        expected = [part.replace("a1.mp4", "b1.mp4").replace("a1.json", "b1.json")
                    for part in before] + ["--gpu-trim-transparent-bands"]
        self.assertEqual(after, expected)
        self.assertNotIn("--no-gpu-shared-packet-transport", before)
        self.assertNotIn("--no-gpu-parallel-packet-validation", before)
        self.assertNotIn("--gpu-trim-transparent-bands", before)
        with self.assertRaisesRegex(ValueError, "Unknown P1 experiment"):
            benchmark.build_command(
                Namespace(**{**vars(args), "experiment": "unsupported"}), "b1",
            )

    def test_sha256_exact_pixel_reuse_abba_isolated_from_automatic(self) -> None:
        args = Namespace(project=Path("giggles.pvsproj"), native_exe=Path("native.exe"),
                         output_dir=Path("fresh"), fps=60, seconds=30, scale=1.5,
                         ffmpeg="ffmpeg", experiment="equal_pixels")
        before = benchmark.build_command(args, "a1")
        after = benchmark.build_command(args, "b1")
        expected = [part.replace("a1.mp4", "b1.mp4").replace("a1.json", "b1.json")
                    for part in before] + ["--gpu-reuse-equal-pixels"]
        self.assertEqual(after, expected)
        self.assertNotIn("--gpu-reuse-equal-pixels", before)
        self.assertNotIn("--gpu-trim-transparent-bands", after)
        self.assertNotIn("--no-gpu-shared-packet-transport", before)

    def test_equal_pixel_report_separates_saved_sha_bytes_from_speed(self) -> None:
        rows = [case("a1", wall=40), case("b1", wall=45),
                case("b2", wall=44), case("a2", wall=39)]
        for row in rows:
            row["frame_sha256_bytes"] = 123 if row["label"].startswith("a") else 60
            row["frame_sha256_equality_reused_bytes"] = (
                0 if row["label"].startswith("a") else 63
            )
        result = benchmark._summarize(rows)
        self.assertEqual(result["verdict"], "pass")
        self.assertEqual(result["performance_verdict"], "slower")
        self.assertEqual(result["automatic_promotion_decision"], "reject")
        self.assertEqual(result["baseline_mean_sha256_bytes"], 123)
        self.assertEqual(result["candidate_mean_sha256_bytes"], 60)
        self.assertEqual(result["candidate_mean_sha256_equality_reused_bytes"], 63)

    def test_raw_media_hash_never_reads_uncompressed_stream_into_python(self) -> None:
        digest = "c" * 64
        with patch.object(benchmark, "_execute", return_value=f"SHA256={digest}\n") as run:
            value = benchmark._hash_stream("ffmpeg", Path("out.mp4"), "video")
        self.assertEqual(value, digest)
        command = run.call_args.args[0]
        self.assertIn("-f", command)
        self.assertEqual(command[command.index("-f") + 1], "hash")
        self.assertIn("-pix_fmt", command)
        self.assertEqual(command[command.index("-pix_fmt") + 1], "yuv420p")
        with patch.object(benchmark, "_execute", return_value=f"SHA256={digest}\n") as run:
            self.assertEqual(benchmark._hash_stream("ffmpeg", Path("out.mp4"), "audio"), digest)
        self.assertIn("pcm_s16le", run.call_args.args[0])

    def test_pts_hash_normalizes_time_base_and_checks_complete_cfr_grid(self) -> None:
        import json
        frames = {"frames": [
            {"best_effort_timestamp": 0, "side_data_list": [{}]},
            {"best_effort_timestamp": 512},
            {"best_effort_timestamp": 1024},
        ]}
        with patch.object(benchmark, "_execute", return_value=json.dumps(frames)):
            n, hash_value = benchmark._video_pts(
                "ffprobe", Path("a.mp4"), time_base=Fraction(1, 30720), fps=60,
            )
        self.assertEqual(n, 3)
        self.assertEqual(hash_value, hashlib.sha256(b"0\n1/60\n1/30\n").hexdigest())
        equivalent = {"frames": [{"best_effort_timestamp": tick} for tick in (0, 1, 2)]}
        with patch.object(benchmark, "_execute", return_value=json.dumps(equivalent)):
            _, other = benchmark._video_pts(
                "ffprobe", Path("b.mp4"), time_base=Fraction(1, 60), fps=60,
            )
        self.assertEqual(hash_value, other)

    def test_pts_rejects_invalid_cfr_even_if_all_trials_would_match(self) -> None:
        import json
        for values in ((0, 1024, 512), (0, 512, 512), (0, 512, 1025),
                       (512, 1024, 1536), (0, None, 1024)):
            with self.subTest(values=values):
                frames = {"frames": [{"best_effort_timestamp": tick} for tick in values]}
                with patch.object(benchmark, "_execute", return_value=json.dumps(frames)):
                    with self.assertRaisesRegex(ValueError, "presentation timestamp"):
                        benchmark._video_pts(
                            "ffprobe", Path("broken.mp4"), time_base=Fraction(1, 30720), fps=60,
                        )

    def test_pts_allows_half_tick_cfr_quantization(self) -> None:
        import json
        frames = {"frames": [{"best_effort_timestamp": tick} for tick in (0, 17, 33, 50)]}
        with patch.object(benchmark, "_execute", return_value=json.dumps(frames)):
            n, _ = benchmark._video_pts(
                "ffprobe", Path("rounded.mp4"), time_base=Fraction(1, 1000), fps=60,
            )
        self.assertEqual(n, 4)

    def test_media_validation_requires_complete_cfr_video_and_audio(self) -> None:
        import json
        fixture = {
            "streams": [
                {"codec_type": "video", "width": 1920, "height": 1080,
                 "avg_frame_rate": "60/1", "nb_read_frames": "1800", "time_base": "1/15360"},
                {"codec_type": "audio"},
            ], "format": {"duration": "30.00"},
        }
        with patch.object(benchmark, "_execute", return_value=json.dumps(fixture)), \
                patch.object(benchmark, "_video_pts", return_value=(1800, "sha")):
            found = benchmark._probe_media("ffprobe", Path("a.mp4"), width=1920,
                                           height=1080, fps=60, seconds=30)
        self.assertEqual(found["frames"], 1800)
        self.assertEqual(found["pts_time_base"], "1/15360")
        for invalid in ("0/1", "1/0", "1/30", None):
            fixture["streams"][0]["time_base"] = invalid
            with patch.object(benchmark, "_execute", return_value=json.dumps(fixture)):
                with self.assertRaisesRegex(ValueError, "time base"):
                    benchmark._probe_media("ffprobe", Path("broken.mp4"), width=1920,
                                           height=1080, fps=60, seconds=30)
        fixture["streams"][0]["time_base"] = "1/15360"
        fixture["streams"][0]["nb_read_frames"] = "1799"
        with patch.object(benchmark, "_execute", return_value=json.dumps(fixture)):
            with self.assertRaisesRegex(ValueError, "Frame count"):
                benchmark._probe_media("ffprobe", Path("broken.mp4"), width=1920,
                                       height=1080, fps=60, seconds=30)

    def test_real_ffmpeg_decoded_hash_and_all_pts(self) -> None:
        ffmpeg = os.environ.get("PLAYLIST_CANVAS_TEST_FFMPEG")
        if not ffmpeg:
            self.skipTest("Only runs after verified FFmpeg is installed by Windows CI")
        ffprobe = str(Path(ffmpeg).with_name("ffprobe.exe"))
        if not Path(ffprobe).is_file():
            self.skipTest("Verified FFmpeg package has no ffprobe binary")
        with TemporaryDirectory(prefix="mms-p1-media-") as raw:
            root = Path(raw)
            output = root / "reference.mp4"
            subprocess.run([
                ffmpeg, "-hide_banner", "-v", "error", "-y",
                "-f", "lavfi", "-i", "testsrc2=size=64x64:rate=30",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
                "-t", "1", "-c:v", "libx264", "-c:a", "aac",
                str(output),
            ], check=True, capture_output=True, timeout=30)
            media = benchmark._probe_media(
                ffprobe, output, width=64, height=64, fps=30, seconds=1,
            )
            self.assertEqual(media["frames"], 30)
            self.assertEqual(benchmark._hash_stream(ffmpeg, output, "video"),
                             benchmark._hash_stream(ffmpeg, output, "video"))
            self.assertEqual(benchmark._hash_stream(ffmpeg, output, "audio"),
                             benchmark._hash_stream(ffmpeg, output, "audio"))
            self.assertEqual(len(media["pts_sha256"]), 64)


    def test_preflight_rejects_720p_scale_before_four_gpu_exports(self) -> None:
        from types import SimpleNamespace
        canvas = SimpleNamespace(width=1280, height=720)
        project = SimpleNamespace(canvas=canvas)
        with patch("app.services.project_service.ProjectService.load", return_value=project) as load:
            with self.assertRaisesRegex(
                ValueError, r"produces 1280x720, not the required 1920x1080.*--scale 1\.5",
            ):
                benchmark.verify_output_geometry(Path("giggles.pvsproj"), 1.0, 1920, 1080)
            self.assertEqual(
                benchmark.verify_output_geometry(Path("giggles.pvsproj"), 1.5, 1920, 1080),
                (1920, 1080),
            )
        self.assertEqual(load.call_count, 2)

    def test_preflight_rejects_aspect_mismatch_without_fabricated_scale(self) -> None:
        from types import SimpleNamespace
        project = SimpleNamespace(canvas=SimpleNamespace(width=1280, height=800))
        with patch("app.services.project_service.ProjectService.load", return_value=project):
            with self.assertRaisesRegex(ValueError, "aspect ratio differs"):
                benchmark.verify_output_geometry(Path("mismatched.json"), 1.5, 1920, 1080)


    def test_trial_retains_measured_transport_and_raster_diagnostics(self) -> None:
        import json
        native = {
            "status": "measured", "production_export_scope": "production_complete_playlist",
            "native_optimization_profile": "automatic", "frames_encoded": 1800,
            "frame_shared_packet_enabled": False, "frame_shared_packet_frames": 0,
            "frame_pipe_syswrite_calls": 1801, "frame_pipe_syswrite_seconds": 1.25,
            "frame_lz4_wall_seconds": 2.5, "frame_lz4_cpu_seconds": 3.5,
            "frame_lz4_auto_choice": "raw", "frame_lz4_probe_samples": {"true": 8, "false": 8},
            "native_stage_seconds": {"nvenc_encode": 3.5, "h264_buffered_write_and_sha256": 0.25,
                                     "h264_flush_sync_publish": 0.1},
            "nvenc_stage_diagnostics": {"lock_wait_seconds": 2.5, "bitstream_copy_seconds": 0.2,
                                        "lock_busy_retries": 0, "copied_bitstream_bytes": 4000,
                                        "lock_mode": "blocking"},
            "nvenc_encoding": {"preset": "p3", "cq": 0},
            "raster_cache": {
                "frame_layer_source_types": {"base": ["TEXT"], "layer:0": ["LYRICS"]},
                "qt_canvas_band_timing": {"base": {"seconds": 1.0}},
                "qt_canvas_text_stage_costs": {"LYRICS": {"layout": {"calls": 2, "seconds": 0.5}}},
                "qt_canvas_state_restore_seconds": 0.125,
                "qt_canvas_inline_bgra_seconds": 0.25,
                "peak_retained_bytes": 4096,
            },
        }
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "a1.json").write_text(json.dumps({
                "status": "completed", "scope": "short_clip_gpu_smoke",
                "source_sha256": "fixture", "complete_cli_wall_seconds": 40,
                "native_report": native,
            }), encoding="utf-8")
            (root / "a1.mp4").write_bytes(b"fixture")
            with patch.object(benchmark, "_probe_media", return_value=case("a1")["media"]), \
                    patch.object(benchmark, "_hash_stream", return_value="same"):
                trial = benchmark._read_trial(root, "a1", expected_source_sha256="fixture",
                    ffprobe="ffprobe", ffmpeg="ffmpeg", width=1920, height=1080, fps=60, seconds=30)
        transport = trial["transport_diagnostics"]
        raster = trial["raster_diagnostics"]
        self.assertIs(transport["frame_shared_packet_enabled"], False)
        self.assertEqual(transport["frame_shared_packet_frames"], 0)
        self.assertEqual(transport["frame_pipe_syswrite_calls"], 1801)
        self.assertEqual(transport["frame_lz4_probe_samples"], {"true": 8, "false": 8})
        self.assertNotIn("frame_shared_packet_bytes", transport)
        for key in ("native_stage_seconds", "nvenc_stage_diagnostics", "nvenc_encoding"):
            self.assertEqual(transport[key], native[key])
        self.assertEqual(transport["nvenc_stage_diagnostics"]["lock_busy_retries"], 0)
        self.assertEqual(raster["frame_layer_source_types"], native["raster_cache"]["frame_layer_source_types"])
        self.assertEqual(raster["qt_canvas_text_stage_costs"], native["raster_cache"]["qt_canvas_text_stage_costs"])
        self.assertEqual(raster["peak_retained_bytes"], 4096)
        self.assertNotIn("qt_canvas_state_detail_costs", raster)
        self.assertEqual(trial["stage_timings"]["frame_pipe_syswrite_seconds"], 1.25)
        self.assertEqual(trial["stage_timings"]["frame_lz4_wall_seconds"], 2.5)
        self.assertEqual(trial["stage_timings"]["frame_lz4_cpu_seconds"], 3.5)
        self.assertEqual(trial["stage_timings"]["qt_canvas_state_restore_seconds"], 0.125)
        self.assertEqual(trial["stage_timings"]["qt_canvas_inline_bgra_seconds"], 0.25)
        rows = [dict(trial, label=label) for label in benchmark.ORDER]
        summary = benchmark._summarize(rows)
        self.assertEqual(summary["verdict"], "pass")
        self.assertEqual(summary["trials"][0]["transport_diagnostics"], transport)
        self.assertEqual(summary["trials"][0]["raster_diagnostics"], raster)

    def test_older_native_reports_leave_missing_diagnostics_absent(self) -> None:
        self.assertEqual(benchmark._trial_diagnostics({}), {
            "transport_diagnostics": {}, "raster_diagnostics": {},
        })
        self.assertEqual(benchmark._native_stages({}), {})

    def test_native_stages_are_separate_and_not_summed(self) -> None:
        stages = benchmark._native_stages({
            "frame_production_seconds": 20,
            "frame_ack_wait_seconds": 10,
            "raster_cache": {"qt_canvas_paint_stage_seconds": 14,
                             "qt_canvas_state_setup_seconds": 9},
        })
        self.assertEqual(stages["qt_canvas_paint_stage_seconds"], 14)
        self.assertEqual(stages["frame_ack_wait_seconds"], 10)
        self.assertNotIn("stage_sum_seconds", stages)


if __name__ == "__main__":
    unittest.main()
