//! Persistent, bounded-memory Qt Canvas -> D3D11 -> NVENC H.264 export.
//!
//! Production uses --input-format binary-v1 (bounded MMSB frames on stdin).
//! Legacy CLI defaults to one UTF-8 MANIFEST PATH per line. Caller produces the
//! *complete* playlist's native BGRA manifests in sequential CFR order.
//! The process owns ONE D3D11/NVENC session and streams packets to disk.
//! It does not hold an entire video, all source packets or PTS arrays in RAM.
//! Cancellation: close/terminate the child; an incomplete .h264.part file is
//! removed on clean errors. A killed process may leave the .part file.
//!
//! Qt still rasterizes text and effect layers on CPU. This is the GPU
//! composition/encode backend, not a native replacement for Qt painting.
#![recursion_limit = "256"]

use std::io::BufRead;

const MAX_MANIFEST_LINE_BYTES: usize = 4096;
const MAX_EXPORT_SECONDS: f64 = 24.0 * 3600.0;
const MAX_EXPORT_FPS: u32 = 240;

fn read_manifest_line<R: BufRead>(reader: &mut R) -> Result<Option<String>, String> {
    let mut bytes = Vec::with_capacity(256);
    loop {
        let available = reader.fill_buf()
            .map_err(|e| format!("Cannot read native frame stream: {e}"))?;
        if available.is_empty() {
            return if bytes.is_empty() { Ok(None) }
                else { Err("Native frame path is not newline terminated".into()) };
        }
        let newline_at = available.iter().position(|&item| item == b'\n');
        let consumed = newline_at.map_or(available.len(), |index| index + 1);
        if bytes.len().saturating_add(consumed) > MAX_MANIFEST_LINE_BYTES {
            return Err("Native frame manifest path is too long".into());
        }
        bytes.extend_from_slice(&available[..consumed]);
        reader.consume(consumed);
        if newline_at.is_some() {
            bytes.pop(); // LF
            if bytes.last() == Some(&b'\r') { bytes.pop(); }
            let line = String::from_utf8(bytes)
                .map_err(|_| "Native frame path is not valid UTF-8")?;
            if line.trim().is_empty() || line.chars().any(|c| c == '\0') {
                return Err("Native frame path cannot be empty or contain NUL".into());
            }
            return Ok(Some(line));
        }
    }
}

#[derive(Clone, Copy, Debug)]
struct FrameClock {
    expected: u64,
    submitted: u64,
    completed: u64,
}

impl FrameClock {
    fn new(expected: u64, fps: u32, seconds: f64) -> Result<Self, String> {
        if !(1..=MAX_EXPORT_FPS).contains(&fps)
            || !seconds.is_finite() || !(0.0..=MAX_EXPORT_SECONDS).contains(&seconds)
            || seconds <= 0.0
        {
            return Err("Native export needs 1..240 FPS and 0..24 hours".into());
        }
        let calculated = (seconds * f64::from(fps) - 1e-9).ceil() as u64;
        if calculated == 0 || expected != calculated {
            return Err(format!(
                "Expected CFR frames {expected} differ from duration/FPS {calculated}"
            ));
        }
        Ok(Self { expected, submitted: 0, completed: 0 })
    }

    fn next_submission(&mut self) -> Result<i64, String> {
        if self.submitted >= self.expected {
            return Err("More Canvas source frames than the compiled timeline".into());
        }
        let pts = i64::try_from(self.submitted)
            .map_err(|_| "Native export PTS overflow")?;
        self.submitted += 1;
        Ok(pts)
    }

    fn confirm_encoded(&mut self, pts: u64) -> Result<(), String> {
        if pts != self.completed || self.completed >= self.submitted {
            return Err("Native export lost, reordered or duplicated an NVENC frame".into());
        }
        self.completed += 1;
        Ok(())
    }

    fn finish(self) -> Result<(), String> {
        if self.submitted != self.expected || self.completed != self.expected {
            return Err(format!(
                "Incomplete native export: {} submitted, {} encoded, {} required",
                self.submitted, self.completed, self.expected
            ));
        }
        Ok(())
    }
}

#[cfg(not(windows))]
fn main() {
    eprintln!("Native streaming D3D11/NVENC export requires Windows");
    std::process::exit(2);
}

#[cfg(windows)]
mod windows_export {
    use super::{read_manifest_line, FrameClock, MAX_EXPORT_FPS};
    use music_motion_gpu_core::d3d11_bgra_video::{
        NativeBgraNv12VideoProcessor, NativeCanvasBgraLayer,
    };
    use music_motion_gpu_core::d3d11_frame_pool::NativeNv12FramePool;
    use music_motion_gpu_core::d3d11_nvenc_registration::NativeNvencRegistrationSession;
    use music_motion_gpu_core::d3d11_ffmpeg_encoder::FfmpegPipeEncoder;
    use music_motion_gpu_core::d3d11_flatten::{CanvasLayerFlattener, ScreenEffectSpec};
    use music_motion_gpu_core::qt_canvas_packet::{
        idle_video_decoders_to_release, load_qt_canvas_packet, CanvasPacketFrame, VideoRequest, VideoDecodeTotals,
        CANVAS_PACKET_SCHEMAS, MAX_RESIDENT_VIDEO_DECODERS, MAX_VIDEO_ASSETS,
    };
    use music_motion_gpu_core::canvas_stream::{
        read_frame, read_frame_reuse, read_frame_adaptive, read_frame_adaptive_slice, read_frame_parallel,
        read_frame_detached, read_frame_detached_slice, DetachedPreviousPlanes,
    };
    use std::sync::mpsc::{self, Receiver, Sender};
    use std::thread::JoinHandle;
    use music_motion_gpu_core::resident_layer_cache::ResidentLayerCache;
    use music_motion_gpu_core::d3d11_affine::AffineLayerRenderer;
    use music_motion_gpu_core::d3d11_video_source::{GpuVideoSource, VideoDecodeRuntime};
    use music_motion_gpu_core::d3d11_sw_video_source::SwVideoSource;
    use std::collections::{HashMap, HashSet};
    use serde_json::{json, Value};
    use sha2::{Digest, Sha256};
    use std::collections::VecDeque;
    use std::env;
    use std::fs::{self, File, OpenOptions};
    use std::io::{self, BufWriter, Read, Write};
    use std::path::{Path, PathBuf};
    use std::time::{Duration, Instant};
    use windows::core::{HSTRING, Interface, PCWSTR};
    use std::os::windows::ffi::OsStrExt;
    use windows::Win32::Storage::FileSystem::{MoveFileExW, MOVE_FILE_FLAGS};
    use windows::Win32::Foundation::CloseHandle;
    use windows::Win32::Graphics::Direct3D11::{ID3D11Texture2D, ID3D11RenderTargetView};
    use windows::Win32::Graphics::Dxgi::{
        CreateDXGIFactory1, IDXGIAdapter1, IDXGIFactory1, DXGI_ADAPTER_FLAG_SOFTWARE, DXGI_ERROR_NOT_FOUND,
    };
    use windows::Win32::System::Memory::{
        MapViewOfFile, OpenFileMappingW, UnmapViewOfFile, FILE_MAP_READ,
        MEMORY_MAPPED_VIEW_ADDRESS,
    };

    const SHARED_PACKET_CAPACITY: usize = 32 * 1024 * 1024;
    // Eight full 3840x2160 BGRA planes plus the bounded manifest/header.
    const MAX_SHARED_PACKET_CAPACITY: usize = 3840 * 2160 * 4 * 8 + 2 * 1024 * 1024;
    const MAX_SHARED_PACKET_SLOTS: usize = 4;

    struct SharedPacketMap(MEMORY_MAPPED_VIEW_ADDRESS);

    impl SharedPacketMap {
        fn open(name: &str, capacity: usize) -> Result<Self, String> {
            let handle = unsafe { OpenFileMappingW(FILE_MAP_READ.0, false, &HSTRING::from(name)) }
                .map_err(|e| format!("Cannot open shared Canvas packet mapping: {e}"))?;
            let view = unsafe { MapViewOfFile(handle, FILE_MAP_READ, 0, 0, capacity) };
            let map_error = view.Value.is_null().then(io::Error::last_os_error);
            let _ = unsafe { CloseHandle(handle) };
            if let Some(error) = map_error {
                return Err(format!("Cannot map shared Canvas packet: {error}"));
            }
            Ok(Self(view))
        }
    }

    impl Drop for SharedPacketMap {
        fn drop(&mut self) {
            let _ = unsafe { UnmapViewOfFile(self.0) };
        }
    }

    #[derive(Clone, Copy, PartialEq, Eq, Debug)]
    enum EncoderMode {
        /// NVENC on NVIDIA; otherwise (or if NVENC cannot open) FFmpeg.
        Auto,
        Nvenc,
        Ffmpeg,
    }

    #[derive(Clone, Copy, PartialEq, Eq, Debug)]
    enum CompositorMode {
        /// Direct video processor conversion for a single layer without
        /// effects, otherwise the shader compositor.
        Auto,
        Shader,
    }

    impl CompositorMode {
        /// Whether the video processor may read the layers without the shader.
        ///
        /// It averages the chroma of each 2x2 block before applying alpha, so
        /// the colour stored in transparent pixels leaks into a blended layer's
        /// edge as a tinted line. It must only convert finished opaque frames.
        pub(super) fn skips_shader(self, layers: usize, has_effects: bool) -> bool {
            self == Self::Auto && layers == 1 && !has_effects
        }
    }

    #[derive(Clone, Copy, PartialEq, Eq, Debug)]
    enum CompositorBackend {
        /// Hardware D3D11 GPU first; fall back to WARP only when allowed.
        Auto,
        /// Hardware D3D11 GPU only (default for strict hardware verification).
        Gpu,
        /// Explicit Direct3D 11 WARP software compositing (CPU fallback).
        Warp,
    }

    #[derive(Clone, Copy)]
    struct EncoderOptions {
        width: u32,
        height: u32,
        fps: u32,
        slots: usize,
        nvenc_preset: u8,
        nvenc_cq: u8,
        adapter_luid: Option<u64>,
        encoder: EncoderMode,
        compositor: CompositorMode,
        compositor_backend: CompositorBackend,
    }

    /// FFmpeg executable plus the output options selecting its H.264 encoder.
    #[derive(Clone)]
    struct FfmpegEncoderConfig {
        executable: PathBuf,
        arguments: Vec<String>,
    }

