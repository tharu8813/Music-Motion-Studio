//! Python bindings. All methods are called from the Qt GUI thread.

use std::sync::{mpsc, Arc};
use std::time::Duration;

use pyo3::buffer::PyBuffer;
use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict};

use crate::state::{Kind, Layer, Plane, Scene, Shape, Shared, Status};

type LayerTuple = (u64, (f64, f64, f64, f64), f32, f64, Option<(f32, f32, f32)>, bool, i32);

const MAX_DIMENSION: u32 = 16384;

#[pyclass(unsendable)]
pub struct PreviewEngine {
    shared: Arc<Shared>,
    thread: Option<std::thread::JoinHandle<()>>,
}

fn bytes_of(buffer: &PyBuffer<u8>) -> PyResult<&[u8]> {
    if !buffer.is_c_contiguous() {
        return Err(PyValueError::new_err("Preview pixels must be contiguous"));
    }
    if buffer.len_bytes() == 0 {
        return Ok(&[]);
    }
    // The export pins the memory and the GIL is held for the whole copy.
    Ok(unsafe { std::slice::from_raw_parts(buffer.buf_ptr() as *const u8, buffer.len_bytes()) })
}

fn shape(width: u32, height: u32, kind: Kind) -> PyResult<Shape> {
    if width == 0 || height == 0 || width > MAX_DIMENSION || height > MAX_DIMENSION {
        return Err(PyValueError::new_err(format!("Unsupported preview texture size {width}x{height}")));
    }
    Ok(Shape { width, height, kind })
}

fn parse(layers: Vec<LayerTuple>) -> Vec<Layer> {
    layers.into_iter().map(
        |(texture, (x, y, w, h), opacity, rotation, filter, full_range, matrix)| Layer {
            texture, target: [x, y, w, h], opacity, rotation,
            filter: filter.map(|(brightness, contrast, saturation)| [brightness, contrast, saturation]),
            full_range, matrix,
        },
    ).collect()
}

#[pymethods]
impl PreviewEngine {
    /// `window` 0 renders off screen only. `event` is an auto-reset Win32 event
    /// that is set after start-up, every presented frame and any failure.
    #[new]
    fn new(window: isize, width: u32, height: u32, event: isize, budget_bytes: u64) -> PyResult<Self> {
        let shared = Arc::new(Shared::new(window, (width, height), budget_bytes));
        let worker = shared.clone();
        let thread = std::thread::Builder::new()
            .name("preview-engine".into())
            .spawn(move || crate::gpu::run(worker, event))
            .map_err(|error| PyRuntimeError::new_err(error.to_string()))?;
        Ok(Self { shared, thread: Some(thread) })
    }

    /// Mark a texture revision as used; False means its pixels must be put.
    fn touch(&self, key: u64, serial: i64) -> bool {
        self.shared.lock().touch(key, serial)
    }

    #[allow(clippy::too_many_arguments)]
    fn put_image(
        &self, key: u64, serial: i64, width: u32, height: u32, stride: usize,
        opaque: bool, pixels: PyBuffer<u8>,
    ) -> PyResult<()> {
        let shape = shape(width, height, if opaque { Kind::Opaque } else { Kind::Premultiplied })?;
        let plane = Plane {
            data: bytes_of(&pixels)?, stride, row_bytes: width as usize * 4, rows: height as usize,
        };
        self.put(key, serial, shape, &[plane])
    }

    #[allow(clippy::too_many_arguments)]
    fn put_yuv(
        &self, key: u64, serial: i64, width: u32, height: u32, swap_uv: bool,
        luma: PyBuffer<u8>, luma_stride: usize, chroma: PyBuffer<u8>, chroma_stride: usize,
    ) -> PyResult<()> {
        let shape = shape(width, height, Kind::Yuv { swap_uv })?;
        let (chroma_width, chroma_height) = shape.chroma();
        self.put(key, serial, shape, &[
            Plane {
                data: bytes_of(&luma)?, stride: luma_stride,
                row_bytes: width as usize, rows: height as usize,
            },
            Plane {
                data: bytes_of(&chroma)?, stride: chroma_stride,
                row_bytes: chroma_width as usize * 2, rows: chroma_height as usize,
            },
        ])
    }

    fn submit(&self, width: f64, height: f64, layers: Vec<LayerTuple>) {
        self.shared.lock().submit(Scene { canvas: (width, height), layers: parse(layers) });
        self.shared.wake.notify_one();
    }

