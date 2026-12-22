"""Remove temp folders an earlier export/preview left behind after a crash or kill."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import logging
import re
import shutil
import stat
from tempfile import TemporaryDirectory, gettempdir
import time

from PySide6.QtCore import QLockFile

from app.utils.native_staging_owner import (
    OWNER_FILE, WORKER_FILE, native_staging_job_id, observe_native_staging_process, observe_native_staging_children,
)

# Legacy TemporaryDirectory prefixes eligible for the existing age-based sweep.
# "playlist-video-" also covers "playlist-video-frames-".
STALE_PREFIXES = (
    "playlist-video-",
    "playlist-audio-",
    "playlist-preview-audio-",
    "playlist-gapless-cache-",
    "playlist-timestamps-",
)


# Native workers may outlive a killed GUI. Age and a recognizable name are
# insufficient for deletion. Never discard a job containing potential media.
NATIVE_TEMP_PREFIXES = (
    "mms-native-audio-",
    "mms-native-complete-",
    "mms-native-stream-",
)
LOGGER = logging.getLogger(__name__)


class PreviewTemporaryDirectory(TemporaryDirectory):
    """Hold a lease until playback and the session cache release their files."""

    def __init__(self, *, prefix: str, ignore_cleanup_errors: bool = True):
        super().__init__(prefix=prefix, ignore_cleanup_errors=ignore_cleanup_errors)
        root = Path(self.name)
        self._lease = _preview_lock(root)
        if not self._lease.tryLock(0):
            raise OSError(f"Cannot lock preview directory: {root}")
        (root / ".preview-cache").touch()

    def cleanup(self) -> None:
        self._lease.unlock()
        super().cleanup()
        root = Path(self.name)
        if root.exists():
            # rmtree may have removed the marker before hitting a locked file.
            try:
                if _regular_directory(root.lstat()):
                    (root / ".preview-cache").touch()
            except OSError:
                LOGGER.debug("Could not restore preview marker", exc_info=True)
            LOGGER.warning("Preview cleanup deferred until restart: %s", self.name)


def _preview_lock(root: Path) -> QLockFile:
    lease = QLockFile(str(root / ".preview.lock"))
    lease.setStaleLockTime(0)
    return lease


def _regular_directory(info) -> bool:
    return stat.S_ISDIR(info.st_mode) and not (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def find_stale_native_temp_dirs(max_age_days: float = 2.0, root: Path | None = None) -> tuple[Path, ...]:
    """Read-only inventory of old native staging candidates, not proven orphans.

    Inspect only immediate children, without following links or reparse points.
    A recent child write excludes the candidate even if the directory is old.
    No recursive deletion or output-directory scanning is performed.
    """
    cutoff = time.time() - max_age_days * 86_400
    candidates = []
    try:
        entries = list((root if root is not None else Path(gettempdir())).iterdir())
    except OSError:
        return ()
    for entry in entries:
        if not entry.name.startswith(NATIVE_TEMP_PREFIXES):
            continue
        try:
            info = entry.lstat()
            if not _regular_directory(info) or info.st_mtime >= cutoff:
                continue
            for child in entry.iterdir():
                child_info = child.lstat()
                if (child_info.st_mtime >= cutoff
                        or stat.S_ISLNK(child_info.st_mode)
                        or getattr(child_info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                    break
            else:
                candidates.append(entry)
        except OSError:
            continue  # inaccessible or changed while scanning: never assume orphaned
    return tuple(sorted(candidates))


@dataclass(frozen=True)
class NativeStagingObservation:
    directory: Path
    stale: bool
    owner: str
    worker: str | None
    children: tuple[tuple[str, int], ...]


@dataclass(frozen=True)
class NativeStagingJob:
    job_id: str | None
    members: tuple[NativeStagingObservation, ...]

    @property
    def status(self) -> str:
        """Observed evidence only: no status authorizes deletion."""
        states = []
        for member in self.members:
            states.append(member.owner)
            if member.worker is not None:
                states.append(member.worker)
            states.extend(state for state, count in member.children if count)
        if "running" in states:
            return "running_observed"
        if any(not member.stale for member in self.members):
            return "recent_or_uninspected"
        if self.job_id is None or any(
            state not in ("exited", "pid_reused", "not_observed") for state in states
        ):
            return "incomplete"
        return "no_running_recorded_process_observed"


def inspect_stale_native_jobs(max_age_days: float = 2.0, root: Path | None = None) -> tuple[NativeStagingJob, ...]:
    """Group stale candidates with observed same-job siblings, including fresh ones.

    This is a read-only, non-atomic system-temp inventory. Missing records,
    inaccessible siblings, other filesystems and untracked processes may exist.
    Unassociated directories are never grouped together. No deletion decision
    may be made from these observations alone.
    """
    root = root if root is not None else Path(gettempdir())
    stale = set(find_stale_native_temp_dirs(max_age_days, root))
    if not stale:
        return ()
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return ()
    groups: dict[str | Path, list[NativeStagingObservation]] = {}
    job_ids: dict[str | Path, str | None] = {}
    for entry in entries:
        if not entry.name.startswith(NATIVE_TEMP_PREFIXES):
            continue
        try:
            if not _regular_directory(entry.lstat()):
                continue
        except OSError:
            continue
        job_id = native_staging_job_id(entry)
        # A missing UUID does not imply a shared owner or a shared job.
        key = job_id if job_id is not None else entry
        observation = NativeStagingObservation(
            directory=entry, stale=entry in stale,
            owner=observe_native_staging_process(entry),
            worker=(observe_native_staging_process(entry, worker=True)
                    if entry.name.startswith("mms-native-stream-") else None),
            children=tuple(sorted(observe_native_staging_children(entry).items())),
        )
        groups.setdefault(key, []).append(observation)
        job_ids[key] = job_id
    return tuple(
        NativeStagingJob(job_ids[key], tuple(members))
        for key, members in groups.items() if any(member.stale for member in members)
    )


def _disposable_staging_files(member: NativeStagingObservation, job_id: str, cutoff: float):
    """Only process records and known empty outputs are disposable."""
    folder = member.directory
    info = folder.lstat()
    if (not _regular_directory(info) or info.st_mtime >= cutoff
            or native_staging_job_id(folder) != job_id):
        return None
    stream = folder.name.startswith("mms-native-stream-")
    files = {}
    for path in folder.iterdir():
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_mtime >= cutoff
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            return None
        if path.name == OWNER_FILE or (stream and path.name == WORKER_FILE):
            pass
        elif re.fullmatch(r"\.mms-child-[a-f0-9]{32}\.json", path.name):
            pass
        elif info.st_size or not re.fullmatch(
            r"(?:complete\.(?:h264|hevc|av1|ivf|json)|playlist_audio\.(?:m4a|flac|wav))(?:\.part)?",
            path.name,
        ):
            return None
        files[path] = (info.st_ino, info.st_size, info.st_mtime_ns)
    inactive = {"not_observed", "pid_reused", "exited"}
    if (observe_native_staging_process(folder) not in inactive
            or (stream and observe_native_staging_process(folder, worker=True) not in inactive)
            or not set(observe_native_staging_children(folder)).issubset(inactive)):
        return None
    return files


def _prune_empty_native_job(job: NativeStagingJob, cutoff: float) -> int:
    if not job.job_id or job.status != "no_running_recorded_process_observed":
        return 0
    removed = 0
    try:
        # Preflight the entire job before touching even a metadata-only sibling.
        plans = []
        for member in job.members:
            files = _disposable_staging_files(member, job.job_id, cutoff)
            if files is None:
                return 0
            plans.append((member, files))
        for member, files in plans:
            if files != _disposable_staging_files(member, job.job_id, cutoff):
                break
            # Never recurse or delete an unexpected late arrival. Owner goes last.
            for path in sorted(files, key=lambda p: p.name == OWNER_FILE):
                path.unlink()
            member.directory.rmdir()
            removed += 1
            LOGGER.info("Removed empty native staging: %s job=%s", member.directory, job.job_id)
    except OSError:
        LOGGER.warning("Native staging cleanup deferred: %s", job.job_id, exc_info=True)
    return removed


def sweep_stale_temp_dirs(max_age_days: float = 2.0, root: Path | None = None) -> int:
    """Delete app temp folders untouched for ``max_age_days``; return how many went.

    The legacy age guard reduces but does not eliminate live-instance risk.
    Native jobs with unknown state or any potential recovery media are retained.
    """
    cutoff = time.time() - max_age_days * 86_400
    removed = 0
    try:
        entries = list((root if root is not None else Path(gettempdir())).iterdir())
    except OSError:
        return 0
    for entry in entries:
        try:
            if not entry.name.startswith(STALE_PREFIXES):
                continue
            info = entry.lstat()
            if not _regular_directory(info):
                continue
            if entry.name.startswith(("playlist-preview-audio-", "playlist-gapless-cache-")):
                # Only marked directories participate in immediate crash recovery.
                # Older installations never acquired leases.
                managed = (entry / ".preview-cache").is_file()
                if not managed and (info.st_mtime >= cutoff or any(
                    child.lstat().st_mtime >= cutoff for child in entry.iterdir()
                )):
                    continue
                lease = _preview_lock(entry)
                if not lease.tryLock(0):
                    continue
                # mkdtemp names are never reopened by other preview sessions.
                lease.unlock()
            elif info.st_mtime >= cutoff:
                continue
            elif entry.name.startswith(("playlist-video-", "playlist-audio-")):
                # Legacy exporters have no trustworthy process or job records.
                # A non-empty stream, frame or audio file may be the only copy.
                children = list(entry.iterdir())
                for child in children:
                    child_info = child.lstat()
                    if (child_info.st_size or child_info.st_mtime >= cutoff
                            or not stat.S_ISREG(child_info.st_mode)
                            or getattr(child_info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                        break
                else:
                    for child in children:
                        if not child.lstat().st_size:
                            child.unlink()
                    entry.rmdir()
                    removed += 1
                continue
            shutil.rmtree(entry)
            removed += 1
        except OSError:
            LOGGER.warning("Temp cleanup deferred: %s", entry, exc_info=True)
    for job in inspect_stale_native_jobs(max_age_days=max_age_days, root=root):
        cleaned = _prune_empty_native_job(job, cutoff)
        removed += cleaned
        for member in job.members[cleaned:]:
            if member.stale:
                LOGGER.info(
                    "Possible stale native export staging (preserved): %s job=%s "
                    "owner=%s worker=%s children=%s job_status=%s observed_members=%d",
                    member.directory, job.job_id or "unknown", member.owner,
                    member.worker or "not_expected", dict(member.children),
                    job.status, len(job.members),
                )
    return removed
