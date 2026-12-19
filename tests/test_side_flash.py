"""Screen effect editing, clock and full-frame presentation regressions."""
import unittest

from tests.main_window_base import MainWindowTestCase
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QImage

from app.dialogs.export_preview_dialog import ExportPreviewDialog, TIMELINE_SCALE
from app.models.playlist import PlaylistTrack
from app.models.source import (
    FLASH_FIELDS, SCREEN_EFFECT_DEFAULTS, SCREEN_EFFECT_PARAM_FIELDS,
    SCREEN_EFFECT_TYPES, SCREEN_EFFECT_Z_BASE, Source, SourceType,
)
from app.preview.screen_effects import apply_screen_effect, apply_screen_effects
from app.preview.side_flash import apply_flash, flash_state


class SideFlashTests(unittest.TestCase):
    def test_clock_and_controls(self):
        fx = Source(SourceType.SCREEN_EFFECT, "Flash")
        self.assertEqual(tuple(getattr(fx, k) for k in FLASH_FIELDS), (75, 50, 50, 76, 20, 33, 70))
        self.assertEqual(Source.from_dict(fx.to_dict()), fx)
        with self.assertRaises(ValueError):
            Source.from_dict(fx.to_dict() | {"flash_glow": 101})
        self.assertEqual(flash_state(fx, 12/30), flash_state(fx, 24/60))
        self.assertGreater(flash_state(fx, .4)[2], flash_state(fx, 0)[2])
        fx.flash_strength = 0
        self.assertEqual(flash_state(fx, .4)[:2], (0, 0))
        fx.flash_range = 0
        self.assertEqual(flash_state(fx, .4)[2], 0)
        fx.flash_range, fx.flash_glow = 76, 0
        self.assertEqual(flash_state(fx, .4)[2], 0)

    def test_bloom_responds_to_content_and_leaves_base_unchanged(self):
        fx = Source(SourceType.SCREEN_EFFECT, "Flash", flash_strength=0, flash_texture=0)
        base = QImage(320, 180, QImage.Format.Format_RGB32)
        base.fill(QColor("black"))
        for y in range(60, 120):
            for x in range(30, 80):
                base.setPixelColor(x, y, QColor("white"))
        original = base.copy()
        image = apply_flash(base, fx, .4)
        self.assertEqual(base, original)
        self.assertGreater(image.pixelColor(83, 90).red(), image.pixelColor(250, 90).red())
        fx.visible = False
        self.assertEqual(apply_flash(base, fx, .4), original)

    def test_camera_shift_uses_subpixel_bilinear_interpolation(self):
        fx = Source(
            SourceType.SCREEN_EFFECT, "Flash",
            flash_filter=0, flash_strength=50, flash_glow=0, flash_texture=0,
        )
        base = QImage(320, 180, QImage.Format.Format_RGB32)
        base.fill(QColor("black"))
        for y in range(180):
            for x in range(160, 320):
                base.setPixelColor(x, y, QColor("white"))
        # Choose a timestamp where |dx * w| has a clear fractional component (< 1 px).
        t = 0.2
        dx, _dy, _bloom, _tick = flash_state(fx, t)
        self.assertGreater(abs(dx * 320), 0.1)
        self.assertLess(abs(dx * 320), 0.9)
        shifted = apply_flash(base, fx, t)
        edge_values = [shifted.pixelColor(x, 90).red() for x in range(158, 163)]
        self.assertTrue(
            any(10 < value < 245 for value in edge_values),
            f"Expected sub-pixel blended edge, got {edge_values}",
        )


