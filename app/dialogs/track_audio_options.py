"""Shared project/track controls for instrumental and key settings."""
from concurrent.futures import CancelledError, ThreadPoolExecutor
from pathlib import Path
from threading import Event

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QComboBox, QDialog, QHBoxLayout, QLabel, QMessageBox, QProgressBar, QPushButton,
    QSpinBox, QVBoxLayout, QWidget,
)

from app.services.karaoke_audio import prepare_audio


class TrackAudioOptions(QWidget):
    def __init__(self, track, korean):
        super().__init__()
        self.track = track
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        self.model = QComboBox()
        self.model.addItem("원곡" if korean else "Original", "original")
        self.model.addItem("MR 기본 · Open-Unmix" if korean else "MR Standard · Open-Unmix", "umx")
        self.model.addItem("MR 고음질 · UVR HQ 3" if korean else "MR High · UVR HQ 3", "hq3")
        self.model.setCurrentIndex(self.model.findData(track.mr_model))
        self.key = QComboBox()
        self.key.addItem("일반 키 (원본)" if korean else "Original key", 0)
        self.key.addItem("남자키 (−5)" if korean else "Male (−5)", -5)
        self.key.addItem("여자키 (+5)" if korean else "Female (+5)", 5)
        self.key.addItem("직접 설정" if korean else "Custom", None)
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
        self.model.setToolTip("고음질 모델은 처음 사용할 때 약 67 MB를 다운로드합니다. 원본은 유지됩니다."
                              if korean else "High quality downloads about 67 MB once. Originals are preserved.")
        self.key.setToolTip("원곡 기준 고정 프리셋입니다. 가수의 성별을 감지하지 않습니다."
                            if korean else "Fixed shifts from the original key. No gender detection.")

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


class _AudioProgress(QDialog):
    def reject(self):
        self.cancel.set()
        self.button.setEnabled(False)


def render_changes(parent, options, exe, korean):
    requests = [request for control in options if (request := control.request())]
    if not requests:
        return {}
    dialog = _AudioProgress(parent)
    dialog.cancel = Event()
    dialog.setWindowTitle("곡 변환" if korean else "Processing tracks")
    dialog.setMinimumWidth(380)
    layout = QVBoxLayout(dialog)
    label = QLabel()
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    bar = QProgressBar()
    bar.setRange(0, len(requests) * 100)
    dialog.button = QPushButton("취소" if korean else "Cancel")
    dialog.button.clicked.connect(dialog.reject)
    for widget in (label, bar, dialog.button):
        layout.addWidget(widget)
    state = (0, "")

    def run():
        nonlocal state
        changes = {}
        for i, (track, model, pitch) in enumerate(requests):
            if dialog.cancel.is_set():
                raise CancelledError()

            def report(percent):
                nonlocal state
                state = (i * 100 + percent, f"{i + 1}/{len(requests)}  {track.title[:80]}")

            report(0)
            path = prepare_audio(track, model, pitch, exe, dialog.cancel, report)
            changes[track.id] = dict(mr_model=model, pitch_semitones=pitch, processed_audio_path=path)
        return changes

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(run)

        def poll():
            value, text = state
            label.setText(text)
            bar.setValue(value)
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
                            f"{state[1]}\n{exc}")
        return None
