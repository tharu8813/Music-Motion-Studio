//! Pixel-centred inverse affine/half-open clipping on the frame pool's D3D11 device.
//! Straight-alpha BGRA in/out; bilinear filtering interpolates premultiplied values.
use std::cell::{Cell, RefCell};
use std::collections::{HashMap, HashSet};
use windows::core::{s, PCSTR};
use windows::Win32::Graphics::Direct3D::{ID3DBlob, D3D_PRIMITIVE_TOPOLOGY_TRIANGLELIST};
use windows::Win32::Graphics::Direct3D::Fxc::{D3DCompile, D3DCOMPILE_ENABLE_STRICTNESS};
use windows::Win32::Graphics::Direct3D11::*;
use windows::Win32::Graphics::Dxgi::Common::{DXGI_FORMAT_B8G8R8A8_UNORM, DXGI_FORMAT_R32G32B32A32_FLOAT, DXGI_SAMPLE_DESC};
use crate::d3d11_frame_pool::NativeNv12FramePool;
use crate::d3d11_sprites::SpriteRenderer;
use crate::qt_canvas_packet::{AtlasPatch, CanvasPacketFrame, LayerGeometry, VideoBlurScratchStats, MAX_TEXT_ATLASES};
use crate::resident_layer_cache::ResidentLayerCache;

/// For an integer-positioned ROI, a D3D11 GPU copy is pixel-exact (no
/// bilinear sampling, conversion through float, or rescaling). Do not apply
/// this optimization to rotating/scaling layers or to partially clipped ROIs.
/// Inverse of the preview rotation: screen pixel centre -> texture coordinate
/// before the shader's half-pixel bias. Flip happens in that local space.
pub(crate) fn video_inverse_transform(request: crate::qt_canvas_packet::VideoRequest) -> [f32; 6] {
    let (sin, cos) = request.rotation.to_radians().sin_cos();
    let w = request.content_width as f32;
    let h = request.content_height as f32;
    let cx = request.origin_x as f32 + w * 0.5;
    let cy = request.origin_y as f32 + h * 0.5;
    // Undo the centred screen-horizontal base transform before undoing
    // the QGraphicsItem rotation. Content size remains in uncompressed
    // local units, so masks, frame and cover keep their original geometry.
    let (c,s) = (cos / request.scale_x, sin / request.scale_x);
    let mut m = [
        c, -s, sin, cos,
        -cx * c - cy * sin + w * 0.5,
        cx * s - cy * cos + h * 0.5,
    ];
    if request.flip_horizontal {
        m[0] = -m[0];
        m[2] = -m[2];
        m[4] = w - m[4];
    }
    if request.flip_vertical {
        m[1] = -m[1];
        m[3] = -m[3];
        m[5] = h - m[5];
    }
    m
}

fn compact_copy_origin(g: &LayerGeometry, width: u32, height: u32) -> Option<(u32, u32)> {
    let [x, y, right, bottom] = g.clip;
    if x.checked_add(g.width)? != right || y.checked_add(g.height)? != bottom
        || right > width || bottom > height
        || !(g.width < width || g.height < height)
        || g.inverse != [1., 0., 0., 1., -(x as f32), -(y as f32)] {
        return None;
    }
    Some((x, y))
}

