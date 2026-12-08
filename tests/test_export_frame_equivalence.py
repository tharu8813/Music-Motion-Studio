"""Pixel-level equivalence checks for optimized Canvas export capture."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import replace
from hashlib import sha256
from math import floor
import os
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication

from app.canvas.live_canvas import CanvasScene
from app.canvas.source_item import SourceItem
from app.models.playlist import PlaylistTrack
from app.models.source import Source, SourceType
from app.preview.canvas_snapshot import CanvasSnapshot
from app.preview.export_canvas_capture import ExportCanvasCapturer
from app.renderer.export_timeline import ExportFrameSample, ExportTimelinePlanner
from app.renderer.cfr_sample_pruning import iter_cfr_emitting_samples
from app.renderer.ffmpeg_renderer import RenderFrame


def _pixel_signature(image: QImage) -> tuple[int, int, int, str]:
    """Return an exact, format-aware digest of every rendered pixel."""
    pixels = image.constBits()
    payload = bytes(pixels[:image.sizeInBytes()])
    return (
        image.width(), image.height(), image.format().value,
        sha256(payload).hexdigest(),
    )


def _expand_cfr(
    frames: list[RenderFrame], fps: int,
) -> list[tuple[int, int, int, str]]:
    """Expand variable-duration frames with the production rounding contract."""
    expanded: list[tuple[int, int, int, str]] = []
    duration = 0.0
    frame_count = 0
    for frame in frames:
        assert isinstance(frame.image, QImage)
        duration += frame.duration_seconds
        target_count = max(1, floor(duration * fps + 0.5))
        signature = _pixel_signature(frame.image)
        expanded.extend([signature] * max(0, target_count - frame_count))
        frame_count = target_count
    return expanded


def _expand_cfr_images(frames: list[RenderFrame], fps: int) -> list[QImage]:
    """Expand staged images with the same cumulative rounding as encoding."""
    expanded: list[QImage] = []
    duration = 0.0
    frame_count = 0
    for frame in frames:
        assert isinstance(frame.image, QImage)
        duration += frame.duration_seconds
        target_count = max(1, floor(duration * fps + 0.5))
        expanded.extend(
            frame.image.copy() for _ in range(target_count - frame_count)
        )
        frame_count = target_count
    return expanded


def _composite_streams(streams: list[list[QImage]]) -> list[QImage]:
    """Composite ordered Canvas streams exactly at their captured origin."""
    assert streams
    assert len({len(stream) for stream in streams}) == 1
    composed: list[QImage] = []
    for frame_index in range(len(streams[0])):
        image = streams[0][frame_index].copy()
        painter = QPainter(image)
        for stream in streams[1:]:
            painter.drawImage(0, 0, stream[frame_index])
        painter.end()
        composed.append(image)
    return composed


def _position_layer_frames(
    images: list[QImage], size: object, origin: tuple[int, int],
) -> list[QImage]:
    """Place cropped transparent frames at their Canvas stream origin."""
    positioned: list[QImage] = []
    for source in images:
        image = QImage(size, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(0)
        painter = QPainter(image)
        painter.drawImage(origin[0], origin[1], source)
        painter.end()
        positioned.append(image)
    return positioned


def _position_render_frames(
    frames: list[RenderFrame], size: object, origin: tuple[int, int],
) -> list[RenderFrame]:
    images = _position_layer_frames(
        [frame.image for frame in frames if isinstance(frame.image, QImage)],
        size,
        origin,
    )
    assert len(images) == len(frames)
    return [
        RenderFrame(image, frame.duration_seconds)
        for image, frame in zip(images, frames, strict=True)
    ]


class ExportFrameEquivalenceTests(unittest.TestCase):
    """Compare the optimized path with the former per-sample capture contract."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.application = QApplication.instance() or QApplication([])

    def test_real_ffmpeg_preserves_optimized_lyric_tail_frames(self) -> None:
        """Decode a real lossless diagnostic video and compare every CFR pixel."""
        from pathlib import Path
        import subprocess
        from tempfile import TemporaryDirectory
        from app.renderer.static_video_stream import (
            DirectVideoEncodingProfile, StaticVideoStreamEncoder,
        )
        from app.utils.subprocess_utils import hidden_process_kwargs

        configured = os.environ.get("PLAYLIST_CANVAS_TEST_FFMPEG", "").strip()
        if not configured:
            self.skipTest("Set PLAYLIST_CANVAS_TEST_FFMPEG for real lyric video checks.")
        executable = Path(configured)
        self.assertTrue(executable.is_file())
        width, height = 192, 108
        for direction in ("left", "up"):
            scene = CanvasScene()
            scene.set_artboard_size(width, height)
            source = Source(
                SourceType.LYRICS, "Lyrics", x=4, y=4, width=184, height=100,
                font_size=20, subtitle_animation="cascade",
                subtitle_animation_duration=.6, subtitle_flow_direction=direction,
                subtitle_context_lines=1, subtitle_next_lines=1,
                subtitle_intro_enabled=False, subtitle_intro_midtrack=False,
                subtitle_karaoke_enabled=(direction == "up"),
            )
            scene.addItem(SourceItem(source))
            lyrics = [
                {"start": .2, "end": 1.4, "text": "First"},
                {"start": 1.4, "end": 2.6, "text": "Repeat"},
                {"start": 2.6, "end": 2.7, "text": "Final"},
            ]
            if direction == "up":
                for cue in lyrics:
                    cue["format"] = "ttml"
                    cue["words"] = [{"start": cue["start"], "end": cue["end"],
                                     "text": cue["text"], "offset": 0}]
            track = PlaylistTrack("synthetic.wav", "Synthetic", duration_seconds=3.4, lyrics=lyrics)
            for fps in (30, 60):
                with self.subTest(direction=direction, fps=fps), TemporaryDirectory() as folder:
                    samples = ExportTimelinePlanner.build([track], [source], fps)
                    baseline = self._legacy_capture(
                        scene, track, samples, [track], set(), (None, None),
                        transparent=False,
                    )
                    reference = _expand_cfr_images(baseline, fps)
                    self.assertEqual(len(reference), round(track.duration_seconds * fps))
                    # Same uncoalesced timestamps in the opposite capture
                    # order, with warmed caches. Distinguish history-dependent
                    # raster output from frame selection/coalescing failures.
                    reverse = self._legacy_capture(
                        scene, track, list(reversed(samples)), [track], set(), (None, None),
                        transparent=False,
                    )
                    different = [i for i, (first, second) in enumerate(
                        zip(baseline, reversed(reverse), strict=True))
                        if _pixel_signature(first.image) != _pixel_signature(second.image)]
                    if different:
                        # Compare each affected timestamp directly, with and
                        # without application-level caches. Do not relax the
                        # order-independence assertion or skip later checks.
                        item = next(item for item in scene.items()
                                    if isinstance(item, SourceItem))
                        def clear_rasters():
                            item._clear_lyric_ghost_cache()
                            item._lyric_coverage_cache.clear()
                            item._lyric_reveal_cache.clear()
                            item._text_shadow_cache.clear()
                            item._text_outline_path_key = None
                            item._text_stroke_cache = None

                        def clear_metrics():
                            item._text_font_cache.clear()
                            item._lyric_font_cache.clear()
                            item._lyric_advance_cache.clear()
                            item._lyric_wrap_cache.clear()
                            item._lyric_height_cache = None

                        def capture_one(sample):
                            return _pixel_signature(CanvasSnapshot.capture_track(
                                scene, sample.track, sample.track_number, 1, 0,
                                elapsed_seconds=sample.elapsed_seconds,
                                timeline_seconds=sample.timeline_seconds,
                                playlist_duration_seconds=track.duration_seconds,
                                playlist_tracks=[track],
                            ))

                        # Limit the diagnostic to representative failures;
                        # never dump source images, text, or unbounded logs.
                        selected = sorted(set(different[:4] + different[-4:]))
                        evidence = []
                        for index in selected:
                            sample = samples[index]
                            warm = capture_one(sample)
                            clear_rasters()
                            raster_cold = capture_one(sample)
                            clear_rasters()
                            clear_metrics()
                            all_cold = capture_one(sample)
                            evidence.append({
                                "sample": index, "time": round(sample.elapsed_seconds, 9),
                                "raster_reset_changes": warm != raster_cold,
                                "metric_reset_changes": raster_cold != all_cold,
                                "cold_matches_forward": all_cold == _pixel_signature(baseline[index].image),
                                "cold_matches_reverse": all_cold == _pixel_signature(reverse[len(samples)-1-index].image),
                            })
                        self.fail(f"Capture-order pixel mismatch: {len(different)} samples; "
                                  f"cache isolation: {evidence}")
                    expected = bytearray()
                    reference_hashes = []
                    for image in reference:
                        rgb = image.convertToFormat(QImage.Format.Format_RGB888)
                        self.assertEqual(rgb.bytesPerLine(), width * 3)
                        pixels = bytes(rgb.constBits())
                        expected.extend(pixels)
                        reference_hashes.append(sha256(pixels).digest())
                    # A real FFV1 RGB diagnostic avoids lossy codec differences.
                    # Use the production bounded writer and frame repetition.
                    encoder = StaticVideoStreamEncoder(
                        executable, Path(folder) / "lyrics.mkv", fps,
                        direct_profile=DirectVideoEncodingProfile(
                            width, height, "ffv1", pixel_format="bgr0"),
                    )

                    staged_hashes = []
                    staged_seconds = 0.0

                    def stage(image, seconds, _key):
                        nonlocal staged_seconds
                        staged_seconds += seconds
                        target = max(1, floor(staged_seconds * fps + .5))
                        rgb = image.convertToFormat(QImage.Format.Format_RGB888)
                        signature = sha256(rgb.constBits()).digest()
                        staged_hashes.extend([signature] * (target - len(staged_hashes)))
                        encoder.submit(image, seconds)
                        return RenderFrame(image.copy(), seconds)

                    capturer = ExportCanvasCapturer(
                        scene, [track], track.duration_seconds, set(), [(None, None)],
                        stage, lambda: None, lambda *_: None, output_fps=fps,
                    )
                    try:
                        optimized = capturer.coalesce_samples(samples, "base")
                        self.assertLessEqual(len(optimized), len(samples))
                        for sample in optimized:
                            capturer.capture_stream(sample, "base")
                        result = encoder.finish()
                    except BaseException:
                        encoder.cancel()
                        raise
                    self.assertEqual(result.frame_count, len(reference))
                    self.assertAlmostEqual(result.duration_seconds, track.duration_seconds)
                    self.assertEqual(len(staged_hashes), len(reference_hashes))
                    mismatches = [i for i, (actual, wanted) in enumerate(
                        zip(staged_hashes, reference_hashes)) if actual != wanted]
                    self.assertFalse(mismatches, f"Pre-encode CFR pixel mismatch: frames {mismatches[:20]}")
                    decoded = subprocess.run([
                        str(executable), "-v", "error", "-i", str(result.path),
                        "-map", "0:v:0", "-fps_mode", "passthrough",
                        "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1",
                    ], capture_output=True, check=True, timeout=30, **hidden_process_kwargs()).stdout
                    self.assertEqual(len(decoded), len(reference) * width * height * 3)
                    size = width * height * 3
                    decoded_hashes = [sha256(decoded[i:i+size]).digest()
                                      for i in range(0, len(decoded), size)]
                    mismatches = [i for i, (actual, wanted) in enumerate(
                        zip(decoded_hashes, staged_hashes)) if actual != wanted]
                    self.assertFalse(mismatches, f"Post-encode CFR pixel mismatch: frames {mismatches[:20]}")
                    self.assertEqual(sha256(decoded).digest(), sha256(expected).digest())
                    if direction == "up":
                        # The brief final cue ends before its .6s scroll.
                        # Require multiple different output pictures during the
                        # post-cue release, not just identical repeated frames.
                        size = width * height * 3
                        tail = [sha256(decoded[i*size:(i+1)*size]).digest()
                                for i in range(round(2.75*fps), round(3.15*fps))]
                        self.assertGreater(len(set(tail)), 2)
                        if fps == 60:
                            self._assert_final_mp4_lyric_audio_sync(
                                executable, Path(folder), result, decoded,
                                scene, track, optimized,
                            )
            scene.clear()

    def _assert_final_mp4_lyric_audio_sync(
        self, executable, folder, intermediate, reference_rgb,
        scene, lyric_track, optimized_samples,
    ):
        """Exercise the production MP4 renderer with two known audio markers."""
        import subprocess
        import wave
        import numpy as np
        from app.renderer.ffmpeg_renderer import FFmpegRenderer, PreparedVideoInput, RenderSettings
        from app.services.export_validation_service import validate_export_output
        from app.utils.subprocess_utils import hidden_process_kwargs

        rate = 48_000
        duration = 3.4
        fps = intermediate.fps
        width, height = intermediate.width, intermediate.height
        self.assertEqual(fps, 60)
        # The second marker coincides with the 100ms final lyric interval
        # in the synthetic TTML source. The earlier marker detects a
        # constant offset as well as drift between two positions.
        markers = ((.4, .6), (2.6, 2.7))
        pcm = np.zeros(round(rate * duration), dtype="<i2")
        for start, stop in markers:
            first, last = round(start * rate), round(stop * rate)
            t = np.arange(last - first, dtype=np.float64) / rate
            pcm[first:last] = np.round(12_000 * np.sin(2 * np.pi * 1000 * t)).astype("<i2")
        audio_path = folder / "markers.wav"
        with wave.open(str(audio_path), "wb") as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(rate)
            audio.writeframes(pcm.tobytes())

        output = folder / "lyrics-with-audio.mp4"
        track = PlaylistTrack(str(audio_path), "Timing markers", duration_seconds=duration)
        renderer = FFmpegRenderer(executable)
        settings = RenderSettings(fps=fps, output_width=width, output_height=height)
        renderer.preflight_export([track], output, settings)
        renderer.render(
            PreparedVideoInput(intermediate.path, duration, width, height, fps),
            [track], output, settings,
        )
        validation = validate_export_output(
            output, expected_width=width, expected_height=height,
            expected_fps=fps, expected_duration_seconds=duration,
            ffmpeg_executable=executable, require_audio=True,
        )
        self.assertTrue(validation.passed, (validation.error, validation.warnings))
        self.assertEqual(validation.codec, "h264")
        self.assertEqual(validation.frame_count, round(duration * fps))

        def decode(*arguments):
            return subprocess.run(
                [str(executable), "-v", "error", "-i", str(output), *arguments, "pipe:1"],
                capture_output=True, check=True, timeout=30, **hidden_process_kwargs(),
            ).stdout

        video = decode("-map", "0:v:0", "-fps_mode", "passthrough",
                       "-pix_fmt", "rgb24", "-f", "rawvideo")
        self.assertEqual(len(video), len(reference_rgb))
        size = width * height * 3
        # Compare against an independent CFR encode of the already verified
        # RGB pictures, not an arbitrary RGB error budget for a lossy codec.
        # Raw input supplies its own exact timestamps, bypassing the prepared
        # MKV timestamps, production renderer, audio and mux pipeline.
        # Match the intended BGR0 -> yuv420p conversion and default x264
        # profile explicitly; do not call the production filter/codec helpers.
        rgb = np.frombuffer(reference_rgb, dtype=np.uint8).reshape(-1, height, width, 3)
        bgr0 = np.zeros((*rgb.shape[:-1], 4), dtype=np.uint8)
        bgr0[..., :3] = rgb[..., ::-1]
        control_path = folder / "independent-cfr-reference.mp4"
        subprocess.run([
            str(executable), "-v", "error", "-y", "-threads", "0",
            "-filter_threads", "1",
            "-f", "rawvideo", "-pixel_format", "bgr0",
            "-video_size", f"{width}x{height}", "-framerate", str(fps),
            "-i", "pipe:0", "-map", "0:v:0", "-an",
            "-vf", (f"fps={fps},scale={width}:{height}:force_original_aspect_ratio=decrease,"
                    f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black"),
            "-fps_mode", "cfr", "-r", str(fps), "-c:v", "libx264",
            "-crf", "18", "-preset", "medium", "-pix_fmt", "yuv420p",
            "-t", f"{duration:.6f}", str(control_path),
        ], input=bgr0.tobytes(), capture_output=True, check=True,
           timeout=30, **hidden_process_kwargs())
        control = subprocess.run([
            str(executable), "-v", "error", "-i", str(control_path),
            "-map", "0:v:0", "-fps_mode", "passthrough", "-pix_fmt", "rgb24",
            "-f", "rawvideo", "pipe:1",
        ], capture_output=True, check=True, timeout=30, **hidden_process_kwargs()).stdout
        self.assertEqual(len(control), len(reference_rgb))
        expected = np.frombuffer(control, dtype=np.uint8).reshape(-1, size)
        observed = np.frombuffer(video, dtype=np.uint8).reshape(-1, size)
        original = rgb.reshape(-1, size)
        mismatches = np.flatnonzero(np.any(expected != observed, axis=1))
        # Exact decoded parity at the SAME index: no nearest-frame matching,
        # no widening of the timing tolerance to cover compression artifacts.
        if len(mismatches):
            control_mae = np.mean(np.abs(original.astype(np.int16) - expected.astype(np.int16)), axis=1)
            actual_mae = np.mean(np.abs(original.astype(np.int16) - observed.astype(np.int16)), axis=1)
            delta = np.mean(np.abs(expected.astype(np.int16) - observed.astype(np.int16)), axis=1)
            self.fail(
                f"Final MP4 differs from independent CFR encode at {len(mismatches)} frames; "
                f"first indices={mismatches[:20].tolist()}, "
                f"max control/actual RGB MAE={control_mae.max():.4f}/{actual_mae.max():.4f}, "
                f"max decoded control-to-output MAE={delta.max():.4f}"
            )
        tail = range(round(2.75 * fps), round(3.15 * fps))
        self.assertGreater(len({sha256(video[i*size:(i+1)*size]).digest() for i in tail}), 2)

        audio = np.frombuffer(
            decode("-map", "0:a:0", "-ac", "1", "-ar", str(rate), "-f", "f32le"),
            dtype="<f4",
        )
        self.assertTrue(np.isfinite(audio).all())
        # AAC may retain up to a few codec padding samples at the end.
        # Check the actual marker positions separately from stream metadata.
        self.assertLessEqual(abs(len(audio) - len(pcm)), 2048)
        block = rate // 100
        rms = np.sqrt(np.mean(audio[:len(audio)//block*block].reshape(-1, block)**2, axis=1))
        active = np.flatnonzero(rms > .08)
        groups = np.split(active, np.flatnonzero(np.diff(active) > 1) + 1)
        self.assertEqual(len(groups), len(markers))
        for group, (start, stop) in zip(groups, markers, strict=True):
            self.assertGreater(len(group), 0)
            self.assertAlmostEqual(group[0] / 100, start, delta=.03)
            self.assertAlmostEqual((group[-1] + 1) / 100, stop, delta=.03)

        from app.renderer.canvas_pipe import piped_export_supported
        with self.subTest(route="live-cfr-pipe"):
            if not piped_export_supported():
                self.skipTest("Live Canvas pipe is unavailable.")
            self._assert_live_pipe_lyric_parity(
                executable, folder, track, settings, scene, lyric_track,
                optimized_samples, reference_rgb, video, audio.tobytes(),
            )

    def _assert_live_pipe_lyric_parity(
        self, executable, folder, audio_track, settings, scene, lyric_track,
        optimized_samples, reference_rgb, reference_video, reference_audio,
    ):
        """Capture pruned lyric states and send them through the real bounded pipe."""
        import subprocess
        import threading
        from app.renderer.canvas_pipe import PipedCanvasStream
        from app.renderer.ffmpeg_renderer import FFmpegRenderer, PipedVideoInput
        from app.renderer.native_export import RUST_BGR24_PIPE_ENV
        from app.services.export_validation_service import validate_export_output
        from app.utils.subprocess_utils import hidden_process_kwargs

        fps = settings.fps
        width, height = settings.output_width, settings.output_height
        duration = lyric_track.duration_seconds
        states = []
        active = None

        def stage(image, seconds, _key):
            assert active is not None
            states.append((image.copy(), seconds, active.cfr_target_frame_count))
            return RenderFrame(image.copy(), seconds)

        capturer = ExportCanvasCapturer(
            scene, [lyric_track], duration, set(), [(None, None)],
            stage, lambda: None, lambda *_: None, output_fps=fps,
        )
        pruned = list(iter_cfr_emitting_samples(optimized_samples, fps))
        for active in pruned:
            capturer.capture_stream(active, "base")
        self.assertTrue(states)
        # Isolate capture/target errors from transport/encoder errors. Expand
        # stamped targets independently, before the live producer runs.
        size = width * height * 3
        expected_hashes = [
            sha256(reference_rgb[i:i+size]).digest()
            for i in range(0, len(reference_rgb), size)
        ]
        actual_hashes = []
        for image, _seconds, target in states:
            self.assertIsNotNone(target)
            self.assertGreater(target, len(actual_hashes))
            rgb = image.convertToFormat(QImage.Format.Format_RGB888)
            self.assertEqual(rgb.bytesPerLine(), width * 3)
            actual_hashes.extend([sha256(rgb.constBits()).digest()]
                                 * (target - len(actual_hashes)))
        self.assertEqual(len(actual_hashes), len(expected_hashes))
        mismatches = [i for i, (actual, expected) in enumerate(
            zip(actual_hashes, expected_hashes, strict=True)) if actual != expected]
        self.assertFalse(mismatches, f"Pruned lyric capture differs at frames {mismatches[:20]}")

        output = folder / "lyrics-live-pipe.mp4"
        cancel = threading.Event()
        errors = []
        # Pin the ordinary BGR0 path; optional Rust BGR24/GPU delivery has
        # its own compatibility requirements and is not validated here.
        with patch.dict(os.environ, {RUST_BGR24_PIPE_ENV: "0"}):
            stream = PipedCanvasStream(
                folder, "lyric-parity", fps, preserve_alpha=False,
                producer_cancel_event=cancel,
            )
            worker = None
            watchdog = threading.Timer(60.0, cancel.set)
            watchdog.daemon = True

            def render():
                try:
                    FFmpegRenderer(executable).render(
                        PipedVideoInput(tuple(stream.input_arguments()), duration,
                                        width, height, fps),
                        [audio_track], output, settings, cancel_event=cancel,
                    )
                except BaseException as error:
                    errors.append(error)
                    cancel.set()

            def submit(state):
                image, seconds, target = state
                stream.submit(image, seconds, target_frame_count=target)

            watchdog.start()
            try:
                submit(states[0])
                worker = threading.Thread(target=render, daemon=True)
                worker.start()
                for state in states[1:]:
                    submit(state)
                result = stream.finish()
                worker.join(timeout=60.0)
                self.assertFalse(worker.is_alive(), "Live lyric FFmpeg did not exit")
                self.assertFalse(errors, repr(errors))
                self.assertEqual(result.frame_count, len(expected_hashes))
                self.assertAlmostEqual(result.duration_seconds, duration)
            finally:
                watchdog.cancel()
                cancel.set()
                if worker is None or worker.is_alive() or errors:
                    stream.cancel()
                if worker is not None:
                    worker.join(timeout=5.0)

        validation = validate_export_output(
            output, expected_width=width, expected_height=height,
            expected_fps=fps, expected_duration_seconds=duration,
            ffmpeg_executable=executable, require_audio=True,
        )
        self.assertTrue(validation.passed, (validation.error, validation.warnings))
        self.assertEqual(validation.codec, "h264")
        self.assertEqual(validation.frame_count, len(expected_hashes))

        def decode(*arguments):
            return subprocess.run(
                [str(executable), "-v", "error", "-i", str(output), *arguments, "pipe:1"],
                capture_output=True, check=True, timeout=30, **hidden_process_kwargs(),
            ).stdout

        video = decode("-map", "0:v:0", "-fps_mode", "passthrough",
                       "-pix_fmt", "rgb24", "-f", "rawvideo")
        self.assertEqual(len(video), len(reference_video))
        mismatches = [
            i // size for i in range(0, len(video), size)
            if video[i:i+size] != reference_video[i:i+size]
        ]
        self.assertFalse(mismatches, f"Live MP4 differs at frames {mismatches[:20]}")
        audio = decode("-map", "0:a:0", "-ac", "1", "-ar", "48000", "-f", "f32le")
        self.assertEqual(len(audio), len(reference_audio))
        self.assertEqual(sha256(audio).digest(), sha256(reference_audio).digest())

    def test_coalescing_preserves_half_frame_boundaries_after_duration_regrouping(self) -> None:
        """Equal pixels do not authorize moving a frame to another timestamp."""
        scene = CanvasScene()
        track = PlaylistTrack("clock.wav", "Clock", duration_seconds=1)
        for fps, durations in ((30, (.001, .004, .045, .050)),
                               (60, (.001, .002, .022, .025))):
            with self.subTest(fps=fps):
                samples = []
                elapsed = 0.0
                for duration in durations:
                    samples.append(ExportFrameSample(track, 1, 0, duration, elapsed, elapsed))
                    elapsed += duration
                # B and C represent identical pixels. Their merged sum rounds
                # across a half-frame boundary, unlike the original sum.
                a, b, c, _d = durations
                self.assertNotEqual(floor(((a+b)+c)*fps+.5),
                                    floor((a+(b+c))*fps+.5))
                capturer = ExportCanvasCapturer(
                    scene, [track], elapsed, set(), [(None, None)],
                    lambda image, seconds, _key: RenderFrame(image, seconds),
                    lambda: None, lambda *_: None, output_fps=fps,
                )
                with patch.object(capturer, "_stream_state_key",
                                  side_effect=[("A",), ("B",), ("B",), ("C",)]):
                    actual = capturer.coalesce_samples(samples, "base")
                self.assertEqual(actual, samples)

                # Exact-boundary equal states must still coalesce.
                exact = [replace(sample, duration_seconds=.125) for sample in samples]
                with patch.object(capturer, "_stream_state_key",
                                  side_effect=[("A",), ("B",), ("B",), ("C",)]):
                    retained = capturer.coalesce_samples(exact, "base")
                self.assertEqual(len(retained), 3)
                self.assertEqual(retained[1].duration_seconds, .25)
                stamped = [replace(sample, cfr_target_frame_count=i+1)
                           for i, sample in enumerate(exact)]
                with patch.object(capturer, "_stream_state_key", return_value=("same",)):
                    self.assertEqual(capturer.coalesce_samples(stamped, "base"), stamped)

    def test_preview_can_paint_full_dirty_region_on_a_cached_base(self) -> None:
        scene = CanvasScene()
        scene.set_artboard_size(160, 90)
        lower = Source(SourceType.SHAPE, "Lower", width=160, height=90,
                       opacity=0.65, fill_color="#da3075")
        upper = Source(SourceType.SHAPE, "Upper", x=31, y=17, width=70, height=48,
                       opacity=0.5, rotation=12, fill_color="#306ad9", z_index=1)
        for source in (lower, upper):
            scene.addItem(SourceItem(source))
        track = PlaylistTrack("preview.wav", "Preview", duration_seconds=10)
        base = QImage(160, 90, QImage.Format.Format_RGB32)
        base.fill(QColor("#243628"))
        original = base.copy()
        args = (scene, track, 1, 1, 0)
        layer = CanvasSnapshot.capture_track(*args, transparent=True)
        expected = base.copy()
        painter = QPainter(expected)
        painter.drawImage(0, 0, layer)
        painter.end()
        actual = CanvasSnapshot.capture_track(*args, transparent=True, background_image=base)

        self.assertEqual(base, original)
        # Rasterizing two layers together can round 8-bit alpha at a different step.
        max_delta = max(abs(left - right) for left, right in zip(actual.constBits(), expected.constBits(), strict=True))
        self.assertLessEqual(max_delta, 2)

    def test_subframe_captures_preserve_every_encoded_pixel_and_duration(self) -> None:
        scene = CanvasScene()
        scene.set_artboard_size(160, 90)
        scene.addItem(SourceItem(Source(
            SourceType.PROGRESS_BAR, "Progress", x=8, y=10,
            width=144, height=15, z_index=0,
        )))
        scene.addItem(SourceItem(Source(
            SourceType.TEXT, "Animated text", text="Test", x=8, y=35,
            width=144, height=40, font_size=22, z_index=2,
            animation_in="fade", animation_in_duration=1.0,
        )))
        track = PlaylistTrack("subframes.wav", "Subframes", duration_seconds=2.0)
        samples = []
        elapsed = 0.0
        # Mixed grids and very short lyric boundaries can produce zero CFR frames.
        for index in range(360):
            duration = (0.001, 1 / 120, 0.003, 1 / 60)[index % 4]
            samples.append(ExportFrameSample(
                track, 1, 0.0, duration, elapsed, elapsed,
                animation_phase="in", animation_progress=min(1.0, elapsed),
                animation_phase_duration=1.0,
            ))
            elapsed += duration
        bands = [(None, 0), (1, None)]
        for fps in (24, 30, 60):
            with self.subTest(fps=fps):
                results = []
                for output_fps in (None, fps):
                    frames = defaultdict(list)

                    def stage(image, seconds, key):
                        frame = RenderFrame(image.copy(), seconds)
                        frames[key].append(frame)
                        return frame

                    capturer = ExportCanvasCapturer(
                        scene, [track], elapsed, set(), bands, stage,
                        lambda: None, lambda *_args: None,
                        retain_static_frames=False, output_fps=output_fps,
                    )
                    with patch.object(CanvasSnapshot, "capture_track", wraps=CanvasSnapshot.capture_track) as capture:
                        for sample in samples:
                            for key in ("base", "layer:0"):
                                capturer.capture_stream(sample, key)
                        calls = capture.call_count
                    results.append(frames)
                    if output_fps is not None:
                        self.assertGreater(capturer.skipped_cfr_captures, 0)
                        self.assertEqual(calls + capturer.skipped_cfr_captures, len(samples) * 2)
                for key in ("base", "layer:0"):
                    self.assertEqual(
                        _expand_cfr(results[0][key], fps), _expand_cfr(results[1][key], fps),
                    )
                    self.assertEqual(
                        [frame.duration_seconds for frame in results[0][key]],
                        [frame.duration_seconds for frame in results[1][key]],
                    )

    def test_pruned_parallel_sample_schedule_preserves_animated_canvas_pixels(self) -> None:
        scene = CanvasScene()
        scene.set_artboard_size(160, 90)
        scene.addItem(SourceItem(Source(
            SourceType.PROGRESS_BAR, "Progress",
            x=5, y=12, width=145, height=12,
        )))
        scene.addItem(SourceItem(Source(
            SourceType.TEXT, "Moving title", text="CFR", x=8, y=42,
            width=135, height=35, font_size=22,
            animation_in="fade", animation_in_duration=1.0,
        )))
        track = PlaylistTrack(
            "subframe-animation.wav", "Subframe animation",
            duration_seconds=3.0,
        )
        samples: list[ExportFrameSample] = []
        elapsed = 0.0
        for i in range(320):
            seconds = (0.001, 1 / 120, 0.003, 1 / 60)[i % 4]
            samples.append(ExportFrameSample(
                track, 1, 0.0, seconds, elapsed, elapsed,
                animation_phase="in",
                animation_progress=min(1.0, elapsed),
                animation_phase_duration=1.0,
            ))
            elapsed += seconds

        def capture(sequence: list[ExportFrameSample]) -> list[tuple]:
            frames: list[tuple] = []
            active: ExportFrameSample | None = None

            def stage(image, seconds, _key):
                assert active is not None
                frames.append((
                    _pixel_signature(image), seconds,
                    active.cfr_target_frame_count,
                ))
                return RenderFrame(image.copy(), seconds)

            capturer = ExportCanvasCapturer(
                scene, [track], elapsed, set(), [(None, None)],
                stage, lambda: None, lambda *_: None, output_fps=60,
            )
            for item in sequence:
                active = item
                capturer.capture_stream(item, "base")
            return frames

        def expand(frames: list[tuple]) -> list[tuple]:
            output: list[tuple] = []
            seconds = 0.0
            count = 0
            for signature, duration, target in frames:
                seconds += duration
                next_count = (
                    target if target is not None
                    else max(1, floor(seconds * 60 + 0.5))
                )
                output.extend([signature] * (next_count - count))
                count = next_count
            return output

        baseline = capture(samples)
        optimized_samples = list(iter_cfr_emitting_samples(samples, 60))
        optimized = capture(optimized_samples)
        self.assertLess(len(optimized), len(baseline) * 0.6)
        self.assertEqual(expand(baseline), expand(optimized))

    def test_subframe_skip_still_checks_cancellation_and_reports_progress(self) -> None:
        scene = CanvasScene()
        track = PlaylistTrack("cancel.wav", "Cancel", duration_seconds=1.0)
        staged = []
        callbacks = []
        capturer = ExportCanvasCapturer(
            scene, [track], 1.0, set(), [(None, None)],
            lambda image, seconds, key: staged.append(seconds),
            lambda: None, lambda *_args: callbacks.append(True), output_fps=60,
        )
        sample = ExportFrameSample(track, 1, 0, 0.001, 0, 0)
        capturer.capture_stream(sample, "base")
        capturer.capture_stream(replace(sample, timeline_seconds=0.001), "base")
        self.assertEqual(len(callbacks), 2)
        self.assertEqual(staged, [0.001, 0.001])
        with patch.object(capturer, "ensure_not_cancelled", side_effect=RuntimeError("cancelled")):
            with self.assertRaisesRegex(RuntimeError, "cancelled"):
                capturer.capture_stream(sample, "base")

    def test_planned_animation_endpoints_reach_exact_canvas_alpha(self) -> None:
        scene = CanvasScene()
        source = Source(
            SourceType.SHAPE,
            "Animated",
            animation_in="slide_left",
            animation_out="slide_right",
            animation_in_duration=0.5,
            animation_out_duration=0.5,
        )
        item = SourceItem(source)
        scene.addItem(item)
        track = PlaylistTrack(
            "animation.wav", "Animation", duration_seconds=2.0,
        )
        samples = ExportTimelinePlanner.build([track], [source], 60)
        entrance = [
            sample for sample in samples if sample.animation_phase == "in"
        ]
        exit_samples = [
            sample for sample in samples if sample.animation_phase == "out"
        ]
        observed: list[float] = []

        def inspect_alpha(*_args: object, **_kwargs: object) -> QImage:
            observed.append(item.opacity())
            return QImage(1, 1, QImage.Format.Format_ARGB32)

        with patch.object(CanvasSnapshot, "capture", side_effect=inspect_alpha):
            for sample in (
                entrance[0], entrance[-1], exit_samples[0], exit_samples[-1],
            ):
                CanvasSnapshot.capture_track(
                    scene,
                    track,
                    1,
                    1,
                    0.0,
                    animation_phase=sample.animation_phase,
                    animation_progress=sample.animation_progress,
                    elapsed_seconds=sample.elapsed_seconds,
                    timeline_seconds=sample.timeline_seconds,
                    animation_phase_duration=sample.animation_phase_duration,
                )

        self.assertEqual(observed, [0.0, 1.0, 1.0, 0.0])
        self.assertEqual(item.opacity(), 1.0)

    @staticmethod
    def _legacy_capture(
        scene: CanvasScene,
        track: PlaylistTrack,
        samples: list[ExportFrameSample],
        tracks: list[PlaylistTrack],
        dynamic_ids: set[str],
        band: tuple[float | None, float | None],
        *,
        transparent: bool,
    ) -> list[RenderFrame]:
        z_min, z_max = band
        duration = sum(item.duration_seconds for item in samples)
        return [
            RenderFrame(
                CanvasSnapshot.capture_track(
                    scene,
                    sample.track,
                    sample.track_number,
                    len(tracks),
                    sample.track_start_seconds,
                    elapsed_seconds=sample.elapsed_seconds,
                    hide_visualizers=dynamic_ids,
                    playlist_duration_seconds=duration,
                    playlist_tracks=tracks,
                    timeline_seconds=sample.timeline_seconds,
                    z_min=z_min,
                    z_max=z_max,
                    transparent=transparent,
                    animation_phase=sample.animation_phase,
                    animation_progress=sample.animation_progress,
                    animation_phase_duration=sample.animation_phase_duration,
                ),
                sample.duration_seconds,
            )
            for sample in samples
        ]

    def test_safe_cache_and_legacy_capture_have_identical_band_pixels(self) -> None:
        """A cached base and an uncached token layer must both remain exact."""
        scene = CanvasScene()
        scene.set_artboard_size(192, 108)
        base = Source(
            SourceType.SHAPE, "Base", x=0, y=0, width=192, height=108,
            fill_color="#17324D", z_index=0,
        )
        separator = Source(
            SourceType.AUDIO_VISUALIZER, "Reactive separator", z_index=1,
        )
        translucent = Source(
            SourceType.SHAPE, "Glass", x=12, y=12, width=168, height=84,
            fill_color="#F0A040", opacity=0.42, z_index=2,
        )
        clock = Source(
            SourceType.TEXT, "Clock", x=20, y=30, width=152, height=48,
            text="%title%", font_size=24, z_index=3,
        )
        for source in (base, separator, translucent, clock):
            scene.addItem(SourceItem(source))

        track = PlaylistTrack("first.wav", "First", duration_seconds=1.0)
        second_track = PlaylistTrack("second.wav", "Second", duration_seconds=1.0)
        tracks = [track, second_track]
        samples = [
            ExportFrameSample(track, 1, 0.0, 1.0, 0.0, 0.0),
            ExportFrameSample(second_track, 2, 1.0, 1.0, 0.0, 1.0),
        ]
        dynamic_ids = {separator.id}
        bands = CanvasSnapshot.z_bands(scene, dynamic_ids)
        self.assertEqual(len(bands), 2)

        legacy = {
            "base": self._legacy_capture(
                scene, track, samples, tracks, dynamic_ids, bands[0],
                transparent=False,
            ),
            "layer:0": self._legacy_capture(
                scene, track, samples, tracks, dynamic_ids, bands[1],
                transparent=True,
            ),
        }
        optimized: dict[str, list[RenderFrame]] = defaultdict(list)

        def stage(image: QImage, seconds: float, key: str) -> RenderFrame:
            frame = RenderFrame(image.copy(), seconds)
            optimized[key].append(frame)
            return frame

        capturer = ExportCanvasCapturer(
            scene, tracks, 2.0, dynamic_ids, bands, stage,
            lambda: None, lambda _track, _key: None,
        )
        self.assertEqual(capturer.invariant_stream_keys, {"base"})
        original_capture = CanvasSnapshot.capture_track
        with patch.object(
            CanvasSnapshot, "capture_track", side_effect=original_capture,
        ) as capture:
            for sample in samples:
                capturer.capture_stream(sample, "base")
                capturer.capture_stream(sample, "layer:0")

        # Former behavior rasterized 2 bands × 2 samples. The safe base now
        # rasterizes once, while the changing clock layer still rasterizes twice.
        self.assertEqual(capture.call_count, 3)
        for key in ("base", "layer:0"):
            actual_frames = optimized[key]
            if key != "base" and (
                actual_frames[0].image.size() != legacy[key][0].image.size()
            ):
                actual_frames = _position_render_frames(
                    actual_frames,
                    legacy[key][0].image.size(),
                    capturer.stream_origin(key),
                )
            self.assertEqual(
                [_pixel_signature(frame.image) for frame in actual_frames],
                [_pixel_signature(frame.image) for frame in legacy[key]],
                key,
            )
            self.assertEqual(
                [frame.duration_seconds for frame in optimized[key]],
                [frame.duration_seconds for frame in legacy[key]],
                key,
            )
        self.assertNotEqual(
            _pixel_signature(optimized["layer:0"][0].image),
            _pixel_signature(optimized["layer:0"][1].image),
        )

    def test_single_static_capture_expands_to_legacy_cfr_frame_sequence(self) -> None:
        """One full-duration safe frame must encode like all legacy segments."""
        scene = CanvasScene()
        scene.set_artboard_size(160, 90)
        scene.addItem(SourceItem(Source(
            SourceType.TEXT, "Title", x=8, y=18, width=144, height=54,
            text="Static playlist", font_size=22,
        )))
        track = PlaylistTrack("static.wav", "Static", duration_seconds=2.0)
        samples = [
            ExportFrameSample(track, 1, 0.0, 0.35, 0.0, 0.0),
            ExportFrameSample(track, 1, 0.0, 0.65, 0.35, 0.35),
            ExportFrameSample(track, 1, 0.0, 1.0, 1.0, 1.0),
        ]
        legacy = self._legacy_capture(
            scene, track, samples, [track], set(), (None, None),
            transparent=False,
        )
        optimized: list[RenderFrame] = []

        def stage(image: QImage, seconds: float, _key: str) -> RenderFrame:
            frame = RenderFrame(image.copy(), seconds)
            optimized.append(frame)
            return frame

        capturer = ExportCanvasCapturer(
            scene, [track], 2.0, set(), [(None, None)], stage,
            lambda: None, lambda _track, _key: None,
        )
        capturer.capture_invariant_stream(samples[0], "base", 2.0)

        self.assertEqual(len(optimized), 1)
        self.assertEqual(optimized[0].duration_seconds, 2.0)
        self.assertEqual(_expand_cfr(optimized, 30), _expand_cfr(legacy, 30))
        self.assertEqual(len(_expand_cfr(optimized, 30)), 60)

    def test_element_state_key_skips_equal_time_text_captures_exactly(self) -> None:
        """Equal resolved token text should extend a frame, not repaint it."""
        scene = CanvasScene()
        scene.set_artboard_size(160, 90)
        scene.addItem(SourceItem(Source(
            SourceType.TEXT, "Clock", x=8, y=18, width=144, height=54,
            text="Elapsed %current_time%", font_size=22,
        )))
        track = PlaylistTrack("clock.wav", "Clock", duration_seconds=1.5)
        samples = [
            ExportFrameSample(track, 1, 0.0, 0.2, 0.10, 0.10),
            ExportFrameSample(track, 1, 0.0, 0.3, 0.40, 0.40),
            ExportFrameSample(track, 1, 0.0, 0.5, 0.90, 0.90),
            ExportFrameSample(track, 1, 0.0, 0.5, 1.10, 1.10),
        ]
        legacy = self._legacy_capture(
            scene, track, samples, [track], set(), (None, None),
            transparent=False,
        )
        optimized: list[RenderFrame] = []

        def stage(image: QImage, seconds: float, _key: str) -> RenderFrame:
            frame = RenderFrame(image.copy(), seconds)
            optimized.append(frame)
            return frame

        capturer = ExportCanvasCapturer(
            scene, [track], 1.5, set(), [(None, None)], stage,
            lambda: None, lambda _track, _key: None,
        )
        coalesced = capturer.coalesce_samples(samples, "base")
        self.assertEqual(len(coalesced), 2)
        self.assertAlmostEqual(coalesced[0].duration_seconds, 1.0)
        original_capture = CanvasSnapshot.capture_track
        with patch.object(
            CanvasSnapshot, "capture_track", side_effect=original_capture,
        ) as capture:
            for sample in coalesced:
                capturer.capture_stream(sample, "base")

        self.assertEqual(capture.call_count, 2)
        self.assertEqual(_expand_cfr(optimized, 30), _expand_cfr(legacy, 30))
        self.assertEqual(len(_expand_cfr(optimized, 30)), 45)

    def test_element_state_key_preserves_lyric_highlight_boundaries(self) -> None:
        """Inactive lyric gaps may merge, but highlight changes must not."""
        scene = CanvasScene()
        lyric_source = Source(
            SourceType.LYRICS, "Lyrics", subtitle_animation="none",
        )
        scene.addItem(SourceItem(lyric_source))
        track = PlaylistTrack(
            "lyrics.wav", "Lyrics", duration_seconds=3.0,
            lyrics=[
                {"start": 0.0, "end": 0.5, "text": "First"},
                {"start": 2.0, "end": 3.0, "text": "Second"},
            ],
        )
        samples = [
            ExportFrameSample(track, 1, 0.0, 0.5, 0.25, 0.25),
            ExportFrameSample(track, 1, 0.0, 0.5, 0.75, 0.75),
            ExportFrameSample(track, 1, 0.0, 1.0, 1.25, 1.25),
            ExportFrameSample(track, 1, 0.0, 1.0, 2.25, 2.25),
        ]
        capturer = ExportCanvasCapturer(
            scene, [track], 3.0, set(), [(None, None)],
            lambda image, seconds, _key: RenderFrame(image, seconds),
            lambda: None, lambda _track, _key: None,
        )
        coalesced = capturer.coalesce_samples(samples, "base")

        self.assertEqual(len(coalesced), 3)
        self.assertAlmostEqual(coalesced[1].duration_seconds, 1.5)
        self.assertEqual(coalesced[0].elapsed_seconds, 0.25)
        self.assertEqual(coalesced[-1].elapsed_seconds, 2.25)

    def test_state_key_reduces_real_fractional_track_time_schedule(self) -> None:
        """Local/global second boundaries must not repaint equal clock text."""
        scene = CanvasScene()
        clock = Source(SourceType.TEXT, "Clock", text="%current_time%")
        scene.addItem(SourceItem(clock))
        track = PlaylistTrack(
            "clock.wav", "Clock", duration_seconds=10.0,
            start_time_seconds=0.37,
        )
        samples = ExportTimelinePlanner.build([track], [clock], 30)
        capturer = ExportCanvasCapturer(
            scene, [track], 10.37, set(), [(None, None)],
            lambda image, seconds, _key: RenderFrame(image, seconds),
            lambda: None, lambda _track, _key: None,
        )
        coalesced = capturer.coalesce_samples(samples, "base")

        self.assertEqual(len(samples), 21)
        self.assertEqual(len(coalesced), 10)
        self.assertAlmostEqual(
            sum(sample.duration_seconds for sample in coalesced),
            sum(sample.duration_seconds for sample in samples),
        )

    def test_dynamic_partial_region_matches_full_canvas_pixels(self) -> None:
        """A cropped dynamic paint must expand to the exact full layer image."""
        scene = CanvasScene()
        scene.set_artboard_size(320, 180)
        source = Source(
            SourceType.TEXT, "Moving clock", x=104, y=62,
            width=112, height=42, text="%current_time%", font_size=22,
            rotation=7.0, z_index=1, animation_in="slide_right",
            animation_in_duration=1.0,
        )
        source.shadow.enabled = True
        source.shadow.offset_x = 7.0
        source.shadow.offset_y = 5.0
        source.shadow.blur_radius = 16.0
        item = SourceItem(source)
        scene.addItem(item)
        item.setSelected(True)
        track = PlaylistTrack("partial.wav", "Partial", duration_seconds=2.0)
        sample = ExportFrameSample(
            track, 1, 0.0, 0.5, 0.2, 0.2,
            animation_phase="in", animation_progress=0.2,
            animation_phase_duration=1.0,
        )
        common = {
            "elapsed_seconds": sample.elapsed_seconds,
            "timeline_seconds": sample.timeline_seconds,
            "playlist_duration_seconds": 2.0,
            "playlist_tracks": [track],
            "animation_phase": "in",
            "animation_progress": 0.2,
            "animation_phase_duration": 1.0,
            "z_min": 1.0,
            "z_max": None,
            "transparent": True,
        }
        full = CanvasSnapshot.capture_track(
            scene, track, 1, 1, 0.0, partial_render=False, **common,
        )
        staged: list[RenderFrame] = []

        def stage(image: QImage, seconds: float, _key: str) -> RenderFrame:
            frame = RenderFrame(image.copy(), seconds)
            staged.append(frame)
            return frame

        capturer = ExportCanvasCapturer(
            scene, [track], 2.0, set(),
            [(None, 0.0), (1.0, None)], stage,
            lambda: None, lambda _track, _key: None,
        )
        capturer.capture_stream(sample, "layer:0")

        self.assertEqual(len(staged), 1)
        origin_x, origin_y = capturer.stream_origin("layer:0")
        expanded = QImage(
            full.size(), QImage.Format.Format_ARGB32_Premultiplied,
        )
        expanded.fill(0)
        painter = QPainter(expanded)
        painter.drawImage(origin_x, origin_y, staged[0].image)
        painter.end()
        self.assertLess(staged[0].image.width(), full.width())
        self.assertLess(staged[0].image.height(), full.height())
        self.assertEqual(
            _pixel_signature(expanded), _pixel_signature(full),
        )
        self.assertEqual(capturer.partial_render_capture_count, 1)
        self.assertLess(
            capturer.scene_render_source_pixels,
            capturer.full_frame_source_pixels,
        )

    def test_partial_region_falls_back_for_base_and_near_full_layers(self) -> None:
        """Cropping must not add overhead where a partial pass cannot help."""
        scene = CanvasScene()
        scene.set_artboard_size(320, 180)
        scene.addItem(SourceItem(Source(
            SourceType.SHAPE, "Full overlay", x=0, y=0,
            width=320, height=180, z_index=1,
        )))
        track = PlaylistTrack("full.wav", "Full", duration_seconds=1.0)
        overlay_metrics: dict[str, object] = {}
        overlay = CanvasSnapshot.capture_track(
            scene, track, 1, 1, 0.0,
            elapsed_seconds=0.25, timeline_seconds=0.25,
            z_min=1.0, transparent=True, partial_render=True,
            render_metrics=overlay_metrics,
        )
        base_metrics: dict[str, object] = {}
        base = CanvasSnapshot.capture_track(
            scene, track, 1, 1, 0.0,
            elapsed_seconds=0.25, timeline_seconds=0.25,
            z_max=1.0, transparent=False, partial_render=True,
            render_metrics=base_metrics,
        )

        self.assertFalse(overlay_metrics["partial_render"])
        self.assertFalse(base_metrics["partial_render"])
        self.assertEqual((overlay.width(), overlay.height()), (320, 180))
        self.assertEqual((base.width(), base.height()), (320, 180))

    def test_independent_z_timelines_reduce_captures_without_changing_frames(self) -> None:
        """Changes in one Z band must not add samples to another band."""
        scene = CanvasScene()
        scene.set_artboard_size(192, 108)
        animated_base = Source(
            SourceType.SHAPE, "Animated base", x=0, y=0,
            width=192, height=108, fill_color="#172554", z_index=0,
            animation_in="fade", animation_in_duration=0.5,
        )
        separator = Source(
            SourceType.AUDIO_VISUALIZER, "Reactive separator", z_index=1,
        )
        clock = Source(
            SourceType.TEXT, "Clock", x=20, y=30, width=152, height=48,
            text="%current_time%", font_size=24, z_index=2,
        )
        sources = [animated_base, separator, clock]
        for source in sources:
            scene.addItem(SourceItem(source))
        track = PlaylistTrack("timeline.wav", "Timeline", duration_seconds=4.0)
        dynamic_ids = {separator.id}
        bands = CanvasSnapshot.z_bands(scene, dynamic_ids)
        legacy_samples = ExportTimelinePlanner.build([track], sources, 10)
        independent = ExportTimelinePlanner.build_by_z_band(
            [track], sources, dynamic_ids, bands, 10,
        )

        self.assertEqual(set(independent), {"base", "layer:0"})
        self.assertLess(
            sum(len(samples) for samples in independent.values()),
            len(legacy_samples) * len(bands),
        )
        for samples in independent.values():
            self.assertAlmostEqual(
                sum(sample.duration_seconds for sample in samples), 4.0,
            )

        legacy = {
            "base": self._legacy_capture(
                scene, track, legacy_samples, [track], dynamic_ids, bands[0],
                transparent=False,
            ),
            "layer:0": self._legacy_capture(
                scene, track, legacy_samples, [track], dynamic_ids, bands[1],
                transparent=True,
            ),
        }
        optimized: dict[str, list[RenderFrame]] = defaultdict(list)

        def stage(image: QImage, seconds: float, key: str) -> RenderFrame:
            frame = RenderFrame(image.copy(), seconds)
            optimized[key].append(frame)
            return frame

        capturer = ExportCanvasCapturer(
            scene, [track], 4.0, dynamic_ids, bands, stage,
            lambda: None, lambda _track, _key: None,
        )
        for key, samples in independent.items():
            for sample in samples:
                capturer.capture_stream(sample, key)

        for key in ("base", "layer:0"):
            actual_frames = optimized[key]
            if key != "base" and (
                actual_frames[0].image.size() != legacy[key][0].image.size()
            ):
                actual_frames = _position_render_frames(
                    actual_frames,
                    legacy[key][0].image.size(),
                    capturer.stream_origin(key),
                )
            self.assertEqual(
                _expand_cfr(actual_frames, 30),
                _expand_cfr(legacy[key], 30),
                key,
            )
            self.assertEqual(len(_expand_cfr(optimized[key], 30)), 120)

    def test_mixed_static_dynamic_sublayers_preserve_final_composed_pixels(self) -> None:
        """Splitting a mixed band must preserve its final alpha composition."""
        scene = CanvasScene()
        scene.set_artboard_size(192, 108)
        sources = [
            Source(
                SourceType.SHAPE, "Static background", x=0, y=0,
                width=192, height=108, fill_color="#13243A", z_index=0,
            ),
            Source(
                SourceType.TEXT, "Clock", x=12, y=18, width=168, height=34,
                text="%current_time%", font_size=20, z_index=1,
            ),
            Source(
                SourceType.SHAPE, "Static glass", x=24, y=56,
                width=144, height=34, fill_color="#EBAF55", opacity=0.38,
                z_index=2,
            ),
            Source(
                SourceType.AUDIO_VISUALIZER, "External separator", z_index=3,
            ),
            Source(
                SourceType.SHAPE, "Static foreground", x=0, y=0,
                width=12, height=108, fill_color="#42D3A5", opacity=0.7,
                z_index=4,
            ),
        ]
        for source in sources:
            scene.addItem(SourceItem(source))

        track = PlaylistTrack("mixed.wav", "Mixed", duration_seconds=4.0)
        dynamic_ids = {sources[3].id}
        broad_bands = CanvasSnapshot.z_bands(scene, dynamic_ids)
        split_bands = CanvasSnapshot.split_mixed_capture_bands(
            scene, dynamic_ids, broad_bands, 4.0,
        )
        self.assertEqual(len(broad_bands), 2)
        self.assertGreater(len(split_bands), len(broad_bands))

        legacy_samples = ExportTimelinePlanner.build([track], sources, 10)
        legacy_frames = [
            self._legacy_capture(
                scene, track, legacy_samples, [track], dynamic_ids, band,
                transparent=band_index > 0,
            )
            for band_index, band in enumerate(broad_bands)
        ]
        legacy_composed = _composite_streams([
            _expand_cfr_images(frames, 30) for frames in legacy_frames
        ])

        independent = ExportTimelinePlanner.build_by_z_band(
            [track], sources, dynamic_ids, split_bands, 10,
        )
        optimized: dict[str, list[RenderFrame]] = defaultdict(list)

        def stage(image: QImage, seconds: float, key: str) -> RenderFrame:
            frame = RenderFrame(image.copy(), seconds)
            optimized[key].append(frame)
            return frame

        capturer = ExportCanvasCapturer(
            scene, [track], 4.0, dynamic_ids, split_bands, stage,
            lambda: None, lambda _track, _key: None,
        )
        for key, samples in independent.items():
            if key in capturer.invariant_stream_keys:
                capturer.capture_invariant_stream(samples[0], key, 4.0)
            else:
                for sample in samples:
                    capturer.capture_stream(sample, key)

        ordered_keys = ["base", *(
            f"layer:{index}" for index in range(len(split_bands) - 1)
        )]
        optimized_streams: list[list[QImage]] = []
        for key in ordered_keys:
            images = _expand_cfr_images(optimized[key], 30)
            if key != "base" and images[0].size() != legacy_composed[0].size():
                images = _position_layer_frames(
                    images, legacy_composed[0].size(),
                    capturer.stream_origin(key),
                )
            optimized_streams.append(images)
        optimized_composed = _composite_streams(optimized_streams)

        self.assertEqual(len(legacy_composed), 120)
        self.assertEqual(len(optimized_composed), 120)
        self.assertEqual(
            [_pixel_signature(image) for image in optimized_composed],
            [_pixel_signature(image) for image in legacy_composed],
        )
        self.assertLess(
            sum(
                1 if key in capturer.invariant_stream_keys else len(samples)
                for key, samples in independent.items()
            ),
            len(legacy_samples) * len(broad_bands),
        )

    def test_output_scale_rasterizes_canvas_at_final_resolution(self) -> None:
        """A >1 output scale must render the vector scene larger, not upscale it."""
        scene = CanvasScene()
        scene.set_artboard_size(160, 90)
        scene.addItem(SourceItem(Source(
            SourceType.TEXT, "Title", x=8, y=18, width=144, height=54,
            text="Static playlist", font_size=22,
        )))
        track = PlaylistTrack("scale.wav", "Scale", duration_seconds=1.0)
        sample = ExportFrameSample(track, 1, 0.0, 1.0, 0.0, 0.0)
        staged: list[RenderFrame] = []

        def stage(image: QImage, seconds: float, _key: str) -> RenderFrame:
            frame = RenderFrame(image.copy(), seconds)
            staged.append(frame)
            return frame

        capturer = ExportCanvasCapturer(
            scene, [track], 1.0, set(), [(None, None)], stage,
            lambda: None, lambda _track, _key: None, output_scale=2.0,
        )
        capturer.capture_stream(sample, "base")

        self.assertEqual(capturer.output_scale, 2.0)
        self.assertEqual(
            (staged[0].image.width(), staged[0].image.height()), (320, 180),
        )

    def test_small_canvas_capture_does_not_apply_a_low_resolution_cap(self) -> None:
        scene = CanvasScene()
        scene.set_artboard_size(64, 64)
        scene.addItem(SourceItem(Source(
            SourceType.TEXT, "Tiny canvas", text="4K title", width=64, height=64,
        )))

        captured = CanvasSnapshot.capture(scene, output_scale=9.0)

        self.assertEqual((captured.width(), captured.height()), (576, 576))

    def test_animated_source_remains_on_pixel_identical_legacy_path(self) -> None:
        """Animation samples must never be collapsed by the safe-frame cache."""
        scene = CanvasScene()
        scene.set_artboard_size(160, 90)
        scene.addItem(SourceItem(Source(
            SourceType.SHAPE, "Animated", x=30, y=18, width=100, height=54,
            fill_color="#38BDF8", animation_in="fade",
            animation_in_duration=1.0,
        )))
        track = PlaylistTrack("animated.wav", "Animated", duration_seconds=1.0)
        samples = [
            ExportFrameSample(
                track, 1, 0.0, 0.5, 0.0, 0.0,
                animation_phase="in", animation_progress=0.0,
                animation_phase_duration=1.0,
            ),
            ExportFrameSample(
                track, 1, 0.0, 0.5, 0.5, 0.5,
                animation_phase="in", animation_progress=0.5,
                animation_phase_duration=1.0,
            ),
        ]
        legacy = self._legacy_capture(
            scene, track, samples, [track], set(), (None, None),
            transparent=False,
        )
        optimized: list[RenderFrame] = []

        def stage(image: QImage, seconds: float, _key: str) -> RenderFrame:
            frame = RenderFrame(image.copy(), seconds)
            optimized.append(frame)
            return frame

        capturer = ExportCanvasCapturer(
            scene, [track], 1.0, set(), [(None, None)], stage,
            lambda: None, lambda _track, _key: None,
        )
        self.assertEqual(capturer.invariant_stream_keys, set())
        self.assertEqual(len(capturer.coalesce_samples(samples, "base")), 2)
        original_capture = CanvasSnapshot.capture_track
        with patch.object(
            CanvasSnapshot, "capture_track", side_effect=original_capture,
        ) as capture:
            for sample in samples:
                capturer.capture_stream(sample, "base")

        self.assertEqual(capture.call_count, len(samples))
        self.assertEqual(
            [_pixel_signature(frame.image) for frame in optimized],
            [_pixel_signature(frame.image) for frame in legacy],
        )
        self.assertNotEqual(
            _pixel_signature(optimized[0].image),
            _pixel_signature(optimized[-1].image),
        )

    def test_timeline_window_animation_changes_export_cache_key(self) -> None:
        """A source with its own timeline window must not be coalesced across
        that window's entrance animation just because the track-level
        animation_phase (which the window is independent of) stays None."""
        scene = CanvasScene()
        source = Source(
            SourceType.SHAPE, "Windowed", timeline_start=1.0,
            animation_in="slide_left", animation_in_duration=1.0,
        )
        scene.addItem(SourceItem(source))
        track = PlaylistTrack("windowed.wav", "Windowed", duration_seconds=5.0)
        capturer = ExportCanvasCapturer(
            scene, [track], 5.0, set(), [(None, None)],
            lambda image, seconds, _key: RenderFrame(image, seconds),
            lambda: None, lambda _track, _key: None,
        )
        # Both samples sit inside the window's [1.0, 2.0) entrance animation
        # at different progress; sample.animation_phase is None throughout
        # because this is a per-source window, not a track-level gap.
        just_started = ExportFrameSample(track, 1, 0.0, 0.5, 1.0, 1.0)
        halfway = ExportFrameSample(track, 1, 0.0, 0.5, 1.5, 1.5)
        self.assertIsNone(just_started.animation_phase)
        self.assertIsNone(halfway.animation_phase)

        key_start = capturer._source_state_key(source, just_started)
        key_halfway = capturer._source_state_key(source, halfway)

        self.assertIsNotNone(key_start)
        self.assertNotEqual(key_start, key_halfway)


if __name__ == "__main__":
    unittest.main()
