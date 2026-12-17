"""Download pinned Google Fonts into the application's private font library."""

from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Event
from typing import NamedTuple
from urllib.parse import quote
from urllib.request import urlopen

from PySide6.QtCore import QStandardPaths

from app.services.font_catalog import BASE_URL, FONTS


class OnlineFont(NamedTuple):
    name: str
    file: str
    languages: str
    size: int
    digest: str

    @property
    def path(self) -> Path:
        root = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation)
        return Path(root or Path.home() / ".playlist-canvas") / "fonts" / self.file


CATALOG = tuple(OnlineFont(*row) for row in FONTS)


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


def fetch_font_data(font: OnlineFont, cancelled: Event) -> bytes | None:
    """Read a verified font into memory without installing or saving it."""
    if cancelled.is_set():
        return None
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


def download_font(font: OnlineFont, cancelled: Event, preview: bytes | None = None) -> Path | None:
    if cancelled.is_set():
        return None
    path = font.path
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
