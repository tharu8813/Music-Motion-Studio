"""Inspector editor for SourceType.TEXT, split out of
SourceInspector._update_legacy_source_specific_fields."""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.inspector.editors.base import MotionSection, editing, show_fields
from app.models.source import Source

if TYPE_CHECKING:
    from app.inspector.source_inspector import SourceInspector

_OWN_FIELD_KEYS = (
    "text", "font_size", "font_weight", "font_family",
    "text_stroke_color", "text_stroke_width", "text_alignment", "text_overflow",
    "text_cycle_enabled",
    "title_feat_mode",
    *MotionSection.REACTIVE_KEYS,
)


def edit(inspector: "SourceInspector", source: Source) -> None:
    with editing(inspector, source):
        show_fields(inspector, _OWN_FIELD_KEYS)
        cycling = bool(source.text_cycle_enabled)
        inspector._set_field_visible("text_cycle_interval", cycling)
        inspector._set_field_visible("text_cycle_transition", cycling)
        inspector._set_field_visible(
            "text_cycle_transition_duration",
            cycling and source.text_cycle_transition != "none",
        )
        inspector._set_field_visible(
            "title_feat_max_artists", source.title_feat_mode == "ellipsis",
        )
