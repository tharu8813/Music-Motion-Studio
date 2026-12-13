"""Local-only M4A timeline acceptance check; run from the repository root.

python -m scripts.verify_m4a_timeline "C:/Music/song.m4a" --ffmpeg ffmpeg
FFmpeg is a reference generator, never a fallback for the native decoder.
Use --strict-localized for an additional local acceptance gate, without
changing normal decoder policy or the historical aggregate exit status.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
from time import perf_counter

import numpy as np

from app.services.audio_decode import (
    _AAC_EXPERIMENTAL_STEREO_FORMATS, _AAC_RECOVERY_FORMATS, _decode_windows, _source_snapshot,
)
from app.services.m4a_priming import MAX_COPY_BYTES
from app.video.duration_probe import m4a_audio_edit

MAX_SECONDS = 600
MAE_LIMIT = 0.002


def window_bounds(count: int):
    if count < 3072:
        raise ValueError("Track too short")
    middle = count // 2
    return ((0, 100), (0, 1024), (512, 1536), (1024, 3072),
            (middle, middle + 1024), (count - 1024, count),
            (count - 100, count))


def _pcm(raw, frames, channels):
    if len(raw) != frames * channels * 4:
        raise ValueError("Unexpected PCM length")
    return np.frombuffer(raw, dtype="<f4").reshape(frames, channels)


def _read_reference(stream, first, stop, channels):
    stream.seek(first * channels * 4)
    return _pcm(stream.read((stop - first) * channels * 4), stop - first, channels)


def _absolute_error(left, right):
    if (left.shape != right.shape or not left.size
            or not np.isfinite(left).all() or not np.isfinite(right).all()):
        raise ValueError("Invalid PCM")
    return np.abs(np.subtract(left, right, dtype=np.float64))


def _mae(left, right):
    return float(np.mean(_absolute_error(left, right), dtype=np.float64))


def _block_means(error):
    starts = np.arange(0, len(error), 1024)
    counts = np.diff(np.append(starts, len(error)))
    return np.add.reduceat(error, starts, axis=0) / counts[:, None]


def _metrics_from_error(error):
    return (float(np.mean(error, dtype=np.float64)),
            np.mean(error, axis=0, dtype=np.float64),
            np.max(_block_means(error), axis=0))


def _channel_metrics(left, right):
    """Bounded channel statistics; blocks start at the compared slice's origin."""
    return _metrics_from_error(_absolute_error(left, right))


class _ReferenceRegions:
    """Fixed-size full-PCM diagnostics; update with sequential aligned chunks.

    First/last 100 overlap the startup/tail regions intentionally. The
    interior starts at frame 1024 and its blocks remain globally aligned.
    Short regions may cross chunk boundaries, so their single block is
    finalized from the combined sum rather than a maximum of partial means.
    """

    def __init__(self, count, channels):
        self.regions = [
            (name, first, stop, np.zeros(channels), np.zeros(channels))
            for name, first, stop in (
                ("first100", 0, 100), ("startup", 0, 1024),
                ("interior", 1024, count-1024),
                ("tail", count-1024, count), ("last100", count-100, count),
            )
        ]

    def update(self, first, error):
        stop = first + len(error)
        for name, lo, hi, total, maximum in self.regions:
            a, b = max(first, lo), min(stop, hi)
            if a >= b:
                continue
            part = error[a-first:b-first]
            total += np.sum(part, axis=0, dtype=np.float64)
            if name == "interior":
                np.maximum(maximum, np.max(_block_means(part), axis=0), out=maximum)

    def report(self):
        rows = []
        for name, first, stop, total, maximum in self.regions:
            mean = total / (stop-first)
            blocks = maximum if name == "interior" else mean
            rows.append({
                "region": name, "first_frame": first, "stop_frame": stop,
                "reference_channel_mae": mean.tolist(),
                "reference_max_block_mae": blocks.tolist(),
                "passed": bool(np.all(blocks < MAE_LIMIT)),
            })
        return rows


def _digest(source):
    with source.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").digest()


