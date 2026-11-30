//! Decode local Windows audio files through a synchronous Media Foundation source reader.
use pyo3::{
    exceptions::{PyInterruptedError, PyRuntimeError, PyValueError},
    prelude::*,
    types::PyBytes,
};
use std::{ffi::c_void, mem::ManuallyDrop, path::PathBuf, ptr};
use windows::core::{s, w, GUID, HRESULT, HSTRING, PCSTR, PCWSTR};
use windows::Win32::Foundation::{FreeLibrary, HMODULE, RPC_E_CHANGED_MODE};
use windows::Win32::Media::MediaFoundation::*;
use windows::Win32::System::Com::StructuredStorage::{
    PropVariantClear, PropVariantToUInt64, PROPVARIANT, PROPVARIANT_0, PROPVARIANT_0_0,
    PROPVARIANT_0_0_0,
};
use windows::Win32::System::Com::{CoInitializeEx, CoUninitialize, COINIT_MULTITHREADED};
use windows::Win32::System::LibraryLoader::{
    GetProcAddress, LoadLibraryExW, LOAD_LIBRARY_SEARCH_SYSTEM32,
};
use windows::Win32::System::Variant::VT_I8;

const AUDIO: u32 = MF_SOURCE_READER_FIRST_AUDIO_STREAM.0 as u32;
const TICKS_PER_SECOND: f64 = 10_000_000.0;

struct SystemDll(HMODULE);

impl SystemDll {
    fn open(name: PCWSTR) -> PyResult<Self> {
        unsafe { LoadLibraryExW(name, None, LOAD_LIBRARY_SEARCH_SYSTEM32) }
            .map(Self)
            .map_err(decode_error)
    }

    fn proc(&self, name: PCSTR) -> PyResult<unsafe extern "system" fn() -> isize> {
        unsafe { GetProcAddress(self.0, name) }
            .ok_or_else(|| PyRuntimeError::new_err("Windows Media Foundation API is unavailable"))
    }
}

impl Drop for SystemDll {
    fn drop(&mut self) {
        let _ = unsafe { FreeLibrary(self.0) };
    }
}

struct MfSession {
    shutdown: unsafe extern "system" fn() -> HRESULT,
    uninitialize_com: bool,
}

impl Drop for MfSession {
    fn drop(&mut self) {
        unsafe {
            let _ = (self.shutdown)();
            if self.uninitialize_com {
                CoUninitialize();
            }
        }
    }
}

fn decode_error(error: windows::core::Error) -> PyErr {
    decode_stage_error("platform", error)
}

fn decode_stage_error(stage: &str, error: windows::core::Error) -> PyErr {
    PyRuntimeError::new_err(format!(
        "Windows audio decoding failed [stage={stage}] [HRESULT=0x{:08X}]: {error}",
        error.code().0 as u32
    ))
}

fn append_pcm16_as_float(output: &mut Vec<u8>, pcm: &[u8]) {
    for sample in pcm.chunks_exact(2) {
        let value = i16::from_le_bytes([sample[0], sample[1]]) as f32 / 32768.0;
        output.extend_from_slice(&value.to_le_bytes());
    }
}

fn check_cancel(cancelled: Option<&Py<PyAny>>) -> PyResult<()> {
    if let Some(callback) = cancelled {
        let cancelled = Python::attach(|py| callback.call0(py)?.extract::<bool>(py))?;
        if cancelled {
            return Err(PyInterruptedError::new_err("Audio decoding was cancelled"));
        }
    }
    Ok(())
}

type AudioData = (u32, u32, Option<u64>, Vec<u8>);

