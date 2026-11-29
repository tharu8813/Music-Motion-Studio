//! CPU-only receiver comparison. No Qt, sender, IPC, GPU or encoder timing.
use super::*;
use sha2::{Digest, Sha256};
use std::time::Instant;

const FRAMES: usize = 8;
const CASES: [&str; 4] = ["raw", "lz4", "previous", "mixed"];

struct Fixture {
    wire: Vec<u8>,
    expected: usize,
    previous: bool,
    compressed_bytes: usize,
}

fn fixtures(width: u32, height: u32, case: &str) -> (Vec<Vec<u8>>, Vec<Fixture>) {
    let pixels = vec![
        [9u8, 8, 7, 255].repeat((width * height) as usize),
        [31u8, 19, 12, 255].repeat((width * height) as usize),
    ];
    let hashes: Vec<_> = pixels.iter().map(|p| format!("{:x}", Sha256::digest(p))).collect();
    let compressed: Vec<_> = pixels.iter().map(|p| lz4_flex::block::compress(p)).collect();
    let mut frames = Vec::new();
    let mut prior = 0;
    for index in 0..FRAMES {
        let algorithm = if index == 0 { "raw" } else {
            match case {
                "raw" => "raw",
                "lz4" => "lz4",
                "previous" => "previous",
                "mixed" => ["raw", "lz4", "previous"][index % 3],
                _ => panic!("unknown case"),
            }
        };
        let expected = if index > 0 && algorithm != "previous" { 1 - prior } else { prior };
        let data: &[u8] = match algorithm {
            "raw" => &pixels[expected],
            "lz4" => &compressed[expected],
            _ => &[],
        };
        let metadata = serde_json::to_vec(&serde_json::json!({
            "schema":1,"format":"mms_canvas_bgra_layers_v1",
            "pixel_format":"BGRA8_STRAIGHT","coordinate_origin":"top_left",
            "width":width,"height":height,"qt_canvas_rasterized_on_cpu":true,
            "production_export_changed":false,"native_gpu_alpha_composition_required":false,
            "reuse_previous_frame":[algorithm == "previous"],
            "layers":[{"file":"layer-0.bgra","stream_key":"base","z_order":0,"opacity":1,
                "bytes":pixels[expected].len(),"sha256":hashes[expected],
                "wire_bytes":data.len(),"compression":algorithm}]
        })).unwrap();
        let mut wire = Vec::with_capacity(28 + metadata.len() + data.len());
        wire.extend(b"MMSB");
        wire.extend(3u32.to_le_bytes());
        wire.extend((index as u64).to_le_bytes());
        wire.extend((metadata.len() as u32).to_le_bytes());
        wire.extend((data.len() as u64).to_le_bytes());
        wire.extend(metadata);
        wire.extend(data);
        frames.push(Fixture {
            wire, expected, previous: algorithm == "previous",
            compressed_bytes: if algorithm == "lz4" { data.len() } else { 0 },
        });
        prior = expected;
    }
    (pixels, frames)
}

fn replay<const RECYCLE: bool>(pixels: &[Vec<u8>], frames: &[Fixture], verify: bool) -> f64 {
    replay_mode::<RECYCLE>(pixels, frames, verify, false)
}

fn replay_mode<const RECYCLE: bool>(
    pixels: &[Vec<u8>], frames: &[Fixture], verify: bool, direct: bool,
) -> f64 {
    assert!(!direct || RECYCLE, "direct decoder always recycles output");
    let mut prior: Option<CanvasPacketFrame> = None;
    let started = Instant::now();
    for (index, fixture) in frames.iter().enumerate() {
        let old_ptr = prior.as_ref().map(|p| p.layers[0].pixels.as_ptr());
        let mut input = fixture.wire.as_slice();
        let frame = if direct {
            read_frame_adaptive_slice(&mut input, index as u64, prior.as_mut(), false)
        } else {
            read_frame_with_refs::<RECYCLE>(
                &mut input, index as u64, prior.as_mut(), 3, false,
            )
        }.unwrap().unwrap();
        assert!(input.is_empty());
        if verify {
            let layer = &frame.layers[0];
            assert_eq!((frame.width as usize * frame.height as usize * 4), pixels[fixture.expected].len());
            assert_eq!(layer.pixels.as_slice(), pixels[fixture.expected].as_slice());
            assert_eq!(layer.validated_sha256, <[u8; 32]>::from(Sha256::digest(&pixels[fixture.expected])));
            if let Some(old_ptr) = old_ptr {
                assert_eq!(layer.pixels.as_ptr() == old_ptr, RECYCLE || fixture.previous);
                assert_eq!(prior.as_ref().unwrap().layers[0].pixels.is_empty(), RECYCLE || fixture.previous);
            }
        }
        std::hint::black_box(&frame);
        prior = Some(frame);
    }
    drop(prior);
    started.elapsed().as_secs_f64() * 1000.0
}

