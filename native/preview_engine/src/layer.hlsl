// One textured quad per preview layer. RGB layers are premultiplied alpha.
cbuffer Layer : register(b0) {
    float4 quad;        // centre x/y and width/height, output pixels
    float4 transform;   // cos, sin, output width, output height
    float4 color;       // brightness, contrast, saturation, opacity
    float4 texel;       // texture width/height, texture pixels per output pixel
    int4 mode;          // 0 premultiplied / 1 opaque / 2 YUV, full range, matrix, swap UV
    int4 sampling;      // 0 linear / 1 bicubic / 2 area, taps x, taps y, colour filter on
};
Texture2D image : register(t0);
Texture2D chroma : register(t1);
SamplerState linearClamp : register(s0);

struct Vertex { float4 position : SV_Position; float2 uv : TEXCOORD0; };

Vertex vs_main(uint id : SV_VertexID) {
    float2 uv = float2(id >> 1, id & 1);
    float2 offset = (uv - 0.5) * quad.zw;
    float2 pixel = quad.xy + float2(
        offset.x * transform.x - offset.y * transform.y,
        offset.x * transform.y + offset.y * transform.x);
    Vertex result;
    result.position = float4(
        2.0 * pixel.x / transform.z - 1.0, 1.0 - 2.0 * pixel.y / transform.w, 0.0, 1.0);
    result.uv = uv;
    return result;
}

// Catmull-Rom in nine bilinear taps: keeps text edges crisp when enlarging.
float4 bicubic(float2 uv) {
    float2 position = uv * texel.xy;
    float2 base = floor(position - 0.5) + 0.5;
    float2 f = position - base;
    float2 w0 = f * (-0.5 + f * (1.0 - 0.5 * f));
    float2 w1 = 1.0 + f * f * (-2.5 + 1.5 * f);
    float2 w2 = f * (0.5 + f * (2.0 - 1.5 * f));
    float2 w3 = f * f * (-0.5 + 0.5 * f);
    float2 w12 = w1 + w2;
    float2 p0 = (base - 1.0) / texel.xy;
    float2 p12 = (base + w2 / w12) / texel.xy;
    float2 p3 = (base + 2.0) / texel.xy;
    float4 sum = 0;
    sum += image.SampleLevel(linearClamp, float2(p0.x, p0.y), 0) * w0.x * w0.y;
    sum += image.SampleLevel(linearClamp, float2(p12.x, p0.y), 0) * w12.x * w0.y;
    sum += image.SampleLevel(linearClamp, float2(p3.x, p0.y), 0) * w3.x * w0.y;
    sum += image.SampleLevel(linearClamp, float2(p0.x, p12.y), 0) * w0.x * w12.y;
    sum += image.SampleLevel(linearClamp, float2(p12.x, p12.y), 0) * w12.x * w12.y;
    sum += image.SampleLevel(linearClamp, float2(p3.x, p12.y), 0) * w3.x * w12.y;
    sum += image.SampleLevel(linearClamp, float2(p0.x, p3.y), 0) * w0.x * w3.y;
    sum += image.SampleLevel(linearClamp, float2(p12.x, p3.y), 0) * w12.x * w3.y;
    sum += image.SampleLevel(linearClamp, float2(p3.x, p3.y), 0) * w3.x * w3.y;
    return saturate(sum);
}

// Average the whole source footprint: plain bilinear shimmers below half size.
float4 area(float2 uv) {
    float4 sum = 0;
    float2 taps = float2(sampling.yz);
    float2 span = texel.zw / texel.xy;
    [loop] for (int y = 0; y < sampling.z; ++y) {
        [loop] for (int x = 0; x < sampling.y; ++x) {
            float2 offset = (float2(x, y) + 0.5) / taps - 0.5;
            sum += image.SampleLevel(linearClamp, uv + offset * span, 0);
        }
    }
    return sum / (taps.x * taps.y);
}

float4 resample(float2 uv) {
    if (sampling.x == 1) return bicubic(uv);
    if (sampling.x == 2) return area(uv);
    return image.SampleLevel(linearClamp, uv, 0);
}

float3 apply_filter(float3 rgb) {
    rgb = (rgb - 0.5019608) * color.y + 0.5019608 + color.x;
    float luminance = dot(rgb, float3(0.2126, 0.7152, 0.0722));
    return saturate(lerp(luminance.xxx, rgb, color.z));
}

float4 ps_main(Vertex input) : SV_Target {
    float4 value = resample(input.uv);
    if (mode.x == 2) {
        float y = value.r;
        float2 uv = chroma.SampleLevel(linearClamp, input.uv, 0).rg;
        if (mode.w != 0) uv = uv.gr;
        uv -= 128.0 / 255.0;
        if (mode.y == 0) {
            y = (y - 16.0 / 255.0) * (255.0 / 219.0);
            uv *= 255.0 / 224.0;
        }
        float3 rgb;
        if (mode.z == 1)
            rgb = float3(y + 1.4020 * uv.y, y - 0.344136 * uv.x - 0.714136 * uv.y, y + 1.7720 * uv.x);
        else if (mode.z == 2)
            rgb = float3(y + 1.4746 * uv.y, y - 0.164553 * uv.x - 0.571353 * uv.y, y + 1.8814 * uv.x);
        else
            rgb = float3(y + 1.5748 * uv.y, y - 0.187324 * uv.x - 0.468124 * uv.y, y + 1.8556 * uv.x);
        rgb = saturate(rgb);
        if (sampling.w != 0) rgb = apply_filter(rgb);
        return float4(rgb, 1.0) * color.w;
    }
    if (mode.x == 1) value.a = 1.0;
    value.rgb = min(value.rgb, value.a);
    if (sampling.w != 0 && value.a > 0.0)
        value.rgb = apply_filter(value.rgb / value.a) * value.a;
    return value * color.w;
}
