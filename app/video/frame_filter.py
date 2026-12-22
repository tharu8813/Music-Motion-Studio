"""Bounded, worker-safe filtering for live video element previews."""

from __future__ import annotations

from app.utils.performance import timed

from dataclasses import dataclass
from functools import lru_cache
import logging
from math import ceil

import numpy as np
from PySide6.QtCore import QObject, QRunnable, QSize, Qt, Signal, Slot
from PySide6.QtGui import QImage
from PySide6.QtMultimedia import QVideoFrame

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class VideoFrameFilterSettings:
    """Preview-only filter values and the useful display resolution."""

    width: int
    height: int
    brightness: float = 0.0
    contrast: float = 0.0
    saturation: float = 1.0
    grayscale: bool = False
    blur: float = 0.0


class VideoFrameFilterSignals(QObject):
    """Return a worker result to its GUI-owned SourceItem."""

    finished = Signal(object, QImage, QImage)


class VideoFrameFilterTask(QRunnable):
    """Convert, scale and filter one immutable frame outside the GUI thread."""

    def __init__(
        self,
        frame: QImage | QVideoFrame,
        settings: VideoFrameFilterSettings,
        generation: object,
        signals: VideoFrameFilterSignals,
    ) -> None:
        super().__init__()
        self.frame = QImage(frame) if isinstance(frame, QImage) else QVideoFrame(frame)
        self.settings = settings
        self.generation = generation
        self.signals = signals
        self.setAutoDelete(True)

    @Slot()
    def run(self) -> None:
        image = QImage()
        try:
            image = self.frame if isinstance(self.frame, QImage) else video_frame_to_image(self.frame)
            filtered = filter_video_frame(image, self.settings)
        except Exception as error:  # noqa: BLE001 - a bad frame must not kill Preview
            _log_filter_failure(error, image, self.settings)
            filtered = QImage()
        try:
            self.signals.finished.emit(self.generation, filtered, image)
        except RuntimeError:
            # The owning Canvas may have closed after this bounded task began.
            pass


_LOGGED_FAILURES: set[tuple[str, str]] = set()
_MAX_LOGGED_FAILURES = 32


@timed("video.to_image_seconds")
def video_frame_to_image(frame: QVideoFrame) -> QImage:
    return frame.toImage()


def _log_filter_failure(
    error: Exception, image: QImage, settings: VideoFrameFilterSettings,
) -> None:
    """Log each distinct failure once; the same one repeats on every frame."""
    signature = (type(error).__name__, str(error))
    if signature in _LOGGED_FAILURES or len(_LOGGED_FAILURES) >= _MAX_LOGGED_FAILURES:
        return
    _LOGGED_FAILURES.add(signature)
    LOGGER.warning(
        "Preview video filter failed; showing an empty frame instead "
        "(input %dx%d format=%s, settings=%s)",
        image.width(), image.height(), image.format().name, settings,
        exc_info=error,
    )


@timed("video.cpu_filter_seconds")
def video_filter_target(width: int, height: int) -> tuple[int, int]:
    """The preview filter's bounded display request (not the image aspect)."""
    return max(8, min(1920, int(width))), max(8, min(1080, int(height)))


def video_filter_extent(media_width: int, media_height: int,
                        width: int, height: int) -> tuple[int, int]:
    """Keep the media aspect, just as QImage.scaled(KeepAspectRatio) does."""
    target_w, target_h = video_filter_target(width, height)
    extent = QSize(media_width, media_height).scaled(
        target_w, target_h, Qt.AspectRatioMode.KeepAspectRatio,
    )
    return extent.width(), extent.height()


def filter_video_frame(
    image: QImage, settings: VideoFrameFilterSettings,
) -> QImage:
    """Return a preview RGBA frame within the useful display resolution."""
    if image.isNull():
        return QImage()
    target_width, target_height = video_filter_target(settings.width, settings.height)
    neutral = (
        settings.brightness == 0.0 and settings.contrast == 0.0
        and settings.saturation == 1.0 and not settings.grayscale
        and settings.blur == 0.0
    )
    # The compositor already scales a video into its destination rectangle.
    # Keep native pixels when a clean frame is smaller than that rectangle.
    scaled = image
    if not neutral or image.width() > target_width or image.height() > target_height:
        scaled = _scale_video_image(image, target_width, target_height)
    return apply_color_filters(
        scaled,
        brightness=settings.brightness,
        contrast=settings.contrast,
        saturation=settings.saturation,
        grayscale=settings.grayscale,
        blur=settings.blur,
    )


