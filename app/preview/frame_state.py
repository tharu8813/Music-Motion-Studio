"""Frame Evaluation Layer: pure per-source state resolvers shared by the
live Canvas preview (CanvasSnapshot.capture_track) and export's frame
coalescing (ExportCanvasCapturer._source_state_key).

Both call sites used to independently re-derive the same timing math -- one
to paint it, one to build a cache key -- with a real risk of the two
drifting apart. resolve_lyrics_cue_state(), resolve_now_playing_exit_state(),
and resolve_timeline_window_phase() pull that duplicated computation out
into pure, testable functions; both call sites now resolve the same
FrameState value instead of duplicating the formula. Background cross-fade
blend and text template expansion were checked and found to already be
single-line/shared, not worth extracting.
"""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from pathlib import Path
from dataclasses import dataclass
from collections.abc import Sequence

from app.animation.curves import ease_in_out_cubic
from app.animation.lyrics import LyricCueAnimationPose, lyric_cue_animation_pose, lyric_progress
from app.models.playlist import PlaylistTrack
from app.models.source import SUBTITLE_OVERLAP_MODES, Source
from app.services.lyrics_service import LyricsService
from app.services.lyrics_translation_service import approved_translation, display_cue


def lyric_instrumental_windows(track: PlaylistTrack, source: Source) -> tuple[tuple[float, float], ...]:
    """Audio-clock candidates; LRC holds each cue until the next start.

    A long held LRC cue needs measured vocals to find the actual phrase end.
    Explicit subtitle ends remain the lower bound for an interlude.
    """
    offset = track.lyrics_timing_offset_seconds + source.subtitle_timing_offset
    cues = [cue for cue in track.lyrics if str(cue.get("text", "")).strip()]
    if source.subtitle_karaoke_enabled:
        cues = [cue for cue in cues if cue.get("format") == "ttml"]
        # Measure silence between the union of intervals; a later, shorter cue
        # ending must not turn an older sustained lyric into an interlude.
        windows = []
        running_end = 0.0
        for cue in cues:
            start, end = float(cue["start"]), float(cue["end"])
            lower, upper = max(0.0, running_end - offset), min(track.duration_seconds, start - offset)
            if running_end and upper - lower >= source.subtitle_intro_gap:
                windows.append((lower, upper))
            running_end = max(running_end, end)
        return tuple(windows)
    windows = []
    for previous, following in zip(cues, cues[1:]):
        start, end = float(previous["start"]), float(previous["end"])
        next_start = float(following["start"])
        lower = end if source.subtitle_karaoke_enabled or end < next_start - 0.001 else start + min(2.0, end - start)
        lower, upper = max(0.0, lower - offset), min(track.duration_seconds, next_start - offset)
        if upper - lower >= source.subtitle_intro_gap:
            windows.append((lower, upper))
    return tuple(windows)


@dataclass(slots=True, frozen=True)
class LyricsIntroState:
    elapsed: float
    remaining: float
    opacity: float
    before_first: bool = False
    raw_progress: float = 1.0
    progress: float = 1.0
    exiting: bool = False
    held_cue_index: int | None = None
    held_slot: int = -1


def _interlude_exit_duration(track: PlaylistTrack, source: Source,
                             exit_at: float, duration: float) -> float:
    """Keep a departing temporary row within the next stable lyric layout."""
    if duration <= 0:
        return 0.0
    offset = track.lyrics_timing_offset_seconds + source.subtitle_timing_offset
    clock = exit_at + offset
    active, index = LyricsService.cue_indices(track.lyrics, clock)
    if index is None:
        return duration
    cue = track.lyrics[index]
    start = float(cue["start"])
    # Measured vocal activity can resume before the next timed lyric.
    # Do not carry the old marker across that upcoming anchor change.
    if clock + .0005 < start:
        return min(duration, max(0.0, start - clock - .0005))
    if index + 1 < len(track.lyrics):
        next_start = float(track.lyrics[index + 1]["start"])
        duration = min(duration, max(0.0, next_start - clock - .0005))
    # For explicit TTML intervals the incoming cue can also stop singing
    # before another cue starts. Respect that boundary like opening intros.
    if (active == index and source.subtitle_karaoke_enabled
            and cue.get("format") == "ttml" and abs(start - clock) <= .0005):
        duration = min(duration, max(0.0, float(cue["end"]) - clock - .0005))
    return duration


def resolve_lyrics_intro_state(track: PlaylistTrack, source: Source, elapsed: float,
                              instrumental_spans=()) -> LyricsIntroState | None:
    """First-cue wait or a measured instrumental interlude, on the audio clock."""
    if source.subtitle_design == "karaoke":
        return None
    if not (source.subtitle_intro_enabled or source.subtitle_intro_midtrack):
        return None
    first_cue = next((cue for cue in track.lyrics if str(cue.get("text", "")).strip()), None)
    if first_cue is None:
        return None  # Missing lyrics are not an intro.
    first_start = float(first_cue["start"])
    first = first_start - track.lyrics_timing_offset_seconds - source.subtitle_timing_offset
    duration = source.subtitle_animation_duration if source.subtitle_animation != "none" else 0.0
    first_exit_duration = duration
    if (source.subtitle_intro_enabled and first > 0 and duration > 0
            and first <= elapsed < first + duration):
        # Only inspect upcoming lyrics while the opening marker is exiting;
        # before the first cue, later rows should not be traversed.
        # The temporary opening row must leave before the lyric anchor changes.
        # Include the cue resolver's 0.5 ms tolerance, so even that boundary
        # frame uses ordinary scrolling rather than the marker's held layout.
        next_start = next((float(cue["start"]) for cue in track.lyrics
                           if str(cue.get("text", "")).strip()
                           and float(cue["start"]) > first_start), float("inf"))
        first_end = float(first_cue.get("end", float("inf")))
        first_exit_duration = min(duration, max(0.0, min(first_end, next_start) - first_start - .0005))
    before_first = source.subtitle_intro_enabled and first > 0 and 0.0 <= elapsed < first + first_exit_duration
    if (not before_first and source.subtitle_karaoke_enabled
            and not any(cue.get("format") == "ttml" for cue in track.lyrics)):
        return None  # Ordinary lyrics retain their existing midtrack behavior.
    window = (0.0, first) if before_first else None
    if window is None and source.subtitle_intro_midtrack:
        for a, b in instrumental_spans:
            if b - a < source.subtitle_intro_gap or not a <= elapsed < b + duration:
                continue
            if elapsed >= b:
                exit_duration = _interlude_exit_duration(track, source, b, duration)
                if elapsed >= b + exit_duration:
                    continue
                duration = exit_duration
            window = (a, b)
            break
    if window is None:
        return None
    age, remaining = elapsed - window[0], window[1] - elapsed
    exiting = remaining <= 0
    if before_first and exiting:
        duration = first_exit_duration
    raw = min(1.0, (elapsed - window[1] if exiting else age) / duration) if duration else 1.0
    progress = lyric_progress(source, raw)
    held = None if before_first else LyricsService.display_cue_index(
        track.lyrics, window[0] + track.lyrics_timing_offset_seconds + source.subtitle_timing_offset,
    )
    if source.subtitle_karaoke_enabled and held is not None:
        held = LyricsService.last_ending_cue_indices(track.lyrics,
            window[0] + track.lyrics_timing_offset_seconds + source.subtitle_timing_offset)[0]
    return LyricsIntroState(age, remaining, 1 - progress if exiting else progress,
                           before_first, raw, progress, exiting, held)


