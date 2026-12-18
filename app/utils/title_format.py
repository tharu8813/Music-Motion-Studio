"""Title display formatting helpers for simplifying featuring credits."""

from __future__ import annotations

import re

TITLE_FEAT_MODES = ("none", "ellipsis", "count", "remove", "first_last")
TITLE_FEAT_MAX_ARTISTS_RANGE = (1, 10)
DEFAULT_TITLE_FEAT_MAX_ARTISTS = 2

_BRACKET_FEAT_RE = re.compile(
    r"(?P<open>[\(\[（])\s*"
    r"(?P<prefix>(?:featuring|feat|ft)\.|(?:featuring|feat|ft)(?=\s))"
    r"(?P<gap>\s*)"
    r"(?P<body>[^()\[\]（）]+?)"
    r"\s*(?P<close>[\)\]）])",
    re.IGNORECASE,
)

_TRAILING_FEAT_RE = re.compile(
    r"(?P<lead>\s+(?:-\s+)?)"
    r"(?P<prefix>(?:featuring|feat|ft)\.|(?:featuring|feat|ft)(?=\s))"
    r"(?P<gap>\s*)"
    r"(?P<body>.+?)\s*$",
    re.IGNORECASE,
)

_ARTIST_SPLIT_RE = re.compile(
    r"\s*(?:[,，、;]\s*(?:(?:&|and)\s+)?|\s+(?:&|and)\s+)\s*",
    re.IGNORECASE,
)

_MATCHING_CLOSE = {"(": ")", "[": "]", "（": "）"}


def _split_featured_artists(body: str) -> list[str]:
    """Split a featuring artist list into non-empty artist names."""
    parts = [part.strip() for part in _ARTIST_SPLIT_RE.split(body.strip())]
    return [part for part in parts if part]


def _format_artist_list(
    artists: list[str],
    mode: str,
    max_artists: int,
) -> str | None:
    """Return the shortened artist list, or ``None`` if no change is needed."""
    if not artists:
        return None
    if mode == "ellipsis":
        limit = max(TITLE_FEAT_MAX_ARTISTS_RANGE[0], int(max_artists))
        if len(artists) <= limit:
            return None
        return ", ".join(artists[:limit]) + "..."
    if mode == "count":
        if len(artists) <= 1:
            return None
        return f"{artists[0]} 외 {len(artists) - 1}명"
    if mode == "first_last":
        if len(artists) <= 2:
            return None
        return f"{artists[0]}...{artists[-1]}"
    return None


def _remove_span(text: str, start: int, end: int) -> str:
    """Remove ``text[start:end]`` while tidying adjacent whitespace."""
    before = text[:start].rstrip()
    after = text[end:].lstrip()
    if before and after:
        result = f"{before} {after}"
    else:
        result = before or after
    return result or text


def format_display_title(
    title: str,
    mode: str = "none",
    max_artists: int = DEFAULT_TITLE_FEAT_MAX_ARTISTS,
) -> str:
    """Shorten or remove featuring credits in a track title according to ``mode``.

    Supported modes:
    - ``"none"``: return ``title`` unchanged.
    - ``"ellipsis"``: keep up to ``max_artists`` featured artists followed by ``...``.
    - ``"count"``: keep the first featured artist followed by ``외 N명``.
    - ``"remove"``: strip the featuring credit block from the title.
    - ``"first_last"``: keep the first and last featured artists separated by ``...``.
    """
    if not title or mode not in TITLE_FEAT_MODES or mode == "none":
        return title

    # Prefer bracketed featuring blocks: (feat. ...), [feat. ...], （feat. ...）
    for match in _BRACKET_FEAT_RE.finditer(title):
        open_ch = match.group("open")
        close_ch = match.group("close")
        if _MATCHING_CLOSE.get(open_ch) != close_ch:
            continue
        artists = _split_featured_artists(match.group("body"))
        if not artists:
            continue
        if mode == "remove":
            return _remove_span(title, match.start(), match.end())
        formatted = _format_artist_list(artists, mode, max_artists)
        if formatted is None:
            return title
        prefix = match.group("prefix")
        gap = match.group("gap")
        replacement = f"{open_ch}{prefix}{gap}{formatted}{close_ch}"
        return f"{title[:match.start()]}{replacement}{title[match.end():]}"

    # Fallback: unbracketed trailing featuring credit (e.g. "Song feat. A, B, C")
    match = _TRAILING_FEAT_RE.search(title)
    if match is not None and match.start() > 0:
        artists = _split_featured_artists(match.group("body"))
        if artists:
            if mode == "remove":
                return _remove_span(title, match.start(), match.end())
            formatted = _format_artist_list(artists, mode, max_artists)
            if formatted is None:
                return title
            lead = match.group("lead")
            prefix = match.group("prefix")
            gap = match.group("gap")
            return f"{title[:match.start()]}{lead}{prefix}{gap}{formatted}"

    return title
