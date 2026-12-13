"""Collect strict, anonymized local M4A results for explicitly chosen files.

Run from the repository root with the matching Windows developer environment.
Each file is verified in its own Python process. No recursive discovery,
external uploads, decoder policy changes or source-file edits.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import subprocess
import sys

MAX_FILES = 32
MAX_TIMEOUT = 1800
MIN_TIMEOUT = 60
REGIONS = ("first100", "startup", "interior", "tail", "last100")
STATUSES = ("passed", "startup-reference-mismatch", "reference-mismatch",
            "native-window-mismatch")
CHECKS = ("passed", "localized_timeline_passed", "localized_reference_passed")
MAE_LIMIT = 0.002  # Current verifier contract; not a decoder policy.


def _error(index, reason):
    return {"case": index, "outcome": "error", "reason": reason}


def _summarize(index, result):
    """Accept only the current verifier schema, never arbitrary child text."""
    try:
        report = json.loads(result.stdout)
        if not isinstance(report, dict) or report.get("schema") != 1:
            raise ValueError("Invalid verifier schema")
        if result.returncode == 2 and report.get("status") == "error":
            return _error(index, "verifier-error")
        if (result.returncode == 1 and report.get("status") == "source-changed"
                and report.get("source_unchanged") is False
                and report.get("passed") is False):
            return {"case": index, "outcome": "failed", "status": "source-changed"}
        if result.returncode not in (0, 1) or report.get("status") not in STATUSES:
            raise ValueError("Invalid verifier status")
        if report.get("source_unchanged") is not True:
            raise ValueError("Missing source integrity")
        rate, channels, frames = (report[key] for key in
                                  ("sample_rate", "channels", "presentation_frames"))
        if (type(rate) is not int or rate not in (24000, 32000, 44100, 48000)
                or type(channels) is not int or channels not in (1, 2)
                or type(frames) is not int or not 3072 <= frames <= 600 * rate):
            raise ValueError("Invalid format")
        if any(type(report[key]) is not bool for key in (*CHECKS, "strict_localized_passed")):
            raise ValueError("Invalid gate")
        regions = report["full_reference_failed_regions"]
        if (not isinstance(regions, list) or any(region not in REGIONS for region in regions)
                or len(set(regions)) != len(regions)):
            raise ValueError("Invalid regions")
        failures = [key for key in CHECKS if not report[key]]
        if regions:
            failures.append("full_reference_failed_regions")
        strict = not failures
        if (report["strict_localized_passed"] is not strict
                or report["strict_localized_failed_checks"] != failures
                or (result.returncode == 0) != strict
                or (strict and report["status"] != "passed")):
            raise ValueError("Inconsistent strict outcome")
        mae = report["full_mae"]
        block_mae = report["full_reference_max_block_mae"]
        if (not isinstance(block_mae, list) or len(block_mae) != channels
                or any(type(value) not in (int, float) or not math.isfinite(value) or value < 0
                       for value in [mae, *block_mae])):
            raise ValueError("Invalid metrics")
        indices = {}
        for key in ("localized_timeline_failed_windows", "localized_reference_failed_windows"):
            values = report[key]
            if (not isinstance(values, list) or any(type(i) is not int or not 0 <= i < 7 for i in values)
                    or len(set(values)) != len(values)):
                raise ValueError("Invalid window indices")
            indices[key] = values
        if (report["passed"] != (report["status"] == "passed")
                or (report["passed"] and mae >= MAE_LIMIT)
                or report["localized_timeline_passed"] != (not indices["localized_timeline_failed_windows"])
                or report["localized_reference_passed"] != (
                    max(block_mae) < MAE_LIMIT and not indices["localized_reference_failed_windows"])):
            raise ValueError("Inconsistent metrics and flags")
        return {
            "case": index, "outcome": "passed" if strict else "failed",
            "status": report["status"], "sample_rate": rate, "channels": channels,
            "presentation_frames": frames, "full_mae": mae,
            "full_reference_max_block_mae": block_mae,
            "strict_localized_failed_checks": failures,
            "full_reference_failed_regions": regions, **indices,
        }
    except (ValueError, KeyError, TypeError, OverflowError):
        return _error(index, "invalid-verifier-result")


def collect(sources, ffmpeg="ffmpeg", timeout=900):
    if not 1 <= len(sources) <= MAX_FILES:
        raise ValueError("Choose 1..32 explicit files")
    if type(timeout) is not int or not MIN_TIMEOUT <= timeout <= MAX_TIMEOUT:
        raise ValueError("Invalid timeout")
    rows = []
    for index, source in enumerate(sources, 1):
        # No shell, no sharing paths or raw stdout/stderr in the returned JSON.
        # The original verifier enforces the per-file size/duration constraints.
        try:
            result = subprocess.run(
                [sys.executable, "-m", "scripts.verify_m4a_timeline", str(source),
                 "--ffmpeg", ffmpeg, "--strict-localized"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=timeout, check=False,
            )
        except subprocess.TimeoutExpired:
            rows.append(_error(index, "timeout"))
        except OSError:
            rows.append(_error(index, "launch-error"))
        else:
            rows.append(_summarize(index, result))
    counts = {kind: sum(row["outcome"] == kind for row in rows)
              for kind in ("passed", "failed", "error")}
    return {
        "schema": 1, "scope": "production-strict-localized",
        "case_count": len(rows), "counts": counts, "cases": rows,
        "passed": counts["passed"] == len(rows),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sources", nargs="+", type=Path)
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--timeout", type=int, default=900,
                        help="Per-file verifier process timeout in seconds (60..1800)")
    args = parser.parse_args(argv)
    try:
        report = collect(args.sources, args.ffmpeg, args.timeout)
    except ValueError:
        parser.error("Choose 1..32 files and a timeout between 60 and 1800 seconds")
    print(json.dumps(report, indent=2, allow_nan=False))
    if report["counts"]["error"]:
        return 2
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
