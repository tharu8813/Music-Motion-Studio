"""Editable font picker with a temporary canvas preview."""

from PySide6.QtCore import QEvent, Qt, Signal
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


class FontFamilyCombo(QComboBox):
    preview_changed = Signal(str)
    online_requested = Signal(int)

    def __init__(self) -> None:
        super().__init__()
        self._preview = ""
        self.setEditable(True)
        self.setMaxVisibleItems(20)
        self.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        for family in sorted(QFontDatabase.families(), key=str.casefold):
            self.add_family(family)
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
        view.setMouseTracking(True)
        self._viewport = view.viewport()
        self._viewport.installEventFilter(self)
        view.verticalScrollBar().valueChanged.connect(self._preview_after_scroll)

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
        for row in range(self.count()):
            hidden = bool(systems) and self.itemText(row) not in families
            view.setRowHidden(row, hidden)
            if not hidden and first < 0:
                first = row
        self.empty_label.setVisible(first < 0)
        view.setCurrentIndex(self.model().index(first, 0))
        view.scrollToTop()

    def showPopup(self) -> None:
        self.language_tabs.setCurrentIndex(0)
        super().showPopup()

    def add_family(self, family: str) -> None:
        self.addItem(family)
        self.setItemData(self.count() - 1, QFont(family), Qt.ItemDataRole.FontRole)

    def _preview_after_scroll(self) -> None:
        viewport = self.view().viewport()
        if viewport.isVisible() and viewport.underMouse():
            self._set_preview(self.view().indexAt(viewport.mapFromGlobal(QCursor.pos())).data() or "")

    def _set_preview(self, family: str) -> None:
        if family != self._preview:
            self._preview = family
            self.preview_changed.emit(family)

    def eventFilter(self, watched, event):
        if watched is not getattr(self, "_viewport", None):
            return super().eventFilter(watched, event)
        if event.type() == QEvent.Type.MouseMove:
            self._set_preview(self.view().indexAt(event.position().toPoint()).data() or "")
        elif event.type() in (QEvent.Type.Leave, QEvent.Type.Hide):
            self._set_preview("")
        return super().eventFilter(watched, event)