@dataclass(slots=True, frozen=True)
class LyricsCueState:
    """Which lyric cue is current at a point in playback, and how far its
    entrance transition has progressed (raw, unEASED -- callers that need an
    eased value apply their own easing curve to transition_progress)."""

    cue_index: int | None
    active_cue_index: int | None
    transitioning: bool
    transition_progress: float
    cue_start_seconds: float | None
    # Raw progress of the held cue's highlight fading out after its end, while
    # a gap leaves it on screen (None: not in such a gap, or no animation).
    release_progress: float | None = None
    # Highlight the previous cue still had when this cue started: 1.0 for
    # back-to-back cues, lower when a gap had already released it.
    previous_emphasis: float = 1.0
    active_cue_indices: tuple[int, ...] = ()
    latest_started_cue_index: int | None = None
    gap_unblurred: bool = False
    held_cue_indices: tuple[int, ...] = ()
    # The last completed group was sharp throughout a real gap. Restore its
    # blur independently of the already-released opacity/color emphasis.
    blur_restore_cue_indices: tuple[int, ...] = ()
    blur_restore_progress: float = 1.0
    before_first: bool = False
    overlap_mode: str = "stack"
    overlap_progress: float = 1.0
    overlap_exit_cue_index: int | None = None
    overlap_exit_progress: float = 1.0
    docked_cue_indices: tuple[int, ...] = ()
    promote_progress: float = 1.0
    promote_from_dock: float = 1.0


def _wait_mode_schedule(cues: Sequence[dict[str, object]]) -> list[tuple[int, float, float]]:
    """Resolve non-overlapping (index, effective_start, effective_end) intervals for wait mode."""
    schedule: list[tuple[int, float, float]] = []
    busy_until = float("-inf")
    for index, cue in enumerate(cues):
        start = float(cue.get("start", 0.0))
        end = float(cue.get("end", start + 8.0))
        effective_start = max(start, busy_until)
        if effective_start < end - 0.0005:
            schedule.append((index, effective_start, end))
            busy_until = end
    return schedule


def _recent_ended_overlap(
    cues: Sequence[dict[str, object]],
    cue_index: int,
    latest_started: int,
    lyric_elapsed: float,
    duration: float,
    *,
    earlier_only: bool = False,
) -> tuple[int | None, float | None]:
    """Return the most recently ended cue that overlapped ``cue_index`` within ``duration``."""
    cue = cues[cue_index]
    entry = float(cue.get("start", 0.0))
    end = float(cue.get("end", entry + 8.0))
    best_index: int | None = None
    best_end: float | None = None
    stop = cue_index if earlier_only else min(len(cues), latest_started + 1)
    for index in range(stop):
        if index == cue_index:
            continue
        other = cues[index]
        other_start = float(other.get("start", 0.0))
        other_end = float(other.get("end", other_start + 8.0))
        if max(entry, other_start) < min(end, other_end) - 0.0005:
            if other_end <= lyric_elapsed + 0.0005 and lyric_elapsed < other_end + duration:
                if best_end is None or other_end > best_end:
                    best_end = other_end
                    best_index = index
    return best_index, best_end


class ExportCueIndex:
    """Index only the current frozen export track. Live edits use the normal lookup."""

    def __init__(self):
        self._cues = None
        self._ends = []
        self._prefix_max = []

    def active(self, cues, elapsed, last):
        if self._cues is not cues:
            ends, maxima = [], []
            maximum = float("-inf")
            for cue in cues:
                # Keep the same boundary arithmetic as LyricsService.
                end = float(cue["end"]) if "end" in cue else float(cue.get("start", 0.0)) + 8.0
                ends.append(end - 0.0005)
                maximum = max(maximum, ends[-1])
                maxima.append(maximum)
            self._ends, self._prefix_max, self._cues = ends, maxima, cues
        # A long line can outlive several later ones. Only skip a prefix
        # when every interval in it has expired.
        stop = last + 1
        first = bisect_right(self._prefix_max, elapsed, 0, stop)
        return tuple(i for i in range(first, stop) if elapsed < self._ends[i])


