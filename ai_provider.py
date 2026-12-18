"""Provider-neutral chat/tool calls for the built-in AI engineer.

Supported wire protocols:
  * openai    — /chat/completions with function tools. Covers OpenAI, OpenRouter,
                 DeepSeek, Groq, Mistral, Gemini's OpenAI-compatible endpoint,
                 local Ollama/LM Studio/vLLM/llama.cpp and other compatible APIs.
  * anthropic — native /v1/messages with tool_use/tool_result blocks.

Only Python's stdlib is used. API keys are read from config at call time, sent
only to the configured endpoint, and never logged or returned to the browser.
"""
from __future__ import annotations

import json
import socket
import time
import urllib.error
import urllib.request
import uuid
from typing import Any

from config import config
from ai_diagnostics import redact_text


class ProviderError(Exception):
    """Safe, user-presentable provider failure (no credentials)."""


PROVIDERS = {
    "openai": {
        "label": "OpenAI-совместимый API",
        "default_url": "https://api.openai.com/v1",
        "hint": "OpenAI, OpenRouter, DeepSeek, Groq, Mistral, Gemini-compat, Ollama, LM Studio, vLLM…",
    },
    "anthropic": {
        "label": "Anthropic Messages API",
        "default_url": "https://api.anthropic.com",
        "hint": "Claude через нативный /v1/messages с tool_use.",
    },
}


def get_ai_settings() -> dict:
    raw = config.get("ai", default={}) or {}
    return {
        "enabled": bool(raw.get("enabled", False)),
        "provider": "anthropic" if raw.get("provider") == "anthropic" else "openai",
        "base_url": str(raw.get("base_url") or PROVIDERS["openai"]["default_url"]).strip(),
        "model": str(raw.get("model") or "").strip(),
        "api_key": str(raw.get("api_key") or ""),
        "max_tokens": int(raw.get("max_tokens", 2500) or 2500),
        "temperature": float(raw.get("temperature", 0.2) if raw.get("temperature") is not None else 0.2),
        "timeout_sec": float(raw.get("timeout_sec", 90) or 90),
        "max_tool_rounds": int(raw.get("max_tool_rounds", 8) or 8),
        "allow_changes": bool(raw.get("allow_changes", False)),
    }


def get_ai_public_settings() -> dict:
    s = get_ai_settings()
    configured = bool(s["enabled"] and s["model"] and s["base_url"])
    return {
        "enabled": s["enabled"],
        "provider": s["provider"],
        "provider_label": PROVIDERS[s["provider"]]["label"],
        "base_url": s["base_url"],
        "model": s["model"],
        "has_api_key": bool(s["api_key"]),
        "max_tokens": s["max_tokens"],
        "temperature": s["temperature"],
        "timeout_sec": s["timeout_sec"],
        "max_tool_rounds": s["max_tool_rounds"],
        "allow_changes": s["allow_changes"],
        "configured": configured,
        # Local diagnostics need no model; model tools require allow_changes.
        "read_tools": configured,
        "write_tools": bool(configured and s["allow_changes"]),
    }


def _join(base: str, suffix: str) -> str:
    return base.rstrip("/") + "/" + suffix.lstrip("/")


def _openai_endpoint(base: str) -> str:
    clean = base.rstrip("/")
    return clean if clean.endswith("/chat/completions") else clean + "/chat/completions"


def _anthropic_endpoint(base: str) -> str:
    clean = base.rstrip("/")
    if clean.endswith("/messages"):
        return clean
    if clean.endswith("/v1"):
        return clean + "/messages"
    return clean + "/v1/messages"


