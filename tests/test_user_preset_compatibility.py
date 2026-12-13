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

    def test_video_preset_roundtrip_preserves_render_properties_without_orphan_groups(self):
        from contextlib import ExitStack
        from app.animation.custom_motion import CustomMotion, MotionPoint
        from app.animation.keyframes import Keyframe, KeyframeAnimation
        from app.models.project import ProjectDocument, ProjectSettings, CanvasSettings
        from app.services.project_service import ProjectService
        from app.ui.main_window import MainWindow

        source = Source(SourceType.VIDEO, "Video", x=40, y=20, width=240, height=120,
                        group_id="old-project-group", video_paths=["external.mp4"],
                        image_fit_mode="cover", mask_shape="heart", blur=6,
                        brightness=15, contrast=-20, video_saturation=.65,
                        flip_horizontal=True, rotation=15, opacity=.75,
                        animation_in="custom", animation_out="flip",
                        animation_in_duration=.5, animation_out_duration=.8,
                        loop_motion="wobble", loop_motion_period=1.3, loop_motion_amount=1.5)
        source.shadow.enabled = True
        source.shadow.offset_x, source.shadow.offset_y = 12, 8
        source.custom_intro_keyframes = CustomMotion((
            MotionPoint(0, dx=-12, scale=.8, opacity=0, interpolation="linear"),
            MotionPoint(1, dx=12, scale=1.1, rotation=10, opacity=.8),
        ))
        source.keyframes = KeyframeAnimation(global_curves={
            "rotation": [Keyframe(0, 90, "linear"), Keyframe(2, -30, "ease_in_out")],
            "opacity": [Keyframe(0, .5, "linear"), Keyframe(2, .9, "linear")],
        })
        source = Source.from_dict(source.to_dict())
        original = source.to_dict()
        def comparable(item):
            data = item.to_dict()
            data.pop("id")
            return data

        with TemporaryDirectory() as raw, ExitStack() as cleanup:
            cleanup.enter_context(patch("app.services.project_service.gettempdir", return_value=raw))
            cleanup.callback(ProjectService.release_cache_locks)
            root = Path(raw)
            legacy = root / "legacy.json"
            legacy.write_text(json.dumps({
                "format":"playlist-canvas-preset", "version":1, "name":"Legacy video",
                "source_width":320, "source_height":180, "sources":[original],
            }), encoding="utf-8")
            legacy_bytes = legacy.read_bytes()
            with patch.object(UserPresetService, "directory", return_value=root/"presets"):
                saved = UserPresetService.save("Video", [source], 320, 180)
                imported = UserPresetService.import_from(legacy)
                exported = root / "portable.json"
                UserPresetService.export_to(imported.identifier, exported)
                again = UserPresetService.import_from(exported)
                expected = comparable(source)
                expected["group_id"] = None
                ids = {source.id}
                for preset in (saved, imported, again, *UserPresetService.all()):
                    first, second = preset.builder()[0], preset.builder()[0]
                    for item in (first, second):
                        self.assertNotIn(item.id, ids)
                        ids.add(item.id)
                        self.assertEqual(comparable(item), expected)
                    first.shadow.offset_x = 99
                    self.assertEqual(comparable(preset.builder()[0]), expected)
                    adapted = MainWindow._preset_sources_for_canvas(preset,320,180)
                    self.assertEqual(comparable(adapted[0]), expected)
                    document = ProjectDocument(sources=adapted, canvas=CanvasSettings(320,180),
                        settings=ProjectSettings(content_mode="reference"))
                    path = ProjectService.save(root/"applied.pvsproj", document)
                    loaded = ProjectService.load(path)
                    self.assertEqual(comparable(loaded.sources[0]), expected)
                self.assertIsNone(json.loads(exported.read_text("utf-8"))["sources"][0]["group_id"])
            self.assertEqual(source.to_dict(), original)
            self.assertEqual(legacy.read_bytes(), legacy_bytes)

    def test_portrait_adaptation_scales_custom_travel_and_all_position_banks(self):
        from app.animation.custom_motion import CustomMotion, MotionPoint
        from app.animation.keyframes import Keyframe, KeyframeAnimation
        from app.ui.main_window import MainWindow

        source = Source(SourceType.VIDEO, "Video", x=100, y=60, width=200, height=100,
                        animation_in="custom", animation_out="custom")
        source.custom_intro_keyframes = CustomMotion((
            MotionPoint(0, dx=-80, dy=40, opacity=0),
            MotionPoint(1, dx=20, dy=0),
        )).with_key("dx", .5, value=30, interpolation="linear", custom=True)
        source.custom_outro_keyframes = CustomMotion((
            MotionPoint(0, dx=20), MotionPoint(1, dx=80, dy=-40, opacity=0),
        )).with_key("dy", .5, value=-20).set_field_enabled("dy", False)
        banks = {"x": [Keyframe(0,100),Keyframe(1,120)],
                 "y": [Keyframe(0,60),Keyframe(1,80)],
                 "rotation": [Keyframe(0,15),Keyframe(1,45)]}
        source.keyframes = KeyframeAnimation(global_curves=copy.deepcopy(banks),
            single_track_curves={"track-a":copy.deepcopy(banks)},
            per_track_curves={"track-b":copy.deepcopy(banks)})
        source = Source.from_dict(source.to_dict())
        original = source.to_dict()
        with TemporaryDirectory() as raw, patch.object(UserPresetService, "directory",
                                                        return_value=Path(raw)):
            preset = UserPresetService.save("Motion", [source], 800, 400)
            authored = preset.builder()[0]
            adapted = MainWindow._preset_sources_for_canvas(preset,400,800)[0]
            # Uniform source size factor .5; centres follow x=.5, y=2.
            self.assertEqual((adapted.x, adapted.y, adapted.width, adapted.height),
                             (50,195,100,50))
            for before, after in ((authored.keyframes.global_curves, adapted.keyframes.global_curves),
                                  (authored.keyframes.single_track_curves["track-a"],
                                   adapted.keyframes.single_track_curves["track-a"]),
                                  (authored.keyframes.per_track_curves["track-b"],
                                   adapted.keyframes.per_track_curves["track-b"])):
                self.assertEqual([k.value for k in after["x"]],[50,60])
                self.assertEqual([k.value for k in after["y"]],[195,235])
                self.assertEqual(before["rotation"],after["rotation"])
            for before, after in ((authored.custom_intro_keyframes,adapted.custom_intro_keyframes),
                                  (authored.custom_outro_keyframes,adapted.custom_outro_keyframes)):
                for progress in (0,.25,.5,.75,1):
                    old, new = before.at(progress), after.at(progress)
                    self.assertAlmostEqual(new.dx,old.dx*.5)
                    self.assertAlmostEqual(new.dy,old.dy*.5)
                    self.assertEqual((new.scale,new.rotation,new.opacity),
                                     (old.scale,old.rotation,old.opacity))
            self.assertFalse(adapted.custom_outro_keyframes.field_enabled("dy"))
            self.assertEqual(adapted.custom_outro_keyframes.keys("dy")[1].value,-10)
            self.assertEqual(adapted.custom_intro_keyframes.curves[0].custom_segments,(.5,))
            self.assertEqual(Source.from_dict(adapted.to_dict()).to_dict(),adapted.to_dict())
            self.assertEqual(source.to_dict(),original)

    def test_track_bound_preset_keeps_drafts_and_warns_without_rebinding(self):
        from dataclasses import replace
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        from app.animation.keyframes import Keyframe, KeyframeAnimation, evaluate, missing_active_track_ids
        from app.models.playlist import PlaylistTrack
        from app.ui.main_window import MainWindow
        from app.utils.i18n import Language

        source = Source(SourceType.VIDEO, "Video", x=100, y=60, width=200, height=100)
        source.keyframes = KeyframeAnimation(mode="per_track", target_track_id="old",
            global_curves={"x": [Keyframe(0, 12)]},
            single_track_curves={"old": {"x": [Keyframe(0, 30)]}},
            per_track_curves={"old": {"x": [Keyframe(0, 50)]},
                              "kept": {"x": [Keyframe(0, 70)]},
                              "empty": {}})
        original = copy.deepcopy(source.to_dict())
        tracks = [PlaylistTrack("new.wav", "Same title", id="new", duration_seconds=5),
                  PlaylistTrack("kept.wav", "Kept", id="kept", duration_seconds=5)]
        ids = {track.id for track in tracks}
        with TemporaryDirectory() as raw, patch.object(UserPresetService, "directory",
                                                        return_value=Path(raw)):
            preset = UserPresetService.save("Track motion", [source], 800, 400)
            authored = preset.builder()[0]
            self.assertEqual(missing_active_track_ids(authored, ids), {"old"})
            self.assertEqual(evaluate(authored, 1, "new", 1), {})
            self.assertEqual(evaluate(authored, 1, "kept", 1), {"x": 70})
            self.assertEqual(evaluate(authored, 1, "old", 1), {"x": 50})
            for mode, expected in (("single_track", {"old"}), ("global", set())):
                item = replace(authored, keyframes=replace(authored.keyframes, mode=mode))
                self.assertEqual(missing_active_track_ids(item, ids), expected)
                if mode == "single_track":
                    self.assertEqual(evaluate(item, 1, "new", 1), {})
                    self.assertEqual(evaluate(item, 1, "kept", 1), {})
            self.assertFalse(missing_active_track_ids(
                replace(authored, keyframes=replace(authored.keyframes, enabled=False)), ids))
            self.assertFalse(missing_active_track_ids(replace(authored, animation_in="custom"), ids))

            # Exercise the actual apply handler without creating a live Qt window.
            for language in (Language.KOREAN, Language.ENGLISH):
                window = MagicMock()
                window.translator = SimpleNamespace(language=language)
                window.playlist_service.tracks = tracks
                window.canvas.scene_model.artboard_rect.width.return_value = 800
                window.canvas.scene_model.artboard_rect.height.return_value = 400
                window._preset_sources_for_canvas.side_effect = MainWindow._preset_sources_for_canvas
                MainWindow._apply_preset(window, preset)
                applied = window.store.replace.call_args.args[0][0]
                self.assertEqual(applied.keyframes, authored.keyframes)
                self.assertEqual(evaluate(applied, 1, "new", 1), {})
                self.assertEqual(evaluate(applied, 1, "kept", 1), {"x": 70})
                message, timeout = window.statusBar.return_value.showMessage.call_args.args
                self.assertIn("1", message)
                self.assertIn("적용되지 않습니다" if language is Language.KOREAN else "retained but inactive",
                              message)
                self.assertEqual(timeout, 8000)
                self.assertEqual([track.id for track in window.playlist_service.tracks], ["new", "kept"])
                window.playlist_service.tracks = tracks + [
                    PlaylistTrack("old.wav", "Original", id="old", duration_seconds=5)]
                MainWindow._apply_preset(window, preset)
                self.assertEqual(window.statusBar.return_value.showMessage.call_args.args[1], 4000)
            self.assertEqual(preset.builder()[0].keyframes, authored.keyframes)
            self.assertEqual(source.to_dict(), original)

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
