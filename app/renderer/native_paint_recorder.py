"""Record a Canvas band's Qt paint commands as GPU-placed tiles.

Qt stays the reference renderer. Instead of painting a whole transparent
band into a full raster every frame, each band item paints onto a recording
device. Every primitive it issues (pixmap, image, text run, path, rects,
polygon, ellipse) is rasterized by Qt's own raster engine into a small tile
using the primitive's exact device transform, shifted only by whole pixels,
so the tile holds the pixels Qt would have painted there. Tiles are cached
by their full paint state and packed into the existing GPU text atlas layer;
the GPU composites them in paint order with premultiplied "over" blending,
the operator QPainter uses.

Anything the recorder cannot reproduce exactly (non-SourceOver composition,
right-to-left text runs, too many tiles, oversized atlases) makes that frame
fall back to the normal Qt band capture.
"""
from __future__ import annotations

import os
from math import ceil, floor, isfinite

from PySide6.QtCore import QByteArray, QDataStream, QIODevice, QPointF, QRectF, Qt
from PySide6.QtGui import (
    QBrush, QFont, QFontMetricsF, QImage, QPaintDevice, QPaintEngine, QPainter,
    QPainterPath, QPen, QPixmap, QPolygonF, QTextItem, QTransform,
)

from app.preview.native_canvas_layer_packets import (
    MAX_NATIVE_TEXT_QUADS, NativeCanvasBgraLayer, NativeCanvasTextLayer,
)
from app.renderer.native_text_layers import (
    _CACHE_BYTES, _EMPTY_BGRA, _EMPTY_TILE, _FORMAT, NativeTextCache, _TextQuads,
)


_SOURCE_OVER = QPainter.CompositionMode.CompositionMode_SourceOver
_RTL = QTextItem.RenderFlag.RightToLeft
_ALL_HINTS = (QPainter.RenderHint.Antialiasing | QPainter.RenderHint.TextAntialiasing
              | QPainter.RenderHint.SmoothPixmapTransform
              | QPainter.RenderHint.VerticalSubpixelPositioning
              | QPainter.RenderHint.LosslessImageRendering
              | QPainter.RenderHint.NonCosmeticBrushPatterns)
# Device-pixel margin around geometry bounds for antialiasing coverage.
_AA_MARGIN = 2
# After a fallback, skip the recorder for this many band frames (doubling).
_MAX_BACKOFF = 64


def _serialize(*values) -> bytes:
    data = QByteArray()
    stream = QDataStream(data, QIODevice.OpenModeFlag.WriteOnly)
    for value in values:
        stream << value
    return bytes(data)


def _brush_key(brush: QBrush):
    texture = brush.texture()
    if not texture.isNull():
        # Never serialize texture pixels: identify the shared pixmap instead.
        return ("texture", texture.cacheKey(), _serialize(brush.transform()), int(brush.style().value))
    return _serialize(brush)


def _axis_rect(path: QPainterPath) -> QRectF | None:
    """The rectangle a path describes, if it is exactly one axis-aligned rect."""
    polygons = path.toFillPolygons()
    if len(polygons) != 1:
        return None
    polygon = polygons[0]
    points = [polygon.at(i) for i in range(polygon.count())]
    if len(points) == 5 and points[0] == points[4]:
        points = points[:4]
    if len(points) != 4:
        return None
    xs = {point.x() for point in points}
    ys = {point.y() for point in points}
    if len(xs) != 2 or len(ys) != 2:
        return None
    if any(a.x() != b.x() and a.y() != b.y() for a, b in zip(points, points[1:] + points[:1])):
        return None
    return QRectF(min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys))


def _is_integral(rect: QRectF) -> bool:
    return all(float(value).is_integer() for value in rect.getCoords())


