"""Plan native video commands on the same clock as preview and export.

Each visible video source keeps its own media clock. The same file used by
two sources, or by one source at two different speeds, is a separate decoder
asset so neither clock seeks the other. Files are opened when a frame asks
for them. The whole file is not decoded into memory up front.
"""
from concurrent.futures import CancelledError
from dataclasses import dataclass
from fractions import Fraction
import json
from pathlib import Path
import subprocess

from app.models.source import SourceType
from app.preview.native_canvas_layer_packets import (
    MAX_NATIVE_VIDEO_ASSETS, NativeCanvasVideoLayer,
)
from app.renderer.ffmpeg_renderer import RenderCancelledError, RenderError
from app.services.export_validation_service import _find_ffprobe
from app.utils.cancellable_subprocess import run_probe
from app.video.timeline import (
    VideoClipOccurrence, build_video_occurrences, video_cycle_position,
)
from app.timeline.render_plan import visual_segments


def video_preflight_reason(source):
    return (
        f"{source.name or source.id} [video; {source.id}]: "
        "native_video_frame_provider_unavailable for these export settings. "
        "Use the existing FFmpeg export engine for the entire project."
    )


def supports_native_video(source):
    """Return whether this source can take the GPU decoder path.

    Timeline mode needs at least one file. Track mode reads files from the
    playlist, so a source list may be empty. Several files and several video
    sources are scheduled independently. Transform and effect fields that the
    GPU video shader does not apply yet still fail closed.
    """
    if source.video_timing_mode not in {"timeline", "track"}:
        return False
    if source.video_timing_mode == "timeline" and not source.video_paths:
        return False
    return (
        source.video_repeat_mode in {"once", "loop_one", "sequence", "random"}
        and source.video_muted and 0.05 <= source.video_speed <= 5.0
        and source.image_fit_mode in {"stretch", "cover"}
        and source.animation_in == source.animation_out == source.loop_motion == source.mask_shape == "none"
        and not (source.keyframes.animated or source.rotation or source.frame_width
                 or source.brightness or source.contrast or source.blur
                 or source.shadow.enabled or source.uses_bass_reaction)
        and 0.0 <= source.video_saturation <= 3.0
    )


@dataclass(frozen=True, slots=True)
class NativeVideoAsset:
    """One decoder input. The index is the worker `--video-source` position."""

    index: int
    path: Path
    duration: float


@dataclass(frozen=True, slots=True)
class NativeVideoSource:
    index: int
    path: Path
    duration: float
    occurrence: VideoClipOccurrence | None
    occurrences: tuple[VideoClipOccurrence, ...]
    assets: tuple[NativeVideoAsset, ...]
    rect: tuple[int, int, int, int]
    speed: float
    opacity: float
    crop: bool
    flip_horizontal: bool
    flip_vertical: bool
    border_radius: float
    saturation: float

    def layer_at(self, seconds):
        occurrence = next((
            item for item in self.occurrences
            if item.timeline_start - 1e-9 <= seconds
            < item.timeline_start + item.duration_seconds - 1e-9
        ), None)
        media_time = None
        media_limit = None
        asset = self.index
        if occurrence is not None:
            selected = next(item for item in self.assets if str(item.path) == occurrence.path)
            asset = selected.index
            elapsed = max(0.0, seconds - occurrence.timeline_start) * self.speed
            if occurrence.loop_media:
                _, elapsed = video_cycle_position(elapsed, selected.duration)
            else:
                media_limit = round(occurrence.duration_seconds * self.speed * 10_000_000)
            media_time = round((occurrence.media_start_seconds + elapsed) * 10_000_000)
        x, y, w, h = self.rect
        return NativeCanvasVideoLayer(
            "pending", 1, 1, b"", self.opacity, clip=(x, y, x + w, y + h),
            asset=asset, media_time=media_time, media_limit=media_limit, crop=self.crop,
            flip_horizontal=self.flip_horizontal, flip_vertical=self.flip_vertical,
            border_radius=self.border_radius,
            saturation=self.saturation,
        )


def native_video_asset_paths(sources) -> tuple[Path, ...]:
    """Worker input list, in the asset index order shared by every packet."""
    indexed = [
        (asset.index, asset.path)
        for source in sources
        for asset in getattr(source, "assets", ())
    ]
    indexed.sort()
    if [index for index, _path in indexed] != list(range(len(indexed))):
        raise RenderError("Native video asset indices are not contiguous")
    return tuple(path for _index, path in indexed)


def native_video_rect(source, scale):
    width, height = max(8, round(source.width * source.scale)), max(8, round(source.height * source.scale))
    x = round(source.x + (source.width - width) / 2)
    y = round(source.y + (source.height - height) / 2)
    return round(x * scale), round(y * scale), max(8, round(width * scale)), max(8, round(height * scale))


def _visibility_window(source, start, end):
    visible_start = max(start, max(0.0, source.timeline_start))
    visible_end = end
    if source.timeline_duration > 0:
        visible_end = min(visible_end, source.timeline_start + source.timeline_duration)
    available = visible_end - visible_start
    if available <= 1e-6:
        return None
    return visible_start, available


def _source_windows(source, project, plan):
    """Timeline spans and the file list playing in each span."""
    if source.video_timing_mode == "timeline":
        window = _visibility_window(source, 0.0, plan.duration_seconds)
        if window is None or not source.video_paths:
            return []
        return [(list(source.video_paths), *window)]
    track_by_id = {track.id: track for track in project.playlist}
    windows = []
    for segment in visual_segments(plan):
        if segment.end <= segment.start:
            continue
        track = track_by_id.get(segment.track_id)
        if track is None or not track.video_paths:
            continue
        # segment.start is the visual handover, not the audio overlap start.
        window = _visibility_window(source, segment.start, segment.end)
        if window is None:
            continue
        windows.append((list(track.video_paths), *window))
    return windows


