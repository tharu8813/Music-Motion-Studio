"""Search, preview, and apply online open-source fonts without installing them system-wide."""

from __future__ import annotations

from threading import Event

from PySide6.QtCore import QEvent, QObject, QRunnable, QSize, QThreadPool, QTimer, Qt, Signal, Slot
from PySide6.QtGui import QCursor, QFont, QFontDatabase
from PySide6.QtWidgets import (
    QComboBox, QDialog, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QPushButton, QTabBar, QVBoxLayout,
)

from app.ui.dialog_chrome import add_window_title_header
from app.services.online_fonts import (
    CATALOG,
    OnlineFont,
    download_font,
    fetch_font_data,
    fetch_preview_font_data,
    fetch_remote_catalog,
    load_cached_catalog,
    read_cached_preview,
)
from app.utils.font_loader import load_application_font


_SOURCE_OPTIONS = (
    ("", "전체 출처", "All sources"),
    ("google", "Google Fonts", "Google Fonts"),
    ("fontshare", "Fontshare", "Fontshare"),
    ("fontsource", "Fontsource", "Fontsource"),
    ("community", "한국어 오픈소스", "Korean Open Source"),
)
_SOURCE_DISPLAY = {key: (ko, en) for key, ko, en in _SOURCE_OPTIONS if key}
_MAX_CONCURRENT_LIST_PREVIEWS = 4
_LIST_ITEM_HEIGHT = 34
_LIST_PREVIEW_PT = 12


class _Result(QObject):
    ready = Signal(str)
    preview = Signal(object)
    list_preview = Signal(object, object, bool)
    catalog_ready = Signal(object)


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


class _ListPreviewWorker(QRunnable):
    def __init__(self, font: OnlineFont, sample_text: str):
        super().__init__()
        self.font = font
        self.sample_text = sample_text
        self.cancelled = Event()
        self.result = _Result()

    def run(self):
        try:
            data, is_subset = fetch_preview_font_data(self.font, self.sample_text, self.cancelled)
        except Exception:
            data, is_subset = None, False
        if not self.cancelled.is_set():
            self.result.list_preview.emit(self.font, data, is_subset)


class _CatalogWorker(QRunnable):
    def __init__(self):
        super().__init__()
        self.cancelled = Event()
        self.result = _Result()

    def run(self):
        try:
            catalog = fetch_remote_catalog(self.cancelled)
        except Exception:
            catalog = CATALOG
        if not self.cancelled.is_set():
            self.result.catalog_ready.emit(catalog)


