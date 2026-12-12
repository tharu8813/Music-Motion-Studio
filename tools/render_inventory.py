"""Run python -m tools.render_inventory to audit model defaults and native preflight."""
from dataclasses import fields
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from PySide6.QtGui import QImage

from app.models.playlist import PlaylistTrack
from app.models.project import ProjectDocument, TRANSITION_MODES
from app.models.source import Source, SourceType
from app.models.source_registry import source_registry
from app.renderer.native_dynamic_layers import build_dynamic_stack
from app.renderer.native_gpu_optimizations import NativeGpuOptimizations
from app.renderer.native_project_support import validate_project_for_gpu_capture
from app.renderer.native_project_transitions import transition_preflight_reason


def render_inventory():
    """Exercise serialization and GUI eligibility only. No media decode or GPU claims."""
    profile = NativeGpuOptimizations.for_profile("automatic")
    rows = {}
    with TemporaryDirectory() as directory:
        image = QImage(16, 16, QImage.Format.Format_RGB32)
        image.fill(0xff337799)
        path = Path(directory) / "sample.png"
        if not image.save(str(path)):
            raise RuntimeError("Cannot create PNG fixture")
        for kind in SourceType:
            source = Source(kind, kind.value, id=kind.value)
            if kind in (SourceType.IMAGE, SourceType.LOGO, SourceType.WATERMARK):
                source.content_path = str(path)
            if kind == SourceType.VIDEO:
                # The eligibility check only inspects settings. FFprobe runs later.
                source.video_paths = ["fixture.mp4"]
                source.image_fit_mode = "cover"
            project = ProjectDocument(
                sources=[source], playlist=[PlaylistTrack("fixture.wav", "Fixture", duration_seconds=2)],
            )
            loaded = ProjectDocument.from_dict(json.loads(json.dumps(project.to_dict())))
            restored, = loaded.sources
            component = source_registry.component_for(restored)
            row = rows[kind.value] = {
                "component": type(component).__name__,
                "component_fields": sorted(component.to_source_changes()),
                "changed_fields": sorted(f.name for f in fields(Source)
                                         if getattr(source, f.name) != getattr(restored, f.name)),
            }
            try:
                validate_project_for_gpu_capture(
                    loaded, scale=1, source_policy="dynamic-audio", gpu_video=profile.gpu_video,
                )
                stack = build_dynamic_stack(loaded, 1, gpu_video=profile.gpu_video)
            except ValueError as error:
                row["preflight_error"] = str(error)
            else:
                row["layers"] = [name for name, _ in stack.order]
    return {
        "source_fields": sorted(f.name for f in fields(Source)),
        "sources": rows,
        "transition_errors": {mode: transition_preflight_reason(mode) for mode in TRANSITION_MODES},
    }


if __name__ == "__main__":
    print(json.dumps(render_inventory(), indent=2, ensure_ascii=False))
