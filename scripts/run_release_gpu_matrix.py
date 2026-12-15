"""Release-candidate RTX matrix. Reuse production exporter, not a benchmark.

Run from a clean checkout with a matching freshly built native worker.
Provide a short, representative 16:9 project with real audio/video assets.
Outputs and evidence remain outside the checkout; this is not a release gate
decision and does not replace visual review or the existing required tests.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from time import monotonic

ROOT = Path(__file__).resolve().parents[1]


def execute(*args, timeout=120):
    return subprocess.run([str(arg) for arg in args], cwd=ROOT, check=True,
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout).stdout.strip()


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def write_json(path, data):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True, type=Path)
    parser.add_argument("--worker", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    args = parser.parse_args()
    if os.name != "nt":
        parser.error("Requires actual Windows GPU hardware")
    project = args.project.resolve(strict=True)
    worker = args.worker.resolve(strict=True)
    output = args.output_dir.resolve()
    if not project.is_file() or not worker.is_file():
        parser.error("Project and worker must be files")
    if output == ROOT or ROOT in output.parents or output.exists():
        parser.error("Use a new output directory outside the checkout")
    ffmpeg, ffprobe, smi = (shutil.which(name) for name in ("ffmpeg", "ffprobe", "nvidia-smi"))
    if not all((ffmpeg, ffprobe, smi)):
        parser.error("FFmpeg, FFprobe and nvidia-smi must be on PATH")
    if execute("git", "status", "--porcelain"):
        parser.error("Use a clean checkout and a freshly built matching worker")
    os.environ["QT_QPA_PLATFORM"] = "windows"
    sys.path.insert(0, str(ROOT))
    from app.services.project_service import ProjectService
    from scripts.rust_prerequisites import require_developer_environment

    require_developer_environment()
    canvas = ProjectService.load(project).canvas
    if canvas.width <= 0 or canvas.height <= 0:
        parser.error("Invalid canvas")
    matrix = [(width, height, fps, width / canvas.width)
              for width, height in ((1920, 1080), (3840, 2160))
              for fps in (30, 60, 120)]
    if any(round(canvas.height * scale) != height or not 0.25 <= scale <= 64
           for width, height, fps, scale in matrix):
        parser.error("Representative project must scale to both 16:9 output sizes")
    output.mkdir(parents=True, exist_ok=False)
    metadata = {
        "git_head": execute("git", "rev-parse", "HEAD"),
        "worker_sha256": digest(worker), "project_sha256": digest(project),
        "gpu": execute(smi, "--query-gpu=uuid,name,driver_version,memory.total", "--format=csv"),
        "ffmpeg": execute(ffmpeg, "-version").splitlines()[0],
        "ffprobe": execute(ffprobe, "-version").splitlines()[0],
        "python": sys.version,
        "scope": "full_original_project, automatic production profile",
    }
    write_json(output / "metadata.json", metadata)
    cases = []
    try:
        for width, height, fps, scale in matrix:
            label = f"{width}x{height}-{fps}fps"
            target = output / f"{label}.mp4"
            report = output / f"{label}.native.json"
            case = {"case": label, "status": "failed"}
            cases.append(case)
            print(f"[release candidate] {label}", flush=True)
            started = monotonic()
            try:
                subprocess.run([
                    sys.executable, "-m", "tools.native_gpu_full_export",
                    "--project", str(project), "--output", str(target),
                    "--native-exe", str(worker), "--fps", str(fps),
                    "--scale", str(scale), "--gpu-profile", "automatic",
                    "--report", str(report), "--ffmpeg", ffmpeg,
                ], cwd=ROOT, check=True)
                raw = json.loads(report.read_text(encoding="utf-8"))
                if (raw.get("status") != "completed"
                        or raw.get("scope") != "full_original_project"
                        or raw.get("source_sha256") != metadata["project_sha256"]):
                    raise RuntimeError("Missing or mismatched full-project export report")
                probe = json.loads(execute(ffprobe, "-v", "error", "-count_frames",
                                           "-show_streams", "-show_format", "-of", "json",
                                           target, timeout=600))
                write_json(output / f"{label}.ffprobe.json", probe)
                video, = [stream for stream in probe["streams"] if stream["codec_type"] == "video"]
                if (video["width"], video["height"]) != (width, height):
                    raise RuntimeError("Wrong output dimensions")
                from fractions import Fraction
                if Fraction(video["avg_frame_rate"]) != fps:
                    raise RuntimeError("Wrong output FPS")
                if int(video["nb_read_frames"]) <= 0:
                    raise RuntimeError("No decoded video frames")
                if not any(stream["codec_type"] == "audio" for stream in probe["streams"]):
                    raise RuntimeError("Missing audio")
                if digest(project) != metadata["project_sha256"] or digest(worker) != metadata["worker_sha256"]:
                    raise RuntimeError("Project or worker changed during acceptance")
                case.update(status="output_checked", frames=int(video["nb_read_frames"]),
                            output=target.name, native_report=report.name)
            finally:
                case["wall_seconds"] = monotonic() - started
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        cases[-1]["reason"] = str(error)
        print(str(error), file=sys.stderr)
        return 1
    finally:
        write_json(output / "summary.json", {
            "matrix_complete": len(cases) == len(matrix) and all(
                case["status"] == "output_checked" for case in cases),
            "cases": cases,
            "manual_review_required": ["visual parity", "audio sync", "cancel/retry",
                                       "long-run memory", "project recovery", "installer"],
            "release_approved": False,
        })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
