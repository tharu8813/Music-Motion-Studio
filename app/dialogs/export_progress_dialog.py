"""Modeless export progress dialog with clear status, ETA, log, and cancellation."""

from __future__ import annotations

from app.ui.design_system import COLORS

from collections import deque
from dataclasses import dataclass
from pathlib import Path
import re
from time import monotonic

from PySide6.QtCore import Signal, Qt, QTimer
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLayout,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSpacerItem,
    QListWidget,
    QStyle,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from app.dialogs.help_dialog import install_help_shortcut
from app.services.export_storage_service import (
    ExportStorageEstimate,
    ExportStorageSnapshot,
    format_bytes,
)
from app.renderer.progress_text import audio_progress_text
from app.utils.time_format import format_clock
from app.ui.dialog_chrome import add_window_title_header


_MEDIA_PROGRESS = re.compile(
    r"^(?:Encoding|Capturing and encoding|Saving audio|Muxing) "
    r"(\d+(?:\.\d+)?)s / (\d+(?:\.\d+)?)s",
    re.IGNORECASE,
)
_TASK_COUNTS = re.compile(
    r"^(?:Validating visual frames|Preparing visual layers|Analyzing beats and vocals|"
    r"Analyzing track structure|Rendering clips|Combining mix|Measuring loudness|"
    r"Normalizing loudness|Normalized) (\d+)/(\d+)(?: frames| tracks)?$",
)


@dataclass(frozen=True, slots=True)
class _EtaSample:
    """One monotonic export-progress observation."""

    timestamp: float
    fraction: float
    stage: str


class ExportEtaEstimator:
    """Estimate completion from stable overall and recent stage-local rates.

    Export progress is deliberately weighted rather than proportional to wall
    time. Canvas capture, audio work, visualizers, and the final encoder can
    therefore run at very different speeds. A whole-export average alone makes
    the ETA jump at every stage boundary; a recent rate alone incorrectly
    assumes that the current stage represents all remaining work. Blend both
    signals and smooth the predicted finish time instead.
    """

    _WINDOW_SECONDS = 30.0
    _MAX_SAMPLES = 80

    def __init__(self, started_at: float) -> None:
        self.started_at = float(started_at)
        self._samples: deque[_EtaSample] = deque(maxlen=self._MAX_SAMPLES)
        self._samples.append(_EtaSample(self.started_at, 0.0, ""))
        self._last_fraction = 0.0
        self._last_observed_at = self.started_at
        self._last_progress_at = self.started_at
        self._predicted_finish_at: float | None = None

    def update(self, stage: str, fraction: float, now: float) -> float | None:
        """Return a smoothed remaining duration for one progress observation."""
        now = max(self.started_at, float(now))
        fraction = max(0.0, min(1.0, float(fraction)))
        if fraction >= 1.0:
            self._last_fraction = 1.0
            self._predicted_finish_at = now
            return 0.0

        # Ignore duplicate callbacks for rate calculation, but keep counting
        # down the last stable prediction while a subprocess reports one value.
        if fraction <= self._last_fraction + 1e-6:
            self._last_observed_at = now
            return self.remaining(now)

        # The final encoder can switch its UI label to "Finalizing export"
        # near the end without changing the underlying rendering workload.
        # Retain one rate history across that purely presentational boundary.
        rate_stage = ("encode" if stage in {
            "Encoding video", "Encoding audio", "Capturing and encoding",
            "Finalizing export",
        } else stage)
        sample = _EtaSample(now, fraction, rate_stage)
        self._samples.append(sample)
        self._last_fraction = fraction
        self._last_progress_at = now
        previous_observed_at = self._last_observed_at
        self._last_observed_at = now

        elapsed = now - self.started_at
        if elapsed <= 0.0 or fraction <= 0.02:
            return None
        overall_rate = fraction / elapsed
        if overall_rate <= 0.0:
            return None

        stage_samples = [
            entry for entry in self._samples
            if entry.stage == rate_stage and now - entry.timestamp <= self._WINDOW_SECONDS
        ]
        stage_rate: float | None = None
        stage_elapsed = 0.0
        stage_delta = 0.0
        if len(stage_samples) >= 2:
            first = stage_samples[0]
            stage_elapsed = now - first.timestamp
            stage_delta = fraction - first.fraction
            if stage_elapsed >= 2.0 and stage_delta >= 0.002:
                stage_rate = stage_delta / stage_elapsed

        rate = overall_rate
        if stage_rate is not None:
            # Require several seconds and measurable progress before trusting a
            # stage-local speed. Near completion it receives more weight because
            # the active encoder normally owns nearly all remaining work.
            confidence = min(0.65, stage_elapsed / 12.0, stage_delta / 0.05)
            if rate_stage == "encode":
                # Render progress is the closest proxy for real work (encoded
                # seconds/total seconds). Once measured, favor that throughput
                # over early preparation percentages weighted for the UI.
                confidence = min(0.93, stage_elapsed / 12.0, stage_delta / 0.015)
            bounded_stage_rate = max(
                overall_rate * 0.03,
                min(overall_rate * 8.0, stage_rate),
            )
            rate = overall_rate * (1.0 - confidence) + bounded_stage_rate * confidence

        raw_remaining = (1.0 - fraction) / max(rate, 1e-9)
        raw_finish_at = now + raw_remaining
        if self._predicted_finish_at is None:
            self._predicted_finish_at = raw_finish_at
        else:
            # Smooth the completion timestamp, not the duration. This lets the
            # displayed ETA count down naturally between slightly noisy samples.
            delta_seconds = max(0.0, now - previous_observed_at)
            alpha = min(0.55 if rate_stage == "encode" else 0.42,
                        max(0.16, 0.18 + delta_seconds / 24.0))
            self._predicted_finish_at = (
                self._predicted_finish_at * (1.0 - alpha)
                + raw_finish_at * alpha
            )
        return self.remaining(now)

    def remaining(self, now: float) -> float | None:
        """Count down the last prediction while progress is temporarily busy."""
        if self._predicted_finish_at is None:
            return None
        # An encoder may stop reporting progress while FFmpeg stalls. Don't
        # continue promising a near-zero ETA based on a long-dead measurement.
        if self._last_fraction < 1.0 and float(now) - self._last_progress_at > 20.0:
            self._predicted_finish_at = None
            return None
        remaining = self._predicted_finish_at - float(now)
        if remaining <= 0.0 and self._last_fraction < 1.0:
            # A stalled stage invalidates an expired prediction. Showing
            # ``00:00`` indefinitely is more misleading than recalculating.
            return None
        return max(0.0, remaining)


@dataclass(frozen=True, slots=True)
class _GpuFrameSample:
    timestamp: float
    accepted: int


