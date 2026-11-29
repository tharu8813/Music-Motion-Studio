"""Portable preset compatibility and malformed-file containment."""
import copy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from app.models.source import Source, SourceType
from app.presets.user_preset_service import PRESET_SUFFIX, UserPresetError, UserPresetService


class UserPresetCompatibilityTests(unittest.TestCase):
    def test_legacy_import_export_reimport_preserves_style_and_creates_fresh_ids(self):
        source = Source(SourceType.LYRICS, "가사", subtitle_animation="rise")
        entry = source.to_dict()
        entry.update(subtitle_advanced_enabled=False,
                     subtitle_advanced_categories=["motion"],
                     subtitle_advanced_settings={"subtitle_animation": "cascade"})
        payload = {"format": "playlist-canvas-preset", "name": "이전 프리셋",
                   "source_width": 1080, "source_height": 1920, "sources": [entry]}
        with TemporaryDirectory() as raw:
            root = Path(raw)
            incoming = root / "legacy.json"
            incoming.write_text(json.dumps(payload), encoding="utf-8")
            original = incoming.read_bytes()
            with patch.object(UserPresetService, "directory", return_value=root / "presets"):
                preset = UserPresetService.import_from(incoming)
                exported = root / "exported.json"
                UserPresetService.export_to(preset.identifier, exported)
                again = UserPresetService.import_from(exported)
                self.assertEqual((again.source_width, again.source_height), (1080, 1920))
                self.assertEqual(again.name("ko"), "이전 프리셋")
                first, second = preset.builder()[0], again.builder()[0]
                self.assertNotEqual(first.id, second.id)
                expected, actual = first.to_dict(), second.to_dict()
                expected.pop("id")
                actual.pop("id")
                self.assertEqual(actual, expected)
                self.assertEqual(first.subtitle_advanced_categories, [])
                first.subtitle_advanced_settings["subtitle_animation"] = "rise"
                self.assertEqual(preset.builder()[0].subtitle_advanced_settings,
                                 {"subtitle_animation": "cascade"})
                self.assertEqual(len(UserPresetService.all()), 2)
            self.assertEqual(incoming.read_bytes(), original)

    def test_invalid_presets_are_skipped_and_import_does_not_create_files(self):
        valid = {"format": "playlist-canvas-preset", "version": 1, "name": "Valid",
                 "sources": [Source(SourceType.TEXT, "Title").to_dict()]}
        variants = [{"version": 99}, {"sources": [None]}, {"sources": [{}]},
                    {"source_width": [1]}, {"source_height": -1},
                    {"source_width": float("nan")}]
        with TemporaryDirectory() as raw:
            root = Path(raw)
            stored = root / "presets"
            stored.mkdir()
            good = stored / ("good" + PRESET_SUFFIX)
            good.write_text(json.dumps(valid), encoding="utf-8")
            with patch.object(UserPresetService, "directory", return_value=stored):
                for index, changes in enumerate(variants):
                    with self.subTest(changes=changes):
                        payload = copy.deepcopy(valid)
                        payload.update(changes)
                        bad = stored / (f"bad-{index}" + PRESET_SUFFIX)
                        bad.write_text(json.dumps(payload), encoding="utf-8")
                        before = set(stored.iterdir())
                        with self.assertRaises(UserPresetError):
                            UserPresetService.import_from(bad)
                        self.assertEqual(set(stored.iterdir()), before)
                        self.assertEqual([p.name("en") for p in UserPresetService.all()], ["Valid"])


if __name__ == "__main__":
    unittest.main()
