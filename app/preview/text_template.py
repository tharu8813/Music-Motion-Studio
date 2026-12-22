"""Track-aware Text Source template expansion and cycling for preview and export."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from math import ceil
import re

from app.models.playlist import PlaylistTrack
from app.utils.time_format import format_clock
from app.utils.title_format import (
    DEFAULT_TITLE_FEAT_MAX_ARTISTS,
    format_display_title,
)


_TOKEN_PATTERN = re.compile(r"%([a-z0-9_]+)(?:\(([^()%]*)\))?(?::([^%]*))?%")

# Keep the editor's completion list and the renderer's replacement contract in
# one place.  Unknown tokens are intentionally preserved by the renderer.
TEXT_TEMPLATE_TOKEN_NAMES = (
    "title",
    "artist",
    "album",
    "track",
    "track_padded",
    "track_total",
    "filename",
    "pitch",
    "current_time",
    "total_time",
    "remaining_time",
    "track_current_time",
    "track_total_time",
    "video_current_time",
    "video_total_time",
    "remaining_tracks",
    "remaining_tracks_padded",
    "remaining_minutes",
    "remaining_minutes_padded",
    "next_title",
    "next_artist",
    "next_album",
    "next_track",
    "next_track_padded",
)

# ``%next2_title%`` is the original spelling of ``%next_title(1)%``. The bundled
# element templates and saved projects use it, so it must keep resolving; the
# completion list only offers the newer form.
_NEXT2_ALIASES: dict[str, str] = {
    name.replace("next_", "next2_", 1): name
    for name in TEXT_TEMPLATE_TOKEN_NAMES if name.startswith("next_")
}
RESOLVED_TEXT_TOKEN_NAMES: frozenset[str] = frozenset((*TEXT_TEMPLATE_TOKEN_NAMES, *_NEXT2_ALIASES))


def text_template_tokens(template: str) -> frozenset[str]:
    """Names of the tokens the renderer will substitute in ``template``.

    Uses the renderer's own grammar, so ``%title:10...%`` and
    ``%next_title(1)%`` are found as well as the bare spelling. Schedulers and
    caches must use this rather than a substring test.
    """
    return frozenset(
        name for match in _TOKEN_PATTERN.finditer(template)
        if (name := match.group(1).lower()) in RESOLVED_TEXT_TOKEN_NAMES
    )


def text_cycle_timing(interval: float, transition: str, duration: float) -> tuple[float, float]:
    """Seconds per slide, and seconds of transition at the start of a slide."""
    interval = max(0.5, float(interval))
    if transition == "none":
        return interval, 0.0
    return interval, min(max(0.05, float(duration)), interval * 0.45)


@dataclass(frozen=True, slots=True)
class TextCycleState:
    """Resolved display text and optional transition state for a cycling Text source."""

    text: str
    previous_text: str | None = None
    transition_progress: float = 1.0
    transition_style: str = "none"

    @property
    def transitioning(self) -> bool:
        return (
            self.previous_text is not None
            and self.transition_style != "none"
            and 0.0 <= self.transition_progress < 1.0
        )


def _ease_in_out_cubic(t: float) -> float:
    clamped = max(0.0, min(1.0, float(t)))
    if clamped < 0.5:
        return 4.0 * clamped * clamped * clamped
    return 1.0 - ((-2.0 * clamped + 2.0) ** 3) / 2.0


def _format_pitch(semitones: int) -> str:
    value = int(semitones)
    if value > 0:
        return f"+{value}"
    return str(value)


def _upcoming_track(
    playlist_tracks: Sequence[PlaylistTrack] | None,
    track_number: int,
    offset: int,
) -> tuple[PlaylistTrack | None, int | None]:
    if not playlist_tracks:
        return None, None
    index = (track_number - 1) + offset
    if 0 <= index < len(playlist_tracks):
        return playlist_tracks[index], index + 1
    return None, None


_TRUNCATE_FORMAT_PATTERN = re.compile(r"^([1-9][0-9]*)(.*)$")
_PAD_FORMAT_PATTERN = re.compile(r"^(0[0-9]+)d?$")


def _apply_token_format(value: str, fmt: str | None) -> str:
    """Apply an optional `:format` specifier to a resolved token value."""
    if not fmt or not value:
        return value
    spec = fmt.strip()
    if not spec:
        return value

    # Rounding shortcuts: :round or :round(n)
    if spec == "round":
        try:
            return str(round(float(value)))
        except ValueError:
            return value
    if spec.startswith("round(") and spec.endswith(")"):
        try:
            digits = int(spec[6:-1].strip())
            return str(round(float(value), digits))
        except ValueError:
            return value

    # Zero-padding for integers: :02, :03, :002, :02d
    pad_match = _PAD_FORMAT_PATTERN.match(spec)
    if pad_match:
        try:
            digits = pad_match.group(1)
            width = max(len(digits), int(digits))
            return format(int(float(value)), f"0{width}d")
        except ValueError:
            return value

    # Standard Python numeric format specifiers (e.g. :.1f, :.0f, :d)
    if spec.startswith(".") or spec[-1] in ("f", "F", "d", "g", "G", "e", "E"):
        try:
            num = int(value) if spec[-1] == "d" else float(value)
            return format(num, spec)
        except ValueError:
            pass

    # String truncation with optional suffix: :10..., :12…, :8
    trunc_match = _TRUNCATE_FORMAT_PATTERN.match(spec)
    if trunc_match:
        limit = int(trunc_match.group(1))
        suffix = trunc_match.group(2)
        if len(value) > limit:
            return f"{value[:limit]}{suffix}"
        return value

    return value


def _parse_non_negative_int(arg: str | None) -> int | None:
    if arg is None:
        return None
    stripped = arg.strip()
    if not stripped:
        return None
    try:
        value = int(stripped)
    except ValueError:
        return None
    return max(0, value)


def expand_track_template(template: str, track: PlaylistTrack, track_number: int,
                          track_total: int, start_seconds: float,
                          track_elapsed_seconds: float = 0.0,
                          playlist_duration_seconds: float | None = None, *,
                          time_format: str = "HH:mm",
                          title_feat_mode: str = "none",
                          title_feat_max_artists: int = DEFAULT_TITLE_FEAT_MAX_ARTISTS,
                          playlist_tracks: Sequence[PlaylistTrack] | None = None) -> str:
    """Replace track and whole-video time tokens while preserving unknown tokens."""
    video_current_seconds = max(0.0, start_seconds + track_elapsed_seconds)
    video_total_seconds = (
        max(video_current_seconds, playlist_duration_seconds)
        if playlist_duration_seconds is not None else video_current_seconds
    )
    track_remaining_seconds = max(0.0, track.duration_seconds - track_elapsed_seconds)
    video_remaining_seconds = max(0.0, video_total_seconds - video_current_seconds)
    remaining_tracks = max(0, track_total - track_number)
    remaining_minutes = ceil(video_remaining_seconds / 60.0) if video_remaining_seconds > 0.0 else 0

    next_track, next_number = _upcoming_track(playlist_tracks, track_number, 1)

    def clock(seconds: float) -> str:
        return format_timestamp(seconds, time_format=time_format)

    def fmt_title(entry: PlaylistTrack | None) -> str:
        if entry is None:
            return ""
        return format_display_title(
            entry.title, mode=title_feat_mode, max_artists=title_feat_max_artists,
        )

    values = {
        "title": fmt_title(track),
        "artist": track.artist,
        "album": track.album,
        "track": str(track_number),
        "track_padded": f"{track_number:02d}",
        "track_total": str(track_total),
        "filename": track.filename,
        "pitch": _format_pitch(getattr(track, "pitch_semitones", 0)),
        # Legacy aliases intentionally now follow the current song, which is
        # the expected meaning beside the current song's total duration.
        "current_time": clock(track_elapsed_seconds),
        "total_time": clock(track.duration_seconds),
        "remaining_time": clock(track_remaining_seconds),
        "track_current_time": clock(track_elapsed_seconds),
        "track_total_time": clock(track.duration_seconds),
        "video_current_time": clock(video_current_seconds),
        "video_total_time": clock(video_total_seconds),
        "remaining_tracks": str(remaining_tracks),
        "remaining_tracks_padded": f"{remaining_tracks:03d}",
        "remaining_minutes": str(remaining_minutes),
        "remaining_minutes_padded": f"{remaining_minutes:03d}",
        "next_title": fmt_title(next_track),
        "next_artist": next_track.artist if next_track is not None else "",
        "next_album": next_track.album if next_track is not None else "",
        "next_track": str(next_number) if next_number is not None else "",
        "next_track_padded": f"{next_number:02d}" if next_number is not None else "",
    }
    def replace_token(match: re.Match[str]) -> str:
        name = match.group(1).lower()
        arg = match.group(2)
        fmt = match.group(3)
        if name not in RESOLVED_TEXT_TOKEN_NAMES:
            return match.group(0)

        offset_arg = _parse_non_negative_int(arg)
        if name in _NEXT2_ALIASES:
            name, offset_arg = _NEXT2_ALIASES[name], 1
        if offset_arg is not None and name.startswith("next_"):
            target_track, target_number = _upcoming_track(playlist_tracks, track_number, offset_arg + 1)
            if name == "next_title":
                raw = fmt_title(target_track)
            elif name == "next_artist":
                raw = target_track.artist if target_track is not None else ""
            elif name == "next_album":
                raw = target_track.album if target_track is not None else ""
            elif name == "next_track":
                raw = str(target_number) if target_number is not None else ""
            elif name == "next_track_padded":
                raw = f"{target_number:02d}" if target_number is not None else ""
            else:
                raw = values.get(name, "")
        else:
            raw = values.get(name, "")

        return _apply_token_format(raw, fmt)

    return _TOKEN_PATTERN.sub(replace_token, template)


def resolve_cycled_text(
    template: str,
    elapsed_seconds: float,
    interval: float,
    transition: str,
    transition_duration: float,
    expander: Callable[[str], str],
) -> TextCycleState:
    """Resolve one active slide and optional transition for a cycling Text source.

    Each non-empty line in ``template`` is one slide. Lines whose referenced
    known ``%tokens%`` all expand to empty strings (for example ``%next_title%``
    on the final track) are skipped automatically so paired cycling elements
    stay synchronized.
    """
    slides: list[str] = []
    for raw_line in template.splitlines():
        if not raw_line.strip():
            continue
        known_in_line = [
            match.group(0)
            for match in _TOKEN_PATTERN.finditer(raw_line)
            if match.group(1).lower() in RESOLVED_TEXT_TOKEN_NAMES
        ]
        if known_in_line:
            if all(expander(token) == "" for token in known_in_line):
                continue
        expanded = expander(raw_line)
        if expanded.strip():
            slides.append(expanded)
    if not slides:
        return TextCycleState(text="")
    if len(slides) == 1:
        return TextCycleState(text=slides[0])

    safe_interval, safe_duration = text_cycle_timing(interval, transition, transition_duration)
    clock = max(0.0, float(elapsed_seconds))
    step = int(clock // safe_interval)
    index = step % len(slides)
    local_time = clock - step * safe_interval

    if step > 0 and local_time < safe_duration:
        previous_slide = slides[(index - 1) % len(slides)]
        progress = _ease_in_out_cubic(local_time / safe_duration)
        return TextCycleState(
            text=slides[index],
            previous_text=previous_slide,
            transition_progress=progress,
            transition_style=transition,
        )
    return TextCycleState(text=slides[index])


_PLACEHOLDER_LABELS = {
    "en": {
        "title": "Title", "artist": "Artist", "album": "Album",
        "track": "Track #", "track_padded": "01", "track_total": "Track count",
        "filename": "File name", "pitch": "Key",
        "current_time": "Elapsed", "total_time": "Duration", "remaining_time": "Remaining",
        "track_current_time": "Elapsed", "track_total_time": "Duration",
        "video_current_time": "Video elapsed", "video_total_time": "Video duration",
        "remaining_tracks": "Left", "remaining_tracks_padded": "003",
        "remaining_minutes": "Min left", "remaining_minutes_padded": "015",
        "next_title": "Next title", "next_artist": "Next artist", "next_album": "Next album",
        "next_track": "Next #", "next_track_padded": "02",
    },
    "ko": {
        "title": "제목", "artist": "아티스트", "album": "앨범",
        "track": "트랙 번호", "track_padded": "01", "track_total": "전체 곡 수",
        "filename": "파일명", "pitch": "키",
        "current_time": "현재 시간", "total_time": "전체 시간", "remaining_time": "남은 시간",
        "track_current_time": "현재 시간", "track_total_time": "전체 시간",
        "video_current_time": "영상 현재 시간", "video_total_time": "영상 전체 시간",
        "remaining_tracks": "남은 곡", "remaining_tracks_padded": "003",
        "remaining_minutes": "남은 분", "remaining_minutes_padded": "015",
        "next_title": "다음 곡 제목", "next_artist": "다음 곡 아티스트", "next_album": "다음 곡 앨범",
        "next_track": "다음 곡 번호", "next_track_padded": "02",
    },
}


def expand_placeholder_labels(template: str, korean: bool = False) -> str:
    """Show known ``%token%`` names as parenthesised labels on the editing canvas.

    Surrounding literal text is preserved: ``%title%The Album`` becomes
    ``(제목)The Album``.  Unknown tokens are left as-is.  The real values are
    substituted only in preview and export, against the actual playlist track.
    """
    labels = _PLACEHOLDER_LABELS["ko" if korean else "en"]

    def label(match: re.Match[str]) -> str:
        name = match.group(1).lower()
        if name in _NEXT2_ALIASES:
            text = labels[_NEXT2_ALIASES[name]]
            if name == "next2_track_padded":
                text = "03"
            return f"({text.replace('다음', '다다음', 1) if korean else text.replace('Next', '2nd next', 1)})"
        return f"({labels[name]})" if name in labels else match.group(0)

    return _TOKEN_PATTERN.sub(label, template)


def format_timestamp(seconds: float, *, time_format: str = "HH:mm") -> str:
    """Render a time token using the time source\'s chosen duration format.

    ``HH:mm`` is the historical default and retains automatic MM:SS / HH:MM:SS
    formatting for existing projects and ordinary text template sources.
    """
    total = max(0, int(seconds))
    if time_format == "mm:ss":
        return format_clock(total, hours=False)
    if time_format == "HH:mm:ss":
        hours, remainder = divmod(total, 3600)
        minutes, seconds = divmod(remainder, 60)
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
    return format_clock(total)
