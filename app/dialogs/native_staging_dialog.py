"""Read-only native export recovery inventory, with no destructive actions."""
from __future__ import annotations

from pathlib import Path
from queue import Empty, Queue
from threading import Thread

from PySide6.QtCore import QTimer, Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QLabel, QMessageBox, QPlainTextEdit, QPushButton, QVBoxLayout, QHBoxLayout,
)

from app.utils.native_staging_report import (
    build_native_staging_report, manual_review_candidates, validate_manual_review_directory,
)
from app.ui.dialog_chrome import add_window_title_header


_STATES = {
    "running_observed": ("실행 중인 프로세스 확인", "Running process observed"),
    "recent_or_uninspected": ("최근 활동 또는 미검사", "Recent or uninspected"),
    "incomplete": ("정보 불충분", "Incomplete evidence"),
    "no_running_recorded_process_observed": (
        "기록된 실행 중 프로세스 없음 (삭제 안전성 미확인)",
        "No recorded running process observed (deletion safety unverified)",
    ),
}


def _scan(queue: Queue) -> None:
    # No QWidget, bound dialog method or Qt object crosses this thread boundary.
    try:
        queue.put((build_native_staging_report(), None))
    except Exception as error:
        queue.put((None, str(error)))


def _size(value: int) -> str:
    return f"{value / (1024 * 1024):,.2f} MiB"


