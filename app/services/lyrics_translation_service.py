"""Translation adapters and detached, explicitly reviewed lyric translations.

No provider credentials belong in a project. Network calls are made only by the
translation dialog's worker, never by playback or export.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field, replace
from http.client import HTTPException
import json
import re
from threading import Event
import unicodedata
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from app.services.lyrics_translation_schema import schema_for_prompt
from app.services.lyrics_translation_quality import (
    normalized_source, quality_issue, rolling_translation_memory, soft_quality_issues,
    stable_refrain_sources,
)
from app.services.lyrics_translation_prompt import (
    build_translation_prompt, build_song_analysis_prompt, extract_json_object, parse_song_analysis,
    lyric_text, neighboring_context, reference_translations, resolve_auto_languages,
    whole_song_context, LOCAL_SONG_CONTEXT_MAX_CHARS, SONG_CONTEXT_MAX_CHARS,
)


PROVIDERS = {
    "chatgpt": "OpenAI · ChatGPT",
    "openai": "OpenAI · API",
    "codex_cli": "OpenAI · Codex CLI",
    "claude": "Anthropic · Claude",
    "claude_cli": "Anthropic · Claude CLI",
    "gemini": "Google · Gemini",
    "antigravity_cli": "Google · Antigravity CLI",
    "grok": "xAI · Grok",
    "ollama": "Ollama",
    "lmstudio": "LM Studio",
    "local_nmt": "Argos · Local translation",
}
LOCAL_LLM_PROVIDERS = frozenset({"ollama", "lmstudio"})
CLI_LLM_PROVIDERS = frozenset({"codex_cli", "claude_cli", "antigravity_cli"})
CLOUD_LLM_PROVIDERS = frozenset({
    "chatgpt", "openai", "codex_cli", "claude", "claude_cli", "gemini", "antigravity_cli", "grok",
})
LLM_PROVIDERS = CLOUD_LLM_PROVIDERS | LOCAL_LLM_PROVIDERS
LOCAL_PROVIDERS = frozenset({"ollama", "lmstudio", "local_nmt"})
MAX_RESPONSE = 8 * 1024 * 1024
# Local 14B+ models may need minutes to load and generate an entire lyric batch.
# Cloud requests keep the shorter limit.
LOCAL_LLM_TRANSLATION_TIMEOUT = 240

REASONING_EFFORT_LEVELS: tuple[tuple[str, str, str], ...] = (
    ("default", "기본값 (모델 기본)", "Default (model default)"),
    ("none", "끔 / 최소 (None)", "Off / None"),
    ("low", "낮음 (Low)", "Low"),
    ("medium", "보통 (Medium)", "Medium"),
    ("high", "높음 (High)", "High"),
    ("xhigh", "매우 높음 (Extra High)", "Extra High"),
)
VALID_REASONING_EFFORTS = frozenset(slug for slug, _, _ in REASONING_EFFORT_LEVELS)


def reasoning_effort_choices(*, korean: bool = True) -> list[tuple[str, str]]:
    """Return (slug, localized_label) choices for reasoning effort controls."""
    return [(slug, ko if korean else en) for slug, ko, en in REASONING_EFFORT_LEVELS]


class TranslationError(ValueError):
    """Translation error with validated rows that survived a partial batch."""

    def __init__(self, message, *, partial=None, diagnosed=False, fatal=False):
        super().__init__(message)
        self.partial = partial or {}
        self.diagnosed = diagnosed
        self.fatal = fatal


MAX_CONSECUTIVE_BATCH_FAILURES = 3
# A CLI turn carries a large fixed overhead (agent prompt, tool definitions), so
# fewer, larger requests cost far less than many small ones.
CLI_MAX_BATCH_ROWS = 80
CLI_MAX_BATCH_CHARS = 12000
CLI_SOFT_RETRIES_PER_SONG = 1


class LLMGenerationLimitError(TranslationError):
    """The model ran out of generated tokens; a smaller batch may succeed."""


class LLMResponseFormatError(TranslationError):
    """A bounded format-only retry is safe; auth/network errors are not."""

    def __init__(self, message, *, partial=None, diagnosed=False, fatal=False, splittable=True):
        super().__init__(message, partial=partial, diagnosed=diagnosed, fatal=fatal)
        self.splittable = splittable


class TransientTranslationError(TranslationError):
    """The provider returned an unambiguous transient server-side HTTP error."""


class TranslationCancelled(Exception):
    pass


@dataclass(frozen=True)
class IncompleteTranslation:
    """A local model could not translate these physical lines; never a no-op."""
    text: str
    missing_lines: tuple[int, ...]


def check_cancel(cancel: Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise TranslationCancelled()


def same_language(source: str, target: str) -> bool:
    """Keep regional/script variants distinct; never treat auto as a language."""
    return isinstance(source, str) and source.lower() != "auto" and source.casefold() == target.casefold()


def translation_text(original: str, translated: str) -> str:
    """Suppress duplicates, including newline, whitespace and Unicode variants."""
    translated = lyric_text({"text": translated})
    comparable = lambda value: " ".join(unicodedata.normalize("NFC", lyric_text({"text": value})).split())
    return "" if comparable(original) == comparable(translated) else translated


@dataclass(frozen=True)
class TranslationConfig:
    provider: str
    target: str = "ko"
    source: str = "auto"
    model: str = ""
    key: str = field(default="", repr=False)
    endpoint: str = ""
    instructions: str = ""
    reasoning_effort: str = "default"
    target_languages: tuple[str, ...] = ()
    auto_language: bool = False

    @property
    def effective_auto_language(self) -> bool:
        return bool(self.auto_language) or len(self.target_languages) > 1

    @property
    def same_language(self) -> bool:
        return not self.effective_auto_language and same_language(self.source, self.target)

    def validate(self) -> None:
        if self.provider not in PROVIDERS:
            raise TranslationError("지원하지 않는 번역 서비스입니다. / Unsupported translation provider.")
        if (self.reasoning_effort or "default") not in VALID_REASONING_EFFORTS:
            raise TranslationError("지원하지 않는 추론 레벨입니다. / Unsupported reasoning effort level.")
        language = r"[a-zA-Z]{2,8}(?:-[a-zA-Z0-9]{1,8})*"
        if self.effective_auto_language:
            if self.provider not in LLM_PROVIDERS:
                raise TranslationError(
                    "시작·도착 언어 자동 결정 및 복수 도착 언어는 LLM 번역에서만 사용할 수 있습니다. / "
                    "Auto language detection and multiple target languages require an LLM provider."
                )
            if len(self.source) > 64 or not (self.source == "auto" or re.fullmatch(language, self.source)):
                raise TranslationError("언어 코드를 확인하세요(예: ko, en, ja, zh-Hant). 자동 감지는 원문에만 사용할 수 있습니다. / Check language codes; auto is only valid for the source.")
            for code in self.target_languages:
                if (not isinstance(code, str) or len(code) > 64 or code.lower() == "auto"
                        or not re.fullmatch(language, code)):
                    raise TranslationError("도착 언어 후보 코드를 확인하세요(예: ko, en, ja). / Check target language candidate codes.")
            if (self.target and self.target.lower() != "auto"
                    and (len(self.target) > 64 or not re.fullmatch(language, self.target))):
                raise TranslationError("도착 언어 코드를 확인하세요(예: ko, en, ja, zh-Hant). / Check target language code.")
        elif (len(self.target) > 64 or not re.fullmatch(language, self.target) or self.target.lower() == "auto"
                or len(self.source) > 64 or not (self.source == "auto" or re.fullmatch(language, self.source))):
            raise TranslationError("언어 코드를 확인하세요(예: ko, en, ja, zh-Hant). 자동 감지는 원문에만 사용할 수 있습니다. / Check language codes; auto is only valid for the source.")
        if self.same_language:
            return  # No provider request or credentials are needed for this pair.
        if not self.model.strip():
            raise TranslationError("모델을 선택하거나 모델 ID를 입력하세요. / Select or enter a model ID.")
        if self.provider not in (LOCAL_PROVIDERS | CLI_LLM_PROVIDERS) and not self.key.strip():
            raise TranslationError("로그인하거나 API 키를 입력하세요. / Sign in or enter an API key.")
        if self.provider in CLI_LLM_PROVIDERS and self.endpoint.strip():
            from app.services.cli_llm_service import validate_cli_path_syntax
            validate_cli_path_syntax(self.endpoint)
        if self.provider == "local_nmt" and self.source == "auto":
            raise TranslationError("선택한 로컬 모델의 원문 언어를 지정하세요. / Select the local model's source language.")
        if self.provider in {"ollama", "lmstudio"}:
            from app.services.local_llm_service import local_base, validate_local_model
            local_base(self.endpoint)
            validate_local_model(self.model)


def validate_endpoint(endpoint: str) -> str:
    try:
        parsed = urlsplit(endpoint)
        parsed.port  # Validate malformed/out-of-range ports before starting a request.
    except ValueError:
        raise TranslationError("서버 주소와 포트 번호를 확인하세요. / Check server URL and port.") from None
    if (not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment
            or any(char.isspace() or ord(char) < 32 for char in endpoint)
            or parsed.scheme not in {"http", "https"}
            or (parsed.scheme == "http" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"})):
        raise TranslationError("로컬 주소(http://localhost…) 또는 HTTPS 서버 주소를 입력하세요. / Use a loopback HTTP or HTTPS server URL.")
    return endpoint.rstrip("/")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Never forward a provider key to another host.


def request_json(url: str, body=None, headers=None, *, form=False, stream=False,
                 cancel: Event | None = None, timeout=45):
    """Bounded requests; errors never expose keys, prompts or response bodies."""
    check_cancel(cancel)
    request_headers = {"Accept": "application/json", **(headers or {})}
    data = None
    if body is not None:
        data = (urlencode(body).encode() if form else json.dumps(body, ensure_ascii=False).encode())
        request_headers["Content-Type"] = "application/x-www-form-urlencoded" if form else "application/json"
    handlers = [_NoRedirect()]
    # Read loopback model HTTP responses with short cancellation checks.
    # No custom handler is installed for remote/provider HTTPS requests.
    parsed_url = urlsplit(url)
    if (cancel is not None and parsed_url.scheme == "http"
            and parsed_url.hostname in {"localhost", "127.0.0.1", "::1"}):
        from app.services.translation_http_cancel import CancelableLocalHTTPHandler
        handlers.append(CancelableLocalHTTPHandler(cancel))
    try:
        with build_opener(*handlers).open(Request(url, data=data, headers=request_headers), timeout=timeout) as response:
            if stream:
                chunks, completed, total = [], False, 0
                for raw in response:
                    check_cancel(cancel)
                    total += len(raw)
                    if total > MAX_RESPONSE:
                        raise TranslationError("번역 응답이 너무 큽니다. / Translation response is too large.")
                    if not raw.startswith(b"data:"):
                        continue
                    event_data = raw[5:].strip()
                    if event_data == b"[DONE]":
                        continue
                    event = json.loads(event_data)
                    kind = event.get("type")
                    if kind == "response.output_text.delta":
                        chunks.append(event.get("delta", ""))
                    elif kind == "response.completed":
                        completed = True
                        break
                    elif kind in {"error", "response.failed", "response.incomplete", "response.refusal.delta"}:
                        error = event.get("error") or (event.get("response") or {}).get("error") or {}
                        if error.get("code") in {"subscription_sharing_usage_limit_exceeded", "subscription_sharing_usage_unavailable"}:
                            raise TranslationError("ChatGPT 구독 사용 한도 또는 공유 설정을 확인하세요. / Check ChatGPT plan usage limits and sharing settings.")
                        raise TranslationError("AI가 번역을 완료하지 못했습니다. / AI did not complete the translation.")
                check_cancel(cancel)
                if not completed:
                    raise TranslationError("번역 응답이 중단되었습니다. / Translation stream ended early.")
                return "".join(chunks)
            raw = response.read(MAX_RESPONSE + 1)
            check_cancel(cancel)
            if len(raw) > MAX_RESPONSE:
                raise TranslationError("번역 응답이 너무 큽니다. / Translation response is too large.")
            return json.loads(raw) if raw.strip() else {}
    except HTTPError as error:
        check_cancel(cancel)
        if error.code in {502, 503, 504}:
            raise TransientTranslationError(
                f"HTTP {error.code}: 번역 서버가 일시적으로 응답하지 않습니다. / "
                "Translation service temporarily unavailable.") from None
        if urlsplit(url).hostname in {"localhost", "127.0.0.1", "::1"} and error.code >= 500:
            raise TranslationError(
                f"로컬 AI 서버가 모델 처리에 실패했습니다(HTTP {error.code}). "
                "Ollama/LM Studio 실행 상태와 사용 가능한 메모리를 확인하세요. / "
                f"Local AI server failed to process the model (HTTP {error.code}); "
                "check runtime logs and available memory.") from None
        messages = {
            400: "요청 설정·언어·모델을 확인하세요. / Check settings, language and model.",
            401: "로그인 또는 API 키를 확인하세요. / Check sign-in or API key.",
            403: "계정 권한·구독·서비스 이용 가능 여부를 확인하세요. / Check account permissions and service availability.",
            429: "사용량 한도에 도달했습니다. / Usage limit reached.",
            456: "번역 사용량 한도에 도달했습니다. / Translation quota exhausted.",
        }
        raise TranslationError(f"HTTP {error.code}: " + messages.get(error.code, "번역 서비스 요청에 실패했습니다. / Translation request failed.")) from None
    except (URLError, TimeoutError, OSError, HTTPException) as error:
        check_cancel(cancel)
        if urlsplit(url).hostname in {"localhost", "127.0.0.1", "::1"}:
            reason = getattr(error, "reason", error)
            if isinstance(reason, TimeoutError):
                raise TranslationError(
                    f"로컬 LLM이 {timeout}초 안에 응답하지 않았습니다. 큰 모델의 첫 실행·CPU 처리·메모리 "
                    "사용량을 확인하세요. / Local LLM response timed out after "
                    f"{timeout}s; check model loading, CPU speed and available memory.") from None
            if isinstance(reason, ConnectionRefusedError) or getattr(reason, "errno", None) in {10061, 111}:
                raise TranslationError(
                    "로컬 LLM 서버 연결이 거부되었습니다. Ollama/LM Studio를 실행하고 서버 주소를 "
                    "확인하세요. / Local LLM connection refused; start the runtime and check its address.") from None
            raise TranslationError(
                "로컬 LLM 서버와 통신하다가 연결이 끊겼습니다. 서버 종료·메모리 부족·연결 상태를 "
                "확인하세요. / Local LLM connection failed; check runtime crashes, memory and connectivity.") from None
        raise TranslationError("번역 서비스에 연결할 수 없습니다. / Cannot connect to the translation service.") from None
    except (UnicodeError, json.JSONDecodeError, TypeError, AttributeError):
        check_cancel(cancel)
        raise TranslationError("번역 서비스 응답을 읽을 수 없습니다. / Invalid translation response.") from None


def approved_translation(cue: dict) -> str:
    value = cue.get("translation")
    if (isinstance(value, dict) and value.get("approved") is True
            and isinstance(value.get("source_text"), str) and isinstance(cue.get("text", ""), str)
            and value["source_text"].replace("\\n", "\n").replace("\r\n", "\n")
                == cue.get("text", "").replace("\\n", "\n").replace("\r\n", "\n")
            and isinstance(value.get("text"), str)):
        return translation_text(cue.get("text", ""), value["text"])
    return ""


def display_cue(cue: dict) -> dict:
    """Append only in the display projection; negative IDs reserve translation styles."""
    translated = approved_translation(cue)
    if not translated:
        return cue
    text = str(cue.get("text", "")).replace("\\n", "\n").strip()
    originals = [line for line in text.splitlines() if line.strip()]
    translations = [line for line in translated.splitlines() if line.strip()]
    translation_index = -2 if cue["translation"].get("provider") == "papago" else -1
    return {**cue, "text": text + "\n" + "\n".join(translations),
            "display_line_positions": tuple(range(len(originals))) + (translation_index,) * len(translations)}


def validate_translation(value) -> None:
    if (not isinstance(value, dict)
            or not set(value) <= {"text", "source_text", "language", "provider", "model", "approved"}
            or not all(isinstance(value.get(key), str) for key in ("text", "source_text", "language", "provider", "model"))
            or not isinstance(value.get("approved"), bool)
            or any(len(value[key]) > 64_000 for key in ("text", "source_text"))):
        raise ValueError("Invalid lyric translation data.")


def apply_translations(cues: list[dict], texts: list[str | None], config: TranslationConfig) -> list[dict]:
    """Only checked review rows are applied. None preserves a previous translation."""
    if len(cues) != len(texts):
        raise TranslationError("번역 줄 수가 원문과 다릅니다. / Translation row count mismatch.")
    result = deepcopy(cues)
    for cue, text in zip(result, texts):
        if text is None:
            continue
        text = translation_text(cue.get("text", ""), text)
        if not text:
            cue.pop("translation", None)
            continue
        previous = cue.get("translation", {})
        if (approved_translation(cue) == text.strip() and previous.get("provider") == config.provider
                and previous.get("language") == config.target and previous.get("model") == config.model):
            continue  # Preserve provenance when reviewing an unchanged translation.
        value = {"text": text.strip(), "source_text": cue.get("text", ""), "language": config.target,
                 "provider": config.provider, "model": config.model, "approved": True}
        try:
            validate_translation(value)
        except ValueError:
            raise TranslationError("번역문이 너무 길거나 형식이 올바르지 않습니다. / Translation is too long or invalid.") from None
        cue["translation"] = value
    return result


class LyricsTranslationService:
    """One result per cue; bounded batches preserve IDs, timings and word offsets."""

    def __init__(self, transport=request_json, *, local_models=None, local_engine=None, cli_runner=None):
        self.request = transport
        self.local_models, self.local_engine = local_models, local_engine
        self.cli_runner = cli_runner
        self.last_resolved_languages: tuple[str, str] | None = None

    @staticmethod
    def prepare(cues: list[dict], *, selected_rows=None) -> list[tuple[int, str]]:
        """Validate requested cues before any potentially billable request."""
        selected = None
        if selected_rows is not None:
            selected = set(selected_rows)
            if any(type(index) is not int or not 0 <= index < len(cues) for index in selected):
                raise TranslationError("재번역할 행을 확인하세요. / Check rows selected for retranslation.")
        rows = []
        for index, cue in enumerate(cues):
            if selected is not None and index not in selected:
                continue
            text = lyric_text(cue)
            if len(text) > 4000:
                raise TranslationError(f"{index + 1}번째 가사가 너무 깁니다(최대 4,000자). / Lyric row {index + 1} exceeds 4,000 characters.")
            if text:
                rows.append((index, text))
        if not rows:
            if selected is not None:
                raise TranslationError("재번역할 가사 행이 없습니다. / No lyric rows selected for retranslation.")
            raise TranslationError("번역할 가사가 없습니다. 먼저 원문 가사를 추가하세요. / Add original lyrics before translating.")
        return rows

    def translate(self, cues: list[dict], config: TranslationConfig, cancel=None, progress=None, *, activity=None,
                  selected_rows=None, existing_translations=None) -> list[str]:
        check_cancel(cancel)
        config.validate()
        rows = self.prepare(cues, selected_rows=selected_rows)
        result = [""] * len(cues)
        if config.same_language:
            if activity:
                for index, _text in rows:
                    activity({"stage": "complete", "row": index, "text": ""})
            if progress:
                progress(len(rows), len(rows))
            return result
        completed: dict[str, tuple[int, str]] = {}
        stable_refrains = stable_refrain_sources(cues)
        canonical_refrains: dict[str, str] = {}
        # Translation memories stay inside this one operation. Only completed,
        # non-selected prior translations can be referenced. Never overwrite
        # user edits or infer provenance from an unrelated draft.
        selected_ids = {index for index, _ in rows}
        history: list[tuple[int, str, str]] = []
        existing_references: dict[str, list[tuple[int, str]]] = {}
        for raw_index, target_text in (existing_translations or {}).items():
            if (type(raw_index) is int and 0 <= raw_index < len(cues)
                    and raw_index not in selected_ids and isinstance(target_text, str)
                    and target_text.strip()):
                source = lyric_text(cues[raw_index])
                if not source.strip():
                    continue
                history.append((raw_index, source, target_text.strip()))
                existing_references.setdefault(source, []).append((raw_index, target_text.strip()))
        history.sort(key=lambda record: record[0])

        def references_for(subset, provisional=None):
            # Previously accepted/edited non-selected translations are
            # read-only references, including a chorus later in the song.
            # Prefer already completed rows from this request; otherwise use
            # the nearest exact source match, with deterministic earlier ties.
            # Never seed canonical_refrains from the user's existing edits.
            matches = {}
            for index, source in subset:
                if source in matches:
                    continue
                if provisional is not None and source in provisional:
                    matches[source] = provisional[source]
                elif source in completed:
                    matches[source] = completed[source]
                elif source in existing_references:
                    matches[source] = min(existing_references[source],
                        key=lambda item: (abs(item[0] - index), item[0]))
            return reference_translations(subset, matches)
        # One bounded first pass creates a shared song-wide editorial plan.
        # If the model cannot return a usable plan, preserve the older context
        # translation path rather than discarding valid work or user edits.
        self.last_resolved_languages = None
        cli = config.provider in CLI_LLM_PROVIDERS
        max_batch_rows = (1 if config.provider == "local_nmt" else 6 if config.provider in LOCAL_LLM_PROVIDERS
                          else CLI_MAX_BATCH_ROWS if cli else 20)
        max_batch_chars = (1200 if config.provider in LOCAL_LLM_PROVIDERS
                           else CLI_MAX_BATCH_CHARS if cli else 4000)
        # When the whole request fits one batch, that batch already reads the full
        # song, so the separate analysis call would only repeat it. Language
        # auto-detection still needs the analysis pass.
        single_batch = (len(rows) <= max_batch_rows
                        and sum(len(text) for _index, text in rows) <= max_batch_chars)
        skip_plan = cli and single_batch and not config.effective_auto_language
        plan = (self._song_plan(cues, config, cancel, activity)
                if config.provider in LLM_PROVIDERS and not skip_plan else None)
        if config.effective_auto_language:
            resolved_source, resolved_target = resolve_auto_languages(
                cues,
                source=config.source,
                target=config.target,
                target_languages=config.target_languages,
                plan=plan,
            )
            self.last_resolved_languages = (resolved_source, resolved_target)
            if activity:
                activity({"stage": "language_resolved", "source": resolved_source, "target": resolved_target})
            config = replace(config, source=resolved_source, target=resolved_target,
                             auto_language=False, target_languages=())
            if config.same_language:
                if activity:
                    for index, _text in rows:
                        activity({"stage": "complete", "row": index, "text": ""})
                if progress:
                    progress(len(rows), len(rows))
                return result
        batch, length = [], 0
        processed = 0
        failures: list[tuple[TranslationError, list[int]]] = []
        soft_retries = [CLI_SOFT_RETRIES_PER_SONG]
        consecutive_failures = 0
        if progress:
            progress(0, len(rows))

        def combined_failure(last=None):
            """One error that names every row still untranslated, keeping finished rows."""
            errors = [error for error, _ in failures] + ([last] if last is not None else [])
            pending = sorted({index for _, rows_ in failures for index in rows_}
                             | ({index for index, _t in rows if not result[index]
                                 and quality_issue(_t, None, config.source, config.target)}
                                if last is not None else set()))
            first = errors[0]
            numbers = ", ".join(str(index + 1) for index in pending[:30])
            more = "…" if len(pending) > 30 else ""
            return TranslationError(
                f"{first} (번역되지 않은 줄: {numbers}{more} - 다시 번역하면 이 줄만 이어서 번역합니다. / "
                f"Untranslated rows: {numbers}{more} - translate again to finish only these rows.)",
                partial={index: result[index] for index, _t in rows if result[index]},
                diagnosed=first.diagnosed, fatal=any(error.fatal for error in errors))

        def flush():
            nonlocal batch, length, processed, consecutive_failures
            if not batch:
                return
            check_cancel(cancel)
            if activity:
                activity({"stage": "working", "rows": [index for index, _text in batch]})
            try:
                if config.provider in LLM_PROVIDERS:
                    # Keep successful split leaves as provisional, read-only
                    # context. Do not publish completion events, mutate the
                    # committed batch history or advance progress until flush.
                    split_history = []
                    split_completed = {}
                    split_canonical = dict(canonical_refrains)

                    def context_for(subset):
                        # Stage 1 already read the full song. Without a plan,
                        # exclude only the current targets, not the parent
                        # batch (whose other cues may supply needed context).
                        if plan is not None:
                            return {"coverage": "in_plan", "total_cues": len(cues),
                                    "omitted_cues": 0, "cues": []}
                        return whole_song_context(cues, {index for index, _text in subset},
                            max_chars=(LOCAL_SONG_CONTEXT_MAX_CHARS
                                       if config.provider in LOCAL_LLM_PROVIDERS
                                       else SONG_CONTEXT_MAX_CHARS))

                    def remember_split(subset, values):
                        for (index, original), value in zip(subset, values):
                            final = translation_text(original, value) if value is not None else ""
                            if not final:
                                continue
                            key = normalized_source(original)
                            if key in stable_refrains:
                                final = split_canonical.setdefault(key, final)
                            split_history.append((index, original, final))
                            split_completed[original] = (index, final)
                    def translate_subset(subset, *, output_tokens=None):
                        # Earlier translated cues must accompany ALL later
                        # batches, not just identical refrain source strings.
                        memory = rolling_translation_memory(sorted(
                            (record for record in history + split_history if record[0] < subset[0][0]),
                            key=lambda record: record[0]), max_chars=900 if
                            config.provider in LOCAL_LLM_PROVIDERS else 1600,
                            max_recent=6 if config.provider in LOCAL_LLM_PROVIDERS else 8)
                        common = dict(
                            neighbors=neighboring_context(cues, subset[0][0], subset[-1][0]),
                            references=references_for(subset, split_completed),
                            previous_translations=memory, song_context=context_for(subset),
                            plan=plan, activity=activity, output_tokens=output_tokens)
                        translated = self._translate_batch(subset, config, cancel, **common)
                        # A structurally valid JSON can still echo English,
                        # return empty strings or accidentally insert Han text.
                        bad = [(index, original, quality_issue(original, value, config.source, config.target))
                               for (index, original), value in zip(subset, translated)]
                        bad = [(index, original, reason) for index, original, reason in bad if reason]
                        if not bad:
                            return soft_polish(subset, translated, common)
                        check_cancel(cancel)
                        if activity:
                            activity({"stage": "quality_retry", "rows": [i for i, _, _ in bad]})
                        subset_bad = [(index, source) for index, source, _ in bad]
                        issues = "; ".join(f"ID {index}: {reason}" for index, _, reason in bad)[:900]
                        initial_good = {index: text for (index, _), text in zip(subset, translated)
                                        if index not in {i for i, _, _ in bad}}
                        try:
                            correction = self._translate_batch(subset_bad, config, cancel,
                                **{**common,
                                   "neighbors": neighboring_context(cues, subset_bad[0][0], subset_bad[-1][0]),
                                   "references": references_for(subset_bad, split_completed),
                                   "song_context": context_for(subset_bad),
                                   "quality_feedback": issues})
                        except TranslationError as error:
                            partial = dict(initial_good)
                            partial.update(error.partial)
                            error_type = (LLMGenerationLimitError if isinstance(error, LLMGenerationLimitError)
                                          else TranslationError)
                            raise error_type(str(error), partial=partial,
                                             diagnosed=error.diagnosed) from None
                        corrections = dict(zip((index for index, _ in subset_bad), correction))
                        still_bad = [index for index, source, _ in bad
                                     if quality_issue(source, corrections.get(index),
                                                      config.source, config.target)]
                        if still_bad:
                            partial = dict(initial_good)
                            partial.update({index: value for index, value in corrections.items()
                                            if index not in still_bad})
                            numbers = ", ".join(str(index + 1) for index in still_bad)
                            raise TranslationError(
                                f"가사 번역 검증 실패: {numbers}번 줄은 다시 검토해야 합니다. / "
                                f"Lyric translation quality check failed for rows {numbers}.",
                                partial=partial)
                        return soft_polish(subset, [corrections.get(index, value)
                                for (index, _), value in zip(subset, translated)], common)

                    def soft_polish(subset, values, common):
                        # Cue-boundary slips (overlap with a neighbour, a lost or
                        # doubled ad-lib) get ONE focused retry. They are heuristic,
                        # so a failed or still-flagged retry keeps the valid original
                        # instead of blocking the song.
                        flags = soft_quality_issues(subset, values)
                        if not flags or (cli and soft_retries[0] <= 0):
                            return values
                        soft_retries[0] -= 1
                        check_cancel(cancel)
                        if activity:
                            activity({"stage": "quality_retry", "rows": sorted(flags)})
                        target = [(index, source) for index, source in subset if index in flags]
                        feedback = "; ".join(f"ID {index}: {reason}"
                                             for index, reason in sorted(flags.items()))[:900]
                        try:
                            retry = self._translate_batch(target, config, cancel,
                                **{**common,
                                   "neighbors": neighboring_context(cues, target[0][0], target[-1][0]),
                                   "references": references_for(target, split_completed),
                                   "song_context": context_for(target),
                                   "quality_feedback": feedback})
                        except TranslationError:
                            return values
                        fixed = dict(zip((index for index, _ in target), retry))
                        result_values = []
                        for (index, source), value in zip(subset, values):
                            candidate = fixed.get(index)
                            usable = (isinstance(candidate, str) and candidate.strip()
                                      and not quality_issue(source, candidate, config.source, config.target))
                            result_values.append(candidate if usable else value)
                        return result_values

                    def retry_limited(subset, *, larger_output=False, split_depth=0):
                        check_cancel(cancel)
                        try:
                            values = translate_subset(subset, output_tokens=6144 if larger_output else None)
                            check_cancel(cancel)
                            remember_split(subset, values)
                            return values
                        except LLMGenerationLimitError as limit_error:
                            check_cancel(cancel)
                            if len(subset) == 1 and (larger_output or config.provider not in LOCAL_LLM_PROVIDERS):
                                raise
                            if activity:
                                activity({"stage": "retry", "rows": [index for index, _ in subset],
                                    "reason": "출력 한도 초과: 작은 묶음으로 자동 재시도 중 / "
                                              "Generation limit reached: retrying a smaller batch"})
                            # Valid rows recovered before the limit (e.g. from
                            # a format or quality attempt) remain candidates if
                            # a later bounded retry fails. The outer flush
                            # applies its normal partial-result quality gate.
                            partial = dict(limit_error.partial)
                            try:
                                if len(subset) == 1:
                                    return retry_limited(subset, larger_output=True, split_depth=split_depth)
                                middle = max(1, len(subset) // 2)
                                first, second = subset[:middle], subset[middle:]
                                left = retry_limited(first, split_depth=split_depth + 1)
                                partial.update({index: value for (index, _), value in zip(first, left)})
                                right = retry_limited(second, split_depth=split_depth + 1)
                                return left + right
                            except TranslationError as error:
                                partial.update(error.partial)
                                raise TranslationError(str(error), partial=partial,
                                                       diagnosed=error.diagnosed) from None
                        except LLMResponseFormatError as format_error:
                            check_cancel(cancel)
                            if (config.provider in LOCAL_LLM_PROVIDERS
                                    or not getattr(format_error, "splittable", True)
                                    or len(subset) < 4
                                    or split_depth >= 2):
                                raise
                            partial = dict(format_error.partial)
                            # Preserve valid partial rows and split only remaining/failed rows.
                            valid_partial = {
                                index: val for index, orig in subset
                                if index in partial and (val := partial[index]) is not None
                                and not quality_issue(orig, val, config.source, config.target)
                            }
                            if valid_partial and len(valid_partial) < len(subset):
                                remaining = [(index, orig) for index, orig in subset if index not in valid_partial]
                                if activity:
                                    activity({"stage": "retry", "rows": [index for index, _ in remaining],
                                        "reason": "일부 행 형식 오류: 누락된 행만 분리해 자동 재시도 중 / "
                                                  "Partial format error: retrying only missing rows"})
                                remember_split(
                                    [(index, orig) for index, orig in subset if index in valid_partial],
                                    [valid_partial[index] for index, _ in subset if index in valid_partial],
                                )
                                try:
                                    recovered = retry_limited(remaining, split_depth=split_depth + 1)
                                except TranslationError as error:
                                    merged = dict(valid_partial)
                                    merged.update(error.partial)
                                    raise TranslationError(str(error), partial=merged,
                                                           diagnosed=error.diagnosed) from None
                                recovered_map = dict(zip((index for index, _ in remaining), recovered))
                                return [valid_partial[index] if index in valid_partial else recovered_map[index]
                                        for index, _ in subset]
                            if activity:
                                activity({"stage": "retry", "rows": [index for index, _ in subset],
                                    "reason": "응답 형식 오류: 작은 묶음으로 나누어 자동 재시도 중 / "
                                              "Response format error: splitting into smaller batches"})
                            try:
                                middle = max(1, len(subset) // 2)
                                first, second = subset[:middle], subset[middle:]
                                left = retry_limited(first, split_depth=split_depth + 1)
                                partial.update({index: value for (index, _), value in zip(first, left)})
                                right = retry_limited(second, split_depth=split_depth + 1)
                                return left + right
                            except TranslationError as error:
                                partial.update(error.partial)
                                raise TranslationError(str(error), partial=partial,
                                                       diagnosed=error.diagnosed) from None

                    translated = retry_limited(batch)
                else:
                    translated = self._translate_batch(batch, config, cancel)
            except TranslationError as error:
                # A partial JSON row is NOT necessarily a completed translation.
                # Revalidate it here: malformed later rows and quality retries
                # can raise before the ordinary post-batch quality gate runs.
                valid_ids = {index for index, _text in batch}
                accepted = set()
                for index, original in batch:
                    if index not in error.partial:
                        continue
                    value = error.partial[index]
                    if value is not None and not isinstance(value, str):
                        continue
                    if (config.provider in LLM_PROVIDERS
                            and quality_issue(original, value, config.source, config.target)):
                        continue
                    final = translation_text(original, value) if value is not None else ""
                    accepted.add(index)
                    result[index] = final
                    if activity:
                        activity({"stage": "complete", "row": index, "text": final})
                if activity:
                    activity({"stage": "failure", "rows": sorted(valid_ids - accepted),
                        "reason": str(error)})
                    if config.provider in LLM_PROVIDERS and not error.diagnosed:
                        activity({"stage": "diagnostic", "provider": config.provider, "model": config.model,
                            "rows": sorted(valid_ids), "raw": "", "reason": str(error), "status": "failed"})
                # Credential/quota problems and repeated failures affect every
                # later batch, so stop. A single stubborn batch must not leave the
                # remaining, translatable lines of the song silently untouched.
                consecutive_failures += 1
                if (error.fatal or consecutive_failures >= MAX_CONSECUTIVE_BATCH_FAILURES
                        or str(error).startswith(("HTTP 401:", "HTTP 403:", "HTTP 429:", "HTTP 456:"))):
                    if failures:
                        raise combined_failure(error)
                    raise
                failures.append((error, sorted(valid_ids - accepted)))
                processed += len(batch)
                if progress:
                    progress(processed, len(rows))
                batch, length = [], 0
                return
            except (KeyError, TypeError, AttributeError, IndexError):
                message = "번역 서비스 응답 형식이 올바르지 않습니다. / Invalid translation service response."
                if activity:
                    activity({"stage": "failure", "rows": [index for index, _text in batch], "reason": message})
                raise TranslationError(message) from None
            # Only the in-process engine can explicitly mark a missing result.
            # Keep malformed/empty responses from other providers as errors.
            if len(translated) != len(batch) or not all(t is None or isinstance(t, str) and t.strip()
                    or config.provider == "local_nmt" and isinstance(t, IncompleteTranslation) for t in translated):
                raise TranslationError("번역 누락 또는 줄 수 오류입니다. 다시 번역하세요. / Missing or mismatched translation rows.")
            consecutive_failures = 0
            for (index, original), text in zip(batch, translated):
                missing = text.missing_lines if isinstance(text, IncompleteTranslation) else ()
                if isinstance(text, IncompleteTranslation):
                    text = text.text
                result[index] = translation_text(original, text) if text is not None else ""
                if config.provider in LLM_PROVIDERS and result[index]:
                    key = normalized_source(original)
                    if key in stable_refrains:
                        if key in canonical_refrains:
                            result[index] = canonical_refrains[key]
                        else:
                            canonical_refrains[key] = result[index]
                    completed[original] = (index, result[index])
                    history.append((index, original, result[index]))
                if activity:
                    event = {"stage": "complete", "row": index, "text": result[index]}
                    if missing:
                        event["missing_lines"] = missing
                    activity(event)
            processed += len(batch)
            if progress:
                progress(processed, len(rows))
            batch, length = [], 0
        for index, text in rows:
            check_cancel(cancel)
            if batch and (len(batch) >= max_batch_rows or length + len(text) > max_batch_chars):
                flush()
            batch.append((index, text))
            length += len(text)
        flush()
        check_cancel(cancel)
        if failures:
            raise combined_failure()
        return result

    def _llm_completion(self, c, cancel, instruction: str, prompt: str, *, output_tokens=None) -> str:
        """Use the same provider adapter for stage 1 analysis and stage 2 translation."""
        def req(url, body=None, headers=None, **kw):
            if c.provider in LOCAL_LLM_PROVIDERS:
                kw["timeout"] = LOCAL_LLM_TRANSLATION_TIMEOUT

            def single_request():
                check_cancel(cancel)
                response = self.request(url, body, headers, cancel=cancel, **kw)
                check_cancel(cancel)
                return response

            try:
                return single_request()
            except TransientTranslationError:
                # A clear 502/503/504 response is safe to retry once. A socket
                # timeout, reset connection or 429 may have occurred after a
                # billable generation, so NEVER automatically replay those.
                check_cancel(cancel)
                if cancel is None:
                    Event().wait(0.5)
                elif cancel.wait(0.5):
                    raise TranslationCancelled()
                return single_request()

        headers = {"Authorization": "Bearer " + c.key} if c.key else {}
        output_schema = schema_for_prompt(prompt)
        raw = None
        effort = (getattr(c, "reasoning_effort", "default") or "default").strip().lower()
        if c.provider in CLI_LLM_PROVIDERS:
            check_cancel(cancel)
            if self.cli_runner is not None:
                raw = self.cli_runner(c, cancel, instruction, prompt, output_schema=output_schema)
            else:
                from app.services.cli_llm_service import run_cli_completion
                raw = run_cli_completion(c, cancel, instruction, prompt, output_schema=output_schema)
            check_cancel(cancel)
        elif c.provider in {"chatgpt", "openai"}:
            body = {"model": c.model, "instructions": instruction,
                "input": [{"role": "user", "content": prompt}], "store": False, "stream": True}
            if effort != "default":
                body["reasoning"] = {"effort": effort}
            # API-key OpenAI models support strict JSON Schema. Keep the
            # subscription-backed ChatGPT compatibility path unchanged.
            if c.provider == "openai" and output_schema:
                # Array min/max constraints are unsupported by some fine-tuned
                # models. Our response parser enforces row count separately.
                cloud_schema = deepcopy(output_schema)
                translations = cloud_schema["properties"].get("translations")
                if translations:
                    translations.pop("minItems", None)
                    translations.pop("maxItems", None)
                body["text"] = {"format": {"type": "json_schema",
                    "name": "song_analysis" if "plan" in output_schema["properties"] else "lyric_translations",
                    "schema": cloud_schema, "strict": True}}
            try:
                raw = req("https://api.openai.com/v1/responses", body, headers, stream=True)
            except TranslationError as error:
                if not str(error).startswith("HTTP 400:") or ("text" not in body and "reasoning" not in body):
                    raise
                # Older/custom models can reject strict schema or reasoning effort.
                # Downgrade optional parameters without retrying auth/rate errors.
                if "reasoning" in body:
                    body.pop("reasoning")
                    try:
                        raw = req("https://api.openai.com/v1/responses", body, headers, stream=True)
                    except TranslationError as second_error:
                        if "text" not in body or not str(second_error).startswith("HTTP 400:"):
                            raise
                        body.pop("text")
                        raw = req("https://api.openai.com/v1/responses", body, headers, stream=True)
                else:
                    body.pop("text")
                    raw = req("https://api.openai.com/v1/responses", body, headers, stream=True)
        elif c.provider == "claude":
            body = {"model": c.model, "max_tokens": 8192,
                "system": instruction, "messages": [{"role": "user", "content": prompt}]}
            if effort in {"low", "medium", "high", "xhigh"}:
                budget = {"low": 1024, "medium": 4096, "high": 8192, "xhigh": 16384}[effort]
                body["thinking"] = {"type": "enabled", "budget_tokens": budget}
                body["max_tokens"] = max(8192, budget + 4096)
            try:
                data = req("https://api.anthropic.com/v1/messages", body,
                    {"x-api-key": c.key, "anthropic-version": "2023-06-01"})
            except TranslationError as error:
                if "thinking" not in body or not str(error).startswith("HTTP 400:"):
                    raise
                body.pop("thinking")
                body["max_tokens"] = 8192
                data = req("https://api.anthropic.com/v1/messages", body,
                    {"x-api-key": c.key, "anthropic-version": "2023-06-01"})
            if data.get("stop_reason") not in {"end_turn", "stop_sequence"}:
                raise TranslationError("Claude 번역이 완료되지 않았습니다. / Claude translation is incomplete.")
            raw = "".join(block.get("text", "") for block in data.get("content", []) if block.get("type") == "text")
        elif c.provider == "gemini":
            endpoint = "https://generativelanguage.googleapis.com/v1beta/models/" + quote(c.model, safe="") + ":generateContent"
            gen_config = {"responseMimeType": "application/json",
                **({"responseJsonSchema": output_schema} if output_schema else {})}
            if effort != "default":
                budget = {"none": 0, "low": 1024, "medium": 4096, "high": 8192, "xhigh": 16384}[effort]
                gen_config["thinkingConfig"] = {"thinkingBudget": budget}
            body = {"systemInstruction": {"parts": [{"text": instruction}]},
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": gen_config}
            try:
                data = req(endpoint, body, {"x-goog-api-key": c.key})
            except TranslationError as error:
                if not str(error).startswith("HTTP 400:") or (
                        "responseJsonSchema" not in gen_config and "thinkingConfig" not in gen_config):
                    raise
                if "thinkingConfig" in gen_config:
                    gen_config.pop("thinkingConfig")
                    try:
                        data = req(endpoint, body, {"x-goog-api-key": c.key})
                    except TranslationError as second_error:
                        if "responseJsonSchema" not in gen_config or not str(second_error).startswith("HTTP 400:"):
                            raise
                        gen_config.pop("responseJsonSchema")
                        data = req(endpoint, body, {"x-goog-api-key": c.key})
                else:
                    gen_config.pop("responseJsonSchema")
                    data = req(endpoint, body, {"x-goog-api-key": c.key})
            candidates = data.get("candidates", [])
            if not candidates or candidates[0].get("finishReason") != "STOP":
                raise TranslationError("Gemini 번역이 완료되지 않았습니다. / Gemini translation is incomplete.")
            raw = "".join(p.get("text", "") for p in candidates[0].get("content", {}).get("parts", []) if not p.get("thought"))
        elif c.provider == "ollama":
            # The native endpoint supports a reliable top-level think flag.
            # Default/none keeps think=False so reasoning models do not exhaust
            # output tokens before producing JSON; explicit effort enables think.
            base = validate_endpoint(c.endpoint).removesuffix("/v1")
            enable_think = effort in {"low", "medium", "high", "xhigh"}
            effort_predict = {"low": 4096, "medium": 6144, "high": 8192, "xhigh": 12288}.get(effort, 3072)
            num_predict = max(output_tokens or 3072, effort_predict) if enable_think else (output_tokens or 3072)
            body = {"model": c.model, "stream": False, "think": enable_think,
                "format": output_schema or "json",
                "messages": [{"role": "system", "content": instruction},
                             {"role": "user", "content": prompt}],
                "options": {"num_ctx": (16384 if len(prompt) > 9000 or enable_think else
                                        12288 if output_tokens else 8192),
                            "num_predict": num_predict}}
            try:
                data = req(base + "/api/chat", body, headers)
            except TranslationError as error:
                if not str(error).startswith("HTTP 400:") or (not output_schema and not enable_think):
                    raise
                if enable_think:
                    body["think"] = False
                    try:
                        data = req(base + "/api/chat", body, headers)
                    except TranslationError as second_error:
                        if not output_schema or not str(second_error).startswith("HTTP 400:"):
                            raise
                        body["format"] = "json"
                        data = req(base + "/api/chat", body, headers)
                else:
                    body["format"] = "json"
                    data = req(base + "/api/chat", body, headers)
            message = data.get("message") or {}
            if not isinstance(message, dict):
                raise TranslationError("Ollama 응답 메시지 형식이 올바르지 않습니다. / Invalid Ollama message.")
            raw = message.get("content", "")
            finish = data.get("done_reason")
            if data.get("done") is False:
                raise TranslationError("Ollama 응답이 완료되지 않았습니다. / Ollama response is incomplete.")
            if finish in {"length", "max_tokens"}:
                raise LLMGenerationLimitError(
                    "로컬 LLM의 생성 토큰 한도에 도달했습니다. / Local LLM generation token budget exhausted.")
            if finish not in {None, "stop"}:
                # Server-controlled termination reasons are not safe to show
                # verbatim: they may contain reflected headers or secrets.
                raise TranslationError("로컬 LLM이 생성 중 비정상 종료되었습니다. / Generation ended unexpectedly.")
            if not isinstance(raw, str):
                raise TranslationError("Ollama 응답 본문이 문자열이 아닙니다. / Invalid Ollama response.")
            if not raw.strip():
                raise LLMGenerationLimitError(
                    "로컬 LLM이 번역문을 생성하지 못했습니다. / "
                    "Local LLM produced no translation text.")
        else:
            base = "https://api.x.ai/v1" if c.provider == "grok" else validate_endpoint(c.endpoint)
            body = {"model": c.model, "stream": False,
                "messages": [{"role": "system", "content": instruction}, {"role": "user", "content": prompt}]}
            if c.provider in LOCAL_LLM_PROVIDERS:
                body["max_tokens"] = output_tokens or 3072
            if effort != "default":
                body["reasoning_effort"] = effort
            try:
                data = req(base + "/chat/completions", body, headers)
            except TranslationError as error:
                if "reasoning_effort" not in body or not str(error).startswith("HTTP 400:"):
                    raise
                body.pop("reasoning_effort")
                data = req(base + "/chat/completions", body, headers)
            choices = data.get("choices", [])
            if not choices:
                raise TranslationError("LLM이 응답 후보를 반환하지 않았습니다. / No completion choices returned.")
            raw = choices[0].get("message", {}).get("content", "")
            finish = choices[0].get("finish_reason")
            if finish == "length":
                raise LLMGenerationLimitError(
                    "LLM 생성 토큰 한도에 도달했습니다(finish_reason=length). / "
                    "LLM generation token budget exhausted (finish_reason=length).")
            if finish != "stop":
                raise TranslationError(
                    "LLM 생성이 정상 종료되지 않았습니다. / Generation stopped unexpectedly.")
        if not isinstance(raw, str):
            raise TranslationError("LLM 응답이 문자열이 아닙니다. / LLM response content is not text.")
        return raw

    def _song_plan(self, cues, c, cancel, activity):
        if activity:
            activity({"stage": "planning", "total_cues": len(cues)})
        try:
            use_auto_lang = c.effective_auto_language
            instruction, prompt = build_song_analysis_prompt(
                cues, source_language=c.source, target_language=c.target,
                preferences=c.instructions,
                target_languages=c.target_languages,
                auto_language=c.auto_language)
            if c.provider in LOCAL_LLM_PROVIDERS and sum(
                    len(lyric_text(cue)) for cue in cues) > 16000:
                # A long multilingual song may exceed a local model's
                # practical context; never silently analyze truncated text.
                raise ValueError("Song too long for reliable full-song local analysis")
            raw = self._llm_completion(c, cancel, instruction, prompt)
            plan = parse_song_analysis(raw, allow_language_fields=use_auto_lang)
            # A planning model may hallucinate a "canonical" phrase. Only let
            # glossary entries grounded in the actual full song reach stage 2.
            source_text = "\n".join(lyric_text(row) for row in cues).casefold()
            plan["glossary"] = [
                {"source": entry["source"][:80], "target": entry["target"][:80]}
                for entry in plan["glossary"]
                if entry["source"].casefold() in source_text
            ][:6]
            plan["refrains"] = [entry[:120] for entry in plan["refrains"][:3]]
            for name in ("story", "tone", "voice", "style"):
                plan[name] = plan[name][:160]
        except TranslationError as error:
            check_cancel(cancel)
            # Credential, model-request and quota errors cannot be repaired by
            # rerunning the same provider without the song-wide plan.
            if (error.fatal
                    or str(error).startswith(("HTTP 400:", "HTTP 401:", "HTTP 403:",
                                              "HTTP 429:", "HTTP 456:"))
                    or "ChatGPT 구독 사용 한도" in str(error)):
                raise
            if activity:
                activity({"stage": "planning_fallback",
                          "reason": "곡 전체 분석을 완료하지 못해 기존 문맥 번역으로 계속합니다. / "
                                    "Song analysis was unavailable; continuing with contextual translation."})
            return None
        except (ValueError, KeyError, TypeError, IndexError, AttributeError):
            check_cancel(cancel)
            if activity:
                activity({"stage": "planning_fallback",
                          "reason": "곡 전체 분석을 완료하지 못해 기존 문맥 번역으로 계속합니다. / "
                                    "Song analysis was unavailable; continuing with contextual translation."})
            return None
        if activity:
            activity({"stage": "planning_complete", "plan": plan})
        return plan

    def _translate_batch(self, rows, c, cancel, *, neighbors=None, references=None,
                         song_context=None, plan=None, activity=None, output_tokens=None,
                         previous_translations=None, quality_feedback="", format_retry=False):
        texts = [text for _index, text in rows]
        if c.provider == "local_nmt":
            if self.local_engine is None:
                from app.services.local_translation_service import LocalTranslationEngine, LocalTranslationModels
                self.local_engine = LocalTranslationEngine(self.local_models or LocalTranslationModels())
            return self.local_engine.translate(texts, c, cancel)

        if c.provider in LLM_PROVIDERS:
            instruction, prompt = build_translation_prompt(rows, source_language=c.source,
                target_language=c.target, preferences=c.instructions, neighbors=neighbors, references=references,
                song_context=song_context, plan=plan,
                previous_translations=previous_translations, quality_feedback=quality_feedback)
            raw = None

            def diagnostic(reason, status):
                if activity is None:
                    return
                if c.provider not in LOCAL_LLM_PROVIDERS and status == "success":
                    return
                # Volatile diagnostics only: no prompts, API keys or persistent log files.
                response = raw if isinstance(raw, str) else ""
                # Redact before truncation so a key crossing the display
                # boundary cannot leave a visible prefix. This protects the
                # configured literal key, not arbitrary unknown secrets.
                if c.key:
                    response = response.replace(c.key, "[REDACTED]")
                    reason = reason.replace(c.key, "[REDACTED]")
                limit = 128 * 1024
                activity({"stage": "diagnostic", "provider": c.provider, "model": c.model,
                    "rows": [index for index, _text in rows], "raw": response[:limit],
                    "truncated": len(response) > limit, "reason": reason, "status": status})

            try:
                raw = self._llm_completion(c, cancel, instruction, prompt, output_tokens=output_tokens)
                cleaned = raw.strip()
                if cleaned.startswith("```") and "\n" not in cleaned and "```" not in cleaned[3:]:
                    raise LLMResponseFormatError("마크다운 코드 블록이 닫히지 않았습니다. / Unclosed markdown code block.")
                try:
                    document = extract_json_object(raw, required_key="translations")
                except json.JSONDecodeError as error:
                    raise LLMResponseFormatError(
                        f"JSON 파싱 오류({error.lineno}행 {error.colno}열): {error.msg}. / "
                        f"Invalid JSON at line {error.lineno}, column {error.colno}: {error.msg}.") from None
                except ValueError:
                    raise LLMResponseFormatError("JSON 최상위 객체에 translations 배열이 필요합니다. / Expected a translations array.") from None
                if not isinstance(document, dict) or set(document) != {"translations"}:
                    raise LLMResponseFormatError(
                        "JSON 최상위 객체에 translations 배열이 필요합니다. / Expected a translations array.",
                        splittable=False,
                    )
                parsed = document["translations"]
                if not isinstance(parsed, list):
                    raise LLMResponseFormatError("translations 값이 배열이 아닙니다. / translations must be an array.")
                mapping = {}
                for value in parsed:
                    if not isinstance(value, dict) or not {"id", "text"} <= set(value) or not set(value) <= {"id", "text", "source", "source_text"}:
                        raise LLMResponseFormatError(
                            "JSON에 잘못된 ID·중복 ID·문자열이 아닌 번역문이 있습니다. / "
                            "Invalid or duplicate ID, or non-string translation text.")
                    raw_id = value.get("id")
                    if type(raw_id) is int:
                        item_id = raw_id
                    elif isinstance(raw_id, str) and raw_id.strip().isdigit():
                        item_id = int(raw_id.strip())
                    else:
                        raise LLMResponseFormatError(
                            "JSON에 잘못된 ID·중복 ID·문자열이 아닌 번역문이 있습니다. / "
                            "Invalid or duplicate ID, or non-string translation text.")
                    if not isinstance(value.get("text"), str) or item_id in mapping:
                        raise LLMResponseFormatError(
                            "JSON에 잘못된 ID·중복 ID·문자열이 아닌 번역문이 있습니다. / "
                            "Invalid or duplicate ID, or non-string translation text.")
                    mapping[item_id] = value["text"]
                expected = {index for index, _text in rows}
                if set(mapping) - expected:
                    raise LLMResponseFormatError(
                        "요청하지 않은 가사 ID가 반환되었습니다. / Unexpected lyric IDs returned.",
                        splittable=False,
                    )
                partial, invalid = {}, []
                for index, original in rows:
                    if index not in mapping:
                        invalid.append(index)
                        continue
                    translated = mapping[index].strip().replace("\r\n", "\n").replace("\r", "\n")
                    if not translated or not translation_text(original, translated):
                        partial[index] = None
                    elif ([bool(line.strip()) for line in translated.splitlines()]
                          != [bool(line.strip()) for line in original.splitlines()]):
                        invalid.append(index)
                    else:
                        partial[index] = translated
                if invalid:
                    numbers = ", ".join(str(index + 1) for index in invalid[:20])
                    raise LLMResponseFormatError(
                        f"번역 결과 누락 또는 줄바꿈 불일치: 가사 {numbers}번. / "
                        f"Missing translations or incorrect line breaks: lyric rows {numbers}.", partial=partial)
                diagnostic("JSON 구조 검증 통과 (번역 자연스러움은 미검증) / "
                           "JSON structure valid (linguistic quality not verified)", "success")
                return [partial[index] for index, _text in rows]
            except LLMGenerationLimitError as error:
                diagnostic(str(error), "retrying")
                error.diagnosed = activity is not None
                raise
            except LLMResponseFormatError as error:
                diagnostic(str(error), "retrying" if not format_retry else "failed")
                error.diagnosed = activity is not None
                if format_retry:
                    raise
                check_cancel(cancel)
                if activity:
                    activity({"stage": "format_retry", "rows": [index for index, _text in rows]})
                # Retry exactly once with a focused correction. A malformed
                # response must not trigger infinite or billable loops.
                try:
                    return self._translate_batch(rows, c, cancel, neighbors=neighbors,
                        references=references, song_context=song_context, plan=plan,
                        activity=activity, output_tokens=output_tokens,
                        previous_translations=previous_translations,
                        quality_feedback=(quality_feedback + " Previous response violated JSON, ID "
                                          "or line-break requirements. Return only the specified "
                                          "IDs and preserve original line breaks.")[:1200],
                        format_retry=True)
                except TranslationError as repeated:
                    # Keep validated rows from either attempt. The caller's
                    # quality gate will still reject an empty/unchanged row.
                    partial = dict(error.partial)
                    partial.update(repeated.partial)
                    if isinstance(repeated, LLMGenerationLimitError):
                        raise LLMGenerationLimitError(str(repeated), partial=partial,
                                                      diagnosed=repeated.diagnosed) from None
                    if isinstance(repeated, LLMResponseFormatError):
                        raise LLMResponseFormatError(str(repeated), partial=partial,
                                                     diagnosed=repeated.diagnosed,
                                                     splittable=getattr(repeated, "splittable", True)) from None
                    raise TranslationError(str(repeated), partial=partial,
                                           diagnosed=repeated.diagnosed) from None
            except TranslationError as error:
                diagnostic(str(error), "failed")
                error.diagnosed = activity is not None
                raise
            except (KeyError, TypeError, AttributeError, IndexError, ValueError) as error:
                message = "LLM 응답 구조를 읽지 못했습니다. / Invalid LLM response structure."
                diagnostic(f"{message} ({type(error).__name__})", "failed")
                raise TranslationError(message, diagnosed=True) from None
        raise TranslationError("지원하지 않는 번역 서비스입니다. / Unsupported translation provider.")
