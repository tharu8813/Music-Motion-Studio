"""Search and apply a font without installing it system-wide."""

from threading import Event

from PySide6.QtCore import QEvent, QObject, QRunnable, QThreadPool, QTimer, Qt, Signal, Slot
from PySide6.QtGui import QCursor, QFontDatabase
from PySide6.QtWidgets import (
    QDialog, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QPushButton, QTabBar, QVBoxLayout,
)

from app.services.online_fonts import CATALOG, OnlineFont, download_font, fetch_font_data
from app.utils.font_loader import load_application_font


_KOREAN_NAMES = {
    "Bagel Fat One": "베이글 팻 원", "Black Han Sans": "검은고딕", "Cute Font": "귀여운 폰트",
    "Do Hyeon": "도현", "Dokdo": "독도", "Dongle": "동글", "East Sea Dokdo": "동해 독도",
    "Gaegu": "개구", "Gamja Flower": "감자꽃", "Gowun Batang": "고운바탕",
    "Gowun Dodum": "고운돋움", "Gugi": "구기", "Hahmlet": "함렛", "Hi Melody": "하이멜로디",
    "IBM Plex Sans KR": "IBM 플렉스 산스", "Jua": "주아", "Kirang Haerang": "기랑해랑",
    "Nanum Brush Script": "나눔손글씨 붓", "Nanum Gothic": "나눔고딕",
    "Nanum Myeongjo": "나눔명조", "Nanum Pen Script": "나눔손글씨 펜",
    "Noto Sans KR": "노토 산스", "Noto Serif KR": "노토 세리프", "Poor Story": "푸어스토리",
    "Single Day": "싱글데이", "Song Myung": "송명", "Stylish": "스타일리시", "Yeon Sung": "연성",
}


class _Result(QObject):
    ready = Signal(str)
    preview = Signal(object)


class _Download(QRunnable):
    def __init__(self, font: OnlineFont, *, preview_only=False, cached=None):
        super().__init__()
        self.font = font
        self.cancelled = Event()
        self.result = _Result()
        self.preview_only = preview_only
        self.cached = cached

    def run(self):
        try:
            result = (fetch_font_data(self.font, self.cancelled) if self.preview_only
                      else download_font(self.font, self.cancelled, self.cached))
        except Exception:
            result = None
        if not self.cancelled.is_set():
            if self.preview_only:
                self.result.preview.emit(result)
            else:
                self.result.ready.emit(str(result) if result else "")


