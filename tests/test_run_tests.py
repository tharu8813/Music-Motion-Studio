"""Keep independent Windows test shards complete and disjoint."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from scripts.run_tests import (
    collect_test_diagnostics, discover_modules, parse_unittest_slowest_tests, partition_modules,
    strict_unittest_success,
)
import json


class TestModulePartitionTests(unittest.TestCase):
    def test_main_window_and_other_shards_are_disjoint_and_complete(self) -> None:
        tests_directory = Path(__file__).resolve().parent
        all_modules = discover_modules(tests_directory, [], [])
        gui_modules = discover_modules(tests_directory, ["main_window"], [])
        other_modules = discover_modules(tests_directory, [], ["main_window"])
        self.assertEqual(set(gui_modules) & set(other_modules), set())
        self.assertEqual(set(gui_modules) | set(other_modules), set(all_modules))
        self.assertTrue(gui_modules)
        self.assertTrue(other_modules)
        self.assertEqual(len(all_modules), len(gui_modules) + len(other_modules))

    def test_six_ci_shards_cover_every_module_exactly_once(self) -> None:
        directory = Path(__file__).resolve().parent
        all_modules = discover_modules(directory, [], [])
        gui = discover_modules(directory, ["main_window"], [])
        other = discover_modules(directory, [], ["main_window"])
        shards = [partition_modules(group, index, 3)
                  for group in (gui, other) for index in range(3)]
        self.assertTrue(all(shards))
        combined = [module for shard in shards for module in shard]
        self.assertCountEqual(combined, all_modules)
        self.assertEqual(len(combined), len(set(combined)))
        self.assertEqual(partition_modules(all_modules, 0, 1), all_modules)

    def test_shard_partition_is_deterministic_and_rejects_invalid_ranges(self) -> None:
        modules = ["a", "b", "c", "d", "e"]
        self.assertEqual(partition_modules(modules, 0, 3), ["a", "d"])
        self.assertEqual(partition_modules(modules, 1, 3), ["b", "e"])
        self.assertEqual(partition_modules(modules, 2, 3), ["c"])
        for index, count in ((-1, 3), (3, 3), (0, 0), (0, -1)):
            with self.subTest(index=index, count=count), self.assertRaises(ValueError):
                partition_modules(modules, index, count)

    def test_strict_hardware_gate_requires_nonempty_unqualified_ok(self) -> None:
        self.assertTrue(strict_unittest_success("Ran 2 tests in 1.2s\n\nOK\n"))
        self.assertTrue(strict_unittest_success("Ran 1 test in 0.1s\r\n\r\nOK\r\n"))
        for output in (
            "",
            "OK",
            "Ran 0 tests in 0.0s\nOK",
            "Ran 3 tests in 0.5s\nOK (skipped=3)",
            "Ran 3 tests in 0.5s\nOK (expected failures=1)",
            "Ran 3 tests in 0.5s\nFAILED (failures=1)",
            "Ran 1 test in 0.1s\nRan 2 tests in 0.2s\nOK",
            "Ran 1 test in 0.1s\nOK\ntruncated output",
        ):
            with self.subTest(output=output):
                self.assertFalse(strict_unittest_success(output))

    def test_unittest_slowest_case_parser_keeps_per_test_durations(self) -> None:
        stderr = (
            "test_alpha (tests.test_main_window.Sample.test_alpha) ... ok\n"
            "Slowest test durations\n"
            "----------------------------------------------------------------------\n"
            "1.250s test_one (tests.test_main_window.Sample.test_one)\n"
            "0.125s setUpClass (tests.test_main_window.Sample)\n"
            "Ran 2 tests in 1.375s\n"
            "OK\n"
        )
        self.assertEqual(
            parse_unittest_slowest_tests(stderr),
            [
                {"test": "test_one (tests.test_main_window.Sample.test_one)", "seconds": 1.25},
                {"test": "setUpClass (tests.test_main_window.Sample)", "seconds": 0.125},
            ],
        )

    def test_parser_does_not_invent_durations_from_old_python_logs(self) -> None:
        self.assertEqual(parse_unittest_slowest_tests("Ran 5 tests\nOK"), [])
        self.assertEqual(parse_unittest_slowest_tests(""), [])

    def test_localized_aac_matrix_diagnostics_are_allowlisted_and_deduplicated(self):
        formats = ((24000, 1), (32000, 1), (44100, 1), (48000, 1),
                   (44100, 2), (24000, 2), (32000, 2))
        rows = []
        for rate, channels in formats:
            rows.append({
                "sample_rate": rate, "channels": channels,
                "production_enabled": channels == 1 or rate == 44100,
                "passed": True, "localized_timeline_passed": True,
                "localized_reference_passed": False,
                "full_reference_channel_mae": [0.0001] * channels,
                "full_reference_max_block_mae": [0.003] * channels,
                "timeline_failed_windows": [], "reference_failed_windows": [0, 2],
                "private": "private-song.m4a",
            })
        output = "\n".join("AAC_LOCALIZED_MATRIX " + json.dumps(row) for row in rows * 2)
        result = collect_test_diagnostics("tests.test_audio_decode", output)
        self.assertEqual(len(result), 7)
        self.assertEqual(collect_test_diagnostics("tests.other", output), [])
        self.assertEqual([(row["sample_rate"], row["channels"]) for row in result],
                         list(formats))
        self.assertNotIn("private", json.dumps(result))
        for actual, expected in zip(result, rows):
            self.assertEqual(actual, {
                "kind": "aac_localized_matrix",
                **{key: value for key, value in expected.items() if key != "private"},
            })

    def test_localized_aac_matrix_rejects_invalid_fields_and_inconsistent_flags(self):
        valid = {
            "sample_rate": 44100, "channels": 2, "production_enabled": True,
            "passed": True, "localized_timeline_passed": True,
            "localized_reference_passed": True,
            "full_reference_channel_mae": [0.0001, 0.0002],
            "full_reference_max_block_mae": [0.0003, 0.0004],
            "timeline_failed_windows": [], "reference_failed_windows": [],
        }
        invalid = (
            {"sample_rate": 48000}, {"sample_rate": 44100.0}, {"channels": True},
            {"production_enabled": False}, {"production_enabled": 1}, {"passed": 1},
            {"full_reference_channel_mae": [0.0001]},
            {"full_reference_channel_mae": [0.0001, True]},
            {"full_reference_channel_mae": [0.0001, float("nan")]},
            {"full_reference_max_block_mae": [0.0003, float("inf")]},
            {"full_reference_max_block_mae": [0.0003, 10**400]},
            {"full_reference_max_block_mae": [0.0003, -0.1]},
            {"full_reference_max_block_mae": [0.00001, 0.0004]},
            {"full_reference_max_block_mae": [0.0003, 0.002]},
            {"timeline_failed_windows": [0, 0]}, {"reference_failed_windows": [2, 1]},
            {"reference_failed_windows": [7]}, {"timeline_failed_windows": [True]},
            {"timeline_failed_windows": [0]}, {"reference_failed_windows": [0]},
            {"localized_timeline_passed": 1}, {"localized_reference_passed": False},
        )
        for change in invalid:
            with self.subTest(change=change):
                line = "AAC_LOCALIZED_MATRIX " + json.dumps({**valid, **change})
                self.assertEqual(collect_test_diagnostics("tests.test_audio_decode", line), [])
        for payload in ("{bad", "[]", "null", json.dumps({**valid, "padding": "x" * 4096})):
            self.assertEqual(collect_test_diagnostics(
                "tests.test_audio_decode", "AAC_LOCALIZED_MATRIX " + payload), [])
        line = "AAC_LOCALIZED_MATRIX " + json.dumps(valid)
        self.assertEqual(len(collect_test_diagnostics("tests.test_audio_decode", line)), 1)

    def test_localized_aac_window_evidence_is_validated_and_redacted(self):
        from copy import deepcopy

        formats = ((24000, 1), (32000, 1), (44100, 1), (48000, 1),
                   (44100, 2), (24000, 2), (32000, 2))
        rows = []
        for rate, channels in formats:
            count = rate * 2
            bounds = ((0, 100), (0, 1024), (512, 1536), (1024, 3072),
                      (rate, rate + 1024), (count - 1024, count), (count - 100, count))
            windows = []
            for index, (first, stop) in enumerate(bounds):
                reference = [0.0001] * channels
                if index == 6:
                    reference[0] = 0.0021
                windows.append({
                    "first_frame": first, "stop_frame": stop,
                    "full_channel_mae": [0.0] * channels,
                    "full_max_block_mae": [0.0] * channels,
                    "reference_channel_mae": reference,
                    "reference_max_block_mae": reference.copy(),
                    "private": "private-song.m4a",
                })
            rows.append({
                "sample_rate": rate, "channels": channels,
                "production_enabled": channels == 1 or rate == 44100,
                "passed": channels == 2, "localized_timeline_passed": True,
                "localized_reference_passed": False,
                "full_reference_channel_mae": [0.0001] * channels,
                "full_reference_max_block_mae": [0.0017] * channels,
                "timeline_failed_windows": [], "reference_failed_windows": [6],
                "windows": windows,
            })

        def collect(*records):
            return collect_test_diagnostics("tests.test_audio_decode", "\n".join(
                "AAC_LOCALIZED_MATRIX " + json.dumps(row) for row in records))

        retained = collect(*(rows * 2))
        self.assertEqual(len(retained), 7)
        self.assertNotIn("private", json.dumps(retained))
        for expected, actual in zip(rows, retained):
            self.assertEqual(actual["windows"], [
                {key: value for key, value in window.items() if key != "private"}
                for window in expected["windows"]
            ])

        valid = rows[4]
        for field, value in (
            ("first_frame", True), ("first_frame", 1), ("stop_frame", 101),
            ("full_channel_mae", [0.1, 0.0]),
            ("full_max_block_mae", [0.002, 0.0]),
            ("reference_channel_mae", [0.0001]),
            ("reference_max_block_mae", [True, 0.0]),
            ("reference_max_block_mae", [float("nan"), 0.0]),
            ("reference_max_block_mae", [float("inf"), 0.0]),
            ("reference_max_block_mae", [10**400, 0.0]),
            ("reference_max_block_mae", [-0.1, 0.0]),
            ("reference_max_block_mae", [0.0002, 0.0001]),
        ):
            with self.subTest(field=field, value=value):
                invalid = deepcopy(valid)
                invalid["windows"][0][field] = value
                self.assertEqual(collect(invalid), [])
        for windows in (None, [], valid["windows"][:-1], valid["windows"][::-1]):
            self.assertEqual(collect({**valid, "windows": windows}), [])
        invalid = deepcopy(valid)
        invalid["windows"][6]["reference_channel_mae"] = [0.0001, 0.0001]
        invalid["windows"][6]["reference_max_block_mae"] = [0.0001, 0.0001]
        self.assertEqual(collect(invalid), [])
        invalid = deepcopy(valid)
        invalid["windows"][3]["full_channel_mae"] = [0.001, 0.0]
        invalid["windows"][3]["full_max_block_mae"] = [0.002, 0.0]
        self.assertEqual(collect(invalid), [])
        invalid["timeline_failed_windows"] = [3]
        invalid["localized_timeline_passed"] = False
        self.assertEqual(len(collect(invalid)), 1)
        # Invalid rows cannot consume the format's deduplication slot.
        self.assertEqual(len(collect({**valid, "windows": None}, valid)), 1)

    def test_held_back_qualification_diagnostics_are_bounded_and_strict(self):
        from copy import deepcopy

        rows = []
        for rate in (24000, 32000):
            count = rate * 2
            for bitrate in (96, 192):
                for fixture in ("immediate", "silence-then-tone"):
                    rows.append({
                        "sample_rate": rate, "bitrate_kbps": bitrate, "fixture": fixture,
                        "recovery_applied": True, "copy_count": 1, "private": "private.m4a",
                        "windows": [{
                            "first_frame": first, "stop_frame": stop,
                            "window_full_mae": [0.0, 0.0],
                            "window_reference_mae": [0.002, 0.0],
                            "window_source_mae": [0.003, 0.0],
                            "private": "private.wav",
                        } for first, stop in ((0, 100), (0, 1024), (512, 1536),
                                              (1024, 3072), (count-100, count))],
                    })

        def collect(*records):
            return collect_test_diagnostics("tests.test_audio_decode", "\n".join(
                "AAC_HELD_BACK_QUALIFICATION " + json.dumps(row) for row in records))

        retained = collect(*(rows * 2))
        self.assertEqual(len(retained), 8)
        self.assertNotIn("private", json.dumps(retained))
        for expected, actual in zip(rows, retained):
            self.assertEqual(actual, {
                "kind": "aac_held_back_qualification",
                **{k: expected[k] for k in ("sample_rate", "bitrate_kbps", "fixture",
                                              "recovery_applied", "copy_count")},
                "windows": [{k: v for k, v in w.items() if k != "private"}
                            for w in expected["windows"]],
                "timeline_passed": True, "reference_passed": False,
            })
        valid = rows[-1]
        for change in (
            {"sample_rate": 48000}, {"bitrate_kbps": 128}, {"fixture": "other"},
            {"recovery_applied": 1}, {"copy_count": True}, {"copy_count": 2},
            {"windows": []}, {"windows": valid["windows"][::-1]},
            {"private": "x" * 4096},
        ):
            self.assertEqual(collect({**valid, **change}), [])
        for key, value in (
            ("first_frame", True), ("stop_frame", 1), ("window_full_mae", [0.0]),
            ("window_reference_mae", [True, 0.0]), ("window_source_mae", [10**400, 0.0]),
            ("window_full_mae", [float("nan"), 0.0]),
            ("window_reference_mae", [float("inf"), 0.0]),
            ("window_source_mae", [-1.0, 0.0]),
        ):
            invalid = deepcopy(valid)
            invalid["windows"][0][key] = value
            self.assertEqual(collect(invalid), [])
        changed = deepcopy(valid)
        for window in changed["windows"]:
            window["window_reference_mae"] = [0.001, 0.0]
        changed["windows"][0]["window_full_mae"] = [0.002, 0.0]
        result, = collect(changed)
        self.assertFalse(result["timeline_passed"])
        self.assertTrue(result["reference_passed"])

    def test_aac_packet_container_diagnostics_are_bounded_and_consistent(self):
        from copy import deepcopy

        rows = []
        for rate in (24000, 32000, 44100):
            count = rate * 2
            for mode in ("default", "no-pns"):
                rows.append({
                    "sample_rate": rate, "mode": mode, "presentation_frames": count,
                    "packet_payload_equal": True, "private": "private.m4a",
                    "windows": [{
                        "first_frame": first, "stop_frame": stop,
                        "native_container_mae": [0.002, 0.0],
                        "reference_container_mae": [0.0, 0.0],
                        "m4a_reference_mae": [0.001, 0.0],
                        "adts_reference_mae": [0.001, 0.0],
                        "private": "private.aac",
                    } for first, stop in ((0, 100), (0, 1024), (1024, 3072), (count-100, count))],
                })

        def collect(*records):
            return collect_test_diagnostics("tests.test_audio_decode", "\n".join(
                "AAC_PACKET_CONTAINER_DIAGNOSTIC " + json.dumps(row) for row in records))

        retained = collect(*(rows * 2))
        self.assertEqual(len(retained), 6)
        self.assertNotIn("private", json.dumps(retained))
        for expected, actual in zip(rows, retained):
            self.assertEqual(actual, {
                "kind": "aac_packet_container", "sample_rate": expected["sample_rate"],
                "mode": expected["mode"], "presentation_frames": expected["presentation_frames"],
                "packet_payload_equal": True,
                "windows": [{k: v for k, v in w.items() if k != "private"}
                            for w in expected["windows"]],
                "native_container_passed": False, "reference_container_passed": True,
                "m4a_reference_passed": True, "adts_reference_passed": True,
            })
        valid = rows[-1]
        for change in (
            {"sample_rate": 48000}, {"sample_rate": True}, {"mode": "other"},
            {"presentation_frames": 96000}, {"packet_payload_equal": False},
            {"packet_payload_equal": 1}, {"windows": []}, {"windows": None},
            {"windows": valid["windows"][::-1]}, {"private": "x" * 4096},
        ):
            self.assertEqual(collect({**valid, **change}), [])
        for key, value in (
            ("first_frame", True), ("stop_frame", 1),
            ("native_container_mae", [0.0]), ("reference_container_mae", [True, 0.0]),
            ("m4a_reference_mae", [float("nan"), 0.0]),
            ("adts_reference_mae", [float("inf"), 0.0]),
            ("adts_reference_mae", [10**400, 0.0]),
            ("native_container_mae", [-0.1, 0.0]),
            ("native_container_mae", [0.003, 0.0]),
        ):
            invalid = deepcopy(valid)
            invalid["windows"][0][key] = value
            self.assertEqual(collect(invalid), [])
        changed = deepcopy(valid)
        for window in changed["windows"]:
            window["native_container_mae"] = [0.001, 0.0]
        self.assertTrue(collect(changed)[0]["native_container_passed"])
        self.assertEqual(len(collect({"windows": None}, valid)), 1)

    def test_aac_startup_probe_diagnostics_are_bounded_and_consistent(self):
        from copy import deepcopy

        row = {
            "sample_rate": 44100, "seconds": 180, "private": "private.m4a",
            "windows": [{
                "first_frame": first, "stop_frame": stop, "private": "private.wav",
                "observations": [{
                    "cache": cache, "native_calls": 1 if cache else 2,
                    "decode_ms": [40, 10, 30, 20] if not cache else [4, 1, 3, 2],
                    "median_ms": 999, "private": "private",
                } for cache in (False, True)],
            } for first, stop in ((0, 100), (512, 1536))],
        }

        def collect(*records):
            return collect_test_diagnostics("tests.test_audio_decode", "\n".join(
                "AAC_STARTUP_PROBE_DIAGNOSTIC " + json.dumps(record) for record in records))

        retained, = collect(row, row)
        self.assertNotIn("private", json.dumps(retained))
        self.assertEqual(retained, {
            "kind": "aac_startup_probe", "sample_rate": 44100, "seconds": 180,
            "windows": [{
                "first_frame": w["first_frame"], "stop_frame": w["stop_frame"],
                "observations": [{
                    "cache": obs["cache"], "native_calls": obs["native_calls"],
                    "decode_ms": obs["decode_ms"], "median_ms": 2.5 if obs["cache"] else 25,
                } for obs in w["observations"]],
            } for w in row["windows"]],
        })
        for change in (
            {"sample_rate": 48000}, {"seconds": True}, {"windows": []},
            {"windows": row["windows"][::-1]}, {"private": "x" * 4096},
        ):
            self.assertEqual(collect({**row, **change}), [])
        for key, value in (
            ("cache", 0), ("native_calls", True), ("native_calls", 1),
            ("decode_ms", [1, 2, 3]), ("decode_ms", [1, 2, 3, 4, 5]),
            ("decode_ms", [True, 2, 3, 4]), ("decode_ms", [-1, 2, 3, 4]),
            ("decode_ms", [600001, 2, 3, 4]), ("decode_ms", [10**400, 2, 3, 4]),
            ("decode_ms", [float("nan"), 2, 3, 4]),
            ("decode_ms", [float("inf"), 2, 3, 4]),
        ):
            invalid = deepcopy(row)
            invalid["windows"][0]["observations"][0][key] = value
            self.assertEqual(collect(invalid), [])
        invalid = deepcopy(row)
        invalid["windows"][0]["first_frame"] = False
        self.assertEqual(collect(invalid), [])
        self.assertEqual(len(collect(invalid, row)), 1)
        # Timing regressions are retained as measurements, not rejected.
        slower = deepcopy(row)
        slower["windows"][0]["observations"][1]["decode_ms"] = [100]*4
        self.assertEqual(collect(slower)[0]["windows"][0]["observations"][1]["median_ms"], 100)

    def test_aac_vocal_reuse_diagnostics_are_bounded_and_consistent(self):
        from copy import deepcopy

        row = {
            "sample_rate": 44100, "seconds": 180, "private": "private.m4a",
            "observations": [{
                "cache": cache, "private": "private",
                "windows": [{
                    "first_frame": first, "stop_frame": stop,
                    "native_calls": 0 if cache else 1, "decode_ms": 20.0,
                    "private": "private.wav",
                } for first, stop in ((0, 1984500), (5953500, 7938000))],
            } for cache in (False, True)],
        }

        def collect(*records):
            return collect_test_diagnostics("tests.test_audio_decode", "\n".join(
                "AAC_VOCAL_REUSE_DIAGNOSTIC " + json.dumps(record) for record in records))

        retained, = collect(row, row)
        self.assertNotIn("private", json.dumps(retained))
        self.assertEqual(retained, {
            "kind": "aac_vocal_reuse", "sample_rate": 44100, "seconds": 180,
            "observations": [{
                "cache": obs["cache"],
                "windows": [{k: v for k, v in w.items() if k != "private"}
                            for w in obs["windows"]],
            } for obs in row["observations"]],
        })
        for change in (
            {"sample_rate": 48000}, {"seconds": 180.0}, {"observations": []},
            {"observations": row["observations"][::-1]}, {"private": "x" * 4096},
        ):
            self.assertEqual(collect({**row, **change}), [])
        for key, value in (
            ("first_frame", True), ("stop_frame", 1), ("native_calls", True),
            ("native_calls", 0), ("decode_ms", -1), ("decode_ms", 600001),
            ("decode_ms", float("nan")), ("decode_ms", float("inf")),
            ("decode_ms", 10**400),
        ):
            invalid = deepcopy(row)
            invalid["observations"][0]["windows"][0][key] = value
            self.assertEqual(collect(invalid), [])
        invalid = deepcopy(row)
        invalid["observations"][1]["cache"] = 1
        self.assertEqual(collect(invalid), [])
        self.assertEqual(len(collect(invalid, row)), 1)

    def test_aac_origin_cost_diagnostics_are_bounded_and_consistent(self):
        from copy import deepcopy

        rows = []
        for seconds in (30, 180):
            count = 44100 * seconds
            for mode in ("default", "no-pns"):
                rows.append({
                    "sample_rate": 44100, "seconds": seconds, "mode": mode,
                    "full_ms": 1200.0, "private": "private.m4a",
                    "windows": [{
                        "first_frame": first, "stop_frame": stop,
                        "seek_ms": 25.0, "origin_ms": 600.0,
                        "seek_full_mae": [0.002, 0.0], "origin_full_mae": [0.0, 0.0],
                        "private": "private.wav",
                    } for first, stop in ((count//2, count//2+100),
                                          (count-200, count-100), (count-100, count))],
                })

        def collect(*records):
            return collect_test_diagnostics("tests.test_audio_decode", "\n".join(
                "AAC_ORIGIN_COST_DIAGNOSTIC " + json.dumps(row) for row in records))

        retained = collect(*(rows * 2))
        self.assertEqual(len(retained), 4)
        self.assertNotIn("private", json.dumps(retained))
        for expected, actual in zip(rows, retained):
            self.assertEqual(actual, {
                "kind": "aac_origin_cost", "sample_rate": 44100,
                "seconds": expected["seconds"], "mode": expected["mode"],
                "full_ms": 1200.0, "seek_passed": False, "origin_passed": True,
                "windows": [{k: v for k, v in w.items() if k != "private"}
                            for w in expected["windows"]],
            })
        valid = rows[-1]
        for change in (
            {"sample_rate": 48000}, {"sample_rate": True}, {"seconds": 30.0},
            {"seconds": 8}, {"mode": "other"}, {"full_ms": -1},
            {"full_ms": float("inf")}, {"full_ms": True}, {"full_ms": 10**400},
            {"windows": []}, {"windows": None}, {"windows": valid["windows"][::-1]},
            {"private": "x" * 4096},
        ):
            self.assertEqual(collect({**valid, **change}), [])
        for key, value in (
            ("first_frame", True), ("stop_frame", 1), ("seek_ms", -1),
            ("origin_ms", float("nan")), ("origin_ms", 600001),
            ("origin_ms", True), ("origin_ms", 10**400),
            ("seek_full_mae", [0.0]), ("seek_full_mae", [True, 0.0]),
            ("origin_full_mae", [float("inf"), 0.0]),
            ("origin_full_mae", [10**400, 0.0]),
            ("origin_full_mae", [-0.1, 0.0]),
        ):
            invalid = deepcopy(valid)
            invalid["windows"][0][key] = value
            self.assertEqual(collect(invalid), [])
        changed = deepcopy(valid)
        for window in changed["windows"]:
            window["seek_full_mae"] = [0.001, 0.0]
        changed["windows"][-1]["origin_full_mae"] = [0.002, 0.0]
        row, = collect(changed)
        self.assertTrue(row["seek_passed"])
        self.assertFalse(row["origin_passed"])
        self.assertEqual(len(collect({"windows": None}, valid)), 1)

    def test_aac_seek_history_diagnostics_are_bounded_and_consistent(self):
        from copy import deepcopy

        rows = []
        for rate in (32000, 44100):
            count = rate * 6
            for mode in ("default", "no-pns"):
                rows.append({
                    "sample_rate": rate, "mode": mode,
                    "presentation_frames": count, "private": "private.m4a",
                    "windows": [{
                        "first_frame": first, "stop_frame": stop,
                        "request_first_frame": first-prefix,
                        "full_reference_mae": [0.003, 0.001],
                        "window_full_mae": [0.002, 0.0001],
                        "window_reference_mae": [0.001, 0.001],
                        "private": "private.wav",
                    } for first, stop in ((count-200, count-100), (count-100, count))
                        for prefix in (0, rate, 3*rate)],
                })

        def collect(*records):
            return collect_test_diagnostics("tests.test_audio_decode", "\n".join(
                "AAC_SEEK_HISTORY_DIAGNOSTIC " + json.dumps(row) for row in records))

        retained = collect(*(rows * 2))
        self.assertEqual(len(retained), 4)
        self.assertNotIn("private", json.dumps(retained))
        for expected, actual in zip(rows, retained):
            self.assertEqual(actual, {
                "kind": "aac_seek_history", "sample_rate": expected["sample_rate"],
                "mode": expected["mode"], "presentation_frames": expected["presentation_frames"],
                "windows": [{k: v for k, v in w.items() if k != "private"}
                            for w in expected["windows"]],
                "localized_timeline_passed": False,
            })
        valid = rows[-1]
        for change in (
            {"sample_rate": 48000}, {"sample_rate": True}, {"mode": "other"},
            {"presentation_frames": 192000}, {"windows": []}, {"windows": None},
            {"windows": valid["windows"][::-1]}, {"private": "x" * 4096},
        ):
            with self.subTest(change=change):
                self.assertEqual(collect({**valid, **change}), [])
        for key, value in (
            ("first_frame", True), ("stop_frame", 1), ("request_first_frame", 1),
            ("full_reference_mae", [0.003]),
            ("window_full_mae", [True, 0.001]),
            ("window_full_mae", [float("nan"), 0.0]),
            ("window_reference_mae", [float("inf"), 0.0]),
            ("window_reference_mae", [10**400, 0.0]),
            ("window_full_mae", [-0.1, 0.0]),
            ("window_reference_mae", [0.01, 0.001]),
        ):
            invalid = deepcopy(valid)
            invalid["windows"][0][key] = value
            self.assertEqual(collect(invalid), [])
        inconsistent = deepcopy(valid)
        inconsistent["windows"][1]["full_reference_mae"] = [0.0029, 0.001]
        self.assertEqual(collect(inconsistent), [])
        changed = deepcopy(valid)
        for window in changed["windows"]:
            window["window_full_mae"] = [0.001, 0.0001]
            window["window_reference_mae"] = [0.002, 0.001]
        self.assertTrue(collect(changed)[0]["localized_timeline_passed"])
        self.assertEqual(len(collect(inconsistent, valid)), 1)

    def test_aac_tail_diagnostics_are_bounded_and_consistent(self):
        from copy import deepcopy

        rows = []
        for rate in (24000, 32000, 44100):
            for length in ("two-seconds", "aligned"):
                count = rate * 2
                if length == "aligned":
                    count += (-count) % 1024
                for mode in ("default", "no-pns"):
                    rows.append({
                        "sample_rate": rate, "length_mode": length, "mode": mode,
                        "presentation_frames": count, "reference_extra_frames": 0,
                        "private": "private.m4a",
                        "windows": [{
                            "first_frame": first, "stop_frame": stop,
                            "native_source_mae": [0.003, 0.001],
                            "reference_source_mae": [0.001, 0.001],
                            "native_reference_mae": [0.002, 0.0001],
                            "window_full_mae": [0.0, 0.0],
                            "private": "private.wav",
                        } for first, stop in (
                            (count // 2, count // 2 + 1024), (count - 1024, count),
                            (count - 200, count - 100), (count - 100, count))],
                    })

        def collect(*records):
            return collect_test_diagnostics("tests.test_audio_decode", "\n".join(
                "AAC_TAIL_DIAGNOSTIC " + json.dumps(row) for row in records))

        retained = collect(*(rows * 2))
        self.assertEqual(len(retained), 12)
        self.assertNotIn("private", json.dumps(retained))
        for expected, actual in zip(rows, retained):
            self.assertEqual(actual, {
                "kind": "aac_tail", "sample_rate": expected["sample_rate"],
                "length_mode": expected["length_mode"], "mode": expected["mode"],
                "presentation_frames": expected["presentation_frames"],
                "reference_extra_frames": 0,
                "windows": [{k: v for k, v in w.items() if k != "private"}
                            for w in expected["windows"]],
                "localized_timeline_passed": True, "sampled_reference_passed": False,
            })

        valid = rows[-1]
        for change in (
            {"sample_rate": 48000}, {"sample_rate": True}, {"mode": "other"},
            {"length_mode": "other"}, {"presentation_frames": 88200},
            {"reference_extra_frames": -1}, {"reference_extra_frames": True},
            {"reference_extra_frames": 2049}, {"windows": []}, {"windows": None},
            {"windows": valid["windows"][::-1]}, {"private": "x" * 4096},
        ):
            with self.subTest(change=change):
                self.assertEqual(collect({**valid, **change}), [])
        for key, value in (
            ("first_frame", True), ("stop_frame", 1),
            ("native_source_mae", [0.003]), ("reference_source_mae", [True, 0.001]),
            ("native_reference_mae", [float("nan"), 0.0]),
            ("native_reference_mae", [float("inf"), 0.0]),
            ("native_reference_mae", [10**400, 0.0]),
            ("window_full_mae", [-0.1, 0.0]),
            ("native_reference_mae", [0.01, 0.0001]),
        ):
            invalid = deepcopy(valid)
            invalid["windows"][0][key] = value
            self.assertEqual(collect(invalid), [])
        changed = deepcopy(valid)
        for window in changed["windows"]:
            window["native_source_mae"] = [0.001, 0.001]
            window["native_reference_mae"] = [0.0001, 0.0001]
        changed["windows"][-1]["window_full_mae"] = [0.002, 0.0]
        row, = collect(changed)
        self.assertTrue(row["sampled_reference_passed"])
        self.assertFalse(row["localized_timeline_passed"])
        self.assertEqual(len(collect({"windows": None}, valid)), 1)

    def test_successful_aac_metrics_are_allowlisted_and_bounded(self) -> None:
        block = {
            "first_frame": 0, "stop_frame": 1024,
            "native_reference_mae": 0.01, "native_source_mae": 0.02,
            "reference_source_mae": 0.03, "source_rms": 0.1,
            "native_rms": 0.09, "reference_rms": 0.1,
            "native_peak_error": 0.04, "reference_peak_error": 0.05,
            "unrelated": "do not retain",
        }
        data = {
            "sample_rate": 44100, "fixture": "immediate",
            "native_frames": 88200, "reference_frames": 89088,
            "edit": [0.023, 2.0], "blocks": [block] * 4,
            "priming_candidates": [
                {"container": "no-edit-m4a", "status": "measured", "offset_frames": 1024,
                 "native_first_mae": 0.00001, "comparable": True, "recovered": True,
                 "unrelated": "do not retain"},
                {"container": "adts", "status": "candidate-error", "error_type": "private"},
                {"container": "copy-no-edit", "status": "measured", "recovered": True,
                 "native_first_mae": 0.001},
                {"container": "adts", "status": "measured"},
            ],
            "unrelated": "do not retain",
        }
        line = "AAC_STARTUP_DIAGNOSTIC " + json.dumps(data)
        output = "private arbitrary output\n" + "\n".join([line] * 6)
        rows = collect_test_diagnostics("tests.test_audio_decode", output)
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[0]["kind"], "aac_startup")
        self.assertEqual(rows[0]["blocks"][0]["native_reference_mae"], 0.01)
        self.assertNotIn("unrelated", rows[0])
        self.assertNotIn("unrelated", rows[0]["blocks"][0])
        self.assertEqual(rows[0]["priming_candidates"], [
            {"container": "no-edit-m4a", "status": "measured", "offset_frames": 1024,
             "native_first_mae": 0.00001, "comparable": True, "recovered": True},
            {"container": "adts", "status": "candidate-error"},
            {"container": "copy-no-edit", "status": "measured", "recovered": True,
             "native_first_mae": 0.001},
        ])
        self.assertEqual(collect_test_diagnostics("tests.test_other", output), [])

    def test_additional_aac_format_metrics_are_validated_and_deduplicated(self) -> None:
        data = {"sample_rate": 32000, "channels": 1, "status": "measured",
                "offset_frames": 1024, "presentation_frames": 64000,
                "first_mae": 0.003, "tail_mae": 0.0001, "recovered": True,
                "private": "do not retain"}
        rows = [data, data, {**data, "channels": 2, "first_mae": float("nan")},
                {**data, "sample_rate": 96000},
                {"sample_rate": 48000, "channels": 1, "status": "candidate-error",
                 "recovered": True, "private": "do not retain"}]
        output = "\n".join("AAC_FORMAT_DIAGNOSTIC " + json.dumps(row) for row in rows)
        self.assertEqual(collect_test_diagnostics("tests.test_audio_decode", output), [
            {"kind": "aac_format", "sample_rate": 32000, "channels": 1,
             "status": "measured", "offset_frames": 1024, "presentation_frames": 64000,
             "first_mae": 0.003, "tail_mae": 0.0001, "recovered": False},
            {"kind": "aac_format", "sample_rate": 48000, "channels": 1,
             "status": "candidate-error"},
        ])
        self.assertEqual(collect_test_diagnostics("tests.test_other", output), [])

    def test_aac_window_metrics_keep_failed_experimental_format_visible(self) -> None:
        rate = 32000
        windows = [
            {"first_frame": first, "stop_frame": stop, "full_mae": 0.0001,
             "reference_mae": 0.0032 if first == 0 else 0.0001,
             "private": "discard"}
            for first, stop in ((0, 100), (512, 1536), (1024, 2048),
                                (rate // 2 + 1, rate // 2 + 1025), (rate * 2 - 100, rate * 2))
        ]
        data = {"sample_rate": rate, "channels": 2, "status": "measured",
                "offset_frames": 1024, "presentation_frames": rate * 2,
                "first_mae": 0.0018, "tail_mae": 0.00001,
                "production_enabled": False, "windows": windows}
        rows = collect_test_diagnostics("tests.test_audio_decode",
                                        "AAC_FORMAT_DIAGNOSTIC " + json.dumps(data))
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["recovered"])
        self.assertFalse(rows[0]["production_enabled"])
        self.assertFalse(rows[0]["windows_passed"])
        self.assertEqual(rows[0]["windows"][0]["reference_mae"], 0.0032)
        self.assertNotIn("private", rows[0]["windows"][0])
        windows[0]["reference_mae"] = float("nan")
        rows = collect_test_diagnostics("tests.test_audio_decode",
                                        "AAC_FORMAT_DIAGNOSTIC " + json.dumps(data))
        self.assertNotIn("windows", rows[0])

    def test_aac_remaining_format_diagnostics_are_bounded(self) -> None:
        data = [
            {"sample_rate": 24000, "channels": 1, "status": "candidate-error",
             "error_stage": "native-decode", "error_type": "RuntimeError",
             "hresult": "0XC00D36B4", "message": "private"},
            {"sample_rate": 24000, "channels": 2, "status": "candidate-error",
             "error_stage": "private", "error_type": "private", "hresult": "private"},
            {"sample_rate": 32000, "channels": 2, "status": "measured",
             "offset_frames": 1024, "presentation_frames": 64000,
             "first_mae": 0.0018, "tail_mae": 0.00001,
             "startup_100_channel_mae": [0.001, 0.005],
             "startup_alternatives": [
                 {"container": "adts", "status": "measured", "reference_mae": 0.0,
                  "first_100_mae": 0.003, "first_1024_mae": 0.0018,
                  "tail_mae": 0.00001, "recovered": True, "private": "discard"},
                 {"container": "no-edit-m4a", "status": "measured", "reference_mae": 0,
                  "first_100_mae": float("nan"), "first_1024_mae": 0, "tail_mae": 0},
             ]},
        ]
        rows = collect_test_diagnostics("tests.test_audio_decode",
            "\n".join("AAC_FORMAT_DIAGNOSTIC " + json.dumps(row) for row in data))
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["hresult"], "0XC00D36B4")
        self.assertEqual(rows[0]["error_stage"], "native-decode")
        self.assertNotIn("message", rows[0])
        self.assertNotIn("hresult", rows[1])
        self.assertNotIn("error_stage", rows[1])
        self.assertEqual(rows[2]["startup_100_channel_mae"], [0.001, 0.005])
        self.assertEqual(len(rows[2]["startup_alternatives"]), 1)
        self.assertFalse(rows[2]["startup_alternatives"][0]["recovered"])
        self.assertNotIn("private", rows[2]["startup_alternatives"][0])

    def test_aac_native_failure_probes_keep_only_known_stages(self) -> None:
        data = {"sample_rate": 24000, "channels": 1, "status": "candidate-error",
                "error_stage": "native-decode", "error_type": "RuntimeError",
                "native_stage": "pcm-negotiation", "hresult": "0XC00D36B4",
                "native_probes": [
                    {"probe": "metadata", "status": "measured", "path": "private"},
                    {"probe": "original-window", "status": "candidate-error",
                     "error_type": "RuntimeError", "native_stage": "read-sample",
                     "hresult": "0XC00D36B4", "message": "private"},
                ]}
        rows = collect_test_diagnostics("tests.test_audio_decode",
                                        "AAC_FORMAT_DIAGNOSTIC " + json.dumps(data))
        self.assertEqual(rows[0]["native_stage"], "pcm-negotiation")
        self.assertEqual(rows[0]["native_probes"], [
            {"probe": "metadata", "status": "measured"},
            {"probe": "original-window", "status": "candidate-error",
             "error_type": "RuntimeError", "native_stage": "read-sample",
             "hresult": "0XC00D36B4"},
        ])
        data["native_stage"] = "private"
        data["native_probes"][1]["native_stage"] = "private"
        rows = collect_test_diagnostics("tests.test_audio_decode",
                                        "AAC_FORMAT_DIAGNOSTIC " + json.dumps(data))
        self.assertNotIn("native_stage", rows[0])
        self.assertNotIn("native_stage", rows[0]["native_probes"][1])

    def test_aac_effective_native_format_metrics_are_bounded(self) -> None:
        data = {"sample_rate": 24000, "channels": 1, "status": "candidate-error",
                "native_stage": "initial-format",
                "native_probes": [
                    {"probe": "metadata", "status": "measured",
                     "native_rate": 24000, "native_channels": 1, "native_frames": 48000},
                    {"probe": "original-window", "status": "measured",
                     "native_rate": 24000, "native_channels": 1,
                     "native_frames": 48000, "tail_mae": 0.00001},
                ]}
        rows = collect_test_diagnostics("tests.test_audio_decode",
                                        "AAC_FORMAT_DIAGNOSTIC " + json.dumps(data))
        self.assertEqual(rows[0]["native_stage"], "initial-format")
        self.assertEqual(rows[0]["native_probes"][0]["native_rate"], 24000)
        self.assertEqual(rows[0]["native_probes"][1]["tail_mae"], 0.00001)
        data["native_probes"][0]["native_rate"] = 999999
        data["native_probes"][1]["tail_mae"] = float("nan")
        rows = collect_test_diagnostics("tests.test_audio_decode",
                                        "AAC_FORMAT_DIAGNOSTIC " + json.dumps(data))
        self.assertNotIn("native_rate", rows[0]["native_probes"][0])
        self.assertNotIn("tail_mae", rows[0]["native_probes"][1])

    def test_aac_coding_tool_diagnostics_validate_exact_modes_and_metrics(self) -> None:
        row = {"sample_rate": 48000, "bitrate_kbps": 192, "mode": "no-pns",
               "windows": [
                   {"first_frame": first, "stop_frame": stop,
                    "reference_source_mae": 0.003, "restored_source_mae": 0.004,
                    "restored_reference_mae": 0.001, "private": "discard"}
                   for first, stop in ((0, 100), (0, 1024), (1024, 3072))
               ]}
        def collect():
            line = "AAC_CODING_TOOL_DIAGNOSTIC " + json.dumps(row)
            return collect_test_diagnostics("tests.test_audio_decode", line + "\n" + line)

        result = collect()
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["kind"], "aac_coding_tools")
        self.assertTrue(result[0]["reference_prefix_passed"])
        self.assertNotIn("private", result[0]["windows"][0])
        row["windows"][0]["restored_reference_mae"] = 0.002
        self.assertFalse(collect()[0]["reference_prefix_passed"])
        for invalid in (float("nan"), -1, True, 5):
            row["windows"][0]["restored_reference_mae"] = invalid
            self.assertEqual(collect(), [])
        row["windows"][0]["restored_reference_mae"] = 0.001
        row["windows"][0]["stop_frame"] = 101
        self.assertEqual(collect(), [])
        row["windows"][0]["stop_frame"] = 100
        row["mode"] = "unknown"
        self.assertEqual(collect(), [])
        row["mode"] = "default"
        row["bitrate_kbps"] = 128
        self.assertEqual(collect(), [])

    def test_aac_stereo_source_diagnostics_validate_metrics_and_bounds(self) -> None:
        row = {"sample_rate": 24000, "bitrate_kbps": 96, "fixture": "immediate",
               "windows": [
                   {"first_frame": first, "stop_frame": stop,
                    "reference_source_mae": 0.003, "native_source_mae": 0.1,
                    "restored_source_mae": 0.004, "native_reference_mae": 0.1,
                    "restored_reference_mae": 0.001, "restored_native_mae": 0.1,
                    "private": "discard"}
                   for first, stop in ((0, 100), (0, 1024), (1024, 3072))
               ]}
        def collect():
            line = "AAC_STEREO_DIAGNOSTIC " + json.dumps(row)
            return collect_test_diagnostics("tests.test_audio_decode", line + "\n" + line)

        result = collect()
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["kind"], "aac_stereo_source")
        self.assertTrue(result[0]["reference_prefix_passed"])
        self.assertTrue(result[0]["source_startup_improved"])
        self.assertNotIn("private", result[0]["windows"][0])
        row["windows"][0]["restored_reference_mae"] = 0.003
        row["windows"][0]["restored_source_mae"] = 0.1
        result = collect()[0]
        self.assertFalse(result["reference_prefix_passed"])
        self.assertFalse(result["source_startup_improved"])
        for invalid in (float("nan"), -1, True, 5):
            row["windows"][0]["restored_reference_mae"] = invalid
            self.assertEqual(collect(), [])
        row["windows"][0]["restored_reference_mae"] = 0.001
        row["windows"][0]["stop_frame"] = 101
        self.assertEqual(collect(), [])
        row["windows"][0]["stop_frame"] = 100
        row["bitrate_kbps"] = 128
        self.assertEqual(collect(), [])

    def test_aac_long_diagnostics_validate_exact_windows_and_metrics(self) -> None:
        count, rate = 14400000, 48000
        bounds = ((0, 100), (0, 1024), (512, 1536),
                  (rate * 60 + 1, rate * 60 + 1025),
                  (rate * 150 + 17, rate * 150 + 1041),
                  (count - 4096, count - 3072), (count - 100, count))
        row = {"fixture": "five-minute-aac", "source_bytes": 7200000,
               "sample_rate": rate, "channels": 2, "presentation_frames": count,
               "full_ms": 3400.0, "full_mae": 0.00001, "copy_count": 1,
               "windows": [{"first_frame": first, "stop_frame": stop,
                            "full_mae": 0.00001, "reference_mae": 0.00002,
                            "elapsed_ms": 30.0, "private": "discard"}
                           for first, stop in bounds]}
        def collect():
            line = "AAC_LONG_DIAGNOSTIC " + json.dumps(row)
            return collect_test_diagnostics("tests.test_audio_decode", line + "\n" + line)

        result = collect()
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["kind"], "aac_long")
        self.assertTrue(result[0]["passed"])
        self.assertEqual(len(result[0]["windows"]), 7)
        self.assertNotIn("private", result[0]["windows"][0])
        row["windows"][0]["reference_mae"] = 0.002
        self.assertFalse(collect()[0]["passed"])
        row["windows"][0]["reference_mae"] = float("nan")
        self.assertEqual(collect(), [])
        row["windows"][0]["reference_mae"] = 0.00002
        row["windows"][0]["stop_frame"] = 101
        self.assertEqual(collect(), [])
        row["windows"][0]["stop_frame"] = 100
        row["copy_count"] = 2
        self.assertEqual(collect(), [])

    def test_aac_cache_diagnostics_validate_counts_and_bound_metrics(self) -> None:
        size = 65 * 1024 * 1024
        row = {"fixture": "large-padded-m4a", "source_bytes": size,
               "sample_rate": 48000, "channels": 2, "request_frames": 100,
               "cold": {"copy_count": 3, "elapsed_ms": [12.0, 13.0, 14.0]},
               "warm": {"copy_count": 1, "elapsed_ms": [12.0, 2.0, 1.0],
                        "logical_copy_bytes": 0, "private": "discard"}}
        def collect():
            line = "AAC_CACHE_DIAGNOSTIC " + json.dumps(row)
            return collect_test_diagnostics("tests.test_audio_decode", line + "\n" + line)
        result = collect()
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["kind"], "aac_cache")
        self.assertEqual(result[0]["cold"]["logical_copy_bytes"], size * 3)
        self.assertEqual(result[0]["warm"]["logical_copy_bytes"], size)
        self.assertEqual(result[0]["cold"]["total_ms"], 39.0)
        self.assertEqual(result[0]["warm"]["total_ms"], 15.0)
        self.assertNotIn("private", result[0]["warm"])
        row["warm"]["copy_count"] = 2
        self.assertEqual(collect(), [])
        row["warm"]["copy_count"] = 1
        for invalid in (float("nan"), -1, 300001, True):
            row["warm"]["elapsed_ms"] = [12.0, invalid, 1.0]
            self.assertEqual(collect(), [])
        row["warm"]["elapsed_ms"] = [12.0, 2.0, 1.0]
        row["source_bytes"] = 256 * 1024 * 1024 + 1
        self.assertEqual(collect(), [])

    def test_aac_pcm16_diagnostic_retains_only_valid_metrics(self) -> None:
        row = {"sample_rate": 24000, "channels": 2, "status": "measured",
               "offset_frames": 1024, "presentation_frames": 48000,
               "first_mae": 0.0015, "tail_mae": 0.00001,
               "startup_100_channel_mae": [0.002, 0.003],
               "pcm16_probe": {"status": "measured", "first_100_mae": 0.003,
                               "first_1024_mae": 0.0015, "tail_mae": 0.00001,
                               "default_mae": 0.00002, "recovered": True,
                               "private": "discard"}}
        rows = collect_test_diagnostics("tests.test_audio_decode",
                                        "AAC_FORMAT_DIAGNOSTIC " + json.dumps(row))
        self.assertEqual(rows[0]["startup_100_channel_mae"], [0.002, 0.003])
        self.assertFalse(rows[0]["pcm16_probe"]["recovered"])
        self.assertNotIn("private", rows[0]["pcm16_probe"])
        row["pcm16_probe"]["first_100_mae"] = float("nan")
        rows = collect_test_diagnostics("tests.test_audio_decode",
                                        "AAC_FORMAT_DIAGNOSTIC " + json.dumps(row))
        self.assertNotIn("pcm16_probe", rows[0])
        row["pcm16_probe"] = {"status": "candidate-error", "native_stage": "pcm-negotiation",
                              "hresult": "0XC00D36B4", "message": "discard"}
        rows = collect_test_diagnostics("tests.test_audio_decode",
                                        "AAC_FORMAT_DIAGNOSTIC " + json.dumps(row))
        self.assertEqual(rows[0]["pcm16_probe"], {
            "status": "candidate-error", "native_stage": "pcm-negotiation",
            "hresult": "0XC00D36B4",
        })

    def test_malformed_aac_diagnostics_are_not_retained(self) -> None:
        for value in ("{", "null", "[]", '{"sample_rate": 48000, "fixture": "immediate"}',
                      " " * 17000):
            with self.subTest(value=value[:40]):
                self.assertEqual(collect_test_diagnostics(
                    "tests.test_audio_decode", "AAC_STARTUP_DIAGNOSTIC " + value), [])

    def test_filename_filters_and_exclusions_are_deterministic(self) -> None:
        with TemporaryDirectory() as raw:
            directory = Path(raw)
            for name in ("test_main_window.py", "test_main_window_preview.py",
                         "test_preview.py", "test_audio.py", "helper.py"):
                (directory / name).touch()
            self.assertEqual(discover_modules(directory, ["main_window"], []),
                             ["tests.test_main_window", "tests.test_main_window_preview"])
            self.assertEqual(discover_modules(directory, [], ["main_window"]),
                             ["tests.test_audio", "tests.test_preview"])
            self.assertEqual(discover_modules(directory, ["preview"], ["main_window"]),
                             ["tests.test_preview"])


if __name__ == "__main__":
    unittest.main()