fn median(samples: &[f64]) -> f64 {
    let mut values = samples.to_vec();
    values.sort_by(f64::total_cmp);
    (values[values.len() / 2 - 1] + values[values.len() / 2]) / 2.0
}

#[test]
fn receiver_benchmark_fixtures_preserve_pixels_and_ownership() {
    for case in CASES {
        let (pixels, frames) = fixtures(32, 32, case);
        replay::<false>(&pixels, &frames, true);
        replay::<true>(&pixels, &frames, true);
        replay_mode::<true>(&pixels, &frames, true, true);
    }
}

#[test]
#[ignore = "CPU performance benchmark; run release mode with --ignored --nocapture"]
fn receiver_allocation_abba() {
    assert!(!cfg!(debug_assertions), "benchmark requires optimized release build");
    let mut results = Vec::new();
    for (width, height) in [(1920, 1080), (3840, 2160)] {
        for case in CASES {
            let (pixels, frames) = fixtures(width, height, case);
            // Exact byte/digest/ownership verification outside measured runs.
            replay::<false>(&pixels, &frames, true);
            replay::<true>(&pixels, &frames, true);
            let mut baseline = Vec::new();
            let mut candidate = Vec::new();
            for order in [[false,true,true,false], [true,false,false,true],
                          [false,true,true,false], [true,false,false,true]] {
                for reuse in order {
                    if reuse { candidate.push(replay::<true>(&pixels, &frames, false)); }
                    else { baseline.push(replay::<false>(&pixels, &frames, false)); }
                }
            }
            let a = median(&baseline);
            let b = median(&candidate);
            assert!(a.is_finite() && b.is_finite() && a > 0.0 && b > 0.0);
            let changed_after_first = frames.iter().skip(1).filter(|f| !f.previous).count();
            let record = serde_json::json!({
                "width":width,"height":height,"case":case,"frames_per_sample":FRAMES,
                "baseline_ms":baseline,"candidate_ms":candidate,
                "baseline_median_ms":a,"candidate_median_ms":b,
                "time_reduction_percent":100.0*(a-b)/a,
                "changed_planes_after_first":changed_after_first,
                "avoided_fresh_output_allocation_bytes":changed_after_first * pixels[0].len(),
                "exact_pixels_digest_and_allocation_parity":true
            });
            println!("receiver_abba {}", record);
            results.push(record);
        }
    }
    assert_eq!(results.len(), 8);
    println!("receiver_abba_summary {}", serde_json::json!({
        "scope":"CPU in-memory single opaque base MMSB v3 receiver including parse/decode/SHA/alpha validation",
        "method":"four ABBA/BAAB groups, eight samples per method, fixture generation and verification excluded",
        "cases":results
    }));
}


#[test]
#[ignore = "CPU performance benchmark; run release mode with --ignored --nocapture"]
fn receiver_direct_slice_abba() {
    assert!(!cfg!(debug_assertions), "benchmark requires optimized release build");
    let mut results = Vec::new();
    for (width, height) in [(1920, 1080), (3840, 2160)] {
        for case in CASES {
            let (pixels, frames) = fixtures(width, height, case);
            // Both paths recycle output allocations. The only intended
            // difference is how the compressed input reaches decompress_into.
            replay_mode::<true>(&pixels, &frames, true, false);
            replay_mode::<true>(&pixels, &frames, true, true);
            let mut baseline = Vec::new();
            let mut candidate = Vec::new();
            for order in [[false,true,true,false], [true,false,false,true],
                          [false,true,true,false], [true,false,false,true]] {
                for direct in order {
                    let elapsed = replay_mode::<true>(&pixels, &frames, false, direct);
                    if direct { candidate.push(elapsed); }
                    else { baseline.push(elapsed); }
                }
            }
            let a = median(&baseline);
            let b = median(&candidate);
            assert!(a.is_finite() && b.is_finite() && a > 0.0 && b > 0.0);
            let copied_bytes: usize = frames.iter().map(|f| f.compressed_bytes).sum();
            let record = serde_json::json!({
                "width":width,"height":height,"case":case,"frames_per_sample":FRAMES,
                "baseline_ms":baseline,"candidate_ms":candidate,
                "baseline_median_ms":a,"candidate_median_ms":b,
                "time_reduction_percent":100.0*(a-b)/a,
                "compressed_input_copy_bytes_avoided_per_sample":copied_bytes,
                "exact_pixels_digest_and_allocation_parity":true
            });
            println!("receiver_slice_abba {}", record);
            results.push(record);
        }
    }
    assert_eq!(results.len(), 8);
    println!("receiver_slice_abba_summary {}", serde_json::json!({
        "scope":"CPU in-memory single opaque base MMSB v3 receiver; solid-color fixtures; no IPC, mapping, Qt, GPU or encoder timing",
        "baseline":"stream decoder with frame-local compressed scratch and recycled output",
        "candidate":"borrowed slice LZ4 decode with recycled output",
        "method":"four ABBA/BAAB groups, eight samples per method, fixture generation and verification excluded",
        "cases":results
    }));
}
