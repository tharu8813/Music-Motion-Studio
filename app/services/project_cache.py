"""Bound extracted project media without discarding the only copy of an asset."""
from __future__ import annotations

import json
import logging
from pathlib import Path
import re
import stat
import time
import zipfile
import zlib

from PySide6.QtCore import QLockFile, QStandardPaths

LOGGER = logging.getLogger(__name__)
CACHE_BUDGET = 4 * 1024**3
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
            raise OSError("Recovery write in progress")
        if snapshot.name.endswith(".recovery.json"):
            if not _plain(snapshot) or snapshot.stat().st_size > 32 * 1024**2:
                raise OSError("Cannot inspect recovery file")
            data = json.loads(snapshot.read_text(encoding="utf-8-sig"))
            names.update(_CACHE_NAME.findall(json.dumps(data).lower()))
    return names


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


def _reproducible(folder, files, service):
    if not files:
        return True
    marker = folder / _SOURCE
    if not _CACHE_NAME.fullmatch(folder.name) or marker not in files or files[marker][0] > 65536:
        return False
    source = Path(json.loads(marker.read_text(encoding="utf-8")))
    if (not source.is_absolute() or source.drive.startswith("\\\\")
            or source.suffix.lower() != ".pvsproj" or not _plain(source)
            or source.resolve().is_relative_to(folder.parent)):
        return False
    # A package can have been overwritten or damaged since extraction.
    # Check its actual bytes before evicting even an old entry.
    original_signature = _signature(source)
    with zipfile.ZipFile(source) as archive:
        if archive.getinfo(service.MANIFEST_NAME).file_size > service.MAX_MANIFEST_BYTES:
            return False
        json.loads(archive.read(service.MANIFEST_NAME).decode("utf-8-sig"))
        entries = {}
        for info in archive.infolist():
            if info.filename.startswith("assets/") and not info.is_dir():
                local = service._asset_archive_path(info.filename, Path(info.filename).name)
                entries[folder / local] = info
            elif info.filename == service.THUMBNAIL_NAME:
                entries[folder / info.filename] = info
        for path, (size, _, _) in files.items():
            if path == marker:
                continue
            info = entries.get(path)
            if info is None or info.file_size != size:
                return False
            with archive.open(info) as original, path.open("rb") as cached:
                while chunk := original.read(1024 * 1024):
                    if cached.read(len(chunk)) != chunk:
                        return False
                if cached.read(1):
                    return False
    return _signature(source) == original_signature


def prune_project_cache(temp: Path, service, keep: set[str], days: int, budget: int) -> None:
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
        protected = _recovery_names()
    except (OSError, ValueError, RecursionError):
        LOGGER.warning("Project cleanup deferred: recovery data unavailable", exc_info=True)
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
            if not _reproducible(folder, files, service):
                continue
            if folder.name.lower() in _recovery_names() or _files(folder) != files:
                continue
            for path in files:
                if path != folder / _SOURCE:
                    path.unlink()
            assets = folder / "assets"
            if assets.exists():
                assets.rmdir()
            if folder / _SOURCE in files:
                (folder / _SOURCE).unlink()
            folder.rmdir()
            total -= size
            LOGGER.info("Removed verified project cache %s (%d bytes)", folder, size)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, EOFError,
                zipfile.BadZipFile, zlib.error):
            LOGGER.warning("Project cache cleanup deferred: %s", folder, exc_info=True)
        finally:
            lock.unlock()
