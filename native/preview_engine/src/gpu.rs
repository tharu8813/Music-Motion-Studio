//! Render thread: owns the D3D11 device, textures and flip-model swap chain.

use std::collections::HashMap;
use std::mem::size_of;
use std::sync::Arc;
use std::time::{Duration, Instant};

use windows::core::{Interface, PCSTR};
use windows::Win32::Foundation::{CloseHandle, HANDLE, HMODULE, HWND, RECT};
use windows::Win32::Graphics::Direct3D::Fxc::{D3DCompile, D3DCOMPILE_OPTIMIZATION_LEVEL3};
use windows::Win32::Graphics::Direct3D::*;
use windows::Win32::Graphics::Direct3D11::*;
use windows::Win32::Graphics::Dxgi::Common::*;
use windows::Win32::Graphics::Dxgi::*;
use windows::Win32::System::Threading::*;

use crate::state::{Capture, Kind, Layer, Scene, Shape, Shared, Status, Upload};

const BACKGROUND: [f32; 4] = [0.066, 0.094, 0.125, 1.0];
const SHADER: &str = include_str!("layer.hlsl");

type Result<T> = std::result::Result<T, String>;

trait Context<T> {
    fn context(self, what: &str) -> Result<T>;
}
impl<T> Context<T> for windows::core::Result<T> {
    fn context(self, what: &str) -> Result<T> {
        self.map_err(|error| format!("{what}: {error}"))
    }
}

/// Auto-reset event that wakes Qt without entering Python on this thread.
struct Signal(HANDLE);
impl Signal {
    fn set(&self) {
        unsafe { let _ = SetEvent(self.0); }
    }
}

#[repr(C)]
#[derive(Clone, Copy)]
struct Constants {
    quad: [f32; 4],
    transform: [f32; 4],
    color: [f32; 4],
    texel: [f32; 4],
    mode: [i32; 4],
    sampling: [i32; 4],
}

struct Texture {
    shape: Shape,
    planes: Vec<(ID3D11Texture2D, ID3D11ShaderResourceView)>,
}

struct SwapChain {
    chain: IDXGISwapChain2,
    waitable: HANDLE,
    target: Option<ID3D11RenderTargetView>,
    size: (u32, u32),
}
impl Drop for SwapChain {
    fn drop(&mut self) {
        unsafe { let _ = CloseHandle(self.waitable); }
    }
}

struct Renderer {
    device: ID3D11Device,
    context: ID3D11DeviceContext,
    vertex: ID3D11VertexShader,
    pixel: ID3D11PixelShader,
    constants: ID3D11Buffer,
    blend: ID3D11BlendState,
    rasterizer: ID3D11RasterizerState,
    sampler: ID3D11SamplerState,
    textures: HashMap<u64, Texture>,
    swap: Option<SwapChain>,
    adapter: String,
}

pub fn run(shared: Arc<Shared>, event: isize) {
    let signal = Signal(HANDLE(event as *mut _));
    unsafe { let _ = SetThreadPriority(GetCurrentThread(), THREAD_PRIORITY_ABOVE_NORMAL); }
    let outcome = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        serve(&shared, &signal)
    })).unwrap_or_else(|_| Err("The preview render thread stopped unexpectedly.".into()));
    let mut state = shared.lock();
    state.release_pixels();
    if let Err(error) = outcome {
        state.status = Status::Failed;
        state.error = error;
        drop(state);
        signal.set();
    }
}

