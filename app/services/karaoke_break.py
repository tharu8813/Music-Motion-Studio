"""Karaoke events on the lyric clock, shared by capture and export."""

from bisect import bisect_left
from collections.abc import Sequence
from math import isfinite

from app.automix.beatgrid import fit_beat_grid

DEFAULT_KARAOKE_BPM = 120.0


def resolve_karaoke_bpm(track=None, track_tempo=None, bpm: float | None = None) -> float:
    """Resolve effective karaoke break BPM from explicit value, TrackTempo, or track analysis."""
    if bpm is not None and isfinite(bpm) and bpm > 0.0:
        return float(bpm)
    if track_tempo is not None:
        period = getattr(track_tempo, "period", 0.0)
        if isinstance(period, (int, float)) and isfinite(period) and period > 0.0:
            resolved = 60.0 / float(period)
            if isfinite(resolved) and resolved > 0.0:
                return resolved
    if track is not None:
        analyzed = getattr(track, "analyzed_bpm", None)
        if isinstance(analyzed, (int, float)) and isfinite(analyzed) and analyzed > 0.0:
            return float(analyzed)
    return DEFAULT_KARAOKE_BPM


def resolve_karaoke_beats(
    track=None, track_tempo=None, *, timing_offset: float = 0.0,
) -> tuple[float, ...]:
    """Return musical beat timestamps shifted onto the lyric clock."""
    raw_beats: Sequence[float] = ()
    if track_tempo is not None:
        tempo_beats = getattr(track_tempo, "beats", ())
        if tempo_beats:
            raw_beats = tempo_beats
    if not raw_beats and track is not None:
        analysis = getattr(track, "analysis", None)
        if isinstance(analysis, dict):
            saved_beats = analysis.get("beats")
            if isinstance(saved_beats, (list, tuple)) and saved_beats:
                raw_beats = saved_beats
    if not raw_beats:
        return ()
    offset = float(timing_offset) if isfinite(timing_offset) else 0.0
    shifted: list[float] = []
    previous = float("-inf")
    for value in raw_beats:
        if isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(float(value)):
            timestamp = float(value) + offset
            if timestamp > previous:
                shifted.append(timestamp)
                previous = timestamp
    return tuple(shifted)


def _backward_beat_times(
    start: float, beat: float, steps: int, beats: Sequence[float],
) -> list[float]:
    """Return ``[anchor, beat_1_before, ..., beat_steps_before]`` locked to musical beats."""
    if steps <= 0:
        return [start]
    if not beats:
        return [start - step * beat for step in range(steps + 1)]

    beat_tuple = beats if isinstance(beats, tuple) else tuple(beats)
    grid = fit_beat_grid(beat_tuple)
    pos = bisect_left(beat_tuple, start)
    candidates = [idx for idx in (pos - 1, pos) if 0 <= idx < len(beat_tuple)]
    nearest_idx = min(candidates, key=lambda idx: abs(beat_tuple[idx] - start))
    nearest_time = beat_tuple[nearest_idx]

    if abs(nearest_time - start) <= 0.65 * beat:
        anchor_time = nearest_time
        anchor_idx: int | None = nearest_idx
    elif grid is not None:
        anchor_time = grid.snap(start)
        anchor_idx = None
    else:
        anchor_time = nearest_time + round((start - nearest_time) / beat) * beat
        anchor_idx = None

    def walk_back(cur_time: float, cur_idx: int | None) -> list[float]:
        result = [cur_time]
        for _ in range(steps):
            if cur_idx is not None and cur_idx > 0:
                prev = beat_tuple[cur_idx - 1]
                gap = cur_time - prev
                if 0.7 * beat <= gap <= 1.3 * beat:
                    cur_time = prev
                    cur_idx -= 1
                    result.append(cur_time)
                    continue
            cur_time -= beat
            if cur_idx is not None:
                near = bisect_left(beat_tuple, cur_time)
                near_candidates = [i for i in (near - 1, near) if 0 <= i < len(beat_tuple)]
                best = min(near_candidates, key=lambda i: abs(beat_tuple[i] - cur_time), default=None)
                cur_idx = best if (best is not None and abs(beat_tuple[best] - cur_time) <= 0.25 * beat) else None
            result.append(cur_time)
        return result

    times = walk_back(anchor_time, anchor_idx)
    if times[1] >= start - 0.05:
        if anchor_idx is not None and anchor_idx > 0:
            times = walk_back(beat_tuple[anchor_idx - 1], anchor_idx - 1)
        else:
            times = walk_back(anchor_time - beat, None)
    return times


def break_events(
    source, previous_end, start, *, bpm: float | None = None, beats: Sequence[float] = (),
):
    effective_bpm = resolve_karaoke_bpm(bpm=bpm)
    beat = 60.0 / effective_bpm
    count = round(source.subtitle_break_count)
    preview_beats = round(source.subtitle_break_preview)
    countdown_slots = count + int(bool(count))
    total_slots = preview_beats + countdown_slots
    beat_times = _backward_beat_times(start, beat, total_slots, beats)
    preview = beat_times[total_slots]
    if previous_end is not None:
        hide = previous_end + source.subtitle_break_hold
        if start - previous_end < source.subtitle_break_gap or hide >= preview:
            return ()
    else:
        hide = float("-inf")
        if countdown_slots and beat_times[countdown_slots] < 0.0:
            return ()
    events = [(hide, None), (preview, "")]
    if count:
        events.extend((beat_times[i + 1], str(i) if i else "시작!")
                      for i in range(count, -1, -1))
    return events
