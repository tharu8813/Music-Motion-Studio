"""Editable font picker with recent fonts and a temporary canvas preview."""

from PySide6.QtCore import QEvent, QSettings, Qt, Signal
from PySide6.QtGui import QCursor, QFont, QFontDatabase
from PySide6.QtWidgets import QComboBox, QLabel, QPushButton, QTabBar


_WS = QFontDatabase.WritingSystem
_LANGUAGES = (
    ("전체", "All", ()),
    ("한국어", "Korean", (_WS.Korean,)),
    ("영어", "English", (_WS.Latin,)),
    ("일본어", "Japanese", (_WS.Japanese,)),
    ("중국어", "Chinese", (_WS.SimplifiedChinese, _WS.TraditionalChinese)),
)
_RECENT_SETTINGS_KEY = "inspector/recent_fonts"
_MAX_RECENT_FONTS = 8


class FontFamilyCombo(QComboBox):
    preview_changed = Signal(str)
    online_requested = Signal(int)

    def __init__(self) -> None:
        super().__init__()
        self._preview = ""
        self._all_families: list[str] = []
        self._family_set: set[str] = set()
        self._recent: list[str] = self._load_recent()
        self._separator_row = -1
        self._needs_rebuild = False
        self.setEditable(True)
        self.setMaxVisibleItems(20)
        self.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        for family in sorted(QFontDatabase.families(), key=str.casefold):
            if family not in self._family_set:
                self._family_set.add(family)
                self._all_families.append(family)
        self._rebuild_items()
        view = self.view()
        popup = view.window()
        layout = popup.layout()
        self.language_tabs = QTabBar(popup)
        self.language_tabs.setObjectName("fontLanguageTabs")
        self.language_tabs.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        for korean, _, _ in _LANGUAGES:
            self.language_tabs.addTab(korean)
        layout.insertWidget(0, self.language_tabs)
        self.empty_label = QLabel(popup)
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_label.hide()
        layout.insertWidget(1, self.empty_label)
        self.online_button = QPushButton(popup)
        self.online_button.clicked.connect(self._open_online)
        layout.addWidget(self.online_button)
        self.language_tabs.currentChanged.connect(self._filter_language)
        self.textActivated.connect(self.record_recent)
        if self.lineEdit() is not None:
            self.lineEdit().returnPressed.connect(lambda: self.record_recent(self.currentText()))
        view.setMouseTracking(True)
        self._viewport = view.viewport()
        self._viewport.installEventFilter(self)
        view.verticalScrollBar().valueChanged.connect(self._preview_after_scroll)

    @staticmethod
    def _load_recent() -> list[str]:
        raw = QSettings().value(_RECENT_SETTINGS_KEY, [])
        if isinstance(raw, str):
            items = [raw] if raw.strip() else []
        elif isinstance(raw, (list, tuple)):
            items = [str(item).strip() for item in raw if str(item).strip()]
        else:
            items = []
        seen: set[str] = set()
        result: list[str] = []
        for name in items:
            if name not in seen:
                seen.add(name)
                result.append(name)
            if len(result) >= _MAX_RECENT_FONTS:
                break
        return result

    def _save_recent(self) -> None:
        QSettings().setValue(_RECENT_SETTINGS_KEY, list(self._recent))

    def recent_families(self) -> tuple[str, ...]:
        """Return currently available recent font families in MRU order."""
        return tuple(name for name in self._recent if name in self._family_set)

    def record_recent(self, family: str) -> None:
        """Record a chosen font family so it appears at the top of the popup."""
        cleaned = family.strip()
        if not cleaned or cleaned not in self._family_set:
            return
        updated = [cleaned] + [name for name in self._recent if name != cleaned]
        updated = updated[:_MAX_RECENT_FONTS]
        if updated != self._recent:
            self._recent = updated
            self._save_recent()
            self._needs_rebuild = True

    def _append_font_item(self, family: str) -> None:
        self.addItem(family)
        self.setItemData(self.count() - 1, QFont(family), Qt.ItemDataRole.FontRole)

    def _rebuild_items(self) -> None:
        current = self.currentText()
        recent = [name for name in self._recent if name in self._family_set]
        recent_set = set(recent)
        rest = [name for name in sorted(self._all_families, key=str.casefold) if name not in recent_set]
        self.blockSignals(True)
        try:
            self.clear()
            self._separator_row = -1
            for family in recent:
                self._append_font_item(family)
            if recent and rest:
                self.insertSeparator(self.count())
                self._separator_row = self.count() - 1
            for family in rest:
                self._append_font_item(family)
            if current:
                index = self.findText(current)
                if index >= 0:
                    self.setCurrentIndex(index)
                else:
                    self.setEditText(current)
        finally:
            self.blockSignals(False)
        self._needs_rebuild = False

    def retranslate(self, korean: bool) -> None:
        self.online_button.setText("온라인 글꼴 찾기…" if korean else "Find online fonts…")
        for index, labels in enumerate(_LANGUAGES):
            self.language_tabs.setTabText(index, labels[0 if korean else 1])
        self.empty_label.setText("지원하는 글꼴이 없습니다." if korean else "No matching fonts")
        self.language_tabs.window().setMinimumWidth(self.language_tabs.sizeHint().width() + 8)

    def _open_online(self) -> None:
        self.hidePopup()
        self.online_requested.emit(self.language_tabs.currentIndex())

    def _filter_language(self, index: int) -> None:
        self._set_preview("")
        systems = _LANGUAGES[index][2]
        families = {name for system in systems for name in QFontDatabase.families(system)}
        view = self.view()
        first = -1
        has_recent = False
        has_rest = False
        for row in range(self.count()):
            if row == self._separator_row:
                continue
            hidden = bool(systems) and self.itemText(row) not in families
            view.setRowHidden(row, hidden)
            if not hidden:
                if first < 0:
                    first = row
                if self._separator_row >= 0:
                    if row < self._separator_row:
                        has_recent = True
                    else:
                        has_rest = True
        if self._separator_row >= 0:
            view.setRowHidden(self._separator_row, not (has_recent and has_rest))
        self.empty_label.setVisible(first < 0)
        view.setCurrentIndex(self.model().index(first, 0))
        view.scrollToTop()

    def showPopup(self) -> None:
        if self._needs_rebuild:
            self._rebuild_items()
        if self.language_tabs.currentIndex() != 0:
            self.language_tabs.setCurrentIndex(0)
        else:
            self._filter_language(0)
        super().showPopup()

    def add_family(self, family: str) -> None:
        cleaned = family.strip()
        if not cleaned or cleaned in self._family_set:
            return
        self._family_set.add(cleaned)
        self._all_families.append(cleaned)
        self._append_font_item(cleaned)
        self._needs_rebuild = True

    def _family_at(self, model_index) -> str:
        if not model_index.isValid() or model_index.row() == self._separator_row:
            return ""
        return model_index.data() or ""

    def _preview_after_scroll(self) -> None:
        viewport = self.view().viewport()
        if viewport.isVisible() and viewport.underMouse():
            self._set_preview(self._family_at(self.view().indexAt(viewport.mapFromGlobal(QCursor.pos()))))

    def _set_preview(self, family: str) -> None:
        if family != self._preview:
            self._preview = family
            self.preview_changed.emit(family)

    def eventFilter(self, watched, event):
        if watched is not getattr(self, "_viewport", None):
            return super().eventFilter(watched, event)
        if event.type() == QEvent.Type.MouseMove:
            self._set_preview(self._family_at(self.view().indexAt(event.position().toPoint())))
        elif event.type() in (QEvent.Type.Leave, QEvent.Type.Hide):
            self._set_preview("")
        return super().eventFilter(watched, event)
