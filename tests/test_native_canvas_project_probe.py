"""Isolated genuine-project Qt->NVENC packet timeline validation.

All tests work without NVIDIA hardware. The FFmpeg regression exercises
the same lossless reference PNG and H264 parity checker as the RTX test.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from app.services.project_service import ProjectService
from app.animation.keyframes import Keyframe, evaluate as evaluate_keyframes
from app.models.playlist import PlaylistTrack
from app.models.project import CanvasSettings, ProjectDocument, ProjectSettings
from app.models.source import Source, SourceType
from tools.native_canvas_project_probe import (
    capture_project, resolve_project_frame, validate_project_for_gpu_capture,
    main as project_probe_main, unsupported_visible_sources,
)
from tools.native_canvas_timeline_probe import (
    TimelineValidationError, load_timeline, verify_video_parity,
)


def project_fixture() -> ProjectDocument:
    def words(label: str, start: float, end: float) -> dict:
        return {
            "start": start, "end": end, "text": label, "format": "ttml",
            "words": [{"start": start, "end": end, "offset": 0, "text": label}],
        }

    document = ProjectDocument(
        canvas=CanvasSettings(width=1280, height=720),
        settings=ProjectSettings(title="Actual project video path"),
        sources=[
            Source(SourceType.SHAPE, "Opaque background",
                   x=0, y=0, width=1280, height=720, z_index=0,
                   fill_color="#1C2C47"),
            Source(SourceType.PROGRESS_BAR, "Progress from actual track clock",
                   x=140, y=560, width=1020, height=42, z_index=3,
                   progress_mode="track"),
            Source(SourceType.TEXT, "Actual playlist track title",
                   x=130, y=140, width=1020, height=110, z_index=4,
                   text="%title%", font_size=54, fill_color="#FFFFFF"),
            Source(SourceType.LYRICS, "Actual TTML lyric source",
                   x=130, y=260, width=1020, height=230, z_index=5,
                   subtitle_animation="none", subtitle_intro_enabled=False,
                   subtitle_intro_midtrack=False,
                   subtitle_karaoke_enabled=True, subtitle_context_lines=0,
                   subtitle_next_lines=0, font_size=34,
                   fill_color="#FFFFFF"),
        ],
        playlist=[
            PlaylistTrack("", "First", duration_seconds=0.5, lyrics=[
                words("Old", 0.0, 0.49),
            ]),
            PlaylistTrack("", "Second", duration_seconds=0.5, lyrics=[
                words("Overlap long", 0.0, 0.3),
                words("Overlap short", 1/60, 0.12),
            ]),
        ],
    )
    # An actual persisted global transform curve must survive loading and
    # be evaluated from the absolute compiled timeline clock.
    document.sources[1].keyframes.global_curves["x"] = [
        Keyframe(0.0, 140.0, "linear"),
        Keyframe(1.0, 340.0, "linear"),
    ]
    return document


class RealProjectCaptureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_frame_ownership_advances_at_track_boundary(self):
        project = project_fixture()
        plan = None
        first = resolve_project_frame(project, 29 / 60, plan=plan)
        second = resolve_project_frame(project, 30 / 60, plan=plan)
        self.assertEqual(first["track"].title, "First")
        self.assertEqual(second["track"].title, "Second")
        self.assertEqual(first["track_number"], 1)
        self.assertEqual(second["track_number"], 2)
        self.assertAlmostEqual(second["track_elapsed_seconds"], 0)
        with self.assertRaisesRegex(TimelineValidationError, "playlist presentation gap"):
            resolve_project_frame(project, 1.01)

    def test_project_keyframe_is_evaluated_on_absolute_audio_clock(self):
        project = project_fixture()
        source = project.sources[1]
        self.assertTrue(source.keyframes.animated)
        earlier = resolve_project_frame(project, 29 / 60)
        later = resolve_project_frame(project, 30 / 60)
        x1 = evaluate_keyframes(
            source, earlier["timeline_seconds"], earlier["track"].id,
            earlier["track_elapsed_seconds"],
        )["x"]
        x2 = evaluate_keyframes(
            source, later["timeline_seconds"], later["track"].id,
            later["track_elapsed_seconds"],
        )["x"]
        self.assertAlmostEqual(x1, 140 + 200 * 29 / 60, places=4)
        self.assertAlmostEqual(x2, 240.0, places=4)
        self.assertGreater(x2, x1)

    def test_real_project_source_and_lyric_clock_capture(self):
        with TemporaryDirectory() as tmp:
            project = project_fixture()
            path = Path(tmp) / "project.pvsproj"
            ProjectService.save(path, project)
            output = Path(tmp) / "frames"
            source = path.read_bytes()
            timeline = capture_project(
                path, output, start_seconds=28 / 60,
                frames=6, fps=60, scale=0.25,
            )
            doc, refs = load_timeline(timeline)
            self.assertEqual(doc["kind"], "project_timeline")
            self.assertEqual((doc["width"], doc["height"]), (320, 180))
            self.assertEqual(len(refs), 6)
            self.assertEqual([f["track_number"] for f in doc["frames"]],
                             [1, 1, 2, 2, 2, 2])
            self.assertEqual(
                doc["frames"][3]["lyric_states"][0]["active_cue_indices"],
                [0, 1],
            )
            self.assertEqual(len({
                f["reference_sha256"] for f in doc["frames"]
            }), 6)
            self.assertEqual(source, path.read_bytes())
            with self.assertRaisesRegex(TimelineValidationError, "Refusing nonempty"):
                capture_project(path, output, start_seconds=28 / 60,
                                frames=6, scale=0.25)

    def test_reject_unsupported_dynamic_sources_and_automix(self):
        project = project_fixture()
        project.sources.append(Source(SourceType.VIDEO, "Video source"))
        with self.assertRaisesRegex(TimelineValidationError, "dynamic sources"):
            validate_project_for_gpu_capture(project, scale=0.25)
        project.sources.pop()
        project.settings.transition_mode = "automix"
        with self.assertRaisesRegex(TimelineValidationError, "transition_mode=none"):
            validate_project_for_gpu_capture(project, scale=0.25)

    def test_canvas_only_explicitly_omits_audio_visualizer_and_particles(self):
        with TemporaryDirectory() as tmp:
            project = project_fixture()
            visualizer = Source(
                SourceType.AUDIO_VISUALIZER, "Giggles spectrum",
                z_index=12, width=800, height=130,
            )
            particles = Source(
                SourceType.PARTICLE_OVERLAY, "Giggles particles",
                z_index=22, width=1280, height=720,
            )
            project.sources.extend([visualizer, particles])
            source = Path(tmp) / "real-project.pvsproj"
            ProjectService.save(source, project)
            snapshot = source.read_bytes()
            with self.assertRaisesRegex(
                TimelineValidationError, "audio_visualizer, particle_overlay"
            ):
                capture_project(
                    source, Path(tmp) / "strict", frames=6, scale=0.25,
                )
            self.assertFalse((Path(tmp) / "strict").exists())
            timeline = capture_project(
                source, Path(tmp) / "partial",
                frames=6, scale=0.25, source_policy="canvas-only",
            )
            meta, references = load_timeline(timeline)
            self.assertEqual(meta["capture_scope"], "partial_canvas_only")
            self.assertEqual(meta["excluded_source_count"], 2)
            self.assertEqual(
                {x["source_type"] for x in meta["excluded_sources"]},
                {"audio_visualizer", "particle_overlay"},
            )
            self.assertEqual(meta["source_count"], 4)
            self.assertFalse(meta["full_project_visual_parity_verified"])
            self.assertEqual(len(references), 6)
            self.assertEqual(source.read_bytes(), snapshot)
            frame = json.loads((timeline.parent / "frame-0000.json").read_text("utf8"))
            self.assertEqual(len(frame["layers"]), 2)

    def test_capture_failure_never_launches_native_rust(self):
        with TemporaryDirectory() as tmp:
            project = project_fixture()
            project.sources.append(
                Source(SourceType.AUDIO_VISUALIZER, "Spectrum")
            )
            source = Path(tmp) / "project.pvsproj"
            ProjectService.save(source, project)
            with mock.patch(
                "tools.native_canvas_project_probe.subprocess.run"
            ) as runner:
                rc = project_probe_main([
                    "--project", str(source),
                    "--output-dir", str(Path(tmp) / "out"),
                    "--encode-and-verify",
                ])
                self.assertEqual(rc, 1)
                runner.assert_not_called()
            self.assertFalse((Path(tmp) / "out").exists())

    def test_invalid_exclusion_disclosure_is_rejected(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "project.pvsproj"
            project = project_fixture()
            project.sources.append(
                Source(SourceType.PARTICLE_OVERLAY, "Particles")
            )
            ProjectService.save(path, project)
            timeline = capture_project(
                path, Path(tmp) / "frames",
                frames=6, scale=0.25, source_policy="canvas-only",
            )
            meta = json.loads(timeline.read_text("utf8"))
            meta["excluded_sources"][0]["reason"] = "silently_skipped"
            timeline.write_text(json.dumps(meta), encoding="utf8")
            with self.assertRaisesRegex(
                TimelineValidationError, "Invalid excluded source metadata"
            ):
                load_timeline(timeline)

    def test_tampered_project_clock_rejected(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "source.pvsproj"
            ProjectService.save(path, project_fixture())
            timeline = capture_project(
                path, Path(tmp) / "frames",
                start_seconds=28 / 60, frames=4, scale=0.25,
            )
            original = json.loads(timeline.read_text("utf8"))
            tampered = dict(original)
            tampered["frames"] = [dict(f) for f in original["frames"]]
            tampered["frames"][2]["track_elapsed_seconds"] = 15
            timeline.write_text(json.dumps(tampered), encoding="utf8")
            with self.assertRaisesRegex(TimelineValidationError, "Compiled project timeline"):
                load_timeline(timeline)


class ProjectSoftwareH264ParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.ffmpeg = os.environ.get("PLAYLIST_CANVAS_TEST_FFMPEG") or shutil.which("ffmpeg")
        if not cls.ffmpeg:
            raise unittest.SkipTest("Requires FFmpeg")
        adjacent = Path(cls.ffmpeg).with_name(
            "ffprobe.exe" if os.name == "nt" else "ffprobe",
        )
        cls.ffprobe = str(adjacent) if adjacent.is_file() else shutil.which("ffprobe")
        if not cls.ffprobe:
            raise unittest.SkipTest("Requires ffprobe")

    def test_project_source_title_lyrics_and_clock_survive_h264(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "project.pvsproj"
            ProjectService.save(path, project_fixture())
            directory = Path(tmp) / "frames"
            timeline = capture_project(
                path, directory, start_seconds=28 / 60,
                frames=6, fps=60, scale=0.25,
            )
            video = directory / "software.h264"
            result = subprocess.run([
                self.ffmpeg, "-v", "error", "-nostdin", "-y",
                "-framerate", "60", "-i", str(directory / "reference-%04d.png"),
                "-frames:v", "6", "-c:v", "libx264",
                "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-x264-params",
                "bframes=0:colorprim=bt709:transfer=bt709:colormatrix=bt709:fullrange=on",
                "-color_range", "pc", "-colorspace", "bt709",
                "-color_trc", "bt709", "-color_primaries", "bt709",
                "-f", "h264", str(video),
            ], capture_output=True, timeout=60)
            self.assertEqual(result.returncode, 0,
                             result.stderr.decode("utf8", "replace")[-1500:])
            report = verify_video_parity(
                timeline, video, ffmpeg=self.ffmpeg, ffprobe=self.ffprobe,
            )
            self.assertEqual(report["frames_compared"], 6)
            self.assertTrue(report["decoded_frame_changes_verified"])
            self.assertTrue(report["full_frame_lossy_parity_verified"])


class NativeLyricTailParityTests(unittest.TestCase):
    """Real production native frame clock in CI; real NVENC is explicit opt-in."""

    fps = 60
    duration = 3.4
    width, height = 320, 180
    rate = 48000
    markers = ((.4, .6), (2.6, 2.7))

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def fixture(self, root):
        import wave
        import numpy as np

        pcm = np.zeros(round(self.rate * self.duration), dtype="<i2")
        for start, end in self.markers:
            first, last = round(start*self.rate), round(end*self.rate)
            t = np.arange(last-first, dtype=np.float64) / self.rate
            pcm[first:last] = np.round(12000 * np.sin(2*np.pi*1000*t)).astype("<i2")
        audio = root / "markers.wav"
        with wave.open(str(audio), "wb") as writer:
            writer.setnchannels(1)
            writer.setsampwidth(2)
            writer.setframerate(self.rate)
            writer.writeframes(pcm.tobytes())
        lyrics = [
            {"start": start, "end": end, "text": label, "format": "ttml",
             "words": [{"start": start, "end": end, "text": label, "offset": 0}]}
            for start, end, label in ((.2, 1.4, "First"), (1.4, 2.6, "Repeat"),
                                      (2.6, 2.7, "Final"))
        ]
        # Single opaque canvas band isolates time ownership and the native
        # encoder from independent alpha-compositing differences.
        return ProjectDocument(
            canvas=CanvasSettings(width=self.width, height=self.height),
            settings=ProjectSettings(title="Native lyric tail regression"),
            sources=[Source(
                SourceType.LYRICS, "TTML", x=8, y=8, width=304, height=164,
                font_size=26, fill_color="#FFFFFF",
                subtitle_animation="cascade", subtitle_animation_duration=.6,
                subtitle_flow_direction="up", subtitle_context_lines=1,
                subtitle_next_lines=1, subtitle_intro_enabled=False,
                subtitle_intro_midtrack=False, subtitle_karaoke_enabled=True,
            )],
            playlist=[PlaylistTrack(str(audio), "Markers",
                                    duration_seconds=self.duration, lyrics=lyrics)],
        ), pcm

    def reference(self, project):
        """Unpruned, uncached CanvasSnapshot captures expanded by CFR ownership."""
        from math import floor
        import numpy as np
        from PySide6.QtGui import QImage
        from app.canvas.live_canvas import CanvasScene
        from app.canvas.source_item import SourceItem
        from app.preview.canvas_snapshot import CanvasSnapshot
        from app.renderer.export_timeline import ExportTimelinePlanner
        from app.timeline.compiler import compile_playlist

        plan = compile_playlist(project.playlist, enabled_only=True)
        scene = CanvasScene()
        scene.set_artboard_size(self.width, self.height)
        scene.show_grid = False
        for source in project.sources:
            scene.addItem(SourceItem(Source.from_dict(source.to_dict())))
        frames = []
        elapsed = 0.0
        try:
            for sample in ExportTimelinePlanner.build(
                project.playlist, project.sources, self.fps, plan,
            ):
                image = CanvasSnapshot.capture_track(
                    scene, sample.track, sample.track_number, 1, sample.track_start_seconds,
                    elapsed_seconds=sample.elapsed_seconds,
                    timeline_seconds=sample.timeline_seconds,
                    playlist_duration_seconds=self.duration,
                    playlist_tracks=project.playlist,
                    animation_phase=sample.animation_phase,
                    animation_progress=sample.animation_progress,
                    animation_phase_duration=sample.animation_phase_duration,
                    keyframe_active=sample.keyframe_active, junction=sample.junction,
                    compiled_plan=plan,
                ).convertToFormat(QImage.Format.Format_RGB888)
                self.assertEqual(image.bytesPerLine(), self.width * 3)
                elapsed += sample.duration_seconds
                target = max(1, floor(elapsed*self.fps+.5))
                frames.extend([bytes(image.constBits())] * (target-len(frames)))
        finally:
            scene.clear()
        self.assertEqual(len(frames), round(self.duration*self.fps))
        self.assertGreater(len(set(frames[165:189])), 2)
        return np.frombuffer(b"".join(frames), dtype=np.uint8).reshape(
            -1, self.height, self.width, 3)

    def test_production_native_lyric_packets_match_unpruned_canvas(self):
        from app.renderer.native_project_frames import produce_complete_project_frames
        from app.renderer.native_gpu_optimizations import NativeGpuOptimizations
        from app.preview.native_canvas_layer_packets import DeferredNativeCanvasFrame
        from hashlib import sha256
        import numpy as np

        executable = os.environ.get("PLAYLIST_CANVAS_TEST_FFMPEG")
        if not executable:
            self.skipTest("Set PLAYLIST_CANVAS_TEST_FFMPEG for production frame tests")
        self.assertTrue(Path(executable).is_file())
        with TemporaryDirectory() as raw:
            project, _pcm = self.fixture(Path(raw))
            before = project.to_dict()
            reference = self.reference(project)
            hashes = [sha256(frame.tobytes()).digest() for frame in reference]
            for profile in ("standard", "automatic"):
                with self.subTest(profile=profile):
                    frames = produce_complete_project_frames(
                        project, fps=self.fps, scale=1,
                        prepared_audio=Path(project.playlist[0].file_path),
                        ffmpeg=executable,
                        optimizations=NativeGpuOptimizations.for_profile(profile),
                    )
                    actual = []
                    try:
                        for frame in frames:
                            if isinstance(frame, DeferredNativeCanvasFrame):
                                frame = frame.resolve()
                            self.assertEqual((frame.width, frame.height), (self.width, self.height))
                            self.assertEqual(len(frame.layers), 1)
                            layer = frame.layers[0]
                            self.assertEqual(layer.stream_key, "base")
                            bgra = np.frombuffer(layer.pixels, dtype=np.uint8).reshape(
                                self.height, self.width, 4)
                            self.assertTrue(np.all(bgra[..., 3] == 255))
                            actual.append(sha256(bgra[..., 2::-1].tobytes()).digest())
                    finally:
                        frames.close()
                    self.assertEqual(len(actual), len(hashes))
                    different = [i for i, (a,b) in enumerate(zip(actual, hashes, strict=True))
                                 if a != b]
                    self.assertFalse(different, f"{profile} native frame mismatch: {different[:20]}")
                    self.assertGreater(len(set(actual[165:189])), 2)
                    self.assertEqual(project.to_dict(), before)

    def multiband_fixture(self, root):
        project, pcm = self.fixture(root)
        lyric = project.sources[0]
        lyric.z_index = 1
        project.sources = [
            Source(SourceType.SHAPE, "Opaque colored background",
                   x=0, y=0, width=self.width, height=self.height,
                   z_index=0, fill_color="#19345C"),
            lyric,
            Source(SourceType.SHAPE, "Translucent foreground",
                   x=24, y=124, width=80, height=16, z_index=2,
                   fill_color="#D05D25", opacity=.5),
        ]
        return project, pcm

    def test_production_native_multiband_lyric_packets_match_independent_cfr_bands(self):
        """Compare complete positioned straight-alpha planes, not only a composite."""
        from dataclasses import replace
        from hashlib import sha256
        import numpy as np
        from math import floor
        from app.canvas.live_canvas import CanvasScene
        from app.canvas.source_item import SourceItem
        from app.preview.canvas_snapshot import CanvasSnapshot
        from app.preview.native_canvas_layer_packets import (
            DeferredNativeCanvasFrame, straight_bgra_bytes,
        )
        from app.renderer.export_timeline import ExportTimelinePlanner
        from app.renderer.native_project_frames import produce_complete_project_frames
        from app.renderer.native_gpu_optimizations import NativeGpuOptimizations
        from app.timeline.compiler import compile_playlist

        executable = os.environ.get("PLAYLIST_CANVAS_TEST_FFMPEG")
        if not executable:
            self.skipTest("Set PLAYLIST_CANVAS_TEST_FFMPEG for production frame tests")
        self.assertTrue(Path(executable).is_file())

        def signature(pixels):
            # Hidden RGB at zero alpha cannot contribute to a composite.
            # Every nonzero alpha and visible color byte remains exact.
            normalized = pixels.copy()
            normalized[normalized[..., 3] == 0] = 0
            return sha256(normalized.tobytes()).digest()

        def position(layer):
            raw = bytes(layer.pixels)
            if layer.premultiplied:
                # Automatic exports may send Qt's premultiplied band as-is for
                # the GPU to unpremultiply; convert it exactly as Qt would.
                from PySide6.QtGui import QImage
                raw = straight_bgra_bytes(QImage(
                    raw, layer.width, layer.height, layer.width * 4,
                    QImage.Format.Format_ARGB32_Premultiplied,
                ).copy())
            pixels = np.frombuffer(raw, dtype=np.uint8).reshape(
                layer.height, layer.width, 4)
            self.assertEqual(layer.opacity, 1.0)
            if layer.inverse_transform is None:
                self.assertIn(layer.clip, (None, (0, 0, self.width, self.height)))
                self.assertEqual((layer.width, layer.height), (self.width, self.height))
                return pixels
            # This fixture has no scaling, rotation or animated geometry.
            # Only an exact integer compact-capture translation is valid.
            self.assertEqual(layer.inverse_transform[:4], (1, 0, 0, 1))
            x, y, right, bottom = layer.clip
            self.assertEqual(layer.inverse_transform[4:], (-x, -y))
            self.assertEqual((right-x, bottom-y), (layer.width, layer.height))
            self.assertTrue(0 <= x < right <= self.width)
            self.assertTrue(0 <= y < bottom <= self.height)
            positioned = np.zeros((self.height, self.width, 4), dtype=np.uint8)
            positioned[y:bottom, x:right] = pixels
            return positioned

        with TemporaryDirectory() as raw:
            project, _pcm = self.multiband_fixture(Path(raw))
            before = project.to_dict()
            plan = compile_playlist(project.playlist, enabled_only=True)
            bands = [(None, 0), (1, 1), (2, None)]
            keys = ("base", "layer:0", "layer:1")
            scene = CanvasScene()
            scene.set_artboard_size(self.width, self.height)
            scene.show_grid = False
            for source in project.sources:
                scene.addItem(SourceItem(Source.from_dict(source.to_dict())))
            schedules = ExportTimelinePlanner.build_by_z_band(
                project.playlist, project.sources, set(), bands, self.fps, plan,
            )
            expected = {}
            try:
                for index, (key, (z_min, z_max)) in enumerate(zip(keys, bands, strict=True)):
                    signatures = []
                    elapsed = 0.0
                    for sample in schedules[key]:
                        image = CanvasSnapshot.capture_track(
                            scene, sample.track, sample.track_number, 1, sample.track_start_seconds,
                            elapsed_seconds=sample.elapsed_seconds,
                            timeline_seconds=sample.timeline_seconds,
                            playlist_duration_seconds=self.duration,
                            playlist_tracks=project.playlist,
                            animation_phase=sample.animation_phase,
                            animation_progress=sample.animation_progress,
                            animation_phase_duration=sample.animation_phase_duration,
                            keyframe_active=sample.keyframe_active, junction=sample.junction,
                            compiled_plan=plan, z_min=z_min, z_max=z_max, transparent=index != 0,
                        )
                        pixels = np.frombuffer(straight_bgra_bytes(image), dtype=np.uint8).reshape(
                            self.height, self.width, 4)
                        elapsed += sample.duration_seconds
                        target = max(1, floor(elapsed*self.fps+.5))
                        signatures.extend([signature(pixels)] * (target-len(signatures)))
                    self.assertEqual(len(signatures), round(self.duration*self.fps))
                    expected[key] = signatures
            finally:
                scene.clear()
            self.assertEqual(len(set(expected["base"])), 1)
            self.assertEqual(len(set(expected["layer:1"])), 1)
            self.assertGreater(len(set(expected["layer:0"][165:189])), 2)

            for profile in ("standard", "automatic"):
                with self.subTest(profile=profile):
                    compact_frames = 0
                    count = 0
                    actual = {key: [] for key in keys}
                    frames = produce_complete_project_frames(
                        project, fps=self.fps, scale=1,
                        prepared_audio=Path(project.playlist[0].file_path), ffmpeg=executable,
                        # This compares Qt band rasters; the recorder's atlas
                        # patches are covered by test_native_paint_recorder.
                        optimizations=replace(
                            NativeGpuOptimizations.for_profile(profile), gpu_paint_recorder=False,
                        ),
                    )
                    try:
                        for frame in frames:
                            if isinstance(frame, DeferredNativeCanvasFrame):
                                frame = frame.resolve()
                            self.assertEqual((frame.width, frame.height), (self.width, self.height))
                            self.assertEqual(tuple(layer.stream_key for layer in frame.layers), keys)
                            for layer in frame.layers:
                                positioned = position(layer)
                                if layer.stream_key == "base":
                                    self.assertTrue(np.all(positioned[..., 3] == 255))
                                elif layer.stream_key == "layer:1":
                                    # A visible, partially transparent foreground
                                    # is mandatory, not just matching blank planes.
                                    self.assertTrue(0 < int(positioned[130, 50, 3]) < 255)
                                    self.assertEqual(int(positioned[0, 0, 3]), 0)
                                actual[layer.stream_key].append(signature(positioned))
                                if layer.width * layer.height < self.width * self.height:
                                    compact_frames += 1
                            count += 1
                    finally:
                        frames.close()
                    self.assertEqual(count, round(self.duration*self.fps))
                    for key in keys:
                        different = [i for i, (a, b) in enumerate(
                            zip(actual[key], expected[key], strict=True)) if a != b]
                        self.assertFalse(different, f"{profile}/{key} mismatch at {different[:20]}")
                    if profile == "automatic":
                        self.assertGreater(compact_frames, 0, "Compact transport was not exercised")
                    else:
                        self.assertEqual(compact_frames, 0)
                    self.assertEqual(project.to_dict(), before)

    @unittest.skipUnless(os.environ.get("PLAYLIST_CANVAS_TEST_NATIVE_GPU_EXE"),
                         "Explicit RTX hardware validation is not configured")
    def test_real_nvenc_final_lyric_mp4(self):
        """Never report hardware success from a mock or a software fallback."""
        self._assert_real_nvenc_final_lyric_mp4(multiband=False)

    @unittest.skipUnless(os.environ.get("PLAYLIST_CANVAS_TEST_NATIVE_GPU_EXE"),
                         "Explicit RTX hardware validation is not configured")
    def test_real_nvenc_multiband_lyric_mp4(self):
        self._assert_real_nvenc_final_lyric_mp4(multiband=True)

    def _assert_real_nvenc_final_lyric_mp4(self, *, multiband):
        import numpy as np
        from threading import Event, Timer
        from app.renderer.native_project_export import export_project_document
        from app.renderer.native_gpu_optimizations import NativeGpuOptimizations
        from app.services.export_validation_service import validate_export_output
        from app.utils.subprocess_utils import hidden_process_kwargs

        native = Path(os.environ["PLAYLIST_CANVAS_TEST_NATIVE_GPU_EXE"])
        executable = Path(os.environ["PLAYLIST_CANVAS_TEST_FFMPEG"])
        self.assertTrue(native.is_file())
        self.assertTrue(executable.is_file())
        with TemporaryDirectory() as raw:
            root = Path(raw)
            project, pcm = (self.multiband_fixture(root) if multiband else self.fixture(root))
            before = project.to_dict()
            reference = self.reference(project)
            output = root / "native.mp4"
            cancel = Event()
            watchdog = Timer(120, cancel.set)
            watchdog.daemon = True
            watchdog.start()
            try:
                export_project_document(
                    project, output, native_exe=native, ffmpeg=str(executable),
                    fps=self.fps, scale=1, cancel_event=cancel,
                    optimizations=NativeGpuOptimizations.for_profile("automatic"),
                )
            finally:
                watchdog.cancel()
            self.assertEqual(project.to_dict(), before)
            result = validate_export_output(
                output, expected_width=self.width, expected_height=self.height,
                expected_fps=self.fps, expected_duration_seconds=self.duration,
                ffmpeg_executable=executable, require_audio=True,
            )
            self.assertTrue(result.passed, (result.error, result.warnings))
            self.assertEqual(result.codec, "h264")
            self.assertEqual(result.frame_count, len(reference))

            def decode(*args):
                return subprocess.run(
                    [str(executable), "-v", "error", "-i", str(output), *args, "pipe:1"],
                    capture_output=True, check=True, timeout=30, **hidden_process_kwargs(),
                ).stdout

            raw_rgb = decode("-map", "0:v:0", "-fps_mode", "passthrough",
                             "-pix_fmt", "rgb24", "-f", "rawvideo")
            self.assertEqual(len(raw_rgb), reference.nbytes)
            decoded = np.frombuffer(raw_rgb, dtype=np.uint8).reshape(reference.shape)
            # Different lossy encoders are not byte-identical. Reuse the
            # existing native GPU diagnostic's per-frame 5/20 RGB limits.
            for index, (actual, expected) in enumerate(zip(decoded, reference, strict=True)):
                delta = np.abs(actual.astype(np.int16) - expected.astype(np.int16))
                self.assertLessEqual(float(delta.mean()), 5.0, f"RGB MAE at PTS {index}")
                self.assertLessEqual(float(np.percentile(delta, 95)), 20.0,
                                     f"RGB p95 at PTS {index}")
            self.assertGreater(len({frame.tobytes() for frame in decoded[165:189]}), 2)
            audio = np.frombuffer(
                decode("-map", "0:a:0", "-ac", "1", "-ar", str(self.rate), "-f", "f32le"),
                dtype="<f4",
            )
            self.assertTrue(np.isfinite(audio).all())
            self.assertLessEqual(abs(len(audio)-len(pcm)), 2048)
            block = self.rate//100
            rms = np.sqrt(np.mean(audio[:len(audio)//block*block].reshape(-1, block)**2, axis=1))
            active = np.flatnonzero(rms > .08)
            groups = np.split(active, np.flatnonzero(np.diff(active)>1)+1)
            self.assertEqual(len(groups), len(self.markers))
            for group, (start, end) in zip(groups, self.markers, strict=True):
                self.assertGreater(len(group), 0)
                self.assertAlmostEqual(group[0]/100, start, delta=.03)
                self.assertAlmostEqual((group[-1]+1)/100, end, delta=.03)


if __name__ == "__main__":
    unittest.main()
