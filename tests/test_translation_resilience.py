"""A stubborn batch must not strand the rest of a song; cue-boundary slips get one retry."""
from __future__ import annotations

import json
import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from app.services.lyrics_translation_quality import soft_quality_issues
from app.services.lyrics_translation_service import (
    LyricsTranslationService, TranslationConfig, TranslationError,
)

PLAN = {"story": "s", "tone": "t", "voice": "v", "style": "n", "refrains": [], "glossary": []}


def _chat(content: dict) -> dict:
    return {"choices": [{"finish_reason": "stop",
                         "message": {"content": json.dumps(content, ensure_ascii=False)}}]}


class SoftQualityTests(unittest.TestCase):
    def test_overlap_with_neighbouring_cue_is_flagged(self):
        # fromis/DAY6-style slip: the next cue's words were already spent on this one.
        rows = [(5, "오늘을 기다리던 너와"), (6, "만나니까")]
        values = ["Since I met you, who've been waiting for today", "Since I met you"]
        self.assertIn(6, soft_quality_issues(rows, values))
        self.assertEqual(soft_quality_issues(
            rows, ["You, who've been waiting for today", "Now that I've met you"]), {})

    def test_repeated_source_lines_and_short_echoes_are_not_flagged(self):
        rows = [(0, "크리스마스이니까"), (1, "크리스마스 크리스마스")]
        self.assertEqual(soft_quality_issues(rows, ["Because it's Christmas", "Christmas, Christmas"]), {})
        same = [(0, "뚜뚜 뚜뚜"), (1, "뚜뚜 뚜뚜")]
        self.assertEqual(soft_quality_issues(same, ["Doo-doo doo-doo"] * 2), {})

    def test_refrain_variants_sharing_source_words_are_not_flagged(self):
        rows = [(0, "One more sleep (Yeah, yeah)"), (1, "One more sleep")]
        self.assertEqual(soft_quality_issues(rows, ["한 번만 더 자면 (그래, 그래)", "한 번만 더 자면"]), {})

    def test_korean_prohibitive_is_a_negation_for_the_polarity_guard(self):
        from app.services.lyrics_translation_quality import quality_issue
        for text in ("울지 마, 눈사람, 날 이렇게 두고 떠나지 마", "날 떠나지 말아 줘", "떠나지 마요"):
            self.assertIsNone(quality_issue("Don't cry, Snowman, don't leave me this way", text, "en", "ko"))
        self.assertIsNotNone(quality_issue("I don't want you", "난 널 원해", "en", "ko"))

    def test_lost_or_added_parenthetical_is_flagged(self):
        rows = [(0, "새하얀 눈꽃이 피는 (Ooh)"), (1, "함께라 더 빛나")]
        flags = soft_quality_issues(rows, ["Snowflakes bloom", "We shine brighter (together)"])
        self.assertEqual(set(flags), {0, 1})
        self.assertEqual(soft_quality_issues(rows[:1], ["Snowflakes bloom (Ooh)"]), {})


