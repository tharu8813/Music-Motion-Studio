from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from scripts.benchmark_video_blur_layouts import write_json
from scripts.compare_video_blur_benchmarks import (
    MATCH_FIELDS, change, compare, digest, load_run, memory_trend, validate_memory_trace,
)


def fixture(directory, mode):
    directory.mkdir()
    hashes = {}
    for name in ("audio.wav", "same-0.mp4", "same-1.mp4", "mixed-0.mp4", "mixed-1.mp4"):
        (directory / name).write_bytes(name.encode())
        hashes[name] = digest(directory / name)
    meta = dict.fromkeys(MATCH_FIELDS, "matched")
    meta.update(benchmark_schema=2, cache_mode=mode, encoder_selection="nvenc",
                repeats=1, seconds=1, fps=30, memory_interval_seconds=None,
                fixture_sha256=hashes)
    cases = {}
    for case in ("same", "mixed"):
        video = dict(composited_frames=60, placement_draws=60, decoded_samples=60,
                     converted_samples=60, seeks=0, cpu_readbacks=0, cpu_pixel_bytes=0)
        allocations = 1 if case == "same" else 2 if mode == "bounded_lru" else 60
        blur = dict(cache_mode=mode, filter_calls=60, shader_passes=240,
                    layout_allocations=allocations, layout_reuses=60-allocations,
                    layout_replacements=allocations-1 if mode == "single" else 0,
                    grade_allocations=0, texture_allocations=allocations*4,
                    texture_releases=allocations*4, retained_bytes_at_finish_estimate=0,
                    retained_textures_at_finish=0,
                    peak_cached_layouts=2 if mode == "bounded_lru" and case == "mixed" else 1,
                    peak_reserved_bytes_estimate=1000 if mode == "bounded_lru" else 0,
                    peak_retained_bytes_estimate=800)
        native = dict(status="measured", video_encoder="nvenc", frames_encoded=30,
                      production_export_scope="production_complete_playlist", adapter_luid=42,
                      d3d11_video_sources=video, d3d11_video_blur_scratch=blur)
        seconds = 2 if mode == "single" else 1.5
        stem = f"1-{case}"
        record = dict(case=case, repeat=1, frames=30, seconds=seconds,
                      wall_fps=30/seconds, video=video, blur=blur,
                      native_report=stem+".native.json")
        write_json(directory / (stem+".native.json"), native)
        write_json(directory / (stem+".sample.json"), record)
        cases[case] = {"samples":[record]}
    write_json(directory / "metadata.json", meta)
    write_json(directory / "summary.json", dict(metadata=meta, cases=cases))


