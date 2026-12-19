"""Lyric motion and role defaults shared by the renderer and its editor."""

from math import ceil, pi, sin
from typing import NamedTuple
from app.animation.curves import clamp_progress, ease_in_out_cubic, ease_out_quint
from app.models.source import Source

LYRIC_EFFECT_LABELS = {
    "glow": ("글로우", "Glow"), "rise": ("라이즈", "Rise"),
    "crossfade": ("페이드", "Fade"), "slide": ("슬라이드", "Slide"),
    "zoom": ("줌", "Zoom"), "cascade": ("순차 이동", "Staggered flow"),
    "bounce": ("바운스", "Bounce"), "none": ("없음", "None"),
}

LYRIC_OVERLAP_MODE_LABELS = {
    "stack": ("함께 강조", "Highlight together"),
    "center": ("함께 강조 · 중앙 포커스", "Center between cues"),
    "hold_camera": ("강조만 적용 · 카메라 유지", "Highlight only · hold camera"),
    "skip": ("현재 건너뛰고 전환", "Skip to next"),
    "wait": ("현재 끝난 뒤 전환", "Wait for current"),
    "sub_line": ("아래 작은 줄로 대기 후 전환", "Dock below & promote"),
    "duet": ("좌우 분할 (듀엣)", "Duet split"),
}

LYRIC_CUE_ENTRANCE_LABELS = {
    "fade": ("페이드 인", "Fade in"),
    "slide_up": ("위로 슬라이드", "Slide up"),
    "slide_down": ("아래로 슬라이드", "Slide down"),
    "slide_left": ("왼쪽으로 슬라이드", "Slide left"),
    "slide_right": ("오른쪽으로 슬라이드", "Slide right"),
    "zoom_in": ("확대", "Zoom in"),
    "zoom_out": ("축소", "Zoom out"),
    "pop": ("팝", "Pop"),
    "blur": ("흐림 해제", "Blur in"),
    "wipe_right": ("왼쪽에서 펼치기", "Wipe right"),
}

LYRIC_CUE_EXIT_LABELS = {
    "fade": ("페이드 아웃", "Fade out"),
    "slide_up": ("위로 슬라이드", "Slide up"),
    "slide_down": ("아래로 슬라이드", "Slide down"),
    "slide_left": ("왼쪽으로 슬라이드", "Slide left"),
    "slide_right": ("오른쪽으로 슬라이드", "Slide right"),
    "zoom_in": ("확대", "Zoom in"),
    "zoom_out": ("축소", "Zoom out"),
    "blur": ("흐려짐", "Blur out"),
    "wipe_left": ("오른쪽에서 접기", "Wipe left"),
}


class LyricCueAnimationPose(NamedTuple):
    opacity: float = 1.0
    dx: float = 0.0
    dy: float = 0.0
    scale: float = 1.0
    blur: float = 0.0
    clip_left: float = 0.0
    clip_right: float = 1.0


def lyric_cue_animation_pose(
    kind: str,
    progress: float,
    *,
    exiting: bool = False,
    distance: float = 28.0,
) -> LyricCueAnimationPose:
    """Resolve entrance or exit pose for a current cue when transition effect is none.

    ``progress`` runs from 0 (fully hidden) to 1 (fully visible) for both entrance
    and exit so callers share one monotone visibility parameter.
    """
    t = clamp_progress(progress)
    eased = ease_in_out_cubic(t)
    rem = 1.0 - eased
    if kind == "slide_up":
        return LyricCueAnimationPose(
            opacity=eased, dy=(-distance if exiting else distance) * rem,
        )
    if kind == "slide_down":
        return LyricCueAnimationPose(
            opacity=eased, dy=(distance if exiting else -distance) * rem,
        )
    if kind == "slide_left":
        return LyricCueAnimationPose(
            opacity=eased, dx=(-distance * 1.4 if exiting else distance * 1.4) * rem,
        )
    if kind == "slide_right":
        return LyricCueAnimationPose(
            opacity=eased, dx=(distance * 1.4 if exiting else -distance * 1.4) * rem,
        )
    if kind == "zoom_in":
        scale = 1.0 + 0.25 * rem if exiting else 1.0 - 0.25 * rem
        return LyricCueAnimationPose(opacity=eased, scale=scale)
    if kind == "zoom_out":
        scale = 1.0 - 0.25 * rem if exiting else 1.0 + 0.25 * rem
        return LyricCueAnimationPose(opacity=eased, scale=scale)
    if kind == "pop":
        if exiting:
            return LyricCueAnimationPose(opacity=eased, scale=1.0 - 0.25 * rem)
        c1 = 1.70158
        c3 = c1 + 1.0
        back = 1.0 + c3 * (t - 1.0) ** 3 + c1 * (t - 1.0) ** 2
        return LyricCueAnimationPose(
            opacity=min(1.0, ease_out_quint(t) * 1.15),
            scale=max(0.05, 0.65 + 0.35 * back),
        )
    if kind == "blur":
        return LyricCueAnimationPose(opacity=eased, blur=10.0 * rem)
    if kind == "wipe_right":
        return LyricCueAnimationPose(
            opacity=1.0 if t > 0.0 else 0.0,
            clip_right=eased,
        )
    if kind == "wipe_left":
        return LyricCueAnimationPose(
            opacity=1.0 if t > 0.0 else 0.0,
            clip_right=eased,
        )
    return LyricCueAnimationPose(opacity=eased)

