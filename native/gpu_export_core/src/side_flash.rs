//! Final full-screen post-processing passes shared by hardware encoding and WARP.
//! Downsample highlights before the two separable blur passes.
use super::*;
use serde_json::Value;
use windows::core::PCSTR;

#[derive(Clone, Debug)]
pub enum ScreenEffectSpec {
    SideFlash {
        params: [u8; 7],
    },
    Vignette {
        intensity: u8,
        size: u8,
        softness: u8,
        speed: u8,
    },
    ChromaticAberration {
        intensity: u8,
        size: u8,
        softness: u8,
        speed: u8,
    },
    FilmGrain {
        intensity: u8,
        size: u8,
        softness: u8,
        speed: u8,
    },
    CrtScanlines {
        intensity: u8,
        size: u8,
        softness: u8,
        speed: u8,
    },
    DreamyBloom {
        intensity: u8,
        size: u8,
        softness: u8,
        speed: u8,
    },
    VhsRetro {
        intensity: u8,
        size: u8,
        softness: u8,
        speed: u8,
    },
}

fn parse_u8_0_100(value: &Value, field: &str) -> Result<u8, String> {
    let n = value
        .as_u64()
        .ok_or_else(|| format!("Screen effect '{field}' must be an integer in 0..100"))?;
    if n > 100 {
        return Err(format!("Screen effect '{field}' must be in 0..100"));
    }
    Ok(n as u8)
}

impl ScreenEffectSpec {
    pub fn parse_json_list(raw: &str) -> Result<Vec<Self>, String> {
        let root: Value = serde_json::from_str(raw)
            .map_err(|e| format!("Invalid screen effects settings: {e}"))?;
        let items = root
            .as_array()
            .ok_or_else(|| "Screen effects JSON must be an array".to_string())?;
        let mut specs = Vec::with_capacity(items.len());
        for item in items {
            let obj = item
                .as_object()
                .ok_or_else(|| "Each screen effect entry must be an object".to_string())?;
            let kind = obj
                .get("type")
                .and_then(Value::as_str)
                .ok_or_else(|| "Screen effect entry is missing string 'type'".to_string())?;
            let spec = if kind == "side_flash" {
                let arr = obj
                    .get("params")
                    .and_then(Value::as_array)
                    .filter(|a| a.len() == 7)
                    .ok_or_else(|| "side_flash requires a 7-element 'params' array".to_string())?;
                let mut params = [0u8; 7];
                for (slot, val) in params.iter_mut().zip(arr.iter()) {
                    *slot = parse_u8_0_100(val, "params")?;
                }
                Self::SideFlash { params }
            } else {
                let intensity = parse_u8_0_100(
                    obj.get("intensity").unwrap_or(&Value::from(50)),
                    "intensity",
                )?;
                let size = parse_u8_0_100(obj.get("size").unwrap_or(&Value::from(50)), "size")?;
                let softness = parse_u8_0_100(
                    obj.get("softness").unwrap_or(&Value::from(50)),
                    "softness",
                )?;
                let speed = parse_u8_0_100(obj.get("speed").unwrap_or(&Value::from(25)), "speed")?;
                match kind {
                    "vignette" => Self::Vignette { intensity, size, softness, speed },
                    "chromatic_aberration" => {
                        Self::ChromaticAberration { intensity, size, softness, speed }
                    }
                    "film_grain" => Self::FilmGrain { intensity, size, softness, speed },
                    "crt_scanlines" => Self::CrtScanlines { intensity, size, softness, speed },
                    "dreamy_bloom" => Self::DreamyBloom { intensity, size, softness, speed },
                    "vhs_retro" => Self::VhsRetro { intensity, size, softness, speed },
                    other => return Err(format!("Unsupported screen effect type: '{other}'")),
                }
            };
            spec.validate()?;
            specs.push(spec);
        }
        Ok(specs)
    }

    pub fn validate(&self) -> Result<(), String> {
        let out_of_range = match self {
            Self::SideFlash { params } => params.iter().any(|&x| x > 100),
            Self::Vignette { intensity, size, softness, speed }
            | Self::ChromaticAberration { intensity, size, softness, speed }
            | Self::FilmGrain { intensity, size, softness, speed }
            | Self::CrtScanlines { intensity, size, softness, speed }
            | Self::DreamyBloom { intensity, size, softness, speed }
            | Self::VhsRetro { intensity, size, softness, speed } => {
                [*intensity, *size, *softness, *speed].iter().any(|&x| x > 100)
            }
        };
        if out_of_range {
            return Err("Screen effect controls must be in 0..100".into());
        }
        Ok(())
    }
}

