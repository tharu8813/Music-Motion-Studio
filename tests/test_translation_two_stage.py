"""Two-stage LLM lyrics translation: whole-song context, fallbacks, and cancellation."""
import json
import unittest

from app.services.lyrics_translation_service import (
    LyricsTranslationService, TranslationConfig, TranslationCancelled, TranslationError,
)


PLAN = {
    "story": "A changing relationship", "tone": "bittersweet to hopeful",
    "voice": "first-person, addressee unclear", "style": "natural and faithful",
    "refrains": ["Still here"], "glossary": [{"source": "Still here", "target": "여전히 여기"}],
}


class TwoStageTranslationTests(unittest.TestCase):
    def test_full_song_analyzed_once_then_shared_between_bounded_batches(self):
        cues = [{"text": "Still here" if i in (0, 20) else f"Verse line {i}"}
                for i in range(25)]
        requests, events = [], []

        def transport(url, body=None, headers=None, **kwargs):
            data = json.loads(body["input"][0]["content"])
            requests.append(data)
            if data.get("stage") == "song_analysis":
                return json.dumps({"plan": PLAN})
            return json.dumps({"translations": [
                {"id": row["id"], "text": f"번역 {row['id']}"} for row in data["lyrics"]
            ]})

        config = TranslationConfig("chatgpt", model="model", key="test")
        results = LyricsTranslationService(transport).translate(cues, config, activity=events.append)
        self.assertEqual(len(requests), 3)  # one plan, two small translation batches
        self.assertEqual(requests[0]["stage"], "song_analysis")
        self.assertEqual(len(requests[0]["full_song"]["cues"]), len(cues))
        self.assertEqual([len(r["lyrics"]) for r in requests[1:]], [20, 5])
        self.assertTrue(all(r["translation_plan"] == PLAN for r in requests[1:]))
        self.assertEqual(results[20], "번역 20")
        self.assertEqual([e["stage"] for e in events if e["stage"].startswith("planning")],
                         ["planning", "planning_complete"])
        self.assertEqual(requests[2]["context_only"]["reference_translations"],
                         [{"id": 0, "source_text": "Still here", "text": "번역 0"}])

    def test_selective_translation_still_analyzes_every_original_cue(self):
        cues = [{"text": f"Source {i}"} for i in range(6)]
        requests = []

        def transport(url, body=None, headers=None, **kwargs):
            data = json.loads(body["input"][0]["content"])
            requests.append(data)
            if data.get("stage") == "song_analysis":
                return json.dumps({"plan": PLAN})
            return json.dumps({"translations": [
                {"id": row["id"], "text": "완료"} for row in data["lyrics"]
            ]})

        output = LyricsTranslationService(transport).translate(
            cues, TranslationConfig("chatgpt", model="model", key="test"), selected_rows=[2, 5])
        self.assertEqual([row["id"] for row in requests[0]["full_song"]["cues"]], list(range(6)))
        self.assertEqual([row["id"] for row in requests[1]["lyrics"]], [2, 5])
        self.assertEqual(output, ["", "", "완료", "", "", "완료"])

    def test_selective_retranslation_uses_nearest_existing_exact_refrain_as_reference_only(self):
        refrain = "We keep the rhythm burning through the night"
        cues = [{"text": refrain if i in (0, 12, 24, 30) else f"Verse line {i}"}
                for i in range(31)]
        requests = []
        def transport(url, body=None, headers=None, **kwargs):
            data = json.loads(body["input"][0]["content"])
            requests.append(data)
            if data.get("stage") == "song_analysis":
                return json.dumps({"plan": PLAN})
            return json.dumps({"translations": [{"id": row["id"], "text": "밤새 리듬을 이어가"}
                                                for row in data["lyrics"]]})

        existing = {0: "먼 옛 후렴", 12: "교체할 초안", 24: "가까운 승인 후렴",
                    30: "마지막 후렴", 11: "다른 원문 번역", "invalid": "ignore"}
        before = dict(existing)
        output = LyricsTranslationService(transport).translate(
            cues, TranslationConfig("chatgpt", model="model", key="test"),
            selected_rows=[12], existing_translations=existing)
        # Equal-distance candidates 0 and 24 select the earlier one.
        self.assertEqual(requests[1]["context_only"]["reference_translations"],
                         [{"id": 0, "source_text": refrain, "text": "먼 옛 후렴"}])
        self.assertEqual(output[12], "밤새 리듬을 이어가")
        self.assertTrue(all(not value for i, value in enumerate(output) if i != 12))
        self.assertEqual(existing, before)
        requests.clear()
        output = LyricsTranslationService(transport).translate(
            cues, TranslationConfig("chatgpt", model="model", key="test"),
            selected_rows=[12], existing_translations={24: "뒤쪽 승인 후렴", 12: "교체할 초안"})
        self.assertEqual(requests[1]["context_only"]["reference_translations"],
                         [{"id": 24, "source_text": refrain, "text": "뒤쪽 승인 후렴"}])
        self.assertEqual(requests[1]["context_only"]["previous_translations"], [])
        self.assertEqual(output[12], "밤새 리듬을 이어가")

    def test_completed_refrain_reference_takes_priority_over_existing_draft(self):
        refrain = "We keep the rhythm burning through the night"
        cues = [{"text": refrain if i in (0, 20, 24) else f"Verse line {i}"}
                for i in range(25)]
        requests = []
        def transport(url, body=None, headers=None, **kwargs):
            data = json.loads(body["input"][0]["content"])
            if data.get("stage") == "song_analysis":
                return json.dumps({"plan": PLAN})
            requests.append(data)
            return json.dumps({"translations": [
                {"id": row["id"], "text": "밤새 리듬을 이어가" if row["id"] == 0 else f"번역 {row['id']}"}
                for row in data["lyrics"]]})
        # 21 selected rows produce a second batch containing cue 20.
        output = LyricsTranslationService(transport).translate(
            cues, TranslationConfig("chatgpt", model="model", key="test"),
            selected_rows=list(range(21)), existing_translations={24: "예전 승인 후렴"})
        self.assertEqual(requests[0]["context_only"]["reference_translations"],
                         [{"id": 24, "source_text": refrain, "text": "예전 승인 후렴"}])
        self.assertEqual(requests[1]["context_only"]["reference_translations"],
                         [{"id": 0, "source_text": refrain, "text": "밤새 리듬을 이어가"}])
        self.assertEqual(output[20], output[0])
        self.assertEqual(output[24], "")

    def test_oversized_unselected_cue_does_not_block_selective_translation(self):
        long_text = "x" * 4001
        cues = [{"text": long_text}, {"text": "Hello", "start": 2.0}]
        requests = []
        def transport(url, body=None, headers=None, **kwargs):
            data = json.loads(body["input"][0]["content"])
            requests.append(data)
            if data.get("stage") == "song_analysis":
                return json.dumps({"plan": PLAN})
            return json.dumps({"translations": [{"id": 1, "text": "안녕"}]})
        service = LyricsTranslationService(transport)
        config = TranslationConfig("chatgpt", model="model", key="test")
        self.assertEqual(service.translate(cues, config, selected_rows=[1]), ["", "안녕"])
        self.assertEqual(requests[0]["full_song"]["cues"][0]["text"], long_text)
        self.assertEqual(requests[1]["lyrics"], [{"id": 1, "text": "Hello"}])
        self.assertEqual(cues[1]["start"], 2.0)
        requests.clear()
        for selection in (None, [0], [0, 1]):
            with self.subTest(selection=selection), self.assertRaisesRegex(TranslationError, "row 1 exceeds"):
                service.translate(cues, config, selected_rows=selection)
        self.assertEqual(requests, [])

    def test_local_long_single_cue_is_isolated_without_truncating_or_changing_ids(self):
        text = ("We keep walking through the night. " * 70).strip()
        self.assertGreater(len(text), 1200)
        self.assertLess(len(text), 4000)
        cues = [{"text": "Hello"}, {"text": text}, {"text": "Goodbye"}]
        requests = []
        def transport(url, body=None, headers=None, **kwargs):
            data = json.loads(body["messages"][1]["content"])
            if data.get("stage") == "song_analysis":
                result = {"plan": PLAN}
            else:
                requests.append(data["lyrics"])
                result = {"translations": [{"id": row["id"], "text": "번역"} for row in data["lyrics"]]}
            return {"done": True, "done_reason": "stop", "message": {"content": json.dumps(result)}}
        config = TranslationConfig("ollama", source="en", target="ko", model="model",
                                   endpoint="http://localhost:11434/v1")
        self.assertEqual(LyricsTranslationService(transport).translate(cues, config), ["번역"] * 3)
        self.assertEqual(requests, [[{"id": 0, "text": "Hello"}],
                                    [{"id": 1, "text": text}],
                                    [{"id": 2, "text": "Goodbye"}]])

    def test_invalid_analysis_falls_back_to_song_context_without_losing_rows(self):
        events, requests = [], []

        def transport(url, body=None, headers=None, **kwargs):
            data = json.loads(body["input"][0]["content"])
            requests.append(data)
            if data.get("stage") == "song_analysis":
                return '{"plan":{}}'
            return json.dumps({"translations": [{"id": 0, "text": "번역"}]})

        output = LyricsTranslationService(transport).translate(
            [{"text": "Original"}], TranslationConfig("chatgpt", model="model", key="test"),
            activity=events.append)
        self.assertEqual(output, ["번역"])
        self.assertIsNone(requests[1]["translation_plan"])
        self.assertEqual(requests[1]["song_context"]["coverage"], "full")
        self.assertIn("planning_fallback", [event["stage"] for event in events])

    def test_cancel_during_analysis_prevents_all_translation_batches(self):
        calls = []
        def transport(url, body=None, headers=None, **kwargs):
            calls.append(body)
            raise TranslationCancelled()
        with self.assertRaises(TranslationCancelled):
            LyricsTranslationService(transport).translate(
                [{"text": "Original"}], TranslationConfig("chatgpt", model="model", key="test"))
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