fn decode(
    path: PathBuf,
    start: f64,
    duration: Option<f64>,
    cancelled: Option<&Py<PyAny>>,
    pcm16_only: bool,
    from_origin: bool,
) -> PyResult<AudioData> {
    check_cancel(cancelled)?;
    // Resolve the optional Windows media APIs lazily so the extension also loads on Windows N.
    let platform = SystemDll::open(w!("mfplat.dll"))?;
    let source = SystemDll::open(w!("mfreadwrite.dll"))?;
    let startup: unsafe extern "system" fn(u32, u32) -> HRESULT =
        unsafe { std::mem::transmute(platform.proc(s!("MFStartup"))?) };
    let shutdown: unsafe extern "system" fn() -> HRESULT =
        unsafe { std::mem::transmute(platform.proc(s!("MFShutdown"))?) };
    let create_reader: unsafe extern "system" fn(
        PCWSTR,
        *mut c_void,
        *mut Option<IMFSourceReader>,
    ) -> HRESULT = unsafe { std::mem::transmute(source.proc(s!("MFCreateSourceReaderFromURL"))?) };
    let create_type: unsafe extern "system" fn(*mut Option<IMFMediaType>) -> HRESULT =
        unsafe { std::mem::transmute(platform.proc(s!("MFCreateMediaType"))?) };
    let com = unsafe { CoInitializeEx(None, COINIT_MULTITHREADED) };
    if com != RPC_E_CHANGED_MODE {
        com.ok().map_err(decode_error)?;
    }
    let uninitialize_com = com.is_ok();
    if let Err(error) = unsafe { startup(MF_VERSION, MFSTARTUP_NOSOCKET).ok() } {
        if uninitialize_com {
            unsafe { CoUninitialize() };
        }
        return Err(decode_error(error));
    }
    let _session = MfSession {
        shutdown,
        uninitialize_com,
    };
    unsafe {
        let filename = HSTRING::from(path.as_os_str());
        let mut reader = None;
        create_reader(PCWSTR(filename.as_ptr()), ptr::null_mut(), &mut reader)
            .ok()
            .map_err(|error| decode_stage_error("create-reader", error))?;
        let reader =
            reader.ok_or_else(|| PyRuntimeError::new_err("Missing Windows audio reader"))?;
        reader
            .SetStreamSelection(MF_SOURCE_READER_ALL_STREAMS.0 as u32, false)
            .map_err(decode_error)?;
        reader
            .SetStreamSelection(AUDIO, true)
            .map_err(decode_error)?;
        let mut media_type = None;
        create_type(&mut media_type).ok().map_err(decode_error)?;
        let media_type = media_type
            .ok_or_else(|| PyRuntimeError::new_err("Missing Windows audio media type"))?;
        media_type
            .SetGUID(&MF_MT_MAJOR_TYPE, &MFMediaType_Audio)
            .map_err(decode_error)?;
        media_type
            .SetGUID(&MF_MT_SUBTYPE, &MFAudioFormat_Float)
            .map_err(decode_error)?;
        // Some native decoders reject float output negotiation but accept PCM16.
        // Keep the normal float path; convert PCM16 to the same float32 contract
        // only if the initial negotiation fails.
        if pcm16_only || reader.SetCurrentMediaType(AUDIO, None, &media_type).is_err() {
            media_type
                .SetGUID(&MF_MT_SUBTYPE, &MFAudioFormat_PCM)
                .map_err(|error| decode_stage_error("pcm-type", error))?;
            media_type
                .SetUINT32(&MF_MT_AUDIO_BITS_PER_SAMPLE, 16)
                .map_err(|error| decode_stage_error("pcm-type", error))?;
            reader
                .SetCurrentMediaType(AUDIO, None, &media_type)
                .map_err(|error| decode_stage_error("pcm-negotiation", error))?;
        }
        let initial = current_pcm_format(&reader)?;
        let duration_ticks = reader
            .GetPresentationAttribute(MF_SOURCE_READER_MEDIASOURCE.0 as u32, &MF_PD_DURATION)
            .ok()
            .and_then(|mut value| {
                let ticks = PropVariantToUInt64(&value).ok();
                let _ = PropVariantClear(&mut value);
                ticks
            })
            .filter(|ticks| *ticks != 0);
        let adts = path
            .extension()
            .is_some_and(|ext| ext.eq_ignore_ascii_case("aac"));
        let m4a = path.extension().is_some_and(|ext| ext.eq_ignore_ascii_case("m4a"));
        let initial_frames = duration_ticks.map(|ticks| ticks_to_frames(ticks, initial.rate));
        let (format, pcm) = read_samples(
            &reader,
            initial,
            adts,
            start,
            duration,
            if from_origin {
                // Explicit caller opt-in: discard decoded prefix frames,
                // keeping only the requested PCM. No seek is issued.
                start
            } else {
                seek_preroll_seconds(initial.rate, initial_frames, start, m4a)
            },
            cancelled,
        )?;
        if pcm16_only && !format.pcm16 {
            return Err(PyRuntimeError::new_err(
                "Windows audio did not retain requested PCM16 output [stage=current-type]",
            ));
        }
        let total_frames = duration_ticks
            .map(|ticks| ticks_to_frames(ticks, format.rate))
            .filter(|frames| *frames != 0);
        Ok((format.rate, format.channels, total_frames, pcm))
    }
}

