"""Tool-calling loop for the model-backed VHS-Sat-Lite AI engineer."""
from __future__ import annotations

import json
from typing import Any

from ai_diagnostics import system_prompt
from ai_provider import ProviderError, complete, get_ai_public_settings
from ai_tools import AssistantTools

MAX_TOOL_RESULT_CHARS = 16_000


class AgentNotConfigured(Exception):
    pass


def _trim(text: str) -> str:
    if len(text) <= MAX_TOOL_RESULT_CHARS:
        return text
    return text[:MAX_TOOL_RESULT_CHARS] + (
        f"\n… результат инструмента сокращён; всего {len(text)} символов. "
        "Запросите более узкий диапазон/поиск."
    )


def run_model(message: str, actor: str = "admin") -> dict:
    settings = get_ai_public_settings()
    if not settings["configured"]:
        raise AgentNotConfigured("Модель не подключена. Настройте провайдера или используйте локальный режим без модели.")
    allow = bool(settings["allow_changes"])
    tools = AssistantTools(actor=actor)
    specs = tools.specs(allow)
    messages: list[dict] = [{"role": "user", "content": message}]
    steps: list[dict] = []
    changed: list[str] = []
    backup_ids: list[str] = []
    restart_required = False
    final = ""
    error: str | None = None
    rounds = max(1, min(int(settings.get("max_tool_rounds") or 8), 12))
    for round_index in range(rounds):
        try:
            result = complete(messages, specs, system_prompt(allow))
        except ProviderError as exc:
            if round_index == 0:
                raise
            error = str(exc)
            final = (
                "Связь с моделью прервалась во время работы. "
                "Уже выполненные шаги перечислены ниже; проверьте их и при необходимости "
                "откатите резервную копию."
            )
            break
        content = result.get("content") or ""
        calls = list(result.get("tool_calls") or [])
        messages.append({"role": "assistant", "content": content, "tool_calls": calls})
        if not calls:
            final = content.strip() or "Модель завершила работу без текстового ответа."
            break
        if round_index == rounds - 1:
            final = content.strip() + (
                "\n\nДостигнут лимит шагов модели. Незавершённые действия не выполнялись; "
                "увеличьте max_tool_rounds в настройках или сформулируйте задачу уже."
            )
            break
        for call in calls[:8]:
            outcome = tools.execute(str(call.get("name") or ""),
                                    call.get("arguments") or {}, allow)
            step = outcome.public_step()
            steps.append(step)
            if outcome.backup_id and outcome.backup_id not in backup_ids:
                backup_ids.append(outcome.backup_id)
            for path in outcome.changed:
                if path not in changed:
                    changed.append(path)
            restart_required = restart_required or outcome.restart_required
            messages.append({
                "role": "tool", "tool_call_id": call.get("id", ""),
                "name": call.get("name", ""), "content": _trim(outcome.model_text),
            })
        if len(calls) > 8:
            for call in calls[8:]:
                messages.append({
                    "role": "tool", "tool_call_id": call.get("id", ""),
                    "name": call.get("name", ""),
                    "content": "ОШИБКА: не более 8 вызовов инструментов за один шаг модели.",
                })
    else:
        final = "Достигнут лимит шагов модели; работа остановлена без финального ответа."
    if not final:
        final = "Модель не сформировала финальный ответ; проверьте шаги ниже."
    return {
        "answer": final,
        "model": settings["model"],
        "provider": settings["provider"],
        "mode": "model",
        "focus": None,
        "suggestions": [],
        "steps": steps,
        "changed": changed,
        "backup_ids": backup_ids,
        "restart_required": restart_required,
        "restart_requested": bool(tools.restart_requested),
        "tools_enabled": True,
        "write_tools": allow,
        "error": error,
    }
