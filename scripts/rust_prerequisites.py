"""Rust prerequisites for source debugging and release builds.

Only developer workflows call these checks. PyInstaller-frozen applications
do not call this module or require Rust on end-user computers.
"""

from __future__ import annotations

import hashlib
import importlib
from importlib import metadata
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tomllib


PROJECT_ROOT = Path(__file__).resolve().parents[1]
NATIVE_MODULE = "music_motion_native"
NATIVE_DISTRIBUTION = "music-motion-native"
NATIVE_MANIFEST = PROJECT_ROOT / "native" / "export_analysis" / "Cargo.toml"
PREVIEW_MODULE = "music_motion_preview_engine"
PREVIEW_DISTRIBUTION = "music-motion-preview-engine"
PREVIEW_MANIFEST = PROJECT_ROOT / "native" / "preview_engine" / "Cargo.toml"
GPU_EXPORT_MANIFEST = PROJECT_ROOT / "native" / "gpu_export_core" / "Cargo.toml"
GPU_EXPORT_TARGET = GPU_EXPORT_MANIFEST.parent / "target"
GPU_EXPORT_BIN = "MusicMotionRenderEngine"
GPU_EXPORT_EXECUTABLE = GPU_EXPORT_TARGET / "release" / f"{GPU_EXPORT_BIN}.exe"
REQUIRED_NATIVE_FUNCTIONS = (
    "reduce_spectra", "pcm_rms", "pcm_waveform", "pack_bgr24",
    "process_level_sequence", "process_meter_sequence",
)
if sys.platform == "win32":
    REQUIRED_NATIVE_FUNCTIONS += ("decode_windows_audio",)


class RustPrerequisiteError(RuntimeError):
    """Actionable prerequisite error, before opening a development GUI."""