const SHADER: &str = r#"
cbuffer Params : register(b0) {
    float4 frame; // reciprocal dimensions and normalized camera displacement / extra
    float4 controls; // effect parameters
    float4 film; // texture/time parameters and low-resolution reciprocal dimensions
};
Texture2D<float4> src : register(t0);
Texture2D<float4> halo : register(t1);
SamplerState linearMirror : register(s0);
float3 grade(float3 x) {
    float3 y = float3(.020,.017,.040) + float3(.310,.339,.404)*x
        + float3(.398,.524,.471)*max(x-.18,0)
        + float3(1.30,.780,.738)*max(x-.45,0)
        - float3(1.163,.659,.756)*max(x-.65,0);
    return saturate(lerp(x, saturate(y), controls.x));
}
float4 highlights(float4 pos : SV_Position) : SV_Target {
    float3 light = 0;
    [unroll] for (int j=0; j<4; ++j) {
        [unroll] for (int i=0; i<4; ++i) {
            float2 uv = (pos.xy + (float2(i,j)-1.5)*.25)*film.zw;
            float3 c = src.SampleLevel(linearMirror,uv,0).rgb;
            c *= sqrt(c);
            float l = dot(c,float3(.299,.587,.114));
            light += c*saturate((l-.175)*30)/max(l,.1);
        }
    }
    return float4(light/48,1);
}
float4 blur(float2 uv, float2 axis) {
    float3 sum = 0;
    float divisor = 0;
    [unroll] for(int i=-12; i<=12; ++i) {
        float w=exp(-.5*i*i/16.);
        sum += w*src.SampleLevel(linearMirror,uv+axis*i*controls.z,0).rgb;
        divisor+=w;
    }
    return float4(sum/divisor,1);
}
float4 blurX(float4 pos : SV_Position) : SV_Target {
    return blur(pos.xy*film.zw,float2(1./160,0));
}
float4 blurY(float4 pos : SV_Position) : SV_Target {
    return blur(pos.xy*film.zw,float2(0,1./90));
}
float hash(float2 p) {
    float3 q = frac(p.xyx * .1031);
    q += dot(q,q.yzx + 33.33);
    return frac((q.x+q.y)*q.z);
}
float4 finishFlash(float4 pos : SV_Position) : SV_Target {
    float2 uv = pos.xy*frame.xy-frame.zw;
    float3 c = grade(src.SampleLevel(linearMirror,uv,0).rgb);
    float3 glow = halo.SampleLevel(linearMirror,uv,0).rgb;
    c += (1-c)*glow*controls.y*float3(.95,1.03,1.06);
    float scratch = saturate(1-abs(uv.x-hash(float2(film.y,2)))*960);
    float grain = hash(pos.xy+film.y)-.5;
    c += film.x*(.006*grain+.025*scratch+float3(.0016,.0003,.0016));
    return float4(saturate(c),1);
}
float4 vignettePass(float4 pos : SV_Position) : SV_Target {
    float2 uv = pos.xy * frame.xy;
    float3 c = src.SampleLevel(linearMirror, uv, 0).rgb;
    float2 centered = (uv - 0.5) * 2.0;
    float d = length(centered);
    float edge = smoothstep(controls.y, controls.y + controls.z, d);
    float factor = saturate(1.0 - edge * controls.x);
    return float4(saturate(c * factor), 1.0);
}
float4 chromaticPass(float4 pos : SV_Position) : SV_Target {
    float2 uv = pos.xy * frame.xy;
    float edgeBias = controls.y;
    float maxShift = controls.x;
    float2 offset = lerp(float2(0.5, 0.0), uv - 0.5, edgeBias) * maxShift;
    float r = src.SampleLevel(linearMirror, saturate(uv + offset), 0).r;
    float g = src.SampleLevel(linearMirror, uv, 0).g;
    float b = src.SampleLevel(linearMirror, saturate(uv - offset), 0).b;
    return float4(saturate(float3(r, g, b)), 1.0);
}
float4 filmGrainPass(float4 pos : SV_Position) : SV_Target {
    float2 uv = pos.xy * frame.xy;
    float3 c = src.SampleLevel(linearMirror, uv, 0).rgb;
    float fade = controls.z;
    if (fade > 0.0) {
        c = c * (1.0 - fade * 0.14) + fade * float3(0.055, 0.048, 0.042);
    }
    if (controls.x > 0.0) {
        float2 cellCoord = floor((pos.xy - 0.5) / controls.y) + film.y * 17.31;
        float noise = (hash(cellCoord) - 0.5) * controls.x * 0.26;
        c += noise;
    }
    return float4(saturate(c), 1.0);
}
float4 crtScanlinesPass(float4 pos : SV_Position) : SV_Target {
    float2 uv = pos.xy * frame.xy;
    float3 c = src.SampleLevel(linearMirror, uv, 0).rgb;
    float wave = 0.5 + 0.5 * sin((pos.y / controls.y + film.x) * 6.2831853);
    float scanMul = 1.0 - controls.x * 0.55 * (1.0 - wave);
    float2 centered = (uv - 0.5) * 2.0;
    float vig = saturate(1.0 - controls.z * 0.24 * dot(centered, centered));
    return float4(saturate(c * scanMul * vig * film.y), 1.0);
}
float4 dreamyHighlights(float4 pos : SV_Position) : SV_Target {
    float3 light = 0;
    float threshold = controls.w;
    float invSpan = 1.0 / max(1.0 - threshold, 0.05);
    [unroll] for (int j=0; j<4; ++j) {
        [unroll] for (int i=0; i<4; ++i) {
            float2 uv = (pos.xy + (float2(i,j)-1.5)*.25)*film.zw;
            float3 c = src.SampleLevel(linearMirror, uv, 0).rgb;
            float l = dot(c, float3(.299, .587, .114));
            float m = saturate((l - threshold) * invSpan);
            light += c * m;
        }
    }
    return float4(light / 16.0, 1.0);
}
float4 finishDreamyBloom(float4 pos : SV_Position) : SV_Target {
    float2 uv = pos.xy * frame.xy;
    float3 c = src.SampleLevel(linearMirror, uv, 0).rgb;
    float3 glow = halo.SampleLevel(linearMirror, uv, 0).rgb;
    c += (1.0 - c) * glow * controls.y * float3(1.04, 1.00, 1.06);
    return float4(saturate(c), 1.0);
}
float4 vhsRetroPass(float4 pos : SV_Position) : SV_Target {
    float2 uv = pos.xy * frame.xy;
    float amt = controls.x;
    float tracking = controls.y;
    float chromaDx = controls.z;
    float t = film.x;
    float tick = film.y;
    float wobble = sin(uv.y * 28.0 + t * 5.0) * 0.0025 * amt;
    float bandY = frac(t * 0.18);
    float dBand = (uv.y - bandY) / 0.045;
    float band = exp(-dBand * dBand);
    float rowNoise = hash(float2(floor(uv.y * 240.0), tick)) - 0.5;
    float jitter = rowNoise * 0.018 * tracking * band;
    float baseX = uv.x + wobble + jitter;
    float r = src.SampleLevel(linearMirror, float2(saturate(baseX + chromaDx), uv.y), 0).r;
    float g = src.SampleLevel(linearMirror, float2(saturate(baseX), uv.y), 0).g;
    float b = src.SampleLevel(linearMirror, float2(saturate(baseX - chromaDx), uv.y), 0).b;
    float snow = (hash((pos.xy - 0.5) + tick) - 0.5) * (0.08 * amt + 0.22 * tracking * band);
    return float4(saturate(float3(r, g, b) + snow), 1.0);
}
"#;