def resolve_lyrics_cue_state(
    track: PlaylistTrack,
    elapsed_seconds: float,
    lyrics_timing_offset_seconds: float,
    subtitle_timing_offset: float,
    subtitle_animation: str,
    subtitle_animation_duration: float,
    *, whole_lines: bool = False,
    overlap_mode: str = "stack",
    export_cue_index: ExportCueIndex | None = None,
) -> LyricsCueState:
    """Resolve shared preview/export clocks, including overlapping lyric cues."""
    mode = overlap_mode if overlap_mode in SUBTITLE_OVERLAP_MODES else "stack"
    effective_offset = lyrics_timing_offset_seconds + subtitle_timing_offset
    lyric_elapsed = elapsed_seconds + effective_offset
    active_cue_index, cue_index = LyricsService.cue_indices(track.lyrics, lyric_elapsed)
    lyric_cue = track.lyrics[cue_index] if cue_index is not None else None
    before_first = lyric_cue is not None and lyric_elapsed + .0005 < float(lyric_cue.get("start", 0.0))
    latest_started = cue_index
    active_indices: tuple[int, ...] = ()
    held_indices: tuple[int, ...] = ()
    docked_indices: tuple[int, ...] = ()
    overlap_progress = 1.0
    overlap_exit_cue_index: int | None = None
    overlap_exit_progress = 1.0
    promote_progress = 1.0
    promote_from_dock = 1.0
    custom_transition_start: float | None = None
    next_cascade_boundary: float | None = None
    duration = max(0.05, subtitle_animation_duration)
    realtime_ttml = whole_lines and lyric_cue is not None and lyric_cue.get("format") == "ttml"
    raw_active: tuple[int, ...] = ()
    if lyric_cue is not None and not before_first:
        if export_cue_index is not None:
            raw_active = export_cue_index.active(track.lyrics, lyric_elapsed, latest_started)
        else:
            raw_active = LyricsService.active_cue_indices(
                track.lyrics, lyric_elapsed, latest_started=latest_started,
            )

    if mode == "wait" and track.lyrics:
        schedule = _wait_mode_schedule(track.lyrics)
        active_entry = None
        active_pos = -1
        last_entry = None
        for pos, (entry_idx, eff_start, eff_end) in enumerate(schedule):
            if eff_start - 0.0005 <= lyric_elapsed < eff_end - 0.0005:
                active_entry = (entry_idx, eff_start, eff_end)
                active_pos = pos
                break
            if eff_start <= lyric_elapsed + 0.0005:
                last_entry = (entry_idx, eff_start, eff_end)
        if active_entry is not None:
            cue_index = active_cue_index = latest_started = active_entry[0]
            lyric_cue = track.lyrics[cue_index]
            before_first = False
            custom_transition_start = active_entry[1]
            if active_pos + 1 < len(schedule):
                next_cascade_boundary = schedule[active_pos + 1][1]
            if realtime_ttml or len(raw_active) > 1:
                active_indices = (cue_index,)
        elif last_entry is not None:
            cue_index = latest_started = last_entry[0]
            active_cue_index = None
            lyric_cue = track.lyrics[cue_index]
            before_first = False
            if realtime_ttml:
                held_indices = (cue_index,)
        elif schedule:
            cue_index = latest_started = schedule[0][0]
            active_cue_index = None
            lyric_cue = track.lyrics[cue_index]
            before_first = True
    elif mode == "skip":
        if active_cue_index is not None and (realtime_ttml or len(raw_active) > 1):
            active_indices = (active_cue_index,)
        elif realtime_ttml and lyric_cue is not None and lyric_elapsed + .0005 >= float(lyric_cue["end"]):
            held_indices = (latest_started,)
            cue_index = latest_started
            lyric_cue = track.lyrics[cue_index]
    elif realtime_ttml or len(raw_active) > 1 or mode in {"center", "hold_camera", "sub_line", "duet"}:
        if raw_active:
            active_indices = raw_active
            cue_index = active_cue_index = active_indices[0]
            lyric_cue = track.lyrics[cue_index]
            if len(active_indices) > 1:
                newest_start = float(track.lyrics[active_indices[-1]].get("start", lyric_elapsed))
                if subtitle_animation != "none":
                    overlap_progress = max(0.0, min(1.0, (lyric_elapsed - newest_start) / duration))
                if mode in {"sub_line", "hold_camera"}:
                    docked_indices = active_indices[1:]
            elif mode in {"sub_line", "hold_camera"} and subtitle_animation != "none":
                ended_idx, ended_at = _recent_ended_overlap(
                    track.lyrics, cue_index, latest_started, lyric_elapsed, duration, earlier_only=True,
                )
                if ended_idx is not None and ended_at is not None:
                    cue_entry = float(lyric_cue.get("start", ended_at))
                    promote_from_dock = max(0.0, min(1.0, (ended_at - cue_entry) / duration))
                    promote_progress = max(0.0, min(1.0, (lyric_elapsed - ended_at) / duration))
                    custom_transition_start = ended_at
                else:
                    # A shorter docked cue ended before the primary cue; fade it out smoothly.
                    ended_idx, ended_at = _recent_ended_overlap(
                        track.lyrics, cue_index, latest_started, lyric_elapsed, duration, earlier_only=False,
                    )
                    if ended_idx is not None and ended_at is not None:
                        overlap_exit_cue_index = ended_idx
                        overlap_exit_progress = max(0.0, min(1.0, (lyric_elapsed - ended_at) / duration))
            elif mode in {"stack", "center", "duet"} and subtitle_animation != "none":
                ended_idx, ended_at = _recent_ended_overlap(
                    track.lyrics, cue_index, latest_started, lyric_elapsed, duration, earlier_only=False,
                )
                if ended_idx is not None and ended_at is not None:
                    overlap_exit_cue_index = ended_idx
                    overlap_exit_progress = max(0.0, min(1.0, (lyric_elapsed - ended_at) / duration))
        elif realtime_ttml and lyric_cue is not None and lyric_elapsed + .0005 >= float(lyric_cue["end"]):
            # Keep the last lyric that actually finished, rather than jumping
            # back to a later-starting phrase that had already ended earlier.
            held_indices = LyricsService.last_ending_cue_indices(
                track.lyrics, lyric_elapsed, latest_started=latest_started,
            )
            cue_index = held_indices[0]
            lyric_cue = track.lyrics[cue_index]
    elif mode == "stack" and len(raw_active) == 1:
        surviving = raw_active[0]
        if active_cue_index != surviving:
            cue_index = active_cue_index = surviving
            active_indices = raw_active
            lyric_cue = track.lyrics[cue_index]
        if subtitle_animation != "none":
            ended_idx, ended_at = _recent_ended_overlap(
                track.lyrics, surviving, latest_started, lyric_elapsed, duration, earlier_only=False,
            )
            if ended_idx is not None and ended_at is not None:
                overlap_exit_cue_index = ended_idx
                overlap_exit_progress = max(0.0, min(1.0, (lyric_elapsed - ended_at) / duration))
    continuous = whole_lines and lyric_cue is not None and lyric_cue.get("format") != "ttml"
    if continuous and not before_first and mode not in {"wait"}:
        active_cue_index = cue_index
    # In sub_line and hold_camera, the primary cue keeps the camera while newer
    # overlapping cues dock below it, so its own entrance transition must finish
    # smoothly instead of being cut off when a docked cue begins.
    dock_preserves_entrance = mode in {"sub_line", "hold_camera"} and bool(docked_indices)
    transitioning = (
        cue_index is not None
        and active_cue_index == cue_index
        and lyric_cue is not None
        and subtitle_animation != "none"
        and (len(active_indices) <= 1 or dock_preserves_entrance)
    )
    if (transitioning and (realtime_ttml or len(raw_active) == 1) and len(active_indices) == 1
            and mode not in {"skip", "wait"} and custom_transition_start is None):
        entry = float(lyric_cue["start"])
        # During a grouped overlap the entrance motion is suppressed.
        # When one line ends, the surviving line must not jump backwards
        # into that suppressed motion. Derive this from intervals rather
        # than frame history, so reverse seeks and export agree.
        if lyric_elapsed < entry + duration:
            end = float(lyric_cue["end"])
            for index in range(latest_started + 1):
                if index == cue_index:
                    continue
                other = track.lyrics[index]
                other_start = float(other["start"])
                other_end = float(other.get("end", other_start + 8.0))
                if max(entry, other_start) < min(end, other_end):
                    transitioning = False
                    break
    motion_duration = duration
    if subtitle_animation != "none" and lyric_cue is not None and cue_index is not None:
        start = custom_transition_start if custom_transition_start is not None else float(lyric_cue.get("start", lyric_elapsed))
        boundary_next = next_cascade_boundary
        if boundary_next is None and cue_index + 1 < len(track.lyrics):
            boundary_next = float(track.lyrics[cue_index + 1]["start"])
            if mode in {"sub_line", "hold_camera"}:
                # Camera stays on this cue until it ends; an overlapping next cue
                # docks below without taking over the camera early.
                cue_end = float(lyric_cue.get("end", start + 8.0))
                boundary_next = max(boundary_next, cue_end)
        if boundary_next is not None and boundary_next > start:
            # Finish this transition before a newer cue takes over the camera
            # (including the lyric resolver's half-millisecond boundary tolerance)
            # so rapid consecutive or overlapping cues never snap mid-flight.
            motion_duration = min(duration, max(.0005, boundary_next - start - .0005))
        if (subtitle_animation == "cascade"
                and not transitioning and active_cue_index is None and not before_first
                and cue_index > 0 and cue_index == latest_started
                and len(held_indices) <= 1
                and start <= lyric_elapsed < start + motion_duration
                and lyric_elapsed + .0005 >= float(lyric_cue.get("end", start + 8.0))
                and all(float(cue.get("end", float(cue["start"]) + 8.0)) <= start
                        for cue in track.lyrics[:cue_index])):
            # A short isolated cue can stop singing before its scroll ends.
            # Continue the same visual clock without keeping the cue active
            # or changing any word timing. Do not restart overlapping groups.
            transitioning = True
    if promote_progress < 1.0 and custom_transition_start is not None and motion_duration > 0:
        promote_progress = max(0.0, min(1.0, (lyric_elapsed - custom_transition_start) / motion_duration))
    transition_progress = 1.0
    cue_start_seconds: float | None = None
    release_progress: float | None = None
    previous_emphasis = 1.0
    if transitioning:
        effective_start = (
            custom_transition_start if custom_transition_start is not None
            else float(lyric_cue.get("start", lyric_elapsed))
        )
        cue_start_seconds = effective_start - effective_offset
        if continuous and cue_index == 0 and cue_start_seconds <= 0:
            cue_start_seconds = -duration  # Cues already started at track entry remain fully visible.
        transition_progress = max(0.0, min(1.0, (
            (elapsed_seconds - cue_start_seconds) / motion_duration
        )))
        if cue_index > 0 and not continuous:
            previous = track.lyrics[cue_index - 1]
            previous_start = float(previous.get("start", 0.0))
            gap = effective_start - float(previous.get("end", previous_start + 8.0))
            previous_emphasis = 1.0 - ease_in_out_cubic(gap / duration)
    if (
        lyric_cue is not None and active_cue_index is None
        and subtitle_animation != "none"
    ):
        cue_start = float(lyric_cue.get("start", 0.0))
        cue_end = float(lyric_cue.get("end", cue_start + 8.0))
        if lyric_elapsed + .0005 >= cue_end:
            release_progress = max(0.0, min(1.0, (lyric_elapsed - cue_end) / duration))
    blur_restore_indices = ()
    blur_restore_progress = 1.0
    # A short isolated TTML cue may finish singing before its cascade
    # scroll settles. The previous group's blur must follow that same
    # visual clock through the held interval, not snap on at cue end.
    # Complete the restoration before a newer cue takes over as well.
    held_cascade = (
        subtitle_animation == "cascade" and transitioning
        and not active_indices and len(held_indices) == 1
    )
    if realtime_ttml and (active_indices or held_cascade) and subtitle_animation != "none":
        first_active = active_indices[0] if active_indices else held_indices[0]
        entry = (
            custom_transition_start if custom_transition_start is not None
            else float(track.lyrics[first_active]["start"])
        )
        age = lyric_elapsed - entry
        restore_duration = (
            motion_duration if subtitle_animation == "cascade" and transitioning
            and len(active_indices) <= 1 else duration
        )
        if first_active > 0 and -.0005 <= age < restore_duration:
            previous_end, previous_indices = LyricsService.last_ending_group_before(
                track.lyrics, first_active,
            )
            if previous_end is not None and previous_end < entry:
                blur_restore_indices = previous_indices
                blur_restore_progress = max(0.0, min(1.0, age / restore_duration))
    return LyricsCueState(
        cue_index=cue_index,
        active_cue_index=active_cue_index,
        transitioning=transitioning,
        transition_progress=transition_progress,
        cue_start_seconds=cue_start_seconds,
        release_progress=release_progress,
        previous_emphasis=previous_emphasis,
        active_cue_indices=active_indices,
        latest_started_cue_index=latest_started,
        gap_unblurred=bool(realtime_ttml and not active_indices
                          and latest_started < len(track.lyrics) - 1
                          and lyric_elapsed + .0005 >= float(lyric_cue["end"])),
        held_cue_indices=held_indices,
        blur_restore_cue_indices=blur_restore_indices,
        blur_restore_progress=blur_restore_progress,
        before_first=before_first,
        overlap_mode=mode,
        overlap_progress=overlap_progress,
        overlap_exit_cue_index=overlap_exit_cue_index,
        overlap_exit_progress=overlap_exit_progress,
        docked_cue_indices=docked_indices,
        promote_progress=promote_progress,
        promote_from_dock=promote_from_dock,
    )


