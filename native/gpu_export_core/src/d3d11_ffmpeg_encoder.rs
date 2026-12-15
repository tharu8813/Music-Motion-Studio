//! Vendor-neutral H.264 encoding for GPUs without NVENC (Intel, AMD, ...).
//!
//! Composition and BGRA->NV12 conversion still run on the GPU. Each finished
//! NV12 frame (1.5 bytes per pixel) is read back once and streamed to an
//! FFmpeg child process, whose encoder is chosen by the caller: a hardware
//! encoder such as h264_qsv / h264_amf / h264_mf, or libx264 as a last resort.
//! FFmpeg writes an Annex-B H.264 or HEVC elementary stream to stdout, so the
//! rest of the native pipeline (staging, SHA-256, mux) is unchanged. In-process
//! NVENC H.264 does not use this module.
use std::io::{Read, Write};
use std::os::windows::process::CommandExt;
use std::path::Path;
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::mpsc::{self, Receiver, RecvTimeoutError};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

use windows::Win32::Graphics::Direct3D11::*;
use windows::Win32::Graphics::Dxgi::Common::{
    DXGI_FORMAT_B8G8R8A8_UNORM, DXGI_FORMAT_NV12, DXGI_SAMPLE_DESC,
};

use crate::d3d11_frame_pool::NativeNv12FramePool;

const CREATE_NO_WINDOW: u32 = 0x0800_0000;
const MAX_STDERR_BYTES: usize = 16 * 1024;
/// Longest silence allowed while FFmpeg flushes its last frames. Some
/// hardware encoder drivers never finish draining; fail (and let the caller
/// report or fall back) instead of leaving the export stuck at 100%.
const FINISH_STALL_TIMEOUT: Duration = Duration::from_secs(90);

fn elementary_stream(codec: &str) -> Result<(&'static str, &'static str), String> {
    let hevc = codec == "libx265" || codec.starts_with("hevc");
    let h264 = codec == "libx264" || codec == "h264_mf" || codec.starts_with("h264");
    if hevc {
        Ok((
            "hevc",
            "hevc_metadata=video_full_range_flag=1:colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1",
        ))
    } else if h264 {
        Ok((
            "h264",
            "h264_metadata=video_full_range_flag=1:colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1",
        ))
    } else {
        Err(format!("Unsupported FFmpeg encoder '{codec}'. Use an H.264 or HEVC encoder."))
    }
}

pub struct FfmpegPipeEncoder {
    context: ID3D11DeviceContext,
    readback: ID3D11Texture2D,
    width: u32,
    height: u32,
    bgra: bool,
    frame: Vec<u8>,
    child: Child,
    stdin: Option<ChildStdin>,
    output: Receiver<Result<Vec<u8>, String>>,
    reader: Option<JoinHandle<()>>,
    stderr: Option<JoinHandle<String>>,
    pub codec: String,
    pub frames: u64,
    pub readback_seconds: f64,
    pub pipe_write_seconds: f64,
}

impl FfmpegPipeEncoder {
    /// `encoder_args` are FFmpeg output options selecting and configuring the
    /// encoder (for example `-c:v h264_qsv -global_quality 20`). They must not
    /// name an output; this module always writes raw H.264 to stdout.
    pub fn new(
        pool: &NativeNv12FramePool, fps: u32, ffmpeg: &Path, encoder_args: &[String],
    ) -> Result<Self, String> {
        Self::new_with_format(pool, fps, ffmpeg, encoder_args, false)
    }

    /// Pipe flattened BGRA8 textures directly to FFmpeg (used by D3D11 WARP
    /// software compositing where ID3D11VideoProcessor is unavailable).
    pub fn new_bgra(
        pool: &NativeNv12FramePool, fps: u32, ffmpeg: &Path, encoder_args: &[String],
    ) -> Result<Self, String> {
        Self::new_with_format(pool, fps, ffmpeg, encoder_args, true)
    }