// Sampled relative light level over a single cycle, measured at 20 Hz.
const PULSE: [f64; 60] = [
    0.01, 0.288, 0.630, 0.644, 0.484, 0.414, 0.585, 0.794, 0.795, 0.782, 0.764, 0.590, 0.467,
    0.682, 0.956, 0.875, 0.430, 0.218, 0.195, 0.158, 0.240, 0.431, 0.462, 0.309, 0.179, 0.141,
    0.102, 0.182, 0.522, 0.652, 0.391, 0.093, 0.277, 0.684, 0.753, 0.500, 0.319, 0.555, 0.909,
    0.872, 0.546, 0.408, 0.561, 0.716, 0.698, 0.621, 0.586, 0.460, 0.378, 0.560, 0.847, 0.803,
    0.455, 0.279, 0.234, 0.191, 0.222, 0.291, 0.307, 0.170,
];

struct Surface {
    texture: ID3D11Texture2D,
    view: ID3D11RenderTargetView,
    srv: ID3D11ShaderResourceView,
}

fn view(
    device: &ID3D11Device,
    texture: &ID3D11Texture2D,
) -> Result<ID3D11ShaderResourceView, String> {
    let mut srv = None;
    unsafe { device.CreateShaderResourceView(texture, None, Some(&mut srv)) }
        .map_err(|e| format!("Side flash input: {e}"))?;
    srv.ok_or("Missing side flash input".into())
}

