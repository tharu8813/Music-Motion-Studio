"""Shared project/track controls for instrumental and key settings."""
from concurrent.futures import CancelledError, ThreadPoolExecutor
from pathlib import Path
from threading import Event
from time import monotonic

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QComboBox, QDialog, QFormLayout, QFrame, QHBoxLayout, QLabel, QMessageBox, QProgressBar,
    QPushButton, QSpinBox, QVBoxLayout, QWidget,
)

from app.services.karaoke_audio import (
    preferred_device_label, prepare_audio, provider_display_label,
)
from app.ui.form_layout import style_form
from app.utils.time_format import format_clock


def _model_items(korean: bool) -> tuple[tuple[str, str], ...]:
    return (
        ("원곡" if korean else "Original", "original"),
        ("MR 기본 · Open-Unmix" if korean else "MR Standard · Open-Unmix", "umx"),
        ("MR 고음질 · UVR HQ 3" if korean else "MR High · UVR HQ 3", "hq3"),
    )


def _key_items(korean: bool) -> tuple[tuple[str, object], ...]:
    return (
        ("일반 키 (원본)" if korean else "Original key", 0),
        ("남자키 (−5)" if korean else "Male (−5)", -5),
        ("여자키 (+5)" if korean else "Female (+5)", 5),
        ("직접 설정" if korean else "Custom", None),
    )


def _model_tooltip(korean: bool) -> str:
    return (
        "고음질 모델은 처음 사용할 때 약 67 MB를 다운로드합니다. 원본은 유지됩니다."
        if korean else "High quality downloads about 67 MB once. Originals are preserved."
    )


def _key_tooltip(korean: bool) -> str:
    return (
        "원곡 기준 고정 프리셋입니다. 가수의 성별을 감지하지 않습니다."
        if korean else "Fixed shifts from the original key. No gender detection."
    )


class TrackAudioOptions(QWidget):
    def __init__(self, track, korean):
        super().__init__()
        self.track = track
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        self.model = QComboBox()
        for label, value in _model_items(korean):
            self.model.addItem(label, value)
        self.model.setCurrentIndex(self.model.findData(track.mr_model))
        self.key = QComboBox()
        for label, value in _key_items(korean):
            self.key.addItem(label, value)
        self.pitch = QSpinBox()
        self.pitch.setRange(-12, 12)
        self.pitch.setSuffix(" 반음" if korean else " st")
        self.pitch.setValue(track.pitch_semitones)
        self.key.setCurrentIndex(self.key.findData(track.pitch_semitones)
                                 if track.pitch_semitones in (0, -5, 5) else 3)
        self.key.currentIndexChanged.connect(self._preset)
        self.pitch.valueChanged.connect(self._sync)
        for widget in (self.model, self.key, self.pitch):
            row.addWidget(widget)
        self.model.setToolTip(_model_tooltip(korean))
        self.key.setToolTip(_key_tooltip(korean))

    def _preset(self):
        if self.key.currentData() is not None:
            self.pitch.setValue(self.key.currentData())
        else:
            self.pitch.setFocus()

    def _sync(self, value):
        self.key.blockSignals(True)
        self.key.setCurrentIndex(self.key.findData(value) if value in (0, -5, 5) else 3)
        self.key.blockSignals(False)

    def request(self):
        model, pitch = self.model.currentData(), self.pitch.value()
        if ((model, pitch) != (self.track.mr_model, self.track.pitch_semitones)
                or (self.track.processed_audio_path and not Path(self.track.processed_audio_path).is_file())):
            return self.track, model, pitch
        return None