const SHADER: &str = r#"
cbuffer Geometry : register(b0) { float4 row0; float4 row1; float4 clipBounds; float4 sourceSize; float4 color; float4 grade; float4 frameGeometry; float4 frameColor; float4 frameFillColor; float4 shadowGeometry; float4 shadowColor; float4 gradientStart; float4 gradientEnd; float4 outlineColor; float4 extraParams; };
Texture2D<float4> source : register(t0);
float4 vertex(uint id : SV_VertexID) : SV_Position {
    return float4(id == 2 ? 3.0 : -1.0, id == 1 ? 3.0 : -1.0, 0.0, 1.0);
}
float4 fetch(int2 p) {
    if (any(p < 0) || any(p >= int2(grade.zw))) return 0;
    float4 c = source.Load(int3(p, 0));
    return float4(c.rgb * c.a, c.a);
}
// Normalized star vertices from mask_shapes._regular(5, inner=0.45).
// The center is (0,0); the first outer vertex points up.
static const float2 STAR_VERTICES[10] = {
    float2(0.000000000, -1.000000000),
    float2(0.264503364, -0.364057647),
    float2(0.951056516, -0.309016994),
    float2(0.427975432, 0.139057647),
    float2(0.587785252, 0.809016994),
    float2(0.000000000, 0.450000000),
    float2(-0.587785252, 0.809016994),
    float2(-0.427975432, 0.139057647),
    float2(-0.951056516, -0.309016994),
    float2(-0.264503364, -0.364057647)
};
bool inside_star(float2 p) {
    bool inside = false;
    [unroll] for (int i = 0; i < 10; ++i) {
        float2 a = STAR_VERTICES[i];
        float2 b = STAR_VERTICES[(i + 1) % 10];
        if ((a.y > p.y) != (b.y > p.y)) {
            float crossing = a.x + (p.y - a.y) * (b.x - a.x) / (b.y - a.y);
            if (p.x < crossing) inside = !inside;
        }
    }
    return inside;
}
float cubic_y(float t, float a, float b, float c, float d) {
    float u = 1.0 - t;
    return u*u*u*a + 3.0*u*u*t*b + 3.0*u*t*t*c + t*t*t*d;
}
bool inside_heart(float2 uv) {
    // Both halves of Qt mask_path's heart are symmetric. Reverse the upper
    // left cubic so both left curves start at (0,0.3) and end at x=0.5.
    // Their common monotonic x(t) is 0.5*(3*t*t-2*t*t*t).
    float x = min(uv.x, 1.0 - uv.x);
    float lo = 0.0, hi = 1.0;
    [loop] for (int i = 0; i < 16; ++i) {
        float t = (lo + hi) * 0.5;
        if (0.5 * t*t*(3.0 - 2.0*t) < x) lo = t;
        else hi = t;
    }
    float t = (lo + hi) * 0.5;
    float top = cubic_y(t, 0.3, 0.0, 0.0, 0.25);
    float bottom = cubic_y(t, 0.3, 0.6, 0.8, 1.0);
    return uv.y >= top && uv.y <= bottom;
}
// Match app/utils/mask_shapes.py in unrotated, mirrored content coordinates.
bool inside_video_mask(float2 local, float2 extent, float shape) {
    if (any(local < 0.0) || any(local >= extent)) return false;
    float2 uv = local / extent;
    float2 centered = uv * 2.0 - 1.0;
    if (shape == 1.0) return dot(centered, centered) <= 1.0;
    if (shape == 2.0) {
        float radius = min(extent.x, extent.y) * 0.5;
        float2 delta = max(abs(local - extent * 0.5) - (extent * 0.5 - radius), 0.0);
        return dot(delta, delta) <= radius * radius;
    }
    if (shape == 3.0) return abs(centered.x) + abs(centered.y) <= 1.0;
    if (shape == 4.0) return abs(centered.x) <= uv.y;
    if (shape == 5.0) {
        float radius = min(extent.x * 0.5, extent.y);
        if (local.y >= radius) return true;
        float2 arch = float2(centered.x, local.y / radius - 1.0);
        return dot(arch, arch) <= 1.0;
    }
    if (shape == 6.0) {
        // Qt _regular(6, rotation=0): horizontal vertices, not point-up.
        float2 a = abs(centered);
        return a.y <= 0.866025404 && a.x + a.y / 1.732050808 <= 1.0;
    }
    if (shape == 7.0) return inside_star(centered);
    if (shape == 8.0) return inside_heart(uv);
    return false;
}
float4 video_shadow(float2 local) {
    float4 tint = shadowColor;
    // Shadow-specific alpha is already encoded in shadowColor.a. Apply the
    // item opacity once, before the shadow-only early return or source-over.
    tint.a *= frameGeometry.z;
    if (tint.a == 0.0) return 0.0;
    float spread = shadowGeometry.z;
    float2 extent = sourceSize.xy + 2.0*spread;
    float2 q = local - shadowGeometry.xy + spread;
    if (any(q < 0.0) || any(q >= extent)) return 0.0;
    if (sourceSize.w != 0.0)
        return inside_video_mask(q, extent, sourceSize.w) ? tint : float4(0,0,0,0);
    float radius = min(sourceSize.z + spread, min(extent.x,extent.y)*0.5);
    float2 corner = max(radius - min(q,extent-q), 0.0);
    return dot(corner,corner) <= radius*radius ? tint : float4(0,0,0,0);
}
float4 pixel(float4 position : SV_Position) : SV_Target {
    float2 outp = position.xy;
    if (any(outp < clipBounds.xy) || any(outp >= clipBounds.zw)) return 0;
    // One source lookup with the same pixel-centred 16.16 stepping as Qt.
    if (row1.w == 1.0) {
        uint4 fixedMap = asuint(color);
        uint2 texel = (fixedMap.zw + uint2(outp) * fixedMap.xy) >> 16;
        return source.Load(int3(texel, 0));
    }
    float2 p = float2(dot(row0.xyz, float3(outp,1)), dot(row1.xyz,float3(outp,1))) - 0.5;
    float2 local = p + 0.5;
    float4 shadow = video_shadow(local);
    // The shadow is drawn before the source mask, so it must remain visible
    // outside the content silhouette.
    if (sourceSize.w != 0.0 && !inside_video_mask(local, sourceSize.xy, sourceSize.w)) return shadow;
    float outlineW = extraParams.w;
    bool outsideBox = any(local < 0.0) || any(local >= sourceSize.xy);
    if ((shadowColor.a > 0.0 || frameFillColor.a > 0.0 || extraParams.x > 0.5 || outlineW > 0.0 || frameGeometry.z != 1.0 || row0.w != 0.0)
        && outsideBox && (outlineW <= 0.0 || any(local < -outlineW * 0.5) || any(local >= sourceSize.xy + outlineW * 0.5))) return shadow;
    float edge = min(min(local.x, local.y), min(sourceSize.x-local.x, sourceSize.y-local.y));
    // The Qt inside frame is a square-corner stroke drawn AFTER the rounded
    // content clip is restored, but still INSIDE the source mask.
    bool framePixel = !outsideBox && frameGeometry.x > 0.0 && edge >= frameGeometry.y
        && edge < frameGeometry.y + frameGeometry.x;
    bool contentPixel = !outsideBox;
    float radius = sourceSize.z;
    if (!outsideBox && radius >= 0.5) {
        // Round the content rectangle, not the canvas clip, so a source that
        // crosses the canvas keeps its own corner radius and texture mapping.
        float2 fromEdge = min(local, sourceSize.xy - local) - 0.5;
        float2 corner = max(radius - fromEdge, 0.0);
        if (dot(corner, corner) > radius * radius) contentPixel = false;
    }
    bool outlinePixel = false;
    if (outlineW > 0.0) {
        float rClamp = min(radius, min(sourceSize.x, sourceSize.y) * 0.5);
        float2 qBox = abs(local - sourceSize.xy * 0.5) - (sourceSize.xy * 0.5 - rClamp);
        float sdf = length(max(qBox, 0.0)) + min(max(qBox.x, qBox.y), 0.0) - rClamp;
        outlinePixel = abs(sdf) <= outlineW * 0.5;
    }
    if (!contentPixel && !framePixel && !outlinePixel) return shadow;
    // For animated scale the decoded texture has a fixed even extent.
    // Evaluate corners in display space, then map the visible pixel into it.
    bool sampleVideo = contentPixel;
    if (frameGeometry.w == 2.0) {
        // Contain: aspect-preserving fit inside sourceSize.xy; letterbox/pillarbox
        // pixels leave sampleVideo=false so box fill/gradient/outline/shadow show.
        if (outsideBox) {
            sampleVideo = false;
        } else {
            float ratio = max(grade.z / sourceSize.x, grade.w / sourceSize.y);
            float2 sp = (local - sourceSize.xy * 0.5) * ratio + grade.zw * 0.5 - 0.5;
            if (any(sp < -0.5) || any(sp >= grade.zw - 0.5)) {
                sampleVideo = false;
            } else {
                p = clamp(sp, 0.0, grade.zw - 1.0);
            }
        }
    } else if (frameGeometry.w == 1.0) {
        // Cover after filtering: use one uniform scale, centred on the
        // unrotated content box. The inverse transform already applies
        // rotation and flips, so masks and the stroke stay in display space.
        if (outsideBox) {
            sampleVideo = false;
        } else {
            float ratio = min(grade.z / sourceSize.x, grade.w / sourceSize.y);
            p = clamp((local - sourceSize.xy * 0.5) * ratio + grade.zw * 0.5 - 0.5,
                      0.0, grade.zw - 1.0);
        }
    } else if (any(grade.zw != sourceSize.xy)) {
        if (outsideBox) {
            sampleVideo = false;
        } else {
            p = clamp(local * grade.zw / sourceSize.xy - 0.5, 0.0, grade.zw - 1.0);
        }
    }
    float4 c = 0.0;
    if (sampleVideo) {
        int2 lo = int2(floor(p)); float2 f = frac(p);
        c = lerp(lerp(fetch(lo),fetch(lo+int2(1,0)),f.x),
                 lerp(fetch(lo+int2(0,1)),fetch(lo+int2(1,1)),f.x),f.y);
    }
    float3 rgb = c.a > 0 ? c.rgb/c.a : float3(0,0,0);
    // Same order as the preview video shader: contrast about 128, then brightness.
    // Identity grades skip the extra math so existing layers keep their bytes.
    if (grade.x != 0.0 || grade.y != 1.0) {
        rgb = saturate((rgb - 0.5019608) * grade.y + (0.5019608 + grade.x));
    }
    if (color.w != 1.0) {
        float gray = dot(rgb, color.xyz);
        rgb = lerp(float3(gray, gray, gray), rgb, color.w);
    }
    float drawOpacity = frameGeometry.z;
    bool hasGradient = extraParams.x > 0.5;
    if (!framePixel && !outlinePixel && !hasGradient && frameFillColor.a == 0.0 && drawOpacity == 1.0 && shadow.a == 0.0 && frameGeometry.w != 2.0)
        return float4(rgb, c.a);
    // Resolve box fill (solid fill_color or linear gradient matching base.py::linear_gradient).
    float4 boxFill = frameFillColor;
    if (hasGradient) {
        float2 halfSize = sourceSize.xy * 0.5;
        float2 rotHalf = float2(
            halfSize.x * extraParams.y - halfSize.y * extraParams.z,
            halfSize.x * extraParams.z + halfSize.y * extraParams.y
        );
        float denom = max(dot(rotHalf, rotHalf), 1e-6);
        float t = saturate(dot(local - halfSize, rotHalf) / denom * 0.5 + 0.5);
        boxFill = lerp(gradientStart, gradientEnd, t);
    }
    // Match QPainter's separate source-over operations: shadow, box fill, outline,
    // video (clipped to rounded box), and inside frame stroke.
    float fillAlpha = contentPixel ? boxFill.a * drawOpacity : 0.0;
    float outAlpha = outlinePixel ? outlineColor.a * drawOpacity : 0.0;
    float videoAlpha = c.a * drawOpacity;
    float frameAlpha = framePixel ? frameColor.a * drawOpacity : 0.0;
    float a = fillAlpha;
    float3 premultiplied = boxFill.rgb * fillAlpha;
    premultiplied = outlineColor.rgb * outAlpha + premultiplied * (1.0 - outAlpha);
    a = outAlpha + a * (1.0 - outAlpha);
    premultiplied = rgb * videoAlpha + premultiplied * (1.0 - videoAlpha);
    a = videoAlpha + a * (1.0 - videoAlpha);
    premultiplied = frameColor.rgb * frameAlpha + premultiplied * (1.0 - frameAlpha);
    a = frameAlpha + a * (1.0 - frameAlpha);
    premultiplied += shadow.rgb * shadow.a * (1.0 - a);
    a += shadow.a * (1.0 - a);
    return a > 0.0 ? float4(premultiplied / a, a) : float4(0,0,0,0);
}
"#;

/// Qt ARGB32_Premultiplied -> straight BGRA, one texel per pixel. Runs on
/// the GPU after upload so the CPU never makes a converted copy of the plane.
const UNPREMULTIPLY_SHADER: &str = r#"
Texture2D<float4> source : register(t0);
float4 vertex(uint id : SV_VertexID) : SV_Position {
    return float4(id == 2 ? 3.0 : -1.0, id == 1 ? 3.0 : -1.0, 0.0, 1.0);
}
float4 pixel(float4 position : SV_Position) : SV_Target {
    float4 c = source.Load(int3(int2(position.xy), 0));
    return c.a > 0 ? float4(saturate(c.rgb / c.a), c.a) : float4(0, 0, 0, 0);
}
"#;

pub(crate) fn compile(source: &str, entry: PCSTR, profile: PCSTR) -> Result<Vec<u8>, String> {
    let mut code: Option<ID3DBlob> = None;
    let mut errors: Option<ID3DBlob> = None;
    let result = unsafe { D3DCompile(source.as_ptr().cast(), source.len(), PCSTR::null(), None,
        None, entry, profile, D3DCOMPILE_ENABLE_STRICTNESS, 0, &mut code, Some(&mut errors)) };
    if let Err(error) = result {
        let detail = errors.map(|b| unsafe {
            String::from_utf8_lossy(std::slice::from_raw_parts(b.GetBufferPointer().cast(), b.GetBufferSize())).into_owned()
        }).unwrap_or_default();
        return Err(format!("D3D11 shader compile failed: {error}: {detail}"));
    }
    let blob = code.ok_or("Missing compiled D3D11 shader")?;
    Ok(unsafe { std::slice::from_raw_parts(blob.GetBufferPointer().cast(), blob.GetBufferSize()) }.to_vec())
}

