"""Inspector section for SourceType.NOW_PLAYING.

``edit`` decides which fields a now-playing card shows (split out of
SourceInspector._update_legacy_source_specific_fields). ``NowPlayingSection``
owns the card's own fields -- the ``Source.now_playing_*`` properties --
end to end (see FieldSection).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from PySide6.QtWidgets import QCheckBox, QComboBox, QDoubleSpinBox, QLineEdit, QPushButton, QWidget

from app.inspector.editors.base import FieldSection, editing, show_fields
from app.models.source import Source
from app.widgets.visual_preset_combo import VisualPresetComboBox

if TYPE_CHECKING:
    from app.inspector.source_inspector import SourceInspector


class NowPlayingSection(FieldSection):
    """The now-playing card's Inspector fields (``Source.now_playing_*``)."""

    FAMILY = ("현재 재생 카드", "now-playing card")

    ROWS = (
        ("now_playing_style", None),
        ("now_playing_label", None),
        ("now_playing_align", None),
        ("now_playing_show_cover", None),
        ("now_playing_show_track_number", None),
        ("now_playing_show_pitch", None),
        ("now_playing_duration_mode", None),
        ("now_playing_duration", None),
        ("now_playing_min_duration", None),
        ("now_playing_max_duration", None),
        ("now_playing_lyric_lead", None),
        ("now_playing_padding", "np_text"),
        ("now_playing_line_gap", "np_text"),
        ("now_playing_label_scale", "np_text"),
        ("now_playing_subtitle_scale", "np_text"),
        ("now_playing_label_tracking", "np_text"),
        ("now_playing_title_wrap", "np_text"),
        ("now_playing_label_color", "np_text"),
        ("now_playing_subtitle_color", "np_text"),
        ("now_playing_accent_color", "np_text"),
        ("now_playing_exit", "np_exit"),
        ("now_playing_exit_duration", "np_exit"),
    )

    LABELS = {
        "now_playing_style": ("카드 스타일", "Card style"),
        "now_playing_label": ("상단 문구", "Heading text"),
        "now_playing_align": ("카드 정렬", "Card alignment"),
        "now_playing_show_cover": ("앨범 아트 표시", "Show album art"),
        "now_playing_show_track_number": ("곡 번호 표시", "Show track number"),
        "now_playing_show_pitch": ("현재 음정 표시", "Show key / pitch"),
        "now_playing_duration_mode": ("표시 시간 기준", "Duration mode"),
        "now_playing_duration": ("표시 시간", "Display seconds"),
        "now_playing_min_duration": ("최소 표시 시간", "Min duration"),
        "now_playing_max_duration": ("최대 표시 시간", "Max duration"),
        "now_playing_lyric_lead": ("가사 전 대기 시간", "Lead before lyrics"),
        "now_playing_padding": ("내부 여백", "Inner padding"),
        "now_playing_line_gap": ("줄 간격", "Line gap"),
        "now_playing_label_scale": ("상단 문구 크기 비율", "Heading scale"),
        "now_playing_subtitle_scale": ("보조 문구 크기 비율", "Subtitle scale"),
        "now_playing_label_tracking": ("상단 문구 자간", "Heading tracking"),
        "now_playing_title_wrap": ("제목 줄바꿈", "Wrap long title"),
        "now_playing_label_color": ("상단 문구 색상", "Heading color"),
        "now_playing_subtitle_color": ("보조 문구 색상", "Subtitle color"),
        "now_playing_accent_color": ("포인트 색상", "Accent color"),
        "now_playing_exit": ("사라짐 효과", "Exit effect"),
        "now_playing_exit_duration": ("사라짐 시간", "Exit duration"),
    }

    SECTION_TITLES = {
        "np_text": ("내부 텍스트 · 여백", "Inner text & spacing"),
        "np_exit": ("종료 효과", "Exit"),
    }

    # "style" is shared with other families and stays in SourceInspector's table.
    HELP = {
        "label": (
            "제목 위에 작게 표시되는 문구입니다. %track_padded%, %album% 등 토큰을 쓸 수 있으며 비우면 숨깁니다.",
            "Small heading above the title. Supports tokens like %track_padded% or %album%; leave empty to hide.",
        ),
        "align": ("카드 안의 문구를 왼쪽, 가운데 또는 오른쪽으로 정렬합니다.", "Aligns the card's text left, centre or right."),
        "show_cover": ("카드 안에 현재 트랙의 앨범 아트 썸네일을 함께 표시합니다.", "Displays the current track's album artwork inside the card."),
        "show_track_number": ("노래방 카드 상단에 곡 번호(001 등) 배지를 표시합니다.", "Shows the track number badge (e.g. 001) on karaoke cards."),
        "show_pitch": ("노래방 카드 하단에 현재 음정(원키 / ±반음) 배지를 표시합니다.", "Shows the current key/pitch badge on karaoke cards."),
        "duration_mode": (
            "고정 초 단위로 표시할지, 첫 가사 시작 전까지 자동으로 표시할지 선택합니다.",
            "Choose fixed seconds or automatically fit the card before the first lyric starts.",
        ),
        "duration": (
            "카드가 화면에 유지되는 시간(초)입니다. '가사 시작 전 자동' 모드에서는 가사가 없는 곡의 기본 표시 시간으로 사용됩니다.",
            "How long the card remains on screen in seconds (also used as fallback when a track has no lyrics).",
        ),
        "min_duration": (
            "가사가 빨리 시작하더라도 카드를 최소한 유지할 시간(초)입니다. 0이면 가사와 겹칠 때 카드를 숨깁니다.",
            "Minimum time in seconds to keep the card visible even if lyrics start early. Set 0 to hide when overlapping.",
        ),
        "max_duration": (
            "첫 가사가 늦게 시작해도 카드가 유지될 최대 시간(초)입니다.",
            "Maximum time in seconds the card stays visible when the first lyric starts late.",
        ),
        "lyric_lead": (
            "첫 가사가 나오기 몇 초 전에 카드를 마칠지 설정합니다.",
            "How many seconds before the first lyric cue the card should finish.",
        ),
        "padding": ("카드 테두리와 내부 텍스트 사이의 여백입니다.", "Inner padding between the card edge and its text."),
        "line_gap": ("상단 문구, 제목, 보조 문구 사이의 세로 간격입니다.", "Vertical spacing between heading, title, and subtitle lines."),
        "label_scale": ("기본 글자 크기 대비 상단 문구의 크기 비율입니다.", "Heading size relative to the base font size."),
        "subtitle_scale": ("기본 글자 크기 대비 보조 문구(아티스트·앨범 등)의 크기 비율입니다.", "Subtitle size relative to the base font size."),
        "label_tracking": ("상단 문구의 글자 사이 간격(자간)입니다.", "Letter spacing applied to the heading label."),
        "title_wrap": ("제목이 길 때 여러 줄로 줄바꿈합니다. 끄면 한 줄로 말줄임(...) 처리합니다.", "Wraps long titles onto multiple lines; turn off to elide on one line."),
        "label_color": ("상단 문구에 사용할 색상입니다. 비어 있으면 기본 글자색을 자동 조절합니다.", "Custom color for the heading text. Follows the main text color when unset."),
        "subtitle_color": ("아티스트·앨범 등 보조 문구 색상입니다. 비어 있으면 기본 글자색을 자동 조절합니다.", "Custom color for subtitle lines. Follows the main text color when unset."),
        "accent_color": ("강조선, 방송 자막, 에디토리얼 구분선, 이퀄라이저 등의 포인트 색상입니다.", "Accent color for rules, broadcast bars, vinyl labels, and pulse bars."),
        "exit": ("카드가 사라질 때 사용할 전환 효과입니다.", "Transition used when the card disappears."),
        "exit_duration": ("사라짐 효과가 완료되는 데 걸리는 시간입니다.", "Time required for the exit effect to complete."),
    }

    # The field key predates the model attribute's name; language packs use the key.
    ATTRIBUTES = {"now_playing_exit": "now_playing_exit_animation"}

    def __init__(
        self,
        spin: Callable[[float, float, float], QDoubleSpinBox],
        color_button: Callable[[], QPushButton] | None = None,
    ) -> None:
        make_color = color_button or QPushButton
        style = VisualPresetComboBox("now_playing")
        for label, value in (
            ("Card", "card"), ("Minimal", "minimal"), ("Editorial", "editorial"),
            ("Glass", "glass"), ("Outline", "outline"), ("Accent", "accent"),
            ("Broadcast", "broadcast"), ("Pill", "pill"), ("Gradient", "gradient"),
            ("Vinyl", "vinyl"), ("Pulse", "pulse"),
            ("Karaoke · Center", "karaoke"), ("Karaoke · Album", "karaoke_album"),
        ):
            style.addItem(label, value)
        exit_combo = VisualPresetComboBox("exit")
        for label, value in (("Fade", "fade"), ("Slide up", "slide_up"), ("Slide down", "slide_down"), ("Zoom", "zoom"),
                             ("Equalizer shutters", "eq_shutters"), ("Record rings", "record_rings")):
            exit_combo.addItem(label, value)
        align = QComboBox()
        for label, value in (("Left", "left"), ("Center", "center"), ("Right", "right")):
            align.addItem(label, value)
        duration_mode = QComboBox()
        for label, value in (
            ("Fixed seconds", "fixed"),
            ("Auto (before lyrics)", "before_lyrics"),
        ):
            duration_mode.addItem(label, value)
        self.widgets: dict[str, QWidget] = {
            "now_playing_style": style,
            "now_playing_label": QLineEdit(),
            "now_playing_align": align,
            "now_playing_show_cover": QCheckBox(),
            "now_playing_show_track_number": QCheckBox(),
            "now_playing_show_pitch": QCheckBox(),
            "now_playing_duration_mode": duration_mode,
            "now_playing_duration": spin(0.5, 15, 0.25),
            "now_playing_min_duration": spin(0.0, 30.0, 0.25),
            "now_playing_max_duration": spin(0.5, 60.0, 0.25),
            "now_playing_lyric_lead": spin(0.0, 15.0, 0.25),
            "now_playing_padding": spin(0.0, 80.0, 1.0),
            "now_playing_line_gap": spin(0.0, 48.0, 1.0),
            "now_playing_label_scale": spin(0.20, 2.0, 0.05),
            "now_playing_subtitle_scale": spin(0.20, 2.0, 0.05),
            "now_playing_label_tracking": spin(-4.0, 20.0, 0.2),
            "now_playing_title_wrap": QCheckBox(),
            "now_playing_label_color": make_color(),
            "now_playing_subtitle_color": make_color(),
            "now_playing_accent_color": make_color(),
            "now_playing_exit": exit_combo,
            "now_playing_exit_duration": spin(0.05, 3.0, 0.05),
        }
        self._korean = False

    def fill(
        self, source: Source, *,
        set_color: Callable[[QPushButton, str], None] | None = None,
    ) -> None:
        for key, widget in self.widgets.items():
            value = self.displayed_value(source, key)
            kind = self.kind(widget)
            if kind == "combo":
                widget.setCurrentIndex(max(0, widget.findData(value)))
            elif kind == "check":
                widget.setChecked(bool(value))
            elif kind == "color":
                if set_color is not None:
                    if value:
                        set_color(widget, str(value))
                    else:
                        set_color(widget, source.outline_color)
                        widget.setText("자동" if self._korean else "Auto")
            elif kind == "line":
                widget.setText(str(value))
            else:
                widget.setValue(value)

    def retranslate(self, korean: bool) -> None:
        self._korean = korean
        for key, labels in (
            ("now_playing_style",
             ("카드", "미니멀", "에디토리얼", "글래스", "윤곽선", "강조선", "방송 자막", "캡슐", "그라데이션", "바이닐", "펄스", "노래방 · 중앙형", "노래방 · 앨범형") if korean
             else ("Card", "Minimal", "Editorial", "Glass", "Outline", "Accent", "Broadcast", "Pill", "Gradient", "Vinyl", "Pulse", "Karaoke · Center", "Karaoke · Album")),
            ("now_playing_exit", ("페이드", "위쪽 슬라이드", "아래쪽 슬라이드", "줌", "이퀄라이저 셔터", "레코드 링")
             if korean else ("Fade", "Slide up", "Slide down", "Zoom", "Equalizer shutters", "Record rings")),
            ("now_playing_align", ("왼쪽", "가운데", "오른쪽") if korean else ("Left", "Center", "Right")),
            ("now_playing_duration_mode",
             ("고정 시간 (초)", "가사 시작 전 자동") if korean
             else ("Fixed seconds", "Auto (before lyrics)")),
        ):
            for index, label in enumerate(labels):
                self.widgets[key].setItemText(index, label)


_OWN_FIELD_KEYS = (
    "text", "font_size", "font_weight", "font_family",
    "text_stroke_color", "text_stroke_width",
    "title_feat_mode",
    *(key for key, _section in NowPlayingSection.ROWS),
)


def edit(inspector: "SourceInspector", source: Source) -> None:
    from app.animation.now_playing import KARAOKE_STYLES
    with editing(inspector, source):
        show_fields(inspector, _OWN_FIELD_KEYS)
        is_karaoke = source.now_playing_style in KARAOKE_STYLES
        is_before_lyrics = source.now_playing_duration_mode == "before_lyrics"
        inspector._set_field_visible("now_playing_show_cover", not is_karaoke)
        inspector._set_field_visible("now_playing_show_track_number", is_karaoke)
        inspector._set_field_visible("now_playing_show_pitch", is_karaoke)
        inspector._set_field_visible("now_playing_min_duration", is_before_lyrics)
        inspector._set_field_visible("now_playing_max_duration", is_before_lyrics)
        inspector._set_field_visible("now_playing_lyric_lead", is_before_lyrics)
        inspector._set_field_visible(
            "title_feat_max_artists", source.title_feat_mode == "ellipsis",
        )