    /// Replace the editor overlays above the canvas (output pixel coordinates).
    fn set_overlays(&self, layers: Vec<LayerTuple>) {
        let mut state = self.shared.lock();
        state.overlays = parse(layers);
        state.redraw = true;
        self.shared.wake.notify_one();
    }

    #[getter]
    fn frame_pending(&self) -> bool {
        self.shared.lock().scene.is_some()
    }

    fn resize(&self, width: u32, height: u32) {
        let mut state = self.shared.lock();
        if state.size != (width, height) {
            state.size = (width, height);
            state.redraw = true;
            self.shared.wake.notify_one();
        }
    }

    fn set_window(&self, window: isize) {
        let mut state = self.shared.lock();
        if state.window != window {
            state.window = window;
            state.window_changed = true;
            state.redraw = true;
            self.shared.wake.notify_one();
        }
    }

    fn redraw(&self) {
        self.shared.lock().redraw = true;
        self.shared.wake.notify_one();
    }

    /// "starting", "ready" or "failed", with the adapter name or error text.
    fn status(&self) -> (&'static str, String) {
        let state = self.shared.lock();
        match state.status {
            Status::Starting => ("starting", String::new()),
            Status::Ready => ("ready", state.adapter.clone()),
            Status::Failed => ("failed", state.error.clone()),
        }
    }

    /// (presented frames, presented new scenes), cheap enough for every frame.
    fn presented(&self) -> (u64, u64) {
        let state = self.shared.lock();
        (state.stats.presented, state.stats.presented_scenes)
    }

    fn stats<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let (stats, cached) = { let state = self.shared.lock(); (state.stats.clone(), state.cached_textures()) };
        let result = PyDict::new(py);
        for (name, value) in [
            ("submitted_frames", stats.submitted), ("presented_frames", stats.presented),
            ("presented_scene_frames", stats.presented_scenes),
            ("dropped_pending_frames", stats.dropped), ("texture_uploads", stats.uploads),
            ("texture_allocations", stats.allocations), ("texture_reuses", stats.reuses),
            ("content_reuses", stats.content_reuses), ("uploaded_bytes", stats.uploaded_bytes),
            ("texture_evictions", stats.evictions), ("cached_textures", cached as u64),
            ("allocated_bytes", stats.allocated_bytes), ("peak_allocated_bytes", stats.peak_bytes),
        ] {
            result.set_item(name, value)?;
        }
        result.set_item("render_seconds", stats.render_seconds)?;
        Ok(result)
    }

    /// Render the newest scene off screen: (width, height, BGRA bytes).
    fn capture<'py>(&self, py: Python<'py>) -> PyResult<(u32, u32, Bound<'py, PyBytes>)> {
        let (sender, receiver) = mpsc::channel();
        {
            let mut state = self.shared.lock();
            if state.status == Status::Failed || state.closing {
                return Err(PyRuntimeError::new_err("The preview engine is not running"));
            }
            state.captures.push(sender);
        }
        self.shared.wake.notify_one();
        let (width, height, pixels) = py
            .detach(move || receiver.recv_timeout(Duration::from_secs(5)))
            .map_err(|error| PyRuntimeError::new_err(format!("Preview capture failed: {error}")))?
            .map_err(PyRuntimeError::new_err)?;
        Ok((width, height, PyBytes::new(py, &pixels)))
    }

    /// Stop the render thread and release every GPU resource.
    fn close(&mut self, py: Python<'_>) {
        let Some(thread) = self.thread.take() else { return };
        self.shared.lock().closing = true;
        self.shared.wake.notify_one();
        py.detach(|| crate::gpu::join(thread));
    }
}

impl PreviewEngine {
    fn put(&self, key: u64, serial: i64, shape: Shape, planes: &[Plane]) -> PyResult<()> {
        if !planes.iter().all(Plane::is_valid) {
            return Err(PyValueError::new_err("Preview pixel buffer is smaller than its geometry"));
        }
        self.shared.lock().put(key, serial, shape, planes);
        Ok(())
    }
}

impl Drop for PreviewEngine {
    fn drop(&mut self) {
        if let Some(thread) = self.thread.take() {
            self.shared.lock().closing = true;
            self.shared.wake.notify_one();
            crate::gpu::join(thread);
        }
    }
}
