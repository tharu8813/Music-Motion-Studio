"""Bound extracted project media without discarding the only copy of an asset."""
from __future__ import annotations

import atexit
from collections.abc import Iterator
import json
import logging
from pathlib import Path
import re
import stat
import threading
import time
import zipfile
import zlib

from PySide6.QtCore import QLockFile, QSettings, QStandardPaths

LOGGER = logging.getLogger(__name__)
CACHE_BUDGET = 4 * 1024**3
_COMPARE_BYTES = 4 * 1024**2
_RECOVERY_WRITE_SECONDS = 86_400
_SOURCE = ".source.json"
_CACHE_NAME = re.compile(r"[0-9a-f]{20}(?:-\d+)?")


def _plain(path: Path, directory=False) -> bool:
    info = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    return kind(info.st_mode) and not (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def remember_source(folder: Path, package: Path) -> None:
    # Exclusive creation avoids overwriting an unexpected file or link.
    try:
        with (folder / _SOURCE).open("x", encoding="utf-8") as stream:
            json.dump(str(package), stream)
    except FileExistsError:
        pass
    except OSError:
        LOGGER.warning("Cannot record cache source for %s", folder, exc_info=True)


def _recovery_names() -> set[str]:
    base = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation)
    folder = (Path(base) if base else Path.cwd() / ".app-data") / "recoveries"
    names = set()
    try:
        snapshots = list(folder.iterdir())
    except FileNotFoundError:
        return names
    for snapshot in snapshots:
        if snapshot.name.endswith(".tmp"):
            info = snapshot.stat()
            if time.time() - info.st_mtime < _RECOVERY_WRITE_SECONDS:
                raise OSError("Recovery write in progress")
            # Left by a crash long ago, possibly cut short: it must not stop
            # every later cleanup, but the media it names stays.
            if not _plain(snapshot) or info.st_size > 32 * 1024**2:
                raise OSError("Cannot inspect recovery file")
            text = snapshot.read_bytes().decode("utf-8", errors="ignore")
            names.update(_CACHE_NAME.findall(text.lower()))
            continue
        if snapshot.name.endswith(".recovery.json"):
            if not _plain(snapshot) or snapshot.stat().st_size > 32 * 1024**2:
                raise OSError("Cannot inspect recovery file")
            data = json.loads(snapshot.read_text(encoding="utf-8-sig"))
            names.update(_CACHE_NAME.findall(json.dumps(data).lower()))
    return names


def _strings(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)


def _referenced_names(service) -> set[str]:
    """Cache folders that recoveries, settings, presets or recent projects point into.

    A project saved in reference mode, or a preset, can use an extracted file
    directly. Its content also exists in another package, but the path must stay.
    """
    from app.presets.user_preset_service import PRESET_SUFFIX, UserPresetService

    names = _recovery_names()
    settings = QSettings()
    texts = [text for key in settings.allKeys() for text in _strings(settings.value(key))]
    for text in texts:
        names.update(_CACHE_NAME.findall(text.lower()))
    try:
        presets = list(UserPresetService.directory().glob(f"*{PRESET_SUFFIX}"))
    except FileNotFoundError:
        presets = []
    for preset in presets:
        names.update(_CACHE_NAME.findall(preset.read_text(encoding="utf-8-sig").lower()))
    for text in set(texts):
        project = Path(text) if text.lower().endswith(".pvsproj") and len(text) < 4096 else None
        if project is not None and project.is_file():
            names.update(_manifest_names(project, service))
    return names


def _manifest_names(project: Path, service) -> set[str]:
    if zipfile.is_zipfile(project):
        with zipfile.ZipFile(project) as archive:
            if archive.getinfo(service.MANIFEST_NAME).file_size > service.MAX_MANIFEST_BYTES:
                raise ValueError("Project manifest is unexpectedly large.")
            data = archive.read(service.MANIFEST_NAME)
    else:
        if project.stat().st_size > service.MAX_MANIFEST_BYTES:
            raise ValueError("Project file is unexpectedly large.")
        data = project.read_bytes()
    return set(_CACHE_NAME.findall(data.decode("utf-8-sig").lower()))


def _signature(path: Path) -> tuple[int, int, int]:
    info = path.stat()
    return info.st_size, info.st_mtime_ns, info.st_ino


def _files(folder: Path) -> dict[Path, tuple[int, int, int]]:
    result = {}
    for path in folder.iterdir():
        if path.name == "assets" and _plain(path, directory=True):
            for asset in path.iterdir():
                if not _plain(asset):
                    raise ValueError("Unexpected asset")
                result[asset] = _signature(asset)
        elif _plain(path):
            result[path] = _signature(path)
        else:
            raise ValueError("Unexpected cache entry")
    return result


def _same_bytes(archive, info, path: Path, pause) -> bool:
    with archive.open(info) as original, path.open("rb") as cached:
        # Reading to the end also makes zipfile verify the entry's checksum.
        while chunk := original.read(_COMPARE_BYTES):
            pause()
            if cached.read(len(chunk)) != chunk:
                return False
        return not cached.read(1)