INTRO_STYLE_LABELS = {
    "dots": ("세 점 · 차례로 밝아짐", "Dots · sequential light"),
    "breathing": ("세 점 · 숨쉬기", "Dots · breathing"),
    "wave": ("세 점 · 웨이브", "Dots · wave"),
    "bars": ("리듬 막대", "Rhythm bars"),
    "ring": ("회전 링", "Spinning ring"),
    "orbit": ("공전하는 점", "Orbiting dots"),
    "ripple": ("퍼지는 파동", "Ripples"),
    "comet": ("흐르는 빛", "Comet trail"),
}

INTRO_EXIT_LABELS = {
    "shrink": ("부드럽게 축소", "Soft shrink"),
    "fade": ("서서히 사라짐", "Fade out"),
    "drift": ("흘러 사라짐", "Drift away"),
    "spread": ("퍼지며 사라짐", "Spread out"),
    "wipe": ("차례로 지워짐", "Wipe away"),
}


class IntroExitPose(NamedTuple):
    opacity: float = 1.0
    scale: float = 1.0
    travel: float = 0.0
    spread: float = 1.0
    reveal: float = 1.0


def intro_exit_pose(kind: str, progress: float) -> IntroExitPose:
    """A monotone exit, independent of the lyric's bounce/glow pulse."""
    amount = ease_in_out_cubic(clamp_progress(progress))
    return IntroExitPose(
        opacity=1 - amount,
        scale=1 - .25 * amount if kind == "shrink" else 1.0,
        travel=-.35 * amount if kind == "drift" else 0.0,
        spread=1 + .8 * amount if kind == "spread" else 1.0,
        reveal=1 - amount if kind == "wipe" else 1.0,
    )


def lyric_progress(source: Source, progress: float) -> float:
    t = clamp_progress(progress)
    easing = source.subtitle_motion_easing
    if easing == "auto":
        easing = "ease_out" if source.subtitle_animation in {"rise", "zoom", "bounce"} else (
            "linear" if source.subtitle_animation == "crossfade" else "smooth"
        )
    if easing == "ease_in":
        return t ** 3
    if easing == "ease_out":
        return ease_out_quint(t)
    return ease_in_out_cubic(t) if easing == "smooth" else t


def cue_effect_pose(source: Source, progress: float, emphasis: float, *, current=True,
                    previous=False, incoming_visible=True, transitioning=True):
    """Travel, scale, glow, reveal and opacity for both lyric and temporary rows."""
    pulse = sin(pi * progress) if transitioning else 0.0
    travel, scale, glow, reveal, opacity = 0.0, 1.0, 0.0, 0.0, 1.0
    effect = source.subtitle_animation
    if effect == "glow" and (current or previous):
        glow = source.subtitle_glow_strength * (emphasis + (pulse if current else 0.0))
        reveal = pulse * 0.35 if current and source.subtitle_glow_radius > 0 else 0.0
        scale = 1.0 - source.subtitle_zoom_amount * 0.3 * pulse if current else 1.0
    elif effect == "rise" and current and transitioning:
        travel = source.subtitle_motion_distance * (pulse if incoming_visible else 1.0 - progress)
    elif effect == "slide":
        travel = source.subtitle_motion_distance * pulse
    elif effect == "zoom" and (current or previous):
        scale = 1.0 - source.subtitle_zoom_amount * pulse
    elif effect == "bounce":
        travel = source.subtitle_motion_distance * pulse * sin(2 * pi * progress)
    elif effect == "crossfade":
        opacity = 1.0 - 0.65 * pulse
    return travel, scale, glow, reveal, opacity


def role_style(source: Source, role: str) -> dict[str, object]:
    current = role == "current"
    defaults = {
        "color": source.subtitle_accent_color if current and source.subtitle_accent_enabled else source.outline_color,
        "scale": source.subtitle_current_scale if current else 1.0,
        "opacity": 1.0 if current else source.subtitle_previous_opacity,
        "blur": source.subtitle_previous_blur if role == "previous" else 0.0,
        "font_weight": source.font_weight,
        "italic": source.text_italic,
    }
    return defaults | {key: value for key, value in source.subtitle_role_styles.get(role, {}).items()
                       if key in {"scale", "opacity", "blur"}}


def cascade_slot_count(source: Source, axis: float, line_height: float, *,
                       cue_extent: float = 1.0) -> int:
    """Estimate automatic capacity in cue groups, not physical lyric rows.

    Use the anchor group's extent as the representative cue size. Keep the
    clock independent of the remaining cue count so the tail does not jump.
    Explicit context counts remain exact.
    """
    if source.subtitle_next_lines >= 0:
        return max(1, int(source.subtitle_next_lines))
    if source.subtitle_flow_direction in {"left", "right"}:
        return 1
    fraction = source.subtitle_anchor if source.subtitle_flow_direction == "down" else 1 - source.subtitle_anchor
    # One extra group covers the partially visible cue at the edge.
    # A two-line/translated/wrapped cue is one stagger unit, not two slots.
    cue_height = max(1.0, line_height * max(1.0, cue_extent))
    return max(1, ceil(axis * fraction / cue_height) + 1)


def stagger_progress(source: Source, raw: float, slot: int, first: int, last: int) -> float:
    count = max(1, last - first + 1)
    rank = last - slot if source.subtitle_stagger_order == "far_first" else slot - first
    rank = max(0, min(count - 1, rank))
    delay = min(.999, source.subtitle_stagger * (rank + 1) / count)
    return lyric_progress(source, (raw - delay) / (1.0 - delay))


def context_style_at_distance(style: dict, current: dict, distance: float,
                              span: int, strength: float) -> dict:
    """Near cues approach current opacity and zero blur; far cues keep their style."""
    amount = 1.0 - strength * (
        1.0 - clamp_progress(distance / max(1, span))
    )
    return style | {
        "blur": float(style["blur"]) * amount,
        "opacity": float(current["opacity"]) + (float(style["opacity"]) - float(current["opacity"])) * amount,
    }
