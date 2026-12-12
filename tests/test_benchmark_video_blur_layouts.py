"""The developer benchmark's controls are testable without Windows/GPU."""
from copy import deepcopy
from unittest import TestCase

from scripts.benchmark_video_blur_layouts import LAYOUTS, case_order, validate_report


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

    def report(self):
        return {
            "status": "measured", "video_encoder": "nvenc", "frames_encoded": 30,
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
