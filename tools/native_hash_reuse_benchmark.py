"""ABBA comparison of the existing exact immutable-byte SHA reuse experiment.

Synthetic sender packet construction only: no Qt paint, compression, IPC,
Rust validation, NVENC, or actual project performance measurement.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import platform
from statistics import median
import sys
from time import perf_counter
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from app.renderer.native_frame_transport import FrameReuseState, frame_chunks


def fixtures(width, height):
    size = width * height * 4
    base = bytes((32, 64, 96, 255)) * (width * height)
    original = bytes((11, 22, 33, 128)) * (width * height)
    clone = bytes(bytearray(original))
    front = bytes((10,)) + original[1:]
    tail = original[:-1] + bytes((129,))
    if original is clone or len(tail) != size:
        raise AssertionError("Invalid fixture")
    return base, {
        "equal_new_object": (original, clone) * 4,
        "changed_front": (original, front) * 4,
        "changed_tail": (original, tail) * 4,
        "mixed": (original, clone, front, original, tail, tail, clone, original),
        "same_identity": (original,) * 8,
    }


def run_sequence(width, height, base, overlays, *, enabled, executor, verify=False):
    state, stats = FrameReuseState(), {}
    elapsed = 0.0
    digest = hashlib.sha256() if verify else None
    for index, pixels in enumerate(overlays):
        frame = SimpleNamespace(width=width, height=height, schema=1, layers=(
            SimpleNamespace(stream_key="base", width=width, height=height,
                            opacity=1.0, pixels=base),
            SimpleNamespace(stream_key="layer:0", width=width, height=height,
                            opacity=0.5, pixels=pixels),
        ))
        started = perf_counter()
        chunks = tuple(frame_chunks(frame, index, reuse_state=state, timings=stats,
                                    v3_wire=True, reuse_equal_pixels=enabled,
                                    executor=executor))
        elapsed += perf_counter() - started
        if digest is not None:
            for chunk in chunks:
                digest.update(chunk)
        del chunks
    layer = stats["sha256_layer_cost"]["layer:0"]
    if layer["source_bytes"] != (layer["hashed_bytes"] + layer["identity_reused_bytes"]
                                + layer["equality_reused_bytes"]):
        raise AssertionError("Hash accounting differs")
    return {
        "elapsed_ms": elapsed * 1000,
        "wire_sha256": digest.hexdigest() if digest is not None else None,
        "wire_payload_bytes": stats.get("wire_payload_bytes", 0),
        "reused_planes": state.reused_planes,
        "sha256_bytes": stats.get("sha256_bytes", 0),
        "sha256_wall_ms": stats.get("sha256_wall_seconds", 0) * 1000,
        "equality_ms": stats.get("sha256_equality_seconds", 0) * 1000,
        "overlay_hash_cost": layer,
    }


def run(rounds):
    cases = {}
    for width, height in ((1920, 1080), (3840, 2160)):
        base, scenarios = fixtures(width, height)
        with ThreadPoolExecutor(max_workers=2) as executor:
            for name, overlays in scenarios.items():
                def trial(enabled, verify=False):
                    return run_sequence(width, height, base, overlays, enabled=enabled,
                                        executor=executor, verify=verify)
                warm = {mode: trial(mode, verify=True) for mode in (False, True)}
                for key in ("wire_sha256", "wire_payload_bytes", "reused_planes"):
                    if warm[False][key] != warm[True][key]:
                        raise AssertionError(f"Wire mismatch: {name}: {key}")
                samples = {False: [], True: []}
                for repeat in range(rounds):
                    order = (False, True, True, False) if repeat % 2 == 0 else (True, False, False, True)
                    for mode in order:
                        result = trial(mode)
                        for key in ("wire_payload_bytes", "reused_planes", "sha256_bytes"):
                            if result[key] != warm[mode][key]:
                                raise AssertionError(f"Unstable counters: {name}: {key}")
                        samples[mode].append(result)
                summary = {}
                for mode, label in ((False, "baseline"), (True, "equal_pixels")):
                    rows = samples[mode]
                    summary[label] = {
                        "median_ms": median(row["elapsed_ms"] for row in rows),
                        "samples_ms": [row["elapsed_ms"] for row in rows],
                        "median_sha256_wall_ms": median(row["sha256_wall_ms"] for row in rows),
                        "median_equality_ms": median(row["equality_ms"] for row in rows),
                        "sha256_bytes": warm[mode]["sha256_bytes"],
                        "overlay_hash_cost": warm[mode]["overlay_hash_cost"],
                    }
                baseline_ms = summary["baseline"]["median_ms"]
                candidate_ms = summary["equal_pixels"]["median_ms"]
                key = f"{width}x{height}:{name}"
                cases[key] = {
                    "frames": len(overlays), "wire_sha256": warm[False]["wire_sha256"],
                    "wire_payload_bytes": warm[False]["wire_payload_bytes"],
                    "baseline": summary["baseline"], "equal_pixels": summary["equal_pixels"],
                    "wall_reduction_percent": 100 * (baseline_ms - candidate_ms) / baseline_ms,
                }
                print(json.dumps({key: cases[key]}), flush=True)
        del base, scenarios, overlays
    return {
        "rounds": rounds, "python": sys.version, "platform": platform.platform(),
        "scope": "Synthetic MMSB v3 packet construction without LZ4, Qt paint, IPC, Rust or GPU. "
                 "Wire SHA-256 parity verified outside timed trials. No production promotion.",
        "cases": cases,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=4)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not 1 <= args.rounds <= 20:
        parser.error("Use 1..20 rounds")
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(run(args.rounds), stream, indent=2)