    fn new_with_format(
        pool: &NativeNv12FramePool, fps: u32, ffmpeg: &Path, encoder_args: &[String], bgra: bool,
    ) -> Result<Self, String> {
        let (width, height) = pool.dimensions();
        let codec = encoder_args.iter().position(|arg| arg == "-c:v" || arg == "-vcodec")
            .and_then(|index| encoder_args.get(index + 1)).cloned()
            .ok_or("FFmpeg encoder arguments must select a video codec with -c:v")?;
        if encoder_args.iter().any(|arg| arg == "-i" || arg == "-f" || arg.starts_with("-bsf") || arg.starts_with("pipe:")) {
            return Err("FFmpeg encoder arguments must not override input or output".into());
        }
        let device = pool.native_device();
        let mut readback = None;
        let dxgi_format = if bgra { DXGI_FORMAT_B8G8R8A8_UNORM } else { DXGI_FORMAT_NV12 };
        unsafe {
            device.CreateTexture2D(&D3D11_TEXTURE2D_DESC {
                Width: width, Height: height, MipLevels: 1, ArraySize: 1,
                Format: dxgi_format, SampleDesc: DXGI_SAMPLE_DESC { Count: 1, Quality: 0 },
                Usage: D3D11_USAGE_STAGING, BindFlags: 0,
                CPUAccessFlags: D3D11_CPU_ACCESS_READ.0 as u32, MiscFlags: 0,
            }, None, Some(&mut readback))
        }.map_err(|e| format!("Cannot allocate encoder readback texture: {e}"))?;
        let readback = readback.ok_or("D3D11 returned no readback texture")?;
        let (elementary, metadata_filter) = elementary_stream(&codec)?;
        let size = format!("{width}x{height}");
        let rate = fps.to_string();
        let mut command = Command::new(ffmpeg);
        if bgra {
            command.args(["-hide_banner", "-loglevel", "error", "-nostats",
                "-f", "rawvideo", "-pix_fmt", "bgra", "-video_size", &size, "-framerate", &rate,
                "-i", "pipe:0",
                "-vf", "scale=in_color_matrix=bt709:out_color_matrix=bt709:in_range=pc:out_range=pc"]);
        } else {
            command.args(["-hide_banner", "-loglevel", "error", "-nostats",
                "-f", "rawvideo", "-pix_fmt", "nv12", "-video_size", &size, "-framerate", &rate,
                // The GPU video processor writes full-range BT.709 (set explicitly).
                "-color_range", "pc", "-colorspace", "bt709",
                "-color_primaries", "bt709", "-color_trc", "bt709",
                "-i", "pipe:0"]);
        }
        command.args(encoder_args)
            .args(["-color_range", "pc", "-colorspace", "bt709",
                "-color_primaries", "bt709", "-color_trc", "bt709",
                // Not every encoder writes VUI color metadata (Media Foundation
                // does not): stamp the full-range BT.709 the frames carry.
                "-bsf:v", metadata_filter,
                "-an", "-f", elementary, "pipe:1"])
            .stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::piped())
            .creation_flags(CREATE_NO_WINDOW);
        let mut child = command.spawn()
            .map_err(|e| format!("Cannot start FFmpeg H.264 encoder ({}): {e}", ffmpeg.display()))?;
        let stdin = child.stdin.take().ok_or("FFmpeg encoder stdin unavailable")?;
        let mut stdout = child.stdout.take().ok_or("FFmpeg encoder stdout unavailable")?;
        let mut stderr_pipe = child.stderr.take().ok_or("FFmpeg encoder stderr unavailable")?;
        let (sender, output) = mpsc::channel();
        // Drain stdout continuously: a full pipe would otherwise block FFmpeg
        // while this process blocks writing the next frame to its stdin.
        let reader = std::thread::Builder::new().name("ffmpeg-h264-out".into()).spawn(move || {
            let mut buffer = vec![0u8; 1 << 20];
            loop {
                match stdout.read(&mut buffer) {
                    Ok(0) => break,
                    Ok(count) => if sender.send(Ok(buffer[..count].to_vec())).is_err() { break; },
                    Err(error) => { let _ = sender.send(Err(format!("FFmpeg output read failed: {error}"))); break; }
                }
            }
        }).map_err(|e| format!("Cannot start FFmpeg output reader: {e}"))?;
        let stderr = std::thread::Builder::new().name("ffmpeg-h264-err".into()).spawn(move || {
            let mut text = Vec::new();
            let mut buffer = [0u8; 4096];
            while let Ok(count) = stderr_pipe.read(&mut buffer) {
                if count == 0 { break; }
                if text.len() < MAX_STDERR_BYTES { text.extend_from_slice(&buffer[..count]); }
            }
            String::from_utf8_lossy(&text).trim().to_owned()
        }).map_err(|e| format!("Cannot start FFmpeg error reader: {e}"))?;
        let frame_bytes = if bgra {
            width as usize * height as usize * 4
        } else {
            width as usize * height as usize * 3 / 2
        };
        Ok(Self {
            context: pool.native_context().clone(), readback, width, height, bgra,
            frame: vec![0u8; frame_bytes],
            child, stdin: Some(stdin), output, reader: Some(reader), stderr: Some(stderr),
            codec, frames: 0, readback_seconds: 0.0, pipe_write_seconds: 0.0,
        })
    }

    /// Read back one GPU/WARP-complete frame and hand it to FFmpeg.
    pub fn encode(&mut self, texture: &ID3D11Texture2D) -> Result<(), String> {
        let started = Instant::now();
        unsafe { self.context.CopyResource(&self.readback, texture) };
        let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
        unsafe { self.context.Map(&self.readback, 0, D3D11_MAP_READ, 0, Some(&mut mapped)) }
            .map_err(|e| format!("Encoder readback map failed: {e}"))?;
        let stride = mapped.RowPitch as usize;
        let row_bytes = if self.bgra { self.width as usize * 4 } else { self.width as usize };
        let total_rows = if self.bgra { self.height as usize } else { self.height as usize + self.height as usize / 2 };
        if mapped.pData.is_null() || stride < row_bytes {
            unsafe { self.context.Unmap(&self.readback, 0) };
            return Err("Invalid encoder readback pitch".into());
        }
        unsafe {
            let source = mapped.pData.cast::<u8>();
            for row in 0..total_rows {
                std::ptr::copy_nonoverlapping(
                    source.add(row * stride), self.frame.as_mut_ptr().add(row * row_bytes), row_bytes,
                );
            }
            self.context.Unmap(&self.readback, 0);
        }
        self.readback_seconds += started.elapsed().as_secs_f64();
        let writing = Instant::now();
        let stdin = self.stdin.as_mut().ok_or("FFmpeg encoder input already closed")?;
        if let Err(error) = stdin.write_all(&self.frame) {
            let detail = self.failure_detail();
            return Err(format!("FFmpeg H.264 encoder stopped accepting frames: {error}{detail}"));
        }
        self.pipe_write_seconds += writing.elapsed().as_secs_f64();
        self.frames += 1;
        Ok(())
    }

    /// Hand every H.264 byte FFmpeg has produced so far to `sink`.
    pub fn drain(&mut self, sink: &mut dyn FnMut(&[u8]) -> Result<(), String>) -> Result<(), String> {
        while let Ok(chunk) = self.output.try_recv() {
            sink(&chunk?)?;
        }
        Ok(())
    }

    /// Close FFmpeg's input, wait for the final packets and the exit status.
    pub fn finish(&mut self, sink: &mut dyn FnMut(&[u8]) -> Result<(), String>) -> Result<(), String> {
        drop(self.stdin.take());
        loop {
            match self.output.recv_timeout(FINISH_STALL_TIMEOUT) {
                Ok(chunk) => sink(&chunk?)?,
                Err(RecvTimeoutError::Disconnected) => break,
                Err(RecvTimeoutError::Timeout) => {
                    let _ = self.child.kill();
                    let detail = self.failure_detail();
                    return Err(format!(
                        "FFmpeg H.264 encoder ({}) stopped responding while finishing the video{detail}",
                        self.codec,
                    ));
                }
            }
        }
        if let Some(reader) = self.reader.take() { let _ = reader.join(); }
        let status = self.child.wait().map_err(|e| format!("Cannot wait for FFmpeg encoder: {e}"))?;
        if !status.success() {
            let detail = self.failure_detail();
            return Err(format!("FFmpeg H.264 encoder ({}) failed with {status}{detail}", self.codec));
        }
        Ok(())
    }

    fn failure_detail(&mut self) -> String {
        drop(self.stdin.take());
        let _ = self.child.wait();
        let text = self.stderr.take().and_then(|thread| thread.join().ok()).unwrap_or_default();
        if text.is_empty() { String::new() } else { format!(": {text}") }
    }
}

impl Drop for FfmpegPipeEncoder {
    fn drop(&mut self) {
        drop(self.stdin.take());
        if matches!(self.child.try_wait(), Ok(None)) {
            let _ = self.child.kill();
        }
        let _ = self.child.wait();
    }
}