// For short M4A clips, keep one decoder history from the origin regardless
// of the requested window. Longer files keep the existing bounded seek policy.
const M4A_ORIGIN_LIMIT_SECONDS: f64 = 8.0;

fn seek_preroll_seconds(rate: u32, total_frames: Option<u64>, start: f64, m4a: bool) -> f64 {
    let end = total_frames.filter(|frames| *frames != 0)
        .map(|frames| frames as f64 / f64::from(rate));
    if m4a && end.is_some_and(|end| end <= M4A_ORIGIN_LIMIT_SECONDS && start <= end) {
        // read_samples skips SetCurrentPosition when start <= preroll.
        // This bounds the discarded prefix to eight seconds of audio,
        // without retaining the prefix PCM in the output buffer.
        return M4A_ORIGIN_LIMIT_SECONDS;
    }
    if end.is_some_and(|end| start <= end && end - start <= 0.25) {
        2.0
    } else {
        0.5
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct PcmFormat {
    rate: u32,
    channels: u32,
    pcm16: bool,
}

fn ticks_to_frames(ticks: u64, rate: u32) -> u64 {
    (ticks as f64 * f64::from(rate) / TICKS_PER_SECOND).round() as u64
}

fn current_pcm_format(reader: &IMFSourceReader) -> PyResult<PcmFormat> {
    unsafe {
        let current = reader
            .GetCurrentMediaType(AUDIO)
            .map_err(|error| decode_stage_error("current-type", error))?;
        let subtype = current
            .GetGUID(&MF_MT_SUBTYPE)
            .map_err(|error| decode_stage_error("current-type", error))?;
        let pcm16 = subtype == MFAudioFormat_PCM
            && current.GetUINT32(&MF_MT_AUDIO_BITS_PER_SAMPLE).ok() == Some(16);
        if subtype != MFAudioFormat_Float && !pcm16 {
            return Err(PyRuntimeError::new_err(
                "Windows audio decoding failed [stage=current-type]: unsupported PCM output",
            ));
        }
        let rate = current
            .GetUINT32(&MF_MT_AUDIO_SAMPLES_PER_SECOND)
            .map_err(decode_error)?;
        let channels = current
            .GetUINT32(&MF_MT_AUDIO_NUM_CHANNELS)
            .map_err(decode_error)?;
        if rate == 0 || !(1..=2).contains(&channels) {
            return Err(PyRuntimeError::new_err(
                "Windows audio decoding requires mono or stereo",
            ));
        }
        Ok(PcmFormat { rate, channels, pcm16 })
    }
}

fn can_accept_pcm_format(current: PcmFormat, observed: PcmFormat, locked: bool) -> bool {
    !locked || current == observed
}

fn accept_pcm_format(current: PcmFormat, observed: PcmFormat, locked: bool) -> PyResult<PcmFormat> {
    if !can_accept_pcm_format(current, observed, locked) {
        return Err(PyRuntimeError::new_err(
            "Windows audio format changed during decoding [stage=type-changed]",
        ));
    }
    Ok(observed)
}

fn frame_window(rate: u32, start: f64, duration: Option<f64>) -> (i64, i64) {
    let first = (start * f64::from(rate)).round() as i64;
    let stop = duration.map_or(i64::MAX, |seconds| {
        ((start + seconds) * f64::from(rate)).round() as i64
    });
    (first, stop)
}

// The returned PCM has no per-frame timestamps. Never silently compress
// an in-window timestamp hole into a shorter, misaligned sample sequence.
// Empty samples, preroll and already-consumed overlap carry no new frames.
fn pcm_window_intersection(
    next: i64,
    stop: i64,
    buffer_start: i64,
    buffer_stop: i64,
) -> Result<Option<(i64, i64)>, &'static str> {
    if next >= stop || buffer_start >= buffer_stop || buffer_stop <= next {
        return Ok(None);
    }
    if buffer_start > next {
        return Err("Windows audio timestamp gap [stage=pcm-continuity]");
    }
    let to = stop.min(buffer_stop);
    Ok(Some((next, to)))
}

fn read_samples(
    reader: &IMFSourceReader,
    mut format: PcmFormat,
    adts: bool,
    start: f64,
    duration: Option<f64>,
    preroll: f64,
    cancelled: Option<&Py<PyAny>>,
) -> PyResult<(PcmFormat, Vec<u8>)> {
    let metadata_only = duration == Some(0.0);
    let (first, mut stop) = frame_window(format.rate, start, duration);
    if !metadata_only && !adts && start > preroll {
        // Begin before the requested sample to allow decoder preroll.
        let position = PROPVARIANT {
            Anonymous: PROPVARIANT_0 {
                Anonymous: ManuallyDrop::new(PROPVARIANT_0_0 {
                    vt: VT_I8,
                    Anonymous: PROPVARIANT_0_0_0 {
                        hVal: ((start - preroll) * TICKS_PER_SECOND).round() as i64,
                    },
                    ..Default::default()
                }),
            },
        };
        let seek = unsafe { reader.SetCurrentPosition(&GUID::zeroed(), &position) };
        check_cancel(cancelled)?;
        seek.map_err(|error| decode_stage_error("seek", error))?;
    }
    let mut output = Vec::new();
    let mut next = first;
    let mut decoded_until = 0;
    let mut locked = false;
    let mut startup_reads = 0;
    // The advertised type may be provisional until the first decoded sample.
    // Metadata queries also read a bounded number of samples to report the
    // effective format rather than a speculative sample rate.
    while !locked || next < stop {
        check_cancel(cancelled)?;
        if !locked {
            startup_reads += 1;
            if startup_reads > 64 {
                return Err(PyRuntimeError::new_err(
                    "Windows audio did not establish a PCM format [stage=initial-format]",
                ));
            }
        }
        let (mut flags, mut timestamp, mut sample) = (0, 0, None);
        unsafe {
            reader.ReadSample(
                AUDIO,
                0,
                None,
                Some(&mut flags),
                Some(&mut timestamp),
                Some(&mut sample),
            )
        }
        .map_err(|error| decode_stage_error("read-sample", error))?;
        if flags & MF_SOURCE_READERF_ERROR.0 as u32 != 0 {
            return Err(PyRuntimeError::new_err(
                "Windows audio decoder reported a stream error [stage=stream-error]",
            ));
        }
        if !locked || flags & MF_SOURCE_READERF_CURRENTMEDIATYPECHANGED.0 as u32 != 0 {
            let observed = current_pcm_format(reader)?;
            let updated = accept_pcm_format(format, observed, locked)?;
            if updated != format {
                format = updated;
                (next, stop) = frame_window(format.rate, start, duration);
            }
        }
        if let Some(sample) = sample {
            let buffer = unsafe { sample.ConvertToContiguousBuffer() }.map_err(decode_error)?;
            let (mut pointer, mut size) = (ptr::null_mut(), 0);
            unsafe { buffer.Lock(&mut pointer, None, Some(&mut size)) }.map_err(decode_error)?;
            let size = size as usize;
            let frame_size = format.channels as usize * if format.pcm16 { 2 } else { size_of::<f32>() };
            if size % frame_size != 0 || (size != 0 && pointer.is_null()) {
                let _ = unsafe { buffer.Unlock() };
                return Err(PyRuntimeError::new_err("Invalid Windows PCM buffer"));
            }
            if size != 0 {
                locked = true;
            }
            if metadata_only && locked {
                unsafe { buffer.Unlock() }.map_err(decode_error)?;
                break;
            }
            // ADTS seeks are approximate and their timestamps can accumulate
            // rounding error. Read from the beginning and count decoded frames.
            let buffer_start = if adts {
                decoded_until
            } else {
                (timestamp as f64 * f64::from(format.rate) / TICKS_PER_SECOND).round() as i64
            };
            let buffer_stop = buffer_start.saturating_add((size / frame_size) as i64);
            decoded_until = buffer_stop;
            match pcm_window_intersection(next, stop, buffer_start, buffer_stop) {
                Ok(Some((from, to))) => {
                    let offset = (from - buffer_start) as usize * frame_size;
                    let length = (to - from) as usize * frame_size;
                    let bytes = unsafe { std::slice::from_raw_parts(pointer.add(offset), length) };
                    if format.pcm16 {
                        append_pcm16_as_float(&mut output, bytes);
                    } else {
                        output.extend_from_slice(bytes);
                    }
                    next = to;
                }
                Ok(None) => {}
                Err(message) => {
                    unsafe { buffer.Unlock() }.map_err(decode_error)?;
                    check_cancel(cancelled)?;
                    return Err(PyRuntimeError::new_err(message));
                }
            }
            unsafe { buffer.Unlock() }.map_err(decode_error)?;
        }
        if flags & MF_SOURCE_READERF_ENDOFSTREAM.0 as u32 != 0 {
            break;
        }
    }
    if !locked && metadata_only {
        return Err(PyRuntimeError::new_err(
            "Windows audio returned no PCM format [stage=initial-format]",
        ));
    }
    Ok((format, output))
}

#[pyfunction]
#[pyo3(signature = (path, start=0.0, duration=None, cancelled=None, *, pcm16_only=false, from_origin=false))]
pub(super) fn decode_windows_audio<'py>(
    py: Python<'py>,
    path: PathBuf,
    start: f64,
    duration: Option<f64>,
    cancelled: Option<Py<PyAny>>,
    pcm16_only: bool,
    from_origin: bool,
) -> PyResult<(u32, u32, Option<u64>, Bound<'py, PyBytes>)> {
    if !path.is_absolute()
        || !path.is_file()
        || !start.is_finite()
        || start < 0.0
        || duration.is_some_and(|value| !value.is_finite() || value < 0.0)
    {
        return Err(PyValueError::new_err(
            "Invalid local audio file or decode window",
        ));
    }
    let (rate, channels, frames, pcm) =
        py.detach(|| decode(path, start, duration, cancelled.as_ref(), pcm16_only, from_origin))?;
    Ok((rate, channels, frames, PyBytes::new(py, &pcm)))
}

