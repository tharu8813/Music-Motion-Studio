"""Supported media containers and their final audio encoding settings."""

from pathlib import Path


VIDEO_FORMATS = ("mp4", "mov", "mkv")
AUDIO_FORMATS = ("mp3", "m4a", "wav", "flac", "ogg")
SUBTITLE_FORMATS = ("lrc", "srt")
AUDIO_ENCODERS = {
    "mp3": "libmp3lame", "m4a": "aac", "wav": "pcm_s16le",
    "flac": "flac", "ogg": "libvorbis",
}


def is_audio_export(path: str | Path) -> bool:
    return Path(path).suffix.lower().lstrip(".") in AUDIO_FORMATS


def is_subtitle_export(path: str | Path) -> bool:
    return Path(path).suffix.lower().lstrip(".") in SUBTITLE_FORMATS


def audio_encoding_arguments(format_name: str, bitrate: str) -> list[str]:
    arguments = ["-c:a", AUDIO_ENCODERS[format_name]]
    if format_name in {"mp3", "m4a", "ogg"}:
        arguments += ["-b:a", bitrate]
    if format_name == "m4a":
        arguments += ["-movflags", "+faststart"]
    return arguments


# FFmpeg muxer names. The file suffix alone is not the container.
VIDEO_MUXERS = {"mp4": "mp4", "mov": "mov", "mkv": "matroska"}


def video_muxer(path: str | Path) -> str:
    """Return the FFmpeg muxer for a supported video destination."""
    suffix = Path(path).suffix.lower().lstrip(".")
    try:
        return VIDEO_MUXERS[suffix]
    except KeyError as error:
        raise ValueError(f"Unsupported video container: .{suffix}") from error


def video_container_arguments(path: str | Path) -> list[str]:
    """Select the real muxer, then apply container-specific flags.

    MP4 and MOV are both ISO BMFF, so the muxer (`-f`) has to be explicit.
    Guessing from the suffix is not enough: a Matroska file renamed to
    `.mp4` would still be MKV. `+faststart` relocates the MOV/MP4 index and
    does not apply to Matroska.
    """
    muxer = video_muxer(path)
    arguments = ["-f", muxer]
    if muxer in {"mp4", "mov"}:
        arguments += ["-movflags", "+faststart"]
    return arguments