class _Primitive:
    """One recorded QPainter primitive with the state needed to replay it."""

    __slots__ = ("item", "key", "transform", "replay", "state", "region", "quad_clip",
                 "tile_clip", "opacity")

    def __init__(self, item, key, transform, replay, state, region, quad_clip, tile_clip, opacity):
        self.item, self.key, self.transform = item, key, transform
        self.replay, self.state = replay, state
        self.region = region          # (left, top, right, bottom) in whole output pixels
        self.quad_clip = quad_clip    # whole-pixel output clip rectangle or None
        self.tile_clip = tile_clip    # ("rect"|"path", output-pixel geometry) or None
        self.opacity = opacity

    def apply(self, painter: QPainter, left: int, top: int, *, merged: bool) -> None:
        """Replay into a tile whose top-left is output pixel (left, top).

        A single-primitive tile is rastered opaque and unclipped by its
        whole-pixel clip; the GPU quad applies both. Merged tiles bake them.
        """
        painter.save()
        try:
            shift = QTransform.fromTranslate(-left, -top)
            quad_clip = self.quad_clip if merged else None
            if quad_clip is not None or self.tile_clip is not None:
                painter.setTransform(shift)
                operation = Qt.ClipOperation.ReplaceClip
                if quad_clip is not None:
                    l, t, r, b = quad_clip
                    painter.setClipRect(QRectF(l, t, r - l, b - t), operation)
                    operation = Qt.ClipOperation.IntersectClip
                if self.tile_clip is not None:
                    kind, geometry = self.tile_clip
                    if kind == "rect":
                        painter.setClipRect(geometry, operation)
                    else:
                        painter.setClipPath(geometry, operation)
            pen, brush, origin, hints, background, mode, direction = self.state
            painter.setRenderHints(_ALL_HINTS, False)
            painter.setRenderHints(hints, True)
            painter.setPen(pen)
            painter.setBrush(brush)
            painter.setBrushOrigin(origin)
            painter.setBackground(background)
            painter.setBackgroundMode(mode)
            painter.setLayoutDirection(direction)
            painter.setOpacity(self.opacity if merged else 1.0)
            painter.setTransform(self.transform * shift)
            self.replay(painter)
        finally:
            painter.restore()


class _RecordingEngine(QPaintEngine):
    def __init__(self, recording: "_FrameRecording"):
        super().__init__(QPaintEngine.PaintEngineFeature.AllFeatures)
        self.recording = recording

    def begin(self, device):
        return True

    def end(self):
        return True

    def type(self):
        return QPaintEngine.Type.User

    def updateState(self, state):
        pass

    # Python exceptions cannot cross back into Qt: fail the frame instead.
    def _guard(self, function, *args):
        try:
            function(*args)
        except Exception as error:  # noqa: BLE001 - any failure means "use Qt"
            self.recording.fail(f"{type(error).__name__}: {error}")

    def drawPixmap(self, rect, pixmap, source):
        self._guard(self.recording.pixmap, QRectF(rect), QPixmap(pixmap), QRectF(source))

    def drawImage(self, rect, image, source, flags=Qt.ImageConversionFlag.AutoColor):
        self._guard(self.recording.image, QRectF(rect), QImage(image), QRectF(source), flags)

    def drawTiledPixmap(self, rect, pixmap, offset):
        self._guard(self.recording.tiled, QRectF(rect), QPixmap(pixmap), QPointF(offset))

    def drawTextItem(self, position, text_item):
        self._guard(self.recording.text, QPointF(position), text_item)

    def drawPath(self, path):
        self._guard(self.recording.path, QPainterPath(path))

    def drawRects(self, rects):
        self._guard(self.recording.rects, [QRectF(rect) for rect in rects])

    def drawLines(self, lines):
        self._guard(self.recording.lines, list(lines))

    def drawPoints(self, points):
        self._guard(self.recording.points, [QPointF(point) for point in points])

    def drawPolygon(self, points, mode):
        self._guard(self.recording.polygon, QPolygonF([QPointF(point) for point in points]), mode)

    def drawEllipse(self, rect):
        self._guard(self.recording.ellipse, QRectF(rect))


