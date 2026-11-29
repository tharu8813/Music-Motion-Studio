from __future__ import annotations

import threading
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app.models.project import ProjectSettings
from app.models.playlist import PlaylistTrack
from app.renderer.ffmpeg_renderer import FFmpegRenderer, RenderSettings
from app.ffmpeg.process import run_ffmpeg
from app.utils.native_staging_owner import native_child_scope, record_native_staging_process

from app.controllers.export_controller import ExportOrchestrator


class _Window:
    def __init__(self) -> None:
        self.project_settings = ProjectSettings(
            transition_mode="crossfade",
            crossfade_seconds=2.0,
        )
        self._export_storage_monitor = None
        self._active_export_output_path = None
        self.orchestrator = ExportOrchestrator(self)
        self.orchestrator.frames.staging = TemporaryDirectory(
            prefix="playlist-test-frames-before-"
        )

    def _stop_export_storage_monitor(self) -> None:
        self._export_storage_monitor = None

    def _cancel_export_png_pipeline(self) -> None:
        self.orchestrator.cancel_png_pipeline()

    def _clear_export_frame_staging(self) -> None:
        self.orchestrator.clear_frame_staging()

    @staticmethod
    def _format_bytes(count: int) -> str:
        return str(count)

    def cleanup(self) -> None:
        self.orchestrator.clear_audio_staging()
        self.orchestrator.clear_frame_staging()


class ExportAudioStagingRegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.window = _Window()

    def tearDown(self) -> None:
        self.window.cleanup()

    def test_transition_audio_survives_frame_staging_recreation(self) -> None:
        old_frame_directory = Path(self.window.orchestrator.frames.staging.name)
        observed_directory: list[Path] = []

        def fake_prepare(
            _renderer, _tracks, directory, mode, seconds,
            _settings, _cancel_event, _progress, automix_settings=None, *, audio_effects=None,
        ):
            self.assertEqual(mode, "crossfade")
            self.assertEqual(seconds, 2.0)
            directory = Path(directory)
            observed_directory.append(directory)
            path = directory / "playlist_audio.m4a"
            path.write_bytes(b"prepared-audio")
            return path, SimpleNamespace(duration_seconds=10.0)

        with patch(
            "app.controllers.export_controller.prepare_audio_for_ui",
            side_effect=fake_prepare,
        ):
            audio_path, plan = self.window.orchestrator.prepare_transition_audio(
                object(), [object()], object(), threading.Event(),
            )

        self.assertIsNotNone(audio_path)
        self.assertEqual(plan.duration_seconds, 10.0)
        self.assertEqual(len(observed_directory), 1)
        self.assertNotEqual(observed_directory[0], old_frame_directory)
        self.assertTrue(audio_path.is_file())

        # This is the operation that triggered the real regression:
        # prepare_staging_space destroys/recreates frame staging.
        settings = SimpleNamespace(output_width=16, output_height=16, fps=1)
        with patch(
            "app.controllers.export_controller.shutil.disk_usage",
            return_value=SimpleNamespace(free=10**15),
        ):
            self.assertTrue(
                self.window.orchestrator.prepare_staging_space(
                    settings, 1.0, 1, False, korean=False,
                )
            )

        self.assertFalse(old_frame_directory.exists())
        self.assertTrue(
            audio_path.is_file(),
            "prepared AutoMix/crossfade audio must outlive frame staging relocation",
        )
        self.assertNotEqual(
            Path(self.window.orchestrator.frames.staging.name),
            observed_directory[0],
        )

        self.window.orchestrator.clear_audio_staging()
        self.assertFalse(audio_path.exists())

    def test_none_mode_does_not_prepare_blended_audio(self) -> None:
        self.window.project_settings.transition_mode = "none"
        with patch(
            "app.controllers.export_controller.prepare_audio_for_ui"
        ) as prepare:
            result = self.window.orchestrator.prepare_transition_audio(
                object(), [object()], object(), threading.Event(),
            )

        self.assertEqual(result, (None, None))
        prepare.assert_not_called()

    def test_effects_prepare_blended_audio_even_without_transitions(self) -> None:
        self.window.project_settings = ProjectSettings(audio_effects={"eight_d": {"enabled": True}})
        with patch("app.controllers.export_controller.prepare_audio_for_ui") as prepare:
            self.window.orchestrator.prepare_transition_audio(object(), [object()], object(), threading.Event())
        self.assertEqual(prepare.call_args.args[3], "none")
        self.assertTrue(prepare.call_args.kwargs["audio_effects"]["eight_d"]["enabled"])


class ParallelAudioChildScopeTests(unittest.TestCase):
    def test_parallel_normalization_preserves_each_export_scope(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            directories = [root / name for name in ("first", "second", "unscoped")]
            for directory in directories:
                directory.mkdir()

            def normalize(directory, job_id):
                renderer = FFmpegRenderer.__new__(FFmpegRenderer)
                tracks = [PlaylistTrack(str(directory / f"song{i}.wav"), f"Song {i}",
                                        duration_seconds=1.0) for i in range(2)]
                barrier = threading.Barrier(2, timeout=10)

                def run(arguments, **kwargs):
                    # Force both normalization tasks to run concurrently and
                    # exercise the actual shared subprocess launch hook.
                    barrier.wait()
                    run_ffmpeg([sys.executable, "-c", "print('normalized')"],
                               cancel_event=kwargs["cancel_event"])

                with (patch.object(renderer, "_audio_worker_count", return_value=2),
                      patch.object(renderer, "_run", side_effect=run)):
                    if job_id is None:
                        return renderer._normalize_audio(tracks, directory, RenderSettings(),
                                                         None, threading.Event())
                    record_native_staging_process(directory, job_id=job_id)
                    with native_child_scope(directory, job_id):
                        return renderer._normalize_audio(tracks, directory, RenderSettings(),
                                                         None, threading.Event())

            with patch("app.utils.native_staging_owner._windows_process_identity",
                       return_value=(12345, "running")):
                with ThreadPoolExecutor(max_workers=2) as executor:
                    first = executor.submit(normalize, directories[0], "a" * 32)
                    second = executor.submit(normalize, directories[1], "b" * 32)
                    for future, directory in zip((first, second), directories):
                        self.assertEqual(future.result(), [
                            directory / "track_0000.nut", directory / "track_0001.nut",
                        ])
                    executor.submit(normalize, directories[2], None).result()
            for directory, job in zip(directories[:2], ("a" * 32, "b" * 32)):
                records = list(directory.glob(".mms-child-*.json"))
                self.assertEqual(len(records), 2)
                self.assertTrue(all(json.loads(path.read_text())["job_id"] == job
                                    for path in records))
            self.assertFalse(list(directories[2].glob(".mms-child-*.json")))


if __name__ == "__main__":
    unittest.main()