class NativeGpuFrameEtaEstimator:
    """Use actual acknowledged GPU frames, never weighted UI percentages.

    An RTX 30-second smoke can take seconds while a full-size, many-track
    project can take hours. Frame acceptance is the measurable work unit.
    Keep only a rolling time window so changing scene complexity is reflected
    without treating preparation weights as encoded frames.
    """

    _WINDOW_SECONDS = 90.0

    def __init__(self) -> None:
        self._samples: deque[_GpuFrameSample] = deque(maxlen=512)
        self._total = 0
        self._accepted = 0
        self._last_progress_at = 0.0
        self._predicted_finish_at: float | None = None
        self.measured_fps: float | None = None

    def update(self, accepted: int, total: int, now: float) -> float | None:
        if total <= 0 or not 0 <= accepted <= total:
            return None
        now = float(now)
        if self._total != total or accepted < self._accepted:
            self.__init__()
            self._total = total
        if accepted == total:
            self._accepted = accepted
            self._last_progress_at = now
            self._predicted_finish_at = now
            return 0.0
        if accepted <= self._accepted and self._samples:
            return self.remaining(now)
        # A paused or GPU-stalled export can resume at a very different rate.
        # Drop the stale finish prediction and collect a fresh window rather
        # than momentarily showing an expired 00:00 ETA.
        if self._samples and now - self._last_progress_at > 20.0:
            self._samples.clear()
            self._predicted_finish_at = None
            self.measured_fps = None
        self._total = total
        self._accepted = accepted
        self._last_progress_at = now
        self._samples.append(_GpuFrameSample(now, accepted))
        while len(self._samples) > 2 and now - self._samples[1].timestamp > self._WINDOW_SECONDS:
            self._samples.popleft()
        first = self._samples[0]
        elapsed = now - first.timestamp
        delta = accepted - first.accepted
        # Do not promise a precise ETA from a brief GPU initialization
        # burst or a single frame. A few seconds of stable throughput matter.
        if elapsed < 8.0 or delta < 16:
            return None
        rate = delta / elapsed
        if rate <= 0.0:
            return None
        self.measured_fps = rate
        finish = now + (total - accepted) / rate
        self._predicted_finish_at = (
            finish if self._predicted_finish_at is None
            else self._predicted_finish_at * 0.65 + finish * 0.35
        )
        return self.remaining(now)

    def remaining(self, now: float) -> float | None:
        if self._predicted_finish_at is None:
            return None
        if self._accepted < self._total and now - self._last_progress_at > 20.0:
            return None
        remaining = self._predicted_finish_at - now
        if remaining <= 0.0 and self._accepted < self._total:
            return None
        return max(0.0, remaining)


@dataclass(frozen=True, slots=True)
class _MediaTimeSample:
    timestamp: float
    seconds: float


class MediaTimelineEtaEstimator:
    """Estimate FFmpeg remaining encoding time from measured media throughput.

    Export UI percentages are deliberately weighted. Only the FFmpeg
    progress timestamps give a real measure of how fast video or audio media
    seconds are being produced.
    """

    def __init__(self) -> None:
        self._samples: deque[_MediaTimeSample] = deque(maxlen=100)
        self._total = 0.0
        self._current = 0.0
        self._last_update = 0.0
        self._finish_at: float | None = None

    def update(self, current: float, total: float, now: float) -> float | None:
        now = float(now)
        if total <= 0 or not 0 <= current <= total:
            return None
        if abs(total - self._total) > 0.5 or current < self._current - 0.5:
            self.__init__()
        if current >= total:
            self._total = total
            self._current = current
            self._last_update = now
            return None  # muxing / final file verification remains unmeasured
        if current <= self._current and self._samples:
            return self.remaining(now)
        if self._samples and now - self._last_update > 20:
            self._samples.clear()
            self._finish_at = None
        self._total = total
        self._current = current
        self._last_update = now
        self._samples.append(_MediaTimeSample(now, current))
        while len(self._samples) > 2 and now - self._samples[1].timestamp > 40:
            self._samples.popleft()
        first = self._samples[0]
        elapsed = now - first.timestamp
        processed = current - first.seconds
        if elapsed < 4 or processed < 1:
            return None
        rate = processed / elapsed
        finish_at = now + (total - current) / max(rate, 1e-6)
        self._finish_at = (
            finish_at if self._finish_at is None
            else self._finish_at * 0.55 + finish_at * 0.45
        )
        return self.remaining(now)

    def remaining(self, now: float) -> float | None:
        if self._finish_at is None or float(now) - self._last_update > 20:
            return None
        remaining = self._finish_at - float(now)
        return remaining if remaining > 0 else None


