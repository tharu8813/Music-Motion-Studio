"""Inspector editor for SourceType.ALBUM_COVER, split out of
SourceInspector._update_legacy_source_specific_fields.

``AlbumDiscSection`` owns the "CD player" frame's own fields -- the
``Source.album_disc_*`` properties -- end to end (see FieldSection). They are
shown only while that frame is selected.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from PySide6.QtWidgets import QCheckBox, QComboBox, QDoubleSpinBox, QLineEdit, QPushButton, QWidget

from app.inspector.editors.base import FieldSection, apply_image_backed_fields, editing
from app.models.source import Source

if TYPE_CHECKING:
    from app.inspector.source_inspector import SourceInspector


class AlbumDiscSection(FieldSection):
    """The CD player album frame's Inspector fields (``Source.album_disc_*``)."""

    FAMILY = ("CD 플레이어", "CD player")

    ROWS = (
        ("album_disc_rpm", "cd_player"),
        ("album_disc_clockwise", "cd_player"),
        ("album_disc_label", "cd_player"),
        ("album_disc_label_color", "cd_player"),
        ("album_disc_ring_color", "cd_player"),
        ("album_disc_surface", "cd_player"),
        ("album_disc_size", "cd_player"),
        ("album_disc_opening", "cd_player"),
        ("album_disc_sleeve_color", "cd_player"),
    )

    LABELS = {
        "album_disc_rpm": ("CD 회전 속도(RPM)", "Disc speed (RPM)"),
        "album_disc_clockwise": ("시계 방향으로 회전", "Spin clockwise"),
        "album_disc_label": ("CD 라벨 문구", "Disc label text"),
        "album_disc_label_color": ("라벨 글자 색", "Label text color"),
        "album_disc_ring_color": ("라벨 링 색", "Label ring color"),
        "album_disc_surface": ("CD 표면", "Disc surface"),
        "album_disc_size": ("CD 크기", "Disc size"),
        "album_disc_opening": ("열린 각도", "Opening angle"),
        "album_disc_sleeve_color": ("슬리브 색", "Sleeve color"),
    }

    SECTION_TITLES = {"cd_player": ("CD 플레이어", "CD player")}

    HELP = {
        "rpm": ("곡이 재생되는 동안 CD가 1분에 도는 횟수입니다. 0이면 멈춥니다.", "How many turns per minute the disc makes while the track plays. Set to 0 to stop it."),
        "clockwise": ("끄면 CD가 반시계 방향으로 돕니다.", "Turn off to spin the disc counter-clockwise."),
        "label": ("CD 가운데 링에 둥글게 들어가는 문구입니다. %title%, %artist%, %album%, %filename% 토큰을 쓸 수 있고, 비우면 표시하지 않습니다.", "Text printed around the disc's centre ring. Supports %title%, %artist%, %album% and %filename%; leave empty to hide it."),
        "label_color": ("CD 라벨 문구의 색입니다.", "Color of the disc label text."),
        "ring_color": ("라벨 문구가 놓이는 링의 색입니다.", "Color of the ring the label is printed on."),
        "surface": ("CD에 앨범 아트를 인쇄할지, 은색 기록면(무지개 반사)으로 보일지 선택합니다.", "Prints the album art on the disc, or shows the bare silver data side with its rainbow sheen."),
        "size": ("앨범 커버 한 변 대비 CD 반지름입니다.", "Disc radius relative to the cover's side."),
        "opening": ("앨범 커버가 잘려 CD가 보이는 부분의 각도입니다.", "Angle of the cut-out in the cover that reveals the disc."),
        "sleeve_color": ("CD 뒤로 보이는 종이 슬리브의 색입니다.", "Color of the paper sleeve visible behind the disc."),
    }

    def __init__(self, spin: Callable[[float, float, float], QDoubleSpinBox],
                 color_button: Callable[[], QPushButton]) -> None:
        surface = QComboBox()
        for label, value in (("Album art", "artwork"), ("Silver", "silver")):
            surface.addItem(label, value)
        self.widgets: dict[str, QWidget] = {
            "album_disc_rpm": spin(0, 120, 1),
            "album_disc_clockwise": QCheckBox(),
            "album_disc_label": QLineEdit(),
            "album_disc_label_color": color_button(),
            "album_disc_ring_color": color_button(),
            "album_disc_surface": surface,
            "album_disc_size": spin(0.25, 0.5, 0.01),
            "album_disc_opening": spin(40, 180, 5),
            "album_disc_sleeve_color": color_button(),
        }

    def retranslate(self, korean: bool) -> None:
        for index, label in enumerate(("앨범 아트", "은색") if korean else ("Album art", "Silver")):
            self.widgets["album_disc_surface"].setItemText(index, label)


def edit(inspector: "SourceInspector", source: Source) -> None:
    with editing(inspector, source):
        apply_image_backed_fields(inspector, source, show_file=True)
        inspector._set_field_visible("album_frame", True)
        for key in inspector.album_disc.widgets:
            inspector._set_field_visible(key, source.album_frame_style == "cd")
