"""Pruning states with no CFR output must preserve every encoded pixel.

These tests intentionally use the pipe's own integer rounding contract,
including the floating-point half-frame boundary where simply merging
duration values would produce a different frame (e.g. 6.95s @ 10fps).
"""
from __future__ import annotations

from dataclasses import replace
from math import floor
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from PySide6.QtGui import QColor, QImage

from app.models.playlist import PlaylistTrack
from app.renderer.cfr_sample_pruning import CfrPruningStats, iter_cfr_emitting_samples
from app.renderer.export_timeline import ExportFrameSample


def _samples(durations: list[float]) -> list[ExportFrameSample]:
    track = PlaylistTrack("sample.wav", "Test", duration_seconds=sum(durations))
    elapsed = 0.0
    output: list[ExportFrameSample] = []
    for index, duration in enumerate(durations):
        output.append(ExportFrameSample(
            track=track, track_number=1,
            track_start_seconds=0.0, duration_seconds=duration,
            elapsed_seconds=elapsed, timeline_seconds=elapsed,
        ))
        elapsed += duration
    return output


def _expand(samples: list[ExportFrameSample], fps: int) -> list[float]:
    """Model the exact production writer, including explicit frame targets."""
    elapsed = 0.0
    emitted = 0
    frames: list[float] = []
    for sample in samples:
        elapsed += sample.duration_seconds
        target = (
            sample.cfr_target_frame_count
            if sample.cfr_target_frame_count is not None
            else max(1, floor(elapsed * fps + 0.5))
        )
        if target < emitted:
            raise AssertionError("Frame target moved backwards")
        frames.extend([sample.elapsed_seconds] * (target - emitted))
        emitted = target
    return frames


class CfrSamplePruningTests(unittest.TestCase):
    def test_random_subframe_and_half_frame_boundaries_preserve_every_frame(self) -> None:
        random = Random(73)
        choices = (
            1 / 240, 1 / 120, 1 / 100, 1 / 90,
            1 / 60, 1 / 30, 1 / 15, .001, .003, .027, .011, .05,
        )
        for fps in (10, 24, 29, 30, 60, 120):
            for _ in range(75):
                count = random.randrange(1, 1000)
                samples = _samples([random.choice(choices) for _ in range(count)])
                pruned = list(iter_cfr_emitting_samples(iter(samples), fps))
                self.assertEqual(_expand(samples, fps), _expand(pruned, fps))
                self.assertAlmostEqual(
                    sum(x.duration_seconds for x in samples),
                    sum(x.duration_seconds for x in pruned),
                    places=10,
                )
                self.assertLessEqual(len(pruned), len(samples))
                self.assertTrue(all(x.cfr_target_frame_count is not None for x in pruned))

    def test_pruning_reduces_queue_packets_without_dropping_output_frames(self) -> None:
        samples = _samples([1 / 180] * 1800)
        stats = CfrPruningStats()
        pruned = list(iter_cfr_emitting_samples(samples, 60, stats))
        self.assertEqual(stats.input_samples, 1800)
        self.assertEqual(stats.forwarded_samples, len(pruned))
        self.assertLess(len(pruned), len(samples) * 0.4)
        self.assertEqual(len(_expand(samples, 60)), 600)
        self.assertEqual(_expand(samples, 60), _expand(pruned, 60))
        self.assertEqual(pruned[0].cfr_target_frame_count, 1)
        self.assertEqual(pruned[-1].cfr_target_frame_count, 600)

    def test_empty_schedule_and_invalid_fps(self) -> None:
        self.assertEqual(list(iter_cfr_emitting_samples([], 60)), [])
        with self.assertRaises(ValueError):
            list(iter_cfr_emitting_samples(_samples([0.01]), 0))
        with self.assertRaises(ValueError):
            list(iter_cfr_emitting_samples(_samples([0.01, 0.0]), 60))


if __name__ == "__main__":
    unittest.main()
