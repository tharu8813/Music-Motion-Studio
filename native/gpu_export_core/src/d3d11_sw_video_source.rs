//! FFmpeg software video decoder supplying BGRA8 textures for WARP compositing.
//!
//! Direct3D 11 WARP does not support DXVA (`D3D11_CREATE_DEVICE_VIDEO_SUPPORT`).
//! This module decodes video frames on CPU via FFmpeg and uploads each changed
//! BGRA8 frame to a WARP `ID3D11Texture2D` so the existing HLSL video shaders
//! (masks, blur, shadow, grade, rotation, flip, borders, keyframes, repeat)
//! run identically without duplicating any effect logic.
use std::io::Read;
use std::os::windows::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdout, Command, Stdio};

use windows::Win32::Graphics::Direct3D11::*;
use windows::Win32::Graphics::Dxgi::Common::{DXGI_FORMAT_B8G8R8A8_UNORM, DXGI_SAMPLE_DESC};

use crate::d3d11_frame_pool::NativeNv12FramePool;

const CREATE_NO_WINDOW: u32 = 0x0800_0000;
const DECODE_FPS: i64 = 60;
const STEP_100NS: i64 = 10_000_000 / DECODE_FPS;
const BT709_LUMA: [f32; 3] = [0.2126, 0.7152, 0.0722];

pub struct SwVideoSource {
    ffmpeg: PathBuf,
    path: PathBuf,
    width: u32,
    height: u32,
    crop: bool,
    context: ID3D11DeviceContext,
    texture: ID3D11Texture2D,
    frame_bytes: Vec<u8>,
    child: Option<Child>,
    stdout: Option<ChildStdout>,
    base_pts_100ns: i64,
    frames_read: i64,
    current_pts: Option<i64>,
    eof: bool,
    pub luma: [f32; 3],
    pub decoded_frames: u64,
    pub converted_frames: u64,
    pub seeks: u64,
}

impl SwVideoSource {
    pub fn open(
        pool: &NativeNv12FramePool,
        ffmpeg: &Path,
        path: &Path,
        size: (u32, u32),
        crop: bool,
    ) -> Result<Self, String> {
        let (width, height) = size;
        if width < 2 || height < 2 {
            return Err("Software video decoder target size must be at least 2x2".into());
        }
        if !path.is_file() {
            return Err(format!("Software video source file not found: {}", path.display()));
        }
        let device = pool.native_device();
        let mut texture = None;
        unsafe {
            device.CreateTexture2D(
                &D3D11_TEXTURE2D_DESC {
                    Width: width,
                    Height: height,
                    MipLevels: 1,
                    ArraySize: 1,
                    Format: DXGI_FORMAT_B8G8R8A8_UNORM,
                    SampleDesc: DXGI_SAMPLE_DESC { Count: 1, Quality: 0 },
                    Usage: D3D11_USAGE_DEFAULT,
                    BindFlags: D3D11_BIND_SHADER_RESOURCE.0 as u32,
                    CPUAccessFlags: 0,
                    MiscFlags: 0,
                },
                None,
                Some(&mut texture),
            )
        }
        .map_err(|e| format!("Cannot allocate WARP video BGRA texture: {e}"))?;
        let texture = texture.ok_or("D3D11 returned no WARP video BGRA texture")?;
        Ok(Self {
            ffmpeg: ffmpeg.to_path_buf(),
            path: path.to_path_buf(),
            width,
            height,
            crop,
            context: pool.native_context().clone(),
            texture,
            frame_bytes: vec![0u8; width as usize * height as usize * 4],
            child: None,
            stdout: None,
            base_pts_100ns: 0,
            frames_read: 0,
            current_pts: None,
            eof: false,
            luma: BT709_LUMA,
            decoded_frames: 0,
            converted_frames: 0,
            seeks: 0,
        })
    }

    fn stop_child(&mut self) {
        drop(self.stdout.take());
        if let Some(mut child) = self.child.take() {
            let _ = child.kill();
            let _ = child.wait();
        }
    }