#[cfg(test)]
mod tests {
    use super::{
        accept_pcm_format, append_pcm16_as_float, can_accept_pcm_format, frame_window,
        pcm_window_intersection, seek_preroll_seconds, ticks_to_frames, PcmFormat,
    };

    #[test]
    fn pcm_window_intersection_preserves_contiguous_requested_frames() {
        assert_eq!(pcm_window_intersection(100, 200, 0, 100), Ok(None));
        assert_eq!(pcm_window_intersection(100, 200, 0, 150), Ok(Some((100, 150))));
        assert_eq!(pcm_window_intersection(150, 200, 120, 180), Ok(Some((150, 180))));
        assert_eq!(pcm_window_intersection(180, 200, 180, 240), Ok(Some((180, 200))));
        assert_eq!(pcm_window_intersection(200, 200, 220, 240), Ok(None));
        assert_eq!(pcm_window_intersection(0, 100, -1024, 50), Ok(Some((0, 50))));
        assert_eq!(pcm_window_intersection(100, 200, 150, 150), Ok(None));
    }

    #[test]
    fn pcm_window_intersection_rejects_missing_requested_frames() {
        for (next, stop, first, last) in [
            (0, 100, 1, 100),
            (100, 200, 101, 150),
            (150, 200, 180, 250),
            (150, 200, 200, 250),
        ] {
            assert_eq!(
                pcm_window_intersection(next, stop, first, last),
                Err("Windows audio timestamp gap [stage=pcm-continuity]")
            );
        }
    }

