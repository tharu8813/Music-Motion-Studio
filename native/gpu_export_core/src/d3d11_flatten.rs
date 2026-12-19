//! Vendor-neutral Canvas layer composition with an ordinary pixel shader.
//!
//! The D3D11 video processor can blend several alpha streams in one blit,
//! but how many (and whether at all) is a driver capability: NVIDIA reports
//! five streams, many Intel/AMD drivers report fewer or no alpha streams.
//! Every D3D11 feature-level-11 GPU supports this shader path. Its output is
//! one opaque BGRA texture, which the video processor then only converts to
//! NV12 (a single opaque stream, supported by all hardware video drivers).
#[path = "side_flash.rs"]
mod side_flash;
pub use side_flash::ScreenEffectSpec;

use windows::core::s;
use windows::Win32::Graphics::Direct3D::D3D_PRIMITIVE_TOPOLOGY_TRIANGLELIST;
use windows::Win32::Graphics::Direct3D11::*;
use windows::Win32::Graphics::Dxgi::Common::{DXGI_FORMAT_B8G8R8A8_UNORM, DXGI_SAMPLE_DESC};

use crate::d3d11_affine::compile;
use crate::d3d11_frame_pool::NativeNv12FramePool;

const SHADER: &str = r#"
cbuffer Layer : register(b0) { float4 layer; };
Texture2D<float4> source : register(t0);
float4 vertex(uint id : SV_VertexID) : SV_Position {
    return float4(id == 2 ? 3.0 : -1.0, id == 1 ? 3.0 : -1.0, 0.0, 1.0);
}
float4 pixel(float4 position : SV_Position) : SV_Target {
    float4 c = source.Load(int3(int2(position.xy), 0));
    // Straight alpha in, "source over" by the fixed-function blender.
    // The base stream is opaque: like the video processor, ignore its alpha.
    return float4(c.rgb, layer.y > 0.5 ? 1.0 : c.a * layer.x);
}
"#;

pub struct CanvasLayerFlattener {
    device: ID3D11Device,
    context: ID3D11DeviceContext,
    vertex: ID3D11VertexShader,
    pixel: ID3D11PixelShader,
    constants: ID3D11Buffer,
    blend: ID3D11BlendState,
    rasterizer: ID3D11RasterizerState,
    target: ID3D11Texture2D,
    view: ID3D11RenderTargetView,
    width: u32,
    height: u32,
    flash: Option<side_flash::FlashPass>,
    pub frames: u64,
    pub layer_draws: u64,
}

impl CanvasLayerFlattener {
    pub fn new(pool: &NativeNv12FramePool) -> Result<Self, String> {
        let device = pool.native_device().clone();
        let context = pool.native_context().clone();
        let (width, height) = pool.dimensions();
        let (mut vertex, mut pixel, mut constants, mut blend, mut rasterizer) = (None, None, None, None, None);
        let (mut target, mut view) = (None, None);
        let mut blend_desc = D3D11_BLEND_DESC::default();
        blend_desc.RenderTarget[0] = D3D11_RENDER_TARGET_BLEND_DESC {
            BlendEnable: true.into(),
            SrcBlend: D3D11_BLEND_SRC_ALPHA,
            DestBlend: D3D11_BLEND_INV_SRC_ALPHA,
            BlendOp: D3D11_BLEND_OP_ADD,
            SrcBlendAlpha: D3D11_BLEND_ONE,
            DestBlendAlpha: D3D11_BLEND_INV_SRC_ALPHA,
            BlendOpAlpha: D3D11_BLEND_OP_ADD,
            RenderTargetWriteMask: D3D11_COLOR_WRITE_ENABLE_ALL.0 as u8,
        };
        unsafe {
            device.CreateVertexShader(&compile(SHADER, s!("vertex"), s!("vs_5_0"))?, None, Some(&mut vertex))
                .map_err(|e| format!("Canvas flatten vertex shader: {e}"))?;
            device.CreatePixelShader(&compile(SHADER, s!("pixel"), s!("ps_5_0"))?, None, Some(&mut pixel))
                .map_err(|e| format!("Canvas flatten pixel shader: {e}"))?;
            device.CreateBuffer(&D3D11_BUFFER_DESC {
                ByteWidth: 16, Usage: D3D11_USAGE_DEFAULT,
                BindFlags: D3D11_BIND_CONSTANT_BUFFER.0 as u32, ..Default::default()
            }, None, Some(&mut constants)).map_err(|e| format!("Canvas flatten constants: {e}"))?;
            device.CreateBlendState(&blend_desc, Some(&mut blend))
                .map_err(|e| format!("Canvas flatten blend state: {e}"))?;
            device.CreateRasterizerState(&D3D11_RASTERIZER_DESC {
                FillMode: D3D11_FILL_SOLID, CullMode: D3D11_CULL_NONE,
                DepthClipEnable: true.into(), ..Default::default()
            }, Some(&mut rasterizer)).map_err(|e| format!("Canvas flatten rasterizer: {e}"))?;
            // RENDER_TARGET also makes the result a valid video processor input.
            device.CreateTexture2D(&D3D11_TEXTURE2D_DESC {
                Width: width, Height: height, MipLevels: 1, ArraySize: 1,
                Format: DXGI_FORMAT_B8G8R8A8_UNORM, SampleDesc: DXGI_SAMPLE_DESC { Count: 1, Quality: 0 },
                Usage: D3D11_USAGE_DEFAULT,
                BindFlags: (D3D11_BIND_RENDER_TARGET | D3D11_BIND_SHADER_RESOURCE).0 as u32,
                ..Default::default()
            }, None, Some(&mut target)).map_err(|e| format!("Canvas flatten target: {e}"))?;
            let target_ref = target.as_ref().ok_or("Missing Canvas flatten target")?;
            device.CreateRenderTargetView(target_ref, None, Some(&mut view))
                .map_err(|e| format!("Canvas flatten target view: {e}"))?;
        }
        Ok(Self {
            device, context,
            vertex: vertex.ok_or("Missing Canvas flatten vertex shader")?,
            pixel: pixel.ok_or("Missing Canvas flatten pixel shader")?,
            constants: constants.ok_or("Missing Canvas flatten constants")?,
            blend: blend.ok_or("Missing Canvas flatten blend state")?,
            rasterizer: rasterizer.ok_or("Missing Canvas flatten rasterizer")?,
            target: target.ok_or("Missing Canvas flatten target")?,
            view: view.ok_or("Missing Canvas flatten view")?,
            flash: None, width, height, frames: 0, layer_draws: 0,
        })
    }