// Mirror Qt box_blur_work_layout including Python's ties-to-even rounding.
// The original filter is capped at 1920x1080; the box passes run at <=540.
fn blur_work_layout(w: u32, h: u32, radius: u32) -> (u32, u32, u32) {
    let factor = f64::from(w.max(h)) / 540.0;
    if factor <= 1.0 { return (w, h, radius); }
    let scaled = |v: u32| (f64::from(v) / factor).round_ties_even().max(1.0) as u32;
    (scaled(w), scaled(h), scaled(radius))
}

// Bounded scratch surfaces reused across sources. Downsample by area,
// perform the separable blur in float, then restore with bilinear sampling.
// Quantize the reduced image and the completed blur to BGRA8 as Qt does.
const VIDEO_BOX_BLUR: &str = r#"
cbuffer Params : register(b0) { float4 params; float4 destination; float4 pregrade; };
Texture2D<float4> source : register(t0);
float4 pixel(float4 position : SV_Position) : SV_Target {
    int2 p = int2(position.xy);
    int2 extent = int2(params.xy);
    int radius = int(params.z);
    int mode = int(params.w);
    if (mode == 4) {
        // Qt's CPU filter uses RGB byte units and BT.709 luminance,
        // independent of the decoded video's YUV conversion matrix.
        // Do not clip the affine grade before saturation: that changes
        // saturated highlights. Quantize before resizing or blurring.
        precise float3 rgb = round(source.Load(int3(p,0)).rgb * 255.0);
        rgb -= 128.0;
        rgb *= pregrade.y;
        rgb += 128.0;
        rgb += pregrade.x;
        if (pregrade.z != 1.0) {
            precise float gray = rgb.r * 0.2126 + rgb.g * 0.7152 + rgb.b * 0.0722;
            rgb -= gray;
            rgb *= pregrade.z;
            rgb += gray;
        }
        return float4(floor(clamp(rgb,0.0,255.0))/255.0,1.0);
    }
    if (mode == 2) {
        // Area coverage of the source footprint. For <=1920x1080 inputs
        // the work extent is at most 540, so this loop is tightly bounded.
        float2 ratio = params.xy / destination.xy;
        float2 lo = float2(p) * ratio;
        float2 hi = float2(p + 1) * ratio;
        int2 first = int2(floor(lo));
        int2 last = int2(ceil(hi));
        float3 weighted = float3(0,0,0);
        [loop] for (int y = first.y; y < last.y; ++y) {
            [loop] for (int x = first.x; x < last.x; ++x) {
                float2 q = float2(x,y);
                float2 weight = max(0.0, min(hi,q+1.0)-max(lo,q));
                weighted += source.Load(int3(clamp(int2(x,y),int2(0,0),extent-1),0)).rgb
                    * weight.x * weight.y;
            }
        }
        return float4(saturate(weighted / (ratio.x*ratio.y)),1.0);
    }
    if (mode == 3) {
        // Pixel-center bilinear restore with edge replication.
        float2 q = clamp((float2(p)+0.5)*params.xy/destination.xy-0.5,
                         0.0,params.xy-1.0);
        int2 lo = int2(floor(q));
        int2 hi = min(lo+1,extent-1);
        float2 f = frac(q);
        float3 rgb = lerp(lerp(source.Load(int3(lo,0)).rgb,source.Load(int3(hi.x,lo.y,0)).rgb,f.x),
                          lerp(source.Load(int3(lo.x,hi.y,0)).rgb,source.Load(int3(hi,0)).rgb,f.x),f.y);
        return float4(rgb,1.0);
    }
    bool vertical = mode == 1;
    int2 axis = vertical ? int2(0,1) : int2(1,0);
    float3 sum = float3(0,0,0);
    [loop] for (int i = -radius; i <= radius; ++i) {
        int2 q = clamp(p + i * axis, int2(0,0), extent - 1);
        sum += source.Load(int3(q,0)).rgb * 255.0;
    }
    float3 rgb = sum / float(2*radius+1);
    if (vertical) rgb = floor(clamp(rgb, 0.0, 255.0) + 0.0001);
    return float4(rgb / 255.0, 1.0);
}
"#;

struct VideoBlurScratch {
    size: (u32, u32),
    work_size: (u32, u32),
    graded: Option<(ID3D11Texture2D, ID3D11RenderTargetView)>,
    reduced: Option<(ID3D11Texture2D, ID3D11RenderTargetView)>,
    restored: Option<(ID3D11Texture2D, ID3D11RenderTargetView)>,
    horizontal: ID3D11Texture2D,
    horizontal_view: ID3D11RenderTargetView,
    vertical: ID3D11Texture2D,
    vertical_view: ID3D11RenderTargetView,
}

impl VideoBlurScratch {
    fn payload(&self) -> (u64, u64) {
        let full = u64::from(self.size.0) * u64::from(self.size.1);
        let work = u64::from(self.work_size.0) * u64::from(self.work_size.1);
        let resized = self.size != self.work_size;
        let grade = u64::from(self.graded.is_some());
        (2 + if resized { 2 } else { 0 } + grade,
         work * 20 + if resized { (work + full) * 4 } else { 0 } + full * 4 * grade)
    }
}

use crate::video_blur_cache::{BlurLayout, BlurScratchCache, EXPERIMENTAL_MAX_LAYOUTS, EXPERIMENTAL_BUDGET_BYTES};

pub struct AffineLayerRenderer {
    device: ID3D11Device,
    context: ID3D11DeviceContext,
    vertex: ID3D11VertexShader,
    pixel: ID3D11PixelShader,
    unpremultiply_vertex: ID3D11VertexShader,
    unpremultiply_pixel: ID3D11PixelShader,
    // Premultiplied upload staging + SRV, keyed by size (bounded by layer count).
    premultiplied_scratch: RefCell<HashMap<(u32, u32), (ID3D11Texture2D, ID3D11ShaderResourceView)>>,
    pub unpremultiplied_uploads: Cell<u64>,
    constants: ID3D11Buffer,
    blur_pixel: RefCell<Option<ID3D11PixelShader>>,
    blur_scratch: RefCell<Option<VideoBlurScratch>>,
    experimental_blur_cache: RefCell<Option<BlurScratchCache<VideoBlurScratch>>>,
    pub video_blur_stats: Cell<VideoBlurScratchStats>,
    rasterizer: ID3D11RasterizerState,
    sprites: SpriteRenderer,
    outputs: HashMap<String, (ID3D11Texture2D, ID3D11RenderTargetView)>,
    /// Schema 8 resident text atlases: id -> (texture, width, height, generation).
    atlases: HashMap<String, (ID3D11Texture2D, u32, u32, u64)>,
    pub atlas_resets: u64,
    pub atlas_resizes: u64,
    pub atlas_patch_copies: u64,
    pub atlas_patch_bytes: u64,
    pub peak_atlas_bytes: usize,
    width: u32,
    height: u32,
    pub draws: u64,
    pub exact_roi_copies: u64,
    pub particle_layers_drawn: u64,
    pub radial_layers_drawn: u64,
    pub bar_layers_drawn: u64,
    pub particle_sprites_drawn: u64,
    pub text_quads_drawn: u64,
    pub text_layers_drawn: u64,
    pub allocations: u64,
    pub releases: u64,
    pub peak_output_bytes: usize,
}
impl AffineLayerRenderer {
    pub fn new(pool: &NativeNv12FramePool) -> Result<Self, String> {
        let device = pool.native_device().clone();
        let context = pool.native_context().clone();
        let mut vertex = None; let mut pixel = None; let mut constants = None; let mut rasterizer = None;
        let (mut unpremultiply_vertex, mut unpremultiply_pixel) = (None, None);
        unsafe {
            device.CreateVertexShader(&compile(SHADER,s!("vertex"),s!("vs_5_0"))?, None, Some(&mut vertex))
                .map_err(|e| format!("Affine vertex shader: {e}"))?;
            device.CreatePixelShader(&compile(SHADER,s!("pixel"),s!("ps_5_0"))?, None, Some(&mut pixel))
                .map_err(|e| format!("Affine pixel shader: {e}"))?;
            device.CreateVertexShader(&compile(UNPREMULTIPLY_SHADER,s!("vertex"),s!("vs_5_0"))?, None, Some(&mut unpremultiply_vertex))
                .map_err(|e| format!("Unpremultiply vertex shader: {e}"))?;
            device.CreatePixelShader(&compile(UNPREMULTIPLY_SHADER,s!("pixel"),s!("ps_5_0"))?, None, Some(&mut unpremultiply_pixel))
                .map_err(|e| format!("Unpremultiply pixel shader: {e}"))?;
            device.CreateBuffer(&D3D11_BUFFER_DESC { ByteWidth:240, Usage:D3D11_USAGE_DEFAULT,
                BindFlags:D3D11_BIND_CONSTANT_BUFFER.0 as u32, ..Default::default() }, None, Some(&mut constants))
                .map_err(|e| format!("Affine constant buffer: {e}"))?;
            device.CreateRasterizerState(&D3D11_RASTERIZER_DESC { FillMode:D3D11_FILL_SOLID,
                CullMode:D3D11_CULL_NONE, DepthClipEnable:true.into(), ..Default::default() }, Some(&mut rasterizer))
                .map_err(|e| format!("Affine rasterizer: {e}"))?;
        }
        let (width,height) = pool.dimensions();
        Ok(Self { device,context,vertex:vertex.ok_or("Missing vertex shader")?,pixel:pixel.ok_or("Missing pixel shader")?,
            unpremultiply_vertex:unpremultiply_vertex.ok_or("Missing unpremultiply vertex shader")?,
            unpremultiply_pixel:unpremultiply_pixel.ok_or("Missing unpremultiply pixel shader")?,
            premultiplied_scratch:RefCell::new(HashMap::new()), unpremultiplied_uploads:Cell::new(0),
            blur_pixel:RefCell::new(None), blur_scratch:RefCell::new(None),
            experimental_blur_cache:RefCell::new(None),
            video_blur_stats:Cell::new(VideoBlurScratchStats::default()),
            constants:constants.ok_or("Missing constants")?,rasterizer:rasterizer.ok_or("Missing rasterizer")?,
            sprites: SpriteRenderer::new(pool)?, particle_layers_drawn:0, particle_sprites_drawn:0, radial_layers_drawn:0, bar_layers_drawn:0,
            text_layers_drawn:0, text_quads_drawn:0,
            atlases:HashMap::new(), atlas_resets:0, atlas_resizes:0, atlas_patch_copies:0, atlas_patch_bytes:0, peak_atlas_bytes:0,
            outputs:HashMap::new(),width,height,draws:0,exact_roi_copies:0,allocations:0,releases:0,peak_output_bytes:0 })
    }
    /// Opt-in before the first frame. Existing production profiles stay single-layout.
    pub fn enable_experimental_blur_cache(&mut self) -> Result<(), String> {
        if self.video_blur_stats.get().filter_calls != 0 {
            return Err("Cannot switch video blur cache during an export".into());
        }
        *self.experimental_blur_cache.get_mut() = Some(BlurScratchCache::new(
            EXPERIMENTAL_MAX_LAYOUTS, EXPERIMENTAL_BUDGET_BYTES)?);
        Ok(())
    }

