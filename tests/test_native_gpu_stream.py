"""Bounded application-frame -> native NVENC worker protocol tests.

Use a controlled Python worker to test path/ACK/backpressure behavior.
The test double does NOT encode on NVIDIA hardware and makes no GPU claims.
Windows Rust CI separately compiles the actual D3D11 NVENC worker.
"""
from __future__ import annotations

from pathlib import Path
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
import os
import json
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from threading import Event, Thread, Timer, enumerate as active_threads
import unittest
from unittest.mock import MagicMock, patch

from app.preview.native_canvas_layer_packets import (
    DeferredNativeCanvasFrame, DeferredNativeCanvasLayer,
    NativeCanvasBgraLayer, NativeCanvasFrame, NativeCanvasVideoLayer,
)
from app.renderer.ffmpeg_renderer import FFmpegRenderer, RenderCancelledError, RenderError, RenderSettings, RenderResult
from app.renderer.native_gpu_stream import (
    NativeGpuPreflightError, probe_native_gpu, render_native_gpu_playlist, stream_native_canvas_h264,
    _publish_enriched_report, _abort_worker, _join_native_thread,
)
from app.renderer.native_gpu_optimizations import NativeGpuOptimizations
from app.renderer.native_frame_transport import supports_lz4_transport
from app.timeline.compiler import compile_playlist
from app.models.playlist import PlaylistTrack


class NativeShutdownTests(unittest.TestCase):
    def test_abort_retries_os_errors_and_wait_timeout_until_confirmed_exit(self):
        worker = MagicMock(pid=123)
        # Exit state depends on successful reaping, not the number of
        # diagnostic poll() calls. Preserve all three kill-attempt checks.
        worker.poll.return_value = None
        worker.terminate.side_effect = ProcessLookupError('exit race')
        worker.kill.side_effect = [OSError('kill denied'), None, None]

        def wait_for_exit(*, timeout):
            self.assertEqual(timeout, 4)
            if worker.wait.call_count == 1:
                raise subprocess.TimeoutExpired('native', timeout)
            worker.poll.return_value = 0
            return 0

        worker.wait.side_effect = wait_for_exit
        with patch('app.renderer.native_gpu_stream.sleep') as pause:
            with self.assertLogs('app.renderer.native_gpu_stream', level='ERROR') as logs:
                _abort_worker(worker)
        worker.terminate.assert_called_once()
        self.assertEqual(worker.kill.call_count, 3)
        self.assertEqual(worker.wait.call_count, 2)
        self.assertEqual(pause.call_count, 2)
        self.assertEqual(len(logs.records), 1)

    def test_abort_does_not_stop_already_exited_worker(self):
        worker = MagicMock()
        worker.poll.return_value = 0
        _abort_worker(worker)
        worker.terminate.assert_not_called()
        worker.kill.assert_not_called()
        worker.wait.assert_not_called()

    def test_native_thread_join_waits_for_exit_and_skips_unstarted_thread(self):
        thread = MagicMock(ident=123, name='native test sender')
        thread.is_alive.side_effect = [True, True, False]
        with self.assertLogs('app.renderer.native_gpu_stream', level='WARNING') as logs:
            _join_native_thread(thread)
        self.assertEqual(thread.join.call_count, 3)
        self.assertTrue(all(call.kwargs == {'timeout': 1.0} for call in thread.join.call_args_list))
        self.assertEqual(len(logs.records), 1)
        unstarted = MagicMock(ident=None)
        _join_native_thread(unstarted)
        unstarted.join.assert_not_called()
        _join_native_thread(None)


