"""Screen effect editing, clock and full-frame presentation regressions."""
import unittest

from tests.main_window_base import MainWindowTestCase
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QImage

from app.dialogs.export_preview_dialog import ExportPreviewDialog, TIMELINE_SCALE
from app.models.playlist import PlaylistTrack
from app.models.source import FLASH_FIELDS, Source, SourceType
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
