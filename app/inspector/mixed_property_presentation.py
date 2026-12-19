"""Mixed-selection property presentation for the Source Inspector.

The inspector owns the controls and selection; this helper maps shared
properties to widgets and displays differing values without changing models.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDoubleSpinBox, QLineEdit, QPushButton, QSpinBox, QWidget,
)

from app.inspector.selection_binding import read_property
from app.models.source import Source

if TYPE_CHECKING:
    from app.inspector.source_inspector import SourceInspector


class MixedPropertyPresentation:
    def __init__(self, inspector: SourceInspector) -> None:
        self.inspector = inspector

    def _update_common_visibility(self, sources: list[Source]) -> None:
        """Keep only property rows visible for every selected source."""
        if not sources:
            self.inspector._update_source_specific_fields(None)
            return
        visible_sets: list[set[str]] = []
        for source in sources:
            self.inspector._update_source_specific_fields(source)
            visible_sets.append({
                key for key, widget in self.inspector._field_widgets.items()
                if self.inspector._field_visibility.get(key, False)
            })
        common = set.intersection(*visible_sets)
        for key in self.inspector._field_widgets:
            self.inspector._set_field_visible(key, key in common)
        self.inspector._refresh_property_tabs(sources)

    def _fill_multi(self, sources: list[Source]) -> None:
        """Fill from the active source, then blank every non-uniform value."""
        active = self.inspector.store.get(self.inspector._source_id) or sources[-1]
        self._clear_mixed_visuals()
        # Settle each row once, on the common set, instead of per source.
        with self.inspector._batched_field_visibility():
            self.inspector._fill(active)
            self.inspector.visualizer.sync_bar_range(sources)
            self._update_common_visibility(sources)
        self.inspector._mixed_fields.clear()
        self.inspector._dirty_line_fields.clear()
        self.inspector.text_edit.setPlaceholderText("")
        self.inspector._updating = True
        try:
            for field, (path, widget, kind) in self._multi_value_bindings().items():
                values = [read_property(source, path) for source in sources]
                if any(value != values[0] for value in values[1:]):
                    self.inspector._mixed_fields.add(field)
                    self._set_mixed_widget(widget, kind)
                elif isinstance(widget, QCheckBox):
                    widget.setTristate(False)
        finally:
            self.inspector._updating = False
        self.inspector._update_animation_preview_button()
        self.inspector._apply_lyrics_mode()

    def _clear_mixed_visuals(self) -> None:
        """Restore normal control presentation before filling concrete values."""
        previous = self.inspector._updating
        self.inspector._updating = True
        try:
            for _field, (_path, widget, kind) in self._multi_value_bindings().items():
                if kind == "check" and isinstance(widget, QCheckBox):
                    widget.setTristate(False)
                slider = self.inspector._linked_sliders.get(widget)
                if slider is not None:
                    slider.setEnabled(widget.isEnabled())
            self.inspector.text_edit.setPlaceholderText("%title% · %artist% · %album%")
        finally:
            self.inspector._updating = previous

    def _set_mixed_widget(self, widget: QWidget, kind: str) -> None:
        if kind == "line" and isinstance(widget, QLineEdit):
            widget.clear()
        elif kind == "spin" and isinstance(widget, (QSpinBox, QDoubleSpinBox)):
            widget.lineEdit().clear()
            slider = self.inspector._linked_sliders.get(widget)
            if slider is not None:
                slider.setEnabled(False)
        elif kind == "combo" and isinstance(widget, QComboBox):
            widget.setCurrentIndex(-1)
            if widget.isEditable() and widget.lineEdit() is not None:
                widget.lineEdit().clear()
        elif kind == "check" and isinstance(widget, QCheckBox):
            widget.setTristate(True)
            widget.setCheckState(Qt.CheckState.PartiallyChecked)
        elif kind == "color" and isinstance(widget, QPushButton):
            widget.setText("")
            widget.setStyleSheet("border: 1px dashed #7B8794;")

    def _multi_value_bindings(self) -> dict[str, tuple[str, QWidget, str]]:
        """Map editable model values to the controls that present them."""
        bindings: dict[str, tuple[str, QWidget, str]] = {}

        def add(kind: str, controls: dict[str, QWidget]) -> None:
            bindings.update({
                path: (path, widget, kind) for path, widget in controls.items()
            })

        add("line", {
            "name": self.inspector.name_edit, "text": self.inspector.text_edit,
            "content_path": self.inspector.file_path_edit,
        })
        add("combo", {
            "shape_kind": self.inspector.shape_kind_combo,
            "progress_style": self.inspector.progress_style_combo,
            "text_alignment": self.inspector.text_alignment_combo,
            "text_overflow": self.inspector.text_overflow_combo,
            "time_format": self.inspector.time_format_combo,
            "title_feat_mode": self.inspector.title_feat_mode_combo,
            "image_fit_mode": self.inspector.image_fit_combo,
            "background_mode": self.inspector.background_mode_combo,
            "background_ambient_style": self.inspector.background_ambient_style_combo,
            "progress_mode": self.inspector.progress_mode_combo,
            "progress_knob": self.inspector.progress_knob_combo,
            "album_frame_style": self.inspector.album_frame_combo,
            "waveform_style": self.inspector.waveform_style_combo,
            "font_family": self.inspector.font_family_combo,
            "font_weight": self.inspector.font_weight_combo,
            "animation_in": self.inspector.animation_in_combo,
            "animation_out": self.inspector.animation_out_combo,
        })
        add("spin", {
            "x": self.inspector.x_spin, "y": self.inspector.y_spin, "width": self.inspector.width_spin,
            "height": self.inspector.height_spin, "rotation": self.inspector.rotation_spin,
            "scale": self.inspector.scale_spin, "opacity": self.inspector.opacity_spin,
            "border_radius": self.inspector.radius_spin, "outline_width": self.inspector.outline_spin,
            "font_size": self.inspector.font_size_spin, "z_index": self.inspector.z_spin,
            "title_feat_max_artists": self.inspector.title_feat_max_artists_spin,
            "progress_value": self.inspector.progress_value_spin,
            "background_track_transition_seconds":
                self.inspector.background_track_transition_seconds_spin,
            "background_ambient_blur": self.inspector.background_ambient_blur_spin,
            "background_ambient_motion": self.inspector.background_ambient_motion_spin,
            "background_bass_strength": self.inspector.background_bass_strength_spin,
            "blur": self.inspector.blur_spin, "brightness": self.inspector.brightness_spin,
            "contrast": self.inspector.contrast_spin,
            "saturation": self.inspector.saturation_spin,
            "hue_shift": self.inspector.hue_shift_spin,
            "text_stroke_width": self.inspector.text_stroke_width_spin,
            "animation_in_duration": self.inspector.animation_in_duration_spin,
            "animation_out_duration": self.inspector.animation_out_duration_spin,
            "shadow.opacity": self.inspector.shadow_opacity_spin,
            "shadow.blur_radius": self.inspector.shadow_blur_spin,
            "shadow.offset_x": self.inspector.shadow_x_spin,
            "shadow.offset_y": self.inspector.shadow_y_spin,
            "gradient.angle": self.inspector.gradient_angle_spin,
            "timeline_start": self.inspector.timeline_start_spin,
            "timeline_duration": self.inspector.timeline_duration_spin,
        })
        add("check", {
            "background_ambient": self.inspector.background_ambient_check,
            "background_bass_reactive": self.inspector.background_bass_reactive_check,
            "background_track_transition": self.inspector.background_track_transition_check,
            "animation_fit_mix": self.inspector.animation_fit_mix_check,
            "visible": self.inspector.visible_check, "locked": self.inspector.locked_check,
            "gradient.enabled": self.inspector.gradient_check,
            "shadow.enabled": self.inspector.shadow_check,
        })
        add("color", {
            "progress_track_color": self.inspector.progress_track_color_button,
            "fill_color": self.inspector.fill_color_button,
            "outline_color": self.inspector.outline_color_button,
            "text_stroke_color": self.inspector.text_stroke_color_button,
            "gradient.start_color": self.inspector.gradient_start_button,
            "gradient.end_color": self.inspector.gradient_end_button,
            "shadow.color": self.inspector.shadow_color_button,
        })
        bindings.update(self.inspector.visualizer.bindings())
        bindings.update(self.inspector.lyrics.bindings())
        bindings.update(self.inspector.level_meter.bindings())
        bindings.update(self.inspector.track_list.bindings())
        bindings.update(self.inspector.now_playing.bindings())
        bindings.update(self.inspector.album_disc.bindings())
        bindings.update(self.inspector.particle.bindings())
        bindings.update(self.inspector.typography.bindings())
        bindings.update(self.inspector.motion.bindings())
        # Text sources and drawable outlines share the legacy model field, but
        # expose it in separate, correctly named UI categories.
        bindings["text_color"] = (
            "outline_color", self.inspector.text_color_button, "color",
        )
        return bindings