fn serve(shared: &Shared, signal: &Signal) -> Result<()> {
    let mut renderer = Renderer::new()?;
    let (window, size) = { let state = shared.lock(); (state.window, state.size) };
    if window != 0 {
        renderer.attach(window, size)?;
    }
    {
        let mut state = shared.lock();
        state.adapter = renderer.adapter.clone();
        state.status = Status::Ready;
    }
    signal.set();
    let mut active = Scene::default();
    let mut overlays = Vec::new();
    loop {
        {
            let mut state = shared.lock();
            while !(state.closing || state.scene.is_some() || state.redraw
                || state.window_changed || !state.captures.is_empty())
            {
                state = shared.wake.wait(state).unwrap_or_else(|p| p.into_inner());
            }
            if state.closing {
                return Ok(());
            }
            if state.window_changed {
                state.window_changed = false;
                let (window, size) = (state.window, state.size);
                drop(state);
                renderer.swap = None;
                renderer.flush();
                if window != 0 {
                    renderer.attach(window, size)?;
                }
            }
        }
        // Wait for the display before collecting work: the newest scene wins,
        // and the GUI thread is free to prepare another one meanwhile.
        if let Some(swap) = &renderer.swap {
            unsafe { WaitForSingleObjectEx(swap.waitable, 100, false) };
        }
        let started = Instant::now();
        let (scene, uploads, retired, captures, size) = {
            let mut state = shared.lock();
            if state.window_changed {
                continue;
            }
            state.redraw = false;
            overlays.clone_from(&state.overlays);
            (state.scene.take(), std::mem::take(&mut state.uploads),
             std::mem::take(&mut state.retired), std::mem::take(&mut state.captures), state.size)
        };
        for key in retired {
            renderer.textures.remove(&key);
        }
        let mut consumed = Vec::with_capacity(uploads.len());
        for (key, upload) in uploads {
            renderer.upload(key, &upload)?;
            consumed.push(upload.data);
        }
        let new_scene = scene.is_some();
        if let Some(scene) = scene {
            active = scene;
        }
        for reply in captures {
            let _ = reply.send(renderer.capture(&active, &overlays, size));
        }
        let presented = renderer.present(&active, &overlays, size)?;
        let mut state = shared.lock();
        for data in consumed {
            state.recycle(data);
        }
        state.stats.render_seconds += started.elapsed().as_secs_f64();
        if presented || new_scene {
            state.stats.presented += 1;
            state.stats.presented_scenes += u64::from(new_scene);
            drop(state);
            signal.set();
        }
    }
}

fn compile(entry: &[u8], profile: &[u8]) -> Result<Vec<u8>> {
    let (mut code, mut errors) = (None, None);
    let result = unsafe {
        D3DCompile(SHADER.as_ptr().cast(), SHADER.len(), PCSTR::null(), None, None,
            PCSTR(entry.as_ptr()), PCSTR(profile.as_ptr()),
            D3DCOMPILE_OPTIMIZATION_LEVEL3, 0, &mut code, Some(&mut errors))
    };
    let bytes = |blob: &ID3DBlob| unsafe {
        std::slice::from_raw_parts(blob.GetBufferPointer() as *const u8, blob.GetBufferSize()).to_vec()
    };
    if let Err(error) = result {
        let detail = errors.as_ref().map(|b| String::from_utf8_lossy(&bytes(b)).into_owned());
        return Err(format!("Preview shader: {error} {}", detail.unwrap_or_default()));
    }
    code.as_ref().map(bytes).ok_or_else(|| "Preview shader produced no code".into())
}

