"""Provider configuration and preparation, independent of lyric editing."""
from __future__ import annotations


from PySide6.QtCore import QSignalBlocker, QTimer, Qt, Signal
from PySide6.QtWidgets import QCheckBox, QComboBox, QDialog, QFormLayout, QFrame, QHBoxLayout, QFileDialog, QLabel, QLineEdit, QPlainTextEdit, QProgressBar, QPushButton, QScrollArea, QVBoxLayout, QWidget

from app.dialogs.help_dialog import install_help_shortcut
from app.services.cli_llm_service import cli_models_for_provider
from app.services.local_translation_service import LocalTranslationModels
from app.services.local_llm_service import LOCAL_LLM_PROVIDERS, CLOUD_LLM_PROVIDERS
from app.ui.design_system import COLORS
from app.services.lyrics_translation_service import (
    CLI_LLM_PROVIDERS, LLM_PROVIDERS, PROVIDERS, TranslationConfig, TranslationError, reasoning_effort_choices,
)
from app.services.translation_credentials import TranslationCredentials


class TranslationServiceDialog(QDialog):
    changed = Signal()
    advanced_requested = Signal()

    def __init__(self, translator, parent=None, *, service, auth, settings, local_llm_factory,
                 source_combo, target_combo, mode_combo,
                 auto_language_check=None, target_languages_getter=None, target_languages_setter=None):
        super().__init__(parent)
        install_help_shortcut(self, ("lyrics_editor", "lyrics_translation"), translator=translator)
        self.translator, self.service, self.auth = translator, service, auth
        self.settings, self.local_llm_factory = settings, local_llm_factory
        self.local_models = service.local_models or LocalTranslationModels()
        self.credentials = TranslationCredentials(settings)
        self.source_combo, self.target_combo, self.mode_combo = source_combo, target_combo, mode_combo
        self.auto_language_check = auto_language_check
        self._target_languages_getter = target_languages_getter
        self._target_languages_setter = target_languages_setter
        self._provider, self._changing_provider, self._installed_llms = "", False, {}
        self._local_llm_list_signature = None
        self._local_llm_pending_model = ""
        self._local_nmt_pending_model = ""
        # Reuse one local service across refreshes and the model manager, so
        # its successful Ollama capability probes survive repeated openings.
        self._cached_llm_service = None
        self._cached_llm_connection = None
        self._languages_restored = False
        self.connection = None
        self.workflow = None
        self.setObjectName("translationServiceDialog")
        self.setWindowTitle(self.tr_text("번역 서비스 및 모델 설정", "Translation service and models"))
        self.resize(640, 620)
        self.setMinimumSize(460, 360)
        root = QVBoxLayout(self)
        root.setContentsMargins(22, 20, 22, 20)
        title = QLabel(self.windowTitle())
        title.setObjectName("dialogTitle")
        root.addWidget(title)
        panel = QWidget()
        form = QFormLayout(panel)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        form.setVerticalSpacing(12)
        self.provider_combo = QComboBox()
        for key, name in PROVIDERS.items():
            if key in CLOUD_LLM_PROVIDERS:
                self.provider_combo.addItem(name, key)
        self.model_combo = QComboBox()
        self.model_combo.setEditable(True)
        self.model_combo.setMinimumContentsLength(14)
        self.model_combo.lineEdit().setPlaceholderText(self.tr_text("모델 ID 입력", "Enter model ID"))
        self.reasoning_combo = QComboBox()
        for slug, label in reasoning_effort_choices(korean=self.translator.is_korean):
            self.reasoning_combo.addItem(label, slug)
        self.reasoning_combo.setToolTip(self.tr_text(
            "모델의 추론(생각) 깊이를 설정합니다. 지원하지 않는 모델은 자동으로 기본 동작으로 폴백합니다.",
            "Controls the model's reasoning/thinking depth. Unsupported models fall back to default automatically.",
        ))
        self.key_edit = QLineEdit()
        self.key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.endpoint_edit = QLineEdit()
        self.instructions_edit = QPlainTextEdit()
        self.instructions_edit.setMaximumHeight(85)
        self.instructions_edit.setPlaceholderText(self.tr_text(
            "예: 존댓말 사용, 고유명사는 원문 유지", "e.g. Formal register; preserve original proper names"))
        self.remember_check = QCheckBox(self.tr_text("이 기기에 인증 정보 저장", "Remember credentials on this device"))
        self.remember_check.setToolTip(self.tr_text("Windows 계정으로 암호화하며 프로젝트에는 저장하지 않습니다.", "Encrypted for your Windows account; never stored in projects."))
        self.account_button = QPushButton(self.tr_text("OpenAI 계정 관리…", "Manage OpenAI account…"))
        self.local_models_button = QPushButton(self.tr_text("이 언어 모델 자동 설치", "Install model for these languages"))
        self.import_local_button = QPushButton(self.tr_text("모델 파일 직접 가져오기…", "Import a model file…"))
        self.llm_manager_button = QPushButton(self.tr_text(
            "모델 관리·설치…", "Manage and install models…"))
        self.local_pair_note = QLabel()
        self.local_pair_note.setWordWrap(True)
        self.local_pair_note.setTextFormat(Qt.TextFormat.PlainText)
        self.local_accuracy_warning = QLabel(self.tr_text(
            "로컬 번역 모델은 LLM AI 모델이 아닙니다. 가사·비유·문맥에서는 번역 정확도가 크게 떨어질 수 있으므로 가능하면 클라우드 LLM 또는 로컬 LLM 번역을 권장합니다.",
            "Local translation models are not LLM AI models. Accuracy can be much lower for lyrics, metaphors and context. Prefer a cloud LLM or local LLM when possible."))
        self.local_accuracy_warning.setWordWrap(True)
        self.local_accuracy_warning.setStyleSheet(f"color: {COLORS['warning']}; background: {COLORS['warning_surface']}; padding: 10px; border-radius: 6px;")
        self.models_button = QPushButton(self.tr_text("모델 불러오기", "Load models"))
        self.account_label = QLabel()
        self.account_label.setTextFormat(Qt.TextFormat.PlainText)
        self.account_label.setWordWrap(True)
        self.provider_note = QLabel()
        self.provider_note.setWordWrap(True)
        self.provider_note.setOpenExternalLinks(True)
        self._rows = {}
        for key, ko, en, widget in (
            ("provider", "서비스 / 실행 방식", "Provider / engine", self.provider_combo),
            ("model", "모델", "Model", self.model_combo),
            ("reasoning", "추론 레벨", "Reasoning effort", self.reasoning_combo),
            ("key", "API 키", "API key", self.key_edit),
        ):
            label = QLabel(self.tr_text(ko, en))
            label.setBuddy(widget)
            widget.setAccessibleName(label.text())
            form.addRow(label, widget)
            self._rows[key] = (label, widget)
        for widget in (self.account_label, self.account_button, self.models_button,
                       self.llm_manager_button, self.local_pair_note, self.local_models_button,
                       self.import_local_button, self.remember_check, self.local_accuracy_warning,
                       self.provider_note):
            form.addRow(widget)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(panel)
        root.addWidget(scroll, 1)
        self._settings_panel = panel
        # Keep the currently actionable readiness hint visible in the settings
        # window. The parent editor computes it once for both windows so that
        # connection state, missing models and required settings cannot diverge.
        self.connection_hint = QLabel()
        self.connection_hint.setObjectName("translationServiceConnectionHint")
        self.connection_hint.setWordWrap(True)
        self.connection_hint.setTextFormat(Qt.TextFormat.PlainText)
        root.addWidget(self.connection_hint)
        self.status_label = QLabel()
        self.status_label.setWordWrap(True)
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        root.addWidget(self.status_label)
        self.progress = QProgressBar()
        self.progress.hide()
        root.addWidget(self.progress)
        footer = QHBoxLayout()
        self.test_button = QPushButton(self.tr_text("연결 테스트", "Test connection"))
        self.advanced_button = QPushButton(self.tr_text("고급 설정…", "Advanced settings…"))
        self.cancel_button = QPushButton(self.tr_text("작업 취소", "Cancel operation"))
        self.cancel_button.hide()
        footer.addWidget(self.test_button)
        footer.addWidget(self.advanced_button)
        footer.addWidget(self.cancel_button)
        footer.addStretch()
        close = QPushButton(self.tr_text("완료", "Done"))
        close.clicked.connect(self.accept)
        footer.addWidget(close)
        root.addLayout(footer)
        self.provider_combo.currentIndexChanged.connect(self._provider_changed)
        self.mode_combo.currentIndexChanged.connect(self._mode_changed)
        self.source_combo.currentTextChanged.connect(self._pair_changed)
        self.target_combo.currentTextChanged.connect(self._pair_changed)
        self.models_button.clicked.connect(self._load_models)
        self.account_button.clicked.connect(self._open_account)
        self.local_models_button.clicked.connect(self._install_local_pair)
        self.import_local_button.clicked.connect(self._import_local_model)
        self.llm_manager_button.clicked.connect(self._open_llm_manager)
        self.test_button.clicked.connect(self._test_connection)
        self.advanced_button.clicked.connect(self.advanced_requested)
        self.cancel_button.clicked.connect(lambda: self.workflow.cancel())
        self.endpoint_edit.textChanged.connect(self._local_llm_connection_edited)
        self.key_edit.textChanged.connect(self._local_llm_connection_edited)
        for widget_signal in (self.model_combo.currentTextChanged, self.reasoning_combo.currentIndexChanged,
                              self.key_edit.textChanged, self.endpoint_edit.textChanged,
                              self.instructions_edit.textChanged):
            widget_signal.connect(self.changed)
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)

    @property
    def worker(self):
        return self.workflow.worker if self.workflow else None

    def _start(self, operation, work):
        if self.workflow:
            self.workflow.start(operation, work)

    def done(self, result):
        try:
            self._save_settings()
        except TranslationError as error:
            self.status_label.setText(str(error))
            return
        self.changed.emit()
        super().done(result)

    def tr_text(self, korean, english):
        return korean if self.translator.is_korean else english

    @staticmethod
    def _language_value(combo):
        index = combo.currentIndex()
        if index >= 0 and combo.currentText() == combo.itemText(index):
            return combo.itemData(index)
        return combo.currentText().strip()

    @staticmethod
    def _set_language(combo, value):
        index = combo.findData(value)
        if index >= 0:
            combo.setCurrentIndex(index)
        else:
            combo.setEditText(value)

    def _save_settings(self):
        if not self._provider:
            return
        base = "translation/config/" + self._provider + "/"
        if self._provider == "local_nmt":
            model = self._preferred_local_nmt_model()
        elif self._provider in LOCAL_LLM_PROVIDERS:
            # Persist intent even when the verified list is empty. Execution
            # still uses only the actual selected item from _model_value().
            model = self._preferred_local_llm_model()
        else:
            model = self._model_value()
        for name, value in (("model", model),
            ("reasoning_effort", self._reasoning_effort_value()),
            ("endpoint", self.endpoint_edit.text()),
            ("instructions", self.instructions_edit.toPlainText())):
            if name != "model" or self._provider not in LOCAL_LLM_PROVIDERS or value:
                self.settings.setValue(base + name, value)
        if self._languages_restored:
            for name, combo in (("source", self.source_combo), ("target", self.target_combo)):
                self.settings.setValue("translation/languages/" + name, self._language_value(combo))
            if self.auto_language_check is not None:
                self.settings.setValue("translation/languages/auto_language", self.auto_language_check.isChecked())
            if self._target_languages_getter is not None:
                self.settings.setValue(
                    "translation/languages/target_candidates",
                    ",".join(self._target_languages_getter()),
                )
        if self._provider not in ({"chatgpt", "local_nmt"} | CLI_LLM_PROVIDERS):
            self.credentials.save(self._provider, {"key": self.key_edit.text()},
                remember=self.remember_check.isChecked())
        self.settings.sync()
        if self.settings.status() != self.settings.Status.NoError:
            raise TranslationError("번역 설정을 저장할 수 없습니다. 설정 폴더 권한을 확인하세요. / Cannot save translation settings; check folder permissions.")

    def _provider_changed(self, *_args):
        provider = self.provider_combo.currentData()
        if not provider or self._provider == provider:
            return
        if self._provider:
            try:
                self._save_settings()
            except TranslationError as error:
                # Keep the selector and active provider together if persistence
                # fails. Do not load a second provider over unsaved editor values.
                with QSignalBlocker(self.provider_combo):
                    self.provider_combo.setCurrentIndex(
                        self.provider_combo.findData(self._provider))
                self.status_label.setText(str(error))
                return
        # A connection error for the previous provider must not look like
        # a failure of the newly selected service.
        self.status_label.clear()
        self._provider = provider
        self._changing_provider = True
        self.settings.setValue("translation/provider", provider)
        base = "translation/config/" + provider + "/"
        self.model_combo.setEditable(provider in CLOUD_LLM_PROVIDERS)
        self.model_combo.clear()
        if provider in CLOUD_LLM_PROVIDERS:
            self.model_combo.lineEdit().setReadOnly(True)
            self.model_combo.lineEdit().setPlaceholderText(self.tr_text("모델 목록에서 선택 · 직접 입력은 고급 설정", "Choose a model · manual ID in Advanced settings"))
            saved_model = str(self.settings.value(base + "model", "")).strip()
            if provider in CLI_LLM_PROVIDERS:
                for slug, label in cli_models_for_provider(provider, korean=self.translator.is_korean):
                    self.model_combo.addItem(label, slug)
                index = self.model_combo.findData(saved_model)
                if index >= 0:
                    self.model_combo.setCurrentIndex(index)
                elif saved_model:
                    self.model_combo.setEditText(saved_model)
                else:
                    self.model_combo.setCurrentIndex(0)
            else:
                self.model_combo.setEditText(saved_model)
        defaults = {"ollama": "http://localhost:11434/v1", "lmstudio": "http://localhost:1234/v1"}
        saved_effort = str(self.settings.value(base + "reasoning_effort", "default")).strip() or "default"
        effort_index = self.reasoning_combo.findData(saved_effort)
        self.reasoning_combo.setCurrentIndex(effort_index if effort_index >= 0 else 0)
        self.endpoint_edit.setText(str(self.settings.value(base + "endpoint", defaults.get(provider, ""))))
        self.instructions_edit.setPlainText(str(self.settings.value(base + "instructions", "")))
        if not self._languages_restored:
            # Migrate the active provider once; later switches retain the common pair.
            self._set_language(self.target_combo, str(self.settings.value("translation/languages/target",
                self.settings.value(base + "target", "ko"))))
            self._set_language(self.source_combo, str(self.settings.value("translation/languages/source",
                self.settings.value(base + "source", "en" if provider == "local_nmt" else "auto"))))
            if self.auto_language_check is not None:
                raw_auto = self.settings.value("translation/languages/auto_language", False)
                is_auto = raw_auto is True or str(raw_auto).strip().lower() in {"true", "1", "yes"}
                self.auto_language_check.blockSignals(True)
                self.auto_language_check.setChecked(is_auto)
                self.auto_language_check.blockSignals(False)
            if self._target_languages_setter is not None:
                raw_candidates = str(self.settings.value("translation/languages/target_candidates", "")).strip()
                if raw_candidates:
                    self._target_languages_setter([c.strip() for c in raw_candidates.split(",") if c.strip()])
            self._languages_restored = True
        credentials = self.credentials.load(provider)
        self.key_edit.setText(credentials.get("key", ""))
        self.remember_check.setChecked(bool(self.settings.value("translation/secrets/" + provider, "")))
        for key, visible in {
            "model": True,
            "reasoning": provider in LLM_PROVIDERS,
            "provider": provider != "local_nmt",
            "key": provider not in ({"chatgpt", "local_nmt", "ollama"} | CLI_LLM_PROVIDERS),
        }.items():
            for widget in self._rows[key]:
                widget.setVisible(visible)
        for widget in (self.account_button, self.account_label):
            widget.setVisible(provider == "chatgpt")
        # The footer verification action already performs model discovery for
        # ChatGPT/local LLMs and connection checks for the other services.
        # Keep the legacy widget wired but hide the duplicate visible action.
        self.models_button.hide()
        self.test_button.setToolTip(self.tr_text(
            "CLI 실행 여부를 확인하고 저장된 모델 목록과 기본 선택지를 다시 불러옵니다. 모델 사용 권한은 번역 시 확인됩니다.",
            "Check the CLI and reload cached models and presets. Model access is checked during translation."
        ) if provider in {"codex_cli", "claude_cli"} else "")
        if provider in LOCAL_LLM_PROVIDERS:
            self.test_button.setText(self.tr_text("설치 모델 새로고침", "Refresh installed models"))
        elif provider == "chatgpt":
            self.test_button.setText(self.tr_text("모델 목록 확인", "Check model list"))
        elif provider in CLI_LLM_PROVIDERS:
            self.test_button.setText(self.tr_text("CLI 연결 확인", "Check CLI"))
        elif provider == "local_nmt":
            self.test_button.setText(self.tr_text("언어 모델 확인", "Check language model"))
        else:
            self.test_button.setText(self.tr_text("연결 확인", "Check connection"))
        self.llm_manager_button.setVisible(provider in LOCAL_LLM_PROVIDERS)
        for widget in (self.local_models_button, self.import_local_button, self.local_pair_note, self.local_accuracy_warning):
            widget.setVisible(provider == "local_nmt")
        self.remember_check.setVisible(provider not in ({"chatgpt", "local_nmt", "ollama"} | CLI_LLM_PROVIDERS))
        self.source_combo.setEnabled(True)
        self.target_combo.setEnabled(True)
        notes = {
            "chatgpt": self.tr_text("계정 관리에서 로그인하면 앱 종료 후에도 연결을 유지합니다. 계정·구독 한도를 따릅니다.", "Manage sign-in separately; your session is kept after restart. Account and plan limits apply."),
            "codex_cli": self.tr_text("설치된 OpenAI Codex CLI(codex)를 사용해 번역합니다. 터미널에서 먼저 로그인(codex login)되어 있어야 하며, 별도 API 키는 필요 없습니다.", "Uses the installed OpenAI Codex CLI (codex). Sign in first in your terminal (codex login); no API key is needed here."),
            "claude": self.tr_text("Claude 구독 로그인 대신 Console API 키를 사용합니다.", "Uses a Console API key, separate from a Claude subscription."),
            "claude_cli": self.tr_text("설치된 Claude Code CLI(claude)를 사용해 번역합니다. 터미널에서 먼저 로그인(claude auth login)되어 있어야 하며, 별도 API 키는 필요 없습니다.", "Uses the installed Claude Code CLI (claude). Sign in first in your terminal (claude auth login); no API key is needed here."),
            "antigravity_cli": self.tr_text("설치된 Antigravity CLI(agy)를 사용해 번역합니다. 터미널에서 먼저 로그인(agy)되어 있어야 하며, 별도 API 키는 필요 없습니다.", "Uses the installed Antigravity CLI (agy). Sign in first in your terminal (agy); no API key is needed here."),
            "local_nmt": self.tr_text("별도 프로그램을 설치할 필요가 없습니다. 실행 구성요소는 앱에 포함되어 있으며 선택한 언어 모델만 자동으로 내려받아 설치합니다.", "No separate program is required. The runtime is included; install only the model for your selected languages."),
            "ollama": self.tr_text("모델이 없다면 ‘모델 관리·설치…’에서 준비하세요.", "No model yet? Use Manage and install models."),
            "lmstudio": self.tr_text("LM Studio에서 서버를 시작하고 모델을 선택하세요.", "Start the LM Studio server and select a model."),
        }
        self.provider_note.setText(notes.get(provider, self.tr_text("서비스의 사용량·지원 언어 조건을 따릅니다.", "Provider usage limits and supported languages apply.")))
        self._changing_provider = False
        if provider == "local_nmt":
            self._refresh_local_models(str(self.settings.value(base + "model", "")))
        elif provider in LOCAL_LLM_PROVIDERS:
            signature = self.connection_signature()
            cached = self._installed_llms.get(provider)
            models = cached[1] if cached and cached[0] == signature else []
            self._populate_llm_models(models, str(self.settings.value(base + "model", "")))
            QTimer.singleShot(0, lambda expected=provider: self._load_models() if self._provider == expected and self.worker is None else None)
        self._refresh_account()
        self.changed.emit()

    def _mode_changed(self, *_args):
        old = self._provider
        old_mode = ("cloud_llm" if old in CLOUD_LLM_PROVIDERS else
                    "local_llm" if old in LOCAL_LLM_PROVIDERS else "local")
        try:
            self._save_settings()
        except TranslationError as error:
            # The method combo lives in the parent dialog. Roll it back without
            # emitting a second mode change, and preserve the provider controls.
            if old:
                with QSignalBlocker(self.mode_combo):
                    self.mode_combo.setCurrentIndex(self.mode_combo.findData(old_mode))
            self.status_label.setText(str(error))
            return
        if old:
            self.settings.setValue("translation/last_" + old_mode, old)
        self._provider = ""
        self.provider_combo.blockSignals(True)
        self.provider_combo.clear()
        mode = self.mode_combo.currentData()
        providers = CLOUD_LLM_PROVIDERS if mode == "cloud_llm" else LOCAL_LLM_PROVIDERS if mode == "local_llm" else {"local_nmt"}
        for key, name in PROVIDERS.items():
            if key in providers:
                self.provider_combo.addItem(name, key)
        previous = str(self.settings.value("translation/last_" + mode, ""))
        index = self.provider_combo.findData(previous)
        self.provider_combo.setCurrentIndex(max(0, index))
        self.provider_combo.blockSignals(False)
        self._provider_changed()

    def _preferred_local_nmt_model(self):
        # The preference is not an executable model ID while it is absent.
        return self._model_value() or self._local_nmt_pending_model

    def _refresh_local_models(self, selected=""):
        self._local_nmt_pending_model = selected
        self.model_combo.blockSignals(True)
        self.model_combo.clear()
        source, target = self._language_value(self.source_combo), self._language_value(self.target_combo)
        matching = self.local_models.for_pair(source, target)
        for model in matching:
            self.model_combo.addItem(model.name, model.id)
        index = self.model_combo.findData(selected)
        missing_previous = bool(selected) and index < 0 and bool(matching)
        # A deleted or incompatible saved model must not silently become the
        # first installed one. With no saved preference, keep the normal
        # first-available default for a new local translation setup.
        self.model_combo.setCurrentIndex(index if selected else (0 if matching else -1))
        self._local_nmt_pending_model = self._model_value() or selected
        if not matching:
            self.model_combo.setPlaceholderText(self.tr_text(
                "이 언어 방향의 모델이 없습니다", "No model for these languages"))
        elif missing_previous:
            self.model_combo.setPlaceholderText(self.tr_text(
                "이전에 선택한 모델 없음 · 다른 모델 선택", "Previous model missing · choose another"))
        self.model_combo.blockSignals(False)
        same = source.casefold() == target.casefold()
        self.local_models_button.setEnabled(not matching and not same and source != "auto")
        if same:
            message = self.tr_text("같은 언어입니다. 모델 설치 없이 번역문을 빈칸으로 처리합니다.", "Identical languages: no model needed; translations stay blank.")
        elif source == "auto":
            message = self.tr_text("로컬 번역 모델은 원문 언어를 직접 선택해야 합니다.", "Choose a source language for local translation.")
        elif missing_previous:
            message = self.tr_text(
                f"전에 선택한 {source} → {target} 모델이 없습니다. 설치된 다른 모델을 직접 선택하세요.",
                f"The previously selected {source} → {target} model is missing. Choose another installed model explicitly.")
        elif matching:
            message = self.tr_text(f"{source} → {target} 모델 파일 확인됨 · 실행은 번역 시 확인합니다.",
                                   f"{source} → {target} model files found · execution checked when translating.")
        else:
            message = self.tr_text(f"{source} → {target} 모델 설치가 필요합니다. 아래 버튼으로 자동 설치하세요.", f"Install a {source} → {target} model using the button below.")
        self.local_pair_note.setText(message)

    def _pair_changed(self, *_args):
        if self._provider == "local_nmt" and not self._changing_provider:
            self._refresh_local_models(self._preferred_local_nmt_model())

    def connection_signature(self):
        import hashlib
        config = self._config()
        # Never keep an additional plaintext credential in connection metadata.
        key = self.credentials.load("chatgpt").get("access_token", "") if config.provider == "chatgpt" else config.key
        return (config.provider, config.endpoint, hashlib.sha256(key.encode()).hexdigest())

    def record_connection(self, connected, models=(), *, signature=None, checked_at=None):
        from time import monotonic
        self.connection = (self.connection_signature() if signature is None else signature,
                           connected, frozenset(models),
                           monotonic() if checked_at is None else checked_at)

    def verified_connection(self):
        from time import monotonic
        if self.connection and self.connection[0] == self.connection_signature() and monotonic() - self.connection[3] < 300:
            return self.connection[1:3]
        return None

    def _install_local_pair(self):
        if self._provider == "local_nmt":
            source, target = self._language_value(self.source_combo), self._language_value(self.target_combo)
            self._start("install_local", lambda cancel, progress: self.local_models.download_pair(source, target, cancel, progress))

    def _import_local_model(self):
        filename, _ = QFileDialog.getOpenFileName(self, self.tr_text("모델 파일 가져오기", "Import model file"), "", "Argos models (*.argosmodel)")
        if filename:
            self._start("import_local", lambda cancel, progress: self.local_models.install(filename, cancel, progress))

    def _llm_service(self):
        connection = (self._provider, self.endpoint_edit.text().strip(), self.key_edit.text().strip())
        if self._cached_llm_service is None or self._cached_llm_connection != connection:
            self._cached_llm_service = self.local_llm_factory(*connection)
            self._cached_llm_connection = connection
        return self._cached_llm_service

    def _preferred_local_llm_model(self):
        return (self._model_value() or self._local_llm_pending_model
                or str(self.settings.value("translation/config/" + self._provider + "/model", "")))

    def _local_llm_connection_edited(self, *_args):
        if self._changing_provider or self._provider not in LOCAL_LLM_PROVIDERS:
            return
        signature = self.connection_signature()
        if self._local_llm_list_signature == signature:
            return
        self.invalidate_local_llm_models()
        self.status_label.setText(self.tr_text(
            "연결 설정이 변경되었습니다. 설치 모델을 다시 확인하세요.",
            "Connection settings changed. Refresh installed models."))

    def invalidate_local_llm_models(self, *, failed=False):
        """Discard unverified choices while retaining the intended model ID."""
        if self._provider not in LOCAL_LLM_PROVIDERS:
            return
        preferred = self._preferred_local_llm_model()
        self._installed_llms.pop(self._provider, None)
        self.connection = None
        self._populate_llm_models([], preferred)
        if failed:
            self.record_connection(False)

    def _remember_local_llm_models(self, models):
        # At most one list per provider, tied to the endpoint and credential
        # fingerprint. Never retain a plaintext credential in this cache.
        self._installed_llms[self._provider] = (self.connection_signature(), models)

    def _populate_llm_models(self, models, selected=""):
        self._local_llm_list_signature = self.connection_signature()
        self._local_llm_pending_model = selected
        self.model_combo.clear()
        for model in models:
            self.model_combo.addItem(model["id"], model["id"])
        index = self.model_combo.findData(selected)
        # A previously configured model may have been deleted externally.
        # Do not silently substitute a different model on the next translation.
        self.model_combo.setCurrentIndex(index if selected else (0 if models else -1))
        self.model_combo.setPlaceholderText(self.tr_text("관리자에서 모델을 설치하세요", "Install a model in the manager"))

    def _load_models(self):
        if self.worker:
            return
        if self._provider in LOCAL_LLM_PROVIDERS:
            try:
                service = self._llm_service()
            except TranslationError as error:
                self.invalidate_local_llm_models(failed=True)
                self.status_label.setText(str(error))
                self.changed.emit()
                return
            self._start("local_llm_models", lambda cancel, _progress: service.discover(cancel))
        elif self._provider == "chatgpt":
            self._start("models", lambda cancel, _progress: self.auth.models(cancel))
        elif self._provider in CLOUD_LLM_PROVIDERS:
            self._test_connection()

    def _open_llm_manager(self):
        if self.worker:
            return
        from app.dialogs.local_llm_manager_dialog import LocalLLMManagerDialog
        try:
            service = self._llm_service()
        except TranslationError as error:
            self.status_label.setText(str(error))
            return
        if getattr(self, "manager", None) is not None and self.manager.isVisible():
            self.manager.raise_()
            self.manager.activateWindow()
            return
        previous = getattr(self, "manager", None)
        if previous:
            previous.deleteLater()
        self.manager = LocalLLMManagerDialog(self.translator, self.parentWidget(), service=service,
                                             preferred_model=self._preferred_local_llm_model())
        dialog = self.manager
        provider = self._provider
        signature = self.connection_signature()
        def finished(_result):
            # The manager can outlive changes to provider, endpoint, or API key.
            # Never import its previous server's results into a new connection.
            current = self._provider == provider and signature == self.connection_signature()
            if current:
                if dialog._discovered and dialog.models_verified_at is not None:
                    self._remember_local_llm_models(dialog.models)
                    self._populate_llm_models(dialog.models, dialog.selected_model or self._preferred_local_llm_model())
                    # Retain the actual probe time, not the time this dialog
                    # happened to close. A five-minute-old result stays stale.
                    self.record_connection(True, [model["id"] for model in dialog.models],
                                           signature=signature, checked_at=dialog.models_verified_at)
                else:
                    # A failed/cancelled manager refresh also invalidates the
                    # parent model choices, not just its connection badge.
                    self.invalidate_local_llm_models()
                try:
                    self._save_settings()
                except TranslationError as error:
                    self.status_label.setText(str(error))
            self.changed.emit()
        self.manager.finished.connect(finished)
        self.manager.busy_changed.connect(self.changed)
        self.manager.show()
        self.changed.emit()

    def _open_account(self):
        from app.dialogs.openai_account_dialog import OpenAIAccountDialog
        dialog = OpenAIAccountDialog(self.translator, self, auth=self.auth)
        dialog.exec()
        self._refresh_account()
        dialog.deleteLater()

    def _refresh_account(self):
        try:
            profile = self.auth.profile()
        except TranslationError as error:
            profile = self.credentials.load("chatgpt")
            self.status_label.setText(str(error))
        self.account_label.setText(profile.get("email") or self.tr_text("연결된 ChatGPT 계정 없음", "No ChatGPT account connected"))
        self.models_button.setEnabled(bool(profile) if self._provider == "chatgpt" else True)

    def _model_value(self):
        if self._provider == "local_nmt" or self._provider in LOCAL_LLM_PROVIDERS:
            return self.model_combo.currentData() or ""
        index = self.model_combo.currentIndex()
        if index >= 0 and self.model_combo.currentText() == self.model_combo.itemText(index):
            return self.model_combo.itemData(index) or self.model_combo.currentText()
        return self.model_combo.currentText()

    def _reasoning_effort_value(self):
        return str(self.reasoning_combo.currentData() or "default")

    def _config(self):
        is_llm = self._provider in LLM_PROVIDERS
        auto_lang = bool(is_llm and self.auto_language_check is not None and self.auto_language_check.isChecked())
        candidates = tuple(self._target_languages_getter()) if (is_llm and self._target_languages_getter is not None) else ()
        use_candidates = candidates if (auto_lang or len(candidates) > 1) else ()
        target_val = self._language_value(self.target_combo)
        if auto_lang and not target_val:
            target_val = use_candidates[0] if use_candidates else "auto"
        source_val = "auto" if auto_lang else self._language_value(self.source_combo)
        return TranslationConfig(self._provider, target=target_val,
            source=source_val,
            model=self._model_value().strip(),
            key=self.key_edit.text().strip(), endpoint=self.endpoint_edit.text().strip(),
            instructions=self.instructions_edit.toPlainText().strip(),
            reasoning_effort=self._reasoning_effort_value(),
            target_languages=use_candidates,
            auto_language=auto_lang)

    def _test_connection(self):
        from app.services.translation_connection import available_models
        config = self._config()
        if config.provider in LOCAL_LLM_PROVIDERS or config.provider == "chatgpt":
            self._load_models()
        elif config.provider == "local_nmt":
            self._refresh_local_models(self._preferred_local_nmt_model())
            self.status_label.setText(self.local_pair_note.text())
        else:
            self._start("connection", lambda cancel, _progress: available_models(
                self.service.request, config, cancel, korean=self.translator.is_korean))

