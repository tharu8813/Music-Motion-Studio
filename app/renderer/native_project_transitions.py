"""Native frame ownership follows the existing export's compiled visual handover."""
from app.timeline.render_plan import visual_segments, visual_segment_at


def is_presentation_gap(window, seconds: float) -> bool:
    """True when ``seconds`` falls in a silent gap before or after ``window``."""
    return seconds < window.timeline_start - 1e-9 or seconds >= window.timeline_end - 1e-9


def frame_window_and_segment(plan, seconds):
    segments = visual_segments(plan)
    if not segments or seconds < -1e-9 or seconds >= plan.duration_seconds - 1e-9:
        raise ValueError("Selected frame is outside compiled visual timeline")
    segment = visual_segment_at(segments, seconds)
    if segment is None:
        raise ValueError("Selected frame is outside compiled visual timeline")
    window = plan.presentation.windows[segment.window_index]
    return window, segment


def frame_window(plan, seconds):
    return frame_window_and_segment(plan, seconds)[0]


def transition_preflight_reason(mode, *, resolve_mix=False):
    if mode in {"crossfade", "automix"} and resolve_mix:
        return None
    if mode == "none":
        return None
    return (
        f"Native GPU export cannot reproduce transition_mode={mode}: "
        "mixed transitions require the same compiled audio plan and junction "
        "frame evaluation as the existing engine. Use the existing FFmpeg "
        "export engine for this entire project; no partial GPU output is supported."
    )
