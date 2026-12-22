//! State shared by the GUI thread (producer) and the render thread (consumer).

use std::collections::HashMap;
use std::sync::{mpsc, Arc, Condvar, Mutex, MutexGuard};

/// Frames an unused texture survives, so brief scene changes do not re-upload.
const RETENTION_FRAMES: u64 = 90;
/// Images up to this size are compared with their predecessor before upload.
const COMPARE_LIMIT: usize = 1024 * 1024;
const POOLED_BUFFERS: usize = 8;

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Kind {
    Premultiplied,
    Opaque,
    /// Y plane followed by an interleaved half-size chroma plane.
    Yuv { swap_uv: bool },
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub struct Shape {
    pub width: u32,
    pub height: u32,
    pub kind: Kind,
}

impl Shape {
    pub fn chroma(&self) -> (u32, u32) {
        (self.width.div_ceil(2), self.height.div_ceil(2))
    }
    pub fn bytes(&self) -> usize {
        let luma = self.width as usize * self.height as usize;
        match self.kind {
            Kind::Yuv { .. } => {
                let (w, h) = self.chroma();
                luma + w as usize * h as usize * 2
            }
            _ => luma * 4,
        }
    }
}

pub struct Upload {
    pub shape: Shape,
    pub data: Arc<Vec<u8>>,
}

#[derive(Clone, Debug)]
pub struct Layer {
    pub texture: u64,
    /// x, y, width, height in canvas pixels.
    pub target: [f64; 4],
    pub opacity: f32,
    pub rotation: f64,
    /// Brightness offset, contrast gain, saturation; None leaves pixels as is.
    pub filter: Option<[f32; 3]>,
    pub full_range: bool,
    pub matrix: i32,
}

#[derive(Clone, Default)]
pub struct Scene {
    pub canvas: (f64, f64),
    pub layers: Vec<Layer>,
}

struct Resident {
    serial: i64,
    shape: Shape,
    last_used: u64,
    copy: Option<Arc<Vec<u8>>>,
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub enum Status {
    Starting,
    Ready,
    Failed,
}

#[derive(Default, Clone)]
pub struct Stats {
    pub submitted: u64,
    pub presented: u64,
    pub presented_scenes: u64,
    pub dropped: u64,
    pub uploads: u64,
    pub allocations: u64,
    pub reuses: u64,
    pub content_reuses: u64,
    pub uploaded_bytes: u64,
    pub evictions: u64,
    pub allocated_bytes: u64,
    pub peak_bytes: u64,
    pub render_seconds: f64,
}

pub type Capture = Result<(u32, u32, Vec<u8>), String>;

pub struct State {
    pub scene: Option<Scene>,
    /// Editor overlays drawn above the canvas, placed in output pixels.
    pub overlays: Vec<Layer>,
    pub uploads: HashMap<u64, Upload>,
    pub retired: Vec<u64>,
    pub size: (u32, u32),
    pub window: isize,
    pub window_changed: bool,
    pub redraw: bool,
    pub closing: bool,
    pub captures: Vec<mpsc::Sender<Capture>>,
    pub status: Status,
    pub error: String,
    pub adapter: String,
    pub stats: Stats,
    residents: HashMap<u64, Resident>,
    pool: Vec<Vec<u8>>,
    budget: u64,
}

pub struct Shared {
    state: Mutex<State>,
    pub wake: Condvar,
}

impl Shared {
    pub fn new(window: isize, size: (u32, u32), budget: u64) -> Self {
        Self {
            state: Mutex::new(State {
                scene: None,
                overlays: Vec::new(),
                uploads: HashMap::new(),
                retired: Vec::new(),
                size,
                window,
                window_changed: false,
                redraw: false,
                closing: false,
                captures: Vec::new(),
                status: Status::Starting,
                error: String::new(),
                adapter: String::new(),
                stats: Stats::default(),
                residents: HashMap::new(),
                pool: Vec::new(),
                budget,
            }),
            wake: Condvar::new(),
        }
    }

    pub fn lock(&self) -> MutexGuard<'_, State> {
        self.state.lock().unwrap_or_else(|poisoned| poisoned.into_inner())
    }
}

/// A borrowed plane of `rows` rows; `row_bytes` of every `stride` are pixels.
pub struct Plane<'a> {
    pub data: &'a [u8],
    pub stride: usize,
    pub row_bytes: usize,
    pub rows: usize,
}

