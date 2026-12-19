"""Inspector editor for SourceType.BACKGROUND, split out of
SourceInspector._update_legacy_source_specific_fields."""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.inspector.editors.base import MotionSection, apply_image_backed_fields, editing, show_fields
from app.models.source import Source

if TYPE_CHECKING:
    from app.inspector.source_inspector import SourceInspector


def edit(inspector: "SourceInspector", source: Source) -> None:
    with editing(inspector, source):
        inspector._set_field_visible("background_mode", True)
        apply_image_backed_fields(inspector, source, show_file=source.background_mode == "image")
        show_fields(inspector, MotionSection.REACTIVE_KEYS)
        album_art_background = source.background_mode == "album_art"
        inspector._set_field_visible("background_ambient", album_art_background)
        ambient_background = album_art_background and source.background_ambient
        inspector._set_field_visible("background_ambient_style", ambient_background)
        inspector._set_field_visible("background_ambient_blur", ambient_background)
        inspector._set_field_visible("background_ambient_motion", ambient_background)
        inspector._set_field_visible("background_bass_reactive", ambient_background)
        inspector._set_field_visible(
            "background_bass_strength",
            ambient_background and source.background_bass_reactive,
        )
        inspector._set_field_visible("blur", not ambient_background)
        inspector._set_field_visible("background_track_transition", album_art_background)
        inspector._set_field_visible(
            "background_track_transition_seconds",
            album_art_background and source.background_track_transition,
        )