impl Surface {
    fn new(device: &ID3D11Device, width: u32, height: u32) -> Result<Self, String> {
        let mut texture = None;
        let mut target = None;
        unsafe {
            device
                .CreateTexture2D(
                    &D3D11_TEXTURE2D_DESC {
                        Width: width,
                        Height: height,
                        MipLevels: 1,
                        ArraySize: 1,
                        Format: DXGI_FORMAT_B8G8R8A8_UNORM,
                        SampleDesc: DXGI_SAMPLE_DESC {
                            Count: 1,
                            Quality: 0,
                        },
                        Usage: D3D11_USAGE_DEFAULT,
                        BindFlags: (D3D11_BIND_RENDER_TARGET | D3D11_BIND_SHADER_RESOURCE).0 as u32,
                        ..Default::default()
                    },
                    None,
                    Some(&mut texture),
                )
                .map_err(|e| format!("Side flash surface: {e}"))?;
            let texture = texture.ok_or("Missing side flash surface")?;
            device
                .CreateRenderTargetView(&texture, None, Some(&mut target))
                .map_err(|e| format!("Side flash target: {e}"))?;
            Ok(Self {
                srv: view(device, &texture)?,
                texture,
                view: target.ok_or("Missing side flash view")?,
            })
        }
    }
}

pub(super) struct FlashPass {
    shaders: [ID3D11PixelShader; 4],
    vignette_shader: ID3D11PixelShader,
    chromatic_shader: ID3D11PixelShader,
    film_grain_shader: ID3D11PixelShader,
    crt_shader: ID3D11PixelShader,
    dreamy_highlights_shader: ID3D11PixelShader,
    dreamy_finish_shader: ID3D11PixelShader,
    vhs_shader: ID3D11PixelShader,
    sampler: ID3D11SamplerState,
    constants: ID3D11Buffer,
    source: ID3D11ShaderResourceView,
    low: [Surface; 2],
    output: Surface,
    width: u32,
    height: u32,
}

impl FlashPass {
    pub(super) fn new(
        device: &ID3D11Device,
        input: &ID3D11Texture2D,
        width: u32,
        height: u32,
    ) -> Result<Self, String> {
        let shader = |entry: PCSTR| -> Result<ID3D11PixelShader, String> {
            let mut result = None;
            unsafe {
                device.CreatePixelShader(
                    &compile(SHADER, entry, s!("ps_5_0"))?,
                    None,
                    Some(&mut result),
                )
            }
            .map_err(|e| format!("Side flash shader: {e}"))?;
            result.ok_or("Missing side flash shader".into())
        };
        let mut sampler = None;
        let mut constants = None;
        unsafe {
            device
                .CreateSamplerState(
                    &D3D11_SAMPLER_DESC {
                        Filter: D3D11_FILTER_MIN_MAG_LINEAR_MIP_POINT,
                        AddressU: D3D11_TEXTURE_ADDRESS_MIRROR,
                        AddressV: D3D11_TEXTURE_ADDRESS_MIRROR,
                        AddressW: D3D11_TEXTURE_ADDRESS_MIRROR,
                        MaxAnisotropy: 1,
                        ComparisonFunc: D3D11_COMPARISON_NEVER,
                        ..Default::default()
                    },
                    Some(&mut sampler),
                )
                .map_err(|e| format!("Side flash sampler: {e}"))?;
            device
                .CreateBuffer(
                    &D3D11_BUFFER_DESC {
                        ByteWidth: 48,
                        Usage: D3D11_USAGE_DEFAULT,
                        BindFlags: D3D11_BIND_CONSTANT_BUFFER.0 as u32,
                        ..Default::default()
                    },
                    None,
                    Some(&mut constants),
                )
                .map_err(|e| format!("Side flash buffer: {e}"))?;
        }
        Ok(Self {
            shaders: [
                shader(s!("highlights"))?,
                shader(s!("blurX"))?,
                shader(s!("blurY"))?,
                shader(s!("finishFlash"))?,
            ],
            vignette_shader: shader(s!("vignettePass"))?,
            chromatic_shader: shader(s!("chromaticPass"))?,
            film_grain_shader: shader(s!("filmGrainPass"))?,
            crt_shader: shader(s!("crtScanlinesPass"))?,
            dreamy_highlights_shader: shader(s!("dreamyHighlights"))?,
            dreamy_finish_shader: shader(s!("finishDreamyBloom"))?,
            vhs_shader: shader(s!("vhsRetroPass"))?,
            sampler: sampler.ok_or("Missing side flash sampler")?,
            constants: constants.ok_or("Missing side flash constants")?,
            source: view(device, input)?,
            low: [
                Surface::new(device, 240, 135)?,
                Surface::new(device, 240, 135)?,
            ],
            output: Surface::new(device, width, height)?,
            width,
            height,
        })
    }

