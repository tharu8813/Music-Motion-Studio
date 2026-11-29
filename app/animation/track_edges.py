"""Pure track-edge timing shared by preview and export.

The bounds apply to ordinary track entrances/exits. Mix handovers and
source-specific edge effects retain their separate frame-state policy.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.models.source import Source


def maximum_edge_durations(sources: Iterable[Source]) -> tuple[float, float]:
    """Return the longest configured entrance and exit, ignoring disabled styles."""
    intro = outro = 0.0
    # Sources normally carry non-negative durations. Preserve max(...,
    # default=0.0) exactly even for unvalidated model instances.
    intro_values = []
    outro_values = []
    for source in sources:
        if source.animation_in != "none":
            intro_values.append(source.animation_in_duration)
        if source.animation_out != "none":
            outro_values.append(source.animation_out_duration)
    return max(intro_values, default=intro), max(outro_values, default=outro)


def bound_edge_durations(
    track_duration: float, maximum_intro: float, maximum_outro: float,
) -> tuple[float, float]:
    """Keep the entrance within half the track and exit within half the rest."""
    intro = min(track_duration / 2, maximum_intro)
    outro = min((track_duration - intro) / 2, maximum_outro)
    return intro, outro


def resolve_track_edge_phase(
    track_duration: float, elapsed: float, maximum_intro: float, maximum_outro: float,
) -> tuple[str | None, float, float]:
    """Resolve ordinary preview phase, raw progress and bounded duration."""
    intro, outro = bound_edge_durations(track_duration, maximum_intro, maximum_outro)
    # Preserve preview's non-negative remaining-time bound for invalid
    # negative durations; the export planner retains its original bounds.
    if track_duration - intro < 0:
        outro = min(0.0, maximum_outro)
    if intro > 0 and elapsed < intro:
        return "in", elapsed / intro, intro
    if outro > 0 and elapsed > max(0.0, track_duration - outro):
        return "out", (elapsed - (track_duration - outro)) / outro, outro
    return None, 1.0, 0.0