impl Plane<'_> {
    pub fn is_valid(&self) -> bool {
        self.row_bytes > 0
            && self.rows > 0
            && self.stride >= self.row_bytes
            && (self.rows - 1)
                .checked_mul(self.stride)
                .and_then(|n| n.checked_add(self.row_bytes))
                .is_some_and(|needed| self.data.len() >= needed)
    }

    fn append_to(&self, output: &mut Vec<u8>) {
        if self.stride == self.row_bytes {
            output.extend_from_slice(&self.data[..self.row_bytes * self.rows]);
            return;
        }
        for row in 0..self.rows {
            let start = row * self.stride;
            output.extend_from_slice(&self.data[start..start + self.row_bytes]);
        }
    }
}

fn same_pixels(copy: &[u8], planes: &[Plane]) -> bool {
    let mut offset = 0;
    planes.iter().all(|plane| {
        (0..plane.rows).all(|row| {
            let source = &plane.data[row * plane.stride..][..plane.row_bytes];
            let stored = &copy[offset..offset + plane.row_bytes];
            offset += plane.row_bytes;
            source == stored
        })
    })
}

impl State {
    /// True when this exact revision is already on, or queued for, the GPU.
    pub fn touch(&mut self, key: u64, serial: i64) -> bool {
        let now = self.stats.submitted + 1;
        match self.residents.get_mut(&key) {
            Some(resident) if resident.serial == serial => {
                resident.last_used = now;
                self.stats.reuses += 1;
                true
            }
            _ => false,
        }
    }

    pub fn put(&mut self, key: u64, serial: i64, shape: Shape, planes: &[Plane]) {
        let now = self.stats.submitted + 1;
        let same_shape = self.residents.get(&key).is_some_and(|r| r.shape == shape);
        if same_shape {
            let resident = self.residents.get_mut(&key).expect("checked above");
            if resident.copy.as_ref().is_some_and(|copy| same_pixels(copy, planes)) {
                resident.serial = serial;
                resident.last_used = now;
                self.stats.reuses += 1;
                self.stats.content_reuses += 1;
                return;
            }
        }
        // An upload the render thread never collected is obsolete now.
        if let Some(stale) = self.uploads.remove(&key) {
            self.recycle(stale.data);
        }
        if let Some(previous) = self.residents.remove(&key) {
            self.stats.allocated_bytes -= previous.shape.bytes() as u64;
            if let Some(copy) = previous.copy {
                self.recycle(copy);
            }
        }
        if !same_shape {
            self.stats.allocations += 1;
        }
        let bytes = shape.bytes();
        let mut buffer = self.take_buffer(bytes);
        for plane in planes {
            plane.append_to(&mut buffer);
        }
        debug_assert_eq!(buffer.len(), bytes);
        let data = Arc::new(buffer);
        let keep = !matches!(shape.kind, Kind::Yuv { .. }) && bytes <= COMPARE_LIMIT;
        self.residents.insert(key, Resident {
            serial,
            shape,
            last_used: now,
            copy: keep.then(|| data.clone()),
        });
        self.retired.retain(|retired| *retired != key);
        self.uploads.insert(key, Upload { shape, data });
        self.stats.uploads += 1;
        self.stats.uploaded_bytes += bytes as u64;
        self.stats.allocated_bytes += bytes as u64;
        self.stats.peak_bytes = self.stats.peak_bytes.max(self.stats.allocated_bytes);
    }

    pub fn submit(&mut self, scene: Scene) {
        self.stats.submitted += 1;
        if self.scene.is_some() {
            self.stats.dropped += 1;
        }
        self.evict(&scene);
        self.scene = Some(scene);
    }

    fn evict(&mut self, scene: &Scene) {
        let now = self.stats.submitted;
        let mut idle: Vec<(u64, u64)> = self.residents.iter()
            .filter(|(key, _)| {
                !scene.layers.iter().chain(&self.overlays).any(|layer| layer.texture == **key)
            })
            .map(|(key, resident)| (resident.last_used, *key))
            .collect();
        idle.sort_unstable();
        for (last_used, key) in idle {
            if now - last_used < RETENTION_FRAMES && self.stats.allocated_bytes <= self.budget {
                continue;
            }
            if let Some(resident) = self.residents.remove(&key) {
                self.stats.allocated_bytes -= resident.shape.bytes() as u64;
                self.stats.evictions += 1;
                if let Some(copy) = resident.copy {
                    self.recycle(copy);
                }
            }
            if let Some(upload) = self.uploads.remove(&key) {
                self.recycle(upload.data);
            }
            self.retired.push(key);
        }
    }

