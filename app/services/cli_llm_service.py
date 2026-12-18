"""Subprocess adapters for cloud LLM CLIs (Codex, Claude Code, Antigravity).

CLI tools manage their own authentication outside the app. Prompts are passed
strictly via UTF-8 stdin (never via shell interpolation or long command-line
arguments) and executed in an isolated temporary working directory.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic

from app.utils.subprocess_utils import hidden_process_kwargs

_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


CLI_LLM_TRANSLATION_TIMEOUT = 180
CLI_PROBE_TIMEOUT = 15
_MAX_OUTPUT_BYTES = 8 * 1024 * 1024

CLI_BINARIES = {
    "codex_cli": "codex",
    "claude_cli": "claude",
    "antigravity_cli": "agy",
}

CLI_DISPLAY_NAMES = {
    "codex_cli": "OpenAI Codex CLI (codex)",
    "claude_cli": "Claude Code CLI (claude)",
    "antigravity_cli": "Antigravity CLI (agy)",
}

CLI_MODEL_CATALOG: dict[str, tuple[tuple[str, str], ...]] = {
    "codex_cli": (
        ("default", ""),
        ("gpt-5.4", "GPT-5.4"),
        ("gpt-5.3-codex", "GPT-5.3 Codex"),
        ("gpt-5.2-codex", "GPT-5.2 Codex"),
        ("gpt-5.1-codex-mini", "GPT-5.1 Codex Mini"),
        ("o3", "o3"),
        ("o4-mini", "o4-mini"),
    ),
    "claude_cli": (
        ("default", ""),
        ("sonnet", "Claude Sonnet (latest)"),
        ("opus", "Claude Opus (latest)"),
        ("haiku", "Claude Haiku (latest)"),
        ("claude-sonnet-4-6", "Claude Sonnet 4.6"),
        ("claude-opus-4-6", "Claude Opus 4.6"),
        ("claude-haiku-4-5", "Claude Haiku 4.5"),
    ),
    "antigravity_cli": (
        ("default", ""),
        ("gemini-4-neon", "Gemini 4 Neon"),
        ("gemini-4-carbon", "Gemini 4 Carbon"),
        ("gemini-4-hydrogen", "Gemini 4 Hydrogen"),
        ("gemini-pro-orchestrator", "Orchestrator"),
        ("gemini-3.1-pro", "Gemini 3.1 Pro"),
        ("gemini-2.5-pro", "Gemini 2.5 Pro"),
        ("gemini-2.5-flash", "Gemini 2.5 Flash"),
    ),
}


def _cached_cli_models(provider: str) -> dict[str, str]:
    """Read the newest usable CLI catalog without starting an inference session."""
    if provider not in {"codex_cli", "claude_cli"}:
        return {}
    codex = provider == "codex_cli"
    try:
        if codex:
            root = Path(os.getenv("CODEX_HOME") or Path.home() / ".codex")
            files = [root / "models_cache.json"]
        else:
            root = Path(os.getenv("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
            files = sorted((root / "cache/model-catalog").glob("*.json"),
                           key=lambda p: p.stat().st_mtime_ns, reverse=True)
    except (OSError, RuntimeError):
        return {}
    for path in files:
        try:
            with path.open("rb") as stream:
                raw = stream.read(_MAX_OUTPUT_BYTES + 1)
            if len(raw) > _MAX_OUTPUT_BYTES:
                continue
            data = json.loads(raw)
            if not codex:
                if data["catalog"]["surface"] != "cc":
                    continue
                data = data["catalog"]["config"]
            rows = data["models"]
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            continue
        if not isinstance(rows, list):
            continue
        models = {}
        for row in rows:
            if not isinstance(row, dict) or row.get("visibility", "list") != "list":
                continue
            slug = row.get("slug" if codex else "id")
            if not isinstance(slug, str) or not re.fullmatch(r"[a-zA-Z0-9][\w./:-]{0,127}", slug):
                continue
            name = row.get("display_name" if codex else "name")
            models[slug] = name if isinstance(name, str) and name.strip() else slug
        if models:
            return models
    return {}


def cli_models_for_provider(provider: str, *, korean: bool = True) -> list[tuple[str, str]]:
    """Keep the default first and retain manual presets for older CLI versions."""
    default_label = "CLI 기본 모델 (default)" if korean else "CLI default model (default)"
    rows = CLI_MODEL_CATALOG.get(provider, ())
    if not rows:
        return []
    choices = {"default": default_label}
    for slug, label in _cached_cli_models(provider).items():
        choices.setdefault(slug, label)
    for slug, label in rows:
        choices.setdefault(slug, label)
    return list(choices.items())


def validate_cli_path_syntax(custom_path: str) -> str:
    """Reject control characters in an optional custom CLI executable path."""
    from app.services.lyrics_translation_service import TranslationError

    cleaned = custom_path.strip()
    if cleaned and any(ord(ch) < 32 for ch in cleaned):
        raise TranslationError(
            "CLI 실행 파일 경로 형식이 올바르지 않습니다. / Invalid CLI executable path.",
            fatal=True,
        )
    return cleaned


def resolve_cli_executable(provider: str, custom_path: str = "") -> str:
    """Resolve the CLI executable from an explicit path or system PATH."""
    from app.services.lyrics_translation_service import TranslationError

    if provider not in CLI_BINARIES:
        raise TranslationError("지원하지 않는 CLI 서비스입니다. / Unsupported CLI provider.", fatal=True)
    cleaned = validate_cli_path_syntax(custom_path)
    if cleaned:
        candidate = Path(cleaned)
        if candidate.is_file():
            return str(candidate)
        found = shutil.which(cleaned)
        if found:
            return found
        raise TranslationError(
            f"지정한 CLI 실행 파일을 찾을 수 없습니다: {cleaned} / "
            f"Configured CLI executable not found: {cleaned}",
            fatal=True,
        )
    binary = CLI_BINARIES[provider]
    found = shutil.which(binary)
    if not found:
        label = CLI_DISPLAY_NAMES.get(provider, binary)
        raise TranslationError(
            f"{label}를 찾을 수 없습니다. 설치 후 PATH에 등록하거나 고급 설정에서 실행 파일 경로를 지정하세요. / "
            f"{label} was not found on PATH. Install it or set its executable path in Advanced settings.",
            fatal=True,
        )
    return found


def _kill_process_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                **hidden_process_kwargs(),
            )
            return
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        proc.terminate()
        proc.wait(timeout=2)
    except (OSError, subprocess.SubprocessError):
        try:
            proc.kill()
        except OSError:
            pass


def _run_subprocess(cmd: list[str], *, stdin_text: str = "", cwd: str | None = None,
                    cancel: Event | None = None, timeout: float = CLI_LLM_TRANSLATION_TIMEOUT) -> tuple[int, str, str]:
    """Run a CLI subprocess with UTF-8 pipes, hidden Windows console, and cooperative cancellation."""
    from app.services.lyrics_translation_service import TranslationCancelled, TranslationError, check_cancel

    check_cancel(cancel)
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "NO_COLOR": "1"}
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=cwd,
            env=env,
            **hidden_process_kwargs(),
        )
    except FileNotFoundError:
        raise TranslationError(
            "CLI 실행 파일을 찾을 수 없습니다. / CLI executable not found.",
            fatal=True,
        ) from None
    except OSError:
        raise TranslationError(
            "CLI 프로세스를 시작할 수 없습니다. 설치 상태와 권한을 확인하세요. / "
            "Could not start the CLI process; check installation and permissions.",
            fatal=True,
        ) from None

    result: dict[str, object] = {}
    done = Event()
    payload = stdin_text.encode("utf-8") if stdin_text else b""

    def reader() -> None:
        try:
            out, err = proc.communicate(input=payload)
            result["out"] = out
            result["err"] = err
        except Exception as exc:  # pragma: no cover - defensive pipe close path
            result["exc"] = exc
        finally:
            done.set()

    thread = Thread(target=reader, daemon=True)
    thread.start()
    deadline = monotonic() + timeout
    while not done.wait(0.1):
        if cancel is not None and cancel.is_set():
            _kill_process_tree(proc)
            thread.join(timeout=2)
            raise TranslationCancelled()
        if monotonic() > deadline:
            _kill_process_tree(proc)
            thread.join(timeout=2)
            raise TranslationError(
                f"CLI가 {int(timeout)}초 안에 응답하지 않았습니다. 터미널에서 로그인·네트워크 상태를 확인하세요. / "
                f"CLI timed out after {int(timeout)}s; check CLI sign-in and network connectivity."
            )
    check_cancel(cancel)
    if "exc" in result:
        raise TranslationError("CLI 입출력 통신에 실패했습니다. / CLI I/O communication failed.")
    out_bytes = result.get("out") or b""
    err_bytes = result.get("err") or b""
    if len(out_bytes) > _MAX_OUTPUT_BYTES:
        raise TranslationError("번역 응답이 너무 큽니다. / Translation response is too large.")
    stdout = out_bytes.decode("utf-8", errors="replace")
    stderr = err_bytes.decode("utf-8", errors="replace")
    return proc.returncode, stdout, stderr


def _classify_cli_failure(provider: str, returncode: int, stderr: str, stdout: str = "") -> Exception:
    from app.services.lyrics_translation_service import TranslationError

    label = CLI_DISPLAY_NAMES.get(provider, provider)
    combined = f"{stderr}\n{stdout}".lower()
    if any(token in combined for token in (
        "not logged in", "login required", "unauthenticated", "unauthorized",
        "authentication", "invalid api key", "api key", "auth login", "401", "403",
    )):
        return TranslationError(
            f"{label} 인증이 필요합니다. 터미널에서 먼저 로그인한 뒤 다시 시도하세요. / "
            f"{label} requires authentication. Sign in from your terminal and retry.",
            fatal=True,
        )
    if any(token in combined for token in (
        "rate limit", "quota", "usage limit", "too many requests", "429", "credit",
    )):
        return TranslationError(
            f"{label} 사용량 한도에 도달했습니다. / {label} usage limit or quota reached.",
            fatal=True,
        )
    if any(token in combined for token in (
        "model not found", "unknown model", "invalid model", "unsupported model", "does not exist",
    )):
        return TranslationError(
            f"{label}에서 선택한 모델을 사용할 수 없습니다. 모델 ID를 확인하세요. / "
            f"The selected model is unavailable in {label}; check the model ID.",
            fatal=True,
        )
    return TranslationError(
        f"{label} 실행에 실패했습니다(종료 코드 {returncode}). 터미널에서 CLI 동작과 로그인 상태를 확인하세요. / "
        f"{label} failed (exit code {returncode}). Verify CLI setup and sign-in in your terminal."
    )


def _format_cli_stdin(instruction: str, prompt: str) -> str:
    return (
        "[SYSTEM INSTRUCTIONS]\n"
        f"{instruction.strip()}\n\n"
        "[USER REQUEST]\n"
        f"{prompt.strip()}\n"
    )


def _strip_ansi(text: str) -> str:
    return _ANSI_ESCAPE.sub("", text).lstrip("\ufeff")


def _extract_json_envelope(text: str) -> dict | None:
    """Parse a CLI JSON envelope even if log lines precede or follow it."""
    cleaned = _strip_ansi(text).strip()
    if not cleaned:
        return None
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    decoder = json.JSONDecoder()
    preferred_keys = {"structured_output", "response", "result", "status", "is_error", "translations", "plan"}
    candidates: list[dict] = []
    pos = 0
    while True:
        start = cleaned.find("{", pos)
        if start < 0:
            break
        try:
            obj, end = decoder.raw_decode(cleaned, start)
        except json.JSONDecodeError:
            pos = start + 1
            continue
        if isinstance(obj, dict):
            candidates.append(obj)
            pos = end
        else:
            pos = start + 1
    for obj in reversed(candidates):
        if preferred_keys.intersection(obj):
            return obj
    return candidates[-1] if candidates else None


def _extract_claude_output(stdout: str) -> str:
    from app.services.lyrics_translation_service import TranslationError

    cleaned = _strip_ansi(stdout).strip()
    if not cleaned:
        raise TranslationError("Claude CLI가 빈 응답을 반환했습니다. / Claude CLI returned an empty response.")
    envelope = _extract_json_envelope(cleaned)
    if isinstance(envelope, dict) and ("result" in envelope or "is_error" in envelope or "structured_output" in envelope):
        if envelope.get("is_error"):
            detail = str(envelope.get("result") or "")
            raise _classify_cli_failure("claude_cli", 1, detail)
        structured = envelope.get("structured_output")
        if isinstance(structured, dict):
            return json.dumps(structured, ensure_ascii=False)
        if isinstance(structured, str) and structured.strip():
            return structured.strip()
        text = envelope.get("result")
        if isinstance(text, dict):
            return json.dumps(text, ensure_ascii=False)
        if isinstance(text, str) and text.strip():
            return text.strip()
        raise TranslationError("Claude CLI 응답에서 번역 결과를 찾지 못했습니다. / No result text in Claude CLI response.")
    return cleaned


def _extract_antigravity_output(stdout: str) -> str:
    from app.services.lyrics_translation_service import TranslationError

    cleaned = _strip_ansi(stdout).strip()
    if not cleaned:
        raise TranslationError("Antigravity CLI가 빈 응답을 반환했습니다. / Antigravity CLI returned an empty response.")
    envelope = _extract_json_envelope(cleaned)
    if isinstance(envelope, dict) and (
        "structured_output" in envelope
        or "response" in envelope
        or "status" in envelope
        or "result" in envelope
    ):
        status = str(envelope.get("status", "")).upper()
        if status in {"ERROR", "CANCELED", "CANCELLED", "FAILED"}:
            detail = str(envelope.get("error") or envelope.get("response") or envelope.get("result") or "")
            raise _classify_cli_failure("antigravity_cli", 1, detail)
        structured = envelope.get("structured_output")
        if isinstance(structured, dict):
            return json.dumps(structured, ensure_ascii=False)
        if isinstance(structured, str) and structured.strip():
            return structured.strip()
        for key in ("response", "result", "text", "output"):
            value = envelope.get(key)
            if isinstance(value, dict):
                return json.dumps(value, ensure_ascii=False)
            if isinstance(value, str) and value.strip():
                return value.strip()
        raise TranslationError("Antigravity CLI 응답에서 번역 결과를 찾지 못했습니다. / No response text in Antigravity CLI output.")
    if isinstance(envelope, dict) and ("translations" in envelope or "plan" in envelope):
        return json.dumps(envelope, ensure_ascii=False)
    return cleaned


def probe_cli_provider(provider: str, custom_path: str = "", cancel: Event | None = None, *,
                       korean: bool = True, runner=_run_subprocess) -> list[tuple[str, str]]:
    """Verify that the CLI binary is installed and executable, then return its model list."""
    executable = resolve_cli_executable(provider, custom_path)
    with TemporaryDirectory(prefix="playlist_cli_probe_") as workdir:
        code, stdout, stderr = runner(
            [executable, "--version"],
            stdin_text="",
            cwd=workdir,
            cancel=cancel,
            timeout=CLI_PROBE_TIMEOUT,
        )
    if code != 0:
        raise _classify_cli_failure(provider, code, stderr, stdout)
    return cli_models_for_provider(provider, korean=korean)


def run_cli_completion(config, cancel: Event | None, instruction: str, prompt: str, *,
                       output_schema: dict | None = None, runner=_run_subprocess) -> str:
    """Execute one non-interactive CLI turn and return the raw text/JSON response."""
    from app.services.lyrics_translation_service import TranslationError

    executable = resolve_cli_executable(config.provider, config.endpoint)
    model = (config.model or "").strip()
    use_model = bool(model) and model.lower() != "default"
    effort = (getattr(config, "reasoning_effort", "default") or "default").strip().lower()
    use_effort = effort != "default"
    stdin_text = _format_cli_stdin(instruction, prompt)

    with TemporaryDirectory(prefix="playlist_cli_translate_") as workdir:
        workpath = Path(workdir)
        schema_file: Path | None = None
        if output_schema:
            schema_file = workpath / "output_schema.json"
            schema_file.write_text(json.dumps(output_schema, ensure_ascii=False), encoding="utf-8")

        if config.provider == "codex_cli":
            output_file = workpath / "last_message.txt"

            def _build_codex_cmd(*, include_effort: bool) -> list[str]:
                built = [
                    executable, "exec",
                    "--skip-git-repo-check",
                    "--ephemeral",
                    "--color", "never",
                    "-s", "read-only",
                    "-o", str(output_file),
                ]
                if schema_file is not None:
                    built.extend(["--output-schema", str(schema_file)])
                if use_model:
                    built.extend(["-m", model])
                if include_effort and use_effort:
                    built.extend(["-c", f"model_reasoning_effort={effort}"])
                built.append("-")
                return built

            code, stdout, stderr = runner(_build_codex_cmd(include_effort=True),
                                          stdin_text=stdin_text, cwd=workdir, cancel=cancel)
            if code != 0 and use_effort:
                classified = _classify_cli_failure(config.provider, code, stderr, stdout)
                if not getattr(classified, "fatal", False):
                    code, stdout, stderr = runner(_build_codex_cmd(include_effort=False),
                                                  stdin_text=stdin_text, cwd=workdir, cancel=cancel)
            if code != 0:
                raise _classify_cli_failure(config.provider, code, stderr, stdout)
            if output_file.is_file():
                data = output_file.read_bytes()
                if len(data) > _MAX_OUTPUT_BYTES:
                    raise TranslationError("번역 응답이 너무 큽니다. / Translation response is too large.")
                text = _strip_ansi(data.decode("utf-8", errors="replace")).strip()
                if text:
                    return text
            cleaned_stdout = _strip_ansi(stdout).strip()
            if cleaned_stdout:
                return cleaned_stdout
            raise TranslationError("Codex CLI가 빈 응답을 반환했습니다. / Codex CLI returned an empty response.")

        if config.provider == "claude_cli":
            claude_effort = {"none": "low", "low": "low", "medium": "medium", "high": "high", "xhigh": "max"}.get(effort, "")

            def _build_claude_cmd(*, include_effort: bool) -> list[str]:
                built = [
                    executable,
                    "-p",
                    "--output-format", "json",
                    "--no-session-persistence",
                    "--tools", "",
                ]
                if use_model:
                    built.extend(["--model", model])
                if include_effort and use_effort and claude_effort:
                    built.extend(["--effort", claude_effort])
                return built

            code, stdout, stderr = runner(_build_claude_cmd(include_effort=True),
                                          stdin_text=stdin_text, cwd=workdir, cancel=cancel)
            if code != 0 and use_effort:
                classified = _classify_cli_failure(config.provider, code, stderr, stdout)
                if not getattr(classified, "fatal", False):
                    code, stdout, stderr = runner(_build_claude_cmd(include_effort=False),
                                                  stdin_text=stdin_text, cwd=workdir, cancel=cancel)
            if code != 0:
                raise _classify_cli_failure(config.provider, code, stderr, stdout)
            return _extract_claude_output(stdout)

        if config.provider == "antigravity_cli":
            # agy -p takes the prompt directly as an argv value and ignores stdin.
            # For .cmd/.bat wrappers on Windows, avoid embedded newlines and stay under
            # cmd.exe's ~8 KiB command-line limit; fall back to a temp file in workdir
            # when the prompt exceeds safe argv length.
            is_batch_wrapper = sys.platform == "win32" and executable.lower().endswith((".cmd", ".bat"))
            max_argv_chars = 6000 if is_batch_wrapper else 24000
            if is_batch_wrapper:
                inline_prompt = " ".join(
                    line.strip() for line in stdin_text.splitlines() if line.strip()
                )
            else:
                inline_prompt = stdin_text

            if len(inline_prompt) <= max_argv_chars:
                prompt_arg = inline_prompt
            else:
                request_file = workpath / "translation_request.txt"
                request_file.write_text(stdin_text, encoding="utf-8")
                prompt_arg = (
                    "Read the file translation_request.txt in the current working directory "
                    "and follow its instructions strictly. Return only the requested JSON."
                )

            agy_effort = {"none": "low", "low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh"}.get(effort, "")

            def _build_agy_cmd(*, include_schema: bool, include_effort: bool) -> list[str]:
                built = [
                    executable,
                    "--output-format", "json",
                ]
                if include_schema and schema_file is not None:
                    built.extend(["--json-schema", str(schema_file)])
                if use_model:
                    built.extend(["--model", model])
                if include_effort and use_effort and agy_effort:
                    built.extend(["--effort", agy_effort])
                built.extend(["-p", prompt_arg])
                return built

            code, stdout, stderr = runner(_build_agy_cmd(include_schema=True, include_effort=True),
                                          stdin_text="", cwd=workdir, cancel=cancel)
            if code != 0 and (schema_file is not None or use_effort):
                classified = _classify_cli_failure(config.provider, code, stderr, stdout)
                if not getattr(classified, "fatal", False):
                    # Retry once without optional flags (--json-schema / --effort) if rejected.
                    code, stdout, stderr = runner(_build_agy_cmd(include_schema=False, include_effort=False),
                                                  stdin_text="", cwd=workdir, cancel=cancel)
            if code != 0:
                raise _classify_cli_failure(config.provider, code, stderr, stdout)
            return _extract_antigravity_output(stdout)

    raise TranslationError("지원하지 않는 CLI 서비스입니다. / Unsupported CLI provider.", fatal=True)
