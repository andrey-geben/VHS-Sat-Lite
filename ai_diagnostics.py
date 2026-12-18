"""Local, model-free diagnostics for the VHS-Sat-Lite assistant.

The functions here only inspect the running platform (read-only): /proc,
disk usage, events.jsonl, SQLite channel metadata and effective config.
They never start/stop channels, change config or send anything over network.
"""
from __future__ import annotations

import json
import os
import platform
import re
import shutil
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from config import config
from frozen_utils import APP_ROOT

MAX_LOG_RECORDS = 600


def redact_text(text: Any, limit: int | None = None) -> str:
    """Best-effort redaction for logs/source/error text before UI or model."""
    s = str(text)
    secrets = []
    for keys in (
        ("server", "secret_key"), ("viewer", "playlist_token"),
        ("ai", "api_key"),
    ):
        try:
            value = config.get(*keys, default="")
            if value and len(str(value)) >= 6:
                secrets.append(str(value))
        except Exception:  # noqa: BLE001
            pass
    for secret in sorted(set(secrets), key=len, reverse=True):
        s = s.replace(secret, "[REDACTED]")
    s = re.sub(r"(?i)(authorization\s*[:=]\s*['\"]?bearer\s+)[^\s'\"]+",
               r"\1[REDACTED]", s)
    s = re.sub(r"(?i)\b(x-api-key|api_key|apikey|password|passwd|secret_key|"
               r"playlist_token|access_token|refresh_token|authorization)"
               r"(\s*[:=]\s*['\"]?)([^\s'\"&,;}\]]+)", r"\1\2[REDACTED]", s)
    s = re.sub(r"\bsk-[A-Za-z0-9_-]{10,}\b", "[REDACTED:API_KEY]", s)
    s = re.sub(r"\bAIza[0-9A-Za-z_-]{20,}\b", "[REDACTED:API_KEY]", s)
    s = re.sub(r"\b(?:ghp_|github_pat_)[A-Za-z0-9_]{15,}\b",
               "[REDACTED:TOKEN]", s)
    if limit is not None and len(s) > limit:
        s = s[:limit] + f"\n… (сокращено, всего {len(s)} символов)"
    return s


def sanitized_config(value: Any = None, key: str = "") -> Any:
    """Return effective config with credentials/password hashes removed."""
    if value is None:
        value = config.data
    if key == "users" and isinstance(value, list):
        return [
            {"username": u.get("username"), "role": u.get("role", "viewer")}
            for u in value if isinstance(u, dict)
        ]
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            low = k.lower()
            sensitive = low in {
                "secret", "secret_key", "password", "passwd", "password_hash",
                "token", "playlist_token", "api_key", "apikey", "private_key",
                "authorization", "access_token", "refresh_token",
            } or low.endswith(("_secret", "_password", "_token", "_api_key", "_private_key"))
            if sensitive:
                out[k] = "•••••••• (сохранено)" if v not in ("", None) else ""
            else:
                out[k] = sanitized_config(v, low)
        return out
    if isinstance(value, list):
        return [sanitized_config(v, key) for v in value]
    return value