class NativeEnrichedReportPublicationTests(unittest.TestCase):
    def test_complete_unicode_json_replaces_worker_report_after_write(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            report = root / "결과.json"
            original = b'{"status":"measured"}'
            report.write_bytes(original)
            result = {"status": "measured", "diagnostic": "가사", "count": 0}
            real_replace = os.replace

            def verify_then_replace(source, destination):
                self.assertEqual(report.read_bytes(), original)
                self.assertEqual(Path(destination), report)
                self.assertEqual(json.loads(Path(source).read_text(encoding="utf-8")), result)
                real_replace(source, destination)

            with patch("app.renderer.native_gpu_stream.os.replace",
                       side_effect=verify_then_replace) as replace_file:
                _publish_enriched_report(report, result)
            replace_file.assert_called_once()
            self.assertEqual(json.loads(report.read_text(encoding="utf-8")), result)
            self.assertTrue(report.read_bytes().endswith(b"\n"))
            self.assertEqual(list(root.iterdir()), [report])

    def test_failed_serialization_sync_or_replace_preserves_original(self):
        for operation in ("json.dump", "os.fsync", "os.replace"):
            with self.subTest(operation=operation), TemporaryDirectory() as directory:
                root = Path(directory)
                report = root / "report.json"
                original = b'{"status":"measured"}'
                report.write_bytes(original)
                unrelated = root / "report.json.part"
                unrelated.write_bytes(b"another owner")
                with patch("app.renderer.native_gpu_stream." + operation,
                           side_effect=OSError("injected publication error")):
                    with self.assertRaisesRegex(RenderError, "Cannot publish enriched"):
                        _publish_enriched_report(report, {"status": "measured", "frames": 1})
                self.assertEqual(report.read_bytes(), original)
                self.assertEqual(unrelated.read_bytes(), b"another owner")
                self.assertEqual(set(root.iterdir()), {report, unrelated})


class NativeGpuPreflightTests(unittest.TestCase):
    def test_probe_uses_selected_settings_and_requires_an_adapter_identity(self):
        cancel = Event()
        settings = RenderSettings(output_width=1920, output_height=1080, fps=60,
                                  native_nvenc_preset="p5", native_nvenc_cq=19)
        with patch("app.renderer.native_gpu_stream.run_probe") as run:
            run.return_value = subprocess.CompletedProcess(
                [], 0, b'{"status":"ready","adapter_luid":4294967297}', b"",
            )
            self.assertEqual(probe_native_gpu(Path("worker.exe"), settings, cancel_event=cancel), 4294967297)
            self.assertEqual(run.call_args.args[0], [
                "worker.exe", "--probe", "1", "--width", "1920", "--height", "1080",
                "--fps", "60", "--slots", "2", "--nvenc-preset", "p5", "--nvenc-cq", "19",
                "--encoder", "nvenc",
            ])
            self.assertIs(run.call_args.kwargs["cancel_event"], cancel)
            with self.assertRaisesRegex(NativeGpuPreflightError, "particle drawing"):
                probe_native_gpu(Path("worker.exe"), settings, cancel_event=cancel, required_canvas_schema=3)
            run.return_value.stdout = b'{"status":"ready","adapter_luid":42,"canvas_packet_schemas":[1,2,3]}'
            self.assertEqual(probe_native_gpu(Path("worker.exe"), settings, cancel_event=cancel,
                                             required_canvas_schema=3), 42)
            run.return_value.stdout = (
                b'{"status":"ready","adapter_luid":42,"canvas_packet_schemas":[1,2,3,4],"canvas_layer_limit":5}'
            )
            capabilities = {}
            self.assertEqual(probe_native_gpu(Path("worker.exe"), settings, cancel_event=cancel,
                                             required_canvas_schema=4, capabilities=capabilities), 42)
            self.assertEqual(capabilities, {"canvas_layer_limit": 5})
            run.return_value.stdout = b'{"status":"ready","adapter_luid":true}'
            with self.assertRaises(NativeGpuPreflightError):
                probe_native_gpu(Path("worker.exe"), settings, cancel_event=cancel)

    def test_gpu_without_nvenc_is_probed_again_with_an_ffmpeg_encoder(self):
        settings = RenderSettings(output_width=1280, output_height=720, fps=30)
        nvenc_failure = subprocess.CompletedProcess([], 1, b"", b"GPU adapter 7 has no NVENC")
        ready = subprocess.CompletedProcess(
            [], 0, b'{"status":"ready","adapter_luid":7,"video_encoder":"ffmpeg:h264_qsv",'
                   b'"adapter_name":"Intel(R) UHD Graphics"}', b"",
        )
        extra = ["--ffmpeg", "ffmpeg.exe", "--ffmpeg-encoder-args", '["-c:v","h264_qsv"]']
        encoder = {}
        with patch("app.renderer.native_gpu_stream.run_probe", side_effect=[nvenc_failure, ready]) as run,              patch("app.renderer.native_ffmpeg_encoder.ffmpeg_encoder_arguments", return_value=extra) as choose:
            self.assertEqual(probe_native_gpu(Path("worker.exe"), settings, cancel_event=Event(),
                                             ffmpeg="ffmpeg.exe", encoder=encoder), 7)
        self.assertEqual(run.call_args_list[0].args[0][-2:], ["--encoder", "nvenc"])
        self.assertEqual(run.call_args_list[1].args[0][-6:], [*extra, "--encoder", "ffmpeg"])
        self.assertEqual(choose.call_args.kwargs, {"width": 1280, "height": 720, "fps": 30})
        self.assertEqual(encoder["arguments"], (*extra, "--encoder", "ffmpeg"))
        self.assertEqual(encoder["name"], "ffmpeg:h264_qsv")
        # Without an FFmpeg executable the NVENC failure is reported unchanged.
        with patch("app.renderer.native_gpu_stream.run_probe", return_value=nvenc_failure):
            with self.assertRaisesRegex(NativeGpuPreflightError, "no NVENC"):
                probe_native_gpu(Path("worker.exe"), settings, cancel_event=Event())
        # Both failures are reported when the FFmpeg path cannot start either.
        failure = subprocess.CompletedProcess([], 1, b"", b"FFmpeg encoder failed")
        with patch("app.renderer.native_gpu_stream.run_probe", side_effect=[nvenc_failure, failure]),              patch("app.renderer.native_ffmpeg_encoder.ffmpeg_encoder_arguments", return_value=extra):
            with self.assertRaisesRegex(NativeGpuPreflightError, "(?s)no NVENC.*FFmpeg encoder failed"):
                probe_native_gpu(Path("worker.exe"), settings, cancel_event=Event(), ffmpeg="ffmpeg.exe")

    def test_ffmpeg_encoder_choice_prefers_hardware_and_falls_back_to_x264(self):
        from app.renderer import native_ffmpeg_encoder as choice
        choice._select.cache_clear()
        tried = []

        def works(_ffmpeg, arguments):
            tried.append(arguments[1])
            return arguments[1] in {"h264_mf", "libx264"}

        with patch.object(choice, "_works", side_effect=works):
            arguments = choice.ffmpeg_encoder_arguments("ffmpeg.exe", 0, width=1920, height=1080, fps=60)
        self.assertEqual(tried, ["h264_qsv", "h264_amf", "h264_mf"])
        self.assertEqual(arguments[:3], ["--ffmpeg", "ffmpeg.exe", "--ffmpeg-encoder-args"])
        selected = json.loads(arguments[3])
        self.assertEqual(selected[:2], ["-c:v", "h264_mf"])
        self.assertEqual(selected[selected.index("-b:v") + 1], str(1920 * 1080 * 60 * 15 // 100))
        self.assertIn("-bf", selected)
        choice._select.cache_clear()
        with patch.object(choice, "_works", return_value=False), self.assertRaises(RuntimeError):
            choice.ffmpeg_encoder_arguments("ffmpeg.exe")
        choice._select.cache_clear()
        settings = RenderSettings(video_codec="libx265", crf=22, preset="fast")
        with patch.object(choice, "_failure_detail", return_value=None) as check, \
             patch.object(choice, "_works") as works:
            arguments = choice.explicit_ffmpeg_arguments("ffmpeg.exe", settings)
        works.assert_not_called()
        selected = json.loads(arguments[3])
        self.assertEqual(selected[:4], ["-c:v", "libx265", "-crf", "22"])
        self.assertIn("-bf", selected)
        self.assertEqual(check.call_args.args[1][1], "libx265")
        with patch.object(choice, "_failure_detail", return_value="encoder missing"), \
             self.assertRaisesRegex(RuntimeError, "cannot be used"):
            choice.explicit_ffmpeg_arguments("ffmpeg.exe", settings)

    def test_explicit_encoder_is_not_replaced_when_it_cannot_start(self):
        settings = RenderSettings(video_codec="libx264", output_width=320, output_height=180, fps=30)
        with patch("app.renderer.native_gpu_stream.run_probe") as run, \
             patch("app.renderer.native_ffmpeg_encoder.explicit_ffmpeg_arguments",
                   side_effect=RuntimeError("The selected encoder 'libx264' cannot be used on this PC. missing")):
            with self.assertRaisesRegex(NativeGpuPreflightError, "libx264"):
                probe_native_gpu(Path("worker.exe"), settings, cancel_event=Event(),
                                 ffmpeg="ffmpeg.exe", selection="explicit")
        run.assert_not_called()

    def test_direct_nvenc_selection_does_not_fall_back(self):
        settings = RenderSettings(video_codec="h264_nvenc")
        failure = subprocess.CompletedProcess([], 1, b"", b"NVENC session unavailable")
        with patch("app.renderer.native_gpu_stream.run_probe", return_value=failure) as run, \
             patch("app.renderer.native_ffmpeg_encoder.ffmpeg_encoder_arguments") as fallback:
            with self.assertRaisesRegex(NativeGpuPreflightError, "selected encoder 'h264_nvenc'"):
                probe_native_gpu(Path("worker.exe"), settings, cancel_event=Event(),
                                 ffmpeg="ffmpeg.exe", selection="nvenc")
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0][-2:], ["--encoder", "nvenc"])
        fallback.assert_not_called()

    def test_explicit_encoder_uses_only_that_ffmpeg_pipe(self):
        settings = RenderSettings(video_codec="hevc_nvenc", crf=20, preset="fast")
        ready = subprocess.CompletedProcess(
            [], 0, b'{"status":"ready","adapter_luid":9,"video_encoder":"ffmpeg:hevc_nvenc"}', b"",
        )
        extra = ["--ffmpeg", "ffmpeg.exe", "--ffmpeg-encoder-args", '["-c:v","hevc_nvenc"]']
        encoder = {}
        with patch("app.renderer.native_gpu_stream.run_probe", return_value=ready) as run, \
             patch("app.renderer.native_ffmpeg_encoder.explicit_ffmpeg_arguments", return_value=extra) as choose:
            self.assertEqual(probe_native_gpu(
                Path("worker.exe"), settings, cancel_event=Event(),
                ffmpeg="ffmpeg.exe", encoder=encoder, selection="explicit",
            ), 9)
        choose.assert_called_once()
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0][-2:], ["--encoder", "ffmpeg"])
        self.assertNotIn("--encoder", run.call_args.args[0][:-2])
        self.assertEqual(encoder["arguments"], (*extra, "--encoder", "ffmpeg"))
        self.assertEqual(encoder["name"], "ffmpeg:hevc_nvenc")

    def test_probe_timeout_fails_and_cancellation_stays_cancellation(self):
        for cause, error in (
            (subprocess.TimeoutExpired(["worker.exe"], 10), NativeGpuPreflightError),
            (CancelledError(), RenderCancelledError),
        ):
            with self.subTest(cause=type(cause).__name__), \
                 patch("app.renderer.native_gpu_stream.run_probe", side_effect=cause):
                with self.assertRaises(error):
                    probe_native_gpu(Path("worker.exe"), RenderSettings(), cancel_event=Event())

    def test_radial_capability_is_optional_on_older_workers(self):
        for schemas, expected in (([1, 2, 3], False), ([1, 2, 3, 4, 5, 6], True)):
            report = {"status": "ready", "adapter_luid": 42, "canvas_packet_schemas": schemas}
            capabilities = {}
            completed = subprocess.CompletedProcess([], 0, json.dumps(report).encode(), b"")
            with patch("app.renderer.native_gpu_stream.run_probe", return_value=completed):
                self.assertEqual(probe_native_gpu(Path("worker.exe"), RenderSettings(), cancel_event=Event(),
                                                 capabilities=capabilities, query_radial=True), 42)
            self.assertEqual(capabilities["gpu_radial"], expected)