class ProjectAudioOptions(QWidget):
    """Project-wide MR controls applied across all tracks on Save."""

    MIXED = "__mixed__"

    def __init__(self, tracks, korean: bool) -> None:
        super().__init__()
        self.tracks = tuple(tracks)
        models = {track.mr_model for track in self.tracks}
        self._has_mixed_model = len(models) > 1

        form = QFormLayout(self)
        style_form(form)
        form.setContentsMargins(0, 0, 0, 0)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.FieldsStayAtSizeHint)

        self.model_label = QLabel()
        self.model = QComboBox()
        self.model.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        if self._has_mixed_model:
            self.model.addItem("", self.MIXED)
        for label, value in _model_items(korean):
            self.model.addItem(label, value)
        initial_model = self.MIXED if self._has_mixed_model else (next(iter(models)) if models else "original")
        self.model.setCurrentIndex(self.model.findData(initial_model))
        self.model_label.setBuddy(self.model)

        form.addRow(self.model_label, self.model)
        self.model.setEnabled(bool(self.tracks))
        self.retranslate(korean)

    def retranslate(self, korean: bool) -> None:
        self.model_label.setText("MR 모드" if korean else "MR mode")
        mixed_text = "곡별 설정 유지 (혼합)" if korean else "Keep per-track (mixed)"
        model_texts = {value: label for label, value in _model_items(korean)}
        for index in range(self.model.count()):
            data = self.model.itemData(index)
            self.model.setItemText(index, mixed_text if data == self.MIXED else model_texts.get(data, ""))
        self.model.setToolTip(_model_tooltip(korean))

    def requests(self):
        chosen_model = self.model.currentData()
        items = []
        for track in self.tracks:
            model = track.mr_model if chosen_model == self.MIXED else chosen_model
            pitch = track.pitch_semitones
            if (model != track.mr_model
                    or (track.processed_audio_path and not Path(track.processed_audio_path).is_file())):
                items.append((track, model, pitch))
        return items


def _format_target_summary(model: str, pitch: int, korean: bool) -> str:
    model_names = {value: label for label, value in _model_items(korean)}
    parts = [model_names.get(model, model)]
    if pitch:
        sign = "+" if pitch > 0 else ""
        parts.append(f"키 {sign}{pitch} 반음" if korean else f"Key {sign}{pitch} st")
    return " · ".join(parts)


def _format_stage_text(payload: dict, korean: bool) -> str:
    stage = payload.get("stage", "")
    if stage == "downloading":
        done_mb = payload.get("downloaded", 0) / (1024 * 1024)
        total_mb = payload.get("total", 66759214) / (1024 * 1024)
        return (
            f"고음질 모델 다운로드 중 ({done_mb:.1f} / {total_mb:.1f} MB)"
            if korean else f"Downloading HQ model ({done_mb:.1f} / {total_mb:.1f} MB)"
        )
    if stage == "decoding":
        return "오디오 디코딩 중…" if korean else "Decoding audio…"
    if stage == "loading_model":
        return "AI 모델 준비 중…" if korean else "Preparing AI model…"
    if stage == "separating":
        chunk = int(payload.get("chunk", 0))
        chunks = max(1, int(payload.get("chunks", 1)))
        return (
            f"AI 보컬 분리 중 ({chunk}/{chunks} 구간)"
            if korean else f"Separating vocals ({chunk}/{chunks} chunks)"
        )
    if stage == "encoding":
        if payload.get("pitch"):
            return "키 변환 및 FLAC 저장 중…" if korean else "Shifting key & saving FLAC…"
        return "FLAC 오디오 저장 중…" if korean else "Saving FLAC audio…"
    if stage == "cached":
        return "이전 변환 캐시 재사용" if korean else "Reusing cached audio"
    if stage == "original":
        return "원본 오디오로 복원" if korean else "Restoring original audio"
    return "준비 중…" if korean else "Preparing…"