    struct Options {
        encoding: EncoderOptions,
        frames: u64,
        seconds: f64,
        video: PathBuf,
        report: PathBuf,
        binary: bool,
        binary_v2: bool,
        binary_v3: bool,
        shared_packet_map: Option<String>,
        parallel_packet_validation: bool,
        experimental_video_blur_cache: bool,
        /// Shared-map only: acknowledge a packet once its planes are owned,
        /// so the producer writes the next packet during upload and encode.
        screen_effects: Vec<ScreenEffectSpec>,
        early_packet_ack: bool,
        /// Rotating shared views `<map>.<n>` so the producer writes frame N+1
        /// while the reader thread decodes frame N. 1 keeps the single view.
        shared_packet_slots: usize,
        shared_packet_capacity: usize,
        video_sources: Vec<PathBuf>,
        ffmpeg: Option<FfmpegEncoderConfig>,
    }

    enum Command {
        Probe(EncoderOptions, Vec<PathBuf>, Option<FfmpegEncoderConfig>),
        Export(Options),
    }

    fn parse_options(mut arguments: impl Iterator<Item = String>) -> Result<Command, String> {
        let mut width = None;
        let mut height = None;
        let mut fps = None;
        let mut frames = None;
        let mut seconds = None;
        let mut slots = 2usize;
        let mut video = None;
        let mut report = None;
        let mut binary = false;
        let mut binary_v2 = false;
        let mut binary_v3 = false;
        let mut shared_packet_map = None;
        let mut parallel_packet_validation = false;
        let mut experimental_video_blur_cache = false;
        let mut screen_effects: Vec<ScreenEffectSpec> = Vec::new();
        let mut early_packet_ack = false;
        let mut shared_packet_slots = 1usize;
        let mut shared_packet_capacity = SHARED_PACKET_CAPACITY;
        let mut nvenc_preset = 3;
        let mut nvenc_cq = 0;
        let mut adapter_luid = None;
        let mut probe = false;
        let mut video_sources = Vec::new();
        let mut encoder = EncoderMode::Auto;
        let mut compositor = CompositorMode::Auto;
        let mut compositor_backend = CompositorBackend::Gpu;
        let mut ffmpeg_path = None;
        let mut ffmpeg_arguments: Option<Vec<String>> = None;
        while let Some(option) = arguments.next() {
            let value = arguments.next()
                .ok_or_else(|| format!("Missing value for {option}"))?;
            match option.as_str() {
                "--width" => width = Some(value.parse::<u32>()
                    .map_err(|_| "Invalid width")?),
                "--height" => height = Some(value.parse::<u32>()
                    .map_err(|_| "Invalid height")?),
                "--fps" => fps = Some(value.parse::<u32>()
                    .map_err(|_| "Invalid FPS")?),
                "--probe" if value == "1" => probe = true,
                "--video-source" => {
                    if video_sources.len() >= MAX_VIDEO_ASSETS {
                        return Err(format!(
                            "Native export accepts at most {MAX_VIDEO_ASSETS} video assets"
                        ));
                    }
                    video_sources.push(PathBuf::from(value));
                }
                "--adapter-luid" => adapter_luid = Some(value.parse::<u64>()
                    .map_err(|_| "Invalid GPU adapter LUID")?),
                "--expected-frames" => frames = Some(value.parse::<u64>()
                    .map_err(|_| "Invalid expected frame count")?),
                "--duration-seconds" => seconds = Some(value.parse::<f64>()
                    .map_err(|_| "Invalid duration")?),
                "--slots" => slots = value.parse::<usize>()
                    .map_err(|_| "Invalid NV12 frame pool slot count")?,
                "--video-output" => video = Some(PathBuf::from(value)),
                "--output" => report = Some(PathBuf::from(value)),
                "--shared-packet-map" => shared_packet_map = Some(value),
                "--parallel-packet-validation" if value == "1" => parallel_packet_validation = true,
                "--experimental-video-blur-cache" if value == "1" => experimental_video_blur_cache = true,
                "--side-flash" => {
                    let parsed = serde_json::from_str::<Vec<[u8; 7]>>(&value)
                        .map_err(|e| format!("Invalid side flash settings: {e}"))?;
                    if parsed.iter().flatten().any(|&x| x > 100) {
                        return Err("Side flash controls must be in 0..100".into());
                    }
                    screen_effects.extend(
                        parsed.into_iter().map(|params| ScreenEffectSpec::SideFlash { params })
                    );
                }
                "--screen-effects" => {
                    screen_effects.extend(ScreenEffectSpec::parse_json_list(&value)?);
                }
                "--early-packet-ack" if value == "1" => early_packet_ack = true,
                "--shared-packet-slots" => shared_packet_slots = value.parse::<usize>().ok()
                    .filter(|n| (1..=MAX_SHARED_PACKET_SLOTS).contains(n))
                    .ok_or("Shared Canvas packet slots must be 1..4")?,
                "--shared-packet-capacity" => shared_packet_capacity = value.parse::<usize>().ok()
                    .filter(|n| (SHARED_PACKET_CAPACITY..=MAX_SHARED_PACKET_CAPACITY).contains(n))
                    .ok_or("Invalid shared Canvas packet capacity")?,
                "--nvenc-preset" => nvenc_preset = match value.as_str() {
                    "p1" => 1,
                    "p3" => 3,
                    "p5" => 5,
                    _ => return Err("NVENC preset must be p1, p3 or p5".into()),
                },
                "--nvenc-cq" => nvenc_cq = value.parse::<u8>().ok()
                    .filter(|cq| *cq <= 51).ok_or("NVENC quality must be between 0 and 51")?,
                "--encoder" => encoder = match value.as_str() {
                    "auto" => EncoderMode::Auto,
                    "nvenc" => EncoderMode::Nvenc,
                    "ffmpeg" => EncoderMode::Ffmpeg,
                    _ => return Err("Encoder must be auto, nvenc or ffmpeg".into()),
                },
                "--compositor" => compositor = match value.as_str() {
                    "auto" => CompositorMode::Auto,
                    "shader" => CompositorMode::Shader,
                    _ => return Err("Compositor must be auto or shader".into()),
                },
                "--compositor-backend" => compositor_backend = match value.as_str() {
                    "auto" => CompositorBackend::Auto,
                    "gpu" => CompositorBackend::Gpu,
                    "warp" => CompositorBackend::Warp,
                    _ => return Err("Compositor backend must be auto, gpu or warp".into()),
                },
                "--ffmpeg" => ffmpeg_path = Some(PathBuf::from(value)),
                "--ffmpeg-encoder-args" => ffmpeg_arguments = Some(
                    serde_json::from_str::<Vec<String>>(&value)
                        .map_err(|_| "FFmpeg encoder arguments must be a JSON string array")?,
                ),
                "--input-format" => match value.as_str() {
                    "binary-v1" => binary = true,
                    "binary-v2" => { binary = true; binary_v2 = true; },
                    "binary-v3" => { binary = true; binary_v3 = true; },
                    "manifest" => binary = false,
                    _ => return Err("Unsupported frame input format".into()),
                },
                _ => return Err(format!("Unknown native export option: {option}")),
            }
        }
        let encoding = EncoderOptions {
            width: width.ok_or("Missing --width")?,
            height: height.ok_or("Missing --height")?,
            fps: fps.ok_or("Missing --fps")?,
            slots,
            nvenc_preset,
            nvenc_cq,
            adapter_luid,
            encoder,
            compositor,
            compositor_backend,
        };
        let ffmpeg = match (ffmpeg_path, ffmpeg_arguments) {
            (Some(executable), Some(arguments)) => Some(FfmpegEncoderConfig { executable, arguments }),
            (None, None) => None,
            _ => return Err("--ffmpeg and --ffmpeg-encoder-args must be given together".into()),
        };
        if encoding.encoder == EncoderMode::Ffmpeg && ffmpeg.is_none() {
            return Err("The FFmpeg encoder needs --ffmpeg and --ffmpeg-encoder-args".into());
        }
        if encoding.width < 64 || encoding.width > 3840
            || encoding.height < 64 || encoding.height > 3840
            || u64::from(encoding.width) * u64::from(encoding.height) > 3840 * 2160
            || encoding.width % 2 != 0 || encoding.height % 2 != 0
            || !(2..=8).contains(&encoding.slots)
        {
            return Err("Production D3D11 needs even dimensions up to 4K (3840x2160 or 2160x3840) and 2..8 slots".into());
        }
        if !(1..=MAX_EXPORT_FPS).contains(&encoding.fps) {
            return Err("Invalid native export FPS".into());
        }
        if probe {
            return Ok(Command::Probe(encoding, video_sources, ffmpeg));
        }
        let options = Options {
            encoding,
            frames: frames.ok_or("Missing --expected-frames")?,
            seconds: seconds.ok_or("Missing --duration-seconds")?,
            video: video.ok_or("Missing --video-output")?,
            report: report.ok_or("Missing --output")?,
            binary,
            binary_v2,
            binary_v3,
            shared_packet_map,
            parallel_packet_validation,
            experimental_video_blur_cache,
            screen_effects,
            early_packet_ack,
            shared_packet_slots,
            shared_packet_capacity,
            video_sources,
            ffmpeg,
        };
        FrameClock::new(options.frames, encoding.fps, options.seconds)?;
        if options.shared_packet_map.is_some() && !options.binary {
            return Err("Shared Canvas packets require a binary input format".into());
        }
        if options.early_packet_ack && (options.shared_packet_map.is_none()
            || !(options.binary_v2 || options.binary_v3)) {
            return Err("Early packet acknowledgement requires a shared binary-v2/v3 Canvas packet map".into());
        }
        if options.shared_packet_slots > 1 && !options.early_packet_ack {
            return Err("Multiple shared Canvas packet slots require the pipelined reader".into());
        }
        if options.parallel_packet_validation && !(options.binary_v2 || options.binary_v3) {
            return Err("Parallel Canvas validation requires binary-v2 or binary-v3 input".into());
        }
        let video_extension = options.video.extension().and_then(|value| value.to_str());
        if !matches!(video_extension, Some("h264" | "hevc"))
            || options.report.extension().and_then(|x| x.to_str()) != Some("json")
            || options.video == options.report
        {
            return Err("Native export needs distinct .h264 or .hevc video and .json report paths".into());
        }
        if options.video.exists() || options.report.exists()
            || options.report.with_extension("json.part").exists()
        {
            return Err("Native export refuses to overwrite an existing video, report or report staging file".into());
        }
        Ok(Command::Export(options))
    }