    pub fn create_input(&self, width:u32, height:u32) -> Result<ID3D11Texture2D,String> {
        if width == 0 || height == 0 || width > 3840 || height > 3840 || u64::from(width) * u64::from(height) > 3840 * 2160 { return Err("Affine input size out of bounds".into()); }
        let desc = D3D11_TEXTURE2D_DESC { Width:width,Height:height,MipLevels:1,ArraySize:1,
            Format:DXGI_FORMAT_B8G8R8A8_UNORM, SampleDesc:DXGI_SAMPLE_DESC {Count:1,Quality:0},
            Usage:D3D11_USAGE_DEFAULT,BindFlags:(D3D11_BIND_RENDER_TARGET|D3D11_BIND_SHADER_RESOURCE).0 as u32,
            ..Default::default() };
        let mut texture=None;
        unsafe { self.device.CreateTexture2D(&desc,None,Some(&mut texture)) }.map_err(|e|format!("Affine texture: {e}"))?;
        texture.ok_or("Missing affine texture".into())
    }
    pub fn upload(&self, texture:&ID3D11Texture2D, pixels:&[u8], width:u32, premultiplied:bool) -> Result<(),String> {
        let mut desc=D3D11_TEXTURE2D_DESC::default(); unsafe { texture.GetDesc(&mut desc) };
        if width != desc.Width || pixels.len() != width as usize * desc.Height as usize * 4 {
            return Err("Affine upload source size mismatch".into());
        }
        if !premultiplied {
            unsafe { self.context.UpdateSubresource(texture,0,None,pixels.as_ptr().cast(),width*4,0) };
            return Ok(());
        }
        let mut scratch = self.premultiplied_scratch.borrow_mut();
        let key = (desc.Width, desc.Height);
        if !scratch.contains_key(&key) {
            if scratch.len() >= 8 { scratch.clear(); }
            let staging = self.create_input(desc.Width, desc.Height)?;
            let mut srv = None;
            unsafe {
                self.device.CreateShaderResourceView(&staging, None, Some(&mut srv))
                    .map_err(|e| format!("Unpremultiply input view: {e}"))?;
            }
            scratch.insert(key, (staging, srv.ok_or("Missing unpremultiply input view")?));
        }
        let (staging, srv) = &scratch[&key];
        let mut rtv = None;
        unsafe {
            self.context.UpdateSubresource(staging,0,None,pixels.as_ptr().cast(),width*4,0);
            self.device.CreateRenderTargetView(texture,None,Some(&mut rtv))
                .map_err(|e|format!("Unpremultiply target view: {e}"))?;
            self.context.IASetInputLayout(None); self.context.IASetPrimitiveTopology(D3D_PRIMITIVE_TOPOLOGY_TRIANGLELIST);
            self.context.VSSetShader(&self.unpremultiply_vertex,None); self.context.PSSetShader(&self.unpremultiply_pixel,None);
            self.context.PSSetShaderResources(0,Some(&[Some(srv.clone())]));
            self.context.RSSetState(&self.rasterizer);
            self.context.RSSetViewports(Some(&[D3D11_VIEWPORT {TopLeftX:0.,TopLeftY:0.,Width:desc.Width as f32,Height:desc.Height as f32,MinDepth:0.,MaxDepth:1.}]));
            self.context.OMSetRenderTargets(Some(&[rtv]),None);
            self.context.OMSetBlendState(None,None,u32::MAX);
            self.context.Draw(3,0);
            self.context.PSSetShaderResources(0,Some(&[None]));
            self.context.OMSetRenderTargets(None,None);
        }
        self.unpremultiplied_uploads.set(self.unpremultiplied_uploads.get() + 1);
        Ok(())
    }
    pub fn create_output(&self) -> Result<(ID3D11Texture2D, ID3D11RenderTargetView), String> {
        let texture = self.create_input(self.width, self.height)?;
        let mut view = None;
        unsafe { self.device.CreateRenderTargetView(&texture, None, Some(&mut view)) }
            .map_err(|e| format!("Canvas output view: {e}"))?;
        Ok((texture, view.ok_or("Missing Canvas output view")?))
    }
    pub fn clear_output(&self, view: &ID3D11RenderTargetView) {
        unsafe { self.context.ClearRenderTargetView(view, &[0.; 4]) };
    }
    pub fn copy_input(&self, target: &ID3D11Texture2D, source: &ID3D11Texture2D, x: u32, y: u32) {
        unsafe { self.context.CopySubresourceRegion(target, 0, x, y, 0, source, 0, None) };
    }
    fn blur_video(&self, source: &ID3D11Texture2D, size: (u32,u32), radius: u32,
        grade: [f32;3]) -> Result<ID3D11Texture2D, String> {
        let (w,h) = size;
        if !(1..=40).contains(&radius) || w == 0 || h == 0 || w > 1920 || h > 1080 {
            return Err("Native video blur bounds exceeded".into());
        }
        let mut desc = D3D11_TEXTURE2D_DESC::default();
        unsafe { source.GetDesc(&mut desc) };
        if (desc.Width, desc.Height) != size {
            return Err("Native video blur input dimensions changed".into());
        }
        let mut shader = self.blur_pixel.borrow_mut();
        if shader.is_none() {
            let code = compile(VIDEO_BOX_BLUR, s!("pixel"), s!("ps_5_0"))?;
            unsafe { self.device.CreatePixelShader(&code, None, Some(&mut *shader)) }
                .map_err(|e| format!("Video blur pixel shader: {e}"))?;
        }
        let shader = shader.as_ref().ok_or("Missing video blur pixel shader")?;
        let (work_w,work_h,work_radius) = blur_work_layout(w,h,radius);
        let work_size = (work_w,work_h);
        let needs_grade = grade != [0.0,1.0,1.0];
        let mut single = self.blur_scratch.borrow_mut();
        let mut multi = self.experimental_blur_cache.borrow_mut();
        let make = |format, (tw,th): (u32,u32)| -> Result<(ID3D11Texture2D,ID3D11RenderTargetView),String> {
                let desc = D3D11_TEXTURE2D_DESC { Width:tw, Height:th, MipLevels:1, ArraySize:1,
                    Format:format, SampleDesc:DXGI_SAMPLE_DESC { Count:1,Quality:0 },
                    Usage:D3D11_USAGE_DEFAULT,
                    BindFlags:(D3D11_BIND_RENDER_TARGET|D3D11_BIND_SHADER_RESOURCE).0 as u32,
                    ..Default::default() };
                let mut texture = None;
                unsafe { self.device.CreateTexture2D(&desc,None,Some(&mut texture)) }
                    .map_err(|e| format!("Video blur texture: {e}"))?;
                let texture = texture.ok_or("Missing video blur texture")?;
                let mut view = None;
                unsafe { self.device.CreateRenderTargetView(&texture,None,Some(&mut view)) }
                    .map_err(|e| format!("Video blur target view: {e}"))?;
                Ok((texture,view.ok_or("Missing video blur target view")?))
        };
        let allocate = || -> Result<VideoBlurScratch, String> {
            let (horizontal,horizontal_view) = make(DXGI_FORMAT_R32G32B32A32_FLOAT,work_size)?;
            let (vertical,vertical_view) = make(DXGI_FORMAT_B8G8R8A8_UNORM,work_size)?;
            let (reduced,restored) = if work_size != size {
                (Some(make(DXGI_FORMAT_B8G8R8A8_UNORM,work_size)?),
                 Some(make(DXGI_FORMAT_B8G8R8A8_UNORM,size)?))
            } else { (None,None) };
            Ok(VideoBlurScratch { size, work_size, graded: None, reduced, restored,
                horizontal, horizontal_view, vertical, vertical_view })
        };
        let (scratch, reused, evicted) = if let Some(cache) = multi.as_mut() {
            cache.get_or_try_insert(BlurLayout::new(size, work_size)?, allocate)?
        } else {
            let reused = single.as_ref().map(|v| (v.size,v.work_size)) == Some((size,work_size));
            if !reused {
                *single = Some(allocate()?);
            }
            (single.as_mut().ok_or("Missing video blur scratch")?, reused, 0)
        };
        let new_grade = needs_grade && scratch.graded.is_none();
        if new_grade {
            scratch.graded = Some(make(DXGI_FORMAT_B8G8R8A8_UNORM,size)?);
        }
        let mut passes = Vec::with_capacity(5);
        let input = if needs_grade {
            let (tex,view) = scratch.graded.as_ref().ok_or("Missing video grade scratch")?;
            passes.push((source,view,size,size,4.0f32));
            tex
        } else { source };
        let blur_input = if let Some((tex,view)) = &scratch.reduced {
            passes.push((input,view,size,work_size,2.0f32));
            tex
        } else { input };
        passes.push((blur_input,&scratch.horizontal_view,work_size,work_size,0.0));
        passes.push((&scratch.horizontal,&scratch.vertical_view,work_size,work_size,1.0));
        if let Some((_,view)) = &scratch.restored {
            passes.push((&scratch.vertical,view,work_size,size,3.0));
        }
        for (input,view,(sw,sh),(dw,dh),mode) in passes {
            let mut srv = None;
            unsafe { self.device.CreateShaderResourceView(input,None,Some(&mut srv)) }
                .map_err(|e| format!("Video blur input view: {e}"))?;
            // Initialize the entire shared constant buffer.
            let mut data = [0.0f32;60];
            data[..8].copy_from_slice(&[sw as f32,sh as f32,work_radius as f32,mode,
                dw as f32,dh as f32,0.0,0.0]);
            data[8..12].copy_from_slice(&[grade[0],grade[1],grade[2],0.0]);
            unsafe {
                self.context.UpdateSubresource(&self.constants,0,None,data.as_ptr().cast(),0,0);
                self.context.IASetInputLayout(None);
                self.context.IASetPrimitiveTopology(D3D_PRIMITIVE_TOPOLOGY_TRIANGLELIST);
                self.context.VSSetShader(&self.vertex,None);
                self.context.PSSetShader(shader,None);
                self.context.PSSetConstantBuffers(0,Some(&[Some(self.constants.clone())]));
                self.context.PSSetShaderResources(0,Some(&[srv]));
                self.context.RSSetState(&self.rasterizer);
                self.context.RSSetViewports(Some(&[D3D11_VIEWPORT {TopLeftX:0.,TopLeftY:0.,
                    Width:dw as f32,Height:dh as f32,MinDepth:0.,MaxDepth:1.}]));
                self.context.OMSetRenderTargets(Some(&[Some(view.clone())]),None);
                self.context.OMSetBlendState(None,None,u32::MAX);
                self.context.Draw(3,0);
                self.context.PSSetShaderResources(0,Some(&[None]));
                self.context.OMSetRenderTargets(None,None);
            }
        }
        let output = scratch.restored.as_ref().map_or_else(|| scratch.vertical.clone(), |(tex,_)| tex.clone());
        let has_grade = scratch.graded.is_some();
        let mut stats = self.video_blur_stats.get();
        if let Some(cache) = multi.as_ref() {
            let retained = cache.values().map(VideoBlurScratch::payload)
                .fold((0, 0), |(count, bytes), (n, b)| (count + n, bytes + b));
            stats.record_cached_filter(size != work_size, reused, evicted, new_grade,
                needs_grade, retained, cache.len(), cache.reserved_bytes());
        } else {
            stats.record_filter(size, work_size, reused, has_grade, new_grade, needs_grade);
        }
        self.video_blur_stats.set(stats);
        Ok(output)
    }

