"""One cancellable workspace job shared by the translation windows."""
from copy import deepcopy
from dataclasses import replace

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QMessageBox

from app.services.lyrics_translation_service import TranslationError
from app.services.translation_worker import TranslationWorker


class TranslationWorkflow(QObject):
    busy_changed = Signal(bool)
    completed = Signal()
    status_changed = Signal(str)
    progress_changed = Signal(int, int)

    def __init__(self, service, auth, draft, services, review, parent=None):
        super().__init__(parent)
        self.service, self.auth, self.draft = service, auth, draft
        self.services, self.review = services, review
        self.worker, self.operation = None, ""
        self._rows, self._snapshot = [], None
        self._received, self._failed_rows, self.diagnostics = {}, {}, []
        self._current_config = None
        self._resolved_languages = None
        # Bind model/connection probes to the settings that launched them.
        # The signature hashes credentials rather than retaining plaintext keys.
        self._connection_request = None
        self.status = ""

    def tr_text(self, ko, en):
        return self.services.tr_text(ko, en)

    def set_status(self, message):
        self.status = message
        self.status_changed.emit(message)

    def translate(self, rows=None):
        if self.worker:
            return
        manager = getattr(self.services, "manager", None)
        if manager is not None and manager.isVisible():
            manager.raise_()
            self.set_status(self.tr_text("모델 관리를 마친 뒤 창을 닫고 번역을 시작하세요.",
                                        "Close model management before translating."))
            return
        review = self.review
        review._commit_editor()
        review.capture_draft()
        config = self.services._config()
        selected = sorted(set(rows) & review._editable_rows) if rows is not None else sorted(review._editable_rows)
        if not selected:
            self.set_status(self.tr_text("재번역할 행을 먼저 선택하세요.", "Select rows to retranslate first."))
            return
        try:
            self.service.prepare(self.draft.cues, selected_rows=selected if rows is not None else None)
            if config.provider == "local_nmt" and not config.same_language and not config.model:
                raise TranslationError(self.services.local_pair_note.text())
            if config.provider == "chatgpt" and not config.same_language and not self.auth.profile():
                raise TranslationError(self.tr_text("서비스 설정에서 ChatGPT에 로그인하세요.", "Sign in to ChatGPT in service settings."))
            check = replace(config, key="pending") if config.provider == "chatgpt" else config
            check.validate()
            self.services._save_settings()
        except TranslationError as error:
            self.set_status(str(error))
            self.services.show()
            self.services.raise_()
            return
        if self.draft.has_result:
            message = self.tr_text(
                f"{len(selected)}개 행의 번역 초안을 바꿉니다. 직접 수정한 내용도 교체됩니다. 계속할까요?",
                f"Replace the draft for {len(selected)} rows, including manual edits. Continue?")
            if QMessageBox.question(self.parent(), self.tr_text("가사 재번역", "Retranslate lyrics"), message,
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                    QMessageBox.StandardButton.Cancel) != QMessageBox.StandardButton.Yes:
                return
        self._rows = selected
        self._current_config = self.draft.safe_config(config)
        # Use completed, edited or saved rows outside the current selection as
        # history, but never mix translation directions or failed model output.
        previous_translations = {
            i: row.text for i, row in enumerate(self.draft.rows)
            if i not in selected and row.text.strip()
            and row.status not in {"failed", "incomplete", "unneeded", "ready"}
            and (row.config is None or row.config.target == config.target)
        }
        # Keep global cue IDs and surrounding context for selective retranslations.
        def work(cancel, progress):
            connected = replace(config, key=self.auth.access_token(cancel)) if config.provider == "chatgpt" and not config.same_language else config
            return (config, self.service.translate(self.draft.cues, connected, cancel, progress,
                activity=self.worker.activity.emit, **({"selected_rows": selected} if rows is not None else {}),
                **({"existing_translations": previous_translations} if previous_translations else {})))
        self.start("translate", work)

    def start(self, operation, work):
        if self.worker:
            return
        self.review._commit_editor()
        self.review.capture_draft()
        self.operation = operation
        self._connection_request = (
            (self.services._provider, self.services.connection_signature())
            if operation in {"models", "connection", "local_llm_models"} else None
        )
        self._snapshot = deepcopy(self.draft.rows) if operation == "translate" else None
        if operation == "translate" and not self._rows:
            self._rows = sorted(self.review._editable_rows)
        if operation == "translate":
            self._received, self._failed_rows, self.diagnostics = {}, {}, []
            self._resolved_languages = None
            self.review.set_diagnostics([])
            self.review._incomplete_rows.difference_update(self._rows)
            for row in self._rows:
                self.review.table.item(row, 4).setToolTip("")
        self._previous_result = self.draft.has_result
        self.worker = TranslationWorker(work, self)
        self.worker.finished.connect(self._finished)
        # Route signals through guarded slots: queued progress/activity from a
        # cancelled or previous worker must never update the current editor.
        self.worker.progress.connect(self._progress)
        self.worker.activity.connect(self._activity)
        self.review._set_review_busy(True)
        self.review.apply_button.setEnabled(False)
        self.services._settings_panel.setEnabled(False)
        self.busy_changed.emit(True)
        messages = {
            "translate": ("번역 중… 아래 표에 완료된 결과가 실시간으로 표시됩니다.", "Translating… completed results appear in the table below."),
            "models": ("사용 가능한 모델을 불러오는 중…", "Loading available models…"),
            "connection": ("인증 정보와 연결을 확인하는 중…", "Checking credentials and connection…"),
            "local_llm_models": ("설치된 로컬 LLM을 조회하는 중…", "Checking installed local LLMs…"),
            "install_local": ("선택한 언어 모델을 내려받아 설치하는 중…", "Downloading and installing the language model…"),
            "import_local": ("모델 파일을 확인하고 설치하는 중…", "Checking and installing the model file…"),
        }
        self.set_status(self.tr_text(*messages.get(operation, ("처리 중…", "Working…"))))
        self.worker.start()

    def cancel(self):
        if self.worker:
            self.worker.cancel.set()
            self.set_status(self.tr_text("취소 중… 현재 요청이 끝나면 중단합니다.",
                                        "Cancelling… waiting for the current request to finish."))

    def _progress(self, value, total):
        worker = self.worker
        sender = self.sender()
        if worker is None or worker.cancel.is_set() or (sender is not None and sender is not worker):
            return
        self.progress_changed.emit(value, total)

    def _activity(self, event):
        worker = self.worker
        sender = self.sender()
        if (worker is None or worker.cancel.is_set()
                or (sender is not None and sender is not worker)
                or self.operation != "translate" or not isinstance(event, dict)):
            return
        stage = event.get("stage")
        if stage == "complete":
            self._received[event["row"]] = (event["text"], tuple(event.get("missing_lines", ())))
        elif stage == "failure":
            for row in event.get("rows", ()):
                self._failed_rows[row] = event.get("reason", "")
        elif stage == "language_resolved":
            src = str(event.get("source") or "")
            tgt = str(event.get("target") or "")
            if src and tgt:
                self._resolved_languages = (src, tgt)
                if self._current_config is not None:
                    self._current_config = replace(
                        self._current_config, source=src, target=tgt,
                        auto_language=False, target_languages=(),
                    )
                self.set_status(self.tr_text(
                    f"1단계 분석 완료 · 언어 자동 결정: {src} → {tgt}. 번역을 진행 중…",
                    f"Stage 1 complete · Languages resolved: {src} → {tgt}. Translating…",
                ))
        elif stage == "diagnostic":
            if len(self.diagnostics) < 100:
                # Raw model output is intentionally temporary and not persisted in drafts.
                self.diagnostics.append(event)
                self.review.set_diagnostics(self.diagnostics)
        if stage in {"planning", "planning_complete", "planning_fallback", "retry",
                     "quality_retry", "format_retry", "working", "complete"}:
            self.review._activity(event)

    def _finished(self):
        # Ignore a late completion from an already-disposed worker.
        if self.worker is None or (self.sender() is not None and self.sender() is not self.worker):
            return
        worker, self.worker = self.worker, None
        review, services = self.review, self.services
        requested_connection = self._connection_request
        self._connection_request = None
        stale_connection = (
            requested_connection is not None
            and requested_connection != (services._provider, services.connection_signature())
        )
        review._set_review_busy(False)
        services._settings_panel.setEnabled(True)
        save_error = ""
        if not stale_connection:
            if self.operation == "local_llm_models" and (worker.error or worker.cancel.is_set()):
                services.invalidate_local_llm_models(failed=bool(worker.error) and not worker.cancel.is_set())
            elif (self.operation in {"models", "connection"}
                  and worker.error and not worker.cancel.is_set()):
                services.record_connection(False)
        if stale_connection:
            # The user may have changed the endpoint, API key or provider while
            # this request ran. Neither a success nor a failure belongs to the
            # new configuration, and old models must not replace its selection.
            self.set_status(self.tr_text(
                "연결 설정이 변경되어 이전 조회 결과를 무시했습니다. 다시 확인하세요.",
                "Connection settings changed; ignored the outdated result. Check again."))
        elif worker.error or worker.cancel.is_set():
            if self._snapshot is not None:
                self.draft.rows = self._snapshot
                self.draft.has_result = self._previous_result
                if worker.error and not worker.cancel.is_set():
                    recovered = 0
                    for index, (text, missing_lines) in self._received.items():
                        if index not in self._rows:
                            continue
                        row = self.draft.rows[index]
                        row.text, row.edited = text, False
                        # Never auto-select an empty result: applying it would
                        # delete any existing approved translation on this cue.
                        row.checked = bool(text) and not bool(missing_lines)
                        row.config = self._current_config or row.config
                        row.status = "incomplete" if missing_lines else "complete" if text else "unneeded"
                        row.detail = (review.table.item(index, 4).toolTip() if missing_lines else "")
                        recovered += 1
                    for index in self._rows:
                        if index not in self._received:
                            row = self.draft.rows[index]
                            row.status = "failed"
                            row.detail = self._failed_rows.get(index) or worker.error
                            row.checked = False
                    self.draft.has_result = self._previous_result or bool(recovered)
                    self.draft.dirty = True
                review.restore_draft()
                save_error = self._save_draft()
            if worker.cancel.is_set():
                self.set_status(self.tr_text("취소했습니다. 번역은 적용되지 않았습니다.",
                                            "Cancelled. No translations were applied."))
            elif worker.error and self.operation == "translate":
                preserved = len(set(self._rows) & self._received.keys())
                failed = len(self._rows) - preserved
                suffix = self.tr_text(" 'LLM 응답 확인'에서 원문 출력과 실패 원인을 볼 수 있습니다.",
                    " Open 'Inspect LLM responses' for raw output and reasons.") if self.diagnostics else ""
                self.set_status(self.tr_text(
                    f"번역 실패: {worker.error}\n성공한 {preserved}줄은 보존하고 {failed}줄을 재시도 대상으로 표시했습니다." + suffix,
                    f"Translation failed: {worker.error}\nPreserved {preserved} successful rows; marked {failed} for retry." + suffix))
            else:
                self.set_status(worker.error or self.tr_text("취소했습니다. 번역은 적용되지 않았습니다.",
                                                            "Cancelled. No translations were applied."))
        elif self.operation == "translate" and worker.value is not None:
            config, texts = worker.value
            if self._resolved_languages is not None:
                config = replace(
                    config,
                    source=self._resolved_languages[0],
                    target=self._resolved_languages[1],
                    auto_language=False,
                    target_languages=(),
                )
            if not config.same_language and config.provider != "local_nmt":
                services.record_connection(True, [config.model])
            # Activity can report incomplete physical lines before final results arrive.
            incomplete = review._incomplete_rows.copy()
            for index in self._rows:
                row = self.draft.rows[index]
                row.text, row.edited = texts[index], False
                row.config = self.draft.safe_config(config)
                # Only meaningful generated text is applied by default.
                # Clearing a previous translation requires an explicit check.
                row.checked = bool(row.text) and index not in incomplete
                row.status = "incomplete" if index in incomplete else "complete" if row.text else "unneeded"
                row.detail = review.table.item(index, 4).toolTip() if index in incomplete else ""
            self.draft.has_result = True
            self.draft.dirty = True
            review.restore_draft()
            count = sum(bool(self.draft.rows[i].text.strip()) for i in self._rows if i not in incomplete)
            missing = len(set(self._rows) & incomplete)
            self.set_status(self.tr_text(f"번역 {count}줄 · 번역 미완료 {missing}줄. 결과를 검토한 뒤 적용하세요.",
                f"{count} translated · {missing} incomplete. Review before applying."))
            save_error = self._save_draft()
        elif self.operation in {"models", "connection"} and worker.value is not None:
            services.record_connection(True, [row[0] for row in worker.value])
            previous = services._model_value()
            services.model_combo.clear()
            for slug, name in worker.value:
                services.model_combo.addItem(name, slug)
            index = services.model_combo.findData(previous)
            if index >= 0:
                services.model_combo.setCurrentIndex(index)
            elif previous:
                services.model_combo.setEditText(previous)
            self.set_status(self.tr_text("연결됨 · 사용 가능한 모델을 불러왔습니다.", "Connected · available models loaded.") if worker.value else
                self.tr_text("연결됨 · 모델 목록이 비었습니다. 고급 설정에서 사용 가능한 모델 ID를 입력하세요.",
                             "Connected · no models listed. Enter an available model ID in Advanced settings."))
        elif self.operation == "local_llm_models" and worker.value is not None:
            services.record_connection(True, [row["id"] for row in worker.value])
            services._remember_local_llm_models(worker.value)
            previous = services._preferred_local_llm_model()
            services._populate_llm_models(worker.value, previous)
            self.set_status(self.tr_text(f"설치된 로컬 LLM {len(worker.value)}개를 불러왔습니다.",
                f"Loaded {len(worker.value)} installed local LLMs.") if worker.value else self.tr_text(
                "설치된 로컬 LLM이 없습니다. 로컬 LLM 관리자에서 모델을 다운로드하세요.",
                "No local LLMs installed. Download one in the local LLM manager."))
        elif self.operation in {"install_local", "import_local"} and worker.value is not None:
            services._refresh_local_models(worker.value.id)
            if services.model_combo.findData(worker.value.id) >= 0:
                self.set_status(self.tr_text("모델 파일을 설치했습니다. 실행 가능 여부는 번역 시 확인합니다.",
                                            "Model files installed. Execution is checked when translating."))
            else:
                self.set_status(self.tr_text(f"{worker.value.source} → {worker.value.target} 모델을 설치했습니다. 사용할 원문·번역 언어를 확인하세요.",
                    f"Installed {worker.value.source} → {worker.value.target}. Check source and target languages before use."))
        self._rows = []
        self._snapshot = None
        self._current_config = None
        services._refresh_account()
        services.changed.emit()
        if save_error:
            self.set_status(self.status + "\n" + save_error)
        review._update_selection()
        completed_translation = (
            self.operation == "translate" and not worker.error
            and not worker.cancel.is_set() and worker.value is not None)
        self.operation = ""
        worker.deleteLater()
        self.busy_changed.emit(False)
        if completed_translation:
            self.completed.emit()

    def _save_draft(self):
        try:
            self.draft.save()
        except TranslationError as error:
            return str(error)
        return ""
