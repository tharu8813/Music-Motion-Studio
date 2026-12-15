"""Read-only review of indexed local GPU evidence; never approves a release."""
from __future__ import annotations

import argparse
import math
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from scripts.run_local_gpu_validation import verify_evidence_index
from scripts.compare_video_blur_benchmarks import compare, load_run, read_json, require

# Conditions that must not change between short and soak measurements.
ENVIRONMENT_FIELDS = ("benchmark_schema", "git_head", "worker_sha256", "python_version",
                      "ffmpeg", "ffprobe", "gpu", "fps", "canvas", "layouts",
                      "optimization_profile", "encoder_selection")


def review_evidence(directory):
    index = verify_evidence_index(directory)
    manifest = read_json(directory / "validation.json")
    settings = manifest["settings"]
    comparisons = {}
    for name, seconds, repeats, interval in [
        ("short", settings["short_seconds"], settings["repeats"], None),
        *(([("soak", settings["soak_seconds"], 1, settings["memory_interval"])])
          if manifest["soak_requested"] else []),
    ]:
        left_meta, left = load_run(directory / (name+"-single"), "single")
        right_meta, right = load_run(directory / (name+"-lru"), "bounded_lru")
        for meta in (left_meta, right_meta):
            require(meta["git_head"] == manifest["git_head"], "Benchmark checkout differs from validation")
            require(meta["worker_sha256"] == manifest["worker_sha256"], "Benchmark worker differs from validation")
            require(meta["seconds"] == seconds and meta["repeats"] == repeats
                    and meta["memory_interval_seconds"] == interval,
                    f"Benchmark settings differ from validation: {name}")
        recomputed = compare(left_meta, left, right_meta, right)
        require(recomputed == read_json(directory / (name+"-comparison.json")),
                f"Stored comparison differs from raw measurements: {name}")
        comparisons[name] = recomputed
    short = comparisons["short"]
    if "soak" in comparisons:
        soak = comparisons["soak"]
        require(short["actual_adapter_luid"] == soak["actual_adapter_luid"],
                "GPU adapter differs between short and soak")
        for field in ENVIRONMENT_FIELDS:
            require(short["metadata"][field] == soak["metadata"][field],
                    f"Environment changed between short and soak: {field}")
    # A successful index establishes consistency, not proof of actual execution.
    return {"scope": index["scope"], "file_count": len(index["files"]),
            "manifest": manifest, "comparisons": comparisons}


def render_markdown(review):
    manifest = review["manifest"]
    comparisons = review["comparisons"]
    lines = ["# Local GPU validation review", "",
             f"- Scope: {review['scope']} (manual review required)",
             f"- Indexed files verified: {review['file_count']}",
             f"- Git HEAD: `{manifest['git_head']}`",
             f"- Worker SHA-256: `{manifest['worker_sha256']}`",
             f"- Strict GPU tests recorded: {manifest['strict_tests']} (no skips)",
             f"- Adapter LUID: {comparisons['short']['actual_adapter_luid']}",
             "", "## Stage results", "",
             "| Stage | Recorded status | Wall seconds |",
             "|---|---|---:|"]
    for stage in manifest["stages"]:
        seconds = stage["seconds"]
        require(type(seconds) in (int, float) and math.isfinite(seconds) and seconds >= 0,
                "Invalid stage elapsed time")
        lines.append(f"| {stage['name']} | {stage['status']} | {seconds:.2f} |")
    for name, report in comparisons.items():
        meta = report["metadata"]
        lines.extend(["", f"## {name.title()} benchmark",
                      f"{meta['seconds']} s of video, {meta['fps']} FPS, {meta['repeats']} repeat(s) per case and mode.",
                      "", "| Layout | Single median (s) | LRU median (s) | Speedup (single/LRU) |",
                      "|---|---:|---:|---:|"])
        for case, result in report["cases"].items():
            wall = result["wall_seconds"]
            lines.append(f"| {case} | {wall['single_median']:.3f} | {wall['lru_median']:.3f} | {result['speedup_ratio']:.3f}x |")
        lines.extend(["", "| Layout | Single allocations | LRU allocations | LRU peak reserved (MiB) |",
                      "|---|---:|---:|---:|"])
        for case, result in report["cases"].items():
            counts = result["counters"]
            alloc = counts["layout_allocations"]
            reserve = counts["peak_reserved_bytes_estimate"]["lru_range"][1]/(1024*1024)
            lines.append(f"| {case} | {alloc['single_median']:g} | {alloc['lru_median']:g} | {reserve:.2f} |")
        if report["repeat_warning"]:
            lines.extend(["", "Fewer than three repeats: descriptive result only."])
        if name == "soak":
            lines.extend(["", "### Late memory change (MiB/min)", "",
                          "| Layout | Mode | Repeat | Metric | Late rate |",
                          "|---|---|---:|---|---:|"])
            for case, result in report["cases"].items():
                for mode, trends in result["memory"]["trends"].items():
                    for i, trend in enumerate(trends, 1):
                        metrics = trend["time_windows"]["metrics"] if trend is not None else None
                        if metrics is None:
                            lines.append(f"| {case} | {mode} | {i} | Insufficient samples | N/A |")
                            continue
                        rss = metrics["rss_bytes"]["late_change_per_minute"]/(1024*1024)
                        lines.append(f"| {case} | {mode} | {i} | Summed process RSS | {rss:.2f} |")
                        for uuid, device in metrics["gpu_used_mib"].items():
                            safe_uuid = uuid.replace("|", "\\|").replace("\n", " ").replace("\r", " ")
                            lines.append(f"| {case} | {mode} | {i} | Whole-device {safe_uuid} | {device['late_change_per_minute']:.2f} |")
    if "soak" not in comparisons:
        lines.extend(["", "## Missing scope", "Long-duration measurements were not requested; evidence is partial."])
    lines.extend(["", "## Review limits", "",
                  "- Unsigned hashes and recomputed comparisons establish file consistency only.",
                  "- These records are not independent proof of hardware execution.",
                  "- Whole-device VRAM includes unrelated processes; summed RSS may double-count shared pages.",
                  "- Late memory rates are descriptive, not a leak verdict.",
                  "- Frame counts and counters do not establish output pixel parity.",
                  "- No automatic cache promotion, legacy removal, or release approval."])
    return "\n".join(lines)+"\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, help="New Markdown file outside the indexed directory; default stdout.")
    args = parser.parse_args()
    try:
        directory = args.evidence_dir.resolve(strict=True)
        report = render_markdown(review_evidence(directory))
        if args.output is not None:
            target = args.output.resolve()
            require(target != directory and directory not in target.parents,
                    "Keep review output outside indexed evidence")
            with target.open("x", encoding="utf-8") as stream:
                stream.write(report)
        else:
            print(report, end="")
    except (OSError, ValueError, TypeError, KeyError, RuntimeError) as error:
        parser.exit(1, f"Review rejected: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
