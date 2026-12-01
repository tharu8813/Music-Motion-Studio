"""Relative short motions on the existing dynamic-layer FFmpeg adapter."""
from bisect import bisect_right
from copy import deepcopy
from dataclasses import dataclass

from app.animation.curves import AnimationPose
from app.animation.custom_motion import CustomMotion, MOTION_FIELDS, motion_curves
from app.animation.keyframes import curve_maximum


@dataclass(frozen=True)
class RampedMotionWindow:
    """Four familiar screen bounds, with source-clock metadata for plain edges."""
    bounds: tuple
    clock: object
    intro_local: float
    outro_local: float

    def __iter__(self):
        return iter(self.bounds)

    def __getitem__(self, index):
        return self.bounds[index]

    def __len__(self):
        return len(self.bounds)


def motion_progress(window, entering, seconds):
    start, end, intro, outro = window
    span = intro if entering else outro
    edge = start if entering else end-outro
    if span <= 0:
        return 0.0
    if isinstance(window, RampedMotionWindow):
        local_span = window.intro_local if entering else window.outro_local
        if local_span > 0:
            return max(0.0, min(1.0,
                (window.clock.source_at(seconds)-window.clock.source_at(edge))/local_span))
    return max(0.0, min(1.0, (seconds-edge)/span))


def motion_time(window, entering, progress):
    """Inverse for the editor's normalized progress, plus instantaneous screen rate."""
    start, end, intro, outro = window
    span = intro if entering else outro
    edge = start if entering else end-outro
    if isinstance(window, RampedMotionWindow):
        local_span = window.intro_local if entering else window.outro_local
        if local_span > 0 and 0 <= progress <= 1:
            local = window.clock.source_at(edge)+progress*local_span
            seconds = window.clock.timeline_at(local)
            segments = window.clock.tempo_clip.rate_segments()
            rate = next((r for a, b, r in segments if a <= local < b), segments[-1][2])
            return seconds, local_span/rate
    return edge+progress*span, span


def motion_windows(source, plan, sources=()):
    from app.timeline.render_plan import visual_segments
    if source.timeline_start > 0 or source.timeline_duration > 0:
        return ((source.timeline_start,
                 source.timeline_start + source.timeline_duration if source.timeline_duration > 0 else plan.duration_seconds,
                 source.animation_in_duration,
                 source.animation_out_duration if source.timeline_duration > 0 else 0),)
    sources = tuple(s for s in sources if s.visible) or (source,)
    result = []
    for segment in visual_segments(plan):
        window = plan.presentation.windows[segment.window_index]
        rate = window.playback_rate
        clip = window.tempo_clip
        span = (window.timeline_end - window.timeline_start) * rate if clip is None else clip.source_out-clip.source_in
        # These are the same short-track caps as ExportTimelinePlanner. All
        # project sources participate so another source cannot change timing
        # in Canvas while leaving the dynamic export layer on a different clock.
        intro_cap = min(span / 2, max((s.animation_in_duration for s in sources if s.animation_in != "none"), default=0))
        outro_cap = min((span - intro_cap) / 2, max((s.animation_out_duration for s in sources if s.animation_out != "none"), default=0))
        intro = (segment.mix_in_seconds if source.animation_fit_mix and segment.mix_in_seconds > 0 else source.animation_in_duration) if segment.mixed_in else min(source.animation_in_duration, intro_cap) / rate
        outro = (segment.mix_out_seconds if source.animation_fit_mix and segment.mix_out_seconds > 0 else source.animation_out_duration) if segment.mixed_out else min(source.animation_out_duration, outro_cap) / rate
        if clip is None:
            result.append((segment.start, segment.end, intro, outro))
            continue
        # Plain edges follow normalized source time; mix edges keep the
        # established screen clock and fit-mix behavior. Never divide the
        # source duration by the initial rate when a ramp crosses the edge.
        start = segment.start
        end = segment.end if segment.mixed_out else min(segment.end, window.timeline_end)
        intro_local = 0.0 if segment.mixed_in else min(source.animation_in_duration, intro_cap)
        outro_local = 0.0 if segment.mixed_out else min(source.animation_out_duration, outro_cap)
        if intro_local > 0:
            intro = window.timeline_at(window.source_at(start)+intro_local)-start
        if outro_local > 0:
            outro = end-window.timeline_at(window.source_at(end)-outro_local)
        result.append(RampedMotionWindow((start, end, intro, outro), window,
                                         intro_local, outro_local))
    return tuple(result)


