"""Build the ordered visual sample plan used by preview-frame export."""

from __future__ import annotations

from dataclasses import dataclass, replace
from collections.abc import Callable, Iterable, Iterator
from functools import partial
from heapq import merge
from itertools import pairwise
from math import ceil, floor
from typing import Sequence

from app.services.karaoke_break import break_events, resolve_karaoke_beats, resolve_karaoke_bpm
from app.animation.now_playing import MOTION_STYLES
from app.animation.track_edges import bound_edge_durations, maximum_edge_durations
from app.models.playlist import PlaylistTrack
from app.models.source import Source, SourceType
from app.preview.album_art import AMBIENT_FLOW_HZ
from app.preview.text_template import text_cycle_timing, text_template_tokens
from app.preview.frame_state import (
    MixJunction,
    mix_phase_durations,
    segment_junction,
    lyric_instrumental_windows,
    lyric_fade_window,
    resolve_now_playing_duration,
)
from app.timeline.compiler import compile_playlist
from app.timeline.render_plan import CompiledRenderPlan, visual_segments


@dataclass(frozen=True, slots=True)
class ExportFrameSample:
    """One Canvas state and the exact duration it occupies on the timeline."""

    track: PlaylistTrack
    track_number: int
    track_start_seconds: float
    duration_seconds: float
    elapsed_seconds: float
    timeline_seconds: float
    animation_phase: str | None = None
    animation_progress: float = 1.0
    animation_phase_duration: float = 0.0
    junction: MixJunction | None = None
    keyframe_active: bool = True
    # Optional integer boundary used only by the spawned CFR-pruned Canvas
    # worker. All legacy PNG/preview/serial samples keep the original policy.
    cfr_target_frame_count: int | None = None


@dataclass(frozen=True, slots=True)
class ExportFrameSchedule:
    """A repeatable schedule that retains no generated frame states."""

    factory: Callable[[], Iterable[ExportFrameSample]]

    def __iter__(self) -> Iterator[ExportFrameSample]:
        return iter(self.factory())

    def __bool__(self) -> bool:
        return next(iter(self), None) is not None


