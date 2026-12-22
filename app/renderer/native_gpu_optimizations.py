"""Immutable per-export native GPU optimization settings.

The GUI passes these through its own Qt frame bridge and rendering worker.
CLI diagnostics with no explicit settings continue honoring the legacy
PLAYLIST_CANVAS_NATIVE_* experiment environment variables. This avoids
changing process-global environment state during a running GUI export.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class NativeGpuOptimizations:
    """Enable only experimentally verified independent data-path features."""

    pipelined: bool = False
    partial_bands: bool = False
    compact_bands: bool = False
    reuse_layers: bool = False
    parallel_bgra: bool = False
    # Automatic mode offloads only sufficiently large, already-painted
    # QImages and never blocks the GUI waiting for converter slots.
    adaptive_bgra: bool = False
    # Only in an explicit developer CLI diagnostic: time actual Qt paint()
    # invocations by SourceType, without modifying normal source items.
    profile_canvas_source_paint: bool = False
    # Developer-only timing of SourceType state setup before Qt painting.
    profile_canvas_state_setup: bool = False
    shared_packet_transport: bool = False
    parallel_packet_validation: bool = False
    reuse_canvas_samples: bool = False
    gpu_canvas_translation: bool = False
    gpu_album_cover_motion: bool = False
    gpu_particles: bool = False
    gpu_text: bool = False
    # Record the remaining transparent bands' Qt paint commands as Qt-rastered
    # tiles placed by the GPU (text-quad layers) instead of whole band rasters.
    gpu_paint_recorder: bool = False
    canvas_layer_limit: int = 8
    gpu_video: bool = False
    # Developer-only A/B; never enabled by the automatic profile.
    experimental_video_blur_cache: bool = False
    # Developer diagnostics until trimming improves total export time.
    trim_transparent_bands: bool = False
    # Exact bytes equality before SHA-256; developer P1 A/B only until timed.
    reuse_equal_pixels: bool = False
    gpu_radial: bool = False
    # Qt Canvas worker processes painting interleaved frames in parallel:
    # 0 = in-process producer, -1 = automatic count, N = explicit count.
    canvas_workers: int = 0
    # Shared-map transport only: the Rust receiver acknowledges a packet once
    # its planes are owned, overlapping the next write with upload/encode.
    early_packet_ack: bool = False
    # Album-art ambient backdrop: send only its small colour field and let
    # the GPU perform the upscale and bass zoom (no full-frame CPU raster).
    gpu_ambient_background: bool = False
    # Send transparent Qt ARGB32_Premultiplied bitmaps as-is and unpremultiply
    # them on the GPU instead of converting/copying on the CPU every frame.
    gpu_unpremultiply: bool = False
    # Draw bar-style audio visualizers directly on the GPU via rounded_rects.
    gpu_bars: bool = False
    # Use 128-bit 4-quarter IEEE CRC32 instead of SHA-256 on shared-memory IPC.
    fast_shared_digest: bool = False
    gpu_reactive_image: bool = False

    @classmethod
    def for_profile(cls, profile: str) -> "NativeGpuOptimizations":
        if profile == "standard":
            return cls()
        if profile in {"accelerated", "cpu_parallel", "automatic"}:
            automatic = profile == "automatic"
            return cls(
                pipelined=True,
                partial_bands=True,
                compact_bands=True,
                reuse_layers=True,
                # Separate, opt-in A/B profile. Do not silently change the
                # previously tested accelerated mode on existing installs.
                parallel_bgra=profile in {"cpu_parallel", "automatic"},
                adaptive_bgra=automatic,
                shared_packet_transport=automatic,
                parallel_packet_validation=automatic,
                reuse_canvas_samples=automatic,
                gpu_canvas_translation=automatic,
                gpu_album_cover_motion=automatic,
                gpu_particles=automatic,
                # Text/lyrics rasterize once per glyph run into an atlas at
                # the exact device sub-pixel phase; the GPU only places tiles.
                gpu_text=automatic,
                # Remaining transparent bands: recorded Qt tiles patch a
                # GPU-resident atlas per band and Canvas worker (schema 8).
                gpu_paint_recorder=automatic,
                gpu_radial=automatic,
                gpu_video=automatic,
                canvas_workers=-1 if automatic else 0,
                early_packet_ack=automatic,
                gpu_ambient_background=automatic,
                gpu_reactive_image=automatic,
                gpu_unpremultiply=automatic,
                gpu_bars=automatic,
                fast_shared_digest=automatic,
            )
        raise ValueError(f"Unknown native GPU optimization profile: {profile!r}")