def _removable(folder: Path, files, service, pause=lambda: None) -> list[Path]:
    """Return the files whose exact bytes the project package still contains.

    Saving renames packaged assets, so entries are matched by content, not by
    name. One asset without a copy keeps every asset. The thumbnail is separate:
    each save captures a new one, and an older one simply stays.
    """
    marker = folder / _SOURCE
    if not _CACHE_NAME.fullmatch(folder.name) or marker not in files or files[marker][0] > 65536:
        return []
    source = Path(json.loads(marker.read_text(encoding="utf-8")))
    if (not source.is_absolute() or source.drive.startswith("\\\\")
            or source.suffix.lower() != ".pvsproj" or not _plain(source)
            or source.resolve().is_relative_to(folder.parent)):
        return []
    # A package can have been overwritten or damaged since extraction.
    # Check its actual bytes before evicting even an old entry.
    original_signature = _signature(source)
    removable = []
    with zipfile.ZipFile(source) as archive:
        if archive.getinfo(service.MANIFEST_NAME).file_size > service.MAX_MANIFEST_BYTES:
            return []
        packaged: dict[int, list[zipfile.ZipInfo]] = {}
        thumbnails = []
        for info in archive.infolist():
            if info.filename.startswith("assets/") and not info.is_dir():
                packaged.setdefault(info.file_size, []).append(info)
            elif info.filename == service.THUMBNAIL_NAME:
                thumbnails.append(info)
        assets = [path for path in files if path.parent.name == "assets"]
        # Sizes first: most folders that cannot match are settled without reading media.
        if any(files[path][0] not in packaged for path in assets):
            return []
        json.loads(archive.read(service.MANIFEST_NAME).decode("utf-8-sig"))
        for path in assets:
            if not any(_same_bytes(archive, info, path, pause) for info in packaged[files[path][0]]):
                return []
            removable.append(path)
        for path in files:
            if path == marker or path in removable:
                continue
            if (path.name == service.THUMBNAIL_NAME and any(
                    info.file_size == files[path][0] and _same_bytes(archive, info, path, pause)
                    for info in thumbnails)):
                removable.append(path)
    return removable if _signature(source) == original_signature else []


class _Cancelled(Exception):
    pass


def prune_project_cache(
    temp: Path, service, keep: set[str], days: int, budget: int,
    cancel: threading.Event | None = None, rest_seconds: float = 0.0,
) -> None:
    """Remove the oldest cached media that its package still holds, byte for byte.

    ``rest_seconds`` is slept after each compared block, to leave the disk to the editor.
    """
    def pause() -> None:
        if cancel is not None and (cancel.wait(rest_seconds) if rest_seconds else cancel.is_set()):
            raise _Cancelled

    cutoff = time.time() - max(1, days) * 86400
    candidates = []
    total = 0
    for name in ("PlaylistCanvas", "PlaylistVideoStudio"):
        root = temp / name / "project-cache"
        try:
            if not _plain(root.parent, True) or not _plain(root, True):
                continue
            folders = list(root.iterdir())
        except OSError:
            continue
        for folder in folders:
            try:
                if not _plain(folder, True):
                    continue
                modified = folder.stat().st_mtime_ns
                size = sum(item[0] for item in _files(folder).values())
                total += size
                if folder.name not in keep:
                    candidates.append((modified, folder, size))
            except (OSError, ValueError):
                continue
    if not candidates or (total <= budget and min(candidates)[0] >= cutoff * 1e9):
        return
    try:
        protected = _referenced_names(service)
    except (OSError, ValueError, KeyError, RuntimeError, EOFError,
            zipfile.BadZipFile, zlib.error):
        LOGGER.warning("Project cleanup deferred: references unavailable", exc_info=True)
        return
    for modified, folder, size in sorted(candidates):
        if modified >= cutoff * 1e9 and total <= budget:
            break
        if folder.name.lower() in protected or (not size and modified >= cutoff * 1e9):
            continue
        lock = QLockFile(str(folder.with_suffix(".lock")))
        lock.setStaleLockTime(0)
        if not lock.tryLock(0):
            continue
        try:
            if not _plain(folder, True) or folder.stat().st_mtime_ns != modified:
                continue
            files = _files(folder)
            removable = _removable(folder, files, service, pause) if files else []
            if files and not removable:
                continue
            if folder.name.lower() in _referenced_names(service) or _files(folder) != files:
                continue
            for path in removable:
                path.unlink()
            assets = folder / "assets"
            if assets.exists() and not any(assets.iterdir()):
                assets.rmdir()
            freed = sum(files[path][0] for path in removable)
            if set(files) - set(removable) <= {folder / _SOURCE}:
                (folder / _SOURCE).unlink(missing_ok=True)
                folder.rmdir()
                freed = size
            total -= freed
            LOGGER.info("Removed verified project cache %s (%d bytes)", folder, freed)
        except _Cancelled:
            return
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, EOFError,
                zipfile.BadZipFile, zlib.error):
            LOGGER.warning("Project cache cleanup deferred: %s", folder, exc_info=True)
        finally:
            lock.unlock()


class CacheCleaner:
    """Run one cleanup at a time beside the editor; closing the app stops it."""

    def __init__(self) -> None:
        self._thread: threading.Thread | None = None
        self._cancel = threading.Event()

    def start(self, temp: Path, service, days: int = 30, budget: int = CACHE_BUDGET) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._cancel.clear()
        self._thread = threading.Thread(
            target=self._run, args=(temp, service, days, budget),
            name="project-cache-cleanup", daemon=True,
        )
        self._thread.start()

    def _run(self, temp: Path, service, days: int, budget: int) -> None:
        try:
            prune_project_cache(temp, service, set(), days, budget, self._cancel, rest_seconds=0.01)
        except Exception:
            LOGGER.warning("Project cache cleanup failed", exc_info=True)

    def stop(self, timeout: float = 5.0) -> None:
        self._cancel.set()
        if self._thread is not None:
            self._thread.join(timeout)


CLEANER = CacheCleaner()
atexit.register(CLEANER.stop)
