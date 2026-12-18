"""Unified translation and review workspace with separate technical settings."""
from copy import deepcopy
from PySide6.QtCore import QSettings, QTimer, Qt, Signal
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QFrame, QGridLayout, QHBoxLayout,
    QLabel, QMenu, QProgressBar, QPushButton, QVBoxLayout, QSizePolicy)
from app.dialogs.help_dialog import install_help_shortcut
from app.dialogs.translation_service_dialog import TranslationServiceDialog
from app.dialogs.translation_advanced_dialog import TranslationAdvancedDialog
from app.dialogs.translation_review_panel import TranslationReviewPanel
from app.services.chatgpt_auth_service import ChatGPTAuthService
from app.services.local_llm_service import LocalLLMService
from app.services.lyrics_translation_service import LyricsTranslationService, TranslationError, CLOUD_LLM_PROVIDERS, LOCAL_LLM_PROVIDERS
from app.services.translation_credentials import TranslationCredentials
from app.services.translation_draft import TranslationDraft
from app.services.translation_workflow import TranslationWorkflow


class LyricsTranslationDialog(QDialog):
    style_requested = Signal()

    def __init__(self, cues, translator, parent=None, *, service=None, auth=None,
                 settings=None, local_llm_factory=None, draft_key="", style_callback=None):
        super().__init__(parent)
        self.translator, self.cues = translator, deepcopy(cues)
        self.selected_cues = deepcopy(cues)
        self.settings = settings if settings is not None else QSettings()
        self.credentials = TranslationCredentials(self.settings)
        self.auth = auth or ChatGPTAuthService(self.credentials, self.settings)
        self.service = service or LyricsTranslationService()
        self._closing = False
        self.setObjectName("lyricsTranslationDialog")
        self.setWindowTitle(self.tr_text("가사 번역 · 검토 및 편집", "Translate lyrics · Review and edit"))
        self.resize(1180, 780)
        self.setMinimumSize(800, 580)
        install_help_shortcut(self, ("lyrics_editor", "lyrics_translation"), translator=translator)
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(10)
        heading = QHBoxLayout()
        title = QLabel(self.tr_text("가사 번역", "Translate lyrics"))
        title.setObjectName("dialogTitle")
        heading.addWidget(title)
        heading.addStretch()
        self.workspace_hint = QLabel(self.tr_text(
            "언어 설정 → 번역 → 검토 및 적용",
            "Set languages → Translate → Review and apply",
        ))
        self.workspace_hint.setObjectName("mutedLabel")
        heading.addWidget(self.workspace_hint)
        root.addLayout(heading)
        self.translation_settings_card = QFrame(self)
        self.translation_settings_card.setObjectName("card")
        settings_layout = QVBoxLayout(self.translation_settings_card)
        settings_layout.setContentsMargins(14, 12, 14, 12)
        settings_layout.setSpacing(8)
        self.settings_section_title = QLabel(self.tr_text("1. 번역 설정", "1. Translation settings"))
        self.settings_section_title.setObjectName("panelTitle")
        settings_layout.addWidget(self.settings_section_title)
        controls = QGridLayout()
        controls.setHorizontalSpacing(10)
        controls.setVerticalSpacing(5)
        self.mode_combo = QComboBox()
        for ko, en, value in (("클라우드 LLM", "Cloud LLM", "cloud_llm"), ("로컬 LLM", "Local LLM", "local_llm"),
                              ("로컬 번역 모델", "Local translation model", "local")):
            self.mode_combo.addItem(self.tr_text(ko, en), value)
        self.target_combo = QComboBox()
        self.source_combo = QComboBox()
        for combo in (self.source_combo, self.target_combo):
            combo.setEditable(True)
            for code, ko, en in (("ko", "한국어", "Korean"), ("en", "영어", "English"),
                    ("ja", "일본어", "Japanese"), ("zh", "중국어", "Chinese"),
                    ("zh-Hant", "중국어 번체", "Traditional Chinese"),
                    ("fr", "프랑스어", "French"), ("de", "독일어", "German"),
                    ("es", "스페인어", "Spanish"), ("ru", "러시아어", "Russian"),
                    ("pt", "포르투갈어", "Portuguese"), ("it", "이탈리아어", "Italian")):
                combo.addItem(f"{self.tr_text(ko, en)} ({code})", code)
            combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
            combo.setToolTip(self.tr_text("목록에서 선택하거나 언어 코드를 직접 입력하세요. 예: en-GB, zh-Hant",
                "Choose a language or enter a code, e.g. en-GB, zh-Hant."))
        self.source_combo.insertItem(0, self.tr_text("자동 감지", "Detect automatically"), "auto")
        self.source_combo.setCurrentIndex(0)


        for column, (ko, en, widget) in (
            (0, ("원문 언어", "Original language", self.source_combo)),
            (2, ("번역 언어", "Translate into", self.target_combo)),
            (3, ("번역 방식", "Translation method", self.mode_combo)),
        ):
            label = QLabel(self.tr_text(ko, en))
            label.setBuddy(widget)
            widget.setAccessibleName(label.text())
            widget.setMinimumContentsLength(8)
            widget.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            controls.addWidget(label, 0, column)
            controls.addWidget(widget, 1, column)
            controls.setColumnStretch(column, 1)
        self.swap_languages_button = QPushButton("⇄")
        self.swap_languages_button.setObjectName("translationSwapLanguages")
        self.swap_languages_button.setAccessibleName(self.tr_text("원문과 번역 언어 교환", "Swap source and target languages"))
        self.swap_languages_button.setToolTip(self.tr_text(
            "원문 언어가 자동 감지일 때는 먼저 언어를 지정하세요.",
            "Choose a source language before swapping.",
        ))
        self.swap_languages_button.setFixedWidth(38)
        controls.addWidget(self.swap_languages_button, 1, 1)
        settings_layout.addLayout(controls)
        auto_lang_row = QHBoxLayout()
        auto_lang_row.setSpacing(10)
        self.auto_language_check = QCheckBox(self.tr_text(
            "1단계 분석에서 시작·도착 언어 자동 결정",
            "Auto-detect source & target languages in Stage 1",
        ))
        self.auto_language_check.setToolTip(self.tr_text(
            "번역 시작 전 1단계 전체 가사 분석에서 원문 언어를 판별하고, 선택한 도착 언어 후보 중 가장 적합한 언어를 자동으로 선택합니다.",
            "Detects the song's source language during Stage 1 analysis and automatically chooses the best target language from your selected candidates.",
        ))
        self.target_languages_button = QPushButton()
        self.target_languages_menu = QMenu(self)
        self._target_language_actions: list[tuple[str, QAction]] = []
        for code, ko, en in (
            ("ko", "한국어", "Korean"), ("en", "영어", "English"),
            ("ja", "일본어", "Japanese"), ("zh", "중국어", "Chinese"),
            ("zh-Hant", "중국어 번체", "Traditional Chinese"),
            ("fr", "프랑스어", "French"), ("de", "독일어", "German"),
            ("es", "스페인어", "Spanish"), ("ru", "러시아어", "Russian"),
            ("pt", "포르투갈어", "Portuguese"), ("it", "이탈리아어", "Italian"),
        ):
            action = QAction(f"{self.tr_text(ko, en)} ({code})", self.target_languages_menu)
            action.setCheckable(True)
            action.setData(code)
            action.toggled.connect(self._target_candidates_changed)
            self.target_languages_menu.addAction(action)
            self._target_language_actions.append((code, action))
        self.target_languages_button.setMenu(self.target_languages_menu)
        auto_lang_row.addWidget(self.auto_language_check)
        auto_lang_row.addWidget(self.target_languages_button)
        auto_lang_row.addStretch()
        settings_layout.addLayout(auto_lang_row)
        actions = QHBoxLayout()
        self.selection_summary = QLabel()
        self.selection_summary.setWordWrap(True)
        self.selection_summary.setTextFormat(Qt.TextFormat.PlainText)
        actions.addWidget(self.selection_summary, 1)
        self.setup_button = QPushButton(self.tr_text("서비스 및 모델 설정…", "Service and model settings…"))
        self.translate_button = QPushButton(self.tr_text("번역 시작", "Translate"))
        self.translate_button.setProperty("primary", True)
        self.cancel_request_button = QPushButton(self.tr_text("요청 취소", "Cancel request"))
        self.cancel_request_button.hide()
        actions.addWidget(self.setup_button)
        actions.addWidget(self.translate_button)
        actions.addWidget(self.cancel_request_button)
        settings_layout.addLayout(actions)
        self.readiness_label = QLabel()
        self.readiness_label.setWordWrap(True)
        self.readiness_label.setTextFormat(Qt.TextFormat.PlainText)
        self.readiness_label.setObjectName("mutedLabel")
        settings_layout.addWidget(self.readiness_label)
        self.privacy_note = QLabel()
        self.privacy_note.setWordWrap(True)
        self.privacy_note.setObjectName("mutedLabel")
        settings_layout.addWidget(self.privacy_note)
        self.progress = QProgressBar()
        self.progress.hide()
        settings_layout.addWidget(self.progress)
        self.status_label = QLabel()
        self.status_label.setWordWrap(True)
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.status_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.status_label.hide()
        settings_layout.addWidget(self.status_label)
        root.addWidget(self.translation_settings_card)
        self.draft = TranslationDraft(cues, self.settings, identity=draft_key, parent=self)
        self.service_dialog = TranslationServiceDialog(translator, self, service=self.service,
            auth=self.auth, settings=self.settings, local_llm_factory=local_llm_factory or LocalLLMService,
            source_combo=self.source_combo, target_combo=self.target_combo, mode_combo=self.mode_combo,
            auto_language_check=self.auto_language_check, target_languages_getter=self.selected_target_languages,
            target_languages_setter=self.set_selected_target_languages)
        self.review_panel = TranslationReviewPanel(cues, translator, self.draft, self)
        root.addWidget(self.review_panel, 1)
        self.review_panel.target_combo = self.target_combo
        self.workflow = TranslationWorkflow(self.service, self.auth, self.draft,
            self.service_dialog, self.review_panel, self)
        self.service_dialog.workflow = self.review_panel.workflow = self.workflow
        self.advanced_dialog = TranslationAdvancedDialog(self.service_dialog, self)
        self.setup_button.clicked.connect(lambda: self._show_window(self.service_dialog))
        self.translate_button.clicked.connect(lambda: self.workflow.translate())
        self.cancel_request_button.clicked.connect(self.workflow.cancel)
        self.swap_languages_button.clicked.connect(self._swap_languages)
        self.service_dialog.advanced_requested.connect(lambda: self._show_window(self.advanced_dialog))
        self.review_panel.retry_requested.connect(self.workflow.translate)
        self.review_panel.applied.connect(self._applied)
        self.review_panel.close_requested.connect(self.reject)
        self.review_panel.style_requested.connect(self.style_requested)
        if style_callback:
            self.style_requested.connect(lambda: style_callback(self))
        else:
            self.review_panel.style_button.setEnabled(False)
            self.review_panel.style_button.setToolTip(self.tr_text("캔버스의 가사 소스에서 번역문 스타일을 설정할 수 있습니다.",
                "Set translation typography on the canvas Lyrics source."))
        self.workflow.busy_changed.connect(self._busy_changed)
        self.workflow.status_changed.connect(self._status_changed)
        self.workflow.progress_changed.connect(self._progress)
        self.service_dialog.changed.connect(self._refresh_summary)
        self.source_combo.currentTextChanged.connect(self._refresh_summary)
        self.target_combo.currentTextChanged.connect(self._refresh_summary)
        self.auto_language_check.toggled.connect(self._auto_language_toggled)
        self.draft.changed.connect(lambda: self._draft_timer.start())
        self._draft_timer = QTimer(self)
        self._draft_timer.setSingleShot(True)
        self._draft_timer.setInterval(500)
        self._draft_timer.timeout.connect(self._autosave_draft)
        saved = str(self.settings.value("translation/provider", "chatgpt"))
        mode = "cloud_llm" if saved in CLOUD_LLM_PROVIDERS else "local_llm" if saved in LOCAL_LLM_PROVIDERS else "local"
        self.settings.setValue("translation/last_" + mode, saved)
        self.mode_combo.blockSignals(True)
        self.mode_combo.setCurrentIndex(self.mode_combo.findData(mode))
        self.mode_combo.blockSignals(False)
        self.service_dialog._mode_changed()
        self._update_target_languages_button()
        self._refresh_summary()
        self._readiness_timer = QTimer(self)
        self._readiness_timer.setInterval(30_000)
        self._readiness_timer.timeout.connect(self._refresh_summary)
        self._readiness_timer.start()
        self.review_panel._update_selection()
        if self.draft.restored:
            self._status_changed(self.tr_text("이전에 저장한 번역 초안을 복원했습니다. 아래 표에서 이어서 편집하세요.",
                                              "Saved draft restored. Continue editing in the table below."))
        # Keep existing integration accessors while the editor and settings own their controls.
        for name in ("provider_combo", "model_combo", "reasoning_combo", "key_edit", "endpoint_edit", "instructions_edit",
                     "remember_check", "local_models_button", "local_pair_note", "local_accuracy_warning"):
            setattr(self, name, getattr(self.service_dialog, name))
        for name in ("table", "apply_button", "selection_label", "review_summary"):
            setattr(self, name, getattr(self.review_panel, name))
        for name in ("_model_value", "_config", "_save_settings", "_install_local_pair", "_load_models"):
            setattr(self, name, getattr(self.service_dialog, name))
        for name in ("_apply", "_check_all"):
            setattr(self, name, getattr(self.review_panel, name))
        self._translate, self._start, self._cancel_request = self.workflow.translate, self.workflow.start, self.workflow.cancel
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)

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
                current_target = self._language_value(self.target_combo)
                default_pair = [current_target] if current_target and current_target != "auto" else []
                for fallback in ("ko", "en"):
                    if fallback not in default_pair and len(default_pair) < 2:
                        default_pair.append(fallback)
                self.set_selected_target_languages(default_pair)
        self._update_target_languages_button()
        self._refresh_summary()

    def _autosave_draft(self):
        try:
            self.draft.save()
        except TranslationError as error:
            self._status_changed(str(error))

    def tr_text(self, ko, en):
        return ko if self.translator.is_korean else en

    _language_value = staticmethod(TranslationServiceDialog._language_value)

    @property
    def worker(self):
        return self.workflow.worker

    @property
    def _incomplete_rows(self):
        return self.review_panel._incomplete_rows

    def _show_window(self, window):
        window.show()
        window.raise_()
        window.activateWindow()

    def _swap_languages(self):
        """Swap two explicitly chosen languages without overwriting auto-detect."""
        source = self.service_dialog._language_value(self.source_combo)
        target = self.service_dialog._language_value(self.target_combo)
        if source == "auto" or not source or not target or source == target:
            return
        from PySide6.QtCore import QSignalBlocker
        with QSignalBlocker(self.source_combo), QSignalBlocker(self.target_combo):
            self.service_dialog._set_language(self.source_combo, target)
            self.service_dialog._set_language(self.target_combo, source)
        # Notify the engine once after both combos agree; a local model's
        # available language pair must refresh together with the labels.
        self.service_dialog._pair_changed()
        self._refresh_summary()

    def _refresh_summary(self, *_args):
        s = self.service_dialog
        if not s._provider:
            return
        source_code = s._language_value(self.source_combo)
        target_code = s._language_value(self.target_combo)
        is_llm = s._provider in (CLOUD_LLM_PROVIDERS | LOCAL_LLM_PROVIDERS)
        self.auto_language_check.setEnabled(is_llm and self.worker is None)
        self.target_languages_button.setEnabled(is_llm and self.worker is None)
        auto_active = is_llm and (self.auto_language_check.isChecked() or len(self.selected_target_languages()) > 1)
        self.source_combo.setEnabled(self.worker is None and not auto_active)
        self.target_combo.setEnabled(self.worker is None and not auto_active)
        self.swap_languages_button.setEnabled(
            not auto_active and source_code not in ("", "auto") and bool(target_code)
            and source_code != target_code and self.worker is None
        )
        config = s._config()
        effort_suffix = ""
        if config.provider in (CLOUD_LLM_PROVIDERS | LOCAL_LLM_PROVIDERS) and config.reasoning_effort != "default":
            effort_suffix = self.tr_text(" · 추론: ", " · Reasoning: ") + s.reasoning_combo.currentText()
        self.selection_summary.setText(
            self.tr_text("사용 서비스: ", "Service: ")
            + s.provider_combo.currentText() + " · "
            + (s.model_combo.currentText() or self.tr_text("모델 선택 필요", "Choose a model"))
            + effort_suffix
        )
        try:
            if config.provider == "chatgpt" and not config.same_language:
                profile = self.auth.profile()
                if not profile:
                    raise TranslationError(self.tr_text("ChatGPT 로그인이 필요합니다. 서비스 설정을 열어 연결하세요.",
                                                       "Sign in to ChatGPT in service settings."))
                from dataclasses import replace
                config = replace(config, key="pending")
            config.validate()
            if config.same_language:
                message = self.tr_text("같은 언어입니다. 서비스 요청 없이 번역문을 비웁니다.",
                                       "Same languages: no service request; translations will be blank.")
            elif config.provider == "local_nmt":
                s.local_models.get(config.model)
                message = self.tr_text("모델 파일 확인됨 · 실행 가능 여부는 번역 시 확인합니다.",
                                       "Model files found · execution is checked when translating.")
            else:
                verified = s.verified_connection()
                if verified is None:
                    message = self.tr_text(
                        "연결 미확인 · 설정은 입력됐지만 서버와 모델은 아직 확인하지 않았습니다. 서비스 및 모델 설정에서 연결을 확인하세요.",
                        "Connection unverified · settings are entered, but the server and model have not been checked. Check in service and model settings.")
                elif not verified[0]:
                    message = self.tr_text(
                        "연결 실패 · 서버 주소, 로그인 또는 API 키를 확인한 뒤 다시 시도하세요.",
                        "Connection failed · check the server address, sign-in or API key, then retry.")
                elif not verified[1]:
                    message = (self.tr_text(
                        "모델 미설치 · 로컬 서버에는 사용할 모델이 없습니다. 모델 관리·설치에서 준비하세요.",
                        "No model installed · install a model from Manage and install models.")
                        if config.provider in LOCAL_LLM_PROVIDERS else self.tr_text(
                        "모델 목록 비어 있음 · 서버 연결은 확인됐지만 사용 가능한 모델이 조회되지 않았습니다. 서비스 권한을 확인하세요.",
                        "Empty model list · the server responded but did not list usable models. Check service permissions."))
                elif config.model not in verified[1]:
                    message = (self.tr_text(
                        "선택 모델 미설치 · 로컬 서버에서 선택한 모델을 찾지 못했습니다. 설치하거나 다른 모델을 선택하세요.",
                        "Selected model missing · install it on the local server or choose another model.")
                        if config.provider in LOCAL_LLM_PROVIDERS else self.tr_text(
                        "선택 모델 확인 필요 · 조회 목록에 없습니다. 모델 ID와 사용 권한을 확인하세요.",
                        "Selected model not listed · check its ID and your access permissions."))
                else:
                    message = self.tr_text(
                        "연결·모델 확인됨(5분 이내) · 실제 번역 시 서버 상태와 사용 한도는 달라질 수 있습니다.",
                        "Connection and model checked within 5 minutes · server status and limits may change before translation.")
        except TranslationError as error:
            verified = s.verified_connection() if config.provider in LOCAL_LLM_PROVIDERS else None
            if (config.provider in LOCAL_LLM_PROVIDERS and not config.same_language
                    and verified is not None and not verified[0]):
                message = self.tr_text(
                    "연결 실패 · 서버 주소, 로그인 또는 API 키를 확인한 뒤 다시 시도하세요.",
                    "Connection failed · check the server address, sign-in or API key, then retry.")
            elif (config.provider in LOCAL_LLM_PROVIDERS and not config.same_language
                    and not config.model and verified is not None and verified[0] and not verified[1]):
                message = self.tr_text(
                    "모델 미설치 · 로컬 서버에는 사용할 모델이 없습니다. 모델 관리·설치에서 준비하세요.",
                    "No model installed · install a model from Manage and install models.")
            elif (config.provider == "local_nmt" and not config.same_language
                    and not config.model and config.source not in ("", "auto")
                    and not s.local_models.for_pair(config.source, config.target)):
                message = self.tr_text(
                    f"모델 미설치 · {config.source} → {config.target} 언어 모델을 설치하세요.",
                    f"Model not installed · install a model for {config.source} → {config.target}.")
            else:
                message = self.tr_text("설정 확인 필요 · ", "Check settings · ") + str(error)
        self.readiness_label.setText(message)
        local = s._provider not in CLOUD_LLM_PROVIDERS
        self.privacy_note.setText(self.tr_text("이 컴퓨터에서 번역합니다.", "Translation runs on this computer.") if local else
            self.tr_text("2단계 LLM 번역은 선택한 행만 재번역하더라도 1단계 분석을 위해 곡의 전체 가사를 선택한 클라우드 서비스에 전송합니다.",
                         "Two-stage LLM translation sends the entire song to the selected cloud provider for analysis, even when retranslating selected rows."))
        if s._provider == "local_nmt":
            self.privacy_note.setText(self.tr_text("비LLM 번역은 이 컴퓨터에서 실행합니다. 가사·비유·문맥 번역이 부정확할 수 있으므로 결과를 꼭 검토하세요.",
                "Non-LLM translation runs locally. Review carefully: lyrics, metaphors and context may be inaccurate."))
        manager = getattr(s, "manager", None)
        managing = manager is not None and manager.isVisible()
        self.translate_button.setEnabled(bool(self.review_panel._editable_rows) and self.worker is None and not managing)
        if managing:
            self.readiness_label.setText(self.tr_text("모델 관리를 마친 뒤 창을 닫고 번역을 시작하세요.",
                                                    "Close model management before translating."))
        if not self.review_panel._editable_rows:
            self.readiness_label.setText(self.tr_text("번역할 가사가 없습니다. 원문 가사를 먼저 추가하세요.", "Add original lyrics before translating."))
        # Publish the final readiness message after all higher-priority UI
        # overrides; otherwise setup and editor can disagree while managing
        # models or when there are no editable lyrics.
        s.connection_hint.setText(self.readiness_label.text())

    def _status_changed(self, text):
        for window in (self, self.service_dialog):
            window.status_label.setText(text)
            window.status_label.setVisible(bool(text))
        # A finished model lookup or connection test updates the verification
        # cache without editing the controls. Refresh immediately instead of
        # waiting for the periodic readiness timer.
        self._refresh_summary()

    def _progress(self, value, total):
        for window in (self, self.service_dialog):
            window.progress.setRange(0, total)
            window.progress.setValue(value)
            window.progress.setFormat(self.tr_text(f"{value} / {total}줄 완료", f"{value} / {total} rows complete"))

    def _busy_changed(self, busy):
        for window in (self, self.service_dialog):
            window.progress.setVisible(busy)
            window.progress.setRange(0, 0)
        self.mode_combo.setEnabled(not busy)
        self.swap_languages_button.setEnabled(not busy and self.source_combo.currentData() != "auto")
        self.source_combo.setEnabled(not busy)
        self.target_combo.setEnabled(not busy)
        self.advanced_dialog.setEnabled(not busy)
        self.service_dialog.test_button.setEnabled(not busy)
        self.service_dialog.advanced_button.setEnabled(not busy)
        self.service_dialog.cancel_button.setVisible(busy)
        self.cancel_request_button.setVisible(busy)
        self.review_panel.retry_selected.setEnabled(not busy)
        self.review_panel.retry_failed.setEnabled(not busy)
        self.review_panel._update_retry_selection()
        self.translate_button.setEnabled(not busy and bool(self.review_panel._editable_rows))
        if not busy and self._closing:
            self.reject()

    def _applied(self):
        self._draft_timer.stop()
        self.selected_cues = deepcopy(self.review_panel.selected_cues)
        self.accept()

    def done(self, result):
        manager = getattr(self.service_dialog, "manager", None)
        if manager and manager.worker:
            self._closing = True
            manager.reject()
            QTimer.singleShot(50, lambda: self.done(result))
            return
        if self.worker:
            self._closing = True
            self.workflow.cancel()
            return
        self._draft_timer.stop()
        self.review_panel._commit_editor()
        self.review_panel.capture_draft()
        self._draft_timer.stop()
        try:
            self.draft.save()
        except TranslationError as error:
            self._closing = False
            self._status_changed(str(error))
            return
        self._readiness_timer.stop()
        try:
            self.service_dialog._save_settings()
        except TranslationError as error:
            self._closing = False
            self._status_changed(str(error))
            self._readiness_timer.start()
            return
        for window in (self.service_dialog, self.advanced_dialog):
            window.hide()
        if manager:
            manager.hide()
        super().done(result)
