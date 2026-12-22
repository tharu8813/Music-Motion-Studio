"""User-facing names of the canvas element types, shared by every panel."""

from __future__ import annotations

from app.models.source import SourceType
from app.utils.i18n import Translator

SOURCE_TYPE_LABELS: dict[SourceType, tuple[str, str]] = {
    SourceType.IMAGE: ("이미지", "Image"),
    SourceType.VIDEO: ("비디오", "Video"),
    SourceType.TEXT: ("텍스트", "Text"),
    SourceType.SHAPE: ("도형", "Shape"),
    SourceType.PROGRESS_BAR: ("진행 바", "Progress bar"),
    SourceType.TIME: ("시간", "Time"),
    SourceType.ALBUM_COVER: ("앨범 커버", "Album cover"),
    SourceType.LOGO: ("로고", "Logo"),
    SourceType.WATERMARK: ("워터마크", "Watermark"),
    SourceType.BACKGROUND: ("배경", "Background"),
    SourceType.AUDIO_VISUALIZER: ("오디오 비주얼라이저", "Audio visualizer"),
    SourceType.LYRICS: ("자막/가사", "Lyrics / subtitles"),
    SourceType.TRACK_LIST: ("트랙 목록", "Track list"),
    SourceType.NOW_PLAYING: ("현재 재생", "Now playing"),
    SourceType.AUDIO_WAVEFORM: ("오디오 파형", "Audio waveform"),
    SourceType.AUDIO_LEVEL_METER: ("오디오 레벨 미터", "Audio level meter"),
    SourceType.SCREEN_EFFECT: ("화면 효과", "Screen effect"),
    SourceType.PARTICLE_OVERLAY: ("파티클/노이즈", "Particles / noise"),
}


def source_type_label(source_type: SourceType | None, translator: Translator) -> str:
    """Return the localized type name (a generic one for a mixed selection)."""
    korean, english = SOURCE_TYPE_LABELS.get(source_type, ("요소 전용", "Source"))
    return translator.literal(english, korean)