def require_rust_toolchain() -> dict[str, str]:
    """Require a usable rustc and cargo on PATH; never auto-install Rust."""
    installed: dict[str, str] = {}
    for name in ("rustc", "cargo"):
        executable = shutil.which(name)
        if not executable:
            raise RustPrerequisiteError(
                f"{name} was not found on PATH. Install the stable Rust MSVC "
                "toolchain (https://rustup.rs/), close and reopen the terminal, "
                "then verify 'rustc --version' and 'cargo --version'. "
                "Windows Rust builds also need Visual Studio C++ Build Tools."
            )
        try:
            completed = subprocess.run(
                [executable, "--version"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise RustPrerequisiteError(
                f"Unable to execute {name} --version: {error}. "
                "Check the Rust installation and terminal PATH."
            ) from error
        if completed.returncode != 0:
            raise RustPrerequisiteError(
                f"{name} --version failed: "
                f"{(completed.stderr or completed.stdout).strip()}"
            )
        installed[name] = completed.stdout.strip()
    return installed


def required_native_version(manifest: Path | None = None) -> str:
    """The extension version must match this checkout, not an older wheel."""
    manifest = manifest or NATIVE_MANIFEST
    try:
        return str(tomllib.loads(manifest.read_text(encoding="utf-8"))["package"]["version"])
    except (OSError, KeyError, ValueError) as error:
        raise RustPrerequisiteError(
            f"Could not read Rust package metadata from {manifest}: {error}"
        ) from error


def require_native_extension() -> None:
    """Reject a stale or missing Python extension in the development venv."""
    _require_extension(NATIVE_MODULE, NATIVE_DISTRIBUTION, NATIVE_MANIFEST, REQUIRED_NATIVE_FUNCTIONS)


def require_preview_engine() -> None:
    """The Rust preview engine must match this checkout as well (Windows only)."""
    if sys.platform == "win32":
        _require_extension(PREVIEW_MODULE, PREVIEW_DISTRIBUTION, PREVIEW_MANIFEST, ("PreviewEngine",))


def _require_extension(
    module_name: str, distribution: str, manifest: Path, required: tuple[str, ...],
) -> None:
    expected = required_native_version(manifest)
    command = "python scripts/setup_rust_native.py"
    try:
        actual = metadata.version(distribution)
    except metadata.PackageNotFoundError as error:
        raise RustPrerequisiteError(
            f"Rust extension {distribution} {expected} is not installed "
            f"in this Python environment. Run: {command}"
        ) from error
    if actual != expected:
        raise RustPrerequisiteError(
            f"Installed Rust extension version {actual} does not match the "
            f"checkout version {expected}. Run: {command}"
        )
    try:
        module = importlib.import_module(module_name)
    except (ImportError, OSError) as error:
        raise RustPrerequisiteError(
            f"Rust extension cannot be imported: {error}. Run: {command}"
        ) from error
    missing = [name for name in required if not callable(getattr(module, name, None))]
    if missing:
        raise RustPrerequisiteError(
            f"Rust extension is missing APIs {', '.join(missing)}. Run: {command}"
        )


def gpu_export_source_digest() -> str:
    """SHA-256 of every input that defines the GPU worker binary.

    Covers the manifest, lockfile, build script, branding resources and all files under src/ (Rust, WGSL and
    anything include_str!'d). Line endings are normalized so a Git autocrlf
    checkout does not look like a source change.
    """
    root = GPU_EXPORT_MANIFEST.parent
    inputs = [GPU_EXPORT_MANIFEST, root / "Cargo.lock", root / "build.rs"]
    inputs += sorted(path for path in (root / "src").rglob("*") if path.is_file())
    inputs += sorted(path for path in (root / "resources").rglob("*") if path.is_file())
    digest = hashlib.sha256()
    for path in inputs:
        if not path.is_file():
            continue
        digest.update(path.relative_to(root).as_posix().encode("utf-8") + b"\0")
        data = path.read_bytes()
        # ICO is binary; never normalize byte sequences inside an icon.
        if path.suffix.lower() != ".ico":
            data = data.replace(b"\r\n", b"\n")
        digest.update(data + b"\0")
    return digest.hexdigest()


def _gpu_worker_stamp(source_digest: str) -> dict:
    """Bind the source digest to this exact executable file."""
    stat = GPU_EXPORT_EXECUTABLE.stat()
    return {"source_sha256": source_digest, "size": stat.st_size, "mtime_ns": stat.st_mtime_ns}


def _gpu_worker_stamp_path() -> Path:
    return GPU_EXPORT_EXECUTABLE.with_name(GPU_EXPORT_EXECUTABLE.name + ".source.json")


def gpu_export_worker_is_current(source_digest: str | None = None) -> bool:
    """True only if the executable was built from the current sources."""
    if not GPU_EXPORT_EXECUTABLE.is_file() or GPU_EXPORT_EXECUTABLE.is_symlink():
        return False
    try:
        recorded = json.loads(_gpu_worker_stamp_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return recorded == _gpu_worker_stamp(source_digest or gpu_export_source_digest())


def ensure_gpu_export_worker() -> None:
    """Build a missing or out-of-date Windows GPU worker (developer only).

    A stamp file next to the executable records the source digest it was
    built from, plus the executable's size and mtime. Any Rust/shader/
    manifest change, or an executable replaced by another build, runs
    Cargo again so a stale worker is never used silently. Explicit
    target-dir keeps the result in the location used by the runtime
    resolver, even when the developer has a custom CARGO_TARGET_DIR.
    """
    if sys.platform != "win32":
        return
    source_digest = gpu_export_source_digest()
    if gpu_export_worker_is_current(source_digest):
        return
    command = [
        "cargo", "build", "--release", "--locked",
        "--manifest-path", str(GPU_EXPORT_MANIFEST),
        "--target-dir", str(GPU_EXPORT_TARGET), "--bin", GPU_EXPORT_BIN,
    ]
    if GPU_EXPORT_EXECUTABLE.is_symlink():
        raise RustPrerequisiteError(
            f"GPU export worker must not be a symbolic link: {GPU_EXPORT_EXECUTABLE}. "
            "Remove the link and restart debugging."
        )
    reason = ("missing" if not GPU_EXPORT_EXECUTABLE.is_file()
              else "out of date with Rust sources")
    print(f"[Rust GPU export] Worker {reason}; building release executable...", flush=True)
    try:
        subprocess.run(command, cwd=PROJECT_ROOT, check=True)
    except (OSError, subprocess.CalledProcessError) as error:
        raise RustPrerequisiteError(
            f"GPU export worker build failed: {error}. "
            "Check the Cargo output and Visual Studio C++ Build Tools, then retry. "
            f"Command: {' '.join(command)}"
        ) from error
    if not GPU_EXPORT_EXECUTABLE.is_file() or GPU_EXPORT_EXECUTABLE.is_symlink():
        raise RustPrerequisiteError(
            f"Cargo finished but the GPU export executable is missing or invalid: "
            f"{GPU_EXPORT_EXECUTABLE}. Check the Cargo target configuration."
        )
    # Cargo itself decides what to recompile; the stamp only records that
    # this executable now corresponds to the digested sources.
    _gpu_worker_stamp_path().write_text(
        json.dumps(_gpu_worker_stamp(source_digest)), encoding="utf-8",
    )
    print("[Rust GPU export] Worker ready.", flush=True)


def require_developer_environment(*, require_native: bool = True) -> None:
    """Gate source launches/tests/builds, never packaged end-user execution."""
    require_rust_toolchain()
    if require_native:
        require_native_extension()
        require_preview_engine()


if __name__ == "__main__":
    try:
        require_developer_environment()
    except RustPrerequisiteError as error:
        raise SystemExit(f"[Rust prerequisite] {error}") from error
    print("Rust toolchain and project native extensions are ready.")