def _request_json(url: str, headers: dict, payload: dict, timeout: float) -> dict:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={
        "Content-Type": "application/json", "Accept": "application/json",
        "User-Agent": "VHS-Sat-Lite-AI-Engineer/1.0", **headers,
    }, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=max(5.0, min(float(timeout), 300.0))) as response:
            raw = response.read(8 * 1024 * 1024)
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            body = exc.read(12_000).decode("utf-8", "replace")
            try:
                parsed = json.loads(body)
                err = parsed.get("error", parsed) if isinstance(parsed, dict) else parsed
                if isinstance(err, dict):
                    detail = str(err.get("message") or err.get("type") or err)[:500]
                else:
                    detail = str(err)[:500]
            except (ValueError, TypeError):
                detail = body[:500]
        except Exception:  # noqa: BLE001
            pass
        raise ProviderError(redact_text(
            f"Сервер модели вернул HTTP {exc.code}" + (f": {detail}" if detail else "")
        )) from None
    except (urllib.error.URLError, TimeoutError, socket.timeout, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise ProviderError(redact_text(
            f"Не удалось связаться с сервером модели: {type(reason).__name__}: {reason}"
        )) from None
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise ProviderError("Сервер модели вернул не JSON-ответ.") from None
    if not isinstance(parsed, dict):
        raise ProviderError("Неожиданный формат ответа сервера модели.")
    if parsed.get("error"):
        raise ProviderError(redact_text(f"Ошибка модели: {str(parsed['error'])[:600]}"))
    return parsed


def _openai_complete(settings: dict, messages: list[dict], tools: list[dict],
                     system: str | None, max_tokens: int | None) -> dict:
    wire: list[dict] = []
    if system:
        wire.append({"role": "system", "content": system})
    for msg in messages:
        role = msg.get("role")
        if role == "user":
            wire.append({"role": "user", "content": msg.get("content", "")})
        elif role == "assistant":
            item: dict[str, Any] = {
                "role": "assistant", "content": msg.get("content") or None,
            }
            calls = msg.get("tool_calls") or []
            if calls:
                item["tool_calls"] = [{
                    "id": c["id"], "type": "function",
                    "function": {
                        "name": c["name"],
                        "arguments": json.dumps(c.get("arguments") or {}, ensure_ascii=False),
                    },
                } for c in calls]
            wire.append(item)
        elif role == "tool":
            wire.append({
                "role": "tool", "tool_call_id": msg.get("tool_call_id", ""),
                "content": msg.get("content", ""),
            })
    payload: dict[str, Any] = {
        "model": settings["model"], "messages": wire,
        "temperature": settings["temperature"],
        "max_tokens": int(max_tokens or settings["max_tokens"]),
        "stream": False,
    }
    if tools:
        payload["tools"] = [{
            "type": "function",
            "function": {
                "name": t["name"], "description": t["description"],
                "parameters": t["parameters"],
            },
        } for t in tools]
        payload["tool_choice"] = "auto"
    headers = {}
    if settings["api_key"]:
        headers["Authorization"] = "Bearer " + settings["api_key"]
    response = _request_json(
        _openai_endpoint(settings["base_url"]), headers, payload, settings["timeout_sec"],
    )
    try:
        message = response["choices"][0]["message"]
    except (KeyError, IndexError, TypeError):
        raise ProviderError("Ответ OpenAI-совместимого API не содержит choices[0].message.") from None
    content = message.get("content")
    if isinstance(content, list):
        content = "\n".join(
            str(p.get("text", "")) for p in content
            if isinstance(p, dict) and p.get("type") in ("text", "output_text")
        )
    calls = []
    for raw_call in message.get("tool_calls") or []:
        fn = raw_call.get("function") or {}
        name = str(fn.get("name") or "")
        raw_args = fn.get("arguments") or "{}"
        try:
            args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            if not isinstance(args, dict):
                args = {"_parse_error": "arguments must be a JSON object"}
        except (ValueError, TypeError):
            args = {"_parse_error": "invalid JSON arguments", "_raw": str(raw_args)[:2000]}
        calls.append({
            "id": str(raw_call.get("id") or "call_" + uuid.uuid4().hex[:12]),
            "name": name, "arguments": args,
        })
    return {"content": str(content or ""), "tool_calls": calls}


def _anthropic_messages(messages: list[dict]) -> list[dict]:
    wire: list[dict] = []
    for msg in messages:
        role = msg.get("role")
        if role == "user":
            content = msg.get("content", "")
            wire.append({"role": "user", "content": content})
        elif role == "assistant":
            blocks: list[dict] = []
            if msg.get("content"):
                blocks.append({"type": "text", "text": str(msg["content"])})
            for call in msg.get("tool_calls") or []:
                blocks.append({
                    "type": "tool_use", "id": call["id"], "name": call["name"],
                    "input": call.get("arguments") or {},
                })
            if blocks:
                wire.append({"role": "assistant", "content": blocks})
        elif role == "tool":
            block = {
                "type": "tool_result", "tool_use_id": msg.get("tool_call_id", ""),
                "content": str(msg.get("content", "")),
            }
            if wire and wire[-1]["role"] == "user" and isinstance(wire[-1]["content"], list):
                wire[-1]["content"].append(block)
            else:
                wire.append({"role": "user", "content": [block]})
    return wire


def _anthropic_complete(settings: dict, messages: list[dict], tools: list[dict],
                        system: str | None, max_tokens: int | None) -> dict:
    payload: dict[str, Any] = {
        "model": settings["model"], "max_tokens": int(max_tokens or settings["max_tokens"]),
        "temperature": settings["temperature"],
        "messages": _anthropic_messages(messages),
    }
    if system:
        payload["system"] = system
    if tools:
        payload["tools"] = [{
            "name": t["name"], "description": t["description"],
            "input_schema": t["parameters"],
        } for t in tools]
    headers = {"anthropic-version": "2023-06-01"}
    if settings["api_key"]:
        headers["x-api-key"] = settings["api_key"]
    response = _request_json(
        _anthropic_endpoint(settings["base_url"]), headers, payload, settings["timeout_sec"],
    )
    content = response.get("content") or []
    text_parts = []
    calls = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            text_parts.append(str(block.get("text", "")))
        elif block.get("type") == "tool_use":
            args = block.get("input")
            calls.append({
                "id": str(block.get("id") or "call_" + uuid.uuid4().hex[:12]),
                "name": str(block.get("name") or ""),
                "arguments": args if isinstance(args, dict) else {"_parse_error": "input must be an object"},
            })
    if not text_parts and not calls:
        raise ProviderError("Anthropic API вернул пустой ответ без текста и tool_use.")
    return {"content": "\n".join(text_parts), "tool_calls": calls}


def complete(messages: list[dict], tools: list[dict] | None = None,
             system: str | None = None, max_tokens: int | None = None) -> dict:
    """One model turn. Returns {"content": str, "tool_calls": [...]}."""
    settings = get_ai_settings()
    if not settings["enabled"] or not settings["model"]:
        raise ProviderError("Модель не подключена: включите её и укажите имя модели в настройках AI-инженера.")
    if not settings["base_url"].startswith(("http://", "https://")):
        raise ProviderError("Некорректный base URL модели: нужен http:// или https://.")
    if settings["provider"] == "anthropic":
        return _anthropic_complete(settings, messages, tools or [], system, max_tokens)
    return _openai_complete(settings, messages, tools or [], system, max_tokens)


def test_connection() -> dict:
    started = time.monotonic()
    try:
        result = complete(
            [{"role": "user", "content": "Это проверка соединения. Ответь одним словом: OK"}],
            tools=[], system="Ты проверяешь подключение. Ответь максимально коротко.", max_tokens=24,
        )
        text = (result.get("content") or "").strip()
        return {
            "ok": True, "message": "Подключение работает.",
            "reply": redact_text(text[:160] or "(пустой текстовый ответ)"),
            "latency_ms": round((time.monotonic() - started) * 1000),
        }
    except ProviderError as exc:
        return {"ok": False, "message": str(exc), "latency_ms": round((time.monotonic() - started) * 1000)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": redact_text(f"{type(exc).__name__}: {exc}")[:500],
                "latency_ms": round((time.monotonic() - started) * 1000)}
