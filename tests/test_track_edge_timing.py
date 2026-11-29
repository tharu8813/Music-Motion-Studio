"""Pure animation timing contracts and preview/export parity."""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from app.animation.track_edges import (
    bound_edge_durations, maximum_edge_durations, resolve_track_edge_phase,
)


class TrackEdgeTimingTests(unittest.TestCase):
    def test_disabled_styles_do_not_contribute_to_maximum(self):
        sources = [
            SimpleNamespace(animation_in="none", animation_in_duration=99.0,
                            animation_out="fade", animation_out_duration=3.0),
            SimpleNamespace(animation_in="fade", animation_in_duration=4.0,
                            animation_out="none", animation_out_duration=99.0),
        ]
        self.assertEqual(maximum_edge_durations(iter(sources)), (4.0, 3.0))
        self.assertEqual(maximum_edge_durations([]), (0.0, 0.0))

    def test_short_tracks_preserve_asymmetric_bounds(self):
        self.assertEqual(bound_edge_durations(4.0, 10.0, 10.0), (2.0, 1.0))
        self.assertEqual(bound_edge_durations(0.0, 10.0, 10.0), (0.0, 0.0))
        self.assertEqual(bound_edge_durations(20.0, 2.0, 3.0), (2.0, 3.0))

    def test_exact_phase_boundaries_and_endpoints(self):
        cases = (
            (0.0, ("in", 0.0, 2.0)),
            (1.0, ("in", 0.5, 2.0)),
            (2.0, (None, 1.0, 0.0)),
            (3.0, (None, 1.0, 0.0)),
            (3.5, ("out", 0.5, 1.0)),
            (4.0, ("out", 1.0, 1.0)),
        )
        for elapsed, expected in cases:
            with self.subTest(elapsed=elapsed):
                self.assertEqual(resolve_track_edge_phase(4.0, elapsed, 10.0, 10.0), expected)
        self.assertEqual(resolve_track_edge_phase(4.0, 4.0, 0.0, 0.0), (None, 1.0, 0.0))


if __name__ == "__main__":
    unittest.main()
