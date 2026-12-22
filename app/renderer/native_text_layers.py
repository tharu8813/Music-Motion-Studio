"""Export-local Qt glyph tiles and GPU placement commands."""
from collections import OrderedDict
from dataclasses import replace
from math import ceil, floor, inf, isfinite, nextafter

import numpy as np
from PySide6.QtCore import QRectF
from PySide6.QtGui import QColor, QImage, QPainter, QTransform

from app.canvas.source_item import SourceItem
from app.models.source import SourceType
from app.preview.native_canvas_layer_packets import (
    MAX_NATIVE_CANVAS_LAYERS, MAX_NATIVE_TEXT_QUADS, NativeCanvasBgraLayer, NativeCanvasTextLayer,
)


_FORMAT = QImage.Format.Format_ARGB32_Premultiplied
_CACHE_BYTES = 16 * 1024 * 1024
_ATLAS_CACHE_BYTES = 64 * 1024 * 1024
_EMPTY_TILE = object()
_EMPTY_BGRA = bytes(4)
# Sub-pixel placement phases per output pixel (Qt glyph positions are finer;
# 1/64 px keeps the residual offset far below one 8-bit step of coverage).
_PHASES = 64


def supports_gpu_text(source):
    return (
        source.source_type in {SourceType.TEXT, SourceType.LYRICS}
        and source.mask_shape == "none" and not source.gradient.enabled and source.frame_width == 0
        and QColor(source.fill_color).alpha() == 0 and source.outline_width == 0
        and not (source.shadow.enabled and not source.text_shadow_glyph)
        and not (source.flip_horizontal or source.flip_vertical or source.keyframes.animated)
        and source.subtitle_design != "karaoke"
        and not source.uses_personal_color
        and not source.uses_karaoke_character_effects
        and not source.text_cycle_enabled
    )


def split_gpu_text_bands(scene, stack, owners, layer_limit):
    """Reserve contiguous text bands while preserving equal-Z groups and clocks."""
    items = [
        item.source for item in reversed(scene.items())
        if isinstance(item, SourceItem) and item.isVisible() and item.source.visible
    ]
    remaining = max(0, min(MAX_NATIVE_CANVAS_LAYERS, layer_limit) - len(stack.order))
    bands, order, schedule = [], [], []
    for kind, index in stack.order:
        if kind != "canvas":
            order.append((kind, index))
            continue
        lower, upper = stack.bands[index]
        by_z = {}
        for source in items:
            z = source.z_index
            if (lower is None or z >= lower) and (upper is None or z <= upper):
                by_z[z] = by_z.get(z, True) and supports_gpu_text(source)
        groups = []
        for z, text in sorted(by_z.items()):
            if not groups or text != groups[-1][1]:
                groups.append((z, text))
        cuts = set()
        for group, (z, text) in enumerate(groups):
            if not text:
                continue
            edges = ({z} if group or index == 0 else set())
            if group + 1 < len(groups):
                edges.add(groups[group + 1][0])
            if len(edges - cuts) <= remaining - len(cuts):
                cuts.update(edges)
        remaining -= len(cuts)
        for end in (*sorted(cuts), None):
            order.append(("canvas", len(bands)))
            bands.append((lower, upper if end is None else nextafter(float(end), -inf)))
            schedule.append(owners[index])
            lower = end
    return replace(stack, bands=tuple(bands), order=tuple(order)), tuple(schedule)