    pub fn place_video(
        &self, target: &ID3D11Texture2D, view: &ID3D11RenderTargetView, source: &ID3D11Texture2D,
        clip: [u32; 4], request: crate::qt_canvas_packet::VideoRequest, luma: [f32; 3],
    ) -> Result<(), String> {
        if request.is_exact_copy(clip) {
            self.copy_input(target, source, request.origin_x as u32, request.origin_y as u32);
            return Ok(());
        }
        let blurred = if request.blur_radius > 0 {
            // Qt CPU path applies all grading before the box blur, even
            // when the source video uses a different YUV color matrix.
            Some(self.blur_video(source, (request.decode_width,request.decode_height), request.blur_radius,
                [request.brightness * 2.55, 1.0 + request.contrast / 100.0, request.saturation])?)
        } else { None };
        let source = blurred.as_ref().unwrap_or(source);
        // Do not grade the already filtered texture a second time.
        let (brightness, contrast, saturation) = if blurred.is_some() {
            (0.0, 1.0, 1.0)
        } else {
            (request.brightness / 100.0, 1.0 + request.contrast / 100.0, request.saturation)
        };
        let fit_mode_flag = if request.contain {
            2.0
        } else if request.filtered_cover() {
            1.0
        } else {
            0.0
        };
        let (grad_sin, grad_cos) = request.gradient_angle.to_radians().sin_cos();
        let has_grad = if request.gradient_start_rgba[3] > 0.0 || request.gradient_end_rgba[3] > 0.0 {
            1.0
        } else {
            0.0
        };
        self.draw(source, view, &LayerGeometry {
            qt_nearest: None,
            width: request.content_width,
            height: request.content_height,
            inverse: video_inverse_transform(request),
            clip,
        }, request.border_radius, request.mask_shape as f32,
        [luma[0], luma[1], luma[2], saturation],
        [brightness, contrast,
         request.decode_width as f32, request.decode_height as f32],
        [request.frame_width, request.frame_inset, request.frame_draw_opacity,
         fit_mode_flag],
        request.frame_rgba, request.frame_fill_rgba, request.shadow_geometry, request.shadow_rgba,
        request.gradient_start_rgba, request.gradient_end_rgba, request.outline_rgba,
        [has_grad, grad_cos, grad_sin, request.outline_width],
        request.scale_x != 1.0)
    }
    pub fn prepare(&mut self, frame:&CanvasPacketFrame, resident:&ResidentLayerCache<ID3D11Texture2D>) -> Result<(),String> {
        let keys:HashSet<_> = frame.layers.iter().filter(|l|l.video.is_none() && !l.uses_resident_texture(self.width,self.height))
            .map(|l|l.stream_key.as_str()).collect();
        let before=self.outputs.len();
        self.outputs.retain(|k,_|keys.contains(k.as_str()));
        self.releases+=(before-self.outputs.len()) as u64;
        for layer in &frame.layers {
            if layer.video.is_some() || layer.uses_resident_texture(self.width,self.height) { continue; }
            if !self.outputs.contains_key(&layer.stream_key) {
                let output = self.create_output()?;
                self.outputs.insert(layer.stream_key.clone(), output);
                self.allocations+=1;
                self.peak_output_bytes=self.peak_output_bytes.max(self.outputs.len()*self.width as usize*self.height as usize*4);
            }
            let source = match &layer.atlas {
                Some(patch) => self.patch_atlas(patch, &layer.pixels, layer.geometry.width)?,
                None => resident.resource(&layer.stream_key)?.clone(),
            };
            let source = &source;
            let (output, view) = &self.outputs[&layer.stream_key];
            if layer.kind().is_some() {
                unsafe { self.context.RSSetState(&self.rasterizer) };
                self.sprites.draw(source, view, layer, &self.vertex)?;
                if layer.particle_sprites {
                    self.particle_layers_drawn += 1;
                    self.particle_sprites_drawn += u64::from(layer.geometry.height);
                } else if layer.radial_segments {
                    self.radial_layers_drawn += 1;
                } else if layer.rounded_rects {
                    self.bar_layers_drawn += 1;
                } else {
                    self.text_layers_drawn += 1;
                    self.text_quads_drawn += layer.text_quads.len() as u64;
                }
            } else if let Some((x, y)) = compact_copy_origin(&layer.geometry, self.width, self.height) {
                // Clearing the destination, then copying the source at its
                // exact integer pixel offset, matches a transparent Qt image
                // with the original cropped bytes pasted without scaling.
                // All operations stay ordered on the same immediate context.
                self.clear_output(view);
                self.copy_input(output, source, x, y);
                self.exact_roi_copies += 1;
            } else {
                self.draw(source,view,&layer.geometry, 0.0, 0.0, [0.0, 0.0, 0.0, 1.0],
                    [0.0, 1.0, layer.geometry.width as f32, layer.geometry.height as f32],
                    [0.0, 0.0, 1.0, 0.0], [0.0;4], [0.0;4], [0.0;3], [0.0;4],
                    [0.0;4], [0.0;4], [0.0;4], [0.0;4], false)?;
                self.draws+=1;
            }
        }
        Ok(())
    }
    /// Apply one schema 8 patch strip to its resident atlas and return the
    /// atlas. Copies run on the immediate context, so draws already queued
    /// from the previous generation are unaffected (D3D11 orders them).
    fn patch_atlas(&mut self, patch:&AtlasPatch, pixels:&[u8], strip_width:u32) -> Result<ID3D11Texture2D,String> {
        let stride = strip_width as usize * 4;
        if stride == 0 || pixels.len() % stride != 0 {
            return Err("Text atlas strip has an invalid byte length".into());
        }
        let blank = |renderer:&Self| -> Result<ID3D11Texture2D,String> {
            let texture = renderer.create_input(patch.width, patch.height)?;
            let mut view = None;
            unsafe { renderer.device.CreateRenderTargetView(&texture, None, Some(&mut view)) }
                .map_err(|e| format!("Text atlas view: {e}"))?;
            renderer.clear_output(&view.ok_or("Missing text atlas view")?);
            Ok(texture)
        };
        let texture = match patch.base {
            None => {
                if !self.atlases.contains_key(&patch.id) && self.atlases.len() >= MAX_TEXT_ATLASES {
                    return Err("Too many resident text atlases".into());
                }
                self.atlas_resets += 1;
                blank(self)?
            }
            Some(base) => {
                let (old, width, height, generation) = self.atlases.get(&patch.id)
                    .ok_or_else(|| format!("Text atlas {} was never started", patch.id))?;
                if *generation != base {
                    return Err(format!("Text atlas {} is at generation {generation}, not {base}", patch.id));
                }
                if (*width, *height) == (patch.width, patch.height) {
                    old.clone()
                } else {
                    // Growing (or shrinking) keeps the common top-left region.
                    let texture = blank(self)?;
                    let region = D3D11_BOX { left:0, top:0, front:0,
                        right:(*width).min(patch.width), bottom:(*height).min(patch.height), back:1 };
                    unsafe { self.context.CopySubresourceRegion(&texture, 0, 0, 0, 0, old, 0, Some(&region)) };
                    self.atlas_resizes += 1;
                    texture
                }
            }
        };
        for &[sx, sy, w, h, dx, dy] in &patch.copies {
            let offset = sy as usize * stride + sx as usize * 4;
            let end = offset + (h as usize - 1) * stride + w as usize * 4;
            if end > pixels.len() {
                return Err("Text atlas copy reads past its strip".into());
            }
            let region = D3D11_BOX { left:dx, top:dy, front:0, right:dx + w, bottom:dy + h, back:1 };
            unsafe {
                self.context.UpdateSubresource(&texture, 0, Some(&region),
                    pixels[offset..].as_ptr().cast(), stride as u32, 0);
            }
            self.atlas_patch_copies += 1;
            self.atlas_patch_bytes += u64::from(w) * u64::from(h) * 4;
        }
        self.atlases.insert(patch.id.clone(), (texture.clone(), patch.width, patch.height, patch.generation));
        self.peak_atlas_bytes = self.peak_atlas_bytes.max(
            self.atlases.values().map(|(_, w, h, _)| *w as usize * *h as usize * 4).sum());
        Ok(texture)
    }
    pub fn clear(&mut self) {
        self.releases+=self.outputs.len() as u64; self.outputs.clear();
        self.atlases.clear();
        self.blur_scratch.get_mut().take();
        if let Some(cache) = self.experimental_blur_cache.get_mut().as_mut() { cache.clear(); }
        let mut stats = self.video_blur_stats.get();
        stats.release();
        self.video_blur_stats.set(stats);
    }
    pub fn output(&self,key:&str) -> Result<&ID3D11Texture2D,String> {
        self.outputs.get(key).map(|(t,_)|t).ok_or("Missing transformed resident output".into())
    }
    fn draw(&self,source:&ID3D11Texture2D,target:&ID3D11RenderTargetView,g:&LayerGeometry, radius:f32, mask_shape:f32, color:[f32;4], grade:[f32;4], frame:[f32;4], frame_color:[f32;4], frame_fill:[f32;4], shadow_geometry:[f32;3], shadow_color:[f32;4], grad_start:[f32;4], grad_end:[f32;4], outline_color:[f32;4], extra_params:[f32;4], squeezed:bool) -> Result<(),String> {
        let mut srv=None;
        unsafe { self.device.CreateShaderResourceView(source,None,Some(&mut srv)) }.map_err(|e|format!("Affine input view: {e}"))?;
        let m=g.inverse; let c=g.clip;
        let mut data:[f32;60]=[m[0],m[2],m[4],if squeezed {1.0} else {0.0},m[1],m[3],m[5],0.,c[0] as f32,c[1] as f32,c[2] as f32,c[3] as f32,g.width as f32,g.height as f32,radius,mask_shape,color[0],color[1],color[2],color[3],grade[0],grade[1],grade[2],grade[3],frame[0],frame[1],frame[2],frame[3],
            frame_color[0],frame_color[1],frame_color[2],frame_color[3],
            frame_fill[0],frame_fill[1],frame_fill[2],frame_fill[3],
            shadow_geometry[0],shadow_geometry[1],shadow_geometry[2],0.0,
            shadow_color[0],shadow_color[1],shadow_color[2],shadow_color[3],
            grad_start[0],grad_start[1],grad_start[2],grad_start[3],
            grad_end[0],grad_end[1],grad_end[2],grad_end[3],
            outline_color[0],outline_color[1],outline_color[2],outline_color[3],
            extra_params[0],extra_params[1],extra_params[2],extra_params[3]];
        if let Some(mapping) = g.qt_nearest {
            data[7] = 1.0;
            data[16..20].copy_from_slice(&mapping.map(f32::from_bits));
        }
        unsafe {
            self.context.UpdateSubresource(&self.constants,0,None,data.as_ptr().cast(),0,0);
            self.context.IASetInputLayout(None); self.context.IASetPrimitiveTopology(D3D_PRIMITIVE_TOPOLOGY_TRIANGLELIST);
            self.context.VSSetShader(&self.vertex,None); self.context.PSSetShader(&self.pixel,None);
            self.context.PSSetConstantBuffers(0,Some(&[Some(self.constants.clone())]));
            self.context.PSSetShaderResources(0,Some(&[srv]));
            self.context.RSSetState(&self.rasterizer);
            self.context.RSSetViewports(Some(&[D3D11_VIEWPORT {TopLeftX:0.,TopLeftY:0.,Width:self.width as f32,Height:self.height as f32,MinDepth:0.,MaxDepth:1.}]));
            self.context.OMSetRenderTargets(Some(&[Some(target.clone())]),None);
            self.context.OMSetBlendState(None,None,u32::MAX);
            self.context.Draw(3,0);
            self.context.PSSetShaderResources(0,Some(&[None]));
            self.context.OMSetRenderTargets(None,None);
        }
        Ok(())
    }
}

