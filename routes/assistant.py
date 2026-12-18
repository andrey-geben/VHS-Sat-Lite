"""Flask blueprint and JSON API for the built-in AI engineer."""
from __future__ import annotations

import os
from urllib.parse import urlparse

from flask import Blueprint, jsonify, render_template, request

from ai_agent import AgentNotConfigured, run_model
from ai_diagnostics import SUGGESTIONS, answer_local
from ai_provider import (
    PROVIDERS, ProviderError, get_ai_public_settings, test_connection,
)
from ai_tools import (
    AssistantTools, ToolError, append_audit, list_backups, recent_audit,
    restore_backup, schedule_platform_restart,
)
from auth import admin_required, current_user
from config import config
from event_writer import events

bp = Blueprint("assistant", __name__)

PRESETS = [
    {"id": "openai", "label": "OpenAI", "provider": "openai", "base_url": "https://api.openai.com/v1",
     "hint": "Облачный OpenAI API; ключ обязателен."},
    {"id": "anthropic", "label": "Anthropic Claude", "provider": "anthropic", "base_url": "https://api.anthropic.com",
     "hint": "Нативный Messages API + tool_use."},
    {"id": "openrouter", "label": "OpenRouter", "provider": "openai", "base_url": "https://openrouter.ai/api/v1",
     "hint": "Многие модели разных вендоров через один OpenAI-совместимый ключ."},
    {"id": "deepseek", "label": "DeepSeek", "provider": "openai", "base_url": "https://api.deepseek.com/v1",
     "hint": "OpenAI-совместимый API DeepSeek."},
    {"id": "groq", "label": "Groq", "provider": "openai", "base_url": "https://api.groq.com/openai/v1",
     "hint": "OpenAI-совместимый быстрый inference."},
    {"id": "gemini", "label": "Google Gemini (OpenAI-compat)", "provider": "openai",
     "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
     "hint": "OpenAI-совместимый endpoint Gemini."},
    {"id": "ollama", "label": "Ollama (локально)", "provider": "openai", "base_url": "http://127.0.0.1:11434/v1",
     "hint": "Локальная модель, ключ не нужен; имя как в `ollama list`."},
    {"id": "lmstudio", "label": "LM Studio (локально)", "provider": "openai", "base_url": "http://127.0.0.1:1234/v1",
     "hint": "OpenAI-совместимый локальный сервер LM Studio."},
    {"id": "custom", "label": "Другой OpenAI-совместимый", "provider": "openai", "base_url": "",
     "hint": "Любой /v1/chat/completions: vLLM, llama.cpp, Together, Mistral и др."},
]


def _actor() -> str:
    user = current_user() or {}
    return str(user.get("username") or "admin")


def _json_error(message: str, status: int = 400):
    return jsonify(ok=False, error=message), status


@bp.route("/assistant")
@admin_required
def assistant_page():
    return render_template(
        "assistant.html",
        ai_settings=get_ai_public_settings(),
        ai_providers=PROVIDERS,
        ai_presets=PRESETS,
        suggestions=SUGGESTIONS,
        audit=recent_audit(25),
        backups=list_backups(12),
    )


@bp.route("/api/assistant/history")
@admin_required
def assistant_history():
    return jsonify(ok=True, audit=recent_audit(30), backups=list_backups(12),
                   settings=get_ai_public_settings(), alive=True)