def lyric_fade_window(track: PlaylistTrack, source: Source, index: int) -> tuple[float, float, float, float]:
    """Cue bounds on the track clock and fade lengths scaled to fit short cues."""
    cue = track.lyrics[index]
    offset = track.lyrics_timing_offset_seconds + source.subtitle_timing_offset
    start = float(cue["start"]) - offset
    end = float(cue.get("end", float(cue["start"]) + 8.0)) - offset
    if index + 1 < len(track.lyrics):
        following = float(track.lyrics[index + 1]["start"]) - offset
        if not source.subtitle_karaoke_enabled:
            end = min(end, following)
        elif cue.get("format") != "ttml":
            end = following
    if track.duration_seconds > 0:
        end = min(end, track.duration_seconds)
    total = source.subtitle_fade_in + source.subtitle_fade_out
    scale = min(1.0, max(0.0, end - start) / total) if total else 1.0
    return start, end, source.subtitle_fade_in * scale, source.subtitle_fade_out * scale


def resolve_lyrics_cue_animations(
    track: PlaylistTrack,
    source: Source,
    elapsed_seconds: float,
    cue_state: LyricsCueState,
) -> dict[int, LyricCueAnimationPose]:
    """Entrance/exit poses by original cue when transition effect is none."""
    if not source.uses_lyric_fades or cue_state.cue_index is None:
        return {}
    indices = cue_state.active_cue_indices or cue_state.held_cue_indices or (cue_state.cue_index,)
    poses: dict[int, LyricCueAnimationPose] = {}
    distance = max(14.0, float(source.font_size) * 0.65)
    for index in indices:
        start, end, entrance, exit_time = lyric_fade_window(track, source, index)
        in_progress = (elapsed_seconds - start) / entrance if entrance > 0 else 1.0
        out_progress = (end - elapsed_seconds) / exit_time if exit_time > 0 else 1.0
        if in_progress < 1.0 and in_progress <= out_progress:
            poses[index] = lyric_cue_animation_pose(
                source.subtitle_fade_in_animation, in_progress, exiting=False, distance=distance,
            )
        elif out_progress < 1.0:
            poses[index] = lyric_cue_animation_pose(
                source.subtitle_fade_out_animation, out_progress, exiting=True, distance=distance,
            )
    return poses


