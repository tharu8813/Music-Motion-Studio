"""Tests for translation reliability, reasoning effort, Stage 1 auto languages, and batch translation."""
from __future__ import annotations

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

from app.dialogs.batch_lyrics_translation_dialog import BatchLyricsTranslationDialog
from app.dialogs.lyrics_translation_dialog import LyricsTranslationDialog
from app.models.playlist import PlaylistTrack
from app.services.cli_llm_service import (
    _extract_antigravity_output,
    _extract_claude_output,
    run_cli_completion,
)
from app.services.lyrics_translation_prompt import extract_json_object
from app.services.lyrics_translation_quality import quality_issue
from app.services.lyrics_translation_service import (
    LyricsTranslationService,
    TranslationConfig,
    TranslationError,
    approved_translation,
)
from app.utils.i18n import Translator


PLAN = {
    "story": "Song story",
    "tone": "warm",
    "voice": "first person",
    "style": "natural",
    "refrains": [],
    "glossary": [],
}


class TranslationReliabilityTests(unittest.TestCase):
    def test_antigravity_cli_extracts_structured_output_over_prose_and_strips_logs(self):
        noisy_stdout = (
            "\x1b[33mWarning: telemetry disabled\x1b[0m\n"
            + json.dumps({
                "status": "SUCCESS",
                "response": "Here is the translated JSON for your lyrics.",
                "structured_output": {"translations": [{"id": 0, "text": "Hello world"}]},
            })
            + "\nDone.\n"
        )
        extracted = _extract_antigravity_output(noisy_stdout)
        self.assertEqual(json.loads(extracted), {"translations": [{"id": 0, "text": "Hello world"}]})

    def test_antigravity_cli_passes_prompt_via_p_flag_and_falls_back_to_file_for_large_prompts(self):
        captured = []

        def fake_runner(cmd, *, stdin_text="", cwd=None, cancel=None, timeout=180):
            captured.append((cmd, stdin_text, (Path(cwd) / "translation_request.txt").read_text(encoding="utf-8")
                             if cwd and (Path(cwd) / "translation_request.txt").is_file() else ""))
            return 0, json.dumps({"status": "SUCCESS", "structured_output": {"translations": [{"id": 0, "text": "Hi"}]}}), ""

        with patch("app.services.cli_llm_service.resolve_cli_executable", return_value="agy.exe"):
            run_cli_completion(
                TranslationConfig("antigravity_cli", model="gemini-4-hydrogen"),
                None, "System rule", '{"lyrics":[{"id":0,"text":"안녕"}]}', runner=fake_runner,
            )
        cmd, stdin_val, req_file = captured[-1]
        self.assertEqual(stdin_val, "")
        self.assertEqual(cmd[-2], "-p")
        self.assertIn("System rule", cmd[-1])
        self.assertIn("안녕", cmd[-1])
        self.assertEqual(req_file, "")

        # Oversized prompt falls back to translation_request.txt in isolated workdir.
        huge_prompt = '{"lyrics":[{"id":0,"text":"' + ("가" * 25000) + '"}]}'
        with patch("app.services.cli_llm_service.resolve_cli_executable", return_value="agy.exe"):
            run_cli_completion(
                TranslationConfig("antigravity_cli", model="gemini-4-hydrogen"),
                None, "System rule", huge_prompt, runner=fake_runner,
            )
        cmd2, stdin_val2, req_file2 = captured[-1]
        self.assertEqual(stdin_val2, "")
        self.assertIn("translation_request.txt", cmd2[-1])
        self.assertIn("System rule", req_file2)
        self.assertIn("가" * 100, req_file2)

    def test_claude_cli_extracts_structured_output_with_noisy_logs(self):
        noisy = "Loading...\n" + json.dumps({
            "type": "result",
            "is_error": False,
            "structured_output": {"translations": [{"id": 0, "text": "안녕"}]},
            "result": "Translated.",
        })
        extracted = _extract_claude_output(noisy)
        self.assertEqual(json.loads(extracted), {"translations": [{"id": 0, "text": "안녕"}]})

    def test_extract_json_object_handles_preamble_fences_and_think_tags(self):
        raw_fenced = 'Sure! Here is the result:\n```json\n{"translations":[{"id":0,"text":"Hi"}]}\n```\nHope this helps!'
        self.assertEqual(extract_json_object(raw_fenced, required_key="translations"),
                         {"translations": [{"id": 0, "text": "Hi"}]})
        raw_think = '<think>Analyzing lyrics...\n{"draft": 1}</think>\n{"translations":[{"id":0,"text":"안녕"}]}'
        self.assertEqual(extract_json_object(raw_think, required_key="translations"),
                         {"translations": [{"id": 0, "text": "안녕"}]})

    def test_string_int_ids_and_source_text_echo_are_accepted_while_bools_rejected(self):
        cues = [{"text": "Hello"}, {"text": "World"}]

        def cli_runner(config, cancel, instruction, prompt, *, output_schema=None):
            data = json.loads(prompt)
            if data.get("stage") == "song_analysis":
                return json.dumps({"plan": PLAN})
            return 'Here you go:\n{"translations":[{"id":"0","source_text":"Hello","text":"안녕"},{"id":"1","text":"세상"}]}'

        result = LyricsTranslationService(cli_runner=cli_runner).translate(
            cues, TranslationConfig("antigravity_cli", source="en", target="ko", model="gemini-4-hydrogen")
        )
        self.assertEqual(result, ["안녕", "세상"])

    def test_cloud_partial_missing_rows_are_recovered_via_targeted_split(self):
        cues = [{"text": f"Line {i}"} for i in range(6)]
        calls = []

        def cli_runner(config, cancel, instruction, prompt, *, output_schema=None):
            data = json.loads(prompt)
            if data.get("stage") == "song_analysis":
                return json.dumps({"plan": PLAN})
            ids = [row["id"] for row in data["lyrics"]]
            calls.append(ids)
            if len(ids) == 6:
                # Omit row 5 twice so format_retry triggers partial split recovery.
                return json.dumps({"translations": [
                    {"id": i, "text": f"번역 {i}"} for i in ids if i != 5
                ]})
            return json.dumps({"translations": [
                {"id": i, "text": f"번역 {i}"} for i in ids
            ]})

        result = LyricsTranslationService(cli_runner=cli_runner).translate(
            cues, TranslationConfig("antigravity_cli", source="en", target="ko", model="gemini-4-hydrogen")
        )
        self.assertEqual(result, [f"번역 {i}" for i in range(6)])
        # Full batch twice (initial + format_retry), then targeted retry for only missing row [5].
        self.assertEqual(calls, [[0, 1, 2, 3, 4, 5], [0, 1, 2, 3, 4, 5], [5]])

    def test_cloud_diagnostic_is_emitted_on_failure_with_key_redaction(self):
        events = []
        secret = "sk-test-secret-999"

        def transport(url, body=None, headers=None, **kwargs):
            return f"broken response containing {secret}"

        with self.assertRaises(TranslationError):
            LyricsTranslationService(transport).translate(
                [{"text": "Hello"}],
                TranslationConfig("openai", source="en", target="ko", model="gpt-5", key=secret),
                activity=events.append,
            )
        diagnostics = [e for e in events if e["stage"] == "diagnostic"]
        self.assertTrue(diagnostics)
        self.assertTrue(all(secret not in d["raw"] for d in diagnostics))
        self.assertTrue(all("[REDACTED]" in d["raw"] for d in diagnostics))

    def test_kpop_english_lines_and_vocal_fillers_are_not_false_positives_in_ko_to_en(self):
        for line in ("Ooh yeah", "La la la", "I love you", "Baby tonight"):
            self.assertIsNone(quality_issue(line, "", "ko", "en"))
            self.assertIsNone(quality_issue(line, line, "ko", "en"))
        # Korean lines and unknown Latin words in auto->en remain flagged.
        self.assertIsNotNone(quality_issue("사랑해", "", "ko", "en"))
        self.assertIsNotNone(quality_issue("Hola", "", "auto", "en"))

    def test_single_english_word_in_korean_song_is_not_a_quality_failure(self):
        for line in ('"Hm?"', "Celebrate", '"Yeah"'):
            self.assertIsNone(quality_issue(line, "", "ko", "en"))
            self.assertIsNone(quality_issue(line, line, "ko", "en"))


