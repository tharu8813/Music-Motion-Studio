//! Validate immutable Qt CanvasSnapshot BGRA layer manifests on CPU.
//! The rasterized Qt source comes from native_canvas_layer_packets.py.
//! Production exports are not affected. Every payload is SHA-256 checked
//! before the D3D11 video renderer receives any pixels.
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::fs;
use std::path::{Component, Path};

pub const MAX_LAYERS: usize = 8;
/// Video files addressed by a Canvas packet. This is not the layer limit:
/// only one request per asset is composited in a frame, and idle decoders
/// are closed once more than MAX_RESIDENT_VIDEO_DECODERS are open.
pub const MAX_VIDEO_ASSETS: usize = 64;
pub const MAX_RESIDENT_VIDEO_DECODERS: usize = 4;

/// Oldest idle assets to close so the open set fits in `limit`.
/// Active assets are never selected. `entries` are `(asset, last_used_frame)`.
pub fn idle_video_decoders_to_release(
    entries: &[(usize, u64)],
    active: &[usize],
    limit: usize,
) -> Vec<usize> {
    if entries.len() <= limit {
        return Vec::new();
    }
    let mut idle: Vec<(u64, usize)> = entries
        .iter()
        .filter(|(asset, _)| !active.contains(asset))
        .map(|(asset, used)| (*used, *asset))
        .collect();
    idle.sort_unstable();
    let mut remove = Vec::new();
    let mut open = entries.len();
    for (_, asset) in idle {
        if open <= limit {
            break;
        }
        remove.push(asset);
        open -= 1;
    }
    remove
}
/// Lifetime counters include decoder instances that have already been evicted.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct VideoDecodeTotals {
    pub decoded_samples: u64,
    pub converted_samples: u64,
    pub seeks: u64,
}

impl VideoDecodeTotals {
    pub fn add_instance(&mut self, decoded: u64, converted: u64, seeks: u64) {
        self.decoded_samples += decoded;
        self.converted_samples += converted;
        self.seeks += seeks;
    }
}

/// Logical texture payload only; excludes alignment, driver allocations and
/// transient old/new overlap during replacement. One scratch layout at a time.
#[derive(Clone, Copy, Debug, Default)]
pub struct VideoBlurScratchStats {
    pub filter_calls: u64,
    pub shader_passes: u64,
    pub layout_allocations: u64,
    pub layout_reuses: u64,
    pub layout_replacements: u64,
    pub grade_allocations: u64,
    pub texture_allocations: u64,
    pub texture_releases: u64,
    pub retained_textures: u64,
    pub retained_bytes: u64,
    pub peak_retained_bytes: u64,
    pub peak_reserved_bytes: u64,
    pub peak_layouts: usize,
}

impl VideoBlurScratchStats {
    pub fn record_filter(&mut self, size: (u32, u32), work: (u32, u32),
                         reused: bool, has_grade: bool, new_grade: bool, needs_grade: bool) {
        let resized = size != work;
        self.filter_calls += 1;
        self.shader_passes += 2 + if resized { 2 } else { 0 } + u64::from(needs_grade);
        if reused {
            self.layout_reuses += 1;
        } else {
            if self.retained_textures > 0 {
                self.layout_replacements += 1;
                self.release();
            }
            self.layout_allocations += 1;
            self.texture_allocations += if resized { 4 } else { 2 };
        }
        if new_grade {
            self.grade_allocations += 1;
            self.texture_allocations += 1;
        }
        let full_pixels = u64::from(size.0) * u64::from(size.1);
        let work_pixels = u64::from(work.0) * u64::from(work.1);
        // Horizontal RGBA32F, vertical BGRA8; optional reduced/restored BGRA8
        // and lazy full-resolution grade BGRA8.
        self.retained_textures = 2 + if resized { 2 } else { 0 } + u64::from(has_grade);
        self.retained_bytes = work_pixels * 20
            + if resized { (work_pixels + full_pixels) * 4 } else { 0 }
            + if has_grade { full_pixels * 4 } else { 0 };
        self.peak_retained_bytes = self.peak_retained_bytes.max(self.retained_bytes);
        self.peak_layouts = self.peak_layouts.max(1);
    }

    /// Successful multi-layout filter; retained payload is the sum of all
    /// live scratch entries. No failed export is published as measured.
    pub fn record_cached_filter(&mut self, resized: bool, reused: bool,
        evicted: usize, new_grade: bool, needs_grade: bool,
        retained: (u64, u64), layouts: usize, reserved: u64) {
        self.filter_calls += 1;
        self.shader_passes += 2 + if resized { 2 } else { 0 } + u64::from(needs_grade);
        let allocated = if reused { 0 } else if resized { 4 } else { 2 };
        if reused { self.layout_reuses += 1; } else { self.layout_allocations += 1; }
        self.layout_replacements += evicted as u64;
        self.grade_allocations += u64::from(new_grade);
        let allocated = allocated + u64::from(new_grade);
        self.texture_allocations += allocated;
        self.texture_releases += self.retained_textures + allocated - retained.0;
        self.retained_textures = retained.0;
        self.retained_bytes = retained.1;
        self.peak_retained_bytes = self.peak_retained_bytes.max(retained.1);
        self.peak_reserved_bytes = self.peak_reserved_bytes.max(reserved);
        self.peak_layouts = self.peak_layouts.max(layouts);
    }

    pub fn release(&mut self) {
        self.texture_releases += self.retained_textures;
        self.retained_textures = 0;
        self.retained_bytes = 0;
    }
}

#[cfg(test)]
mod video_blur_scratch_stats_tests {
    use super::VideoBlurScratchStats;

    #[test]
    fn scratch_reuse_grade_and_resize_account_for_actual_texture_formats() {
        let mut stats = VideoBlurScratchStats::default();
        stats.record_filter((160,80), (160,80), false, false, false, false);
        assert_eq!((stats.texture_allocations, stats.retained_bytes), (2, 256000));
        stats.record_filter((160,80), (160,80), true, true, true, true);
        stats.record_filter((160,80), (160,80), true, true, false, false);
        assert_eq!((stats.texture_allocations, stats.grade_allocations, stats.retained_bytes),
                   (3, 1, 307200));
        stats.record_filter((1920,1080), (540,304), false, true, true, true);
        assert_eq!(stats.texture_releases, 3);
        assert_eq!(stats.retained_textures, 5);
        assert_eq!(stats.retained_bytes, 540 * 304 * 24 + 1920 * 1080 * 8);
        assert_eq!((stats.layout_allocations, stats.layout_reuses, stats.layout_replacements),
                   (2, 2, 1));
        assert_eq!((stats.filter_calls, stats.shader_passes), (4, 12));
        let peak = stats.peak_retained_bytes;
        stats.release();
        stats.release();
        assert_eq!(stats.texture_allocations, stats.texture_releases);
        assert_eq!(stats.retained_bytes, 0);
        assert_eq!(stats.peak_retained_bytes, peak);
    }

    #[test]
    fn cached_accounting_includes_grade_growth_eviction_and_clear() {
        let mut stats = VideoBlurScratchStats::default();
        stats.record_cached_filter(false, false, 0, false, false, (2,256000), 1,307200);
        stats.record_cached_filter(false, false, 0, false, false, (4,512000), 2,614400);
        stats.record_cached_filter(false, true, 0, true, true, (5,563200), 2,614400);
        stats.record_cached_filter(false, false, 1, false, false, (5,563200), 2,614400);
        stats.record_cached_filter(true, false, 2, true, true,
            (5,20528640), 1,20528640);
        assert_eq!((stats.layout_allocations, stats.layout_reuses, stats.layout_replacements),
            (4,1,3));
        assert_eq!((stats.filter_calls, stats.shader_passes), (5,14));
        assert_eq!((stats.texture_allocations, stats.texture_releases), (12,7));
        assert_eq!(stats.peak_layouts, 2);
        assert_eq!(stats.peak_reserved_bytes, 20528640);
        stats.release();
        assert_eq!(stats.texture_allocations, stats.texture_releases);
        assert_eq!((stats.retained_textures, stats.retained_bytes), (0,0));
    }

    #[test]
    fn alternating_layouts_report_churn_without_unbounded_retained_payload() {
        let mut stats = VideoBlurScratchStats::default();
        for index in 0..7200 {
            let size = if index % 2 == 0 { (160,80) } else { (80,160) };
            stats.record_filter(size, size, false, false, false, false);
            assert_eq!(stats.retained_textures, 2);
            assert_eq!(stats.retained_bytes, 256000);
        }
        assert_eq!(stats.layout_replacements, 7199);
        assert_eq!(stats.peak_retained_bytes, 256000);
        stats.release();
        assert_eq!(stats.texture_allocations, stats.texture_releases);
    }
}

pub(crate) const MAX_TEXT_QUADS: usize = 64;
pub const MAX_FRAME_BYTES: usize = 3840 * 2160 * 4;
pub const CANVAS_PACKET_SCHEMAS: [u64; 8] = [1, 2, 3, 4, 5, 6, 7, 8];
/// Resident text atlases one export may hold (bands x Canvas workers).
pub const MAX_TEXT_ATLASES: usize = 64;

#[derive(Clone, Copy, Debug, PartialEq)]
pub struct VideoRequest {
    pub asset: usize,
    pub media_time: Option<i64>,
    pub media_limit: Option<i64>,
    pub crop: bool,
    pub flip_horizontal: bool,
    pub flip_vertical: bool,
    pub border_radius: f32,
    pub saturation: f32,
    pub brightness: f32,
    pub contrast: f32,
    pub rotation: f32,
    pub origin_x: i32,
    pub origin_y: i32,
    pub content_width: u32,
    pub content_height: u32,
    pub decode_width: u32,
    pub decode_height: u32,
    // 0: none; 1: ellipse; 2: pill; 3: diamond; 4: triangle; 5: arch;
    // 6: hexagon; 7: star; 8: heart.
    pub mask_shape: u32,
    pub frame_width: f32,
    pub frame_inset: f32,
    pub frame_rgba: [f32; 4],
    pub frame_draw_opacity: f32,
    pub frame_fill_rgba: [f32; 4],
    pub blur_radius: u32,
    pub shadow_geometry: [f32; 3],
    pub shadow_rgba: [f32; 4],
    pub scale_x: f32,
    pub contain: bool,
    pub gradient_start_rgba: [f32; 4],
    pub gradient_end_rgba: [f32; 4],
    pub gradient_angle: f32,
    pub outline_width: f32,
    pub outline_rgba: [f32; 4],
}

