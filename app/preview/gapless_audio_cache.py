"""Bounded session-local LRU cache for lossless preview mixes and encoded export audio.

A preview owns its own hard link, so closing it or evicting the cache cannot
remove another preview's soundtrack. No persistent cache or source mutation.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import asdict, dataclass, is_dataclass
import atexit
import json
import os
import shutil
import threading
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Generic, TypeVar

from app.utils.temp_cleanup import PreviewTemporaryDirectory

from app.timeline.render_plan import CompiledRenderPlan

_MAX_BYTES = 8 * 1024**3
_Payload = TypeVar("_Payload")
_MAX_ENTRIES = 3


@dataclass(frozen=True, slots=True)
class _CacheEntry(Generic[_Payload]):
    directory: TemporaryDirectory
    plan: _Payload
    size: int


def _fingerprint(path) -> tuple:
    resolved = Path(path).resolve(strict=True)
    stat = resolved.stat()
    if not resolved.is_file():
        raise OSError("Not a file")
    return (str(resolved), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns,
            stat.st_dev, stat.st_ino)


def gapless_preview_key(executable, tracks, audio_effects) -> tuple | None:
    """Include the audio inputs and timeline identity, not visual edits."""
    try:
        binary = _fingerprint(executable)
        probe = Path(binary[0]).with_name(
            "ffprobe.exe" if Path(binary[0]).suffix.lower() == ".exe" else "ffprobe"
        )
        # A missing adjacent probe may cause the renderer to use PATH.
        probe_path = probe if probe.is_file() else shutil.which("ffprobe")
        probe_key = _fingerprint(probe_path) if probe_path else None
        files = {path: _fingerprint(path) for path in dict.fromkeys(track.playback_path for track in tracks)}
        inputs = tuple(
            (files[track.playback_path], track.id, track.duration_seconds,
             track.start_time_seconds, track.enabled, track.audio_filter)
            for track in tracks
        )
        effects = json.dumps(audio_effects or {}, sort_keys=True, separators=(",", ":"))
        return binary, probe_key, inputs, effects
    except (OSError, ValueError, TypeError):
        return None


def preview_mix_key(
    executable, tracks, transition_mode: str, crossfade_seconds: float,
    automix_settings=None, audio_effects=None,
) -> tuple | None:
    """Cache key for any lossless preview mix mode (gapless, effects, crossfade, automix)."""
    base = gapless_preview_key(executable, tracks, audio_effects)
    if base is None:
        return None
    mode = str(transition_mode or "none")
    if mode == "none":
        return base, "none"
    if mode == "crossfade":
        return base, "crossfade", round(float(crossfade_seconds), 6)
    if mode == "automix":
        try:
            from app.automix.renderer import settings_for_ffmpeg
            from app.automix.settings import AutoMixTransitionSettings
            from app.automix.structure.sonara import sonara_available

            resolved = settings_for_ffmpeg(
                automix_settings or AutoMixTransitionSettings(enabled=True),
                Path(base[0][0]),
            )
            serialized = json.dumps(
                asdict(resolved) if is_dataclass(resolved) else resolved,
                sort_keys=True, separators=(",", ":"), default=str,
            )
            return base, "automix", round(float(crossfade_seconds), 6), serialized, bool(sonara_available())
        except Exception:  # noqa: BLE001
            return None
    return None


class GaplessPreviewCache(Generic[_Payload]):
    """Retain recent completed mixes, bounded by aggregate bytes and count."""

    def __init__(self, max_bytes: int | None = None, max_entries: int = _MAX_ENTRIES,
                 *, disk_cap: int = _MAX_BYTES):
        self._adaptive = max_bytes is None
        self._max_bytes = disk_cap if self._adaptive else max(0, max_bytes)
        self._max_entries = max(0, max_entries)
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple, _CacheEntry] = OrderedDict()
        self._bytes = 0

    def _remove(self, key: tuple) -> None:
        entry = self._entries.pop(key)
        self._bytes -= entry.size
        entry.directory.cleanup()

    def restore(self, key: tuple | None, destination: Path) -> _Payload | None:
        if key is None:
            return None
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            source = Path(entry.directory.name) / "audio.bin"
            try:
                if source.stat().st_size != entry.size:
                    self._remove(key)
                    return None
            except OSError:
                self._remove(key)
                return None
            try:
                # A preview owns its own hard link, even after eviction.
                # Cross-volume and existing-destination failures are misses.
                os.link(source, destination)
            except OSError:
                return None
            self._entries.move_to_end(key)
            return entry.plan

    def remember(self, key: tuple | None, source: Path, plan: _Payload) -> None:
        if key is None or not self._max_entries:
            return
        with self._lock:
            directory = None
            try:
                size = source.stat().st_size
                budget = self._max_bytes
                if self._adaptive:
                    # Long lossless mixes can exceed 2 GiB. Link the existing file only
                    # when the volume has room, and bound retention even on big disks.
                    budget = min(self._max_bytes, shutil.disk_usage(source.parent).free // 10)
                if not 0 < size <= budget:
                    return
                directory = PreviewTemporaryDirectory(prefix="playlist-gapless-cache-", ignore_cleanup_errors=True)
                os.link(source, Path(directory.name) / "audio.bin")
            except OSError:
                if directory is not None:
                    directory.cleanup()
                return
            # Publish only after linking succeeds, so a failed replacement
            # cannot evict valid existing cache entries.
            if key in self._entries:
                self._remove(key)
            self._entries[key] = _CacheEntry(directory, plan, size)
            self._bytes += size
            while len(self._entries) > self._max_entries or self._bytes > budget:
                self._remove(next(iter(self._entries)))

    def clear(self) -> None:
        with self._lock:
            for key in tuple(self._entries):
                self._remove(key)


def track_pcm_key(executable, track, samples):
    """Identity of a decoded gapless segment, independent of playlist order."""
    try:
        return _fingerprint(executable), _fingerprint(track.playback_path), track.audio_filter, samples
    except (OSError, ValueError, TypeError):
        return None


GAPLESS_PREVIEW_CACHE = GaplessPreviewCache[CompiledRenderPlan]()
TRACK_PCM_CACHE = GaplessPreviewCache[tuple[list[float], float]](max_entries=512, disk_cap=4 * 1024**3)
atexit.register(TRACK_PCM_CACHE.clear)
atexit.register(GAPLESS_PREVIEW_CACHE.clear)