@timed("video.cpu_scale_seconds")
def _scale_video_image(image: QImage, width: int, height: int) -> QImage:
    return image.scaled(
        width, height,
        Qt.AspectRatioMode.KeepAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    )


@lru_cache(maxsize=128)
def _brightness_contrast_lut(brightness: float, contrast: float) -> np.ndarray:
    """Memoize the 256-byte affine color transform used on every video frame.

    The filter settings are stable for many consecutive decoder frames. Cache
    only this tiny, immutable lookup table, never the large frame buffers.
    """
    levels = np.arange(256, dtype=np.float32)
    levels = (levels - 128.0) * (1.0 + float(contrast) / 100.0) + 128.0 + float(brightness) * 2.55
    table = np.clip(levels, 0.0, 255.0).astype(np.uint8)
    table.flags.writeable = False
    return table


# Limit float scratch arrays to roughly 256 Ki pixels per tile. A single
# unusually wide row is the minimum unit; normal preview widths fit easily.
_COLOR_TILE_PIXELS = 256 * 1024


def _adjust_rgb_tiles(pixels: np.ndarray, brightness: float, contrast: float,
                      saturation: float, grayscale: bool) -> None:
    """Apply the original float32 color math in bounded row tiles.

    All operations are per pixel, so splitting rows cannot introduce seams.
    Keep alpha untouched, preserve the arithmetic order and clip only at the
    end, as before. No frame buffers are retained between calls or workers.
    """
    rows = max(1, _COLOR_TILE_PIXELS // max(1, pixels.shape[1]))
    contrast_factor = 1.0 + float(contrast) / 100.0
    brightness_offset = float(brightness) * 2.55
    effective_saturation = 0.0 if grayscale else max(0.0, min(3.0, saturation))
    for first in range(0, pixels.shape[0], rows):
        target = pixels[first:first + rows, :, :3]
        rgb = target.astype(np.float32)
        rgb -= 128.0
        rgb *= contrast_factor
        rgb += 128.0
        rgb += brightness_offset
        if effective_saturation != 1.0:
            luminance = (
                rgb[:, :, 0:1] * 0.2126
                + rgb[:, :, 1:2] * 0.7152
                + rgb[:, :, 2:3] * 0.0722
            )
            rgb -= luminance
            rgb *= effective_saturation
            np.add(luminance, rgb, out=rgb)
        np.clip(rgb, 0.0, 255.0, out=rgb)
        target[:] = rgb


def _hue_rotation_matrix(degrees: float) -> np.ndarray:
    """3x3 RGB hue-rotation matrix preserving perceived luminance."""
    rad = np.deg2rad(float(degrees))
    c = float(np.cos(rad))
    s = float(np.sin(rad))
    return np.array([
        [0.213 + c * 0.787 - s * 0.213, 0.715 - c * 0.715 - s * 0.715, 0.072 - c * 0.072 + s * 0.928],
        [0.213 - c * 0.213 + s * 0.143, 0.715 + c * 0.285 + s * 0.140, 0.072 - c * 0.072 - s * 0.283],
        [0.213 - c * 0.213 - s * 0.787, 0.715 - c * 0.715 + s * 0.715, 0.072 + c * 0.928 + s * 0.072],
    ], dtype=np.float32)


@timed("video.cpu_color_blur_seconds")
def apply_color_filters(
    image: QImage,
    *,
    brightness: float = 0.0,
    contrast: float = 0.0,
    saturation: float = 1.0,
    hue_shift: float = 0.0,
    grayscale: bool = False,
    blur: float = 0.0,
) -> QImage:
    """Return an RGBA8888 copy of *image* with vectorized brightness, contrast,
    saturation, hue shift, and box-blur applied. Shared by the live-video
    preview and the static image/background element filters so both look identical."""
    result = image.convertToFormat(QImage.Format.Format_RGBA8888)
    has_hue = abs(float(hue_shift)) > 1e-4
    if (
        brightness == 0.0
        and contrast == 0.0
        and saturation == 1.0
        and not has_hue
        and not grayscale
        and blur <= 0.0
    ):
        return result

    if (brightness != 0.0 or contrast != 0.0) and saturation == 1.0 and not grayscale and not has_hue:
        # Per-channel only: the same float math on 256 levels, then one lookup per
        # channel -- identical bytes, about three times faster than per pixel.
        table = _brightness_contrast_lut(float(brightness), float(contrast))
        pixels = _rgb_pixels(result)
        for channel in range(3):
            pixels[:, :, channel] = table[pixels[:, :, channel]]
    elif brightness != 0.0 or contrast != 0.0 or saturation != 1.0 or grayscale:
        _adjust_rgb_tiles(_rgb_pixels(result), brightness, contrast, saturation, grayscale)

    if has_hue:
        pixels = _rgb_pixels(result)
        mat = _hue_rotation_matrix(hue_shift)
        rgb = pixels[:, :, :3].astype(np.float32)
        rotated = np.einsum("hwc,dc->hwd", rgb, mat)
        np.clip(rotated, 0.0, 255.0, out=rotated)
        pixels[:, :, :3] = rotated.astype(np.uint8)

    radius = box_blur_radius(blur)
    if radius:
        result = _blurred_image(result, radius)
    return result


def box_blur_radius(blur: float) -> int:
    """Shared UI blur amount to integer kernel radius."""
    return max(0, min(40, int(ceil(blur))))


# A box blur only reproduces low frequencies, so it is computed on a bounded
# working resolution and scaled back.  Blurring a 4K frame directly costs well
# over a second; this keeps it near 20 ms with no visible difference.
_BLUR_WORKING_EDGE = 540


def _rgb_pixels(image: QImage) -> np.ndarray:
    """Return a writable ``(h, w, 4)`` uint8 view of an RGBA8888 image."""
    width, height = image.width(), image.height()
    stride = image.bytesPerLine()
    raw = np.frombuffer(image.bits(), dtype=np.uint8, count=image.sizeInBytes())
    return raw.reshape(height, stride)[:, : width * 4].reshape(height, width, 4)


def box_blur_work_layout(width: int, height: int, radius: int) -> tuple[int, int, int]:
    """Qt working extent and radius; mirrored by native blur_work_layout."""
    factor = max(width, height) / _BLUR_WORKING_EDGE
    if factor <= 1:
        return width, height, radius
    return (max(1, round(width / factor)), max(1, round(height / factor)),
            max(1, round(radius / factor)))


def _blurred_image(image: QImage, radius: int) -> QImage:
    """Box-blur ``image`` on a downscaled copy, then restore its resolution."""
    width, height = image.width(), image.height()
    work_w, work_h, work_radius = box_blur_work_layout(width, height, radius)
    resized = (work_w, work_h) != (width, height)
    work = image.scaled(
        work_w, work_h, Qt.AspectRatioMode.IgnoreAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    ) if resized else image
    pixels = _rgb_pixels(work)
    rgb = pixels[:, :, :3].astype(np.float32)
    rgb = _box_blur(_box_blur(rgb, work_radius, axis=1), work_radius, axis=0)
    pixels[:, :, :3] = np.clip(rgb, 0.0, 255.0).astype(np.uint8)
    if resized:
        return work.scaled(
            width, height, Qt.AspectRatioMode.IgnoreAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
    return work


def _box_blur(values: np.ndarray, radius: int, axis: int) -> np.ndarray:
    """Apply one O(n) edge-padded box-blur pass along an image axis.

    The summed axis is moved to the front and accumulated one contiguous line
    at a time: the same float32 additions in the same order as ``np.cumsum``
    over an edge-padded copy, but vectorized and without that copy.
    """
    if radius <= 0:
        return values
    moved = np.ascontiguousarray(np.moveaxis(values, axis, 0), dtype=np.float32)
    length = moved.shape[0]
    lines = moved.reshape(length, -1)
    kernel = radius * 2 + 1
    cumulative = np.empty((length + kernel, lines.shape[1]), dtype=np.float32)
    cumulative[0] = 0
    last = length - 1
    add = np.add
    for index in range(length + 2 * radius):
        add(cumulative[index], lines[min(max(index - radius, 0), last)],
            out=cumulative[index + 1])
    # The window start is never read again, so its lines hold the result.
    blurred = cumulative[:length]
    for index in range(length):
        np.subtract(cumulative[index + kernel], blurred[index], out=blurred[index])
    blurred /= kernel
    return np.moveaxis(blurred.reshape(moved.shape), 0, axis)
