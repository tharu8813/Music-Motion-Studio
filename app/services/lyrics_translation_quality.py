"""Conservative translation quality gates and consistent-refrain detection.

A valid JSON object does not prove that a translation is faithful or natural.
These guards catch specific failures without claiming semantic verification.
"""
from __future__ import annotations

from collections import defaultdict
import re
import unicodedata

from app.services.lyrics_translation_prompt import lyric_text

_WORDS = re.compile(r"[A-Za-z]+(?:['’][A-Za-z]+)?")
_KOREAN = re.compile(r"[\uac00-\ud7a3]")
_JAPANESE_KANA = re.compile(r"[\u3040-\u30ff]")
_DOTTED_INITIALISM = re.compile(r"(?:[A-Za-z]\.\s*){2,}[A-Za-z][!?.,\s]*$")
# Narrow whitelist of conventional initialisms, not arbitrary capitalized lyrics.
_CONVENTIONAL_ACRONYMS = frozenset({"NASA", "BTS", "USA", "UN", "UNESCO", "CPU", "GPU", "AI", "DJ"})
_VOCAL_FILLERS = frozenset({
    "ooh", "oh", "ohh", "ah", "ahh", "eh", "uh", "uhh",
    "yeah", "yea", "yay", "hey", "yo", "la", "na", "da", "du", "ba",
    "woah", "whoa", "hm", "hmm", "mm", "mmm", "ayy", "ay", "ha", "haha", "woo",
})
_ENGLISH_CLUES = frozenset((
    "a", "an", "and", "are", "as", "at", "be", "been", "but", "can",
    "come", "did", "do", "does", "for", "from", "have", "has", "had",
    "he", "her", "here", "his", "how", "i", "if", "in", "into", "is",
    "it", "just", "like", "love", "me", "my", "no", "not", "of",
    "on", "or", "our", "out", "she", "so", "still", "than", "that",
    "the", "their", "there", "they", "this", "through", "time",
    "to", "too", "up", "us", "was", "we", "were", "what", "when",
    "where", "who", "why", "will", "with", "would", "you", "your",
    "hello", "world", "again",
))


def normalized_source(text: str) -> str:
    return " ".join(unicodedata.normalize("NFC", lyric_text({"text": text})).split()).casefold()


def _english_words(text: str) -> list[str]:
    return _WORDS.findall(text)


def should_translate_english(source: str, source_language: str, target_language: str) -> bool:
    """Conservatively reject a false 'translation unnecessary' for English->Korean.

    Avoid classifying an all-capitals acronym, proper-name-only line, or
    intentional mixed Korean/English code-switch as definitely mistranslated.
    Explicit en-* directions may reject single-word English lyrics.
    """
    if target_language.casefold().split("-")[0] != "ko":
        return False
    words = _english_words(source)
    if not words:
        return False
    if not any(len(word) > 1 and not word.isupper() for word in words):
        return False
    language = source_language.casefold().split("-")[0]
    if language not in {"en", "auto"}:
        return False
    lower = [word.casefold() for word in words]
    clues = bool(_ENGLISH_CLUES.intersection(lower))
    if _KOREAN.search(source):
        # Mixed-language cues still need translation if an actual English
        # phrase is present; do not flag isolated English names or acronyms.
        return (clues and len(words) >= 2 and
                sum(len(word) for word in words if len(word) > 1) >= 6)
    if language == "en":
        return True
    return clues or len(words) >= 3


def _unexpected_han(source: str, translated: str) -> bool:
    def han(char: str) -> bool:
        return ("\u3400" <= char <= "\u9fff" or "\uf900" <= char <= "\ufaff"
                or "\U00020000" <= char <= "\U0002fa1f")
    src = {char for char in source if han(char)}
    return any(han(char) and char not in src for char in translated)


