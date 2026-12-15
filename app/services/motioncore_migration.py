"""Idempotent project and export-preference migration for MotionCore (STEP 7).

Preserves legacy engine keys, explicit encoder selections, and separate quality
scales (NVENC CQ vs CPU CRF / QSV ICQ / AMF QP). Enforces the official maximum
export frame rate of 60 FPS without mutating unknown project fields.
"""
from __future__ import annotations

from copy import deepcopy
from typing import Any


OFFICIAL_MAX_EXPORT_FPS = 60
SUPPORTED_ENGINE_KEYS = frozenset({"native_gpu", "ffmpeg"})
_MOTIONCORE_ALIASES = frozenset({"motioncore", "rust_gpu", "native_gpu"})


def normalize_engine_key(raw: str | None, *, default: str = "native_gpu") -> str:
    """Map legacy/alias engine identifiers onto the canonical persisted key."""
    if not isinstance(raw, str) or not raw.strip():
        return default
    cleaned = raw.strip().lower()
    if cleaned in _MOTIONCORE_ALIASES:
        return "native_gpu"
    if cleaned == "ffmpeg":
        return "ffmpeg"
    return default


def clamp_official_export_fps(raw_fps: Any, *, default: int = 30) -> int:
    """Keep official UI/persisted export FPS within 1..60."""
    try:
        fps = int(raw_fps)
    except (TypeError, ValueError):
        return default
    if fps < 1:
        return default
    return min(OFFICIAL_MAX_EXPORT_FPS, fps)


def migrate_export_preferences(
    preferences: dict[str, Any] | None, *, clamp_fps: bool = False,
) -> dict[str, Any]:
    """Idempotently normalize saved export preferences without losing data.

    - Preserves ``native_nvenc_cq`` (NVENC CQ) and ``crf`` (CPU CRF / ICQ / QP)
      as separate fields; never copies one value into the other.
    - Preserves explicit ``video_codec`` choices without substituting encoders.
    - Preserves legacy ``ffmpeg`` engine selections while legacy remains active.
    - Clamps official export FPS to at most 60 when ``clamp_fps=True``.
    """
    if not isinstance(preferences, dict):
        return {}
    migrated = deepcopy(preferences)
    if "engine" in migrated:
        migrated["engine"] = normalize_engine_key(migrated.get("engine"))
    if "render_engine" in migrated:
        migrated["render_engine"] = normalize_engine_key(migrated.get("render_engine"))
    if clamp_fps:
        if "fps" in migrated:
            migrated["fps"] = clamp_official_export_fps(migrated.get("fps"))
        if "render_fps" in migrated:
            migrated["render_fps"] = clamp_official_export_fps(migrated.get("render_fps"))
    return migrated
