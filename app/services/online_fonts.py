"""Download online open-source fonts into the application's private font library."""

from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from threading import Event
import time
from typing import NamedTuple
from urllib.parse import quote, quote_plus
from urllib.request import Request, urlopen

from PySide6.QtCore import QStandardPaths

from app.services.font_catalog import BASE_URL, COMMUNITY_FONTS, FONTS, KOREAN_FONT_ALIASES


_FONTSOURCE_LIST_URL = "https://api.fontsource.org/v1/fonts"
_FONTSOURCE_DETAIL_URL = "https://api.fontsource.org/v1/fonts/{font_id}"
_FONTSHARE_LIST_URL = "https://api.fontshare.com/v2/fonts"
_GOOGLE_CSS2_URL = "https://fonts.googleapis.com/css2"
_CATALOG_CACHE_TTL_SECONDS = 24 * 60 * 60
_CATALOG_CACHE_VERSION = 1
_MAX_PREVIEW_FULL_BYTES = 6 * 1024 * 1024
_MAX_FONT_BYTES = 64 * 1024 * 1024
_BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
_TTF_CSS_UA = "Python-urllib/3.11"
_CSS_URL_RE = re.compile(r"url\((https://[^)\s'\"]+)\)")
_FONT_MAGIC_HEADERS = (b"\x00\x01\x00\x00", b"OTTO", b"true", b"ttcf")


def _fonts_root() -> Path:
    root = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation)
    return Path(root or Path.home() / ".playlist-canvas") / "fonts"


def _previews_root() -> Path:
    return _fonts_root() / "_previews"


def _catalog_cache_path() -> Path:
    return _fonts_root() / "_catalog_cache.json"


class OnlineFont(NamedTuple):
    name: str
    file: str
    languages: str
    size: int = 0
    digest: str = ""
    source: str = "google"
    download_url: str = ""
    source_id: str = ""
    license_name: str = "OFL"
    korean_name: str = ""

    @property
    def path(self) -> Path:
        return _fonts_root() / self.file

    @property
    def is_pinned_google(self) -> bool:
        return self.source == "google" and bool(self.digest) and not self.download_url

    @property
    def display_alias(self) -> str:
        return self.korean_name or KOREAN_FONT_ALIASES.get(self.name, "")


_PINNED_GOOGLE = tuple(
    OnlineFont(
        name=row[0],
        file=row[1],
        languages=row[2],
        size=row[3],
        digest=row[4],
        source="google",
        license_name="OFL",
        korean_name=KOREAN_FONT_ALIASES.get(row[0], ""),
    )
    for row in FONTS
)

_COMMUNITY_CATALOG = tuple(
    OnlineFont(
        name=row[0],
        file=row[1],
        languages=row[2],
        size=row[3],
        digest="",
        source="community",
        download_url=row[4],
        license_name=row[5],
        korean_name=row[6],
    )
    for row in COMMUNITY_FONTS
)

CATALOG = tuple(sorted(_PINNED_GOOGLE + _COMMUNITY_CATALOG, key=lambda f: f.name.casefold()))


def iter_downloaded_fonts() -> list[Path]:
    """Return all font files previously saved in the application's private font folder."""
    root = _fonts_root()
    if not root.is_dir():
        return []
    result: list[Path] = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        if "_previews" in path.parts:
            continue
        if path.suffix.lower() in {".ttf", ".otf"}:
            result.append(path)
    return result


def _is_valid_font_bytes(data: bytes | None) -> bool:
    return bool(data) and len(data) >= 128 and data[:4] in _FONT_MAGIC_HEADERS


