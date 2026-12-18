//! Optional native reduction of export visualizer FFT magnitudes.
//! The existing NumPy FFT remains authoritative; only the per-frame
//! interpolation and max-reduction of frequency bands moves to Rust.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyModule};

fn interpolated(frequencies: &[f64], magnitudes: &[f64], x: f64) -> f64 {
    // Match NumPy's np.interp endpoint behavior.
    if x <= frequencies[0] {
        return magnitudes[0];
    }
    let last = frequencies.len() - 1;
    if x >= frequencies[last] {
        return magnitudes[last];
    }
    let right = frequencies.partition_point(|frequency| *frequency <= x);
    let left = right - 1;
    let dx = frequencies[right] - frequencies[left];
    if dx == 0.0 {
        return magnitudes[right];
    }
    magnitudes[left] + (magnitudes[right] - magnitudes[left])
        * ((x - frequencies[left]) / dx)
}

/// Reduce float64 FFT magnitudes to float32, clipped per-band levels.
///
/// The first argument contains contiguous, little-endian float64 spectra
/// (rows * columns). Each band has exactly 5 probes, plus actual FFT-bin
/// indices to ensure narrow-frequency peaks are not lost. The output is
/// packed little-endian float32 (rows * band_count).
#[pyfunction]
fn reduce_spectra<'py>(
    py: Python<'py>,
    raw_spectra: &Bound<'py, PyBytes>,
    rows: usize,
    columns: usize,
    frequencies: Vec<f64>,
    probes: Vec<f64>,
    band_bins: Vec<Vec<usize>>,
) -> PyResult<Bound<'py, PyBytes>> {
    let byte_count = rows
        .checked_mul(columns)
        .and_then(|n| n.checked_mul(8))
        .ok_or_else(|| PyValueError::new_err("Spectra dimensions overflow"))?;
    if columns < 2 || frequencies.len() != columns || raw_spectra.as_bytes().len() != byte_count {
        return Err(PyValueError::new_err("Invalid spectra dimensions"));
    }
    if band_bins.is_empty() || probes.len() != band_bins.len() * 5 {
        return Err(PyValueError::new_err("Expected five probes per frequency band"));
    }
    if !frequencies.windows(2).all(|x| x[0].is_finite() && x[1].is_finite() && x[0] < x[1])
        || !probes.iter().all(|x| x.is_finite())
        || band_bins.iter().flatten().any(|&index| index >= columns)
    {
        return Err(PyValueError::new_err("Invalid frequencies, probes, or band indices"));
    }
    let output_bytes = rows
        .checked_mul(band_bins.len())
        .and_then(|n| n.checked_mul(4))
        .ok_or_else(|| PyValueError::new_err("Output dimensions overflow"))?;
    let mut output = Vec::<u8>::with_capacity(output_bytes);
    let row_width = columns * 8;
    for row in raw_spectra.as_bytes().chunks_exact(row_width) {
        // Decode one row at a time, not the entire audio track.
        let magnitudes: Vec<f64> = row
            .chunks_exact(8)
            .map(|bytes| f64::from_le_bytes(bytes.try_into().unwrap()))
            .collect();
        for (band, indices) in band_bins.iter().enumerate() {
            let mut peak = f64::NEG_INFINITY;
            for probe in &probes[(band * 5)..((band + 1) * 5)] {
                let value = interpolated(&frequencies, &magnitudes, *probe);
                if value.is_nan() {
                    peak = f64::NAN;
                    break;
                }
                peak = peak.max(value);
            }
            if !peak.is_nan() {
                for index in indices {
                    peak = peak.max(magnitudes[*index]);
                }
            }
            // NumPy first casts the band result to float32, then clips to 0..2.
            let normalized = (peak as f32).clamp(0.0, 2.0);
            output.extend_from_slice(&normalized.to_le_bytes());
        }
    }
    Ok(PyBytes::new(py, &output))
}


fn checked_pcm_shape(raw: &[u8], fps: usize, sample_rate: usize, points: usize) -> PyResult<(usize, usize)> {
    if raw.len() % 4 != 0 || fps == 0 || sample_rate == 0 || points == 0 || points > 8192 {
        return Err(PyValueError::new_err("Invalid PCM format, frame rate or point count"));
    }
    let sample_count = raw.len() / 4;
    let total = sample_count
        .checked_mul(fps)
        .ok_or_else(|| PyValueError::new_err("Frame count overflow"))?;
    let frames = total
        .checked_add(sample_rate - 1)
        .ok_or_else(|| PyValueError::new_err("Frame count overflow"))?
        / sample_rate;
    let frames = frames.max(1);
    frames
        .checked_mul(points)
        .and_then(|n| n.checked_mul(4))
        .filter(|&n| n <= 512 * 1024 * 1024)
        .ok_or_else(|| PyValueError::new_err("PCM result is too large"))?;
    Ok((sample_count, frames))
}