def _single_file_timeline_occurrences(source, path, duration, start, available):
    """Keep one looping command for a single timeline file.

    Sequence and random with one file already match ``resolve_video_position``
    when the command loops and the cycle limit shortens the span. Several files
    use ``build_video_occurrences`` instead, because each file is its own asset.
    """
    if source.video_repeat_mode in {"sequence", "random"}:
        if not source.video_cycle_unlimited:
            available = min(available, duration / source.video_speed * source.video_cycle_count)
        if available <= 0:
            return []
        return [VideoClipOccurrence(str(path), start, available, loop_media=True)]
    return build_video_occurrences(
        source, [str(path)], {str(path): duration}, start, available,
    )


def prepare_native_video_sources(project, plan, scale, ffmpeg, cancel):
    sources = [source for source in project.sources
               if source.visible and source.source_type is SourceType.VIDEO]
    if not sources:
        return {}
    probe = _find_ffprobe(ffmpeg)
    if probe is None:
        raise RenderError("FFprobe is required to validate native H.264 video sources.")
    prepared, durations = {}, {}
    registry = {}

    def register(source_id, raw_path):
        path = Path(raw_path).resolve()
        key = (source_id, str(path))
        if key in registry:
            return registry[key]
        if path.suffix.lower() != ".mp4" or not path.is_file():
            raise RenderError(f"Native video requires a local H.264 MP4 file: {path.name}")
        if path not in durations:
            durations[path] = _probe_video(probe, path, cancel)
        if len(registry) >= MAX_NATIVE_VIDEO_ASSETS:
            raise RenderError(
                f"Native video supports at most {MAX_NATIVE_VIDEO_ASSETS} decoder inputs"
            )
        asset = NativeVideoAsset(len(registry), path, durations[path])
        registry[key] = asset
        return asset

    for source in sources:
        if not supports_native_video(source):
            raise RenderError(video_preflight_reason(source))
        occurrences = []
        assets = []
        seen_assets = set()
        for raw_paths, start, available in _source_windows(source, project, plan):
            resolved = [register(source.id, raw) for raw in raw_paths]
            for asset in resolved:
                if asset.index not in seen_assets:
                    seen_assets.add(asset.index)
                    assets.append(asset)
            path_strings = [str(asset.path) for asset in resolved]
            local_durations = {str(asset.path): asset.duration for asset in resolved}
            if source.video_timing_mode == "timeline" and len(resolved) == 1:
                occurrences.extend(_single_file_timeline_occurrences(
                    source, resolved[0].path, resolved[0].duration, start, available,
                ))
            else:
                occurrences.extend(build_video_occurrences(
                    source, path_strings, local_durations, start, available,
                ))
        first = assets[0] if assets else None
        rect = native_video_rect(source, scale)
        prepared[source.id] = NativeVideoSource(
            first.index if first is not None else 0,
            first.path if first is not None else Path(),
            first.duration if first is not None else 0.0,
            next(iter(occurrences), None),
            tuple(occurrences),
            tuple(assets),
            rect, source.video_speed, source.opacity, source.image_fit_mode == "cover",
            source.flip_horizontal, source.flip_vertical,
            max(0.0, min(source.border_radius * source.scale * scale, min(rect[2:]) / 2)),
            0.0 if source.video_grayscale else source.video_saturation,
        )
    return prepared


def _probe_video(probe, path, cancel):
    try:
        result = run_probe([
            str(probe), "-v", "error", "-select_streams", "v",
            "-show_entries", "stream=codec_name,pix_fmt,width,height,sample_aspect_ratio,field_order,"
            "color_space,color_transfer,color_range,start_time,duration:stream_side_data=rotation",
            "-of", "json", str(path),
        ], cancel_event=cancel, timeout=15)
        if result.returncode:
            raise ValueError("Could not read media metadata")
        video, = json.loads(result.stdout)["streams"]
        width, height = video["width"], video["height"]
        duration = float(Fraction(video["duration"]))
        if not (
            video["codec_name"] == "h264" and video["pix_fmt"] in {"yuv420p", "yuvj420p"}
            and 0 < width <= 3840 and 0 < height <= 2160 and width % 2 == height % 2 == 0
            and video.get("field_order") in (None, "unknown", "progressive")
            and video.get("sample_aspect_ratio") in (None, "N/A", "1:1")
            and video.get("color_space") in (None, "unknown", "bt709", "smpte170m", "bt470bg")
            and video.get("color_transfer") in (None, "unknown", "bt709", "smpte170m", "bt470bg")
            and video.get("color_range") in (None, "unknown", "tv", "pc")
            and all(item.get("rotation", 0) == 0 for item in video.get("side_data_list", ()))
            and abs(float(video.get("start_time", "0"))) < 1e-6
            and 0 < duration <= 86400
        ):
            raise ValueError("Unsupported video format or timing")
        return duration
    except CancelledError as error:
        raise RenderCancelledError("Native GPU export was cancelled.") from error
    except (ValueError, TypeError, KeyError, ZeroDivisionError, OSError, subprocess.TimeoutExpired) as error:
        raise RenderError(f"Native video requires one progressive SDR H.264 stream in {path.name}: {error}") from error