def _classify(full_mae, windows, unchanged):
    """Distinguish timeline consistency from strict cross-decoder parity.

    Localized reference disagreement is not evidence of PNS on a user track,
    and it never changes the existing pass/fail criterion.
    """
    timeline_failures = [
        index for index, row in enumerate(windows) if row["full_mae"] >= MAE_LIMIT
    ]
    reference_failures = [
        index for index, row in enumerate(windows) if row["reference_mae"] >= MAE_LIMIT
    ]
    timeline_passed = not timeline_failures
    reference_passed = full_mae < MAE_LIMIT and not reference_failures
    startup_only = (
        full_mae < MAE_LIMIT and bool(reference_failures)
        and all(windows[index]["first_frame"] < 1024 for index in reference_failures)
    )
    if not unchanged:
        status = "source-changed"
    elif not timeline_passed:
        status = "native-window-mismatch"
    elif reference_passed:
        status = "passed"
    elif startup_only:
        status = "startup-reference-mismatch"
    else:
        status = "reference-mismatch"
    return {
        "status": status,
        "timeline_passed": timeline_passed,
        "reference_passed": reference_passed,
        "timeline_failed_windows": timeline_failures,
        "reference_failed_windows": reference_failures,
        "passed": unchanged and timeline_passed and reference_passed,
    }


def verify(source: Path, ffmpeg: str, *, experimental_stereo=False) -> dict:
    """Compare production PCM, or explicitly qualify held-back stereo, locally."""
    if sys.platform != "win32":
        raise RuntimeError("Windows native decoder required")
    if source.suffix.lower() != ".m4a" or not 0 < source.stat().st_size <= MAX_COPY_BYTES:
        raise ValueError("Unsupported source")
    snapshot = _source_snapshot(source)
    if snapshot is None:
        raise OSError("Source identity unavailable")
    size = source.stat().st_size

    def check_source():
        if _source_snapshot(source) != snapshot:
            raise _SourceChanged()

    try:
        before = _digest(source)
        check_source()
        report = _verify_stable(source, ffmpeg, size, check_source, experimental_stereo=experimental_stereo)
        check_source()
        if _digest(source) != before:
            raise _SourceChanged()
        check_source()
        return report
    except (OSError, RuntimeError, ValueError, ImportError, subprocess.SubprocessError) as error:
        # A failed decoder or reference process can be the first indication
        # of replacement/deletion. Never expose partial comparison metrics.
        if isinstance(error, _SourceChanged) or _source_snapshot(source) != snapshot:
            return {"schema": 1, "status": "source-changed",
                    "source_unchanged": False, "passed": False}
        raise


class _SourceChanged(RuntimeError):
    """The source identity changed during the local verification."""