fn python_round_boundary(frame: usize, sample_rate: usize, fps: usize) -> usize {
    // Python round() uses ties-to-even on nonnegative frame boundaries.
    // Use rational integer arithmetic so 29.97/59.94-like ratios do not drift.
    let numerator = (frame as u128) * (sample_rate as u128);
    let divisor = fps as u128;
    let quotient = numerator / divisor;
    let remainder = numerator % divisor;
    let round_up = remainder * 2 > divisor
        || (remainder * 2 == divisor && quotient % 2 == 1);
    (quotient + u128::from(round_up)).min(usize::MAX as u128) as usize
}

fn pcm_sample(raw: &[u8], index: usize) -> f32 {
    let start = index * 4;
    f32::from_le_bytes(raw[start..start + 4].try_into().unwrap())
}

fn pcm_window(index: usize, sample_rate: usize, fps: usize, count: usize) -> (usize, usize) {
    let start = python_round_boundary(index, sample_rate, fps).min(count);
    let end = python_round_boundary(index + 1, sample_rate, fps).min(count);
    (start, end.max(start))
}

/// Compute per-frame RMS of a little-endian float32 PCM sequence.
/// Returns little-endian float32 values using the same frame boundaries
/// and float32 final precision as the original NumPy implementation.
#[pyfunction]
fn pcm_rms<'py>(
    py: Python<'py>,
    raw_pcm: &Bound<'py, PyBytes>,
    fps: usize,
    sample_rate: usize,
) -> PyResult<Bound<'py, PyBytes>> {
    let raw = raw_pcm.as_bytes();
    let (count, frames) = checked_pcm_shape(raw, fps, sample_rate, 1)?;
    let mut out = Vec::with_capacity(frames * 4);
    for frame in 0..frames {
        let (start, end) = pcm_window(frame, sample_rate, fps, count);
        let rms = if start == end {
            0.0_f32
        } else {
            let mut squares = 0.0_f64;
            for index in start..end {
                let sample = pcm_sample(raw, index);
                squares += (sample * sample) as f64;
            }
            // NumPy's mean and sqrt use float32 for float32 input.
            (squares / (end - start) as f64) as f32
        };
        let rms = rms.sqrt();
        out.extend_from_slice(&rms.to_le_bytes());
    }
    Ok(PyBytes::new(py, &out))
}

/// Interpolate a signed PCM waveform per output frame. The result contains
/// (frames, points) little-endian float32 values, in row-major order.
#[pyfunction]
fn pcm_waveform<'py>(
    py: Python<'py>,
    raw_pcm: &Bound<'py, PyBytes>,
    fps: usize,
    sample_rate: usize,
    points: usize,
) -> PyResult<Bound<'py, PyBytes>> {
    let raw = raw_pcm.as_bytes();
    let (count, frames) = checked_pcm_shape(raw, fps, sample_rate, points)?;
    let mut out = vec![0_u8; frames * points * 4];
    for frame in 0..frames {
        let (start, end) = pcm_window(frame, sample_rate, fps, count);
        let width = end - start;
        if width < 2 {
            continue;
        }
        for point in 0..points {
            let pos = if points == 1 {
                0.0_f64
            } else {
                (point as f64) * ((width - 1) as f64) / ((points - 1) as f64)
            };
            let lower = (pos.floor() as usize).min(width - 1);
            let fraction = pos - lower as f64;
            let value = if lower >= width - 1 {
                pcm_sample(raw, start + width - 1) as f64
            } else {
                let a = pcm_sample(raw, start + lower) as f64;
                let b = pcm_sample(raw, start + lower + 1) as f64;
                a + (b - a) * fraction
            };
            let offset = (frame * points + point) * 4;
            out[offset..offset + 4].copy_from_slice(&(value as f32).to_le_bytes());
        }
    }
    Ok(PyBytes::new(py, &out))
}