def confidently_unneeded(source: str, source_language: str, target_language: str) -> bool:
    """A conservative exception for empty/unchanged LLM output, not language detection.

    If the language is uncertain, require a translation or explicit user review.
    Never infer that arbitrary Latin text is English or that an uppercase lyric
    is an acronym: those shortcuts silently dropped one-word song lyrics.
    """
    text = lyric_text({"text": source})
    if not text:
        return True
    if (source_language.casefold() != "auto"
            and source_language.casefold() == target_language.casefold()):
        return True
    if (not any(char.isalpha() for char in text) or _DOTTED_INITIALISM.fullmatch(text)
            or text.strip(" .,!?:;") in _CONVENTIONAL_ACRONYMS):
        return True
    target = target_language.casefold().split("-")[0]
    if target == "ko" and _KOREAN.search(text):
        # "BTS와 함께" is less dangerous to recheck than "I love you, 사랑해"
        # being silently marked as already translated.
        return all(not char.isalpha() or bool(_KOREAN.fullmatch(char))
                   or "\u3400" <= char <= "\u9fff" for char in text)
    if target == "ja" and _JAPANESE_KANA.search(text):
        # Kana is positive evidence, unlike shared Han/Kanji characters.
        return all(not char.isalpha() or bool(_JAPANESE_KANA.fullmatch(char))
                   or "\u3400" <= char <= "\u9fff" for char in text)
    if target == "en":
        words = _english_words(text)
        if words and all(not char.isalpha() or ("A" <= char <= "Z" or "a" <= char <= "z") for char in text):
            lower = [word.casefold() for word in words]
            if all(word in _VOCAL_FILLERS for word in lower):
                return True
            src_lang = source_language.casefold().split("-")[0]
            # A Latin-only cue inside a Korean/Japanese/Chinese/Russian song
            # (e.g. "Celebrate", "Hm?") is already English; a model can only
            # echo it, so demanding a "translation" loops forever.
            if src_lang in {"ko", "ja", "zh", "ru"}:
                return True
    return False


# Narrow high-confidence polarity guard. This is NOT a general semantic validator:
# naturally rephrased negatives can be correct without a literal negation word.
_EN_NEGATED_VERB = re.compile(
    r"\b(?:don't|doesn't|didn't|do not|does not|did not|never)\s+"
    r"(?:(?:really|even|ever)\s+)?(?P<verb>miss|love|leave|want|need|remember)\b",
    re.IGNORECASE,
)
_KOREAN_NEGATION = re.compile(
    r"않|없|아니|아냐|못|싫|그만|절대|더\s*이상|(?:^|\s)안(?:\s|$)"
    r"|지\s*마(?:[요라세]|\s|$|[,.!?])|말아|마라|말고")
_KOREAN_POSITIVE_VERBS = {
    "miss": re.compile(r"그리워|보고\s*싶"),
    "love": re.compile(r"사랑해|사랑하|사랑했|좋아해"),
    "leave": re.compile(r"떠났|떠나|가버렸"),
    "want": re.compile(r"원해|원하|바라"),
    "need": re.compile(r"필요해|필요하"),
    "remember": re.compile(r"기억해|기억하"),
}


def obvious_negation_loss(source: str, translated: str) -> bool:
    """Catch select opposite-polarity mistranslations without guessing at lyrics."""
    match = _EN_NEGATED_VERB.search(source)
    if not match or _KOREAN_NEGATION.search(translated):
        return False
    return bool(_KOREAN_POSITIVE_VERBS[match.group("verb").casefold()].search(translated))


def quality_issue(source: str, translated: str | None,
                  source_language: str, target_language: str) -> str | None:
    """A quality signal for targeted retry, not a semantic quality score."""
    unchanged = not translated or normalized_source(translated) == normalized_source(source)
    if unchanged:
        if confidently_unneeded(source, source_language, target_language):
            return None
        if should_translate_english(source, source_language, target_language):
            return "영어 원문을 번역하지 않았습니다. / English lyric was left untranslated."
        return "가사 번역이 누락되었거나 원문 그대로입니다. / Lyric was left untranslated or unchanged."
    if target_language.casefold().split("-")[0] != "ko":
        return None
    if _unexpected_han(source, translated):
        return "한국어 번역에 원문에 없는 한자가 섞였습니다. / Unexpected Han characters in Korean translation."
    if (source_language.casefold().split("-")[0] in {"auto", "en"}
            and obvious_negation_loss(source, translated)):
        return "부정 의미가 긍정으로 바뀐 것으로 보입니다. / A negated phrase appears to have become affirmative."
    if not should_translate_english(source, source_language, target_language):
        return None
    # A model may echo another English sentence instead of translating it.
    if not _KOREAN.search(translated):
        source_words = _english_words(source)
        translated_words = _english_words(translated)
        if source_words and translated_words and (
                len(translated_words) >= 2 or len(translated_words[0]) >= 4):
            return "한국어 대신 영어 문장이 반환됐습니다. / English was returned instead of Korean."
    return None