def _verify_stable(source, ffmpeg, size, check_source, *, experimental_stereo=False):
    offset, duration = m4a_audio_edit(source)
    check_source()
    if duration is None or not math.isfinite(duration) or not 0 < duration <= MAX_SECONDS:
        raise ValueError("A bounded presentation edit is required")
    cancel = Event()
    rate, channels, count, raw = _decode_windows(source, 0.0, 0.0, cancel)
    check_source()
    if (rate not in (24000, 32000, 44100, 48000) or channels not in (1, 2)
            or count != round(duration * rate) or count < 3072 or raw
            or not math.isfinite(offset) or abs(offset * rate - 1024) > 1e-6):
        raise ValueError("Unsupported presentation format")
    if experimental_stereo and (rate, channels) not in _AAC_EXPERIMENTAL_STEREO_FORMATS:
        raise ValueError("Experimental qualification requires 24/32 kHz stereo")
    decode_kwargs = {"experimental_stereo": True} if experimental_stereo else {}
    with TemporaryDirectory(prefix="mms-timeline-check-") as folder:
        reference = Path(folder) / "reference.f32"
        # Bound reference output to the declared presentation + two AAC units.
        # Allow encoder padding, but never shift the reference indices.
        subprocess.run([
            ffmpeg, "-nostdin", "-v", "error", "-i", str(source),
            "-map", "0:a:0", "-vn", "-sn", "-dn", "-t",
            str((count + 2048) / rate), "-f", "f32le", str(reference),
        ], check=True, capture_output=True, timeout=120)
        check_source()
        reference_size = reference.stat().st_size
        if (reference_size % (channels * 4)
                or not count * channels * 4 <= reference_size <= (count + 2048) * channels * 4):
            raise ValueError("Unexpected reference length")
        start = perf_counter()
        recovery = {}
        nr, nc, frames, raw = _decode_windows(source, 0.0, duration, cancel,
                                              recovery_report=recovery, **decode_kwargs)
        full_ms = (perf_counter() - start) * 1000
        check_source()
        if recovery.get("status") == "source-changed":
            raise _SourceChanged()
        if (nr, nc, frames) != (rate, channels, count):
            raise ValueError("Native format changed")
        full = _pcm(raw, count, channels)
        baseline_comparison = None
        if experimental_stereo:
            # Only one extra bounded prefix read, not a second complete track.
            # This is the ordinary native policy, independently decoded.
            baseline_report = {}
            nr, nc, frames, baseline_raw = _decode_windows(
                source, 0.0, 3072 / rate, cancel, recovery_report=baseline_report)
            check_source()
            if baseline_report.get("status") == "source-changed":
                raise _SourceChanged()
            if (nr, nc, frames) != (rate, channels, count):
                raise ValueError("Native baseline format changed")
            baseline = _pcm(baseline_raw, 3072, channels)
            if (baseline_report.get("status") != "unsupported-format"
                    or baseline_report.get("replaced_frames") != 0):
                raise ValueError("Unexpected baseline recovery policy")
        windows = []
        total = 0.0
        channel_total = np.zeros(channels, dtype=np.float64)
        block_max = np.zeros(channels, dtype=np.float64)
        reference_regions = _ReferenceRegions(count, channels)
        with reference.open("rb") as stream:
            if experimental_stereo:
                baseline_comparison = []
                for first, stop in ((0, 100), (0, 1024), (1024, 2048), (2048, 3072)):
                    expected = _read_reference(stream, first, stop, channels)
                    _, before, _ = _channel_metrics(baseline[first:stop], expected)
                    _, after, _ = _channel_metrics(full[first:stop], expected)
                    _, changed, _ = _channel_metrics(baseline[first:stop], full[first:stop])
                    baseline_comparison.append({
                        "first_frame": first, "stop_frame": stop,
                        "baseline_reference_channel_mae": before.tolist(),
                        "experimental_reference_channel_mae": after.tolist(),
                        "baseline_experimental_channel_mae": changed.tolist(),
                    })
            # 65536 is a multiple of 1024: block boundaries stay aligned
            # across chunks, including the final partial block.
            for first in range(0, count, 65536):
                stop = min(count, first + 65536)
                absolute = _absolute_error(
                    full[first:stop], _read_reference(stream, first, stop, channels))
                error, channel_error, block_error = _metrics_from_error(absolute)
                reference_regions.update(first, absolute)
                total += error * (stop - first)
                channel_total += channel_error * (stop - first)
                np.maximum(block_max, block_error, out=block_max)
            for first, stop in window_bounds(count):
                start = perf_counter()
                window_recovery = {}
                nr, nc, frames, part_raw = _decode_windows(
                    source, first / rate, (stop-first) / rate, cancel,
                    recovery_report=window_recovery, **decode_kwargs)
                elapsed = (perf_counter() - start) * 1000
                check_source()
                if window_recovery.get("status") == "source-changed":
                    raise _SourceChanged()
                if (nr, nc, frames) != (rate, channels, count):
                    raise ValueError("Native window format changed")
                part = _pcm(part_raw, stop-first, channels)
                native_error, native_channels, native_blocks = _channel_metrics(part, full[first:stop])
                ref_error, ref_channels, ref_blocks = _channel_metrics(
                    part, _read_reference(stream, first, stop, channels))
                windows.append({
                    "first_frame": first, "stop_frame": stop,
                    "full_mae": native_error,
                    "reference_mae": ref_error,
                    "full_channel_mae": native_channels.tolist(),
                    "reference_channel_mae": ref_channels.tolist(),
                    "full_max_block_mae": native_blocks.tolist(),
                    "reference_max_block_mae": ref_blocks.tolist(),
                    "elapsed_ms": elapsed,
                    "recovery": window_recovery,
                })
        full_mae = total / count
        # These diagnostics are additive. Keep the existing acceptance gate
        # unchanged until the stronger criterion has been qualified.
        localized_timeline_failures = [
            index for index, row in enumerate(windows)
            if max(row["full_max_block_mae"]) >= MAE_LIMIT
        ]
        localized_reference_failures = [
            index for index, row in enumerate(windows)
            if max(row["reference_max_block_mae"]) >= MAE_LIMIT
        ]
    regions = reference_regions.report()
    report = {
        "schema": 1, "sample_rate": rate, "channels": channels,
        "presentation_frames": count, "source_bytes": size,
        "startup_recovery_enabled": (rate, channels) in _AAC_RECOVERY_FORMATS,
        "full_ms": full_ms, "full_mae": full_mae, "windows": windows,
        "full_reference_channel_mae": (channel_total / count).tolist(),
        "full_reference_max_block_mae": block_max.tolist(),
        "full_reference_regions": regions,
        "full_reference_failed_regions": [r["region"] for r in regions if not r["passed"]],
        "localized_timeline_failed_windows": localized_timeline_failures,
        "localized_reference_failed_windows": localized_reference_failures,
        "localized_reference_passed": bool(np.all(block_max < MAE_LIMIT)) and not localized_reference_failures,
        "localized_timeline_passed": not localized_timeline_failures,
        "recovery": recovery,
        "source_unchanged": True,
        **_classify(full_mae, windows, True),
    }
    # A separate opt-in gate for local review. Preserve the historical
    # aggregate fields and default CLI behavior. In particular, a short
    # region can fail even when its enclosing 1024-frame block passes.
    strict_failures = []
    for field in ("passed", "localized_timeline_passed", "localized_reference_passed"):
        if not report[field]:
            strict_failures.append(field)
    if report["full_reference_failed_regions"]:
        strict_failures.append("full_reference_failed_regions")
    report["strict_localized_failed_checks"] = strict_failures
    report["strict_localized_passed"] = not strict_failures
    if experimental_stereo:
        # Do not let a good aggregate result or a declined recovery masquerade
        # as successful experimental qualification.
        recovery_applied = (
            recovery.get("status") == "applied" and recovery.get("replaced_frames") == 1024
            and all(w["recovery"].get("status") == "applied"
                    and w["recovery"].get("replaced_frames") == min(w["stop_frame"], 1024)-w["first_frame"]
                    for w in windows if w["first_frame"] < 1024)
        )
        # Check both post-startup blocks independently. The baseline is an
        # independently decoded prefix, so parity is a timeline observation,
        # not proof that the entire rest of the track is byte-identical.
        baseline_tail_passed = all(
            max(row["baseline_experimental_channel_mae"]) < MAE_LIMIT
            for row in baseline_comparison if row["first_frame"] >= 1024)
        report.update(
            recovery_policy="experimental-stereo",
            experimental_recovery_applied=recovery_applied,
            experimental_baseline_comparison=baseline_comparison,
            experimental_baseline_tail_passed=baseline_tail_passed,
            qualification_passed=(report["strict_localized_passed"] and recovery_applied
                                  and baseline_tail_passed),
        )
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--experimental-stereo", action="store_true",
                        help="Locally qualify held-back 24/32 kHz stereo; does not change application policy")
    parser.add_argument("--strict-localized", action="store_true",
                        help="Require aggregate, per-channel/block and full reference region checks; "
                             "does not alter decoder policy")
    args = parser.parse_args(argv)
    try:
        kwargs = {"experimental_stereo": True} if args.experimental_stereo else {}
        report = verify(args.source, args.ffmpeg, **kwargs)
    except (OSError, RuntimeError, ValueError, ImportError, subprocess.SubprocessError) as exc:
        # No source filename, audio, raw error or FFmpeg stderr in the report.
        print(json.dumps({"schema": 1, "status": "error", "error_type": type(exc).__name__}))
        return 2
    print(json.dumps(report, indent=2, allow_nan=False))
    if args.experimental_stereo:
        # This already includes the strict localized gate plus experimental
        # recovery and independent baseline checks. Never downgrade it.
        passed = report.get("qualification_passed", False)
    elif args.strict_localized:
        passed = report.get("strict_localized_passed", False)
    else:
        passed = report["passed"]
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