class ScreenEffectWorkspaceTests(MainWindowTestCase):
    def test_fixed_layer_and_editor(self):
        window = self.window
        store = window.store
        window._add_source(SourceType.SCREEN_EFFECT)
        fx = store.selected
        self.assertEqual(fx.name, "화면 효과")
        board = window.canvas.scene_model.artboard_rect
        self.assertEqual((fx.x, fx.y, fx.width, fx.height), (0, 0, board.width(), board.height()))
        panel = window.layer_panel
        panel.refresh()
        row = panel.tree.topLevelItem(0)
        self.assertFalse(row.flags() & Qt.ItemFlag.ItemIsDragEnabled)
        self.assertFalse(panel.down_button.isEnabled())
        self.assertEqual(row.data(0, Qt.ItemDataRole.UserRole), fx.id)
        window.inspector.flash_controls["flash_filter"].setValue(30)
        self.assertEqual(fx.flash_filter, 30)
        tabs = window.inspector.property_tabs
        self.assertEqual([tabs.tabText(i) for i in range(tabs.count()) if tabs.isTabVisible(i)], ["측면 플래시"])
        store.update(fx.id, x=21, width=20, scale=.5, z_index=-1)
        self.assertEqual((fx.x, fx.width, fx.scale), (0, board.width(), 1))
        window._add_source(SourceType.TEXT)
        text = store.selected
        store.move_layers_to_edge([fx.id], False)
        store.move_layers_to_edge([text.id], True)
        store.reorder_layers([text.id, fx.id])
        self.assertIs(store.sources()[-1], fx)
        self.assertGreater(fx.z_index, text.z_index)
        self.assertTrue(window.inspector.flash_controls["flash_filter"].parentWidget().isHidden())
        window._resize_project_canvas((1280, 720), (720, 1280), False)
        self.assertEqual((store.get(fx.id).width, store.get(fx.id).height), (720, 1280))

    def test_static_scene_changes_over_time_and_seek_reproduces_frame(self):
        window = self.window
        window.store.replace([Source(SourceType.BACKGROUND, "Base", width=1280, height=720,
                                     fill_color="#918F7F")])
        window._add_source(SourceType.SCREEN_EFFECT)
        preview = ExportPreviewDialog(
            window.canvas.scene_model, [PlaylistTrack("test.wav", "Track", duration_seconds=4)],
            window.translator, parent=window, preferred_backend="cpu",
        )
        self.addCleanup(preview._stop_preview)
        preview.refresh_preview()
        first = preview._image.copy()
        self.assertFalse(first.isNull())
        preview.timeline.setValue(round(.4*TIMELINE_SCALE))
        preview.refresh_preview()
        self.assertNotEqual(preview._image, first)
        preview.timeline.setValue(0)
        preview.refresh_preview()
        self.assertEqual(preview._image, first)

    def test_screen_effect_can_be_deleted_and_duplicated(self):
        window = self.window
        store = window.store
        window._add_source(SourceType.SCREEN_EFFECT)
        fx = store.selected
        self.assertIsNotNone(fx)
        fx_id = fx.id

        # Duplicate works for screen effects
        window._duplicate_selected_sources()
        effects = [s for s in store.sources() if s.is_screen_effect]
        self.assertEqual(len(effects), 2)

        # Delete via delete_action removes the selected screen effect
        store.select(fx_id)
        window.delete_action.trigger()
        self.assertIsNone(store.get(fx_id))
        remaining = [s for s in store.sources() if s.is_screen_effect]
        self.assertEqual(len(remaining), 1)

        # Locked screen effect is protected from deletion
        rem_id = remaining[0].id
        store.update(rem_id, locked=True)
        window._delete_selected_sources()
        self.assertIsNotNone(store.get(rem_id))

        # Unlock and delete via LayerPanel delete_button
        store.update(rem_id, locked=False)
        store.select(rem_id)
        window.layer_panel.refresh()
        self.assertTrue(window.layer_panel.delete_button.isEnabled())
        window.layer_panel.delete_button.click()
        self.assertIsNone(store.get(rem_id))
        self.assertEqual(window.canvas._screen_effects, ())

    def test_switch_effect_type_stack_and_reorder(self):
        window = self.window
        store = window.store
        window._add_source(SourceType.TEXT)
        text = store.selected
        window._add_source(SourceType.SCREEN_EFFECT)
        fx1 = store.selected
        self.assertEqual(fx1.screen_effect_type, "side_flash")

        # Stack another screen effect and switch its type via combo box
        window._add_source(SourceType.SCREEN_EFFECT)
        fx2 = store.selected
        self.assertIsNot(fx2, fx1)
        self.assertTrue(fx2.is_screen_effect)
        vig_idx = window.inspector.screen_effect_type_combo.findData("vignette")
        self.assertGreaterEqual(vig_idx, 0)
        window.inspector.screen_effect_type_combo.setCurrentIndex(vig_idx)
        self.assertEqual(fx2.screen_effect_type, "vignette")
        self.assertGreater(fx2.z_index, fx1.z_index)
        self.assertGreaterEqual(fx1.z_index, SCREEN_EFFECT_Z_BASE)
        self.assertGreater(fx1.z_index, text.z_index)

        # Inspector switches controls and tab label for non-flash effects
        self.assertTrue(window.inspector.flash_controls["flash_filter"].parentWidget().isHidden())
        self.assertFalse(window.inspector.screen_effect_controls["screen_effect_intensity"].parentWidget().isHidden())

        # Reordering stacked screen effects works while staying above regular layers
        window.layer_panel.refresh()
        self.assertTrue(window.layer_panel.down_button.isEnabled())
        self.assertFalse(window.layer_panel.up_button.isEnabled())
        window.layer_panel.down_button.click()
        effects_after = [s for s in store.sources() if s.is_screen_effect]
        self.assertEqual([s.id for s in effects_after], [fx2.id, fx1.id])
        self.assertGreater(fx2.z_index, text.z_index)

        # Switch effect type via combo box
        store.select(fx1.id)
        idx = window.inspector.screen_effect_type_combo.findData("vhs_retro")
        self.assertGreaterEqual(idx, 0)
        window.inspector.screen_effect_type_combo.setCurrentIndex(idx)
        self.assertEqual(fx1.screen_effect_type, "vhs_retro")
        self.assertEqual(
            tuple(getattr(fx1, k) for k in SCREEN_EFFECT_PARAM_FIELDS),
            SCREEN_EFFECT_DEFAULTS["vhs_retro"],
        )