class ExportTimelinePlanner:
    """Reproduce the existing export sampling schedule without rendering pixels."""

    @staticmethod
    def build_by_z_band(
        tracks: Sequence[PlaylistTrack],
        sources: Sequence[Source],
        dynamic_source_ids: set[str],
        z_bands: Sequence[tuple[float | None, float | None]],
        animation_fps: int,
        compiled_plan: CompiledRenderPlan | None = None,
        *, lazy: bool = False,
    ) -> dict[str, list[ExportFrameSample] | ExportFrameSchedule]:
        """Build an independent sample schedule for each Canvas Z band.

        A lyric or clock in one band must not force unrelated bands through the
        same sample points. Dynamic FFmpeg overlays are omitted because Canvas
        capture hides them and the renderer schedules them independently.
        """
        canvas_sources = [
            source for source in sources
            if source.visible and source.id not in dynamic_source_ids
        ]
        timelines: dict[str, list[ExportFrameSample] | ExportFrameSchedule] = {}
        for index, (z_min, z_max) in enumerate(z_bands):
            stream_key = "base" if index == 0 else f"layer:{index - 1}"
            band_sources = [
                source for source in canvas_sources
                if (z_min is None or source.z_index >= z_min)
                and (z_max is None or source.z_index <= z_max)
            ]
            schedule = ExportFrameSchedule(partial(
                ExportTimelinePlanner.iter_build, tracks, band_sources, animation_fps, compiled_plan,
            ))
            timelines[stream_key] = schedule if lazy else list(schedule)
        return timelines

    @staticmethod
    def build(
        tracks: Sequence[PlaylistTrack],
        sources: Sequence[Source],
        animation_fps: int,
        compiled_plan: CompiledRenderPlan | None = None,
        *, track_number_offset: int = 0,
    ) -> list[ExportFrameSample]:
        return list(ExportTimelinePlanner.iter_build(
            tracks, sources, animation_fps, compiled_plan, track_number_offset=track_number_offset,
        ))

    @staticmethod
    def iter_build(
        tracks: Sequence[PlaylistTrack], sources: Sequence[Source], animation_fps: int,
        compiled_plan: CompiledRenderPlan | None = None, *, track_number_offset: int = 0,
    ) -> Iterator[ExportFrameSample]:
        sources = [source.resolved_lyrics() for source in sources]
        if compiled_plan is not None and compiled_plan != compile_playlist(tracks):
            yield from ExportTimelinePlanner._iter_compiled(tracks, sources, animation_fps, compiled_plan)
            return
        animated_lyrics = any(
            s.source_type is SourceType.LYRICS and (
                s.subtitle_animation != "none" or s.subtitle_design == "karaoke" or s.subtitle_karaoke_enabled or s.uses_lyric_fades
                or s.subtitle_intro_enabled or s.subtitle_intro_midtrack
            ) for s in sources
        )
        previous_track: PlaylistTrack | None = None
        previous_start = 0.0
        previous_number = 1

        # Presentation windows carry track_id, not the PlaylistTrack object the
        # animation math below needs, so resolve it back by id; ids are unique
        # and stable per timeline_from_playlist().
        track_by_id = {track.id: track for track in tracks}
        windows = compile_playlist(tracks).presentation.windows
        cursor = 0.0
        for number, window in enumerate(windows, start=1 + track_number_offset):
            track = track_by_id[window.track_id]
            start = window.timeline_start
            intro, outro = ExportTimelinePlanner._animation_durations(track, sources)
            gap = max(0.0, start - cursor)
            if gap > 0.0:
                gap_track = previous_track or track
                gap_elapsed = (
                    gap_track.duration_seconds if previous_track is not None else 0.0
                )
                gap_points = {cursor, start}
                for source in sources:
                    for boundary in (
                        source.timeline_start,
                        source.timeline_start + source.timeline_duration,
                    ):
                        if cursor < boundary < start and (
                            boundary == source.timeline_start
                            or source.timeline_duration > 0.0
                        ):
                            gap_points.add(boundary)
                flow_points: Iterable[float] = ()
                if any(
                    source.source_type is SourceType.BACKGROUND
                    and source.background_mode == "album_art"
                    and source.background_ambient
                    for source in sources
                ):
                    # The ambient-blur background keeps flowing between tracks;
                    # without full-rate points here it would freeze during the
                    # silent gap.  Matches the stable-region schedule.
                    flow_steps = max(1, round(gap * AMBIENT_FLOW_HZ))
                    flow_points = ExportTimelinePlanner._sample_range(cursor, gap, flow_steps)
                gap_phase = "out" if previous_track is not None else "in"
                if any(source.keyframes.animated and source.keyframes.mode == "global" for source in sources):
                    flow_points = ExportTimelinePlanner._sample_range(cursor, gap, max(1, ceil(gap * animation_fps)))
                if previous_track is not None:
                    previous_intro, gap_phase_duration = (
                        ExportTimelinePlanner._animation_durations(
                            previous_track, sources,
                        )
                    )
                    # Keep the old formula explicit: the previous intro bounds
                    # how much of that track remains available to its outro.
                    gap_phase_duration = min(
                        (previous_track.duration_seconds - previous_intro) / 2,
                        gap_phase_duration,
                    )
                else:
                    gap_phase_duration = intro
                ordered_gap_points = ExportTimelinePlanner._merge_points(sorted(gap_points), flow_points)
                for point, next_point in pairwise(ordered_gap_points):
                    yield ExportFrameSample(
                        track=gap_track,
                        track_number=(previous_number if previous_track else number),
                        track_start_seconds=(
                            previous_start if previous_track else start
                        ),
                        duration_seconds=next_point - point,
                        elapsed_seconds=gap_elapsed,
                        timeline_seconds=min(
                            next_point - 0.0005, point + 0.0005,
                        ),
                        animation_phase=(
                            gap_phase if gap_phase_duration > 0.0 else None
                        ),
                        animation_progress=(
                            1.0 if gap_phase == "out" else 0.0
                        ),
                        animation_phase_duration=max(0.0, gap_phase_duration),
                        keyframe_active=False,
                    )

            yield from ExportTimelinePlanner._animation_samples(
                track, number, start, intro, outro, "in", intro, animation_fps,
            )

            stable = max(0.0, track.duration_seconds - intro - outro)
            sample_points = ExportTimelinePlanner._stable_sample_points(
                track, start, intro, stable, sources, animation_fps, number,
                playlist_seconds=windows[-1].timeline_end,
            )
            for point, next_point in pairwise(sample_points):
                elapsed = min(next_point - 0.0005, point + 0.0005)
                if animated_lyrics:
                    # On a CFR boundary the preview evaluates the exact PTS.
                    # Do not advance fast lyric motion by the usual event nudge.
                    pts = round((start + point) * animation_fps) / animation_fps
                    if abs(pts - (start + point)) < 1e-9:
                        elapsed = point
                yield ExportFrameSample(
                    track=track,
                    track_number=number,
                    track_start_seconds=start,
                    duration_seconds=next_point - point,
                    elapsed_seconds=elapsed,
                    timeline_seconds=start + elapsed,
                )

            yield from ExportTimelinePlanner._animation_samples(
                track, number, start, intro, outro, "out", outro, animation_fps,
            )
            cursor = start + track.duration_seconds
            previous_track = track
            previous_start = start
            previous_number = number

    @staticmethod
    def _iter_compiled(tracks, sources, animation_fps, plan) -> Iterator[ExportFrameSample]:
        """Reuse the source-time sample schedule, clipped to the span each track is drawn.

        Across a crossfade/AutoMix overlap the Canvas changes hands in the overlap's
        middle (render_plan.visual_segments). Frames there carry a MixJunction, and
        the mix entrance/exit plus the screen-clock visuals after the handover (Now
        Playing exit, album-art fade) are sampled densely on the timeline.
        """
        track_by_id = {track.id: track for track in tracks}
        windows = plan.presentation.windows
        previous = None
        cursor = 0.0
        # Deterministic Canvas companions (including numeric keyframes and
        # loop poses) can share the lyric PTS. Keep timed visibility,
        # whole-source endpoints and background crossfades out of this path.
        lyric_pts = ExportTimelinePlanner._can_retime_lyric_band(sources)
        emitted_seconds = 0.0
        emitted_count = 0
        # Whole-video clocks do not follow the per-track source-time schedule.
        text_tokens = ExportTimelinePlanner._text_tokens(sources)
        global_text_ticks = set(ExportTimelinePlanner._remaining_minute_ticks(
            text_tokens, plan.duration_seconds,
        ))
        if "video_current_time" in text_tokens:
            global_text_ticks.update(map(float, range(1, ceil(plan.duration_seconds))))

        def advance_output_clock(sample):
            nonlocal emitted_seconds, emitted_count
            first_frame = emitted_count
            emitted_seconds += sample.duration_seconds
            # Mirror iter_cfr_emitting_samples and the pipe writer, including
            # the minimum first picture and the order of floating-point sums.
            emitted_count = max(1, floor(emitted_seconds * animation_fps + 0.5))
            return first_frame, emitted_count

        for segment in visual_segments(plan):
            number = segment.window_index + 1
            window = windows[segment.window_index]
            track = track_by_id[window.track_id]
            window_start = window.timeline_start
            start = max(segment.start, window_start)
            end = min(segment.end, window.timeline_end)
            rate, source_in = window.playback_rate, window.source_time_at_start
            if start > cursor:
                # Gaps keep the last owner visible while global clocks/animations advance.
                # ponytail: dense gap samples; use sparse boundaries if long gaps dominate.
                steps = max(1, ceil((start - cursor) * animation_fps)) if sources else 1
                for step in range(steps):
                    point = cursor + (start - cursor) * step / steps
                    next_point = cursor + (start - cursor) * (step + 1) / steps
                    previous = replace(
                        previous or ExportFrameSample(track, number, window_start, 0.0, source_in, point),
                        timeline_seconds=point, elapsed_seconds=plan.presentation.local_time(point),
                        duration_seconds=next_point - point,
                        keyframe_active=False,
                    )
                    if lyric_pts:
                        advance_output_clock(previous)
                    yield previous

            clip = window.tempo_clip
            rate_segments = clip.rate_segments() if clip is not None else ()
            def source_time(point: float) -> float:
                if clip is None:
                    return source_in + (point - window_start) * rate
                # Source visibility boundaries may lie outside this window.
                # Extrapolate those only for scheduling; captured states are
                # always clipped to the actual visual segment.
                if point < window_start:
                    return source_in + (point - window_start) * rate_segments[0][2]
                if point > window.timeline_end:
                    return clip.source_out + (point - window.timeline_end) * rate_segments[-1][2]
                return window.source_at(point)

            def global_time(local: float) -> float:
                if clip is None:
                    return window_start + (local - source_in) / rate
                return clip.timeline_at(local)

            # Timeline ranges sampled densely instead of by the source-time schedule.
            mix_intro, mix_outro = mix_phase_durations(
                sources, segment_junction(segment, segment.start),
            )
            dense: list[tuple[float, float]] = []
            if segment.mixed_in:
                dense.append((start, start + mix_intro))
                dense.extend(
                    ExportTimelinePlanner._screen_clock_ranges(
                        sources, start, track=track,
                    )
                )
            if segment.mixed_out:
                dense.append((end - mix_outro, end))
            # Cycling text follows the screen clock, which restarts at the handover.
            dense.extend(ExportTimelinePlanner._text_cycle_ranges(
                sources, start if segment.mixed_in else window_start, end,
            ))
            dense = sorted((max(start, a), min(end, b)) for a, b in dense)
            cuts = sorted({
                *(point for pair in dense for point in pair), *global_text_ticks,
            })

            translated_sources = [replace(
                source,
                timeline_start=source_time(source.timeline_start),
                timeline_duration=(source.timeline_duration * rate if clip is None else
                    source_time(source.timeline_start + source.timeline_duration)
                    - source_time(source.timeline_start)),
            ) for source in sources]
            local_samples = ExportTimelinePlanner.iter_build(
                [replace(track, start_time_seconds=None)], translated_sources,
                max(1, ceil(animation_fps / min((r for _, _, r in rate_segments), default=rate))),
                track_number_offset=number - 1,
            )
            source_start, source_end = source_time(start), source_time(end)

            def sparse_samples():
                source_cursor = 0.0
                for sample in local_samples:
                    left = max(source_start, source_cursor)
                    source_cursor += sample.duration_seconds
                    right = min(source_end, source_cursor)
                    if right <= left:
                        continue
                    a = global_time(left)
                    b = global_time(right)
                    if clip is not None:
                        a, b = max(start, min(end, a)), max(start, min(end, b))
                        # Inverse floating-point sums can miss the exact end
                        # by one ULP; preserve the authoritative cut.
                        if left == source_start:
                            a = start
                        if right == source_end:
                            b = end
                    # Distinct local float boundaries can map to the same
                    # representable global timestamp (e.g. .05 plus 5.5).
                    # That interval has no global duration. Keep the source
                    # cursor advanced, but never emit a zero-duration sample.
                    # No epsilon: every representable positive span survives.
                    if b == a:
                        continue
                    edges = [a, *(cut for cut in cuts if a < cut < b), b]
                    for piece_a, piece_b in zip(edges, edges[1:]):
                        if any(lo <= piece_a and piece_b <= hi for lo, hi in dense):
                            continue
                        lo, hi = source_time(piece_a), source_time(piece_b)
                        # A piece cut at a dense-range edge keeps its state just inside it.
                        nudge = min(0.0005, (hi - lo) / 2)
                        elapsed = min(hi - (nudge if piece_b < b else 0.0),
                                      max(lo + (nudge if piece_a > a else 0.0),
                                          sample.elapsed_seconds))
                        timeline = global_time(elapsed)
                        # The preview resolves this published timeline timestamp
                        # with window.source_at(). The inverse of a tempo map is
                        # not bit-exact: keeping the original source timestamp
                        # can change subpixel lyric rasterization after a seek.
                        # Evaluate both paths using the same canonical clock.
                        elapsed = window.source_at(timeline)
                        yield piece_a, replace(
                            sample, track=track, track_number=number,
                            track_start_seconds=window_start,
                            duration_seconds=piece_b - piece_a, elapsed_seconds=elapsed,
                            timeline_seconds=timeline,
                            junction=segment_junction(segment, timeline),
                        ), True

            def dense_samples():
                covered = start
                for lo, hi in dense:
                    lo = max(lo, covered)
                    if hi <= lo:
                        continue
                    covered = hi
                    steps = max(2, round((hi - lo) * animation_fps))
                    for step in range(steps):
                        # Both endpoints, like _animation_samples: an exit ends fully
                        # played at the handover rather than one frame short of it.
                        point = lo + (hi - lo) * step / (steps - 1)
                        yield lo + (hi - lo) * step / steps, ExportFrameSample(
                            track, number, window_start, (hi - lo) / steps,
                            min(source_end, source_time(point)), point,
                            junction=segment_junction(segment, point),
                        ), False
            for _time, sample, sparse in merge(sparse_samples(), dense_samples(), key=lambda item: item[0]):
                if lyric_pts:
                    first_frame, target = advance_output_clock(sample)
                    pts = first_frame / animation_fps
                    # A sparse state may represent zero or many repeated
                    # pictures. Preserve those states and all duration/owner
                    # boundaries. A single-picture state can instead evaluate
                    # the exact output PTS if it still belongs to this segment.
                    if (sparse and target == first_frame + 1
                            and sample.animation_phase is None and start <= pts < end):
                        sample = replace(sample, timeline_seconds=pts,
                                         elapsed_seconds=window.source_at(pts),
                                         junction=segment_junction(segment, pts))
                previous = sample
                yield sample
            cursor = end

    @staticmethod
    def _can_retime_lyric_band(sources: Sequence[Source]) -> bool:
        if not any(source.source_type is SourceType.LYRICS and (
                source.subtitle_animation != "none" or source.subtitle_design == "karaoke" or source.subtitle_karaoke_enabled or source.uses_lyric_fades
                or source.subtitle_intro_enabled or source.subtitle_intro_midtrack)
                for source in sources):
            return False
        for source in sources:
            if source.animation_in != "none" or source.animation_out != "none":
                return False
            if source.source_type is SourceType.LYRICS:
                continue  # Preserve the existing lyric-only policy.
            if source.timeline_start != 0 or source.timeline_duration != 0:
                return False
            if source.source_type is SourceType.SHAPE:
                continue
            # Plain text with a track-clock reaction is evaluated from the
            # same source-time envelope as lyrics. Template clocks retain
            # their independent sparse boundary policy.
            if (source.source_type is SourceType.TEXT
                    and source.uses_bass_reaction and "%" not in source.text):
                continue
            # Disc rotation uses the canonical source clock; ambient artwork
            # uses global timeline seconds. Both are deterministic functions
            # of the same PTS, including after a backwards seek.
            if source.source_type is SourceType.ALBUM_COVER:
                continue
            if (source.source_type is SourceType.BACKGROUND
                    and source.background_mode in {"color", "album_art"}
                    and not source.background_track_transition):
                continue
            return False
        return True

    @staticmethod
    def _text_tokens(sources: Sequence[Source]) -> frozenset[str]:
        """Every template token used by the Text and Time elements."""
        return frozenset().union(*(
            text_template_tokens(source.text) for source in sources
            if source.source_type in {SourceType.TEXT, SourceType.TIME}
        ))

    @staticmethod
    def _remaining_minute_ticks(tokens: frozenset[str], playlist_seconds: float) -> Iterator[float]:
        """Video times at which the rounded-up remaining minutes change."""
        if tokens.isdisjoint({"remaining_minutes", "remaining_minutes_padded"}):
            return
        for minute in range(ceil(playlist_seconds / 60.0) + 1):
            if (point := playlist_seconds - 60.0 * minute) > 0.0:
                yield point

    @staticmethod
    def _text_cycle_ranges(
        sources: Sequence[Source], origin: float, end: float,
    ) -> Iterator[tuple[float, float]]:
        """Slide changes of cycling Text: (start, end of its transition)."""
        for source in sources:
            if source.source_type is not SourceType.TEXT or not source.text_cycle_enabled:
                continue
            interval, transition = text_cycle_timing(
                source.text_cycle_interval, source.text_cycle_transition,
                source.text_cycle_transition_duration,
            )
            step = 1
            while (point := origin + step * interval) < end:
                yield point, point + transition
                step += 1

    @staticmethod
    def _screen_clock_ranges(
        sources: Sequence[Source],
        handover: float,
        *,
        track: PlaylistTrack | None = None,
    ) -> list[tuple[float, float]]:
        """Timeline ranges after a mix handover whose visuals follow the screen
        clock (seconds since the handover): Now Playing's exit and the album-art
        background cross-fade."""
        lyric_offset = next(
            (s.subtitle_timing_offset for s in sources if s.source_type is SourceType.LYRICS),
            0.0,
        )
        ranges = []
        for source in sources:
            if source.source_type is SourceType.NOW_PLAYING:
                effective_duration = resolve_now_playing_duration(
                    source.now_playing_duration,
                    source.now_playing_duration_mode,
                    track,
                    lyric_timing_offset=lyric_offset,
                    min_duration=source.now_playing_min_duration,
                    max_duration=source.now_playing_max_duration,
                    lyric_lead=source.now_playing_lyric_lead,
                )
                if effective_duration <= 0.0:
                    continue
                exit_start = max(0.0, effective_duration - source.now_playing_exit_duration)
                if source.now_playing_style in MOTION_STYLES:
                    exit_start = 0.0
                ranges.append((handover + exit_start, handover + effective_duration))
            elif (source.source_type is SourceType.BACKGROUND
                  and source.background_mode == "album_art"
                  and source.background_track_transition):
                ranges.append((handover, handover + max(0.05, source.background_track_transition_seconds)))
        return ranges

    @staticmethod
    def _animation_durations(
        track: PlaylistTrack, sources: Sequence[Source],
    ) -> tuple[float, float]:
        return bound_edge_durations(track.duration_seconds, *maximum_edge_durations(sources))

    @staticmethod
    def _animation_samples(
        track: PlaylistTrack,
        track_number: int,
        start: float,
        intro: float,
        outro: float,
        phase: str,
        duration: float,
        animation_fps: int,
    ) -> Iterator[ExportFrameSample]:
        if duration <= 0:
            return
        steps = max(2, round(duration * animation_fps))
        for step in range(steps):
            # Include both animation endpoints in the state *and* its elapsed
            # timestamp.  CanvasSnapshot derives each source's bounded phase
            # from elapsed time, so keeping the former ``step / steps`` time
            # here silently ignored animation_progress=1.0.  The last exit
            # frame then retained opacity before disappearing at the cut.
            progress = step / (steps - 1)
            phase_start = (
                0.0
                if phase == "in"
                else intro + max(
                    0.0, track.duration_seconds - intro - outro,
                )
            )
            elapsed = phase_start + duration * progress
            yield ExportFrameSample(
                track=track,
                track_number=track_number,
                track_start_seconds=start,
                duration_seconds=duration / steps,
                elapsed_seconds=elapsed,
                timeline_seconds=start + elapsed,
                animation_phase=phase,
                animation_progress=progress,
                animation_phase_duration=duration,
            )

    @staticmethod
    def _stable_sample_points(
        track: PlaylistTrack,
        start: float,
        intro: float,
        stable: float,
        sources: Sequence[Source],
        animation_fps: int,
        track_number: int = 1,
        *,
        playlist_seconds: float | None = None,
    ) -> Iterator[float]:
        sample_points = {intro, intro + stable}
        ranges: list[Iterator[float]] = []
        for source in sources:
            boundaries = [source.timeline_start]
            if source.timeline_duration > 0.0:
                boundaries.append(source.timeline_start + source.timeline_duration)
            for boundary in boundaries:
                local_point = boundary - start
                if intro < local_point < intro + stable:
                    sample_points.add(local_point)

        progress_bars = [
            source for source in sources
            if source.source_type is SourceType.PROGRESS_BAR
        ]
        if progress_bars and stable > 0.0:
            # Progress is continuous motion, but the rendered fill edge can never
            # move faster than the output pixel grid.  Sampling finer than one
            # bar-pixel per frame only produces Canvas frames that differ by
            # sub-pixel anti-aliasing, so they never coalesce downstream and the
            # base stream re-rasterises the ambient background for nothing.  Cap
            # the rate at the widest bar's pixel travel, floored at the ambient
            # flow rate (a short clip still needs to look smooth) and ceilinged
            # at animation_fps.  Only the Z stream containing the progress
            # element gets this schedule; static streams stay capture-invariant.
            widest = max(
                (bar.width * max(1.0, bar.scale) for bar in progress_bars),
                default=1.0,
            )
            pixel_rate = max(1.0, widest) / stable
            progress_hz = max(
                float(AMBIENT_FLOW_HZ), min(float(animation_fps), pixel_rate),
            )
            progress_steps = max(1, round(stable * progress_hz))
            ranges.append(ExportTimelinePlanner._sample_range(intro, stable, progress_steps))

        if any(
            source.source_type is SourceType.BACKGROUND
            and source.background_mode == "album_art"
            and source.background_ambient
            for source in sources
        ):
            # The ambient-blur background flows continuously (Apple Music
            # style).  Like the progress bar it needs a full-rate schedule or
            # export would freeze it on one capture-invariant frame.
            # AMBIENT_FLOW_HZ matches the phase quantisation used to dedupe
            # frames downstream, so a finer rate would just coalesce.
            motion = max(
                (source.background_ambient_motion for source in sources
                 if source.source_type is SourceType.BACKGROUND
                 and source.background_mode == "album_art"
                 and source.background_ambient),
                default=1.0,
            )
            flow_steps = max(1, round(
                stable * min(float(animation_fps), AMBIENT_FLOW_HZ * motion)
            ))
            ranges.append(ExportTimelinePlanner._sample_range(intro, stable, flow_steps))

        if any(
            source.uses_bass_reaction
            for source in sources
        ):
            bass_steps = max(1, round(stable * animation_fps))
            ranges.append(ExportTimelinePlanner._sample_range(intro, stable, bass_steps))

        if any(source.loop_motion != "none" or source.keyframes.animated or source.spins_disc
               for source in sources):
            # Looping idle motion never rests, so sample it at the output rate.
            loop_steps = max(1, round(stable * animation_fps))
            ranges.append(ExportTimelinePlanner._sample_range(intro, stable, loop_steps))

        if track_number >= 2:
            fade_seconds = max(
                (source.background_track_transition_seconds for source in sources
                 if source.source_type is SourceType.BACKGROUND
                 and source.background_mode == "album_art"
                 and source.background_track_transition),
                default=0.0,
            )
            # The album-art background cross-fades from the previous track over
            # this window at track start.  Points before ``intro`` are already
            # dense from the in-animation schedule; cover the remainder here.
            fade_end = min(fade_seconds, intro + stable)
            if fade_end > intro:
                fade_steps = max(1, round((fade_end - intro) * animation_fps))
                ranges.append(ExportTimelinePlanner._sample_range(intro, fade_end - intro, fade_steps))

        text_tokens = ExportTimelinePlanner._text_tokens(sources)
        has_time_text = any(
            source.source_type is SourceType.TIME for source in sources
        ) or not text_tokens.isdisjoint(
            {"current_time", "track_current_time", "video_current_time"}
        )
        stable_end = intro + stable
        if "remaining_time" in text_tokens:
            # Counts down from a possibly fractional duration, so its ticks do
            # not fall on whole elapsed seconds.
            sample_points.update(
                point for second in range(ceil(track.duration_seconds) + 1)
                if intro < (point := track.duration_seconds - second) < stable_end
            )
        if playlist_seconds is not None:
            sample_points.update(
                local for point in ExportTimelinePlanner._remaining_minute_ticks(
                    text_tokens, playlist_seconds)
                if intro < (local := point - start) < stable_end
            )
        for a, b in ExportTimelinePlanner._text_cycle_ranges(sources, 0.0, stable_end):
            a, b = max(intro, a), min(stable_end, b)
            if a < b:
                ranges.append(ExportTimelinePlanner._lyric_frame_range(a, b, start, animation_fps))
            elif intro < a < stable_end:
                sample_points.add(a)
        if has_time_text:
            first_local_second = max(1, int(intro) + 1)
            last_local_second = int(intro + stable)
            sample_points.update(
                float(second)
                for second in range(first_local_second, last_local_second + 1)
                if intro < second < intro + stable
            )
            first_global_second = max(1, int(start + intro) + 1)
            last_global_second = int(start + intro + stable)
            sample_points.update(
                float(second) - start
                for second in range(first_global_second, last_global_second + 1)
                if intro < float(second) - start < intro + stable
            )

        lyric_sources = [
            source for source in sources
            if source.source_type is SourceType.LYRICS
        ]
        if lyric_sources:
            track_offset = track.lyrics_timing_offset_seconds
            for source in lyric_sources:
                if source.uses_lyric_fades:
                    for index in range(len(track.lyrics)):
                        left, right, entrance, exit_time = lyric_fade_window(track, source, index)
                        for a, b in ((left, left + entrance), (right - exit_time, right)):
                            a, b = max(intro, a), min(intro + stable, b)
                            if b > a:
                                ranges.append(ExportTimelinePlanner._lyric_frame_range(
                                    a, b, start, animation_fps,
                                ))
                intervals = list(lyric_instrumental_windows(track, source)) if source.subtitle_design != "karaoke" and source.subtitle_intro_midtrack else []
                cues = [cue for cue in track.lyrics if str(cue.get("text", "")).strip()]
                if source.subtitle_karaoke_enabled or source.uses_karaoke_palette:
                    offset = track_offset + source.subtitle_timing_offset + source.subtitle_karaoke_offset
                    for cue in cues:
                        if source.subtitle_design != "karaoke" and not source.uses_karaoke_palette and (cue.get("format") != "ttml" or not cue.get("words")):
                            continue
                        start_time = float(cue["start"]) - offset
                        end_time = float(cue["end"]) - offset
                        if source.uses_timed_karaoke_glow or source.uses_character_karaoke_glow:
                            cue_end = float(cue["end"]) - track_offset - source.subtitle_timing_offset
                            end_time = max(end_time, cue_end) + source.subtitle_karaoke_glow_fade_out
                        intervals.append((start_time, end_time))
                if source.subtitle_design == "karaoke":
                    karaoke_bpm = resolve_karaoke_bpm(track=track)
                    karaoke_beats = resolve_karaoke_beats(
                        track=track,
                        timing_offset=track_offset + source.subtitle_timing_offset,
                    )
                    previous_end = None
                    for cue in cues:
                        for event, _ in break_events(
                            source, previous_end, float(cue["start"]),
                            bpm=karaoke_bpm, beats=karaoke_beats,
                        ):
                            point = event - track_offset - source.subtitle_timing_offset
                            if intro < point < intro + stable:
                                sample_points.add(point)
                        previous_end = float(cue["end"])
                elif source.subtitle_intro_enabled and cues:
                    intervals.append((0.0, float(cues[0]["start"]) - track_offset - source.subtitle_timing_offset))
                # The horizontal staged entrance runs BEFORE a cue starts.
                # The normal start/end animation schedule below cannot sample
                # this motion when the preceding lyric is already stable.
                # Bound the schedule by the maximum prefetch duration; grouped
                # TTML display anchors may shorten the actual motion, so the
                # shared capture key still decides which frames can coalesce.
                if (source.subtitle_flow_direction in {"left", "right"}
                        and source.subtitle_next_lines != 0
                        and source.subtitle_animation != "none"
                        and source.subtitle_animation_duration > 0):
                    for index in range(1, len(track.lyrics) - 1):
                        edge = float(track.lyrics[index]["start"]) - track_offset - source.subtitle_timing_offset
                        a = max(intro, edge - source.subtitle_animation_duration)
                        b = min(intro + stable, edge)
                        if b > a:
                            ranges.append(ExportTimelinePlanner._lyric_frame_range(
                                a, b, start, animation_fps,
                            ))
                for a, b in intervals:
                    if source.subtitle_animation != "none":
                        b += source.subtitle_animation_duration
                    a, b = max(intro, a), min(intro + stable, b)
                    if b <= a:
                        continue
                    ranges.append(ExportTimelinePlanner._lyric_frame_range(
                        a, b, start, animation_fps,
                    ))
            for cue in track.lyrics:
                for point in (
                    float(cue.get("start", 0.0)),
                    float(cue.get("end", 0.0)),
                ):
                    for lyric_source in lyric_sources:
                        adjusted_point = (
                            point - track_offset
                            - lyric_source.subtitle_timing_offset
                        )
                        if intro < adjusted_point < intro + stable:
                            sample_points.add(adjusted_point)
                # A cue animates in at its start and, when a gap follows,
                # releases its highlight after its end.
                for edge in (
                    float(cue.get("start", 0.0)), float(cue.get("end", 0.0)),
                ):
                    for lyric_source in lyric_sources:
                        if lyric_source.subtitle_animation == "none":
                            continue
                        # Keep frame cadence independent of the transition duration.
                        # Dividing .71 s by round(.71 * fps) shifted every sample.
                        begin = edge - track_offset - lyric_source.subtitle_timing_offset
                        duration = lyric_source.subtitle_animation_duration
                        first = ceil((start + begin) * animation_fps - 1e-9)
                        stop = ceil((start + begin + duration) * animation_fps - 1e-9)
                        for frame in range(first, stop + 1):
                            point = frame / animation_fps - start
                            if intro < point < intro + stable:
                                sample_points.add(point)

        lyric_offset = next(
            (s.subtitle_timing_offset for s in sources if s.source_type is SourceType.LYRICS),
            0.0,
        )
        for source in (
            item for item in sources
            if item.source_type is SourceType.NOW_PLAYING
        ):
            effective_duration = resolve_now_playing_duration(
                source.now_playing_duration,
                source.now_playing_duration_mode,
                track,
                lyric_timing_offset=lyric_offset,
                min_duration=source.now_playing_min_duration,
                max_duration=source.now_playing_max_duration,
                lyric_lead=source.now_playing_lyric_lead,
            )
            if effective_duration <= 0.0:
                continue
            exit_start = max(
                0.0,
                effective_duration - source.now_playing_exit_duration,
            )
            span = min(source.now_playing_exit_duration, effective_duration)
            if source.now_playing_style in MOTION_STYLES:
                exit_start, span = 0.0, effective_duration
            steps = max(
                1, round(span * animation_fps),
            )
            for step in range(steps + 1):
                point = (
                    exit_start
                    + span * step / steps
                )
                if intro < point < intro + stable:
                    sample_points.add(point)
        yield from ExportTimelinePlanner._merge_points(sorted(sample_points), *ranges)

    @staticmethod
    def _merge_points(*streams: Iterable[float]) -> Iterator[float]:
        previous = None
        for point in merge(*streams):
            if point != previous:
                yield point
            previous = point

    @staticmethod
    def _lyric_frame_range(a: float, b: float, track_start: float,
                           fps: int) -> Iterator[float]:
        """Keep event boundaries, but sample continuous lyrics on global PTS.

        A per-interval subdivision drifts off the output frame clock whenever
        a cue, timing offset or track start is fractional. Preserve sparse
        interval endpoints and emit only the interior CFR grid in between.
        """
        yield a
        first = ceil((track_start + a) * fps - 1e-9)
        stop = ceil((track_start + b) * fps - 1e-9)
        for frame in range(first, stop):
            point = frame / fps - track_start
            if a + 1e-12 < point < b - 1e-12:
                yield point
        yield b

    @staticmethod
    def _sample_range(start: float, duration: float, steps: int) -> Iterator[float]:
        for step in range(steps + 1):
            yield start + duration * step / steps