    /// Blend full-frame straight-alpha layers bottom-to-top into one opaque
    /// texture. Commands stay ordered on the frame pool's immediate context.
    pub fn flatten(&mut self, layers: &[(&ID3D11Texture2D, f32)]) -> Result<&ID3D11Texture2D, String> {
        if layers.is_empty() {
            return Err("Canvas composition needs at least one layer".into());
        }
        unsafe {
            self.context.ClearRenderTargetView(&self.view, &[0.0, 0.0, 0.0, 1.0]);
            self.context.IASetInputLayout(None);
            self.context.IASetPrimitiveTopology(D3D_PRIMITIVE_TOPOLOGY_TRIANGLELIST);
            self.context.VSSetShader(&self.vertex, None);
            self.context.PSSetShader(&self.pixel, None);
            self.context.PSSetConstantBuffers(0, Some(&[Some(self.constants.clone())]));
            self.context.RSSetState(&self.rasterizer);
            self.context.RSSetViewports(Some(&[D3D11_VIEWPORT {
                TopLeftX: 0., TopLeftY: 0., Width: self.width as f32, Height: self.height as f32,
                MinDepth: 0., MaxDepth: 1.,
            }]));
            self.context.OMSetRenderTargets(Some(&[Some(self.view.clone())]), None);
            self.context.OMSetBlendState(&self.blend, None, u32::MAX);
        }
        for (index, (texture, opacity)) in layers.iter().enumerate() {
            let mut desc = D3D11_TEXTURE2D_DESC::default();
            unsafe { texture.GetDesc(&mut desc) };
            if (desc.Width, desc.Height) != (self.width, self.height) {
                self.unbind();
                return Err("Canvas composition layer must be full-frame".into());
            }
            let mut srv = None;
            if let Err(error) = unsafe { self.device.CreateShaderResourceView(*texture, None, Some(&mut srv)) } {
                self.unbind();
                return Err(format!("Canvas composition layer view: {error}"));
            }
            let data: [f32; 4] = [opacity.clamp(0.0, 1.0), if index == 0 { 1.0 } else { 0.0 }, 0.0, 0.0];
            unsafe {
                self.context.UpdateSubresource(&self.constants, 0, None, data.as_ptr().cast(), 0, 0);
                self.context.PSSetShaderResources(0, Some(&[srv]));
                self.context.Draw(3, 0);
                self.context.PSSetShaderResources(0, Some(&[None]));
            }
            self.layer_draws += 1;
        }
        self.unbind();
        self.frames += 1;
        Ok(&self.target)
    }

    pub fn flatten_with_effects(
        &mut self, layers: &[(&ID3D11Texture2D, f32)], effects: &[ScreenEffectSpec], seconds: f64,
    ) -> Result<&ID3D11Texture2D, String> {
        self.flatten(layers)?;
        if effects.is_empty() {
            return Ok(&self.target);
        }
        if self.flash.is_none() {
            self.flash = Some(side_flash::FlashPass::new(&self.device, &self.target, self.width, self.height)?);
        }
        let pass = self.flash.as_ref().unwrap();
        // flatten() leaves the full-screen triangle and rasterizer bound.
        for (index, settings) in effects.iter().enumerate() {
            if index > 0 {
                unsafe { self.context.CopyResource(&self.target, pass.output()) };
            }
            pass.draw(&self.context, settings, seconds);
        }
        Ok(pass.output())
    }

    fn unbind(&self) {
        unsafe {
            self.context.OMSetBlendState(None, None, u32::MAX);
            self.context.OMSetRenderTargets(None, None);
        }
    }
}
