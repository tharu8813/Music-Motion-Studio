"""Synthetic persisted review evidence; never claims hardware execution."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from scripts.benchmark_video_blur_layouts import write_json
from scripts.compare_video_blur_benchmarks import compare, load_run, read_json
from scripts.review_local_gpu_validation import review_evidence, render_markdown
from scripts.run_local_gpu_validation import (
    EXPECTED_MODULES, stage_plan, save_manifest, write_evidence_index,
)
from scripts.video_blur_memory_sampler import summarize_samples
from tests.test_compare_video_blur_benchmarks import fixture


def build_run(directory, mode, seconds, repeats, interval, adapter=42):
    fixture(directory, mode)
    meta = read_json(directory/"metadata.json")
    meta.update(seconds=seconds, repeats=repeats, memory_interval_seconds=interval,
                git_head="fixture-head", worker_sha256="fixture-worker",
                source_clip_seconds=min(seconds,10))
    summary = read_json(directory/"summary.json")
    summary["metadata"] = meta
    for case in ("same","mixed"):
        stem = f"1-{case}"
        raw = read_json(directory/(stem+".native.json"))
        record = read_json(directory/(stem+".sample.json"))
        raw["frames_encoded"] = seconds*30
        raw["adapter_luid"] = adapter
        video = raw["d3d11_video_sources"]
        for key in ("composited_frames","placement_draws","decoded_samples","converted_samples"):
            video[key] *= seconds
        blur = raw["d3d11_video_blur_scratch"]
        blur["filter_calls"] *= seconds
        blur["shader_passes"] *= seconds
        if case == "mixed" and mode == "single":
            blur["layout_allocations"] *= seconds
            blur["layout_replacements"] = blur["layout_allocations"]-1
            blur["texture_allocations"] *= seconds
            blur["texture_releases"] *= seconds
        blur["layout_reuses"] = blur["filter_calls"]-blur["layout_allocations"]
        record.update(frames=seconds*30, seconds=record["seconds"]*seconds,
                      video=video, blur=blur)
        samples = []
        for i in range(1,repeats+1):
            stem = f"{i}-{case}"
            item = dict(record, repeat=i, native_report=stem+".native.json")
            if interval is not None:
                points = [{"phase":"before" if j == 0 else "after" if j == 17 else "during",
                           "elapsed_seconds":j*interval, "sample_seconds":.1,
                           "process_count":1, "rss_bytes":(100+j)*1024*1024,
                           "gpu":{"GPU-a":{"used_mib":100+j,"total_mib":8192}}}
                          for j in range(18)]
                memory = summarize_samples(points)
                item.update(memory=memory,memory_report=stem+".memory.json")
                write_json(directory/item["memory_report"],
                           dict(interval_seconds=interval,samples=points,summary=memory))
            for suffix, data in ((".sample.json",item),(".native.json",raw)):
                target = directory/(stem+suffix)
                target.unlink(missing_ok=True)
                write_json(target,data)
            (directory/(stem+".mp4")).write_bytes(b"synthetic media")
            samples.append(item)
        summary["cases"][case]["samples"] = samples
    for name,data in (("metadata.json",meta),("summary.json",summary)):
        target = directory/name
        target.unlink()
        write_json(target,data)


def build_evidence(output, soak, soak_adapter=42):
    manifest = dict(schema=1, status="completed_for_review" if soak else "partial",
                    soak_requested=soak, strict_tests=20, git_head="fixture-head",
                    worker_sha256="fixture-worker",
                    settings=dict(short_seconds=1,repeats=3,soak_seconds=60,memory_interval=2),
                    stages=[])
    for name,_ in stage_plan(output,1,3,60 if soak else 0,2):
        manifest["stages"].append(dict(name=name,status="pass",returncode=0,
                                       log=name+".log",seconds=1.25))
        (output/(name+".log")).write_text("synthetic",encoding="utf-8")
    write_json(output/"gpu-tests.json", [
        dict(module=name,status="pass",returncode=0,strict_no_skips=True,
             strict_summary_passed=True,tests=10,skipped=0)
        for name in sorted(EXPECTED_MODULES)])
    for name,seconds,repeats,interval,adapter in (
        [("short",1,3,None,42)] + ([("soak",60,1,2,soak_adapter)] if soak else [])
    ):
        a,b = output/(name+"-single"),output/(name+"-lru")
        build_run(a,"single",seconds,repeats,interval,adapter)
        build_run(b,"bounded_lru",seconds,repeats,interval,adapter)
        left_meta,left = load_run(a,"single")
        right_meta,right = load_run(b,"bounded_lru")
        write_json(output/(name+"-comparison.json"),compare(left_meta,left,right_meta,right))
    save_manifest(output,manifest)
    write_evidence_index(output,manifest)
    return manifest


class LocalGpuReviewTests(unittest.TestCase):
    def test_partial_and_full_review_and_no_mutation(self):
        for soak in (False,True):
            with self.subTest(soak=soak), TemporaryDirectory() as raw:
                output = Path(raw)
                build_evidence(output,soak)
                before = (output/"evidence.json").read_bytes()
                report = render_markdown(review_evidence(output))
                self.assertIn("1.333x",report)
                self.assertIn("no skips",report)
                self.assertIn("No automatic cache promotion",report)
                self.assertEqual("## Soak benchmark" in report,soak)
                self.assertEqual("evidence is partial" in report,not soak)
                self.assertEqual("Whole-device GPU-a" in report,soak)
                self.assertEqual((output/"evidence.json").read_bytes(),before)

    def test_rejects_reindexed_but_inconsistent_comparison_and_manifest(self):
        with TemporaryDirectory() as raw:
            output = Path(raw)
            manifest = build_evidence(output,False)
            path = output/"short-comparison.json"
            comparison = read_json(path)
            comparison["cases"]["mixed"]["speedup_ratio"] = 99
            path.unlink()
            write_json(path,comparison)
            write_evidence_index(output,manifest)
            with self.assertRaisesRegex(ValueError,"Stored comparison differs"):
                review_evidence(output)
            manifest["worker_sha256"] = "different-worker"
            save_manifest(output,manifest)
            write_evidence_index(output,manifest)
            with self.assertRaisesRegex(ValueError,"worker differs"):
                review_evidence(output)

    def test_rejects_different_short_and_soak_adapter(self):
        with TemporaryDirectory() as raw:
            output = Path(raw)
            build_evidence(output,True,soak_adapter=43)
            with self.assertRaisesRegex(ValueError,"adapter differs"):
                review_evidence(output)