class _RecordingDevice(QPaintDevice):
    """An output-sized 96 DPI device (the DPI of the QImage band it replaces)."""

    def __init__(self, recording, width, height):
        super().__init__()
        self._engine = _RecordingEngine(recording)
        M = QPaintDevice.PaintDeviceMetric
        # Qt queries metrics thousands of times per frame: answer from a table.
        self._metrics = {
            M.PdmWidth: width, M.PdmHeight: height,
            M.PdmDpiX: 96, M.PdmDpiY: 96, M.PdmPhysicalDpiX: 96, M.PdmPhysicalDpiY: 96,
            M.PdmDepth: 32, M.PdmDevicePixelRatio: 1,
            # Qt divides this metric by devicePixelRatioFScale() (65536).
            M.PdmDevicePixelRatioScaled: int(QPaintDevice.devicePixelRatioFScale()),
            M.PdmNumColors: 0x7FFFFFFF,
            M.PdmWidthMM: round(width * 25.4 / 96),
            M.PdmHeightMM: round(height * 25.4 / 96),
        }

    def paintEngine(self):
        return self._engine

    def metric(self, metric):
        return self._metrics.get(metric, 0)


class _FrameRecording:
    """Collect one band's primitives for one frame."""

    def __init__(self, width, height):
        self.width, self.height = width, height
        self.primitives: list[_Primitive] = []
        self.failure: str | None = None
        self.item = None
        self.painter: QPainter | None = None
        self.device: QPaintDevice | None = None
        # Consecutive primitives usually share pen/brush/clip: reuse their keys.
        self._pen = self._brush = self._background = None
        self._clip = None

    def fail(self, reason):
        if self.failure is None:
            self.failure = reason

    def _add(self, kind, geometry_key, bounds: QRectF, margin, replay, *, origin=None):
        """Record a primitive whose logical bounds are ``bounds``.

        ``margin`` = (logical, device) padding for strokes and antialiasing.
        ``origin`` pre-applies a logical translation, so a primitive's
        position becomes part of its (cache-keyed) transform.
        """
        if self.failure is not None:
            return
        painter = self.painter
        if painter.compositionMode() != _SOURCE_OVER:
            self.fail(f"composition mode {painter.compositionMode().name}")
            return
        opacity = painter.opacity()
        if opacity <= 0:
            return
        combined = painter.combinedTransform()
        if origin is not None:
            combined = origin * combined
        logical, device_margin = margin
        device = combined.mapRect(bounds.adjusted(-logical, -logical, logical, logical))
        if not all(isfinite(value) and abs(value) <= 1e6 for value in device.getCoords()):
            self.fail("non-finite geometry")
            return
        pad = device_margin + _AA_MARGIN
        left = max(0, floor(device.left()) - pad)
        top = max(0, floor(device.top()) - pad)
        right = min(self.width, ceil(device.right()) + pad)
        bottom = min(self.height, ceil(device.bottom()) + pad)
        quad_clip = tile_clip = clip_key = None
        if painter.hasClipping():
            clip, clip_bounds, rect = self._device_clip(painter)
            left = max(left, floor(clip_bounds.left()))
            top = max(top, floor(clip_bounds.top()))
            right = min(right, ceil(clip_bounds.right()))
            bottom = min(bottom, ceil(clip_bounds.bottom()))
            if rect is not None and rect.contains(QRectF(left, top, right - left, bottom - top)):
                pass  # The clip does not cut this primitive.
            elif rect is not None and _is_integral(rect):
                # Whole-pixel rectangles clip identically on the GPU quad.
                quad_clip = tuple(int(value) for value in rect.getCoords())
            elif rect is not None:
                tile_clip = ("rect", rect)
                clip_key = ("rect", rect.translated(-left, -top).getCoords())
            else:
                tile_clip = ("path", clip)
                clip_key = ("path", _serialize(clip.translated(-left, -top)))
        if left >= right or top >= bottom:
            return
        pen, brush = painter.pen(), painter.brush()
        hints = painter.renderHints()
        background = painter.background()
        state = (QPen(pen), QBrush(brush), QPointF(painter.brushOrigin()), hints,
                 QBrush(background), painter.backgroundMode(), painter.layoutDirection())
        local = combined * QTransform.fromTranslate(-left, -top)
        key = (
            kind, geometry_key,
            local.m11(), local.m12(), local.m13(), local.m21(), local.m22(), local.m23(),
            local.m31(), local.m32(), local.m33(),
            self._pen_key(pen), self._brush_key(brush), int(hints.value),
            _serialize(painter.brushOrigin()), self._background_key(background),
            int(painter.backgroundMode().value), int(painter.layoutDirection().value),
            clip_key, right - left, bottom - top,
        )
        self.primitives.append(_Primitive(
            self.item, key, combined, replay, state, (left, top, right, bottom),
            quad_clip, tile_clip, opacity,
        ))

    def _pen_key(self, pen):
        if self._pen is None or self._pen[0] != pen:
            self._pen = (QPen(pen), _serialize(pen))
        return self._pen[1]

    def _brush_key(self, brush):
        if self._brush is None or self._brush[0] != brush:
            self._brush = (QBrush(brush), _brush_key(brush))
        return self._brush[1]

    def _background_key(self, brush):
        if self._background is None or self._background[0] != brush:
            self._background = (QBrush(brush), _brush_key(brush))
        return self._background[1]

    def _device_clip(self, painter):
        """(device clip path, its bounds, its axis rect or None), memoized."""
        path, transform = painter.clipPath(), painter.combinedTransform()
        cached = self._clip
        if cached is None or cached[0] != path or cached[1] != transform:
            clip = transform.map(path)
            cached = self._clip = (path, transform, clip, clip.boundingRect(), _axis_rect(clip))
        return cached[2], cached[3], cached[4]

    def _stroke_margin(self):
        pen = self.painter.pen()
        if pen.style() == Qt.PenStyle.NoPen:
            return 0, 0
        half = max(pen.widthF(), 1.0) * max(pen.miterLimit(), 1.0) / 2
        return (0, ceil(half)) if pen.isCosmetic() else (half, 0)

    def pixmap(self, rect, pixmap, source):
        target = QRectF(0, 0, rect.width(), rect.height())
        self._add("pixmap", (pixmap.cacheKey(), source.getCoords(), rect.width(), rect.height()),
                  target, (0, 0), lambda p: p.drawPixmap(target, pixmap, source),
                  origin=QTransform.fromTranslate(rect.left(), rect.top()))

    def image(self, rect, image, source, flags):
        target = QRectF(0, 0, rect.width(), rect.height())
        flag_value = int(getattr(flags, "value", flags))
        self._add("image", (image.cacheKey(), source.getCoords(), rect.width(), rect.height(), flag_value),
                  target, (0, 0), lambda p: p.drawImage(target, image, source, flags),
                  origin=QTransform.fromTranslate(rect.left(), rect.top()))

    def tiled(self, rect, pixmap, offset):
        self._add("tiled", (pixmap.cacheKey(), rect.getCoords(), offset.x(), offset.y()),
                  rect, (0, 0), lambda p: p.drawTiledPixmap(rect, pixmap, offset))

    def text(self, position, item):
        flags = item.renderFlags()
        if flags & _RTL:
            self.fail("right-to-left text run")
            return
        text = item.text()
        font = QFont(item.font())
        # QPainter draws underline/overline/strike-out as separate rect
        # primitives after the glyphs; the replay must draw glyphs only.
        font.setUnderline(False)
        font.setOverline(False)
        font.setStrikeOut(False)
        metrics = QFontMetricsF(font, self.device)
        bounds = metrics.boundingRect(text).united(QRectF(
            0, -metrics.ascent(), max(item.width(), 1.0), metrics.ascent() + metrics.descent(),
        ))
        em = max(metrics.height(), 1.0)

        def replay(painter):
            painter.setFont(font)
            painter.drawText(QPointF(0, 0), text)

        self._add("text", (text, font.toString(), int(flags.value)), bounds, (0.35 * em, 0), replay,
                  origin=QTransform.fromTranslate(position.x(), position.y()))

    def path(self, path):
        self._add("path", _serialize(path), path.controlPointRect(), self._stroke_margin(),
                  lambda p: p.drawPath(path))

    def rects(self, rects):
        bounds = QRectF()
        for rect in rects:
            bounds = bounds.united(rect.normalized())
        self._add("rects", _serialize(*rects), bounds, self._stroke_margin(),
                  lambda p: p.drawRects(rects))

    def lines(self, lines):
        lines = [line.toLineF() if hasattr(line, "toLineF") else line for line in lines]
        polygon = QPolygonF([point for line in lines for point in (line.p1(), line.p2())])
        self._add("lines", _serialize(polygon), polygon.boundingRect(), self._stroke_margin(),
                  lambda p: p.drawLines(lines))

    def points(self, points):
        polygon = QPolygonF(points)
        self._add("points", _serialize(polygon), polygon.boundingRect(), self._stroke_margin(),
                  lambda p: p.drawPoints(polygon))

    def polygon(self, polygon, mode):
        modes = QPaintEngine.PolygonDrawMode
        if mode == modes.PolylineMode:
            def replay(p):
                p.drawPolyline(polygon)
        elif mode == modes.ConvexMode:
            def replay(p):
                p.drawConvexPolygon(polygon)
        else:
            rule = Qt.FillRule.WindingFill if mode == modes.WindingMode else Qt.FillRule.OddEvenFill

            def replay(p):
                p.drawPolygon(polygon, rule)
        self._add("polygon", (_serialize(polygon), int(mode.value)), polygon.boundingRect(),
                  self._stroke_margin(), replay)

    def ellipse(self, rect):
        self._add("ellipse", rect.getCoords(), rect, self._stroke_margin(),
                  lambda p: p.drawEllipse(rect))