class OnlineFontDialog(QDialog):
    preview_changed = Signal(str)

    def __init__(self, parent, korean: bool, language: int = 0):
        super().__init__(parent)
        self.korean = korean
        self.path = ""
        self.worker = None
        self._hovered = None
        self._preview_worker = None
        self._preview_id = -1
        self._cache: dict[OnlineFont, bytes] = {}
        self._delay = QTimer(self)
        self._delay.setSingleShot(True)
        self._delay.timeout.connect(self._preview)
        self.setWindowTitle("온라인 글꼴" if korean else "Online fonts")
        self.resize(470, 540)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Google Fonts  ·  SIL Open Font License"))
        self.tabs = QTabBar()
        for label in (("전체", "한국어", "영어", "일본어", "중국어") if korean else
                      ("All", "Korean", "English", "Japanese", "Chinese")):
            self.tabs.addTab(label)
        self.tabs.setCurrentIndex(language)
        layout.addWidget(self.tabs)
        self.search = QLineEdit()
        self.search.setPlaceholderText("글꼴 이름 검색" if korean else "Search font names")
        self.search.setClearButtonEnabled(True)
        layout.addWidget(self.search)
        self.listing = QListWidget()
        self.listing.setMouseTracking(True)
        self.listing.viewport().installEventFilter(self)
        self.listing.verticalScrollBar().valueChanged.connect(self._scroll_preview)
        layout.addWidget(self.listing, 1)
        self.hint = QLabel()
        layout.addWidget(self.hint)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        buttons = QHBoxLayout()
        buttons.addStretch()
        cancel = QPushButton("취소" if korean else "Cancel")
        cancel.clicked.connect(self.reject)
        buttons.addWidget(cancel)
        self.apply_button = QPushButton()
        self.apply_button.setObjectName("primaryButton")
        self.apply_button.setDefault(True)
        buttons.addWidget(self.apply_button)
        layout.addLayout(buttons)
        self.tabs.currentChanged.connect(self._filter)
        self.search.textChanged.connect(self._filter)
        self.listing.currentItemChanged.connect(self._selection)
        self.listing.itemDoubleClicked.connect(self._start)
        self.apply_button.clicked.connect(self._start)
        self._filter()

    def showEvent(self, event):
        super().showEvent(event)
        # Keep the middle of the canvas visible while browsing.
        if self.parentWidget():
            area = self.screen().availableGeometry()
            parent = self.parentWidget().window().frameGeometry()
            self.move(max(area.left(), min(parent.right(), area.right()) - self.width() - 12),
                      max(area.top(), min(parent.center().y() - self.height() // 2,
                                          area.bottom() - self.height() - 40)))

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.MouseMove:
            self._hover(self.listing.itemAt(event.position().toPoint()))
        elif event.type() in (QEvent.Type.Leave, QEvent.Type.Hide):
            self._hover(None)
        return super().eventFilter(watched, event)

    def _scroll_preview(self):
        viewport = self.listing.viewport()
        if viewport.underMouse():
            self._hover(self.listing.itemAt(viewport.mapFromGlobal(QCursor.pos())))

    def _hover(self, item):
        font = CATALOG[item.data(Qt.ItemDataRole.UserRole)] if item else None
        if font == self._hovered or self.worker:
            return
        self._clear_preview()
        self._hovered = font
        if font:
            self._delay.start(280)

    def _clear_preview(self):
        self._delay.stop()
        if self._preview_worker:
            self._preview_worker.cancelled.set()
            self._preview_worker = None
        if self._hovered:
            self.preview_changed.emit("")
            self._hovered = None
        if self._preview_id >= 0:
            QFontDatabase.removeApplicationFont(self._preview_id)
            self._preview_id = -1
        self.hint.setText("글꼴에 마우스를 올리면 캔버스에서 미리 볼 수 있습니다."
                          if self.korean else "Hover over a font to preview it on the canvas.")

    def _preview(self):
        font = self._hovered
        if not font:
            return
        if font.path.is_file():
            families = load_application_font(font.path)
            if families:
                self._show_family(families[0])
                return
        if font in self._cache:
            self._register_preview(self._cache[font])
            return
        self.hint.setText(f"{font.name} · 미리보기 로딩 중…" if self.korean else f"Loading {font.name}…")
        self._preview_worker = _Download(font, preview_only=True)
        self._preview_worker.result.preview.connect(self._received)
        QThreadPool.globalInstance().start(self._preview_worker)

    @Slot(object)
    def _received(self, data):
        if not self._preview_worker or self.sender() is not self._preview_worker.result:
            return
        self._preview_worker = None
        if data:
            while self._cache and sum(map(len, self._cache.values())) + len(data) > 32 * 1024**2:
                del self._cache[next(iter(self._cache))]
            self._cache[self._hovered] = data
        self._register_preview(data)

    def _register_preview(self, data):
        if data:
            self._preview_id = QFontDatabase.addApplicationFontFromData(data)
            if self._preview_id >= 0:
                families = QFontDatabase.applicationFontFamilies(self._preview_id)
                if families:
                    self._show_family(families[0])
                    return
        self.hint.setText("미리보기를 불러올 수 없습니다." if self.korean else "Preview unavailable.")

    def _show_family(self, family):
        self.preview_changed.emit(family)
        self.hint.setText(f"미리보기 · {family}" if self.korean else f"Preview · {family}")

    def _filter(self):
        self._clear_preview()
        language = ("", "k", "e", "j", "c")[self.tabs.currentIndex()]
        query = "".join(self.search.text().casefold().split())
        self.listing.clear()
        for index, font in enumerate(CATALOG):
            alias = _KOREAN_NAMES.get(font.name, "")
            names = f"{font.name} {alias}".casefold().replace(" ", "")
            if language not in font.languages or query not in names:
                continue
            label = f"{alias}  ·  {font.name}" if self.korean and alias else font.name
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, index)
            self.listing.addItem(item)
        self.listing.setCurrentRow(0)
        self._selection()

    def _selection(self):
        item = self.listing.currentItem()
        self.apply_button.setEnabled(item is not None)
        self.apply_button.setText("다운로드 및 적용" if self.korean else "Download && apply")
        if item is None:
            self.status.setText("검색 결과가 없습니다." if self.korean else "No matching fonts.")
            return
        font = CATALOG[item.data(Qt.ItemDataRole.UserRole)]
        if font.path.is_file():
            self.apply_button.setText("적용" if self.korean else "Apply")
            self.status.setText("이미 다운로드한 글꼴입니다." if self.korean else "Already downloaded.")
        else:
            note = "앱 전용 폴더에 저장합니다." if self.korean else "Saved in the app's font folder."
            self.status.setText(f"{font.size / 1_000_000:.2f} MB  ·  {note}")

    @Slot()
    def _start(self):
        item = self.listing.currentItem()
        if item is None or self.worker:
            return
        font = CATALOG[item.data(Qt.ItemDataRole.UserRole)]
        self._clear_preview()
        self.worker = _Download(font, cached=self._cache.get(font))
        self.worker.result.ready.connect(self._finish)
        self.status.setText("글꼴을 준비하고 있습니다…" if self.korean else "Preparing font…")
        for widget in (self.apply_button, self.search, self.tabs, self.listing):
            widget.setEnabled(False)
        QThreadPool.globalInstance().start(self.worker)

    @Slot(str)
    def _finish(self, path):
        if self.worker is None:
            return
        self.worker = None
        if path:
            self.path = path
            self.accept()
            return
        for widget in (self.apply_button, self.search, self.tabs, self.listing):
            widget.setEnabled(True)
        self.status.setText("다운로드에 실패했습니다. 인터넷 연결과 저장 공간을 확인하세요."
                            if self.korean else "Download failed. Check your connection and disk space.")

    def done(self, result):
        self._clear_preview()
        self._cache.clear()
        if self.worker:
            self.worker.cancelled.set()
            self.worker = None
        super().done(result)