def _read_proc(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _memory() -> dict:
    values = {}
    for line in _read_proc("/proc/meminfo").splitlines():
        m = re.match(r"^(\w+):\s+(\d+)\s+kB", line)
        if m:
            values[m.group(1)] = int(m.group(2))
    total = values.get("MemTotal", 0)
    available = values.get("MemAvailable", values.get("MemFree", 0))
    used = max(0, total - available)
    return {
        "total_mb": round(total / 1024),
        "available_mb": round(available / 1024),
        "used_mb": round(used / 1024),
        "used_percent": round(used * 100 / total, 1) if total else None,
    }


def _process_rss_mb() -> float | None:
    m = re.search(r"VmRSS:\s+(\d+)\s+kB", _read_proc("/proc/self/status"))
    return round(int(m.group(1)) / 1024, 1) if m else None


def _uptime_seconds() -> float | None:
    raw = _read_proc("/proc/uptime").split()
    try:
        return float(raw[0])
    except (ValueError, IndexError):
        return None


def _tail_events(limit: int = MAX_LOG_RECORDS) -> tuple[list[dict], Path, int]:
    try:
        from event_writer import events
        path = Path(events.path)
    except Exception:  # noqa: BLE001
        path = APP_ROOT / "logs" / "events.jsonl"
    size = path.stat().st_size if path.exists() else 0
    records: list[dict] = []
    if path.exists():
        try:
            from collections import deque
            tail = deque(maxlen=limit)
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    tail.append(line)
            for line in tail:
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        records.append(obj)
                except (ValueError, TypeError):
                    continue
        except OSError:
            pass
    return records, path, size


def _channels_snapshot() -> dict:
    out: dict[str, Any] = {
        "total": 0, "active": 0, "types": {}, "active_ids": [],
        "active_errors": [], "db_ok": False,
    }
    try:
        import db
        from runtime import supervisor
        channels = db.list_channels()
        active_ids = list(supervisor.active_ids())
        states = supervisor.list_states()
        out["total"] = len(channels)
        out["active"] = len(active_ids)
        out["active_ids"] = active_ids
        out["types"] = dict(Counter(str(c.get("source_type") or "unknown")
                                    for c in channels))
        out["active_errors"] = [
            {"id": cid, "error": str(st.get("error") or "")[:500]}
            for cid, st in states.items()
            if st.get("running") and st.get("error")
        ]
        out["db_ok"] = True
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
    return out


def collect_system_snapshot() -> dict:
    """Collect a consistent read-only health snapshot (never raises)."""
    now = time.time()
    snap: dict[str, Any] = {
        "collected_at": datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds"),
        "hostname": platform.node(),
        "platform": platform.system(),
        "platform_release": platform.release(),
        "python": sys.version.split()[0],
        "pid": os.getpid(),
        "uptime_sec": _uptime_seconds(),
        "cpu_count": os.cpu_count(),
        "loadavg": list(os.getloadavg()) if hasattr(os, "getloadavg") else None,
        "memory": _memory(),
        "process_rss_mb": _process_rss_mb(),
        "app_root": str(APP_ROOT),
    }
    try:
        d = shutil.disk_usage(str(APP_ROOT))
        snap["disk"] = {
            "total_gb": round(d.total / 2**30, 1),
            "free_gb": round(d.free / 2**30, 1),
            "used_percent": round(d.used * 100 / d.total, 1) if d.total else None,
        }
    except OSError:
        snap["disk"] = {}
    records, path, size = _tail_events()
    levels = Counter(str(r.get("level", "")).upper() for r in records)
    errors = []
    for r in records:
        if str(r.get("level", "")).upper() == "ERROR":
            errors.append({
                "ts": str(r.get("ts", "")),
                "source": str(r.get("source", "")),
                "message": redact_text(str(r.get("message", "")), 420),
            })
    errors = errors[-12:]
    groups = Counter(
        (e["source"], re.sub(r"\d+", "N", e["message"])[:120]) for e in errors
    )
    warns = [r for r in records if str(r.get("level", "")).upper() in ("WARN", "WARNING")]
    snap["logs"] = {
        "path": str(path), "size_bytes": size, "parsed_records": len(records),
        "levels": dict(levels), "errors_total_in_tail": levels.get("ERROR", 0),
        "warnings_total_in_tail": levels.get("WARN", 0) + levels.get("WARNING", 0),
        "recent_errors": errors[-8:],
        "error_groups": [
            {"source": k[0], "pattern": k[1], "count": n}
            for k, n in groups.most_common(5)
        ],
        "recent_warnings": [
            {"ts": str(r.get("ts", "")), "source": str(r.get("source", "")),
             "message": redact_text(str(r.get("message", "")), 240)}
            for r in warns[-4:]
        ],
    }
    snap["channels"] = _channels_snapshot()
    snap["config"] = sanitized_config()
    try:
        from ai_tools import get_ai_public_settings
        snap["ai"] = get_ai_public_settings()
    except Exception:  # noqa: BLE001
        snap["ai"] = {"enabled": False, "configured": False}
    # Another process could restart: record pid at collection only.
    return snap


def _fmt_uptime(seconds: float | None) -> str:
    if seconds is None:
        return "н/д"
    total = int(seconds)
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    return (f"{days} д {hours} ч {minutes} мин" if days else f"{hours} ч {minutes} мин")


def build_findings(snap: dict) -> list[dict]:
    findings: list[dict] = []
    mem = snap.get("memory", {})
    disk = snap.get("disk", {})
    logs = snap.get("logs", {})
    channels = snap.get("channels", {})
    load = snap.get("loadavg")
    cpus = snap.get("cpu_count") or 1
    mem_pct = mem.get("used_percent")
    if mem_pct is not None:
        if mem_pct >= 92:
            findings.append({"severity": "error", "title": "Память почти исчерпана",
                             "detail": f"Занято {mem_pct}% RAM ({mem.get('used_mb')} из {mem.get('total_mb')} МБ).",
                             "advice": "Проверьте число активных каналов и утечки процессов ffmpeg."})
        elif mem_pct >= 82:
            findings.append({"severity": "warn", "title": "Повышенное потребление памяти",
                             "detail": f"Занято {mem_pct}% RAM ({mem.get('used_mb')} из {mem.get('total_mb')} МБ).",
                             "advice": "Следите за памятью при одновременном запуске каналов."})
    disk_pct = disk.get("used_percent")
    if disk_pct is not None:
        if disk_pct >= 93:
            findings.append({"severity": "error", "title": "Мало места на диске",
                             "detail": f"Занято {disk_pct}%, свободно {disk.get('free_gb')} ГБ.",
                             "advice": "Освободите место или перенесите медиатеку; запись HLS/логов может остановиться."})
        elif disk_pct >= 85:
            findings.append({"severity": "warn", "title": "Диск заполнен более чем на 85%",
                             "detail": f"Свободно {disk.get('free_gb')} ГБ из {disk.get('total_gb')} ГБ.",
                             "advice": "Проверьте старые записи, загрузки и размер медиатеки."})
    if load:
        per_cpu = load[0] / cpus
        if per_cpu >= 1.5:
            findings.append({"severity": "warn", "title": "Высокая нагрузка CPU",
                             "detail": f"load1={load[0]:.2f} на {cpus} ядрах (~{per_cpu:.2f}/ядро).",
                             "advice": "Проверьте активные каналы/мозаики и фоновые процессы ffmpeg."})
    err_count = logs.get("errors_total_in_tail", 0)
    if err_count:
        sev = "error" if err_count >= 5 else "warn"
        findings.append({"severity": sev, "title": f"В журнале {err_count} ERROR в последних {logs.get('parsed_records', 0)} событиях",
                         "detail": "Последняя ошибка: " + (
                             (logs.get("recent_errors") or [{}])[-1].get("message", "—")[:180]),
                         "advice": "Откройте раздел ошибок ниже или спросите: «Почему ошибки в логах?»; модель может предложить/внести исправление."})
    if (logs.get("warnings_total_in_tail", 0) >= 8 and not err_count):
        findings.append({"severity": "info", "title": "Много предупреждений в журнале",
                         "detail": f"WARN: {logs.get('warnings_total_in_tail')} в последних событиях.",
                         "advice": "Посмотрите последние WARN — часто это перезапуски внешних потоков или временные сетевые сбои."})
    if channels.get("active_errors"):
        findings.append({"severity": "error", "title": "Есть активные каналы с ошибкой",
                         "detail": "; ".join(f"#{e['id']}: {e['error'][:140]}" for e in channels["active_errors"][:4]),
                         "advice": "Проверьте источник и журнал канала; можно перезапустить канал из админки."})
    if not findings:
        findings.append({"severity": "info", "title": "Критических отклонений не найдено",
                         "detail": "Ресурсы, журнал последних событий и активные каналы выглядят штатно.",
                         "advice": "Для более детального анализа подключите модель с инструментами."})
    return findings


def render_snapshot(snap: dict, focus: str = "all") -> str:
    findings = build_findings(snap)
    worst = "error" if any(f["severity"] == "error" for f in findings) else (
        "warn" if any(f["severity"] == "warn" for f in findings) else "ok")
    overall = {"error": "Требует внимания", "warn": "Есть замечания", "ok": "Всё в норме"}[worst]
    icon = {"error": "🔴", "warn": "🟠", "ok": "🟢"}[worst]
    lines = [f"{icon} Итог: {overall}", ""]
    if focus in ("all", "logs"):
        lines.append("## Что стоит проверить")
        for f in findings:
            mark = {"error": "🔴", "warn": "🟠", "info": "ℹ️"}[f["severity"]]
            lines.append(f"{mark} {f['title']}\n   {f['detail']}\n   → {f['advice']}")
        lines.append("")
    mem, disk, logs, channels = (snap.get("memory", {}), snap.get("disk", {}),
                                 snap.get("logs", {}), snap.get("channels", {}))
    if focus in ("all", "resources"):
        load = snap.get("loadavg") or []
        lines.append("## Система")
        lines.append(f"• {snap.get('hostname')} · {snap.get('platform')} {snap.get('platform_release')} · Python {snap.get('python')}")
        lines.append(f"• Аптайм: {_fmt_uptime(snap.get('uptime_sec'))} · PID {snap.get('pid')} · каталог {snap.get('app_root')}")
        lines.append(f"• Память: {mem.get('used_mb')} / {mem.get('total_mb')} МБ ({mem.get('used_percent')}%), доступно {mem.get('available_mb')} МБ; процесс {snap.get('process_rss_mb')} МБ RSS")
        lines.append(f"• Диск: свободно {disk.get('free_gb')} ГБ из {disk.get('total_gb')} ГБ ({disk.get('used_percent')}% занято)")
        if load:
            lines.append(f"• Load average: {load[0]:.2f} / {load[1]:.2f} / {load[2]:.2f} · CPU: {snap.get('cpu_count')} ядер")
        lines.append("")
    if focus in ("all", "logs"):
        levels = logs.get("levels", {})
        lines.append("## Журнал событий")
        lines.append(f"• Файл: {logs.get('path')} · {round(logs.get('size_bytes', 0)/1024, 1)} КБ")
        lines.append(f"• Прочитано последних записей: {logs.get('parsed_records')} · INFO {levels.get('INFO', 0)} · WARN {levels.get('WARN', 0)+levels.get('WARNING', 0)} · ERROR {levels.get('ERROR', 0)} · DEBUG {levels.get('DEBUG', 0)}")
        if logs.get("recent_errors"):
            lines.append("• Последние ERROR:")
            for e in logs["recent_errors"][-4:]:
                lines.append(f"  – [{e.get('ts')}] {e.get('source')}: {e.get('message')[:220]}")
        else:
            lines.append("• ERROR в просмотренном хвосте журнала нет.")
        if logs.get("recent_warnings"):
            lines.append("• Последние WARN:")
            for e in logs["recent_warnings"][-2:]:
                lines.append(f"  – [{e.get('ts')}] {e.get('source')}: {e.get('message')[:180]}")
        lines.append("")
    if focus in ("all", "channels"):
        types = channels.get("types", {})
        lines.append("## Каналы и эфир")
        if channels.get("db_ok"):
            lines.append(f"• Всего каналов: {channels.get('total')} · активных сейчас: {channels.get('active')} · id: {channels.get('active_ids') or '—'}")
            lines.append("• По типам: " + ", ".join(f"{k}: {v}" for k, v in sorted(types.items())))
            if channels.get("active_errors"):
                lines.append("• Ошибки активных: " + "; ".join(f"#{x['id']} {x['error'][:100]}" for x in channels["active_errors"]))
            lines.append("• Политика: on-demand запускает канал при первом HLS-запросе и останавливает по простою; активных процессов можно проверить только у живого сервиса.")
        else:
            lines.append(f"• Не удалось прочитать метаданные каналов: {channels.get('error')}")
        lines.append("")
    if focus in ("all", "config"):
        cfg = snap.get("config", {})
        od = cfg.get("on_demand", {})
        lim = cfg.get("limits", {})
        viewer = cfg.get("viewer", {})
        discovery = cfg.get("discovery", {})
        lines.append("## Эффективная конфигурация (без секретов)")
        lines.append(f"• on_demand: enabled={od.get('enabled')} · idle_timeout={od.get('idle_timeout_sec')}с · startup_wait={od.get('startup_wait_sec')}с · poll={od.get('poll_interval_sec')}с")
        lines.append(f"• Лимит одновременных каналов: {lim.get('max_running_channels')} (0 = без лимита)")
        lines.append(f"• Viewer: port {viewer.get('port')}, enabled={viewer.get('enabled')}, public={viewer.get('public')}, title={viewer.get('title')!r}")
        lines.append(f"• UDP discovery: enabled={discovery.get('enabled')}, port {discovery.get('port')}, interval {discovery.get('interval_sec')}с")
        lines.append(f"• Логирование: level {cfg.get('logging', {}).get('level')} · auth_enabled={cfg.get('security', {}).get('auth_enabled')} · пользователей: {len(cfg.get('security', {}).get('users', []))}")
        ai = snap.get("ai", {})
        mode = "модель подключена" if ai.get("configured") else "локальный режим без модели"
        lines.append(f"• AI-инженер: {mode} · changes_allowed={ai.get('allow_changes')}")
        lines.append("• Значения server.secret_key, пароли, токены и API-ключи намеренно скрыты.")
    return "\n".join(lines).strip()


def detect_focus(message: str) -> str:
    q = (message or "").lower()
    if re.search(r"лог|журнал|ошиб|exception|traceback|warn|error|событи", q):
        return "logs"
    if re.search(r"канал|эфир|поток|on.?demand|мотрет|iptv|камер|кодиров|ffmpeg", q):
        return "channels"
    if re.search(r"памят|диск|cpu|нагруз|процесс|аптайм|ресурс|место|ram|систем", q):
        return "resources"
    if re.search(r"конфиг|настрой|порт|лимит|viewer|discovery|таймаут", q):
        return "config"
    return "all"


SUGGESTIONS = [
    "Проведи общую диагностику сервера",
    "Почему в журнале есть ошибки?",
    "Что с каналами и on-demand?",
    "Проверь память, диск и нагрузку",
    "Покажи эффективную конфигурацию",
]


def answer_local(message: str) -> dict:
    """Answer a diagnostic question with deterministic local inspection only."""
    focus = detect_focus(message)
    snap = collect_system_snapshot()
    answer = render_snapshot(snap, focus)
    return {
        "answer": answer,
        "focus": focus,
        "mode": "local",
        "suggestions": SUGGESTIONS,
        "model": None,
        "tools_enabled": False,
        "steps": [],
        "changed": [],
        "backup_ids": [],
        "restart_scheduled": False,
    }


def system_prompt(allow_changes: bool) -> str:
    base = (
        "Ты «AI-инженер» встроенного ассистента VHS-Sat-Lite. Отвечай кратко и "
        "по-русски, опирайся только на результаты инструментов и не выдумывай "
        "выполненные действия. Сервер — домашний IPTV/HLS сервер на Python/Flask, "
        "SQLite; код в каталоге проекта, настройки в config.yaml. "
        "НИКОГДА не раскрывай API-ключи, пароли, secret_key, токены и хэши. "
        "Не предлагай пользователю присылать секреты в чат. Для вопросов о "
        "состоянии системы сначала вызывай diagnose_system; для изменения кода "
        "читай файлы и ищи по коду инструментами, не угадывай содержимое. "
        "После правок запусти syntax_check/run_tests. Изменения применяй только "
        "через инструменты: они делают резервную копию и аудит. Не обещай "
        "изменение, пока инструмент не вернул успех. Не вызывай инструменты "
        "без необходимости; для простых вопросов можно ответить сразу."
    )
    if allow_changes:
        return base + (
            " Администратор разрешил изменения. Можно точечно менять код "
            "платформы (edit_file/write_file), несекретные настройки set_config, "
            "запускать изолированные тесты, откатывать backup. Защищённые файлы "
            "безопасности/аудита/тестов и секретные настройки менять нельзя — "
            "инструмент вернёт ошибку. Предпочитай минимальный diff; после "
            "успешных изменений кода, требующих применения, при необходимости "
            "вызови restart_platform. В финальном ответе перечисли изменённые "
            "файлы, результат проверок, id резервной копии и нужен ли перезапуск."
        )
    return base + (
        " Сейчас режим только чтение: у тебя только диагностика/просмотр файлов/"
        "конфигурации, без права записи. Если просят изменить — объясни, что "
        "администратор должен включить «Разрешить изменения» в настройках."
    )