#[cfg(test)]
mod blur_layout_tests {
    use super::blur_work_layout;

    #[test]
    fn matches_qt_work_layout_and_ties_to_even() {
        assert_eq!(blur_work_layout(160,80,12),(160,80,12));
        assert_eq!(blur_work_layout(1920,1080,40),(540,304,11));
        assert_eq!(blur_work_layout(1920,1080,1),(540,304,1));
        assert_eq!(blur_work_layout(1080,720,5),(540,360,2));
        assert_eq!(blur_work_layout(1080,720,7),(540,360,4));
        assert_eq!(blur_work_layout(720,1080,12),(360,540,6));
    }
}

#[cfg(test)]
mod compact_roi_tests {
    use super::compact_copy_origin;
    use crate::qt_canvas_packet::LayerGeometry;

    #[test]
    fn only_exact_integer_crop_with_matching_clip_uses_gpu_copy() {
        let mut g = LayerGeometry::identity(37, 15);
        g.inverse = [1., 0., 0., 1., -12., -24.];
        g.clip = [12, 24, 49, 39];
        assert_eq!(compact_copy_origin(&g, 128, 80), Some((12, 24)));
        let mut altered = g;
        altered.inverse[4] = -12.5;
        assert_eq!(compact_copy_origin(&altered, 128, 80), None);
        altered = g;
        altered.clip[2] += 1;
        assert_eq!(compact_copy_origin(&altered, 128, 80), None);
        altered = g;
        altered.inverse[0] = 1.01;
        assert_eq!(compact_copy_origin(&altered, 128, 80), None);
        altered = g;
        altered.clip = [120, 24, 157, 39];
        assert_eq!(compact_copy_origin(&altered, 128, 80), None);
        altered = g;
        altered.clip = [12, 24, 49, 39];
        altered.inverse[5] = -23.;
        assert_eq!(compact_copy_origin(&altered, 128, 80), None);
    }

