"""Place an exported reactive overlay exactly where the Canvas source sits.

The Canvas uses a scale centered on the unscaled source rectangle. Round
only after mapping both rectangle edges onto the output pixel grid; two
intermediate integer rounds can move an exported source by one or more pixels.
"""
from __future__ import annotations

from math import pi

VISUALIZER_MIN_BARS = 4
VISUALIZER_BASE_MAX_BARS = 96
VISUALIZER_MAX_BARS = 768


def clamp_visualizer_bars(value: int) -> int:
    """Clamp a bar/dot count into the globally supported visualizer range."""
    return max(VISUALIZER_MIN_BARS, min(VISUALIZER_MAX_BARS, int(value)))


def visualizer_max_bars(
    width: float, height: float, scale: float = 1.0, style: str = "bars",
) -> int:
    """Return the maximum bar count supported for a visualizer's rendered size.

    Smaller elements keep the legacy 96-bar ceiling for backward compatibility,
    while wider/larger elements unlock proportionally more bars up to
    ``VISUALIZER_MAX_BARS``.
    """
    eff_scale = max(0.1, float(scale))
    eff_width = max(0.0, float(width)) * eff_scale
    eff_height = max(0.0, float(height)) * eff_scale
    if style == "radial":
        capacity = int(pi * min(eff_width, eff_height) / 4.0)
    else:
        capacity = int(eff_width // 2.0)
    return max(VISUALIZER_BASE_MAX_BARS, min(VISUALIZER_MAX_BARS, capacity))


def visualizer_export_rect(source: object, render_scale: float) -> tuple[int, int, int, int]:
    """Return (left, top, width, height) at the target render resolution."""
    scale = float(getattr(source, "scale", 1.0))
    output = float(render_scale)
    width = float(getattr(source, "width"))
    height = float(getattr(source, "height"))
    left = float(getattr(source, "x")) + (width - width * scale) / 2.0
    top = float(getattr(source, "y")) + (height - height * scale) / 2.0
    return (
        round(left * output),
        round(top * output),
        max(8, round(width * scale * output)),
        max(8, round(height * scale * output)),
    )