impl Renderer {
    fn new() -> Result<Self> {
        let (mut device, mut context) = (None, None);
        unsafe {
            D3D11CreateDevice(None, D3D_DRIVER_TYPE_HARDWARE, HMODULE::default(),
                D3D11_CREATE_DEVICE_BGRA_SUPPORT,
                Some(&[D3D_FEATURE_LEVEL_11_1, D3D_FEATURE_LEVEL_11_0]),
                D3D11_SDK_VERSION, Some(&mut device), None, Some(&mut context))
        }.context("Create D3D11 device")?;
        let device: ID3D11Device = device.ok_or("Missing D3D11 device")?;
        let context: ID3D11DeviceContext = context.ok_or("Missing D3D11 context")?;
        let adapter = unsafe {
            device.cast::<IDXGIDevice>().and_then(|d| d.GetAdapter()).and_then(|a| a.GetDesc())
        }.map(|desc| {
            String::from_utf16_lossy(&desc.Description).trim_end_matches('\0').to_owned()
        }).unwrap_or_default();
        let vertex_code = compile(b"vs_main\0", b"vs_5_0\0")?;
        let pixel_code = compile(b"ps_main\0", b"ps_5_0\0")?;
        let (mut vertex, mut pixel, mut constants) = (None, None, None);
        let (mut blend, mut rasterizer, mut sampler) = (None, None, None);
        let mut blend_desc = D3D11_BLEND_DESC::default();
        blend_desc.RenderTarget[0] = D3D11_RENDER_TARGET_BLEND_DESC {
            BlendEnable: true.into(),
            SrcBlend: D3D11_BLEND_ONE,
            DestBlend: D3D11_BLEND_INV_SRC_ALPHA,
            BlendOp: D3D11_BLEND_OP_ADD,
            SrcBlendAlpha: D3D11_BLEND_ONE,
            DestBlendAlpha: D3D11_BLEND_INV_SRC_ALPHA,
            BlendOpAlpha: D3D11_BLEND_OP_ADD,
            RenderTargetWriteMask: D3D11_COLOR_WRITE_ENABLE_ALL.0 as u8,
        };
        unsafe {
            device.CreateVertexShader(&vertex_code, None, Some(&mut vertex)).context("Vertex shader")?;
            device.CreatePixelShader(&pixel_code, None, Some(&mut pixel)).context("Pixel shader")?;
            device.CreateBuffer(&D3D11_BUFFER_DESC {
                ByteWidth: size_of::<Constants>() as u32,
                Usage: D3D11_USAGE_DEFAULT,
                BindFlags: D3D11_BIND_CONSTANT_BUFFER.0 as u32,
                ..Default::default()
            }, None, Some(&mut constants)).context("Constant buffer")?;
            device.CreateBlendState(&blend_desc, Some(&mut blend)).context("Blend state")?;
            device.CreateRasterizerState(&D3D11_RASTERIZER_DESC {
                FillMode: D3D11_FILL_SOLID,
                CullMode: D3D11_CULL_NONE,
                ScissorEnable: true.into(),
                DepthClipEnable: true.into(),
                ..Default::default()
            }, Some(&mut rasterizer)).context("Rasterizer state")?;
            device.CreateSamplerState(&D3D11_SAMPLER_DESC {
                Filter: D3D11_FILTER_MIN_MAG_LINEAR_MIP_POINT,
                AddressU: D3D11_TEXTURE_ADDRESS_CLAMP,
                AddressV: D3D11_TEXTURE_ADDRESS_CLAMP,
                AddressW: D3D11_TEXTURE_ADDRESS_CLAMP,
                ComparisonFunc: D3D11_COMPARISON_NEVER,
                MaxLOD: f32::MAX,
                ..Default::default()
            }, Some(&mut sampler)).context("Sampler state")?;
        }
        Ok(Self {
            device, context, adapter,
            vertex: vertex.ok_or("Missing vertex shader")?,
            pixel: pixel.ok_or("Missing pixel shader")?,
            constants: constants.ok_or("Missing constant buffer")?,
            blend: blend.ok_or("Missing blend state")?,
            rasterizer: rasterizer.ok_or("Missing rasterizer state")?,
            sampler: sampler.ok_or("Missing sampler state")?,
            textures: HashMap::new(),
            swap: None,
        })
    }

    /// Flip-model buffers are only destroyed after deferred releases run.
    fn flush(&self) {
        unsafe {
            self.context.ClearState();
            self.context.Flush();
        }
    }

    fn attach(&mut self, window: isize, size: (u32, u32)) -> Result<()> {
        let window = HWND(window as *mut _);
        let size = (size.0.max(1), size.1.max(1));
        unsafe {
            let factory: IDXGIFactory2 = self.device.cast::<IDXGIDevice>()
                .and_then(|d| d.GetAdapter()).and_then(|a| a.GetParent()).context("DXGI factory")?;
            let chain: IDXGISwapChain2 = factory.CreateSwapChainForHwnd(
                &self.device, window, &DXGI_SWAP_CHAIN_DESC1 {
                    Width: size.0,
                    Height: size.1,
                    Format: DXGI_FORMAT_B8G8R8A8_UNORM,
                    SampleDesc: DXGI_SAMPLE_DESC { Count: 1, Quality: 0 },
                    BufferUsage: DXGI_USAGE_RENDER_TARGET_OUTPUT,
                    BufferCount: 3,
                    Scaling: DXGI_SCALING_STRETCH,
                    SwapEffect: DXGI_SWAP_EFFECT_FLIP_DISCARD,
                    AlphaMode: DXGI_ALPHA_MODE_IGNORE,
                    Flags: DXGI_SWAP_CHAIN_FLAG_FRAME_LATENCY_WAITABLE_OBJECT.0 as u32,
                    ..Default::default()
                }, None, None).and_then(|chain| chain.cast()).context("Create swap chain")?;
            chain.SetMaximumFrameLatency(1).context("Set frame latency")?;
            let _ = factory.MakeWindowAssociation(window, DXGI_MWA_NO_ALT_ENTER);
            let waitable = chain.GetFrameLatencyWaitableObject();
            self.swap = Some(SwapChain { chain, waitable, target: None, size });
        }
        Ok(())
    }

