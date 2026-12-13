"""The developer benchmark's controls are testable without Windows/GPU."""
from copy import deepcopy
from unittest import TestCase
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.benchmark_video_blur_layouts import (
    LAYOUTS, case_order, validate_report, build_benchmark_project, benchmark_optimizations,
)


class VideoBlurLayoutBenchmarkTests(TestCase):
    def test_order_alternates_and_source_pixel_counts_match(self):
        self.assertEqual(list(case_order(3)), [
            (0, "same"), (0, "mixed"), (1, "mixed"), (1, "same"),
            (2, "same"), (2, "mixed"),
        ])
        self.assertEqual([w*h for w, h in LAYOUTS["same"]],
                         [w*h for w, h in LAYOUTS["mixed"]])
        self.assertEqual(len(set(LAYOUTS["same"])), 1)
        self.assertEqual(len(set(LAYOUTS["mixed"])), 2)

    def test_real_project_and_both_cache_profiles_pass_production_preflight(self):
        from app.models.source import SourceType
        from app.renderer.native_project_support import validate_project_for_gpu_capture
        from app.renderer.native_gpu_optimizations import NativeGpuOptimizations
        from dataclasses import replace

        with TemporaryDirectory() as raw:
            root = Path(raw)
            for case in LAYOUTS:
                project = build_benchmark_project(root, case, 600)
                videos = [source for source in project.sources if source.source_type is SourceType.VIDEO]
                self.assertEqual(len(videos), 2)
                self.assertEqual([(s.width,s.height) for s in videos], list(LAYOUTS[case]))
                self.assertTrue(all(s.video_repeat_mode == "loop_one" and s.video_cycle_unlimited
                                    for s in videos))
                self.assertEqual(project.playlist[0].duration_seconds, 600)
                for mode in ("single", "bounded_lru"):
                    options = benchmark_optimizations(mode)
                    self.assertTrue(options.gpu_video)
                    self.assertEqual(options.experimental_video_blur_cache, mode == "bounded_lru")
                    self.assertEqual(validate_project_for_gpu_capture(project, scale=1,
                        source_policy="dynamic-audio", gpu_video=options.gpu_video), [])
                self.assertEqual(benchmark_optimizations("single"),
                    replace(benchmark_optimizations("bounded_lru"), experimental_video_blur_cache=False))
            self.assertFalse(NativeGpuOptimizations.for_profile("automatic").experimental_video_blur_cache)
        with self.assertRaises(ValueError):
            benchmark_optimizations("unknown")

    def report(self):
        return {
            "status": "measured", "video_encoder": "nvenc", "frames_encoded": 30,
            "production_export_scope": "production_complete_playlist", "adapter_luid": 42,
            "d3d11_video_sources": {
                "composited_frames": 60, "cpu_pixel_bytes": 0, "cpu_readbacks": 0,
                "placement_draws": 60,
            },
            "d3d11_video_blur_scratch": {
                "filter_calls": 60, "layout_allocations": 1, "layout_reuses": 59,
                "texture_allocations": 4, "texture_releases": 4,
                "retained_bytes_at_finish_estimate": 0, "retained_textures_at_finish": 0,
            },
        }

    def test_complete_report_is_accepted_without_mutation(self):
        report = self.report()
        before = deepcopy(report)
        video, blur = validate_report(report, 30, 30)
        self.assertEqual(video, before["d3d11_video_sources"])
        self.assertEqual(blur, before["d3d11_video_blur_scratch"])
        self.assertEqual(report, before)

    def test_fallback_missing_frames_and_leaks_fail_closed(self):
        for section, name, value in (
            (None, "status", "failed"),
            (None, "production_export_scope", "partial"),
            (None, "adapter_luid", None),
            (None, "adapter_luid", True),
            (None, "adapter_luid", -1),
            (None, "video_encoder", "ffmpeg:libx264"),
            (None, "frames_encoded", 29),
            ("d3d11_video_sources", "composited_frames", 59),
            ("d3d11_video_sources", "cpu_pixel_bytes", 4),
            ("d3d11_video_sources", "cpu_readbacks", 1),
            ("d3d11_video_sources", "placement_draws", 59),
            ("d3d11_video_blur_scratch", "layout_reuses", 58),
            ("d3d11_video_blur_scratch", "texture_releases", 3),
            ("d3d11_video_blur_scratch", "retained_bytes_at_finish_estimate", 4),
            ("d3d11_video_blur_scratch", "retained_textures_at_finish", 1),
        ):
            with self.subTest(section=section, name=name):
                report = self.report()
                (report if section is None else report[section])[name] = value
                with self.assertRaises(RuntimeError):
                    validate_report(report, 30, 30)
        with self.assertRaises(RuntimeError):
            validate_report(self.report(), 30, 29)
