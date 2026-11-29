"""Remove temp folders an earlier export/preview left behind after a crash or kill."""

from __future__ import annotations

from pathlib import Path
import logging
import shutil
import stat
from tempfile import gettempdir
import time

from app.utils.native_staging_owner import (
    native_staging_job_id, observe_native_staging_process, observe_native_staging_children,
)

# Legacy TemporaryDirectory prefixes eligible for the existing age-based sweep.
# "playlist-video-" also covers "playlist-video-frames-".
STALE_PREFIXES = (
    "playlist-video-",
    "playlist-audio-",
    "playlist-preview-audio-",
    "playlist-timestamps-",
)


# Native workers may outlive a killed GUI. Age and a recognizable name are
# not proof of ownership or inactivity: inventory only, never auto-delete.
NATIVE_TEMP_PREFIXES = (
    "mms-native-audio-",
    "mms-native-complete-",
    "mms-native-stream-",
)
LOGGER = logging.getLogger(__name__)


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


def sweep_stale_temp_dirs(max_age_days: float = 2.0, root: Path | None = None) -> int:
    """Delete app temp folders untouched for ``max_age_days``; return how many went.

    The legacy age guard reduces but does not eliminate live-instance risk.
    Native staging is logged as a candidate only, without removal.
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
            if _regular_directory(info) and info.st_mtime < cutoff:
                shutil.rmtree(entry)
                removed += 1
        except OSError:
            continue  # still locked or already gone; retry next launch
    for candidate in find_stale_native_temp_dirs(max_age_days=max_age_days, root=root):
        LOGGER.info("Possible stale native export staging (preserved): %s job=%s owner=%s worker=%s children=%s",
                    candidate, native_staging_job_id(candidate) or "unknown",
                    observe_native_staging_process(candidate),
                    observe_native_staging_process(candidate, worker=True),
                    observe_native_staging_children(candidate))
    return removed