class OnlineFontDialog(QDialog):
    preview_changed = Signal(str)

    def __init__(self, parent, korean: bool, language: int = 0, *, auto_fetch_remote: bool = True):
        super().__init__(parent)
        self.korean = korean
        self.path = ""
        self.worker = None
        self._hovered: OnlineFont | None = None
        self._preview_worker = None
        self._preview_id = -1
        self._cache: dict[OnlineFont, bytes] = {}
        self._catalog: tuple[OnlineFont, ...]
        self._catalog, catalog_fresh = load_cached_catalog()
        self._catalog_worker: _CatalogWorker | None = None
        self._loading_catalog = False

        # Per-item list font preview state.
        self._system_families: set[str] = set(QFontDatabase.families())
        self._list_preview_ids: dict[OnlineFont, tuple[int, bool]] = {}
        self._list_preview_families: dict[OnlineFont, str] = {}
        self._list_preview_failed: set[OnlineFont] = set()
        self._list_preview_workers: dict[OnlineFont, _ListPreviewWorker] = {}
        self._font_to_item: dict[OnlineFont, QListWidgetItem] = {}

        self._delay = QTimer(self)
        self._delay.setSingleShot(True)
        self._delay.timeout.connect(self._preview)

        self._visible_timer = QTimer(self)
        self._visible_timer.setSingleShot(True)
        self._visible_timer.timeout.connect(self._load_visible_previews)

        self.setWindowTitle("온라인 글꼴" if korean else "Online fonts")
        self.resize(520, 580)
        layout = QVBoxLayout(self)

        self.header = QLabel()
        layout.addWidget(self.header)
        add_window_title_header(self, layout, self.header)

        self.tabs = QTabBar()
        for label in (("전체", "한국어", "영어", "일본어", "중국어") if korean else
                      ("All", "Korean", "English", "Japanese", "Chinese")):
            self.tabs.addTab(label)
        self.tabs.setCurrentIndex(language)
        layout.addWidget(self.tabs)

        filter_row = QHBoxLayout()
        filter_row.setSpacing(6)
        self.search = QLineEdit()
        self.search.setPlaceholderText("글꼴 이름 검색" if korean else "Search font names")
        self.search.setClearButtonEnabled(True)
        filter_row.addWidget(self.search, 1)

        self.source_combo = QComboBox()
        for key, ko, en in _SOURCE_OPTIONS:
            self.source_combo.addItem(ko if korean else en, key)
        filter_row.addWidget(self.source_combo)
        layout.addLayout(filter_row)

        self.listing = QListWidget()
        self.listing.setUniformItemSizes(True)
        self.listing.setMouseTracking(True)
        self.listing.viewport().installEventFilter(self)
        self.listing.verticalScrollBar().valueChanged.connect(self._on_scroll)
        layout.addWidget(self.listing, 1)

        self.hint = QLabel()
        self.hint.setObjectName("mutedLabel")
        layout.addWidget(self.hint)
        self.status = QLabel()
        self.status.setObjectName("mutedLabel")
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
        self.source_combo.currentIndexChanged.connect(self._filter)
        self.listing.currentItemChanged.connect(self._selection)
        self.listing.itemDoubleClicked.connect(self._start)
        self.apply_button.clicked.connect(self._start)

        self._update_header()
        self._filter()
        if auto_fetch_remote and not catalog_fresh:
            self._start_catalog_refresh()

    def _update_header(self) -> None:
        count = len(self._catalog)
        if self.korean:
            base = f"Google Fonts · Fontshare · Fontsource · 한국어 오픈소스 ({count:,}종)"
            if self._loading_catalog:
                base += "  ·  목록 확장 중…"
        else:
            base = f"Google Fonts · Fontshare · Fontsource · Open Source ({count:,} fonts)"
            if self._loading_catalog:
                base += "  ·  Loading more…"
        self.header.setText(base)

    def _start_catalog_refresh(self) -> None:
        self._loading_catalog = True
        self._update_header()
        worker = _CatalogWorker()
        worker.result.catalog_ready.connect(self._on_catalog_ready)
        self._catalog_worker = worker
        QThreadPool.globalInstance().start(worker)

    @Slot(object)
    def _on_catalog_ready(self, catalog) -> None:
        if not self._catalog_worker or self.sender() is not self._catalog_worker.result:
            return
        self._catalog_worker = None
        self._loading_catalog = False
        if isinstance(catalog, tuple) and len(catalog) > len(self._catalog):
            current_item = self.listing.currentItem()
            selected_font = current_item.data(Qt.ItemDataRole.UserRole) if current_item else None
            self._catalog = catalog
            self._filter(preserve_font=selected_font)
        self._update_header()

    def showEvent(self, event):
        super().showEvent(event)
        # Keep the middle of the canvas visible while browsing.
        if self.parentWidget():
            area = self.screen().availableGeometry()
            parent = self.parentWidget().window().frameGeometry()
            self.move(max(area.left(), min(parent.right(), area.right()) - self.width() - 12),
                      max(area.top(), min(parent.center().y() - self.height() // 2,
                                          area.bottom() - self.height() - 40)))
        self._visible_timer.start(30)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._visible_timer.start(60)

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.MouseMove:
            self._hover(self.listing.itemAt(event.position().toPoint()))
        elif event.type() in (QEvent.Type.Leave, QEvent.Type.Hide):
            self._hover(None)
        return super().eventFilter(watched, event)

    def _on_scroll(self):
        self._visible_timer.start(60)
        viewport = self.listing.viewport()
        if viewport.underMouse():
            self._hover(self.listing.itemAt(viewport.mapFromGlobal(QCursor.pos())))

    def _font_label(self, font: OnlineFont) -> str:
        alias = font.display_alias
        return f"{alias}  ·  {font.name}" if self.korean and alias else font.name

    @staticmethod
    def _preview_qfont(family: str) -> QFont:
        qfont = QFont(family)
        qfont.setPointSize(_LIST_PREVIEW_PT)
        return qfont

    def _apply_item_font(self, font: OnlineFont, family: str) -> None:
        self._list_preview_families[font] = family
        item = self._font_to_item.get(font)
        if item is not None:
            item.setData(Qt.ItemDataRole.FontRole, self._preview_qfont(family))

    def _register_list_preview(self, font: OnlineFont, data: bytes, is_subset: bool) -> str:
        if font in self._list_preview_ids:
            return self._list_preview_families.get(font, "")
        font_id = QFontDatabase.addApplicationFontFromData(data)
        if font_id < 0:
            return ""
        families = QFontDatabase.applicationFontFamilies(font_id)
        if not families:
            QFontDatabase.removeApplicationFont(font_id)
            return ""
        self._list_preview_ids[font] = (font_id, is_subset)
        family = families[0]
        self._apply_item_font(font, family)
        return family

    def _remove_subset_preview(self, font: OnlineFont) -> None:
        entry = self._list_preview_ids.get(font)
        if entry is not None and entry[1]:
            QFontDatabase.removeApplicationFont(entry[0])
            del self._list_preview_ids[font]

    def _resolve_local_preview_family(self, font: OnlineFont, label: str) -> str:
        if font in self._list_preview_families:
            return self._list_preview_families[font]
        if font.path.is_file():
            families = load_application_font(font.path)
            if families:
                return families[0]
        if font.name in self._system_families:
            return font.name
        cached_data, is_subset = read_cached_preview(font, label)
        if cached_data:
            if not is_subset:
                self._cache_font_bytes(font, cached_data)
            return self._register_list_preview(font, cached_data, is_subset)
        return ""

    def _visible_row_range(self) -> tuple[int, int]:
        count = self.listing.count()
        if count <= 0:
            return 0, -1
        viewport = self.listing.viewport()
        top_item = self.listing.itemAt(4, 4)
        bottom_item = self.listing.itemAt(4, max(4, viewport.height() - 4))
        start = self.listing.row(top_item) if top_item is not None else 0
        end = self.listing.row(bottom_item) if bottom_item is not None else min(count - 1, start + 18)
        return max(0, start - 2), min(count - 1, end + 4)

    def _load_visible_previews(self) -> None:
        if self.worker is not None:
            return
        start, end = self._visible_row_range()
        if end < start:
            return
        for row in range(start, end + 1):
            if len(self._list_preview_workers) >= _MAX_CONCURRENT_LIST_PREVIEWS:
                break
            item = self.listing.item(row)
            if item is None:
                continue
            font: OnlineFont = item.data(Qt.ItemDataRole.UserRole)
            if (font in self._list_preview_families
                    or font in self._list_preview_failed
                    or font in self._list_preview_workers):
                continue
            label = item.text()
            family = self._resolve_local_preview_family(font, label)
            if family:
                self._apply_item_font(font, family)
                continue
            worker = _ListPreviewWorker(font, label)
            worker.result.list_preview.connect(self._on_list_preview_ready)
            self._list_preview_workers[font] = worker
            QThreadPool.globalInstance().start(worker)

    @Slot(object, object, bool)
    def _on_list_preview_ready(self, font: OnlineFont, data, is_subset: bool) -> None:
        worker = self._list_preview_workers.get(font)
        if worker is None or self.sender() is not worker.result:
            return
        del self._list_preview_workers[font]
        if data:
            if not is_subset:
                self._cache_font_bytes(font, data)
            if not self._register_list_preview(font, data, is_subset):
                self._list_preview_failed.add(font)
        else:
            self._list_preview_failed.add(font)
        self._load_visible_previews()

    def _cache_font_bytes(self, font: OnlineFont, data: bytes) -> None:
        if font in self._cache:
            return
        while self._cache and sum(map(len, self._cache.values())) + len(data) > 32 * 1024**2:
            del self._cache[next(iter(self._cache))]
        self._cache[font] = data

    def _hover(self, item):
        font = item.data(Qt.ItemDataRole.UserRole) if item else None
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
        if data and self._hovered is not None:
            self._cache_font_bytes(self._hovered, data)
        self._register_preview(data)

    def _register_preview(self, data):
        font = self._hovered
        if data and font is not None:
            # Replace any subset preview with the full font so both canvas and list render all glyphs.
            self._remove_subset_preview(font)
            entry = self._list_preview_ids.get(font)
            if entry is not None and not entry[1]:
                family = self._list_preview_families.get(font, "")
                if family:
                    self._show_family(family)
                    return
            family = self._register_list_preview(font, data, is_subset=False)
            if family:
                self._show_family(family)
                return
        self.hint.setText("미리보기를 불러올 수 없습니다." if self.korean else "Preview unavailable.")

    def _show_family(self, family):
        self.preview_changed.emit(family)
        self.hint.setText(f"미리보기 · {family}" if self.korean else f"Preview · {family}")

    def _filter(self, _=None, *, preserve_font: OnlineFont | None = None):
        self._clear_preview()
        language = ("", "k", "e", "j", "c")[self.tabs.currentIndex()]
        source_filter = str(self.source_combo.currentData() or "")
        query = "".join(self.search.text().casefold().split())
        self.listing.clear()
        self._font_to_item.clear()
        restore_row = 0
        for font in self._catalog:
            if source_filter and font.source != source_filter:
                continue
            alias = font.display_alias
            names = f"{font.name} {alias}".casefold().replace(" ", "")
            if language not in font.languages or query not in names:
                continue
            label = self._font_label(font)
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, font)
            item.setSizeHint(QSize(0, _LIST_ITEM_HEIGHT))
            family = self._list_preview_families.get(font)
            if not family and font.name in self._system_families:
                family = font.name
            if family:
                item.setData(Qt.ItemDataRole.FontRole, self._preview_qfont(family))
            self.listing.addItem(item)
            self._font_to_item[font] = item
            if preserve_font is not None and font == preserve_font:
                restore_row = self.listing.count() - 1
        if self.listing.count() > 0:
            self.listing.setCurrentRow(restore_row)
        self._selection()
        self._visible_timer.start(40)

    def _source_label(self, source: str) -> str:
        pair = _SOURCE_DISPLAY.get(source)
        if pair is None:
            return source
        return pair[0 if self.korean else 1]

    def _selection(self):
        item = self.listing.currentItem()
        self.apply_button.setEnabled(item is not None)
        self.apply_button.setText("다운로드 및 적용" if self.korean else "Download && apply")
        if item is None:
            self.status.setText("검색 결과가 없습니다." if self.korean else "No matching fonts.")
            return
        font: OnlineFont = item.data(Qt.ItemDataRole.UserRole)
        source_text = f"{self._source_label(font.source)} · {font.license_name}"
        if font.path.is_file():
            self.apply_button.setText("적용" if self.korean else "Apply")
            note = "이미 다운로드한 글꼴입니다." if self.korean else "Already downloaded."
            self.status.setText(f"{source_text}  ·  {note}")
        else:
            note = "앱 전용 폴더에 저장합니다." if self.korean else "Saved in the app's font folder."
            if font.size > 0:
                size_text = f"{font.size / 1_000_000:.2f} MB"
                self.status.setText(f"{source_text}  ·  {size_text}  ·  {note}")
            else:
                self.status.setText(f"{source_text}  ·  {note}")

    @Slot()
    def _start(self):
        item = self.listing.currentItem()
        if item is None or self.worker:
            return
        font: OnlineFont = item.data(Qt.ItemDataRole.UserRole)
        self._clear_preview()
        self._remove_subset_preview(font)
        self.worker = _Download(font, cached=self._cache.get(font))
        self.worker.result.ready.connect(self._finish)
        self.status.setText("글꼴을 준비하고 있습니다…" if self.korean else "Preparing font…")
        for widget in (self.apply_button, self.search, self.tabs, self.source_combo, self.listing):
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
        for widget in (self.apply_button, self.search, self.tabs, self.source_combo, self.listing):
            widget.setEnabled(True)
        self.status.setText("다운로드에 실패했습니다. 인터넷 연결과 저장 공간을 확인하세요."
                            if self.korean else "Download failed. Check your connection and disk space.")

    def done(self, result):
        self._visible_timer.stop()
        self._clear_preview()
        if self._catalog_worker:
            self._catalog_worker.cancelled.set()
            self._catalog_worker = None
        for worker in self._list_preview_workers.values():
            worker.cancelled.set()
        self._list_preview_workers.clear()
        for font_id, _ in self._list_preview_ids.values():
            QFontDatabase.removeApplicationFont(font_id)
        self._list_preview_ids.clear()
        self._cache.clear()
        if self.worker:
            self.worker.cancelled.set()
            self.worker = None
        super().done(result)