    #[test]
    fn video_inverse_matches_preview_rotation_and_horizontal_flip() {
        use crate::qt_canvas_packet::VideoRequest;
        let mut request = VideoRequest {
            asset: 0, media_time: Some(0), media_limit: None, crop: false,
            flip_horizontal: false, flip_vertical: false, border_radius: 0.0, saturation: 1.0,
            brightness: 0.0, contrast: 0.0, rotation: 0.0,
            origin_x: 40, origin_y: 60, content_width: 160, content_height: 80,
            decode_width: 160, decode_height: 80, mask_shape: 0,
            frame_width: 0.0, frame_inset: 0.0, frame_rgba: [0.0;4],
            frame_draw_opacity: 1.0, frame_fill_rgba: [0.0;4], blur_radius: 0,
            shadow_geometry: [0.0;3], shadow_rgba: [0.0;4], scale_x: 1.0,
            contain: false, gradient_start_rgba: [0.0;4], gradient_end_rgba: [0.0;4],
            gradient_angle: 0.0, outline_width: 0.0, outline_rgba: [0.0;4],
        };
        assert_eq!(super::video_inverse_transform(request), [1.0, 0.0, 0.0, 1.0, -40.0, -60.0]);
        assert!(request.is_exact_copy([40, 60, 200, 140]));
        let mut squeezed = request;
        squeezed.scale_x = 0.5;
        assert_eq!(super::video_inverse_transform(squeezed), [2.0,0.0,0.0,1.0,-160.0,-60.0]);
        assert!(!squeezed.same_placement(request));
        assert!(!squeezed.is_exact_copy([40,60,200,140]));
        squeezed.rotation = 90.0;
        let m = super::video_inverse_transform(squeezed);
        // Screen x=140,y=100 maps to local x=80,y=0.
        assert!((m[0]*140.0+m[2]*100.0+m[4]-80.0).abs() < 0.001);
        assert!((m[1]*140.0+m[3]*100.0+m[5]).abs() < 0.001);
        let mut shadowed = request;
        shadowed.shadow_rgba = [0.0,0.0,0.0,0.5];
        assert!(!shadowed.is_exact_copy([40,60,200,140]));
        assert!(!shadowed.same_placement(request));
        let mut faded_shadow = shadowed;
        faded_shadow.frame_draw_opacity = 0.5;
        assert!(!faded_shadow.same_placement(shadowed));
        assert!(!faded_shadow.is_exact_copy([40,60,200,140]));
        let mut masked = request;
        masked.mask_shape = 1;
        assert!(!masked.is_exact_copy([40, 60, 200, 140]));
        assert!(!masked.same_placement(request));
        let mut framed = request;
        framed.frame_width = 8.0;
        assert!(!framed.is_exact_copy([40, 60, 200, 140]));
        assert!(!framed.same_placement(request));
        let mut faded = framed;
        faded.frame_draw_opacity = 0.5;
        assert!(!faded.same_placement(framed));
        let mut blurred = request;
        blurred.blur_radius = 4;
        assert!(!blurred.is_exact_copy([40, 60, 200, 140]));
        assert!(!blurred.same_placement(request));
        let mut graded_blur = blurred;
        graded_blur.brightness = 40.0;
        graded_blur.saturation = 0.5;
        assert!(!graded_blur.same_placement(blurred));
        assert!(!graded_blur.is_exact_copy([40,60,200,140]));
        let mut covered = request;
        covered.crop = true;
        assert!(covered.decoder_crop());
        assert!(!covered.filtered_cover());
        covered.blur_radius = 12;
        assert!(!covered.decoder_crop());
        assert!(covered.filtered_cover());
        assert!(!covered.same_placement(blurred));
        assert!(!covered.is_exact_copy([40,60,200,140]));
        assert!(!faded.is_exact_copy([40, 60, 200, 140]));
        let mut later = request;
        later.media_time = Some(100);
        assert!(request.same_placement(later));
        later.content_width = 159;
        assert!(!request.same_placement(later));
        assert!(!later.is_exact_copy([40, 60, 199, 140]));
        request.rotation = 90.0;
        let inverse = super::video_inverse_transform(request);
        let sample = |x: f32, y: f32| (
            inverse[0] * x + inverse[2] * y + inverse[4] - 0.5,
            inverse[1] * x + inverse[3] * y + inverse[5] - 0.5,
        );
        // Pixel centre above the unrotated box lands in the left half after 90°.
        let (u, v) = sample(120.5, 40.5);
        assert!((u - 20.0).abs() < 1e-3 && (v - 39.0).abs() < 1e-3, "{u},{v}");
        request.rotation = 0.0;
        request.origin_x = -20;
        request.origin_y = 10;
        assert_eq!(super::video_inverse_transform(request), [1.0, 0.0, 0.0, 1.0, 20.0, -10.0]);
        request.origin_x = 40;
        request.origin_y = 60;
        request.flip_horizontal = true;
        let flipped = super::video_inverse_transform(request);
        let (u, v) = (
            flipped[0] * 40.5 + flipped[2] * 60.5 + flipped[4] - 0.5,
            flipped[1] * 40.5 + flipped[3] * 60.5 + flipped[5] - 0.5,
        );
        assert!((u - 159.0).abs() < 1e-3 && (v - 0.0).abs() < 1e-3, "{u},{v}");
    }
}

#[cfg(test)]
mod unpremultiply_tests {
    use super::AffineLayerRenderer;
    use super::NativeNv12FramePool;
    use windows::Win32::Graphics::Direct3D11::{
        D3D11_CPU_ACCESS_READ, D3D11_MAPPED_SUBRESOURCE, D3D11_MAP_READ,
        D3D11_TEXTURE2D_DESC, D3D11_USAGE_STAGING,
    };

    #[test]
    fn gpu_unpremultiply_converts_argb32_premultiplied_to_straight_bgra() {
        let pool = match NativeNv12FramePool::new(4, 2, 1) {
            Ok(pool) => pool,
            Err(_) => return, // Skip if no D3D11 adapter is available in CI.
        };
        let renderer = AffineLayerRenderer::new(&pool).expect("affine renderer");
        let texture = renderer.create_input(4, 2).expect("input texture");
        // Pixel 0: premultiplied BGRA (32, 64, 96, 128) -> straight ~(64, 128, 191, 128)
        // Pixel 1: transparent (10, 20, 30, 0) -> (0, 0, 0, 0)
        // Pixel 2..7: opaque (10, 20, 30, 255) -> (10, 20, 30, 255)
        let mut pixels = vec![0u8; 4 * 2 * 4];
        pixels[0..4].copy_from_slice(&[32, 64, 96, 128]);
        pixels[4..8].copy_from_slice(&[10, 20, 30, 0]);
        for i in 2..8 {
            pixels[i * 4..i * 4 + 4].copy_from_slice(&[10, 20, 30, 255]);
        }
        renderer.upload(&texture, &pixels, 4, true).expect("premultiplied upload");
        assert_eq!(renderer.unpremultiplied_uploads.get(), 1);

        let mut desc = D3D11_TEXTURE2D_DESC::default();
        unsafe { texture.GetDesc(&mut desc) };
        desc.Usage = D3D11_USAGE_STAGING;
        desc.BindFlags = 0;
        desc.CPUAccessFlags = D3D11_CPU_ACCESS_READ.0 as u32;
        let mut staging = None;
        unsafe { pool.native_device().CreateTexture2D(&desc, None, Some(&mut staging)) }.unwrap();
        let staging = staging.unwrap();
        unsafe { pool.native_context().CopyResource(&staging, &texture) };
        let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
        unsafe { pool.native_context().Map(&staging, 0, D3D11_MAP_READ, 0, Some(&mut mapped)) }.unwrap();
        let row0 = unsafe { std::slice::from_raw_parts(mapped.pData as *const u8, 16) }.to_vec();
        unsafe { pool.native_context().Unmap(&staging, 0) };

        assert!((row0[0] as i16 - 64).abs() <= 1, "B={}", row0[0]);
        assert!((row0[1] as i16 - 128).abs() <= 1, "G={}", row0[1]);
        assert!((row0[2] as i16 - 191).abs() <= 1, "R={}", row0[2]);
        assert_eq!(row0[3], 128);
        assert_eq!(&row0[4..8], &[0, 0, 0, 0]);
        assert_eq!(&row0[8..12], &[10, 20, 30, 255]);
    }

