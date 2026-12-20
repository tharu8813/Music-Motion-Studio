"""Multi-source element templates added to the canvas as a LayerGroup."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from app.models.source import Shadow, Source, SourceType


ELEMENT_TEMPLATE_PARENT = "__element_template__"


@dataclass(frozen=True, slots=True)
class ElementTemplateDefinition:
    """Reusable multi-source group that can be inserted into any project."""

    identifier: str
    name_ko: str
    name_en: str
    description_ko: str
    description_en: str
    icon_key: str
    builder: Callable[[float, float, int], list[Source]]

    def display_name(self, korean: bool = False) -> str:
        return self.name_ko if korean else self.name_en

    def display_description(self, korean: bool = False) -> str:
        return self.description_ko if korean else self.description_en


def build_karaoke_top_bar(
    artboard_width: float = 1280.0,
    artboard_height: float = 720.0,
    base_z: int = 10,
) -> list[Source]:
    """Build a TJ-style karaoke top info bar from three synchronized Text sources."""
    width = max(320.0, float(artboard_width))
    height = max(180.0, float(artboard_height))
    sx = width / 1280.0
    sy = height / 720.0
    scale = min(sx, sy)

    margin_x = round(36.0 * sx, 1)
    top_y = round(24.0 * sy, 1)
    bar_h = round(max(34.0, 48.0 * scale), 1)
    gap = round(max(4.0, 8.0 * scale), 1)
    usable_w = max(240.0, width - margin_x * 2.0 - gap * 2.0)

    badge_w = round(usable_w * 0.145, 1)
    counter_w = round(usable_w * 0.140, 1)
    info_w = round(usable_w - badge_w - counter_w, 1)
    radius = round(max(2.0, 4.0 * scale), 1)

    badge_font = round(max(11.0, 18.0 * scale), 1)
    info_font = round(max(11.0, 19.0 * scale), 1)
    counter_font = round(max(11.0, 18.0 * scale), 1)
    bar_shadow = Shadow(True, "#000000", round(10.0 * scale, 1), 0.0, round(3.0 * scale, 1), 0.42)

    badge = Source(
        source_type=SourceType.TEXT,
        name="상단 배지",
        x=margin_x,
        y=top_y,
        width=badge_w,
        height=bar_h,
        fill_color="#DCE1EA",
        outline_color="#111622",
        outline_width=0.0,
        border_radius=radius,
        opacity=0.96,
        shadow=bar_shadow,
        text="현재곡 ♪\n예약 %next_track% ♪\n예약 %next2_track% ♪",
        font_size=badge_font,
        font_weight=800,
        text_alignment="center",
        text_overflow="ellipsis",
        text_cycle_enabled=True,
        text_cycle_interval=4.0,
        text_cycle_transition="slide_up",
        text_cycle_transition_duration=0.35,
        z_index=base_z,
    )

    info = Source(
        source_type=SourceType.TEXT,
        name="상단 곡 정보",
        x=round(margin_x + badge_w + gap, 1),
        y=top_y,
        width=info_w,
        height=bar_h,
        fill_color="#071126",
        outline_color="#F5F8FF",
        outline_width=0.0,
        border_radius=radius,
        opacity=0.88,
        shadow=bar_shadow,
        text=(
            "%track_padded%   %title%  -  %artist%\n"
            "%next_track_padded%   %next_title%  -  %next_artist%\n"
            "%next2_track_padded%   %next2_title%  -  %next2_artist%"
        ),
        font_size=info_font,
        font_weight=700,
        text_alignment="left",
        text_overflow="ellipsis",
        text_cycle_enabled=True,
        text_cycle_interval=4.0,
        text_cycle_transition="slide_up",
        text_cycle_transition_duration=0.35,
        z_index=base_z + 1,
    )

    counter = Source(
        source_type=SourceType.TEXT,
        name="남은 곡·시간",
        x=round(margin_x + badge_w + gap + info_w + gap, 1),
        y=top_y,
        width=counter_w,
        height=bar_h,
        fill_color="#071126",
        outline_color="#FFE066",
        outline_width=0.0,
        border_radius=radius,
        opacity=0.88,
        shadow=bar_shadow,
        text="♪ %remaining_tracks_padded%곡\n◷ %remaining_minutes_padded%분",
        font_size=counter_font,
        font_weight=800,
        text_alignment="center",
        text_overflow="ellipsis",
        text_cycle_enabled=True,
        text_cycle_interval=4.0,
        text_cycle_transition="slide_up",
        text_cycle_transition_duration=0.35,
        z_index=base_z + 2,
    )
    return [badge, info, counter]


class ElementTemplateService:
    """Catalog of reusable multi-source element templates."""

    _templates = [
        ElementTemplateDefinition(
            identifier="karaoke_top_bar",
            name_ko="노래방 상단 정보바",
            name_en="Karaoke Top Bar",
            description_ko="현재곡·예약곡 순환 바 + 남은 곡(000)·남은 분(000) 묶음",
            description_en="Cycling current/upcoming track bar with remaining tracks (000) & minutes (000)",
            icon_key="now_playing",
            builder=build_karaoke_top_bar,
        ),
    ]

    @classmethod
    def all(cls) -> list[ElementTemplateDefinition]:
        return list(cls._templates)

    @classmethod
    def get(cls, identifier: str) -> ElementTemplateDefinition | None:
        for template in cls._templates:
            if template.identifier == identifier:
                return template
        return None

    @classmethod
    def build(
        cls,
        identifier: str,
        artboard_width: float,
        artboard_height: float,
        *,
        base_z: int = 0,
        position: tuple[float, float] | None = None,
        korean: bool = False,
    ) -> tuple[str, list[Source]]:
        definition = cls.get(identifier)
        if definition is None:
            raise KeyError(f"Unknown element template: {identifier}")
        sources = definition.builder(artboard_width, artboard_height, base_z)
        if position is not None and sources:
            left = min(source.x for source in sources)
            top = min(source.y for source in sources)
            right = max(source.x + source.width for source in sources)
            bottom = max(source.y + source.height for source in sources)
            group_w = right - left
            group_h = bottom - top
            target_left = max(0.0, min(float(position[0]) - group_w / 2.0, artboard_width - group_w))
            target_top = max(0.0, min(float(position[1]) - group_h / 2.0, artboard_height - group_h))
            dx = target_left - left
            dy = target_top - top
            for source in sources:
                source.x = round(source.x + dx, 1)
                source.y = round(source.y + dy, 1)
        return definition.display_name(korean), sources