class NativeStagingDialog(QDialog):
    def __init__(self, parent=None, *, korean=False):
        super().__init__(parent)
        self.korean = korean
        self.setWindowTitle("내보내기 임시 파일" if korean else "Export temporary files")
        self.resize(700, 480)
        layout = QVBoxLayout(self)
        warning = QLabel(
            "최근 2일 이상 오래된 시스템 임시 폴더 후보의 읽기 전용 목록입니다. "
            "표시 용량은 파일 길이의 합이며 실제 확보 가능 용량이 아닙니다. "
            "프로세스 기록이 없어도 안전한 삭제를 보장하지 않습니다. "
            "출력 폴더는 검사하지 않으며 이 화면에서는 파일을 삭제하지 않습니다."
            if korean else
            "Read-only inventory of system-temp candidates at least two days old. "
            "Sizes are logical file lengths, not reclaimable space. Missing process "
            "records do not prove deletion safety. Output folders are excluded; "
            "this dialog never deletes files."
        )
        warning.setWordWrap(True)
        layout.addWidget(warning)
        add_window_title_header(self, layout, warning)
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.summary.setObjectName("sectionTitle")
        layout.addWidget(self.summary)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        layout.addWidget(self.details, 1)
        review_row = QHBoxLayout()
        self.review_choice = QComboBox()
        self.review_choice.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.review_choice.setMinimumContentsLength(24)
        self.review_button = QPushButton("수동 검토…" if korean else "Review folder…")
        self.review_button.setEnabled(False)
        self.review_button.clicked.connect(self._request_review)
        review_row.addWidget(self.review_choice, 1)
        review_row.addWidget(self.review_button)
        layout.addLayout(review_row)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        self.refresh_button = QPushButton("새로 검사" if korean else "Refresh")
        buttons.addButton(self.refresh_button, QDialogButtonBox.ButtonRole.ActionRole)
        buttons.rejected.connect(self.reject)
        self.refresh_button.clicked.connect(self.refresh)
        layout.addWidget(buttons)
        self._queue = None
        self._review_request = None
        self._timer = QTimer(self)
        self._timer.setInterval(50)
        self._timer.timeout.connect(self._poll)
        self.finished.connect(self._discard_scan)
        self.refresh()

    def _request_review(self):
        if self._queue is not None:
            return
        selection = self.review_choice.currentData()
        if not selection:
            return
        directory, job_id = selection
        ko = self.korean
        answer = QMessageBox.question(
            self, "수동 검토" if ko else "Manual review",
            ("다른 Music Motion Studio 작업과 관련 프로세스가 모두 종료되었는지 확인하세요. "
             "재검사 후에도 삭제 안전성이 보장되지는 않습니다. 파일을 삭제하지 않고 폴더만 열까요?"
             if ko else
             "Make sure all other Music Motion Studio jobs and related processes have stopped. "
             "A recheck cannot guarantee deletion safety. Open the folder without deleting anything?")
            + "\n\n" + directory,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self._review_request = (Path(directory), job_id)
            self.refresh()

    def refresh(self):
        if self._queue is not None:
            return
        self.review_choice.clear()
        self.review_button.setEnabled(False)
        self.summary.setText("검사 중…" if self.korean else "Scanning…")
        self.details.clear()
        self.refresh_button.setEnabled(False)
        queue = Queue(maxsize=1)
        self._queue = queue
        try:
            Thread(target=_scan, args=(queue,), name="native-staging-inventory", daemon=True).start()
        except RuntimeError as error:
            self._queue = None
            self._review_request = None
            self._show_error(str(error))
            return
        self._timer.start()

    def _discard_scan(self, *_args):
        # Closing does not block on slow filesystem metadata operations. The
        # daemon may finish its read-only scan, but cannot update this dialog.
        self._timer.stop()
        self._queue = None
        self._review_request = None

    def _show_error(self, error):
        self.refresh_button.setEnabled(True)
        self.summary.setText("검사 실패" if self.korean else "Scan failed")
        self.details.setPlainText(error)

    def _poll(self):
        if self._queue is None:
            return
        try:
            report, error = self._queue.get_nowait()
        except Empty:
            return
        review_request = self._review_request
        self._discard_scan()
        self.refresh_button.setEnabled(True)
        if error is not None:
            self._show_error(error)
            return
        self._show_report(report)
        if review_request is not None:
            directory, job_id = review_request
            if not validate_manual_review_directory(report, directory, job_id):
                self.summary.setText("재검사 결과 검토 조건이 변경되었습니다. 폴더를 열지 않았습니다."
                                     if self.korean else "Review conditions changed. Folder was not opened.")
            elif not QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory))):
                self.summary.setText("폴더를 열 수 없습니다." if self.korean else "Could not open folder.")

    def _show_report(self, report):
        ko = self.korean
        if report.get("root_unavailable"):
            self.summary.setText("시스템 임시 폴더를 확인할 수 없습니다." if ko
                                 else "System temporary directory is unavailable.")
            return
        jobs = report["jobs"]
        size = _size(report["observed_logical_bytes"])
        partial = not report["observed_size_complete"]
        suffix = (" · 일부 용량만 확인" if ko else " · partial size scan") if partial else ""
        self.summary.setText(
            (f"관측된 작업 {len(jobs)}개 · 논리적 크기 {size}" if ko
             else f"{len(jobs)} observed jobs · logical size {size}") + suffix
        )
        lines = []
        displayed = 0
        total = sum(len(job["members"]) for job in jobs)
        for job in jobs:
            if displayed >= 200:
                break
            state = _STATES.get(job["status"], _STATES["incomplete"])[0 if ko else 1]
            lines.append(f'{job["job_id"] or ("미확인" if ko else "Unknown")} | {state}')
            for member in job["members"]:
                if displayed >= 200:
                    break
                displayed += 1
                recent = ("오래된 후보" if ko else "Old candidate") if member["stale"] else (
                    "최근 또는 미검사" if ko else "Recent or uninspected")
                partial = "" if member["size_complete"] else (" (부분)" if ko else " (partial)")
                lines.append(f'  {recent} | {_size(member["logical_bytes"])}{partial} | '
                             f'{member["files"]} ' + ("파일" if ko else "files"))
                lines.append(f'  {member["directory"]}')
            lines.append("")
        if displayed < total:
            lines.append(f"나머지 {total - displayed}개 폴더는 표시 생략" if ko
                         else f"{total - displayed} additional folders not displayed")
        if not jobs:
            lines.append("관측된 오래된 후보가 없습니다." if ko else "No old candidates observed.")
        self.details.setPlainText("\n".join(lines))
        for directory, job_id in manual_review_candidates(report)[:200]:
            self.review_choice.addItem(str(directory), (str(directory), job_id))
        self.review_button.setEnabled(self.review_choice.count() > 0)
