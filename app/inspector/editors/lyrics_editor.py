"""Inspector section for SourceType.LYRICS.

``edit`` decides which fields a lyrics source shows (split out of
SourceInspector._update_legacy_source_specific_fields). ``LyricsSection``
owns the lyrics-only fields themselves -- the ``Source.subtitle_*``
properties -- end to end (see FieldSection).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from PySide6.QtCore import QRegularExpression
from PySide6.QtGui import QRegularExpressionValidator
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDoubleSpinBox, QLineEdit, QPushButton, QSpinBox, QWidget,
)

from app.inspector.editors.base import FieldSection, MotionSection, editing, show_fields
from app.models.source import Source
from app.animation.lyrics import (
    LYRIC_CUE_ENTRANCE_LABELS, LYRIC_CUE_EXIT_LABELS, LYRIC_EFFECT_LABELS,
    LYRIC_OVERLAP_MODE_LABELS,
)
from app.widgets.visual_preset_combo import VisualPresetComboBox

if TYPE_CHECKING:
    from app.inspector.source_inspector import SourceInspector


class LyricsSection(FieldSection):
    """The lyrics-only Inspector fields (``Source.subtitle_*``)."""

    FAMILY = ("가사", "lyrics")
    MOTION_KEYS = ("subtitle_animation", "subtitle_animation_duration")
    OVERLAP_KEYS = ("subtitle_overlap_mode",)
    FADE_DURATION_KEYS = ("subtitle_fade_in", "subtitle_fade_out")
    FADE_KEYS = (
        "subtitle_fade_in_animation", "subtitle_fade_in",
        "subtitle_fade_out_animation", "subtitle_fade_out",
    )
    TRANSITION_KEYS = MOTION_KEYS + OVERLAP_KEYS + FADE_KEYS
    ADVANCED_BASIC_FIELDS = {
        "motion": MOTION_KEYS,
        "layout": ("subtitle_context_lines", "subtitle_next_lines", "subtitle_line_spacing", "subtitle_cue_spacing", "text_alignment"),
        "styles": ("subtitle_previous_opacity", "subtitle_current_scale"),
        "intro": (),
    }
    KARAOKE_DESIGN_DISABLED_FIELDS = (
        "subtitle_context_lines",
        "subtitle_next_lines",
        "subtitle_line_spacing",
        "subtitle_cue_spacing",
        "subtitle_auto_shrink",
        "subtitle_auto_wrap",
        "subtitle_wrap_to_source",
        "subtitle_wrap_width",
        "text_alignment",
        "text_line_gap",
        "subtitle_animation",
        "subtitle_animation_duration",
        "subtitle_overlap_mode",
        "subtitle_fade_in_animation",
        "subtitle_fade_in",
        "subtitle_fade_out_animation",
        "subtitle_fade_out",
    )
    KARAOKE_FONT_DISABLED_FIELDS = (
        "font_weight",
        "text_color",
        "text_stroke_width",
        "text_stroke_color",
        "text_italic",
        "text_gradient",
        "subtitle_current_scale",
        "subtitle_previous_opacity",
        "subtitle_accent_enabled",
        "subtitle_accent_color",
        "subtitle_karaoke_pending_mode",
        "subtitle_karaoke_pending_color",
        "subtitle_karaoke_pending_brightness",
    )

    ROWS = (
        ("subtitle_design", "sub_layout"),
        ("subtitle_font_design", "sub_layout"),
        ("subtitle_break_gap", "sub_layout"),
        ("subtitle_break_hold", "sub_layout"),
        ("subtitle_break_preview", "sub_layout"),
        ("subtitle_break_count", "sub_layout"),
        ("subtitle_break_countdown_style", "sub_layout"),
        ("subtitle_break_countdown_font_size_offset", "sub_layout"),
        ("subtitle_context_lines", "sub_layout"),
        ("subtitle_next_lines", "sub_layout"),
        ("subtitle_line_spacing", "sub_layout"),
        ("subtitle_cue_spacing", "sub_layout"),
        ("subtitle_auto_shrink", "sub_wrap"),
        ("subtitle_auto_wrap", "sub_wrap"),
        ("subtitle_wrap_to_source", "sub_wrap"),
        ("subtitle_wrap_width", "sub_wrap"),
        ("subtitle_current_scale", "sub_style"),
        ("subtitle_previous_opacity", "sub_style"),
        ("subtitle_translation_enabled", "sub_style"),
        ("subtitle_karaoke_enabled", "sub_karaoke"),
        ("subtitle_karaoke_lines", "sub_karaoke"),
        ("subtitle_accent_enabled", "sub_karaoke"),
        ("subtitle_accent_color", "sub_karaoke"),
        ("subtitle_karaoke_pending_mode", "sub_karaoke"),
        ("subtitle_karaoke_pending_color", "sub_karaoke"),
        ("subtitle_karaoke_pending_brightness", "sub_karaoke"),
        ("subtitle_karaoke_offset", "sub_karaoke"),
        ("subtitle_timing_offset", "sub_timing"),
        ("subtitle_fallback", "sub_timing"),
        ("subtitle_animation", "sub_transition"),
        ("subtitle_animation_duration", "sub_transition"),
        ("subtitle_overlap_mode", "sub_transition"),
        ("subtitle_fade_in_animation", "sub_cue_animation"),
        ("subtitle_fade_in", "sub_cue_animation"),
        ("subtitle_fade_out_animation", "sub_cue_animation"),
        ("subtitle_fade_out", "sub_cue_animation"),
    )

    LABELS = {
        "subtitle_break_gap": ("최소 간주 길이 (초)", "Minimum break (s)"),
        "subtitle_break_hold": ("이전 가사 유지 (초)", "Hold lyrics (s)"),
        "subtitle_break_preview": ("카운트 전 가사 표시 (박)", "Lead-in before count (beats)"),
        "subtitle_break_count": ("카운트다운 (박, 0은 끔)", "Countdown (beats, 0 = off)"),
        "subtitle_break_countdown_style": ("카운트다운 디자인", "Countdown design"),
        "subtitle_break_countdown_font_size_offset": ("카운트다운 글자 크기 (±)", "Countdown font size (±)"),
        "subtitle_design": ("가사 디자인", "Lyrics design"),
        "subtitle_font_design": ("글꼴 디자인", "Font design"),
        "subtitle_auto_shrink": ("글꼴 크기 자동 감소", "Automatically reduce font size"),
        "subtitle_auto_wrap": ("자동 줄바꿈", "Automatic word wrap"),
        "subtitle_wrap_to_source": ("줄바꿈 기준", "Wrap width basis"),
        "subtitle_wrap_width": ("줄바꿈 너비", "Wrap width"),
        "subtitle_animation": ("전환 효과", "Transition effect"),
        "subtitle_overlap_mode": ("겹치는 가사 처리", "Overlapping lyrics"),
        "subtitle_fade_in_animation": ("시작 애니메이션 효과", "Entrance animation effect"),
        "subtitle_fade_in": ("현재 가사 변경 시작 애니메이션", "Current cue entrance animation"),
        "subtitle_fade_out_animation": ("종료 애니메이션 효과", "Exit animation effect"),
        "subtitle_fade_out": ("현재 가사 변경 종료 애니메이션", "Current cue exit animation"),
        "subtitle_animation_duration": ("전환 시간", "Transition duration"),
        "subtitle_context_lines": ("이전 가사 줄", "Previous lyric lines"),
        "subtitle_next_lines": ("다음 가사 줄", "Next lyric lines"),
        "subtitle_line_spacing": ("묶음 안 줄 간격", "Lines within a cue"),
        "subtitle_cue_spacing": ("가사 묶음 간격", "Between lyric cues"),
        "subtitle_previous_opacity": ("이전 가사 불투명도", "Previous lyric opacity"),
        "subtitle_timing_offset": ("전체 가사 시간 보정 (초)", "All lyric timing offset (s)"),
        "subtitle_fallback": ("가사 없음 대체 문구", "Fallback text (no lyrics)"),
        "subtitle_current_scale": ("현재 줄 크기", "Current line size"),
        "subtitle_accent_enabled": ("현재 줄 강조 색", "Current line accent"),
        "subtitle_karaoke_enabled": ("실시간 가사", "Real-time lyrics"),
        "subtitle_karaoke_lines": ("강조할 가사 줄", "Highlighted lyric lines"),
        "subtitle_karaoke_offset": ("단어 강조 보정 (초)", "Word highlight offset (s)"),
        "subtitle_accent_color": ("도달한 가사 색 / 강조 색", "Reached lyric / accent color"),
        "subtitle_karaoke_pending_mode": ("부르기 전 표시", "Pending lyric appearance"),
        "subtitle_karaoke_pending_color": ("부르기 전 색", "Pending lyric color"),
        "subtitle_karaoke_pending_brightness": ("부르기 전 밝기", "Pending brightness"),
        "subtitle_line_styles": ("줄별 스타일", "Per-line styles"),
        "subtitle_translation_enabled": ("번역 가사 표시", "Show translated lyrics"),
        "subtitle_translation_style": ("번역 가사 스타일", "Translation lyric style"),
    }

    SECTION_TITLES = {
        "sub_transition": ("자막 전환 · 기본", "Subtitle transition · Basic"),
        "sub_cue_animation": ("가사 전환 애니메이션", "Lyric cue animation"),
        "sub_layout": ("줄 배치 · 간격", "Line layout · Spacing"),
        "sub_wrap": ("줄바꿈 · 크기 맞추기", "Wrapping · Auto-fit"),
        "sub_style": ("줄 스타일 · 번역", "Line styles · Translation"),
        "sub_karaoke": ("실시간 가사 · 색상과 타이밍", "Real-time lyrics · Colors and timing"),
        "sub_timing": ("시간 보정 · 대체 문구", "Timing offset · Fallback"),
    }

    HELP = {
        "break_gap": ("이전 가사 종료와 다음 가사 시작 사이의 최소 간격입니다. 유지와 예고를 모두 넣을 수 있어야 합니다.", "Minimum gap between timed lyrics. The hold and lead-in must also fit."),
        "break_hold": ("간주에서 이전 가사가 끝난 뒤 화면에 남겨 둘 시간입니다.", "Keep the previous lyrics visible for this long after they end."),
        "break_preview": ("첫 가사나 간주 뒤 가사를 카운트보다 몇 박 먼저 보여줄지 정합니다.", "Show upcoming lyrics this many beats before the count at the opening and after breaks."),
        "break_count": ("한 박에 숫자 하나씩 센 뒤 노래 직전 한 박에 시작!을 표시합니다. 0이면 둘 다 끕니다.", "One number per beat, then 시작! on the last beat before singing. Zero disables both."),
        "break_countdown_style": ("왼쪽 가사 위에 표시되는 3, 2, 1, 시작! 카운트다운의 모양을 선택합니다.", "Choose the style of the 3, 2, 1, 시작! countdown shown above the left lyric line."),
        "break_countdown_font_size_offset": ("현재 가사 글자 크기에 더하거나 뺄 카운트다운 글자 크기입니다. 0이면 기본 비율을 사용합니다.", "Offset added to the current lyric font size for the countdown text. Zero uses the default ratio."),
        "design": ("노래방은 위쪽 왼쪽과 아래쪽 오른쪽에 두 줄을 번갈아 표시합니다. 긴 줄은 자동으로 줄입니다.",
                   "Karaoke alternates between upper left and lower right. Long lines shrink to fit."),
        "font_design": ("노래방은 글자와 테두리 색이 바뀝니다. 단어 시간이 없으면 줄 전체 시간에 맞추며, 실시간 가사를 켜면 한 줄을 한 번에 강조합니다. 클래식은 기존 글꼴 설정을 사용합니다.",
                        "Karaoke swaps fill and outline using word or line timing. Real-time lyrics highlights untimed lines at once. Classic uses your text settings."),
        "auto_shrink": ("요소 너비보다 긴 줄의 글꼴 크기를 자동으로 줄입니다. 줄바꿈과 함께 사용할 수 있습니다.", "Shrink lines that exceed the element width. Can be combined with word wrapping."),
        "auto_wrap": ("단어 사이에서 줄을 나눕니다. 한 단어를 글자별로 나누지 않으며, 원래 줄바꿈과 가사 시간은 유지합니다.", "Wrap at spaces without splitting words. Original line breaks and lyric timings are preserved."),
        "wrap_to_source": ("요소 너비를 사용하거나 별도의 줄바꿈 너비를 지정합니다. 가로 이동에서는 각 가사의 표시 영역 너비를 사용합니다.", "Use the element width or a custom wrap width. Horizontal flow uses each cue's available width."),
        "wrap_width": ("배율 적용 전 픽셀 단위 너비입니다. 요소 크기와 별도로 줄바꿈 위치를 정합니다.", "Width in pixels before element scaling, independent of the element size."),
        "animation": ("재생 중 가사·자막 큐가 바뀔 때 적용할 효과입니다. 미리보기와 내보내기에 동일하게 적용됩니다.", "Effect used when a lyric or subtitle cue changes during playback. Applies to both preview and export."),
        "overlap_mode": ("현재 가사와 다음 가사의 타이밍이 겹칠 때 강조·카메라·전환 동작을 선택합니다. 애니메이션 속도와 움직임은 설정한 전환 애니메이션을 따릅니다.", "Choose how overlapping lyric timings are highlighted and animated. Motion and timing follow the configured lyric transition animation."),
        "fade_in_animation": ("전환 효과가 없음일 때 현재 가사가 시작되며 나타나는 애니메이션 종류입니다.", "Entrance animation style for each current cue when transition effect is None."),
        "fade_in": ("가사 시작 시점부터 나타나는 애니메이션 시간입니다. 0초로 설정하면 꺼집니다.", "Duration of the cue entrance animation. Set to zero to disable."),
        "fade_out_animation": ("전환 효과가 없음일 때 현재 가사가 끝나며 사라지는 애니메이션 종류입니다.", "Exit animation style for each current cue when transition effect is None."),
        "fade_out": ("가사 종료 시점까지 사라지는 애니메이션 시간입니다. 0초로 설정하면 꺼집니다.", "Duration of the cue exit animation. Set to zero to disable."),
        "animation_duration": ("자막 전환 효과가 재생되는 시간입니다. 효과를 없음으로 선택하면 즉시 전환됩니다.", "Duration of each subtitle transition. None switches cues immediately."),
        "context_lines": ("현재 가사와 함께 표시할 이전 가사 수입니다. 위치는 이동 방향을 따릅니다.", "Previous cues shown alongside the current cue. Their position follows the flow direction."),
        "next_lines": ("미리 표시할 다음 가사 수입니다. 위치는 이동 방향을 따릅니다.", "Upcoming cues shown in advance. Their position follows the flow direction."),
        "line_spacing": ("같은 시간의 가사 묶음 안에서 원래 줄바꿈 사이의 여백입니다. 원문과 자동 번역문 사이는 이 값보다 조금 좁게 표시하며, 자동 줄바꿈은 추가 여백을 넣지 않습니다.", "Gap between original lines within one timed cue. Automatic translations sit slightly closer; wrapped continuations have no extra gap."),
        "cue_spacing": ("이전·현재·다음 가사 묶음 사이의 여백입니다. 묶음 안 줄 간격과 별도로 조절하며, 가로 이동에서는 가사 영역 사이의 여백입니다.", "Gap between previous, current and next cue groups, independent of inner line spacing. In horizontal flow, this is the gap between cue columns."),
        "previous_opacity": ("지나간 가사 줄을 얼마나 흐리게 표시할지 정합니다.", "Controls how faint previous lyric lines appear."),
        "timing_offset": ("모든 곡의 가사를 초 단위로 앞당기거나 늦추는 공통 보정입니다. 곡별 보정값과 합산됩니다.", "Global timing adjustment for lyrics on every track. It is added to each track's individual offset."),
        "fallback": ("곡에 가사가 없을 때 대신 표시할 문구입니다. 비워 두면 아무것도 표시하지 않습니다.", "Text shown when a track has no lyrics. Leave empty to display nothing."),
        "translation_enabled": ("번역된 가사가 있는 곡에서 원문 아래에 번역 가사를 함께 표시합니다.", "Display translated lyrics beneath the original text when available."),
        "current_scale": ("앞뒤 가사 줄에 비해 현재 줄을 얼마나 크게 표시할지 정합니다. 1이면 모든 줄이 같은 크기입니다.", "How much larger the current line is than the surrounding lines. 1 keeps every line the same size."),
        "accent_enabled": ("현재 줄만 별도의 강조 색으로 표시합니다. 줄이 바뀔 때 색이 부드럽게 넘어갑니다.", "Shows the current line in its own accent color, blending smoothly as lines change."),
        "karaoke_enabled": ("이 요소에 표시되는 모든 곡에 공통으로 적용합니다. 일반 가사는 처음부터 줄 전체를 표시하고 다음 가사 시간에 전환합니다. TTML만 파일에 기록된 단어·음절 시간으로 강조합니다. 음악 분석이나 시간 추정은 하지 않습니다.", "Applies to every track displayed by this element. Ordinary lyrics show complete lines from the start until the next cue. Only TTML uses the file's word and syllable timings. No audio analysis or timing estimation is used."),
        "karaoke_lines": ("비워 두면 모든 줄을 강조합니다. 원문·번역처럼 한 가사에 여러 줄이 있으면 강조할 줄 번호(1~12)를 쉼표로 입력하세요. 예: 1, 3. 이 요소의 모든 곡에 같은 줄 기준을 적용합니다.", "Leave empty to highlight every line. For multi-line cues such as original text and translation, enter line numbers (1–12) separated by commas, for example 1, 3. The same line positions apply to every track in this element."),
        "karaoke_offset": ("단어 강조만 보정합니다. 양수는 더 일찍, 음수는 더 늦게 채웁니다. 예: 0.20은 0.2초 앞당깁니다. 가사 줄 전환과 간주 시간은 유지합니다.", "Adjusts word highlighting only. Positive fills earlier; negative fills later. For example, 0.20 advances it by 0.2 seconds. Cue transitions and interlude timing stay unchanged."),
        "accent_color": ("실시간 가사에서 현재 가사에 사용할 색입니다. TTML에서는 도달한 단어에 사용합니다.", "Color for current lyrics, or reached words in TTML real-time lyrics."),
        "karaoke_pending_mode": ("아직 부르지 않은 가사를 별도 색상으로 표시하거나, 도달한 가사 색의 밝기만 낮춥니다.", "Use a separate color for pending lyrics, or dim the reached lyric color."),
        "karaoke_pending_color": ("별도 색상 방식에서 아직 도달하지 않은 단어와 다음 가사에 사용할 색입니다.", "Separate color for unreached words and upcoming lyrics."),
        "karaoke_pending_brightness": ("도달한 가사 색 대비 밝기입니다. 0은 검정, 1은 도달한 가사와 같은 밝기입니다. 불투명도는 유지합니다.", "Brightness relative to the reached lyric color: 0 is black, 1 is unchanged. Opacity is preserved."),
        "line_styles": ("다중행 가사 큐의 2번째 줄부터 줄 위치별 색상과 글꼴을 설정합니다.", "Sets color and typography from the second physical line inside each multi-line lyric cue."),
    }

    def __init__(
        self, spin: Callable[[float, float, float], QDoubleSpinBox],
        color_button: Callable[[], QPushButton],
    ) -> None:
        animation = VisualPresetComboBox("lyric")
        for value, labels in LYRIC_EFFECT_LABELS.items():
            animation.addItem(labels[1], value)
        overlap_mode = VisualPresetComboBox("lyric_overlap")
        for value, labels in LYRIC_OVERLAP_MODE_LABELS.items():
            overlap_mode.addItem(labels[1], value)
        animation_duration = spin(0.05, 3.0, 0.05)
        animation.currentIndexChanged.connect(
            lambda _index: animation_duration.setEnabled(animation.currentData() != "none")
        )
        fade_in_animation = QComboBox()
        for value, labels in LYRIC_CUE_ENTRANCE_LABELS.items():
            fade_in_animation.addItem(labels[1], value)
        fade_out_animation = QComboBox()
        for value, labels in LYRIC_CUE_EXIT_LABELS.items():
            fade_out_animation.addItem(labels[1], value)
        context_lines = QSpinBox()
        context_lines.setRange(-1, 6)  # -1 = automatic
        next_lines = QSpinBox()
        next_lines.setRange(-1, 6)
        pending_mode = QComboBox()
        pending_mode.addItem("Separate color", "custom")
        pending_mode.addItem("Dim reached color", "dim")
        wrap_basis = QComboBox()
        wrap_basis.addItem("Element width", True)
        wrap_basis.addItem("Custom width", False)
        lines = QLineEdit()
        lines.setMaxLength(64)
        lines.setValidator(QRegularExpressionValidator(QRegularExpression(
            r"\s*(?:(?:[1-9]|1[0-2])(?:\s*,\s*(?:[1-9]|1[0-2]))*)?\s*"
        ), lines))
        self._lines_edited = False
        lines.textEdited.connect(self._mark_lines_edited)
        fallback = QLineEdit()
        fallback.setMaxLength(200)
        design = VisualPresetComboBox("lyrics_design")
        font_design = VisualPresetComboBox("lyrics_font_design")
        countdown_style = VisualPresetComboBox("karaoke_countdown")
        for combo in (design, font_design):
            combo.addItem("Classic", "classic")
            combo.addItem("Karaoke", "karaoke")
        for value, text in (
            ("circle", "Circle badge"),
            ("dots", "Karaoke dots"),
            ("pill", "Pill badge"),
            ("ring", "Neon ring"),
            ("text", "Text"),
        ):
            countdown_style.addItem(text, value)
        self.widgets: dict[str, QWidget] = {
            "subtitle_design": design,
            "subtitle_font_design": font_design,
            "subtitle_break_gap": spin(0, 120, 0.1),
            "subtitle_break_hold": spin(0, 30, 0.1),
            "subtitle_break_preview": spin(0, 32, 1),
            "subtitle_break_count": spin(0, 12, 1),
            "subtitle_break_countdown_style": countdown_style,
            "subtitle_break_countdown_font_size_offset": spin(-40, 80, 1),
            "subtitle_context_lines": context_lines,
            "subtitle_next_lines": next_lines,
            "subtitle_line_spacing": spin(0, 120, 1),
            "subtitle_cue_spacing": spin(0, 120, 1),
            "subtitle_auto_shrink": QCheckBox(),
            "subtitle_auto_wrap": QCheckBox(),
            "subtitle_wrap_to_source": wrap_basis,
            "subtitle_wrap_width": spin(16, 100_000, 10),
            "subtitle_current_scale": spin(1.0, 2.0, 0.02),
            "subtitle_previous_opacity": spin(0.05, 0.9, 0.05),
            "subtitle_translation_enabled": QCheckBox(),
            "subtitle_karaoke_enabled": QCheckBox(),
            "subtitle_karaoke_lines": lines,
            "subtitle_accent_enabled": QCheckBox(),
            "subtitle_accent_color": color_button(),
            "subtitle_karaoke_pending_mode": pending_mode,
            "subtitle_karaoke_pending_color": color_button(),
            "subtitle_karaoke_pending_brightness": spin(0, 1, 0.05),
            "subtitle_karaoke_offset": spin(-5, 5, 0.01),
            "subtitle_timing_offset": spin(-5.0, 5.0, 0.01),
            "subtitle_fallback": fallback,
            "subtitle_animation": animation,
            "subtitle_animation_duration": animation_duration,
            "subtitle_overlap_mode": overlap_mode,
            "subtitle_fade_in_animation": fade_in_animation,
            "subtitle_fade_in": spin(0, 3, 0.05),
            "subtitle_fade_out_animation": fade_out_animation,
            "subtitle_fade_out": spin(0, 3, 0.05),
        }

    def _mark_lines_edited(self, _text: str) -> None:
        self._lines_edited = True

    def connect(self, update, **kwargs) -> None:
        def update_field(key, value):
            if key == "subtitle_karaoke_lines":
                # Mixed selections are blank too; merely leaving the field must
                # not replace their individual masks with "all lines".
                editor = self.widgets[key]
                if not self._lines_edited or not editor.hasAcceptableInput():
                    return
                self._lines_edited = False
                value = sorted({int(part.strip()) - 1 for part in value.split(",")}) if value.strip() else []
            update(key, value)
        super().connect(update_field, **kwargs)

    def displayed_value(self, source: Source, key: str) -> object:
        if key == "subtitle_karaoke_lines":
            return ", ".join(str(index + 1) for index in source.subtitle_karaoke_lines)
        return super().displayed_value(source, key)

    def fill(self, source: Source, *, set_color=None) -> None:
        self._lines_edited = False
        super().fill(source, set_color=set_color)
        self.widgets["subtitle_animation_duration"].setEnabled(source.subtitle_animation != "none")

    def hidden_when_off(self, source: Source) -> dict[str, bool]:
        """Previous-line styling only matters while previous lines are shown."""
        shows_previous = source.subtitle_context_lines != 0
        cue_anim = source.resolved_lyrics().subtitle_animation == "none"
        return {
            "subtitle_break_gap": source.subtitle_design == "karaoke",
            "subtitle_break_hold": source.subtitle_design == "karaoke",
            "subtitle_break_preview": source.subtitle_design == "karaoke",
            "subtitle_break_count": source.subtitle_design == "karaoke",
            "subtitle_break_countdown_style": source.subtitle_design == "karaoke",
            "subtitle_break_countdown_font_size_offset": source.subtitle_design == "karaoke",
            "subtitle_font_design": source.subtitle_design == "karaoke",
            "subtitle_fade_in_animation": cue_anim,
            "subtitle_fade_in": cue_anim,
            "subtitle_fade_out_animation": cue_anim,
            "subtitle_fade_out": cue_anim,
            "subtitle_wrap_to_source": source.subtitle_auto_wrap,
            "subtitle_wrap_width": source.subtitle_auto_wrap and not source.subtitle_wrap_to_source,
            "subtitle_previous_opacity": shows_previous,
            "subtitle_accent_color": source.subtitle_accent_enabled or source.subtitle_karaoke_enabled,
            "subtitle_accent_enabled": not source.subtitle_karaoke_enabled,
            "subtitle_karaoke_lines": source.subtitle_karaoke_enabled,
            "subtitle_karaoke_offset": source.subtitle_karaoke_enabled,
            "subtitle_karaoke_pending_mode": source.subtitle_karaoke_enabled,
            "subtitle_karaoke_pending_color": source.subtitle_karaoke_enabled and source.subtitle_karaoke_pending_mode == "custom",
            "subtitle_karaoke_pending_brightness": source.subtitle_karaoke_enabled and source.subtitle_karaoke_pending_mode == "dim",
        }

    def retranslate(self, korean: bool) -> None:
        for key in ("subtitle_auto_shrink", "subtitle_auto_wrap"):
            self.widgets[key].setText("사용" if korean else "Enabled")
        for key in ("subtitle_break_preview", "subtitle_break_count"):
            self.widgets[key].setDecimals(0)
        for key in ("subtitle_design", "subtitle_font_design"):
            self.widgets[key].setItemText(0, "클래식" if korean else "Classic")
            self.widgets[key].setItemText(1, "노래방" if korean else "Karaoke")
        countdown_labels = {
            "circle": ("원형 배지", "Circle badge"),
            "dots": ("노래방 도트", "Karaoke dots"),
            "pill": ("캡슐 배지", "Pill badge"),
            "ring": ("네온 링", "Neon ring"),
            "text": ("텍스트", "Text"),
        }
        countdown_combo = self.widgets["subtitle_break_countdown_style"]
        for index in range(countdown_combo.count()):
            countdown_combo.setItemText(index, countdown_labels[countdown_combo.itemData(index)][0 if korean else 1])
        basis = self.widgets["subtitle_wrap_to_source"]
        basis.setItemText(0, "요소 너비" if korean else "Element width")
        basis.setItemText(1, "직접 지정" if korean else "Custom width")
        self.widgets["subtitle_wrap_width"].setSuffix(" px")
        self.widgets["subtitle_line_spacing"].setSuffix(" px")
        self.widgets["subtitle_cue_spacing"].setSuffix(" px")
        self.widgets["subtitle_translation_enabled"].setText("사용" if korean else "Enabled")
        self.widgets["subtitle_fallback"].setPlaceholderText("비워 두면 가사 없음 시 숨김" if korean else "Leave blank to hide when no lyrics")
        for key in self.FADE_DURATION_KEYS:
            self.widgets[key].setSuffix(" 초" if korean else " s")
            self.widgets[key].setSpecialValueText("없음" if korean else "None")
        for key, labels in (
            ("subtitle_fade_in_animation", LYRIC_CUE_ENTRANCE_LABELS),
            ("subtitle_fade_out_animation", LYRIC_CUE_EXIT_LABELS),
        ):
            combo = self.widgets[key]
            for index in range(combo.count()):
                combo.setItemText(index, labels[combo.itemData(index)][0 if korean else 1])
        self.widgets["subtitle_animation_duration"].setSuffix(" 초" if korean else " s")
        self.widgets["subtitle_accent_enabled"].setText("사용" if korean else "Enabled")
        self.widgets["subtitle_karaoke_enabled"].setText("사용" if korean else "Enabled")
        self.widgets["subtitle_karaoke_lines"].setPlaceholderText("모든 줄 (예: 1, 3)" if korean else "All lines (e.g. 1, 3)")
        mode = self.widgets["subtitle_karaoke_pending_mode"]
        mode.setItemText(0, "별도 색상" if korean else "Separate color")
        mode.setItemText(1, "도달한 색의 밝기 낮추기" if korean else "Dim reached color")
        automatic = "자동" if korean else "Auto"
        self.widgets["subtitle_context_lines"].setSpecialValueText(automatic)
        self.widgets["subtitle_next_lines"].setSpecialValueText(automatic)
        animation = self.widgets["subtitle_animation"]
        for index in range(animation.count()):
            animation.setItemText(index, LYRIC_EFFECT_LABELS[animation.itemData(index)][0 if korean else 1])
        overlap = self.widgets["subtitle_overlap_mode"]
        for index in range(overlap.count()):
            overlap.setItemText(index, LYRIC_OVERLAP_MODE_LABELS[overlap.itemData(index)][0 if korean else 1])

    def notes(self, korean: bool) -> dict[str, str]:
        automatic = (
            "자동은 세로 이동에서 요소 높이와 글자 크기·줄 간격·묶음 간격에 맞춰 표시합니다. 가로 이동에서는 앞뒤 한 가사씩 표시합니다."
            if korean else
            "Auto fits vertical context to the source height, font size, inner line spacing and cue spacing. Horizontal flow shows one cue on each side."
        )
        return {
            "subtitle_animation": (
                "글로우는 빛과 함께 부드럽게, 라이즈는 빠르게 미끄러져 이동합니다. "
                "페이드·슬라이드·줌·바운스도 선택할 수 있습니다. 순차 이동은 다음 가사에만 시차를 둡니다. "
                "설정창에서 방향·속도·줄 스타일을 조절하세요. 없음은 즉시 전환합니다."
                if korean else
                "Glow moves smoothly with a halo; Rise slides quickly. Fade, Slide, Zoom and Bounce add different motions. "
                "Staggered flow delays only upcoming cues. Customize direction, timing and role styles in the settings dialog. "
                "None switches immediately."
            ),
            "subtitle_context_lines": automatic,
            "subtitle_next_lines": automatic,
        }


_OWN_FIELD_KEYS = (
    "text", "font_size", "font_weight", "font_family",
    "text_stroke_color", "text_stroke_width", "text_alignment",
    "subtitle_line_styles",
    "subtitle_translation_style",
    *MotionSection.REACTIVE_KEYS,
    *(key for key, _section in LyricsSection.ROWS),
)


def edit(inspector: "SourceInspector", source: Source) -> None:
    with editing(inspector, source):
        show_fields(inspector, _OWN_FIELD_KEYS)
