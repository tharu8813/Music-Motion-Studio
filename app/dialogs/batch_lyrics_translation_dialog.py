"""Multi-track batch lyrics translation dialog with Stage 1 auto language resolution."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from threading import Event

from PySide6.QtCore import QSettings, QThread, Qt, Signal
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from app.dialogs.help_dialog import install_help_shortcut
from app.dialogs.translation_advanced_dialog import TranslationAdvancedDialog
from app.dialogs.translation_service_dialog import TranslationServiceDialog
from app.services.chatgpt_auth_service import ChatGPTAuthService
from app.services.local_llm_service import LocalLLMService
from app.services.lyrics_translation_prompt import lyric_text
from app.services.lyrics_translation_service import (
    CLOUD_LLM_PROVIDERS,
    LOCAL_LLM_PROVIDERS,
    LyricsTranslationService,
    TranslationCancelled,
    TranslationConfig,
    TranslationError,
    apply_translations,
    approved_translation,
)
from app.services.translation_credentials import TranslationCredentials


_LANGUAGE_CHOICES = (
    ("ko", "한국어", "Korean"),
    ("en", "영어", "English"),
    ("ja", "일본어", "Japanese"),
    ("zh", "중국어", "Chinese"),
    ("zh-Hant", "중국어 번체", "Traditional Chinese"),
    ("fr", "프랑스어", "French"),
    ("de", "독일어", "German"),
    ("es", "스페인어", "Spanish"),
    ("ru", "러시아어", "Russian"),
    ("pt", "포르투갈어", "Portuguese"),
    ("it", "이탈리아어", "Italian"),
)


class _BatchTranslationWorker(QThread):
    track_started = Signal(int)
    track_progress = Signal(int, int, int)
    track_languages = Signal(int, str, str)
    track_stage = Signal(int, str)
    track_finished = Signal(int, object, object, str)  # row, updated_cues | None, resolved_config | None, error_msg
    fatal_error = Signal(str)

    def __init__(self, jobs: list[tuple[int, list[dict]]], config: TranslationConfig,
                 service: LyricsTranslationService, auth: ChatGPTAuthService, parent=None):
        super().__init__(parent)
        self.jobs = jobs
        self.config = config
        self.service = service
        self.auth = auth
        self.cancel = Event()

    def run(self) -> None:
        config = self.config
        if config.provider == "chatgpt" and not config.same_language:
            try:
                config = replace(config, key=self.auth.access_token(self.cancel))
            except TranslationCancelled:
                return
            except TranslationError as error:
                self.fatal_error.emit(str(error))
                return

        for row, cues in self.jobs:
            if self.cancel.is_set():
                return
            self.track_started.emit(row)
            resolved: list[str] = [config.source, config.target]
            partial_map: dict[int, str] = {}

            def _activity(event, _row=row, _resolved=resolved, _partial=partial_map):
                if not isinstance(event, dict):
                    return
                stage = event.get("stage")
                if stage == "planning":
                    self.track_stage.emit(_row, "planning")
                elif stage == "language_resolved":
                    src = str(event.get("source") or "")
                    tgt = str(event.get("target") or "")
                    if src and tgt:
                        _resolved[0], _resolved[1] = src, tgt
                        self.track_languages.emit(_row, src, tgt)
                elif stage == "complete":
                    idx = event.get("row")
                    if isinstance(idx, int):
                        _partial[idx] = str(event.get("text") or "")

            def _progress(done, total, _row=row):
                self.track_progress.emit(_row, done, total)

            try:
                texts = self.service.translate(
                    cues, config, cancel=self.cancel, progress=_progress, activity=_activity,
                )
                eff_cfg = replace(
                    config,
                    source=resolved[0],
                    target=resolved[1],
                    auto_language=False,
                    target_languages=(),
                )
                updated = apply_translations(cues, texts, eff_cfg)
                self.track_finished.emit(row, updated, eff_cfg, "")
            except TranslationCancelled:
                return
            except TranslationError as error:
                eff_cfg = replace(
                    config,
                    source=resolved[0],
                    target=resolved[1],
                    auto_language=False,
                    target_languages=(),
                )
                updated = None
                if partial_map:
                    merged = [partial_map.get(i, None) for i in range(len(cues))]
                    try:
                        updated = apply_translations(cues, merged, eff_cfg)
                    except TranslationError:
                        updated = None
                self.track_finished.emit(row, updated, eff_cfg, str(error))
                if error.fatal or str(error).startswith(("HTTP 401:", "HTTP 403:", "HTTP 429:", "HTTP 456:")):
                    self.fatal_error.emit(str(error))
                    return
            except Exception as error:
                self.track_finished.emit(row, None, None, str(error))


class BatchLyricsTranslationDialog(QDialog):
    """Translate lyrics across multiple playlist tracks sequentially."""

    def __init__(self, tracks, translator, parent=None, *,
                 initial_selected_ids=None, on_apply=None,
                 service=None, auth=None, settings=None, local_llm_factory=None):
        super().__init__(parent)
        self.tracks = list(tracks)
        self.translator = translator
        self._on_apply = on_apply
        self.settings = settings if settings is not None else QSettings()
        self.credentials = TranslationCredentials(self.settings)
        self.auth = auth or ChatGPTAuthService(self.credentials, self.settings)
        self.service = service or LyricsTranslationService()
        self.worker: _BatchTranslationWorker | None = None
        self.results: dict[str, list[dict]] = {}
        self._applied_ids: set[str] = set()

        self.setObjectName("batchLyricsTranslationDialog")
        self.setWindowTitle(self.tr_text("다중 곡 가사 번역", "Batch translate lyrics"))
        self.resize(1040, 720)
        self.setMinimumSize(760, 520)
        install_help_shortcut(self, ("lyrics_editor", "lyrics_translation"), translator=translator)

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(10)

        heading = QHBoxLayout()
        title = QLabel(self.tr_text("다중 곡 가사 번역", "Batch translate lyrics"))
        title.setObjectName("dialogTitle")
        heading.addWidget(title)
        heading.addStretch()
        hint = QLabel(self.tr_text(
            "곡 선택 → 언어/서비스 설정 → 일괄 번역 → 적용",
            "Select tracks → Configure language/service → Batch translate → Apply",
        ))
        hint.setObjectName("mutedLabel")
        heading.addWidget(hint)
        root.addLayout(heading)

        # Settings card (reuses TranslationServiceDialog for shared settings & reasoning effort)
        settings_card = QFrame(self)
        settings_card.setObjectName("card")
        settings_layout = QVBoxLayout(settings_card)
        settings_layout.setContentsMargins(14, 12, 14, 12)
        settings_layout.setSpacing(8)

        controls = QGridLayout()
        controls.setHorizontalSpacing(10)
        controls.setVerticalSpacing(5)
        self.source_combo = QComboBox()
        self.target_combo = QComboBox()
        for combo in (self.source_combo, self.target_combo):
            combo.setEditable(True)
            for code, ko, en in _LANGUAGE_CHOICES:
                combo.addItem(f"{self.tr_text(ko, en)} ({code})", code)
            combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.source_combo.insertItem(0, self.tr_text("자동 감지", "Detect automatically"), "auto")
        self.source_combo.setCurrentIndex(0)

        self.mode_combo = QComboBox()
        for ko, en, value in (
            ("클라우드 LLM", "Cloud LLM", "cloud_llm"),
            ("로컬 LLM", "Local LLM", "local_llm"),
            ("로컬 번역 모델", "Local translation model", "local"),
        ):
            self.mode_combo.addItem(self.tr_text(ko, en), value)

        for col, (ko, en, widget) in (
            (0, ("원문 언어", "Original language", self.source_combo)),
            (1, ("번역 언어", "Translate into", self.target_combo)),
            (2, ("번역 방식", "Translation method", self.mode_combo)),
        ):
            label = QLabel(self.tr_text(ko, en))
            label.setBuddy(widget)
            widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            controls.addWidget(label, 0, col)
            controls.addWidget(widget, 1, col)
            controls.setColumnStretch(col, 1)
        settings_layout.addLayout(controls)

        auto_row = QHBoxLayout()
        auto_row.setSpacing(10)
        self.auto_language_check = QCheckBox(self.tr_text(
            "1단계 분석에서 곡별 시작·도착 언어 자동 결정",
            "Auto-detect source & target per track in Stage 1",
        ))
        self.target_languages_button = QPushButton()
        self.target_languages_menu = QMenu(self)
        self._target_language_actions: list[tuple[str, QAction]] = []
        for code, ko, en in _LANGUAGE_CHOICES:
            action = QAction(f"{self.tr_text(ko, en)} ({code})", self.target_languages_menu)
            action.setCheckable(True)
            action.setData(code)
            action.toggled.connect(self._target_candidates_changed)
            self.target_languages_menu.addAction(action)
            self._target_language_actions.append((code, action))
        self.target_languages_button.setMenu(self.target_languages_menu)
        self.skip_translated_check = QCheckBox(self.tr_text(
            "이미 번역이 있는 곡 건너뛰기",
            "Skip tracks that already have translations",
        ))
        auto_row.addWidget(self.auto_language_check)
        auto_row.addWidget(self.target_languages_button)
        auto_row.addStretch()
        auto_row.addWidget(self.skip_translated_check)
        settings_layout.addLayout(auto_row)

        summary_row = QHBoxLayout()
        self.selection_summary = QLabel()
        self.selection_summary.setWordWrap(True)
        self.selection_summary.setTextFormat(Qt.TextFormat.PlainText)
        summary_row.addWidget(self.selection_summary, 1)
        self.setup_button = QPushButton(self.tr_text("서비스 및 모델 설정…", "Service and model settings…"))
        self.translate_button = QPushButton(self.tr_text("선택한 곡 번역 시작", "Start batch translation"))
        self.translate_button.setProperty("primary", True)
        self.cancel_button = QPushButton(self.tr_text("번역 중지", "Stop"))
        self.cancel_button.hide()
        summary_row.addWidget(self.setup_button)
        summary_row.addWidget(self.translate_button)
        summary_row.addWidget(self.cancel_button)
        settings_layout.addLayout(summary_row)

        self.progress = QProgressBar()
        self.progress.hide()
        settings_layout.addWidget(self.progress)
        self.status_label = QLabel()
        self.status_label.setWordWrap(True)
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        settings_layout.addWidget(self.status_label)
        root.addWidget(settings_card)

        # Track selection toolbar
        toolbar = QHBoxLayout()
        self.select_all_button = QPushButton(self.tr_text("전체 선택", "Select all"))
        self.clear_selection_button = QPushButton(self.tr_text("선택 해제", "Clear selection"))
        self.select_untranslated_button = QPushButton(self.tr_text("미번역 곡만 선택", "Untranslated only"))
        self.count_label = QLabel()
        self.count_label.setObjectName("mutedLabel")
        toolbar.addWidget(self.select_all_button)
        toolbar.addWidget(self.clear_selection_button)
        toolbar.addWidget(self.select_untranslated_button)
        toolbar.addStretch()
        toolbar.addWidget(self.count_label)
        root.addLayout(toolbar)

        # Track table
        self.table = QTableWidget(len(self.tracks), 5, self)
        self.table.setHorizontalHeaderLabels([
            self.tr_text("선택", "Select"),
            self.tr_text("곡", "Track"),
            self.tr_text("가사", "Lyrics"),
            self.tr_text("언어", "Language"),
            self.tr_text("상태", "Status"),
        ])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self.table.verticalHeader().setVisible(False)
        root.addWidget(self.table, 1)

        # Footer
        footer = QHBoxLayout()
        footer.addStretch()
        self.apply_button = QPushButton(self.tr_text("완료된 번역 적용", "Apply completed translations"))
        self.apply_button.setProperty("primary", True)
        self.apply_button.setEnabled(False)
        self.close_button = QPushButton(self.tr_text("닫기", "Close"))
        footer.addWidget(self.apply_button)
        footer.addWidget(self.close_button)
        root.addLayout(footer)

        # Shared service dialog
        self.service_dialog = TranslationServiceDialog(
            translator, self, service=self.service, auth=self.auth, settings=self.settings,
            local_llm_factory=local_llm_factory or LocalLLMService,
            source_combo=self.source_combo, target_combo=self.target_combo, mode_combo=self.mode_combo,
            auto_language_check=self.auto_language_check,
            target_languages_getter=self.selected_target_languages,
            target_languages_setter=self.set_selected_target_languages,
        )
        self.advanced_dialog = TranslationAdvancedDialog(self.service_dialog, self)
        self.service_dialog.advanced_requested.connect(self._open_advanced)

        # Wire signals
        self.setup_button.clicked.connect(self._open_service_settings)
        self.translate_button.clicked.connect(self._start_batch)
        self.cancel_button.clicked.connect(self._cancel_batch)
        self.apply_button.clicked.connect(self._apply_results)
        self.close_button.clicked.connect(self.reject)
        self.select_all_button.clicked.connect(lambda: self._bulk_select("all"))
        self.clear_selection_button.clicked.connect(lambda: self._bulk_select("none"))
        self.select_untranslated_button.clicked.connect(lambda: self._bulk_select("untranslated"))
        self.auto_language_check.toggled.connect(self._auto_language_toggled)
        self.service_dialog.changed.connect(self._refresh_summary)
        self.source_combo.currentTextChanged.connect(self._refresh_summary)
        self.target_combo.currentTextChanged.connect(self._refresh_summary)
        self.table.itemChanged.connect(self._update_counts)

        # Populate rows
        initial_set = set(initial_selected_ids or ())
        self._populate_tracks(initial_set)

        # Restore saved provider/language settings
        saved = str(self.settings.value("translation/provider", "chatgpt"))
        mode = "cloud_llm" if saved in CLOUD_LLM_PROVIDERS else "local_llm" if saved in LOCAL_LLM_PROVIDERS else "local"
        self.settings.setValue("translation/last_" + mode, saved)
        self.mode_combo.blockSignals(True)
        self.mode_combo.setCurrentIndex(self.mode_combo.findData(mode))
        self.mode_combo.blockSignals(False)
        self.service_dialog._mode_changed()
        self._update_target_languages_button()
        self._refresh_summary()
        self._update_counts()

        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)

    def tr_text(self, ko: str, en: str) -> str:
        return ko if self.translator.is_korean else en

    @staticmethod
    def _track_has_lyrics(track) -> bool:
        return any(lyric_text(cue) for cue in (getattr(track, "lyrics", None) or ()))

    @staticmethod
    def _track_translated_count(track) -> int:
        return sum(1 for cue in (getattr(track, "lyrics", None) or ()) if approved_translation(cue))

    def _populate_tracks(self, initial_set: set[str]) -> None:
        self.table.blockSignals(True)
        for row, track in enumerate(self.tracks):
            cues = getattr(track, "lyrics", None) or []
            total_lines = sum(1 for cue in cues if lyric_text(cue))
            translated_lines = self._track_translated_count(track)
            has_lyrics = total_lines > 0

            check_item = QTableWidgetItem()
            check_item.setData(Qt.ItemDataRole.UserRole, track.id)
            if has_lyrics:
                check_item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsSelectable)
                should_check = (track.id in initial_set) if initial_set else True
                check_item.setCheckState(Qt.CheckState.Checked if should_check else Qt.CheckState.Unchecked)
            else:
                check_item.setFlags(Qt.ItemFlag.ItemIsSelectable)
                check_item.setCheckState(Qt.CheckState.Unchecked)

            artist = getattr(track, "artist", "") or ""
            title = getattr(track, "title", "") or f"Track {row + 1}"
            display_title = f"{artist} - {title}" if artist else title
            title_item = QTableWidgetItem(display_title)

            if has_lyrics:
                lyric_desc = self.tr_text(
                    f"{total_lines}줄 · 번역 {translated_lines}줄",
                    f"{total_lines} lines · {translated_lines} translated",
                )
            else:
                lyric_desc = self.tr_text("가사 없음", "No lyrics")
            lyrics_item = QTableWidgetItem(lyric_desc)
            lang_item = QTableWidgetItem("-")
            status_item = QTableWidgetItem(
                self.tr_text("대기", "Ready") if has_lyrics else self.tr_text("가사 없음", "No lyrics")
            )

            self.table.setItem(row, 0, check_item)
            self.table.setItem(row, 1, title_item)
            self.table.setItem(row, 2, lyrics_item)
            self.table.setItem(row, 3, lang_item)
            self.table.setItem(row, 4, status_item)
        self.table.blockSignals(False)

    def _bulk_select(self, mode: str) -> None:
        self.table.blockSignals(True)
        for row, track in enumerate(self.tracks):
            item = self.table.item(row, 0)
            if item is None or not (item.flags() & Qt.ItemFlag.ItemIsEnabled):
                continue
            if mode == "all":
                checked = True
            elif mode == "none":
                checked = False
            else:
                checked = self._track_translated_count(track) == 0
            item.setCheckState(Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
        self.table.blockSignals(False)
        self._update_counts()

    def _checked_rows(self) -> list[int]:
        rows = []
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            if item is not None and (item.flags() & Qt.ItemFlag.ItemIsEnabled) and item.checkState() == Qt.CheckState.Checked:
                rows.append(row)
        return rows

    def _update_counts(self, *_args) -> None:
        checked = len(self._checked_rows())
        with_lyrics = sum(1 for t in self.tracks if self._track_has_lyrics(t))
        self.count_label.setText(self.tr_text(
            f"선택됨 {checked}곡 / 번역 가능 {with_lyrics}곡 (전체 {len(self.tracks)}곡)",
            f"{checked} selected / {with_lyrics} with lyrics ({len(self.tracks)} total)",
        ))
        self.translate_button.setEnabled(checked > 0 and self.worker is None)

    def selected_target_languages(self) -> tuple[str, ...]:
        return tuple(code for code, action in self._target_language_actions if action.isChecked())

    def set_selected_target_languages(self, codes) -> None:
        wanted = {str(code).strip() for code in codes if str(code).strip()}
        for code, action in self._target_language_actions:
            action.blockSignals(True)
            action.setChecked(code in wanted)
            action.blockSignals(False)
        self._update_target_languages_button()

    def _update_target_languages_button(self) -> None:
        selected = self.selected_target_languages()
        if selected:
            self.target_languages_button.setText(
                self.tr_text("도착 언어 후보: ", "Target candidates: ") + ", ".join(selected)
            )
        else:
            self.target_languages_button.setText(
                self.tr_text("도착 언어 복수 선택…", "Multi-target languages…")
            )

    def _target_candidates_changed(self, *_args) -> None:
        selected = self.selected_target_languages()
        if len(selected) >= 2 and not self.auto_language_check.isChecked():
            self.auto_language_check.blockSignals(True)
            self.auto_language_check.setChecked(True)
            self.auto_language_check.blockSignals(False)
        self._update_target_languages_button()
        self._refresh_summary()

    def _auto_language_toggled(self, checked: bool) -> None:
        if checked:
            idx = self.source_combo.findData("auto")
            if idx >= 0:
                self.source_combo.setCurrentIndex(idx)
            if not self.selected_target_languages():
                current_target = self.service_dialog._language_value(self.target_combo)
                defaults = [current_target] if current_target and current_target != "auto" else []
                for fallback in ("ko", "en"):
                    if fallback not in defaults and len(defaults) < 2:
                        defaults.append(fallback)
                self.set_selected_target_languages(defaults)
        self._update_target_languages_button()
        self._refresh_summary()

    def _open_service_settings(self) -> None:
        self.service_dialog.show()
        self.service_dialog.raise_()
        self.service_dialog.activateWindow()

    def _open_advanced(self) -> None:
        self.advanced_dialog.show()
        self.advanced_dialog.raise_()
        self.advanced_dialog.activateWindow()

    def _refresh_summary(self, *_args) -> None:
        s = self.service_dialog
        if not s._provider:
            return
        is_llm = s._provider in (CLOUD_LLM_PROVIDERS | LOCAL_LLM_PROVIDERS)
        busy = self.worker is not None
        self.auto_language_check.setEnabled(is_llm and not busy)
        self.target_languages_button.setEnabled(is_llm and not busy)
        auto_active = is_llm and (self.auto_language_check.isChecked() or len(self.selected_target_languages()) > 1)
        self.source_combo.setEnabled(not busy and not auto_active)
        self.target_combo.setEnabled(not busy and not auto_active)
        config = s._config()
        effort_suffix = ""
        if is_llm and config.reasoning_effort != "default":
            effort_suffix = self.tr_text(" · 추론: ", " · Reasoning: ") + s.reasoning_combo.currentText()
        self.selection_summary.setText(
            self.tr_text("사용 서비스: ", "Service: ")
            + s.provider_combo.currentText() + " · "
            + (s.model_combo.currentText() or self.tr_text("모델 선택 필요", "Choose a model"))
            + effort_suffix
        )

    def _set_busy(self, busy: bool) -> None:
        self.translate_button.setVisible(not busy)
        self.cancel_button.setVisible(busy)
        self.setup_button.setEnabled(not busy)
        self.mode_combo.setEnabled(not busy)
        self.skip_translated_check.setEnabled(not busy)
        self.select_all_button.setEnabled(not busy)
        self.clear_selection_button.setEnabled(not busy)
        self.select_untranslated_button.setEnabled(not busy)
        self.table.setEnabled(not busy)
        self.apply_button.setEnabled(not busy and bool(self.results))
        self.progress.setVisible(busy)
        self._refresh_summary()

    def _start_batch(self) -> None:
        if self.worker is not None:
            return
        config = self.service_dialog._config()
        try:
            if config.provider == "chatgpt" and not config.same_language and not self.auth.profile():
                raise TranslationError(self.tr_text(
                    "서비스 설정에서 ChatGPT에 로그인하세요.",
                    "Sign in to ChatGPT in service settings.",
                ))
            check = replace(config, key="pending") if config.provider == "chatgpt" else config
            check.validate()
            self.service_dialog._save_settings()
        except TranslationError as error:
            self.status_label.setText(str(error))
            self._open_service_settings()
            return

        jobs: list[tuple[int, list[dict]]] = []
        skip_existing = self.skip_translated_check.isChecked()
        for row in self._checked_rows():
            track = self.tracks[row]
            if skip_existing and self._track_translated_count(track) > 0:
                self.table.item(row, 4).setText(self.tr_text("건너뜀 (이미 번역됨)", "Skipped (already translated)"))
                continue
            cues = deepcopy(track.lyrics)
            jobs.append((row, cues))
            self.table.item(row, 3).setText(
                self.tr_text("자동 분석 대기", "Auto (Stage 1)") if config.effective_auto_language
                else f"{config.source} → {config.target}"
            )
            self.table.item(row, 4).setText(self.tr_text("대기 중", "Queued"))

        if not jobs:
            self.status_label.setText(self.tr_text("번역할 곡이 없습니다.", "No tracks queued for translation."))
            return

        self._total_jobs = len(jobs)
        self._done_jobs = 0
        self.progress.setRange(0, self._total_jobs)
        self.progress.setValue(0)
        self.status_label.setText(self.tr_text(
            f"{self._total_jobs}곡 일괄 번역을 시작합니다…",
            f"Starting batch translation for {self._total_jobs} tracks…",
        ))
        self.worker = _BatchTranslationWorker(jobs, config, self.service, self.auth, self)
        self.worker.track_started.connect(self._on_track_started)
        self.worker.track_progress.connect(self._on_track_progress)
        self.worker.track_languages.connect(self._on_track_languages)
        self.worker.track_stage.connect(self._on_track_stage)
        self.worker.track_finished.connect(self._on_track_finished)
        self.worker.fatal_error.connect(self._on_fatal_error)
        self.worker.finished.connect(self._on_worker_done)
        self._set_busy(True)
        self.worker.start()

    def _cancel_batch(self) -> None:
        if self.worker is not None:
            self.worker.cancel.set()
            self.status_label.setText(self.tr_text(
                "중지 중… 현재 곡 요청이 끝나면 멈춥니다.",
                "Stopping… waiting for the current request to finish.",
            ))

    def _on_track_started(self, row: int) -> None:
        self.table.item(row, 4).setText(self.tr_text("번역 시작…", "Starting…"))

    def _on_track_stage(self, row: int, stage: str) -> None:
        if stage == "planning":
            self.table.item(row, 4).setText(self.tr_text("1단계: 전체 가사 분석 중…", "Stage 1: analyzing song…"))

    def _on_track_languages(self, row: int, source: str, target: str) -> None:
        self.table.item(row, 3).setText(f"{source} → {target}")

    def _on_track_progress(self, row: int, done: int, total: int) -> None:
        self.table.item(row, 4).setText(self.tr_text(
            f"번역 중 ({done}/{total}줄)",
            f"Translating ({done}/{total} lines)",
        ))

    def _on_track_finished(self, row: int, updated_cues, resolved_config, error_msg: str) -> None:
        self._done_jobs += 1
        self.progress.setValue(self._done_jobs)
        track = self.tracks[row]
        if resolved_config is not None:
            self.table.item(row, 3).setText(f"{resolved_config.source} → {resolved_config.target}")
        if updated_cues is not None:
            self.results[track.id] = updated_cues
            translated = sum(1 for cue in updated_cues if approved_translation(cue))
            if error_msg:
                self.table.item(row, 4).setText(self.tr_text(
                    f"일부 완료 ({translated}줄) · {error_msg}",
                    f"Partial ({translated} lines) · {error_msg}",
                ))
            else:
                self.table.item(row, 4).setText(self.tr_text(
                    f"완료 ({translated}줄 번역)",
                    f"Done ({translated} lines)",
                ))
                # Uncheck completed tracks so retrying only runs failed tracks.
                self.table.blockSignals(True)
                self.table.item(row, 0).setCheckState(Qt.CheckState.Unchecked)
                self.table.blockSignals(False)
        else:
            self.table.item(row, 4).setText(self.tr_text(
                f"실패: {error_msg}",
                f"Failed: {error_msg}",
            ))

    def _on_fatal_error(self, message: str) -> None:
        self.status_label.setText(self.tr_text(
            f"치명적 오류로 일괄 번역을 중단했습니다: {message}",
            f"Batch translation stopped due to fatal error: {message}",
        ))

    def _on_worker_done(self) -> None:
        cancelled = self.worker is not None and self.worker.cancel.is_set()
        if self.worker is not None:
            self.worker.deleteLater()
            self.worker = None
        self._set_busy(False)
        self._update_counts()
        ready = len(self.results)
        if cancelled:
            self.status_label.setText(self.tr_text(
                f"일괄 번역을 중지했습니다. 완료된 {ready}곡은 적용할 수 있습니다.",
                f"Batch translation stopped. {ready} completed track(s) can be applied.",
            ))
        elif not self.status_label.text().startswith(("치명적 오류", "Batch translation stopped")):
            self.status_label.setText(self.tr_text(
                f"일괄 번역 완료: {ready}곡 결과를 적용할 수 있습니다.",
                f"Batch translation finished: {ready} track(s) ready to apply.",
            ))

    def _apply_results(self) -> None:
        if not self.results:
            return
        applied = 0
        for track in self.tracks:
            updated = self.results.get(track.id)
            if updated is None:
                continue
            if self._on_apply is not None:
                self._on_apply(track.id, deepcopy(updated))
            else:
                track.lyrics = deepcopy(updated)
            self._applied_ids.add(track.id)
            applied += 1
        self.status_label.setText(self.tr_text(
            f"{applied}곡의 번역을 플레이리스트에 적용했습니다.",
            f"Applied translations to {applied} track(s).",
        ))
        self.accept()

    def reject(self) -> None:
        if self.worker is not None:
            answer = QMessageBox.question(
                self,
                self.windowTitle(),
                self.tr_text("진행 중인 일괄 번역을 취소하고 닫을까요?", "Cancel the running batch translation and close?"),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
            self.worker.cancel.set()
            self.worker.wait(5000)
            self.worker = None
        super().reject()
