from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/windows-installer-acceptance.yml"
SCRIPT = ROOT / "scripts/verify_installer_upgrade_smoke.ps1"


class PreviousInstallerUpgradeContractTests(unittest.TestCase):
    def test_published_installer_version_is_pinned_before_execution(self) -> None:
        workflow = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("/releases/download/1.4.0.1/Music.Motion.Studio-1.4.0.1-setup.exe", workflow)
        self.assertIn("4e62606f43b9c1d551cef585640ac286577154ca1f1a4e68b56b6f1edaf11563", workflow)
        self.assertIn("Get-FileHash -LiteralPath $download -Algorithm SHA256", workflow)
        self.assertIn("if ($actualSha256 -ne $expectedSha256)", workflow)
        self.assertIn("- 'scripts/verify_installer_upgrade_smoke.ps1'", workflow)
        self.assertIn("- 'tests/test_installer_upgrade_contract.py'", workflow)
        self.assertIn("-PreviousSetupPath $env:MMS_PREVIOUS_INSTALLER", workflow)
        self.assertIn("-ExpectedPreviousVersion '1.4.0.1'", workflow)
        self.assertIn("-ExpectedCurrentVersion $currentVersion", workflow)
        self.assertIn("from app import __version__", workflow)
        self.assertNotIn("/releases/download/1.4.0.0/", workflow)

    def test_upgrade_runs_only_on_disposable_runner_and_checks_preservation(self) -> None:
        script = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("$env:CI -ne 'true'", script)
        self.assertIn("$env:RUNNER_TEMP", script)
        self.assertIn("$env:GITHUB_RUN_ID", script)
        self.assertIn("Expected published $ExpectedPreviousVersion launcher", script)
        self.assertIn("if ($previousFileVersion -ne $ExpectedPreviousVersion)", script)
        self.assertIn("if ($upgradedVersion -ne $ExpectedCurrentVersion)", script)
        self.assertIn("ValidatePattern", script)
        self.assertIn("Upgrade deleted a user-owned marker", script)
        self.assertIn("Uninstall deleted a user-owned marker", script)
        self.assertIn("verify_distribution.py", script)
        self.assertIn("Registry::HKEY_CLASSES_ROOT\\PlaylistCanvas.Project\\shell\\open\\command", script)
        self.assertIn("--smoke-test", script)

    def test_installers_verify_content_and_stale_runtime_not_only_file_presence(self) -> None:
        for name in ("verify_installer_smoke.ps1", "verify_installer_upgrade_smoke.ps1"):
            with self.subTest(script=name):
                script = (ROOT / "scripts" / name).read_text(encoding="utf-8")
                self.assertIn("$markerHashes[$marker] = (Get-FileHash", script)
                self.assertIn("-ne $markerHashes[$marker]", script)
                self.assertIn("ci-obsolete-runtime-marker.txt", script)
                self.assertIn("if (Test-Path -LiteralPath $stalePayload)", script)
                self.assertIn("retained obsolete managed runtime payload", script)
        upgrade = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("Upgrade modified a user-owned marker", upgrade)
        self.assertIn("Uninstall modified a user-owned marker", upgrade)
        self.assertIn("Upgrade did not retain the stable .pvsproj ProgID", upgrade)
        self.assertIn("Upgraded uninstall left a file association", upgrade)
        reinstall = (ROOT / "scripts/verify_installer_smoke.ps1").read_text(encoding="utf-8")
        self.assertIn("Confirm-PreservedMarkers -Phase 'In-place reinstall'", reinstall)
        self.assertIn("Confirm-PreservedMarkers -Phase 'Uninstallation'", reinstall)


    def test_installer_checks_installed_engine_branding_and_frozen_resolver(self):
        for name in ("verify_installer_smoke.ps1", "verify_installer_upgrade_smoke.ps1"):
            with self.subTest(script=name):
                script = (ROOT / "scripts" / name).read_text(encoding="utf-8")
                self.assertIn(r"$installedWorker = Join-Path $installDir '_internal\native\MusicMotionRenderEngine.exe'", script)
                self.assertIn("'verify_render_engine_branding.ps1') -Executable $installedWorker", script)
        branding = (ROOT / "scripts/verify_render_engine_branding.ps1").read_text(encoding="utf-8")
        self.assertIn("if (-not ('RenderEngineResourceCheck' -as [type]))", branding)
        main = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn('Path(sys._MEIPASS) / "native" / NATIVE_EXECUTABLE', main)
        self.assertIn("if resolve_native_executable() != expected:", main)


if __name__ == "__main__":
    unittest.main()