@dataclass(frozen=True)
class CustomMotionRenderBinding:
    source: object
    windows: tuple
    output_scale: float = 1.0

    @classmethod
    def build(cls, source, plan, output_scale=1, sources=()):
        return cls(deepcopy(source), motion_windows(source, plan, sources), output_scale)

    def motion(self, entering):
        data = self.source.custom_intro_keyframes if entering else self.source.custom_outro_keyframes
        return data or CustomMotion.default(entering)

    def pose(self, seconds):
        source = self.source
        if not self.windows:
            return AnimationPose()
        # Windows are sorted by visual-owner start. Preserve the previous
        # selection policy in gaps and outside the timeline (first before
        # the first start, last after the final start) without O(N) scanning.
        index = max(0, bisect_right(self.windows, seconds, key=lambda w: w[0]) - 1)
        window = self.windows[index]
        start, end, intro, outro = window
        if source.animation_in == "custom" and intro > 0 and seconds < start + intro:
            return self.motion(True).at(motion_progress(window, True, seconds))
        if source.animation_out == "custom" and outro > 0 and seconds >= end - outro:
            return self.motion(False).at(motion_progress(window, False, seconds))
        return self.motion(True).at(1) if source.animation_in == "custom" else AnimationPose()

    def values(self, seconds):
        pose, source = self.pose(seconds), self.source
        return dict(x=source.x + pose.dx, y=source.y + pose.dy, scale=source.scale * pose.scale,
                    rotation=source.rotation + pose.rotation, opacity=source.opacity * pose.opacity)

    @property
    def maximum_scale(self):
        return self.source.scale * max(1, *(min(10, curve_maximum(motion_curves(self.motion(entering))["scale"]))
            for entering, style in ((True, self.source.animation_in), (False, self.source.animation_out)) if style == "custom"))

    def expression(self, name, clock="t"):
        from app.animation.keyframe_render import curve_expression, window_clock_expression
        source = self.source
        field = {"x": "dx", "y": "dy"}.get(name, name)
        default = str(MOTION_FIELDS[field][2])
        def curve(entering, progress):
            low, high, _ = MOTION_FIELDS[field]
            value = curve_expression(motion_curves(self.motion(entering))[field], progress, default)
            return f"clip({value},{low},{high})"
        def progress_expression(window, entering):
            start, end, intro, outro = window
            span = intro if entering else outro
            edge = start if entering else end-outro
            if isinstance(window, RampedMotionWindow):
                local_span = window.intro_local if entering else window.outro_local
                if local_span > 0:
                    local = window_clock_expression(window.clock, clock)
                    anchor = window.clock.source_at(edge)
                    return f"clip(({local}-{anchor:.17g})/{local_span:.17g},0,1)"
            return f"clip(({clock}-{edge:.17g})/{span:.17g},0,1)"
        def segment(index):
            window = self.windows[index]
            start, end, intro, outro = window
            value = f"{getattr(self.motion(True).at(1),field):.17g}" if source.animation_in == "custom" else default
            if source.animation_out == "custom" and outro > 0:
                progress = progress_expression(window, False)
                value = f"if(gte({clock},{end-outro:.17g}),{curve(False,progress)},{value})"
            if source.animation_in == "custom" and intro > 0:
                progress = progress_expression(window, True)
                value = f"if(lt({clock},{start+intro:.17g}),{curve(True,progress)},{value})"
            return value
        def tree(low, high):
            if low == high:
                return segment(low)
            middle = (low + high + 1) // 2
            return f"if(lt({clock},{self.windows[middle][0]:.17g}),{tree(low,middle-1)},{tree(middle,high)})"
        relative = tree(0, len(self.windows) - 1) if self.windows else default
        base = getattr(source, name)
        return f"({base:.17g}{'*' if name in {'scale', 'opacity'} else '+'}({relative}))"