    enum VideoEncoder {
        Nvenc(NativeNvencRegistrationSession),
        Ffmpeg(FfmpegPipeEncoder),
    }

    impl VideoEncoder {
        fn name(&self) -> String {
            match self {
                Self::Nvenc(_) => "nvenc".into(),
                Self::Ffmpeg(encoder) => format!("ffmpeg:{}", encoder.codec),
            }
        }
    }

    struct EncoderResources {
        encoder: VideoEncoder,
        affine: AffineLayerRenderer,
        flattener: CanvasLayerFlattener,
        processor: Option<NativeBgraNv12VideoProcessor>,
        pool: NativeNv12FramePool,
        adapter_luid: u64,
        compositor_backend: &'static str,
    }

    enum VideoSourceDecoder<'runtime> {
        Gpu(GpuVideoSource<'runtime>),
        Sw(SwVideoSource),
    }

    impl<'runtime> VideoSourceDecoder<'runtime> {
        fn luma(&self) -> [f32; 3] {
            match self {
                Self::Gpu(d) => d.luma,
                Self::Sw(d) => d.luma,
            }
        }
        fn decoded_frames(&self) -> u64 {
            match self {
                Self::Gpu(d) => d.decoded_frames,
                Self::Sw(d) => d.decoded_frames,
            }
        }
        fn converted_frames(&self) -> u64 {
            match self {
                Self::Gpu(d) => d.converted_frames,
                Self::Sw(d) => d.converted_frames,
            }
        }
        fn seeks(&self) -> u64 {
            match self {
                Self::Gpu(d) => d.seeks,
                Self::Sw(d) => d.seeks,
            }
        }
        fn frame_with_limit(
            &mut self, time_100ns: i64, limit_100ns: Option<i64>,
        ) -> Result<Option<(&ID3D11Texture2D, i64)>, String> {
            match self {
                Self::Gpu(d) => d.frame_with_limit(time_100ns, limit_100ns),
                Self::Sw(d) => d.frame_with_limit(time_100ns, limit_100ns),
            }
        }
    }