    pub(super) fn output(&self) -> &ID3D11Texture2D {
        &self.output.texture
    }

    fn draw_single_pass(
        &self,
        ctx: &ID3D11DeviceContext,
        shader: &ID3D11PixelShader,
        data: [f32; 12],
    ) {
        unsafe {
            ctx.UpdateSubresource(&self.constants, 0, None, data.as_ptr().cast(), 0, 0);
            ctx.PSSetConstantBuffers(0, Some(&[Some(self.constants.clone())]));
            ctx.PSSetSamplers(0, Some(&[Some(self.sampler.clone())]));
            ctx.RSSetViewports(Some(&[D3D11_VIEWPORT {
                Width: self.width as f32,
                Height: self.height as f32,
                MaxDepth: 1.0,
                ..Default::default()
            }]));
            ctx.OMSetRenderTargets(Some(&[Some(self.output.view.clone())]), None);
            ctx.PSSetShader(shader, None);
            ctx.PSSetShaderResources(0, Some(&[Some(self.source.clone()), None]));
            ctx.Draw(3, 0);
            ctx.PSSetShaderResources(0, Some(&[None, None]));
            ctx.OMSetRenderTargets(None, None);
            ctx.PSSetSamplers(0, Some(&[None]));
        }
    }

    pub(super) fn draw(
        &self,
        ctx: &ID3D11DeviceContext,
        effect: &ScreenEffectSpec,
        seconds: f64,
    ) {
        match *effect {
            ScreenEffectSpec::SideFlash { params } => self.draw_side_flash(ctx, params, seconds),
            ScreenEffectSpec::Vignette {
                intensity,
                size,
                softness,
                speed,
            } => {
                let amt = intensity as f64 / 100.0;
                let pulse = if speed > 0 {
                    1.0 + 0.12 * (seconds * (0.5 + speed as f64 * 0.04) * std::f64::consts::TAU).sin()
                } else {
                    1.0
                };
                let inner = 0.20 + (size as f64 / 100.0) * 0.55;
                let feather = 0.12 + (softness as f64 / 100.0) * 0.65;
                let data = [
                    1.0 / self.width as f64,
                    1.0 / self.height as f64,
                    0.0,
                    0.0,
                    amt * 0.92 * pulse,
                    inner,
                    feather,
                    0.0,
                    0.0,
                    0.0,
                    1.0 / 240.0,
                    1.0 / 135.0,
                ]
                .map(|v| v as f32);
                self.draw_single_pass(ctx, &self.vignette_shader, data);
            }
            ScreenEffectSpec::ChromaticAberration {
                intensity,
                size,
                softness: _,
                speed,
            } => {
                let amt = intensity as f64 / 100.0;
                let drift = if speed > 0 {
                    1.0 + 0.35 * (seconds * (0.6 + speed as f64 * 0.05) * std::f64::consts::TAU).sin()
                } else {
                    1.0
                };
                let data = [
                    1.0 / self.width as f64,
                    1.0 / self.height as f64,
                    0.0,
                    0.0,
                    amt * 0.018 * drift,
                    size as f64 / 100.0,
                    0.0,
                    0.0,
                    0.0,
                    0.0,
                    1.0 / 240.0,
                    1.0 / 135.0,
                ]
                .map(|v| v as f32);
                self.draw_single_pass(ctx, &self.chromatic_shader, data);
            }
            ScreenEffectSpec::FilmGrain {
                intensity,
                size,
                softness,
                speed,
            } => {
                let amt = intensity as f64 / 100.0;
                let cell = 1.0 + (size as f64 / 100.0) * 3.0;
                let fade = softness as f64 / 100.0;
                let tick = (seconds * (6.0 + speed as f64 * 0.24)).floor() % 1000.0;
                let data = [
                    1.0 / self.width as f64,
                    1.0 / self.height as f64,
                    0.0,
                    0.0,
                    amt,
                    cell,
                    fade,
                    0.0,
                    0.0,
                    tick,
                    1.0 / 240.0,
                    1.0 / 135.0,
                ]
                .map(|v| v as f32);
                self.draw_single_pass(ctx, &self.film_grain_shader, data);
            }
            ScreenEffectSpec::CrtScanlines {
                intensity,
                size,
                softness,
                speed,
            } => {
                let amt = intensity as f64 / 100.0;
                let spacing = 2.0 + (size as f64 / 100.0) * 6.0;
                let curve = softness as f64 / 100.0;
                let roll = seconds * (speed as f64 * 0.35);
                let flicker = 1.0 - 0.05 * (speed as f64 / 100.0) * (0.5 + 0.5 * (seconds * 47.0).sin());
                let data = [
                    1.0 / self.width as f64,
                    1.0 / self.height as f64,
                    0.0,
                    0.0,
                    amt,
                    spacing,
                    curve,
                    0.0,
                    roll,
                    flicker,
                    1.0 / 240.0,
                    1.0 / 135.0,
                ]
                .map(|v| v as f32);
                self.draw_single_pass(ctx, &self.crt_shader, data);
            }
            ScreenEffectSpec::DreamyBloom {
                intensity,
                size,
                softness,
                speed,
            } => {
                let amt = intensity as f64 / 100.0;
                let pulse = if speed > 0 {
                    1.0 + 0.14 * (seconds * (0.4 + speed as f64 * 0.03) * std::f64::consts::TAU).sin()
                } else {
                    1.0
                };
                let threshold = 0.15 + (1.0 - softness as f64 / 100.0) * 0.55;
                let spread = 0.4 + (size as f64 / 100.0) * 1.6;
                let data = [
                    1.0 / self.width as f64,
                    1.0 / self.height as f64,
                    0.0,
                    0.0,
                    amt,
                    amt * 1.15 * pulse,
                    spread,
                    threshold,
                    0.0,
                    0.0,
                    1.0 / 240.0,
                    1.0 / 135.0,
                ]
                .map(|v| v as f32);
                unsafe {
                    ctx.UpdateSubresource(&self.constants, 0, None, data.as_ptr().cast(), 0, 0);
                    ctx.PSSetConstantBuffers(0, Some(&[Some(self.constants.clone())]));
                    ctx.PSSetSamplers(0, Some(&[Some(self.sampler.clone())]));
                    let pass_shaders = [
                        &self.dreamy_highlights_shader,
                        &self.shaders[1],
                        &self.shaders[2],
                        &self.dreamy_finish_shader,
                    ];
                    for (index, (input, target)) in [
                        (&self.source, &self.low[0]),
                        (&self.low[0].srv, &self.low[1]),
                        (&self.low[1].srv, &self.low[0]),
                        (&self.source, &self.output),
                    ]
                    .into_iter()
                    .enumerate()
                    {
                        let (w, h) = if index == 3 {
                            (self.width, self.height)
                        } else {
                            (240, 135)
                        };
                        ctx.RSSetViewports(Some(&[D3D11_VIEWPORT {
                            Width: w as f32,
                            Height: h as f32,
                            MaxDepth: 1.0,
                            ..Default::default()
                        }]));
                        ctx.OMSetRenderTargets(Some(&[Some(target.view.clone())]), None);
                        ctx.PSSetShader(pass_shaders[index], None);
                        let halo = (index == 3).then(|| self.low[0].srv.clone());
                        ctx.PSSetShaderResources(0, Some(&[Some(input.clone()), halo]));
                        ctx.Draw(3, 0);
                        ctx.PSSetShaderResources(0, Some(&[None, None]));
                    }
                    ctx.OMSetRenderTargets(None, None);
                    ctx.PSSetSamplers(0, Some(&[None]));
                }
            }
            ScreenEffectSpec::VhsRetro {
                intensity,
                size,
                softness,
                speed,
            } => {
                let amt = intensity as f64 / 100.0;
                let tracking = size as f64 / 100.0;
                let bleed = softness as f64 / 100.0;
                let t = seconds * (0.4 + speed as f64 * 0.03);
                let chroma_dx = (0.0015 + 0.009 * bleed) * (0.4 + 0.6 * amt);
                let tick = (t * 24.0).floor() % 1000.0;
                let data = [
                    1.0 / self.width as f64,
                    1.0 / self.height as f64,
                    0.0,
                    0.0,
                    amt,
                    tracking,
                    chroma_dx,
                    0.0,
                    t,
                    tick,
                    1.0 / 240.0,
                    1.0 / 135.0,
                ]
                .map(|v| v as f32);
                self.draw_single_pass(ctx, &self.vhs_shader, data);
            }
        }
    }

