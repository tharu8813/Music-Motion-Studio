"""Non-destructive, sample-aligned playlist renditions. Original files remain metadata sources."""
from concurrent.futures import CancelledError
from hashlib import sha256
import logging
from pathlib import Path
import os
import queue
import subprocess
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread
from urllib.request import urlopen

LOGGER = logging.getLogger(__name__)

RATE = 44100
HQ_NAME = "UVR-MDX-NET-Inst_HQ_3.onnx"
HQ_URL = "https://github.com/TRvlvr/model_repo/releases/download/all_public_uvr_models/" + HQ_NAME
HQ_SHA = "317554b07fe1ea5279a77f2b1520a41ea4b93432560c4ffd08792c30fddf9adc"

_GPU_PROVIDERS = ("CUDAExecutionProvider", "DmlExecutionProvider")
_SESSION_LOCK = Lock()
_SESSION_CACHE: dict[tuple[str, tuple[str, ...]], object] = {}
_VERIFIED_MODELS: set[tuple[str, int, int]] = set()


def audio_dir():
    return Path(os.environ.get("LOCALAPPDATA", Path.home() / ".local/share")) / "MusicMotionStudio" / "MR"


def available_gpu_providers() -> tuple[str, ...]:
    """Return installed ONNX Runtime GPU providers in priority order."""
    try:
        import onnxruntime as ort
    except Exception:
        return ()
    available = set(ort.get_available_providers())
    return tuple(provider for provider in _GPU_PROVIDERS if provider in available)


def provider_display_label(provider: str, korean: bool) -> str:
    if provider == "CUDAExecutionProvider":
        return "GPU 가속 (CUDA)" if korean else "GPU (CUDA)"
    if provider == "DmlExecutionProvider":
        return "GPU 가속 (DirectML)" if korean else "GPU (DirectML)"
    return "CPU 모드" if korean else "CPU"


def preferred_device_label(korean: bool) -> tuple[str, bool]:
    providers = available_gpu_providers()
    if providers:
        return provider_display_label(providers[0], korean), True
    return provider_display_label("CPUExecutionProvider", korean), False


def _preferred_providers(ort) -> tuple[str, ...]:
    available = set(ort.get_available_providers())
    for provider in _GPU_PROVIDERS:
        if provider in available:
            return (provider, "CPUExecutionProvider")
    return ("CPUExecutionProvider",)