_PAREN_OPEN = re.compile(r"[(（]")
_WORD_TOKEN = re.compile(r"[\w']+", re.UNICODE)


def _tokens(text: str) -> list[str]:
    return [token.casefold() for token in _WORD_TOKEN.findall(text)]


def _contains_run(longer: list[str], shorter: list[str]) -> bool:
    size = len(shorter)
    return any(longer[i:i + size] == shorter for i in range(len(longer) - size + 1))


def soft_quality_issues(rows: list[tuple[int, str]],
                        values: list[str | None]) -> dict[int, str]:
    """Advisory signals for cue-boundary mistakes, retried once and never fatal.

    A sentence split across several timed cues is the usual place where a model
    repeats a neighbour's words or loses an ad-lib. These heuristics can be
    wrong for legitimate lyrics, so the caller may keep the original on retry.
    """
    flags: dict[int, str] = {}
    previous: tuple[int, str, str] | None = None
    for (index, source), value in zip(rows, values):
        if not value or not value.strip():
            previous = None
            continue
        if len(_PAREN_OPEN.findall(source)) != len(_PAREN_OPEN.findall(value)):
            flags[index] = ("괄호 안 추임새·보조 가사가 빠지거나 늘었습니다. / "
                            "A parenthetical ad-lib was dropped, added or duplicated.")
        if previous is not None and previous[0] + 1 == index:
            prev_source, prev_value = previous[1], previous[2]
            sa, sb = _tokens(prev_source), _tokens(source)
            # Refrain variants ("One more sleep" / "One more sleep (Yeah)") overlap
            # in the source too, so a shared translation is expected, not a slip.
            related = bool(sa and sb) and _contains_run(
                sa if len(sa) >= len(sb) else sb, sb if len(sa) >= len(sb) else sa)
            if not related and normalized_source(prev_source) != normalized_source(source):
                a, b = _tokens(prev_value), _tokens(value)
                shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
                if len(shorter) >= 3 and _contains_run(longer, shorter):
                    flags.setdefault(index, (
                        "이웃한 줄의 번역과 겹칩니다. 이 줄의 원문에 있는 내용만 번역하세요. / "
                        "Translation overlaps the neighbouring cue; translate only this cue's own words."))
        previous = (index, source, value)
    return flags


def stable_refrain_sources(cues: list[dict]) -> set[str]:
    """Only standardize exact repeated lines with substantial refrain evidence.

    An isolated word such as 'run' can change meaning; repeated neighboring
    lines or a recurring substantial phrase are stronger signals of a chorus.
    """
    texts = [normalized_source(lyric_text(cue)) for cue in cues]
    positions: dict[str, list[int]] = defaultdict(list)
    for i, source in enumerate(texts):
        if len(source) >= 7:
            positions[source].append(i)
    result = set()
    for source, indices in positions.items():
        if len(indices) < 2:
            continue
        if len(source) >= 20 and len(indices) >= 3:
            result.add(source)
            continue
        if len(source) < 12:
            continue
        for a in range(len(indices)):
            for b in range(a + 1, len(indices)):
                i, j = indices[a], indices[b]
                previous = (i > 0 and j > 0 and len(texts[i-1]) >= 7
                            and texts[i-1] == texts[j-1])
                following = (i+1 < len(texts) and j+1 < len(texts)
                             and len(texts[i+1]) >= 7 and texts[i+1] == texts[j+1])
                if previous or following:
                    result.add(source)
                    break
            if source in result:
                break
    return result


def rolling_translation_memory(history: list[tuple[int, str, str]], *,
                               max_chars: int = 1800, max_recent: int = 10) -> list[dict]:
    """Include previous translated lines, not only matching repeated originals.

    Retain a brief initial style anchor plus recent contiguous context. Never
    store this history outside the current translation request.
    """
    if not history:
        return []
    selected = history[-max_recent:]
    if len(history) > max_recent + 2:
        selected = history[:2] + selected
    seen, result, remaining = set(), [], max_chars
    for index, source, translated in reversed(selected):
        if index in seen or not translated:
            continue
        seen.add(index)
        size = len(source) + len(translated)
        if size > remaining:
            continue
        result.append({"id": index, "source_text": source, "text": translated})
        remaining -= size
    result.reverse()
    return result