MOCK_NATIVE_SOURCE = '''
import io
import json
import mmap
import struct
import os
import hashlib
import zlib
from pathlib import Path
import sys
try:
    from lz4 import block as lz4_block
except ImportError:
    lz4_block = None

flags = dict(zip(sys.argv[1::2], sys.argv[2::2]))
count = int(flags["--expected-frames"])
output = Path(flags["--video-output"])
report = Path(flags["--output"])
mapping_name = flags.get("--shared-packet-map")
slots = int(flags.get("--shared-packet-slots", "1"))
capacity = int(flags.get("--shared-packet-capacity", str(32 * 1024 * 1024)))
# Several slots rotate by frame index as <name>.0, <name>.1, ...
mappings = ([mmap.mmap(-1, capacity, tagname=mapping_name if slots == 1 else f"{mapping_name}.{slot}")
             for slot in range(slots)] if mapping_name else [])
mapping = mappings[0] if mappings else None
input_stream = sys.stdin.buffer
def exact(n):
    result = bytearray()
    while len(result) < n:
        part = input_stream.read(min(n-len(result), 997))
        assert part, "truncated"
        result.extend(part)
    return result
mode = flags["--input-format"]
assert mode in ("binary-v1", "binary-v2", "binary-v3")
expected_version = {"binary-v1": 1, "binary-v2": 2, "binary-v3": 3}[mode]
previous = {}
for index in range(count):
    if mapping is not None:
        input_stream = sys.stdin.buffer
        length, = struct.unpack("<I", exact(4))
        if length:
            input_stream = io.BytesIO(mappings[index % len(mappings)][:length])
    magic, version, pts, metadata, payload = struct.unpack("<4sIQIQ", exact(28))
    assert (magic, version, pts) == (b"MMSB", expected_version, index)
    data = json.loads(exact(metadata))
    flags = data.get("reuse_previous_frame", [False] * len(data["layers"]))
    assert len(flags) == len(data["layers"])
    assert all(type(flag) is bool for flag in flags)
    if version >= 2:
        assert "reuse_previous_frame" in data
    new = {}
    total = 0
    for layer, reuse in zip(data["layers"], flags):
        key = layer["stream_key"]
        dims = (layer.get("width", data["width"]), layer.get("height", data["height"]))
        if reuse:
            assert key in previous, ("missing previous", key)
            assert previous[key][0] == dims
            if version == 3:
                assert layer["compression"] == "previous"
                assert layer["wire_bytes"] == 0
            pixels = previous[key][1]
        else:
            encoded_length = layer["wire_bytes"] if version == 3 else layer["bytes"]
            encoded = exact(encoded_length)
            if version == 3:
                if layer["compression"] == "lz4":
                    assert lz4_block is not None
                    pixels = lz4_block.decompress(
                        encoded, uncompressed_size=layer["bytes"]
                    )
                else:
                    assert layer["compression"] == "raw"
                    assert encoded_length == layer["bytes"]
                    pixels = encoded
            else:
                pixels = encoded
            total += len(encoded)
        assert len(pixels) == layer["bytes"]
        if data.get("digest_mode") == "crc32q":
            v = memoryview(pixels)
            n = len(v)
            q1, q2 = n >> 2, n >> 1
            q3 = q2 + q1
            digest = "".join(f"{zlib.crc32(p) & 0xFFFFFFFF:08x}" for p in (v[:q1], v[q1:q2], v[q2:q3], v[q3:]))
            assert digest == layer["crc32q"], (key, index)
        else:
            assert hashlib.sha256(pixels).hexdigest() == layer["sha256"], (key, index)
        new[key] = (dims, pixels)
    assert total == payload
    previous = new
    if input_stream is not sys.stdin.buffer:
        assert not input_stream.read(1)
    print(f"MMS_FRAME_ACCEPTED {index}", flush=True)
assert not sys.stdin.buffer.read(1)
assert index+1 == count, (index, count)
output.write_bytes(b"MOCK: NOT NVENC VIDEO")
payload = {
    "status": "measured",
    "production_export_scope": "production_complete_playlist",
    "frames_encoded": count,
}
report.write_text(json.dumps(payload), encoding="utf8")
'''


def generated_frames(count: int, width=64, height=64):
    pixels = bytes((20, 60, 120, 255)) * (width * height)
    for _ in range(count):
        yield NativeCanvasFrame(width, height, (
            NativeCanvasBgraLayer("base", width, height, pixels),
        ))