    fn texture(&self, width: u32, height: u32, format: DXGI_FORMAT, bind: u32) -> Result<ID3D11Texture2D> {
        let mut texture = None;
        unsafe {
            self.device.CreateTexture2D(&D3D11_TEXTURE2D_DESC {
                Width: width,
                Height: height,
                MipLevels: 1,
                ArraySize: 1,
                Format: format,
                SampleDesc: DXGI_SAMPLE_DESC { Count: 1, Quality: 0 },
                Usage: if bind == 0 { D3D11_USAGE_STAGING } else { D3D11_USAGE_DEFAULT },
                BindFlags: bind,
                CPUAccessFlags: if bind == 0 { D3D11_CPU_ACCESS_READ.0 as u32 } else { 0 },
                MiscFlags: 0,
            }, None, Some(&mut texture))
        }.context("Allocate preview texture")?;
        texture.ok_or_else(|| "Missing preview texture".into())
    }

    fn upload(&mut self, key: u64, upload: &Upload) -> Result<()> {
        let shape = upload.shape;
        let layout: &[(u32, u32, DXGI_FORMAT, u32)] = &match shape.kind {
            Kind::Yuv { .. } => {
                let (width, height) = shape.chroma();
                vec![(shape.width, shape.height, DXGI_FORMAT_R8_UNORM, 1),
                     (width, height, DXGI_FORMAT_R8G8_UNORM, 2)]
            }
            _ => vec![(shape.width, shape.height, DXGI_FORMAT_B8G8R8A8_UNORM, 4)],
        };
        if self.textures.get(&key).is_none_or(|texture| texture.shape != shape) {
            self.textures.remove(&key);
            let mut planes = Vec::with_capacity(layout.len());
            for (width, height, format, _) in layout {
                let texture = self.texture(*width, *height, *format, D3D11_BIND_SHADER_RESOURCE.0 as u32)?;
                let mut view = None;
                unsafe { self.device.CreateShaderResourceView(&texture, None, Some(&mut view)) }
                    .context("Preview texture view")?;
                planes.push((texture, view.ok_or("Missing preview texture view")?));
            }
            self.textures.insert(key, Texture { shape, planes });
        }
        let mut offset = 0usize;
        for ((texture, _), (width, height, _, channels)) in self.textures[&key].planes.iter().zip(layout) {
            let stride = width * channels;
            unsafe {
                self.context.UpdateSubresource(
                    texture, 0, None, upload.data[offset..].as_ptr().cast(), stride, 0);
            }
            offset += stride as usize * *height as usize;
        }
        Ok(())
    }

    fn view(&self, texture: &ID3D11Texture2D) -> Result<ID3D11RenderTargetView> {
        let mut view = None;
        unsafe { self.device.CreateRenderTargetView(texture, None, Some(&mut view)) }
            .context("Preview output view")?;
        view.ok_or_else(|| "Missing preview output view".into())
    }