def resolve_lyrics_fades(track: PlaylistTrack, source: Source, elapsed_seconds: float,
                         cue_state: LyricsCueState) -> dict[int, float]:
    """Opacity by original cue, before grouping translated and overlapping lines."""
    return {
        index: pose.opacity
        for index, pose in resolve_lyrics_cue_animations(track, source, elapsed_seconds, cue_state).items()
        if pose.opacity < 1.0
    }


class _TranslatedCues(Sequence):
    def __init__(self, cues):
        self.cues = cues

    def __len__(self):
        return len(self.cues)

    def __getitem__(self, index):
        if isinstance(index, slice):
            return tuple(self[position] for position in range(*index.indices(len(self))))
        return display_cue(self.cues[index])


class _LyricDisplayGroups(Sequence):
    """Prepare text only for the small context window actually being painted."""

    def __init__(self, cues, displayed, last):
        self.cues, self.displayed, self.last = cues, displayed, last
        self.prepared = {}
        self.anchor = last + 1 - len(displayed)
        # Active/held indices are sorted and unique. For each removed index,
        # its rank among the remaining singleton rows is original - removed.
        # Equal ranks represent adjacent removed cues.
        self._removed_ranks = tuple(original - offset for offset, original in enumerate(displayed))

    def __len__(self):
        return len(self.cues) - len(self.displayed) + 1

    def index_for_cue(self, index):
        if not 0 <= index < len(self.cues):
            raise KeyError(index)
        if index > self.last:
            return index - len(self.displayed) + 1
        removed = bisect_left(self.displayed, index)
        if removed < len(self.displayed) and self.displayed[removed] == index:
            return self.anchor
        return index - removed

    def _indices(self, index):
        if index == self.anchor:
            return self.displayed
        if index < self.anchor:
            return (index + bisect_right(self._removed_ranks, index),)
        return (index + len(self.displayed) - 1,)

    def __getitem__(self, index):
        if isinstance(index, slice):
            return tuple(self[position] for position in range(*index.indices(len(self))))
        if index < 0:
            index += len(self)
        if not 0 <= index < len(self):
            raise IndexError(index)
        if index not in self.prepared:
            indices = self._indices(index)
            parts = [self.cues[position] for position in indices]
            self.prepared[index] = {
                "display_cue_indices": indices,
                "text": "\n".join(LyricsService.decode_line_breaks(cue.get("text", "")).strip() for cue in parts),
                "display_line_positions": tuple(position for cue in parts for position in cue.get(
                    "display_line_positions", tuple(range(len([line for line in
                        LyricsService.decode_line_breaks(cue.get("text", "")).strip().splitlines() if line.strip()]))))),
            }
        return self.prepared[index]


