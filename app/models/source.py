"""Data models for visual sources on the video canvas."""

from __future__ import annotations

from app.utils.visualizer_geometry import VISUALIZER_MAX_BARS, VISUALIZER_MIN_BARS
from copy import deepcopy
from dataclasses import MISSING, asdict, dataclass, field, fields, replace
from enum import Enum
from math import isfinite
from re import fullmatch
from typing import Any
from uuid import uuid4

from app.models.source_components import LyricsComponent, VideoComponent
from app.animation.keyframes import KeyframeAnimation
from app.animation.custom_motion import CustomMotion
from app.utils.title_format import (
    DEFAULT_TITLE_FEAT_MAX_ARTISTS,
    TITLE_FEAT_MAX_ARTISTS_RANGE,
    TITLE_FEAT_MODES,
)


SUBTITLE_ADVANCED_GROUPS = {
    "motion": ("subtitle_animation", "subtitle_animation_duration", "subtitle_flow_direction",
               "subtitle_motion_easing", "subtitle_motion_distance", "subtitle_stagger",
               "subtitle_stagger_order", "subtitle_zoom_amount", "subtitle_glow_strength", "subtitle_glow_radius"),
    "layout": ("subtitle_context_lines", "subtitle_next_lines", "subtitle_line_spacing", "subtitle_cue_spacing", "subtitle_anchor", "text_alignment"),
    "styles": ("subtitle_role_styles", "subtitle_previous_distance_fade", "subtitle_next_distance_fade"),
    "intro": ("subtitle_intro_enabled", "subtitle_intro_midtrack", "subtitle_intro_style", "subtitle_intro_exit",
              "subtitle_intro_gap", "subtitle_intro_period", "subtitle_intro_scale"),
}


FLASH_FIELDS = ("flash_filter", "flash_strength", "flash_glow", "flash_range",
                "flash_thickness", "flash_speed", "flash_texture")
SCREEN_EFFECT_TYPES = (
    "side_flash",
    "vignette",
    "chromatic_aberration",
    "film_grain",
    "crt_scanlines",
    "dreamy_bloom",
    "vhs_retro",
)
SCREEN_EFFECT_PARAM_FIELDS = (
    "screen_effect_intensity",
    "screen_effect_size",
    "screen_effect_softness",
    "screen_effect_speed",
)
SCREEN_EFFECT_FIELDS = ("screen_effect_type", *FLASH_FIELDS, *SCREEN_EFFECT_PARAM_FIELDS)
SCREEN_EFFECT_Z_BASE = 2_147_000_000
SCREEN_EFFECT_DEFAULTS: dict[str, tuple[int, int, int, int]] = {
    "side_flash": (50, 50, 50, 25),
    "vignette": (55, 55, 60, 0),
    "chromatic_aberration": (45, 65, 50, 25),
    "film_grain": (45, 35, 25, 50),
    "crt_scanlines": (50, 40, 25, 20),
    "dreamy_bloom": (55, 60, 45, 20),
    "vhs_retro": (45, 40, 50, 40),
}


class SourceType(str, Enum):
    """Kinds of visual source supported by the editor."""

    IMAGE = "image"
    VIDEO = "video"
    TEXT = "text"
    SHAPE = "shape"
    PROGRESS_BAR = "progress_bar"
    TIME = "time"
    ALBUM_COVER = "album_cover"
    LOGO = "logo"
    WATERMARK = "watermark"
    BACKGROUND = "background"
    AUDIO_VISUALIZER = "audio_visualizer"
    LYRICS = "lyrics"
    TRACK_LIST = "track_list"
    NOW_PLAYING = "now_playing"
    AUDIO_WAVEFORM = "audio_waveform"
    AUDIO_LEVEL_METER = "audio_level_meter"
    SCREEN_EFFECT = "screen_effect"
    PARTICLE_OVERLAY = "particle_overlay"


TEXT_SOURCE_TYPES = frozenset({
    SourceType.TEXT, SourceType.TIME, SourceType.LYRICS,
    SourceType.TRACK_LIST, SourceType.NOW_PLAYING,
})


@dataclass(slots=True)
class Shadow:
    """Drop-shadow appearance settings."""

    enabled: bool = False
    color: str = "#000000"
    blur_radius: float = 12.0
    offset_x: float = 3.0
    offset_y: float = 3.0
    opacity: float = 0.35
    personal_color_enabled: bool = False
    personal_color_brightness: float = 0.0
    personal_color_saturation: float = 0.0
    personal_color_hue_shift: float = 0.0
    personal_color_strength: float = 1.0


SUBTITLE_ANIMATIONS = ("glow", "rise", "crossfade", "slide", "zoom", "cascade", "bounce", "none")
SUBTITLE_OVERLAP_MODES = ("stack", "center", "hold_camera", "skip", "wait", "sub_line", "duet")
SUBTITLE_CUE_ENTRANCE_ANIMATIONS = (
    "fade", "slide_up", "slide_down", "slide_left", "slide_right",
    "zoom_in", "zoom_out", "pop", "blur", "wipe_right",
)
SUBTITLE_CUE_EXIT_ANIMATIONS = (
    "fade", "slide_up", "slide_down", "slide_left", "slide_right",
    "zoom_in", "zoom_out", "blur", "wipe_left",
)
TEXT_CYCLE_TRANSITIONS = ("none", "fade", "slide_up", "slide_down")
TEXT_CASES = ("none", "upper", "lower", "capitalize", "small_caps")
BACKGROUND_AMBIENT_STYLES = ("flow", "ink", "aurora", "prism", "lava")
PROGRESS_KNOBS = ("auto", "none", "circle", "bar")
LOOP_MOTIONS = ("none", "float", "breathe", "pulse", "sway", "spin", "drift", "wobble",
                "orbit", "shake", "nod", "blink")
