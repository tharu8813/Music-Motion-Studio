"""Deterministic scheduling shared by video preview and export."""

from __future__ import annotations

from dataclasses import dataclass
import random
from math import floor
from collections.abc import Mapping, Sequence

from app.models.source import Source


@dataclass(frozen=True, slots=True)
class VideoFramePosition:
    """The media file and local timestamp visible at one timeline instant."""

    path: str
    seconds: float
    cycle: int
    item_index: int


@dataclass(frozen=True, slots=True)
class VideoClipOccurrence:
    """One continuous clip interval on the exported playlist timeline."""

    path: str
    timeline_start: float
    duration_seconds: float
    media_start_seconds: float = 0.0
    loop_media: bool = False


def video_cycle_position(elapsed: float, duration: float) -> tuple[int, float]:
    """Split a media clock at a loop boundary, including decimal frame times."""
    nearest = round(elapsed / duration)
    if abs(elapsed - nearest * duration) < 1e-8:
        return nearest, 0.0
    cycle = floor(elapsed / duration)
    return cycle, elapsed - cycle * duration


def resolve_video_position(
    source: Source,
    paths: Sequence[str],
    durations: Mapping[str, float],
    elapsed_seconds: float,
) -> VideoFramePosition | None:
    """Resolve a video source without relying on mutable playback state.

    A cycle is one pass through all selected clips. Random mode shuffles that
    pass with a stable source seed, so editor preview and export choose the
    same media at every timestamp.
    """
    usable = [
        (path, float(durations.get(path, 0.0)) / max(0.05, source.video_speed))
        for path in paths
        if path and float(durations.get(path, 0.0)) > 0.0
    ]
    if not usable or elapsed_seconds < 0.0:
        return None
    mode = source.video_repeat_mode
    if mode in {"once", "loop_one"}:
        usable = usable[:1]
    if mode == "once":
        path, duration = usable[0]
        if elapsed_seconds >= duration:
            return None
        return VideoFramePosition(path, elapsed_seconds * source.video_speed, 0, 0)
    if len(usable) == 1:
        path, _ = usable[0]
        cycle, seconds = video_cycle_position(elapsed_seconds * source.video_speed, float(durations[path]))
        if mode != "loop_one" and not source.video_cycle_unlimited and cycle >= source.video_cycle_count:
            return None
        return VideoFramePosition(path, seconds, cycle, 0)

    cycle_duration = sum(duration for _path, duration in usable)
    if cycle_duration <= 0.0:
        return None
    cycle, within = video_cycle_position(elapsed_seconds, cycle_duration)
    if not source.video_cycle_unlimited and cycle >= source.video_cycle_count:
        return None
    ordered = list(enumerate(usable))
    if mode == "random":
        random.Random(source.video_random_seed + cycle).shuffle(ordered)
    for original_index, (path, duration) in ordered:
        if within < duration:
            return VideoFramePosition(
                path, within * source.video_speed, cycle, original_index,
            )
        within -= duration
    return None


def source_video_paths(source: Source, track_video_paths: Sequence[str]) -> list[str]:
    """Select the per-track or whole-timeline media list for a source."""
    return list(track_video_paths if source.video_timing_mode == "track" else source.video_paths)


def video_source_window(
    source: Source, start: float = 0.0, end: float = float("inf"),
) -> tuple[float, float]:
    """Intersect the source's visibility with a half-open timeline window.

    An empty intersection has end <= start. Callers retain their own
    scheduling tolerance and visibility/decoder policies.
    """
    visible_start = max(start, 0.0, source.timeline_start)
    visible_end = end
    if source.timeline_duration > 0:
        visible_end = min(visible_end, source.timeline_start + source.timeline_duration)
    return visible_start, visible_end


def video_source_elapsed(source: Source, seconds: float, track_start: float) -> float:
    """Local playback clock; a track begins at its visual handover.

    Negative values deliberately remain negative for the position resolver.
    Timeline sources never restart when the visible track changes.
    """
    start, _ = video_source_window(
        source, track_start if source.video_timing_mode == "track" else 0.0,
    )
    return seconds - start


def visual_video_origin(plan, seconds: float) -> float | None:
    """Start of the video clock for the track that owns the Canvas at ``seconds``.

    Ownership follows the visual handover, including the middle of a crossfade
    or AutoMix overlap. The incoming video starts at media time zero at that
    handover. Starting it when the incoming audio begins would play its first
    frames while the previous track still owns the picture, so those frames
    would never be shown.
    """
    from app.timeline.render_plan import visual_segment_at, visual_segments

    if plan is None:
        return None
    segment = visual_segment_at(visual_segments(plan), seconds)
    if segment is None or not segment.start <= seconds < segment.end:
        return None
    return segment.start


def build_video_occurrences(
    source: Source,
    paths: Sequence[str],
    durations: Mapping[str, float],
    timeline_start: float,
    available_duration: float,
) -> list[VideoClipOccurrence]:
    """Expand repeat rules into bounded, non-overlapping export intervals."""
    if available_duration <= 0.0:
        return []
    usable = [path for path in paths if float(durations.get(path, 0.0)) > 0.0]
    if source.video_repeat_mode in {"once", "loop_one"}:
        usable = usable[:1]
    if not usable:
        return []
    if source.video_repeat_mode == "loop_one":
        return [VideoClipOccurrence(
            usable[0], timeline_start, available_duration, 0.0, True,
        )]
    result: list[VideoClipOccurrence] = []
    cursor = 0.0
    cycle = 0
    while cursor < available_duration - 1e-6:
        if source.video_repeat_mode == "once" and cycle > 0:
            break
        if (source.video_repeat_mode in {"sequence", "random"}
                and not source.video_cycle_unlimited
                and cycle >= source.video_cycle_count):
            break
        ordered = list(usable)
        if source.video_repeat_mode == "random":
            random.Random(source.video_random_seed + cycle).shuffle(ordered)
        for path in ordered:
            output_duration = float(durations[path]) / max(0.05, source.video_speed)
            duration = min(output_duration, available_duration - cursor)
            if duration <= 1e-6:
                break
            result.append(VideoClipOccurrence(
                path, timeline_start + cursor, duration,
            ))
            cursor += duration
            if cursor >= available_duration - 1e-6:
                break
            if source.video_repeat_mode == "once":
                break
        cycle += 1
        if source.video_repeat_mode == "once":
            break
    return result