class _BandAtlas:
    """A band's atlas, resident on the GPU and changed by patch strips.

    The GPU keeps the atlas texture between frames (schema 8). A frame
    sends only the tiles placed since the previous frame, packed into a small
    strip, plus where each goes; an unchanged atlas sends a 1x1 strip. Tiles
    no longer drawn leave their slots free, so frame-to-frame changing tiles
    (karaoke dots, progress bars) reuse slots instead of filling the atlas.
    A full rebuild (compaction or a wider tile) restarts the GPU atlas from
    one full-size strip.
    """

    _MIN_WIDTH = 1024
    _GROW_ROWS = 64
    _STRIP_WIDTH = 2048

    def __init__(self, atlas_id: str):
        self.atlas_id = atlas_id
        self.width = self.height = 0
        self.positions: dict[int, tuple[int, int, int, int]] = {}
        # [top, height, next_x, slots] with slots as [x, width, token]
        self.shelves: list[list] = []
        self.bottom = 0
        self.generation = 0
        self.started = False          # the GPU holds this atlas
        self._reset = False           # next patch restarts the GPU atlas
        self._pending: dict[int, QImage] = {}
        self._live: dict[int, QImage] = {}
        self.rebuilds = self.inserts = self.slot_reuses = 0
        self.patch_bytes = 0

    def update(self, tiles: dict[int, QImage]) -> bool:
        """Make every tile available; False if the tiles cannot fit at all."""
        self._live = tiles
        new = {token: image for token, image in tiles.items() if token not in self.positions}
        if not new:
            return True
        widest = max(image.width() for image in new.values())
        live_area = sum(image.width() * image.height() for image in tiles.values())
        mostly_stale = self.width * self.bottom > 4 * live_area + (1 << 20)
        if not self.started or widest > self.width or mostly_stale or not self._insert(new, tiles):
            return self._rebuild(tiles)
        self.inserts += 1
        return True

    def _place(self, token, image, live, shelves, bottom, width):
        w, h = image.width(), image.height()
        for shelf in shelves:
            top, height, next_x, slots = shelf
            if not h <= height <= h * 2 + 8:
                continue
            for index, slot in enumerate(slots):
                x, slot_width, owner = slot
                if owner in live:
                    continue
                last = index == len(slots) - 1
                if slot_width >= w or (last and x + w <= width):
                    if last and slot_width < w:
                        slot[1] = w
                        shelf[2] = x + w
                    self.positions.pop(owner, None)
                    slot[2] = token
                    self.slot_reuses += 1
                    return (x, top), bottom
            if next_x + w <= width:
                slots.append([next_x, w, token])
                shelf[2] = next_x + w
                return (next_x, top), bottom
        if bottom + h > 2160:
            return None, bottom
        shelves.append([bottom, h, w, [[0, w, token]]])
        return (0, bottom), bottom + h

    def _insert(self, new, live) -> bool:
        placements = {}
        bottom = self.bottom
        for token, image in sorted(new.items(), key=lambda item: -item[1].height()):
            position, bottom = self._place(token, image, live, self.shelves, bottom, self.width)
            if position is None:
                return False
            placements[token] = position
        self.bottom = bottom
        self._commit(new, placements)
        return True

    def _rebuild(self, tiles) -> bool:
        width = max(self._MIN_WIDTH, max(image.width() for image in tiles.values()))
        if width > 3840:
            return False
        self.positions.clear()
        shelves, bottom, placements = [], 0, {}
        for token, image in sorted(tiles.items(), key=lambda item: -item[1].height()):
            position, bottom = self._place(token, image, tiles, shelves, bottom, width)
            if position is None:
                return False
            placements[token] = position
        self.width, self.shelves, self.bottom = width, shelves, bottom
        self.rebuilds += 1
        self._reset = True
        self._pending.clear()
        self._commit(tiles, placements)
        return True

    def _commit(self, tiles, placements):
        self.height = max(self.height if not self._reset else 0,
                          min(2160, -(-self.bottom // self._GROW_ROWS) * self._GROW_ROWS))
        for token, image in tiles.items():
            x, y = placements[token]
            self.positions[token] = (x, y, x + image.width(), y + image.height())
            self._pending[token] = image

    def patch(self):
        """Return (strip width, height, bytes, atlas tuple) for this frame, or None."""
        pending = {token: image for token, image in self._pending.items() if token in self.positions}
        self._pending = {}
        base = None if self._reset or not self.started else self.generation
        if base is None or pending:
            self.generation += 1
        self._reset = False
        self.started = True
        if not pending:
            return 1, 1, _EMPTY_BGRA, (self.atlas_id, self.width, self.height, base, self.generation, ())
        # Shelf-pack the new tiles into the strip, tallest first.
        layout, x, y, row, strip_width = [], 0, 0, 0, 0
        for token, image in sorted(pending.items(), key=lambda item: -item[1].height()):
            w, h = image.width(), image.height()
            if x and x + w > self._STRIP_WIDTH:
                x, y, row = 0, y + row, 0
            layout.append((token, image, x, y))
            x += w
            row = max(row, h)
            strip_width = max(strip_width, x)
        strip_height = y + row
        if strip_height > 2160:
            # Restart the GPU atlas next frame; this frame uses Qt's raster.
            self.started = False
            self.positions.clear()
            return None
        strip = QImage(strip_width, strip_height, _FORMAT)
        strip.fill(0)
        painter = QPainter(strip)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
        copies = []
        for token, image, sx, sy in layout:
            painter.drawImage(sx, sy, image)
            dx, dy = self.positions[token][:2]
            copies.append((sx, sy, image.width(), image.height(), dx, dy))
        painter.end()
        pixels = bytes(strip.constBits())
        self.patch_bytes += len(pixels)
        return (strip_width, strip_height, pixels,
                (self.atlas_id, self.width, self.height, base, self.generation, tuple(copies)))


class NativePaintRecorder:
    """Turn eligible transparent Canvas bands into GPU atlas quad layers."""

    def __init__(self, items, *, enabled, exclude=(), quad_limit=MAX_NATIVE_TEXT_QUADS):
        self.bands = {
            f"layer:{index - 1}": band for index, band in enumerate(items)
            if index and band and f"layer:{index - 1}" not in exclude
        } if enabled else {}
        self.quad_limit = quad_limit
        # Shares the text atlas machinery: tile LRU, packing and atlas reuse.
        self.cache = NativeTextCache((), enabled=False)
        self.atlases: dict[str, _BandAtlas] = {}
        self.frames = self.fallbacks = self.primitives = self.merged_runs = 0
        self.fallback_reasons: dict[str, int] = {}
        self._backoff: dict[str, tuple[int, int]] = {}

    def clear(self):
        self.cache.clear()
        self.atlases.clear()

    @property
    def atlas_rebuilds(self):
        return sum(atlas.rebuilds for atlas in self.atlases.values())

    @property
    def atlas_inserts(self):
        return sum(atlas.inserts for atlas in self.atlases.values())

    @property
    def atlas_slot_reuses(self):
        return sum(atlas.slot_reuses for atlas in self.atlases.values())

    @property
    def atlas_patch_bytes(self):
        return sum(atlas.patch_bytes for atlas in self.atlases.values())

    def _fallback(self, key, reason):
        self.fallbacks += 1
        reason = reason[:80]
        self.fallback_reasons[reason] = self.fallback_reasons.get(reason, 0) + 1
        _, delay = self._backoff.get(key, (0, 0))
        delay = min(_MAX_BACKOFF, max(1, delay * 2))
        self._backoff[key] = (delay, delay)
        return None

    def capture(self, key, artboard, width, height):
        """Return a NativeCanvasTextLayer for the band, or None to use Qt."""
        skip, delay = self._backoff.get(key, (0, 0))
        if skip > 0:
            self._backoff[key] = (skip - 1, delay)
            return None
        active = [item for item in reversed(self.bands[key]) if item.isVisible() and item.opacity() > 0]
        active.sort(key=lambda item: item.zValue())
        recording = _FrameRecording(width, height)
        device = _RecordingDevice(recording, width, height)
        recording.device = device
        painter = QPainter(device)
        recording.painter = painter
        sx, sy = width / artboard.width(), height / artboard.height()
        output = QTransform(sx, 0, 0, sy, -artboard.left() * sx, -artboard.top() * sy)
        try:
            # CanvasSnapshot.capture sets this hint before QGraphicsScene.render.
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            for item in active:
                recording.item = item
                painter.save()
                try:
                    painter.setWorldTransform(item.sceneTransform() * output)
                    painter.setOpacity(item.opacity())
                    item.paint(painter, None)
                finally:
                    painter.restore()
                if recording.failure is not None:
                    break
        finally:
            painter.end()
        if recording.failure is not None:
            return self._fallback(key, recording.failure)
        units = self._units(recording.primitives)
        if units is None:
            return self._fallback(key, "too many tiles")
        draws = []
        for unit in units:
            draw = self._draw(unit, width, height)
            if draw is False:
                return self._fallback(key, "tile raster")
            if draw is not None:
                draws.append(draw)
        if not draws:
            layer = NativeCanvasBgraLayer(key, 1, 1, _EMPTY_BGRA, clip=(0, 0, 1, 1))
        else:
            atlas = self.atlases.get(key)
            if atlas is None:
                # One GPU atlas per band and Canvas worker process: workers
                # paint interleaved frames, each patching only its own atlas.
                atlas = self.atlases[key] = _BandAtlas(f"{key}@{os.getpid()}")
            if len(draws) > MAX_NATIVE_TEXT_QUADS or not atlas.update(
                    {token: image for token, image, *_ in draws}):
                return self._fallback(key, "atlas size")
            patch = atlas.patch()
            if patch is None:
                return self._fallback(key, "atlas strip size")
            strip_width, strip_height, pixels, patch = patch
            layer = NativeCanvasTextLayer(
                key, strip_width, strip_height, pixels,
                quads=tuple((atlas.positions[token], target, clip, opacity)
                            for token, _image, target, clip, opacity in draws),
                atlas=patch,
            )
        self._backoff.pop(key, None)
        self.frames += 1
        self.primitives += len(recording.primitives)
        return layer

    def _units(self, primitives):
        """Group primitives into at most quad_limit tiles.

        One tile per primitive keeps unchanged content cached while only a
        changed primitive is rastered again. When the GPU quad budget is
        exceeded, the longest runs of consecutive primitives from one item
        become single tiles (consecutive only, so paint order is kept).
        """
        if len(primitives) <= self.quad_limit:
            return [[primitive] for primitive in primitives]
        runs = []
        for primitive in primitives:
            if runs and runs[-1][0].item is primitive.item:
                runs[-1].append(primitive)
            else:
                runs.append([primitive])
        count = len(primitives)
        merged = set()
        for index in sorted(range(len(runs)), key=lambda i: len(runs[i]), reverse=True):
            if count <= self.quad_limit or len(runs[index]) < 2:
                break
            merged.add(index)
            count -= len(runs[index]) - 1
        if count > self.quad_limit:
            return None
        self.merged_runs += len(merged)
        units = []
        for index, run in enumerate(runs):
            if index in merged:
                units.append(run)
            else:
                units.extend([primitive] for primitive in run)
        return units

    def _draw(self, unit, width, height):
        """Raster (or reuse) one tile: a draw tuple, None if invisible, False on failure."""
        merged = len(unit) > 1
        left = min(p.region[0] for p in unit)
        top = min(p.region[1] for p in unit)
        right = max(p.region[2] for p in unit)
        bottom = max(p.region[3] for p in unit)
        w, h = right - left, bottom - top
        if w > 3840 or h > 2160 or w * h * 4 > _CACHE_BYTES:
            return False
        if merged:
            key = ("merged", w, h, tuple(
                (p.key, p.region[0] - left, p.region[1] - top, p.opacity,
                 None if p.quad_clip is None
                 else (p.quad_clip[0] - left, p.quad_clip[1] - top,
                       p.quad_clip[2] - left, p.quad_clip[3] - top))
                for p in unit
            ))
            bounds, opacity = (0, 0, width, height), 1.0
        else:
            primitive = unit[0]
            key = ("primitive", primitive.key)
            bounds = primitive.quad_clip or (0, 0, width, height)
            opacity = round(primitive.opacity, 6)

        def create():
            image = QImage(w, h, _FORMAT)
            if image.isNull():
                return None
            image.fill(0)
            painter = QPainter(image)
            try:
                for primitive in unit:
                    primitive.apply(painter, left, top, merged=merged)
            finally:
                painter.end()
            trimmed = _TextQuads._trim(image, 1.0, 1.0, 0, 0)
            if trimmed is _EMPTY_TILE:
                return trimmed
            tile, _sx, _sy, x, y = trimmed
            return tile, round(x), round(y)

        entry = self.cache.tile(key, create)
        if entry is None:
            # A cached fully transparent tile draws nothing; otherwise it failed.
            return None if key in self.cache.tiles else False
        token, image, x, y = entry
        target = (left + x, top + y, left + x + image.width(), top + y + image.height())
        l, t, r, b = bounds
        if not (target[0] < r and target[2] > l and target[1] < b and target[3] > t):
            return None
        return token, image, tuple(float(value) for value in target), bounds, opacity
