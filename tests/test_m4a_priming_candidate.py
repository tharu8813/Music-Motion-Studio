from concurrent.futures import CancelledError
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from scripts.m4a_priming_candidate import MAX_COPY_BYTES, no_edit_copy
from app.services.m4a_priming import MIN_FREE_BYTES


def box(kind, payload):
    return struct.pack(">I4s", len(payload) + 8, kind) + payload


def fixture():
    timescale = b"\0" * 12 + struct.pack(">I", 48000) + b"\0" * 4
    edit = b"\0" * 4 + struct.pack(">IIiI", 1, 96000, 1024, 65536)
    description = b"\0" * 4 + struct.pack(">I", 1) + box(b"mp4a", b"\0" * 28)
    media = box(b"hdlr", b"\0" * 8 + b"soun") + box(b"mdhd", timescale)
    media += box(b"minf", box(b"stbl", box(b"stsd", description)))
    track = box(b"edts", box(b"elst", edit)) + box(b"mdia", media)
    return box(b"mdat", b"sample-payload") + box(
        b"moov", box(b"mvhd", timescale) + box(b"trak", track))


class M4APrimingCandidateTests(unittest.TestCase):
    def test_copy_changes_only_edit_type_and_cleans_up(self):
        with TemporaryDirectory() as folder:
            source = Path(folder) / "original.m4a"
            original = fixture()
            source.write_bytes(original)
            with no_edit_copy(source, Event()) as (target, offset, duration):
                self.assertEqual(offset, 1024 / 48000)
                self.assertEqual(duration, 2.0)
                self.assertEqual(target.read_bytes(), original.replace(b"edts", b"free", 1))
                self.assertEqual(source.read_bytes(), original)
            self.assertFalse(target.exists())
            self.assertEqual(source.read_bytes(), original)

    def test_accepts_stable_but_different_path_and_handle_identity(self):
        # Simulate Windows path stat returning different identity metadata
        # from fstat, even though both refer to an unchanged source.
        with TemporaryDirectory() as folder:
            source = Path(folder) / "original.m4a"
            original = fixture()
            source.write_bytes(original)
            real_stat = Path.stat

            def path_stat(path, *args, **kwargs):
                info = real_stat(path, *args, **kwargs)
                if path != source:
                    return info
                return SimpleNamespace(
                    st_dev=info.st_dev + 100, st_ino=info.st_ino + 100,
                    st_size=info.st_size, st_mtime_ns=info.st_mtime_ns,
                    st_ctime_ns=info.st_ctime_ns,
                )

            with patch.object(Path, "stat", path_stat):
                with no_edit_copy(source, Event()) as (target, _, _):
                    self.assertEqual(target.read_bytes(), original.replace(b"edts", b"free", 1))
                self.assertFalse(target.exists())
            self.assertEqual(source.read_bytes(), original)

    def test_rejects_path_identity_change_during_copy(self):
        with TemporaryDirectory() as folder:
            source = Path(folder) / "original.m4a"
            original = fixture()
            source.write_bytes(original)
            real_stat = Path.stat
            calls = 0

            def path_stat(path, *args, **kwargs):
                nonlocal calls
                info = real_stat(path, *args, **kwargs)
                if path != source:
                    return info
                calls += 1
                return SimpleNamespace(
                    st_dev=info.st_dev, st_ino=info.st_ino + int(calls >= 3),
                    st_size=info.st_size, st_mtime_ns=info.st_mtime_ns,
                    st_ctime_ns=info.st_ctime_ns,
                )

            with patch.object(Path, "stat", path_stat):
                with self.assertRaisesRegex(ValueError, "Source changed while copying"):
                    with no_edit_copy(source, Event()):
                        self.fail("changed source must not yield a candidate")
            self.assertGreaterEqual(calls, 3)
            self.assertEqual(source.read_bytes(), original)

    def test_rejects_limit_and_cancellation_without_modification(self):
        with TemporaryDirectory() as folder:
            source = Path(folder) / "original.m4a"
            original = fixture()
            source.write_bytes(original)
            with self.assertRaises(ValueError), no_edit_copy(source, Event(), limit=1):
                self.fail("oversized copy")
            cancel = Event()
            cancel.set()
            with self.assertRaises(CancelledError), no_edit_copy(source, cancel):
                self.fail("cancelled copy")
            self.assertEqual(source.read_bytes(), original)

    def test_temporary_volume_preflight_and_cleanup(self):
        with TemporaryDirectory() as folder:
            source = Path(folder) / "original.m4a"
            original = fixture()
            source.write_bytes(original)
            for free in (len(original) - 1, len(original) + MIN_FREE_BYTES - 1):
                with self.subTest(free=free), patch(
                    "app.services.m4a_priming.shutil.disk_usage",
                    return_value=SimpleNamespace(free=free),
                ) as usage:
                    with self.assertRaisesRegex(OSError, "Insufficient temporary disk space"):
                        with no_edit_copy(source, Event()):
                            self.fail("insufficient space must not yield")
                    candidate_dir = Path(usage.call_args.args[0])
                    self.assertFalse(candidate_dir.exists())
            with patch("app.services.m4a_priming.shutil.disk_usage",
                       return_value=SimpleNamespace(free=len(original) + MIN_FREE_BYTES)):
                with no_edit_copy(source, Event()) as (target, _, _):
                    self.assertEqual(target.read_bytes(), original.replace(b"edts", b"free", 1))
                self.assertFalse(target.exists())
            self.assertEqual(source.read_bytes(), original)

    def test_hard_cap_cannot_be_overridden(self):
        # Reject before copying or creating temporary storage.
        with TemporaryDirectory() as folder:
            source = Path(folder) / "oversize.m4a"
            with source.open("wb") as stream:
                stream.write(fixture())
                stream.truncate(MAX_COPY_BYTES + 1)
            with patch("app.services.m4a_priming.TemporaryDirectory") as temporary:
                with self.assertRaisesRegex(ValueError, "copy limit"):
                    with no_edit_copy(source, Event(), limit=MAX_COPY_BYTES + 1):
                        self.fail("hard cap must not be bypassed")
                temporary.assert_not_called()

    def test_rejects_unsupported_codec_and_fragmented_container(self):
        with TemporaryDirectory() as folder:
            source = Path(folder) / "original.m4a"
            for data in (fixture().replace(b"mp4a", b"alac", 1),
                         fixture() + box(b"moof", b"")):
                source.write_bytes(data)
                with self.assertRaises(ValueError), no_edit_copy(source, Event()):
                    self.fail("unsupported candidate")
                self.assertEqual(source.read_bytes(), data)


if __name__ == "__main__":
    unittest.main()
