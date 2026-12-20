"""Non-destructive, sample-aligned playlist renditions. Original files remain metadata sources."""
from concurrent.futures import CancelledError
from hashlib import sha256
from pathlib import Path
import os
import subprocess
from tempfile import TemporaryDirectory
from urllib.request import urlopen

RATE = 44100
HQ_NAME = "UVR-MDX-NET-Inst_HQ_3.onnx"
HQ_URL = "https://github.com/TRvlvr/model_repo/releases/download/all_public_uvr_models/" + HQ_NAME
HQ_SHA = "317554b07fe1ea5279a77f2b1520a41ea4b93432560c4ffd08792c30fddf9adc"


def audio_dir():
    return Path(os.environ.get("LOCALAPPDATA", Path.home() / ".local/share")) / "MusicMotionStudio" / "MR"


def _check(cancel):
    if cancel.is_set():
        raise CancelledError()


def _hq_model(folder, temp, cancel, progress):
    path = folder / HQ_NAME
    if path.is_file() and sha256(path.read_bytes()).hexdigest() == HQ_SHA:
        return path
    staged = temp / HQ_NAME
    digest = sha256()
    with urlopen(HQ_URL, timeout=30) as source, staged.open("wb") as output:
        while chunk := source.read(256 * 1024):
            _check(cancel)
            output.write(chunk)
            digest.update(chunk)
            if output.tell() > 66759214:
                raise ValueError("Unexpected model size")
            progress(int(10 * output.tell() / 66759214))
    if digest.hexdigest() != HQ_SHA:
        raise ValueError("UVR model verification failed")
    staged.replace(path)
    return path


def _ffmpeg(exe, args, cancel, temp):
    with (temp / "ffmpeg.log").open("w+b") as log:
        with subprocess.Popen([str(exe), "-nostdin", "-hide_banner", "-v", "error", *map(str, args)],
                              stdout=subprocess.DEVNULL, stderr=log,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as proc:
            while proc.poll() is None:
                if cancel.wait(.1):
                    proc.kill()
                    raise CancelledError()
            if proc.returncode:
                log.seek(0)
                raise RuntimeError(log.read().decode("utf8", "replace")[-800:])


def _predict(session, mix, hq):
    import numpy as np
    import librosa

    # UVR Inst HQ 3: stereo real/imag, 3072 bins, 256 frames, hop 1024.
    n = 6144 if hq else 4096
    spec = librosa.stft(mix.T, n_fft=n, hop_length=1024)
    if hq:
        x = np.stack((spec.real, spec.imag), axis=1).reshape(1, 4, -1, 256)[:, :, :-1].copy()
        x[:, :, :3] = 0
        y = session.run(None, {"input": x})[0][0]
        spec[:, :-1] = (y[::2] + 1j * y[1::2]) * 1.022
        spec[:, -1] = 0
    else:
        magnitude = np.abs(spec)
        vocals = session.run(None, {"magnitude": magnitude[None]})[0][0]
        spec *= np.clip(1 - vocals / np.maximum(magnitude, 1e-8), 0, 1)
    return librosa.istft(spec, hop_length=1024, length=len(mix)).T


def _separate(source, output, model, folder, temp, cancel, progress):
    import numpy as np
    import onnxruntime as ort
    import soundfile as sf
    from app.automix.analysis.beat_this_onnx import model_path
    from app.automix.analysis.vocals import ONNX_MODEL_NAME

    hq = model == "hq3"
    path = _hq_model(folder, temp, cancel, progress) if hq else model_path(ONNX_MODEL_NAME)
    options = ort.SessionOptions()
    options.intra_op_num_threads = min(6, os.cpu_count() or 2)
    session = ort.InferenceSession(str(path), options, providers=["CPUExecutionProvider"])
    # Discard edges and crossfade adjacent predictions without shifting the song.
    window, margin, fade = 255 * 1024, 16 * 1024, 8192
    step = window - 2 * margin - fade
    ramp = np.linspace(0, 1, fade, dtype=np.float32)[:, None]
    tail = None
    with sf.SoundFile(source) as audio, sf.SoundFile(output, "w", RATE, 2, subtype="FLOAT") as out:
        for start in range(0, len(audio), step):
            _check(cancel)
            audio.seek(max(0, start - margin))
            pad = max(0, margin - start)
            mix = np.zeros((window, 2), dtype=np.float32)
            audio.read(out=mix[pad:], fill_value=0)
            block = _predict(session, mix, hq)[margin:-margin]
            if tail is not None:
                block[:fade] = block[:fade] * ramp + tail * (1 - ramp)
            tail = block[step:].copy()
            out.write(block[:min(step, len(audio) - start)])
            progress(10 + int(80 * min(1, (start + step) / len(audio))))


def prepare_audio(track, model, pitch, exe, cancel, progress, folder=None):
    """Return a complete FLAC path, or an empty override for original audio."""
    if model == "original" and pitch == 0:
        return ""
    if model not in ("original", "umx", "hq3") or not -12 <= pitch <= 12:
        raise ValueError("Invalid audio settings")
    import soundfile as sf

    original = Path(track.file_path).resolve()
    stat = original.stat()
    folder = folder or audio_dir()
    folder.mkdir(parents=True, exist_ok=True)
    key = sha256(repr((str(original), stat.st_size, stat.st_mtime_ns, model, pitch, 1)).encode()).hexdigest()
    result = folder / (key + ".flac")
    if result.is_file():
        return str(result)
    if not exe:
        raise RuntimeError("FFmpeg 실행 파일이 필요합니다. FFmpeg is required.")
    # Changing just the key must never run separation twice or stack pitch shifts.
    separate = model != "original" and not pitch
    if model != "original" and pitch:
        if track.mr_model == model and not track.pitch_semitones and Path(track.processed_audio_path).is_file():
            original = Path(track.processed_audio_path)
        else:
            original = Path(prepare_audio(track, model, 0, exe, cancel, lambda n: progress(n * 9 // 10), folder))
    _check(cancel)
    with TemporaryDirectory(dir=folder) as work:
        temp = Path(work)
        decoded, separated, staged = temp / "pcm.wav", temp / "mr.wav", temp / "out.flac"
        _ffmpeg(exe, ["-i", original, "-map", "0:a:0", "-ar", RATE, "-ac", 2,
                      "-c:a", "pcm_f32le", decoded], cancel, temp)
        frames = sf.info(decoded).frames
        if not frames:
            raise ValueError("Empty audio")
        if separate:
            _separate(decoded, separated, model, folder, temp, cancel, progress)
        progress(92)
        filters = []
        if pitch:
            ratio = 2 ** (pitch / 12)
            filters.extend(["apad=pad_dur=0.5", f"rubberband=pitch={ratio:.10f}"])
        filters.extend([f"apad=whole_len={frames}", f"atrim=end_sample={frames}"])
        _ffmpeg(exe, ["-i", separated if separate else decoded,
                      "-af", ",".join(filters), "-c:a", "flac", "-sample_fmt", "s32", staged], cancel, temp)
        _check(cancel)
        if sf.info(staged).frames != frames:
            raise RuntimeError("Audio duration mismatch")
        staged.replace(result)
    return str(result)