    struct VideoLayer<'runtime> {
        decoder: VideoSourceDecoder<'runtime>,
        texture: ID3D11Texture2D,
        view: ID3D11RenderTargetView,
        clip: [u32; 4],
        placement: VideoRequest,
        last_pts: Option<i64>,
        last_used: u64,
    }

    /// Hardware adapters in preference order: NVIDIA first (NVENC), then
    /// other GPUs by dedicated video memory (discrete before integrated).
    fn hardware_adapters(selected: Option<u64>) -> Result<Vec<(IDXGIAdapter1, u32, u64)>, String> {
        let factory: IDXGIFactory1 = unsafe { CreateDXGIFactory1() }
            .map_err(|e| format!("Cannot enumerate DXGI adapters: {e}"))?;
        let mut adapters = Vec::new();
        for index in 0.. {
            let adapter = match unsafe { factory.EnumAdapters1(index) } {
                Ok(adapter) => adapter,
                Err(error) if error.code() == DXGI_ERROR_NOT_FOUND => break,
                Err(error) => return Err(format!("DXGI adapter enumeration failed: {error}")),
            };
            let desc = unsafe { adapter.GetDesc1() }
                .map_err(|e| format!("Cannot identify DXGI adapter {index}: {e}"))?;
            let luid = (u64::from(desc.AdapterLuid.HighPart as u32) << 32)
                | u64::from(desc.AdapterLuid.LowPart);
            // 0x1414 = Microsoft Basic Render Driver (software).
            if desc.Flags & DXGI_ADAPTER_FLAG_SOFTWARE.0 as u32 != 0 || desc.VendorId == 0x1414
                || selected.is_some_and(|wanted| wanted != luid)
            {
                continue;
            }
            adapters.push((adapter, desc.VendorId, luid, desc.DedicatedVideoMemory));
        }
        adapters.sort_by_key(|(_, vendor, _, memory)| (*vendor != NVIDIA_VENDOR_ID, std::cmp::Reverse(*memory)));
        Ok(adapters.into_iter().map(|(adapter, vendor, luid, _)| (adapter, vendor, luid)).collect())
    }

    const NVIDIA_VENDOR_ID: u32 = 0x10de;

    fn available_hardware_adapters_json() -> Vec<Value> {
        let Ok(factory) = (unsafe { CreateDXGIFactory1::<IDXGIFactory1>() }) else {
            return Vec::new();
        };
        let mut result = Vec::new();
        for index in 0.. {
            let adapter = match unsafe { factory.EnumAdapters1(index) } {
                Ok(adapter) => adapter,
                Err(_) => break,
            };
            let Ok(desc) = (unsafe { adapter.GetDesc1() }) else {
                continue;
            };
            if desc.Flags & DXGI_ADAPTER_FLAG_SOFTWARE.0 as u32 != 0 || desc.VendorId == 0x1414 {
                continue;
            }
            let len = desc.Description.iter().position(|&c| c == 0).unwrap_or(desc.Description.len());
            let name = String::from_utf16_lossy(&desc.Description[..len]);
            let luid = (u64::from(desc.AdapterLuid.HighPart as u32) << 32)
                | u64::from(desc.AdapterLuid.LowPart);
            result.push(json!({
                "name": name,
                "vendor_id": desc.VendorId,
                "device_id": desc.DeviceId,
                "luid": luid,
                "dedicated_video_memory_mb": desc.DedicatedVideoMemory / (1024 * 1024),
            }));
        }
        result
    }

    fn open_warp_encoder(options: EncoderOptions, ffmpeg: Option<&FfmpegEncoderConfig>) -> Result<EncoderResources, String> {
        if options.encoder == EncoderMode::Nvenc {
            return Err("NVENC hardware encoding cannot be used with WARP software compositing".into());
        }
        let config = ffmpeg.ok_or("WARP software compositing requires an FFmpeg encoder configuration")?;
        let pool = NativeNv12FramePool::new_warp(options.width, options.height, options.slots)?;
        let encoder = VideoEncoder::Ffmpeg(FfmpegPipeEncoder::new_bgra(
            &pool, options.fps, &config.executable, &config.arguments,
        )?);
        let affine = AffineLayerRenderer::new(&pool)?;
        let flattener = CanvasLayerFlattener::new(&pool)?;
        Ok(EncoderResources {
            encoder, affine, flattener, processor: None, pool,
            adapter_luid: 0,
            compositor_backend: "warp",
        })
    }

    fn open_encoder(options: EncoderOptions, ffmpeg: Option<&FfmpegEncoderConfig>) -> Result<EncoderResources, String> {
        if options.compositor_backend == CompositorBackend::Warp {
            return open_warp_encoder(options, ffmpeg);
        }
        let adapters = hardware_adapters(options.adapter_luid)?;
        let mut errors = Vec::new();
        for (adapter, vendor, luid) in adapters {
            let opened: Result<EncoderResources, String> = (|| {
                let adapter = adapter.cast().map_err(|e| format!("Cannot open DXGI adapter: {e}"))?;
                let pool = NativeNv12FramePool::new_for_adapter(
                    options.width, options.height, options.slots, Some(&adapter),
                )?;
                let nvenc = if vendor == NVIDIA_VENDOR_ID && options.encoder != EncoderMode::Ffmpeg {
                    Some(NativeNvencRegistrationSession::new_for_pool_with_encoding(
                        &pool, options.fps, options.nvenc_preset, options.nvenc_cq,
                    ))
                } else {
                    None
                };
                let encoder = match (nvenc, ffmpeg) {
                    (Some(Ok(session)), _) => VideoEncoder::Nvenc(session),
                    (Some(Err(error)), Some(config)) if options.encoder == EncoderMode::Auto => {
                        eprintln!("NVENC unavailable ({error}); using FFmpeg H.264 encoding");
                        VideoEncoder::Ffmpeg(FfmpegPipeEncoder::new(&pool, options.fps, &config.executable, &config.arguments)?)
                    }
                    (Some(Err(error)), _) => return Err(error),
                    (None, Some(config)) if options.encoder != EncoderMode::Nvenc => VideoEncoder::Ffmpeg(
                        FfmpegPipeEncoder::new(&pool, options.fps, &config.executable, &config.arguments)?,
                    ),
                    (None, _) => return Err("This GPU has no NVENC and no FFmpeg encoder was configured".into()),
                };
                let processor = Some(NativeBgraNv12VideoProcessor::new_for_pool(&pool)?);
                let affine = AffineLayerRenderer::new(&pool)?;
                let flattener = CanvasLayerFlattener::new(&pool)?;
                Ok(EncoderResources {
                    encoder, affine, flattener, processor, pool, adapter_luid: luid,
                    compositor_backend: "gpu",
                })
            })();
            match opened {
                Ok(resources) => return Ok(resources),
                Err(error) => errors.push(format!("GPU adapter {luid} (vendor {vendor:04x}) could not start: {error}")),
            }
        }
        if options.compositor_backend == CompositorBackend::Auto
            && options.encoder != EncoderMode::Nvenc
            && ffmpeg.is_some()
        {
            match open_warp_encoder(options, ffmpeg) {
                Ok(resources) => return Ok(resources),
                Err(warp_err) => errors.push(format!("WARP software fallback could not start: {warp_err}")),
            }
        }
        Err(if errors.is_empty() {
            if options.adapter_luid.is_some() { "The selected GPU is no longer available".to_owned() }
            else { "No hardware GPU with Direct3D 11 was found".to_owned() }
        } else {
            errors.join("; ")
        })
    }

    // Both paths are in the same canonical parent, including Windows
    // extended-length paths. Omitting REPLACE_EXISTING makes the filesystem
    // operation itself reject collisions, not a racy exists/rename pair.
    fn publish_without_replace(source: &Path, target: &Path) -> Result<(), String> {
        fn wide(path: &Path) -> Result<Vec<u16>, String> {
            let mut value: Vec<u16> = path.as_os_str().encode_wide().collect();
            if value.contains(&0) {
                return Err("Native output path contains NUL".into());
            }
            value.push(0);
            Ok(value)
        }
        let source = wide(source)?;
        let target = wide(target)?;
        unsafe { MoveFileExW(PCWSTR(source.as_ptr()), PCWSTR(target.as_ptr()), MOVE_FILE_FLAGS(0)) }
            .map_err(|e| format!("Cannot publish native output without replacement: {e}"))
    }

    /// A report is the completion marker, never a partially written JSON.
    /// On ordinary errors only a staging name created by this invocation
    /// is cleaned up; a competing final report is never replaced.
    fn publish_report(report: &Path, result: &Value) -> Result<(), String> {
        let text = serde_json::to_string_pretty(result)
            .map_err(|e| format!("Cannot serialize GPU export report: {e}"))?;
        let parent = report.parent().filter(|p| !p.as_os_str().is_empty())
            .unwrap_or_else(|| Path::new("."));
        fs::create_dir_all(parent)
            .map_err(|e| format!("Cannot create report directory: {e}"))?;
        let parent = fs::canonicalize(parent)
            .map_err(|e| format!("Cannot resolve report directory: {e}"))?;
        let target = parent.join(report.file_name().ok_or("Native report filename missing")?);
        let partial = target.with_extension("json.part");
        let mut file = OpenOptions::new().write(true).create_new(true)
            .open(&partial)
            .map_err(|e| format!("Cannot create GPU export staging report: {e}"))?;
        let written = file.write_all(text.as_bytes())
            .and_then(|_| file.write_all(b"\n"))
            .and_then(|_| file.sync_all())
            .map_err(|e| format!("Cannot write GPU export staging report: {e}"));
        drop(file);
        let published = written.and_then(|_| publish_without_replace(&partial, &target));
        if published.is_err() {
            let _ = fs::remove_file(&partial);
        }
        published
    }

    /// Retains only a small buffered writer, never all NVENC packets in RAM.
    /// Rust Drop removes the staging file on every ordinary error path.
    struct StagedVideo {
        partial: PathBuf,
        target: PathBuf,
        owns_partial: bool,
        writer: Option<BufWriter<File>>,
        bytes_written: u64,
        digest: Sha256,
    }
    impl StagedVideo {
        fn open(video: &Path) -> Result<Self, String> {
            let parent = video.parent().filter(|p| !p.as_os_str().is_empty())
                .unwrap_or_else(|| Path::new("."));
            fs::create_dir_all(parent)
                .map_err(|e| format!("Cannot prepare native video folder: {e}"))?;
            let parent = fs::canonicalize(parent)
                .map_err(|e| format!("Cannot resolve native video folder: {e}"))?;
            let target = parent.join(video.file_name().ok_or("Native video filename missing")?);
            let extension = target.extension().and_then(|value| value.to_str())
                .filter(|value| *value == "h264" || *value == "hevc")
                .ok_or("Native video output must be .h264 or .hevc")?;
            let partial = target.with_extension(format!("{extension}.part"));
            let file = OpenOptions::new().write(true).create_new(true)
                .open(&partial)
                .map_err(|e| format!("Cannot create native H264 staging file: {e}"))?;
            Ok(Self {
                partial, target, owns_partial: true,
                writer: Some(BufWriter::with_capacity(256 * 1024, file)),
                bytes_written: 0,
                digest: Sha256::new(),
            })
        }
        fn write_packet(&mut self, packet: &[u8]) -> Result<(), String> {
            if packet.is_empty() { return Err("NVENC returned an empty H264 packet".into()); }
            let next_bytes = self.bytes_written.checked_add(packet.len() as u64)
                .ok_or("Native H264 output size overflow")?;
            self.writer.as_mut().ok_or("Native H264 writer closed")?
                .write_all(packet).map_err(|e| format!("Cannot write H264: {e}"))?;
            self.digest.update(packet);
            self.bytes_written = next_bytes;
            Ok(())
        }
        fn publish(&mut self) -> Result<String, String> {
            let mut writer = self.writer.take().ok_or("Native H264 writer missing")?;
            if let Err(error) = writer.flush() {
                // Do not let BufWriter::drop retry a failed flush.
                drop(writer.into_parts());
                return Err(format!("H264 flush failed: {error}"));
            }
            writer.get_ref().sync_all().map_err(|e| format!("H264 sync failed: {e}"))?;
            drop(writer);
            publish_without_replace(&self.partial, &self.target)?;
            self.owns_partial = false;
            Ok(format!("{:x}", std::mem::take(&mut self.digest).finalize()))
        }
    }
    impl Drop for StagedVideo {
        fn drop(&mut self) {
            if let Some(writer) = self.writer.take() {
                // Aborted exports need no final buffered write.
                drop(writer.into_parts());
            }
            if self.owns_partial {
                let _ = fs::remove_file(&self.partial);
            }
        }
    }

    #[derive(Default)]
    struct StageTimings {
        gpu_submit: f64,
        gpu_wait: f64,
        nvenc: f64,
        h264_write: f64,
        shared_packet_decode: f64,
    }

    fn consume(
        pool: &mut NativeNv12FramePool,
        encoder: &mut VideoEncoder,
        pending: &mut VecDeque<(usize, i64)>,
        writer: &mut StagedVideo,
        packet: &mut Vec<u8>,
        clock: &mut FrameClock,
        timings: &mut StageTimings,
    ) -> Result<(), String> {
        let &(slot, expected_pts) = pending.front().ok_or("No queued native video frame")?;
        let waiting = Instant::now();
        let ready = pool.wait_acquire_gpu_complete_ready(
            slot, expected_pts, Duration::from_secs(15),
        )?;
        timings.gpu_wait += waiting.elapsed().as_secs_f64();
        let encoding = Instant::now();
        let actual_pts = match encoder {
            VideoEncoder::Nvenc(session) => session.encode_gpu_complete_frame_into(&ready, packet)?,
            VideoEncoder::Ffmpeg(pipe) => {
                // Raw NV12 frames are consumed in order, so the frame's PTS is its index.
                pipe.encode(&ready.texture)?;
                expected_pts as u64
            }
        };
        timings.nvenc += encoding.elapsed().as_secs_f64();
        if actual_pts != expected_pts as u64 {
            return Err("NVENC picture presentation timestamp mismatch".into());
        }
        let writing = Instant::now();
        match encoder {
            VideoEncoder::Nvenc(_) => writer.write_packet(packet)?,
            VideoEncoder::Ffmpeg(pipe) => pipe.drain(&mut |bytes| writer.write_packet(bytes))?,
        }
        timings.h264_write += writing.elapsed().as_secs_f64();
        clock.confirm_encoded(actual_pts)?;
        drop(ready);
        pool.complete_encode(slot, expected_pts)?;
        pending.pop_front();
        Ok(())
    }

    // Both v2 and adaptive-LZ4 v3 can reference the immediately preceding
    // decoded frame; keep it alive after GPU submission until the next read.
    fn needs_previous_packet(binary_v2: bool, binary_v3: bool) -> bool {
        binary_v2 || binary_v3
    }

    fn read_binary_frame(
        input: &mut impl Read, index: u64,
        previous: Option<&mut CanvasPacketFrame>, options: &Options,
    ) -> Result<Option<CanvasPacketFrame>, String> {
        if options.parallel_packet_validation { read_frame_parallel(input, index, previous, options.binary_v3) }
        else if options.binary_v3 { read_frame_adaptive(input, index, previous) }
        else if options.binary_v2 { read_frame_reuse(input, index, previous) }
        else { read_frame(input, index) }
    }

    #[cfg(test)]
    fn read_shared_length(input: &mut impl Read) -> Result<Option<usize>, String> {
        read_shared_length_with(input, SHARED_PACKET_CAPACITY)
    }

    fn read_shared_length_with(input: &mut impl Read, capacity: usize) -> Result<Option<usize>, String> {
        let mut length = [0u8; 4];
        loop {
            match input.read(&mut length[..1]) {
                Ok(0) => return Ok(None),
                Ok(_) => break,
                Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
                Err(e) => return Err(format!("Shared packet length: {e}")),
            }
        }
        input.read_exact(&mut length[1..]).map_err(|e| format!("Truncated shared packet length: {e}"))?;
        let length = u32::from_le_bytes(length) as usize;
        if length > capacity {
            return Err("Shared Canvas packet exceeds mapping capacity".into());
        }
        Ok(Some(length))
    }

    fn next_input_frame(
        input: &mut std::io::StdinLock<'_>, index: u64,
        previous: Option<&mut CanvasPacketFrame>, options: &Options,
        mapping: Option<&SharedPacketMap>,
        timings: &mut StageTimings,
    ) -> Result<Option<CanvasPacketFrame>, String> {
        if let Some(mapping) = mapping {
            let Some(length) = read_shared_length_with(input, options.shared_packet_capacity)? else { return Ok(None); };
            if length == 0 {
                return read_binary_frame(input, index, previous, options)?
                    .map(Some).ok_or_else(|| "Missing inline Canvas packet".into());
            }
            // The sender publishes the length after writing the view and waits for
            // this frame's ACK. The parser returns only owned planes before ACK.
            let mut packet = unsafe { std::slice::from_raw_parts(mapping.0.Value.cast::<u8>(), length) };
            let started = Instant::now();
            let decoded = if options.binary_v3 {
                read_frame_adaptive_slice(&mut packet, index, previous, options.parallel_packet_validation)?
            } else {
                read_binary_frame(&mut packet, index, previous, options)?
            };
            timings.shared_packet_decode += started.elapsed().as_secs_f64();
            if !packet.is_empty() || decoded.is_none() {
                return Err("Shared Canvas packet length does not match the frame".into());
            }
            return Ok(decoded);
        }
        if options.binary {
            return read_binary_frame(input, index, previous, options);
        }
        read_manifest_line(input)?
            .map(|name| load_qt_canvas_packet(Path::new(&name))).transpose()
    }

    fn shared_slot_names(options: &Options) -> Vec<String> {
        let name = options.shared_packet_map.clone().unwrap_or_default();
        if options.shared_packet_slots <= 1 {
            vec![name]
        } else {
            (0..options.shared_packet_slots).map(|slot| format!("{name}.{slot}")).collect()
        }
    }

    /// Threads that check SHA-256 of decoded frames while the reader copies
    /// the next packets. One plane's hash is sequential, so consecutive
    /// frames are verified concurrently instead.
    fn verifier_threads() -> usize {
        std::thread::available_parallelism().map_or(2, |n| (n.get() / 4).clamp(2, 4))
    }

    type VerifiedFrame = Receiver<Result<CanvasPacketFrame, String>>;

    /// Reader thread: owns stdin and the shared views, copies every packet
    /// into owned planes with structural validation, acknowledges it (freeing
    /// its view for the producer) and queues its SHA-256 check on a verifier
    /// thread. The GPU/NVENC thread receives frames strictly in order and
    /// only after their verification succeeded; any failure ends the export
    /// before the frame is used.
    struct PipelinedInput {
        frames: Receiver<Result<VerifiedFrame, String>>,
        recycle: Sender<Vec<Vec<u8>>>,
        reader: Option<JoinHandle<(f64, u64)>>,
        verifiers: Vec<JoinHandle<()>>,
        verify_wait_seconds: f64,
    }

    impl PipelinedInput {
        fn spawn(options: &Options) -> Result<Self, String> {
            let names = shared_slot_names(options);
            let capacity = options.shared_packet_capacity;
            let expected = options.frames;
            let version = if options.binary_v3 { 3 } else { 2 };
            let threads = verifier_threads();
            // Bounded: at most `threads + 1` decoded frames wait for the GPU.
            let (sender, frames) = mpsc::sync_channel::<Result<VerifiedFrame, String>>(threads + 1);
            let (recycle, recycled) = mpsc::channel::<Vec<Vec<u8>>>();
            let mut jobs = Vec::with_capacity(threads);
            let mut verifiers = Vec::with_capacity(threads);
            for worker in 0..threads {
                let (job_sender, job_receiver) =
                    mpsc::channel::<(CanvasPacketFrame, mpsc::SyncSender<Result<CanvasPacketFrame, String>>)>();
                jobs.push(job_sender);
                verifiers.push(std::thread::Builder::new()
                    .name(format!("mms-canvas-verify-{worker}"))
                    .spawn(move || {
                        for (mut frame, reply) in job_receiver {
                            let _ = reply.send(frame.verify_deferred().map(|()| frame));
                        }
                    })
                    .map_err(|e| format!("Cannot start Canvas verifier thread: {e}"))?);
            }
            let reader = std::thread::Builder::new().name("mms-canvas-reader".into()).spawn(move || {
                let mut decode_seconds = 0.0;
                let mut pool_misses = 0u64;
                let outcome = (|| -> Result<(), String> {
                    let maps = names.iter().map(|name| SharedPacketMap::open(name, capacity))
                        .collect::<Result<Vec<_>, _>>()?;
                    let stdin = io::stdin();
                    let mut input = stdin.lock();
                    let mut previous = DetachedPreviousPlanes::new();
                    for index in 0..=expected {
                        for buffers in recycled.try_iter() {
                            for buffer in buffers { previous.give_back(buffer); }
                        }
                        let length = read_shared_length_with(&mut input, capacity)?;
                        let started = Instant::now();
                        let frame = match length {
                            None => None,
                            Some(0) => Some(read_frame_detached(&mut input, index, &mut previous, version)?
                                .ok_or("Missing inline Canvas packet")?),
                            Some(length) => {
                                let map = &maps[index as usize % maps.len()];
                                // The producer wrote this view before publishing
                                // its length and will not touch it before our ACK.
                                let mut packet = unsafe {
                                    std::slice::from_raw_parts(map.0.Value.cast::<u8>(), length)
                                };
                                let decoded = read_frame_detached_slice(&mut packet, index, &mut previous, version)?;
                                if !packet.is_empty() || decoded.is_none() {
                                    return Err("Shared Canvas packet length does not match the frame".into());
                                }
                                decoded
                            }
                        };
                        decode_seconds += started.elapsed().as_secs_f64();
                        let Some(frame) = frame else {
                            return if index < expected {
                                Err("Native Canvas source ended before the full playlist".into())
                            } else { Ok(()) };
                        };
                        if index == expected {
                            return Err("More Canvas packets supplied than compiled playlist frames".into());
                        }
                        // The next frame's references are checked against these
                        // claimed digests; a mismatch here fails this frame's
                        // verification, which the GPU thread sees first.
                        previous.record(&frame);
                        pool_misses = previous.pool_misses;
                        acknowledge(index)?;
                        let (reply, verified) = mpsc::sync_channel(1);
                        jobs[index as usize % jobs.len()].send((frame, reply))
                            .map_err(|_| "Canvas verifier thread stopped".to_string())?;
                        if sender.send(Ok(verified)).is_err() {
                            return Ok(());
                        }
                    }
                    Ok(())
                })();
                drop(jobs);
                if let Err(error) = outcome {
                    let _ = sender.send(Err(error));
                }
                (decode_seconds, pool_misses)
            }).map_err(|e| format!("Cannot start Canvas reader thread: {e}"))?;
            Ok(Self { frames, recycle, reader: Some(reader), verifiers, verify_wait_seconds: 0.0 })
        }

        fn next(&mut self, previous: Option<&mut CanvasPacketFrame>) -> Result<Option<CanvasPacketFrame>, String> {
            let verified = match self.frames.recv() {
                Ok(Ok(verified)) => verified,
                Ok(Err(error)) => return Err(error),
                Err(_) => return Ok(None),
            };
            let started = Instant::now();
            let mut frame = verified.recv()
                .map_err(|_| "Canvas verifier thread stopped".to_string())??;
            self.verify_wait_seconds += started.elapsed().as_secs_f64();
            if !frame.is_verified() {
                return Err("Unverified Canvas frame reached the GPU thread".into());
            }
            let mut previous = previous;
            frame.adopt_previous_pixels(previous.as_deref_mut())?;
            if let Some(old) = previous {
                let buffers = old.take_plane_buffers();
                if !buffers.is_empty() {
                    let _ = self.recycle.send(buffers);
                }
            }
            Ok(Some(frame))
        }

        /// Join every thread; returns (reader decode seconds, GPU-side
        /// seconds spent waiting for verification, verifier thread count,
        /// changed large planes that needed a fresh allocation).
        fn finish(&mut self) -> (f64, f64, usize, u64) {
            let (decode, misses) = self.reader.take().and_then(|reader| reader.join().ok())
                .unwrap_or((0.0, 0));
            let threads = self.verifiers.len();
            for verifier in self.verifiers.drain(..) {
                let _ = verifier.join();
            }
            (decode, self.verify_wait_seconds, threads, misses)
        }
    }

    enum InputSource<'a> {
        Direct { input: std::io::StdinLock<'a>, mapping: Option<SharedPacketMap> },
        Pipelined(PipelinedInput),
    }

    impl InputSource<'_> {
        fn next(&mut self, index: u64, previous: Option<&mut CanvasPacketFrame>, options: &Options,
                timings: &mut StageTimings) -> Result<Option<CanvasPacketFrame>, String> {
            match self {
                InputSource::Direct { input, mapping } =>
                    next_input_frame(input, index, previous, options, mapping.as_ref(), timings),
                InputSource::Pipelined(pipe) => pipe.next(previous),
            }
        }
    }

    /// Tell the producer frame `pts` may be released. Without early ACK this
    /// follows texture upload and GPU submission; with it, owned decoding.
    fn acknowledge(pts: u64) -> Result<(), String> {
        let mut output = io::stdout().lock();
        writeln!(output, "MMS_FRAME_ACCEPTED {}", pts)
            .and_then(|_| output.flush())
            .map_err(|e| format!("Native frame acceptance channel closed: {e}"))
    }

    fn export(options: Options) -> Result<Value, String> {
        let started = Instant::now();
        let EncoderOptions { width, height, fps, slots, nvenc_preset, nvenc_cq, .. } = options.encoding;
        let mut clock = FrameClock::new(options.frames, fps, options.seconds)?;
        let EncoderResources {
            mut pool, processor, mut affine, mut flattener, mut encoder, adapter_luid,
            compositor_backend,
        } = open_encoder(options.encoding, options.ffmpeg.as_ref())?;
        if options.experimental_video_blur_cache {
            affine.enable_experimental_blur_cache()?;
        }
        let mut processor_composited_frames = 0u64;
        let stdin = io::stdin();
        let mut writer = StagedVideo::open(&options.video)?;
        let mut source = if options.early_packet_ack {
            InputSource::Pipelined(PipelinedInput::spawn(&options)?)
        } else {
            InputSource::Direct {
                input: stdin.lock(),
                mapping: options.shared_packet_map.as_deref()
                    .map(|name| SharedPacketMap::open(name, options.shared_packet_capacity)).transpose()?,
            }
        };

        // The named helper below returns an owned packet, with no lifetime
        // tied to its previous-frame input borrow. v1 never retains frames.
        let mut transfer_seconds = 0.0;
        let mut timings = StageTimings::default();
        let transfer_started = Instant::now();
        let frame = source.next(0, None, &options, &mut timings)?
            .ok_or("Native producer closed without any Canvas frames")?;
        transfer_seconds += transfer_started.elapsed().as_secs_f64();
        if (frame.width, frame.height) != (width, height) {
            return Err("First Canvas packet dimensions differ from export settings".into());
        }
        let mut resident = ResidentLayerCache::new(width, height);
        let runtime = if options.video_sources.is_empty() || processor.is_none() {
            None
        } else {
            Some(VideoDecodeRuntime::new(&pool)?)
        };
        let mut videos: HashMap<usize, VideoLayer> = HashMap::new();
        let mut video_frames = 0u64;
        let mut video_peak_decoders = 0usize;
        let mut video_decoder_releases = 0u64;
        let mut video_decoder_opens = 0u64;
        let mut video_decoder_resets = 0u64;
        let mut video_placement_draws = 0u64;
        let mut video_placement_reuse_hits = 0u64;
        let mut video_peak_retained_decoders = 0usize;
        let mut retired_video_totals = VideoDecodeTotals::default();
        let mut video_decode_seconds = 0.0;
        let adapter = pool.adapter_name().to_string();
        let mut pending: VecDeque<(usize, i64)> = VecDeque::with_capacity(slots);
        // One compressed packet, written before the next synchronous encode.
        let mut packet = Vec::new();
        let mut current = frame;
        loop {
            if pending.len() == slots {
                consume(&mut pool, &mut encoder, &mut pending, &mut writer, &mut packet, &mut clock, &mut timings)?;
            }
            if current.width != width || current.height != height {
                return Err("Canvas packet dimensions changed mid-export".into());
            }
            let pts = clock.next_submission()?;
            let submit_started = Instant::now();
            resident.update_sized(&current,
                |w,h| affine.create_input(w,h),
                |texture,pixels,width,premultiplied| affine.upload(texture,pixels,width,premultiplied),
            )?;
            affine.prepare(&current, &resident)?;
            let mut active_video = HashSet::new();
            let mut seen_video = HashSet::new();
            let video_started = Instant::now();
            for layer in &current.layers {
                let Some(request) = layer.video else { continue; };
                // An inactive source has no timestamp. Do not open or reserve
                // its asset; several hidden sources may share a placeholder.
                let Some(time) = request.media_time else { continue; };
                let path = options.video_sources.get(request.asset).ok_or("Unknown native video asset")?;
                if !seen_video.insert(request.asset) {
                    return Err("A native video asset was used more than once in one frame".into());
                }
                let clip = layer.geometry.clip;
                let size_changed = videos.get(&request.asset).is_some_and(|existing| {
                    existing.placement.decode_width != request.decode_width
                        || existing.placement.decode_height != request.decode_height
                        || existing.placement.decoder_crop() != request.decoder_crop()
                });
                if size_changed {
                    if let Some(retired) = videos.remove(&request.asset) {
                        retired_video_totals.add_instance(retired.decoder.decoded_frames(),
                            retired.decoder.converted_frames(), retired.decoder.seeks());
                        video_decoder_resets += 1;
                    }
                }
                let entry = match videos.entry(request.asset) {
                    std::collections::hash_map::Entry::Occupied(entry) => entry.into_mut(),
                    std::collections::hash_map::Entry::Vacant(entry) => {
                        let decoder = if let Some(runtime) = runtime.as_ref() {
                            VideoSourceDecoder::Gpu(GpuVideoSource::open(
                                runtime, &pool, path,
                                (request.decode_width, request.decode_height), request.decoder_crop(),
                            )?)
                        } else {
                            let ffmpeg_exe = options.ffmpeg.as_ref()
                                .ok_or("WARP software video decoding requires --ffmpeg")?
                                .executable.as_path();
                            VideoSourceDecoder::Sw(SwVideoSource::open(
                                &pool, ffmpeg_exe, path,
                                (request.decode_width, request.decode_height), request.decoder_crop(),
                            )?)
                        };
                        let (texture, view) = affine.create_output()?;
                        affine.clear_output(&view);
                        video_decoder_opens += 1;
                        entry.insert(VideoLayer { decoder, texture, view, clip,
                            placement: request, last_pts: None, last_used: 0 })
                    }
                };
                // Static frames keep the same placement, so the copy path still
                // runs only when the decoded picture changes. A keyframe updates
                // the placed rectangle without reopening that decoder.
                let moved = entry.clip != clip || !entry.placement.same_placement(request);
                if moved {
                    affine.clear_output(&entry.view);
                }
                let luma = entry.decoder.luma();
                let Some((decoded, actual)) = entry.decoder.frame_with_limit(time, request.media_limit)?
                    else { continue; };
                if moved || entry.last_pts != Some(actual) {
                    affine.place_video(&entry.texture, &entry.view, decoded, clip, request, luma)?;
                    entry.last_pts = Some(actual);
                    entry.clip = clip;
                    entry.placement = request;
                    video_placement_draws += 1;
                } else {
                    video_placement_reuse_hits += 1;
                }
                entry.last_used = clock.submitted;
                active_video.insert(request.asset);
                video_frames += 1;
            }
            video_peak_decoders = video_peak_decoders.max(videos.len());
            let open_decoders: Vec<(usize, u64)> = videos.iter().map(|(asset, layer)| (*asset, layer.last_used)).collect();
            let active: Vec<usize> = active_video.iter().copied().collect();
            for asset in idle_video_decoders_to_release(&open_decoders, &active, MAX_RESIDENT_VIDEO_DECODERS) {
                if let Some(retired) = videos.remove(&asset) {
                    retired_video_totals.add_instance(retired.decoder.decoded_frames(),
                        retired.decoder.converted_frames(), retired.decoder.seeks());
                    video_decoder_releases += 1;
                }
            }
            video_peak_retained_decoders = video_peak_retained_decoders.max(videos.len());
            if !options.video_sources.is_empty() {
                video_decode_seconds += video_started.elapsed().as_secs_f64();
            }
            let mut layers = Vec::with_capacity(current.layers.len());
            for source in &current.layers {
                let texture = if let Some(request) = source.video {
                    if request.media_time.is_none() || !active_video.contains(&request.asset) { continue; }
                    &videos.get(&request.asset).ok_or("Native video output was not prepared")?.texture
                } else if source.uses_resident_texture(width, height) {
                    resident.resource(&source.stream_key)?
                } else {
                    affine.output(&source.stream_key)?
                };
                layers.push(NativeCanvasBgraLayer { texture, opacity: source.composition_opacity() });
            }
            if let Some(ref processor) = processor {
                let slot = if options.encoding.compositor
                    .skips_shader(layers.len(), !options.screen_effects.is_empty())
                {
                    flattener.release_inputs();
                    processor_composited_frames += 1;
                    pool.queue_gpu_canvas_layers(processor, &layers, pts)?
                } else {
                    let ordered: Vec<(&ID3D11Texture2D, f32)> = layers.iter()
                        .map(|layer| (layer.texture, layer.opacity)).collect();
                    let flat = flattener.flatten_with_base_and_effects(&ordered, resident.solid_base_rgb(), &options.screen_effects, pts as f64 / fps as f64)?;
                    pool.queue_gpu_canvas_layers(
                        processor, &[NativeCanvasBgraLayer { texture: flat, opacity: 1.0 }], pts,
                    )?
                };
                timings.gpu_submit += submit_started.elapsed().as_secs_f64();
                pending.push_back((slot, pts));
            } else {
                // WARP software compositing: flatten via HLSL shaders to BGRA8
                // and pipe directly to FFmpeg without ID3D11VideoProcessor.
                let ordered: Vec<(&ID3D11Texture2D, f32)> = layers.iter()
                    .map(|layer| (layer.texture, layer.opacity)).collect();
                let flat = flattener.flatten_with_base_and_effects(&ordered, resident.solid_base_rgb(), &options.screen_effects, pts as f64 / fps as f64)?;
                timings.gpu_submit += submit_started.elapsed().as_secs_f64();
                let VideoEncoder::Ffmpeg(pipe) = &mut encoder else {
                    return Err("WARP software compositing requires the FFmpeg pipe encoder".into());
                };
                pipe.encode(flat)?;
                pipe.drain(&mut |chunk| writer.write_packet(chunk))?;
                clock.completed += 1;
            }
            // Keep an actual maximum of ONE decoded CPU packet in memory.
            // Resident input textures are reused on the same immediate context;
            // prior composition commands precede the next dirty upload.
            drop(layers);
            // The previous packet remains owned until the next v2 read has
            // validated its reference metadata and moved matching planes.
            // No old frame pixels are accessed after GPU submission.
            // Bounded producer/consumer handshake: the caller may release
            // THIS frame's bytes (or legacy files) only after
            // native loading, texture upload and GPU submission completed.
            // A parent waiting for this line will not stage a whole video.
            if !options.early_packet_ack {
                acknowledge(pts as u64)?;
            }
            if clock.submitted == clock.expected {
                let unexpected = if needs_previous_packet(options.binary_v2, options.binary_v3) {
                    source.next(clock.submitted, Some(&mut current), &options, &mut timings)?
                } else {
                    drop(current);
                    source.next(clock.submitted, None, &options, &mut timings)?
                };
                if unexpected.is_some() {
                    return Err("More Canvas packets supplied than compiled playlist frames".into());
                }
                break;
            }
            let transfer_started = Instant::now();
            let next = if needs_previous_packet(options.binary_v2, options.binary_v3) {
                source.next(clock.submitted, Some(&mut current), &options, &mut timings)?
            } else {
                drop(current);
                source.next(clock.submitted, None, &options, &mut timings)?
            };
            current = next.ok_or("Native Canvas source ended before the full playlist")?;
            transfer_seconds += transfer_started.elapsed().as_secs_f64();
        }
        while !pending.is_empty() {
            consume(&mut pool, &mut encoder, &mut pending, &mut writer, &mut packet, &mut clock, &mut timings)?;
        }
        let mut verify_wait_seconds = 0.0;
        let mut verifier_threads = 0usize;
        let mut reader_allocations = 0u64;
        if let InputSource::Pipelined(pipe) = &mut source {
            let (decode, wait, threads, misses) = pipe.finish();
            reader_allocations = misses;
            timings.shared_packet_decode += decode;
            verify_wait_seconds = wait;
            verifier_threads = threads;
        }
        let encoded_frames = match &mut encoder {
            VideoEncoder::Nvenc(session) => session.successful_map_count() as u64,
            VideoEncoder::Ffmpeg(pipe) => {
                let finishing = Instant::now();
                pipe.finish(&mut |bytes| writer.write_packet(bytes))?;
                timings.h264_write += finishing.elapsed().as_secs_f64();
                pipe.frames
            }
        };
        clock.finish()?;
        flattener.release_inputs();
        resident.clear();
        affine.clear();
        let expected_pool_completions = if processor.is_some() { options.frames } else { 0 };
        if pool.completed_count() != expected_pool_completions || encoded_frames != options.frames {
            return Err("Native D3D11/NVENC completion counters did not match".into());
        }
        let bytes = writer.bytes_written;
        let publishing = Instant::now();
        let h264_sha256 = writer.publish()?;
        let h264_publish_seconds = publishing.elapsed().as_secs_f64();
        let nvenc = match &encoder {
            VideoEncoder::Nvenc(session) => Some(session.encode_timings()),
            VideoEncoder::Ffmpeg(_) => None,
        };
        let stage_seconds = json!({
            "d3d11_upload_and_submit": timings.gpu_submit,
            "d3d11_completion_wait": timings.gpu_wait,
            "nvenc_encode": timings.nvenc,
            "h264_buffered_write_and_sha256": timings.h264_write,
            "h264_flush_sync_publish": h264_publish_seconds,
            "shared_packet_decode": timings.shared_packet_decode,
        });
        let mut result = json!({
            "schema": 1,
            "status": "measured",
            "production_export_scope": "production_complete_playlist",
            "production_export_changed": true,
            "source": "real_qt_canvas_snapshot_cpu_raster_packets",
            "adapter_name": adapter,
            "nvenc_api_version": match &encoder {
                VideoEncoder::Nvenc(session) => json!(session.negotiated_api_version()),
                VideoEncoder::Ffmpeg(_) => Value::Null,
            },
            "video_encoder": encoder.name(),
            "canvas_compositor": {
                "video_processor_frames": processor_composited_frames,
                "side_flash_count": options.screen_effects.len(),
                "screen_effects_count": options.screen_effects.len(),
                "shader_frames": flattener.frames,
                "shader_layer_draws": flattener.layer_draws,
                "shader_solid_base_clears": flattener.solid_base_clears,
                "shader_view_reuses": flattener.view_reuses,
            },
            "resolution": [width, height],
            "fps": fps,
            "adapter_luid": adapter_luid,
            "duration_seconds": options.seconds,
            "expected_frames": options.frames,
            "frames_encoded": options.frames,
            "pts_monotonic": true,
            "compressed_h264_bytes": bytes,
            "elapsed_seconds": started.elapsed().as_secs_f64(),
            "h264_file": options.video.display().to_string(),
            "d3d11_alpha_composition_on_gpu": true,
            "d3d11_affine_shader_draws": affine.draws,
            "d3d11_exact_roi_gpu_copies": affine.exact_roi_copies,
            "gpu_unpremultiplied_uploads": affine.unpremultiplied_uploads.get(),
            "affine_output_textures": {"allocations":affine.allocations,"releases":affine.releases,"peak_bytes":affine.peak_output_bytes},
            "canvas_packet_schemas": CANVAS_PACKET_SCHEMAS,
            "gpu_nv12_to_cpu_readbacks": match &encoder {
                VideoEncoder::Ffmpeg(pipe) => pipe.frames,
                VideoEncoder::Nvenc(_) => 0,
            },
            "nvenc_output_synchronously_completed": matches!(encoder, VideoEncoder::Nvenc(_)),
            "qt_canvas_rasterized_on_cpu": true,
            "native_gpu_text_painting_implemented": affine.text_layers_drawn > 0,
            "max_pending_gpu_slots": slots,
            "input": if options.binary_v3 { "binary-v3" } else if options.binary_v2 { "binary-v2" } else if options.binary { "binary-v1" } else { "newline_separated_manifest_paths_stdin" },
            "frame_receive_seconds": transfer_seconds,
            "native_stage_seconds": stage_seconds,
            "parallel_packet_validation": options.parallel_packet_validation,
            "early_packet_ack": options.early_packet_ack,
            "pipelined_packet_reader": options.early_packet_ack,
            "shared_packet_slots": options.shared_packet_slots,
            "packet_verifier_threads": verifier_threads,
            "packet_verify_wait_seconds": verify_wait_seconds,
            "packet_reader_plane_allocations": reader_allocations,
            "bgra_disk_bytes": if options.binary { Some(0u64) } else { None },
            "resident_layer_cache": {
                "allocations": resident.counters.allocations,
                "uploads": resident.counters.uploads,
                "upload_bytes": resident.counters.upload_bytes,
                "digest_reuse_bytes": resident.counters.digest_reuse_bytes,
                "reuse_hits": resident.counters.reuse_hits,
                "releases": resident.counters.releases,
                "peak_resident_bytes": resident.counters.peak_resident_bytes,
                "pixel_identity": "sha256_cpu",
            },
        });
        result["h264_sha256"] = json!(h264_sha256);
        result["compositor_backend"] = json!(compositor_backend);
        result["d3d11_particle_layers_drawn"] = json!(affine.particle_layers_drawn);
        result["d3d11_particle_sprites_drawn"] = json!(affine.particle_sprites_drawn);
        result["d3d11_radial_layers_drawn"] = json!(affine.radial_layers_drawn);
        result["d3d11_bar_layers_drawn"] = json!(affine.bar_layers_drawn);
        result["d3d11_text_layers_drawn"] = json!(affine.text_layers_drawn);
        result["d3d11_text_quads_drawn"] = json!(affine.text_quads_drawn);
        result["d3d11_text_atlas"] = json!({
            "resets": affine.atlas_resets, "resizes": affine.atlas_resizes,
            "patch_copies": affine.atlas_patch_copies, "patch_bytes": affine.atlas_patch_bytes,
            "peak_resident_bytes": affine.peak_atlas_bytes,
        });
        let blur_stats = affine.video_blur_stats.get();
        result["d3d11_video_blur_scratch"] = json!({
            "cache_mode": if options.experimental_video_blur_cache { "bounded_lru" } else { "single" },
            "peak_reserved_bytes_estimate": blur_stats.peak_reserved_bytes,
            "peak_cached_layouts": blur_stats.peak_layouts,
            "filter_calls": blur_stats.filter_calls,
            "shader_passes": blur_stats.shader_passes,
            "layout_allocations": blur_stats.layout_allocations,
            "layout_reuses": blur_stats.layout_reuses,
            "layout_replacements": blur_stats.layout_replacements,
            "grade_allocations": blur_stats.grade_allocations,
            "texture_allocations": blur_stats.texture_allocations,
            "texture_releases": blur_stats.texture_releases,
            "retained_textures_at_finish": blur_stats.retained_textures,
            "retained_bytes_at_finish_estimate": blur_stats.retained_bytes,
            "peak_retained_bytes_estimate": blur_stats.peak_retained_bytes,
        });
        let mut video_totals = retired_video_totals;
        for video in videos.values() {
            video_totals.add_instance(video.decoder.decoded_frames(),
                video.decoder.converted_frames(), video.decoder.seeks());
        }
        result["d3d11_video_sources"] = json!({
            "composited_frames": video_frames,
            "decoded_samples": video_totals.decoded_samples,
            "converted_samples": video_totals.converted_samples,
            "seeks": video_totals.seeks,
            "retired_decoded_samples": retired_video_totals.decoded_samples,
            "retired_converted_samples": retired_video_totals.converted_samples,
            "retired_seeks": retired_video_totals.seeks,
            "cpu_pixel_bytes": 0,
            "cpu_readbacks": 0,
            "decode_and_submit_seconds": video_decode_seconds,
            "peak_open_decoders": video_peak_decoders,
            "decoder_releases": video_decoder_releases,
            "decoder_opens": video_decoder_opens,
            "decoder_configuration_resets": video_decoder_resets,
            "retained_decoders_at_finish": videos.len(),
            "peak_retained_decoders": video_peak_retained_decoders,
            "placement_draws": video_placement_draws,
            "placement_reuse_hits": video_placement_reuse_hits,
            // This is a logical BGRA payload estimate, not device VRAM usage.
            "peak_video_output_bgra_bytes_estimate": video_peak_decoders as u64 * width as u64 * height as u64 * 4,
        });
        if let VideoEncoder::Ffmpeg(pipe) = &encoder {
            result["ffmpeg_encoder_diagnostics"] = json!({
                "codec": pipe.codec,
                "nv12_readback_seconds": pipe.readback_seconds,
                "pipe_write_seconds": pipe.pipe_write_seconds,
            });
        }
        if let (Some(nvenc), VideoEncoder::Nvenc(session)) = (nvenc, &encoder) {
        result["nvenc_stage_diagnostics"] = json!({
            "prepare_and_map_seconds": nvenc.prepare_and_map_seconds,
            "submit_seconds": nvenc.submit_seconds,
            "lock_wait_seconds": nvenc.lock_wait_seconds,
            "bitstream_copy_seconds": nvenc.bitstream_copy_seconds,
            "unlock_seconds": nvenc.unlock_seconds,
            "unmap_seconds": nvenc.unmap_seconds,
            "lock_busy_retries": nvenc.lock_busy_retries,
            "copied_bitstream_bytes": nvenc.copied_bitstream_bytes,
            "reusable_packet_capacity_bytes": packet.capacity(),
            "lock_mode": session.bitstream_lock_mode().as_str(),
            "timing_scope": "host_wall_substages_of_nvenc_encode_lock_includes_driver_wait"
        });
        }
        result["nvenc_encoding"] = json!({
            "preset": format!("p{nvenc_preset}"),
            "cq": nvenc_cq,
        });
        // Publish the report last, as the completion marker. Two files
        // cannot be committed atomically as a pair. On report failure keep
        // the already-published H264 rather than unlinking a final pathname
        // that may have been replaced by another process. The application
        // owns a private temporary directory and removes it on failure.
        publish_report(&options.report, &result)
            .map_err(|e| format!("{e}; H264 was published but report is incomplete"))?;
        Ok(result)
    }

    #[cfg(test)]
    mod staged_video_tests {
        use super::*;
        use std::sync::atomic::{AtomicU64, Ordering};

        struct Folder(PathBuf);
        impl Folder {
            fn new() -> Self {
                static NEXT: AtomicU64 = AtomicU64::new(0);
                let nonce = std::time::SystemTime::now()
                    .duration_since(std::time::UNIX_EPOCH).unwrap().as_nanos();
                let path = std::env::temp_dir().join(format!(
                    "mms-staging-{}-{nonce}-{}", std::process::id(), NEXT.fetch_add(1, Ordering::Relaxed)
                ));
                fs::create_dir(&path).unwrap();
                Self(path)
            }
        }
        impl Drop for Folder {
            fn drop(&mut self) { let _ = fs::remove_dir_all(&self.0); }
        }

        #[test]
        fn completion_report_is_complete_json_and_preserves_existing_target() {
            let root = Folder::new();
            let report = root.0.join("결과.json");
            let partial = report.with_extension("json.part");
            let result = json!({"status":"measured","frames_encoded":2});
            publish_report(&report, &result).unwrap();
            let bytes = fs::read(&report).unwrap();
            assert_eq!(serde_json::from_slice::<Value>(&bytes).unwrap(), result);
            assert_eq!(bytes.last(), Some(&b'\n'));
            assert!(!partial.exists());
            assert!(publish_report(&report, &json!({"status":"other"})).is_err());
            assert_eq!(fs::read(&report).unwrap(), bytes);
            assert!(!partial.exists());
        }

        #[test]
        fn report_staging_collision_never_deletes_other_owner() {
            let root = Folder::new();
            let report = root.0.join("report.json");
            let partial = report.with_extension("json.part");
            fs::write(&partial, b"other owner").unwrap();
            assert!(publish_report(&report, &json!({"status":"measured"})).is_err());
            assert!(!report.exists());
            assert_eq!(fs::read(&partial).unwrap(), b"other owner");
        }

        #[test]
        fn failed_report_publication_preserves_completed_video() {
            let root = Folder::new();
            let target = root.0.join("out.h264");
            let report = root.0.join("report.json");
            let mut video = StagedVideo::open(&target).unwrap();
            video.write_packet(b"complete video").unwrap();
            video.publish().unwrap();
            fs::write(&report, b"existing report").unwrap();
            assert!(publish_report(&report, &json!({"status":"measured"})).is_err());
            drop(video);
            assert_eq!(fs::read(&target).unwrap(), b"complete video");
            assert_eq!(fs::read(&report).unwrap(), b"existing report");
            assert!(!report.with_extension("json.part").exists());
        }

        #[test]
        fn publishes_exact_packets_and_does_not_delete_next_staging_file() {
            let root = Folder::new();
            let target = root.0.join("동영상.h264");
            let mut writer = StagedVideo::open(&target).unwrap();
            let partial = writer.partial.clone();
            writer.write_packet(&[1, 2, 3]).unwrap();
            writer.write_packet(&[4, 5]).unwrap();
            assert_eq!(writer.bytes_written, 5);
            assert!(!target.exists());
            let digest = writer.publish().unwrap();
            assert_eq!(digest, format!("{:x}", Sha256::digest([1, 2, 3, 4, 5])));
            assert_eq!(fs::read(&target).unwrap(), vec![1, 2, 3, 4, 5]);
            assert!(!partial.exists());
            assert!(writer.publish().is_err());
            assert!(writer.write_packet(&[6]).is_err());
            assert_eq!(writer.bytes_written, 5);
            fs::write(&partial, b"next owner").unwrap();
            drop(writer);
            assert_eq!(fs::read(&partial).unwrap(), b"next owner");
        }

        #[test]
        fn target_collision_never_overwrites_and_owned_partial_is_cleaned() {
            let root = Folder::new();
            let target = root.0.join("out.h264");
            let mut writer = StagedVideo::open(&target).unwrap();
            let partial = writer.partial.clone();
            writer.write_packet(b"new output").unwrap();
            fs::write(&target, b"existing output").unwrap();
            assert!(writer.publish().is_err());
            drop(writer);
            assert!(!partial.exists());
            assert_eq!(fs::read(&target).unwrap(), b"existing output");
        }

        #[test]
        fn abort_cleans_owned_partial_but_open_collision_preserves_other_file() {
            let root = Folder::new();
            let target = root.0.join("abort.h264");
            let mut writer = StagedVideo::open(&target).unwrap();
            let partial = writer.partial.clone();
            assert!(writer.write_packet(&[]).is_err());
            assert_eq!(writer.bytes_written, 0);
            writer.write_packet(b"buffered").unwrap();
            assert!(StagedVideo::open(&target).is_err());
            assert!(partial.exists());
            drop(writer);
            assert!(!target.exists());
            assert!(!partial.exists());
            fs::write(&partial, b"other process").unwrap();
            assert!(StagedVideo::open(&target).is_err());
            assert_eq!(fs::read(&partial).unwrap(), b"other process");
        }
    }

    #[cfg(test)]
    mod reference_lifetime_tests {
        use super::{
            needs_previous_packet, parse_options, read_shared_length, Command, CompositorMode,
            EncoderMode, SHARED_PACKET_CAPACITY,
        };

        #[test]
        fn blended_layers_always_use_the_shader_compositor() {
            assert!(CompositorMode::Auto.skips_shader(1, false));
            assert!(!CompositorMode::Auto.skips_shader(2, false));
            assert!(!CompositorMode::Auto.skips_shader(1, true));
            assert!(!CompositorMode::Shader.skips_shader(1, false));
        }

        #[test]
        fn probe_requires_encoding_settings_but_no_timeline_or_output() {
            let mut args = vec![
                "--probe", "1", "--width", "1920", "--height", "1080", "--fps", "60",
                "--nvenc-preset", "p5", "--nvenc-cq", "19",
                "--adapter-luid", "4294967297",
            ];
            let Command::Probe(encoding, paths, ffmpeg) = parse_options(args.iter().map(|arg| arg.to_string())).unwrap()
                else { panic!("expected probe mode") };
            assert_eq!((encoding.width, encoding.height, encoding.fps), (1920, 1080, 60));
            assert_eq!((encoding.nvenc_preset, encoding.nvenc_cq), (5, 19));
            assert_eq!(encoding.adapter_luid, Some(4294967297));
            assert_eq!((encoding.encoder, encoding.compositor), (EncoderMode::Auto, CompositorMode::Auto));
            assert!(paths.is_empty() && ffmpeg.is_none());
            args[3] = "1921";
            assert!(parse_options(args.iter().map(|arg| arg.to_string())).is_err());
        }

        #[test]
        fn ffmpeg_encoder_options_are_validated_together() {
            let base = ["--probe", "1", "--width", "1280", "--height", "720", "--fps", "30"];
            let parse = |extra: &[&str]| parse_options(
                base.iter().chain(extra).map(|arg| arg.to_string()),
            );
            let Ok(Command::Probe(encoding, _, Some(ffmpeg))) = parse(&[
                "--encoder", "ffmpeg", "--compositor", "shader", "--ffmpeg", "ffmpeg.exe",
                "--ffmpeg-encoder-args", r#"["-c:v","h264_qsv"]"#,
            ]) else { panic!("expected an FFmpeg probe") };
            assert_eq!((encoding.encoder, encoding.compositor), (EncoderMode::Ffmpeg, CompositorMode::Shader));
            assert_eq!(ffmpeg.arguments, ["-c:v", "h264_qsv"]);
            // FFmpeg encoding needs both the executable and its arguments.
            assert!(parse(&["--encoder", "ffmpeg"]).is_err());
            assert!(parse(&["--ffmpeg", "ffmpeg.exe"]).is_err());
            assert!(parse(&["--ffmpeg", "ffmpeg.exe", "--ffmpeg-encoder-args", "-c:v"]).is_err());
            assert!(parse(&["--encoder", "vaapi"]).is_err());
            assert!(parse(&["--compositor", "cpu"]).is_err());
        }

        #[test]
        fn v3_keeps_previous_packet_for_subsequent_frames() {
            assert!(!needs_previous_packet(false, false)); // v1 and manifest
            assert!(needs_previous_packet(true, false));   // v2
            assert!(needs_previous_packet(false, true));   // LZ4 v3
        }

        #[test]
        fn shared_lengths_distinguish_inline_eof_and_bad_headers() {
            assert_eq!(read_shared_length(&mut &[][..]).unwrap(), None);
            assert_eq!(read_shared_length(&mut &0u32.to_le_bytes()[..]).unwrap(), Some(0));
            let max = SHARED_PACKET_CAPACITY as u32;
            assert_eq!(read_shared_length(&mut &max.to_le_bytes()[..]).unwrap(), Some(max as usize));
            assert!(read_shared_length(&mut &(max + 1).to_le_bytes()[..]).is_err());
            assert!(read_shared_length(&mut &[1u8, 0][..]).is_err());
        }
    }

    pub fn run() -> Result<(), String> {
        let report = match parse_options(env::args().skip(1))? {
            Command::Probe(options, paths, ffmpeg) => {
                let resources = open_encoder(options, ffmpeg.as_ref())?;
                if !paths.is_empty() {
                    let mut opened = HashSet::new();
                    if resources.processor.is_some() {
                        let runtime = VideoDecodeRuntime::new(&resources.pool)?;
                        for path in &paths {
                            if !opened.insert(path.clone()) {
                                continue;
                            }
                            GpuVideoSource::open(&runtime, &resources.pool, path, (64, 64), false)?;
                        }
                    } else {
                        let ffmpeg_exe = ffmpeg.as_ref()
                            .ok_or("WARP software video probing requires --ffmpeg")?
                            .executable.as_path();
                        for path in &paths {
                            if !opened.insert(path.clone()) {
                                continue;
                            }
                            SwVideoSource::open(&resources.pool, ffmpeg_exe, path, (64, 64), false)?;
                        }
                    }
                }
                json!({
                    "status": "ready",
                    "adapter_luid": resources.adapter_luid,
                    "adapter_name": resources.pool.adapter_name(),
                    "compositor_backend": resources.compositor_backend,
                    "available_adapters": available_hardware_adapters_json(),
                    "canvas_packet_schemas": CANVAS_PACKET_SCHEMAS,
                    // The shader compositor blends any number of layers, so the
                    // packet format's eight layers are always available.
                    "canvas_layer_limit": 8,
                    "gpu_unpremultiply": true,
                    "qt_nearest": true,
                    "fast_shared_digest": true,
                    "video_processor_layer_limit": match &resources.processor {
                        Some(p) => p.canvas_layer_limit()?,
                        None => 0,
                    },
                    "video_encoder": resources.encoder.name(),
                    "adapter_vendor_id": resources.pool.adapter_vendor_id(),
                })
            }
            Command::Export(options) => export(options)?,
        };
        println!("{}", serde_json::to_string_pretty(&report)
            .map_err(|e| e.to_string())?);
        Ok(())
    }
}

