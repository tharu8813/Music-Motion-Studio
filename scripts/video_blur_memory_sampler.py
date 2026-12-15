"""Developer-only memory telemetry, not a leak detector or per-process VRAM meter."""
from __future__ import annotations

import csv
import math
import os
import subprocess
from threading import Event, Thread
from time import perf_counter


def parse_gpu_memory(text):
    devices = {}
    for row in csv.reader(text.splitlines(), skipinitialspace=True):
        if not row:
            continue
        if len(row) != 3:
            raise ValueError("Unexpected nvidia-smi memory row")
        uuid, used, total = (value.strip() for value in row)
        if not uuid or uuid in devices:
            raise ValueError("Missing or duplicate GPU UUID")
        used, total = int(used), int(total)
        if used < 0 or total <= 0:
            raise ValueError("Invalid GPU memory values")
        devices[uuid] = {"used_mib": used, "total_mib": total}
    if not devices:
        raise ValueError("No NVIDIA memory telemetry")
    return devices


def summarize_samples(samples):
    """Keep absolute, baseline-relative and sampled peaks separate."""
    complete = [s for s in samples if not s.get("error")]
    if not complete:
        return {"complete": False, "valid_samples": 0, "samples": len(samples)}
    baseline, final = complete[0], complete[-1]
    uuids = set(baseline["gpu"])
    consistent = all(set(s["gpu"]) == uuids and
        all(s["gpu"][uuid]["total_mib"] == baseline["gpu"][uuid]["total_mib"]
            for uuid in uuids) for s in complete)
    def metric(values):
        return {"baseline": values[0], "peak": max(values), "final": values[-1],
                "peak_minus_baseline": max(values)-values[0],
                "final_minus_baseline": values[-1]-values[0]}
    return {
        "complete": len(complete) == len(samples) and len(complete) >= 2
                    and baseline["phase"] == "before" and final["phase"] == "after"
                    and consistent,
        "valid_samples": len(complete), "samples": len(samples),
        "during_samples": sum(s["phase"] == "during" for s in complete),
        "process_tree_rss_bytes": metric([s["rss_bytes"] for s in complete]),
        "whole_device_used_mib": {uuid: metric([s["gpu"][uuid]["used_mib"] for s in complete])
                                   for uuid in sorted(uuids)} if consistent else {},
    }


class MemorySampler:
    """One background sampler per export; no application dependency changes.

    RSS sums working sets (shared pages may be counted twice). GPU memory is
    entire-device NVIDIA telemetry, including unrelated processes. Short-lived
    allocations/processes can be missed; timestamps are actual sample times.
    """
    def __init__(self, interval, nvidia_smi):
        if not math.isfinite(interval) or not 0.5 <= interval <= 60:
            raise ValueError("Sample interval must be 0.5..60 seconds")
        import psutil  # optional developer dependency, not required by app
        self.psutil = psutil
        self.root = psutil.Process(os.getpid())
        self.interval = interval
        self.nvidia_smi = nvidia_smi
        self.samples = []
        self.stop = Event()
        self.thread = None
        self.started = None

    def _sample(self, phase):
        begin = perf_counter()
        sample = {"phase": phase, "elapsed_seconds": begin-self.started}
        try:
            processes = [self.root, *self.root.children(recursive=True)]
            rss, pids = 0, set()
            for process in processes:
                if process.pid in pids:
                    continue
                try:
                    rss += process.memory_info().rss
                except self.psutil.NoSuchProcess:
                    continue
                pids.add(process.pid)
            sample.update(rss_bytes=rss, process_count=len(pids))
            result = subprocess.run(
                [self.nvidia_smi, "--query-gpu=uuid,memory.used,memory.total",
                 "--format=csv,noheader,nounits"], check=True,
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            sample["gpu"] = parse_gpu_memory(result.stdout)
        except (self.psutil.Error, OSError, ValueError, subprocess.SubprocessError) as exc:
            sample["error"] = f"{type(exc).__name__}: {exc}"
        sample["sample_seconds"] = perf_counter()-begin
        self.samples.append(sample)

    def _loop(self):
        while not self.stop.wait(self.interval):
            self._sample("during")

    def __enter__(self):
        if self.started is not None:
            raise RuntimeError("MemorySampler cannot be reused")
        self.started = perf_counter()
        self._sample("before")
        self.thread = Thread(target=self._loop, name="mms-memory-sampler", daemon=True)
        self.thread.start()
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.stop.set()
        self.thread.join()
        self._sample("after")

    def report(self):
        return {"interval_seconds": self.interval,
                "scope": "process tree summed RSS; whole-device NVIDIA memory; sampled, not continuous",
                "summary": summarize_samples(self.samples), "samples": self.samples}