/// Pack a contiguous, little-endian QImage::Format_RGB32 byte buffer from
/// B,G,R,X (4 bytes) into FFmpeg bgr24 (3 bytes). No pixel math is changed:
/// only the unused opaque alpha/padding channel is omitted.
///
/// Accept the Python buffer protocol so a PySide6 QImage.constBits() memoryview
/// is read directly without allocating a full 32-bit input copy.
#[pyfunction]
fn pack_bgr24<'py>(
    py: Python<'py>,
    input: &Bound<'py, PyAny>,
    width: usize,
    height: usize,
) -> PyResult<Bound<'py, PyBytes>> {
    use pyo3::buffer::PyBuffer;

    if width == 0 || height == 0 {
        return Err(PyValueError::new_err("Frame dimensions must be positive"));
    }
    let pixels = width
        .checked_mul(height)
        .ok_or_else(|| PyValueError::new_err("Frame dimensions overflow"))?;
    let input_bytes = pixels
        .checked_mul(4)
        .ok_or_else(|| PyValueError::new_err("Input frame byte count overflow"))?;
    let output_bytes = pixels
        .checked_mul(3)
        .ok_or_else(|| PyValueError::new_err("Output frame byte count overflow"))?;
    if output_bytes > 512 * 1024 * 1024 {
        return Err(PyValueError::new_err("Frame is too large"));
    }

    let buffer = PyBuffer::<u8>::get(input)?;
    let source = buffer.as_slice(py).ok_or_else(|| {
        PyValueError::new_err("Expected a contiguous unsigned 8-bit image buffer")
    })?;
    if source.len() != input_bytes {
        return Err(PyValueError::new_err(
            "Expected exactly width * height * 4 tightly packed RGB32 bytes",
        ));
    }
    PyBytes::new_with(py, output_bytes, |output| {
        for (pixel, destination) in source.chunks_exact(4).zip(output.chunks_exact_mut(3)) {
            destination[0] = pixel[0].get();
            destination[1] = pixel[1].get();
            destination[2] = pixel[2].get();
        }
        Ok(())
    })
}