def lyrics_display_groups(track: PlaylistTrack, state: LyricsCueState, *, translations=False):
    """Treat all current TTML cues as one centered block in the visual window.

    Ended cues between two active intervals belong to history, never to the
    current block. This does not rewrite or merge the track's timing data.
    """
    cues = _TranslatedCues(track.lyrics) if translations else track.lyrics
    if not state.active_cue_indices and not state.held_cue_indices:
        return cues, state.cue_index
    displayed = state.active_cue_indices or state.held_cue_indices or (state.cue_index,)
    if displayed == (state.latest_started_cue_index,):
        return cues, state.cue_index  # Most frames have one ordinary active interval.
    # Do not allocate singleton tuples and a reverse lookup for every cue
    # each frame. The view stores only the active/held group's indices and
    # calculates the small visible context on demand.
    groups = _LyricDisplayGroups(cues, displayed, state.latest_started_cue_index)
    return groups, groups.anchor


def resolve_lyrics_prefetch_progress(
    track: PlaylistTrack, source: Source, display_cues: Sequence,
    cue_index: int, elapsed_seconds: float,
) -> float:
    """Shared audio-clock progress for the next staged lyric entrance."""
    def cue_start(index: int) -> float:
        cue = display_cues[index]
        originals = cue.get("display_cue_indices")
        return (min(float(track.lyrics[position]["start"]) for position in originals)
                if originals else float(cue["start"]))

    start, following_start = cue_start(cue_index), cue_start(cue_index + 1)
    duration = min(source.subtitle_animation_duration, max(.05, (following_start - start) / 2))
    clock = elapsed_seconds + track.lyrics_timing_offset_seconds + source.subtitle_timing_offset
    return lyric_progress(source, max(0.0, min(1.0, (clock - following_start + duration) / duration)))


def resolve_lyrics_word_reveal(
    track: PlaylistTrack, source: Source, elapsed: float,
    cue_state: LyricsCueState, intro_state: LyricsIntroState | None,
) -> tuple[float, ...]:
    """Use the same word clock and interlude suppression in preview and export."""
    if (not source.subtitle_karaoke_enabled or cue_state.cue_index is None or cue_state.before_first
            or (intro_state is not None and not intro_state.exiting)):
        return ()
    cue = track.lyrics[cue_state.cue_index]
    if cue.get("format") != "ttml":
        # Legacy LRC words and previous audio-analysis results cannot enable
        # word animation. Ordinary lyrics stay fully visible until the next cue.
        return tuple(float(len(line)) for line in LyricsService.decode_line_breaks(
            cue.get("text", "")).strip().splitlines() if line.strip())
    clock = max(0.0, elapsed + track.lyrics_timing_offset_seconds
                + source.subtitle_timing_offset + source.subtitle_karaoke_offset)
    values = []
    for index in (cue_state.active_cue_indices or cue_state.held_cue_indices or (cue_state.cue_index,)):
        values.extend(LyricsService.word_reveal(track.lyrics[index], clock,
                      line_positions=tuple(source.subtitle_karaoke_lines)))
        if source.subtitle_translation_enabled:
            values.extend(float(len(line)) for line in approved_translation(track.lyrics[index]).splitlines() if line.strip())
    return tuple(values)


def resolve_lyrics_overlapping_word_ranges(
    track: PlaylistTrack, source: Source, elapsed: float,
    cue_state: LyricsCueState, intro_state: LyricsIntroState | None,
    *, word_reveal: tuple[float, ...] | None = None,
) -> tuple[tuple[tuple[float, float], ...] | None, ...]:
    """Word-specific reveal ranges only where source timings overlap.

    Ordinary non-overlapping lyrics continue using the established fast prefix
    highlight. The rows line up with resolve_lyrics_word_reveal() exactly.
    """
    if (not source.subtitle_karaoke_enabled or cue_state.cue_index is None or cue_state.before_first
            or (intro_state is not None and not intro_state.exiting)):
        return ()
    clock = max(0.0, elapsed + track.lyrics_timing_offset_seconds
                + source.subtitle_timing_offset + source.subtitle_karaoke_offset)
    result: list[tuple[tuple[float, float], ...] | None] = []
    indices = cue_state.active_cue_indices or cue_state.held_cue_indices or (cue_state.cue_index,)
    for cue_index in indices:
        cue = track.lyrics[cue_index]
        if cue.get("format") != "ttml":
            result.extend(None for _ in LyricsService.decode_line_breaks(
                cue.get("text", "")).strip().splitlines() if _.strip())
        else:
            if LyricsService.has_overlapping_words(cue):
                result.extend(LyricsService.word_highlight_ranges(
                    cue, clock, line_positions=tuple(source.subtitle_karaoke_lines)))
            elif word_reveal is not None and indices == (cue_state.cue_index,):
                return (None,) * len(word_reveal)
            else:
                result.extend(None for _ in LyricsService.word_reveal(
                    cue, clock, line_positions=tuple(source.subtitle_karaoke_lines)))
        if source.subtitle_translation_enabled:
            result.extend(None for line in approved_translation(cue).splitlines() if line.strip())
    return tuple(result)


def resolve_lyrics_timed_words(
    track: PlaylistTrack, source: Source, elapsed: float,
    cue_state: LyricsCueState, intro_state: LyricsIntroState | None,
) -> tuple[tuple[int, float | None, tuple[tuple[tuple[int, int, float, float], ...], ...]], ...]:
    """Resolve active and fading TTML effects by original cue index."""
    if (not source.uses_karaoke_character_effects or cue_state.cue_index is None or cue_state.before_first
            or (intro_state is not None and not intro_state.exiting)):
        return ()
    lyric_clock = elapsed + track.lyrics_timing_offset_seconds + source.subtitle_timing_offset
    clock = max(0.0, lyric_clock + source.subtitle_karaoke_offset)
    current = set(cue_state.active_cue_indices or cue_state.held_cue_indices or (cue_state.cue_index,))
    glows = source.uses_timed_karaoke_glow or source.uses_character_karaoke_glow
    release = source.subtitle_karaoke_glow_fade_out if glows else 0.0
    indices = current.copy()
    if release and cue_state.latest_started_cue_index is not None:
        cutoff = lyric_clock - release
        indices.update(index for index in range(cue_state.latest_started_cue_index + 1)
                       if float(track.lyrics[index]["end"]) > cutoff)
    results = []
    for index in sorted(indices):
        cue = track.lyrics[index]
        if cue.get("format") != "ttml" or not cue.get("words"):
            continue
        cue_age = lyric_clock - float(cue["end"])
        glow_release = max(0.0, cue_age) if glows and cue_age < release else None
        retain = index in current and source.subtitle_karaoke_lift > 0
        if index not in current and glow_release is None:
            continue
        # Stop attacking at the cue end and fade the brightness reached at that instant.
        word_clock = max(0.0, clock - max(0.0, cue_age)) if glows else clock
        words = LyricsService.timed_word_progress(
            cue, word_clock, line_positions=tuple(source.subtitle_karaoke_lines),
            include_finished=retain or (glow_release is not None and source.subtitle_karaoke_blur_mode == "continuous"),
            release_seconds=release if glow_release is not None else 0.0,
        )
        if any(words):
            results.append((index, glow_release, words))
    return tuple(results)