    pub fn cached_textures(&self) -> usize {
        self.residents.len()
    }

    /// Fresh multi-megabyte allocations fault in every page; reuse old ones.
    fn take_buffer(&mut self, bytes: usize) -> Vec<u8> {
        let best = self.pool.iter().enumerate()
            .filter(|(_, buffer)| buffer.capacity() >= bytes)
            .min_by_key(|(_, buffer)| buffer.capacity())
            .map(|(index, _)| index);
        let mut buffer = match best {
            Some(index) => self.pool.swap_remove(index),
            None => Vec::with_capacity(bytes),
        };
        buffer.clear();
        buffer
    }

    pub fn recycle(&mut self, data: Arc<Vec<u8>>) {
        if let Ok(buffer) = Arc::try_unwrap(data) {
            if self.pool.len() >= POOLED_BUFFERS {
                self.pool.remove(0);
            }
            self.pool.push(buffer);
        }
    }

    pub fn release_pixels(&mut self) {
        self.scene = None;
        self.overlays.clear();
        self.uploads.clear();
        self.residents.clear();
        self.pool.clear();
        self.retired.clear();
        self.captures.clear();
        self.stats.allocated_bytes = 0;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const SHAPE: Shape = Shape { width: 2, height: 2, kind: Kind::Premultiplied };

    fn put(state: &mut State, key: u64, serial: i64, value: u8) {
        let data = [value; 24]; // stride 12: four padding bytes per row
        state.put(key, serial, SHAPE, &[Plane { data: &data, stride: 12, row_bytes: 8, rows: 2 }]);
    }

    fn scene(keys: &[u64]) -> Scene {
        Scene {
            canvas: (2.0, 2.0),
            layers: keys.iter().map(|key| Layer {
                texture: *key, target: [0.0, 0.0, 2.0, 2.0], opacity: 1.0, rotation: 0.0,
                filter: None, full_range: false, matrix: 0,
            }).collect(),
        }
    }

    #[test]
    fn replaced_scene_keeps_uploads_the_next_scene_relies_on() {
        let shared = Shared::new(0, (2, 2), 1 << 20);
        let mut state = shared.lock();
        put(&mut state, 1, 5, 9);
        state.submit(scene(&[1]));
        assert!(state.touch(1, 5));
        state.submit(scene(&[1]));
        assert_eq!(state.stats.dropped, 1);
        assert_eq!(state.uploads[&1].data.as_slice(), &[9; 16]);
    }

    #[test]
    fn identical_pixels_with_a_new_serial_are_not_uploaded_again() {
        let shared = Shared::new(0, (2, 2), 1 << 20);
        let mut state = shared.lock();
        put(&mut state, 1, 1, 9);
        put(&mut state, 1, 2, 9);
        assert_eq!((state.stats.uploads, state.stats.content_reuses), (1, 1));
        put(&mut state, 1, 3, 8);
        assert_eq!((state.stats.uploads, state.stats.allocations), (2, 1));
    }

    #[test]
    fn budget_and_age_evict_only_unused_textures() {
        let shared = Shared::new(0, (2, 2), 16);
        let mut state = shared.lock();
        put(&mut state, 1, 1, 1);
        put(&mut state, 2, 1, 2);
        state.submit(scene(&[2]));
        assert_eq!(state.retired, vec![1]);
        assert_eq!(state.stats.allocated_bytes, 16);
        assert!(!state.touch(1, 1) && state.touch(2, 1));
    }

    #[test]
    fn short_or_overflowing_planes_are_rejected() {
        let data = [0; 19];
        assert!(!Plane { data: &data, stride: 12, row_bytes: 8, rows: 2 }.is_valid());
        assert!(!Plane { data: &data, stride: usize::MAX, row_bytes: 8, rows: 3 }.is_valid());
        assert!(!Plane { data: &data, stride: 4, row_bytes: 8, rows: 1 }.is_valid());
    }
}
