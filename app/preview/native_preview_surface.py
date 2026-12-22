"""Qt host for the Rust Direct3D 11 preview engine.

The GUI thread only rasterizes changed Canvas layers and hands their pixels to
the engine. Upload, composition and the wait for vertical sync happen on the
engine's own thread, so they no longer take time away from the next frame.
It offers the same interface as ``GpuTexturePreviewSurface``, which remains the
fallback for systems without a usable D3D11 device or engine module.
"""

from __future__ import annotations

from ctypes.wintypes import MSG
import logging
import sys
from time import monotonic
from typing import Hashable, Sequence

from PySide6.QtCore import QEvent, QPoint, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication, QImage, QPainter, QRegion
from PySide6.QtMultimedia import QVideoFrame, QVideoFrameFormat
from PySide6.QtWidgets import QSizePolicy, QWidget
from shiboken6 import isValid

from app.preview.gpu_texture_surface import (
    GpuBackendInfo, GpuPreviewLayer, GpuUploadStats, _video_shader_parameters,
)
from app.utils.performance import timed
from app.video.preview_decoder import MAPPED_YUV420_FORMATS

try:
    from music_motion_preview_engine import PreviewEngine
except (ImportError, OSError):  # Other platforms or an incomplete installation.
    PreviewEngine = None

LOGGER = logging.getLogger(__name__)
_DIRECT_FORMATS = {
    QImage.Format.Format_ARGB32_Premultiplied: False,
    QImage.Format.Format_RGB32: True,
}
_MAX_TEXTURE_KEYS = 512
_OVERLAY_INTERVAL = 1 / 30
_WM_NCHITTEST = 0x0084
_HTTRANSPARENT = -1
_OVERLAY_EVENTS = frozenset({
    QEvent.Type.Paint, QEvent.Type.Move, QEvent.Type.Show, QEvent.Type.Hide,
    QEvent.Type.Resize, QEvent.Type.ChildPolished,
})


def native_preview_available() -> bool:
    """The engine presents into a real Windows window handle."""
    return (
        PreviewEngine is not None and sys.platform == "win32"
        and QGuiApplication.platformName() == "windows"
    )


class _EngineWindow(QWidget):
    """The one native child window the swap chain presents into."""

    def __init__(self, surface: "NativePreviewSurface") -> None:
        super().__init__(surface)
        self._surface = surface
        for attribute in (
            Qt.WidgetAttribute.WA_DontCreateNativeAncestors, Qt.WidgetAttribute.WA_NativeWindow,
            Qt.WidgetAttribute.WA_PaintOnScreen, Qt.WidgetAttribute.WA_OpaquePaintEvent,
            Qt.WidgetAttribute.WA_NoSystemBackground,
        ):
            self.setAttribute(attribute, True)

    def nativeEvent(self, event_type, message):  # type: ignore[override]
        """Let the mouse through to the editor window behind this one.

        Windows picks the target of real mouse input itself, and a disabled
        child window still received it, so nothing drawn above the video could
        be dragged or clicked. Qt then hit-tests its own widgets as usual.
        """
        if MSG.from_address(int(message)).message == _WM_NCHITTEST:
            return True, _HTTRANSPARENT
        return super().nativeEvent(event_type, message)

    def paintEngine(self):  # type: ignore[override]
        return None  # Qt must not paint over the swap chain.

    def paintEvent(self, _event) -> None:  # type: ignore[override]
        self._surface.redraw()

    def event(self, event) -> bool:  # type: ignore[override]
        if event.type() == QEvent.Type.WinIdChange:
            self._surface.window_recreated(int(self.internalWinId() or 0))
        return super().event(event)


