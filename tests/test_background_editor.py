from __future__ import annotations

import unittest

from app.inspector.editors import background_editor
from app.inspector.editors.base import MotionSection, TYPE_SPECIFIC_FIELD_KEYS
from app.models.source import Source, SourceType


class _Inspector:
    def __init__(self) -> None:
        self.visible: dict[str, bool] = {}

    def _set_field_visible(self, key: str, visible: bool) -> None:
        self.visible[key] = visible

    @staticmethod
    def _uses_primary_text_color(_source: Source) -> bool:
        return False

    @staticmethod
    def _hide_inactive_dependent_fields(_source: Source) -> None:
        return None

    @staticmethod
    def _refresh_property_tabs(_sources: list[Source]) -> None:
        return None


class BackgroundEditorTests(unittest.TestCase):
    def test_ambient_toggle_controls_all_detail_rows(self) -> None:
        inspector = _Inspector()
        source = Source(
            SourceType.BACKGROUND, "Background",
            background_mode="album_art", background_ambient=True,
            background_bass_reactive=True,
        )

        background_editor.edit(inspector, source)
        for key in (
            "background_ambient_style",
            "background_ambient_blur", "background_ambient_motion",
            "background_bass_reactive", "background_bass_strength",
        ):
            self.assertTrue(inspector.visible[key], key)
            self.assertIn(key, TYPE_SPECIFIC_FIELD_KEYS)

        source.background_ambient = False
        background_editor.edit(inspector, source)
        self.assertFalse(inspector.visible["background_ambient_style"])
        self.assertFalse(inspector.visible["background_ambient_blur"])
        self.assertFalse(inspector.visible["background_bass_strength"])

    def test_music_reactive_fields_are_shown_for_all_background_modes(self) -> None:
        for mode in ("color", "image", "album_art"):
            inspector = _Inspector()
            source = Source(SourceType.BACKGROUND, "Background", background_mode=mode)
            background_editor.edit(inspector, source)
            for key in MotionSection.REACTIVE_KEYS:
                self.assertTrue(inspector.visible[key], f"{mode}:{key}")

    def test_ambient_styles_round_trip_render_distinctly_and_pulse_with_bass(self) -> None:
        import numpy as np
        from PySide6.QtWidgets import QApplication
        from app.inspector.source_inspector import SourceInspector
        from app.models.source import BACKGROUND_AMBIENT_STYLES
        from app.preview.album_art import AMBIENT_STYLE_LABELS, _render_ambient_field
        from app.services.source_store import SourceStore
        from app.utils.i18n import Translator
        from app.widgets.visual_preset_combo import VisualPresetComboBox, _preview_icon

        self._app = QApplication.instance() or QApplication([])
        for style in BACKGROUND_AMBIENT_STYLES:
            src = Source(SourceType.BACKGROUND, "BG", background_ambient_style=style)
            self.assertEqual(Source.from_dict(src.to_dict()).background_ambient_style, style)
        legacy = Source(SourceType.BACKGROUND, "BG").to_dict()
        legacy.pop("background_ambient_style")
        self.assertEqual(Source.from_dict(legacy).background_ambient_style, "flow")
        invalid = Source(SourceType.BACKGROUND, "BG").to_dict()
        invalid["background_ambient_style"] = "invalid_style"
        with self.assertRaises(ValueError):
            Source.from_dict(invalid)

        palette = (
            ((18, 22, 36), 0.36), ((226, 72, 118), 0.28),
            ((54, 178, 240), 0.22), ((246, 196, 84), 0.14),
        )
        renders = {}
        for style in BACKGROUND_AMBIENT_STYLES:
            r_img = _render_ambient_field(palette, 160, 90, 20.0, 1.5, style=style)
            renders[style] = bytes(r_img.constBits())
        self.assertEqual(len(set(renders.values())), len(BACKGROUND_AMBIENT_STYLES))

        # Ink style with bass pulse must visibly expand/ripple the featured pigment color.
        ink_idle = _render_ambient_field(palette, 160, 90, 16.0, 1.5, style="ink", bass_pulse=0.0)
        ink_hit = _render_ambient_field(palette, 160, 90, 16.0, 1.5, style="ink", bass_pulse=1.2)
        fmt = ink_idle.Format.Format_RGBA8888
        idle_rgba = ink_idle.convertToFormat(fmt)
        hit_rgba = ink_hit.convertToFormat(fmt)
        a0 = np.frombuffer(idle_rgba.constBits(), dtype=np.uint8).copy().astype(np.float32)
        a1 = np.frombuffer(hit_rgba.constBits(), dtype=np.uint8).copy().astype(np.float32)
        self.assertGreater(float(np.mean(np.abs(a1 - a0))), 3.0)

        # Popup preview icons and renamed Bass reaction label.
        source = Source(SourceType.BACKGROUND, "BG", background_mode="album_art", background_ambient=True)
        thumbs = {}
        for style in AMBIENT_STYLE_LABELS:
            t_img = _preview_icon("ambient", style, 0.5, source).pixmap(112, 72).toImage()
            thumbs[style] = bytes(t_img.constBits())
        self.assertEqual(len(set(thumbs.values())), len(AMBIENT_STYLE_LABELS))

        store = SourceStore()
        tr = Translator()
        tr.set_language("ko")
        insp = SourceInspector(store, tr)
        self.addCleanup(insp.close)
        store.add(source)
        self.assertIsInstance(insp.background_ambient_style_combo, VisualPresetComboBox)
        self.assertEqual(insp.background_ambient_style_combo.preview_kind, "ambient")
        self.assertEqual(insp._form_labels["background_bass_reactive"].text(), "베이스 반응")
        tr.set_language("en")
        self.assertEqual(insp._form_labels["background_bass_reactive"].text(), "Bass reaction")

        # Ink bass pulse must evolve smoothly across color-cycle boundaries with zero hard flash.
        for boundary in (8.33, 12.50):
            pre = _render_ambient_field(palette, 120, 68, 16.0, boundary - 0.02, style="ink", bass_pulse=1.0).convertToFormat(fmt)
            post = _render_ambient_field(palette, 120, 68, 16.0, boundary + 0.02, style="ink", bass_pulse=1.0).convertToFormat(fmt)
            b0 = np.frombuffer(pre.constBits(), dtype=np.uint8).copy().astype(np.float32)
            b1 = np.frombuffer(post.constBits(), dtype=np.uint8).copy().astype(np.float32)
            self.assertLess(float(np.mean(np.abs(b1 - b0))), 2.5)

        # Saturation and hue_shift filters work in model, frame filter, and Inspector.
        from app.video.frame_filter import apply_color_filters
        gray = apply_color_filters(ink_hit, saturation=0.0).convertToFormat(fmt)
        ga = np.frombuffer(gray.constBits(), dtype=np.uint8).copy().reshape(90, 160, 4)
        self.assertLess(float(np.mean(np.abs(ga[:, :, 0].astype(float) - ga[:, :, 2].astype(float)))), 1.5)
        shifted = apply_color_filters(ink_hit, hue_shift=120.0).convertToFormat(fmt)
        sa = np.frombuffer(shifted.constBits(), dtype=np.uint8).copy().astype(np.float32)
        self.assertGreater(float(np.mean(np.abs(sa - a1))), 10.0)

        store.select(source.id)
        insp.saturation_spin.setValue(-40.0)
        insp.hue_shift_spin.setValue(60.0)
        updated = store.get(source.id)
        self.assertAlmostEqual(updated.saturation, -40.0)
        self.assertAlmostEqual(updated.hue_shift, 60.0)


if __name__ == "__main__":
    unittest.main()