class ExportDetailsList(QListWidget):
    """Readable status history presented as UI rows instead of a console."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("exportDetailsList")
        self.setSelectionMode(QListWidget.SelectionMode.NoSelection)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setMaximumHeight(190)
        self.setAlternatingRowColors(True)

    def add_detail(self, text: str) -> None:
        if not text or (self.count() and self.item(self.count() - 1).text() == text):
            return
        self.addItem(text)
        while self.count() > 80:
            self.takeItem(0)
        self.scrollToBottom()

    def toPlainText(self) -> str:
        return "\n".join(self.item(index).text() for index in range(self.count()))


class ExportProgressDialog(QDialog):
    """Display a comprehensible in-flight FFmpeg export and allow safe cancellation."""

    cancel_requested = Signal()
    minimize_requested = Signal()
    _EXPORT_STEPS = ("visuals", "audio", "effects", "encode", "complete")
    _CANCELLATION_DELAY_SECONDS = 10.0

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        install_help_shortcut(self, ("other", "export_process"))
        self.setModal(False)
        # Grow the window to fit its content instead of letting QVBoxLayout
        # crush word-wrapped labels and cards when a status line wraps to more
        # rows or a collapsible section is shown.
        self.resize(700, 470)
        self._started_at = monotonic()
        self._eta_estimator = ExportEtaEstimator(self._started_at)
        self._media_eta: MediaTimelineEtaEstimator | None = None
        self._media_finalizing = False
        self._gpu_frame_eta: NativeGpuFrameEtaEstimator | None = None
        self._gpu_finalizing = False
        self._native_gpu_export = False
        self._time_refresh_timer = QTimer(self)
        self._time_refresh_timer.setInterval(1000)
        self._time_refresh_timer.timeout.connect(self._refresh_remaining_time)
        self._time_refresh_timer.start()
        self._cancelling = False
        self._cancellation_started_at: float | None = None
        self._cancellation_delay_reported = False
        self._cleanup_failed = False
        self._cleanup_retry = None
        self._overall_fraction = 0.0
        self._allow_close = False
        self._last_log = ""
        self._korean = False
        self._audio_only = False
        self._cancel_title = "Cancel export"
        self._cancel_message = (
            "Cancel the current export?\n"
            "Prepared temporary frames and the active render will be discarded."
        )
        self._export_track_count = 0
        self._export_duration_seconds = 0.0
        self._export_settings_summary = ""
        self._export_output_path = ""
        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        # Never shrink below what the current content needs; a wrapped status
        # line or an expanded section enlarges the dialog rather than
        # compressing the cards above it.
        layout.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        self.steps_heading = QLabel("Export steps")
        self.steps_heading.setObjectName("sectionTitle")
        self.steps_widget = QFrame()
        self.steps_widget.setObjectName("settingsStatusCard")
        self.steps_widget.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed,
        )
        steps_layout = QHBoxLayout(self.steps_widget)
        steps_layout.setContentsMargins(14, 10, 14, 10)
        steps_layout.setSpacing(5)
        self.step_labels: list[QLabel] = []
        for index, _step in enumerate(self._EXPORT_STEPS):
            step_label = QLabel()
            step_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            step_label.setMinimumWidth(88)
            step_label.setTextFormat(Qt.TextFormat.RichText)
            self.step_labels.append(step_label)
            steps_layout.addWidget(step_label, 1)
            if index < len(self._EXPORT_STEPS) - 1:
                separator = QLabel("—")
                separator.setObjectName("mutedLabel")
                separator.setAlignment(Qt.AlignmentFlag.AlignCenter)
                steps_layout.addWidget(separator)
        self.export_settings_heading = QLabel("Export settings")
        self.export_settings_heading.setObjectName("panelTitle")
        self.export_settings_label = QLabel()
        self.export_settings_label.setObjectName("infoCallout")
        self.export_settings_label.setWordWrap(True)
        self.export_settings_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum,
        )
        self.export_settings_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.stage_label = QLabel("Preparing export")
        self.stage_label.setObjectName("panelTitle")
        self.overall_progress_label = QLabel("Overall progress")
        self.overall_progress_label.setObjectName("panelTitle")
        self.task_progress_label = QLabel("Current task progress")
        self.task_progress_label.setObjectName("mutedLabel")
        self.progress_bar = QProgressBar()
        self.task_progress_bar = QProgressBar()
        for bar in (self.progress_bar, self.task_progress_bar):
            bar.setObjectName("exportProgressBar")
            bar.setTextVisible(False)
            bar.setFixedHeight(8)
        self.progress_bar.setAccessibleName(self.overall_progress_label.text())
        self.task_progress_bar.setAccessibleName(self.task_progress_label.text())
        self.progress_bar.setValue(0)
        self.percent_label = QLabel("0%")
        self.percent_label.setObjectName("panelTitle")
        self.task_percent_label = QLabel()
        self.task_percent_label.setObjectName("panelTitle")
        self._update_task_progress(None)
        self.detail_label = QLabel("Preparing temporary files")
        self.detail_label.setObjectName("mutedLabel")
        self.detail_label.setWordWrap(True)
        # Reserve two lines so a status message that wraps mid-export does not
        # reflow the whole dialog on every progress tick.
        self.detail_label.setMinimumHeight(
            round(self.detail_label.fontMetrics().lineSpacing() * 2.2)
        )
        self.detail_label.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        )
        self.time_label = QLabel("Elapsed 00:00 · Calculating remaining time")
        self.time_label.setObjectName("mutedLabel")
        self.storage_heading = QLabel("Storage use")
        self.storage_heading.setObjectName("panelTitle")
        self.storage_widget = QFrame()
        self.storage_widget.setObjectName("settingsStatusCard")
        self.storage_widget.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed,
        )
        storage_layout = QGridLayout(self.storage_widget)
        storage_layout.setContentsMargins(14, 10, 14, 10)
        storage_layout.setHorizontalSpacing(14)
        storage_layout.setVerticalSpacing(4)
        self.storage_rows: dict[str, tuple[QLabel, QLabel]] = {}
        for row, key in enumerate(("visuals", "audio", "effects", "processing", "output")):
            name_label = QLabel()
            name_label.setObjectName("mutedLabel")
            value_label = QLabel("0 B")
            value_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.storage_rows[key] = (name_label, value_label)
            storage_layout.addWidget(name_label, row, 0)
            storage_layout.addWidget(value_label, row, 1)
        self.storage_total_label = QLabel()
        self.storage_total_label.setObjectName("panelTitle")
        self.storage_total_value = QLabel("0 B")
        self.storage_total_value.setObjectName("panelTitle")
        self.storage_total_value.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        storage_layout.addWidget(self.storage_total_label, 5, 0)
        storage_layout.addWidget(self.storage_total_value, 5, 1)
        self.storage_estimate_hint = QLabel()
        self.storage_estimate_hint.setObjectName("mutedLabel")
        self.storage_estimate_hint.setWordWrap(True)
        self.storage_disk_label = QLabel()
        self.storage_disk_label.setObjectName("mutedLabel")
        self.storage_disk_bar = QProgressBar()
        self.storage_disk_bar.setRange(0, 1000)
        self.storage_disk_bar.setTextVisible(False)
        self.storage_disk_bar.setFixedHeight(8)
        storage_layout.addWidget(self.storage_estimate_hint, 6, 0, 1, 2)
        storage_layout.addWidget(self.storage_disk_label, 7, 0, 1, 2)
        storage_layout.addWidget(self.storage_disk_bar, 8, 0, 1, 2)
        storage_layout.setColumnStretch(0, 1)
        self._storage_estimate: ExportStorageEstimate | None = None
        self.log_heading = QLabel("Activity")
        self.log_heading.setObjectName("panelTitle")
        self.log_output = ExportDetailsList()
        self.log_heading.hide()
        self.log_output.hide()
        self.storage_dialog = QDialog(self)
        self.storage_dialog.setModal(True)
        self.storage_dialog.resize(490, 370)
        storage_popup_layout = QVBoxLayout(self.storage_dialog)
        storage_popup_layout.addWidget(self.storage_heading)
        storage_popup_layout.addWidget(self.storage_widget)
        storage_close = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        storage_close.rejected.connect(self.storage_dialog.reject)
        storage_popup_layout.addWidget(storage_close)
        self.storage_button = QToolButton(self)
        self.storage_button.setIcon(self.style().standardIcon(
            QStyle.StandardPixmap.SP_DriveHDIcon
        ))
        self.storage_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        self.storage_button.clicked.connect(self.storage_dialog.exec)
        self.details_button = QPushButton()  # Deprecated, not added to the dialog.
        self.details_button.hide()
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.minimize_button = self.buttons.addButton(
            "Minimize", QDialogButtonBox.ButtonRole.ActionRole,
        )
        self.cancel_button = self.buttons.button(QDialogButtonBox.StandardButton.Cancel)
        self.minimize_button.clicked.connect(self.minimize_requested.emit)
        self.cancel_button.clicked.connect(self.request_cancel)
        overall_row = QHBoxLayout()
        overall_row.addWidget(self.overall_progress_label, 1)
        overall_row.addWidget(self.percent_label)
        task_row = QHBoxLayout()
        task_row.addWidget(self.task_progress_label)
        task_row.addSpacing(4)
        task_row.addWidget(self.stage_label, 1)
        task_row.addWidget(self.task_percent_label)
        progress_layout = QVBoxLayout()
        progress_layout.setSpacing(5)
        progress_layout.addLayout(overall_row)
        progress_layout.addWidget(self.progress_bar)
        progress_layout.addSpacing(5)
        progress_layout.addLayout(task_row)
        progress_layout.addWidget(self.task_progress_bar)
        add_window_title_header(self, layout, index=layout.count())
        layout.addWidget(self.steps_heading)
        layout.addWidget(self.steps_widget)
        layout.addWidget(self.export_settings_heading)
        layout.addWidget(self.export_settings_label)
        layout.addLayout(progress_layout)
        layout.addWidget(self.detail_label)
        status_footer = QHBoxLayout()
        status_footer.addWidget(self.time_label, 1)
        status_footer.addWidget(self.storage_button, 0)
        layout.addLayout(status_footer)
        # Keep the visible status cards anchored while the spacer absorbs
        # any extra vertical room. Diagnostic history remains internal.
        self.content_spacer = QSpacerItem(
            0, 0,
            QSizePolicy.Policy.Minimum,
            QSizePolicy.Policy.Expanding,
        )
        layout.addItem(self.content_spacer)
        layout.addWidget(self.buttons)
        self.setWindowTitle("Export progress")
        self._refresh_steps("Preparing visual frames")

    def set_korean(self, korean: bool) -> None:
        """Localize the export-specific labels without changing app-wide language."""
        self._korean = korean
        if korean:
            self._cancel_title = "내보내기 취소"
            self._cancel_message = (
                "현재 내보내기를 취소할까요?\n"
                "준비된 임시 프레임과 진행 중인 렌더링이 중단됩니다."
            )
            self.setWindowTitle("내보내기 진행 상황")
            self.steps_heading.setText("내보내기 단계")
            self.export_settings_heading.setText("내보내기 설정")
            self.log_heading.setText("상세 현황")
            self.storage_button.setToolTip("저장 공간 사용량")
            self.storage_button.setAccessibleName("저장 공간 사용량")
            self.storage_dialog.setWindowTitle("저장 공간 사용량")
            self.minimize_button.setText("최소화")
            self.cancel_button.setText("취소")
            self.stage_label.setText("내보내기 준비")
            self.time_label.setText("경과 00:00 · 남은 시간 계산 중")
        else:
            self._cancel_title = "Cancel export"
            self._cancel_message = (
                "Cancel the current export?\n"
                "Prepared temporary frames and the active render will be discarded."
            )
            self.setWindowTitle("Export progress")
            self.steps_heading.setText("Export steps")
            self.export_settings_heading.setText("Export settings")
            self.log_heading.setText("Detailed status")
            self.storage_button.setToolTip("Storage usage")
            self.storage_button.setAccessibleName("Storage usage")
            self.storage_dialog.setWindowTitle("Storage usage")
            self.minimize_button.setText("Minimize")
            self.cancel_button.setText("Cancel")
            self.stage_label.setText("Preparing export")
            self.time_label.setText("Elapsed 00:00 · Calculating remaining time")
        self.overall_progress_label.setText("전체 진행률" if korean else "Overall progress")
        self.task_progress_label.setText("현재 작업 진행률" if korean else "Current task progress")
        self.progress_bar.setAccessibleName(self.overall_progress_label.text())
        self.task_progress_bar.setAccessibleName(self.task_progress_label.text())
        if self.task_progress_bar.maximum() == 0:
            self._update_task_progress(None)
        self._refresh_storage_labels()
        self._refresh_steps("Preparing visual frames")

    def set_storage_estimate(self, estimate: ExportStorageEstimate) -> None:
        """Show the expected peak and result range until live files take over."""
        self._storage_estimate = estimate
        self._refresh_storage_labels()

    def update_storage_snapshot(self, snapshot: ExportStorageSnapshot) -> None:
        """Apply one background disk-accounting sample without scanning in UI."""
        values = dict(snapshot.categories)
        values["output"] = snapshot.output_in_progress
        for key, (_name, value) in self.storage_rows.items():
            value.setText(format_bytes(values.get(key, 0)))
        self.storage_total_value.setText(format_bytes(snapshot.temporary_total))
        if snapshot.disk_total > 0:
            used = 1.0 - snapshot.disk_free / snapshot.disk_total
            self.storage_disk_bar.setValue(round(max(0.0, min(1.0, used)) * 1000))
            self.storage_disk_label.setText(
                f"컴퓨터 남은 저장 공간: {format_bytes(snapshot.disk_free)} / {format_bytes(snapshot.disk_total)}"
                if self._korean else
                f"Computer storage free: {format_bytes(snapshot.disk_free)} / {format_bytes(snapshot.disk_total)}"
            )
        else:
            self.storage_disk_bar.setValue(0)

    def _refresh_storage_labels(self) -> None:
        names = (
            {
                "visuals": "화면·프레임 파일",
                "audio": "오디오 작업 파일",
                "effects": "음악 반응 효과 파일",
                "processing": (
                    "GPU 인코딩 임시 영상 (H.264)" if self._native_gpu_export
                    else "기타 작업 파일"
                ),
                "output": "생성 중인 결과 오디오" if self._audio_only else "생성 중인 결과 영상",
            }
            if self._korean else
            {
                "visuals": "Visual/frame files",
                "audio": "Audio working files",
                "effects": "Music-reactive effect files",
                "processing": (
                    "GPU temporary H.264 video" if self._native_gpu_export
                    else "Other working files"
                ),
                "output": "Result audio in progress" if self._audio_only else "Result video in progress",
            }
        )
        self.storage_heading.setText(
            "저장 공간 사용량" if self._korean else "Storage use"
        )
        for key, (name, _value) in self.storage_rows.items():
            name.setText(names[key])
        self.storage_total_label.setText(
            "내보내기 작업 중 사용된 파일 합계"
            if self._korean else "Total files used by this export"
        )
        if self._storage_estimate is not None:
            estimate = self._storage_estimate
            self.storage_estimate_hint.setText(
                (
                    f"예상 최대 약 {format_bytes(estimate.peak_temporary)}"
                    f" · {'결과 오디오' if self._audio_only else '결과 영상'} 약 {format_bytes(estimate.result_low)}"
                    f" ~ {format_bytes(estimate.result_high)}"
                )
                if self._korean else
                (
                    f"Estimated peak ~{format_bytes(estimate.peak_temporary)}"
                    f" · result ~{format_bytes(estimate.result_low)}"
                    f"–{format_bytes(estimate.result_high)}"
                )
            )
            self.storage_widget.setToolTip(
                (
                    f"예상 최대 작업 공간 약 {format_bytes(estimate.peak_temporary)}\n"
                    f"{'예상 결과 오디오' if self._audio_only else '예상 결과 영상'} {format_bytes(estimate.result_low)}"
                    f" ~ {format_bytes(estimate.result_high)}\n"
                    "실제 값은 파일이 생성·삭제되면서 달라집니다."
                )
                if self._korean else
                (
                    f"Estimated peak working space ~{format_bytes(estimate.peak_temporary)}\n"
                    f"Estimated result {format_bytes(estimate.result_low)}"
                    f"–{format_bytes(estimate.result_high)}\n"
                    "Live values change as working files are created and removed."
                )
            )

        if self._native_gpu_export:
            # Storage rises while the compressed H.264 elementary stream is
            # being produced. It is reused for the final AAC/MP4
            # mux, then discarded on successful, failed or cancelled exports.
            note = (
                "인코딩 중 임시 영상 용량이 증가하는 것은 정상이며, "
                "작업 종료 후 자동으로 정리됩니다."
                if self._korean else
                "Temporary GPU video grows during encoding and is cleaned "
                "up when the export finishes or is cancelled."
            )
            current = self.storage_estimate_hint.text()
            self.storage_estimate_hint.setText(
                current + ("\n" if current else "") + note
            )

    def set_cancel_confirmation(self, title: str, message: str) -> None:
        """Customize confirmation text when the dialog tracks a non-export task."""
        self._cancel_title = title
        self._cancel_message = message

        self._refresh_export_details()

    def set_export_details(
        self, track_count: int, duration_seconds: float, summary: str,
        output_path: str | Path | None = None,
    ) -> None:
        """Keep the selected render configuration visible throughout export."""
        self._export_track_count = max(0, int(track_count))
        self._export_duration_seconds = max(0.0, float(duration_seconds))
        self._export_settings_summary = summary.strip()
        self._export_output_path = str(output_path or "").strip()
        self._refresh_export_details()

    def _refresh_export_details(self) -> None:
        """Render the persistent settings card in the active dialog language."""
        if not self._export_settings_summary and not self._export_output_path:
            self.export_settings_label.clear()
            self.export_settings_label.hide()
            return
        prefix = (
            f"곡 {self._export_track_count}개 · 총 재생 시간 {self._format_time(self._export_duration_seconds)}"
            if self._korean else
            f"{self._export_track_count} track(s) · {self._format_time(self._export_duration_seconds)}"
        )
        lines = [prefix]
        if self._export_settings_summary:
            lines.append(self._export_settings_summary)
        if self._export_output_path:
            lines.append(
                f"저장 위치 · {self._export_output_path}"
                if self._korean else f"Output · {self._export_output_path}"
            )
        display = "\n".join(lines)
        self.export_settings_label.setText(display)
        self.export_settings_label.setToolTip(display)
        self.export_settings_label.show()

    def set_busy(self, stage: str, message: str) -> None:
        """Show activity before a measurable FFmpeg progress stream exists."""
        if self._cancelling:
            return
        display_message = self._detail_text(message)
        self.stage_label.setText(self._stage_text(stage))
        self._refresh_steps(stage)
        self._update_task_progress(self._task_fraction(message))
        self.detail_label.setText(display_message)
        now = monotonic()
        self._update_time_label(
            (None if self._native_gpu_export else self._eta_estimator.remaining(now)),
            now - self._started_at,
        )
        if display_message and display_message != self._last_log:
            self.log_output.add_detail(display_message)
            self._last_log = display_message

    def set_native_gpu_export(self, enabled: bool) -> None:
        """Explain GPU staging and use a frame-count ETA only for this export."""
        self._native_gpu_export = bool(enabled)
        self._refresh_storage_labels()
        self._refresh_steps("Preparing visual frames")

    def update_progress(self, stage: str, fraction: float, message: str) -> None:
        """Apply worker progress and calculate an approximate time remaining."""
        if self._cancelling:
            return
        self._overall_fraction = (
            1.0 if stage == "Complete"
            else max(self._overall_fraction, min(0.99, fraction))
        )
        percent = int(self._overall_fraction * 100 + 1e-9)
        now = monotonic()
        elapsed = now - self._started_at
        display_message = self._detail_text(message)
        self.stage_label.setText(self._stage_text(stage))
        self._refresh_steps(stage)
        self.progress_bar.setValue(percent)
        self.percent_label.setText(f"{percent}%")
        self.detail_label.setText(display_message)
        if display_message and display_message != self._last_log:
            self.log_output.add_detail(display_message)
            self._last_log = display_message
        media = _MEDIA_PROGRESS.match(message.strip())
        task_fraction = 1.0 if stage == "Complete" else self._task_fraction(message)
        matched = re.fullmatch(r"(?:MotionCore|Rust GPU): (\d+)/(\d+) frames", message.strip())
        if stage == "Encoding video" and matched:
            if self._gpu_frame_eta is None:
                self._gpu_frame_eta = NativeGpuFrameEtaEstimator()
            self._gpu_finalizing = False
            accepted, total = int(matched.group(1)), int(matched.group(2))
            remaining = self._gpu_frame_eta.update(accepted, total, now)
            if total > 0:
                task_fraction = accepted / total
                frame_percent = task_fraction * 100.0
                measured = self._gpu_frame_eta.measured_fps
                suffix = f" · {measured:.1f} FPS" if measured is not None else ""
                self.detail_label.setText(
                    f"{display_message} · 프레임 진행 {frame_percent:.1f}%{suffix}"
                    if self._korean else
                    f"{display_message} · Video frames {frame_percent:.1f}%{suffix}"
                )
            if total > 0 and accepted >= total:
                self._gpu_frame_eta = None
                self._gpu_finalizing = True
            self._update_time_label(remaining, elapsed, native_frames=not self._gpu_finalizing)
        else:
            if self._gpu_frame_eta is not None:
                self._gpu_frame_eta = None
                self._gpu_finalizing = True
            # FFmpeg publishes media timeline seconds (different from weighted
            # UI percentages). Derive throughput from those real timestamps.
            # Once the last media frame is emitted, muxing/verifying is a
            # separate workload and we don't invent a remaining duration.
            if not self._native_gpu_export and media:
                if self._media_eta is None:
                    self._media_eta = MediaTimelineEtaEstimator()
                current, total = float(media.group(1)), float(media.group(2))
                remaining = self._media_eta.update(current, total, now)
                self._media_finalizing = current >= total
            elif self._media_eta is not None:
                self._media_finalizing = stage in {"Finalizing export", "Complete"}
                remaining = None if self._media_finalizing else self._media_eta.remaining(now)
            else:
                remaining = (
                    None if self._native_gpu_export or self._gpu_finalizing
                    else self._eta_estimator.update(stage, self._overall_fraction, now)
                )
            self._update_time_label(remaining, elapsed)
        self._update_task_progress(task_fraction)

    @staticmethod
    def _task_fraction(message: str) -> float | None:
        """Read measured progress from the current operation's status message."""
        percentages = re.findall(r"(\d+(?:\.\d+)?)%", message)
        if percentages:
            # A combined visualizer message ends with the aggregate percentage.
            return float(percentages[-1]) / 100
        measurement = re.search(r"(\d+(?:\.\d+)?)s / (\d+(?:\.\d+)?)s", message)
        if measurement is None:
            measurement = _TASK_COUNTS.fullmatch(message.strip())
        if measurement is None or float(measurement.group(2)) <= 0:
            return None
        return float(measurement.group(1)) / float(measurement.group(2))

    def _update_task_progress(self, fraction: float | None) -> None:
        self.task_progress_bar.setAccessibleDescription(self.stage_label.text())
        if fraction is None:
            self.task_progress_bar.setRange(0, 0)
            self.task_percent_label.setText("진행 중" if self._korean else "In progress")
            return
        percent = int(max(0.0, min(1.0, fraction)) * 100 + 1e-9)
        self.task_progress_bar.setRange(0, 100)
        self.task_progress_bar.setValue(percent)
        self.task_percent_label.setText(f"{percent}%")

    def _active_step(self, stage: str) -> int:
        if self._native_gpu_export and stage == "Encoding video":
            return 2  # Accepted GPU frames, not the later MP4 mux.
        try:
            return self._EXPORT_STEPS.index(self._stage_key(stage))
        except ValueError:
            return 0

    def set_audio_only(self, enabled: bool) -> None:
        """Show only audio preparation, saving, and completion for an audio export."""
        self._audio_only = enabled
        layout = self.steps_widget.layout()
        for index in (0, 1, 4, 5):
            layout.itemAt(index).widget().setVisible(not enabled)
        self._refresh_steps("Preparing audio" if enabled else "Preparing visual frames")
        self._refresh_storage_labels()

    def _step_names(self) -> tuple[str, ...]:
        if self._audio_only:
            return (("", "오디오 준비", "", "오디오 저장", "완료") if self._korean else
                    ("", "Audio", "", "Save audio", "Done"))
        if self._native_gpu_export:
            return (
                ("장면 준비", "오디오 준비", "GPU 처리", "MP4 저장", "완료")
                if self._korean else
                ("Scenes", "Audio", "GPU frames", "Save MP4", "Done")
            )
        return (
            ("화면 준비", "오디오 준비", "효과 준비", "영상 만들기", "완료")
            if self._korean else
            ("Visuals", "Audio", "Effects", "Create video", "Done")
        )

    def status_line(self, stage: str, message: str) -> str:
        """``stage · message`` in the dialog's language, for the status-bar progress details."""
        return f"{self._stage_text(stage)} · {self._detail_text(message)}"

    def step_progress(self, stage: str) -> list[tuple[str, float | None]]:
        """The phases before "Done" as (name, progress): 1 done, None running, 0 waiting.

        The same steps the dialog shows, for the status-bar progress details."""
        active_index = self._active_step(stage)
        return [
            (name, 1.0 if index < active_index else None if index == active_index else 0.0)
            for index, name in enumerate(self._step_names()[:-1])
            if name
        ]

    def _refresh_steps(self, stage: str) -> None:
        """Show completed, active, and upcoming export phases at a glance."""
        active_index = self._active_step(stage)
        names = self._step_names()
        for index, (label, name) in enumerate(zip(self.step_labels, names, strict=True)):
            if index < active_index:
                symbol, color, state = "✓", COLORS["success"], "completed"
                status = "완료" if self._korean else "completed"
            elif index == active_index:
                symbol, color, state = "●", COLORS["accent"], "active"
                status = "진행 중" if self._korean else "in progress"
            else:
                symbol, color, state = "○", COLORS["muted"], "pending"
                status = "대기" if self._korean else "waiting"
            label.setProperty("stepState", state)
            label.setText(
                f"<span style='color:{color};font-size:18px;font-weight:700'>"
                f"{symbol}</span><br><span style='font-weight:600'>{name}</span>"
            )
            label.setToolTip(f"{name} · {status}")
            label.setAccessibleName(f"{name}, {status}")

    @staticmethod
    def _stage_key(stage: str) -> str:
        return {
            "Preparing visual frames": "visuals",
            "Preparing export": "visuals",
            "Preparing visual layers": "visuals",
            "Preparing audio": "audio",
            "Combining audio": "audio",
            "Preparing visualizers": "effects",
            "Encoding video": "encode",
            "Encoding audio": "encode",
            "Capturing and encoding": "encode",
            "Finalizing export": "encode",
            "Finishing GPU encoding": "encode",
            "Checking H.264 video": "encode",
            "Saving MP4": "encode",
            "Checking MP4": "encode",
            "Complete": "complete",
        }.get(stage, "visuals")

    def _refresh_remaining_time(self) -> None:
        """Refresh elapsed time and ETA even when FFmpeg is quiet for a second."""
        now = monotonic()
        if self._cancelling:
            self._refresh_cancellation_status(now)
            return
        remaining = (
            None if self._gpu_finalizing or self._media_finalizing else
            self._gpu_frame_eta.remaining(now)
            if self._gpu_frame_eta is not None else
            None if self._native_gpu_export else
            self._media_eta.remaining(now)
            if self._media_eta is not None else
            self._eta_estimator.remaining(now)
        )
        self._update_time_label(
            remaining, now - self._started_at,
            native_frames=self._gpu_frame_eta is not None,
        )

    def _update_time_label(
        self, remaining: float | None, elapsed: float | None = None,
        *, native_frames: bool = False,
    ) -> None:
        """Keep the export ETA in its single dedicated label."""
        elapsed = monotonic() - self._started_at if elapsed is None else elapsed
        if self._gpu_finalizing:
            self.time_label.setText(
                f"경과 {self._format_time(elapsed)} · 영상 처리 완료, MP4 마무리 중 (남은 시간 예측 불가)"
                if self._korean else
                f"Elapsed {self._format_time(elapsed)} · Frames finished, finalizing MP4 (ETA unavailable)"
            )
            return
        if remaining is None:
            if self._media_finalizing:
                self.time_label.setText(
                    f"경과 {self._format_time(elapsed)} · 파일 마무리 중 (남은 시간 예측 불가)"
                    if self._korean else
                    f"Elapsed {self._format_time(elapsed)} · Finalizing file (ETA unavailable)"
                )
            else:
                self.time_label.setText(
                    f"경과 {self._format_time(elapsed)} · 남은 시간 계산 중"
                    if self._korean else
                    f"Elapsed {self._format_time(elapsed)} · Calculating remaining time"
                )
            return
        if native_frames:
            self.time_label.setText(
                f"경과 {self._format_time(elapsed)} · 영상 처리 약 {self._format_time(remaining)} 남음 (마무리 별도)"
                if self._korean else
                f"Elapsed {self._format_time(elapsed)} · Video frames ~{self._format_time(remaining)} left (mux extra)"
            )
        else:
            self.time_label.setText(
                f"경과 {self._format_time(elapsed)} · 남은 시간 약 {self._format_time(remaining)}"
                if self._korean else
                f"Elapsed {self._format_time(elapsed)} · Remaining ~{self._format_time(remaining)}"
            )

    def _refresh_cancellation_status(self, now: float) -> None:
        """Show shutdown elapsed time, never an obsolete render ETA."""
        if self._cancellation_started_at is None:
            self._cancellation_started_at = now
        elapsed = max(0.0, now - self._cancellation_started_at)
        self.time_label.setText(
            f"정리 경과 {self._format_time(elapsed)} · 종료 시간 예측 불가"
            if self._korean else
            f"Cleanup elapsed {self._format_time(elapsed)} · Shutdown ETA unavailable"
        )
        # An explicit failure/retry prompt is more specific than a timer hint.
        if self._cleanup_failed or elapsed < self._CANCELLATION_DELAY_SECONDS:
            return
        if not self._cancellation_delay_reported:
            self._cancellation_delay_reported = True
            self.stage_label.setText(
                "내보내기 종료 확인 지연" if self._korean else "Export shutdown delayed"
            )
            message = (
                "작업 종료를 아직 확인하지 못했습니다. 데이터 보호를 위해 정리 완료 전까지 "
                "임시 파일과 내보내기 잠금을 유지합니다."
                if self._korean else
                "Shutdown is not yet confirmed. Temporary files and the export lock "
                "are retained until cleanup completes."
            )
            self.detail_label.setText(message)
            self.log_output.add_detail(message)
            self._update_task_progress(None)

    def show_cleanup_retry(self, message: str, detail: str, retry) -> None:
        """Expose recovery only after the capture stack has unwound."""
        self._cancelling = True
        self._cleanup_failed = True
        self._cleanup_retry = retry
        self._refresh_cancellation_status(monotonic())
        self.stage_label.setText(
            "내보내기 정리 실패" if self._korean else "Export cleanup failed"
        )
        self.detail_label.setText(message)
        self.log_output.add_detail(detail)
        self.cancel_button.setText("정리 다시 시도" if self._korean else "Retry cleanup")
        self.cancel_button.setEnabled(True)

    def request_cancel(self) -> bool:
        """Confirm cancellation once, or retry a failed shutdown."""
        if self._cleanup_retry is not None:
            retry, self._cleanup_retry = self._cleanup_retry, None
            self.cancel_button.setEnabled(False)
            retry()
            return True
        if self._cancelling:
            return False
        response = QMessageBox.question(
            self,
            self._cancel_title,
            self._cancel_message,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if response != QMessageBox.StandardButton.Yes:
            return False
        self._cancelling = True
        self._cancellation_started_at = monotonic()
        self.cancel_button.setEnabled(False)
        self.stage_label.setText("내보내기를 안전하게 취소하는 중..." if self._korean else "Cancelling export safely...")
        self._update_task_progress(None)
        self.detail_label.setText(
            "현재 프레임 준비 또는 FFmpeg 작업을 안전하게 중단하는 중" if self._korean
            else "Safely stopping the current frame preparation or FFmpeg operation"
        )
        self.log_output.add_detail("취소를 요청했습니다" if self._korean else "Cancellation requested")
        self._refresh_cancellation_status(self._cancellation_started_at)
        self.cancel_requested.emit()
        return True

    @property
    def is_cancelling(self) -> bool:
        """Return whether a confirmed cancellation is already in progress."""
        return self._cancelling

    def showEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().showEvent(event)
        # Open at the layout's preferred height, not its squeezed minimum:
        # otherwise enlarging the window lets rows relax by a few pixels and
        # the progress summary visibly jumps while the user resizes.
        layout = self.layout()
        if layout is not None:
            self.setMinimumHeight(max(self.minimumHeight(), layout.sizeHint().height()))

    def complete(self, accepted: bool) -> None:
        """Close the dialog after the worker has reached a terminal state."""
        self._allow_close = True
        self._cleanup_retry = None
        self._time_refresh_timer.stop()
        if accepted:
            self.accept()
        else:
            self.reject()

    def closeEvent(self, event: QCloseEvent) -> None:
        """Treat a window-close attempt as a safe cancellation request."""
        if self._allow_close:
            event.accept()
            return
        if not self._cancelling:
            self.request_cancel()
        event.ignore()

    @staticmethod
    def _format_time(seconds: float) -> str:
        return format_clock(round(seconds))

    def _stage_text(self, stage: str) -> str:
        """Translate known renderer stages while preserving diagnostic custom stages."""
        if not self._korean:
            return stage
        return {
            "Preparing visual frames": "화면 준비",
            "Preparing export": "내보내기 준비",
            "Checking GPU": "GPU 호환성 확인",
            "Preparing audio": "오디오 준비",
            "Combining audio": "오디오 결합",
            "Preparing visualizers": "음악 반응 효과 준비",
            "Preparing visual layers": "추가 화면 준비",
            "Encoding video": "최종 영상 만들기",
            "Encoding audio": "오디오 저장",
            "Capturing and encoding": "화면 캡처와 영상 만들기",
            "Finalizing export": "내보내기 마무리",
            "Finishing GPU encoding": "GPU 인코딩 마무리",
            "Checking H.264 video": "H.264 영상 검사",
            "Saving MP4": "MP4 저장",
            "Checking MP4": "MP4 최종 검사",
            "Preparing download": "다운로드 준비",
            "Downloading FFmpeg": "FFmpeg 다운로드",
            "Extracting": "압축 해제 및 설치",
            "Complete": "완료",
        }.get(stage, stage)

    def _detail_text(self, message: str) -> str:
        """Translate visualizer progress details while retaining their live numbers."""
        if self._korean and message == "Preparing GPU export audio and analysis":
            return "GPU 내보내기용 오디오 준비 중"
        if self._korean and message.startswith("Saving audio"):
            return message.replace("Saving audio", "오디오 저장 중", 1)
        # Visualizer workers can provide a stage-local ETA, while this dialog
        # calculates the overall export ETA. Showing both in different rows was
        # visually inconsistent and the two estimates represented different
        # scopes. Keep all remaining-time text in ``time_label`` only.
        message = re.sub(
            r"\s*·\s*about\s+[0-9:]+\s+remaining\s*$", "", message,
            flags=re.IGNORECASE,
        )
        message = re.sub(r"\s*·\s*약\s+[0-9:]+\s+남음\s*$", "", message)
        korean_capture = re.search(
            r"화면 준비\s+(\d+)%.*?캡처\s+([\d,]+/[\d,]+)", message,
        )
        if korean_capture:
            return (
                "장면을 영상으로 준비하는 중 · "
                f"전체 {korean_capture.group(1)}% · "
                f"장면 {korean_capture.group(2)}"
            )
        korean_buffer = re.search(
            r"인코더 버퍼 처리 중\s*·\s*([\d,]+/[\d,]+)\s*프레임"
            r"\s*·\s*(\d+)%",
            message,
        )
        if korean_buffer:
            return (
                "화면 구성 요소를 영상으로 변환하는 중 · "
                f"{korean_buffer.group(1)} 프레임 · {korean_buffer.group(2)}%"
            )
        english_capture = re.search(
            r"visual preparation\s+(\d+)%.*?capture\s+([\d,]+/[\d,]+)",
            message,
            flags=re.IGNORECASE,
        )
        if english_capture:
            return (
                "Preparing scenes for the video · "
                f"{english_capture.group(1)}% overall · "
                f"{english_capture.group(2)} scenes"
            )
        english_buffer = re.search(
            r"encoder buffer\s*·\s*([\d,]+/[\d,]+)\s*frames"
            r"\s*·\s*(\d+)%",
            message,
            flags=re.IGNORECASE,
        )
        if english_buffer:
            return (
                "Converting visual elements into video · "
                f"{english_buffer.group(1)} frames · {english_buffer.group(2)}%"
            )
        audio = audio_progress_text(message, self._korean)
        if audio is not None:
            return audio
        if not self._korean:
            return message
        translated = {
            "Preparing temporary files": "임시 파일 준비 중",
            "Concatenating normalized tracks": "정규화된 오디오 트랙 결합 중",
            "Analyzing audio and rendering Python visualizer frames":
                "오디오를 분석하고 비주얼라이저 프레임을 생성하는 중",
            "Rendering Python visualizer frames": "비주얼라이저 프레임 생성 중",
            "Decoding audio for visualizers": "비주얼라이저용 오디오를 분석하는 중",
            "Analyzing visualizer frequency levels": "비주얼라이저 주파수 레벨 분석 중",
            "Analyzing waveform samples": "파형 샘플 분석 중",
            "Analyzing stereo level meter channels": "스테레오 레벨 미터 분석 중",
            "Visualizer frames complete": "비주얼라이저 프레임 준비 완료",
            "Rendering the final video": "최종 영상 렌더링 중",
            "Capturing the Canvas into the final video":
                "화면을 캡처하면서 바로 최종 영상으로 만드는 중",
            "Muxing prepared video and audio": "준비된 영상과 오디오를 결합하는 중",
            "Writing the last encoded frames to H.264": "마지막 인코딩 프레임을 H.264에 기록하는 중",
            "Reading the encoded video and checking its frame count": "인코딩된 영상을 읽어 전체 프레임 수를 검사하는 중",
            "Checking encoded video integrity and packet count": "인코딩된 영상의 무결성과 패킷 수를 검사하는 중",
            "Checking video and audio timing before publishing the file": "파일을 저장하기 전에 영상과 오디오 타이밍을 검사하는 중",
            "Finishing the MP4 file": "마지막 프레임을 정리하고 MP4 파일을 마무리하는 중",
            "Checking the exported file": "내보낸 파일을 확인하는 중",
            "Writing the MP4 file": "MP4 파일을 기록하는 중",
            "Audio normalization complete": "오디오 정규화 완료",
            "Export completed": "내보내기 완료",
            "Moving the completed video to the selected location":
                "완성된 영상을 선택한 위치로 이동하는 중",
            "Reading the verified release manifest": "검증된 FFmpeg 배포 정보 확인 중",
            "Using the existing verified FFmpeg version": "기존에 검증된 FFmpeg 사용 중",
            "Downloading the checksum manifest": "SHA-256 체크섬 정보 다운로드 중",
            "Checksum found; starting FFmpeg download":
                "체크섬 확인 완료 · FFmpeg 다운로드 시작",
            "Checksum verified; extracting archive safely":
                "체크섬 검증 완료 · 안전하게 압축 해제 중",
            "FFmpeg was installed and verified": "FFmpeg 설치 및 검증 완료",
            "GitHub API unavailable; using the official latest release links":
                "GitHub API를 사용할 수 없어 공식 최신 배포 주소를 사용합니다",
        }.get(message)
        if translated is not None:
            return translated
        if message.startswith("Preparing visualizer layer "):
            return message.replace(
                "Preparing visualizer layer ", "비주얼라이저 레이어 준비 중 ", 1
            )
        if message.startswith("Visualizer "):
            return (
                message.replace("Visualizer ", "비주얼라이저 ")
                .replace("All visualizers", "전체 비주얼라이저")
                .replace(" · frame ", " · 프레임 ")
            )
        if message.startswith("Normalizing audio "):
            return (
                message.replace("Normalizing audio ", "오디오 정규화 중 · ", 1)
                .replace(" complete", " 완료")
                .replace(" total", " 전체")
            )
        parallel_audio = re.fullmatch(
            r"Normalizing (\d+) independent track\(s\) with "
            r"(\d+) parallel worker\(s\)",
            message,
        )
        if parallel_audio:
            return (
                f"독립 오디오 {parallel_audio.group(1)}곡 정규화 준비 · "
                f"병렬 작업 {parallel_audio.group(2)}개"
            )
        normalized_audio = re.fullmatch(
            r"Normalized (\d+)/(\d+) tracks", message,
        )
        if normalized_audio:
            return (
                f"오디오 정규화 완료 "
                f"{normalized_audio.group(1)}/{normalized_audio.group(2)}곡"
            )
        if message.startswith("Normalizing "):
            return "오디오 정규화 중 · " + message.removeprefix("Normalizing ")
        if message.startswith("Combining audio "):
            return message.replace("Combining audio ", "오디오 결합 중 · ", 1)
        if message.startswith("Creating silence "):
            return (
                message.replace("Creating silence ", "무음 구간 생성 중 · ", 1)
                .replace(" total", " 전체")
            )
        if message.startswith("Validating visual frames "):
            return message.replace("Validating visual frames ", "화면 프레임 검사 중 · ", 1)
        if message.startswith("Preparing visual layers "):
            return message.replace("Preparing visual layers ", "시각 레이어 준비 중 · ", 1)
        if message.startswith("Preparing visual layer "):
            return (
                message.replace("Preparing visual layer ", "시각 레이어 준비 중 · ", 1)
                .replace(" · frame ", " · 프레임 ")
            )
        if message.startswith("Checking visual layer "):
            return (
                message.replace("Checking visual layer ", "시각 레이어 검사 중 · ", 1)
                .replace(" · frame ", " · 프레임 ")
            )
        if message.startswith("Inserted ") and message.endswith(" of silence"):
            duration = message.removeprefix("Inserted ").removesuffix(" of silence")
            return f"무음 구간 {duration} 추가"
        if message.startswith("Capturing and encoding ") and " / " in message:
            return message.replace(
                "Capturing and encoding ", "화면 캡처·영상 인코딩 중 · ", 1,
            )
        if message.startswith("Encoding ") and " / " in message:
            return message.replace("Encoding ", "영상 인코딩 중 · ", 1)
        if message.startswith("Muxing ") and " / " in message:
            return message.replace("Muxing ", "영상·오디오 결합 중 · ", 1)
        if message.startswith("Downloaded "):
            return message.replace("Downloaded ", "다운로드됨 · ", 1)
        return message
