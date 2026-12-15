"""Run test modules in isolated Python processes.

Qt multimedia and worker-thread state can outlive a unittest module. Running
each module in a fresh process prevents that state from affecting later
modules and gives every module an explicit timeout.

Modules run one at a time on each worker. Deterministic CI shards run on separate
Windows runners, because main-window tests share Qt recovery files and
registry-backed QSettings. Do not run those modules concurrently on one host.
The default command remains a full serial run for local reproducibility.

    python scripts/run_tests.py                      # everything
    python scripts/run_tests.py automix project      # modules whose name contains a filter
    python scripts/run_tests.py test_x --repeat 20   # hunt an order/race-dependent failure
    python scripts/run_tests.py --report times.json  # per-module timing for CI artifacts
    python scripts/run_tests.py main_window           # CI shard: main-window GUI
    python scripts/run_tests.py --exclude main_window # remaining modules
    python scripts/run_tests.py --exclude main_window --shard-index 0 --shard-count 3
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from time import perf_counter


def _text(value: str | bytes | None) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value or ""


def discover_modules(tests_directory: Path, filters: list[str], excluded: list[str]) -> list[str]:
    """Deterministic partition with no imports or test execution at discovery time."""
    return sorted(
        f"tests.{path.stem}"
        for path in tests_directory.glob("test_*.py")
        if (not filters or any(name in path.stem for name in filters))
        and not any(name in path.stem for name in excluded)
    )


def partition_modules(modules: list[str], index: int, count: int) -> list[str]:
    """Divide a deterministic module list without dropping or duplicating tests."""
    if count < 1 or not 0 <= index < count:
        raise ValueError("Shard index must be in [0, shard count).")
    return modules[index::count]


def strict_unittest_success(output: str) -> bool:
    """Require a positive test count and an unqualified unittest OK summary."""
    lines = output.rstrip().splitlines()
    counts = re.findall(r"(?m)^Ran (\d+) tests? in [^\n]+$", output)
    return bool(lines and lines[-1].strip() == "OK" and len(counts) == 1
                and int(counts[0]) > 0)


def parse_unittest_slowest_tests(output: str) -> list[dict[str, object]]:
    """Read Python 3.12+ unittest --durations output without inventing timings."""
    marker = "Slowest test durations"
    if marker not in output:
        return []
    rows: list[dict[str, object]] = []
    for raw_line in output.split(marker, 1)[1].splitlines():
        line = raw_line.strip()
        if not line or line.startswith("-"):
            continue
        found = re.fullmatch(r"(\d+(?:\.\d+)?)s\s+(.+)", line)
        if not found:
            if rows:
                break
            continue
        rows.append({"test": found.group(2), "seconds": float(found.group(1))})
    return rows


def collect_test_diagnostics(module: str, stdout: str) -> list[dict]:
    """Retain only explicitly allowlisted, bounded synthetic test metrics.

    Successful modules normally discard stdout. Keep AAC measurements without
    collecting arbitrary application logs, paths, audio bytes or credentials.
    """
    if module != "tests.test_audio_decode":
        return []
    prefix = "AAC_STARTUP_DIAGNOSTIC "
    records = []
    formats = []
    cache_measurements = []
    cache_prefix = "AAC_CACHE_DIAGNOSTIC "
    long_measurements = []
    long_prefix = "AAC_LONG_DIAGNOSTIC "
    held_back_prefix = "AAC_HELD_BACK_QUALIFICATION "
    held_back_measurements = []
    seen_held_back = set()
    stereo_prefix = "AAC_STEREO_DIAGNOSTIC "
    stereo_measurements = []
    seen_stereo = set()
    packet_container_prefix = "AAC_PACKET_CONTAINER_DIAGNOSTIC "
    packet_container_measurements = []
    seen_packet_container = set()
    startup_probe_prefix = "AAC_STARTUP_PROBE_DIAGNOSTIC "
    startup_probe_measurements = []
    vocal_reuse_prefix = "AAC_VOCAL_REUSE_DIAGNOSTIC "
    vocal_reuse_measurements = []
    origin_cost_prefix = "AAC_ORIGIN_COST_DIAGNOSTIC "
    origin_cost_measurements = []
    seen_origin_cost = set()
    seek_history_prefix = "AAC_SEEK_HISTORY_DIAGNOSTIC "
    seek_history_measurements = []
    seen_seek_history = set()
    tail_prefix = "AAC_TAIL_DIAGNOSTIC "
    tail_measurements = []
    seen_tail = set()
    coding_prefix = "AAC_CODING_TOOL_DIAGNOSTIC "
    coding_measurements = []
    seen_coding = set()
    localized_prefix = "AAC_LOCALIZED_MATRIX "
    localized_measurements = []
    seen_localized = set()
    seen_formats = set()
    format_prefix = "AAC_FORMAT_DIAGNOSTIC "
    block_keys = {
        "first_frame", "stop_frame", "native_reference_mae", "native_source_mae",
        "reference_source_mae", "source_rms", "native_rms", "reference_rms",
        "native_peak_error", "reference_peak_error",
    }
    from math import isfinite

    def finite_number(value):
        return type(value) in (int, float) and isfinite(value)

    def native_error_fields(row):
        result = {}
        if row.get("error_type") in ("OSError", "RuntimeError", "ValueError",
                                     "PermissionError", "FileNotFoundError"):
            result["error_type"] = row["error_type"]
        if row.get("native_stage") in ("platform", "create-reader", "pcm-type",
                                       "pcm-negotiation", "current-type", "read-sample",
                                       "stream-error", "type-changed", "initial-format"):
            result["native_stage"] = row["native_stage"]
        code = row.get("hresult")
        if isinstance(code, str) and re.fullmatch(r"0X[0-9A-F]{8}", code):
            result["hresult"] = code
        return result

    for line in stdout.splitlines():
        if line.startswith(localized_prefix):
            if len(localized_measurements) >= 7 or len(line) > 4096:
                continue
            try:
                row = json.loads(line[len(localized_prefix):])
            except (ValueError, RecursionError):
                continue
            if not isinstance(row, dict):
                continue
            rate, channels = row.get("sample_rate"), row.get("channels")
            if type(rate) is not int or type(channels) is not int:
                continue
            key = (rate, channels)
            if key not in ((24000, 1), (32000, 1), (44100, 1), (48000, 1),
                           (44100, 2), (24000, 2), (32000, 2)) or key in seen_localized:
                continue
            enabled = channels == 1 or rate == 44100
            if row.get("production_enabled") is not enabled or type(row.get("passed")) is not bool:
                continue
            mean = row.get("full_reference_channel_mae")
            peak = row.get("full_reference_max_block_mae")
            if not all(isinstance(values, list) and len(values) == channels
                       and all(type(value) in (int, float) and 0 <= value <= 4
                               and isfinite(value) for value in values)
                       for values in (mean, peak)):
                continue
            # A maximum block mean cannot be below the weighted full mean
            # except for negligible floating-point rounding.
            if any(a > b + 1e-12 for a, b in zip(mean, peak)):
                continue
            timeline = row.get("timeline_failed_windows")
            reference = row.get("reference_failed_windows")
            if not all(isinstance(indices, list) and len(indices) <= 7
                       and all(type(index) is int and 0 <= index < 7 for index in indices)
                       and indices == sorted(set(indices)) for indices in (timeline, reference)):
                continue
            timeline_passed = not timeline
            reference_passed = max(peak) < 0.002 and not reference
            if (row.get("localized_timeline_passed") is not timeline_passed
                    or row.get("localized_reference_passed") is not reference_passed):
                continue
            # Older summary rows remain readable. New matrix fixtures also
            # supply all seven exact windows with independent channel metrics.
            window_fields = {}
            if "windows" in row:
                windows = row["windows"]
                count = rate * 2
                bounds = ((0, 100), (0, 1024), (512, 1536), (1024, 3072),
                          (rate, rate + 1024), (count - 1024, count),
                          (count - 100, count))
                if not isinstance(windows, list) or len(windows) != len(bounds):
                    continue
                clean = []
                failures = {"full": [], "reference": []}
                for index, (window, (first, stop)) in enumerate(zip(windows, bounds)):
                    if (not isinstance(window, dict)
                            or type(window.get("first_frame")) is not int
                            or type(window.get("stop_frame")) is not int
                            or (window["first_frame"], window["stop_frame"]) != (first, stop)):
                        break
                    item = {"first_frame": first, "stop_frame": stop}
                    for comparison in ("full", "reference"):
                        mean_key = comparison + "_channel_mae"
                        peak_key = comparison + "_max_block_mae"
                        averages, peaks = window.get(mean_key), window.get(peak_key)
                        if not all(isinstance(values, list) and len(values) == channels
                                   and all(type(value) in (int, float) and 0 <= value <= 4
                                           and isfinite(value) for value in values)
                                   for values in (averages, peaks)):
                            break
                        if any(a > b + 1e-12 for a, b in zip(averages, peaks)):
                            break
                        if stop - first <= 1024 and any(
                                abs(a - b) > 1e-12 for a, b in zip(averages, peaks)):
                            break
                        item.update({mean_key: averages, peak_key: peaks})
                        if max(peaks) >= 0.002:
                            failures[comparison].append(index)
                    else:
                        clean.append(item)
                        continue
                    break
                if (len(clean) != len(bounds) or failures["full"] != timeline
                        or failures["reference"] != reference):
                    continue
                window_fields["windows"] = clean
            seen_localized.add(key)
            localized_measurements.append({
                "kind": "aac_localized_matrix", "sample_rate": rate, "channels": channels,
                "production_enabled": enabled, "passed": row["passed"],
                "full_reference_channel_mae": mean, "full_reference_max_block_mae": peak,
                "localized_timeline_passed": timeline_passed,
                "localized_reference_passed": reference_passed,
                "timeline_failed_windows": timeline, "reference_failed_windows": reference,
                **window_fields,
            })
            continue
        if line.startswith(packet_container_prefix):
            if len(packet_container_measurements) >= 6 or len(line) > 4096:
                continue
            try:
                row = json.loads(line[len(packet_container_prefix):])
            except (ValueError, RecursionError):
                continue
            if not isinstance(row, dict):
                continue
            rate, mode = row.get("sample_rate"), row.get("mode")
            if (type(rate) is not int or rate not in (24000, 32000, 44100)
                    or mode not in ("default", "no-pns")
                    or row.get("packet_payload_equal") is not True):
                continue
            key = (rate, mode)
            count = rate * 2
            if (key in seen_packet_container or type(row.get("presentation_frames")) is not int
                    or row["presentation_frames"] != count):
                continue
            bounds = ((0, 100), (0, 1024), (1024, 3072), (count-100, count))
            windows = row.get("windows")
            if not isinstance(windows, list) or len(windows) != len(bounds):
                continue
            metrics = ("native_container_mae", "reference_container_mae",
                       "m4a_reference_mae", "adts_reference_mae")
            checked = []
            for window, bound in zip(windows, bounds):
                if (not isinstance(window, dict)
                        or any(type(window.get(k)) is not int for k in ("first_frame", "stop_frame"))
                        or (window["first_frame"], window["stop_frame"]) != bound):
                    break
                if not all(isinstance(window.get(k), list) and len(window[k]) == 2
                           and all(type(v) in (int, float) and 0 <= v <= 4 and isfinite(v)
                                   for v in window[k]) for k in metrics):
                    break
                # Distances between four PCM arrays form a cycle; no edge
                # can exceed the sum of the three other edges.
                if any(max(values) > sum(values)-max(values)+1e-12
                       for values in zip(*(window[k] for k in metrics))):
                    break
                checked.append({k: window[k] for k in ("first_frame", "stop_frame", *metrics)})
            if len(checked) == len(bounds):
                seen_packet_container.add(key)
                packet_container_measurements.append({
                    "kind": "aac_packet_container", "sample_rate": rate, "mode": mode,
                    "presentation_frames": count, "packet_payload_equal": True,
                    "windows": checked,
                    **{k.replace("_mae", "_passed"): all(max(w[k]) < 0.002 for w in checked)
                       for k in metrics},
                })
            continue
        if line.startswith(startup_probe_prefix):
            if startup_probe_measurements or len(line) > 4096:
                continue
            try:
                row = json.loads(line[len(startup_probe_prefix):])
            except (ValueError, RecursionError):
                continue
            if (not isinstance(row, dict) or type(row.get("sample_rate")) is not int
                    or row["sample_rate"] != 44100 or type(row.get("seconds")) is not int
                    or row["seconds"] != 180):
                continue
            windows = row.get("windows")
            if not isinstance(windows, list) or len(windows) != 2:
                continue
            checked = []
            for window, (first, stop) in zip(windows, ((0, 100), (512, 1536))):
                if (not isinstance(window, dict)
                        or type(window.get("first_frame")) is not int
                        or type(window.get("stop_frame")) is not int
                        or (window["first_frame"], window["stop_frame"]) != (first, stop)):
                    break
                observations = window.get("observations")
                if not isinstance(observations, list) or len(observations) != 2:
                    break
                clean = []
                for expected_cache, obs in zip((False, True), observations):
                    if (not isinstance(obs, dict) or obs.get("cache") is not expected_cache
                            or type(obs.get("native_calls")) is not int
                            or obs["native_calls"] != (1 if expected_cache else 2)):
                        break
                    times = obs.get("decode_ms")
                    if (not isinstance(times, list) or len(times) != 4
                            or not all(type(t) in (int, float) and 0 <= t <= 600000
                                       and isfinite(t) for t in times)):
                        break
                    ordered = sorted(times)
                    clean.append({"cache": expected_cache, "native_calls": obs["native_calls"],
                                  "decode_ms": times, "median_ms": (ordered[1]+ordered[2])/2})
                if len(clean) != 2:
                    break
                checked.append({"first_frame": first, "stop_frame": stop, "observations": clean})
            if len(checked) == 2:
                startup_probe_measurements.append({
                    "kind": "aac_startup_probe", "sample_rate": 44100, "seconds": 180,
                    "windows": checked,
                })
            continue
        if line.startswith(vocal_reuse_prefix):
            if vocal_reuse_measurements or len(line) > 4096:
                continue
            try:
                row = json.loads(line[len(vocal_reuse_prefix):])
            except (ValueError, RecursionError):
                continue
            if (not isinstance(row, dict) or type(row.get("sample_rate")) is not int
                    or row["sample_rate"] != 44100 or type(row.get("seconds")) is not int
                    or row["seconds"] != 180):
                continue
            observations = row.get("observations")
            if not isinstance(observations, list) or len(observations) != 2:
                continue
            checked = []
            for expected_cache, obs in zip((False, True), observations):
                if not isinstance(obs, dict) or obs.get("cache") is not expected_cache:
                    break
                windows = obs.get("windows")
                if not isinstance(windows, list) or len(windows) != 2:
                    break
                clean = []
                for window, (first, stop) in zip(windows, ((0, 1984500), (5953500, 7938000))):
                    if (not isinstance(window, dict)
                            or type(window.get("first_frame")) is not int
                            or type(window.get("stop_frame")) is not int
                            or (window["first_frame"], window["stop_frame"]) != (first, stop)
                            or type(window.get("native_calls")) is not int
                            or window["native_calls"] != (0 if expected_cache else 1)
                            or type(window.get("decode_ms")) not in (int, float)
                            or not 0 <= window["decode_ms"] <= 600000
                            or not isfinite(window["decode_ms"])):
                        break
                    clean.append({k: window[k] for k in (
                        "first_frame", "stop_frame", "native_calls", "decode_ms")})
                if len(clean) != 2:
                    break
                checked.append({"cache": expected_cache, "windows": clean})
            if len(checked) == 2:
                vocal_reuse_measurements.append({
                    "kind": "aac_vocal_reuse", "sample_rate": 44100, "seconds": 180,
                    "observations": checked,
                })
            continue
        if line.startswith(origin_cost_prefix):
            if len(origin_cost_measurements) >= 4 or len(line) > 4096:
                continue
            try:
                row = json.loads(line[len(origin_cost_prefix):])
            except (ValueError, RecursionError):
                continue
            if not isinstance(row, dict):
                continue
            rate, seconds, mode = row.get("sample_rate"), row.get("seconds"), row.get("mode")
            if (type(rate) is not int or rate != 44100 or type(seconds) is not int
                    or seconds not in (30, 180) or mode not in ("default", "no-pns")):
                continue
            key = (seconds, mode)
            def valid_ms(value):
                return type(value) in (int, float) and 0 <= value <= 600000 and isfinite(value)
            if key in seen_origin_cost or not valid_ms(row.get("full_ms")):
                continue
            count = rate * seconds
            bounds = ((count//2, count//2+100), (count-200, count-100), (count-100, count))
            windows = row.get("windows")
            if not isinstance(windows, list) or len(windows) != len(bounds):
                continue
            checked = []
            metrics = ("seek_full_mae", "origin_full_mae")
            for window, (first, stop) in zip(windows, bounds):
                if (not isinstance(window, dict)
                        or type(window.get("first_frame")) is not int
                        or type(window.get("stop_frame")) is not int
                        or (window["first_frame"], window["stop_frame"]) != (first, stop)
                        or not all(valid_ms(window.get(k)) for k in ("seek_ms", "origin_ms"))):
                    break
                if not all(isinstance(window.get(k), list) and len(window[k]) == 2
                           and all(type(v) in (int, float) and 0 <= v <= 4 and isfinite(v)
                                   for v in window[k]) for k in metrics):
                    break
                checked.append({k: window[k] for k in (
                    "first_frame", "stop_frame", "seek_ms", "origin_ms", *metrics)})
            if len(checked) == len(bounds):
                seen_origin_cost.add(key)
                origin_cost_measurements.append({
                    "kind": "aac_origin_cost", "sample_rate": rate, "seconds": seconds,
                    "mode": mode, "full_ms": row["full_ms"], "windows": checked,
                    "seek_passed": all(max(w["seek_full_mae"]) < 0.002 for w in checked),
                    "origin_passed": all(max(w["origin_full_mae"]) < 0.002 for w in checked),
                })
            continue
        if line.startswith(seek_history_prefix):
            if len(seek_history_measurements) >= 4 or len(line) > 4096:
                continue
            try:
                row = json.loads(line[len(seek_history_prefix):])
            except (ValueError, RecursionError):
                continue
            if not isinstance(row, dict):
                continue
            rate, mode = row.get("sample_rate"), row.get("mode")
            if (type(rate) is not int or rate not in (32000, 44100)
                    or mode not in ("default", "no-pns")):
                continue
            key = (rate, mode)
            count = rate * 6
            if (key in seen_seek_history
                    or type(row.get("presentation_frames")) is not int
                    or row["presentation_frames"] != count):
                continue
            bounds = [(first, stop, first-prefix)
                      for first, stop in ((count-200, count-100), (count-100, count))
                      for prefix in (0, rate, 3*rate)]
            windows = row.get("windows")
            if not isinstance(windows, list) or len(windows) != len(bounds):
                continue
            metrics = ("full_reference_mae", "window_full_mae", "window_reference_mae")
            fields = ("first_frame", "stop_frame", "request_first_frame")
            checked = []
            for window, bound in zip(windows, bounds):
                if (not isinstance(window, dict)
                        or any(type(window.get(k)) is not int for k in fields)
                        or tuple(window[k] for k in fields) != bound):
                    break
                if not all(isinstance(window.get(k), list) and len(window[k]) == 2
                           and all(type(v) in (int, float) and 0 <= v <= 4 and isfinite(v)
                                   for v in window[k]) for k in metrics):
                    break
                if any(max(a, b, c) > a + b + c - max(a, b, c) + 1e-12
                       for a, b, c in zip(*(window[k] for k in metrics))):
                    break
                # A fixed target window has the same full/reference baseline
                # for all three requested histories.
                if (len(checked) % 3 and window["full_reference_mae"]
                        != checked[-1]["full_reference_mae"]):
                    break
                checked.append({k: window[k] for k in (*fields, *metrics)})
            if len(checked) == len(bounds):
                seen_seek_history.add(key)
                seek_history_measurements.append({
                    "kind": "aac_seek_history", "sample_rate": rate, "mode": mode,
                    "presentation_frames": count, "windows": checked,
                    "localized_timeline_passed": all(max(w["window_full_mae"]) < 0.002
                                                     for w in checked),
                })
            continue
        if line.startswith(tail_prefix):
            if len(tail_measurements) >= 12 or len(line) > 4096:
                continue
            try:
                row = json.loads(line[len(tail_prefix):])
            except (ValueError, RecursionError):
                continue
            if not isinstance(row, dict):
                continue
            rate, length_mode, mode = (row.get("sample_rate"), row.get("length_mode"),
                                       row.get("mode"))
            if (type(rate) is not int or rate not in (24000, 32000, 44100)
                    or length_mode not in ("two-seconds", "aligned")
                    or mode not in ("default", "no-pns")):
                continue
            key = (rate, length_mode, mode)
            if key in seen_tail:
                continue
            count = rate * 2
            if length_mode == "aligned":
                count += (-count) % 1024
            extra = row.get("reference_extra_frames")
            if (type(row.get("presentation_frames")) is not int
                    or row["presentation_frames"] != count
                    or type(extra) is not int or not 0 <= extra <= 2048):
                continue
            bounds = ((count // 2, count // 2 + 1024), (count - 1024, count),
                      (count - 200, count - 100), (count - 100, count))
            windows = row.get("windows")
            if not isinstance(windows, list) or len(windows) != len(bounds):
                continue
            metrics = ("native_source_mae", "reference_source_mae",
                       "native_reference_mae", "window_full_mae")
            checked = []
            for window, (first, stop) in zip(windows, bounds):
                if (not isinstance(window, dict)
                        or type(window.get("first_frame")) is not int
                        or type(window.get("stop_frame")) is not int
                        or (window["first_frame"], window["stop_frame"]) != (first, stop)):
                    break
                if not all(isinstance(window.get(metric), list)
                           and len(window[metric]) == 2
                           and all(type(v) in (int, float) and 0 <= v <= 4 and isfinite(v)
                                   for v in window[metric]) for metric in metrics):
                    break
                # All three comparisons use the same aligned source samples.
                if any(max(a, b, c) > a + b + c - max(a, b, c) + 1e-12
                       for a, b, c in zip(*(window[k] for k in metrics[:3]))):
                    break
                checked.append({"first_frame": first, "stop_frame": stop,
                                **{k: window[k] for k in metrics}})
            if len(checked) == len(bounds):
                seen_tail.add(key)
                tail_measurements.append({
                    "kind": "aac_tail", "sample_rate": rate,
                    "length_mode": length_mode, "mode": mode,
                    "presentation_frames": count, "reference_extra_frames": extra,
                    "windows": checked,
                    "localized_timeline_passed": all(max(w["window_full_mae"]) < 0.002
                                                     for w in checked),
                    "sampled_reference_passed": all(max(w["native_reference_mae"]) < 0.002
                                                    for w in checked),
                })
            continue
        if line.startswith(coding_prefix):
            if len(coding_measurements) >= 12 or len(line) > 4096:
                continue
            try:
                row = json.loads(line[len(coding_prefix):])
            except (ValueError, RecursionError):
                continue
            if not isinstance(row, dict):
                continue
            rate, bitrate, mode = (row.get("sample_rate"), row.get("bitrate_kbps"), row.get("mode"))
            if (type(rate) is not int or type(bitrate) is not int
                    or (rate, bitrate) not in ((24000, 128), (32000, 128), (48000, 192))
                    or mode not in ("default", "no-pns", "no-is", "no-pns-is")):
                continue
            key = (rate, mode)
            if key in seen_coding:
                continue
            bounds = ((0, 100), (0, 1024), (1024, 3072))
            windows = row.get("windows")
            if not isinstance(windows, list) or len(windows) != len(bounds):
                continue
            checked = []
            metrics = ("reference_source_mae", "restored_source_mae", "restored_reference_mae")
            for window, (first, stop) in zip(windows, bounds):
                if (not isinstance(window, dict)
                        or type(window.get("first_frame")) is not int or window["first_frame"] != first
                        or type(window.get("stop_frame")) is not int or window["stop_frame"] != stop
                        or not all(finite_number(window.get(k)) and 0 <= window[k] <= 4 for k in metrics)):
                    break
                checked.append({"first_frame": first, "stop_frame": stop,
                                **{k: window[k] for k in metrics}})
            if len(checked) == len(bounds):
                seen_coding.add(key)
                coding_measurements.append({
                    "kind": "aac_coding_tools", "sample_rate": rate,
                    "bitrate_kbps": bitrate, "mode": mode, "windows": checked,
                    "reference_prefix_passed": all(w["restored_reference_mae"] < 0.002 for w in checked),
                })
            continue
        if line.startswith(held_back_prefix):
            if len(held_back_measurements) >= 8 or len(line) > 4096:
                continue
            try:
                row = json.loads(line[len(held_back_prefix):])
            except (ValueError, RecursionError):
                continue
            if not isinstance(row, dict):
                continue
            rate, bitrate, fixture = (row.get("sample_rate"), row.get("bitrate_kbps"),
                                      row.get("fixture"))
            if (type(rate) is not int or rate not in (24000, 32000)
                    or type(bitrate) is not int or bitrate not in (96, 192)
                    or fixture not in ("immediate", "silence-then-tone")
                    or row.get("recovery_applied") is not True
                    or type(row.get("copy_count")) is not int or row["copy_count"] != 1):
                continue
            key = (rate, bitrate, fixture)
            count = rate * 2
            bounds = ((0, 100), (0, 1024), (512, 1536), (1024, 3072), (count-100, count))
            windows = row.get("windows")
            if key in seen_held_back or not isinstance(windows, list) or len(windows) != len(bounds):
                continue
            metrics = ("window_full_mae", "window_reference_mae", "window_source_mae")
            checked = []
            for window, bound in zip(windows, bounds):
                if (not isinstance(window, dict)
                        or any(type(window.get(k)) is not int for k in ("first_frame", "stop_frame"))
                        or (window["first_frame"], window["stop_frame"]) != bound
                        or not all(isinstance(window.get(k), list) and len(window[k]) == 2
                                   and all(type(v) in (int, float) and 0 <= v <= 4 and isfinite(v)
                                           for v in window[k]) for k in metrics)):
                    break
                checked.append({k: window[k] for k in ("first_frame", "stop_frame", *metrics)})
            if len(checked) == len(bounds):
                seen_held_back.add(key)
                held_back_measurements.append({
                    "kind": "aac_held_back_qualification", "sample_rate": rate,
                    "bitrate_kbps": bitrate, "fixture": fixture,
                    "recovery_applied": True, "copy_count": 1, "windows": checked,
                    "timeline_passed": all(max(w["window_full_mae"]) < 0.002 for w in checked),
                    "reference_passed": all(max(w["window_reference_mae"]) < 0.002 for w in checked),
                })
            continue
        if line.startswith(stereo_prefix):
            if len(stereo_measurements) >= 8 or len(line) > 4096:
                continue
            try:
                row = json.loads(line[len(stereo_prefix):])
            except (ValueError, RecursionError):
                continue
            if not isinstance(row, dict):
                continue
            rate, bitrate, fixture = (row.get("sample_rate"), row.get("bitrate_kbps"),
                                      row.get("fixture"))
            if (type(rate) is not int or rate not in (24000, 32000)
                    or type(bitrate) is not int or bitrate not in (96, 192)
                    or fixture not in ("immediate", "silence-then-tone")):
                continue
            key = (rate, bitrate, fixture)
            if key in seen_stereo:
                continue
            windows = row.get("windows")
            bounds = ((0, 100), (0, 1024), (1024, 3072))
            if not isinstance(windows, list) or len(windows) != len(bounds):
                continue
            checked = []
            metrics = ("reference_source_mae", "native_source_mae", "restored_source_mae",
                       "native_reference_mae", "restored_reference_mae", "restored_native_mae")
            for window, (first, stop) in zip(windows, bounds):
                if (not isinstance(window, dict)
                        or type(window.get("first_frame")) is not int or window["first_frame"] != first
                        or type(window.get("stop_frame")) is not int or window["stop_frame"] != stop
                        or not all(finite_number(window.get(k)) and 0 <= window[k] <= 4
                                   for k in metrics)):
                    break
                checked.append({"first_frame": first, "stop_frame": stop,
                                **{k: window[k] for k in metrics}})
            if len(checked) == len(bounds):
                seen_stereo.add(key)
                stereo_measurements.append({
                    "kind": "aac_stereo_source", "sample_rate": rate,
                    "bitrate_kbps": bitrate, "fixture": fixture, "windows": checked,
                    "reference_prefix_passed": all(w["restored_reference_mae"] < 0.002 for w in checked),
                    "source_startup_improved": checked[0]["restored_source_mae"] < checked[0]["native_source_mae"],
                })
            continue
        if line.startswith(long_prefix):
            if long_measurements or len(line) > 4096:
                continue
            try:
                row = json.loads(line[len(long_prefix):])
            except (ValueError, RecursionError):
                continue
            if not isinstance(row, dict):
                continue
            rate, count = 48000, 14400000
            size = row.get("source_bytes")
            full_ms, full_mae = row.get("full_ms"), row.get("full_mae")
            if (row.get("fixture") != "five-minute-aac"
                    or type(size) is not int or not 0 < size <= 256 * 1024 * 1024
                    or any(type(row.get(key)) is not int or row[key] != expected
                           for key, expected in (("sample_rate", rate), ("channels", 2),
                                                 ("presentation_frames", count), ("copy_count", 1)))
                    or not finite_number(full_ms) or not 0 <= full_ms <= 300000
                    or not finite_number(full_mae) or full_mae < 0):
                continue
            expected_windows = ((0, 100), (0, 1024), (512, 1536),
                                (rate * 60 + 1, rate * 60 + 1025),
                                (rate * 150 + 17, rate * 150 + 1041),
                                (count - 4096, count - 3072), (count - 100, count))
            windows = row.get("windows")
            if not isinstance(windows, list) or len(windows) != len(expected_windows):
                continue
            checked = []
            for window, (first, stop) in zip(windows, expected_windows):
                if (not isinstance(window, dict)
                        or type(window.get("first_frame")) is not int or window["first_frame"] != first
                        or type(window.get("stop_frame")) is not int or window["stop_frame"] != stop):
                    break
                keys = ("full_mae", "reference_mae", "elapsed_ms")
                if (not all(finite_number(window.get(key)) and window[key] >= 0 for key in keys)
                        or window["elapsed_ms"] > 300000):
                    break
                checked.append({"first_frame": first, "stop_frame": stop,
                                **{key: window[key] for key in keys}})
            if len(checked) == len(expected_windows):
                long_measurements.append({
                    "kind": "aac_long", "fixture": "five-minute-aac",
                    "sample_rate": rate, "channels": 2, "presentation_frames": count,
                    "source_bytes": size, "copy_count": 1, "full_ms": full_ms,
                    "full_mae": full_mae, "windows": checked,
                    "passed": full_mae < 0.002 and all(
                        max(w["full_mae"], w["reference_mae"]) < 0.002 for w in checked),
                })
            continue
        if line.startswith(cache_prefix):
            if cache_measurements or len(line) > 2048:
                continue
            try:
                row = json.loads(line[len(cache_prefix):])
            except (ValueError, RecursionError):
                continue
            if not isinstance(row, dict):
                continue
            size = row.get("source_bytes")
            if (row.get("fixture") != "large-padded-m4a"
                    or type(size) is not int or not 64 * 1024 * 1024 < size <= 256 * 1024 * 1024
                    or any(type(row.get(key)) is not int or row[key] != expected
                           for key, expected in (("sample_rate", 48000), ("channels", 2),
                                                 ("request_frames", 100)))):
                continue
            clean = {"kind": "aac_cache", "fixture": "large-padded-m4a",
                     "source_bytes": size, "sample_rate": 48000, "channels": 2,
                     "request_frames": 100}
            for mode, count in (("cold", 3), ("warm", 1)):
                item = row.get(mode)
                if not isinstance(item, dict):
                    break
                elapsed = item.get("elapsed_ms")
                if (type(item.get("copy_count")) is not int or item["copy_count"] != count
                        or not isinstance(elapsed, list) or len(elapsed) != 3
                        or not all(finite_number(t) and 0 <= t <= 300000 for t in elapsed)):
                    break
                clean[mode] = {"copy_count": count, "logical_copy_bytes": size * count,
                               "elapsed_ms": elapsed, "total_ms": sum(elapsed)}
            if "cold" in clean and "warm" in clean:
                cache_measurements.append(clean)
            continue
        if line.startswith(format_prefix) and len(line) <= 4096:
            try:
                row = json.loads(line[len(format_prefix):])
            except (ValueError, RecursionError):
                continue
            if not isinstance(row, dict):
                continue
            rate, channels = row.get("sample_rate"), row.get("channels")
            if type(rate) is not int or type(channels) is not int:
                continue
            key = (rate, channels)
            if key not in ((24000, 1), (24000, 2), (32000, 1), (32000, 2),
                           (44100, 1), (48000, 1)) or key in seen_formats:
                continue
            status = row.get("status")
            if status not in ("candidate-error", "edit-mismatch", "format-mismatch",
                              "length-mismatch", "invalid-pcm", "measured"):
                continue
            clean = {"kind": "aac_format", "sample_rate": rate,
                     "channels": channels, "status": status}
            for name in ("offset_frames", "presentation_frames"):
                value = row.get(name)
                if type(value) is int and 0 <= value <= rate * 4:
                    clean[name] = value
            if status == "measured":
                first, tail = row.get("first_mae"), row.get("tail_mae")
                if (not finite_number(first) or not finite_number(tail)
                        or first < 0 or tail < 0
                        or clean.get("offset_frames") != 1024
                        or clean.get("presentation_frames") != rate * 2):
                    continue
                clean.update(first_mae=first, tail_mae=tail,
                             recovered=max(first, tail) < 0.002)
            windows = row.get("windows")
            if (status == "measured" and type(row.get("production_enabled")) is bool
                    and isinstance(windows, list) and len(windows) == 5):
                expected = ((0, 100), (512, 1536), (1024, 2048),
                            (rate // 2 + 1, rate // 2 + 1025), (rate * 2 - 100, rate * 2))
                checked = []
                for window, (first_frame, stop_frame) in zip(windows, expected):
                    if (not isinstance(window, dict)
                            or window.get("first_frame") != first_frame
                            or window.get("stop_frame") != stop_frame):
                        break
                    full_mae, reference_mae = window.get("full_mae"), window.get("reference_mae")
                    if (not finite_number(full_mae) or not finite_number(reference_mae)
                            or min(full_mae, reference_mae) < 0):
                        break
                    checked.append({"first_frame": first_frame, "stop_frame": stop_frame,
                                    "full_mae": full_mae, "reference_mae": reference_mae})
                if len(checked) == len(expected):
                    clean["production_enabled"] = row["production_enabled"]
                    clean["windows"] = checked
                    clean["windows_passed"] = all(
                        max(w["full_mae"], w["reference_mae"]) < 0.002 for w in checked)
            if status == "candidate-error":
                if row.get("error_stage") in ("copy", "native-decode"):
                    clean["error_stage"] = row["error_stage"]
                clean.update(native_error_fields(row))
            if rate == 24000 and isinstance(row.get("native_probes"), list):
                probes = []
                seen_probes = set()
                for probe in row["native_probes"][:2]:
                    if not isinstance(probe, dict):
                        continue
                    kind, probe_status = probe.get("probe"), probe.get("status")
                    if (kind not in ("metadata", "original-window") or kind in seen_probes
                            or probe_status not in ("measured", "candidate-error",
                                                   "format-mismatch", "length-mismatch",
                                                   "invalid-pcm")):
                        continue
                    item = {"probe": kind, "status": probe_status}
                    if probe_status == "candidate-error":
                        item.update(native_error_fields(probe))
                    for name, maximum in (("native_rate", 384000), ("native_channels", 64),
                                          ("native_frames", 1536000)):
                        value = probe.get(name)
                        if type(value) is int and 0 < value <= maximum:
                            item[name] = value
                    tail = probe.get("tail_mae")
                    if kind == "original-window" and probe_status == "measured" and finite_number(tail) and tail >= 0:
                        item["tail_mae"] = tail
                    seen_probes.add(kind)
                    probes.append(item)
                clean["native_probes"] = probes
            if key in ((24000, 2), (32000, 2)):
                probe = row.get("pcm16_probe")
                if isinstance(probe, dict):
                    probe_status = probe.get("status")
                    if probe_status in ("candidate-error", "format-mismatch", "length-mismatch", "invalid-pcm"):
                        clean["pcm16_probe"] = {"status": probe_status, **native_error_fields(probe)}
                    elif probe_status == "measured":
                        keys = ("first_100_mae", "first_1024_mae", "tail_mae", "default_mae")
                        if all(finite_number(probe.get(k)) and probe[k] >= 0 for k in keys):
                            clean["pcm16_probe"] = {
                                "status": probe_status, **{k: probe[k] for k in keys},
                                "recovered": max(probe[k] for k in keys[:3]) < 0.002,
                            }
                channel_mae = row.get("startup_100_channel_mae")
                if (isinstance(channel_mae, list) and len(channel_mae) == 2
                        and all(finite_number(value) and value >= 0 for value in channel_mae)):
                    clean["startup_100_channel_mae"] = channel_mae
                alternatives = row.get("startup_alternatives")
                if key == (32000, 2) and isinstance(alternatives, list):
                    checked_alts = []
                    seen_containers = set()
                    for alt in alternatives[:2]:
                        if not isinstance(alt, dict):
                            continue
                        container, alt_status = alt.get("container"), alt.get("status")
                        if (container not in ("no-edit-m4a", "adts")
                                or container in seen_containers
                                or alt_status not in ("measured", "candidate-error")):
                            continue
                        item = {"container": container, "status": alt_status}
                        if alt_status == "measured":
                            keys = ("reference_mae", "first_100_mae", "first_1024_mae", "tail_mae")
                            if not all(finite_number(alt.get(k)) and alt[k] >= 0 for k in keys):
                                continue
                            item.update({k: alt[k] for k in keys})
                            item["recovered"] = max(item[k] for k in keys) < 0.002
                        seen_containers.add(container)
                        checked_alts.append(item)
                    clean["startup_alternatives"] = checked_alts
            seen_formats.add(key)
            formats.append(clean)
            continue
        if len(records) >= 4 or not line.startswith(prefix) or len(line) > 16384:
            continue
        try:
            data = json.loads(line[len(prefix):])
        except (ValueError, RecursionError):
            continue
        if not isinstance(data, dict):
            continue
        rate, fixture = data.get("sample_rate"), data.get("fixture")
        if type(rate) is not int or rate not in (44100, 48000):
            continue
        if fixture not in ("immediate", "silence-then-tone"):
            continue
        blocks = data.get("blocks")
        if not isinstance(blocks, list) or len(blocks) != 4:
            continue
        if not all(isinstance(block, dict) and block_keys <= block.keys()
                   and all(finite_number(block[key]) for key in block_keys)
                   for block in blocks):
            continue
        native_frames, reference_frames = data.get("native_frames"), data.get("reference_frames")
        if (type(native_frames) is not int or native_frames != rate * 2
                or type(reference_frames) is not int or reference_frames < native_frames):
            continue
        edit = data.get("edit")
        if edit is not None and (
            not isinstance(edit, list) or len(edit) != 2
            or not all(value is None or finite_number(value) for value in edit)
        ):
            continue
        candidates = []
        raw_candidates = data.get("priming_candidates")
        if isinstance(raw_candidates, list):
            for candidate in raw_candidates[:3]:
                if not isinstance(candidate, dict):
                    continue
                container = candidate.get("container")
                status = candidate.get("status")
                if container not in ("no-edit-m4a", "adts", "copy-no-edit") or status not in (
                    "measured", "format-mismatch", "candidate-error"
                ):
                    continue
                clean = {"container": container, "status": status}
                for key in ("offset_frames", "native_frames", "reference_frames",
                            "reference_first_mae", "reference_tail_mae",
                            "native_first_mae", "native_tail_mae"):
                    value = candidate.get(key)
                    if finite_number(value):
                        clean[key] = value
                for key in ("comparable", "recovered"):
                    if type(candidate.get(key)) is bool:
                        clean[key] = candidate[key]
                candidates.append(clean)
        records.append({
            "kind": "aac_startup", "sample_rate": rate, "fixture": fixture,
            "edit": edit, "native_frames": native_frames,
            "reference_frames": reference_frames,
            "blocks": [{key: block[key] for key in sorted(block_keys)} for block in blocks],
            **({"priming_candidates": candidates} if candidates else {}),
        })
    return (records + formats + cache_measurements + long_measurements + stereo_measurements
            + coding_measurements + localized_measurements + tail_measurements
            + seek_history_measurements + origin_cost_measurements + vocal_reuse_measurements
            + startup_probe_measurements
            + packet_container_measurements + held_back_measurements)


def main() -> int:
    # This process prints captured Unicode too, not just the child processes.
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("filters", nargs="*", help="only run modules whose name contains one of these")
    parser.add_argument("--timeout", type=float, default=180.0)
    parser.add_argument("--repeat", type=int, default=1, help="run each selected module this many times")
    parser.add_argument("--exclude", action="append", default=[], metavar="NAME",
                        help="exclude modules whose filename contains NAME (repeatable)")
    parser.add_argument("--shard-index", type=int, default=0,
                        help="zero-based shard index")
    parser.add_argument("--shard-count", type=int, default=1,
                        help="number of independent shards")
    parser.add_argument("--verbose", action="store_true",
                        help="include the active test name in captured timeout diagnostics")
    parser.add_argument("--report", type=Path, help="write per-run status and seconds as JSON")
    parser.add_argument("--require-no-skips", action="store_true",
                        help="fail on skips, expected failures or missing/empty unittest summaries")
    args = parser.parse_args()
    if args.shard_count < 1 or not 0 <= args.shard_index < args.shard_count:
        parser.error("Shard index must be in [0, shard count).")

    root = Path(__file__).resolve().parents[1]
    # Run the repository test/debug harness only with a working Rust toolchain
    # and current Python native wheel. Imported test modules remain testable
    # independently so isolated negative prerequisite tests can use mocks.
    sys.path.insert(0, str(root))
    from scripts.rust_prerequisites import (
        RustPrerequisiteError, require_developer_environment,
    )
    try:
        require_developer_environment()
    except RustPrerequisiteError as error:
        print(f"[Rust prerequisite] {error}", file=sys.stderr)
        return 2
    modules = discover_modules(root / "tests", args.filters, args.exclude)
    if not modules:
        print("No test modules match the given filters.")
        return 1
    modules = partition_modules(modules, args.shard_index, args.shard_count)
    if not modules:
        print("This test shard is empty; check the CI matrix.")
        return 1
    print(f"Shard {args.shard_index + 1}/{args.shard_count}: {len(modules)} modules", flush=True)
    environment = os.environ.copy()
    environment.setdefault("QT_QPA_PLATFORM", "offscreen")
    # Korean log lines otherwise hit the locale codec (cp949) and kill the
    # output reader, dropping exactly the text a failure report needs.
    environment.setdefault("PYTHONIOENCODING", "utf-8")
    failures: list[str] = []
    runs: list[dict[str, object]] = []
    started = perf_counter()

    for module in modules * max(1, args.repeat):
        begin = perf_counter()
        try:
            completed = subprocess.run(
                [sys.executable, "-m", "unittest", module, "-v" if args.verbose else "-q",
                 *(["--durations", "5"] if sys.version_info >= (3, 12) else [])],
                cwd=root,
                env=environment,
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                timeout=args.timeout,
            )
        except subprocess.TimeoutExpired as error:
            seconds = perf_counter() - begin
            print(f"TIMEOUT {module} (>{args.timeout:g}s)", flush=True)
            output = (_text(error.stdout) + _text(error.stderr)).strip()
            if output:  # what it was doing when it hung
                print(output[-8000:], flush=True)
            failures.append(module)
            runs.append({"module": module, "status": "timeout", "seconds": round(seconds, 2)})
            continue

        seconds = perf_counter() - begin
        incomplete = args.require_no_skips and not strict_unittest_success(completed.stderr)
        status = "fail" if completed.returncode or incomplete else "pass"
        summary = re.search(r"Ran (\d+) tests?", completed.stderr)
        skipped = re.search(r"\bskipped=(\d+)", completed.stderr)
        slow_tests = parse_unittest_slowest_tests(completed.stderr)
        diagnostics = collect_test_diagnostics(module, completed.stdout)
        runs.append({
            "module": module, "status": status, "seconds": round(seconds, 2),
            "returncode": completed.returncode,
            **({"strict_no_skips": True, "strict_summary_passed": not incomplete}
               if args.require_no_skips else {}),
            "tests": int(summary.group(1)) if summary else 0,
            "skipped": int(skipped.group(1)) if skipped else 0,
            "slowest_tests": slow_tests,
            **({"diagnostics": diagnostics} if diagnostics else {}),
        })
        for diagnostic in diagnostics:
            print("TEST_DIAGNOSTIC " + json.dumps(diagnostic, sort_keys=True), flush=True)
        if status == "fail":
            print(f"FAIL    {module} ({seconds:.1f}s, exit {completed.returncode})", flush=True)
            if incomplete and not completed.returncode:
                print("Strict gate: skipped/expected-failure, zero tests or missing clean summary", flush=True)
            output = (completed.stdout + completed.stderr).strip()
            if output:
                print(output, flush=True)
            failures.append(module)
        else:
            print(f"PASS    {module} ({seconds:.1f}s)", flush=True)
            if seconds >= 10.0 and slow_tests:
                detail = ", ".join(
                    f"{row['test']} {row['seconds']:.2f}s" for row in slow_tests[:3]
                )
                print(f"  Slow test cases: {detail}", flush=True)

    total = len(runs)
    print(f"\n{total - len(failures)}/{total} module runs passed in {perf_counter() - started:.0f}s")
    print(f"Tests: {sum(run.get('tests', 0) for run in runs)}, skipped: {sum(run.get('skipped', 0) for run in runs)}")
    slowest = sorted(runs, key=lambda run: run["seconds"], reverse=True)[:5]
    print("Slowest: " + ", ".join(f"{run['module'].removeprefix('tests.')} {run['seconds']}s" for run in slowest))
    if args.report is not None:
        args.report.write_text(json.dumps(runs, indent=2), encoding="utf-8")
    if failures:
        print("Failed modules:")
        print("\n".join(f"- {module}" for module in dict.fromkeys(failures)))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