@bp.route("/api/assistant/settings", methods=["POST"])
@admin_required
def assistant_settings():
    data = request.get_json(silent=True) or {}
    provider = str(data.get("provider") or "openai")
    if provider not in PROVIDERS:
        return _json_error("Неизвестный протокол провайдера.")
    base_url = str(data.get("base_url") or "").strip().rstrip("/")
    parsed = urlparse(base_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return _json_error("base_url должен быть http:// или https:// адресом API.")
    model = str(data.get("model") or "").strip()
    if len(model) > 240:
        return _json_error("Слишком длинное имя модели.")
    enabled = bool(data.get("enabled"))
    if enabled and not model:
        return _json_error("Для включения модели укажите её имя (model).")
    try:
        max_tokens = int(data.get("max_tokens", 2500))
        max_rounds = int(data.get("max_tool_rounds", 8))
        timeout_sec = float(data.get("timeout_sec", 90))
        temperature = float(data.get("temperature", 0.2))
    except (TypeError, ValueError):
        return _json_error("Числовые параметры модели некорректны.")
    if not (64 <= max_tokens <= 32768):
        return _json_error("max_tokens должен быть 64..32768.")
    if not (5 <= timeout_sec <= 300):
        return _json_error("timeout_sec должен быть 5..300 секунд.")
    if not (1 <= max_rounds <= 12):
        return _json_error("max_tool_rounds должен быть 1..12.")
    if not (0 <= temperature <= 2):
        return _json_error("temperature должен быть 0..2.")
    existing_key = str(config.get("ai", "api_key", default="") or "")
    incoming_key = str(data.get("api_key") or "").strip()
    if bool(data.get("clear_api_key")):
        existing_key = ""
    elif incoming_key:
        if len(incoming_key) > 1500:
            return _json_error("Слишком длинный API-ключ.")
        existing_key = incoming_key
    allow_changes = bool(data.get("allow_changes"))
    value = {
        "enabled": enabled, "provider": provider, "base_url": base_url,
        "model": model, "api_key": existing_key, "max_tokens": max_tokens,
        "temperature": temperature, "timeout_sec": timeout_sec,
        "max_tool_rounds": max_rounds, "allow_changes": allow_changes,
    }
    config.set("ai", value=value)
    try:
        os.chmod(config.path, 0o600)
    except OSError:
        pass
    append_audit(_actor(), "settings_update",
                 "Настройки AI-инженера обновлены",
                 {"provider": provider, "model": model, "enabled": enabled,
                  "allow_changes": allow_changes, "key_changed": bool(incoming_key),
                  "key_cleared": bool(data.get("clear_api_key"))})
    events.info("assistant", f"AI settings updated: provider={provider}, enabled={enabled}, changes={allow_changes}")
    return jsonify(ok=True, settings=get_ai_public_settings())


@bp.route("/api/assistant/test", methods=["POST"])
@admin_required
def assistant_test():
    result = test_connection()
    append_audit(_actor(), "connection_test",
                 "Проверка подключения модели: " + ("успех" if result["ok"] else "ошибка"),
                 {"ok": result["ok"], "latency_ms": result.get("latency_ms")})
    status = 200 if result["ok"] else 502
    return jsonify(result), status


@bp.route("/api/assistant/chat", methods=["POST"])
@admin_required
def assistant_chat():
    data = request.get_json(silent=True) or {}
    message = str(data.get("message") or "").strip()
    mode = str(data.get("mode") or "local")
    if not message:
        return _json_error("Введите вопрос или задачу.")
    if len(message) > 8000:
        return _json_error("Слишком длинное сообщение (максимум 8000 символов).")
    if mode not in ("local", "model"):
        return _json_error("Неизвестный режим ассистента.")
    if mode != "model":
        result = answer_local(message)
        result["ok"] = True
        return jsonify(result)
    try:
        result = run_model(message, _actor())
    except AgentNotConfigured as exc:
        return _json_error(str(exc), 409)
    except ProviderError as exc:
        return _json_error(str(exc), 502)
    except Exception as exc:  # noqa: BLE001
        return _json_error(f"Внутренняя ошибка AI-инженера: {type(exc).__name__}: {exc}"[:500], 500)
    scheduled = False
    restart_error = None
    if result.get("restart_requested"):
        try:
            scheduled = schedule_platform_restart(_actor(), "Изменения AI-инженера", delay=2.8)
        except ToolError as exc:
            restart_error = str(exc)
    result["restart_scheduled"] = scheduled
    if restart_error:
        result["restart_error"] = restart_error
    result["ok"] = not bool(result.get("error"))
    append_audit(_actor(), "model_task",
                 f"Задача модели {result.get('model')}: шагов {len(result.get('steps', []))}, изменено файлов {len(result.get('changed', []))}",
                 {"model": result.get("model"), "tags": [s.get("tool") for s in result.get("steps", [])],
                  "changed": result.get("changed", []), "restart_scheduled": scheduled})
    return jsonify(result)


@bp.route("/api/assistant/restore", methods=["POST"])
@admin_required
def assistant_restore():
    data = request.get_json(silent=True) or {}
    backup_id = str(data.get("backup_id") or "").strip()
    try:
        result = restore_backup(backup_id, _actor(), reason=str(data.get("reason") or "Откат из панели"))
    except (ToolError, OSError) as exc:
        return _json_error(str(exc), 400)
    return jsonify(ok=True, **result,
                   message="Файлы восстановлены. Код/шаблоны применятся после перезапуска сервиса.")


@bp.route("/api/assistant/restart", methods=["POST"])
@admin_required
def assistant_restart():
    try:
        scheduled = schedule_platform_restart(_actor(), "Ручной перезапуск из AI-панели", delay=2.0)
    except ToolError as exc:
        return _json_error(str(exc), 400)
    return jsonify(ok=True, scheduled=scheduled, message="Сервис перезапускается…")