class NativeTextCache:
    """Keep small Qt rasters and the latest atlas for each eligible Canvas band."""

    def __init__(self, items, *, enabled):
        self.bands = {
            f"layer:{index - 1}": band for index, band in enumerate(items)
            if index and band and all(supports_gpu_text(item.source) for item in band)
        } if enabled else {}
        self.tiles = OrderedDict()
        self.tile_bytes = 0
        self.next_id = 0
        self.atlases = OrderedDict()
        self.atlas_bytes = 0
        self.peak_tile_bytes = self.peak_atlas_bytes = 0
        self.tile_hits = self.tile_evictions = 0
        self.empty_tile_hits = self.empty_tile_renders = 0
        self.atlas_hits = self.atlas_evictions = 0
        self.frames = self.fallbacks = self.tile_renders = self.atlas_uploads = 0

    def clear(self):
        """Release owned rasters, preserving diagnostic counters."""
        self.tiles.clear()
        self.atlases.clear()
        self.tile_bytes = self.atlas_bytes = 0

    def tile(self, key, create):
        if key in self.tiles:
            self.tile_hits += 1
            self.tiles.move_to_end(key)
            entry = self.tiles[key]
            if entry is _EMPTY_TILE:
                self.empty_tile_hits += 1
                return None
            return entry
        entry = create()
        self.tile_renders += 1
        if entry is None:
            # Unsupported geometry/allocation failures must retry, not become
            # a cached transparent result that suppresses the Qt fallback.
            return None
        if entry is _EMPTY_TILE:
            self.empty_tile_renders += 1
            size = 0
        else:
            size = entry[0].sizeInBytes()
            entry = (self.next_id, *entry)
            self.next_id += 1
            if size > _CACHE_BYTES:
                # Keep the current draw valid, but do not retain oversized tiles.
                return entry
        while self.tiles and (len(self.tiles) >= 512 or self.tile_bytes + size > _CACHE_BYTES):
            _, old = self.tiles.popitem(last=False)
            if old is not _EMPTY_TILE:
                self.tile_bytes -= old[1].sizeInBytes()
            self.tile_evictions += 1
        self.tiles[key] = entry
        self.tile_bytes += size
        self.peak_tile_bytes = max(self.peak_tile_bytes, self.tile_bytes)
        return None if entry is _EMPTY_TILE else entry

    def capture(self, key, artboard, width, height):
        active = [item for item in reversed(self.bands[key]) if item.isVisible() and item.opacity() > 0]
        active.sort(key=lambda item: item.zValue())
        if any(not supports_gpu_text(item.source) or item._subtitle_intro_state is not None
               or -2 in item._subtitle_line_style_indices for item in active):
            self.fallbacks += 1
            return None
        if not active:
            self.frames += 1
            return self._layer(key, ())
        layout = QImage(1, 1, _FORMAT)
        layout.fill(0)
        painter = QPainter(layout)
        sx, sy = width / artboard.width(), height / artboard.height()
        output = QTransform(sx, 0, 0, sy, -artboard.left() * sx, -artboard.top() * sy)
        recorder = _TextQuads(self, painter, sx, sy, width, height)
        try:
            for item in active:
                painter.save()
                try:
                    painter.setWorldTransform(item.sceneTransform() * output)
                    painter.setOpacity(item.opacity())
                    item._export_text_quads = recorder
                    item.paint(painter, None)
                finally:
                    del item._export_text_quads
                    painter.restore()
                if recorder.unsupported:
                    break
        finally:
            painter.end()
        if not recorder.unsupported:
            layer = self._layer(key, recorder.draws)
            if layer is not None:
                self.frames += 1
                return layer
        self.fallbacks += 1
        return None

    def _layer(self, key, draws):
        if not draws:
            return NativeCanvasBgraLayer(key, 1, 1, _EMPTY_BGRA, clip=(0, 0, 1, 1))
        tiles = {token: image for token, image, *_ in draws}
        old = self.atlases.get(key)
        if old is not None and tiles.keys() <= old[3].keys():
            self.atlas_hits += 1
            self.atlases.move_to_end(key)
            w, h, pixels, positions = old
        else:
            # Rows normally pack vertically. Use a shelf when many short tiles
            # coexist in a caption or are needed by neighboring title sources.
            w = max(max(image.width() for image in tiles.values()), 1024)
            positions = {}
            x = y = row_height = used_width = 0
            for token, image in sorted(tiles.items()):
                tw, th = image.width(), image.height()
                if x + tw > w:
                    x, y, row_height = 0, y + row_height, 0
                positions[token] = (x, y, x + tw, y + th)
                x += tw
                row_height = max(row_height, th)
                used_width = max(used_width, x)
            w, h = used_width, y + row_height
            if h > 3840 or w * h * 4 > _CACHE_BYTES:
                return None
            atlas = QImage(w, h, _FORMAT)
            if atlas.isNull():
                return None
            atlas.fill(0)
            painter = QPainter(atlas)
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
            for token, image in tiles.items():
                painter.drawImage(*positions[token][:2], image)
            painter.end()
            pixels = bytes(atlas.constBits())
            self.atlas_uploads += 1
            # Atlas ownership is export-wide, not 16 MiB multiplied by every
            # band. Eviction never changes the current packet's immutable bytes.
            previous = self.atlases.pop(key, None)
            if previous is not None:
                self.atlas_bytes -= len(previous[2])
            if len(pixels) <= _ATLAS_CACHE_BYTES:
                while self.atlases and self.atlas_bytes + len(pixels) > _ATLAS_CACHE_BYTES:
                    _, evicted = self.atlases.popitem(last=False)
                    self.atlas_bytes -= len(evicted[2])
                    self.atlas_evictions += 1
                self.atlases[key] = w, h, pixels, positions
                self.atlas_bytes += len(pixels)
                self.peak_atlas_bytes = max(self.peak_atlas_bytes, self.atlas_bytes)
        return NativeCanvasTextLayer(
            key, w, h, pixels,
            quads=tuple((positions[token], target, clip, opacity)
                        for token, _, target, clip, opacity in draws),
        )