#[cfg(windows)]
fn main() {
    if let Err(problem) = windows_export::run() {
        eprintln!("Native production NVENC export failed: {problem}");
        std::process::exit(1);
    }
}

#[cfg(test)]
mod tests {
    use super::{read_manifest_line, FrameClock, MAX_MANIFEST_LINE_BYTES};
    use std::io::Cursor;

    #[test]
    fn native_manifest_paths_are_bounded_and_newline_framed() {
        let mut input = Cursor::new(b"C:\\media\\first.json\r\nnext.json\n".as_slice());
        assert_eq!(read_manifest_line(&mut input).unwrap(),
                   Some("C:\\media\\first.json".into()));
        assert_eq!(read_manifest_line(&mut input).unwrap(),
                   Some("next.json".into()));
        assert_eq!(read_manifest_line(&mut input).unwrap(), None);
        assert!(read_manifest_line(&mut Cursor::new(b"unterminated".as_slice())).is_err());
        assert!(read_manifest_line(&mut Cursor::new(b"\n".as_slice())).is_err());
        let long = format!("{}\n", "A".repeat(MAX_MANIFEST_LINE_BYTES));
        assert!(read_manifest_line(&mut Cursor::new(long.as_bytes())).is_err());
    }

    #[test]
    fn production_clock_accepts_long_videos_without_pts_buffer() {
        let mut clock = FrameClock::new(216_000, 60, 3600.0).unwrap();
        for pt in 0..216_000u64 {
            assert_eq!(clock.next_submission().unwrap(), pt as i64);
            clock.confirm_encoded(pt).unwrap();
        }
        assert!(clock.next_submission().is_err());
        clock.finish().unwrap();
    }

    #[test]
    fn clock_rejects_missing_duplicates_reorder_and_bad_duration() {
        let mut clock = FrameClock::new(150, 30, 5.0).unwrap();
        let first = clock.next_submission().unwrap();
        assert_eq!(first, 0);
        assert!(clock.confirm_encoded(1).is_err());
        clock.confirm_encoded(0).unwrap();
        assert!(clock.confirm_encoded(0).is_err());
        assert!(clock.finish().is_err());
        assert!(FrameClock::new(30, 60, 1.0).is_err());
        assert!(FrameClock::new(60, 60, f64::NAN).is_err());
        assert!(FrameClock::new(60, 0, 1.0).is_err());
        assert!(FrameClock::new(60, 241, 1.0).is_err());
    }
}