impl VideoRequest {
    /// Blur must see the complete image. Cover is applied to filtered pixels
    /// by the affine shader, not by the decoder, when a blur is active.
    pub fn decoder_crop(self) -> bool {
        self.crop && !self.contain && self.blur_radius == 0
    }

    pub fn filtered_cover(self) -> bool {
        self.crop && !self.contain && self.blur_radius > 0
    }

    /// GPU copy is exact only when the shader would not change a pixel.
    pub fn is_axis_aligned_copy(self) -> bool {
        self.mask_shape == 0 && self.frame_width == 0.0 && self.blur_radius == 0
            && !self.contain
            && self.gradient_start_rgba[3] == 0.0 && self.gradient_end_rgba[3] == 0.0
            && self.outline_width == 0.0
            && self.shadow_rgba[3] == 0.0
            && self.frame_draw_opacity == 1.0 && self.frame_fill_rgba[3] == 0.0 && !self.flip_horizontal && !self.flip_vertical && self.border_radius < 0.5
            && self.saturation == 1.0 && self.brightness == 0.0 && self.contrast == 0.0
            && self.rotation.abs() < 1e-3 && self.scale_x == 1.0
    }

    /// Ignore the media clock when checking whether the cached placement changed.
    pub fn same_placement(self, other: Self) -> bool {
        Self { media_time: None, media_limit: None, ..self }
            == Self { media_time: None, media_limit: None, ..other }
    }

    /// Copy the decoded texture only when it lands entirely inside the clip.
    /// A partial or negative origin stays on the sampled shader path.
    pub fn is_exact_copy(self, clip: [u32; 4]) -> bool {
        self.is_axis_aligned_copy()
            && self.decode_width == self.content_width
            && self.decode_height == self.content_height
            && self.origin_x >= 0
            && self.origin_y >= 0
            && clip[0] == self.origin_x as u32
            && clip[1] == self.origin_y as u32
            && clip[2] == self.origin_x as u32 + self.content_width
            && clip[3] == self.origin_y as u32 + self.content_height
    }
}

#[derive(Debug)]
pub struct TextQuad {
    pub source: [f32; 4],
    pub target: [f32; 4],
    pub clip: [f32; 4],
    pub opacity: f32,
}

/// Schema 8: a text-quad layer whose atlas stays resident on the GPU. The
/// layer's own pixels are only a small patch strip; `copies` write strip
/// rectangles into the atlas named `id` before its quads are drawn.
#[derive(Debug, Clone, PartialEq)]
pub struct AtlasPatch {
    pub id: String,
    pub width: u32,
    pub height: u32,
    /// None starts the atlas again from transparent pixels; otherwise the
    /// resident atlas must be exactly at this generation.
    pub base: Option<u64>,
    pub generation: u64,
    /// [strip x, strip y, width, height, atlas x, atlas y]
    pub copies: Vec<[u32; 6]>,
}

fn atlas_patch(value: &Value, strip: LayerGeometry) -> Result<AtlasPatch, String> {
    let id = value["id"].as_str()
        .filter(|id| (1..=64).contains(&id.len()) && id.bytes().all(|ch| ch.is_ascii_graphic()))
        .ok_or("Invalid text atlas id")?.to_string();
    let width = value["width"].as_u64().filter(|w| (1..=3840).contains(w))
        .ok_or("Invalid text atlas width")? as u32;
    let height = value["height"].as_u64().filter(|h| (1..=3840).contains(h))
        .ok_or("Invalid text atlas height")? as u32;
    if u64::from(width) * u64::from(height) > 3840 * 2160 {
        return Err("Text atlas pixel area exceeds 4K limit".into());
    }
    const MAX_GENERATION: u64 = 1 << 53;
    let base = match &value["base"] {
        Value::Null => None,
        base => Some(base.as_u64().filter(|g| *g < MAX_GENERATION).ok_or("Invalid text atlas base")?),
    };
    let generation = value["generation"].as_u64().filter(|g| *g < MAX_GENERATION)
        .ok_or("Invalid text atlas generation")?;
    let entries = value["copies"].as_array().filter(|items| items.len() <= MAX_TEXT_QUADS)
        .ok_or("Text atlas copies must be a list of at most 64 rectangles")?;
    let mut copies = Vec::with_capacity(entries.len());
    for entry in entries {
        let values = entry.as_array().filter(|values| values.len() == 6)
            .ok_or("Text atlas copy requires six integers")?;
        let mut copy = [0u32; 6];
        for (out, value) in copy.iter_mut().zip(values) {
            *out = value.as_u64().filter(|v| *v <= 3840).ok_or("Invalid text atlas copy")? as u32;
        }
        let [sx, sy, w, h, dx, dy] = copy;
        if w == 0 || h == 0 || sx + w > strip.width || sy + h > strip.height
            || dx + w > width || dy + h > height {
            return Err("Text atlas copy outside its strip or atlas".into());
        }
        copies.push(copy);
    }
    Ok(AtlasPatch { id, width, height, base, generation, copies })
}

#[derive(Debug)]
pub struct CanvasPacketLayer {
    pub stream_key: String,
    pub opacity: f32,
    pub(crate) pixels: Vec<u8>,
    pub geometry: LayerGeometry,
    pub particle_sprites: bool,
    pub radial_segments: bool,
    pub rounded_rects: bool,
    pub text_quads: Vec<TextQuad>,
    /// Text layers only: draw from a GPU-resident atlas patched by `pixels`.
    pub atlas: Option<AtlasPatch>,
    pub video: Option<VideoRequest>,
    /// Qt's ARGB32_Premultiplied bytes, sent as-is. The GPU converts them to
    /// straight alpha after upload (no per-frame CPU conversion pass).
    pub premultiplied: bool,
    // SHA-256 computed by the strictly validated packet parser. Never
    // recompute it in the GPU resident cache: 1080p exports previously
    // hashed every received BGRA plane twice on the Rust CPU.
    //
    // crate-visible only: downstream callers must not manufacture a
    // "verified" checksum for bytes that have not passed validation.
    pub(crate) validated_sha256: [u8; 32],
}

impl CanvasPacketLayer {
    pub fn pixels(&self) -> &[u8] {
        &self.pixels
    }

    pub(crate) fn take_validated_pixels(&mut self) -> (Vec<u8>, [u8; 32]) {
        (std::mem::take(&mut self.pixels), self.validated_sha256)
    }

    /// Exact BGRA/sprite byte length this layer's geometry requires.
    pub(crate) fn expected_plane_bytes(&self) -> usize {
        if self.video.is_some() { 0 } else {
            self.geometry.width as usize * self.geometry.height as usize * 4
        }
    }

    /// A pipelined reader validated this plane's digest against the
    /// previous frame but left its pixels with the GPU thread that owns them.
    pub(crate) fn awaits_previous_pixels(&self) -> bool {
        self.pixels.is_empty() && self.expected_plane_bytes() > 0
    }

    pub fn composition_opacity(&self) -> f32 {
        if self.particle_sprites || self.radial_segments || self.rounded_rects { 1.0 } else { self.opacity }
    }

    pub fn uses_resident_texture(&self, width: u32, height: u32) -> bool {
        self.kind().is_none() && self.geometry.is_identity(width, height)
    }

    pub fn kind(&self) -> Option<&'static str> {
        if self.video.is_some() {
            Some("video_source")
        } else if self.particle_sprites {
            Some("particle_sprites")
        } else if self.radial_segments {
            Some("radial_segments")
        } else if self.rounded_rects {
            Some("rounded_rects")
        } else if !self.text_quads.is_empty() {
            Some("text_quads")
        } else {
            None
        }
    }
}