    fn draw(
        &self, scene: &Scene, overlays: &[Layer], target: &ID3D11RenderTargetView, size: (u32, u32),
    ) {
        let (width, height) = (f64::from(size.0), f64::from(size.1));
        let fit = Fit::new(scene.canvas, (width, height));
        unsafe {
            self.context.ClearRenderTargetView(target, &BACKGROUND);
            self.context.OMSetRenderTargets(Some(&[Some(target.clone())]), None);
            self.context.OMSetBlendState(&self.blend, None, u32::MAX);
            self.context.RSSetState(&self.rasterizer);
            self.context.RSSetViewports(Some(&[D3D11_VIEWPORT {
                TopLeftX: 0.0, TopLeftY: 0.0, Width: width as f32, Height: height as f32,
                MinDepth: 0.0, MaxDepth: 1.0,
            }]));
            self.context.IASetInputLayout(None);
            self.context.IASetPrimitiveTopology(D3D_PRIMITIVE_TOPOLOGY_TRIANGLESTRIP);
            self.context.VSSetShader(&self.vertex, None);
            self.context.PSSetShader(&self.pixel, None);
            self.context.VSSetConstantBuffers(0, Some(&[Some(self.constants.clone())]));
            self.context.PSSetConstantBuffers(0, Some(&[Some(self.constants.clone())]));
            self.context.PSSetSamplers(0, Some(&[Some(self.sampler.clone())]));
            self.context.RSSetScissorRects(Some(&[RECT {
                left: fit.x.round() as i32,
                top: fit.y.round() as i32,
                right: (fit.x + scene.canvas.0 * fit.scale).round() as i32,
                bottom: (fit.y + scene.canvas.1 * fit.scale).round() as i32,
            }]));
            self.draw_layers(&scene.layers, &fit, (width, height));
            if !overlays.is_empty() {
                self.context.RSSetScissorRects(Some(&[RECT {
                    left: 0, top: 0, right: size.0 as i32, bottom: size.1 as i32,
                }]));
                self.draw_layers(overlays, &Fit { x: 0.0, y: 0.0, scale: 1.0 }, (width, height));
            }
        }
    }

    unsafe fn draw_layers(&self, layers: &[Layer], fit: &Fit, output: (f64, f64)) {
        unsafe {
            for layer in layers {
                let Some(texture) = self.textures.get(&layer.texture) else { continue };
                let constants = layer_constants(layer, texture.shape, fit, output);
                self.context.UpdateSubresource(
                    &self.constants, 0, None, (&constants as *const Constants).cast(), 0, 0);
                self.context.PSSetShaderResources(0, Some(&[
                    texture.planes.first().map(|plane| plane.1.clone()),
                    texture.planes.get(1).map(|plane| plane.1.clone()),
                ]));
                self.context.Draw(4, 0);
            }
        }
    }

    fn present(&mut self, scene: &Scene, overlays: &[Layer], size: (u32, u32)) -> Result<bool> {
        let Some(mut swap) = self.swap.take() else { return Ok(false) };
        let size = (size.0.max(1), size.1.max(1));
        if swap.size != size {
            swap.target = None;
            self.flush();
            unsafe {
                swap.chain.ResizeBuffers(0, size.0, size.1, DXGI_FORMAT_UNKNOWN,
                    DXGI_SWAP_CHAIN_FLAG_FRAME_LATENCY_WAITABLE_OBJECT)
            }.context("Resize preview")?;
            swap.size = size;
        }
        if swap.target.is_none() {
            // D3D11 flip-model chains always expose the current buffer as 0.
            let buffer: ID3D11Texture2D = unsafe { swap.chain.GetBuffer(0) }.context("Preview back buffer")?;
            swap.target = Some(self.view(&buffer)?);
        }
        self.draw(scene, overlays, swap.target.as_ref().expect("created above"), size);
        // An occluded window is a success code; removal/reset is an error.
        unsafe { swap.chain.Present(1, DXGI_PRESENT(0)) }.ok().context("Present preview")?;
        self.swap = Some(swap);
        Ok(true)
    }

    fn capture(&self, scene: &Scene, overlays: &[Layer], size: (u32, u32)) -> Capture {
        let size = (size.0.max(1), size.1.max(1));
        let output = self.texture(size.0, size.1, DXGI_FORMAT_B8G8R8A8_UNORM, D3D11_BIND_RENDER_TARGET.0 as u32)?;
        self.draw(scene, overlays, &self.view(&output)?, size);
        let staging = self.texture(size.0, size.1, DXGI_FORMAT_B8G8R8A8_UNORM, 0)?;
        let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
        let row = size.0 as usize * 4;
        let mut pixels = Vec::with_capacity(row * size.1 as usize);
        unsafe {
            self.context.CopyResource(&staging, &output);
            self.context.Map(&staging, 0, D3D11_MAP_READ, 0, Some(&mut mapped)).context("Read preview")?;
            for y in 0..size.1 as usize {
                pixels.extend_from_slice(std::slice::from_raw_parts(
                    (mapped.pData as *const u8).add(y * mapped.RowPitch as usize), row));
            }
            self.context.Unmap(&staging, 0);
        }
        Ok((size.0, size.1, pixels))
    }
}

