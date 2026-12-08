"""Production dynamic-layer transforms after the shared audio painter.

FFmpeg applies these transforms after PythonVisualizerRenderer, too. Keeping
them here avoids applying opacity twice or clipping rotation to the source box.
"""
from PySide6.QtCore import QPointF
from PySide6.QtGui import QImage, QPainter

from app.preview.native_canvas_layer_packets import (
    DeferredNativeCanvasLayer, NativeCanvasBgraLayer, qimage_bgra_pixels, straight_bgra_bytes,
)


def dynamic_layer_frame(image, overlay, width, height, *, seconds, output_scale=1.0):
    if image.isNull():
        raise ValueError("Cannot composite a missing dynamic overlay frame")
    binding = getattr(overlay, "keyframe_binding", None)
    canvas = QImage(width, height, QImage.Format.Format_ARGB32)
    canvas.fill(0)
    painter = QPainter(canvas)
    try:
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        if binding is not None:
            values = binding.values(seconds)
            source = binding.source
            painter.setOpacity(values.get("opacity", source.opacity))
            painter.translate((values.get("x", source.x) + source.width / 2) * output_scale,
                              (values.get("y", source.y) + source.height / 2) * output_scale)
            painter.rotate(values.get("rotation", source.rotation))
            ratio = values.get("scale", source.scale) / (source.scale or 1.0)
            painter.scale(ratio, ratio)
        else:
            painter.translate(overlay.x + image.width() / 2,
                              overlay.y + image.height() / 2)
            painter.rotate(getattr(overlay, "rotation", 0.0))
        painter.drawImage(QPointF(-image.width() / 2, -image.height() / 2), image)
    finally:
        painter.end()
    return NativeCanvasBgraLayer("pending", width, height, straight_bgra_bytes(canvas))


def dynamic_gpu_layer(
    image, overlay, width, height, *, seconds, output_scale=1.0, submit_bgra=None,
    allow_premultiplied: bool = False,
):
    """Send untransformed painter pixels and an output-to-source matrix to D3D11."""
    from PySide6.QtGui import QTransform
    if image.isNull():
        raise ValueError("Cannot composite a missing dynamic overlay frame")
    binding = getattr(overlay, "keyframe_binding", None)
    transform = QTransform()
    opacity = 1.0
    if binding is not None:
        values = binding.values(seconds)
        source = binding.source
        opacity = values.get("opacity", source.opacity)
        transform.translate((values.get("x", source.x) + source.width / 2) * output_scale,
                            (values.get("y", source.y) + source.height / 2) * output_scale)
        transform.rotate(values.get("rotation", source.rotation))
        ratio = values.get("scale", source.scale) / (source.scale or 1.0)
        if ratio == 0:
            opacity = 0.0
            ratio = 1.0
        transform.scale(ratio, ratio)
    else:
        transform.translate(overlay.x + image.width() / 2, overlay.y + image.height() / 2)
        transform.rotate(getattr(overlay, "rotation", 0.0))
    transform.translate(-image.width() / 2, -image.height() / 2)
    inverse, valid = transform.inverted()
    if not valid:
        raise ValueError("Dynamic GPU transform is singular")
    geometry = (inverse.m11(), inverse.m12(), inverse.m21(),
                inverse.m22(), inverse.dx(), inverse.dy())
    premultiplied_ready = (
        allow_premultiplied
        and image.format() == QImage.Format.Format_ARGB32_Premultiplied
    )
    if submit_bgra is not None and not premultiplied_ready:
        # Automatic scheduling can refuse tiny images or busy worker pools:
        # inline conversion is always safe and never delays the Qt scene.
        future = submit_bgra(QImage(image), straight_bgra_bytes)
        if future is not None:
            return DeferredNativeCanvasLayer(
                "pending", image.width(), image.height(), future,
                opacity, geometry, (0, 0, width, height),
            )
    pixels, premultiplied, owner = qimage_bgra_pixels(
        image, allow_premultiplied=allow_premultiplied, copy=False,
    )
    return NativeCanvasBgraLayer(
        "pending", image.width(), image.height(),
        pixels,
        opacity, geometry, (0, 0, width, height),
        premultiplied=premultiplied, pixel_owner=owner,
    )
