from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import json
import os
import subprocess
import sys
import unittest
from unittest.mock import patch

from scripts.run_local_gpu_validation import (
    EXPECTED_MODULES, WORKER, check_strict_report, run_stage, stage_plan, stage_timeout, run_owned_process,
    expected_evidence_paths, write_evidence_index, verify_evidence_index, save_manifest,
)


class LocalGpuValidationTests(unittest.TestCase):
    def test_full_plan_keeps_hardware_gate_before_benchmarks(self):
        plan = dict(stage_plan(Path("evidence"), 10, 3, 600, 2))
        self.assertEqual(list(plan), [
            "prerequisites", "rust-build", "rust-lib", "strict-gpu",
            "short-single", "short-lru", "short-compare",
            "soak-single", "soak-lru", "soak-compare",
        ])
        self.assertIn("--locked", plan["rust-build"])
        self.assertIn("--require-no-skips", plan["strict-gpu"])
        for stage in ("short-single", "short-lru", "soak-single", "soak-lru"):
            self.assertEqual(plan[stage][plan[stage].index("--worker")+1], str(WORKER))
        for stage in ("soak-single", "soak-lru"):
            self.assertEqual(plan[stage][plan[stage].index("--memory-interval")+1], "2")
        self.assertEqual(plan["short-single"][plan["short-single"].index("--cache")+1], "single")
        self.assertEqual(plan["short-lru"][plan["short-lru"].index("--cache")+1], "bounded_lru")
        self.assertNotIn("--memory-interval", plan["short-single"])
        self.assertEqual(len(list(stage_plan(Path("evidence"),10,3,0,2))), 7)

    def test_strict_report_rejects_skips_zero_tests_missing_modules_and_duplicates(self):
        rows = [dict(module=name,status="pass",returncode=0,strict_no_skips=True,
                     strict_summary_passed=True,tests=10,skipped=0)
                for name in sorted(EXPECTED_MODULES)]
        with TemporaryDirectory() as tmp:
            path = Path(tmp)/"gpu-tests.json"
            path.write_text(json.dumps(rows), encoding="utf-8")
            self.assertEqual(check_strict_report(path),20)
            invalid = [rows[:1], [rows[0],rows[0]], []]
            for key,value in (("skipped",1),("tests",0),("strict_summary_passed",False),
                              ("strict_no_skips",False),("status","fail"),("returncode",1)):
                invalid.append([dict(rows[0], **{key:value}),rows[1]])
            for report in invalid:
                with self.subTest(report=report):
                    path.write_text(json.dumps(report),encoding="utf-8")
                    with self.assertRaises(RuntimeError):
                        check_strict_report(path)

    def test_stage_deadlines_are_bounded_and_match_cache_modes(self):
        plan = dict(stage_plan(Path("evidence"), 10, 3, 600, 2))
        budgets = {name: stage_timeout(name, 10, 3, 600) for name in plan}
        self.assertTrue(all(type(value) is int and value > 0 for value in budgets.values()))
        self.assertEqual(budgets["short-single"], budgets["short-lru"])
        self.assertEqual(budgets["soak-single"], budgets["soak-lru"])
        self.assertGreater(budgets["strict-gpu"], 2*1800)
        self.assertGreater(stage_timeout("soak-single",10,3,1800), budgets["soak-single"])
        with self.assertRaises(ValueError):
            stage_timeout("unknown",10,3,600)

    def test_timeout_and_interrupt_are_recorded_without_success(self):
        with TemporaryDirectory() as tmp:
            output = Path(tmp)
            manifest = {"stages": []}
            for name, error, status in (
                ("timed", subprocess.TimeoutExpired(["worker"], 12), "timeout"),
                ("cancelled", KeyboardInterrupt(), "interrupted"),
            ):
                def fake(command, **kwargs):
                    self.assertEqual(kwargs["timeout"], 12)
                    kwargs["stdout"].write(b"partial evidence")
                    raise error
                with self.assertRaises(type(error)):
                    run_stage(output, manifest, name, ["worker"], {}, runner=fake, timeout=12)
                record = json.loads((output/"validation.json").read_text(encoding="utf-8"))["stages"][-1]
                self.assertEqual(record["status"], status)
                self.assertEqual(record["timeout_seconds"], 12)
                self.assertNotIn("returncode", record)
                self.assertEqual((output/record["log"]).read_bytes(), b"partial evidence")

    def test_real_child_timeout_preserves_log_and_stops_stage(self):
        with TemporaryDirectory() as tmp:
            output = Path(tmp)
            manifest = {"stages": []}
            command = [sys.executable, "-u", "-c",
                       "import time; print('started', flush=True); time.sleep(60)"]
            with self.assertRaises(subprocess.TimeoutExpired):
                run_stage(output, manifest, "real-timeout", command, os.environ.copy(), timeout=3)
            self.assertEqual(manifest["stages"][0]["status"], "timeout")
            self.assertIn(b"started", (output/"real-timeout.log").read_bytes())

    def test_interrupt_cleans_up_the_exact_launched_process(self):
        from unittest.mock import MagicMock
        child = MagicMock()
        child.wait.side_effect = KeyboardInterrupt()
        with patch("scripts.run_local_gpu_validation.subprocess.Popen", return_value=child), patch(
                "scripts.run_local_gpu_validation.stop_owned_process") as stop:
            with self.assertRaises(KeyboardInterrupt):
                run_owned_process(["worker"], cwd=Path("."), env={}, stdout=None,
                                  stderr=None, check=False, timeout=10)
            stop.assert_called_once_with(child, None)

    def make_evidence(self, output, soak):
        manifest = {"schema":1, "status":"completed_for_review" if soak else "partial",
                    "soak_requested":soak, "strict_tests":20,
                    "settings":{"short_seconds":10,"repeats":3,"soak_seconds":600,
                                "memory_interval":2},
                    "stages":[{"name":name,"status":"pass","returncode":0,"log":name+".log"}
                              for name,_ in stage_plan(output,10,3,600 if soak else 0,2)]}
        paths = expected_evidence_paths(output, manifest)
        # Independently calculated expected counts, including all encoded clips.
        self.assertEqual(len(paths), 94 if soak else 60)
        for relative in paths:
            path = output/relative
            path.parent.mkdir(parents=True,exist_ok=True)
            path.write_bytes(relative.encode("utf-8"))
        rows = [dict(module=name,status="pass",returncode=0,strict_no_skips=True,
                     strict_summary_passed=True,tests=10,skipped=0)
                for name in sorted(EXPECTED_MODULES)]
        (output/"gpu-tests.json").write_text(json.dumps(rows),encoding="utf-8")
        save_manifest(output, manifest)
        return manifest

    def test_evidence_index_complete_and_partial_and_immutable_verification(self):
        for soak in (True, False):
            with self.subTest(soak=soak), TemporaryDirectory() as tmp:
                output = Path(tmp)
                manifest = self.make_evidence(output,soak)
                write_evidence_index(output,manifest)
                index_path = output/"evidence.json"
                original = index_path.read_bytes()
                index = verify_evidence_index(output)
                self.assertEqual(index["scope"],manifest["status"])
                self.assertIn("short-single/1-same.mp4",index["files"])
                self.assertEqual("soak-lru/1-mixed.memory.json" in index["files"],soak)
                self.assertEqual(index_path.read_bytes(), original)
                # The final validation.json is itself indexed.
                manifest["unrelated_edit"] = True
                save_manifest(output,manifest)
                with self.assertRaisesRegex(RuntimeError,"does not match"):
                    verify_evidence_index(output)

    def test_evidence_rejects_missing_extra_changed_and_incomplete_results(self):
        with TemporaryDirectory() as tmp:
            output = Path(tmp)
            manifest = self.make_evidence(output,True)
            path = output/"soak-lru/1-mixed.memory.json"
            original = path.read_bytes()
            path.unlink()
            with self.assertRaisesRegex(RuntimeError,"coverage mismatch"):
                write_evidence_index(output,manifest)
            self.assertFalse((output/"evidence.json").exists())
            path.write_bytes(original)
            write_evidence_index(output,manifest)
            path.write_bytes(b"x"*len(original))
            with self.assertRaisesRegex(RuntimeError,"does not match"):
                verify_evidence_index(output)
            path.write_bytes(original)
            (output/"unexpected.log").write_text("extra",encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError,"coverage mismatch"):
                verify_evidence_index(output)
            (output/"unexpected.log").unlink()
            manifest["stages"][-1]["status"] = "timeout"
            with self.assertRaisesRegex(RuntimeError,"stage coverage"):
                write_evidence_index(output,manifest)

    def test_stage_records_command_log_returncode_and_failure(self):
        with TemporaryDirectory() as tmp:
            output = Path(tmp)
            manifest = {"stages":[]}
            def fake(command, **kwargs):
                kwargs["stdout"].write(b"diagnostic")
                return SimpleNamespace(returncode=7 if command[0]=="bad" else 0)
            run_stage(output,manifest,"ok",["good"],{},runner=fake)
            with self.assertRaisesRegex(RuntimeError,"exited 7"):
                run_stage(output,manifest,"failed",["bad"],{},runner=fake)
            recorded = json.loads((output/"validation.json").read_text(encoding="utf-8"))
            self.assertEqual([s["status"] for s in recorded["stages"]],["pass","failed"])
            self.assertEqual(recorded["stages"][1]["returncode"],7)
            self.assertEqual((output/"failed.log").read_bytes(),b"diagnostic")
            self.assertFalse((output/"validation.json.tmp").exists())