impl Drop for Renderer {
    fn drop(&mut self) {
        self.textures.clear();
        self.swap = None;
        self.flush();
    }
}

#[derive(Debug, PartialEq)]
struct Fit {
    x: f64,
    y: f64,
    scale: f64,
}

impl Fit {
    fn new(canvas: (f64, f64), output: (f64, f64)) -> Self {
        let mut scale = (output.0 / canvas.0.max(1.0)).min(output.1 / canvas.1.max(1.0));
        // A canvas rasterized for this window can round one pixel off. Show it
        // 1:1 on whole pixels rather than resampling it into a soft image.
        if (canvas.0 * (scale - 1.0)).abs() < 1.5 && (canvas.1 * (scale - 1.0)).abs() < 1.5 {
            scale = 1.0;
        }
        Self {
            x: ((output.0 - canvas.0 * scale) / 2.0).floor(),
            y: ((output.1 - canvas.1 * scale) / 2.0).floor(),
            scale,
        }
    }
}

fn layer_constants(layer: &Layer, shape: Shape, fit: &Fit, output: (f64, f64)) -> Constants {
    let [x, y, w, h] = layer.target.map(|value| value * fit.scale);
    let (sin, cos) = layer.rotation.to_radians().sin_cos();
    let ratio = (f64::from(shape.width) / w.max(1e-6), f64::from(shape.height) / h.max(1e-6));
    let taps = |ratio: f64| (ratio - 0.02).ceil().clamp(1.0, 8.0) as i32;
    let filter = if ratio.0.max(ratio.1) > 1.05 { 2 }
        else if ratio.0.min(ratio.1) < 0.97 { 1 } else { 0 };
    let color = layer.filter.unwrap_or([0.0, 1.0, 1.0]);
    let (kind, swap) = match shape.kind {
        Kind::Premultiplied => (0, false),
        Kind::Opaque => (1, false),
        Kind::Yuv { swap_uv } => (2, swap_uv),
    };
    Constants {
        quad: [(fit.x + x + w / 2.0) as f32, (fit.y + y + h / 2.0) as f32, w as f32, h as f32],
        transform: [cos as f32, sin as f32, output.0 as f32, output.1 as f32],
        color: [color[0], color[1], color[2], layer.opacity.clamp(0.0, 1.0)],
        texel: [shape.width as f32, shape.height as f32, ratio.0 as f32, ratio.1 as f32],
        mode: [kind, layer.full_range.into(), layer.matrix, swap.into()],
        sampling: [filter, taps(ratio.0), taps(ratio.1), layer.filter.is_some().into()],
    }
}

/// Wait for the render thread while still answering messages it sends to our
/// window: DXGI may call into the window's thread when a swap chain goes away.
pub fn join(thread: std::thread::JoinHandle<()>) {
    use windows::Win32::UI::WindowsAndMessaging::*;
    let deadline = Instant::now() + Duration::from_secs(3);
    while !thread.is_finished() {
        if Instant::now() > deadline {
            return; // A hung driver must not take the editor down with it.
        }
        let mut message = MSG::default();
        unsafe {
            let _ = PeekMessageW(&mut message, None, 0, 0, PM_NOREMOVE | PM_QS_SENDMESSAGE);
        }
        std::thread::sleep(Duration::from_millis(1));
    }
    let _ = thread.join();
}


#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn near_exact_canvas_is_shown_on_whole_pixels() {
        assert_eq!(Fit::new((960.0, 540.0), (961.0, 601.0)), Fit { x: 0.0, y: 30.0, scale: 1.0 });
        assert_eq!(Fit::new((1920.0, 1080.0), (960.0, 540.0)).scale, 0.5);
    }

    #[test]
    fn both_shader_stages_compile() {
        compile(b"vs_main\0", b"vs_5_0\0").unwrap();
        compile(b"ps_main\0", b"ps_5_0\0").unwrap();
    }
}
