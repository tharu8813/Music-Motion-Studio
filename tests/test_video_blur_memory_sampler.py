"""Memory telemetry tests with simulated NVIDIA and process data."""
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts.video_blur_memory_sampler import MemorySampler, parse_gpu_memory, summarize_samples


def sample(phase, rss, used, uuid="GPU-a"):
    return {"phase": phase, "rss_bytes": rss,
            "gpu": {uuid: {"used_mib": used, "total_mib": 8192}}}


class VideoBlurMemorySamplerTests(unittest.TestCase):
    def test_parse_gpu_memory_preserves_device_identity(self):
        self.assertEqual(parse_gpu_memory("GPU-a, 200, 8192\nGPU-b, 300, 4096\n"), {
            "GPU-a": {"used_mib": 200, "total_mib": 8192},
            "GPU-b": {"used_mib": 300, "total_mib": 4096},
        })
        for invalid in ("", "GPU-a, N/A, 8192", "GPU-a, -1, 8192",
                        "GPU-a, 1, 0", "GPU-a, 1, 8192\nGPU-a, 2, 8192",
                        "GPU-a, 1", ", 1, 8192"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                parse_gpu_memory(invalid)

    def test_baseline_peak_final_and_negative_delta_are_separate(self):
        result = summarize_samples([
            sample("before", 100, 200),
            sample("during", 350, 600),
            sample("during", 220, 450),
            sample("after", 90, 220),
        ])
        self.assertTrue(result["complete"])
        self.assertEqual(result["during_samples"], 2)
        self.assertEqual(result["process_tree_rss_bytes"], {
            "baseline": 100, "peak": 350, "final": 90,
            "peak_minus_baseline": 250, "final_minus_baseline": -10,
        })
        self.assertEqual(result["whole_device_used_mib"]["GPU-a"], {
            "baseline": 200, "peak": 600, "final": 220,
            "peak_minus_baseline": 400, "final_minus_baseline": 20,
        })

    def test_missing_samples_or_gpu_identity_changes_are_not_complete(self):
        before, after = sample("before", 100, 200), sample("after", 120, 230)
        self.assertFalse(summarize_samples([])["complete"])
        self.assertFalse(summarize_samples([before])["complete"])
        self.assertFalse(summarize_samples([before, {"phase": "during", "error": "timeout"}, after])["complete"])
        self.assertFalse(summarize_samples([before, sample("after", 120, 230, "GPU-b")])["complete"])
        changed = sample("after", 120, 230)
        changed["gpu"]["GPU-a"]["total_mib"] = 4096
        self.assertFalse(summarize_samples([before, changed])["complete"])
        self.assertEqual(summarize_samples([before, after])["during_samples"], 0)

    def test_interval_validation_before_optional_dependency_import(self):
        for invalid in (0, -1, 0.4, 61, float("nan"), float("inf")):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                MemorySampler(invalid, "nvidia-smi")

    def test_sampler_closes_thread_and_records_after_even_on_export_error(self):
        class ProcessError(Exception):
            pass

        child = SimpleNamespace(pid=2, memory_info=lambda: SimpleNamespace(rss=40))
        root = SimpleNamespace(pid=1, memory_info=lambda: SimpleNamespace(rss=100),
                               children=lambda recursive: [child, child])
        psutil = SimpleNamespace(Process=lambda pid: root,
                                 Error=ProcessError, NoSuchProcess=ProcessError)
        with patch.dict("sys.modules", {"psutil": psutil}), patch(
                "scripts.video_blur_memory_sampler.subprocess.run",
                return_value=SimpleNamespace(stdout="GPU-a, 200, 8192")):
            sampler = MemorySampler(60, "nvidia-smi")
            with self.assertRaisesRegex(RuntimeError, "export failed"):
                with sampler:
                    # Deterministic mid-export snapshot; no sleep or GPU.
                    sampler._sample("during")
                    raise RuntimeError("export failed")
            self.assertFalse(sampler.thread.is_alive())
            report = sampler.report()
            self.assertTrue(report["summary"]["complete"])
            self.assertEqual([s["phase"] for s in report["samples"]], ["before", "during", "after"])
            self.assertTrue(all(s["rss_bytes"] == 140 and s["process_count"] == 2
                                for s in report["samples"]))
            with self.assertRaisesRegex(RuntimeError, "cannot be reused"):
                with sampler:
                    pass
