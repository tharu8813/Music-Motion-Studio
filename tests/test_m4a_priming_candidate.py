from concurrent.futures import CancelledError
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
from threading import Event
import unittest

from scripts.m4a_priming_candidate import no_edit_copy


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