@dataclass(slots=True, frozen=True)
class NowPlayingExitState:
    """Whether a NOW_PLAYING card is visible at all, and how far its exit
    animation has progressed (raw, unEASED -- callers apply their own easing
    curve to exit_progress for the actual motion/opacity)."""

    visible: bool
    exit_progress: float | None


NOW_PLAYING_BEFORE_LYRICS_LEAD_SECONDS = 2.0
NOW_PLAYING_BEFORE_LYRICS_MAX_SECONDS = 8.0


def resolve_now_playing_duration(
    now_playing_duration: float,
    mode: str = "fixed",
    track: PlaylistTrack | None = None,
    *,
    lyric_timing_offset: float = 0.0,
    min_duration: float = 0.0,
    max_duration: float = NOW_PLAYING_BEFORE_LYRICS_MAX_SECONDS,
    lyric_lead: float = NOW_PLAYING_BEFORE_LYRICS_LEAD_SECONDS,
) -> float:
    """Resolve the effective display duration (in seconds) for a NOW_PLAYING card.

    - ``"fixed"``: returns ``now_playing_duration`` verbatim.
    - ``"before_lyrics"``: plays until ``lyric_lead`` seconds before the first
      lyric cue starts, clamped to ``[min_duration, max_duration]``. If the
      track has no lyrics, falls back to ``now_playing_duration`` clamped to
      ``[min_duration, max_duration]``.
    """
    fixed = max(0.0, float(now_playing_duration))
    if mode != "before_lyrics":
        return fixed
    lo = max(0.0, float(min_duration))
    hi = max(lo, float(max_duration))
    lead = max(0.0, float(lyric_lead))
    if track is None or not track.lyrics:
        return max(lo, min(hi, fixed))
    track_offset = float(getattr(track, "lyrics_timing_offset_seconds", 0.0) or 0.0)
    total_offset = track_offset + float(lyric_timing_offset)
    starts = [
        float(cue["start"]) - total_offset
        for cue in track.lyrics
        if isinstance(cue, dict) and "start" in cue
    ]
    if not starts:
        return max(lo, min(hi, fixed))
    positive_starts = [s for s in starts if s > 0.0]
    first_lyric_start = min(positive_starts) if positive_starts else min(starts)
    target = first_lyric_start - lead
    return max(lo, min(hi, target))


def resolve_now_playing_exit_state(
    elapsed_seconds: float,
    now_playing_duration: float,
    now_playing_exit_duration: float,
) -> NowPlayingExitState:
    """Resolve the NOW_PLAYING source's visibility/exit-progress state at
    elapsed_seconds. Pulled out of CanvasSnapshot.capture_track's inline
    now-playing branch verbatim; behavior is unchanged."""
    if now_playing_duration <= 0.0:
        return NowPlayingExitState(visible=False, exit_progress=None)
    visible = elapsed_seconds <= now_playing_duration
    if not visible:
        return NowPlayingExitState(visible=False, exit_progress=None)
    exit_duration = min(now_playing_exit_duration, now_playing_duration)
    exit_start = now_playing_duration - exit_duration
    exit_progress: float | None = None
    if elapsed_seconds >= exit_start and exit_duration > 0.0:
        exit_progress = max(0.0, min(1.0, (elapsed_seconds - exit_start) / exit_duration))
    return NowPlayingExitState(visible=True, exit_progress=exit_progress)


@dataclass(slots=True, frozen=True)
class MixJunction:
    """Where a frame sits relative to crossfade/AutoMix handovers of the Canvas.

    ``visual_elapsed``: seconds since this track took over the Canvas in the
    middle of an overlap (``None``: it started plainly). ``visual_remaining``:
    seconds until it hands over in the middle of the next overlap (``None``:
    it ends plainly). ``mix_in_seconds``/``mix_out_seconds``: the overlap
    after/before those handovers, which "fit to the mix" animations last.
    See render_plan.visual_segments.
    """

    visual_elapsed: float | None = None
    visual_remaining: float | None = None
    mix_in_seconds: float = 0.0
    mix_out_seconds: float = 0.0


def segment_junction(segment, global_seconds: float) -> MixJunction | None:
    """The MixJunction of a render_plan.VisualSegment at ``global_seconds``."""
    if segment is None or not (segment.mixed_in or segment.mixed_out):
        return None
    return MixJunction(
        global_seconds - segment.start if segment.mixed_in else None,
        segment.end - global_seconds if segment.mixed_out else None,
        segment.mix_in_seconds, segment.mix_out_seconds,
    )


def mix_animation(
    source: Source, phase: str, junction: MixJunction | None = None,
) -> tuple[str, float]:
    """(style, seconds) of a source's entrance ("in") or exit ("out") at a mix handover.

    The same styles as at a plain track change; with ``animation_fit_mix`` they
    last as long as the audio mix on that side of the handover.
    """
    style, duration, span = (
        (source.animation_in, source.animation_in_duration,
         junction.mix_in_seconds if junction else 0.0)
        if phase == "in" else
        (source.animation_out, source.animation_out_duration,
         junction.mix_out_seconds if junction else 0.0)
    )
    return style, (span if source.animation_fit_mix and span > 0.0 else duration)


