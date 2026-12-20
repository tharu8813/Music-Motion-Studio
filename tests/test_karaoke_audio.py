import shutil
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PySide6.QtWidgets import QApplication

from app.dialogs.project_audio_settings_dialog import ProjectAudioSettingsDialog
from app.models.playlist import PlaylistTrack
from app.models.project import ProjectDocument, ProjectSettings
from app.services.playlist_service import PlaylistService
from app.services.project_service import ProjectService
from app.utils.i18n import Translator


class KaraokeAudioTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_presets_and_batch_apply_leave_original_untouched(self):
        service = PlaylistService()
        tracks = [PlaylistTrack("a.wav", "A"), PlaylistTrack("b.wav", "B")]
        service.add_tracks(tracks)
        dialog = ProjectAudioSettingsDialog(ProjectSettings(), Translator(), tracks=tracks)
        first, second = dialog.track_options
        first.model.setCurrentIndex(1)
        first.key.setCurrentIndex(1)
        second.key.setCurrentIndex(2)
        self.assertEqual((first.pitch.value(), second.pitch.value()), (-5, 5))
        second.pitch.setValue(3)
        self.assertIsNone(second.key.currentData())
        with patch("app.dialogs.track_audio_options.prepare_audio", side_effect=["a.flac", "b.flac"]):
            dialog._accept()
        self.assertEqual(tracks[0].playback_path, "a.wav")
        service.apply_audio_changes(dialog.audio_changes)
        service.duplicate([tracks[0].id])
        a, duplicate, b = service.tracks
        self.assertEqual((a.mr_model, a.pitch_semitones, b.pitch_semitones), ("umx", -5, 3))
        self.assertEqual((duplicate.file_path, duplicate.playback_path), ("a.wav", "a.flac"))
        dialog.deleteLater()

    @unittest.skipUnless(shutil.which("ffmpeg"), "requires FFmpeg")
    def test_saved_pitch_survives_project_package_and_audio_export(self):
        import numpy as np
        import soundfile as sf
        from app.renderer.ffmpeg_renderer import FFmpegRenderer, RenderSettings

        with TemporaryDirectory() as raw:
            root = Path(raw)
            audio = root / "tone.wav"
            sf.write(audio, .25 * np.sin(np.arange(44100 * 3) * (440 * 2 * np.pi / 44100)), 44100)
            service = PlaylistService()
            track = PlaylistTrack(str(audio), "Tone", duration_seconds=3)
            service.add_tracks([track])
            dialog = ProjectAudioSettingsDialog(ProjectSettings(), Translator(), tracks=[track],
                                                ffmpeg_executable=shutil.which("ffmpeg"))
            dialog.track_options[0].key.setCurrentIndex(2)
            with patch("app.services.karaoke_audio.audio_dir", return_value=root), patch(
                    "app.dialogs.track_audio_options.QMessageBox.warning",
                    side_effect=lambda parent, title, message: self.fail(message)):
                dialog._accept()
            service.apply_audio_changes(dialog.audio_changes)
            dialog.deleteLater()
            path = ProjectService.save(root / "test.pvsproj", ProjectDocument(playlist=[track]))
            audio.unlink()
            Path(track.processed_audio_path).unlink()
            restored = ProjectService.load(path).playlist[0]
            self.assertTrue(Path(restored.file_path).is_file())
            self.assertEqual(sf.info(restored.playback_path).frames, 44100 * 3)
            output = root / "export.flac"
            FFmpegRenderer().render_audio([restored], output, RenderSettings())
            data, rate = sf.read(output)
            self.assertEqual(len(data), rate * 3)
            peak = np.argmax(abs(np.fft.rfft(data[rate:rate * 2, 0])))
            self.assertAlmostEqual(peak, 440 * 2 ** (5 / 12), delta=6)

    @unittest.skipUnless(shutil.which("ffmpeg"), "requires FFmpeg")
    def test_export_reuses_mix_but_invalidates_edits_and_bitrate(self):
        import numpy as np
        import soundfile as sf
        from app.renderer.ffmpeg_renderer import FFmpegRenderer, RenderSettings
        from app.preview.gapless_audio_cache import GaplessPreviewCache

        with TemporaryDirectory() as raw, patch(
                "app.preview.gapless_audio_cache.GAPLESS_PREVIEW_CACHE", GaplessPreviewCache()):
            root = Path(raw)
            for hz in (220, 440):
                sf.write(root / f"{hz}.wav", .3 * np.sin(np.arange(44100) * (hz * 2 * np.pi / 44100)), 44100)
            track = PlaylistTrack(str(root / "220.wav"), "A", duration_seconds=1)
            renderer = FFmpegRenderer()
            settings = RenderSettings()
            plans = []
            renderer.prepare_playlist_audio([track], root, settings, audio_codec="flac", plan_callback=plans.append)
            with patch.object(renderer, "_normalize_audio", wraps=renderer._normalize_audio) as decode:
                first = renderer.prepare_playlist_audio([track], root, settings, plan_callback=plans.append)
                before = first.read_bytes()
                self.assertEqual(plans[0], plans[1])
                decode.assert_not_called()
                with patch.object(renderer, "_run", side_effect=AssertionError("cached AAC re-encoded")):
                    result = renderer.prepare_playlist_audio([track], root, settings)
                    self.assertEqual(result.read_bytes(), before)
                other = renderer.prepare_playlist_audio([track], root, RenderSettings(audio_bitrate="128k"))
                self.assertNotEqual(other.read_bytes(), before)
                track.volume_db = -2
                renderer.prepare_playlist_audio([track], root, settings)
                self.assertEqual(decode.call_count, 1)
                track.processed_audio_path = str(root / "440.wav")
                changed = renderer.prepare_playlist_audio([track], root, settings)
                self.assertNotEqual(changed.read_bytes(), before)
                self.assertEqual(decode.call_count, 2)

    def test_large_mix_budget_shrinks_when_disk_space_is_low(self):
        from types import SimpleNamespace
        from app.preview.gapless_audio_cache import GaplessPreviewCache
        from app.timeline.compiler import compile_playlist

        cache = GaplessPreviewCache()
        self.addCleanup(cache.clear)
        plan = compile_playlist([PlaylistTrack("a", "a", duration_seconds=1)])
        with TemporaryDirectory() as raw:
            path = Path(raw) / "sample"
            path.write_bytes(b"12345678")
            with patch("app.preview.gapless_audio_cache.shutil.disk_usage",
                       return_value=SimpleNamespace(free=70)):
                cache.remember(("too big",), path, plan)
                self.assertIsNone(cache.restore(("too big",), path.with_suffix(".flac")))

    @unittest.skipUnless(shutil.which("ffmpeg"), "requires FFmpeg")
    def test_long_meter_reads_whole_song_and_preserves_pcm(self):
        from threading import Event
        import numpy as np
        import soundfile as sf
        from app.renderer.ffmpeg_renderer import FFmpegRenderer, RenderSettings

        with TemporaryDirectory() as raw:
            root = Path(raw)
            source = root / "long.flac"
            t = np.arange(44100 * 50) / 44100
            sf.write(source, np.sin(2*np.pi*220*t) * np.where(t < 10, .5, .01), 44100)
            track = PlaylistTrack(str(source), "long", duration_seconds=50, volume_db=2, eq_db=[1, 2, 0, 0, 0])
            renderer = FFmpegRenderer()
            meters = {}
            segments = renderer._normalize_audio([track, track], root, RenderSettings(), None, Event(),
                                                 sample_accurate=True, meters=meters)
            self.assertEqual(segments[0], segments[1])
            blocks, peak = meters[segments[0]]
            self.assertEqual(len(blocks), 500)
            self.assertGreater(blocks[10], blocks[-10] + 25)
            self.assertTrue(np.isfinite(peak))
            self.assertEqual(renderer._measure_parallel_f32_loudness(segments, Event(), meters=meters),
                             renderer._measure_parallel_f32_loudness(segments, Event()))
            pcm = segments[0].read_bytes()
            joined, durations = renderer._join_gapless_pcm(segments, Event())
            self.assertEqual(durations, [50, 50])
            self.assertEqual(joined.read_bytes(), pcm * 2)
            reference = renderer._normalize_audio([track], root, RenderSettings(), None, Event(), sample_accurate=True)
            self.assertEqual(reference[0].read_bytes(), pcm)

    @unittest.skipUnless(shutil.which("ffmpeg"), "requires FFmpeg")
    def test_m4a_reuses_video_aac_without_another_encode(self):
        import numpy as np
        import soundfile as sf
        from app.renderer.ffmpeg_renderer import FFmpegRenderer, RenderSettings

        with TemporaryDirectory() as raw:
            root = Path(raw)
            source = root / "input.wav"
            sf.write(source, .25 * np.sin(2*np.pi*440*np.arange(44100)/44100), 44100)
            tracks = [PlaylistTrack(str(source), "A", duration_seconds=1)]
            renderer = FFmpegRenderer()
            renderer.prepare_playlist_audio(tracks, root, RenderSettings())
            with patch.object(renderer, "_run", wraps=renderer._run) as run:
                renderer.render_audio(tracks, root / "audio.m4a", RenderSettings())
                run.assert_called_once()
                args = run.call_args.args[0]
                self.assertEqual(args[args.index("-c:a") + 1], "copy")
                self.assertGreater((root / "audio.m4a").stat().st_size, 0)

    @unittest.skipUnless(shutil.which("ffmpeg"), "requires FFmpeg")
    def test_long_playlist_reuses_unchanged_tracks_after_edit_and_physical_join(self):
        from threading import Event
        import numpy as np
        import soundfile as sf
        from app.preview.gapless_audio_cache import GaplessPreviewCache
        from app.renderer.ffmpeg_renderer import FFmpegRenderer, RenderSettings

        cache = GaplessPreviewCache(max_bytes=10_000_000)
        self.addCleanup(cache.clear)
        with TemporaryDirectory() as raw, patch("app.preview.gapless_audio_cache.TRACK_PCM_CACHE", cache):
            root = Path(raw)
            tracks = []
            for freq in (330, 440, 550):
                path = root / f"{freq}.wav"
                sf.write(path, .1 * np.sin(2*np.pi*freq*np.arange(44100)/44100), 44100)
                # Trigger the long-playlist policy with metadata. Actual sample counts still rule.
                tracks.append(PlaylistTrack(str(path), path.stem, duration_seconds=210))
            renderer = FFmpegRenderer()

            def decode(name):
                folder = root / name
                folder.mkdir()
                return renderer._normalize_audio(tracks, folder, RenderSettings(), None, Event(),
                                                 sample_accurate=True, meters={})

            segments = decode("before")
            initial = [s.read_bytes() for s in segments]
            joined, _ = renderer._join_gapless_pcm(segments, Event())
            self.assertEqual(joined.read_bytes(), b"".join(initial))
            tracks[1].volume_db = -4
            with patch.object(renderer, "_run", wraps=renderer._run) as run:
                edited = decode("after")
                run.assert_called_once()
            self.assertEqual(edited[0].read_bytes(), initial[0])
            self.assertNotEqual(edited[1].read_bytes(), initial[1])
            self.assertEqual(edited[2].read_bytes(), initial[2])