    #[test]
    fn initial_format_can_change_but_decoded_format_is_locked() {
        let initial = PcmFormat { rate: 48_000, channels: 2, pcm16: false };
        let actual = PcmFormat { rate: 24_000, channels: 1, pcm16: false };
        assert_eq!(accept_pcm_format(initial, actual, false).unwrap(), actual);
        assert_eq!(accept_pcm_format(actual, actual, true).unwrap(), actual);
        assert_eq!(frame_window(actual.rate, 1024.0 / 24_000.0, Some(3072.0 / 24_000.0)),
                   (1024, 4096));
        assert_eq!(ticks_to_frames(20_000_000, actual.rate), 48_000);
        assert!(!can_accept_pcm_format(actual, initial, true));
        assert!(can_accept_pcm_format(actual, actual, true));
    }

    #[test]
    fn pcm16_fallback_preserves_interleaved_samples_and_scale() {
        let samples = [i16::MIN, i16::MAX, 0, -16384, 16384];
        let bytes: Vec<u8> = samples.into_iter().flat_map(i16::to_le_bytes).collect();
        let mut output = Vec::new();
        append_pcm16_as_float(&mut output, &bytes);
        let values: Vec<f32> = output
            .chunks_exact(4)
            .map(|chunk| f32::from_le_bytes(chunk.try_into().unwrap()))
            .collect();
        assert_eq!(values, vec![-1.0, 32767.0 / 32768.0, 0.0, -0.5, 0.5]);
    }