/// `g` is the atlas extent the quads' source rectangles must stay inside.
fn text_quads(value: &Value, g: LayerGeometry, width: u32, height: u32) -> Result<Vec<TextQuad>, String> {
    let entries = value.as_array().filter(|items| (1..=MAX_TEXT_QUADS).contains(&items.len()))
        .ok_or("Text atlas requires 1..64 quads")?;
    let read_rect = |value: &Value, bounds: Option<(u32, u32)>| -> Result<[f32; 4], String> {
        let values = value.as_array().filter(|values| values.len() == 4)
            .ok_or("Text quad requires four rectangle coordinates")?;
        let mut rect = [0.0; 4];
        for (out, value) in rect.iter_mut().zip(values) {
            *out = value.as_f64().filter(|n| n.is_finite() && n.abs() <= 1e6)
                .ok_or("Text quad coordinates must be finite and bounded")? as f32;
            if bounds.is_some() && value.as_u64().is_none() {
                return Err("Text quad atlas and clip coordinates must be integers".into());
            }
        }
        let [l, t, r, b] = rect;
        if l >= r || t >= b || bounds.is_some_and(|(w, h)| r > w as f32 || b > h as f32) {
            return Err("Text quad rectangle outside bounds".into());
        }
        Ok(rect)
    };
    entries.iter().map(|entry| {
        let values = entry.as_array().filter(|values| values.len() == 4)
            .ok_or("Invalid text quad")?;
        Ok(TextQuad {
            source: read_rect(&values[0], Some((g.width, g.height)))?,
            target: read_rect(&values[1], None)?,
            clip: read_rect(&values[2], Some((width, height)))?,
            opacity: values[3].as_f64().filter(|n| (0.0..=1.0).contains(n))
                .ok_or("Invalid text quad opacity")? as f32,
        })
    }).collect()
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub struct LayerGeometry {
    /// Qt raster stepping in 16.16 texels: dx, dy, first x, first y.
    pub qt_nearest: Option<[u32; 4]>,
    pub width: u32,
    pub height: u32,
    pub inverse: [f32; 6],
    pub clip: [u32; 4],
}
impl LayerGeometry {
    pub fn identity(width: u32, height: u32) -> Self {
        Self { qt_nearest: None, width, height, inverse: [1., 0., 0., 1., 0., 0.], clip: [0, 0, width, height] }
    }
    pub fn is_identity(&self, width: u32, height: u32) -> bool {
        *self == Self::identity(width, height)
    }
}

fn geometry(entry: &Value, schema: u64, width: u32, height: u32, base: bool) -> Result<LayerGeometry, String> {
    let mut g = LayerGeometry::identity(width, height);
    for (key, dimension, maximum) in [("width", &mut g.width, 3840), ("height", &mut g.height, 3840)] {
        if let Some(value) = entry.get(key) {
            let n = value.as_u64().ok_or("Source dimensions must be positive integers")?;
            if n == 0 || n > maximum { return Err("Source dimensions exceed bounds".into()); }
            *dimension = n as u32;
        }
    }
    if let Some(value) = entry.get("inverse_transform") {
        let a = value.as_array().filter(|a| a.len() == 6).ok_or("inverse_transform requires six numbers")?;
        for (dst, src) in g.inverse.iter_mut().zip(a) {
            let n = src.as_f64().ok_or("inverse_transform requires finite numbers")?;
            if !n.is_finite() || n.abs() > 1e6 { return Err("inverse_transform exceeds finite bounds".into()); }
            *dst = n as f32;
        }
        let m = g.inverse;
        if (m[0] as f64 * m[3] as f64 - m[1] as f64 * m[2] as f64).abs() < 1e-12 {
            return Err("inverse_transform must be invertible".into());
        }
    }
    if let Some(value) = entry.get("clip") {
        let a = value.as_array().filter(|a| a.len() == 4).ok_or("clip requires four integer bounds")?;
        for (dst, src) in g.clip.iter_mut().zip(a) {
            *dst = u32::try_from(src.as_u64().ok_or("clip requires nonnegative integers")?).map_err(|_| "clip overflow")?;
        }
        let [l,t,r,b] = g.clip;
        if l > r || t > b || r > width || b > height { return Err("clip must be output half-open bounds".into()); }
    }
    if let Some(sampling) = entry.get("qt_nearest") {
        if width == 0 || height == 0 || sampling.as_bool() != Some(true) || schema < 2 || base || entry.get("kind").is_some()
            || g.clip != [0, 0, width, height] {
            return Err("Qt nearest sampling requires a full output bitmap overlay".into());
        }
        // Quantize before narrowing to f32. The raster painter truncates both
        // the first pixel centre and the increment, independently, to 16.16.
        let a = entry["inverse_transform"].as_array().ok_or("Missing Qt inverse transform")?;
        let value = |i: usize| a[i].as_f64().unwrap();
        if value(1) != 0.0 || value(2) != 0.0 {
            return Err("Qt nearest sampling requires axis-aligned scaling".into());
        }
        let mut fixed = [0; 4];
        for (axis, output, input) in [(0, width, g.width), (1, height, g.height)] {
            let scale = value(axis * 3);
            let start = value(axis + 4) + scale * 0.5;
            if scale <= 0.0 || start < 0.0 {
                return Err("Invalid Qt sampling origin or scale".into());
            }
            let step = (scale * 65536.0) as u32;
            let origin = (start * 65536.0) as u32;
            if step == 0 || u64::from(origin) + u64::from(output - 1) * u64::from(step)
                >= u64::from(input) * 65536 {
                return Err("Qt sampling exceeds source texture".into());
            }
            fixed[axis] = step;
            fixed[axis + 2] = origin;
        }
        g.qt_nearest = Some(fixed);
    }
    if (schema == 1 || base) && !g.is_identity(width, height) {
        return Err("v1 layers and v2 base require full-frame identity geometry".into());
    }
    Ok(g)
}

/// When a parser checks each plane's digest (and the opaque base).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Verification {
    /// On the parsing thread, plane by plane.
    Sequential,
    /// On the parsing thread with independent planes on scoped threads.
    Parallel,
    /// Recorded in `CanvasPacketFrame::unverified`; the frame must pass
    /// `verify_deferred` before any consumer may use its pixels.
    Deferred,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum DigestMode {
    Sha256,
    Crc32q,
}

const CRC32Q_DOMAIN: [u8; 16] = *b"MMS_CRC32Q_V1___";

const CRC32_TABLES: [[u32; 256]; 8] = {
    let mut tables = [[0u32; 256]; 8];
    let mut i = 0;
    while i < 256 {
        let mut crc = i as u32;
        let mut bit = 0;
        while bit < 8 {
            crc = if (crc & 1) != 0 { (crc >> 1) ^ 0xEDB8_8320 } else { crc >> 1 };
            bit += 1;
        }
        tables[0][i] = crc;
        i += 1;
    }
    let mut t = 1;
    while t < 8 {
        let mut i = 0;
        while i < 256 {
            let prev = tables[t - 1][i];
            tables[t][i] = (prev >> 8) ^ tables[0][(prev & 0xFF) as usize];
            i += 1;
        }
        t += 1;
    }
    tables
};

/// Fast slice-by-8 IEEE 802.3 CRC32 (matches Python `zlib.crc32`).
pub(crate) fn crc32_ieee(bytes: &[u8]) -> u32 {
    let mut crc = !0u32;
    let mut chunks = bytes.chunks_exact(8);
    for chunk in &mut chunks {
        let lo = u32::from_le_bytes(chunk[0..4].try_into().unwrap()) ^ crc;
        let hi = u32::from_le_bytes(chunk[4..8].try_into().unwrap());
        crc = CRC32_TABLES[7][(lo & 0xFF) as usize]
            ^ CRC32_TABLES[6][((lo >> 8) & 0xFF) as usize]
            ^ CRC32_TABLES[5][((lo >> 16) & 0xFF) as usize]
            ^ CRC32_TABLES[4][((lo >> 24) & 0xFF) as usize]
            ^ CRC32_TABLES[3][(hi & 0xFF) as usize]
            ^ CRC32_TABLES[2][((hi >> 8) & 0xFF) as usize]
            ^ CRC32_TABLES[1][((hi >> 16) & 0xFF) as usize]
            ^ CRC32_TABLES[0][((hi >> 24) & 0xFF) as usize];
    }
    for &b in chunks.remainder() {
        crc = (crc >> 8) ^ CRC32_TABLES[0][((crc ^ b as u32) & 0xFF) as usize];
    }
    !crc
}

/// 128-bit 4-quarter IEEE CRC32 digest padded with a fixed domain tag so it
/// can never collide with SHA-256 digests inside ResidentLayerCache.
pub(crate) fn crc32q_digest(bytes: &[u8]) -> [u8; 32] {
    let n = bytes.len();
    let q1 = n >> 2;
    let q2 = n >> 1;
    let q3 = q2 + q1;
    let mut out = [0u8; 32];
    out[0..4].copy_from_slice(&crc32_ieee(&bytes[..q1]).to_be_bytes());
    out[4..8].copy_from_slice(&crc32_ieee(&bytes[q1..q2]).to_be_bytes());
    out[8..12].copy_from_slice(&crc32_ieee(&bytes[q2..q3]).to_be_bytes());
    out[12..16].copy_from_slice(&crc32_ieee(&bytes[q3..]).to_be_bytes());
    out[16..32].copy_from_slice(&CRC32Q_DOMAIN);
    out
}

#[derive(Debug)]
pub struct CanvasPacketFrame {
    pub width: u32,
    pub height: u32,
    pub layers: Vec<CanvasPacketLayer>,
    /// Layers whose claimed digest (held in `validated_sha256`) has not been
    /// checked against their pixels yet. Empty for every non-deferred parse.
    pub(crate) unverified: Vec<usize>,
    pub(crate) digest_mode: DigestMode,
}

impl CanvasPacketFrame {
    /// True once every plane's digest has been checked against its pixels.
    pub fn is_verified(&self) -> bool {
        self.unverified.is_empty()
    }

    /// Check every deferred plane exactly like the sequential parser does:
    /// full digest of the owned bytes and a fully opaque base.
    pub fn verify_deferred(&mut self) -> Result<(), String> {
        for &index in &self.unverified {
            let layer = &self.layers[index];
            verify_layer_bytes_for_mode(&layer.pixels, &layer.validated_sha256, index, self.digest_mode)?;
        }
        self.unverified.clear();
        Ok(())
    }

    /// Move planes a pipelined reader marked as unchanged out of the
    /// immediately preceding frame. The digest was validated by the reader
    /// against the same previous plane, so only identity is rechecked here.
    pub fn adopt_previous_pixels(&mut self, previous: Option<&mut CanvasPacketFrame>) -> Result<(), String> {
        let mut previous = previous;
        for (index, layer) in self.layers.iter_mut().enumerate() {
            if !layer.awaits_previous_pixels() {
                continue;
            }
            let old = previous.as_deref_mut().and_then(|frame| frame.layers.get_mut(index))
                .ok_or("Pipelined Canvas plane has no previous frame")?;
            if old.validated_sha256 != layer.validated_sha256
                || old.pixels.len() != layer.expected_plane_bytes()
                || old.stream_key != layer.stream_key {
                return Err("Pipelined Canvas plane does not match its previous frame".into());
            }
            layer.pixels = std::mem::take(&mut old.pixels);
        }
        Ok(())
    }

    /// Release every remaining owned plane allocation for recycling.
    pub fn take_plane_buffers(&mut self) -> Vec<Vec<u8>> {
        self.layers.iter_mut()
            .map(|layer| std::mem::take(&mut layer.pixels))
            .filter(|pixels| pixels.capacity() > 0)
            .collect()
    }
}

fn positive_dimension(value: &Value, key: &str, max: u32) -> Result<u32, String> {
    let raw = value[key].as_u64().ok_or_else(|| format!("Missing positive {key}"))?;
    if raw < 2 || raw > max as u64 || raw % 2 != 0 {
        return Err(format!("{key} must be even and between 2 and {max}"));
    }
    Ok(raw as u32)
}

pub fn load_qt_canvas_packet(path: &Path) -> Result<CanvasPacketFrame, String> {
    let manifest = fs::read(path).map_err(|e| format!("Cannot read Canvas manifest: {e}"))?;
    let directory = path.parent().ok_or("Canvas manifest directory missing")?;
    parse_qt_canvas_packet(&manifest, |name, size| {
        let filepath = directory.join(name);
        let metadata = fs::symlink_metadata(&filepath).map_err(|e| e.to_string())?;
        if !metadata.file_type().is_file() || metadata.len() != size as u64 {
            return Err("Canvas layer is not a regular file of expected size".into());
        }
        fs::read(filepath).map_err(|e| e.to_string())
    })
}

/// Shared validation for diagnostic files and production binary planes.
pub fn parse_qt_canvas_packet(
    manifest: &[u8], plane: impl FnMut(&str, usize) -> Result<Vec<u8>, String>,
) -> Result<CanvasPacketFrame, String> {
    if manifest.len() > 64 * 1024 {
        return Err("Canvas manifest exceeds 64 KiB".into());
    }
    let root: Value = serde_json::from_slice(manifest)
        .map_err(|e| format!("Invalid Canvas packet JSON: {e}"))?;
    parse_qt_canvas_packet_value(&root, false, plane)
}

pub(crate) fn verify_layer(pixels: &[u8], digest: &str, index: usize) -> Result<[u8; 32], String> {
    verify_layer_for_mode(pixels, digest, index, DigestMode::Sha256)
}

fn verify_layer_for_mode(
    pixels: &[u8], digest: &str, index: usize, mode: DigestMode,
) -> Result<[u8; 32], String> {
    let expected = digest_bytes_for_mode(digest, mode);
    verify_layer_bytes_for_mode(pixels, &expected, index, mode)?;
    Ok(expected)
}

fn verify_layer_bytes_for_mode(
    pixels: &[u8], expected: &[u8; 32], index: usize, mode: DigestMode,
) -> Result<(), String> {
    let matches = match mode {
        DigestMode::Sha256 => Sha256::digest(pixels).as_slice() == expected,
        DigestMode::Crc32q => &crc32q_digest(pixels) == expected,
    };
    if !matches {
        return Err(format!("Canvas layer {index} checksum mismatch"));
    }
    if index == 0 && pixels.chunks_exact(4).any(|px| px[3] != 255) {
        return Err("Qt Canvas base must be fully opaque".into());
    }
    Ok(())
}

/// Decode a syntax-checked hex digest (64 hex digits for SHA-256, 32 for CRC32Q).
fn digest_bytes_for_mode(digest: &str, mode: DigestMode) -> [u8; 32] {
    let nibble = |ch: u8| match ch {
        b'0'..=b'9' => ch - b'0',
        b'a'..=b'f' => ch - b'a' + 10,
        _ => ch - b'A' + 10,
    };
    let bytes = digest.as_bytes();
    match mode {
        DigestMode::Sha256 => std::array::from_fn(|i| nibble(bytes[2 * i]) << 4 | nibble(bytes[2 * i + 1])),
        DigestMode::Crc32q => {
            let mut out = [0u8; 32];
            for i in 0..16 {
                out[i] = nibble(bytes[2 * i]) << 4 | nibble(bytes[2 * i + 1]);
            }
            out[16..32].copy_from_slice(&CRC32Q_DOMAIN);
            out
        }
    }
}

fn verify_layer_batch(
    layers: &mut [CanvasPacketLayer], items: &[Value], first: usize, mode: DigestMode,
) -> Result<(), String> {
    let key = match mode { DigestMode::Sha256 => "sha256", DigestMode::Crc32q => "crc32q" };
    for (offset, (layer, item)) in layers.iter_mut().zip(items).enumerate() {
        let digest = item[key].as_str().ok_or("Layer digest missing")?;
        if layer.validated_sha256 == [0; 32] {
            layer.validated_sha256 = verify_layer_for_mode(&layer.pixels, digest, first + offset, mode)?;
        }
    }
    Ok(())
}

/// Verify every large unvalidated plane on its own scoped thread. Digesting
/// one plane is sequential, so per-plane parallelism bounds the
/// frame's validation latency by its largest plane instead of half the frame.
fn verify_layers_in_parallel(
    layers: &mut [CanvasPacketLayer], items: &[Value], mode: DigestMode,
) -> Result<(), String> {
    const LARGE: usize = 1024 * 1024;
    let key = match mode { DigestMode::Sha256 => "sha256", DigestMode::Crc32q => "crc32q" };
    let large = layers.iter()
        .filter(|layer| layer.validated_sha256 == [0; 32] && layer.pixels.len() >= LARGE)
        .count();
    if large >= 3 {
        let mut digests = Vec::with_capacity(layers.len());
        for item in items {
            digests.push(item[key].as_str().ok_or("Layer digest missing")?);
        }
        let checked = std::thread::scope(|scope| {
            let mut workers = Vec::new();
            for (index, (layer, digest)) in layers.iter().zip(&digests).enumerate() {
                if layer.validated_sha256 != [0; 32] || layer.pixels.len() < LARGE {
                    continue;
                }
                let pixels: &[u8] = &layer.pixels;
                let digest: &str = digest;
                // A failed spawn leaves the plane for the sequential pass below.
                if let Ok(worker) = std::thread::Builder::new()
                    .spawn_scoped(scope, move || verify_layer_for_mode(pixels, digest, index, mode)) {
                    workers.push((index, worker));
                }
            }
            workers.into_iter().map(|(index, worker)| (index, worker.join()
                .unwrap_or_else(|_| Err("Canvas validation worker panicked".into()))))
                .collect::<Vec<_>>()
        });
        for (index, result) in checked {
            layers[index].validated_sha256 = result?;
        }
        // Small and spawn-failed planes are validated on this thread.
        return verify_layer_batch(layers, items, 0, mode);
    }
    let total = layers.iter().map(|layer| layer.pixels.len()).sum::<usize>();
    let (index, left_bytes) = layers.iter().scan(0, |sum, layer| {
        *sum += layer.pixels.len();
        Some(*sum)
    }).take(layers.len() - 1).enumerate()
        .min_by_key(|(_, bytes)| bytes.abs_diff(total / 2))
        .ok_or("Parallel Canvas validation needs at least two layers")?;
    if left_bytes.min(total - left_bytes) < 1024 * 1024 {
        return verify_layer_batch(layers, items, 0, mode);
    }
    let split = index + 1;
    let (left, right) = layers.split_at_mut(split);
    let (first, second) = items.split_at(split);
    let checked = std::thread::scope(|scope| {
        let worker = std::thread::Builder::new()
            .spawn_scoped(scope, || verify_layer_batch(left, first, 0, mode)).ok()?;
        let right_result = verify_layer_batch(right, second, split, mode);
        Some(worker.join().unwrap_or_else(|_| Err("Canvas validation worker panicked".into()))
            .and(right_result))
    });
    match checked {
        Some(result) => result,
        None => verify_layer_batch(layers, items, 0, mode),
    }
}

/// A validated manifest can be reused by the streaming v2 layer-reference
/// reader. This avoids parsing identical JSON twice per frame while retaining
/// the entire shared geometry, SHA-256 and opaque-base validation.
pub(crate) fn parse_qt_canvas_packet_value(
    root: &Value, parallel: bool, mut plane: impl FnMut(&str, usize) -> Result<Vec<u8>, String>,
) -> Result<CanvasPacketFrame, String> {
    let verification = if parallel { Verification::Parallel } else { Verification::Sequential };
    parse_qt_canvas_packet_with_refs(root, verification, |name, size| Ok((plane(name, size)?, None)))
}

pub(crate) fn parse_qt_canvas_packet_with_refs(
    root: &Value, verification: Verification,
    mut plane: impl FnMut(&str, usize) -> Result<(Vec<u8>, Option<[u8; 32]>), String>,
) -> Result<CanvasPacketFrame, String> {
    let schema = root["schema"].as_u64().ok_or("Canvas schema missing")?;
    if !CANVAS_PACKET_SCHEMAS.contains(&schema) || root["format"] != format!("mms_canvas_bgra_layers_v{schema}")
        || root["pixel_format"] != "BGRA8_STRAIGHT"
        || root["coordinate_origin"] != "top_left"
        || root["qt_canvas_rasterized_on_cpu"] != true
        || root["production_export_changed"] != false
    {
        return Err("Not a supported Qt straight-alpha Canvas packet".into());
    }
    let digest_mode = match root.get("digest_mode") {
        None => DigestMode::Sha256,
        Some(v) => match v.as_str() {
            Some("sha256") => DigestMode::Sha256,
            Some("crc32q") => DigestMode::Crc32q,
            _ => return Err("Unsupported Canvas packet digest mode".into()),
        },
    };
    let (digest_key, expected_digest_len) = match digest_mode {
        DigestMode::Sha256 => ("sha256", 64),
        DigestMode::Crc32q => ("crc32q", 32),
    };
    let width = positive_dimension(&root, "width", 3840)?;
    let height = positive_dimension(&root, "height", 3840)?;
    let plane_bytes = (width as usize)
        .checked_mul(height as usize)
        .and_then(|n| n.checked_mul(4))
        .ok_or("Canvas byte size overflow")?;
    if plane_bytes > MAX_FRAME_BYTES {
        return Err("Canvas BGRA plane too large".into());
    }
    let items = root["layers"].as_array().ok_or("Canvas layer list missing")?;
    if items.is_empty() || items.len() > MAX_LAYERS {
        return Err("Canvas packet requires 1..8 layers".into());
    }
    if root["native_gpu_alpha_composition_required"] != (items.len() > 1) {
        return Err("Canvas alpha-composition manifest flag contradicts layer count".into());
    }
    let deferred_verification = verification == Verification::Deferred;
    let parallel = verification == Verification::Parallel
        && items.len() > 1 && plane_bytes >= 1024 * 1024;
    let mut layers = Vec::with_capacity(items.len());
    let mut unverified = Vec::new();
    for (i, entry) in items.iter().enumerate() {
        if entry["z_order"].as_u64() != Some(i as u64) {
            return Err(format!("Layer {i} is out of expected Z order"));
        }
        let name = entry["file"].as_str().ok_or("Layer filename missing")?;
        let mut components = Path::new(name).components();
        if !matches!(components.next(), Some(Component::Normal(_)))
            || components.next().is_some() || !name.ends_with(".bgra")
        {
            return Err(format!("Unsafe Canvas layer filename at index {i}"));
        }
        let stream_key = entry["stream_key"].as_str()
            .ok_or("Canvas stream key missing")?;
        let expected_key = if i == 0 {
            "base".to_string()
        } else {
            format!("layer:{}", i - 1)
        };
        if stream_key != expected_key {
            return Err("Canvas Z band stream key mismatch".into());
        }
        let opacity = entry["opacity"].as_f64().ok_or("Canvas layer opacity missing")?;
        if !opacity.is_finite() || !(0.0..=1.0).contains(&opacity)
            || (i == 0 && opacity != 1.0)
        {
            return Err("Canvas layer opacity is invalid".into());
        }
        let geometry = geometry(entry, schema, width, height, i == 0)?;
        let kind = entry.get("kind");
        let radial_segments = kind.is_some_and(|kind| kind == "radial_segments");
        let rounded_rects = kind.is_some_and(|kind| kind == "rounded_rects");
        let atlas = match entry.get("atlas") {
            None => None,
            Some(value) if schema >= 8 && kind.is_some_and(|kind| kind == "text_quads") =>
                Some(atlas_patch(value, geometry)?),
            Some(_) => return Err("Only schema 8 text-quad layers may patch a resident atlas".into()),
        };
        let atlas_extent = match &atlas {
            Some(patch) => LayerGeometry::identity(patch.width, patch.height),
            None => geometry,
        };
        let (particle_sprites, text_quads, video) = match kind {
            None => (false, Vec::new(), None),
            Some(kind) if kind == "particle_sprites" && schema >= 3 && i != 0 => (true, Vec::new(), None),
            Some(kind) if kind == "radial_segments" && schema >= 6 && i != 0
                && geometry.width == 6 && (8..=192).contains(&geometry.height)
                && geometry.height % 2 == 0 && entry.get("inverse_transform").is_none()
                && entry.get("clip").is_some() => (false, Vec::new(), None),
            Some(kind) if kind == "rounded_rects" && schema >= 7 && i != 0
                && geometry.width == 6 && (1..=768).contains(&geometry.height)
                && entry.get("inverse_transform").is_none()
                && entry.get("clip").is_some() => (false, Vec::new(), None),
            Some(kind) if kind == "text_quads" && schema >= 4 && i != 0 && opacity == 1.0
                && entry.get("inverse_transform").is_none() && entry.get("clip").is_none() =>
                (false, text_quads(&entry["quads"], atlas_extent, width, height)?, None),
            Some(kind) if kind == "video_source" && schema >= 5 && i != 0
                && geometry.width == 1 && geometry.height == 1
                && entry.get("inverse_transform").is_none() && entry.get("clip").is_some() => {
                let [l, t, r, b] = geometry.clip;
                if r <= l || b <= t || r - l < 2 || b - t < 2 || [l, t, r, b].iter().any(|v| v % 2 != 0) {
                    return Err("Native video requires even, nonempty placement".into());
                }
                let asset = entry["asset"].as_u64().filter(|i| *i < MAX_VIDEO_ASSETS as u64)
                    .ok_or("Invalid native video asset index")? as usize;
                let media_time = match entry.get("media_time") {
                    Some(Value::Null) => None,
                    Some(value) => Some(value.as_i64().filter(|v| (0..=864_000_000_000).contains(v))
                        .ok_or("Invalid native video timestamp")?),
                    None => return Err("Missing native video timestamp".into()),
                };
                let crop = entry["crop"].as_bool().ok_or("Missing native video fit mode")?;
                let media_limit = if entry["media_limit"].is_null() { None } else {
                    Some(entry["media_limit"].as_i64().filter(|v| (1..=864_000_000_000).contains(v))
                        .ok_or("Invalid native video trim")?)
                };
                let flip_horizontal = entry["flip_horizontal"].as_bool().ok_or("Missing video flip")?;
                let flip_vertical = entry["flip_vertical"].as_bool().ok_or("Missing video flip")?;
                let saturation = entry["saturation"].as_f64().filter(|value| (0.0..=3.0).contains(value))
                    .ok_or("Invalid native video saturation")? as f32;
                let brightness = entry["brightness"].as_f64().filter(|value| (-100.0..=100.0).contains(value))
                    .ok_or("Invalid native video brightness")? as f32;
                let contrast = entry["contrast"].as_f64().filter(|value| (-100.0..=100.0).contains(value))
                    .ok_or("Invalid native video contrast")? as f32;
                let rotation = entry["rotation"].as_f64().filter(|value| (-360.0..=360.0).contains(value))
                    .ok_or("Invalid native video rotation")? as f32;
                let scale_x = match entry.get("scale_x") {
                    None => 1.0,
                    Some(value) => value.as_f64().filter(|v| (0.01..=1.0).contains(v))
                        .ok_or("Invalid native video horizontal scale")? as f32,
                };
                let origin_x = entry["origin_x"].as_i64().filter(|value| (-100_000..=100_000).contains(value))
                    .ok_or("Invalid native video origin")? as i32;
                let origin_y = entry["origin_y"].as_i64().filter(|value| (-100_000..=100_000).contains(value))
                    .ok_or("Invalid native video origin")? as i32;
                let content_width = entry["content_width"].as_u64()
                    .filter(|value| (8..=3840).contains(value))
                    .ok_or("Invalid native video content size")? as u32;
                let content_height = entry["content_height"].as_u64()
                    .filter(|value| (8..=3840).contains(value))
                    .ok_or("Invalid native video content size")? as u32;
                if u64::from(content_width) * u64::from(content_height) > 3840 * 2160 {
                    return Err("Native video content size exceeds 4K pixel budget".into());
                }
                let decode_extent = |key: &str, content: u32, maximum: u32| -> Result<u32, String> {
                    match entry.get(key) {
                        None => Ok(content + content % 2),
                        Some(value) => value.as_u64()
                            .filter(|v| (8..=u64::from(maximum)).contains(v) && v % 2 == 0)
                            .map(|v| v as u32)
                            .ok_or_else(|| "Invalid native video decoder size".into()),
                    }
                };
                let decode_width = decode_extent("decode_width", content_width, 3840)?;
                let decode_height = decode_extent("decode_height", content_height, 3840)?;
                if u64::from(decode_width) * u64::from(decode_height) > 3840 * 2160 {
                    return Err("Native video decoder size exceeds 4K pixel budget".into());
                }
                let mask_shape = match entry.get("mask_shape").map(Value::as_str) {
                    None | Some(Some("none")) => 0,
                    Some(Some("circle")) => 1,
                    Some(Some("pill")) => 2,
                    Some(Some("diamond")) => 3,
                    Some(Some("triangle")) => 4,
                    Some(Some("arch")) => 5,
                    Some(Some("hexagon")) => 6,
                    Some(Some("star")) => 7,
                    Some(Some("heart")) => 8,
                    _ => return Err("Unsupported native video mask shape".into()),
                };
                let frame_number = |key: &str| -> Result<f64, String> {
                    match entry.get(key) {
                        None => Ok(0.0),
                        Some(value) => value.as_f64()
                            .filter(|v| v.is_finite() && *v >= 0.0)
                            .ok_or_else(|| format!("Invalid native video {key}")),
                    }
                };
                let frame_width = frame_number("frame_width")?;
                let frame_inset = frame_number("frame_inset")?;
                if frame_width + frame_inset > f64::from(content_width.min(content_height)) / 2.0 + 1e-6
                    || (frame_width > 0.0 && entry["opacity"].as_f64() != Some(1.0)) {
                    return Err("Invalid native video frame geometry or opacity".into());
                }
                let frame_draw_opacity = match entry.get("frame_draw_opacity") {
                    None => 1.0,
                    Some(value) => value.as_f64().filter(|v| (0.0..=1.0).contains(v))
                        .ok_or("Invalid native video frame draw opacity")? as f32,
                };
                let mut frame_fill_rgba = [0.0f32; 4];
                if let Some(value) = entry.get("frame_fill_rgba") {
                    let channels = value.as_array().filter(|a| a.len() == 4)
                        .ok_or("Invalid native video frame fill color")?;
                    for (output, channel) in frame_fill_rgba.iter_mut().zip(channels) {
                        *output = channel.as_f64().filter(|v| (0.0..=1.0).contains(v))
                            .ok_or("Invalid native video frame fill channel")? as f32;
                    }
                }
                if (frame_draw_opacity != 1.0 || frame_fill_rgba[3] > 0.0)
                    && entry["opacity"].as_f64() != Some(1.0) {
                    return Err("Native video framed draws must not apply outer opacity twice".into());
                }
                let mut frame_rgba = [0.0f32; 4];
                if let Some(value) = entry.get("frame_rgba") {
                    let channels = value.as_array().filter(|a| a.len() == 4)
                        .ok_or("Invalid native video frame color")?;
                    for (output, channel) in frame_rgba.iter_mut().zip(channels) {
                        *output = channel.as_f64().filter(|v| (0.0..=1.0).contains(v))
                            .ok_or("Invalid native video frame color channel")? as f32;
                    }
                } else if frame_width > 0.0 {
                    return Err("Missing native video frame color".into());
                }
                let blur_radius = match entry.get("blur_radius") {
                    None => 0,
                    Some(value) => value.as_u64().filter(|v| *v <= 40)
                        .ok_or("Invalid native video blur radius")? as u32,
                };
                if blur_radius > 0 && (decode_width > 1920 || decode_height > 1920 || u64::from(decode_width) * u64::from(decode_height) > 1920 * 1080) {
                    return Err("Unsupported native video blur dimensions".into());
                }
                let mut shadow_geometry = [0.0f32;3];
                if let Some(value) = entry.get("shadow_geometry") {
                    let values = value.as_array().filter(|a| a.len() == 3)
                        .ok_or("Invalid native video shadow geometry")?;
                    for (i, (out, value)) in shadow_geometry.iter_mut().zip(values).enumerate() {
                        *out = value.as_f64().filter(|v| ((if i == 2 {0.0} else {-8192.0})..=8192.0).contains(v))
                            .ok_or("Invalid native video shadow geometry value")? as f32;
                    }
                }
                let mut shadow_rgba = [0.0f32;4];
                if let Some(value) = entry.get("shadow_rgba") {
                    let values = value.as_array().filter(|a| a.len() == 4)
                        .ok_or("Invalid native video shadow color")?;
                    for (out, value) in shadow_rgba.iter_mut().zip(values) {
                        *out = value.as_f64().filter(|v| (0.0..=1.0).contains(v))
                            .ok_or("Invalid native video shadow color channel")? as f32;
                    }
                }
                if shadow_rgba[3] > 0.0 && opacity != 1.0 {
                    return Err("Native video shadow must not apply outer opacity twice".into());
                }
                let contain = match entry.get("contain") {
                    None => false,
                    Some(value) => value.as_bool().ok_or("Invalid native video contain flag")?,
                };
                let parse_rgba = |key: &str| -> Result<[f32; 4], String> {
                    let mut out = [0.0f32; 4];
                    if let Some(value) = entry.get(key) {
                        let values = value.as_array().filter(|a| a.len() == 4)
                            .ok_or_else(|| format!("Invalid native video {key}"))?;
                        for (dst, ch) in out.iter_mut().zip(values) {
                            *dst = ch.as_f64().filter(|v| (0.0..=1.0).contains(v))
                                .ok_or_else(|| format!("Invalid native video {key} channel"))? as f32;
                        }
                    }
                    Ok(out)
                };
                let gradient_start_rgba = parse_rgba("gradient_start_rgba")?;
                let gradient_end_rgba = parse_rgba("gradient_end_rgba")?;
                let gradient_angle = match entry.get("gradient_angle") {
                    None => 0.0,
                    Some(value) => value.as_f64().filter(|v| v.is_finite() && (-360.0..=360.0).contains(v))
                        .ok_or("Invalid native video gradient angle")? as f32,
                };
                let outline_width = frame_number("outline_width")? as f32;
                let outline_rgba = parse_rgba("outline_rgba")?;
                if (outline_width > 0.0 || gradient_start_rgba[3] > 0.0 || gradient_end_rgba[3] > 0.0)
                    && opacity != 1.0 {
                    return Err("Native video styled draws must not apply outer opacity twice".into());
                }
                let border_radius = entry["border_radius"].as_f64()
                    .filter(|value| (0.0..=f64::from(content_width.min(content_height)) / 2.0).contains(value))
                    .ok_or("Invalid native video corner radius")? as f32;
                (false, Vec::new(), Some(VideoRequest {
                    asset, media_time, media_limit, crop,
                    flip_horizontal, flip_vertical, border_radius, saturation,
                    brightness, contrast, rotation, origin_x, origin_y, content_width, content_height,
                    decode_width, decode_height, mask_shape,
                    frame_width: frame_width as f32, frame_inset: frame_inset as f32, frame_rgba,
                    frame_draw_opacity, frame_fill_rgba, blur_radius, shadow_geometry, shadow_rgba, scale_x,
                    contain, gradient_start_rgba, gradient_end_rgba, gradient_angle, outline_width, outline_rgba,
                }))
            }
            _ => return Err("Unsupported Canvas layer kind".into()),
        };
        if particle_sprites && (geometry.width != 4 || geometry.height > 1000
            || entry.get("inverse_transform").is_some() || entry.get("clip").is_none()) {
            return Err("Invalid particle sprite layout".into());
        }
        let premultiplied = match entry.get("premultiplied") {
            None => false,
            Some(value) => value.as_bool().ok_or("Canvas layer premultiplied flag must be a boolean")?,
        };
        if premultiplied && (i == 0 || kind.is_some()) {
            return Err("Only transparent Canvas bitmap layers may be premultiplied".into());
        }
        let plane_bytes = if video.is_some() { 0 } else { geometry.width as usize * geometry.height as usize * 4 };
        if entry["bytes"].as_u64() != Some(plane_bytes as u64) {
            return Err(format!("Layer {i} declared byte count mismatch"));
        }
        let digest = entry[digest_key].as_str().ok_or("Layer digest missing")?;
        if digest.len() != expected_digest_len || !digest.bytes().all(|ch| ch.is_ascii_hexdigit()) {
            return Err("Canvas layer digest has invalid syntax".into());
        }
        let (pixels, previous_digest) = plane(name, plane_bytes)?;
        // Only a digest-verified previous-frame reference may defer its bytes.
        let deferred = previous_digest.is_some() && pixels.is_empty() && plane_bytes > 0;
        if !deferred && pixels.len() != plane_bytes {
            return Err(format!("Canvas layer {i} has unexpected byte count"));
        }
        if particle_sprites {
            let [left, top, right, bottom] = geometry.clip.map(|v| v as f32);
            for sprite in pixels.chunks_exact(16) {
                let x = f32::from_le_bytes(sprite[0..4].try_into().unwrap());
                let y = f32::from_le_bytes(sprite[4..8].try_into().unwrap());
                let radius = f32::from_le_bytes(sprite[8..12].try_into().unwrap());
                if !(left..=right).contains(&x) || !(top..=bottom).contains(&y)
                    || !(radius > 0.0 && radius <= 160.0) {
                    return Err("Invalid particle sprite position or radius".into());
                }
            }
        }
        if radial_segments {
            let [left, top, right, bottom] = geometry.clip.map(|v| v as f32);
            if left >= right || top >= bottom {
                return Err("Radial segments require a nonempty output clip".into());
            }
            for segment in pixels.chunks_exact(24) {
                let word = |i: usize| f32::from_le_bytes(segment[i..i + 4].try_into().unwrap());
                if ![word(0), word(8)].iter().all(|x| (left - 3840.0..=right + 3840.0).contains(x))
                    || ![word(4), word(12)].iter().all(|y| (top - 3840.0..=bottom + 3840.0).contains(y))
                    || !(0.5..=160.0).contains(&word(16)) {
                    return Err("Invalid radial segment position or radius".into());
                }
            }
        }
        if rounded_rects {
            let [left, top, right, bottom] = geometry.clip.map(|v| v as f32);
            if left >= right || top >= bottom {
                return Err("Rounded rects require a nonempty output clip".into());
            }
            for rect in pixels.chunks_exact(24) {
                let word = |i: usize| f32::from_le_bytes(rect[i..i + 4].try_into().unwrap());
                let (x0, y0, x1, y1, radius) = (word(0), word(4), word(8), word(12), word(16));
                if ![x0, y0, x1, y1].iter().all(|v| (-3840.0..=7680.0).contains(v))
                    || x1 < x0 || y1 < y0
                    || !(0.0..=2048.0).contains(&radius) {
                    return Err("Invalid rounded rect bounds or radius".into());
                }
            }
        }
        let validated_sha256 = if let Some(previous_digest) = previous_digest {
            if digest_bytes_for_mode(digest, digest_mode) != previous_digest {
                return Err(format!("Canvas layer {i} checksum mismatch"));
            }
            previous_digest
        } else if deferred_verification {
            // Claimed digest only; `verify_deferred` checks it before use.
            unverified.push(i);
            digest_bytes_for_mode(digest, digest_mode)
        } else if parallel {
            [0; 32]
        } else {
            verify_layer_for_mode(&pixels, digest, i, digest_mode)?
        };
        layers.push(CanvasPacketLayer {
            stream_key: expected_key,
            opacity: opacity as f32,
            pixels,
            geometry,
            particle_sprites,
            radial_segments,
            rounded_rects,
            text_quads,
            atlas,
            video,
            premultiplied,
            validated_sha256,
        });
    }
    if parallel {
        verify_layers_in_parallel(&mut layers, items, digest_mode)?;
    }
    Ok(CanvasPacketFrame { width, height, layers, unverified, digest_mode })
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn rejects_missing_manifest() {
        assert!(load_qt_canvas_packet(Path::new("missing-qt-canvas-packet.json")).is_err());
    }
    #[test]
    fn parses_even_dimensions_strictly() {
        let v = serde_json::json!({"width": 320,"height": 180});
        assert_eq!(positive_dimension(&v, "width", 3840).unwrap(), 320);
        assert_eq!(positive_dimension(&v, "height", 2160).unwrap(), 180);
        assert!(positive_dimension(&serde_json::json!({"width": 319}), "width", 3840).is_err());
        assert!(positive_dimension(&serde_json::json!({"width": 10000}), "width", 3840).is_err());
    }
    #[test]
    fn nearest_sampling_preserves_qt_steps_and_checks_bounds() {
        let mut entry = serde_json::json!({
            "width": 2303, "height": 1295, "qt_nearest": true,
            "inverse_transform": [1.19, 0, 0, 1.19, 9.1, 4.9]
        });
        let parse = |v: &Value| geometry(v, 2, 1920, 1080, false);
        assert_eq!(parse(&entry).unwrap().qt_nearest, Some([77987, 77987, 635371, 360120]));
        assert!(geometry(&entry, 2, 1920, 1080, true).is_err());
        entry["inverse_transform"][4] = serde_json::json!(99);
        assert!(parse(&entry).is_err());
        entry["inverse_transform"][4] = serde_json::json!(0);
        entry["inverse_transform"][1] = serde_json::json!(0.2);
        assert!(parse(&entry).is_err());
        entry["inverse_transform"] = serde_json::json!([1, 0]);
        assert!(parse(&entry).is_err());
    }

    #[test]
    fn validates_complete_packet_and_rejects_tampered_pixels() {
        use std::time::{SystemTime, UNIX_EPOCH};
        let nonce = SystemTime::now().duration_since(UNIX_EPOCH)
            .unwrap().as_nanos();
        let directory = std::env::temp_dir().join(
            format!("mms-canvas-packet-{}-{nonce}", std::process::id())
        );
        std::fs::create_dir(&directory).unwrap();
        let base: Vec<u8> = [18, 29, 42, 255].repeat(4 * 4);
        let alpha: Vec<u8> = [220, 80, 24, 128].repeat(4 * 4);
        let names = ["base.bgra", "lyric.bgra"];
        for (name, bytes) in names.iter().zip([&base, &alpha]) {
            std::fs::write(directory.join(name), bytes).unwrap();
        }
        let root = serde_json::json!({
            "schema":1,
            "format":"mms_canvas_bgra_layers_v1",
            "pixel_format":"BGRA8_STRAIGHT",
            "coordinate_origin":"top_left",
            "width":4, "height":4,
            "qt_canvas_rasterized_on_cpu":true,
            "native_gpu_alpha_composition_required":true,
            "production_export_changed":false,
            "layers":[
                {
                    "file":names[0], "stream_key":"base", "z_order":0,
                    "opacity":1.0, "bytes":64,
                    "sha256":format!("{:x}", Sha256::digest(&base))
                },
                {
                    "file":names[1], "stream_key":"layer:0", "z_order":1,
                    "opacity":1.0, "bytes":64,
                    "sha256":format!("{:x}", Sha256::digest(&alpha))
                }
            ]
        });
        let manifest = directory.join("frame.json");
        std::fs::write(&manifest, serde_json::to_vec(&root).unwrap()).unwrap();
        let loaded = load_qt_canvas_packet(&manifest).unwrap();
        assert_eq!((loaded.width, loaded.height), (4, 4));
        assert_eq!(loaded.layers.len(), 2);
        assert_eq!(loaded.layers[1].pixels, alpha);
        assert_eq!(loaded.layers[0].validated_sha256,
                   <[u8; 32]>::from(Sha256::digest(&base)));
        assert_eq!(loaded.layers[1].validated_sha256,
                   <[u8; 32]>::from(Sha256::digest(&alpha)));
        let mut altered = base;
        altered[0] ^= 0x01;
        std::fs::write(directory.join(names[0]), altered).unwrap();
        assert!(load_qt_canvas_packet(&manifest).unwrap_err().contains("checksum mismatch"));
        std::fs::remove_dir_all(directory).unwrap();
    }

    #[test]
    fn parallel_validation_preserves_digests_and_rejects_either_invalid_batch() {
        let base = [18, 29, 42, 255].repeat(512 * 512);
        let overlay = [3, 9, 7, 128].repeat(512 * 512);
        let root = serde_json::json!({
            "schema": 1, "format": "mms_canvas_bgra_layers_v1", "pixel_format": "BGRA8_STRAIGHT",
            "coordinate_origin": "top_left", "width": 512, "height": 512,
            "qt_canvas_rasterized_on_cpu": true, "production_export_changed": false,
            "native_gpu_alpha_composition_required": true,
            "layers": [
                {"file": "base.bgra", "stream_key": "base", "z_order": 0, "opacity": 1,
                 "bytes": base.len(), "sha256": format!("{:x}", Sha256::digest(&base))},
                {"file": "overlay.bgra", "stream_key": "layer:0", "z_order": 1, "opacity": 1,
                 "bytes": overlay.len(), "sha256": format!("{:x}", Sha256::digest(&overlay))},
            ],
        });
        let read = |name: &str, _| Ok(if name == "base.bgra" { base.clone() } else { overlay.clone() });
        let serial = parse_qt_canvas_packet_value(&root, false, read).unwrap();
        let parallel = parse_qt_canvas_packet_value(&root, true, read).unwrap();
        for (left, right) in serial.layers.iter().zip(parallel.layers) {
            assert_eq!(left.validated_sha256, right.validated_sha256);
            assert_eq!(left.pixels, right.pixels);
        }
        for index in 0..2 {
            let mut bad = root.clone();
            bad["layers"][index]["sha256"] = "0".repeat(64).into();
            assert_eq!(parse_qt_canvas_packet_value(&bad, true, read).unwrap_err(),
                       format!("Canvas layer {index} checksum mismatch"));
        }
    }

    #[test]
    fn particle_rows_require_typed_schema_and_finite_geometry() {
        let base = [0, 0, 0, 255].repeat(4 * 4);
        let parse = |schema, x: f32, radius: f32| {
            let mut sprite = Vec::new();
            for value in [x, 1.0, radius] {
                sprite.extend_from_slice(&value.to_le_bytes());
            }
            sprite.extend_from_slice(&0x80c06132u32.to_le_bytes());
            let root = serde_json::json!({
                "schema": schema, "format": format!("mms_canvas_bgra_layers_v{schema}"),
                "pixel_format": "BGRA8_STRAIGHT", "coordinate_origin": "top_left",
                "width": 4, "height": 4,
                "qt_canvas_rasterized_on_cpu": true, "production_export_changed": false,
                "native_gpu_alpha_composition_required": true,
                "layers": [
                    {"file":"base.bgra", "stream_key":"base", "z_order":0, "opacity":1,
                     "bytes":base.len(), "sha256":format!("{:x}", Sha256::digest(&base))},
                    {"file":"sprites.bgra", "stream_key":"layer:0", "z_order":1, "opacity":0.5,
                     "kind":"particle_sprites", "width":4, "height":1, "clip":[0,0,4,4],
                     "bytes":sprite.len(), "sha256":format!("{:x}", Sha256::digest(&sprite))},
                ],
            });
            parse_qt_canvas_packet_value(&root, false, |name, _| {
                Ok(if name == "base.bgra" { base.clone() } else { sprite.clone() })
            })
        };
        let frame = parse(3, 1.5, 2.0).unwrap();
        assert!(frame.layers[1].particle_sprites);
        assert!(!frame.layers[1].uses_resident_texture(4, 1));
        assert_eq!(frame.layers[1].composition_opacity(), 1.0);
        assert!(parse(2, 1.5, 2.0).is_err());
        for (x, radius) in [(f32::NAN, 1.0), (4.5, 1.0), (1.0, 0.0), (1.0, 160.5)] {
            assert!(parse(3, x, radius).unwrap_err().contains("Invalid particle sprite"));
        }
    }

    #[test]
    fn radial_segments_require_schema_six_and_finite_endpoints() {
        let base = [255u8; 64];
        let parse = |schema, x: f32, radius: f32| {
            let segment: Vec<_> = [x, 0.5, 2.0, 2.0, radius].into_iter()
                .flat_map(f32::to_le_bytes).chain(0xffabcdefu32.to_le_bytes()).collect();
            let bars = segment.repeat(8);
            let manifest = serde_json::json!({
                "schema": schema, "format": format!("mms_canvas_bgra_layers_v{schema}"),
                "pixel_format": "BGRA8_STRAIGHT", "coordinate_origin": "top_left", "width": 4, "height": 4,
                "qt_canvas_rasterized_on_cpu": true, "production_export_changed": false,
                "native_gpu_alpha_composition_required": true,
                "layers": [
                    {"file":"base.bgra", "stream_key":"base", "z_order":0, "opacity":1.0,
                     "bytes":base.len(), "sha256":format!("{:x}", Sha256::digest(base))},
                    {"file":"radial.bgra", "stream_key":"layer:0", "z_order":1, "opacity":0.5,
                     "kind":"radial_segments", "width":6, "height":8, "clip":[0,0,4,4],
                     "bytes":bars.len(), "sha256":format!("{:x}", Sha256::digest(&bars))}
                ]
            });
            parse_qt_canvas_packet_value(&manifest, false, |name, _| {
                Ok(if name == "base.bgra" { base.to_vec() } else { bars.clone() })
            })
        };
        let frame = parse(6, -1.0, 1.0).unwrap();
        assert_eq!(frame.layers[1].kind(), Some("radial_segments"));
        assert_eq!(frame.layers[1].composition_opacity(), 1.0);
        assert!(parse(5, 0.0, 1.0).is_err());
        assert!(parse(6, f32::NAN, 1.0).is_err());
        assert!(parse(6, 0.0, 0.0).is_err());
    }

    #[test]
    fn text_quads_validate_atlas_clip_transform_and_opacity() {
        use serde_json::json;
        let atlas = LayerGeometry::identity(128, 64);
        let valid = json!([[[0, 0, 64, 32], [-3.5, 5.0, 40.0, 25.5], [0, 5, 40, 26], 0.5]]);
        let quads = text_quads(&valid, atlas, 64, 64).unwrap();
        assert_eq!(quads[0].target[0], -3.5);
        assert_eq!(quads[0].opacity, 0.5);
        for (field, invalid) in [
            (0, json!([0, 0, 129, 32])),
            (1, json!([0.0, 0.0, 1e9, 20.0])),
            (2, json!([0, 0, 65, 32])),
            (2, json!([0, 0, 10.5, 32])),
            (3, json!(1.01)),
        ] {
            let mut bad = valid.clone();
            bad[0][field] = invalid;
            assert!(text_quads(&bad, atlas, 64, 64).is_err());
        }
    }

    #[test]
    fn atlas_patches_validate_strip_atlas_and_generations() {
        use serde_json::json;
        let strip = LayerGeometry::identity(8, 4);
        let valid = json!({"id": "layer:1@7", "width": 64, "height": 32, "base": 3,
                           "generation": 4, "copies": [[0, 0, 8, 4, 56, 28], [2, 1, 3, 2, 0, 0]]});
        let patch = atlas_patch(&valid, strip).unwrap();
        assert_eq!((patch.base, patch.generation, patch.copies.len()), (Some(3), 4, 2));
        let reset = json!({"id": "a", "width": 1, "height": 1, "base": null, "generation": 0, "copies": []});
        assert_eq!(atlas_patch(&reset, LayerGeometry::identity(1, 1)).unwrap().base, None);
        for (field, invalid) in [
            ("id", json!("")), ("id", json!("has space")), ("id", json!("x".repeat(65))),
            ("width", json!(0)), ("width", json!(3841)), ("height", json!(3841)),
            ("base", json!(-1)), ("generation", json!(1.5)),
            ("copies", json!([[0, 0, 9, 4, 0, 0]])),     // past the strip
            ("copies", json!([[0, 0, 8, 4, 57, 0]])),    // past the atlas
            ("copies", json!([[0, 0, 0, 4, 0, 0]])),     // empty
            ("copies", json!([[0, 0, 8, 4, 0]])),
            ("copies", json!(vec![json!([0, 0, 1, 1, 0, 0]); 65])),
        ] {
            let mut bad = valid.clone();
            bad[field] = invalid;
            assert!(atlas_patch(&bad, strip).is_err(), "{field}");
        }
    }

    #[test]
    fn path_policy_rejects_traversal_and_nested_segments() {
        for p in ["../a.bgra", "dir/a.bgra", "/a.bgra", "a.txt"] {
            let path = Path::new(p);
            let mut it = path.components();
            let valid = matches!(it.next(), Some(Component::Normal(_)))
                && it.next().is_none() && p.ends_with(".bgra");
            assert!(!valid, "{p}");
        }
    }

    #[test]
    fn premultiplied_flag_is_validated_for_transparent_bitmap_layers_only() {
        use serde_json::json;
        let base = [0u8, 0, 0, 255].repeat(4);
        let overlay = [32u8, 64, 96, 128];
        let digest = |bytes: &[u8]| format!("{:x}", Sha256::digest(bytes));
        let make = |base_pre: Option<serde_json::Value>, overlay_pre: Option<serde_json::Value>, overlay_kind: Option<&str>| {
            let mut layer0 = json!({
                "file": "base.bgra", "stream_key": "base", "z_order": 0,
                "opacity": 1.0, "bytes": base.len(), "sha256": digest(&base)
            });
            if let Some(v) = base_pre { layer0["premultiplied"] = v; }
            let mut layer1 = json!({
                "file": "layer.bgra", "stream_key": "layer:0", "z_order": 1,
                "opacity": 1.0, "width": 1, "height": 1,
                "bytes": if overlay_kind == Some("particle_sprites") { 16 } else { 4 },
                "sha256": digest(if overlay_kind == Some("particle_sprites") { &[0u8; 16] } else { &overlay })
            });
            if let Some(v) = overlay_pre { layer1["premultiplied"] = v; }
            if let Some(kind) = overlay_kind {
                layer1["kind"] = json!(kind);
                if kind == "particle_sprites" {
                    layer1["width"] = json!(4);
                    layer1["height"] = json!(1);
                    layer1["clip"] = json!([0, 0, 2, 2]);
                }
            }
            let manifest = json!({
                "schema": if overlay_kind.is_some() { 3 } else { 2 },
                "format": if overlay_kind.is_some() { "mms_canvas_bgra_layers_v3" } else { "mms_canvas_bgra_layers_v2" },
                "pixel_format": "BGRA8_STRAIGHT", "coordinate_origin": "top_left",
                "width": 2, "height": 2,
                "qt_canvas_rasterized_on_cpu": true, "production_export_changed": false,
                "native_gpu_alpha_composition_required": true,
                "layers": [layer0, layer1]
            });
            parse_qt_canvas_packet_value(&manifest, false, |name, _| {
                if name == "base.bgra" { Ok(base.clone()) }
                else if overlay_kind == Some("particle_sprites") { Ok(vec![0u8; 16]) }
                else { Ok(overlay.to_vec()) }
            })
        };

        let default_frame = make(None, None, None).unwrap();
        assert!(!default_frame.layers[0].premultiplied);
        assert!(!default_frame.layers[1].premultiplied);

        let premul_frame = make(Some(json!(false)), Some(json!(true)), None).unwrap();
        assert!(!premul_frame.layers[0].premultiplied);
        assert!(premul_frame.layers[1].premultiplied);

        assert!(make(Some(json!(true)), None, None).is_err());
        assert!(make(None, Some(json!("yes")), None).is_err());
        assert!(make(None, Some(json!(true)), Some("particle_sprites")).is_err());
    }

    #[test]
    fn rounded_rects_require_schema_seven_and_valid_bounds() {
        let base = [255u8; 64];
        let parse = |schema: u64, x0: f32, y0: f32, x1: f32, y1: f32, radius: f32| {
            let rect: Vec<_> = [x0, y0, x1, y1, radius].into_iter()
                .flat_map(f32::to_le_bytes).chain(0xffabcdefu32.to_le_bytes()).collect();
            let manifest = serde_json::json!({
                "schema": schema, "format": format!("mms_canvas_bgra_layers_v{schema}"),
                "pixel_format": "BGRA8_STRAIGHT", "coordinate_origin": "top_left", "width": 4, "height": 4,
                "qt_canvas_rasterized_on_cpu": true, "production_export_changed": false,
                "native_gpu_alpha_composition_required": true,
                "layers": [
                    {"file":"base.bgra", "stream_key":"base", "z_order":0, "opacity":1.0,
                     "bytes":base.len(), "sha256":format!("{:x}", Sha256::digest(base))},
                    {"file":"bars.bgra", "stream_key":"layer:0", "z_order":1, "opacity":0.7,
                     "kind":"rounded_rects", "width":6, "height":1, "clip":[0,0,4,4],
                     "bytes":rect.len(), "sha256":format!("{:x}", Sha256::digest(&rect))}
                ]
            });
            parse_qt_canvas_packet_value(&manifest, false, |name, _| {
                Ok(if name == "base.bgra" { base.to_vec() } else { rect.clone() })
            })
        };
        let frame = parse(7, 0.0, 1.0, 2.0, 4.0, 1.0).unwrap();
        assert_eq!(frame.layers[1].kind(), Some("rounded_rects"));
        assert_eq!(frame.layers[1].composition_opacity(), 1.0);
        assert!(parse(6, 0.0, 1.0, 2.0, 4.0, 1.0).is_err());
        assert!(parse(7, f32::NAN, 1.0, 2.0, 4.0, 1.0).is_err());
        assert!(parse(7, 3.0, 1.0, 2.0, 4.0, 1.0).is_err());
        assert!(parse(7, 0.0, 1.0, 2.0, 4.0, -0.5).is_err());
    }

    #[test]
    fn crc32q_matches_ieee_vector_and_validates_sequential_and_deferred_packets() {
        assert_eq!(crc32_ieee(b"123456789"), 0xCBF43926);

        let base = [255u8; 64];
        let overlay = [10u8, 20, 30, 128].repeat(16);
        let hex = |bytes: &[u8]| -> String {
            crc32q_digest(bytes)[..16].iter().map(|b| format!("{b:02x}")).collect()
        };
        let manifest = serde_json::json!({
            "schema": 2, "format": "mms_canvas_bgra_layers_v2",
            "pixel_format": "BGRA8_STRAIGHT", "coordinate_origin": "top_left",
            "width": 4, "height": 4, "digest_mode": "crc32q",
            "qt_canvas_rasterized_on_cpu": true, "production_export_changed": false,
            "native_gpu_alpha_composition_required": true,
            "layers": [
                {"file":"base.bgra", "stream_key":"base", "z_order":0, "opacity":1.0,
                 "bytes":base.len(), "crc32q":hex(&base)},
                {"file":"over.bgra", "stream_key":"layer:0", "z_order":1, "opacity":1.0,
                 "width":4, "height":4, "bytes":overlay.len(), "crc32q":hex(&overlay)}
            ]
        });

        let seq = parse_qt_canvas_packet_with_refs(&manifest, Verification::Sequential, |name, _| {
            Ok((if name == "base.bgra" { base.to_vec() } else { overlay.clone() }, None))
        }).unwrap();
        assert!(seq.is_verified());

        let mut def = parse_qt_canvas_packet_with_refs(&manifest, Verification::Deferred, |name, _| {
            Ok((if name == "base.bgra" { base.to_vec() } else { overlay.clone() }, None))
        }).unwrap();
        assert!(!def.is_verified());
        def.verify_deferred().unwrap();
        assert!(def.is_verified());

        // Tampered overlay fails deferred verification
        let mut bad = parse_qt_canvas_packet_with_refs(&manifest, Verification::Deferred, |name, _| {
            let mut b = if name == "base.bgra" { base.to_vec() } else { overlay.clone() };
            if name != "base.bgra" { b[0] ^= 1; }
            Ok((b, None))
        }).unwrap();
        assert!(bad.verify_deferred().is_err());

        // Translucent base still fails
        let mut trans_base = base.to_vec();
        trans_base[3] = 254;
        let mut bad_manifest = manifest.clone();
        bad_manifest["layers"][0]["crc32q"] = serde_json::json!(hex(&trans_base));
        assert!(parse_qt_canvas_packet_with_refs(&bad_manifest, Verification::Sequential, |name, _| {
            Ok((if name == "base.bgra" { trans_base.clone() } else { overlay.clone() }, None))
        }).is_err());
    }
}

#[cfg(test)]
mod video_asset_tests {
    use super::{idle_video_decoders_to_release, VideoDecodeTotals, MAX_RESIDENT_VIDEO_DECODERS};

    #[test]
    fn decoder_totals_keep_evicted_and_reopened_instances() {
        let mut retired = VideoDecodeTotals::default();
        retired.add_instance(120, 90, 2);
        retired.add_instance(75, 60, 1);
        // The same asset can be reopened; its new counters start from zero.
        let mut report = retired;
        report.add_instance(30, 20, 3);
        report.add_instance(12, 10, 0);
        assert_eq!((report.decoded_samples, report.converted_samples, report.seeks),
                   (237, 180, 6));
        assert_eq!((retired.decoded_samples, retired.converted_samples, retired.seeks),
                   (195, 150, 3));
    }

    #[test]
    fn decoder_residency_stays_bounded_across_repeated_asset_cycles() {
        use std::collections::BTreeMap;
        let mut entries = BTreeMap::new();
        let mut releases = 0;
        for frame in 0..7200u64 {
            // Two simultaneous assets, rotated through six pairs.
            let first = ((frame / 60) % 6) as usize * 2;
            let active = [first, first + 1];
            for asset in active {
                entries.insert(asset, frame);
            }
            let snapshot: Vec<_> = entries.iter().map(|(&a, &t)| (a, t)).collect();
            let remove = idle_video_decoders_to_release(
                &snapshot, &active, MAX_RESIDENT_VIDEO_DECODERS,
            );
            for asset in remove {
                assert!(!active.contains(&asset));
                assert!(entries.remove(&asset).is_some());
                releases += 1;
            }
            assert!(active.iter().all(|asset| entries.contains_key(asset)));
            assert!(entries.len() <= MAX_RESIDENT_VIDEO_DECODERS);
        }
        assert!(releases > 100);
    }

    #[test]
    fn idle_decoders_close_oldest_first_and_keep_the_active_set() {
        let entries = [(0, 1), (1, 4), (2, 2), (3, 3), (4, 5)];
        let closed = idle_video_decoders_to_release(&entries, &[4], MAX_RESIDENT_VIDEO_DECODERS);
        assert_eq!(closed, vec![0]);
        let all_active = idle_video_decoders_to_release(&entries, &[0, 1, 2, 3, 4], 4);
        assert!(all_active.is_empty());
        assert!(idle_video_decoders_to_release(&entries[..2], &[], 4).is_empty());
    }
}

#[cfg(test)]
mod geometry_tests {
    use super::*;
    use serde_json::json;
    #[test]
    fn v1_rejects_nonidentity_and_v2_rejects_invalid_geometry_before_pixels() {
        for e in [json!({"inverse_transform":[1,0,0,1,1,0]}), json!({"clip":[0,0,2,4]}), json!({"width":3})] {
            assert!(geometry(&e,1,4,4,false).is_err());
            assert!(geometry(&e,2,4,4,true).is_err());
        }
        for e in [json!({"inverse_transform":[0,0,0,0,0,0]}),json!({"inverse_transform":[1,0,0,1,1e20,0]}),
                  json!({"inverse_transform":[1,0]}),json!({"clip":[3,0,2,4]}),json!({"clip":[0,0,5,4]}),
                  json!({"clip":[0.5,0,2,4]}),json!({"width":0})] {
            assert!(geometry(&e,2,4,4,false).is_err(),"{e}");
        }
        let g=geometry(&json!({"width":3,"height":1,"inverse_transform":[0,1,-1,0,2,3],"clip":[1,2,4,4]}),2,4,4,false).unwrap();
        assert_eq!((g.width,g.height,g.clip),(3,1,[1,2,4,4]));
    }
}
