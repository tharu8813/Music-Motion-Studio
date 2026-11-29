"""Protocol units require no Qt, GPU or frame spool."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
import mmap
from types import SimpleNamespace as NS
import unittest

from app.renderer.native_frame_transport import (
    HEADER, SHARED_PACKET_LENGTH, AdaptiveCompressionBudget, FrameReuseState,
    frame_chunks, write_frame,
)


def frame():
    return NS(width=2, height=2, schema=1, layers=(NS(stream_key="base", width=2, height=2, opacity=1.0,
                                         pixels=bytes([1, 2, 3, 255])*4),))


class TransportTests(unittest.TestCase):
    def test_shared_packet_keeps_wire_bytes_and_falls_back_when_too_large(self):
        sample = frame()
        for capacity in (32, 4096):
            with self.subTest(capacity=capacity), mmap.mmap(-1, capacity) as mapping:
                state = FrameReuseState()
                reference = FrameReuseState()
                for index in range(2):
                    expected = b"".join(frame_chunks(sample, index, reuse_state=reference, v3_wire=True))
                    stream, stats = io.BytesIO(), {}
                    self.assertEqual(write_frame(
                        stream, sample, index, reuse_state=state, timings=stats,
                        v3_wire=True, shared_packet=mapping,
                    ), len(expected))
                    if capacity >= len(expected):
                        self.assertEqual(stream.getvalue(), SHARED_PACKET_LENGTH.pack(len(expected)))
                        self.assertEqual(mapping[:len(expected)], expected)
                        self.assertEqual(stats["shared_packet_bytes"], len(expected))
                    else:
                        self.assertEqual(stream.getvalue(), SHARED_PACKET_LENGTH.pack(0) + expected)
                        self.assertEqual(stats["shared_packet_fallback_frames"], 1)

    def test_partial_writes_and_wire_layout(self):
        class Partial(io.BytesIO):
            def write(self, data):
                return super().write(data[:3])
        stream = Partial()
        count = write_frame(stream, frame(), 42)
        raw = stream.getvalue()
        self.assertEqual(count, len(raw))
        magic, version, index, meta, payload = HEADER.unpack(raw[:28])
        self.assertEqual((magic, version, index, payload), (b"MMSB", 1, 42, 16))
        self.assertEqual(json.loads(raw[28:28+meta])["layers"][0]["bytes"], 16)
        self.assertEqual(raw[28+meta:], frame().layers[0].pixels)

    def test_coalesced_preamble_keeps_exact_wire_in_all_versions(self):
        class CountingWriter(io.BytesIO):
            def __init__(self, maximum_chunk=None):
                super().__init__()
                self.calls = 0
                self.maximum_chunk = maximum_chunk

            def write(self, data):
                self.calls += 1
                if self.maximum_chunk is not None:
                    data = data[:self.maximum_chunk]
                return super().write(data)

        def two_layers():
            result = frame()
            result.layers += (
                NS(stream_key="layer:0", width=2, height=2, opacity=0.5,
                   pixels=bytes((4, 5, 6, 128)) * 4),
            )
            return result

        for version in (1, 2, 3):
            with self.subTest(version=version):
                reference_state = FrameReuseState() if version >= 2 else None
                writer_state = FrameReuseState() if version >= 2 else None
                for frame_index in range(2):
                    sample = two_layers()
                    kwargs = {"v3_wire": version == 3}
                    reference = b"".join(frame_chunks(
                        sample, frame_index, reuse_state=reference_state, **kwargs,
                    ))
                    writer = CountingWriter()
                    measured = {}
                    count = write_frame(
                        writer, sample, frame_index, reuse_state=writer_state,
                        timings=measured, **kwargs,
                    )
                    self.assertEqual(count, len(reference))
                    self.assertEqual(writer.getvalue(), reference)
                    # First: one header+manifest write, then two BGRA planes.
                    # v2/v3 second: both planes reference the previous frame.
                    expected_calls = 1 if version >= 2 and frame_index else 3
                    self.assertEqual(writer.calls, expected_calls)
                    self.assertEqual(measured["pipe_syswrite_calls"], expected_calls)

                partial = CountingWriter(maximum_chunk=3)
                expected = b"".join(frame_chunks(
                    two_layers(), 7, reuse_state=(
                        FrameReuseState() if version >= 2 else None
                    ), v3_wire=version == 3,
                ))
                self.assertEqual(write_frame(
                    partial, two_layers(), 7,
                    reuse_state=FrameReuseState() if version >= 2 else None,
                    v3_wire=version == 3,
                ), len(expected))
                self.assertEqual(partial.getvalue(), expected)
                self.assertGreater(partial.calls, 3)

    def test_timing_measurement_preserves_exact_wire_bytes(self):
        baseline = io.BytesIO()
        measured = io.BytesIO()
        measurements = {}
        self.assertEqual(write_frame(baseline, frame(), 0),
                         write_frame(measured, frame(), 0, timings=measurements))
        self.assertEqual(baseline.getvalue(), measured.getvalue())
        self.assertEqual(measurements["sha256_bytes"], 16)
        self.assertGreaterEqual(measurements["sha256_seconds"], 0)
        self.assertGreater(measurements["pipe_syswrite_calls"], 0)
        self.assertGreaterEqual(measurements["pipe_syswrite_seconds"], 0)

    def test_immutable_previous_plane_reuses_digest_without_changing_wire(self):
        state, timings = FrameReuseState(), {}
        sample = frame()
        list(frame_chunks(sample, 0, reuse_state=state, timings=timings))
        list(frame_chunks(sample, 1, reuse_state=state, timings=timings))
        self.assertEqual(timings["sha256_bytes"], 16)
        self.assertEqual(timings["sha256_reused_bytes"], 16)
        sample.layers[0].pixels = bytes(bytearray(sample.layers[0].pixels))
        header, *_ = frame_chunks(sample, 2, reuse_state=state, timings=timings)
        self.assertEqual(HEADER.unpack(header)[-1], 0)
        self.assertEqual(timings["sha256_bytes"], 32)

    def test_shared_pixel_object_is_hashed_once_without_wire_changes(self):
        shared = bytes(range(16))
        changed = shared[:-1] + b"\xff"

        def make(first, second):
            return NS(width=2, height=2, schema=1, layers=(
                NS(stream_key="base", width=2, height=2, opacity=1.0, pixels=first),
                NS(stream_key="layer:0", width=2, height=2, opacity=.5, pixels=second),
            ))

        for version in (1, 2, 3):
            with self.subTest(version=version):
                state = FrameReuseState() if version >= 2 else None
                reference_state = FrameReuseState() if version >= 2 else None
                stats = {}
                samples = [(shared, shared), (shared, changed), (changed, changed)]
                for index, (a, b) in enumerate(samples):
                    actual = b"".join(frame_chunks(
                        make(a, b), index, reuse_state=state, timings=stats, v3_wire=version == 3))
                    expected = b"".join(frame_chunks(
                        make(bytes(bytearray(a)), bytes(bytearray(b))), index,
                        reuse_state=reference_state, v3_wire=version == 3))
                    self.assertEqual(actual, expected)
                    meta_size = HEADER.unpack(actual[:28])[3]
                    layers = json.loads(actual[28:28 + meta_size])["layers"]
                    self.assertEqual([layer["sha256"] for layer in layers],
                                     [hashlib.sha256(p).hexdigest() for p in (a, b)])
                self.assertEqual(stats["sha256_same_frame_identity_reused_bytes"],
                                 32 if version == 1 else 16)
                for entry in stats["sha256_layer_cost"].values():
                    self.assertEqual(entry["source_bytes"],
                                     entry["hashed_bytes"] + entry["identity_reused_bytes"]
                                     + entry["equality_reused_bytes"])

    def test_parallel_hash_deduplicates_shared_objects_but_not_distinct_bytes(self):
        width, height = 512, 512
        shared = bytes((1, 2, 3, 255)) * (width * height)
        distinct = bytes(bytearray(shared))
        self.assertIsNot(shared, distinct)
        sample = NS(width=width, height=height, schema=1, layers=tuple(
            NS(stream_key="base" if i == 0 else f"layer:{i-1}", width=width, height=height,
               opacity=1.0, pixels=pixels)
            for i, pixels in enumerate((shared, distinct, shared))
        ))
        stats = {}
        with ThreadPoolExecutor(max_workers=2) as pool:
            actual = b"".join(frame_chunks(sample, 0, executor=pool, timings=stats))
        self.assertEqual(stats["sha256_bytes"], 2 * len(shared))
        self.assertEqual(stats["sha256_same_frame_identity_reused_bytes"], len(shared))
        self.assertEqual(stats["sha256_layer_cost"]["layer:1"]["same_frame_identity_reused_bytes"],
                         len(shared))
        meta_size = HEADER.unpack(actual[:28])[3]
        self.assertEqual(actual[28 + meta_size:], shared * 3)
        self.assertEqual(HEADER.unpack(actual[:28])[-1], len(shared) * 3)

    def test_exact_byte_equality_experiment_preserves_wire_and_receiver_hash(self):
        source = bytes(range(16))
        same_content_new_object = bytes(bytearray(source))
        changed_final_byte = source[:-1] + bytes((source[-1] ^ 1,))
        self.assertIsNot(source, same_content_new_object)

        def make(pixels):
            return NS(width=2, height=2, schema=1, layers=(
                NS(stream_key="base", width=2, height=2, opacity=1.0,
                   pixels=pixels),
            ))

        samples = [make(p) for p in (source, same_content_new_object,
                                     changed_final_byte)]
        regular_state, optimized_state, stats = FrameReuseState(), FrameReuseState(), {}
        reference = [b"".join(frame_chunks(f, i, reuse_state=regular_state, v3_wire=True))
                     for i, f in enumerate(samples)]
        actual = [b"".join(frame_chunks(
            f, i, reuse_state=optimized_state, v3_wire=True,
            reuse_equal_pixels=True, timings=stats,
        )) for i, f in enumerate(samples)]
        self.assertEqual(actual, reference)
        self.assertEqual(stats["sha256_bytes"], 32)
        self.assertEqual(stats["sha256_reused_bytes"], 16)
        self.assertEqual(stats["sha256_equality_checks"], 2)
        self.assertEqual(stats["sha256_equality_checked_bytes"], 32)
        self.assertEqual(stats["sha256_equality_reused_bytes"], 16)
        self.assertGreaterEqual(stats["sha256_equality_seconds"], 0)
        for packet, frame_index in zip(actual, range(3)):
            magic, version, index, size, wire_size = HEADER.unpack(packet[:28])
            self.assertEqual((magic, version, index), (b"MMSB", 3, frame_index))
            manifest = json.loads(packet[28:28 + size])
            self.assertEqual(manifest["layers"][0]["sha256"],
                             hashlib.sha256(samples[frame_index].layers[0].pixels).hexdigest())
            if frame_index == 1:
                self.assertEqual(wire_size, 0)
        self.assertEqual(optimized_state.reused_planes, regular_state.reused_planes)

    def test_per_layer_hash_cost_reconciles_with_global_metrics_and_wire(self):
        base = bytes(range(16))
        top = bytes(range(16, 32))
        changed = top[:-1] + bytes((top[-1] ^ 1,))
        def make_frame(a, b):
            return NS(width=2, height=2, schema=1, layers=(
                NS(stream_key="base", width=2, height=2, opacity=1.0, pixels=a),
                NS(stream_key="layer:0", width=2, height=2, opacity=.5, pixels=b),
            ))
        frames = [make_frame(base, top), make_frame(base, changed),
                  make_frame(bytes(bytearray(base)), changed)]
        reference, measured = FrameReuseState(), FrameReuseState()
        stats = {}
        for index, sample in enumerate(frames):
            expected = b"".join(frame_chunks(sample, index, reuse_state=reference, v3_wire=True))
            actual = b"".join(frame_chunks(
                sample, index, reuse_state=measured, v3_wire=True,
                reuse_equal_pixels=True, timings=stats,
            ))
            self.assertEqual(actual, expected)
        costs = stats["sha256_layer_cost"]
        self.assertEqual(set(costs), {"base", "layer:0"})
        for entry in costs.values():
            self.assertEqual(entry["planes"], 3)
            self.assertEqual(entry["source_bytes"], 48)
            self.assertEqual(entry["source_bytes"],
                             entry["hashed_bytes"] + entry["identity_reused_bytes"]
                             + entry["equality_reused_bytes"])
        self.assertEqual(costs["base"]["hashed_bytes"], 16)
        self.assertEqual(costs["base"]["identity_reused_bytes"], 16)
        self.assertEqual(costs["base"]["equality_reused_bytes"], 16)
        self.assertEqual(costs["layer:0"]["hashed_bytes"], 32)
        self.assertEqual(costs["layer:0"]["identity_reused_bytes"], 16)
        self.assertEqual(costs["layer:0"]["equality_reused_bytes"], 0)
        for field, total in (("hashed_bytes", "sha256_bytes"),
                             ("equality_reused_bytes", "sha256_equality_reused_bytes"),
                             ("equality_checks", "sha256_equality_checks"),
                             ("equality_checked_bytes", "sha256_equality_checked_bytes"),
                             ("hash_task_elapsed_seconds", "sha256_seconds"),
                             ("equality_seconds", "sha256_equality_seconds")):
            self.assertAlmostEqual(sum(entry[field] for entry in costs.values()), stats[total])
        self.assertEqual(sum(entry["identity_reused_bytes"] + entry["equality_reused_bytes"]
                             for entry in costs.values()), stats["sha256_reused_bytes"])

    def test_exact_equality_requires_reuse_state_and_does_not_change_defaults(self):
        with self.assertRaisesRegex(ValueError, "previous-frame state"):
            list(frame_chunks(frame(), 0, reuse_equal_pixels=True))
        data = frame().layers[0].pixels
        cloned = bytes(bytearray(data))
        state, stats = FrameReuseState(), {}
        list(frame_chunks(frame(), 0, reuse_state=state, timings=stats))
        sample = frame()
        sample.layers[0].pixels = cloned
        list(frame_chunks(sample, 1, reuse_state=state, timings=stats))
        self.assertNotIn("sha256_equality_checks", stats)
        self.assertEqual(stats["sha256_bytes"], 32)

    def test_exact_equality_never_trusts_user_defined_bytes_equality(self):
        class LyingBytes(bytes):
            def __eq__(self, other):
                return True

        state = FrameReuseState()
        original = frame()
        original.layers[0].pixels = LyingBytes(bytes([0] * 16))
        first = b"".join(frame_chunks(
            original, 0, reuse_state=state, reuse_equal_pixels=True,
        ))
        changed = frame()
        changed.layers[0].pixels = bytes([1] * 16)
        stats = {}
        second = b"".join(frame_chunks(
            changed, 1, reuse_state=state, reuse_equal_pixels=True,
            timings=stats,
        ))
        self.assertTrue(first)
        self.assertEqual(HEADER.unpack(second[:28])[-1], 16)
        self.assertEqual(stats["sha256_bytes"], 16)
        self.assertNotIn("sha256_equality_checks", stats)
        descriptor_size = HEADER.unpack(second[:28])[3]
        descriptor = json.loads(second[28:28 + descriptor_size])
        self.assertEqual(
            descriptor["layers"][0]["sha256"],
            hashlib.sha256(changed.layers[0].pixels).hexdigest(),
        )

    def test_per_layer_wire_accounting_keeps_packets_identical(self):
        def make_frame(top):
            base = NS(
                stream_key="base", width=2, height=2, opacity=1.0,
                pixels=bytes((5, 8, 11, 255)) * 4,
            )
            overlay = NS(
                stream_key="layer:0", width=2, height=2, opacity=0.5,
                pixels=bytes((top, 2, 3, 128)) * 4,
            )
            return NS(width=2, height=2, schema=1, layers=(base, overlay))

        samples = (make_frame(20), make_frame(21), make_frame(21))
        expected_reuse = FrameReuseState()
        counted_reuse = FrameReuseState()
        stats = {}
        expected = [
            b"".join(frame_chunks(sample, index, reuse_state=expected_reuse))
            for index, sample in enumerate(samples)
        ]
        actual = [
            b"".join(frame_chunks(sample, index, reuse_state=counted_reuse, timings=stats))
            for index, sample in enumerate(samples)
        ]
        self.assertEqual(actual, expected)
        self.assertEqual(stats["layer_transport"], {
            "base": {
                "planes": 3, "source_bytes": 48, "wire_bytes": 16,
                "reused_planes": 2, "lz4_planes": 0,
            },
            "layer:0": {
                "planes": 3, "source_bytes": 48, "wire_bytes": 32,
                "reused_planes": 1, "lz4_planes": 0,
            },
        })
        self.assertEqual(
            sum(layer["wire_bytes"] for layer in stats["layer_transport"].values()),
            stats["wire_payload_bytes"],
        )
        self.assertEqual(
            sum(layer["reused_planes"] for layer in stats["layer_transport"].values()),
            counted_reuse.reused_planes,
        )

    def test_v2_previous_frame_references_skip_wire_payload_without_freezing_state(self):
        cache = FrameReuseState()
        first = frame()
        first_bytes = b"".join(frame_chunks(first, 0, reuse_state=cache))
        magic, version, pts, meta, payload = HEADER.unpack(first_bytes[:28])
        self.assertEqual((magic, version, pts, payload), (b"MMSB", 2, 0, 16))
        data = json.loads(first_bytes[28:28+meta])
        self.assertEqual(data["reuse_previous_frame"], [False])

        repeated = frame()
        second = b"".join(frame_chunks(repeated, 1, reuse_state=cache))
        magic, version, pts, meta, payload = HEADER.unpack(second[:28])
        self.assertEqual((magic, version, pts, payload), (b"MMSB", 2, 1, 0))
        data = json.loads(second[28:28+meta])
        self.assertEqual(data["reuse_previous_frame"], [True])
        self.assertEqual(second[28+meta:], b"")
        self.assertEqual(cache.reused_planes, 1)
        self.assertEqual(cache.saved_bytes, 16)

        changed = frame()
        changed.layers[0].pixels = bytes([1, 2, 4, 255]) * 4
        third = b"".join(frame_chunks(changed, 2, reuse_state=cache))
        self.assertEqual(HEADER.unpack(third[:28])[-1], 16)
        metadata_len = HEADER.unpack(third[:28])[3]
        self.assertEqual(json.loads(third[28:28+metadata_len])["reuse_previous_frame"], [False])
        self.assertEqual(third[28+metadata_len:], changed.layers[0].pixels)
        self.assertEqual(cache.reused_planes, 1)

    def test_v2_reuses_only_matching_stream_dimensions_and_digest(self):
        cache = FrameReuseState()
        def layer(key, w, h, pixels):
            return NS(
                stream_key=key, width=w, height=h, pixels=pixels,
                opacity=1.0, inverse_transform=None, clip=None,
            )
        base = layer("base", 4, 4, bytes((2, 4, 6, 255)) * 16)
        top = layer("layer:0", 2, 2, bytes((100, 80, 40, 128)) * 4)
        first = NS(width=4, height=4, schema=2, layers=(base, top))
        _ = b"".join(frame_chunks(first, 0, reuse_state=cache))
        modified = NS(
            width=4, height=4, schema=2,
            layers=(
                layer("base", 4, 4, base.pixels),
                layer("layer:0", 2, 2, top.pixels),
            ),
        )
        modified.layers[1].opacity = 0.25
        modified.layers[1].inverse_transform = (1, 0, 0, 1, -1, -1)
        modified.layers[1].clip = (1, 1, 3, 3)
        wire = b"".join(frame_chunks(modified, 1, reuse_state=cache))
        _, version, _, count, size = HEADER.unpack(wire[:28])
        self.assertEqual((version, size), (2, 0))
        metadata = json.loads(wire[28:28+count])
        self.assertEqual(metadata["reuse_previous_frame"], [True, True])
        self.assertEqual(metadata["layers"][1]["opacity"], 0.25)
        self.assertEqual(metadata["layers"][1]["clip"], [1, 1, 3, 3])
        # Equal-size bytes arranged into different geometry are not safe refs.
        reshaped = NS(
            width=4, height=4, schema=2,
            layers=(base, layer("layer:0", 1, 4, top.pixels)),
        )
        wire = b"".join(frame_chunks(reshaped, 2, reuse_state=cache))
        _, _, _, count, size = HEADER.unpack(wire[:28])
        self.assertEqual(size, 16)
        self.assertEqual(json.loads(wire[28:28+count])["reuse_previous_frame"], [True, False])

    def test_v3_adaptive_lz4_compresses_losslessly_and_skips_reused_planes(self):
        from app.renderer.native_frame_transport import supports_lz4_transport
        if not supports_lz4_transport():
            self.skipTest("lz4 wheel not available")
        from lz4 import block
        import hashlib

        def make_frame():
            width, height = 320, 180
            pixels = bytes((0, 0, 0, 255)) * (width * height)
            return NS(width=width, height=height, schema=1, layers=(
                NS(stream_key="base", width=width, height=height, opacity=1.0, pixels=pixels),
            ))
        cache = FrameReuseState()
        stats = {}
        first = b"".join(frame_chunks(make_frame(), 0, reuse_state=cache,
                                       timings=stats, compress_planes=True))
        magic, version, index, mlen, wire_len = HEADER.unpack(first[:28])
        self.assertEqual((magic, version, index), (b"MMSB", 3, 0))
        metadata = json.loads(first[28:28 + mlen])
        layer = metadata["layers"][0]
        self.assertEqual(layer["compression"], "lz4")
        self.assertEqual(layer["wire_bytes"], wire_len)
        self.assertLess(wire_len, len(make_frame().layers[0].pixels) // 5)
        decoded = block.decompress(first[28 + mlen:], uncompressed_size=layer["bytes"])
        self.assertEqual(decoded, make_frame().layers[0].pixels)
        self.assertEqual(hashlib.sha256(decoded).hexdigest(), layer["sha256"])
        self.assertEqual(stats["lz4_planes"], 1)
        self.assertEqual(stats["layer_transport"]["base"]["lz4_planes"], 1)
        self.assertEqual(stats["layer_transport"]["base"]["wire_bytes"], wire_len)
        self.assertGreater(stats["raw_source_bytes"], stats["wire_payload_bytes"])

        second = b"".join(frame_chunks(make_frame(), 1, reuse_state=cache,
                                        compress_planes=True))
        _, version, _, mlen, wire_len = HEADER.unpack(second[:28])
        self.assertEqual((version, wire_len), (3, 0))
        entry = json.loads(second[28:28 + mlen])["layers"][0]
        self.assertEqual((entry["compression"], entry["wire_bytes"]), ("previous", 0))
        self.assertEqual(cache.reused_planes, 1)

    def test_lz4_per_layer_cost_stats_preserve_packet_and_account_for_raw_fallback(self):
        from app.renderer.native_frame_transport import supports_lz4_transport
        if not supports_lz4_transport():
            self.skipTest("lz4 wheel not available")
        import random
        width, height = 320, 180
        size = width * height * 4
        solid = bytes((20, 40, 60, 255)) * (width * height)
        noise = random.Random(81).randbytes(size)

        def make_frame():
            return NS(width=width, height=height, schema=1, layers=(
                NS(stream_key="base", width=width, height=height,
                   opacity=1.0, pixels=solid),
                NS(stream_key="layer:0", width=width, height=height,
                   opacity=1.0, pixels=noise),
            ))

        measured_state = FrameReuseState()
        expected_state = FrameReuseState()
        timings = {}
        for i in range(2):
            expected = b"".join(frame_chunks(
                make_frame(), i, reuse_state=expected_state,
                compress_planes=True, v3_wire=True,
            ))
            actual = b"".join(frame_chunks(
                make_frame(), i, reuse_state=measured_state,
                compress_planes=True, v3_wire=True, timings=timings,
            ))
            self.assertEqual(actual, expected)
            _, version, index, metadata_length, payload_size = HEADER.unpack(actual[:28])
            self.assertEqual((version, index), (3, i))
            manifest = json.loads(actual[28:28 + metadata_length])
            self.assertEqual(sum(entry["wire_bytes"] for entry in manifest["layers"]),
                             payload_size)
            if i == 0:
                self.assertEqual([layer["compression"] for layer in manifest["layers"]],
                                 ["lz4", "raw"])
            else:
                self.assertEqual([layer["compression"] for layer in manifest["layers"]],
                                 ["previous", "previous"])

        costs = timings["lz4_layer_cost"]
        self.assertEqual(set(costs), {"base", "layer:0"})
        self.assertEqual(costs["base"]["attempted_planes"], 1)
        self.assertEqual(costs["base"]["compressed_planes"], 1)
        self.assertEqual(costs["layer:0"]["attempted_planes"], 1)
        self.assertEqual(costs["layer:0"]["compressed_planes"], 0)
        self.assertEqual(costs["layer:0"]["wire_bytes"], size)
        self.assertEqual(costs["layer:0"]["saved_bytes"], 0)
        self.assertEqual(sum(bucket["compressed_planes"] for bucket in costs.values()),
                         timings["lz4_planes"])
        self.assertEqual(sum(bucket["task_elapsed_seconds"] for bucket in costs.values()),
                         timings["lz4_cpu_seconds"])
        for bucket in costs.values():
            self.assertEqual(bucket["source_bytes"] - bucket["wire_bytes"],
                             bucket["saved_bytes"])
            self.assertGreaterEqual(bucket["task_elapsed_seconds"], 0)
        self.assertEqual(measured_state.reused_planes, 2)
        self.assertEqual(measured_state.reused_planes, expected_state.reused_planes)

    def test_shared_lz4_results_keep_wire_and_previous_references_identical(self):
        import random
        from unittest.mock import patch
        from app.renderer import native_frame_transport as transport
        if not transport.supports_lz4_transport():
            self.skipTest("lz4 wheel not available")
        width, height = 640, 360
        solid = bytes((20, 40, 60, 255)) * (width * height)
        noise = random.Random(81).randbytes(len(solid))

        def make(pixels, clone=False):
            return NS(width=width, height=height, schema=1, layers=tuple(
                NS(stream_key="base" if i == 0 else f"layer:{i-1}",
                   width=width, height=height, opacity=1.0,
                   pixels=bytes(bytearray(p)) if clone else p)
                for i, p in enumerate(pixels)
            ))

        samples = [(solid, solid, noise, noise),
                   (solid, noise, noise, noise),
                   (noise, solid, solid, noise)]
        expected_state, state = FrameReuseState(), FrameReuseState()
        stats = {}
        with ThreadPoolExecutor(max_workers=3) as pool:
            for index, pixels in enumerate(samples):
                expected = b"".join(frame_chunks(
                    make(pixels, clone=True), index, reuse_state=expected_state,
                    compress_planes=True))
                with patch.object(transport, "_encode_pixels", wraps=transport._encode_pixels) as encode:
                    actual = b"".join(frame_chunks(
                        make(pixels), index, reuse_state=state,
                        compress_planes=True, executor=pool, timings=stats))
                    self.assertEqual(encode.call_count, (2, 1, 2)[index])
                self.assertEqual(actual, expected)
                meta_size = HEADER.unpack(actual[:28])[3]
                layers = json.loads(actual[28:28 + meta_size])["layers"]
                if index == 0:
                    self.assertEqual([layer["compression"] for layer in layers],
                                     ["lz4", "lz4", "raw", "raw"])
                if index == 1:
                    self.assertEqual([layer["compression"] for layer in layers],
                                     ["previous", "raw", "previous", "previous"])
                offset = 28 + meta_size
                for layer, original in zip(layers, pixels):
                    length = layer["wire_bytes"]
                    payload = actual[offset:offset + length]
                    offset += length
                    if layer["compression"] == "previous":
                        self.assertEqual(length, 0)
                        continue
                    decoded = (transport._lz4.decompress(payload, uncompressed_size=len(original))
                               if layer["compression"] == "lz4" else payload)
                    self.assertEqual(decoded, original)
                    self.assertEqual(layer["sha256"], hashlib.sha256(decoded).hexdigest())
                self.assertEqual(offset, len(actual))
        self.assertEqual(stats["lz4_encode_tasks"], 5)
        self.assertEqual(stats["lz4_same_frame_identity_reused_planes"], 3)
        self.assertEqual(stats["lz4_same_frame_identity_reused_bytes"], 3 * len(solid))
        costs = stats["lz4_layer_cost"].values()
        self.assertEqual(sum(c["encode_tasks"] for c in costs), 5)
        self.assertEqual(sum(c["attempted_planes"] for c in costs), 8)
        self.assertAlmostEqual(sum(c["task_elapsed_seconds"] for c in costs), stats["lz4_cpu_seconds"])

    def test_v3_raw_fallback_keeps_noise_identical(self):
        from app.renderer.native_frame_transport import supports_lz4_transport
        if not supports_lz4_transport():
            self.skipTest("lz4 wheel not available")
        import random
        width, height = 320, 180
        pixels = bytearray(random.Random(42).randbytes(width * height * 4))
        pixels[3::4] = bytes([255]) * (width * height)
        value = NS(width=width, height=height, schema=1, layers=(
            NS(stream_key="base", width=width, height=height, opacity=1.0,
               pixels=bytes(pixels)),
        ))
        wire = b"".join(frame_chunks(value, 0, reuse_state=FrameReuseState(),
                                      compress_planes=True))
        _, version, _, mlen, payload = HEADER.unpack(wire[:28])
        layer = json.loads(wire[28:28+mlen])["layers"][0]
        self.assertEqual(version, 3)
        self.assertEqual(layer["compression"], "raw")
        self.assertEqual(layer["wire_bytes"], payload)
        self.assertEqual(wire[28+mlen:], bytes(pixels))

    def test_parallel_hash_and_lz4_keep_identical_wire_bytes_and_order(self):
        from concurrent.futures import ThreadPoolExecutor
        from app.renderer.native_frame_transport import supports_lz4_transport
        if not supports_lz4_transport():
            self.skipTest("lz4 wheel not available")

        width, height = 640, 360
        def make_layer(key, w, h, pixel):
            return NS(
                stream_key=key, width=w, height=h, opacity=1.0,
                pixels=pixel * (w*h), inverse_transform=None, clip=None,
            )
        source = NS(width=width, height=height, schema=2, layers=(
            make_layer("base", width, height, b"\x14\x54\x7f\xff"),
            make_layer("layer:0", 320, 180, b"\x00\x00\x00\x80"),
            make_layer("layer:1", 320, 180, b"\x00\x20\x00\x40"),
        ))
        for compressed in (False, True):
            serial = b"".join(frame_chunks(
                source, 0, reuse_state=FrameReuseState(),
                v3_wire=True, compress_planes=compressed,
            ))
            with ThreadPoolExecutor(max_workers=3) as pool:
                parallel = b"".join(frame_chunks(
                    source, 0, reuse_state=FrameReuseState(),
                    v3_wire=True, compress_planes=compressed, executor=pool,
                ))
            self.assertEqual(serial, parallel)
            _, version, _, mlen, payload = HEADER.unpack(parallel[:28])
            self.assertEqual(version, 3)
            entries = json.loads(parallel[28:28+mlen])["layers"]
            self.assertEqual(len(entries), 3)
            self.assertEqual(sum(item["wire_bytes"] for item in entries), payload)
            if not compressed:
                self.assertEqual([item["compression"] for item in entries],
                                 ["raw"] * 3)

    def test_v3_raw_frame_can_follow_lz4_and_reuse_previous(self):
        from app.renderer.native_frame_transport import supports_lz4_transport
        if not supports_lz4_transport():
            self.skipTest("lz4 wheel not available")
        def changed(byte):
            source = frame()
            source.layers[0].pixels = bytes((byte, 2, 3, 255)) * 4
            return source
        cache = FrameReuseState()
        compressed = b"".join(frame_chunks(
            changed(1), 0, reuse_state=cache, compress_planes=True,
        ))
        raw = b"".join(frame_chunks(
            changed(2), 1, reuse_state=cache, v3_wire=True, compress_planes=False,
        ))
        _, v0, _, _, _ = HEADER.unpack(compressed[:28])
        _, v1, _, length, payload = HEADER.unpack(raw[:28])
        self.assertEqual((v0, v1, payload), (3, 3, 16))
        self.assertEqual(json.loads(raw[28:28+length])["layers"][0]["compression"], "raw")
        self.assertEqual(raw[28+length:], changed(2).layers[0].pixels)
        repeated = b"".join(frame_chunks(
            changed(2), 2, reuse_state=cache, v3_wire=True,
        ))
        _, version, _, length, payload = HEADER.unpack(repeated[:28])
        self.assertEqual((version, payload), (3, 0))
        self.assertEqual(json.loads(repeated[28:28+length])["layers"][0]["compression"],
                         "previous")

    def test_auto_compression_calibration_chooses_actual_fastest_wire(self):
        for compressed_elapsed, expected in ((0.035, False), (0.004, True)):
            probe = AdaptiveCompressionBudget()
            for i in range(probe.PROBE_FRAMES):
                choice = probe.use_compression(i)
                self.assertEqual(choice, i % 2 == 0)
                probe.record(choice, compressed_elapsed if choice else 0.010, 4_000_000)
            self.assertEqual(probe.use_compression(probe.PROBE_FRAMES), expected)
            self.assertEqual(probe.decision, "lz4" if expected else "raw")
            self.assertEqual(len(probe.samples[True]), 32)
            self.assertEqual(len(probe.samples[False]), 32)
        empty = AdaptiveCompressionBudget()
        empty.record(True, 0.001, 16)
        self.assertFalse(empty.use_compression(empty.PROBE_FRAMES))
        self.assertEqual(empty.decision, "raw")

    def test_v3_requires_bundled_lz4_and_reuse(self):
        with self.assertRaises(ValueError):
            list(frame_chunks(frame(), 0, compress_planes=True))

    def test_no_progress_and_invalid_layers_fail(self):
        class Blocked:
            def write(self, data): return 0
        with self.assertRaises(OSError): write_frame(Blocked(), frame(), 0)
        for change in (dict(width=3842), dict(layers=()), dict(layers=frame().layers*9)):
            value = frame()
            value.__dict__.update(change)
            with self.assertRaises(ValueError): list(frame_chunks(value, 0))
        value = frame()
        value.layers[0].opacity = float("nan")
        with self.assertRaises(ValueError): list(frame_chunks(value, 0))