/// Apply resampling, response curve, spatial smoothing and attack/release
/// ballistics to a contiguous (frames, src_cols) float32 sequence.
#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn process_level_sequence<'py>(
    py: Python<'py>,
    input: &Bound<'py, PyAny>,
    frames: usize,
    src_cols: usize,
    dst_cols: usize,
    waveform: bool,
    sensitivity: f32,
    gate: f32,
    minimum: f32,
    maximum: f32,
    curve: f32,
    spatial: f32,
    attack_alpha: f32,
    release_alpha: f32,
    agc_up_alpha: f32,
    agc_down_alpha: f32,
) -> PyResult<Bound<'py, PyBytes>> {
    use pyo3::buffer::PyBuffer;

    if src_cols == 0 || dst_cols == 0 || dst_cols > 8192 {
        return Err(PyValueError::new_err("Invalid visualizer column dimensions"));
    }
    let input_elems = frames
        .checked_mul(src_cols)
        .ok_or_else(|| PyValueError::new_err("Input dimensions overflow"))?;
    let output_elems = frames
        .checked_mul(dst_cols)
        .ok_or_else(|| PyValueError::new_err("Output dimensions overflow"))?;
    let output_bytes = output_elems
        .checked_mul(4)
        .filter(|&n| n <= 512 * 1024 * 1024)
        .ok_or_else(|| PyValueError::new_err("Output sequence is too large"))?;

    let buffer = PyBuffer::<f32>::get(input)?;
    let source = buffer.as_slice(py).ok_or_else(|| {
        PyValueError::new_err("Expected a contiguous float32 level buffer")
    })?;
    if source.len() != input_elems {
        return Err(PyValueError::new_err("Level buffer length does not match shape"));
    }
    if frames == 0 {
        return Ok(PyBytes::new(py, &[]));
    }

    let resample_map: Option<Vec<(usize, usize, f64)>> = if src_cols == dst_cols {
        None
    } else {
        let mut map = Vec::with_capacity(dst_cols);
        for j in 0..dst_cols {
            let pos = if dst_cols == 1 || src_cols == 1 {
                0.0_f64
            } else {
                (j as f64) * ((src_cols - 1) as f64) / ((dst_cols - 1) as f64)
            };
            let lower = (pos.floor() as usize).min(src_cols - 1);
            let upper = (lower + 1).min(src_cols - 1);
            let frac = pos - lower as f64;
            map.push((lower, upper, frac));
        }
        Some(map)
    };

    const SPECTRUM_TILT_FREQ_RATIO: f32 = 4000.0 / 35.0;
    const SPECTRUM_TILT_EXPONENT: f32 = 0.55;
    const SPECTRUM_AGC_MIN_REF: f32 = 0.005;
    const SPECTRUM_AGC_INIT_REF: f32 = 0.12;
    const SPECTRUM_AGC_TARGET_GAIN: f32 = 0.68;
    const SPECTRUM_LOG_COMPRESSION: f32 = 2.0;
    let inv_log = 1.0_f32 / (1.0_f32 + SPECTRUM_LOG_COMPRESSION).ln();
    let range = maximum - minimum;
    let use_spatial = spatial > 0.0 && dst_cols > 2;
    let keep_spatial = 1.0_f32 - spatial;
    let band_tilt: Vec<f32> = if waveform || dst_cols == 1 {
        vec![1.0_f32; dst_cols]
    } else {
        let denom = (dst_cols - 1) as f32;
        (0..dst_cols)
            .map(|j| {
                let t = (j as f32) / denom;
                SPECTRUM_TILT_FREQ_RATIO.powf(SPECTRUM_TILT_EXPONENT * t)
            })
            .collect()
    };

    let mut work = vec![0.0_f32; dst_cols];
    let mut smoothed = if use_spatial {
        vec![0.0_f32; dst_cols]
    } else {
        Vec::new()
    };
    let mut previous = vec![if waveform { 0.0_f32 } else { minimum }; dst_cols];
    let mut agc_ref = SPECTRUM_AGC_INIT_REF;
    let mut agc_initialized = false;

    PyBytes::new_with(py, output_bytes, |output| {
        for frame in 0..frames {
            let row = &source[frame * src_cols..(frame + 1) * src_cols];
            if let Some(ref map) = resample_map {
                for (j, &(lower, upper, frac)) in map.iter().enumerate() {
                    let v = if lower == upper {
                        row[lower].get()
                    } else {
                        let a = row[lower].get() as f64;
                        let b = row[upper].get() as f64;
                        (a + (b - a) * frac) as f32
                    };
                    work[j] = v;
                }
            } else {
                for (j, cell) in row.iter().enumerate() {
                    work[j] = cell.get();
                }
            }

            if waveform {
                for v in work.iter_mut() {
                    let mut val = *v * sensitivity;
                    if val.abs() < gate {
                        val = 0.0;
                    }
                    let sign = if val > 0.0 {
                        1.0_f32
                    } else if val < 0.0 {
                        -1.0_f32
                    } else {
                        0.0_f32
                    };
                    *v = sign * val.abs().clamp(0.0, 1.0).powf(curve) * maximum;
                }
            } else {
                let mut frame_peak = f32::NEG_INFINITY;
                for (j, v) in work.iter_mut().enumerate() {
                    let tilted = *v * band_tilt[j];
                    *v = tilted;
                    if tilted > frame_peak {
                        frame_peak = tilted;
                    }
                }
                if !agc_initialized {
                    agc_initialized = true;
                    agc_ref = if frame_peak > gate {
                        frame_peak.max(SPECTRUM_AGC_MIN_REF)
                    } else {
                        SPECTRUM_AGC_INIT_REF
                    };
                }
                if frame_peak > gate {
                    let target_ref = frame_peak.max(SPECTRUM_AGC_MIN_REF);
                    let agc_alpha = if target_ref > agc_ref {
                        agc_up_alpha
                    } else {
                        agc_down_alpha
                    };
                    agc_ref = agc_ref + (target_ref - agc_ref) * agc_alpha;
                }
                let scale = (sensitivity * SPECTRUM_AGC_TARGET_GAIN) / agc_ref;
                for v in work.iter_mut() {
                    let raw_t = *v;
                    let gated = if (raw_t * sensitivity).abs() < gate {
                        0.0_f32
                    } else {
                        raw_t
                    };
                    let norm = (gated * scale).max(0.0_f32);
                    let mut val = (norm * SPECTRUM_LOG_COMPRESSION).ln_1p() * inv_log;
                    val = val.clamp(0.0, 1.0).powf(curve);
                    *v = minimum + val * range;
                }
            }

            let current: &[f32] = if use_spatial {
                let last = dst_cols - 1;
                for j in 0..dst_cols {
                    let left = work[j.saturating_sub(1)];
                    let mid = work[j];
                    let right = work[(j + 1).min(last)];
                    let neighbour = (left + 2.0_f32 * mid + right) * 0.25_f32;
                    smoothed[j] = mid * keep_spatial + neighbour * spatial;
                }
                &smoothed
            } else {
                &work
            };

            let out_row = &mut output[frame * dst_cols * 4..(frame + 1) * dst_cols * 4];
            for j in 0..dst_cols {
                let val = current[j];
                let prev = previous[j];
                let rising = if waveform {
                    val.abs() > prev.abs()
                } else {
                    val > prev
                };
                let alpha = if rising { attack_alpha } else { release_alpha };
                let next = prev + (val - prev) * alpha;
                previous[j] = next;
                let off = j * 4;
                out_row[off..off + 4].copy_from_slice(&next.to_le_bytes());
            }
        }
        Ok(())
    })
}