class ReasoningEffortTests(unittest.TestCase):
    def test_cli_providers_pass_effort_flags_and_fallback_when_rejected(self):
        for provider, expected_flag, expected_val in (
            ("antigravity_cli", "--effort", "high"),
            ("claude_cli", "--effort", "high"),
            ("codex_cli", "-c", "model_reasoning_effort=high"),
        ):
            with self.subTest(provider=provider):
                cmds = []

                def fake_runner(cmd, *, stdin_text="", cwd=None, cancel=None, timeout=180):
                    cmds.append(cmd)
                    if expected_flag in cmd:
                        return 2, "", f"unknown flag {expected_flag}"
                    if provider == "codex_cli":
                        out_idx = cmd.index("-o") + 1
                        Path(cmd[out_idx]).write_text('{"translations":[{"id":0,"text":"안녕"}]}', encoding="utf-8")
                        return 0, "", ""
                    if provider == "claude_cli":
                        return 0, json.dumps({"is_error": False, "result": '{"translations":[{"id":0,"text":"안녕"}]}'}), ""
                    return 0, json.dumps({"status": "SUCCESS", "structured_output": {"translations": [{"id": 0, "text": "안녕"}]}}), ""

                with patch("app.services.cli_llm_service.resolve_cli_executable", return_value="cli.exe"):
                    out = run_cli_completion(
                        TranslationConfig(provider, model="default", reasoning_effort="high"),
                        None, "Sys", "User", runner=fake_runner,
                    )
                self.assertIn("안녕", out)
                self.assertEqual(len(cmds), 2)
                self.assertIn(expected_flag, cmds[0])
                self.assertIn(expected_val, cmds[0])
                self.assertNotIn(expected_flag, cmds[1])
                if provider == "antigravity_cli":
                    self.assertEqual(cmds[0][-2], "-p")

    def test_api_providers_apply_reasoning_effort_and_fallback_on_400(self):
        # OpenAI API
        seen_openai = []

        def openai_transport(url, body=None, headers=None, **kwargs):
            seen_openai.append(json.loads(json.dumps(body)))
            if "reasoning" in body:
                raise TranslationError("HTTP 400: unsupported reasoning")
            data = json.loads(body["input"][0]["content"])
            if data.get("stage") == "song_analysis":
                return json.dumps({"plan": PLAN})
            return json.dumps({"translations": [{"id": 0, "text": "안녕"}]})

        res = LyricsTranslationService(openai_transport).translate(
            [{"text": "Hello"}],
            TranslationConfig("openai", source="en", target="ko", model="gpt-5", key="k", reasoning_effort="medium"),
        )
        self.assertEqual(res, ["안녕"])
        self.assertEqual(seen_openai[0]["reasoning"], {"effort": "medium"})
        self.assertNotIn("reasoning", seen_openai[1])

        # Ollama enables think=True when explicit reasoning effort is selected
        seen_ollama = []

        def ollama_transport(url, body=None, headers=None, **kwargs):
            seen_ollama.append(json.loads(json.dumps(body)))
            data = json.loads(body["messages"][1]["content"])
            content = json.dumps({"plan": PLAN} if data.get("stage") == "song_analysis"
                                 else {"translations": [{"id": 0, "text": "안녕"}]})
            return {"done": True, "done_reason": "stop", "message": {"content": content}}

        res = LyricsTranslationService(ollama_transport).translate(
            [{"text": "Hello"}],
            TranslationConfig("ollama", source="en", target="ko", model="qwen3:8b",
                              endpoint="http://localhost:11434/v1", reasoning_effort="high"),
        )
        self.assertEqual(res, ["안녕"])
        self.assertIs(seen_ollama[0]["think"], True)
        self.assertGreaterEqual(seen_ollama[0]["options"]["num_predict"], 8192)


class AutoLanguageAndBatchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.settings = QSettings(str(Path(self.temp.name) / "settings.ini"), QSettings.Format.IniFormat)
        self.dialogs = []
        self.addCleanup(self.cleanup)

    def cleanup(self):
        for dialog in self.dialogs:
            dialog.deleteLater()
        self.app.processEvents()

    def until(self, condition, timeout=5.0):
        end = time.monotonic() + timeout
        while not condition() and time.monotonic() < end:
            self.app.processEvents()
            time.sleep(0.005)
        self.assertTrue(condition())

    def test_stage1_auto_language_resolution_with_multiple_targets(self):
        events = []
        stage2_payloads = []

        def cli_runner(config, cancel, instruction, prompt, *, output_schema=None):
            data = json.loads(prompt)
            if data.get("stage") == "song_analysis":
                self.assertTrue(data.get("auto_language"))
                self.assertEqual(data.get("target_language_candidates"), ["ko", "en"])
                return json.dumps({"plan": {
                    **PLAN,
                    "detected_source_language": "ko",
                    "selected_target_language": "en",
                }})
            stage2_payloads.append(data)
            return json.dumps({"translations": [{"id": 0, "text": "I love you"}]})

        service = LyricsTranslationService(cli_runner=cli_runner)
        result = service.translate(
            [{"text": "사랑해"}],
            TranslationConfig(
                "antigravity_cli", source="auto", target="auto",
                model="gemini-4-hydrogen", target_languages=("ko", "en"), auto_language=True,
            ),
            activity=events.append,
        )
        self.assertEqual(result, ["I love you"])
        self.assertEqual(service.last_resolved_languages, ("ko", "en"))
        self.assertEqual(stage2_payloads[0]["source_language"], "ko")
        self.assertEqual(stage2_payloads[0]["target_language"], "en")
        self.assertTrue(any(
            e.get("stage") == "language_resolved" and e["source"] == "ko" and e["target"] == "en"
            for e in events
        ))

    def test_auto_language_falls_back_deterministically_when_stage1_fails(self):
        def cli_runner(config, cancel, instruction, prompt, *, output_schema=None):
            data = json.loads(prompt)
            if data.get("stage") == "song_analysis":
                return "not json"
            if data["target_language"] == "en":
                return json.dumps({"translations": [{"id": 0, "text": "Hello"}]})
            return json.dumps({"translations": [{"id": 0, "text": "안녕"}]})

        service = LyricsTranslationService(cli_runner=cli_runner)
        cfg = TranslationConfig(
            "antigravity_cli", source="auto", target="auto",
            model="gemini-4-hydrogen", target_languages=("ko", "en"), auto_language=True,
        )
        self.assertEqual(service.translate([{"text": "안녕하세요"}], cfg), ["Hello"])
        self.assertEqual(service.last_resolved_languages, ("ko", "en"))
        self.assertEqual(service.translate([{"text": "Hello world"}], cfg), ["안녕"])
        self.assertEqual(service.last_resolved_languages, ("en", "ko"))

    def test_single_dialog_persists_reasoning_effort_and_multi_target_candidates(self):
        self.settings.setValue("translation/provider", "antigravity_cli")
        dialog = LyricsTranslationDialog(
            [{"text": "사랑해"}], Translator(), settings=self.settings, draft_key="auto-ui",
        )
        self.dialogs.append(dialog)
        idx = dialog.reasoning_combo.findData("high")
        self.assertGreaterEqual(idx, 0)
        dialog.reasoning_combo.setCurrentIndex(idx)
        dialog.set_selected_target_languages(["ko", "en"])
        dialog.auto_language_check.setChecked(True)
        cfg = dialog._config()
        self.assertEqual(cfg.reasoning_effort, "high")
        self.assertTrue(cfg.auto_language)
        self.assertEqual(cfg.target_languages, ("ko", "en"))
        dialog._save_settings()

        reopened = LyricsTranslationDialog(
            [{"text": "사랑해"}], Translator(), settings=self.settings, draft_key="auto-ui-2",
        )
        self.dialogs.append(reopened)
        self.assertEqual(reopened._config().reasoning_effort, "high")
        self.assertTrue(reopened._config().auto_language)
        self.assertEqual(reopened._config().target_languages, ("ko", "en"))

    def test_batch_lyrics_translation_dialog_translates_and_applies_multiple_tracks(self):
        self.settings.setValue("translation/provider", "antigravity_cli")
        self.settings.setValue("translation/config/antigravity_cli/model", "gemini-4-hydrogen")
        tracks = [
            PlaylistTrack("a.mp3", "Korean Song", lyrics=[{"start": 0, "end": 2, "text": "사랑해"}]),
            PlaylistTrack("b.mp3", "English Song", lyrics=[{"start": 0, "end": 2, "text": "Good morning"}]),
            PlaylistTrack("c.mp3", "Instrumental", lyrics=[]),
        ]

        def cli_runner(config, cancel, instruction, prompt, *, output_schema=None):
            data = json.loads(prompt)
            if data.get("stage") == "song_analysis":
                first_text = data["full_song"]["cues"][0]["text"]
                if "사랑" in first_text:
                    return json.dumps({"plan": {**PLAN, "detected_source_language": "ko", "selected_target_language": "en"}})
                return json.dumps({"plan": {**PLAN, "detected_source_language": "en", "selected_target_language": "ko"}})
            if data["target_language"] == "en":
                return json.dumps({"translations": [{"id": 0, "text": "I love you"}]})
            return json.dumps({"translations": [{"id": 0, "text": "좋은 아침"}]})

        applied = {}
        service = LyricsTranslationService(cli_runner=cli_runner)
        dialog = BatchLyricsTranslationDialog(
            tracks, Translator(), settings=self.settings, service=service,
            on_apply=lambda tid, cues: applied.__setitem__(tid, cues),
        )
        self.dialogs.append(dialog)
        dialog.set_selected_target_languages(["ko", "en"])
        dialog.auto_language_check.setChecked(True)
        dialog._start_batch()
        self.until(lambda: dialog.worker is None)

        self.assertEqual(len(dialog.results), 2)
        self.assertEqual(dialog.table.item(0, 3).text(), "ko → en")
        self.assertEqual(dialog.table.item(1, 3).text(), "en → ko")
        dialog._apply_results()
        self.assertEqual(approved_translation(applied[tracks[0].id][0]), "I love you")
        self.assertEqual(applied[tracks[0].id][0]["translation"]["language"], "en")
        self.assertEqual(approved_translation(applied[tracks[1].id][0]), "좋은 아침")
        self.assertEqual(applied[tracks[1].id][0]["translation"]["language"], "ko")
        self.assertNotIn(tracks[2].id, applied)


if __name__ == "__main__":
    unittest.main()
