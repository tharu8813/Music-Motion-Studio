"""Run the Windows NVIDIA hardware gate and matched blur cache experiments.

Developer-only. No install, Git mutation, release, or automatic promotion.
A successful run is evidence for review, not approval to remove the legacy path.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
GPU = ROOT / "native" / "gpu_export_core"
TARGET = GPU / "target"
WORKER = TARGET / "release" / "MusicMotionRenderEngine.exe"
EXPECTED_MODULES = {"tests.test_native_video_layers", "tests.test_native_gpu_stream"}


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT,
                                   text=True, encoding="utf-8").strip()


def check_strict_report(path):
    rows = json.loads(path.read_text(encoding="utf-8"))
    if len(rows) != len(EXPECTED_MODULES) or {r["module"] for r in rows} != EXPECTED_MODULES:
        raise RuntimeError("Unexpected hardware test module coverage")
    if any(r.get("status") != "pass" or r.get("returncode") != 0
           or r.get("strict_no_skips") is not True
           or r.get("strict_summary_passed") is not True
           or type(r.get("tests")) is not int or r["tests"] <= 0
           or r.get("skipped") != 0 for r in rows):
        raise RuntimeError("Hardware suite incomplete, skipped or failed")
    return sum(r["tests"] for r in rows)


def stage_plan(output, short_seconds, repeats, soak_seconds, interval):
    """The candidate and baseline use the exact same worker and workload."""
    python = sys.executable
    def script(name):
        return [python, str(ROOT / "scripts" / name)]
    def benchmark(name, mode, seconds, count, sample_interval=None):
        args = script("benchmark_video_blur_layouts.py") + [
            "--worker", str(WORKER), "--output-dir", str(output / name),
            "--cache", mode, "--seconds", str(seconds), "--repeats", str(count)]
        if sample_interval is not None:
            args += ["--memory-interval", str(sample_interval)]
        return args
    def compare(name, first, second):
        return script("compare_video_blur_benchmarks.py") + [
            "--single", str(output / first), "--lru", str(output / second),
            "--output", str(output / (name + ".json"))]
    cargo_args = ["--locked", "--manifest-path", str(GPU / "Cargo.toml"),
                  "--target-dir", str(TARGET)]
    yield "prerequisites", script("rust_prerequisites.py")
    yield "rust-build", ["cargo", "build", "--release", *cargo_args,
                         "--bin", "MusicMotionRenderEngine"]
    yield "rust-lib", ["cargo", "test", *cargo_args, "--lib"]
    yield "strict-gpu", script("run_tests.py") + [
        "native_video_layers", "native_gpu_stream", "--require-no-skips",
        "--verbose", "--timeout", "1800", "--report", str(output / "gpu-tests.json")]
    yield "short-single", benchmark("short-single", "single", short_seconds, repeats)
    yield "short-lru", benchmark("short-lru", "bounded_lru", short_seconds, repeats)
    yield "short-compare", compare("short-comparison", "short-single", "short-lru")
    if soak_seconds:
        yield "soak-single", benchmark("soak-single", "single", soak_seconds, 1, interval)
        yield "soak-lru", benchmark("soak-lru", "bounded_lru", soak_seconds, 1, interval)
        yield "soak-compare", compare("soak-comparison", "soak-single", "soak-lru")


def save_manifest(output, manifest):
    path = output / "validation.json"
    temporary = output / "validation.json.tmp"
    temporary.write_text(json.dumps(manifest, indent=2, ensure_ascii=False,
                                    allow_nan=False)+"\n", encoding="utf-8")
    temporary.replace(path)


def stage_timeout(name, short_seconds, repeats, soak_seconds):
    """Wall-clock budgets, including fixture generation and encoder shutdown."""
    fixed = {"prerequisites": 300, "rust-build": 3600, "rust-lib": 1800,
             "strict-gpu": 3900, "short-compare": 300, "soak-compare": 300}
    if name in fixed:
        return fixed[name]
    if name in ("short-single", "short-lru"):
        return max(600, 2 * short_seconds * repeats * 12 + 300)
    if name in ("soak-single", "soak-lru"):
        return max(900, 2 * soak_seconds * 12 + 300)
    raise ValueError(f"Unknown validation stage: {name}")


def stop_owned_process(process, log):
    """Best-effort tree cleanup of a still-running stage, never by image name."""
    if process.poll() is not None:
        return
    if os.name == "nt":
        # Keep this scoped to the PID returned by our own Popen. A child
        # which already detached/exited may not be discoverable by taskkill.
        taskkill = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe"
        try:
            result = subprocess.run([str(taskkill), "/PID", str(process.pid), "/T", "/F"],
                                    stdout=log, stderr=subprocess.STDOUT,
                                    timeout=15, check=False)
            if result.returncode:
                log.write(b"Process-tree cleanup returned nonzero; checking stage process.\n")
        except (OSError, subprocess.TimeoutExpired) as error:
            log.write(f"Process-tree cleanup failed: {error}\n".encode("utf-8", errors="replace"))
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    if process.poll() is None:
        process.kill()
    process.wait(timeout=15)


def run_owned_process(command, *, cwd, env, stdout, stderr, check, timeout):
    """Wait within a deadline and clean up this stage on timeout or interrupt."""
    launch = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
              if os.name == "nt" else {"start_new_session": True})
    process = subprocess.Popen(command, cwd=cwd, env=env, stdout=stdout,
                               stderr=stderr, **launch)
    try:
        returncode = process.wait(timeout=timeout)
    except BaseException as error:
        try:
            stop_owned_process(process, stdout)
        except Exception as cleanup_error:
            raise RuntimeError(f"Stage cleanup incomplete after {type(error).__name__}: {cleanup_error}") from error
        raise
    if check and returncode:
        raise subprocess.CalledProcessError(returncode, command)
    return subprocess.CompletedProcess(command, returncode)


def run_stage(output, manifest, name, command, environment, runner=run_owned_process,
              *, timeout=3600):
    record = {"name": name, "command": command, "log": name+".log", "status": "running",
              "timeout_seconds": timeout}
    manifest["stages"].append(record)
    save_manifest(output, manifest)
    start = perf_counter()
    print(f"[{name}] log: {output / record['log']}", flush=True)
    try:
        with (output / record["log"]).open("xb") as log:
            result = runner(command, cwd=ROOT, env=environment, stdout=log,
                            stderr=subprocess.STDOUT, check=False, timeout=timeout)
        record["returncode"] = result.returncode
        if result.returncode:
            raise RuntimeError(f"{name} exited {result.returncode}")
        record["status"] = "pass"
    except BaseException as exc:
        record["status"] = ("timeout" if isinstance(exc, subprocess.TimeoutExpired)
                            else "interrupted" if isinstance(exc, KeyboardInterrupt) else "failed")
        record["error"] = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        record["seconds"] = perf_counter()-start
        save_manifest(output, manifest)


def verify_identity(head, worker_hash):
    if git("rev-parse", "HEAD") != head or git("status", "--porcelain"):
        raise RuntimeError("Checkout changed during validation")
    if worker_hash is not None and sha256(WORKER) != worker_hash:
        raise RuntimeError("Worker binary changed during validation")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--short-seconds", type=int, default=10, choices=range(1,121))
    parser.add_argument("--repeats", type=int, default=3, choices=range(3,11))
    parser.add_argument("--soak-seconds", type=int, default=600, choices=range(60,1801))
    parser.add_argument("--memory-interval", type=float, default=2.0)
    parser.add_argument("--skip-soak", action="store_true",
                        help="Collect partial evidence only; not a complete validation.")
    args = parser.parse_args()
    if sys.platform != "win32":
        parser.error("Requires actual Windows NVIDIA GPU and NVENC")
    if not 0.5 <= args.memory_interval <= 60:
        parser.error("Memory interval must be 0.5..60")
    for name in ("git", "cargo", "rustc", "ffmpeg", "ffprobe", "nvidia-smi"):
        if not shutil.which(name):
            parser.error(f"Missing executable on PATH: {name}")
    if not args.skip_soak:
        try:
            import psutil
        except ImportError:
            parser.error("Install optional developer dependency psutil before running soak")
    if git("status", "--porcelain"):
        parser.error("Use a clean checkout; existing work is never reset")
    head = git("rev-parse", "HEAD")
    output = args.output_dir.resolve()
    if output == ROOT or ROOT in output.parents:
        parser.error("Evidence directory must be outside checkout")
    output.mkdir(parents=True, exist_ok=False)
    environment = os.environ.copy()
    for key in ("PLAYLIST_CANVAS_NATIVE_ENCODER", "PLAYLIST_CANVAS_NATIVE_COMPOSITOR",
                "PLAYLIST_CANVAS_NATIVE_LAYER_REUSE", "PLAYLIST_CANVAS_NATIVE_PIPELINED"):
        environment.pop(key, None)
    environment.update(QT_QPA_PLATFORM="windows", PYTHONIOENCODING="utf-8",
                       PLAYLIST_NATIVE_VIDEO_WORKER=str(WORKER),
                       PLAYLIST_NATIVE_VIDEO_STRESS="1")
    manifest = {"schema": 1, "git_head": head, "python": sys.version,
                "worker": str(WORKER), "worker_sha256": None, "status": "running",
                "stages": [], "soak_requested": not args.skip_soak,
                "settings": {"short_seconds": args.short_seconds, "repeats": args.repeats,
                             "soak_seconds": args.soak_seconds, "memory_interval": args.memory_interval},
                "promotion": "manual review required; no automatic promotion"}
    save_manifest(output, manifest)
    try:
        for name, command in stage_plan(output, args.short_seconds, args.repeats,
                                        0 if args.skip_soak else args.soak_seconds,
                                        args.memory_interval):
            verify_identity(head, manifest["worker_sha256"])
            run_stage(output, manifest, name, command, environment,
                      timeout=stage_timeout(name, args.short_seconds, args.repeats, args.soak_seconds))
            if name == "rust-build":
                if not WORKER.is_file() or WORKER.is_symlink():
                    raise RuntimeError("Expected built native worker is missing or invalid")
                manifest["worker_sha256"] = sha256(WORKER)
            if name == "strict-gpu":
                manifest["strict_tests"] = check_strict_report(output / "gpu-tests.json")
            verify_identity(head, manifest["worker_sha256"])
            save_manifest(output, manifest)
        manifest["status"] = "partial" if args.skip_soak else "completed_for_review"
    except BaseException as exc:
        manifest["status"] = ("timeout" if isinstance(exc, subprocess.TimeoutExpired)
                              else "interrupted" if isinstance(exc, KeyboardInterrupt) else "failed")
        manifest["error"] = f"{type(exc).__name__}: {exc}"
        if manifest["stages"] and manifest["stages"][-1]["status"] == "pass":
            manifest["stages"][-1]["status"] = "verification_failed"
            manifest["stages"][-1]["error"] = manifest["error"]
        raise
    finally:
        save_manifest(output, manifest)
    print(f"Evidence: {output / 'validation.json'}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