TEMPO_SYNC_MOTIONS = frozenset({"breathe", "pulse", "sway", "spin", "nod"})
TEMPO_SYNC_BEATS = (0.25, 0.5, 1.0, 2.0, 4.0, 8.0, 16.0)
TEMPO_SYNC_OFFSET_LIMIT = 2.0
SHAPE_KINDS = ("rectangle", "circle", "triangle", "diamond", "hexagon", "star", "heart", "arch", "pill")
MUSIC_REACTIVE_EFFECTS = ("bass_scale", "bass_bounce", "bass_stretch", "bass_tilt")
MUSIC_REACTIVE_BANDS = ("bass", "mid", "treble", "full")
MUSIC_REACTIVE_CURVES = ("soft", "linear", "punchy")
MUSIC_REACTIVE_SOURCE_TYPES = frozenset({
    SourceType.BACKGROUND, SourceType.IMAGE, SourceType.TEXT, SourceType.LYRICS,
})
MASK_SHAPES = (
    "none", "circle", "pill", "arch", "diamond", "triangle", "hexagon", "star", "heart",
)

# Projects saved before the lyric transitions were reduced to two distinct
# styles used these identifiers. Map each onto its closest survivor.
_LEGACY_SUBTITLE_ANIMATIONS = {
    "apple_music": "glow",
    "blur_reveal": "glow",
    "fade": "glow",
    "spotify": "rise",
    "scroll_up": "rise",
    "scroll_down": "rise",
    "slide_up": "rise",
    "pop": "rise",
}


@dataclass(slots=True)
class Gradient:
    """Simple two-stop linear gradient definition."""

    enabled: bool = False
    start_color: str = "#7C3AED"
    end_color: str = "#06B6D4"
    angle: float = 0.0


