"""Per-project export defaults, with a local cache for known project identities."""

from __future__ import annotations

from dataclasses import fields, replace
from hashlib import sha256
import json
from typing import Any

from PySide6.QtCore import QSettings

from app.models.project import ProjectSettings
from app.services.app_settings_service import AppSettings
from app.services.motioncore_migration import migrate_export_preferences

# Do not persist UI-only render dimensions: each project derives those from its canvas.
_RENDER_FIELDS = (
    "output_directory", "resolution_name", "fps", "video_codec", "crf",
    "preset", "audio_bitrate", "native_nvenc_cq", "native_nvenc_preset",
)
_EXPORT_FIELDS = ("engine", "compositor_backend", "kind", "format")


def _storage_key(project: ProjectSettings) -> str | None:
    """Use known creation identity; legacy unknown identities cannot be shared."""
    identity = project.created_at
    if not isinstance(identity, str) or not identity.strip():
        return None
    return "project_exports/" + sha256(identity.encode("utf-8")).hexdigest()


def load_export_preferences(project: ProjectSettings) -> dict[str, Any]:
    """Prefer this machine's latest export over the last packaged snapshot."""
    if not isinstance(project, ProjectSettings):
        return {}
    key = _storage_key(project)
    if key is None:
        # Legacy files intentionally retain unknown creation metadata. Their
        # packaged preferences are the only safe per-project persistence.
        return migrate_export_preferences(dict(project.export_preferences))
    stored = QSettings().value(key, "")
    if isinstance(stored, str) and stored:
        try:
            decoded = json.loads(stored)
            if isinstance(decoded, dict):
                return migrate_export_preferences(decoded)
        except (ValueError, TypeError):
            pass
    return migrate_export_preferences(dict(project.export_preferences))


def settings_for_project(
    defaults: AppSettings, project: ProjectSettings,
) -> tuple[AppSettings, dict[str, Any]]:
    """A project's first export uses app settings; later exports use its own."""
    preference = load_export_preferences(project)
    allowed = {field.name for field in fields(AppSettings)}
    updates = {
        key: preference[key]
        for key in _RENDER_FIELDS
        if key in preference and key in allowed
        and isinstance(preference[key], type(getattr(defaults, key)))
        and not isinstance(preference[key], bool)
    }
    return replace(defaults, **updates), preference


def remember_export_preferences(
    project: ProjectSettings, settings: AppSettings,
    *, engine: str, kind: str, file_format: str, compositor_backend: str = "auto",
) -> bool:
    """Store confirmed values; return whether a document-only change needs saving.

    Known identities keep their immediate local persistence policy. Unknown
    identities have no safe local key, so callers must track changed settings
    as an edit to the project document.
    """
    if not isinstance(project, ProjectSettings):
        return False
    data: dict[str, Any] = {
        key: getattr(settings, key) for key in _RENDER_FIELDS
    }
    data.update(engine=engine, compositor_backend=compositor_backend, kind=kind, format=file_format)
    changed = project.export_preferences != data
    project.export_preferences = data
    key = _storage_key(project)
    if key is not None:
        QSettings().setValue(key, json.dumps(data, ensure_ascii=False))
    return key is None and changed
