"""Snapshot-based undo/redo history for project editing operations."""

from __future__ import annotations

import json
from typing import Any

from PySide6.QtCore import QObject, Signal


class HistoryService(QObject):
    """Stores immutable project snapshots and exposes undo/redo navigation."""

    changed = Signal(bool, bool)

    def __init__(self, parent: QObject | None = None, max_entries: int = 100) -> None:
        super().__init__(parent)
        self._snapshots: list[dict[str, Any]] = []
        self._index = -1
        self._max_entries = max(10, max_entries)

    @staticmethod
    def _copy(snapshot: Any) -> Any:
        """Create a JSON-safe deep copy, preventing later mutable-state leaks."""
        return json.loads(json.dumps(snapshot))

    @classmethod
    def _share(cls, base: Any, value: Any) -> Any:
        """Return ``value`` detached, reusing the parts that ``base`` already holds.

        Lists of identified entries (sources, tracks) are matched by ID, so one
        edited track does not copy the lyrics of every other track.
        """
        if base == value:
            return base
        if not isinstance(base, list) or not isinstance(value, list):
            return cls._copy(value)
        known = {
            entry["id"]: entry for entry in base
            if isinstance(entry, dict) and isinstance(entry.get("id"), str)
        }
        result = []
        for entry in value:
            identifier = entry.get("id") if isinstance(entry, dict) else None
            kept = known.get(identifier) if isinstance(identifier, str) else None
            result.append(kept if kept is not None and kept == entry else cls._copy(entry))
        return result

    def _detached(self, live: dict[str, Any] | None) -> dict[str, Any]:
        """Copy the active snapshot, taking unchanged parts from the caller's ``live`` data."""
        snapshot = self._snapshots[self._index]
        if live is None:
            return self._copy(snapshot)
        return {
            key: self._share(live[key], value) if key in live else self._copy(value)
            for key, value in snapshot.items()
        }

    def reset(self, snapshot: dict[str, Any]) -> None:
        """Start a fresh history rooted at the supplied project state."""
        self._snapshots = [self._copy(snapshot)]
        self._index = 0
        self._emit_changed()

    def commit(self, snapshot: dict[str, Any]) -> None:
        """Append a state only when it differs from the active history entry."""
        if self._index >= 0 and self._snapshots[self._index] == snapshot:
            return
        previous = self._snapshots[self._index] if self._index >= 0 else {}
        # Only private snapshots share branches; callers always get detached copies.
        copied = {
            key: self._share(previous[key], value) if key in previous else self._copy(value)
            for key, value in snapshot.items()
        }
        if self._index >= 0 and self._snapshots[self._index] == copied:
            return
        del self._snapshots[self._index + 1:]
        self._snapshots.append(copied)
        self._index = len(self._snapshots) - 1
        overflow = len(self._snapshots) - self._max_entries
        if overflow > 0:
            del self._snapshots[:overflow]
            self._index -= overflow
        self._emit_changed()

    def undo(self, live: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """Move to the preceding snapshot, if one exists.

        Parts equal to ``live`` (the current document data) are returned as the
        caller's own objects, so it can tell what did not change.
        """
        if self._index <= 0:
            return None
        self._index -= 1
        self._emit_changed()
        return self._detached(live)

    def redo(self, live: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """Move to the following snapshot, if one exists. ``live`` works as in ``undo``."""
        if self._index >= len(self._snapshots) - 1:
            return None
        self._index += 1
        self._emit_changed()
        return self._detached(live)

    def retained_source_ids(self) -> set[str]:
        """Return source IDs reachable from any current Undo/redo snapshot."""
        retained: set[str] = set()
        for snapshot in self._snapshots:
            sources = snapshot.get("sources", [])
            if not isinstance(sources, list):
                continue
            retained.update(
                source_id
                for source in sources
                if isinstance(source, dict)
                for source_id in [source.get("id")]
                if isinstance(source_id, str) and source_id
            )
        return retained

    def _emit_changed(self) -> None:
        self.changed.emit(self._index > 0, self._index < len(self._snapshots) - 1)