    #[test]
    fn gpu_rounded_rects_draw_interior_and_leave_outside_transparent() {
        use crate::qt_canvas_packet::{CanvasPacketFrame, CanvasPacketLayer, LayerGeometry};
        use crate::resident_layer_cache::ResidentLayerCache;
        use sha2::{Digest, Sha256};

        let pool = match NativeNv12FramePool::new(16, 16, 1) {
            Ok(pool) => pool,
            Err(_) => return,
        };
        let mut renderer = AffineLayerRenderer::new(&pool).expect("affine renderer");
        let mut resident = ResidentLayerCache::new(16, 16);
        let base = vec![0u8; 16 * 16 * 4];
        // One rounded rect covering [2, 2]..[10, 10] with radius 1.0 and straight BGRA (60, 120, 180, 255) = 0xFFB4783C.
        let rect_bytes: Vec<u8> = [2.0f32, 2.0, 10.0, 10.0, 1.0]
            .into_iter().flat_map(f32::to_le_bytes)
            .chain(0xFFB4783Cu32.to_le_bytes())
            .collect();
        let frame = CanvasPacketFrame {
            width: 16,
            height: 16,
            layers: vec![
                CanvasPacketLayer {
                    stream_key: "base".into(), opacity: 1.0, pixels: base.clone(),
                    geometry: LayerGeometry::identity(16, 16),
                    particle_sprites: false, radial_segments: false, rounded_rects: false,
                    text_quads: Vec::new(), atlas: None, video: None, premultiplied: false,
                    validated_sha256: Sha256::digest(&base).into(),
                },
                CanvasPacketLayer {
                    stream_key: "layer:0".into(), opacity: 0.5, pixels: rect_bytes.clone(),
                    geometry: LayerGeometry { qt_nearest: None, width: 6, height: 1, inverse: [1., 0., 0., 1., 0., 0.], clip: [0, 0, 16, 16] },
                    particle_sprites: false, radial_segments: false, rounded_rects: true,
                    text_quads: Vec::new(), atlas: None, video: None, premultiplied: false,
                    validated_sha256: Sha256::digest(&rect_bytes).into(),
                },
            ],
            unverified: Vec::new(),
            digest_mode: crate::qt_canvas_packet::DigestMode::Sha256,
        };
        resident.update_sized(
            &frame,
            |w, h| renderer.create_input(w, h),
            |t, p, w, pre| renderer.upload(t, p, w, pre),
        ).expect("resident upload");
        renderer.prepare(&frame, &resident).expect("prepare rounded rects");
        assert_eq!(renderer.bar_layers_drawn, 1);

        let output = renderer.output("layer:0").expect("layer:0 output");
        let mut desc = D3D11_TEXTURE2D_DESC::default();
        unsafe { output.GetDesc(&mut desc) };
        desc.Usage = D3D11_USAGE_STAGING;
        desc.BindFlags = 0;
        desc.CPUAccessFlags = D3D11_CPU_ACCESS_READ.0 as u32;
        let mut staging = None;
        unsafe { pool.native_device().CreateTexture2D(&desc, None, Some(&mut staging)) }.unwrap();
        let staging = staging.unwrap();
        unsafe { pool.native_context().CopyResource(&staging, output) };
        let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
        unsafe { pool.native_context().Map(&staging, 0, D3D11_MAP_READ, 0, Some(&mut mapped)) }.unwrap();
        let bytes = unsafe { std::slice::from_raw_parts(mapped.pData as *const u8, mapped.RowPitch as usize * 16) }.to_vec();
        unsafe { pool.native_context().Unmap(&staging, 0) };

        let pixel = |x: usize, y: usize| -> [u8; 4] {
            let off = y * mapped.RowPitch as usize + x * 4;
            [bytes[off], bytes[off + 1], bytes[off + 2], bytes[off + 3]]
        };
        // Outside rect -> transparent
        assert_eq!(pixel(0, 0), [0, 0, 0, 0]);
        // Center of rect (6, 6) -> straight BGRA ~(60, 120, 180, 128)
        let center = pixel(6, 6);
        assert!((center[0] as i16 - 60).abs() <= 1, "B={}", center[0]);
        assert!((center[1] as i16 - 120).abs() <= 1, "G={}", center[1]);
        assert!((center[2] as i16 - 180).abs() <= 1, "R={}", center[2]);
        assert!((center[3] as i16 - 128).abs() <= 1, "A={}", center[3]);
    }

    #[test]
    fn gpu_text_atlas_patches_apply_in_generation_order_and_reject_gaps() {
        use crate::qt_canvas_packet::AtlasPatch;
        let pool = match NativeNv12FramePool::new(16, 16, 1) {
            Ok(pool) => pool,
            Err(_) => return,
        };
        let mut renderer = AffineLayerRenderer::new(&pool).expect("affine renderer");
        let read = |renderer: &AffineLayerRenderer, id: &str| -> (u32, u32, Vec<u8>) {
            let (texture, w, h, _) = &renderer.atlases[id];
            let mut desc = D3D11_TEXTURE2D_DESC::default();
            unsafe { texture.GetDesc(&mut desc) };
            desc.Usage = D3D11_USAGE_STAGING;
            desc.BindFlags = 0;
            desc.CPUAccessFlags = D3D11_CPU_ACCESS_READ.0 as u32;
            let mut staging = None;
            unsafe { pool.native_device().CreateTexture2D(&desc, None, Some(&mut staging)) }.unwrap();
            let staging = staging.unwrap();
            unsafe { pool.native_context().CopyResource(&staging, texture) };
            let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
            unsafe { pool.native_context().Map(&staging, 0, D3D11_MAP_READ, 0, Some(&mut mapped)) }.unwrap();
            let mut out = Vec::new();
            for y in 0..*h as usize {
                let row = unsafe { std::slice::from_raw_parts(
                    (mapped.pData as *const u8).add(y * mapped.RowPitch as usize), *w as usize * 4) };
                out.extend_from_slice(row);
            }
            unsafe { pool.native_context().Unmap(&staging, 0) };
            (*w, *h, out)
        };
        let px = |bytes: &[u8], w: u32, x: u32, y: u32| -> [u8; 4] {
            let o = (y * w + x) as usize * 4;
            bytes[o..o + 4].try_into().unwrap()
        };
        // Strip 2x1: red, green. Reset a 4x2 atlas with red at (3, 1).
        let strip = [0, 0, 255, 255, 0, 255, 0, 255];
        let patch = |base, generation, width, height, copies: Vec<[u32; 6]>| AtlasPatch {
            id: "layer:0@1".into(), width, height, base, generation, copies,
        };
        renderer.patch_atlas(&patch(None, 1, 4, 2, vec![[0, 0, 1, 1, 3, 1]]), &strip, 2).unwrap();
        let (w, _, bytes) = read(&renderer, "layer:0@1");
        assert_eq!(px(&bytes, w, 3, 1), [0, 0, 255, 255]);
        assert_eq!(px(&bytes, w, 0, 0), [0, 0, 0, 0]);
        // Grow to 6x3 and add green at (5, 2); the earlier red pixel survives.
        renderer.patch_atlas(&patch(Some(1), 2, 6, 3, vec![[1, 0, 1, 1, 5, 2]]), &strip, 2).unwrap();
        let (w, h, bytes) = read(&renderer, "layer:0@1");
        assert_eq!((w, h), (6, 3));
        assert_eq!(px(&bytes, w, 3, 1), [0, 0, 255, 255]);
        assert_eq!(px(&bytes, w, 5, 2), [0, 255, 0, 255]);
        assert_eq!((renderer.atlas_resets, renderer.atlas_resizes, renderer.atlas_patch_copies), (1, 1, 2));
        // A skipped generation or an unknown atlas is a hard error.
        assert!(renderer.patch_atlas(&patch(Some(1), 3, 6, 3, vec![]), &[0; 4], 1).is_err());
        let unknown = AtlasPatch { id: "other".into(), ..patch(Some(0), 1, 6, 3, vec![]) };
        assert!(renderer.patch_atlas(&unknown, &[0; 4], 1).is_err());
        // An unchanged frame keeps the generation and contents.
        renderer.patch_atlas(&patch(Some(2), 2, 6, 3, vec![]), &[0; 4], 1).unwrap();
        let (w, _, bytes) = read(&renderer, "layer:0@1");
        assert_eq!(px(&bytes, w, 5, 2), [0, 255, 0, 255]);
    }
}