class _AudioProgress(QDialog):
    def __init__(self, parent, total_tracks: int, korean: bool) -> None:
        super().__init__(parent)
        self.cancel = Event()
        self.korean = korean
        self.total_tracks = max(1, total_tracks)
        self.started_at = monotonic()

        self.setObjectName("audioProgressDialog")
        self.setWindowTitle("MR · 키 변환" if korean else "Audio processing")
        self.setMinimumWidth(480)
        self.setModal(True)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(20, 18, 20, 16)
        outer.setSpacing(12)

        header = QHBoxLayout()
        header.setSpacing(10)
        self.title_label = QLabel("오디오 변환 중" if korean else "Processing audio")
        self.title_label.setObjectName("dialogTitle")
        header.addWidget(self.title_label, 1)

        device_text, is_gpu = preferred_device_label(korean)
        self.device_badge = QLabel(device_text)
        self.device_badge.setObjectName("previewTrackBadge" if is_gpu else "trackBadge")
        self.device_badge.setContentsMargins(8, 3, 8, 3)
        header.addWidget(self.device_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        outer.addLayout(header)

        card = QFrame()
        card.setObjectName("settingsStatusCard")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(14, 12, 14, 12)
        card_layout.setSpacing(6)

        self.track_label = QLabel()
        self.track_label.setObjectName("sectionTitle")
        self.track_label.setTextFormat(Qt.TextFormat.PlainText)
        self.track_label.setWordWrap(True)
        card_layout.addWidget(self.track_label)

        self.target_label = QLabel()
        self.target_label.setObjectName("mutedLabel")
        self.target_label.setTextFormat(Qt.TextFormat.PlainText)
        self.target_label.setWordWrap(True)
        card_layout.addWidget(self.target_label)

        self.stage_label = QLabel("준비 중…" if korean else "Preparing…")
        self.stage_label.setTextFormat(Qt.TextFormat.PlainText)
        self.stage_label.setWordWrap(True)
        card_layout.addWidget(self.stage_label)

        self.track_bar = QProgressBar()
        self.track_bar.setObjectName("exportProgressBar")
        self.track_bar.setRange(0, 100)
        self.track_bar.setTextVisible(False)
        self.track_bar.setFixedHeight(6)
        self.track_bar.setVisible(self.total_tracks > 1)
        card_layout.addWidget(self.track_bar)
        outer.addWidget(card)

        overall_header = QHBoxLayout()
        overall_header.setSpacing(8)
        self.overall_label = QLabel()
        self.overall_label.setObjectName("mutedLabel")
        self.percent_label = QLabel("0%")
        self.percent_label.setObjectName("sectionTitle")
        overall_header.addWidget(self.overall_label, 1)
        overall_header.addWidget(self.percent_label, 0, Qt.AlignmentFlag.AlignRight)
        outer.addLayout(overall_header)

        self.bar = QProgressBar()
        self.bar.setObjectName("exportProgressBar")
        self.bar.setRange(0, self.total_tracks * 100)
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(10)
        outer.addWidget(self.bar)

        meta_row = QHBoxLayout()
        meta_row.setSpacing(12)
        self.elapsed_label = QLabel()
        self.elapsed_label.setObjectName("mutedLabel")
        self.eta_label = QLabel()
        self.eta_label.setObjectName("mutedLabel")
        self.extra_label = QLabel()
        self.extra_label.setObjectName("mutedLabel")
        meta_row.addWidget(self.elapsed_label)
        meta_row.addWidget(self.eta_label)
        meta_row.addStretch(1)
        meta_row.addWidget(self.extra_label)
        outer.addLayout(meta_row)

        footer = QHBoxLayout()
        footer.addStretch(1)
        self.button = QPushButton("취소" if korean else "Cancel")
        self.button.clicked.connect(self.reject)
        footer.addWidget(self.button)
        outer.addLayout(footer)

    def update_device_badge(self, provider: str | None) -> None:
        if not provider:
            return
        label = provider_display_label(provider, self.korean)
        is_gpu = provider != "CPUExecutionProvider"
        new_name = "previewTrackBadge" if is_gpu else "trackBadge"
        if self.device_badge.text() != label:
            self.device_badge.setText(label)
        if self.device_badge.objectName() != new_name:
            self.device_badge.setObjectName(new_name)
            self.device_badge.style().unpolish(self.device_badge)
            self.device_badge.style().polish(self.device_badge)

    def update_progress(self, state: dict) -> None:
        overall = max(0, min(self.total_tracks * 100, int(state["overall"])))
        track_pct = max(0, min(100, int(state["track_percent"])))
        completed = int(state["completed"])
        cached_count = int(state["cached_count"])
        self.bar.setValue(overall)
        self.track_bar.setValue(track_pct)
        self.track_label.setText(state["track_text"])
        self.target_label.setText(state["target_text"])
        self.stage_label.setText(state["stage_text"])
        self.update_device_badge(state.get("provider"))

        fraction = overall / (self.total_tracks * 100)
        self.percent_label.setText(f"{int(round(fraction * 100))}%")
        if self.total_tracks > 1:
            self.overall_label.setText(
                f"전체 진행률 ({completed} / {self.total_tracks}곡 완료)"
                if self.korean else f"Overall progress ({completed} / {self.total_tracks} tracks done)"
            )
        else:
            self.overall_label.setText("진행률" if self.korean else "Progress")

        elapsed = max(0.0, monotonic() - self.started_at)
        self.elapsed_label.setText(
            f"경과 {format_clock(int(elapsed))}" if self.korean else f"Elapsed {format_clock(int(elapsed))}"
        )
        if fraction >= 0.03 and elapsed >= 0.5:
            remaining = max(0.0, elapsed * (1.0 - fraction) / fraction)
            self.eta_label.setText(
                f"남은 시간 약 {format_clock(int(round(remaining)))}"
                if self.korean else f"ETA ~{format_clock(int(round(remaining)))}"
            )
        else:
            self.eta_label.setText("남은 시간 계산 중…" if self.korean else "Estimating ETA…")

        if cached_count > 0:
            self.extra_label.setText(
                f"캐시 재사용 {cached_count}곡" if self.korean else f"{cached_count} cached"
            )
        else:
            self.extra_label.setText("")

    def reject(self):
        self.cancel.set()
        self.button.setEnabled(False)
        self.button.setText("취소 중…" if self.korean else "Cancelling…")


def _collect_requests(options):
    requests = []
    for control in options:
        if hasattr(control, "requests"):
            requests.extend(control.requests())
        elif (request := control.request()):
            requests.append(request)
    return requests


def render_changes(parent, options, exe, korean):
    requests = _collect_requests(options)
    if not requests:
        return {}
    dialog = _AudioProgress(parent, len(requests), korean)
    state = {
        "overall": 0,
        "track_percent": 0,
        "completed": 0,
        "cached_count": 0,
        "track_text": "",
        "target_text": "",
        "stage_text": "준비 중…" if korean else "Preparing…",
        "provider": None,
    }

    def run():
        changes = {}
        cached_count = 0
        for i, (track, model, pitch) in enumerate(requests):
            if dialog.cancel.is_set():
                raise CancelledError()
            track_text = f"{i + 1} / {len(requests)}  {track.title[:80]}"
            target_text = _format_target_summary(model, pitch, korean)

            def report(percent):
                clamped = max(0, min(100, int(percent)))
                state["overall"] = i * 100 + clamped
                state["track_percent"] = clamped
                state["completed"] = i
                state["cached_count"] = cached_count
                state["track_text"] = track_text
                state["target_text"] = target_text

            def report_status(payload):
                nonlocal cached_count
                if payload.get("stage") == "cached":
                    cached_count += 1
                    state["cached_count"] = cached_count
                if payload.get("provider"):
                    state["provider"] = payload["provider"]
                state["stage_text"] = _format_stage_text(payload, korean)

            report(0)
            state["stage_text"] = "준비 중…" if korean else "Preparing…"
            path = prepare_audio(track, model, pitch, exe, dialog.cancel, report, status=report_status)
            changes[track.id] = dict(mr_model=model, pitch_semitones=pitch, processed_audio_path=path)
            state["overall"] = (i + 1) * 100
            state["track_percent"] = 100
            state["completed"] = i + 1
        return changes

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(run)

        def poll():
            dialog.update_progress(state)
            if future.done():
                dialog.accept()

        timer = QTimer(dialog)
        timer.timeout.connect(poll)
        timer.start(100)
        dialog.exec()
        timer.stop()
    dialog.deleteLater()
    if dialog.cancel.is_set():
        return None
    try:
        return future.result()
    except CancelledError:
        return None
    except Exception as exc:
        QMessageBox.warning(parent, "곡 변환 실패" if korean else "Audio processing failed",
                            f"{state['track_text']}\n{exc}")
        return None
