"""Project-scoped automatic backup and crash-recovery management."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
import threading
from time import sleep
from uuid import uuid4

from app.models.project import ProjectDocument
from app.services.project_service import ProjectError, ProjectRevision


class AutosaveSuperseded(ProjectError):
    """A queued recovery write became obsolete after the workspace was cleared."""


@dataclass(frozen=True, slots=True)
class RecoverySnapshot:
    """One durable recovery document plus the project it belongs to."""

    path: Path
    document: ProjectDocument
    project_path: Path | None
    saved_at: datetime
    dirty: bool = True
    base_revision: ProjectRevision | None = None


@dataclass(frozen=True, slots=True)
class RecoveryProblem:
    """A recovery file that could not be validated; it remains on disk."""

    path: Path
    reason: str


class AutosaveService:
    """Maintain separate, atomic crash-recovery snapshots for each project."""

    schema_version = 1
    # The project manifest is capped at 16 MiB. Allow extra headroom for
    # recovery's enclosing object and pretty-printed indentation.
    MAX_SNAPSHOT_BYTES = 32 * 1024 * 1024

    def __init__(self, directory: Path) -> None:
        self.directory = directory.resolve() / "recoveries"
        self._session_id = uuid4().hex
        self.generation = 0
        self._write_lock = threading.Lock()

    def save(
        self, document: ProjectDocument, project_path: Path | None, *, dirty: bool = True,
        base_revision: ProjectRevision | None = None,
    ) -> RecoverySnapshot:
        """Atomically store a snapshot without changing the user's project file.

        ``document.to_dict()`` reads the live models, so this call must stay on
        the thread that owns them; :meth:`write_document_data` does the rest and
        is safe to hand to a worker.
        """
        saved_at = datetime.now(UTC)
        target = self.write_document_data(
            document.to_dict(), project_path, saved_at, dirty=dirty, base_revision=base_revision,
        )
        return RecoverySnapshot(target, document, project_path, saved_at, dirty,
                                base_revision if project_path is not None else None)

    def write_document_data(
        self,
        document_data: dict[str, object],
        project_path: Path | None,
        saved_at: datetime | None = None,
        *, dirty: bool = True, expected_generation: int | None = None,
        base_revision: ProjectRevision | None = None,
    ) -> Path:
        """Atomically write a recovery snapshot from an already-serialized dict.

        ``document_data`` is plain ``ProjectDocument.to_dict()`` output, fully
        detached from the Qt models, so the JSON encoding and disk write here can
        run on a background thread while the user keeps editing.
        """
        saved_at = saved_at or datetime.now(UTC)
        target = self._path_for(project_path)
        payload = {
            "schema_version": self.schema_version,
            "saved_at": saved_at.isoformat(),
            "project_path": str(project_path.resolve()) if project_path else None,
            "document": document_data,
            "dirty": dirty,
            "base_revision": asdict(base_revision) if project_path is not None and base_revision is not None else None,
        }
        temporary_path: Path | None = None
        try:
            ProjectDocument.from_dict(document_data)
            self.directory.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(
                mode="wb", suffix=".tmp", dir=self.directory, delete=False,
            ) as temporary:
                temporary_path = Path(temporary.name)
                encoder = json.JSONEncoder(ensure_ascii=False, indent=2, allow_nan=False)
                written = 0
                for chunk in encoder.iterencode(payload):
                    encoded = chunk.encode("utf-8")
                    written += len(encoded)
                    if written > self.MAX_SNAPSHOT_BYTES:
                        raise ProjectError("Recovery snapshot exceeds the size limit.")
                    temporary.write(encoded)
                temporary.flush()
                # Keep the existing generation check and atomic replace, but
                # ensure the new snapshot is synced before it can replace the
                # previous recoverable version.
                os.fsync(temporary.fileno())
            self._publish_snapshot(temporary_path, target, expected_generation)
            return target
        except (OSError, TypeError, ValueError, RecursionError, OverflowError) as error:
            raise ProjectError(f"Could not save recovery snapshot: {error}") from error
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)

    def _publish_snapshot(self, temporary_path: Path, target: Path,
                          expected_generation: int | None) -> None:
        """Retry short Windows file-sharing conflicts without losing atomicity.

        Recovery readers (including other sessions) may briefly hold the old
        destination open without delete sharing. Never unlink it first.
        Release the lock while waiting, and recheck generation before each
        attempt so a clear can still supersede this write.
        """
        delays = (.025, .05, .1, .2, .4)
        for attempt in range(len(delays) + 1):
            try:
                with self._write_lock:
                    if expected_generation is not None and expected_generation != self.generation:
                        raise AutosaveSuperseded("Recovery write superseded by a newer project state.")
                    temporary_path.replace(target)
                return
            except PermissionError as error:
                # Win32 access denied can also be returned by MoveFileExW
                # when the destination is open. Bound retries even for a
                # permanent permission error; propagate the original failure.
                if getattr(error, "winerror", None) not in (5, 32, 33) or attempt == len(delays):
                    raise
            sleep(delays[attempt])

    def latest_recovery(self) -> RecoverySnapshot | None:
        """Return the newest valid recovery snapshot, leaving it intact for retry."""
        return next(iter(self.recoveries()), None)

    def recoveries(self) -> list[RecoverySnapshot]:
        """Return every valid recovery snapshot from newest to oldest."""
        snapshots, _ = self.scan_recoveries()
        return snapshots

    def scan_recoveries(self) -> tuple[list[RecoverySnapshot], list[RecoveryProblem]]:
        """Return valid snapshots and unreadable-file diagnostics in one scan.

        No recovery file is removed or modified, including malformed ones.
        """
        snapshots: list[RecoverySnapshot] = []
        problems: list[RecoveryProblem] = []
        if not self.directory.is_dir():
            return snapshots, problems
        for path in sorted(self.directory.glob("*.recovery.json")):
            try:
                snapshots.append(self.load_snapshot(path))
            except ProjectError as error:
                problems.append(RecoveryProblem(path, str(error)))
        snapshots.sort(key=lambda snapshot: snapshot.saved_at, reverse=True)
        return snapshots, problems

    def clear(self, project_path: Path | None) -> None:
        """Discard only the snapshot belonging to the specified workspace."""
        target = self._path_for(project_path)
        try:
            with self._write_lock:
                self.generation += 1
                target.unlink(missing_ok=True)
        except OSError as error:
            raise ProjectError(f"Could not remove recovery snapshot: {error}") from error

    def clear_snapshot(self, snapshot: RecoverySnapshot) -> None:
        """Discard an explicitly selected snapshot after the user confirms it."""
        try:
            if snapshot.path.is_file():
                snapshot.path.unlink()
        except OSError as error:
            raise ProjectError(f"Could not remove recovery snapshot: {error}") from error

    def _path_for(self, project_path: Path | None) -> Path:
        identity = str(project_path.resolve()) if project_path else "untitled-workspace"
        digest = sha256(identity.encode("utf-8")).hexdigest()[:20]
        return self.directory / f"{digest}-{self._session_id}.recovery.json"

    @staticmethod
    def _reject_nonfinite_constant(value: str):
        raise ValueError(f"Invalid JSON number: {value}")

    @staticmethod
    def _parse_base_revision(value: object) -> ProjectRevision | None:
        # Legacy or malformed optional revision metadata cannot authorize an
        # overwrite. Keep the recoverable document rather than discarding it.
        fields = ("device", "inode", "size", "modified_ns", "changed_ns")
        if not isinstance(value, dict) or set(value) != set(fields):
            return None
        if any(type(value[name]) is not int for name in fields):
            return None
        if any(value[name] < 0 for name in fields[:3]):
            return None
        return ProjectRevision(**value)

    @classmethod
    def load_snapshot(cls, path: Path) -> RecoverySnapshot:
        """Read a bounded validated snapshot, including an update handoff."""
        try:
            with path.open("rb") as source:
                # The bounded read also handles a file that grows after stat.
                if os.fstat(source.fileno()).st_size > cls.MAX_SNAPSHOT_BYTES:
                    raise ValueError("Recovery snapshot exceeds the size limit.")
                raw = source.read(cls.MAX_SNAPSHOT_BYTES + 1)
            if len(raw) > cls.MAX_SNAPSHOT_BYTES:
                raise ValueError("Recovery snapshot exceeds the size limit.")
            data = json.loads(raw.decode("utf-8"), parse_constant=cls._reject_nonfinite_constant)
            if not isinstance(data, dict):
                raise ValueError("Recovery root must be an object")
            version = data.get("schema_version")
            if type(version) is not int or version != cls.schema_version:
                raise ValueError("Unsupported recovery schema")
            saved_at = datetime.fromisoformat(data["saved_at"])
            if saved_at.tzinfo is None:
                saved_at = saved_at.replace(tzinfo=UTC)
            project_value = data.get("project_path")
            if project_value is not None and not isinstance(project_value, str):
                raise ValueError("Invalid recovery project path")
            project_path = Path(project_value) if project_value else None
            dirty = data.get("dirty", True)
            if not isinstance(dirty, bool):
                raise ValueError("Invalid recovery dirty flag")
            return RecoverySnapshot(
                path=path,
                document=ProjectDocument.from_dict(data["document"]),
                project_path=project_path,
                saved_at=saved_at,
                dirty=dirty,
                base_revision=cls._parse_base_revision(data.get("base_revision")) if project_path else None,
            )
        except (OSError, KeyError, TypeError, ValueError, RecursionError, OverflowError) as error:
            raise ProjectError(f"Could not open recovery snapshot: {error}") from error