class NativePreviewSurface(QWidget):
    """A native child window presented by the Rust engine's render thread."""

    backend_ready = Signal(object)
    backend_failed = Signal(str)
    frame_presented = Signal()
    # The render thread waits for the display itself, so each presentation is
    # a usable playback clock tick.
    paces_playback = True

    def __init__(
        self, parent=None, *, texture_budget_bytes: int = 256 * 1024 * 1024,
    ) -> None:
        super().__init__(parent)
        import ctypes
        from PySide6.QtCore import QWinEventNotifier
        from shiboken6 import VoidPtr

        # The window lives alone inside this ordinary widget: Qt turns every
        # sibling of a native widget into a native window as well, and those
        # neither blend with the video nor hand the mouse to the editor.
        self._view = _EngineWindow(self)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._budget = max(1024 * 1024, int(texture_budget_bytes))
        self._engine = None
        self._ready = False
        self._failure_reported = False
        self._keys: dict[Hashable, int] = {}
        self._next_key = 1
        self._presented = self._presented_scenes = 0
        self._filtered_layers = 0
        self.last_swap_had_new_scene = False
        self.backend_info: GpuBackendInfo | None = None
        self._overlays: dict[QWidget, QImage] = {}
        self._overlay_parts: dict[QWidget, QWidget] = {}
        self._stale_overlays: set[QWidget] = set()
        self._overlay_keys: set[int] = set()
        self._overlay_rendered_at = 0.0
        self._rendering_overlay = False
        self._overlay_timer = QTimer(self)
        self._overlay_timer.setSingleShot(True)
        self._overlay_timer.timeout.connect(self._render_overlays)
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._kernel32.CreateEventW.restype = ctypes.c_void_p
        self._kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        self._event = self._kernel32.CreateEventW(None, False, False, None)
        if not self._event:
            raise OSError(ctypes.get_last_error(), "Could not create the preview event")
        self._notifier = QWinEventNotifier(VoidPtr(self._event), self)
        self._notifier.activated.connect(self._engine_signalled)
        self._notifier.setEnabled(True)

    # -- engine lifetime -------------------------------------------------

    def _pixel_size(self) -> tuple[int, int]:
        ratio = self.devicePixelRatioF()
        return max(1, round(self.width() * ratio)), max(1, round(self.height() * ratio))

    def _ensure_engine(self) -> None:
        if self._engine is None and self._event and not self._failure_reported:
            self._engine = PreviewEngine(
                int(self._view.winId()), *self._pixel_size(), int(self._event), self._budget,
            )

    def _engine_signalled(self) -> None:
        # No parameter for the HANDLE argument: PySide cannot convert it.
        engine = self._engine
        if engine is None:
            return
        state, detail = engine.status()
        if state == "failed":
            self._fail(detail)
            return
        if state == "ready" and not self._ready:
            self._ready = True
            self.backend_info = GpuBackendInfo("Direct3D", "11", renderer=detail)
            self.backend_ready.emit(self.backend_info)
            self._overlay_timer.start(0)
        presented, scenes = engine.presented()
        if presented == self._presented:
            return
        new_scenes = scenes - self._presented_scenes
        self._presented, self._presented_scenes = presented, scenes
        self.last_swap_had_new_scene = new_scenes > 0
        # Two scenes can be shown before a busy GUI thread handles the event.
        for _ in range(max(1, new_scenes)):
            self.frame_presented.emit()

    def _fail(self, message: str) -> None:
        self._ready = False
        if not self._failure_reported:
            self._failure_reported = True
            self.backend_failed.emit(message or "The native preview engine stopped.")

    def release(self) -> None:
        engine, self._engine = self._engine, None
        self._ready = False
        self.set_overlay_widgets(())
        self._keys.clear()
        if engine is not None:
            engine.close()
        if self._event:
            self._notifier.setEnabled(False)
            self._kernel32.CloseHandle(self._event)
            self._event = None

    # -- surface interface -----------------------------------------------

    @property
    def ready(self) -> bool:
        return self._ready

    @property
    def frame_pending(self) -> bool:
        return self._engine is not None and self._engine.frame_pending

    @property
    def upload_stats(self) -> GpuUploadStats:
        if self._engine is None:
            return GpuUploadStats(texture_budget_bytes=self._budget)
        stats = self._engine.stats()
        stats.pop("render_seconds")
        return GpuUploadStats(
            **stats, texture_budget_bytes=self._budget, filtered_layers=self._filtered_layers,
        )

    @property
    def render_seconds(self) -> float:
        """Total time the engine thread spent uploading, drawing and presenting."""
        return self._engine.stats()["render_seconds"] if self._engine is not None else 0.0

    def set_image(self, image: QImage) -> None:
        self.set_layers(image.size(), (GpuPreviewLayer(
            "__flattened_preview__", image,
            QRectF(0.0, 0.0, float(image.width()), float(image.height())),
        ),))

    @timed("preview.native_submit_seconds")
    def set_layers(self, canvas_size: QSize, layers: Sequence[GpuPreviewLayer]) -> None:
        self._ensure_engine()
        if self._engine is None:
            return
        scene = []
        self._filtered_layers = 0
        for layer in layers:
            frame = layer.video_frame
            if frame is not None and frame.isValid():
                key, full_range, matrix = self._put_video(layer, frame)
            elif not layer.image.isNull():
                key, full_range, matrix = self._put_image(layer.key, layer.image), False, 0
            else:
                continue
            color = layer.color_filter
            values = None
            if color is not None and color.active:
                self._filtered_layers += 1
                values = (
                    color.brightness / 100.0, 1.0 + color.contrast / 100.0,
                    0.0 if color.grayscale else max(0.0, min(3.0, color.saturation)),
                )
            scene.append((
                key, layer.target.getRect(), layer.opacity, layer.rotation,
                values, full_range, matrix,
            ))
        self._engine.submit(float(canvas_size.width()), float(canvas_size.height()), scene)
        if len(self._keys) > _MAX_TEXTURE_KEYS:
            # Track-specific keys add up over a long playlist. Identifiers are
            # never reused, so dropped ones simply age out inside the engine.
            used = {entry[0] for entry in scene} | self._overlay_keys
            self._keys = {key: value for key, value in self._keys.items() if value in used}

    def _texture_key(self, key: Hashable) -> int:
        value = self._keys.get(key)
        if value is None:
            value = self._keys[key] = self._next_key
            self._next_key += 1
        return value

    def _put_image(self, name: Hashable, image: QImage) -> int:
        key = self._texture_key(name)
        serial = int(image.cacheKey())
        if not self._engine.touch(key, serial):
            opaque = _DIRECT_FORMATS.get(image.format())
            if opaque is None:
                image = image.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
                opaque = False
            self._engine.put_image(
                key, serial, image.width(), image.height(), image.bytesPerLine(),
                opaque, image.constBits(),
            )
        return key

    def _put_video(self, layer: GpuPreviewLayer, frame: QVideoFrame) -> tuple[int, bool, int]:
        """Hand over mapped planes at full decoded resolution; the GPU scales."""
        key = self._texture_key(layer.key)
        format_name = getattr(frame.pixelFormat(), "name", "")
        planar = format_name in MAPPED_YUV420_FORMATS
        full_range, matrix = _video_shader_parameters(frame) if planar else (0, 0)
        if layer.native_serial > 0 and self._engine.touch(key, layer.native_serial):
            return key, bool(full_range), matrix
        frame = QVideoFrame(frame)
        if not frame.map(QVideoFrame.MapMode.ReadOnly):
            raise RuntimeError("Could not map the video frame for the preview engine.")
        try:
            width, height = frame.width(), frame.height()
            if planar:
                if format_name == "Format_YUV420P":
                    chroma, chroma_stride = self._interleave_chroma(frame, width, height)
                else:
                    chroma, chroma_stride = frame.bits(1), frame.bytesPerLine(1)
                self._engine.put_yuv(
                    key, layer.native_serial, width, height, format_name == "Format_NV21",
                    frame.bits(0), frame.bytesPerLine(0), chroma, chroma_stride,
                )
            else:
                image_format = QVideoFrameFormat.imageFormatFromPixelFormat(frame.pixelFormat())
                if image_format == QImage.Format.Format_Invalid:
                    raise RuntimeError(f"Unsupported mapped video format: {format_name}")
                image = QImage(
                    frame.bits(0), width, height, frame.bytesPerLine(0), image_format,
                ).convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
                self._engine.put_image(
                    key, layer.native_serial, width, height, image.bytesPerLine(),
                    False, image.constBits(),
                )
        finally:
            frame.unmap()
        return key, bool(full_range), matrix

    @staticmethod
    def _interleave_chroma(frame: QVideoFrame, width: int, height: int) -> tuple[memoryview, int]:
        import numpy as np

        columns, rows = (width + 1) // 2, (height + 1) // 2
        result = np.empty((rows, columns, 2), dtype=np.uint8)
        for channel, plane in enumerate((1, 2)):
            stride = frame.bytesPerLine(plane)
            source = np.frombuffer(
                frame.bits(plane), dtype=np.uint8, count=stride * (rows - 1) + columns,
            )
            result[:, :, channel] = np.lib.stride_tricks.as_strided(
                source, shape=(rows, columns), strides=(stride, 1),
            )
        return memoryview(result).cast("B"), columns * 2

    # -- translucent editor overlays --------------------------------------

    def set_overlay_widgets(self, widgets: Sequence[QWidget]) -> None:
        """Draw sibling widgets through the engine, bottom one first.

        A native window hides the Qt siblings above it. The widgets still get
        input from Qt, while the engine blends their picture over the video.
        """
        for watched in self._overlay_parts:
            if isValid(watched):
                watched.removeEventFilter(self)
        self._overlay_parts.clear()
        self._overlays = {
            widget: self._overlays.get(widget) or QImage() for widget in widgets
        }
        self._stale_overlays = set(self._overlays)
        for widget in self._overlays:
            self._watch_overlay(widget)
        if self._overlays:
            self._overlay_timer.start(0)
        else:
            self._overlay_timer.stop()
            self._place_overlays()

    def _watch_overlay(self, owner: QWidget) -> None:
        for part in (owner, *owner.findChildren(QWidget)):
            if part not in self._overlay_parts and not part.isWindow():
                self._overlay_parts[part] = owner
                part.installEventFilter(self)

    def eventFilter(self, watched, event) -> bool:  # type: ignore[override]
        kind = event.type()
        if kind not in _OVERLAY_EVENTS or self._rendering_overlay:
            return False
        owner = self._overlay_parts.get(watched)
        if owner is None:
            return False
        if kind == QEvent.Type.Move:
            if watched is owner:
                self._place_overlays()
            return False
        if kind == QEvent.Type.ChildPolished:
            self._watch_overlay(owner)
        self._stale_overlays.add(owner)
        urgent = watched is owner and kind != QEvent.Type.Paint
        if urgent or not self._overlay_timer.isActive():
            # The playback timeline inside the controls repaints with every
            # frame. Its picture does not need the full frame rate.
            wait = 0.0 if urgent else self._overlay_rendered_at + _OVERLAY_INTERVAL - monotonic()
            self._overlay_timer.start(max(0, round(wait * 1000)))
        return False

    def _render_overlays(self) -> None:
        self._overlay_rendered_at = monotonic()
        stale, self._stale_overlays = self._stale_overlays, set()
        ratio = self.devicePixelRatioF()
        for widget in stale:
            if widget not in self._overlays or not isValid(widget):
                continue
            if widget.isHidden() or widget.size().isEmpty():
                self._overlays[widget] = QImage()
                continue
            image = QImage(
                round(widget.width() * ratio), round(widget.height() * ratio),
                QImage.Format.Format_ARGB32_Premultiplied,
            )
            image.setDevicePixelRatio(ratio)
            image.fill(Qt.GlobalColor.transparent)
            self._rendering_overlay = True
            try:
                painter = QPainter(image)
                widget.render(painter, QPoint(), QRegion(), QWidget.RenderFlag.DrawChildren)
                painter.end()
            finally:
                self._rendering_overlay = False
            self._overlays[widget] = image
        self._place_overlays()

    def _place_overlays(self) -> None:
        if self._engine is None:
            return
        layers = []
        ratio = self.devicePixelRatioF()
        for index, (widget, image) in enumerate(self._overlays.items()):
            if image.isNull() or not isValid(widget):
                continue
            position = widget.mapTo(self.parentWidget(), QPoint()) - self.pos()
            layers.append((
                self._put_image(("__overlay__", index), image),
                (round(position.x() * ratio), round(position.y() * ratio),
                 image.width(), image.height()),
                1.0, 0.0, None, False, 0,
            ))
        self._overlay_keys = {layer[0] for layer in layers}
        self._engine.set_overlays(layers)

    def grab_image(self) -> QImage:
        """Read the composed output back for diagnostics and pixel tests."""
        if self._engine is None:
            return QImage()
        width, height, pixels = self._engine.capture()
        return QImage(pixels, width, height, width * 4, QImage.Format.Format_RGB32).copy()

    # -- Qt events -------------------------------------------------------

    def redraw(self) -> None:
        if self._engine is not None:
            self._engine.redraw()

    def window_recreated(self, window: int) -> None:
        """Moving to the fullscreen window can recreate the native handle."""
        if getattr(self, "_engine", None) is not None:
            self._engine.set_window(window)

    def showEvent(self, event) -> None:  # type: ignore[override]
        super().showEvent(event)
        self._ensure_engine()

    def resizeEvent(self, event) -> None:  # type: ignore[override]
        super().resizeEvent(event)
        self._view.setGeometry(self.rect())
        if self._engine is not None:
            self._engine.resize(*self._pixel_size())

    def event(self, event) -> bool:  # type: ignore[override]
        if event.type() == QEvent.Type.DevicePixelRatioChange and self._engine is not None:
            self._engine.resize(*self._pixel_size())
            self._stale_overlays = set(self._overlays)
            self._overlay_timer.start(0)
        return super().event(event)

    def closeEvent(self, event) -> None:  # type: ignore[override]
        self.release()
        super().closeEvent(event)
