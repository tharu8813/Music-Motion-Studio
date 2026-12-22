"""Keyboard shortcut reference dedicated to the LRC generator."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QWidget

from app.dialogs.shortcuts_dialog import ShortcutGroups, ShortcutsDialog
from app.utils.i18n import Translator


class LrcShortcutsDialog(ShortcutsDialog):
    """The shared shortcut reference, listing only the LRC timing workflow."""

    def __init__(self, translator: Translator, parent: QWidget | None = None) -> None:
        # A separate window can stay open beside the editor while timing lyrics.
        super().__init__(translator, parent, Qt.WindowType.Window)

    def _content(self, korean: bool) -> tuple[str, str, ShortcutGroups]:
        title = "LRC 편집기 단축키" if korean else "LRC Editor Shortcuts"
        intro = (
            "가사 입력란에 커서가 있을 때는 Space와 실행 취소가 일반 텍스트 편집에 사용됩니다."
            if korean else
            "While a lyric text field has focus, Space and Undo keep their normal text-editing behavior."
        )
        entries = [
            ("Space", "현재 가사 줄에 재생 시간 기록" if korean else "Record the playback time for the current lyric line"),
            ("Ctrl+Z", "마지막 타이밍 기록 취소" if korean else "Undo the last timing change"),
            ("Ctrl+Y / Ctrl+Shift+Z", "취소한 타이밍 다시 실행" if korean else "Redo the last undone timing change"),
            ("Ctrl+S", "현재 기록을 LRC 파일로 저장" if korean else "Save current timing as an LRC file"),
            ("F1", "가사 편집기 도움말 열기" if korean else "Open the lyrics editor help"),
            ("Ctrl+Space", "오디오 재생 또는 일시정지" if korean else "Play or pause audio"),
            ("← / →", "재생 위치를 1초 앞뒤로 이동" if korean else "Seek backward or forward by one second"),
            ("F2", "선택한 가사 내용 편집" if korean else "Edit the selected lyric"),
            ("Delete", "확인 후 선택한 가사와 타이밍 삭제" if korean else "Delete the selected lyric and timing after confirmation"),
            ("Shift+F1", "이 단축키 안내 창 열기" if korean else "Open this shortcut reference"),
        ]
        return title, intro, [("가사 타이밍" if korean else "Lyric timing", entries)]