class MultiScreenEffectTests(unittest.TestCase):
    def _sample_image(self) -> QImage:
        img = QImage(160, 90, QImage.Format.Format_RGB32)
        img.fill(QColor(24, 30, 42))
        for y in range(20, 70):
            for x in range(30, 130):
                img.setPixelColor(x, y, QColor(220, 180, 140) if (x + y) % 16 < 8 else QColor(60, 120, 210))
        return img

    def test_all_effect_types_validate_and_render(self):
        base = self._sample_image()
        original = base.copy()
        for effect_type in SCREEN_EFFECT_TYPES:
            intensity, size, softness, speed = SCREEN_EFFECT_DEFAULTS[effect_type]
            fx = Source(
                SourceType.SCREEN_EFFECT, f"FX-{effect_type}",
                screen_effect_type=effect_type,
                screen_effect_intensity=intensity,
                screen_effect_size=size,
                screen_effect_softness=softness,
                screen_effect_speed=speed,
            )
            self.assertEqual(Source.from_dict(fx.to_dict()), fx)
            out1 = apply_screen_effect(base, fx, 0.4)
            out2 = apply_screen_effect(base, fx, 0.4)
            self.assertEqual(base, original)
            self.assertEqual(out1, out2)
            self.assertNotEqual(out1, original, f"{effect_type} did not modify frame")
            fx.visible = False
            self.assertEqual(apply_screen_effect(base, fx, 0.4), original)

        with self.assertRaises(ValueError):
            Source.from_dict(Source(SourceType.SCREEN_EFFECT, "Bad").to_dict() | {"screen_effect_type": "unknown"})
        with self.assertRaises(ValueError):
            Source.from_dict(Source(SourceType.SCREEN_EFFECT, "Bad").to_dict() | {"screen_effect_intensity": 101})

    def test_stacked_effects_compose_sequentially(self):
        base = self._sample_image()
        fx_vig = Source(SourceType.SCREEN_EFFECT, "Vignette", screen_effect_type="vignette", screen_effect_intensity=70)
        fx_crt = Source(SourceType.SCREEN_EFFECT, "CRT", screen_effect_type="crt_scanlines", screen_effect_intensity=70)
        only_vig = apply_screen_effect(base, fx_vig, 0.3)
        only_crt = apply_screen_effect(base, fx_crt, 0.3)
        stacked = apply_screen_effects(base, (fx_vig, fx_crt), 0.3)
        self.assertNotEqual(stacked, only_vig)
        self.assertNotEqual(stacked, only_crt)