def _cpu_intra_op_threads() -> int:
    count = os.cpu_count() or 2
    if count >= 8:
        return min(14, max(6, (count * 3) // 4))
    return max(1, count)


def _load_session(path: Path, *, force_cpu: bool = False):
    import onnxruntime as ort

    providers = ("CPUExecutionProvider",) if force_cpu else _preferred_providers(ort)
    key = (str(path), providers)
    with _SESSION_LOCK:
        cached = _SESSION_CACHE.get(key)
        if cached is not None:
            return cached
        options = ort.SessionOptions()
        options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        options.intra_op_num_threads = _cpu_intra_op_threads()
        if "DmlExecutionProvider" in providers:
            options.enable_mem_pattern = False
            options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        try:
            session = ort.InferenceSession(str(path), options, providers=list(providers))
        except Exception as exc:
            if force_cpu or providers == ("CPUExecutionProvider",):
                raise
            LOGGER.warning("ONNX GPU provider %s failed (%s); falling back to CPU.", providers[0], exc)
            cpu_key = (str(path), ("CPUExecutionProvider",))
            cached_cpu = _SESSION_CACHE.get(cpu_key)
            if cached_cpu is not None:
                return cached_cpu
            cpu_options = ort.SessionOptions()
            cpu_options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            cpu_options.intra_op_num_threads = _cpu_intra_op_threads()
            session = ort.InferenceSession(str(path), cpu_options, providers=["CPUExecutionProvider"])
            _SESSION_CACHE[cpu_key] = session
            return session
        _SESSION_CACHE[key] = session
        return session


def _check(cancel):
    if cancel.is_set():
        raise CancelledError()


def _emit_status(status, payload: dict) -> None:
    if status is not None:
        status(payload)


def _hq_model(folder, temp, cancel, progress, status=None):
    path = folder / HQ_NAME
    if path.is_file():
        stat = path.stat()
        fingerprint = (str(path.resolve()), stat.st_size, stat.st_mtime_ns)
        if fingerprint in _VERIFIED_MODELS:
            return path
        if sha256(path.read_bytes()).hexdigest() == HQ_SHA:
            _VERIFIED_MODELS.add(fingerprint)
            return path
    staged = temp / HQ_NAME
    digest = sha256()
    total = 66759214
    _emit_status(status, {"stage": "downloading", "downloaded": 0, "total": total})
    with urlopen(HQ_URL, timeout=30) as source, staged.open("wb") as output:
        while chunk := source.read(256 * 1024):
            _check(cancel)
            output.write(chunk)
            digest.update(chunk)
            downloaded = output.tell()
            if downloaded > total:
                raise ValueError("Unexpected model size")
            progress(int(10 * downloaded / total))
            _emit_status(status, {"stage": "downloading", "downloaded": downloaded, "total": total})
    if digest.hexdigest() != HQ_SHA:
        raise ValueError("UVR model verification failed")
    staged.replace(path)
    stat = path.stat()
    _VERIFIED_MODELS.add((str(path.resolve()), stat.st_size, stat.st_mtime_ns))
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


def _prepare_chunk(mix, hq):
    import numpy as np
    import librosa

    # UVR Inst HQ 3: stereo real/imag, 3072 bins, 256 frames, hop 1024.
    n = 6144 if hq else 4096
    spec = librosa.stft(mix.T, n_fft=n, hop_length=1024)
    if hq:
        x = np.stack((spec.real, spec.imag), axis=1).reshape(1, 4, -1, 256)[:, :, :-1].copy()
        x[:, :, :3] = 0
        return spec, x
    magnitude = np.abs(spec)
    return spec, magnitude[None]


def _run_chunk(session, model_input, hq):
    if hq:
        return session.run(None, {"input": model_input})[0][0]
    return session.run(None, {"magnitude": model_input})[0][0]


def _reconstruct_chunk(spec, raw_output, hq, length):
    import numpy as np
    import librosa

    if hq:
        spec[:, :-1] = (raw_output[::2] + 1j * raw_output[1::2]) * 1.022
        spec[:, -1] = 0
    else:
        magnitude = np.abs(spec)
        spec *= np.clip(1 - raw_output / np.maximum(magnitude, 1e-8), 0, 1)
    return librosa.istft(spec, hop_length=1024, length=length).T


def _predict(session, mix, hq):
    spec, model_input = _prepare_chunk(mix, hq)
    raw_output = _run_chunk(session, model_input, hq)
    return _reconstruct_chunk(spec, raw_output, hq, len(mix))


def _queue_put(q: queue.Queue, item, stop: Event, cancel: Event) -> bool:
    while not (stop.is_set() or cancel.is_set()):
        try:
            q.put(item, timeout=0.05)
            return True
        except queue.Full:
            continue
    return False


def _queue_get(q: queue.Queue, stop: Event, cancel: Event):
    while not (stop.is_set() or cancel.is_set()):
        try:
            return True, q.get(timeout=0.05)
        except queue.Empty:
            continue
    return False, None


def _separate(source, output, model, folder, temp, cancel, progress, status=None):
    import math
    import numpy as np
    import soundfile as sf
    from app.automix.analysis.beat_this_onnx import model_path
    from app.automix.analysis.vocals import ONNX_MODEL_NAME

    hq = model == "hq3"
    path = _hq_model(folder, temp, cancel, progress, status=status) if hq else model_path(ONNX_MODEL_NAME)
    _emit_status(status, {"stage": "loading_model"})
    session = _load_session(path)
    active_providers = session.get_providers()
    active_provider = next((p for p in _GPU_PROVIDERS if p in active_providers), "CPUExecutionProvider")
    using_gpu = active_provider in _GPU_PROVIDERS
    # Discard edges and crossfade adjacent predictions without shifting the song.
    window, margin, fade = 255 * 1024, 16 * 1024, 8192
    step = window - 2 * margin - fade
    ramp = np.linspace(0, 1, fade, dtype=np.float32)[:, None]

    total_frames = sf.info(source).frames
    total_chunks = max(1, math.ceil(total_frames / step))
    _emit_status(status, {
        "stage": "separating", "chunk": 0, "chunks": total_chunks, "provider": active_provider,
    })

    # 3-stage bounded pipeline:
    # Stage 1 (CPU thread): read PCM + STFT -> in_q
    # Stage 2 (main thread): ONNX GPU/CPU inference -> out_q
    # Stage 3 (CPU thread): ISTFT + crossfade + write PCM
    in_q: queue.Queue = queue.Queue(maxsize=2)
    out_q: queue.Queue = queue.Queue(maxsize=2)
    stop = Event()
    errors: list[BaseException] = []
    err_lock = Lock()

    def record_error(exc: BaseException) -> None:
        with err_lock:
            errors.append(exc)
        stop.set()

    def prefetch_worker() -> None:
        mix = np.empty((window, 2), dtype=np.float32)
        try:
            with sf.SoundFile(source) as audio:
                for chunk_index, start in enumerate(range(0, len(audio), step), 1):
                    if stop.is_set() or cancel.is_set():
                        return
                    audio.seek(max(0, start - margin))
                    pad = max(0, margin - start)
                    if pad:
                        mix[:pad].fill(0)
                    audio.read(out=mix[pad:], fill_value=0)
                    spec, model_input = _prepare_chunk(mix, hq)
                    if not _queue_put(in_q, (chunk_index, start, spec, model_input), stop, cancel):
                        return
            _queue_put(in_q, None, stop, cancel)
        except BaseException as exc:
            record_error(exc)

    def postprocess_worker() -> None:
        tail = None
        try:
            with sf.SoundFile(output, "w", RATE, 2, subtype="FLOAT") as out:
                while True:
                    ok, item = _queue_get(out_q, stop, cancel)
                    if not ok or item is None:
                        return
                    chunk_index, start, spec, raw_output, provider_name = item
                    block = _reconstruct_chunk(spec, raw_output, hq, window)[margin:-margin]
                    if tail is not None:
                        block[:fade] = block[:fade] * ramp + tail * (1 - ramp)
                    tail = block[step:].copy()
                    out.write(block[:min(step, total_frames - start)])
                    progress(10 + int(80 * min(1, (start + step) / max(1, total_frames))))
                    _emit_status(status, {
                        "stage": "separating", "chunk": chunk_index, "chunks": total_chunks,
                        "provider": provider_name,
                    })
        except BaseException as exc:
            record_error(exc)

    t_in = Thread(target=prefetch_worker, name="mr-stft-prefetch", daemon=True)
    t_out = Thread(target=postprocess_worker, name="mr-istft-write", daemon=True)
    t_in.start()
    t_out.start()
    try:
        while True:
            _check(cancel)
            ok, item = _queue_get(in_q, stop, cancel)
            if not ok or item is None:
                break
            chunk_index, start, spec, model_input = item
            try:
                raw_output = _run_chunk(session, model_input, hq)
            except Exception as exc:
                if not using_gpu:
                    raise
                LOGGER.warning("ONNX GPU inference failed (%s); falling back to CPU.", exc)
                session = _load_session(path, force_cpu=True)
                active_provider = "CPUExecutionProvider"
                using_gpu = False
                raw_output = _run_chunk(session, model_input, hq)
            if not _queue_put(out_q, (chunk_index, start, spec, raw_output, active_provider), stop, cancel):
                break
        if not (stop.is_set() or cancel.is_set()):
            _queue_put(out_q, None, stop, cancel)
        t_in.join()
        t_out.join()
    except BaseException as exc:
        record_error(exc)
        t_in.join()
        t_out.join()
        raise
    finally:
        stop.set()
        for q in (in_q, out_q):
            while True:
                try:
                    q.get_nowait()
                except queue.Empty:
                    break
        t_in.join(timeout=2.0)
        t_out.join(timeout=2.0)

    _check(cancel)
    if errors:
        raise errors[0]


def prepare_audio(track, model, pitch, exe, cancel, progress, folder=None, status=None):
    """Return a complete FLAC path, or an empty override for original audio."""
    if model == "original" and pitch == 0:
        _emit_status(status, {"stage": "original"})
        progress(100)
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
        _emit_status(status, {"stage": "cached"})
        progress(100)
        return str(result)
    if not exe:
        raise RuntimeError("FFmpeg 실행 파일이 필요합니다. FFmpeg is required.")
    # Changing just the key must never run separation twice or stack pitch shifts.
    separate = model != "original" and not pitch
    if model != "original" and pitch:
        if track.mr_model == model and not track.pitch_semitones and Path(track.processed_audio_path).is_file():
            original = Path(track.processed_audio_path)
        else:
            original = Path(prepare_audio(
                track, model, 0, exe, cancel, lambda n: progress(n * 9 // 10), folder, status=status,
            ))
    _check(cancel)
    with TemporaryDirectory(dir=folder) as work:
        temp = Path(work)
        decoded, separated, staged = temp / "pcm.wav", temp / "mr.wav", temp / "out.flac"
        _emit_status(status, {"stage": "decoding"})
        _ffmpeg(exe, ["-i", original, "-map", "0:a:0", "-ar", RATE, "-ac", 2,
                      "-c:a", "pcm_f32le", decoded], cancel, temp)
        frames = sf.info(decoded).frames
        if not frames:
            raise ValueError("Empty audio")
        if separate:
            _separate(decoded, separated, model, folder, temp, cancel, progress, status=status)
        progress(92)
        _emit_status(status, {"stage": "encoding", "pitch": pitch})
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
    progress(100)
    return str(result)
