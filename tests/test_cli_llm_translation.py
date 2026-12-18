"""Unit and UI tests for Codex, Claude Code, and Antigravity CLI translation providers."""
from __future__ import annotations

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

from app.dialogs.lyrics_translation_dialog import LyricsTranslationDialog
from app.services.cli_llm_service import (
    CLI_BINARIES,
    cli_models_for_provider,
    probe_cli_provider,
    resolve_cli_executable,
    run_cli_completion,
)
from app.services.lyrics_translation_service import (
    CLI_LLM_PROVIDERS,
    CLOUD_LLM_PROVIDERS,
    PROVIDERS,
    LyricsTranslationService,
    TranslationCancelled,
    TranslationConfig,
    TranslationError,
)
from app.services.translation_connection import available_models
from app.utils.i18n import Translator


class CLILLMServiceTests(unittest.TestCase):
    def test_cli_providers_are_registered_under_cloud_llm(self):
        self.assertEqual(CLI_LLM_PROVIDERS, frozenset({"codex_cli", "claude_cli", "antigravity_cli"}))
        self.assertTrue(CLI_LLM_PROVIDERS <= CLOUD_LLM_PROVIDERS)
        self.assertEqual(PROVIDERS["codex_cli"], "OpenAI · Codex CLI")
        self.assertEqual(PROVIDERS["claude_cli"], "Anthropic · Claude CLI")
        self.assertEqual(PROVIDERS["antigravity_cli"], "Google · Antigravity CLI")
        self.assertEqual(CLI_BINARIES["antigravity_cli"], "agy")

    def test_config_validation_allows_cli_without_api_key_and_rejects_control_chars_in_path(self):
        for provider in ("codex_cli", "claude_cli", "antigravity_cli"):
            TranslationConfig(provider, model="default").validate()
            with self.assertRaises(TranslationError):
                TranslationConfig(provider, model="").validate()
            with self.assertRaises(TranslationError):
                TranslationConfig(provider, model="default", endpoint="bad\npath").validate()

    def test_cli_catalog_refresh_and_fallback(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, {"CODEX_HOME": tmp, "CLAUDE_CONFIG_DIR": tmp}):
            cache = Path(tmp) / "models_cache.json"
            cache.write_text(json.dumps({"models": [
                {"slug": "test-model", "display_name": "Test"},
                {"slug": "private", "visibility": "hide"},
                {"slug": "gpt-5.4"},
            ]}))
            rows = cli_models_for_provider("codex_cli")
            self.assertEqual(rows[1], ("test-model", "Test"))
            self.assertNotIn("private", dict(rows))
            self.assertEqual(len(rows), len(dict(rows)))
            cache.write_text("{")
            self.assertEqual(cli_models_for_provider("codex_cli")[0][0], "default")
            catalog = Path(tmp) / "cache/model-catalog"
            catalog.mkdir(parents=True)
            (catalog / "test.json").write_text(json.dumps({"catalog": {
                "surface": "cc", "config": {"models": [{"id": "claude-test", "name": "Test"}]}
            }}))
            self.assertEqual(cli_models_for_provider("claude_cli")[1], ("claude-test", "Test"))

    def test_resolve_cli_executable_from_path_or_custom_file(self):
        with TemporaryDirectory() as temp:
            custom = Path(temp) / "my_agy.exe"
            custom.write_text("", encoding="utf-8")
            self.assertEqual(resolve_cli_executable("antigravity_cli", str(custom)), str(custom))
        with patch("app.services.cli_llm_service.shutil.which", return_value="C:\\bin\\agy.cmd"):
            self.assertEqual(resolve_cli_executable("antigravity_cli"), "C:\\bin\\agy.cmd")
        with patch("app.services.cli_llm_service.shutil.which", return_value=None):
            with self.assertRaises(TranslationError) as ctx:
                resolve_cli_executable("antigravity_cli")
            self.assertTrue(ctx.exception.fatal)

    def test_codex_cli_builds_exec_command_reads_output_file_and_handles_default_model(self):
        captured = {}

        def fake_runner(cmd, *, stdin_text="", cwd=None, cancel=None, timeout=180):
            captured["cmd"] = cmd
            captured["stdin"] = stdin_text
            captured["cwd"] = cwd
            out_idx = cmd.index("-o") + 1
            Path(cmd[out_idx]).write_text('{"translations":[{"id":0,"text":"안녕"}]}', encoding="utf-8")
            if "--output-schema" in cmd:
                schema_idx = cmd.index("--output-schema") + 1
                captured["schema"] = json.loads(Path(cmd[schema_idx]).read_text(encoding="utf-8"))
            return 0, "", ""

        with patch("app.services.cli_llm_service.resolve_cli_executable", return_value="codex.cmd"):
            result = run_cli_completion(
                TranslationConfig("codex_cli", model="default"),
                None,
                "System rule",
                "User payload",
                output_schema={"type": "object"},
                runner=fake_runner,
            )
        self.assertEqual(result, '{"translations":[{"id":0,"text":"안녕"}]}')
        self.assertEqual(captured["cmd"][:2], ["codex.cmd", "exec"])
        self.assertIn("--ephemeral", captured["cmd"])
        self.assertIn("--skip-git-repo-check", captured["cmd"])
        self.assertNotIn("-m", captured["cmd"])
        self.assertEqual(captured["cmd"][-1], "-")
        self.assertIn("System rule", captured["stdin"])
        self.assertIn("User payload", captured["stdin"])
        self.assertEqual(captured["schema"], {"type": "object"})

        with patch("app.services.cli_llm_service.resolve_cli_executable", return_value="codex.cmd"):
            run_cli_completion(
                TranslationConfig("codex_cli", model="gpt-5.4"),
                None,
                "System rule",
                "User payload",
                runner=fake_runner,
            )
        self.assertIn("-m", captured["cmd"])
        self.assertIn("gpt-5.4", captured["cmd"])

    def test_claude_cli_builds_print_command_and_unwraps_json_envelope(self):
        captured = {}

        def fake_runner(cmd, *, stdin_text="", cwd=None, cancel=None, timeout=180):
            captured["cmd"] = cmd
            captured["stdin"] = stdin_text
            payload = {"type": "result", "is_error": False, "result": '{"translations":[{"id":0,"text":"안녕"}]}'}
            return 0, json.dumps(payload, ensure_ascii=False), ""

        with patch("app.services.cli_llm_service.resolve_cli_executable", return_value="claude.cmd"):
            result = run_cli_completion(
                TranslationConfig("claude_cli", model="sonnet"),
                None,
                "System rule",
                "User payload",
                runner=fake_runner,
            )
        self.assertEqual(result, '{"translations":[{"id":0,"text":"안녕"}]}')
        self.assertEqual(captured["cmd"], [
            "claude.cmd", "-p", "--output-format", "json",
            "--no-session-persistence", "--tools", "", "--model", "sonnet",
        ])

    def test_claude_cli_error_envelope_raises_classified_error(self):
        def fake_runner(cmd, **_kw):
            return 0, json.dumps({"is_error": True, "result": "Not logged in. Run claude auth login."}), ""

        with patch("app.services.cli_llm_service.resolve_cli_executable", return_value="claude.cmd"):
            with self.assertRaises(TranslationError) as ctx:
                run_cli_completion(
                    TranslationConfig("claude_cli", model="default"),
                    None, "Sys", "User", runner=fake_runner,
                )
        self.assertTrue(ctx.exception.fatal)
        self.assertIn("인증", str(ctx.exception))

    def test_antigravity_cli_builds_agy_command_unwraps_response_and_falls_back_without_schema_flag(self):
        calls = []

        def fake_runner(cmd, *, stdin_text="", cwd=None, cancel=None, timeout=180):
            calls.append(cmd)
            if "--json-schema" in cmd:
                return 2, "", "error: unknown flag --json-schema"
            return 0, json.dumps({"status": "SUCCESS", "response": '{"translations":[{"id":0,"text":"안녕"}]}'}), ""

        with patch("app.services.cli_llm_service.resolve_cli_executable", return_value="agy.exe"):
            result = run_cli_completion(
                TranslationConfig("antigravity_cli", model="gemini-4-neon"),
                None,
                "System rule",
                "User payload",
                output_schema={"type": "object"},
                runner=fake_runner,
            )
        self.assertEqual(result, '{"translations":[{"id":0,"text":"안녕"}]}')
        self.assertEqual(len(calls), 2)
        self.assertIn("--json-schema", calls[0])
        self.assertNotIn("--json-schema", calls[1])
        self.assertIn("--model", calls[1])
        self.assertIn("gemini-4-neon", calls[1])

    def test_antigravity_cli_error_status_raises(self):
        def fake_runner(cmd, **_kw):
            return 0, json.dumps({"status": "ERROR", "error": "quota exceeded"}), ""

        with patch("app.services.cli_llm_service.resolve_cli_executable", return_value="agy.exe"):
            with self.assertRaises(TranslationError) as ctx:
                run_cli_completion(
                    TranslationConfig("antigravity_cli", model="default"),
                    None, "Sys", "User", runner=fake_runner,
                )
        self.assertTrue(ctx.exception.fatal)
        self.assertIn("한도", str(ctx.exception))

    def test_probe_cli_provider_and_available_models_skip_api_key_requirement(self):
        seen = []

        def fake_runner(cmd, **_kw):
            seen.append(cmd)
            return 0, "1.0.0\n", ""

        with patch("app.services.cli_llm_service.resolve_cli_executable", return_value="agy.exe"):
            models = probe_cli_provider("antigravity_cli", runner=fake_runner)
        self.assertEqual(seen, [["agy.exe", "--version"]])
        self.assertEqual(models[0][0], "default")
        self.assertIn("gemini-4-neon", [slug for slug, _ in models])

        discovered = available_models(
            lambda *a, **kw: self.fail("HTTP request must not be called for CLI providers"),
            TranslationConfig("codex_cli", model="default"),
            None,
            cli_probe=lambda provider, endpoint, cancel: cli_models_for_provider(provider),
        )
        self.assertIn("gpt-5.4", [slug for slug, _ in discovered])

    def test_translation_service_two_stage_and_fatal_fast_fail_for_all_cli_providers(self):
        cues = [{"text": "Hello\nworld"}, {"text": "Again"}]
        for provider in ("codex_cli", "claude_cli", "antigravity_cli"):
            with self.subTest(provider=provider):
                calls = []

                def fake_cli_runner(config, cancel, instruction, prompt, *, output_schema=None):
                    calls.append((config.provider, config.model, output_schema))
                    if len(calls) == 1:
                        return json.dumps({
                            "plan": {
                                "story": "Greeting", "tone": "warm", "voice": "first person",
                                "style": "natural", "glossary": [], "refrains": [],
                            }
                        })
                    return json.dumps({"translations": [{"id": 1, "text": "다시"}, {"id": 0, "text": "안녕\n세상"}]})

                service = LyricsTranslationService(
                    lambda *a, **kw: self.fail("HTTP must not be called"),
                    cli_runner=fake_cli_runner,
                )
                result = service.translate(cues, TranslationConfig(provider, model="default"))
                self.assertEqual(result, ["안녕\n세상", "다시"])
                self.assertEqual(len(calls), 2)

        # Fatal CLI error in stage 1 (e.g. missing binary / auth) must propagate immediately
        # without invoking the CLI a second time for stage 2.
        fatal_calls = []

        def failing_cli_runner(config, cancel, instruction, prompt, *, output_schema=None):
            fatal_calls.append(config.provider)
            raise TranslationError("CLI not found", fatal=True)

        with self.assertRaises(TranslationError):
            LyricsTranslationService(cli_runner=failing_cli_runner).translate(
                cues, TranslationConfig("antigravity_cli", model="default")
            )
        self.assertEqual(len(fatal_calls), 1)

    def test_same_language_skips_cli_runner(self):
        service = LyricsTranslationService(cli_runner=lambda *a, **kw: self.fail("Must not run CLI"))
        for provider in ("codex_cli", "claude_cli", "antigravity_cli"):
            self.assertEqual(
                service.translate([{"text": "Hello"}], TranslationConfig(provider, source="en", target="en")),
                [""],
            )

    def test_cancelled_before_cli_run_raises_cancelled(self):
        cancel = Event()
        cancel.set()
        service = LyricsTranslationService(cli_runner=lambda *a, **kw: self.fail("Must not run CLI"))
        with self.assertRaises(TranslationCancelled):
            service.translate([{"text": "Hello"}], TranslationConfig("codex_cli", model="default"), cancel=cancel)


class CLILLMDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.settings = QSettings(str(Path(self.temp.name) / "settings.ini"), QSettings.Format.IniFormat)
        self.cues = [{"text": "First verse", "start": 1}, {"text": "Second verse", "start": 4}]
        self.dialogs = []
        self.addCleanup(self.cleanup)

    def cleanup(self):
        for dialog in self.dialogs:
            if getattr(dialog, "worker", None):
                dialog.workflow.cancel()
                self.until(lambda: dialog.worker is None)
            dialog.deleteLater()
        self.app.processEvents()

    def until(self, condition):
        end = time.monotonic() + 4
        while not condition() and time.monotonic() < end:
            self.app.processEvents()
            time.sleep(0.002)
        self.assertTrue(condition())

    def test_cloud_mode_exposes_all_cli_providers_and_configures_ui_controls(self):
        dialog = LyricsTranslationDialog(self.cues, Translator(), settings=self.settings, draft_key="cli-ui")
        self.dialogs.append(dialog)
        services = dialog.service_dialog
        advanced = dialog.advanced_dialog

        providers = [services.provider_combo.itemData(i) for i in range(services.provider_combo.count())]
        for provider in ("codex_cli", "claude_cli", "antigravity_cli"):
            self.assertIn(provider, providers)

        for provider, expected_model in (
            ("codex_cli", "gpt-5.4"),
            ("claude_cli", "sonnet"),
            ("antigravity_cli", "gemini-4-neon"),
        ):
            with self.subTest(provider=provider):
                services.provider_combo.setCurrentIndex(services.provider_combo.findData(provider))
                self.assertTrue(services.key_edit.isHidden())
                self.assertTrue(services.remember_check.isHidden())
                self.assertEqual(services.test_button.text(), "CLI 연결 확인")
                self.assertEqual(services._model_value(), "default")
                self.assertGreaterEqual(services.model_combo.findData(expected_model), 0)
                self.assertFalse(advanced.endpoint_edit.isHidden())
                self.assertIn("CLI 실행 파일 경로", advanced.endpoint_label.text())
                self.assertIn("연결 미확인", dialog.readiness_label.text())

    def test_cli_connection_check_updates_readiness_and_runs_translation_without_api_key(self):
        self.settings.setValue("translation/provider", "antigravity_cli")

        def fake_cli_runner(config, cancel, instruction, prompt, *, output_schema=None):
            if "lyrics" in prompt:
                rows = json.loads(prompt)["lyrics"]
                return json.dumps({"translations": [{"id": r["id"], "text": f"번역 {r['id']}"} for r in rows]})
            return json.dumps({"plan": {"story": "s", "tone": "t", "voice": "v", "style": "st", "glossary": [], "refrains": []}})

        service = LyricsTranslationService(cli_runner=fake_cli_runner)
        dialog = LyricsTranslationDialog(self.cues, Translator(), settings=self.settings, service=service, draft_key="cli-run")
        self.dialogs.append(dialog)
        services = dialog.service_dialog

        with patch("app.services.cli_llm_service.probe_cli_provider",
                   return_value=cli_models_for_provider("antigravity_cli")):
            services.test_button.click()
            self.until(lambda: dialog.worker is None)

        self.assertIn("연결·모델 확인됨", dialog.readiness_label.text())
        dialog.translate_button.click()
        self.until(lambda: dialog.worker is None)
        self.assertEqual(dialog.table.item(0, 3).text(), "번역 0")
        self.assertEqual(dialog.table.item(1, 3).text(), "번역 1")


if __name__ == "__main__":
    unittest.main()