def _save(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    output = NamedTemporaryFile(dir=path.parent, delete=False)
    temp = Path(output.name)
    try:
        with output:
            output.write(data)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def _http_read(
    url: str,
    *,
    cancelled: Event | None = None,
    timeout: int = 20,
    user_agent: str = _BROWSER_UA,
    max_bytes: int = _MAX_FONT_BYTES,
) -> bytes | None:
    if cancelled is not None and cancelled.is_set():
        return None
    req = Request(url, headers={"User-Agent": user_agent})
    data = bytearray()
    with urlopen(req, timeout=timeout) as response:
        while len(data) <= max_bytes:
            if cancelled is not None and cancelled.is_set():
                return None
            chunk = response.read(65536)
            if not chunk:
                break
            data.extend(chunk)
    if len(data) > max_bytes:
        raise ValueError("Font payload exceeds size limit")
    return bytes(data)


def _resolve_google_css2_ttf_url(family: str, *, text: str = "", cancelled: Event | None = None) -> str:
    query = f"family={quote_plus(family)}"
    if text:
        query += f"&text={quote(text, safe='')}"
    css_bytes = _http_read(
        f"{_GOOGLE_CSS2_URL}?{query}",
        cancelled=cancelled,
        timeout=15,
        user_agent=_TTF_CSS_UA,
        max_bytes=512 * 1024,
    )
    if not css_bytes:
        return ""
    css = css_bytes.decode("utf-8", errors="ignore")
    matches = _CSS_URL_RE.findall(css)
    return matches[0] if matches else ""


def _resolve_fontsource_ttf_url(font: OnlineFont, cancelled: Event | None = None) -> str:
    if not font.source_id:
        return ""
    payload = _http_read(
        _FONTSOURCE_DETAIL_URL.format(font_id=quote(font.source_id, safe="")),
        cancelled=cancelled,
        timeout=15,
        user_agent=_BROWSER_UA,
        max_bytes=2 * 1024 * 1024,
    )
    if not payload:
        return ""
    detail = json.loads(payload.decode("utf-8"))
    variants = detail.get("variants") or {}
    if not isinstance(variants, dict) or not variants:
        return ""
    weight_key = "400" if "400" in variants else sorted(
        variants.keys(),
        key=lambda w: abs(int(w) - 400) if str(w).isdigit() else 9999,
    )[0]
    styles = variants.get(weight_key) or {}
    subset_map = styles.get("normal") or (next(iter(styles.values())) if styles else {})
    if not isinstance(subset_map, dict) or not subset_map:
        return ""
    preferred = [detail.get("defSubset", ""), "korean", "japanese", "chinese-simplified", "latin"]
    for key in preferred:
        if key and key in subset_map:
            url = (subset_map[key].get("url") or {}).get("ttf")
            if url:
                return str(url)
    for entry in subset_map.values():
        url = (entry.get("url") or {}).get("ttf")
        if url:
            return str(url)
    return ""


def fetch_font_data(font: OnlineFont, cancelled: Event) -> bytes | None:
    """Read a verified font into memory without installing or saving it."""
    if cancelled.is_set():
        return None
    if font.is_pinned_google:
        data = bytearray()
        with urlopen(BASE_URL + quote(font.file), timeout=20) as response:
            while len(data) <= font.size:
                if cancelled.is_set():
                    return None
                chunk = response.read(65536)
                if not chunk:
                    break
                data.extend(chunk)
        if len(data) != font.size or sha256(data).hexdigest() != font.digest:
            raise ValueError("Invalid font download")
        return bytes(data)

    url = font.download_url
    if not url and font.source == "google":
        url = _resolve_google_css2_ttf_url(font.name, cancelled=cancelled)
    elif not url and font.source == "fontsource":
        url = _resolve_fontsource_ttf_url(font, cancelled=cancelled)
    if not url or cancelled.is_set():
        return None
    data = _http_read(url, cancelled=cancelled, timeout=25)
    if data is None or cancelled.is_set():
        return None
    if not _is_valid_font_bytes(data):
        raise ValueError("Invalid font payload")
    return data


def _preview_cache_file(font: OnlineFont, sample_text: str, *, is_subset: bool) -> Path:
    suffix = Path(font.file).suffix.lower()
    if suffix not in {".ttf", ".otf"}:
        suffix = ".ttf"
    tag = f"sub:{sample_text}" if is_subset else "full"
    digest = sha256(f"{font.source}:{font.name}:{tag}".encode("utf-8")).hexdigest()[:24]
    return _previews_root() / f"{digest}{suffix}"


def read_cached_preview(font: OnlineFont, sample_text: str) -> tuple[bytes | None, bool]:
    """Return cached preview font bytes from disk if available: (bytes, is_subset)."""
    for is_subset in (False, True):
        candidate = _preview_cache_file(font, sample_text, is_subset=is_subset)
        if candidate.is_file():
            try:
                data = candidate.read_bytes()
                if _is_valid_font_bytes(data):
                    return data, is_subset
            except OSError:
                pass
    return None, False


def fetch_preview_font_data(
    font: OnlineFont,
    sample_text: str,
    cancelled: Event,
) -> tuple[bytes | None, bool]:
    """Fetch lightweight preview bytes for a font list item: (data, is_subset)."""
    if cancelled.is_set():
        return None, False
    cached, is_subset = read_cached_preview(font, sample_text)
    if cached is not None:
        return cached, is_subset

    if font.source == "google":
        unique_chars = "".join(dict.fromkeys(sample_text or font.name))
        url = _resolve_google_css2_ttf_url(font.name, text=unique_chars, cancelled=cancelled)
        if not url or cancelled.is_set():
            return None, True
        data = _http_read(url, cancelled=cancelled, timeout=15, max_bytes=2 * 1024 * 1024)
        if data is None or cancelled.is_set() or not _is_valid_font_bytes(data):
            return None, True
        try:
            _save(_preview_cache_file(font, sample_text, is_subset=True), data)
        except OSError:
            pass
        return data, True

    if font.size and font.size > _MAX_PREVIEW_FULL_BYTES:
        return None, False

    data = fetch_font_data(font, cancelled)
    if data is None or cancelled.is_set():
        return None, False
    if len(data) <= _MAX_PREVIEW_FULL_BYTES:
        try:
            _save(_preview_cache_file(font, sample_text, is_subset=False), data)
        except OSError:
            pass
    return data, False


def download_font(font: OnlineFont, cancelled: Event, preview: bytes | None = None) -> Path | None:
    if cancelled.is_set():
        return None
    path = font.path
    if font.is_pinned_google:
        license_path = path.with_name("OFL.txt")
        if (path.is_file() and license_path.is_file() and path.stat().st_size == font.size
                and sha256(path.read_bytes()).hexdigest() == font.digest):
            return path
        url = BASE_URL + quote(font.file)
        with urlopen(url.rsplit("/", 1)[0] + "/OFL.txt", timeout=15) as response:
            license_text = response.read(65536)
        if b"OPEN FONT LICENSE" not in license_text.upper():
            raise ValueError("Invalid font license")
        if cancelled.is_set():
            return None
        if preview is not None and sha256(preview).hexdigest() != font.digest:
            raise ValueError("Invalid preview font")
        data = preview if preview is not None else fetch_font_data(font, cancelled)
        if data is None or cancelled.is_set():
            return None
        _save(license_path, license_text)
        _save(path, data)
        return path

    if path.is_file():
        try:
            if _is_valid_font_bytes(path.read_bytes()):
                return path
        except OSError:
            pass
    data = preview if _is_valid_font_bytes(preview) else fetch_font_data(font, cancelled)
    if data is None or cancelled.is_set():
        return None
    if not _is_valid_font_bytes(data):
        raise ValueError("Invalid font download")
    _save(path, data)
    license_note = f"{font.name}\nSource: {font.source}\nLicense: {font.license_name}\n".encode("utf-8")
    _save(path.with_name("LICENSE.txt"), license_note)
    return path


def _subsets_to_languages(subsets: list[str] | tuple[str, ...]) -> str:
    subset_set = {str(s).lower() for s in subsets}
    flags = ""
    if "korean" in subset_set:
        flags += "k"
    if "latin" in subset_set or "latin-ext" in subset_set:
        flags += "e"
    if "japanese" in subset_set:
        flags += "j"
    if any(s.startswith("chinese") for s in subset_set):
        flags += "c"
    return flags


def _parse_fontsource_items(raw_items: list[dict]) -> list[OnlineFont]:
    fonts: list[OnlineFont] = []
    for item in raw_items:
        font_id = str(item.get("id") or "").strip()
        family = str(item.get("family") or "").strip()
        if not font_id or not family:
            continue
        languages = _subsets_to_languages(item.get("subsets") or ())
        if not languages:
            continue
        kind = str(item.get("type") or "").lower()
        weights = item.get("weights") or []
        license_name = str(item.get("license") or "OFL").strip() or "OFL"
        if kind == "google":
            fonts.append(OnlineFont(
                name=family,
                file=f"google/{font_id}.ttf",
                languages=languages,
                size=0,
                digest="",
                source="google",
                source_id=font_id,
                license_name=license_name,
                korean_name=KOREAN_FONT_ALIASES.get(family, ""),
            ))
        elif weights:
            fonts.append(OnlineFont(
                name=family,
                file=f"fontsource/{font_id}.ttf",
                languages=languages,
                size=0,
                digest="",
                source="fontsource",
                source_id=font_id,
                license_name=license_name,
                korean_name=KOREAN_FONT_ALIASES.get(family, ""),
            ))
    return fonts


def _parse_fontshare_items(payload: dict) -> list[OnlineFont]:
    fonts: list[OnlineFont] = []
    for item in payload.get("fonts") or ():
        name = str(item.get("name") or "").strip()
        slug = str(item.get("slug") or "").strip()
        styles = item.get("styles") or ()
        if not name or not slug or not styles:
            continue
        chosen = None
        for style in styles:
            if not style.get("file"):
                continue
            weight_num = (style.get("weight") or {}).get("number")
            if style.get("default") or weight_num == 400:
                chosen = style
                if weight_num == 400:
                    break
        if chosen is None:
            chosen = next((s for s in styles if s.get("file")), None)
        if chosen is None:
            continue
        file_url = str(chosen["file"])
        if file_url.startswith("//"):
            file_url = "https:" + file_url
        if not file_url.endswith(".ttf"):
            file_url += ".ttf"
        fonts.append(OnlineFont(
            name=name,
            file=f"fontshare/{slug}.ttf",
            languages="e",
            size=0,
            digest="",
            source="fontshare",
            download_url=file_url,
            source_id=slug,
            license_name="ITF Free Font",
        ))
    return fonts


def merge_catalog(extra: list[OnlineFont] | tuple[OnlineFont, ...]) -> tuple[OnlineFont, ...]:
    """Merge remote fonts with the built-in catalog, keeping built-in entries authoritative."""
    by_key: dict[str, OnlineFont] = {}
    for font in CATALOG:
        by_key[font.name.casefold()] = font
    for font in extra:
        key = font.name.casefold()
        if key not in by_key:
            by_key[key] = font
    return tuple(sorted(by_key.values(), key=lambda f: f.name.casefold()))


def load_cached_catalog() -> tuple[tuple[OnlineFont, ...], bool]:
    """Load merged catalog from disk cache if present. Returns (catalog, is_fresh)."""
    cache_file = _catalog_cache_path()
    if not cache_file.is_file():
        return CATALOG, False
    try:
        raw = json.loads(cache_file.read_text(encoding="utf-8"))
        if raw.get("version") != _CATALOG_CACHE_VERSION:
            return CATALOG, False
        entries = [OnlineFont(*row) for row in raw.get("fonts", ())]
        fresh = (time.time() - float(raw.get("timestamp", 0))) < _CATALOG_CACHE_TTL_SECONDS
        return merge_catalog(entries), fresh
    except Exception:
        return CATALOG, False


def fetch_remote_catalog(cancelled: Event | None = None) -> tuple[OnlineFont, ...]:
    """Fetch extended font catalogs from Fontsource (Google + open-source) and Fontshare."""
    extra: list[OnlineFont] = []
    try:
        fs_bytes = _http_read(_FONTSOURCE_LIST_URL, cancelled=cancelled, timeout=20, max_bytes=8 * 1024 * 1024)
        if fs_bytes:
            extra.extend(_parse_fontsource_items(json.loads(fs_bytes.decode("utf-8"))))
    except Exception:
        pass
    if cancelled is not None and cancelled.is_set():
        return CATALOG
    try:
        fsh_bytes = _http_read(_FONTSHARE_LIST_URL, cancelled=cancelled, timeout=20, max_bytes=8 * 1024 * 1024)
        if fsh_bytes:
            extra.extend(_parse_fontshare_items(json.loads(fsh_bytes.decode("utf-8"))))
    except Exception:
        pass
    if not extra:
        return CATALOG
    merged = merge_catalog(extra)
    try:
        payload = json.dumps(
            {
                "version": _CATALOG_CACHE_VERSION,
                "timestamp": time.time(),
                "fonts": [list(font) for font in extra],
            },
            ensure_ascii=False,
        ).encode("utf-8")
        _save(_catalog_cache_path(), payload)
    except OSError:
        pass
    return merged
