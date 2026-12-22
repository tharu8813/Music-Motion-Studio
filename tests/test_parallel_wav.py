"""The parallel mix file: same samples as one pass, exact places, nothing left on failure."""

from __future__ import annotations

import os
import shutil
import struct
import subprocess
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import numpy as np

from app.ffmpeg.process import FFmpegProcessCancelled, FFmpegProcessError, run_ffmpeg
from app.models.playlist import PlaylistTrack
from app.renderer.ffmpeg_renderer import FFmpegRenderer, RenderSettings
from app.renderer.parallel_wav import FLOAT, WavPart, wav_header, write_wav_parts
from app.utils.subprocess_utils import hidden_process_kwargs

FFMPEG = os.environ.get("PLAYLIST_CANVAS_TEST_FFMPEG") or shutil.which("ffmpeg")


class WavHeaderTests(unittest.TestCase):
    def test_riff_sizes(self) -> None:
        header = wav_header(1000)
        self.assertEqual(len(header), 44)
        self.assertEqual(struct.unpack("<I", header[4:8])[0], 44 + 6000 - 8)
        self.assertEqual(struct.unpack("<I", header[40:44])[0], 6000)

    def test_more_than_4_gb_is_rf64(self) -> None:
        frames = 5 * 3600 * 48000
        header = wav_header(frames)
        self.assertEqual((header[:4], header[12:16]), (b"RF64", b"ds64"))
        riff, data, samples = struct.unpack("<QQQ", header[20:44])
        self.assertEqual((riff, data, samples), (len(header) + frames * 6 - 8, frames * 6, frames))


@unittest.skipUnless(FFMPEG, "FFmpeg is required")
class ParallelWavTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.output = self.root / "mix.wav"

    def _decode(self, path: Path) -> np.ndarray:
        raw = subprocess.run([FFMPEG, "-v", "error", "-i", str(path), "-c:a", "pcm_s32le", "-f", "s32le", "-"],
                             capture_output=True, check=True, **hidden_process_kwargs()).stdout
        return np.frombuffer(raw, "<i4").reshape(-1, 2)

    def _write(self, parts, cancel=None) -> None:
        write_wav_parts(Path(FFMPEG), parts, self.output, workers=3, cancel_event=cancel or threading.Event())

    @staticmethod
    def _part(level: float, count: int, made: int | None = None) -> WavPart:
        return WavPart(("-f", "lavfi", "-i", f"aevalsrc={level}|{-level}:s=48000:d=5"),
                       f"[0:a]{FLOAT},atrim=end_sample={made or count}[n]", count)

    def test_parts_land_in_their_own_place(self) -> None:
        counts = (48001, 31, 70003, 12345)
        self._write([self._part((index + 1) / 8, count) for index, count in enumerate(counts)])
        mix = self._decode(self.output)
        self.assertEqual(len(mix), sum(counts))
        start = 0
        for index, count in enumerate(counts):
            level = (index + 1) * 2 ** 28
            self.assertTrue((mix[start:start + count] == (level, -level)).all(), index)
            start += count

    def test_wrong_length_or_cancel_leaves_no_file(self) -> None:
        with self.assertRaises(FFmpegProcessError):
            self._write([self._part(0.1, 1000), self._part(0.1, 1000, made=999)])
        self.assertFalse(self.output.exists())
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(FFmpegProcessCancelled):
            self._write([self._part(0.1, 1000)], cancel)
        self.assertFalse(self.output.exists())

    def test_preview_mix_equals_the_single_pass(self) -> None:
        tracks = []
        for index in range(3):
            source = self.root / f"{index}.wav"
            # Loud, peaky and unequal: the stateful limiter works across every seam.
            subprocess.run([FFMPEG, "-v", "error", "-f", "lavfi", "-i",
                            f"anoisesrc=d={8 + index}:c=pink:a=0.{index + 4}:seed={index}:r=44100",
                            "-ac", "2", str(source)], check=True, **hidden_process_kwargs())
            tracks.append(PlaylistTrack(str(source), str(index), duration_seconds=8.0 + index))
        for mode in ("none", "crossfade"):
            with self.subTest(mode=mode):
                mixes = []
                for codec in ("flac", "wav"):
                    folder = self.root / f"{mode}-{codec}"
                    folder.mkdir()
                    renderer = FFmpegRenderer(FFMPEG)
                    path = renderer.prepare_playlist_audio(
                        tracks, folder, RenderSettings(), transition_mode=mode, crossfade_seconds=2.0,
                        audio_codec=codec,
                    )
                    self.assertEqual(path.suffix, f".{codec}")
                    mixes.append(self._decode(path))
                np.testing.assert_array_equal(*mixes)

    def test_failed_parallel_write_falls_back_to_the_single_pass(self) -> None:
        tracks = []
        for index in range(2):
            source = self.root / f"{index}.wav"
            subprocess.run([FFMPEG, "-v", "error", "-f", "lavfi", "-i", "anoisesrc=d=11:c=pink:a=0.5",
                            "-ac", "2", str(source)], check=True, **hidden_process_kwargs())
            tracks.append(PlaylistTrack(str(source), str(index), duration_seconds=11.0))
        folder = self.root / "out"
        folder.mkdir()
        with patch("app.renderer.ffmpeg_renderer.write_wav_parts",
                   side_effect=FFmpegProcessError("disk")) as parallel:
            path = FFmpegRenderer(FFMPEG).prepare_playlist_audio(
                tracks, folder,
                RenderSettings(), audio_codec="wav",
            )
        parallel.assert_called_once()
        self.assertEqual(len(self._decode(path)), 22 * 44100 * 48000 // 44100)

    def test_batched_log_keeps_every_line_and_the_error(self) -> None:
        lines: list[str] = []
        run_ffmpeg([FFMPEG, "-hide_banner", "-loglevel", "info", "-f", "lavfi", "-i", "sine=d=120",
                    "-af", "ebur128=framelog=info", "-f", "null", "-"], stderr_parser=lines.append)
        self.assertEqual(sum(" M:" in line for line in lines), 1200)
        self.assertTrue(any("Integrated loudness" in line for line in lines))
        with self.assertRaisesRegex(FFmpegProcessError, "missing-file"):
            run_ffmpeg([FFMPEG, "-v", "error", "-i", "missing-file", "-f", "null", "-"], stderr_parser=lines.append)


if __name__ == "__main__":
    unittest.main()
