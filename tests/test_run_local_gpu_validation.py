from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import json
import unittest

from scripts.run_local_gpu_validation import (
    EXPECTED_MODULES, WORKER, check_strict_report, run_stage, stage_plan,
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