    fn spawn_at(&mut self, start_100ns: i64) -> Result<(), String> {
        self.stop_child();
        let start_s = (start_100ns.max(0) as f64) / 10_000_000.0;
        let vf = if self.crop {
            format!(
                "scale={}:{}:force_original_aspect_ratio=increase,crop={}:{}",
                self.width, self.height, self.width, self.height
            )
        } else {
            format!("scale={}:{}", self.width, self.height)
        };
        let mut command = Command::new(&self.ffmpeg);
        command
            .args(["-hide_banner", "-loglevel", "error", "-nostdin"])
            .args(["-ss", &format!("{start_s:.6}")])
            .arg("-i")
            .arg(&self.path)
            .args([
                "-an", "-sn", "-dn",
                "-vf", &vf,
                "-fps_mode", "cfr",
                "-r", &DECODE_FPS.to_string(),
                "-f", "rawvideo",
                "-pix_fmt", "bgra",
                "pipe:1",
            ])
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .creation_flags(CREATE_NO_WINDOW);
        let mut child = command
            .spawn()
            .map_err(|e| format!("Cannot start FFmpeg software video decoder: {e}"))?;
        let stdout = child.stdout.take().ok_or("FFmpeg software video decoder stdout unavailable")?;
        self.child = Some(child);
        self.stdout = Some(stdout);
        self.base_pts_100ns = start_100ns.max(0);
        self.frames_read = 0;
        self.current_pts = None;
        self.eof = false;
        self.seeks += 1;
        Ok(())
    }

    fn read_next_frame(&mut self) -> Result<bool, String> {
        let Some(stdout) = self.stdout.as_mut() else {
            return Ok(false);
        };
        let mut filled = 0usize;
        while filled < self.frame_bytes.len() {
            match stdout.read(&mut self.frame_bytes[filled..]) {
                Ok(0) => {
                    self.eof = true;
                    if filled > 0 {
                        return Err(format!(
                            "FFmpeg software video decoder ended with a truncated frame ({filled}/{} bytes)",
                            self.frame_bytes.len()
                        ));
                    }
                    return Ok(false);
                }
                Ok(n) => filled += n,
                Err(e) => return Err(format!("FFmpeg software video read failed: {e}")),
            }
        }
        let pts = self.base_pts_100ns + self.frames_read * STEP_100NS;
        self.frames_read += 1;
        self.decoded_frames += 1;
        self.converted_frames += 1;
        self.current_pts = Some(pts);
        Ok(true)
    }

    fn upload_current_frame(&self) {
        let row_pitch = self.width * 4;
        unsafe {
            self.context.UpdateSubresource(
                &self.texture,
                0,
                None,
                self.frame_bytes.as_ptr().cast(),
                row_pitch,
                row_pitch * self.height,
            );
        }
    }

    pub fn frame_with_limit(
        &mut self,
        time_100ns: i64,
        limit_100ns: Option<i64>,
    ) -> Result<Option<(&ID3D11Texture2D, i64)>, String> {
        if let Some(limit) = limit_100ns {
            if time_100ns >= limit {
                return Ok(None);
            }
        }
        let need_seek = match self.current_pts {
            None => self.child.is_none(),
            Some(cur) => time_100ns < cur || time_100ns > cur + 20_000_000,
        };
        if need_seek {
            self.spawn_at(time_100ns)?;
        }
        let mut updated = false;
        while !self.eof {
            let next_pts = self.base_pts_100ns + self.frames_read * STEP_100NS;
            if self.current_pts.is_some() && next_pts > time_100ns + STEP_100NS / 2 {
                break;
            }
            if !self.read_next_frame()? {
                break;
            }
            updated = true;
        }
        let Some(actual) = self.current_pts else {
            return Ok(None);
        };
        if updated {
            self.upload_current_frame();
        }
        Ok(Some((&self.texture, actual)))
    }
}

impl Drop for SwVideoSource {
    fn drop(&mut self) {
        self.stop_child();
    }
}