class BatchResilienceTests(unittest.TestCase):
    def setUp(self):
        self.cues = [{"text": f"Hello again number {number}"} for number in range(45)]
        self.config = TranslationConfig("grok", key="k", model="m", source="en", target="ko")

    def _transport(self, *, echo_ids=frozenset(), failures=None):
        calls = []

        def transport(url, body=None, headers=None, **kwargs):
            payload = json.loads(body["messages"][1]["content"])
            if payload.get("stage") == "song_analysis":
                return _chat({"plan": PLAN})
            rows = payload["lyrics"]
            calls.append([row["id"] for row in rows])
            return _chat({"translations": [
                {"id": row["id"], "text": row["text"] if row["id"] in echo_ids
                 else f"번역 {row['id']}"} for row in rows]})
        return transport, calls

    def test_failed_batch_does_not_strand_later_batches(self):
        service_transport, calls = self._transport(echo_ids=set(range(20)))
        events = []
        with self.assertRaises(TranslationError) as raised:
            LyricsTranslationService(service_transport).translate(
                self.cues, self.config, activity=events.append)
        error = raised.exception
        # Rows 21-45 (ids 20-44) were still translated after the first batch failed.
        self.assertEqual(set(error.partial), set(range(20, 45)))
        self.assertTrue(all(error.partial[i] == f"번역 {i}" for i in range(20, 45)))
        self.assertIn("1, 2, 3", str(error))
        done = {e["row"] for e in events if e.get("stage") == "complete"}
        self.assertEqual(done, set(range(20, 45)))
        self.assertTrue(any(call and call[0] >= 40 for call in calls))

    def test_repeated_failures_stop_instead_of_burning_requests(self):
        cues = [{"text": f"Hello again number {number}"} for number in range(120)]
        service_transport, calls = self._transport(echo_ids=set(range(120)))
        with self.assertRaises(TranslationError):
            LyricsTranslationService(service_transport).translate(cues, self.config)
        full_batches = {tuple(call) for call in calls if len(call) == 20}
        self.assertLessEqual(len(full_batches), 3)

    def test_quota_error_still_stops_immediately(self):
        calls = []

        def transport(url, body=None, headers=None, **kwargs):
            payload = json.loads(body["messages"][1]["content"])
            if payload.get("stage") == "song_analysis":
                return _chat({"plan": PLAN})
            calls.append(1)
            raise TranslationError("HTTP 429: Quota")
        with self.assertRaisesRegex(TranslationError, "HTTP 429"):
            LyricsTranslationService(transport).translate(self.cues, self.config)
        self.assertEqual(len(calls), 1)

    def test_cue_boundary_overlap_gets_one_corrective_retry(self):
        cues = [{"text": "오늘을 기다리던 너와"}, {"text": "만나니까"}]
        config = TranslationConfig("grok", key="k", model="m", source="ko", target="en")
        requests = []

        def transport(url, body=None, headers=None, **kwargs):
            payload = json.loads(body["messages"][1]["content"])
            if payload.get("stage") == "song_analysis":
                return _chat({"plan": PLAN})
            requests.append(payload["quality_feedback"])
            if not payload["quality_feedback"]:
                values = ["Since I met you, who've been waiting for today", "Since I met you"]
                return _chat({"translations": [{"id": row["id"], "text": values[row["id"]]}
                                               for row in payload["lyrics"]]})
            fixed = {1: "Now that I've met you"}
            return _chat({"translations": [{"id": row["id"], "text": fixed[row["id"]]}
                                           for row in payload["lyrics"]]})
        result = LyricsTranslationService(transport).translate(cues, config)
        self.assertEqual(result[1], "Now that I've met you")
        self.assertEqual(len(requests), 2)
        self.assertIn("overlaps", requests[1])

    def test_unfixable_soft_flag_is_accepted_not_fatal(self):
        cues = [{"text": "오늘을 기다리던 너와"}, {"text": "만나니까"}]
        config = TranslationConfig("grok", key="k", model="m", source="ko", target="en")

        def transport(url, body=None, headers=None, **kwargs):
            payload = json.loads(body["messages"][1]["content"])
            if payload.get("stage") == "song_analysis":
                return _chat({"plan": PLAN})
            values = ["Since I met you, who've been waiting", "Since I met you"]
            return _chat({"translations": [{"id": row["id"], "text": values[row["id"]]}
                                           for row in payload["lyrics"]]})
        self.assertEqual(LyricsTranslationService(transport).translate(cues, config),
                         ["Since I met you, who've been waiting", "Since I met you"])


if __name__ == "__main__":
    unittest.main()


class CliCallBudgetTests(unittest.TestCase):
    """A CLI turn has a large fixed cost, so a typical song should take one call."""

    def _service(self, cues_count, provider="codex_cli", **config_kwargs):
        calls = []

        def runner(config, cancel, instruction, prompt, *, output_schema=None):
            payload = json.loads(prompt)
            calls.append(payload.get("stage") or "translate")
            if payload.get("stage") == "song_analysis":
                return json.dumps({"plan": PLAN})
            return json.dumps({"translations": [
                {"id": row["id"], "text": f"번역 {row['id']}"} for row in payload["lyrics"]]})
        cues = [{"text": f"Hello again number {number}"} for number in range(cues_count)]
        config = TranslationConfig(provider, model="m", source="en", target="ko", **config_kwargs)
        return LyricsTranslationService(cli_runner=runner), cues, config, calls

    def test_typical_song_is_one_cli_call_without_a_separate_analysis_pass(self):
        service, cues, config, calls = self._service(60)
        self.assertEqual(len(service.translate(cues, config)), 60)
        self.assertEqual(calls, ["translate"])

    def test_long_song_still_uses_analysis_and_few_batches(self):
        service, cues, config, calls = self._service(170)
        service.translate(cues, config)
        self.assertEqual(calls[0], "song_analysis")
        self.assertEqual(calls.count("translate"), 3)

    def test_auto_language_still_runs_the_analysis_pass(self):
        service, cues, config, calls = self._service(
            10, target_languages=("ko", "en"), auto_language=True)
        config = TranslationConfig("codex_cli", model="m", source="auto", target="ko",
                                   target_languages=("ko", "en"), auto_language=True)
        try:
            service.translate(cues, config)
        except TranslationError:
            pass
        self.assertEqual(calls[0], "song_analysis")

    def test_api_providers_keep_small_batches(self):
        calls = []

        def transport(url, body=None, headers=None, **kwargs):
            payload = json.loads(body["messages"][1]["content"])
            if payload.get("stage") == "song_analysis":
                return _chat({"plan": PLAN})
            calls.append(len(payload["lyrics"]))
            return _chat({"translations": [{"id": row["id"], "text": f"번역 {row['id']}"}
                                           for row in payload["lyrics"]]})
        cues = [{"text": f"Hello again number {n}"} for n in range(45)]
        LyricsTranslationService(transport).translate(
            cues, TranslationConfig("grok", key="k", model="m", source="en", target="ko"))
        self.assertEqual(calls, [20, 20, 5])
