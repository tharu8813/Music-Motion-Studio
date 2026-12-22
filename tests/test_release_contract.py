from __future__ import annotations

from pathlib import Path
import re
import unittest

from app import __version__
from app.utils.subprocess_utils import hidden_process_kwargs


ROOT = Path(__file__).resolve().parents[1]


class ReleaseContractTests(unittest.TestCase):
    def test_installer_sources_only_the_packaged_distribution(self) -> None:
        installer = (ROOT / "setup.iss").read_text(encoding="utf-8")
        # Inno predefines SourcePath as the script directory. Reusing it as
        # an override accidentally includes the repository and virtualenv.
        self.assertNotIn("#ifndef SourcePath", installer)
        self.assertIn('#define AppSourcePath "dist\\Music Motion Studio"', installer)
        self.assertIn('#define MyAppURL "https://github.com/tharu8813/Music-Motion-Studio"', installer)
        self.assertIn('Source: "{#AppSourcePath}\\*";', installer)

    def test_pyinstaller_does_not_bundle_development_ffmpeg(self) -> None:
        specification = (ROOT / "playlist_canvas.spec").read_text(encoding="utf-8")
        self.assertNotIn("bundled_ffmpeg", specification)
        self.assertIn("app_icon.ico", specification)
        self.assertIn('name="Music Motion Studio"', specification)
        self.assertIn('"sitecustomize", "usercustomize"', specification)

    def test_every_ffmpeg_subprocess_uses_hidden_window_options(self) -> None:
        paths = (
            "app/ffmpeg/managed_installer.py",
            "app/renderer/ffmpeg_renderer.py",
            "app/renderer/native_ffmpeg_encoder.py",
            "app/renderer/python_visualizer.py",
            "app/services/playlist_service.py",
            "app/dialogs/settings_dialog.py",
        )
        for relative_path in paths:
            source = (ROOT / relative_path).read_text(encoding="utf-8")
            process_calls = source.count("subprocess.run(") + source.count("subprocess.Popen(")
            self.assertGreater(process_calls, 0, relative_path)
            self.assertEqual(
                source.count("hidden_process_kwargs()"), process_calls, relative_path
            )

    def test_windows_hidden_process_options_disable_console_windows(self) -> None:
        options = hidden_process_kwargs()
        self.assertIn("creationflags", options)
        self.assertIn("startupinfo", options)
        self.assertNotEqual(int(options["creationflags"]), 0)
        startup_info = options["startupinfo"]
        self.assertNotEqual(startup_info.dwFlags, 0)  # type: ignore[attr-defined]

    def test_gitignore_keeps_runtime_ffmpeg_source_tracked(self) -> None:
        ignore_file = (ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("/ffmpeg/", ignore_file.splitlines())
        self.assertNotIn("ffmpeg/", ignore_file.splitlines())

    def test_release_icon_exists(self) -> None:
        icon = ROOT / "app" / "resources" / "app_icon.ico"
        self.assertTrue(icon.is_file())
        self.assertGreater(icon.stat().st_size, 1_000)

    def test_project_file_icon_exists(self) -> None:
        png = ROOT / "app" / "resources" / "project_file_icon.png"
        icon = ROOT / "app" / "resources" / "project_file_icon.ico"
        self.assertTrue(png.is_file())
        self.assertGreater(png.stat().st_size, 1_000)
        self.assertTrue(icon.is_file())
        self.assertGreater(icon.stat().st_size, 1_000)

    def test_windows_icons_have_native_small_and_high_dpi_sizes(self) -> None:
        from PySide6.QtGui import QIcon
        from PySide6.QtWidgets import QApplication
        application = QApplication.instance() or QApplication([])
        self.assertIsNotNone(application)
        expected = {16, 20, 24, 32, 40, 48, 64, 96, 128, 256}
        for name in ("app_icon", "project_file_icon"):
            with self.subTest(name=name):
                icon = QIcon(str(ROOT / "app/resources" / f"{name}.ico"))
                self.assertEqual({size.width() for size in icon.availableSizes()}, expected)
                for size in expected:
                    self.assertFalse(icon.pixmap(size, size).isNull())

    def test_noncommercial_license_is_applied_to_repository_build_and_installer(self) -> None:
        license_path = ROOT / "LICENSE.txt"
        license_text = license_path.read_text(encoding="utf-8")
        specification = (ROOT / "playlist_canvas.spec").read_text(encoding="utf-8")
        installer = (ROOT / "setup.iss").read_text(encoding="utf-8")
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("Playlist Canvas Source-Available Noncommercial Share-Alike License 1.0", license_text)
        self.assertIn("Noncommercial Software Modification and Distribution", license_text)
        self.assertIn("Same License and Source Availability", license_text)
        self.assertIn("Ownership and Use of Output", license_text)
        self.assertIn("Attribution for Output is optional", license_text)
        self.assertIn("이 영상은 Playlist Canvas를 이용해 제작되었습니다.", license_text)
        self.assertIn("https://github.com/tharu8813/Playlist-Canvas", license_text)
        self.assertIn('project_root / "LICENSE.txt"', specification)
        self.assertIn('#define LicenseFilePath "LICENSE.txt"', installer)
        self.assertIn('Source: "LICENSE.txt"; DestDir: "{app}"', installer)
        self.assertIn("Source-Available Noncommercial Share-Alike License 1.0", readme)
        self.assertIn("선택 사항이며 라이선스 의무가 아닙니다", readme)
        self.assertIn("이 영상은 Music Motion Studio를 이용해 제작되었습니다.", readme)

    def test_release_version_uses_four_numeric_parts(self) -> None:
        parts = __version__.split(".")
        self.assertEqual(len(parts), 4)
        self.assertTrue(all(part.isdigit() for part in parts))

    def test_current_version_has_korean_release_notes(self) -> None:
        notes = ROOT / "docs" / "releases" / f"{__version__}.md"
        self.assertTrue(notes.is_file(), f"Missing release notes: {notes.name}")
        content = notes.read_text(encoding="utf-8")
        self.assertIn(f"# Music Motion Studio {__version__}", content)
        self.assertIn("## 설치 및 호환성", content)

    def test_windows_and_python_packaging_versions_are_synchronized(self) -> None:
        parts = ", ".join(__version__.split("."))
        version_info = (ROOT / "windows_version_info.txt").read_text(
            encoding="utf-8"
        )
        packaging = (ROOT / "PACKAGING.md").read_text(encoding="utf-8")
        installer = (ROOT / "setup.iss").read_text(encoding="utf-8")
        lock_file = (ROOT / "requirements-lock.txt").read_text(encoding="utf-8")
        self.assertIn(f"filevers=({parts})", version_info)
        self.assertIn(f"prodvers=({parts})", version_info)
        self.assertIn('StringStruct("FileVersion", "' + __version__ + '")', version_info)
        self.assertIn(f'#define MyAppVersion "{__version__}"', installer)
        self.assertIn(f'#define MyAppFileVersion "{__version__}"', installer)
        self.assertIn("Python 3.14", packaging)
        self.assertIn("python314.dll", packaging)
        self.assertIn("Python 3.14", lock_file.splitlines()[0])
        self.assertNotIn("python312.dll", packaging)

    def test_ci_uses_the_documented_python_runtime(self) -> None:
        version = (ROOT / ".python-version").read_text(encoding="utf-8").strip()
        workflow = (ROOT / ".github/workflows/deployment.yml").read_text(encoding="utf-8")
        packaging = (ROOT / "PACKAGING.md").read_text(encoding="utf-8")
        lock_file = (ROOT / "requirements-lock.txt").read_text(encoding="utf-8")
        self.assertIn("python-version-file: '.python-version'", workflow)
        self.assertIn(f"Python {version}", packaging)
        self.assertIn(f"CPython {version}", lock_file)

    def test_documented_setup_names_and_badge_match_the_app_version(self) -> None:
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        packaging = (ROOT / "PACKAGING.md").read_text(encoding="utf-8")
        setup_names = re.findall(r"Music Motion Studio-([\d.]+)-setup\.exe", readme + packaging)
        self.assertTrue(setup_names)
        self.assertEqual(set(setup_names), {__version__})
        self.assertIn(f"Music Motion Studio-{__version__}-setup.exe", readme)
        self.assertNotIn(f"Music.Motion.Studio-{__version__}-setup.exe", readme)
        self.assertIn(f"badge/version-{__version__}-", readme)

    def test_release_lock_pins_every_package_the_spec_bundles(self) -> None:
        specification = (ROOT / "playlist_canvas.spec").read_text(encoding="utf-8")
        declared = re.search(r"AUTOMIX_PACKAGES = \(([^)]*)\)", specification)
        self.assertIsNotNone(declared)
        modules = [*re.findall(r'"([\w.]+)"', declared.group(1)), "onnxruntime", "numpy"]
        self.assertIn("sonara", modules)  # the parse found the real list
        # import name -> pip name; Windows builds use the DirectML runtime.
        distributions = {"sklearn": "scikit-learn", "onnxruntime": "onnxruntime-directml"}
        pinned = {
            line.split("==")[0].strip().lower().replace("_", "-")
            for line in (ROOT / "requirements-lock.txt").read_text(encoding="utf-8").splitlines()
            if "==" in line and not line.lstrip().startswith("#")
        }
        missing = [
            module for module in modules
            if distributions.get(module, module).lower().replace("_", "-") not in pinned
        ]
        self.assertEqual(missing, [])

    def test_release_workflows_use_node24_official_actions(self) -> None:
        # Node.js 20 actions on Windows runners emit deprecation warnings.
        # v6 official actions use Node.js 24 on GitHub-hosted runners.
        for relative_path in (
            ".github/workflows/deployment.yml",
            ".github/workflows/windows-installer-acceptance.yml",
        ):
            with self.subTest(workflow=relative_path):
                workflow = (ROOT / relative_path).read_text(encoding="utf-8")
                for action in ("checkout", "setup-python", "upload-artifact"):
                    self.assertIn(f"actions/{action}@v6", workflow)
                for stale_action in (
                    "actions/checkout@v4",
                    "actions/setup-python@v5",
                    "actions/upload-artifact@v4",
                ):
                    self.assertNotIn(stale_action, workflow)

    def test_all_github_workflows_use_supported_node24_official_actions(self) -> None:
        # Guard workflow_dispatch-only benchmarks too: their Node.js 20
        # deprecation warnings are invisible to the default PR matrix.
        workflow_paths = sorted((ROOT / ".github/workflows").glob("*.yml"))
        self.assertGreater(len(workflow_paths), 2)
        for path in workflow_paths:
            with self.subTest(workflow=path.name):
                content = path.read_text(encoding="utf-8")
                for action in ("checkout", "setup-python", "upload-artifact"):
                    for version in re.findall(r"actions/" + action + r"@v(\d+)", content):
                        self.assertEqual(
                            int(version), 6,
                            f"{path.name}: actions/{action}@v{version} must use Node.js 24",
                        )

    def test_windows_ci_cancels_only_superseded_pull_request_runs(self) -> None:
        for relative_path in (
            ".github/workflows/deployment.yml",
            ".github/workflows/windows-installer-acceptance.yml",
        ):
            with self.subTest(workflow=relative_path):
                workflow = (ROOT / relative_path).read_text(encoding="utf-8")
                self.assertIn("concurrency:", workflow)
                self.assertIn("github.workflow", workflow)
                self.assertIn("github.event.pull_request.number || github.run_id", workflow)
                self.assertIn("cancel-in-progress: ${{ github.event_name == 'pull_request' }}", workflow)

    def test_installer_registers_pvsproj_file_association(self) -> None:
        installer = (ROOT / "setup.iss").read_text(encoding="utf-8")
        self.assertIn("ChangesAssociations=yes", installer)
        self.assertIn('Software\\Classes\\.pvsproj', installer)
        self.assertIn('ValueData: "PlaylistCanvas.Project"', installer)
        self.assertIn('PlaylistCanvas.Project\\DefaultIcon', installer)
        self.assertIn('#define ProjectIconPath "app\\resources\\project_file_icon.ico"', installer)
        self.assertIn('DestName: "project_file_icon.ico"', installer)
        self.assertIn('ValueData: "{app}\\project_file_icon.ico,0"', installer)
        self.assertIn('PlaylistCanvas.Project\\shell\\open\\command', installer)
        self.assertIn('""%1""', installer)
        self.assertIn('Applications\\{#PreviousAppName}.exe"; Flags: deletekey', installer)

    def test_renaming_keeps_upgrade_identity_and_preserves_existing_shortcuts(self) -> None:
        installer = (ROOT / "setup.iss").read_text(encoding="utf-8")
        self.assertIn('{{28b780ab-d9ec-420a-88d8-17d364505722}', installer)
        self.assertIn('UsePreviousAppDir=yes', installer)
        self.assertIn('UsePreviousGroup=no', installer)
        # A previous desktop link must be remembered before InstallDelete removes it.
        self.assertIn('function InitializeSetup(): Boolean;', installer)
        self.assertIn('HadDesktopShortcut :=', installer)
        self.assertIn('Result := HadDesktopShortcut and', installer)
        # Retire obsolete binaries and PyInstaller runtime, but never remove
        # the whole application directory or purge per-user settings.
        self.assertIn('Type: files; Name: "{app}\\{#PreviousAppName}.exe"', installer)
        self.assertIn('Type: filesandordirs; Name: "{app}\\_internal"; Check: IsExistingManagedInstallation', installer)
        self.assertIn("function IsExistingManagedInstallation(): Boolean;", installer)
        self.assertIn("integrity.json", installer)
        self.assertNotIn('Type: filesandordirs; Name: "{app}"', installer)

    def test_updates_use_program_files_and_only_restart_after_success(self) -> None:
        installer = (ROOT / "setup.iss").read_text(encoding="utf-8")
        self.assertIn("PrivilegesRequired=admin", installer)
        self.assertIn(r"DefaultDirName={commonpf}\{#MyAppName}", installer)
        self.assertNotIn("UnInstallOldVersion", installer)
        self.assertNotIn("taskkill", installer)
        self.assertIn("WaitForSingleObject(ParentHandle, 250)", installer)
        self.assertIn("for Poll := 1 to 480 do", installer)
        self.assertIn("UpdatePreparationPage.Show", installer)
        self.assertIn("WizardForm.Show", installer)
        self.assertIn("UpdatePreparationPage.Hide", installer)
        self.assertIn("Flags: nowait runasoriginaluser; Check: IsAutomaticUpdate", installer)
        self.assertIn("--resume-update", installer)
        self.assertIn("{param:UPDATEREADY|}", installer)
        self.assertIn("SaveStringToFile(ReadyPath", installer)
        self.assertNotIn('Type: filesandordirs; Name: "{app}"', installer)
        self.assertIn('Type: dirifempty; Name: "{app}"', installer)

    def test_stuck_updater_never_terminates_an_unverified_process(self) -> None:
        installer = (ROOT / "setup.iss").read_text(encoding="utf-8")
        # This is an *installer-side* fix for a running 1.4.0.1 editor.
        # No PID from command-line input is trusted without an image-path check.
        self.assertIn("QueryFullProcessImageNameW", installer)
        self.assertIn("function IsExpectedUpdateEditor(ProcessHandle: THandle)", installer)
        self.assertIn("ExpandConstant('{app}\\{#MyAppExeName}')", installer)
        self.assertIn("IsExpectedUpdateEditor(ParentHandle)", installer)
        self.assertIn("IsExpectedUpdateEditor(TerminateHandle)", installer)
        self.assertIn("FileExists(RecoveryPath)", installer)
        self.assertIn("if Poll = 60 then begin", installer)
        self.assertIn("MB_YESNO or MB_DEFBUTTON2", installer)
        self.assertIn("TerminateProcess(TerminateHandle, 1)", installer)
        self.assertIn("WaitForSingleObject(ParentHandle, 5000)", installer)
        self.assertIn("Result := CustomMessage('UpdateStuckEditorFailed')", installer)
        self.assertNotIn("taskkill", installer)

    def test_installer_ci_verifies_exact_association_and_uninstall_cleanup(self) -> None:
        script = (ROOT / "scripts/verify_installer_smoke.ps1").read_text(encoding="utf-8")
        # Registry association must target the *actual* temporary installed EXE,
        # not just any command line containing an application-like filename.
        self.assertIn("$expectedOpenCommand = ", script)
        self.assertIn("[System.StringComparison]::OrdinalIgnoreCase", script)
        self.assertIn("Uninstallation left a file association", script)
        self.assertIn("Registry::HKEY_CLASSES_ROOT\\PlaylistCanvas.Project\\shell\\open\\command", script)
        self.assertIn("restricted to disposable GitHub Actions Windows runners", script)

    def test_reinstall_clears_the_shipped_payload_and_checks_deletion(self) -> None:
        installer = (ROOT / "setup.iss").read_text(encoding="utf-8")
        delete_entries = installer.split("[InstallDelete]", 1)[1].split("[Registry]", 1)[0]
        for filename in ("_internal", "{#MyAppExeName}", "integrity.json", "project_file_icon.ico", "LICENSE.txt"):
            with self.subTest(filename=filename):
                entry = next(line for line in delete_entries.splitlines() if f'Name: "{{app}}\\{filename}"' in line)
                self.assertIn("Check: IsExistingManagedInstallation", entry)
                self.assertIn(f"AfterInstall: VerifyOldFileRemoved('{filename}')", entry)


if __name__ == "__main__":
    unittest.main()