    #[test]
    fn only_near_end_seeks_get_longer_preroll() {
        assert_eq!(seek_preroll_seconds(44_100, Some(88_200), 1.99, false), 2.0);
        assert_eq!(seek_preroll_seconds(44_100, Some(441_000), 9.8, false), 2.0);
        assert_eq!(seek_preroll_seconds(44_100, Some(441_000), 9.0, false), 0.5);
        assert_eq!(seek_preroll_seconds(44_100, Some(88_200), 0.0, false), 0.5);
        assert_eq!(seek_preroll_seconds(44_100, None, 1.99, false), 0.5);
        assert_eq!(seek_preroll_seconds(44_100, Some(88_200), 3.0, false), 0.5);
    }

    #[test]
    fn short_m4a_tail_avoids_tiny_positive_seek() {
        let end = 64_512.0 / 32_000.0;
        for first in [64_312.0, 64_412.0] {
            let start = first / 32_000.0;
            assert!(start > 2.0 && start < end);
            assert!(start <= seek_preroll_seconds(32_000, Some(64_512), start, true));
            assert_eq!(seek_preroll_seconds(32_000, Some(64_512), start, false), 2.0);
        }
        assert_eq!(seek_preroll_seconds(32_000, Some(88_000), 2.6, true), 8.0);
        assert_eq!(seek_preroll_seconds(32_000, Some(320_000), 9.9, true), 2.0);
        assert_eq!(seek_preroll_seconds(32_000, Some(64_512), 1.0, true), 8.0);
        assert_eq!(seek_preroll_seconds(32_000, None, 2.01, true), 0.5);
    }

    #[test]
    fn bounded_m4a_origin_history_uses_known_short_duration_only() {
        for rate in [32_000, 44_100, 48_000] {
            let six_seconds = u64::from(rate) * 6;
            for start in [0.0, 0.75, 2.99, 4.99, 5.99, 6.0] {
                assert_eq!(seek_preroll_seconds(rate, Some(six_seconds), start, true), 8.0);
            }
            let limit = u64::from(rate) * 8;
            assert_eq!(seek_preroll_seconds(rate, Some(limit), 7.99, true), 8.0);
            assert_eq!(seek_preroll_seconds(rate, Some(limit + 1), 7.99, true), 2.0);
            assert_eq!(seek_preroll_seconds(rate, Some(limit + 1), 4.0, true), 0.5);
            assert_eq!(seek_preroll_seconds(rate, Some(limit), 8.1, true), 0.5);
            assert_eq!(seek_preroll_seconds(rate, Some(limit), 7.99, false), 2.0);
            assert_eq!(seek_preroll_seconds(rate, Some(limit), 4.0, false), 0.5);
            assert_eq!(seek_preroll_seconds(rate, None, 4.0, true), 0.5);
            assert_eq!(seek_preroll_seconds(rate, Some(0), 4.0, true), 0.5);
        }
    }
}