class CompareBlurBenchmarkTests(unittest.TestCase):
    def test_matched_runs_and_reject_different_environment_or_workload(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixture(root/"a","single")
            fixture(root/"b","bounded_lru")
            a,left = load_run(root/"a","single")
            b,right = load_run(root/"b","bounded_lru")
            report = compare(a,left,b,right)
            self.assertTrue(report["repeat_warning"])
            self.assertAlmostEqual(report["cases"]["mixed"]["speedup_ratio"], 4/3)
            self.assertEqual(report["cases"]["mixed"]["wall_seconds"]["change_percent"], -25)
            self.assertEqual(report["cases"]["mixed"]["counters"]["layout_allocations"]["lru_minus_single"], -58)
            for key in MATCH_FIELDS:
                with self.subTest(key=key):
                    changed = dict(b, **{key:"different condition"})
                    with self.assertRaisesRegex(ValueError, key):
                        compare(a,left,changed,right)
            changed = deepcopy(right)
            changed["mixed"][0]["video"]["decoded_samples"] += 1
            with self.assertRaisesRegex(ValueError, "different video workload"):
                compare(a,left,b,changed)
            changed = deepcopy(right)
            changed["same"][0]["blur"]["shader_passes"] += 1
            with self.assertRaisesRegex(ValueError, "different filter workload"):
                compare(a,left,b,changed)

    def test_actual_adapter_must_match_within_and_between_runs(self):
        import json
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixture(root/"a", "single")
            fixture(root/"b", "bounded_lru")
            a, left = load_run(root/"a", "single")
            b, right = load_run(root/"b", "bounded_lru")
            result = compare(a, left, b, right)
            self.assertEqual(result["actual_adapter_luid"], 42)
            self.assertEqual(result["cases"]["mixed"]["counters"]["peak_cached_layouts"]["lru_minus_single"], 1)
            self.assertEqual(result["cases"]["mixed"]["counters"]["peak_reserved_bytes_estimate"]["lru_minus_single"], 1000)
            self.assertIsNone(result["cases"]["mixed"]["counters"]["peak_reserved_bytes_estimate"]["change_percent"])

            def change_adapter(case, adapter):
                path = root/"b"/f"1-{case}.native.json"
                native = json.loads(path.read_text(encoding="utf-8"))
                native["adapter_luid"] = adapter
                path.write_text(json.dumps(native), encoding="utf-8")

            change_adapter("mixed", 43)
            with self.assertRaisesRegex(ValueError, "adapter changed within"):
                load_run(root/"b", "bounded_lru")
            change_adapter("same", 43)
            b, right = load_run(root/"b", "bounded_lru")
            with self.assertRaisesRegex(ValueError, "Different actual GPU adapter"):
                compare(a, left, b, right)

    def test_reject_wrong_mode_and_modified_fixture(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)/"run"
            fixture(root,"single")
            with self.assertRaisesRegex(ValueError, "cache mode"):
                load_run(root,"bounded_lru")
            (root/"audio.wav").write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "Fixture changed"):
                load_run(root,"single")

    def test_reject_missing_or_inconsistent_raw_report(self):
        import json
        with TemporaryDirectory() as tmp:
            root = Path(tmp)/"run"
            fixture(root,"single")
            path = root/"1-mixed.native.json"
            native = json.loads(path.read_text(encoding="utf-8"))
            native["d3d11_video_blur_scratch"]["layout_replacements"] = 0
            path.write_text(json.dumps(native), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Native counters changed"):
                load_run(root,"single")
            path.unlink()
            with self.assertRaises(FileNotFoundError):
                load_run(root,"single")

    def test_memory_trends_are_descriptive_and_require_enough_samples(self):
        samples = [{"phase":"during", "elapsed_seconds": i*2,
                    "rss_bytes": 100+i*10, "gpu":{"GPU-a":{"used_mib":200+i}}}
                   for i in range(8)]
        self.assertIsNone(memory_trend(samples[:7]))
        result = memory_trend(samples)
        self.assertEqual(result["rss_bytes"]["late_minus_early"], 40)
        self.assertEqual(result["gpu_used_mib"]["GPU-a"]["late_minus_early"], 4)
        self.assertEqual(result["span_seconds"], 14)
        samples[-1]["elapsed_seconds"] = 1
        with self.assertRaisesRegex(ValueError, "timestamps"):
            memory_trend(samples)

    def test_time_windows_distinguish_early_allocation_and_late_growth(self):
        def trace(values):
            return [{"phase":"during", "elapsed_seconds":i*5,
                     "rss_bytes":value*1024*1024,
                     "gpu":{"GPU-a":{"used_mib":value}}}
                    for i,value in enumerate(values)]

        warmup = memory_trend(trace([100]*4+[200]*12))["time_windows"]
        rising = memory_trend(trace([100]*4+[200]*4+[300]*4+[400]*4))["time_windows"]
        self.assertEqual(warmup["coverage"]["sample_counts"], [4,4,4,4])
        self.assertEqual(warmup["metrics"]["gpu_used_mib"]["GPU-a"]["early_change"], 100)
        self.assertEqual(warmup["metrics"]["gpu_used_mib"]["GPU-a"]["late_change"], 0)
        self.assertEqual(rising["metrics"]["gpu_used_mib"]["GPU-a"]["late_change_per_minute"], 300)
        self.assertEqual(rising["metrics"]["rss_bytes"]["late_change"], 100*1024*1024)
        sparse = trace([100]*8)
        self.assertIsNone(memory_trend(sparse)["time_windows"]["metrics"])

    def test_raw_memory_trace_rejects_invalid_phases_values_and_timestamps(self):
        samples = [{"phase":phase, "elapsed_seconds":i*2, "sample_seconds":.1,
                    "rss_bytes":100, "process_count":1,
                    "gpu":{"GPU-a":{"used_mib":200,"total_mib":8192}}}
                   for i,phase in enumerate(("before","during","after"))]
        validate_memory_trace(samples)
        for field,value in (("phase","before"),("elapsed_seconds",0),
                            ("elapsed_seconds",float("nan")),("rss_bytes",-1),
                            ("sample_seconds",-1),("process_count",0),("gpu",{})):
            with self.subTest(field=field,value=value):
                changed = deepcopy(samples)
                changed[1][field] = value
                with self.assertRaises(ValueError):
                    validate_memory_trace(changed)
        changed = deepcopy(samples)
        changed[1]["gpu"]["GPU-a"]["used_mib"] = 8193
        with self.assertRaises(ValueError):
            validate_memory_trace(changed)

    def test_memory_windows_flow_from_raw_trace_to_comparison(self):
        import json
        from scripts.video_blur_memory_sampler import summarize_samples

        def read(path):
            return json.loads(path.read_text(encoding="utf-8"))

        def save(path, data):
            path.write_text(json.dumps(data), encoding="utf-8")

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, mode, values in (("a","single",[100]*4+[200]*12),
                                        ("b","bounded_lru",[100]*4+[200]*4+[300]*4+[400]*4)):
                directory = root/name
                fixture(directory, mode)
                meta = read(directory/"metadata.json")
                meta["memory_interval_seconds"] = 5
                summary = read(directory/"summary.json")
                summary["metadata"] = meta
                for case in ("same","mixed"):
                    record = summary["cases"][case]["samples"][0]
                    samples = []
                    for i, value in enumerate([100]+values+[100]):
                        samples.append({"phase":"before" if i == 0 else "after" if i == 17 else "during",
                                        "elapsed_seconds":i*5, "sample_seconds":.1,
                                        "rss_bytes":value*1024*1024, "process_count":1,
                                        "gpu":{"GPU-a":{"used_mib":value,"total_mib":8192}}})
                    memory = summarize_samples(samples)
                    record["memory"] = memory
                    record["memory_report"] = f"1-{case}.memory.json"
                    save(directory/record["memory_report"], {"interval_seconds":5,
                        "samples":samples, "summary":memory})
                    save(directory/f"1-{case}.sample.json", record)
                save(directory/"metadata.json", meta)
                save(directory/"summary.json", summary)
            a, left = load_run(root/"a", "single")
            b, right = load_run(root/"b", "bounded_lru")
            trends = compare(a,left,b,right)["cases"]["mixed"]["memory"]["trends"]
            self.assertEqual(trends["single"][0]["time_windows"]["metrics"]["gpu_used_mib"]["GPU-a"]["late_change"], 0)
            self.assertEqual(trends["bounded_lru"][0]["time_windows"]["metrics"]["gpu_used_mib"]["GPU-a"]["late_change"], 100)
            path = root/"b"/"1-mixed.memory.json"
            trace = read(path)
            trace["samples"][1]["elapsed_seconds"] = -1
            save(path, trace)
            with self.assertRaisesRegex(ValueError, "timestamps"):
                load_run(root/"b", "bounded_lru")

    def test_zero_or_negative_reference_has_no_percentage(self):
        self.assertIsNone(change([0],[1])["change_percent"])
        self.assertIsNone(change([-2],[-1])["change_percent"])
        self.assertEqual(change([1,3,2],[2,4,3])["single_range"], [1,3])
