"""Undo, history and project opening must not redo work for unchanged media."""

from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

from PySide6.QtGui import QImage

from app.models.playlist import PlaylistTrack
from app.models.project import ProjectDocument
from app.models.source import Source, SourceType
from app.preview import album_art
from app.services.history_service import HistoryService
from app.services.project_content_service import ProjectContentService
from tests.main_window_base import MainWindowTestCase


def _cues(text):
    return [{"start": 0.0, "end": 1.0, "text": text}]


class HistorySharingTests(unittest.TestCase):
    def test_one_edited_track_shares_the_other_tracks(self):
        history = HistoryService()
        tracks = [{"id": str(i), "title": "a", "lyrics": _cues(str(i))} for i in range(3)]
        history.reset({"playlist": tracks})
        tracks[1]["title"] = "b"
        history.commit({"playlist": tracks})
        before, after = (snapshot["playlist"] for snapshot in history._snapshots)
        self.assertIs(before[0], after[0])
        self.assertIs(before[2], after[2])
        self.assertEqual((before[1]["title"], after[1]["title"]), ("a", "b"))
        tracks[0]["lyrics"][0]["text"] = "live edit"
        self.assertEqual(after[0]["lyrics"][0]["text"], "0")

    def test_reordered_removed_and_duplicate_entries_are_kept_exactly(self):
        history = HistoryService()
        first = [{"id": "a", "v": 1}, {"id": "b", "v": 2}, {"v": 3}]
        second = [{"id": "b", "v": 2}, {"id": "a", "v": 9}, {"id": "a", "v": 1}, {"v": 3}]
        history.reset({"playlist": first})
        history.commit({"playlist": second})
        self.assertEqual(history.undo()["playlist"], first)
        self.assertEqual(history.redo()["playlist"], second)

    def test_undo_returns_live_entries_only_where_nothing_changed(self):
        history = HistoryService()
        history.reset({"playlist": [{"id": "a", "v": 1}, {"id": "b", "v": 1}]})
        live = {"playlist": [{"id": "a", "v": 1}, {"id": "b", "v": 2}]}
        history.commit(live)
        restored = history.undo(live)["playlist"]
        self.assertIs(restored[0], live["playlist"][0])
        self.assertEqual(restored[1], {"id": "b", "v": 1})
        restored[1]["v"] = 99  # a detached copy: history is not affected
        self.assertEqual(history._snapshots[0]["playlist"][1]["v"], 1)


class UndoReuseTests(MainWindowTestCase):
    def setUp(self):
        super().setUp()
        self.window._apply_project(ProjectDocument(
            sources=[Source(SourceType.TEXT, "Text", x=1.0)],
            playlist=[PlaylistTrack(f"{i}.wav", f"Song {i}", lyrics=_cues(str(i))) for i in range(4)],
        ))
        self.window._history_timer.stop()
        self.window.history.reset(self.window._project_document().to_dict())

    def test_source_undo_leaves_the_playlist_untouched(self):
        window, announced = self.window, []
        source = window.store.sources()[0].id
        tracks = window.playlist_service.tracks
        window.store.update(source, x=50.0)
        window.playlist_service.playlist_changed.connect(lambda: announced.append(True))
        window._undo()
        self.assertEqual(window.store.get(source).x, 1.0)
        window._redo()
        self.assertEqual(window.store.get(source).x, 50.0)
        self.assertEqual(announced, [])
        self.assertTrue(all(a is b for a, b in zip(tracks, window.playlist_service.tracks, strict=True)))

    def test_track_undo_restores_edits_order_and_removals(self):
        window, service = self.window, self.window.playlist_service
        original = window._project_document().to_dict()["playlist"]
        ids = [track.id for track in service.tracks]
        service.update_track(ids[1], title="Renamed", lyrics=_cues("new"))
        window.history_controller.flush_pending()
        service.reorder(list(reversed(ids)))
        window.history_controller.flush_pending()
        service.remove([ids[0]])
        window.history_controller.flush_pending()
        edited = window._project_document().to_dict()["playlist"]
        for _ in range(3):
            window._undo()
        self.assertEqual(window._project_document().to_dict()["playlist"], original)
        self.assertEqual(window.playlist_editor.list_widget.count(), 4)
        for _ in range(3):
            window._redo()
        self.assertEqual(window._project_document().to_dict()["playlist"], edited)
        self.assertEqual(window.playlist_editor.list_widget.count(), 3)


class ProjectOpeningTests(unittest.TestCase):
    def test_library_resolves_an_existing_path_once_but_rechecks_a_missing_one(self):
        with TemporaryDirectory() as raw:
            service, media = ProjectContentService(), Path(raw).resolve() / "a.png"
            missing = service._key(str(media))
            self.assertEqual(service._keys, {})
            media.touch()
            self.assertEqual(service._key(str(media)), missing)
            with patch.object(Path, "resolve", side_effect=AssertionError("asked the disk again")):
                self.assertEqual(service._key(str(media)), missing)
            service.replace([])
            self.assertEqual(service._keys, {})

    def test_shared_cover_is_decoded_once_and_cancellation_stops(self):
        with TemporaryDirectory() as raw:
            cover = Path(raw) / "cover.png"
            image = QImage(300, 200, QImage.Format.Format_RGB32)
            image.fill(0x336699)
            self.assertTrue(image.save(str(cover)))
            pairs = [(f"{i}.wav", str(cover)) for i in range(5)] + [("none.wav", "")]
            album_art._cached_thumbnail.cache_clear()
            cancelled = threading.Event()
            cancelled.set()
            album_art.prewarm_cover_thumbnails(pairs, cancelled)
            self.assertEqual(album_art._cached_thumbnail.cache_info().misses, 0)
            album_art.prewarm_cover_thumbnails(pairs)
            self.assertEqual(album_art._cached_thumbnail.cache_info().misses, 1)
            self.assertFalse(album_art.prewarm_cover_thumbnail(*pairs[0]).isNull())
            self.assertEqual(album_art._cached_thumbnail.cache_info().misses, 1)


if __name__ == "__main__":
    unittest.main()