def mix_phase_durations(sources, junction: MixJunction | None = None) -> tuple[float, float]:
    """The longest mix entrance and exit among ``sources`` (0.0 where none animates)."""
    durations = []
    for phase in ("in", "out"):
        durations.append(max(
            (duration for style, duration in (
                mix_animation(source, phase, junction) for source in sources)
             if style != "none"),
            default=0.0,
        ))
    return durations[0], durations[1]


def resolve_mix_phase(
    sources, junction: MixJunction | None,
) -> tuple[str | None, float, float]:
    """(phase, progress, phase seconds) of the whole frame at a mix handover, like
    the plain track-edge phase: an entrance right after it, an exit right before."""
    if junction is None:
        return None, 1.0, 0.0
    intro, outro = mix_phase_durations(sources, junction)
    if junction.visual_elapsed is not None and junction.visual_elapsed < intro:
        return "in", junction.visual_elapsed / intro, intro
    if junction.visual_remaining is not None and junction.visual_remaining < outro:
        return "out", 1.0 - junction.visual_remaining / outro, outro
    return None, 1.0, 0.0


def resolve_edge_animation(
    source: Source, phase: str | None, *,
    elapsed_seconds: float, track_duration: float,
    phase_progress: float = 1.0, phase_duration: float | None = None,
    junction: MixJunction | None = None,
) -> tuple[str, str, float] | None:
    """(phase, style, raw progress) of a source's entrance/exit at a track edge, or None.

    The one formula for Canvas capture and export's frame cache keys. At a mix
    handover every source times its entrance/exit from the handover itself (see
    mix_animation); elsewhere the plain track-start/end animation applies.
    """
    if junction is not None:
        for edge, seconds in (("in", junction.visual_elapsed), ("out", junction.visual_remaining)):
            if seconds is None:
                continue
            style, duration = mix_animation(source, edge, junction)
            if style == "none" or duration <= 0.0 or seconds >= duration:
                continue
            progress = seconds / duration if edge == "in" else 1.0 - seconds / duration
            return edge, style, max(0.0, min(1.0, progress))
        if phase in {"in", "out"} and (
            (phase == "in" and junction.visual_elapsed is not None)
            or (phase == "out" and junction.visual_remaining is not None)
        ):
            return None  # that edge is a mix handover: the plain animation never plays there
    if phase is None:
        return None
    style = source.animation_in if phase == "in" else source.animation_out
    if style == "none":
        return None
    if phase_duration is None:
        # Isolated callers that only provide normalized progress.
        return phase, style, max(0.0, min(1.0, phase_progress))
    configured = source.animation_in_duration if phase == "in" else source.animation_out_duration
    duration = max(0.001, min(configured, phase_duration))
    if phase == "in":
        raw = elapsed_seconds / duration
    else:
        raw = (elapsed_seconds - max(0.0, track_duration - duration)) / duration
    return phase, style, max(0.0, min(1.0, raw))


def resolve_timeline_window_phase(
    source: Source, global_seconds: float,
) -> tuple[str | None, float]:
    """Return the in/out phase for a source at its own timeline-window edge.

    Sources restricted to a portion of the playlist previously appeared and
    vanished with a hard cut. When they carry an entrance or exit style,
    animate them across that style's duration on either side of the window.
    Pulled out of CanvasSnapshot._timeline_window_phase verbatim; behavior is
    unchanged. ExportCanvasCapturer._source_state_key now calls this too, so
    a source with both a timeline window and an animation style gets a cache
    key that reflects the window animation instead of silently coalescing
    visually different frames.
    """
    start = source.timeline_start
    duration = source.timeline_duration
    if start <= 0.0 and duration <= 0.0:
        return None, 1.0
    in_duration = (
        source.animation_in_duration if source.animation_in != "none" else 0.0
    )
    out_duration = (
        source.animation_out_duration if source.animation_out != "none" else 0.0
    )
    if in_duration > 0.0 and start <= global_seconds < start + in_duration:
        return "in", (global_seconds - start) / in_duration
    if duration > 0.0 and out_duration > 0.0:
        end = start + duration
        if end - out_duration <= global_seconds < end:
            return "out", (global_seconds - (end - out_duration)) / out_duration
    return None, 1.0


def resolve_source_edge_animation(
    source: Source, global_seconds: float, phase: str | None, *,
    elapsed_seconds: float, track_duration: float,
    phase_progress: float = 1.0, phase_duration: float | None = None,
    junction: MixJunction | None = None,
) -> tuple[str, str, float] | None:
    """One edge selector for Canvas painting, cache keys and native video.

    An explicit source window takes precedence over track/mix edges, even
    when the current time is outside its animation phases.
    """
    if source.timeline_start > 0.0 or source.timeline_duration > 0.0:
        window_phase, progress = resolve_timeline_window_phase(source, global_seconds)
        if window_phase is None:
            return None
        style = source.animation_in if window_phase == "in" else source.animation_out
        return window_phase, style, max(0.0, min(1.0, progress))
    return resolve_edge_animation(
        source, phase, elapsed_seconds=elapsed_seconds, track_duration=track_duration,
        phase_progress=phase_progress, phase_duration=phase_duration, junction=junction,
    )


def album_disc_angle(source: Source, elapsed_seconds: float) -> float:
    """Clockwise angle in degrees of a "cd" album cover's disc.

    The disc follows the track clock, so it rests at the start of every
    track and stands still whenever playback is paused. Preview painting and
    export frame coalescing both use this value.
    """
    if not source.spins_disc:
        return 0.0
    turns = max(0.0, elapsed_seconds) * source.album_disc_rpm / 60.0
    angle = (turns % 1.0) * 360.0
    return angle if source.album_disc_clockwise or angle == 0.0 else 360.0 - angle


def album_disc_label(track: PlaylistTrack, template: str = "%title% · %artist%") -> str:
    """Circular text printed on a "cd" album cover's disc.

    Track tokens are expanded; separators left dangling by an empty field
    (e.g. no artist) are trimmed.
    """
    values = {
        "title": track.title, "artist": track.artist, "album": track.album,
        "filename": Path(track.file_path).stem,
    }
    text = re.sub(
        r"%([a-z_]+)%",
        lambda match: (values.get(match.group(1).lower()) or "").strip()
        if match.group(1).lower() in values else match.group(0),
        template,
    )
    return text.strip().strip("·•|-/").strip()