    fn draw_side_flash(&self, ctx: &ID3D11DeviceContext, settings: [u8; 7], seconds: f64) {
        let [filter, strength, glow, range, thickness, speed, texture] = settings.map(f64::from);
        let t = seconds * (0.5 + speed * 0.015);
        let a = std::f64::consts::TAU * t * 0.7 / 3.0;
        let wave = 0.837 * (2.0 * a).sin() + 0.087 * (4.0 * a).sin();
        let dx = wave - 0.832 * a.sin() - 0.122 * (3.0 * a).sin();
        let dy = -wave - 0.834 * a.sin();
        let phase = (t * 20.0) % 60.0;
        let i = phase as usize;
        let pulse = PULSE[i] + (PULSE[(i + 1) % 60] - PULSE[i]) * phase.fract();
        // With grading disabled, the measured glow is about 60% stronger.
        let gain = 1.0 + 0.6 * (1.0 - filter / 75.0);
        let intensity = glow / 50.0 * (range / 76.0).sqrt() * (1.02 + 0.71 * pulse) * gain;
        let data = [
            1.0 / self.width as f64,
            1.0 / self.height as f64,
            dx * strength / 8000.0,
            dy * strength / 4500.0,
            filter / 75.0,
            intensity,
            (range / 76.0) * (1.0 + thickness / 80.0),
            thickness,
            texture / 70.0,
            (t * 12.0).floor() % 1000.0,
            1.0 / 240.0,
            1.0 / 135.0,
        ]
        .map(|v| v as f32);
        unsafe {
            ctx.UpdateSubresource(&self.constants, 0, None, data.as_ptr().cast(), 0, 0);
            ctx.PSSetConstantBuffers(0, Some(&[Some(self.constants.clone())]));
            ctx.PSSetSamplers(0, Some(&[Some(self.sampler.clone())]));
            for (index, (input, target)) in [
                (&self.source, &self.low[0]),
                (&self.low[0].srv, &self.low[1]),
                (&self.low[1].srv, &self.low[0]),
                (&self.source, &self.output),
            ]
            .into_iter()
            .enumerate()
            {
                let (w, h) = if index == 3 {
                    (self.width, self.height)
                } else {
                    (240, 135)
                };
                ctx.RSSetViewports(Some(&[D3D11_VIEWPORT {
                    Width: w as f32,
                    Height: h as f32,
                    MaxDepth: 1.0,
                    ..Default::default()
                }]));
                ctx.OMSetRenderTargets(Some(&[Some(target.view.clone())]), None);
                ctx.PSSetShader(&self.shaders[index], None);
                let halo = (index == 3).then(|| self.low[0].srv.clone());
                ctx.PSSetShaderResources(0, Some(&[Some(input.clone()), halo]));
                ctx.Draw(3, 0);
                ctx.PSSetShaderResources(0, Some(&[None, None]));
            }
            ctx.OMSetRenderTargets(None, None);
            ctx.PSSetSamplers(0, Some(&[None]));
        }
    }
}
