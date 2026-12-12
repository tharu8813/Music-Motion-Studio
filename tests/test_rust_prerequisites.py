"""Contract for mandatory Rust prerequisites in developer-only workflows."""

from __future__ import annotations

from contextlib import ExitStack
from importlib import metadata
from types import SimpleNamespace
from pathlib import Path
from tempfile import TemporaryDirectory
import subprocess
import sys
import runpy
import unittest
from unittest.mock import patch

from scripts import rust_prerequisites as req


class RustPrerequisiteTests(unittest.TestCase):
    def test_missing_rustc_blocks_source_debugging_and_builds(self):
        with patch.object(req.shutil, "which", return_value=None):
            with self.assertRaisesRegex(req.RustPrerequisiteError, "rustc"):
                req.require_rust_toolchain()

    def test_missing_cargo_is_rejected(self):
        with patch.object(req.shutil, "which", side_effect=[
            "C:/cargo/rustc.exe", None,
        ]), patch.object(req.subprocess, "run", return_value=subprocess.CompletedProcess(
            args=["rustc", "--version"], returncode=0, stdout="rustc 1.90.0", stderr="",
        )):
            with self.assertRaisesRegex(req.RustPrerequisiteError, "cargo"):
                req.require_rust_toolchain()

    def test_rustc_failure_is_rejected(self):
        with patch.object(req.shutil, "which", return_value="rustc"), patch.object(
            req.subprocess, "run", return_value=subprocess.CompletedProcess(
                args=[], returncode=1, stdout="", stderr="invalid toolchain"
            )
        ):
            with self.assertRaisesRegex(req.RustPrerequisiteError, "invalid toolchain"):
                req.require_rust_toolchain()

    def test_valid_toolchain_passes(self):
        with patch.object(req.shutil, "which", side_effect=["rustc", "cargo"]), patch.object(
            req.subprocess, "run", side_effect=[
                subprocess.CompletedProcess(["rustc"], 0, "rustc 1.90.0", ""),
                subprocess.CompletedProcess(["cargo"], 0, "cargo 1.90.0", ""),
            ],
        ):
            self.assertEqual(set(req.require_rust_toolchain()), {"cargo", "rustc"})

    def test_missing_or_outdated_native_module_blocks_developer_launch(self):
        expected = req.required_native_version()
        with patch.object(req.metadata, "version", side_effect=metadata.PackageNotFoundError()):
            with self.assertRaisesRegex(req.RustPrerequisiteError, "setup_rust_native.py"):
                req.require_native_extension()
        with patch.object(req.metadata, "version", return_value="0.0.0"):
            with self.assertRaisesRegex(req.RustPrerequisiteError, "does not match"):
                req.require_native_extension()
        mocked = SimpleNamespace(reduce_spectra=lambda: None, pcm_rms=lambda: None)
        with patch.object(req.metadata, "version", return_value=expected), patch.object(
            req.importlib, "import_module", return_value=mocked
        ):
            with self.assertRaisesRegex(req.RustPrerequisiteError, "pcm_waveform"):
                req.require_native_extension()

    def test_matching_wheel_and_api_pass(self):
        expected = req.required_native_version()
        mocked = SimpleNamespace(**{name: (lambda: None) for name in req.REQUIRED_NATIVE_FUNCTIONS})
        with patch.object(req.metadata, "version", return_value=expected), patch.object(
            req.importlib, "import_module", return_value=mocked
        ):
            req.require_native_extension()

    def test_main_script_exits_before_loading_qt_when_rust_is_absent(self):
        with patch.object(
            req, "require_developer_environment",
            side_effect=req.RustPrerequisiteError("rustc missing"),
        ), patch.object(sys, "frozen", False, create=True):
            with self.assertRaisesRegex(SystemExit, "rustc missing"):
                runpy.run_path(str(req.PROJECT_ROOT / "main.py"), run_name="__main__")

    def test_gpu_worker_is_not_required_on_non_windows(self):
        with patch.object(req.sys, "platform", "linux"), patch.object(req.subprocess, "run") as run:
            req.ensure_gpu_export_worker()
            run.assert_not_called()

    @staticmethod
    def _crate(root: Path) -> Path:
        """A minimal fake GPU crate: manifest, lockfile and one source file."""
        (root / "src").mkdir()
        (root / "Cargo.toml").write_bytes(b"[package]\nname = \"worker\"\n")
        (root / "Cargo.lock").write_bytes(b"version = 4\n")
        (root / "src" / "main.rs").write_bytes(b"fn main() {}\n")
        return root / "Cargo.toml"

    def _worker(self, directory, build=None):
        """Patch the worker paths into a temp crate; return (exe, run mock)."""
        root = Path(directory)
        manifest = self._crate(root)
        executable = root / "worker.exe"

        def default_build(*args, **kwargs):
            executable.write_bytes(b"built")
        stack = ExitStack()
        stack.enter_context(patch.object(req.sys, "platform", "win32"))
        stack.enter_context(patch.object(req, "GPU_EXPORT_MANIFEST", manifest))
        stack.enter_context(patch.object(req, "GPU_EXPORT_EXECUTABLE", executable))
        run = stack.enter_context(patch.object(req.subprocess, "run", side_effect=build or default_build))
        self.addCleanup(stack.close)
        return root, executable, run

    def test_current_gpu_worker_skips_cargo(self):
        with TemporaryDirectory() as directory:
            _, executable, run = self._worker(directory)
            req.ensure_gpu_export_worker()
            self.assertEqual(run.call_count, 1)
            self.assertTrue(req.gpu_export_worker_is_current())
            req.ensure_gpu_export_worker()
            self.assertEqual(run.call_count, 1)

    def test_existing_worker_without_source_stamp_is_rebuilt_once(self):
        # A worker from before stamps existed, or built by hand with cargo,
        # cannot be proven current: Cargo runs (a no-op if it was) and stamps.
        with TemporaryDirectory() as directory:
            _, executable, run = self._worker(directory)
            executable.write_bytes(b"older")
            self.assertFalse(req.gpu_export_worker_is_current())
            req.ensure_gpu_export_worker()
            req.ensure_gpu_export_worker()
            self.assertEqual(run.call_count, 1)

    def test_changed_rust_shader_or_manifest_rebuilds_stale_worker(self):
        with TemporaryDirectory() as directory:
            root, _, run = self._worker(directory)
            req.ensure_gpu_export_worker()
            for path, content in (
                (root / "src" / "main.rs", b"fn main() { println!(); }\n"),
                (root / "src" / "shader.wgsl", b"// new shader\n"),
                (root / "Cargo.lock", b"version = 4\n# bumped\n"),
            ):
                with self.subTest(path=path.name):
                    path.write_bytes(content)
                    self.assertFalse(req.gpu_export_worker_is_current())
                    calls = run.call_count
                    req.ensure_gpu_export_worker()
                    self.assertEqual(run.call_count, calls + 1)
                    self.assertTrue(req.gpu_export_worker_is_current())

    def test_changed_binary_icon_invalidates_gpu_worker_stamp(self):
        with TemporaryDirectory() as directory:
            root, _, run = self._worker(directory)
            resources = root / "resources"
            resources.mkdir()
            icon = resources / "render_engine.ico"
            icon.write_bytes(b"icon\r\n")
            req.ensure_gpu_export_worker()
            icon.write_bytes(b"icon\n")
            self.assertFalse(req.gpu_export_worker_is_current())
            req.ensure_gpu_export_worker()
            self.assertEqual(run.call_count, 2)

    def test_replaced_executable_is_not_trusted_by_old_stamp(self):
        with TemporaryDirectory() as directory:
            _, executable, run = self._worker(directory)
            req.ensure_gpu_export_worker()
            executable.write_bytes(b"copied from another checkout")
            self.assertFalse(req.gpu_export_worker_is_current())
            req.ensure_gpu_export_worker()
            self.assertEqual(run.call_count, 2)

    def test_line_ending_only_checkout_differences_keep_the_digest(self):
        with TemporaryDirectory() as directory:
            root, _, _ = self._worker(directory)
            before = req.gpu_export_source_digest()
            source = root / "src" / "main.rs"
            source.write_bytes(source.read_bytes().replace(b"\n", b"\r\n"))
            self.assertEqual(req.gpu_export_source_digest(), before)

    def test_build_failure_leaves_no_current_stamp(self):
        with TemporaryDirectory() as directory:
            _, executable, run = self._worker(directory)
            req.ensure_gpu_export_worker()
            (Path(directory) / "src" / "main.rs").write_bytes(b"broken")
            run.side_effect = subprocess.CalledProcessError(1, "cargo")
            with self.assertRaisesRegex(req.RustPrerequisiteError, "build failed"):
                req.ensure_gpu_export_worker()
            self.assertFalse(req.gpu_export_worker_is_current())

    def test_missing_gpu_worker_is_built_in_expected_target_directory(self):
        with TemporaryDirectory() as directory:
            executable = Path(directory) / "worker.exe"
            def build(*args, **kwargs):
                executable.touch()
            with (
                patch.object(req.sys, "platform", "win32"),
                patch.object(req, "GPU_EXPORT_EXECUTABLE", executable),
                patch.object(req.subprocess, "run", side_effect=build) as run,
            ):
                req.ensure_gpu_export_worker()
                run.assert_called_once_with([
                    "cargo", "build", "--release", "--locked",
                    "--manifest-path", str(req.GPU_EXPORT_MANIFEST),
                    "--target-dir", str(req.GPU_EXPORT_TARGET), "--bin", req.GPU_EXPORT_BIN,
                ], cwd=req.PROJECT_ROOT, check=True)

    def test_export_rebuilds_stale_checkout_worker_but_not_explicit_one(self):
        from app.renderer import native_project_export as export
        with (
            patch.object(export.sys, "frozen", False, create=True),
            patch.object(req, "require_developer_environment"),
            patch.object(req, "ensure_gpu_export_worker") as ensure,
            patch("PySide6.QtWidgets.QApplication.instance", return_value=None),
        ):
            for checkout_worker, expected in ((True, 1), (False, 0)):
                ensure.reset_mock()
                with self.assertRaises(export.RenderError):  # no QApplication
                    export._require_developer_runtime(checkout_worker=checkout_worker)
                self.assertEqual(ensure.call_count, expected)
            ensure.side_effect = req.RustPrerequisiteError("GPU export worker build failed")
            with self.assertRaisesRegex(export.RenderError, "build failed"):
                export._require_developer_runtime()

    def test_gpu_worker_build_failure_or_missing_output_is_reported(self):
        with TemporaryDirectory() as directory:
            executable = Path(directory) / "worker.exe"
            with (
                patch.object(req.sys, "platform", "win32"),
                patch.object(req, "GPU_EXPORT_EXECUTABLE", executable),
                patch.object(req.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "cargo")),
            ):
                with self.assertRaisesRegex(req.RustPrerequisiteError, "build failed"):
                    req.ensure_gpu_export_worker()
            with (
                patch.object(req.sys, "platform", "win32"),
                patch.object(req, "GPU_EXPORT_EXECUTABLE", executable),
                patch.object(req.subprocess, "run"),
            ):
                with self.assertRaisesRegex(req.RustPrerequisiteError, "missing or invalid"):
                    req.ensure_gpu_export_worker()

    def test_main_script_checks_gpu_worker_before_loading_qt(self):
        with (
            patch.object(req, "require_developer_environment") as prerequisites,
            patch.object(req, "ensure_gpu_export_worker",
                         side_effect=req.RustPrerequisiteError("GPU worker build failed")) as worker,
            patch.object(sys, "frozen", False, create=True),
        ):
            with self.assertRaisesRegex(SystemExit, "GPU worker build failed"):
                runpy.run_path(str(req.PROJECT_ROOT / "main.py"), run_name="__main__")
            prerequisites.assert_called_once_with()
            worker.assert_called_once_with()

    def test_test_runner_returns_error_when_rust_is_absent(self):
        from scripts import run_tests
        with patch.object(
            req, "require_developer_environment",
            side_effect=req.RustPrerequisiteError("cargo missing"),
        ), patch.object(sys, "argv", ["run_tests.py"]):
            self.assertEqual(run_tests.main(), 2)

    def test_check_can_be_used_for_toolchain_only(self):
        with patch.object(req, "require_rust_toolchain") as rust, patch.object(
            req, "require_native_extension"
        ) as native:
            req.require_developer_environment(require_native=False)
            rust.assert_called_once_with()
            native.assert_not_called()


if __name__ == "__main__":
    unittest.main()