class NativeGpuStreamTransportTests(unittest.TestCase):
    def tearDown(self):
        self.assertEqual([thread.name for thread in active_threads()
                          if thread.name.startswith("mms-native-gpu-")], [])

    def _run_mock(self, *, count=135, provided=None, cancel=None, worker_source=MOCK_NATIVE_SOURCE,
                  timeout=90, optimizations=None, width=64, height=64,
                  progress_callback=None, encoder_flush_callback=None):
        if os.name != "nt":
            self.skipTest("The native export transport is Windows-only")
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            mock_worker = root / "worker.py"
            mock_worker.write_text(worker_source, encoding="utf8")
            # Replace ONLY executable startup with a Python test double.
            # The real frame-spooling/ACK/cleanup code executes unmodified.
            original_popen = subprocess.Popen

            def launch(arguments, **kwargs):
                return original_popen(
                    [sys.executable, "-u", str(mock_worker), *arguments[1:]],
                    **kwargs,
                )

            with patch("app.renderer.native_gpu_stream.subprocess.Popen", side_effect=launch):
                result = stream_native_canvas_h264(
                    generated_frames(count, width, height) if provided is None else provided,
                    executable=Path(sys.executable),
                    video_path=root / "video.h264",
                    report_path=root / "report.json",
                    width=width, height=height, fps=30,
                    duration_seconds=count / 30,
                    expected_frames=count, cancel_event=cancel,
                    acknowledgement_timeout=timeout,
                    optimizations=optimizations,
                    progress_callback=progress_callback,
                    encoder_flush_callback=encoder_flush_callback,
                )
                persisted = json.loads((root / "report.json").read_text())
                self.assertEqual(persisted["frame_transport_bytes"], result["frame_transport_bytes"])
                self.assertEqual(persisted["frame_layer_transport"], result["frame_layer_transport"])
                self.assertEqual(persisted["frame_sha256_layer_cost"], result["frame_sha256_layer_cost"])
                costs = result["frame_sha256_layer_cost"]
                self.assertTrue(costs)
                self.assertEqual(sum(entry["hashed_bytes"] for entry in costs.values()),
                                 result["frame_sha256_bytes"])
                self.assertEqual(sum(entry["identity_reused_bytes"] + entry["equality_reused_bytes"]
                                     for entry in costs.values()), result["frame_sha256_reused_bytes"])
                self.assertEqual(
                    sum(entry["wire_bytes"] for entry in result["frame_layer_transport"].values()),
                    result["frame_wire_payload_bytes"],
                )
                return result

    def test_partial_native_startup_failure_reaps_child_and_closes_pipes(self):
        if os.name != "nt":
            self.skipTest("The native export transport is Windows-only")
        for failure in ("mms-native-gpu-output", "mms-native-gpu-errors", "executor"):
            with self.subTest(failure=failure), TemporaryDirectory() as tmp:
                root = Path(tmp)
                children = []
                readers = []
                original_popen = subprocess.Popen

                def launch(arguments, **kwargs):
                    child = original_popen(
                        [sys.executable, "-c", "import time; time.sleep(30)"], **kwargs,
                    )
                    children.append(child)
                    return child

                def make_reader(*args, **kwargs):
                    reader = Thread(*args, **kwargs)
                    readers.append(reader)
                    if reader.name == failure:
                        def fail_start():
                            raise RuntimeError("injected startup failure")
                        reader.start = fail_start
                    return reader

                def make_executor(*args, **kwargs):
                    if failure == "executor":
                        raise RuntimeError("injected startup failure")
                    return ThreadPoolExecutor(*args, **kwargs)

                with (patch("app.renderer.native_gpu_stream.subprocess.Popen", side_effect=launch),
                      patch("app.renderer.native_gpu_stream.Thread", side_effect=make_reader),
                      patch("app.renderer.native_gpu_stream.ThreadPoolExecutor", side_effect=make_executor)):
                    with self.assertRaisesRegex(RuntimeError, "injected startup failure"):
                        stream_native_canvas_h264(
                            generated_frames(1, 64, 64), executable=Path(sys.executable),
                            video_path=root / "video.h264", report_path=root / "report.json",
                            width=64, height=64, fps=30, duration_seconds=1 / 30,
                            expected_frames=1, optimizations=NativeGpuOptimizations(),
                        )
                self.assertEqual(len(children), 1)
                child = children[0]
                self.assertIsNotNone(child.poll())
                self.assertTrue(all(pipe.closed for pipe in (child.stdin, child.stdout, child.stderr)))
                self.assertTrue(all(not reader.is_alive() for reader in readers))
                self.assertFalse((root / "video.h264").exists())
                self.assertFalse((root / "report.json").exists())

    def test_large_stdout_report_does_not_block_worker_exit_after_last_ack(self):
        worker = MOCK_NATIVE_SOURCE + '\nprint(json.dumps(dict(payload, diagnostics="x"*262144), indent=2))\n'
        profiles = {
            "serial": NativeGpuOptimizations(),
            "pipeline": NativeGpuOptimizations(pipelined=True),
            "shared_early_ack": NativeGpuOptimizations(
                pipelined=True, reuse_layers=True, shared_packet_transport=True,
                early_packet_ack=True,
            ),
        }
        for name, profile in profiles.items():
            for count in (1, 6):
                with self.subTest(profile=name, count=count):
                    accepted, flushed = [], []
                    flag = Event()
                    watchdog = Timer(30, flag.set)
                    try:
                        def flush():
                            flushed.append(list(accepted))
                            watchdog.start()

                        result = self._run_mock(
                            count=count, worker_source=worker, cancel=flag,
                            optimizations=profile, timeout=30,
                            progress_callback=lambda done, total: accepted.append(done),
                            encoder_flush_callback=flush,
                        )
                    finally:
                        watchdog.cancel()
                        if watchdog.ident is not None:
                            watchdog.join()
                    self.assertFalse(flag.is_set(), "Worker blocked while draining final stdout")
                    self.assertEqual(result["frames_encoded"], count)
                    self.assertEqual(accepted, list(range(1, count+1)))
                    self.assertEqual(flushed, [accepted])
                    self.assertEqual(result["frame_pipeline_enabled"], profile.pipelined)
                    if profile.shared_packet_transport:
                        self.assertTrue(result["frame_shared_packet_enabled"])

    def test_large_final_stdout_does_not_override_invalid_file_report(self):
        # A valid-looking stdout report must never replace the authoritative
        # report file or turn an unsuccessful worker exit into success.
        diagnostic = '\nprint(json.dumps(dict(payload, diagnostics="x"*262144), indent=2))\n'
        cases = (
            ('report.write_text("{broken", encoding="utf8")', "unreadable final report"),
            ('report.write_text(json.dumps(dict(payload, frames_encoded=count-1)), encoding="utf8")',
             "did not complete the entire timeline"),
            ('report.unlink()', "without both final outputs"),
            ('sys.stderr.write("final encoder failed\\n"); raise SystemExit(7)', "final encoder failed"),
        )
        for tail, message in cases:
            with self.subTest(tail=tail):
                flag = Event()
                watchdog = Timer(30, flag.set)
                accepted = []
                with patch("app.renderer.native_gpu_stream._publish_enriched_report") as publish:
                    try:
                        with self.assertRaisesRegex(RenderError, message):
                            self._run_mock(
                                count=3, worker_source=MOCK_NATIVE_SOURCE+diagnostic+tail+"\n",
                                cancel=flag, timeout=30,
                                optimizations=NativeGpuOptimizations(pipelined=True),
                                progress_callback=lambda done, total: accepted.append(done),
                                encoder_flush_callback=watchdog.start,
                            )
                    finally:
                        watchdog.cancel()
                        if watchdog.ident is not None:
                            watchdog.join()
                    self.assertFalse(flag.is_set(), "Worker blocked while draining final stdout")
                    self.assertEqual(accepted, [1, 2, 3])
                    publish.assert_not_called()

    def test_named_mapping_keeps_frame_order_reuse_and_worker_acknowledgements(self):
        result = self._run_mock(count=8, optimizations=NativeGpuOptimizations(
            pipelined=True, reuse_layers=True, shared_packet_transport=True,
        ))
        self.assertEqual(result["frame_shared_packet_frames"], 8)
        self.assertEqual(result["frame_shared_packet_fallback_frames"], 0)
        self.assertEqual(result["frame_shared_packet_bytes"], result["frame_transport_bytes"])
        self.assertEqual(result["frame_reused_planes"], 7)

    def test_mapping_allocation_failure_uses_existing_pipe(self):
        with patch("app.renderer.native_gpu_stream.mmap.mmap", side_effect=OSError("test allocation failure")):
            result = self._run_mock(count=4, optimizations=NativeGpuOptimizations.for_profile("automatic"))
        self.assertFalse(result["frame_shared_packet_enabled"])
        self.assertEqual(result["frame_reused_planes"], 3)

    def test_fractional_duration_roundtrips_across_native_process_boundary(self):
        # Rounding this duration to 12 significant digits loses one CFR frame.
        duration = 10.000000000009
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch("app.renderer.native_gpu_stream.subprocess.Popen", side_effect=OSError("startup probe")) as launch:
                with self.assertRaises(RenderError):
                    stream_native_canvas_h264([], executable=Path(sys.executable),
                        video_path=root / "video.h264", report_path=root / "report.json",
                        width=64, height=64, fps=120, duration_seconds=duration, expected_frames=1201,
                        native_nvenc_preset="p1", native_nvenc_cq=24, adapter_luid=42)
            args = launch.call_args.args[0]
            self.assertEqual(float(args[args.index("--duration-seconds") + 1]), duration)
            self.assertEqual(args[args.index("--nvenc-preset") + 1], "p1")
            self.assertEqual(args[args.index("--nvenc-cq") + 1], "24")
            self.assertEqual(args[args.index("--adapter-luid") + 1], "42")

    def test_streams_over_120_frames_with_one_staged_frame_per_ack(self):
        result = self._run_mock(count=135)
        self.assertEqual(result["frames_encoded"], 135)
        self.assertEqual(result["frame_transport"], "binary-v1")
        self.assertEqual(result["bgra_disk_bytes"], 0)
        self.assertGreater(result["frame_transport_bytes"], 135*64*64*4)
        self.assertEqual(result["timing_scope"],
                         "serial_qt_frame_production_pipe_write_and_native_ack")
        self.assertFalse(result["frame_pipeline_enabled"])
        self.assertEqual(result["max_outstanding_frame_packets"], 1)
        self.assertGreaterEqual(result["frame_production_seconds"], 0)
        self.assertGreaterEqual(result["frame_production_max_seconds"], 0)
        self.assertGreater(result["frame_pipe_write_seconds"], 0)
        self.assertGreaterEqual(result["frame_ack_wait_seconds"], 0)
        self.assertGreater(result["native_stream_elapsed_seconds"], 0)
        self.assertGreater(result["native_stream_wall_fps"], 0)
        # The pipe+ACK timings retain the old frame_transport_seconds counter.
        self.assertLessEqual(
            result["frame_pipe_write_seconds"] + result["frame_ack_wait_seconds"],
            result["frame_transport_seconds"] + 0.01,
        )

    def test_deliberately_slow_frame_producer_is_visible_in_native_timings(self):
        if os.name != "nt":
            self.skipTest("The native export transport is Windows-only")
        from time import sleep
        def slowly_generated():
            for frame in generated_frames(6):
                sleep(0.025)
                yield frame
        result = self._run_mock(count=6, provided=slowly_generated())
        self.assertGreaterEqual(result["frame_production_seconds"], 0.12)
        self.assertGreater(result["frame_production_max_seconds"], 0.02)
        self.assertGreater(
            result["native_stream_elapsed_seconds"],
            result["frame_production_seconds"],
        )

    def test_explicit_profile_bypasses_process_global_cli_experiment_flags(self):
        safe = NativeGpuOptimizations.for_profile("standard")
        fast = NativeGpuOptimizations.for_profile("accelerated")
        with patch.dict(os.environ, {
            "PLAYLIST_CANVAS_NATIVE_LAYER_REUSE": "1",
            "PLAYLIST_CANVAS_NATIVE_PIPELINED": "1",
        }):
            original = self._run_mock(count=6, optimizations=safe)
        self.assertEqual(original["frame_transport"], "binary-v1")
        self.assertFalse(original["frame_pipeline_enabled"])
        self.assertFalse(original["frame_reuse_enabled"])
        with patch.dict(os.environ, {
            "PLAYLIST_CANVAS_NATIVE_LAYER_REUSE": "0",
            "PLAYLIST_CANVAS_NATIVE_PIPELINED": "0",
        }):
            accelerated = self._run_mock(count=6, optimizations=fast)
        self.assertEqual(accelerated["frame_transport"],
                         "binary-v3" if supports_lz4_transport() else "binary-v2")
        self.assertTrue(accelerated["frame_pipeline_enabled"])
        self.assertTrue(accelerated["frame_reuse_enabled"])
        self.assertEqual(accelerated["frame_reused_planes"], 5)
        self.assertEqual(accelerated["native_optimization_profile"], "accelerated")

    def test_experimental_video_blur_cache_flag_is_explicit_and_per_export(self):
        for name in ("standard", "accelerated", "cpu_parallel", "automatic"):
            self.assertFalse(NativeGpuOptimizations.for_profile(name).experimental_video_blur_cache)

        marker = 'count = int(flags["--expected-frames"])'
        for enabled in (False, True, False):
            expected = "1" if enabled else None
            worker = MOCK_NATIVE_SOURCE.replace(
                marker,
                'assert flags.get("--experimental-video-blur-cache") == '
                + repr(expected) + '\n' + marker,
                1,
            )
            with self.subTest(enabled=enabled):
                result = self._run_mock(count=2, worker_source=worker,
                    optimizations=NativeGpuOptimizations(experimental_video_blur_cache=enabled))
                self.assertEqual(result["frames_encoded"], 2)

    def test_automatic_profile_keeps_bounded_pipeline_and_adaptive_wire(self):
        automatic = NativeGpuOptimizations.for_profile("automatic")
        self.assertTrue(automatic.adaptive_bgra)
        self.assertTrue(automatic.parallel_bgra)
        self.assertTrue(automatic.shared_packet_transport)
        self.assertTrue(automatic.parallel_packet_validation)
        self.assertEqual(automatic, NativeGpuOptimizations.for_profile("automatic"))
        self.assertFalse(NativeGpuOptimizations.for_profile("accelerated").adaptive_bgra)
        with patch.dict(os.environ, {
            "PLAYLIST_CANVAS_NATIVE_LAYER_REUSE": "0",
            "PLAYLIST_CANVAS_NATIVE_PIPELINED": "0",
        }):
            report = self._run_mock(count=6, optimizations=automatic)
        self.assertEqual(report["native_optimization_profile"], "automatic")
        self.assertEqual(report["frame_transport"],
                         "binary-v3" if supports_lz4_transport() else "binary-v2")
        self.assertTrue(report["frame_pipeline_enabled"])
        self.assertEqual(report["max_outstanding_frame_packets"], 2)
        self.assertEqual(report["frame_reused_planes"], 5)
        self.assertEqual(report["frames_encoded"], 6)

    def test_large_automatic_frame_uses_v3_compression_end_to_end(self):
        if not supports_lz4_transport():
            self.skipTest("lz4 not available in this Python environment")
        report = self._run_mock(
            count=4, width=320, height=180,
            optimizations=NativeGpuOptimizations.for_profile("automatic"),
        )
        self.assertEqual(report["frame_transport"], "binary-v3")
        self.assertEqual(report["frames_encoded"], 4)
        self.assertEqual(report["frame_reused_planes"], 3)
        self.assertGreaterEqual(report["frame_lz4_planes"], 1)
        self.assertGreater(report["frame_wire_saved_bytes"], 0)
        self.assertLess(
            report["frame_wire_payload_bytes"], report["frame_raw_source_bytes"],
        )
        self.assertEqual(
            list(report["frame_lz4_layer_cost"]), ["base"],
        )
        cost = report["frame_lz4_layer_cost"]["base"]
        self.assertEqual(cost["attempted_planes"], 1)
        self.assertEqual(cost["compressed_planes"], 1)
        self.assertGreater(cost["saved_bytes"], 0)
        self.assertGreaterEqual(cost["task_elapsed_seconds"], 0)

    def test_opt_in_reuses_identical_layers_with_real_native_write_and_ack(self):
        # The mock validates every recovered byte and SHA at each PTS;
        # no frame is omitted, including the zero-payload ones.
        with patch.dict(os.environ, {
            "PLAYLIST_CANVAS_NATIVE_LAYER_REUSE": "1",
            "PLAYLIST_CANVAS_NATIVE_PIPELINED": "1",
        }):
            result = self._run_mock(count=135)
        self.assertEqual(result["frame_transport"],
                         "binary-v3" if supports_lz4_transport() else "binary-v2")
        self.assertTrue(result["frame_reuse_enabled"])
        self.assertEqual(result["frame_reused_planes"], 134)
        self.assertEqual(result["frame_reused_bytes"], 134 * 64 * 64 * 4)
        self.assertEqual(result["frames_encoded"], 135)
        self.assertLess(result["frame_transport_bytes"], 135 * 64 * 64 * 4)
        self.assertEqual(result["max_outstanding_frame_packets"], 2)
        self.assertFalse(any(
            thread.name.startswith("mms-native-gpu-") for thread in active_threads()
        ))

    def test_v2_dirty_layer_and_reuse_does_not_freeze_animated_opacity(self):
        from app.renderer.native_frame_transport import FrameReuseState, frame_chunks
        from app.preview.native_canvas_layer_packets import NativeCanvasFrame, NativeCanvasBgraLayer

        state = FrameReuseState()
        bgra = bytes((20, 40, 60, 255)) * (64 * 64)
        overlay = bytes((20, 40, 60, 200)) * (10 * 10)
        wire = []
        for index, opacity in enumerate((1.0, 0.7, 0.2)):
            frame = NativeCanvasFrame(64, 64, (
                NativeCanvasBgraLayer("base", 64, 64, bgra),
                NativeCanvasBgraLayer(
                    "layer:0", 10, 10, overlay, opacity,
                    (1, 0, 0, 1, -2, -3), (2, 3, 12, 13),
                ),
            ), 2)
            parts = list(frame_chunks(frame, index, reuse_state=state))
            wire.append(parts)
        self.assertEqual(state.reused_planes, 4)
        self.assertEqual(state.saved_bytes, 2 * (64*64*4 + 10*10*4))
        self.assertNotEqual(wire[0][1], wire[1][1])
        self.assertIn(b'"opacity":0.7', wire[1][1])
        self.assertIn(b'"opacity":0.2', wire[2][1])
        self.assertEqual(len(wire[1]), 2)

    def test_v2_wrong_ack_and_cancel_abort_without_reuse_leaks(self):
        with patch.dict(os.environ, {
            "PLAYLIST_CANVAS_NATIVE_LAYER_REUSE": "1",
            "PLAYLIST_CANVAS_NATIVE_PIPELINED": "1",
        }):
            with self.assertRaises(RenderError):
                self._run_mock(count=6,
                    worker_source='print("MMS_FRAME_ACCEPTED 999", flush=True)')
            flag = Event()
            timer = Timer(0.2, flag.set)
            timer.start()
            try:
                with self.assertRaises(RenderCancelledError):
                    self._run_mock(count=6, cancel=flag,
                        worker_source='import time; time.sleep(30)')
            finally:
                timer.cancel()

    def test_cpu_parallel_deferred_packets_overlap_production_and_preserve_ack_order(self):
        if os.name != "nt":
            self.skipTest("Native GPU transport requires Windows")
        # BGRA conversion for frame 0 completes only after producer advances
        # to frame 1; strict frame ACK order and packet SHA must still hold.
        first = Future()
        pixels = bytes((20, 60, 120, 255)) * (64 * 64)
        produced = []

        def frames():
            for index in range(6):
                if index == 1:
                    first.set_result(pixels)
                future = first if index == 0 else Future()
                if index != 0:
                    future.set_result(pixels)
                produced.append(index)
                yield DeferredNativeCanvasFrame(
                    64, 64, (DeferredNativeCanvasLayer("base", 64, 64, future),),
                )

        result = self._run_mock(
            count=6, provided=frames(),
            optimizations=NativeGpuOptimizations.for_profile("cpu_parallel"),
        )
        self.assertEqual(produced, list(range(6)))
        self.assertEqual(result["frames_encoded"], 6)
        self.assertEqual(result["frame_transport"],
                         "binary-v3" if supports_lz4_transport() else "binary-v2")
        self.assertEqual(result["native_optimization_profile"], "cpu_parallel")
        self.assertEqual(result["cpu_parallel_bgra_frames"], 6)
        self.assertEqual(result["frame_reused_planes"], 5)
        self.assertTrue(result["frame_pipeline_enabled"])
        self.assertEqual(result["max_outstanding_frame_packets"], 2)

    def test_cpu_conversion_future_error_aborts_native_without_publishing_output(self):
        if os.name != "nt":
            self.skipTest("Native GPU transport requires Windows")
        def frames():
            bad = Future()
            bad.set_exception(ValueError("invalid QImage conversion"))
            yield DeferredNativeCanvasFrame(
                64, 64, (DeferredNativeCanvasLayer("base", 64, 64, bad),),
            )
            yield from generated_frames(3)
        with self.assertRaises(RenderError):
            self._run_mock(
                count=4, provided=frames(),
                optimizations=NativeGpuOptimizations.for_profile("cpu_parallel"),
            )

    def test_opt_in_one_frame_lookahead_preserves_order_and_caller_thread(self):
        if os.name != "nt":
            self.skipTest("The native export transport is Windows-only")
        from threading import get_ident
        from app.renderer import native_gpu_stream
        main_thread = get_ident()
        acked = Event()
        painted_threads = []
        observed_overlap = []
        original_ack = native_gpu_stream._frame_acknowledgement

        def marked_ack(*args, **kwargs):
            original_ack(*args, **kwargs)
            acked.set()

        def on_owner_thread():
            for frame in generated_frames(6):
                painted_threads.append(get_ident())
                if len(painted_threads) == 2:
                    observed_overlap.append(not acked.is_set())
                yield frame

        # The controlled worker delays the first ACK so that a speculative
        # second Qt frame must be produced while the previous GPU IO waits.
        slow_worker = MOCK_NATIVE_SOURCE.replace(
            '    print(f"MMS_FRAME_ACCEPTED {index}", flush=True)',
            '    import time; time.sleep(0.15)' + chr(10)
            + '    print(f"MMS_FRAME_ACCEPTED {index}", flush=True)',
        )
        with (patch.dict(os.environ, {"PLAYLIST_CANVAS_NATIVE_PIPELINED": "1"}),
              patch.object(native_gpu_stream, "_frame_acknowledgement", side_effect=marked_ack)):
            result = self._run_mock(
                count=6, provided=on_owner_thread(), worker_source=slow_worker,
            )
        self.assertEqual(result["frames_encoded"], 6)
        self.assertTrue(result["frame_pipeline_enabled"])
        self.assertEqual(result["max_outstanding_frame_packets"], 2)
        self.assertEqual(result["timing_scope"],
                         "one_frame_qt_production_overlaps_native_write_and_ack")
        self.assertEqual(painted_threads, [main_thread] * 6)
        self.assertEqual(observed_overlap, [True])
        self.assertGreater(result["frame_pipe_write_seconds"], 0)
        self.assertGreater(result["frame_ack_wait_seconds"], 0)

    def test_opt_in_pipeline_short_and_extra_sources_fail_closed(self):
        with patch.dict(os.environ, {"PLAYLIST_CANVAS_NATIVE_PIPELINED": "1"}):
            with self.assertRaisesRegex(RenderError, "stopped at"):
                self._run_mock(count=6, provided=generated_frames(3))
            with self.assertRaisesRegex(RenderError, "more frames"):
                self._run_mock(count=6, provided=generated_frames(7))

    def test_opt_in_pipeline_bad_ack_and_cancellation_clean_up(self):
        with patch.dict(os.environ, {"PLAYLIST_CANVAS_NATIVE_PIPELINED": "1"}):
            closed = []

            def frames():
                try:
                    yield from generated_frames(6)
                finally:
                    closed.append(True)

            with self.assertRaises(RenderError):
                self._run_mock(
                    count=6, provided=frames(),
                    worker_source='print("MMS_FRAME_ACCEPTED 999", flush=True)',
                )
            self.assertEqual(closed, [True])
            flag = Event()
            timer = Timer(0.2, flag.set)
            timer.start()
            try:
                with self.assertRaises(RenderCancelledError):
                    self._run_mock(
                        count=6, cancel=flag,
                        worker_source='import time; time.sleep(30)',
                    )
            finally:
                timer.cancel()

    def test_short_canvas_generator_fails_without_success_report(self):
        with self.assertRaisesRegex(RenderError, "stopped at"):
            self._run_mock(count=6, provided=generated_frames(3))

    def test_extra_canvas_generator_fails_closed(self):
        with self.assertRaisesRegex(RenderError, "more frames"):
            self._run_mock(count=6, provided=generated_frames(7))

    def test_bad_ack_eof_and_encoder_crash_close_iterator(self):
        for source in (
            'print("MMS_FRAME_ACCEPTED 9", flush=True)',
            'import sys; sys.stdout.close()',
            'raise SystemExit(7)',
        ):
            closed = []
            def frames():
                try:
                    yield from generated_frames(6)
                finally:
                    closed.append(True)
            with self.subTest(source=source), self.assertRaises(RenderError):
                self._run_mock(count=6, provided=frames(), worker_source=source)
            self.assertEqual(closed, [True])

    def test_ack_timeout_closes_iterator(self):
        closed = []
        def frames():
            try:
                yield from generated_frames(6)
            finally:
                closed.append(True)
        with self.assertRaisesRegex(RenderError, "Timed out"):
            self._run_mock(count=6, provided=frames(), timeout=0.2,
                           worker_source='import time; time.sleep(30)')
        self.assertEqual(closed, [True])

    def test_final_progress_cancel_does_not_begin_encoder_flush(self):
        for pipelined in (False, True):
            with self.subTest(pipelined=pipelined):
                flag = Event()
                flush = MagicMock()
                accepted = []

                def progress(done, total):
                    accepted.append(done)
                    if done == total:
                        flag.set()

                with patch("app.renderer.native_gpu_stream._publish_enriched_report") as publish:
                    with self.assertRaises(RenderCancelledError):
                        self._run_mock(count=3, cancel=flag,
                                       optimizations=NativeGpuOptimizations(pipelined=pipelined),
                                       progress_callback=progress, encoder_flush_callback=flush)
                self.assertEqual(accepted, [1, 2, 3])
                flush.assert_not_called()
                publish.assert_not_called()

    def test_encoder_flush_callback_cancel_does_not_advance_producer(self):
        flag = Event()
        exhausted = []

        def frames():
            yield from generated_frames(2)
            exhausted.append(True)

        with patch("app.renderer.native_gpu_stream._publish_enriched_report") as publish:
            with self.assertRaises(RenderCancelledError):
                self._run_mock(count=2, provided=frames(), cancel=flag,
                               encoder_flush_callback=flag.set)
        self.assertEqual(exhausted, [])
        publish.assert_not_called()

    def test_producer_exhaustion_cancel_does_not_publish_report(self):
        flag = Event()

        def frames():
            yield from generated_frames(2)
            flag.set()

        with patch("app.renderer.native_gpu_stream._publish_enriched_report") as publish:
            with self.assertRaises(RenderCancelledError):
                self._run_mock(count=2, provided=frames(), cancel=flag)
        self.assertTrue(flag.is_set())
        publish.assert_not_called()

    def test_cancel_during_enriched_report_write_is_not_success(self):
        flag = Event()

        def publish_then_cancel(*args):
            _publish_enriched_report(*args)
            flag.set()

        with patch("app.renderer.native_gpu_stream._publish_enriched_report",
                   side_effect=publish_then_cancel) as publish:
            with self.assertRaises(RenderCancelledError):
                self._run_mock(count=2, cancel=flag)
        publish.assert_called_once()

    def test_cancel_while_waiting_for_ack(self):
        flag = Event()
        timer = Timer(0.2, flag.set)
        timer.start()
        try:
            with self.assertRaises(RenderCancelledError):
                self._run_mock(count=6, cancel=flag,
                               worker_source='import time; time.sleep(30)')
        finally:
            timer.cancel()

    def test_cancel_when_worker_never_reads_large_frame(self):
        flag = Event()
        timer = Timer(0.2, flag.set)
        timer.start()
        try:
            with self.assertRaises(RenderCancelledError):
                self._run_mock(count=6, cancel=flag,
                    provided=generated_frames(6, 64, 64),
                    worker_source='import time; time.sleep(30)')
        finally:
            timer.cancel()

    def test_large_stderr_is_drained_without_a_disk_log(self):
        source = MOCK_NATIVE_SOURCE.replace('flags = dict',
                    'sys.stderr.write("x" * 200000)\nsys.stderr.flush()\nflags = dict')
        self.assertEqual(self._run_mock(count=6, worker_source=source)["frames_encoded"], 6)

    def test_late_staging_collision_is_not_deleted_on_worker_failure(self):
        if os.name != "nt":
            self.skipTest("The native export transport is Windows-only")
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            video = root / "video.h264"
            report = root / "report.json"
            partial = video.with_suffix(".h264.part")
            report_partial = report.with_suffix(".json.part")
            original_popen = subprocess.Popen

            def launch(arguments, **kwargs):
                # The preflight has passed; a competing owner now claims
                # both staging paths before the worker starts.
                partial.write_bytes(b"other video owner")
                report_partial.write_bytes(b"other report owner")
                return original_popen(
                    [sys.executable, "-u", "-c",
                     "import sys; sys.stdin.buffer.read(1); print('MMS_FRAME_ACCEPTED 9', flush=True)"],
                    **kwargs,
                )

            with patch("app.renderer.native_gpu_stream.subprocess.Popen", side_effect=launch):
                with self.assertRaises(RenderError):
                    stream_native_canvas_h264(
                        generated_frames(1), executable=Path(sys.executable),
                        video_path=video, report_path=report,
                        width=64, height=64, fps=30, duration_seconds=1/30,
                        expected_frames=1,
                    )
            self.assertEqual(partial.read_bytes(), b"other video owner")
            self.assertEqual(report_partial.read_bytes(), b"other report owner")
            self.assertFalse(video.exists())
            self.assertFalse(report.exists())

    def test_report_staging_collision_rejects_before_worker_launch(self):
        if os.name != "nt":
            self.skipTest("The native export transport is Windows-only")
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            partial = root / "report.json.part"
            partial.write_bytes(b"other owner")
            with patch("app.renderer.native_gpu_stream.subprocess.Popen") as launch:
                with self.assertRaisesRegex(RenderError, "refuses to replace"):
                    stream_native_canvas_h264(
                        generated_frames(1), executable=Path(sys.executable),
                        video_path=root / "video.h264", report_path=root / "report.json",
                        width=64, height=64, fps=30, duration_seconds=1/30,
                        expected_frames=1,
                    )
            launch.assert_not_called()
            self.assertEqual(partial.read_bytes(), b"other owner")

    def test_product_owns_and_cleans_abandoned_staging_on_failure_or_cancel(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            track = PlaylistTrack(str(root / "song.wav"), "Sine", duration_seconds=1.0)
            plan = compile_playlist([track])
            renderer = MagicMock(spec=FFmpegRenderer)
            renderer.executable = root / "ffmpeg.exe"
            for error_type in (RenderError, RenderCancelledError):
                with self.subTest(error_type=error_type):
                    owned = []

                    def fail(*args, **kwargs):
                        video = kwargs["video_path"]
                        report = kwargs["report_path"]
                        owned.append(video.parent)
                        video.with_suffix(".h264.part").write_bytes(b"abandoned video")
                        report.with_suffix(".json.part").write_bytes(b"abandoned report")
                        raise error_type("injected stream failure")

                    with patch("app.renderer.native_gpu_stream.stream_native_canvas_h264",
                               side_effect=fail), patch(
                        "app.renderer.native_gpu_stream.finalize_native_gpu_mp4"
                    ) as finalizer:
                        with self.assertRaises(error_type):
                            render_native_gpu_playlist(
                                renderer, generated_frames(30), executable=root / "native.exe",
                                tracks=[track], compiled_plan=plan,
                                prepared_audio_path=root / "prepared.m4a",
                                output_path=root / "result.mp4",
                                settings=RenderSettings(fps=30, output_width=64, output_height=64),
                            )
                    self.assertEqual(len(owned), 1)
                    self.assertFalse(owned[0].exists())
                    self.assertFalse((root / "result.mp4").exists())
                    finalizer.assert_not_called()

    def test_video_packet_cancel_and_worker_failure_release_owned_resources(self):
        if os.name != "nt":
            self.skipTest("The native export transport is Windows-only")
        original_popen = subprocess.Popen
        for pipelined in (False, True):
            for cancel_instead in (False, True):
                with self.subTest(pipelined=pipelined, cancel=cancel_instead), TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    media = root / "input.mp4"
                    media.write_bytes(b"mock video; not decoded by the test double")
                    output = root / "existing.mp4"
                    output.write_bytes(b"existing user output")
                    track = PlaylistTrack(str(root / "song.wav"), "Sine", duration_seconds=1)
                    plan = compile_playlist([track])
                    renderer = MagicMock(spec=FFmpegRenderer)
                    renderer.executable = root / "ffmpeg.exe"
                    cancel = Event()
                    workers, closed, staging, accepted = [], [], [], []
                    source = SimpleNamespace(assets=(SimpleNamespace(index=0, path=media),))
                    base = NativeCanvasBgraLayer("base", 64, 64, bytes(64 * 64 * 4))

                    def frames():
                        try:
                            for index in range(30):
                                video = NativeCanvasVideoLayer(
                                    "layer:0", 1, 1, b"", clip=(0, 0, 64, 64),
                                    asset=0, media_time=round(index * 10_000_000 / 30),
                                    blur_radius=4, mask_shape="circle",
                                )
                                yield NativeCanvasFrame(64, 64, (base, video), 5)
                        finally:
                            closed.append(True)

                    script = MOCK_NATIVE_SOURCE.replace(
                        '    print(f"MMS_FRAME_ACCEPTED {index}", flush=True)',
                        '    assert data["layers"][1]["kind"] == "video_source"\n'
                        '    assert data["layers"][1]["bytes"] == 0\n'
                        '    assert data["layers"][1]["asset"] == 0\n'
                        '    assert data["layers"][1]["blur_radius"] == 4\n'
                        '    if index == 0:\n'
                        '        output.with_name(output.name + ".part").write_bytes(b"owned video")\n'
                        '        report.with_suffix(".json.part").write_bytes(b"owned report")\n'
                        + ('    if index == 1:\n        raise SystemExit(7)\n' if not cancel_instead else '')
                        + '    print(f"MMS_FRAME_ACCEPTED {index}", flush=True)',
                    )
                    self.assertNotEqual(script, MOCK_NATIVE_SOURCE)
                    worker_path = root / "worker.py"
                    worker_path.write_text(script, encoding="utf-8")

                    def launch(arguments, **kwargs):
                        self.assertIn(str(media), arguments)
                        process = original_popen(
                            [sys.executable, "-u", str(worker_path), *arguments[1:]], **kwargs,
                        )
                        workers.append(process)
                        return process

                    def progress(done, total):
                        accepted.append(done)
                        if cancel_instead and done == 1:
                            cancel.set()

                    expected_error = RenderCancelledError if cancel_instead else RenderError
                    with patch("app.renderer.native_gpu_stream.subprocess.Popen", side_effect=launch), patch(
                        "app.renderer.native_gpu_stream.finalize_native_gpu_mp4"
                    ) as finalizer:
                        with self.assertRaises(expected_error):
                            render_native_gpu_playlist(
                                renderer, frames(), executable=Path(sys.executable),
                                tracks=[track], compiled_plan=plan,
                                prepared_audio_path=root / "prepared.m4a", output_path=output,
                                settings=RenderSettings(fps=30, output_width=64, output_height=64),
                                cancel_event=cancel, progress_callback=progress,
                                storage_path_callback=lambda stage, directory: staging.append(directory),
                                optimizations=NativeGpuOptimizations(pipelined=pipelined, reuse_layers=True),
                                video_sources=(source,),
                            )
                        finalizer.assert_not_called()
                    self.assertEqual(accepted, [1])
                    self.assertEqual(closed, [True])
                    self.assertEqual(len(workers), 1)
                    self.assertIsNotNone(workers[0].poll())
                    self.assertTrue(all(pipe.closed for pipe in
                                        (workers[0].stdin, workers[0].stdout, workers[0].stderr)))
                    self.assertEqual(len(staging), 1)
                    self.assertFalse(staging[0].exists())
                    self.assertEqual(output.read_bytes(), b"existing user output")
                    self.assertEqual(media.read_bytes(), b"mock video; not decoded by the test double")

    def test_cancelled_request_fails_without_starting_native_process(self):
        flag = Event()
        flag.set()
        if os.name != "nt":
            self.skipTest("The native export transport is Windows-only")
        with self.assertRaises(RenderCancelledError):
            self._run_mock(count=6, cancel=flag)

    def test_product_pipeline_calls_production_mux_after_native_stream(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            track = PlaylistTrack(str(root / "song.wav"), "Sine", duration_seconds=1.0)
            plan = compile_playlist([track])
            renderer = MagicMock(spec=FFmpegRenderer)
            renderer.executable = root / "ffmpeg.exe"
            passed = generated_frames(30)
            mux_progress = MagicMock()
            with patch("app.renderer.native_gpu_stream.stream_native_canvas_h264") as stream, patch(
                "app.renderer.native_gpu_stream.finalize_native_gpu_mp4"
            ) as finalizer:
                finalizer.return_value = RenderResult(root / "result.mp4", 1)
                result = render_native_gpu_playlist(
                    renderer, passed, executable=root / "native.exe",
                    tracks=[track], compiled_plan=plan,
                    prepared_audio_path=root / "prepared.m4a",
                    output_path=root / "result.mp4",
                    mux_progress_callback=mux_progress,
                    settings=RenderSettings(
                        fps=30, video_codec="h264_nvenc",
                        output_width=64, output_height=64,
                        native_nvenc_preset="p5", native_nvenc_cq=17,
                    ),
                )
            self.assertEqual(result.output_path, root / "result.mp4")
            self.assertIs(result.native_report, stream.return_value)
            self.assertIs(stream.call_args.args[0], passed)
            self.assertEqual(stream.call_args.kwargs["expected_frames"], 30)
            job_id = stream.call_args.kwargs["staging_job_id"]
            self.assertRegex(job_id, r"^[0-9a-f]{32}$")
            self.assertEqual(finalizer.call_args.kwargs["staging_job_id"], job_id)
            self.assertEqual(stream.call_args.kwargs["native_nvenc_preset"], "p5")
            self.assertEqual(stream.call_args.kwargs["native_nvenc_cq"], 17)
            stream.call_args.kwargs["encoder_flush_callback"]()
            mux_progress.assert_called_once_with(
                "Finishing GPU encoding", 0.0, "Writing the last encoded frames to H.264",
            )
            self.assertEqual(finalizer.call_args.kwargs["tracks"], [track])
            self.assertIs(finalizer.call_args.kwargs["progress_callback"], mux_progress)
            self.assertEqual(
                finalizer.call_args.kwargs["ffprobe"], root / "ffprobe.exe",
            )

    def test_frame_chunks_serializes_premultiplied_and_blocks_cross_mode_reuse(self):
        from app.renderer.native_frame_transport import FrameReuseState, frame_chunks

        base = NativeCanvasBgraLayer("base", 2, 2, b"\x00\x00\x00\xff" * 4)
        overlay_bytes = b"\x20\x40\x60\x80" * 4
        state = FrameReuseState()

        frame0 = NativeCanvasFrame(2, 2, (
            base,
            NativeCanvasBgraLayer("layer:0", 2, 2, overlay_bytes, premultiplied=True),
        ))
        chunks0 = list(frame_chunks(frame0, 0, reuse_state=state))
        meta0 = json.loads(chunks0[1])
        self.assertTrue(meta0["layers"][1]["premultiplied"])
        self.assertEqual(meta0["reuse_previous_frame"], [False, False])

        frame1 = NativeCanvasFrame(2, 2, (
            base,
            NativeCanvasBgraLayer("layer:0", 2, 2, overlay_bytes, premultiplied=False),
        ))
        chunks1 = list(frame_chunks(frame1, 1, reuse_state=state))
        meta1 = json.loads(chunks1[1])
        self.assertNotIn("premultiplied", meta1["layers"][1])
        self.assertEqual(meta1["reuse_previous_frame"], [True, False])

    def test_fast_plane_digest_and_crc32q_frame_chunks(self):
        import zlib
        from app.renderer.native_frame_transport import (
            FrameReuseState, fast_plane_digest, frame_chunks,
        )

        self.assertEqual(fast_plane_digest(b""), "00000000" * 4)
        sample = b"123456789" * 100
        q1 = len(sample) >> 2
        q2 = len(sample) >> 1
        q3 = q2 + q1
        expected = "".join(
            f"{zlib.crc32(part) & 0xFFFFFFFF:08x}"
            for part in (sample[:q1], sample[q1:q2], sample[q2:q3], sample[q3:])
        )
        self.assertEqual(fast_plane_digest(sample), expected)

        base = NativeCanvasBgraLayer("base", 2, 2, b"\x00\x00\x00\xff" * 4)
        overlay = NativeCanvasBgraLayer("layer:0", 2, 2, b"\x11\x22\x33\x80" * 4)
        state = FrameReuseState()
        frame = NativeCanvasFrame(2, 2, (base, overlay))

        chunks0 = list(frame_chunks(frame, 0, reuse_state=state, digest_mode="crc32q"))
        meta0 = json.loads(chunks0[1])
        self.assertEqual(meta0["digest_mode"], "crc32q")
        self.assertEqual(len(meta0["layers"][0]["crc32q"]), 32)
        self.assertNotIn("sha256", meta0["layers"][0])

        chunks1 = list(frame_chunks(frame, 1, reuse_state=state, digest_mode="crc32q"))
        meta1 = json.loads(chunks1[1])
        self.assertEqual(meta1["reuse_previous_frame"], [True, True])


if __name__ == "__main__":
    unittest.main()