@dataclass(slots=True)
class Source:
    """Serializable source state shared by the canvas and inspector."""

    source_type: SourceType
    name: str
    x: float = 0.0
    y: float = 0.0
    width: float = 240.0
    height: float = 100.0
    rotation: float = 0.0
    scale: float = 1.0
    opacity: float = 1.0
    border_radius: float = 0.0
    # Decorations apply to every source, independently of type-specific outlines.
    flip_horizontal: bool = False
    flip_vertical: bool = False
    frame_width: float = 0.0
    frame_color: str = "#FFFFFF"
    frame_inset: float = 0.0
    shadow: Shadow = field(default_factory=Shadow)
    blur: float = 0.0
    outline_color: str = "#FFFFFF"
    outline_width: float = 0.0
    gradient: Gradient = field(default_factory=Gradient)
    z_index: int = 0
    visible: bool = True
    locked: bool = False
    fill_color: str = "#7C3AED"
    personal_color_enabled: bool = False
    personal_color_brightness: float = 0.0
    personal_color_saturation: float = 0.0
    personal_color_hue_shift: float = 0.0
    personal_color_strength: float = 1.0
    text: str = "Text"
    shape_kind: str = "rectangle"
    progress_style: str = "rounded"
    time_format: str = "HH:mm"
    title_feat_mode: str = "none"
    title_feat_max_artists: int = DEFAULT_TITLE_FEAT_MAX_ARTISTS
    font_family: str = "Segoe UI"
    font_path: str = ""
    font_size: float = 24.0
    font_weight: int = 600
    text_alignment: str = "center"
    text_overflow: str = "wrap"
    text_cycle_enabled: bool = False
    text_cycle_interval: float = 4.0
    text_cycle_transition: str = "slide_up"
    text_cycle_transition_duration: float = 0.35
    subtitle_auto_shrink: bool = True
    subtitle_auto_wrap: bool = False
    subtitle_wrap_to_source: bool = True
    subtitle_wrap_width: float = 600.0
    text_stroke_color: str = "#000000"
    text_stroke_width: float = 0.0
    # Typography shared by every text-bearing source.
    text_letter_spacing: float = 0.0
    # Extra space between wrapped/multi-line rows of one text block.
    text_line_gap: float = 0.0
    text_italic: bool = False
    text_case: str = "none"
    # Paint the fill gradient into the glyphs instead of the box behind them.
    text_gradient: bool = False
    # Cast the shadow from the glyph shapes instead of the source box.
    text_shadow_glyph: bool = False
    content_path: str = ""
    video_paths: list[str] = field(default_factory=list)
    video_timing_mode: str = "timeline"
    video_repeat_mode: str = "once"
    video_cycle_count: int = 1
    video_cycle_unlimited: bool = False
    video_speed: float = 1.0
    video_muted: bool = True
    video_saturation: float = 1.0
    video_grayscale: bool = False
    video_random_seed: int = 17
    image_fit_mode: str = "cover"
    background_mode: str = "color"
    background_ambient: bool = False
    background_ambient_style: str = "flow"
    background_ambient_blur: float = 24.0
    background_ambient_motion: float = 1.0
    background_bass_reactive: bool = False
    background_bass_strength: float = 0.06
    # When on, an album-art background cross-fades from the previous track's
    # artwork to the new one over background_track_transition_seconds at each
    # track change instead of switching in a single frame.
    background_track_transition: bool = False
    background_track_transition_seconds: float = 0.7
    brightness: float = 0.0
    contrast: float = 0.0
    saturation: float = 0.0
    hue_shift: float = 0.0
    progress_value: float = 0.62
    progress_track_color: str = "#303842"
    progress_mode: str = "track"
    # "auto" keeps each style's own handle (only Spotify draws one).
    progress_knob: str = "auto"
    group_id: str | None = None
    visualizer_style: str = "bars"
    visualizer_bars: int = 32
    visualizer_line_width: float = 3.0
    visualizer_sensitivity: float = 1.2
    visualizer_reactivity: float = 0.22
    visualizer_noise_gate: float = 0.003
    visualizer_min_level: float = 0.0
    visualizer_max_level: float = 0.96
    visualizer_attack: float = 0.55
    visualizer_release: float = 0.16
    visualizer_smoothing: float = 0.18
    visualizer_curve: float = 0.9
    # Radial style: ring radius as a share of the circle that fits the source.
    visualizer_inner_radius: float = 0.55
    # End roundness for bar-based styles: 0.0 = square ends, 1.0 = fully rounded.
    visualizer_roundness: float = 1.0
    subtitle_fallback: str = "Lyrics are not available for this track."
    subtitle_animation: str = "glow"
    subtitle_animation_duration: float = 0.36
    subtitle_break_gap: float = 6.0
    subtitle_break_hold: float = 1.0
    subtitle_break_preview: float = 4.0
    subtitle_break_count: float = 3.0
    subtitle_break_countdown_style: str = "circle"
    subtitle_break_countdown_font_size_offset: int = 0
    subtitle_design: str = "classic"
    subtitle_font_design: str = "karaoke"
    subtitle_overlap_mode: str = "stack"
    subtitle_fade_in: float = 0.0
    subtitle_fade_out: float = 0.0
    subtitle_fade_in_animation: str = "fade"
    subtitle_fade_out_animation: str = "fade"
    subtitle_flow_direction: str = "up"
    subtitle_motion_easing: str = "auto"
    subtitle_motion_distance: float = 22.0
    subtitle_stagger: float = 0.3
    subtitle_stagger_order: str = "near_first"
    subtitle_anchor: float = 0.5
    subtitle_zoom_amount: float = 0.12
    subtitle_glow_strength: float = 0.3
    subtitle_glow_radius: float = 7.0
    subtitle_role_styles: dict[str, dict[str, object]] = field(default_factory=dict)
    subtitle_advanced_categories: list[str] = field(default_factory=list)
    subtitle_advanced_settings: dict[str, object] = field(default_factory=dict)
    subtitle_context_lines: int = 1
    subtitle_next_lines: int = 1
    subtitle_line_spacing: float = 14.0
    # Resolve omitted legacy values once, then keep cue and inner gaps independent.
    subtitle_cue_spacing: float | None = None
    subtitle_previous_opacity: float = 0.34
    subtitle_previous_blur: float = 1.5
    subtitle_previous_distance_fade: float = 1.0
    subtitle_next_distance_fade: float = 1.0
    subtitle_intro_enabled: bool = True
    subtitle_intro_midtrack: bool = False
    subtitle_intro_style: str = "dots"
    subtitle_intro_exit: str = "shrink"
    subtitle_intro_gap: float = 5.0
    subtitle_intro_period: float = 3.0
    subtitle_intro_scale: float = 1.0
    subtitle_current_line: int = -1
    subtitle_current_line_count: int = 1
    subtitle_scroll_offset: float = 0.0
    subtitle_timing_offset: float = 0.0
    # Size of the current lyric row relative to the context rows.
    subtitle_current_scale: float = 1.08
    subtitle_accent_enabled: bool = False
    subtitle_karaoke_enabled: bool = False
    subtitle_karaoke_offset: float = 0.0
    subtitle_accent_color: str = "#FFE08A"
    subtitle_karaoke_pending_mode: str = "dim"
    subtitle_karaoke_pending_color: str = "#FFFFFF"
    subtitle_karaoke_pending_brightness: float = 0.35
    subtitle_karaoke_lines: list[int] = field(default_factory=list)
    subtitle_karaoke_glow_enabled: bool = False
    subtitle_karaoke_glow_strength: float = 0.8
    subtitle_karaoke_glow_fade_in: float = 0.10
    subtitle_karaoke_glow_fade_out: float = 0.32
    subtitle_karaoke_edge_blur: float = 15.0
    # Saved names retained when timed glyph blur became a glow.
    subtitle_karaoke_blur_mode: str = "none"
    subtitle_karaoke_blur_unit: str = "character"
    subtitle_karaoke_blur_radius: float = 4.0
    subtitle_karaoke_blur_min_duration: float = 0.25
    subtitle_karaoke_lift: float = 0.0
    subtitle_karaoke_lift_unit: str = "character"
    # Optional overrides by physical line position inside each multi-line cue.
    # Empty entries inherit the source's shared typography.
    subtitle_line_styles: list[dict[str, object]] = field(default_factory=list)
    # Generated translations have their own style, unrelated to physical line overrides.
    subtitle_translation_enabled: bool = True
    subtitle_translation_style: dict[str, object] = field(default_factory=lambda: {
        "color": "#B8C4D4", "font_size_offset": -4.0, "font_weight": 400,
    })
    track_list_count: int = 5
    track_list_style: str = "compact"
    track_list_window: str = "centered"
    track_list_show_number: bool = True
    track_list_show_artist: bool = True
    track_list_show_album: bool = False
    track_list_marker: str = "play"
    track_list_row_spacing: float = 6.0
    track_list_item_padding: float = 10.0
    track_list_current_color: str = "#FFFFFF"
    track_list_inactive_color: str = "#94A3B8"
    track_list_current_background: str = "#1685D1"
    track_list_inactive_opacity: float = 0.62
    track_list_current_scale: float = 1.05
    track_list_show_dividers: bool = False
    track_list_current_row: int = -1
    now_playing_style: str = "card"
    now_playing_duration_mode: str = "fixed"
    now_playing_duration: float = 3.0
    now_playing_min_duration: float = 0.0
    now_playing_max_duration: float = 8.0
    now_playing_lyric_lead: float = 2.0
    now_playing_exit_animation: str = "fade"
    now_playing_exit_duration: float = 0.35
    # Small heading above the title; supports %token% expansion, empty hides it.
    now_playing_label: str = "NOW PLAYING"
    now_playing_align: str = "left"
    now_playing_show_cover: bool = False
    now_playing_padding: float = 20.0
    now_playing_line_gap: float = 6.0
    now_playing_label_scale: float = 0.50
    now_playing_subtitle_scale: float = 0.68
    now_playing_label_tracking: float = 1.6
    now_playing_label_color: str = ""
    now_playing_subtitle_color: str = ""
    now_playing_accent_color: str = ""
    now_playing_title_wrap: bool = True
    now_playing_show_track_number: bool = True
    now_playing_show_pitch: bool = True
    album_frame_style: str = "rounded"
    # "cd" frame: disc revolutions per minute while the track plays.
    album_disc_rpm: float = 15.0
    album_disc_clockwise: bool = True
    # Text printed around the disc; supports the %title%/%artist%/... tokens.
    album_disc_label: str = "%title% · %artist%"
    album_disc_label_color: str = "#262B30"
    album_disc_ring_color: str = "#F3F4F2"
    # "artwork": the cover printed on the disc; "silver": a bare data side.
    album_disc_surface: str = "artwork"
    # Disc radius as a fraction of the cover side, and the cut-out's angle.
    album_disc_size: float = 0.405
    album_disc_opening: float = 124.0
    album_disc_sleeve_color: str = "#DCC6A0"
    waveform_style: str = "line"
    level_meter_mode: str = "stereo"
    level_meter_style: str = "gradient"
    level_meter_orientation: str = "vertical"
    level_meter_sensitivity: float = 1.2
    level_meter_attack: float = 0.65
    level_meter_release: float = 0.18
    level_meter_min_level: float = 0.0
    level_meter_max_level: float = 1.0
    level_meter_segments: int = 16
    level_meter_gap: float = 4.0
    level_meter_show_peak: bool = True
    level_meter_peak_hold: float = 0.35
    level_meter_peak_decay: float = 0.7
    level_meter_track_color: str = "#263244"
    level_meter_low_color: str = "#22C55E"
    level_meter_mid_color: str = "#FACC15"
    level_meter_high_color: str = "#EF4444"
    screen_effect_type: str = "side_flash"
    flash_filter: int = 75
    flash_strength: int = 50
    flash_glow: int = 50
    flash_range: int = 76
    flash_thickness: int = 20
    flash_speed: int = 33
    flash_texture: int = 70
    screen_effect_intensity: int = 50
    screen_effect_size: int = 50
    screen_effect_softness: int = 50
    screen_effect_speed: int = 25
    particle_style: str = "dust"
    particle_density: int = 42
    particle_speed: float = 1.0
    particle_min_size: float = 1.0
    particle_max_size: float = 4.0
    particle_opacity: float = 0.62
    particle_direction: float = -90.0
    particle_drift: float = 0.25
    particle_twinkle: float = 0.25
    particle_glow: float = 0.2
    particle_secondary_color: str = "#7DD3FC"
    particle_seed: int = 17
    animation_in: str = "none"
    animation_out: str = "none"
    # Kept for loading projects and presets created before entrance/exit timing
    # was split. New code should use the two phase-specific values below.
    animation_duration: float = 0.45
    animation_in_duration: float = 0.45
    animation_out_duration: float = 0.45
    # Crossfade/AutoMix: the Canvas changes track in the middle of each audio
    # overlap, where animation_in/out play. True stretches them over the mix:
    # the exit over the overlap's first half, the entrance over its second.
    animation_fit_mix: bool = False
    # Idle motion repeated for as long as the source is shown.
    loop_motion: str = "none"
    loop_motion_period: float = 4.0
    loop_motion_amount: float = 1.0
    loop_tempo_sync: bool = False
    loop_tempo_beats: float = 1.0
    loop_tempo_offset: float = 0.0
    music_reactive_enabled: bool = False
    music_reactive_effect: str = "bass_scale"
    music_reactive_strength: float = 0.25
    music_reactive_attack: float = 0.06
    music_reactive_release: float = 0.4
    music_reactive_band: str = "bass"
    music_reactive_sensitivity: float = 1.0
    music_reactive_threshold: float = 0.0
    music_reactive_curve: str = "linear"
    music_reactive_offset: float = 0.0
    # Cut the whole source to a shape (see app.utils.mask_shapes).
    mask_shape: str = "none"
    timeline_start: float = 0.0
    timeline_duration: float = 0.0
    id: str = field(default_factory=lambda: str(uuid4()))
    keyframes: KeyframeAnimation = field(default_factory=KeyframeAnimation)
    custom_intro_keyframes: CustomMotion | None = None
    custom_outro_keyframes: CustomMotion | None = None

    def __post_init__(self) -> None:
        """Honor the former single-duration constructor argument."""
        if self.is_screen_effect:
            self.x = self.y = self.rotation = 0.0
            self.scale = 1.0
            self.group_id = None
            if self.z_index < SCREEN_EFFECT_Z_BASE:
                self.z_index = SCREEN_EFFECT_Z_BASE
        if self.subtitle_cue_spacing is None:
            self.subtitle_cue_spacing = self.subtitle_line_spacing
        advanced = self.subtitle_advanced_settings
        if isinstance(advanced, dict) and "subtitle_line_spacing" in advanced and "subtitle_cue_spacing" not in advanced:
            self.subtitle_advanced_settings = {**advanced, "subtitle_cue_spacing": advanced["subtitle_line_spacing"]}
        if (
            self.animation_duration != 0.45
            and self.animation_in_duration == 0.45
            and self.animation_out_duration == 0.45
            and self.animation_in != "custom" and self.animation_out != "custom"
            and self.custom_intro_keyframes is None and self.custom_outro_keyframes is None
        ):
            self.animation_in_duration = self.animation_duration
            self.animation_out_duration = self.animation_duration
        if self.source_type is SourceType.ALBUM_COVER:
            # Cover art is rendered through square frame styles. Normalize old
            # or externally generated rectangular values at the model boundary
            # so Canvas, Inspector, Preview, and export all agree.
            self.height = self.width

    @property
    def is_screen_effect(self) -> bool:
        return self.source_type is SourceType.SCREEN_EFFECT

    def to_dict(self) -> dict[str, Any]:
        """Convert the model to JSON-compatible data."""
        result = asdict(self)
        if not self.is_screen_effect:
            for key in SCREEN_EFFECT_FIELDS:
                result.pop(key)
        if self.keyframes == KeyframeAnimation():
            result.pop("keyframes")
        for name in ("custom_intro_keyframes", "custom_outro_keyframes"):
            if getattr(self, name) is None:
                result.pop(name, None)
        result["source_type"] = self.source_type.value
        # Older project versions only understand one duration. The
        # longer phase is the least surprising compatibility fallback.
        result["animation_duration"] = max(
            self.animation_in_duration, self.animation_out_duration,
        )
        return result

    @property
    def uses_personal_color(self) -> bool:
        return self.personal_color_enabled or (self.shadow.enabled and self.shadow.personal_color_enabled)

    @property
    def personal_color_fields(self) -> tuple[str, ...]:
        """Primary channels controlled by the source-wide artwork color policy."""
        if self.source_type in {SourceType.TEXT, SourceType.TIME, SourceType.LYRICS}:
            return ("outline_color",)
        if self.source_type is SourceType.TRACK_LIST:
            return ("track_list_current_color",)
        if self.source_type is SourceType.AUDIO_LEVEL_METER:
            return ("level_meter_low_color", "level_meter_mid_color", "level_meter_high_color")
        if self.source_type is SourceType.PARTICLE_OVERLAY:
            return ("fill_color", "particle_secondary_color")
        return ("fill_color",)

    @property
    def uses_karaoke_palette(self) -> bool:
        return self.subtitle_design == "karaoke" and self.subtitle_font_design == "karaoke"

    @property
    def uses_character_karaoke_glow(self) -> bool:
        return self.subtitle_karaoke_enabled and self.subtitle_karaoke_glow_enabled and self.subtitle_karaoke_glow_strength > 0

    @property
    def uses_timed_karaoke_glow(self) -> bool:
        return self.subtitle_karaoke_enabled and self.subtitle_karaoke_blur_mode != "none" and self.subtitle_karaoke_blur_radius > 0

    @property
    def uses_karaoke_character_effects(self) -> bool:
        return self.source_type is SourceType.LYRICS and self.subtitle_karaoke_enabled and (
            self.uses_character_karaoke_glow
            or self.subtitle_karaoke_edge_blur > 0 or self.subtitle_karaoke_lift > 0
            or self.uses_timed_karaoke_glow
        )

    @property
    def supports_tempo_sync(self) -> bool:
        return self.loop_motion in TEMPO_SYNC_MOTIONS and self.source_type not in {
            SourceType.VIDEO, SourceType.AUDIO_VISUALIZER, SourceType.AUDIO_WAVEFORM,
            SourceType.AUDIO_LEVEL_METER, SourceType.PARTICLE_OVERLAY,
        }

    @property
    def uses_tempo_sync(self) -> bool:
        return self.loop_tempo_sync and self.supports_tempo_sync

    @property
    def spins_disc(self) -> bool:
        """An album cover whose "cd" frame turns a disc with the track clock."""
        return (self.source_type is SourceType.ALBUM_COVER
                and self.album_frame_style == "cd" and self.album_disc_rpm > 0.0)

    @property
    def uses_music_reaction(self) -> bool:
        return (
            self.source_type in MUSIC_REACTIVE_SOURCE_TYPES
            and self.music_reactive_enabled
            and self.music_reactive_strength > 0
        )

    @property
    def uses_bass_reaction(self) -> bool:
        return (
            (self.source_type is SourceType.BACKGROUND and self.background_bass_reactive)
            or self.uses_music_reaction
        )

    @property
    def music_reaction_profile(self) -> tuple:
        return (self.music_reactive_band, self.music_reactive_attack,
                self.music_reactive_release, self.music_reactive_sensitivity,
                self.music_reactive_threshold, self.music_reactive_curve)

    @property
    def uses_lyric_fades(self) -> bool:
        return self.subtitle_animation == "none" and (
            self.subtitle_fade_in > 0 or self.subtitle_fade_out > 0
        )

    def resolved_lyrics(self) -> Source:
        """Resolve active overrides without changing the saved basic settings."""
        if self.source_type is not SourceType.LYRICS or not self.subtitle_advanced_categories:
            return self
        keys = {key for category in self.subtitle_advanced_categories for key in SUBTITLE_ADVANCED_GROUPS[category]}
        values = {key: deepcopy(value) for key, value in self.subtitle_advanced_settings.items() if key in keys}
        if "styles" in self.subtitle_advanced_categories:
            # Keep old projects readable without letting former role typography
            # override basic text or per-line styles.
            values["subtitle_role_styles"] = {
                role: {key: value for key, value in style.items() if key in {"scale", "opacity", "blur"}}
                for role, style in values.get("subtitle_role_styles", self.subtitle_role_styles).items()
            }
        return replace(self, **values, subtitle_advanced_categories=[])

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Source":
        """Restore a source from JSON-compatible data."""
        if not isinstance(data, dict):
            raise ValueError("Project sources must be objects.")
        source_data = data.copy()
        source_data["keyframes"] = KeyframeAnimation.from_dict(source_data.get("keyframes"))
        for name, entering in (("custom_intro_keyframes", True), ("custom_outro_keyframes", False)):
            if source_data.get(name) is not None:
                source_data[name] = CustomMotion.from_dict(source_data[name], entering)
        # Retired model selector: keep projects saved with either choice readable.
        source_data.pop("subtitle_karaoke_analysis_model", None)
        # Retired manual karaoke tempo: track analysis BPM is now used automatically.
        source_data.pop("subtitle_break_bpm", None)
        source_data["source_type"] = SourceType(source_data["source_type"])
        if "subtitle_advanced_enabled" in source_data:
            # The former master switch gated the category switches. Preserve
            # that effective state while retaining saved advanced drafts.
            legacy_advanced_enabled = source_data.pop("subtitle_advanced_enabled")
            if not isinstance(legacy_advanced_enabled, bool):
                raise ValueError("Invalid legacy subtitle advanced mode.")
            if legacy_advanced_enabled:
                source_data.setdefault("subtitle_advanced_categories", list(SUBTITLE_ADVANCED_GROUPS))
            else:
                source_data["subtitle_advanced_categories"] = []
        # ``subtitle_style`` was a small preset selector that overrode the
        # actual text colour while previewing/exporting lyrics.  Keep old
        # projects visually stable by migrating its effective colour into the
        # same colour property used by normal text, then discard the obsolete
        # key before constructing the current model.
        legacy_subtitle_style = source_data.pop("subtitle_style", None)
        if source_data["source_type"] is SourceType.LYRICS:
            legacy_subtitle_colors = {
                "karaoke": "#FFE08A",
                "minimal": "#FFFFFF",
                "neon": "#72E8FF",
            }
            if legacy_subtitle_style in legacy_subtitle_colors:
                source_data["outline_color"] = legacy_subtitle_colors[
                    legacy_subtitle_style
                ]
        source_data["subtitle_animation"] = _LEGACY_SUBTITLE_ANIMATIONS.get(
            source_data.get("subtitle_animation"),
            source_data.get("subtitle_animation", "glow"),
        )
        if source_data["subtitle_animation"] not in SUBTITLE_ANIMATIONS:
            source_data["subtitle_animation"] = "glow"
        if source_data.get("subtitle_fade_in_animation", "fade") not in SUBTITLE_CUE_ENTRANCE_ANIMATIONS:
            source_data["subtitle_fade_in_animation"] = "fade"
        if source_data.get("subtitle_fade_out_animation", "fade") not in SUBTITLE_CUE_EXIT_ANIMATIONS:
            source_data["subtitle_fade_out_animation"] = "fade"
        legacy_animation_duration = source_data.get("animation_duration", 0.45)
        source_data.setdefault("animation_in_duration", legacy_animation_duration)
        source_data.setdefault("animation_out_duration", legacy_animation_duration)
        # A short-lived build had separate mix-handover styles; they now reuse
        # animation_in/out, so drop them instead of failing to load.
        for legacy_key in ("mix_animation_in", "mix_animation_out", "mix_animation_duration"):
            source_data.pop(legacy_key, None)
        source_data["shadow"] = Shadow(**source_data.get("shadow", {}))
        source_data["gradient"] = Gradient(**source_data.get("gradient", {}))
        source = cls(**source_data)
        if not isinstance(source.id, str) or not source.id.strip():
            raise ValueError("Every project source must have a non-empty string ID.")
        if not isinstance(source.name, str) or not source.name.strip():
            raise ValueError("Every project source must have a non-empty name.")
        for model_field in fields(cls):
            default = model_field.default
            if default is MISSING or isinstance(default, bool):
                continue
            value = getattr(source, model_field.name)
            if isinstance(default, (int, float)):
                if (not isinstance(value, (int, float)) or isinstance(value, bool)
                        or not isfinite(float(value))):
                    raise ValueError(
                        f"Source '{source.name}' has an invalid numeric value for "
                        f"'{model_field.name}'."
                    )
        if not 0.0 <= source.opacity <= 1.0:
            raise ValueError(f"Source '{source.name}' opacity must be between 0 and 1.")
        for name in ("flip_horizontal", "flip_vertical"):
            if not isinstance(getattr(source, name), bool):
                raise ValueError(f"Source '{source.name}' has an invalid {name}.")
        if (not isinstance(source.frame_color, str)
                or fullmatch(r"#[0-9A-Fa-f]{6}(?:[0-9A-Fa-f]{2})?", source.frame_color) is None):
            raise ValueError(f"Source '{source.name}' has an invalid frame color.")
        if not isinstance(source.music_reactive_enabled, bool):
            raise ValueError("Music reaction flag must be true or false.")
        if not isinstance(source.loop_tempo_sync, bool):
            raise ValueError("Tempo sync flag must be true or false.")
        if source.loop_tempo_beats not in TEMPO_SYNC_BEATS:
            raise ValueError("Invalid tempo sync beats per cycle.")
        personal_color_ranges = {
            "personal_color_brightness": (-100.0, 100.0),
            "personal_color_saturation": (-100.0, 100.0),
            "personal_color_hue_shift": (-180.0, 180.0),
            "personal_color_strength": (0.0, 1.0),
        }
        for policy in (source, source.shadow):
            if not isinstance(policy.personal_color_enabled, bool):
                raise ValueError(f"Source '{source.name}' personal color flag must be true or false.")
            for name, (minimum, maximum) in personal_color_ranges.items():
                value = getattr(policy, name)
                if (isinstance(value, bool) or not isinstance(value, (int, float))
                        or not minimum <= value <= maximum):
                    raise ValueError(
                        f"Source '{source.name}' value for '{name}' must be between "
                        f"{minimum:g} and {maximum:g}."
                    )
        if source.width <= 0 or source.height <= 0 or source.scale <= 0:
            raise ValueError(f"Source '{source.name}' dimensions and scale must be positive.")
        if source.width > 100_000 or source.height > 100_000 or source.scale > 100:
            raise ValueError(f"Source '{source.name}' dimensions are unexpectedly large.")
        if source.timeline_start < 0 or source.timeline_duration < 0:
            raise ValueError(f"Source '{source.name}' timeline values cannot be negative.")
        # Flat legacy documents retain inactive video fields for round trips.
        VideoComponent.from_source(source).validate(source.name)
        LyricsComponent.validate_styles(source.subtitle_line_styles, source.subtitle_role_styles, source.name)
        if not isinstance(source.subtitle_translation_enabled, bool):
            raise ValueError("Invalid translation visibility.")
        if not isinstance(source.subtitle_translation_style, dict):
            raise ValueError("Invalid translation style.")
        translation_style = dict(source.subtitle_translation_style)
        family = translation_style.pop("font_family", "")
        if not isinstance(family, str) or len(family) > 256:
            raise ValueError("Invalid translation font family.")
        LyricsComponent.validate_styles([translation_style], {}, source.name)
        if not 0.0 <= float(source.text_stroke_width) <= 12.0:
            raise ValueError(
                f"Source '{source.name}' text stroke width must be between 0 and 12."
            )
        for name, allowed in (
            ("text_case", TEXT_CASES), ("text_cycle_transition", TEXT_CYCLE_TRANSITIONS),
            ("progress_knob", PROGRESS_KNOBS),
            ("background_ambient_style", BACKGROUND_AMBIENT_STYLES),
            ("title_feat_mode", TITLE_FEAT_MODES),
            ("loop_motion", LOOP_MOTIONS), ("mask_shape", MASK_SHAPES),
            ("music_reactive_effect", MUSIC_REACTIVE_EFFECTS),
            ("music_reactive_band", MUSIC_REACTIVE_BANDS),
            ("music_reactive_curve", MUSIC_REACTIVE_CURVES),
            ("now_playing_align", ("left", "center", "right")),
            ("now_playing_duration_mode", ("fixed", "before_lyrics")),
            ("album_disc_surface", ("artwork", "silver")),
            ("subtitle_flow_direction", ("up", "down", "left", "right")),
            ("subtitle_design", ("classic", "karaoke")),
            ("subtitle_break_countdown_style", ("circle", "dots", "pill", "ring", "text")),
            ("subtitle_font_design", ("karaoke", "classic")),
            ("subtitle_overlap_mode", SUBTITLE_OVERLAP_MODES),
            ("subtitle_motion_easing", ("auto", "linear", "ease_in", "ease_out", "smooth")),
            ("subtitle_stagger_order", ("near_first", "far_first")),
            ("subtitle_intro_style", ("dots", "breathing", "wave", "bars", "ring", "orbit", "ripple", "comet")),
            ("subtitle_intro_exit", ("shrink", "fade", "drift", "spread", "wipe")),
            ("subtitle_karaoke_pending_mode", ("custom", "dim")),
            ("subtitle_karaoke_lift_unit", ("character", "word")),
            ("subtitle_karaoke_blur_unit", ("character", "word")),
            ("subtitle_karaoke_blur_mode", ("none", "long", "filling", "continuous")),
        ):
            if getattr(source, name) not in allowed:
                raise ValueError(f"Source '{source.name}' has an invalid {name}.")
        if not isinstance(source.album_disc_label, str) or not isinstance(source.album_disc_clockwise, bool):
            raise ValueError(f"Source '{source.name}' has an invalid CD label or direction.")
        for flag in (
            "now_playing_show_cover",
            "now_playing_title_wrap",
            "now_playing_show_track_number",
            "now_playing_show_pitch",
        ):
            if not isinstance(getattr(source, flag), bool):
                raise ValueError(f"Source '{source.name}' has an invalid {flag}.")
        for name, (minimum, maximum) in (
            ("now_playing_min_duration", (0.0, 30.0)),
            ("now_playing_max_duration", (0.5, 60.0)),
            ("now_playing_lyric_lead", (0.0, 15.0)),
            ("now_playing_padding", (0.0, 80.0)),
            ("now_playing_line_gap", (0.0, 48.0)),
            ("now_playing_label_scale", (0.2, 2.0)),
            ("now_playing_subtitle_scale", (0.2, 2.0)),
            ("now_playing_label_tracking", (-4.0, 20.0)),
        ):
            value = float(getattr(source, name))
            if not minimum <= value <= maximum:
                raise ValueError(
                    f"Source '{source.name}' value for '{name}' must be between "
                    f"{minimum:g} and {maximum:g}."
                )
        for color_field in (
            "now_playing_label_color",
            "now_playing_subtitle_color",
            "now_playing_accent_color",
        ):
            color_value = getattr(source, color_field)
            if color_value and (
                not isinstance(color_value, str)
                or fullmatch(r"#[0-9A-Fa-f]{6}(?:[0-9A-Fa-f]{2})?", color_value) is None
            ):
                raise ValueError(f"Source '{source.name}' has an invalid {color_field}.")
        for name in ("album_disc_label_color", "album_disc_ring_color", "album_disc_sleeve_color"):
            value = getattr(source, name)
            if not isinstance(value, str) or fullmatch(r"#[0-9A-Fa-f]{6}(?:[0-9A-Fa-f]{2})?", value) is None:
                raise ValueError(f"Source '{source.name}' has an invalid {name}.")
        if not isinstance(source.now_playing_label, str):
            raise ValueError(f"Source '{source.name}' has an invalid now-playing label.")
        if (not isinstance(source.subtitle_karaoke_pending_color, str)
                or fullmatch(r"#[0-9A-Fa-f]{6}(?:[0-9A-Fa-f]{2})?", source.subtitle_karaoke_pending_color) is None):
            raise ValueError(f"Source '{source.name}' has an invalid pending lyric color.")
        if (not isinstance(source.subtitle_karaoke_lines, list)
                or any(not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < 12
                       for index in source.subtitle_karaoke_lines)):
            raise ValueError(f"Source '{source.name}' has invalid karaoke line positions.")
        for name in ("subtitle_intro_enabled", "subtitle_intro_midtrack", "subtitle_karaoke_enabled",
                     "subtitle_karaoke_glow_enabled",
                     "subtitle_auto_shrink", "subtitle_auto_wrap", "subtitle_wrap_to_source",
                     "text_cycle_enabled"):
            if not isinstance(getattr(source, name), bool):
                raise ValueError(f"Source '{source.name}' has an invalid {name}.")
        if (not isinstance(source.subtitle_cue_spacing, (int, float)) or isinstance(source.subtitle_cue_spacing, bool)
                or not isfinite(float(source.subtitle_cue_spacing)) or not 0 <= source.subtitle_cue_spacing <= 120):
            raise ValueError(f"Source '{source.name}' has invalid lyric cue spacing (0–120 px).")
        for name, (minimum, maximum) in {
            "frame_width": (0.0, 80.0),
            "frame_inset": (0.0, 200.0),
            "text_letter_spacing": (-10.0, 60.0),
            "text_line_gap": (-40.0, 200.0),
            "text_cycle_interval": (0.5, 120.0),
            "text_cycle_transition_duration": (0.05, 2.0),
            "subtitle_current_scale": (1.0, 2.0),
            "subtitle_line_spacing": (0.0, 120.0),
            "subtitle_wrap_width": (16.0, 100_000.0),
            "subtitle_karaoke_pending_brightness": (0.0, 1.0),
            "subtitle_break_gap": (0.0, 120.0),
            "subtitle_break_hold": (0.0, 30.0),
            "subtitle_break_preview": (0.0, 32.0),
            "subtitle_break_count": (0.0, 12.0),
            "subtitle_break_countdown_font_size_offset": (-40, 80),
            "subtitle_karaoke_offset": (-5.0, 5.0),
            "subtitle_karaoke_glow_strength": (0.0, 1.0),
            "subtitle_karaoke_glow_fade_in": (0.0, 3.0),
            "subtitle_karaoke_glow_fade_out": (0.0, 3.0),
            "subtitle_karaoke_edge_blur": (0.0, 50.0),
            "subtitle_karaoke_blur_radius": (0.0, 12.0),
            "subtitle_karaoke_blur_min_duration": (0.05, 3.0),
            "subtitle_karaoke_lift": (0.0, 16.0),
            "subtitle_animation_duration": (0.05, 3.0),
            "subtitle_fade_in": (0.0, 3.0),
            "subtitle_fade_out": (0.0, 3.0),
            "subtitle_motion_distance": (0.0, 200.0),
            "subtitle_stagger": (0.0, 0.8),
            "subtitle_anchor": (0.0, 1.0),
            "subtitle_zoom_amount": (0.0, 0.5),
            "subtitle_glow_strength": (0.0, 1.0),
            "subtitle_glow_radius": (0.0, 30.0),
            "subtitle_previous_distance_fade": (0.0, 1.0),
            "subtitle_next_distance_fade": (0.0, 1.0),
            "subtitle_intro_gap": (2.0, 30.0),
            "subtitle_intro_period": (1.0, 10.0),
            "subtitle_intro_scale": (0.25, 3.0),
            "visualizer_inner_radius": (0.1, 0.95),
            "visualizer_roundness": (0.0, 1.0),
            "background_ambient_blur": (0.0, 80.0),
            "background_ambient_motion": (0.0, 3.0),
            "saturation": (-100.0, 100.0),
            "hue_shift": (-180.0, 180.0),
            "album_disc_rpm": (0.0, 120.0),
            "album_disc_size": (0.25, 0.5),
            "album_disc_opening": (40.0, 180.0),
            "background_bass_strength": (0.0, 0.2),
            "loop_motion_period": (0.2, 60.0),
            "loop_motion_amount": (0.0, 5.0),
            "loop_tempo_offset": (-TEMPO_SYNC_OFFSET_LIMIT, TEMPO_SYNC_OFFSET_LIMIT),
            "music_reactive_strength": (0.0, 1.0),
            "music_reactive_attack": (0.0, 3.0),
            "music_reactive_release": (0.0, 5.0),
            "music_reactive_sensitivity": (0.0, 4.0),
            "music_reactive_threshold": (0.0, 0.95),
            "music_reactive_offset": (-2.0, 2.0),
        }.items():
            if not minimum <= float(getattr(source, name)) <= maximum:
                raise ValueError(
                    f"Source '{source.name}' value for '{name}' must be between "
                    f"{minimum:g} and {maximum:g}."
                )
        if source.screen_effect_type not in SCREEN_EFFECT_TYPES:
            raise ValueError(
                f"Source '{source.name}' has an unsupported screen effect type: "
                f"{source.screen_effect_type!r}."
            )
        bounded_integers = {
            **dict.fromkeys(FLASH_FIELDS, (0, 100)),
            **dict.fromkeys(SCREEN_EFFECT_PARAM_FIELDS, (0, 100)),
            "visualizer_bars": (VISUALIZER_MIN_BARS, VISUALIZER_MAX_BARS),
            # -1 means that lyric context is derived from source height. Track
            # lists use 0 because zero was never a valid visible-track count.
            "subtitle_context_lines": (-1, 6),
            "subtitle_next_lines": (-1, 6),
            "track_list_count": (0, 15),
            "title_feat_max_artists": TITLE_FEAT_MAX_ARTISTS_RANGE,
            "level_meter_segments": (3, 64),
            "particle_density": (4, 500),
            "particle_seed": (0, 999_999),
        }
        for name, (minimum, maximum) in bounded_integers.items():
            value = getattr(source, name)
            if not isinstance(value, int) or isinstance(value, bool) or not minimum <= value <= maximum:
                raise ValueError(
                    f"Source '{source.name}' value for '{name}' must be between "
                    f"{minimum} and {maximum}."
                )
        if source.group_id is not None and not isinstance(source.group_id, str):
            raise ValueError(f"Source '{source.name}' has an invalid group ID.")
        if "subtitle_advanced_categories" not in source_data and source.subtitle_role_styles:
            # Older role overrides were already advanced settings. Keep their
            # appearance and expose their ownership instead of silently hiding
            # why the basic style controls do not affect those roles.
            source.subtitle_advanced_categories = ["styles"]
            source.subtitle_advanced_settings = {
                "subtitle_role_styles": deepcopy(source.subtitle_role_styles),
                "subtitle_previous_distance_fade": source.subtitle_previous_distance_fade,
                "subtitle_next_distance_fade": source.subtitle_next_distance_fade,
            }
            source.subtitle_role_styles = {}
        categories = source.subtitle_advanced_categories
        if (not isinstance(categories, list) or not all(isinstance(key, str) and key in SUBTITLE_ADVANCED_GROUPS for key in categories)
                or len(set(categories)) != len(categories)):
            raise ValueError("Invalid subtitle advanced categories.")
        values = source.subtitle_advanced_settings
        allowed = {key for keys in SUBTITLE_ADVANCED_GROUPS.values() for key in keys}
        if not isinstance(values, dict) or not set(values) <= allowed:
            raise ValueError("Invalid subtitle advanced settings.")
        if values:
            if "subtitle_animation" in values and values["subtitle_animation"] not in SUBTITLE_ANIMATIONS:
                raise ValueError("Invalid advanced subtitle effect.")
            if "text_alignment" in values and values["text_alignment"] not in {"left", "center", "right"}:
                raise ValueError("Invalid advanced subtitle alignment.")
            # Reuse the same validation for basic and advanced values, including
            # inactive drafts, so an invalid saved override cannot surface later.
            cls.from_dict(source.to_dict() | values | {"subtitle_advanced_settings": {},
                          "subtitle_advanced_categories": []})
        return source