/// Apply attack/release ballistics and peak hold/decay to a contiguous
/// (frames, channels) float32 target meter sequence.
#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn process_meter_sequence<'py>(
    py: Python<'py>,
    input: &Bound<'py, PyAny>,
    frames: usize,
    channels: usize,
    minimum: f32,
    attack: f32,
    release: f32,
    hold_frames: i32,
    peak_decay: f32,
) -> PyResult<(Bound<'py, PyBytes>, Bound<'py, PyBytes>)> {
    use pyo3::buffer::PyBuffer;

    if channels == 0 || channels > 64 {
        return Err(PyValueError::new_err("Invalid meter channel count"));
    }
    let total_elems = frames
        .checked_mul(channels)
        .ok_or_else(|| PyValueError::new_err("Meter dimensions overflow"))?;
    let output_bytes = total_elems
        .checked_mul(4)
        .filter(|&n| n <= 512 * 1024 * 1024)
        .ok_or_else(|| PyValueError::new_err("Meter sequence is too large"))?;

    let buffer = PyBuffer::<f32>::get(input)?;
    let source = buffer.as_slice(py).ok_or_else(|| {
        PyValueError::new_err("Expected a contiguous float32 meter buffer")
    })?;
    if source.len() != total_elems {
        return Err(PyValueError::new_err("Meter buffer length does not match shape"));
    }

    let mut levels_bytes = vec![0_u8; output_bytes];
    let mut peaks_bytes = vec![0_u8; output_bytes];
    let mut previous = vec![minimum; channels];
    let mut peak = vec![minimum; channels];
    let mut hold = vec![0_i32; channels];

    for frame in 0..frames {
        let base = frame * channels;
        for c in 0..channels {
            let val = source[base + c].get();
            let prev = previous[c];
            let alpha = if val > prev { attack } else { release };
            let next = prev + (val - prev) * alpha;
            previous[c] = next;

            let raised = next >= peak[c];
            if raised {
                peak[c] = next;
                hold[c] = hold_frames;
            } else {
                hold[c] = (hold[c] - 1).max(0);
            }
            if hold[c] <= 0 {
                peak[c] = next.max(peak[c] - peak_decay);
            }

            let off = (base + c) * 4;
            levels_bytes[off..off + 4].copy_from_slice(&next.to_le_bytes());
            peaks_bytes[off..off + 4].copy_from_slice(&peak[c].to_le_bytes());
        }
    }

    Ok((
        PyBytes::new(py, &levels_bytes),
        PyBytes::new(py, &peaks_bytes),
    ))
}

#[cfg(windows)]
mod windows_audio;

#[pymodule]
fn music_motion_native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(reduce_spectra, m)?)?;
    m.add_function(wrap_pyfunction!(pcm_rms, m)?)?;
    m.add_function(wrap_pyfunction!(pcm_waveform, m)?)?;
    m.add_function(wrap_pyfunction!(pack_bgr24, m)?)?;
    m.add_function(wrap_pyfunction!(process_level_sequence, m)?)?;
    m.add_function(wrap_pyfunction!(process_meter_sequence, m)?)?;
    #[cfg(windows)]
    m.add_function(wrap_pyfunction!(windows_audio::decode_windows_audio, m)?)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::{interpolated, python_round_boundary};

    #[test]
    fn frame_round_uses_python_ties_even() {
        assert_eq!(python_round_boundary(1, 1, 2), 0);
        assert_eq!(python_round_boundary(3, 1, 2), 2);
        assert_eq!(python_round_boundary(5, 1, 2), 2);
        assert_eq!(python_round_boundary(7, 1, 2), 4);
    }

    #[test]
    fn interpolation_and_endpoints() {
        let f = [0.0, 10.0, 20.0];
        let v = [1.0, 3.0, 9.0];
        assert_eq!(interpolated(&f, &v, -1.0), 1.0);
        assert_eq!(interpolated(&f, &v, 0.0), 1.0);
        assert_eq!(interpolated(&f, &v, 5.0), 2.0);
        assert_eq!(interpolated(&f, &v, 15.0), 6.0);
        assert_eq!(interpolated(&f, &v, 30.0), 9.0);
    }
}
