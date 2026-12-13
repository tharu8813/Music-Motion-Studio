"""Process termination at recovery publication boundaries, not power-loss testing."""

from hashlib import sha256
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest

from app.models.project import ProjectDocument, ProjectSettings
from app.models.source import Source, SourceType
from app.services.autosave_service import AutosaveService
from app.services.project_service import ProjectService

ROOT = Path(__file__).resolve().parents[1]

# Only this isolated child intercepts publication, using the actual writer,
# actual fsync and actual atomic replace. Parent kills it at a known boundary.
CHILD = r"""
from pathlib import Path
import sys
import time
from unittest.mock import patch

from app.services.autosave_service import AutosaveService

root, session_id, project_path, snapshot_path, phase = sys.argv[1:]
root, project_path, snapshot_path = map(Path, (root, project_path, snapshot_path))
service = AutosaveService(root)
service._session_id = session_id
assert service._path_for(project_path) == snapshot_path
previous = service.load_snapshot(snapshot_path)
document = previous.document
document.settings.export_preferences["fps"] = 120
document.sources[0].name = "New complete snapshot"
original_replace = Path.replace

def stop_at_boundary(source, target):
    assert Path(target) == snapshot_path
    if phase == "after":
        original_replace(source, target)
    (root / "ready").write_text(phase, encoding="ascii")
    while True:
        time.sleep(.05)

with patch.object(Path, "replace", stop_at_boundary):
    service.write_document_data(document.to_dict(), project_path,
                                base_revision=previous.base_revision)
raise AssertionError("child unexpectedly returned")
"""


class AutosaveProcessTerminationTests(unittest.TestCase):
    def test_process_death_preserves_last_published_snapshot(self):
        for phase, fps in (("before", 60), ("after", 120)):
            with self.subTest(phase=phase), TemporaryDirectory(prefix="mms-recovery-kill-") as raw:
                root = Path(raw)
                document = ProjectDocument(
                    sources=[Source(SourceType.TEXT, "Last complete snapshot")],
                    settings=ProjectSettings(created_at="", created_app_version="",
                        content_mode="reference",
                        export_preferences={"engine": "ffmpeg", "fps": 60, "format": "mkv"}),
                )
                project = ProjectService.save(root / "original.pvsproj", document)
                original_hash = sha256(project.read_bytes()).hexdigest()
                revision = ProjectService.revision(project)
                self.assertIsNotNone(revision)
                service = AutosaveService(root)
                baseline = service.save(document, project, base_revision=revision)
                previous_bytes = baseline.path.read_bytes()
                # Keep an independent session's recovery to verify scan
                # isolation and prevent a false pass due to a global clear.
                other = AutosaveService(root).save(ProjectDocument(), None)
                other_bytes = other.path.read_bytes()
                environment = os.environ.copy()
                environment.setdefault("QT_QPA_PLATFORM", "offscreen")
                with (root / "child.log").open("w+b") as log:
                    child = subprocess.Popen(
                        [sys.executable, "-c", CHILD, str(root), service._session_id,
                         str(project), str(baseline.path), phase],
                        cwd=ROOT, env=environment, stdout=log, stderr=subprocess.STDOUT,
                    )
                    try:
                        deadline = monotonic() + 30
                        ready = root / "ready"
                        while not ready.exists() and child.poll() is None and monotonic() < deadline:
                            sleep(.02)
                        # File creation can precede its contents; wait for
                        # the complete marker while the child remains alive.
                        while ready.exists() and ready.read_text("ascii") != phase and child.poll() is None and monotonic() < deadline:
                            sleep(.02)
                        if not ready.exists() or ready.read_text("ascii") != phase or child.poll() is not None:
                            log.seek(0)
                            self.fail("Child failed to reach publication boundary: " +
                                      log.read().decode("utf-8", errors="replace"))
                        # Before publication, the fully synced temporary file
                        # exists beside the old snapshot. It is not a recovery.
                        if phase == "before":
                            temporary, = service.directory.glob("*.tmp")
                            self.assertEqual(baseline.path.read_bytes(), previous_bytes)
                            self.assertEqual(AutosaveService.load_snapshot(temporary)
                                             .document.settings.export_preferences["fps"], 120)
                        else:
                            self.assertNotEqual(baseline.path.read_bytes(), previous_bytes)
                            self.assertEqual(list(service.directory.glob("*.tmp")), [])
                        child.kill()
                        child.wait(timeout=10)
                        self.assertNotEqual(child.returncode, 0)
                    finally:
                        if child.poll() is None:
                            child.kill()
                            child.wait(timeout=10)

                restarted = AutosaveService(root)
                snapshots, problems = restarted.scan_recoveries()
                self.assertEqual(problems, [])
                self.assertEqual({item.path for item in snapshots}, {baseline.path, other.path})
                recovered = restarted.load_snapshot(baseline.path)
                self.assertEqual(recovered.document.settings.export_preferences,
                                 {"engine": "ffmpeg", "fps": fps, "format": "mkv"})
                self.assertEqual(recovered.document.sources[0].name,
                    "Last complete snapshot" if phase == "before" else "New complete snapshot")
                self.assertEqual(recovered.document.settings.created_at, "")
                self.assertEqual(recovered.project_path, project)
                self.assertEqual(recovered.base_revision, revision)
                self.assertTrue(recovered.dirty)
                self.assertEqual(other.path.read_bytes(), other_bytes)
                self.assertEqual(sha256(project.read_bytes()).hexdigest(), original_hash)
                self.assertEqual(ProjectService.revision(project), revision)
                if phase == "before":
                    self.assertEqual(baseline.path.read_bytes(), previous_bytes)
                    self.assertEqual(len(list(service.directory.glob("*.tmp"))), 1)
                else:
                    self.assertEqual(list(service.directory.glob("*.tmp")), [])


if __name__ == "__main__":
    unittest.main()
