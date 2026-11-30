"""Compare FFmpeg queue options and gate actual production pipe compatibility.

Both verified versions must pass the real, unpatched integration tests.
The default-only experiment remains separate evidence.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory

from app.ffmpeg.managed_installer import ManagedFFmpegInstaller
from scripts.setup_ci_ffmpeg import ci_release

TESTS = (
    "tests.test_canvas_process_stream.CanvasProcessStreamTests."
    "test_live_three_input_low_fps_ffmpeg_eof_and_exact_final_frame_count",
    "tests.test_visualizer_streaming.VisualizerStreamingIntegrationTests."
    "test_cancel_while_encoder_reads_keeps_existing_output",
)


DEFAULT_QUEUE_TESTS = TESTS + (
    "tests.test_visualizer_streaming.VisualizerStreamingIntegrationTests."
    "test_final_video_and_audio_match_movie_path",
    "tests.test_canvas_pipe.PipedFinalRenderIntegrationTests."
    "test_piped_base_and_alpha_layer_composite_into_the_final_video",
    "tests.test_canvas_pipe.PipedFinalRenderIntegrationTests."
    "test_cancel_during_live_encode_leaves_no_output",
)


def without_explicit_input_queue(arguments: list[str]) -> list[str]:
    """Experiment only: remove exactly the known rawvideo pipe input prefix."""
    if (len(arguments) < 5 or arguments[:2] != ["-thread_queue_size", "4"]
            or "-i" not in arguments or "-f" not in arguments
            or arguments[arguments.index("-f") + 1] != "rawvideo"):
        raise ValueError("Expected the existing bounded rawvideo input options")
    return arguments[2:]


def queue_options(help_text: str) -> list[str]:
    """Only probe advertised queue-like option names, plus the existing option."""
    names = {"-thread_queue_size"}
    for line in help_text.splitlines():
        match = re.match(r"\s*(-[a-zA-Z0-9_]+)\s", line)
        if match:
            name = match[1]
            if "queue" in name and any(word in name for word in ("input", "demux", "thread")):
                names.add(name)
    return sorted(names)


def run_logged(command: list[str], log: Path, *, timeout: int, env=None) -> dict:
    """Preserve output even when a real test times out; never hide the command."""
    with log.open("wb") as output:
        try:
            process = subprocess.run(command, stdout=output, stderr=subprocess.STDOUT,
                                     timeout=timeout, env=env, check=False)
            return {"command": command, "returncode": process.returncode,
                    "timeout": False, "log": log.name}
        except subprocess.TimeoutExpired:
            return {"command": command, "returncode": None, "timeout": True, "log": log.name}


def test_passed(result: dict, output: str) -> bool:
    # A skipped test is not a successful actual Windows pipe experiment.
    return (result["returncode"] == 0 and not result["timeout"]
            and re.search(r"(?m)^Ran 1 test\b", output) is not None
            and re.search(r"(?m)^OK\s*$", output) is not None)


def run_diagnostic(series: str, output: Path, install_root: Path) -> bool:
    output.mkdir(parents=True, exist_ok=False)
    installer = ManagedFFmpegInstaller(install_root)
    if series == "9.0":
        release = ci_release()
    else:
        release = next((entry for entry in installer.available_releases()
                        if entry.series == series), None)
        if release is None:
            raise RuntimeError(f"No verified FFmpeg {series} candidate in the current catalog")
    installation = installer.install_release(release)
    exe = str(installation.executable)
    report = {"series": series, "release": asdict(release),
              "installed_version": installation.version,
              "executable": exe, "option_probes": [], "tests": []}
    version = run_logged([exe, "-version"], output / "version.txt", timeout=20)
    help_result = run_logged([exe, "-hide_banner", "-h", "full"], output / "help.txt", timeout=30)
    report.update(version=version, help=help_result)
    if version["returncode"] != 0 or help_result["returncode"] != 0:
        (output / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        raise RuntimeError("Could not inspect installed FFmpeg")
    help_text = (output / "help.txt").read_text(encoding="utf-8", errors="replace")
    with TemporaryDirectory(prefix="ffmpeg-queue-probe-") as raw:
        # Finite raw frames isolate option parsing from named-pipe scheduling.
        # The production three-input test below still exercises live EOF.
        fixture = Path(raw) / "frames.raw"
        fixture.write_bytes(bytes([0, 0, 255, 0]) * (16 * 16 * 3))
        for index, option in enumerate([None, *queue_options(help_text)]):
            log = output / f"option-{index}.txt"
            args = [] if option is None else [option, "4"]
            result = run_logged(
                [exe, "-nostdin", "-hide_banner", "-loglevel", "error", *args,
                 "-probesize", "32", "-analyzeduration", "0", "-f", "rawvideo",
                 "-pix_fmt", "bgr0", "-video_size", "16x16", "-framerate", "30",
                 "-i", str(fixture), "-frames:v", "3", "-f", "framemd5", "-"],
                log, timeout=15,
            )
            frame_lines = [line for line in log.read_text(encoding="utf-8", errors="replace").splitlines()
                           if re.match(r"^\s*0,\s*\d+,", line)]
            result.update(option=option, frame_count=len(frame_lines),
                          accepted=result["returncode"] == 0 and len(frame_lines) == 3)
            report["option_probes"].append(result)
    env = {**os.environ, "PLAYLIST_CANVAS_TEST_FFMPEG": exe, "QT_QPA_PLATFORM": "offscreen",
           "QT_FFMPEG_DECODING_HW_DEVICE_TYPES": ","}
    for index, test in enumerate(DEFAULT_QUEUE_TESTS):
        log = output / f"test-{index}.txt"
        result = run_logged([sys.executable, "-m", "unittest", "-v", test], log,
                            timeout=100, env=env)
        result.update(test=test, passed=test_passed(
            result, log.read_text(encoding="utf-8", errors="replace")))
        report["tests"].append(result)
    report["explicit_input_option_accepted"] = any(
        probe["option"] == "-thread_queue_size" and probe["accepted"]
        for probe in report["option_probes"]
    )
    report["compatibility_passed"] = all(test["passed"] for test in report["tests"])
    for test in report["tests"]:
        print(f"FFmpeg {series} production: {test['test'].rsplit('.', 1)[-1]} "
              f"passed={test['passed']}", flush=True)
    # Separate experiment: bypass the production queue choice in these tests.
    report["default_queue_tests"] = []
    for index, test in enumerate(DEFAULT_QUEUE_TESTS):
        log = output / f"default-test-{index}.txt"
        result = run_logged(
            [sys.executable, "-m", "scripts.run_ffmpeg_default_queue_test", test],
            log, timeout=100, env=env,
        )
        log_text = log.read_text(encoding="utf-8", errors="replace")
        result.update(test=test, passed=test_passed(result, log_text))
        report["default_queue_tests"].append(result)
        print(f"FFmpeg {series} default queue: {test.rsplit('.', 1)[-1]} "
              f"passed={result['passed']}", flush=True)
    report["default_queue_experiment_passed"] = all(
        test["passed"] for test in report["default_queue_tests"]
    )
    (output / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"FFmpeg {series}: compatibility_passed={report['compatibility_passed']}", flush=True)
    print(f"FFmpeg {series}: default_queue_experiment_passed="
          f"{report['default_queue_experiment_passed']}", flush=True)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as handle:
            handle.write(f"### FFmpeg {series} queue diagnostic\n\n"
                         f"Production compatibility: **{report['compatibility_passed']}**. "
                         f"Explicit input option accepted: **{report['explicit_input_option_accepted']}**.\n\n"
                         f"Default queue experiment: **{report['default_queue_experiment_passed']}**. "
                         "This is not a production fix or a memory bound guarantee.\n\n")
    return report["compatibility_passed"]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--series", required=True, choices=("9.0", "9.1"))
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--install-root", required=True, type=Path)
    args = parser.parse_args()
    passed = run_diagnostic(args.series, args.output, args.install_root)
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