class _TextQuads:
    def __init__(self, cache, painter, sx, sy, width, height):
        self.cache, self.painter = cache, painter
        self.sx, self.sy = sx, sy
        self.width, self.height = width, height
        self.draws = []
        self.unsupported = False

    def _raster(self, width, height, pad, paint):
        w, h = ceil((width + 2 * pad) * self.sx), ceil((height + 2 * pad) * self.sy)
        if w <= 0 or h <= 0:
            return None
        if w > 3840 or h > 3840 or w * h * 4 > _CACHE_BYTES:
            self.unsupported = True
            return None
        image = QImage(w, h, _FORMAT)
        if image.isNull():
            self.unsupported = True
            return None
        image.fill(0)
        painter = QPainter(image)
        try:
            painter.setRenderHints(self.painter.renderHints())
            painter.scale(self.sx, self.sy)
            painter.translate(pad, pad)
            paint(painter)
        finally:
            painter.end()
        return self._trim(image, self.sx, self.sy, -pad, -pad)

    @staticmethod
    def _trim(image, sx, sy, x, y):
        # OR whole BGRA words: alpha is the top byte, so this finds the same
        # rows and columns as scanning the alpha plane, in fewer passes.
        pixels = np.frombuffer(image.constBits(), "<u4").reshape(image.height(), image.width())
        rows = np.flatnonzero(np.bitwise_or.reduce(pixels, axis=1) >> 24)
        if not rows.size:
            # Only a successful raster with no visible alpha is cacheable.
            return _EMPTY_TILE
        cols = np.flatnonzero(
            np.bitwise_or.reduce(pixels[rows[0]:rows[-1] + 1], axis=0) >> 24)
        # Keep one transparent texel on either side for fractional sampling.
        left, top = max(0, int(cols[0]) - 1), max(0, int(rows[0]) - 1)
        right = min(image.width(), int(cols[-1]) + 2)
        bottom = min(image.height(), int(rows[-1]) + 2)
        tile = image.copy(left, top, right - left, bottom - top)
        # QPainter packs into the atlas in physical texels. Logical sizing
        # from a high-DPI blur pixmap is applied only when placing the quad.
        tile.setDevicePixelRatio(1.0)
        return tile, sx, sy, x + left / sx, y + top / sy

    def _device_tile(self, painter, origin, width, height, margin, key, paint, opacity):
        """Raster in output pixels with Qt's exact scale and sub-pixel phase.

        The tile is placed on whole output pixels, so the GPU copies texels
        1:1 instead of resampling a tile rastered at another grid offset.
        """
        if self.unsupported or opacity <= 0:
            return
        transform = painter.worldTransform()
        if (transform.type().value > QTransform.TransformationType.TxScale.value
                or min(transform.m11(), transform.m22()) <= 0):
            self.unsupported = True
            return
        sx, sy = transform.m11(), transform.m22()
        device = transform.map(origin)
        ix, iy = floor(device.x()), floor(device.y())
        fx, fy = round((device.x() - ix) * _PHASES), round((device.y() - iy) * _PHASES)
        if fx == _PHASES:
            ix, fx = ix + 1, 0
        if fy == _PHASES:
            iy, fy = iy + 1, 0
        pad_x, pad_y = ceil(margin * sx) + 1, ceil(margin * sy) + 1
        hints = painter.renderHints()

        def create():
            w = ceil(width * sx) + 2 * pad_x + 1
            h = ceil(height * sy) + 2 * pad_y + 1
            if w <= 0 or h <= 0:
                return None
            if w > 3840 or h > 3840 or w * h * 4 > _CACHE_BYTES:
                self.unsupported = True
                return None
            image = QImage(w, h, _FORMAT)
            if image.isNull():
                self.unsupported = True
                return None
            image.fill(0)
            tile_painter = QPainter(image)
            try:
                tile_painter.setRenderHints(hints)
                tile_painter.translate(pad_x + fx / _PHASES, pad_y + fy / _PHASES)
                tile_painter.scale(sx, sy)
                paint(tile_painter)
            finally:
                tile_painter.end()
            trimmed = self._trim(image, 1.0, 1.0, 0, 0)
            if trimmed is _EMPTY_TILE:
                return trimmed
            tile, _sx, _sy, left, top = trimmed
            return tile, round(left), round(top)

        tile = self.cache.tile(
            ("device", *key, round(sx, 6), round(sy, 6), fx, fy, int(hints.value)), create,
        )
        if tile is None or self.unsupported:
            return
        token, image, left, top = tile
        target = QRectF(ix - pad_x + left, iy - pad_y + top, image.width(), image.height())
        self._place(painter, transform, token, image, target, opacity)

    def _draw(self, painter, origin, tile, opacity):
        if tile is None or self.unsupported or opacity <= 0:
            return
        transform = painter.worldTransform()
        if transform.type().value > QTransform.TransformationType.TxScale.value or min(transform.m11(), transform.m22()) <= 0:
            self.unsupported = True
            return
        token, image, sx, sy, dx, dy = tile
        target = transform.mapRect(QRectF(origin.x() + dx, origin.y() + dy,
                                         image.width() / sx, image.height() / sy))
        self._place(painter, transform, token, image, target, opacity)

    def _place(self, painter, transform, token, image, target, opacity):
        if painter.hasClipping():
            clip = transform.mapRect(painter.clipBoundingRect())
            bounds = (max(0, floor(clip.left() + 0.5)), max(0, floor(clip.top() + 0.5)),
                      min(self.width, floor(clip.right() + 0.5)), min(self.height, floor(clip.bottom() + 0.5)))
        else:
            bounds = (0, 0, self.width, self.height)
        l, t, r, b = bounds
        if l < r and t < b and target.intersects(QRectF(l, t, r - l, b - t)):
            coordinates = tuple(round(value, 5) for value in target.getCoords())
            if (len(self.draws) == MAX_NATIVE_TEXT_QUADS
                    or not all(isfinite(value) and abs(value) <= 1e6 for value in coordinates)):
                self.unsupported = True
                return
            if coordinates[0] < coordinates[2] and coordinates[1] < coordinates[3]:
                self.draws.append((token, image, coordinates, bounds, round(opacity, 6)))

    def glyphs(self, item, painter, rect, flags, text):
        source = item.source
        shadow = source.shadow
        # Qt applies opacity to each overlapping primitive of a styled glyph.
        # Bake it only where a stroke or shadow would otherwise change the result.
        opacity = painter.opacity()
        baked = opacity if source.text_stroke_width or shadow.enabled else 1.0
        font, pen = painter.font(), painter.pen()
        margin = max(4.0, source.text_stroke_width + 2.0)
        if shadow.enabled:
            margin += shadow.blur_radius * 2 + max(abs(shadow.offset_x), abs(shadow.offset_y))
        key = ("glyph", font.key(), pen.color().getRgbF(), text,
               round(rect.width(), 6), round(rect.height(), 6), int(flags),
               source.text_line_gap, source.text_stroke_width, source.text_stroke_color,
               shadow.enabled, source.text_shadow_glyph, shadow.color,
               shadow.blur_radius, shadow.offset_x, shadow.offset_y, shadow.opacity, baked)

        def paint(tile_painter):
            tile_painter.setFont(font)
            tile_painter.setPen(pen)
            tile_painter.setOpacity(baked)
            item._draw_text(tile_painter, QRectF(0, 0, rect.width(), rect.height()), flags, text)

        self._device_tile(painter, rect.topLeft(), rect.width(), rect.height(), margin, key, paint,
                          1.0 if baked != 1.0 else opacity)

    def accent(self, painter, path, color, key):
        bounds = path.boundingRect()

        def paint(tile_painter):
            tile_painter.translate(-bounds.topLeft())
            tile_painter.fillPath(path, color)

        self._device_tile(painter, bounds.topLeft(), bounds.width(), bounds.height(), 2,
                          ("accent", key, color.rgba()), paint, painter.opacity())

    def pixmap(self, painter, origin, pixmap):
        dpr = pixmap.devicePixelRatio()
        if pixmap.width() * pixmap.height() * 4 > _CACHE_BYTES:
            self.unsupported = True
            return
        tile = self.cache.tile(("blur", pixmap.cacheKey()), lambda: self._trim(
            pixmap.toImage().convertToFormat(_FORMAT), dpr, dpr, 0, 0,
        ))
        self._draw(painter, origin, tile, painter.opacity())
