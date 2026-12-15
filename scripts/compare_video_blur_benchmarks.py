"""Compare completed, matched blur benchmark directories; no automatic promotion."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
import statistics
import sys

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
from scripts.benchmark_video_blur_layouts import validate_report, write_json
from scripts.video_blur_memory_sampler import summarize_samples

MATCH_FIELDS = (
    "benchmark_schema", "git_head", "worker_sha256", "python_version", "ffmpeg",
    "ffprobe", "gpu", "seconds", "fps", "canvas", "repeats", "layouts",
    "source_clip_seconds", "optimization_profile", "encoder_selection",
    "memory_interval_seconds", "fixture_sha256",
)
COUNTERS = ("filter_calls", "shader_passes", "layout_allocations",
            "layout_reuses", "layout_replacements", "grade_allocations",
            "texture_allocations", "peak_retained_bytes_estimate",
            "peak_cached_layouts", "peak_reserved_bytes_estimate")
VIDEO_MATCH = ("composited_frames", "placement_draws", "decoded_samples",
               "converted_samples", "seeks", "cpu_readbacks", "cpu_pixel_bytes")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read_json(path):
    def reject(value):
        raise ValueError(f"Nonfinite JSON value: {value}")
    with path.open(encoding="utf-8") as stream:
        return json.load(stream, parse_constant=reject)


def positive(value, name):
    require(isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value > 0, f"Invalid {name}")
    return value


def count(value, name):
    require(type(value) is int and value >= 0, f"Invalid {name}")
    return value


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def load_run(directory, mode):
    summary = read_json(directory / "summary.json")
    meta = read_json(directory / "metadata.json")
    require(summary["metadata"] == meta, "Summary and metadata disagree")
    require(meta["benchmark_schema"] == 2 and meta["cache_mode"] == mode,
            f"Expected schema 2, cache mode {mode}")
    require(meta["encoder_selection"] == "nvenc", "NVENC is required")
    for key in MATCH_FIELDS:
        require(key in meta, f"Missing metadata: {key}")
    repeats = count(meta["repeats"], "repeats")
    require(1 <= repeats <= 10, "Invalid repeat count")
    frames = count(meta["fps"], "fps") * count(meta["seconds"], "seconds")
    require(frames > 0, "Empty workload")
    expected_files = {"audio.wav", "same-0.mp4", "same-1.mp4",
                      "mixed-0.mp4", "mixed-1.mp4"}
    require(set(meta["fixture_sha256"]) == expected_files, "Incomplete fixture hashes")
    for name, sha in meta["fixture_sha256"].items():
        require(digest(directory / name) == sha, f"Fixture changed: {name}")
    require(set(summary["cases"]) == {"same", "mixed"}, "Missing benchmark case")
    result = {}
    adapters = set()
    for case in ("same", "mixed"):
        records = summary["cases"][case]["samples"]
        require(len(records) == repeats, f"Incomplete repeats: {case}")
        by_repeat = {}
        for record in records:
            index = count(record["repeat"], "repeat")
            require(1 <= index <= repeats and index not in by_repeat
                    and record["case"] == case, "Invalid repeat identity")
            stem = f"{index}-{case}"
            require(record == read_json(directory / (stem + ".sample.json")),
                    f"Sample summary mismatch: {stem}")
            native_name = stem + ".native.json"
            require(record["native_report"] == native_name, "Unexpected native report path")
            raw = read_json(directory / native_name)
            video, blur = validate_report(raw, frames, record["frames"])
            adapters.add(raw["adapter_luid"])
            require(video == record["video"] and blur == record["blur"],
                    f"Native counters changed: {stem}")
            require(blur["cache_mode"] == mode, "Wrong actual worker cache mode")
            require(blur["peak_cached_layouts"] <= (2 if mode == "bounded_lru" else 1),
                    "Too many cache entries")
            if mode == "bounded_lru":
                require(0 < blur["peak_reserved_bytes_estimate"] <= 32*1024*1024
                        and blur["peak_retained_bytes_estimate"] <= blur["peak_reserved_bytes_estimate"],
                        "Scratch reservation exceeded")
            for key in COUNTERS:
                count(blur[key], key)
            for key in VIDEO_MATCH:
                count(video[key], key)
            elapsed = positive(record["seconds"], "wall seconds")
            require(math.isclose(positive(record["wall_fps"], "wall FPS"),
                                 frames / elapsed, rel_tol=1e-9), "Wall FPS inconsistent")
            item = {"seconds": elapsed, "blur": blur, "video": video,
                    "adapter_luid": raw["adapter_luid"]}
            if meta["memory_interval_seconds"] is not None:
                memory_name = stem + ".memory.json"
                require(record["memory_report"] == memory_name, "Unexpected memory report path")
                trace = read_json(directory / memory_name)
                require(trace["interval_seconds"] == meta["memory_interval_seconds"],
                        "Sampling interval mismatch")
                validate_memory_trace(trace["samples"])
                computed = summarize_samples(trace["samples"])
                require(computed == trace["summary"] == record["memory"]
                        and computed["complete"] and computed["during_samples"] > 0,
                        "Incomplete or inconsistent memory trace")
                item["memory"] = computed
                item["trend"] = memory_trend(trace["samples"])
            else:
                require("memory" not in record, "Unexpected memory sampling")
            by_repeat[index] = item
        result[case] = [by_repeat[i] for i in range(1, repeats+1)]
    require(len(adapters) == 1, "GPU adapter changed within benchmark run")
    return meta, result


def validate_memory_trace(samples):
    """Reject malformed raw evidence before computing a memory summary."""
    require(isinstance(samples, list) and len(samples) >= 3, "Incomplete memory trace")
    require(all(isinstance(s, dict) and not s.get("error") for s in samples),
            "Incomplete memory trace")
    require([s.get("phase") for s in samples] ==
            ["before"] + ["during"] * (len(samples)-2) + ["after"],
            "Invalid memory trace phase order")
    times = []
    for sample in samples:
        timestamp = sample.get("elapsed_seconds")
        require(type(timestamp) in (int, float) and math.isfinite(timestamp)
                and timestamp >= 0, "Invalid trace timestamps")
        times.append(timestamp)
        duration = sample.get("sample_seconds")
        require(type(duration) in (int, float) and math.isfinite(duration)
                and duration >= 0, "Invalid sample duration")
        count(sample.get("rss_bytes"), "RSS bytes")
        require(count(sample.get("process_count"), "process count") > 0,
                "Empty process sample")
        devices = sample.get("gpu")
        require(isinstance(devices, dict) and bool(devices), "Missing GPU memory sample")
        for uuid, device in devices.items():
            require(isinstance(uuid, str) and bool(uuid.strip()) and isinstance(device, dict),
                    "Invalid GPU memory identity")
            used = count(device.get("used_mib"), "GPU used MiB")
            total = count(device.get("total_mib"), "GPU total MiB")
            require(total > 0 and used <= total, "Invalid GPU memory capacity")
    require(all(a < b for a, b in zip(times, times[1:])), "Invalid trace timestamps")


def memory_windows(during):
    """Four equal-time windows, with no extrapolation or leak classification.

    The first-to-second median change includes early allocation; the last
    two windows isolate a descriptive late change. Sparse windows give
    no rate. Median sample timestamps account for uneven sampling.
    """
    start, end = during[0]["elapsed_seconds"], during[-1]["elapsed_seconds"]
    span = end-start
    windows = [[] for _ in range(4)]
    for sample in during:
        index = min(3, int(4*(sample["elapsed_seconds"]-start)/span))
        windows[index].append(sample)
    coverage = {"sample_counts": [len(window) for window in windows],
                "span_seconds": span,
                "max_gap_seconds": max(b["elapsed_seconds"]-a["elapsed_seconds"]
                                       for a,b in zip(during, during[1:])),
                "minimum_samples_per_window": 3}
    if min(coverage["sample_counts"]) < 3:
        return {"coverage": coverage, "metrics": None}
    times = [statistics.median(s["elapsed_seconds"] for s in window) for window in windows]
    def metric(extract):
        medians = [statistics.median(extract(s) for s in window) for window in windows]
        return {"window_medians": medians,
                "early_change": medians[1]-medians[0],
                "late_change": medians[3]-medians[2],
                "late_change_per_minute": (medians[3]-medians[2])*60/(times[3]-times[2]),
                "first_to_last_change": medians[3]-medians[0]}
    return {"coverage": coverage, "median_sample_times_seconds": times,
            "metrics": {"rss_bytes": metric(lambda s:s["rss_bytes"]),
                        "gpu_used_mib": {uuid: metric(lambda s:s["gpu"][uuid]["used_mib"])
                                         for uuid in sorted(during[0]["gpu"])}}}


def memory_trend(samples):
    """Descriptive early/late medians, not an extrapolation or leak verdict."""
    during = [s for s in samples if s["phase"] == "during" and not s.get("error")]
    if len(during) < 8:
        return None
    times = [s["elapsed_seconds"] for s in during]
    require(all(math.isfinite(t) and t >= 0 for t in times)
            and all(a < b for a,b in zip(times, times[1:])), "Invalid trace timestamps")
    middle = (times[0]+times[-1])/2
    early = [s for s in during if s["elapsed_seconds"] <= middle]
    late = [s for s in during if s["elapsed_seconds"] > middle]
    if min(len(early),len(late)) < 4:
        return None
    def delta(extract):
        a = statistics.median(extract(s) for s in early)
        b = statistics.median(extract(s) for s in late)
        return {"early_median": a, "late_median": b, "late_minus_early": b-a}
    return {"span_seconds": times[-1]-times[0],
            "early_samples": len(early), "late_samples": len(late),
            "time_windows": memory_windows(during),
            "rss_bytes": delta(lambda s:s["rss_bytes"]),
            "gpu_used_mib": {uuid: delta(lambda s:s["gpu"][uuid]["used_mib"])
                             for uuid in sorted(during[0]["gpu"])}}


def change(before, after):
    a, b = statistics.median(before), statistics.median(after)
    return {"single_median": a, "lru_median": b, "lru_minus_single": b-a,
            "change_percent": (b-a)/a*100 if a > 0 else None,
            "single_range": [min(before),max(before)],
            "lru_range": [min(after),max(after)]}


def compare(single_meta, single, lru_meta, lru):
    for key in MATCH_FIELDS:
        require(single_meta[key] == lru_meta[key], f"Unmatched measurement condition: {key}")
    adapters = {item["adapter_luid"] for run in (single, lru)
                for case in ("same", "mixed") for item in run[case]}
    require(len(adapters) == 1, "Different actual GPU adapter LUIDs")
    result = {}
    for case in ("same", "mixed"):
        a, b = single[case], lru[case]
        require(len(a) == len(b) == single_meta["repeats"], "Unmatched repeats")
        for left, right in zip(a,b):
            for key in VIDEO_MATCH:
                require(left["video"][key] == right["video"][key], f"{case}: different video workload: {key}")
            for key in ("filter_calls", "shader_passes"):
                require(left["blur"][key] == right["blur"][key], f"{case}: different filter workload: {key}")
        seconds = change([s["seconds"] for s in a],[s["seconds"] for s in b])
        case_result = {"wall_seconds": seconds,
                       "speedup_ratio": seconds["single_median"]/seconds["lru_median"],
                       "counters": {k: change([s["blur"][k] for s in a],[s["blur"][k] for s in b])
                                    for k in COUNTERS}}
        if single_meta["memory_interval_seconds"] is not None:
            runs = a+b
            uuids = set(a[0]["memory"]["whole_device_used_mib"])
            require(all(set(s["memory"]["whole_device_used_mib"]) == uuids for s in runs),
                    "Different measured GPU identities")
            metrics = ("baseline","peak","final","peak_minus_baseline","final_minus_baseline")
            def rss(s,k): return s["memory"]["process_tree_rss_bytes"][k]
            case_result["memory"] = {
                "rss_bytes": {k:change([rss(s,k) for s in a],[rss(s,k) for s in b]) for k in metrics},
                "whole_device_used_mib": {
                    uuid: {k:change([s["memory"]["whole_device_used_mib"][uuid][k] for s in a],
                                    [s["memory"]["whole_device_used_mib"][uuid][k] for s in b])
                           for k in metrics} for uuid in sorted(uuids)},
                "trends": {"single":[s["trend"] for s in a],"bounded_lru":[s["trend"] for s in b]},
            }
        result[case] = case_result
    return {"metadata": {k:single_meta[k] for k in MATCH_FIELDS},
            "actual_adapter_luid": next(iter(adapters)),
            "cases": result, "repeat_warning": single_meta["repeats"] < 3,
            "limitations": ["separate runs; thermal and background load may differ",
                            "whole-device GPU memory; summed RSS may double-count shared pages",
                            "sampled maxima and descriptive trends do not prove absence of leaks",
                            "four equal-time windows require three samples each; late rates describe only measured intervals",
                            "frame counts and counters do not prove pixel parity",
                            "no automatic cache promotion"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--single", type=Path, required=True)
    parser.add_argument("--lru", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        a, left = load_run(args.single, "single")
        b, right = load_run(args.lru, "bounded_lru")
        report = compare(a,left,b,right)
        write_json(args.output, report)
    except (ValueError, KeyError, TypeError, OSError, RuntimeError) as error:
        parser.exit(1, f"Comparison rejected: {error}\n")
    print(f"Comparison: {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
