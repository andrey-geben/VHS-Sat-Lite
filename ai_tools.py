"""Audited tools for the optional model-driven VHS-Sat-Lite AI engineer.

Design constraints:
* paths are confined to the platform source root; runtime media/log/secret dirs
  are not editable through file tools;
* security kernel files and tests are protected from model writes;
* every mutation makes a restorable backup and appends an audit record;
* Python/Jinja/YAML/JSON content is validated before it is written;
* tests run in a disposable source copy, never against live DB/media/config;
* no generic shell tool is exposed. Restart is a two-phase flag: the agent loop
  sets it and the HTTP route schedules SIGTERM only after the final answer.
"""
from __future__ import annotations

import ast
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from config import config
from frozen_utils import APP_ROOT
from ai_diagnostics import redact_text, sanitized_config, collect_system_snapshot, render_snapshot
from ai_provider import get_ai_public_settings

WORKSPACE_ROOT = APP_ROOT
_lock = threading.RLock()
_restart_timer: threading.Timer | None = None

EXCLUDED_TOP = {
    "data", "logs", "downloads", ".venv", "venv", ".git", ".idea", ".kotlin",
    "build", "dist", "node_modules", "__pycache__", ".test-tmp",
}
PROTECTED_WRITE = {
    "auth.py", "csrf.py", "config.py", "ai_tools.py", "ai_agent.py",
    "ai_provider.py", "ai_diagnostics.py", "routes/assistant.py",
    "templates/assistant.html", "static/assistant.js", "tests",
}
WRITABLE_SUFFIXES = {
    ".py", ".html", ".css", ".js", ".md", ".txt", ".yaml", ".yml", ".json",
    ".sh", ".service", ".spec",
}
MAX_READ_BYTES = 450_000
MAX_WRITE_CHARS = 600_000
MAX_SEARCH_RESULTS = 50
_SENSITIVE_PATH_PARTS = {
    "secret", "secret_key", "password", "passwords", "token", "playlist_token",
    "api_key", "apikey", "private_key", "access_token", "refresh_token",
}
_FORBIDDEN_PREFIXES = ("ai", "security")
_FORBIDDEN_EXACT = {
    "database.path", "logging.events_file", "hls.directory",
    "bumpers.directory", "recordings.directory", "local_media.root",
}
_IMMEDIATE_PREFIXES = ("about", "logging.level", "server.title", "viewer.title", "viewer.public")


class ToolError(Exception):
    pass


@dataclass
class ToolOutcome:
    name: str
    ok: bool
    summary: str
    model_text: str
    backup_id: str | None = None
    changed: list[str] = field(default_factory=list)
    restart_required: bool = False

    def public_step(self) -> dict:
        return {
            "tool": self.name, "ok": self.ok, "summary": self.summary,
            "backup_id": self.backup_id, "changed": self.changed,
            "restart_required": self.restart_required,
        }


def _root(root: Path | None = None) -> Path:
    return (root or WORKSPACE_ROOT).resolve()


def _backup_root(root: Path | None = None) -> Path:
    return _root(root) / "data" / "assistant_backups"


def _audit_file(root: Path | None = None) -> Path:
    return _root(root) / "data" / "assistant_audit.jsonl"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def append_audit(actor: str, action: str, summary: str,
                 details: dict | None = None, root: Path | None = None) -> None:
    try:
        path = _audit_file(root)
        path.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "ts": _now(), "actor": actor, "action": action,
            "summary": redact_text(summary, 500),
            "details": details or {},
        }
        line = redact_text(json.dumps(record, ensure_ascii=False), 12_000)
        with _lock:
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass


def recent_audit(limit: int = 30, root: Path | None = None) -> list[dict]:
    try:
        path = _audit_file(root)
        if not path.exists():
            return []
        from collections import deque
        rows: deque[str] = deque(maxlen=max(1, min(int(limit), 200)))
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                rows.append(line)
        out = []
        for line in reversed(rows):
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    out.append(obj)
            except (ValueError, TypeError):
                continue
        return out
    except OSError:
        return []


def _parts(root: Path, path: Path) -> tuple[str, ...]:
    try:
        rel = path.resolve().relative_to(root.resolve())
    except ValueError:
        raise ToolError("Путь выходит за пределы каталога платформы.") from None
    return tuple(p.lower() for p in rel.parts if p not in ("", "."))


def _resolve(root: Path, raw: str, *, for_write: bool = False, allow_config: bool = False) -> Path:
    raw = str(raw or ".").strip()
    if "\x00" in raw or len(raw) > 500:
        raise ToolError("Недопустимый путь.")
    p = Path(raw)
    candidate = p if p.is_absolute() else root / p
    try:
        resolved = candidate.resolve(strict=False)
    except OSError as exc:
        raise ToolError(f"Не удалось разрешить путь: {exc}") from None
    parts = _parts(root, resolved)
    if not parts:
        if for_write:
            raise ToolError("Нельзя перезаписать корневой каталог.")
        return root
    if any(part in EXCLUDED_TOP or part == "__pycache__" or part.startswith(".") for part in parts):
        raise ToolError("Служебный/скрытый каталог недоступен файловым инструментам.")
    if parts[0] == "tests":
        if for_write:
            raise ToolError("Тесты защищены от изменения моделью; изменяйте код платформы.")
    if len(parts) == 1 and parts[0] == "config.yaml":
        if not allow_config:
            raise ToolError("config.yaml содержит секреты. Используйте get_config/set_config.")
    elif any(part.startswith(".") for part in parts):
        raise ToolError("Скрытые файлы недоступны.")
    if for_write:
        if resolved in root.parents or resolved == root:
            raise ToolError("Нельзя изменить корень.")
        rel = "/".join(parts)
        if any(rel == p or rel.startswith(p + "/") for p in PROTECTED_WRITE):
            raise ToolError("Этот файл защищён от изменения моделью (безопасность/аудит/тесты).")
        if resolved.suffix.lower() not in WRITABLE_SUFFIXES:
            raise ToolError("Расширение файла не разрешено для записи моделью.")
        if resolved.is_symlink():
            raise ToolError("Символические ссылки нельзя изменять.")
    return resolved


def _iter_source_files(root: Path, start: Path):
    if start.is_file():
        yield start
        return
    for dirpath, dirnames, filenames in os.walk(start):
        rel_dir = Path(dirpath).relative_to(root)
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in EXCLUDED_TOP and not d.startswith(".") and d != "__pycache__"
            and not (rel_dir == Path(".") and d == "tests")
        )
        for name in sorted(filenames):
            p = Path(dirpath) / name
            rel = "/".join(_parts(root, p))
            if rel == "config.yaml" or rel.startswith("tests/"):
                continue
            if p.suffix.lower() in WRITABLE_SUFFIXES or name in (".gitignore", "Dockerfile"):
                yield p


def _validate_content(path: Path, text: str) -> None:
    if "\x00" in text:
        raise ToolError("Текстовый файл не может содержать NUL-байты.")
    suffix = path.suffix.lower()
    try:
        if suffix == ".py":
            ast.parse(text, filename=str(path.name))
        elif suffix == ".html":
            from jinja2 import Environment
            Environment().parse(text)
        elif suffix == ".json":
            json.loads(text)
        elif suffix in (".yaml", ".yml"):
            yaml.safe_load(text)
    except SyntaxError as exc:
        raise ToolError(f"Синтаксическая ошибка Python, строка {exc.lineno}: {exc.msg}") from None
    except Exception as exc:  # noqa: BLE001
        raise ToolError(f"Проверка синтаксиса не пройдена: {type(exc).__name__}: {str(exc)[:240]}") from None


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".ai-tmp-" + uuid.uuid4().hex[:6])
    try:
        tmp.write_text(text, encoding="utf-8", newline="\n")
        os.replace(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def make_backup(paths: list[Path], *, actor: str, kind: str, note: str,
                root: Path | None = None) -> str:
    root = _root(root)
    with _lock:
        backup_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "_" + uuid.uuid4().hex[:6]
        directory = _backup_root(root) / backup_id
        directory.mkdir(parents=True, exist_ok=False)
        files = []
        for original in paths:
            p = original.resolve()
            rel = p.relative_to(root).as_posix()
            existed = p.is_file()
            files.append({"path": rel, "existed": existed})
            if existed:
                dest = directory / "files" / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(p, dest)
        meta = {
            "id": backup_id, "created_at": _now(), "actor": actor, "kind": kind,
            "note": redact_text(note, 700), "files": files,
        }
        (directory / "meta.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8",
        )
        return backup_id


def list_backups(limit: int = 15, root: Path | None = None) -> list[dict]:
    base = _backup_root(root)
    if not base.is_dir():
        return []
    out = []
    for directory in sorted((p for p in base.iterdir() if p.is_dir()), reverse=True)[:max(1, min(limit, 100))]:
        try:
            meta = json.loads((directory / "meta.json").read_text(encoding="utf-8"))
            if isinstance(meta, dict):
                out.append(meta)
        except (OSError, ValueError, TypeError):
            continue
    return out


def restore_backup(backup_id: str, actor: str, *, root: Path | None = None,
                   reason: str = "") -> dict:
    root = _root(root)
    if not re.fullmatch(r"[0-9TZ_]+[a-f0-9]{6}", str(backup_id or "")):
        raise ToolError("Некорректный id резервной копии.")
    directory = (_backup_root(root) / backup_id).resolve()
    if directory.parent != _backup_root(root).resolve() or not directory.is_dir():
        raise ToolError("Резервная копия не найдена.")
    try:
        meta = json.loads((directory / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ToolError("Повреждённые метаданные резервной копии.") from None
    targets = []
    staged: list[tuple[Path, bool, bytes | None]] = []
    for entry in meta.get("files") or []:
        rel = str(entry.get("path") or "")
        p = _resolve(root, rel, for_write=True, allow_config=True)
        targets.append(p)
        existed = bool(entry.get("existed"))
        content = None
        if existed:
            src = (directory / "files" / rel).resolve()
            if not str(src).startswith(str(directory / "files")):
                raise ToolError("Некорректный путь в резервной копии.")
            try:
                content = src.read_bytes()
            except OSError:
                raise ToolError(f"В резервной копии отсутствует файл {rel}.") from None
            if p.suffix.lower() == ".py":
                try:
                    ast.parse(content.decode("utf-8"), filename=str(p.name))
                except (SyntaxError, UnicodeDecodeError) as exc:
                    raise ToolError(f"Копия {rel} не проходит проверку синтаксиса: {exc}") from None
        staged.append((p, existed, content))
    with _lock:
        safety = make_backup(targets, actor=actor, kind="pre_restore",
                             note=f"before restoring {backup_id}: {reason}", root=root)
        for p, existed, content in staged:
            if existed and content is not None:
                p.parent.mkdir(parents=True, exist_ok=True)
                tmp = p.with_name(p.name + ".ai-restore-" + uuid.uuid4().hex[:6])
                tmp.write_bytes(content)
                os.replace(tmp, p)
            elif p.exists() and p.is_file():
                p.unlink()
        if any(p.name == "config.yaml" for p in targets):
            config.load()
        paths = [p.relative_to(root).as_posix() for p in targets]
        append_audit(actor, "restore_backup", f"Восстановлена копия {backup_id}",
                     {"restored_from": backup_id, "safety_backup": safety, "files": paths}, root=root)
    return {"restored_from": backup_id, "safety_backup": safety, "files": paths,
            "restart_required": any(p.suffix.lower() != ".md" for p in targets)}


class AssistantTools:
    def __init__(self, *, root: Path | None = None, actor: str = "admin"):
        self.root = _root(root)
        self.actor = actor
        self.restart_requested = False

    # -------------------------- schemas --------------------------
    READ_SPECS = [
        {
            "name": "diagnose_system",
            "description": "Локальная read-only диагностика: память, диск, CPU/load, журнал событий, каналы и эффективная конфигурация. Безопасно и без модели.",
            "parameters": {"type": "object", "properties": {
                "focus": {"type": "string", "enum": ["all", "resources", "logs", "channels", "config"],
                          "description": "Что проверить; all — всё."},
            }, "additionalProperties": False},
        },
        {
            "name": "list_files",
            "description": "Список файлов/каталогов исходников платформы. Служебные каталоги и секретный config.yaml скрыты.",
            "parameters": {"type": "object", "properties": {
                "path": {"type": "string", "description": "Каталог относительно корня, например . или routes."},
                "depth": {"type": "integer", "minimum": 1, "maximum": 4},
            }, "additionalProperties": False},
        },
        {
            "name": "read_file",
            "description": "Прочитать текстовый файл исходников с нумерацией строк. Указывайте диапазон строк; не читайте огромные файлы целиком.",
            "parameters": {"type": "object", "properties": {
                "path": {"type": "string"}, "start_line": {"type": "integer", "minimum": 1},
                "end_line": {"type": "integer", "minimum": 1, "maximum": 2000},
            }, "required": ["path"], "additionalProperties": False},
        },
        {
            "name": "search_code",
            "description": "Поиск подстроки/регулярного выражения по исходникам платформы (без секретных данных).",
            "parameters": {"type": "object", "properties": {
                "query": {"type": "string"}, "path": {"type": "string"},
            }, "required": ["query"], "additionalProperties": False},
        },
        {
            "name": "get_config",
            "description": "Эффективная конфигурация без секретов или значение по точечному пути (on_demand.idle_timeout_sec). Пароли/ключи маскируются.",
            "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "additionalProperties": False},
        },
        {
            "name": "syntax_check",
            "description": "Проверить Python-синтаксис указанных файлов или всего кода платформы. Не изменяет файлы.",
            "parameters": {"type": "object", "properties": {
                "paths": {"type": "array", "items": {"type": "string"}},
            }, "additionalProperties": False},
        },
        {
            "name": "run_tests",
            "description": "Запустить полный набор unit-тестов в изолированной временной копии исходников (не трогает живые БД/медиа/конфиг). Возвращает код выхода и хвост вывода.",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
        {
            "name": "list_backups",
            "description": "Последние резервные копии перед изменениями (id, время, кто, файлы).",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    ]
    WRITE_SPECS = [
        {
            "name": "edit_file",
            "description": "Точечно заменить ровно одно вхождение old_text на new_text в текстовом файле. Автопроверка синтаксиса, бэкап, аудит. Сначала прочитайте файл.",
            "parameters": {"type": "object", "properties": {
                "path": {"type": "string"}, "old_text": {"type": "string"}, "new_text": {"type": "string"},
                "reason": {"type": "string", "description": "Кратко зачем изменение."},
            }, "required": ["path", "old_text", "new_text", "reason"], "additionalProperties": False},
        },
        {
            "name": "write_file",
            "description": "Создать новый или полностью заменить существующий текстовый файл исходников. Автопроверка синтаксиса, бэкап, аудит. Для небольших правок предпочтителен edit_file.",
            "parameters": {"type": "object", "properties": {
                "path": {"type": "string"}, "content": {"type": "string"}, "reason": {"type": "string"},
            }, "required": ["path", "content", "reason"], "additionalProperties": False},
        },
        {
            "name": "set_config",
            "description": "Изменить НЕсекретную настройку по точечному пути, например on_demand.idle_timeout_sec. value — JSON-значение (число/строка/bool/массив/объект). Автобэкап config.yaml, аудит. ai/security/секреты/опасные пути запрещены. Сообщает, нужен ли restart.",
            "parameters": {"type": "object", "properties": {
                "path": {"type": "string"}, "value": {"type": "string", "description": "JSON: 120, true, \"текст\", [..] или {...}"},
                "reason": {"type": "string"},
            }, "required": ["path", "value", "reason"], "additionalProperties": False},
        },
        {
            "name": "restore_backup",
            "description": "Откатить изменения из резервной копии по id. Перед откатом снова сохраняет текущее состояние; для кода нужен перезапуск.",
            "parameters": {"type": "object", "properties": {
                "backup_id": {"type": "string"}, "reason": {"type": "string"},
            }, "required": ["backup_id", "reason"], "additionalProperties": False},
        },
        {
            "name": "restart_platform",
            "description": "Запросить перезапуск сервиса systemd ПОСЛЕ финального ответа, чтобы применить изменения кода. Во время ответа не убивает процесс. Вызывайте только при необходимости.",
            "parameters": {"type": "object", "properties": {"reason": {"type": "string"}},
                           "required": ["reason"], "additionalProperties": False},
        },
    ]

    def specs(self, allow_changes: bool) -> list[dict]:
        return self.READ_SPECS + (self.WRITE_SPECS if allow_changes else [])

    # -------------------------- read tools --------------------------
    def _diagnose(self, args: dict) -> str:
        focus = str(args.get("focus") or "all")
        if focus not in ("all", "resources", "logs", "channels", "config"):
            raise ToolError("focus должен быть all/resources/logs/channels/config.")
        return render_snapshot(collect_system_snapshot(), focus)

    def _list_files(self, args: dict) -> str:
        start = _resolve(self.root, str(args.get("path") or "."))
        if not start.exists():
            raise ToolError("Путь не найден.")
        depth = max(1, min(int(args.get("depth") or 2), 4))
        if start.is_file():
            return _parts(self.root, start)
        entries = []
        base_depth = len(start.relative_to(self.root).parts) if start != self.root else 0
        for dirpath, dirnames, filenames in os.walk(start):
            cur = Path(dirpath)
            rel_depth = len(cur.relative_to(self.root).parts) - base_depth
            dirnames[:] = sorted(
                d for d in dirnames if d not in EXCLUDED_TOP and not d.startswith(".")
                and d != "__pycache__"
                and not (cur == self.root and d == "tests")
            )
            if rel_depth >= depth:
                dirnames[:] = []
            for d in dirnames:
                entries.append(f"{str((cur / d).relative_to(self.root)).replace(os.sep, '/')}/")
            for name in sorted(filenames):
                p = cur / name
                rel = str(p.relative_to(self.root)).replace(os.sep, "/")
                if rel == "config.yaml" or rel.startswith("tests/") or name.startswith("."):
                    continue
                entries.append(f"{rel}  ({p.stat().st_size} B)")
            if len(entries) > 260:
                entries = entries[:260] + ["… список ограничен 260 элементами"]
                break
        return "\n".join(entries) or "(пусто)"

    def _read_file(self, args: dict) -> str:
        p = _resolve(self.root, str(args.get("path") or ""))
        if not p.is_file():
            raise ToolError(f"Файл не найден: {args.get('path')}")
        raw = p.read_bytes()
        if len(raw) > MAX_READ_BYTES:
            raise ToolError(f"Файл больше {MAX_READ_BYTES} байт; прочитайте другой/меньший файл.")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise ToolError("Файл не текстовый UTF-8.") from None
        lines = text.splitlines()
        total = len(lines)
        start = max(1, min(int(args.get("start_line") or 1), max(1, total)))
        end_default = start + 159
        end = max(start, min(int(args.get("end_line") or end_default), total, start + 399))
        numbered = "\n".join(f"{i:4d} {lines[i-1]}" for i in range(start, end + 1))
        rel = p.relative_to(self.root).as_posix()
        suffix = f"\n… строки {start}–{end} из {total}; файл {rel}." if (start > 1 or end < total) else f"\n— конец {rel}, {total} строк."
        return redact_text(numbered, 34_000) + suffix

    def _search_code(self, args: dict) -> str:
        query = str(args.get("query") or "")
        if not query or len(query) > 160:
            raise ToolError("query должен быть от 1 до 160 символов.")
        try:
            rx = re.compile(query, re.IGNORECASE)
        except re.error as exc:
            raise ToolError(f"Некорректное regex-выражение: {exc}") from None
        start = _resolve(self.root, str(args.get("path") or "."))
        if not start.exists():
            raise ToolError("Путь для поиска не найден.")
        found = []
        scanned = 0
        for p in _iter_source_files(self.root, start):
            try:
                if p.stat().st_size > MAX_READ_BYTES:
                    continue
                text = p.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            scanned += 1
            for n, line in enumerate(text.splitlines(), 1):
                if rx.search(line):
                    rel = p.relative_to(self.root).as_posix()
                    found.append(redact_text(f"{rel}:{n}: {line.strip()[:260]}"))
                    if len(found) >= MAX_SEARCH_RESULTS:
                        break
            if len(found) >= MAX_SEARCH_RESULTS:
                break
        if not found:
            return f"Совпадений нет (просмотрено файлов: {scanned})."
        return "\n".join(found) + f"\n— найдено {len(found)} (лимит {MAX_SEARCH_RESULTS}), файлов просмотрено {scanned}."

    def _get_config(self, args: dict) -> str:
        path = str(args.get("path") or "").strip()
        if not path:
            return json.dumps(sanitized_config(), ensure_ascii=False, indent=2)[:26_000]
        if not re.fullmatch(r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)*", path):
            raise ToolError("Некорректный точечный путь config.")
        cur: Any = config.data
        for part in path.split("."):
            if not isinstance(cur, dict) or part not in cur:
                raise ToolError(f"Настройка не найдена: {path}")
            cur = cur[part]
        low = path.lower()
        if any(s in low for s in _SENSITIVE_PATH_PARTS) or low.startswith("security.users"):
            cur = (sanitized_config({"users": cur}).get("users", "••••••••")
                   if low == "security.users" else "•••••••• (скрыто)")
        return json.dumps({"path": path, "value": cur}, ensure_ascii=False, indent=2)

    def _syntax_check(self, args: dict) -> str:
        paths = args.get("paths")
        files: list[Path] = []
        if paths:
            for raw in paths[:40]:
                p = _resolve(self.root, str(raw))
                if p.suffix.lower() == ".py" and p.is_file():
                    files.append(p)
        else:
            for p in _iter_source_files(self.root, self.root):
                if p.suffix.lower() == ".py":
                    files.append(p)
        if not files:
            return "Python-файлов для проверки нет."
        failed = []
        for p in files:
            try:
                ast.parse(p.read_text(encoding="utf-8"), filename=str(p))
            except Exception as exc:  # noqa: BLE001
                failed.append(f"{p.relative_to(self.root).as_posix()}: {type(exc).__name__}: {exc}")
        if failed:
            return "Синтаксис НЕ пройден:\n" + "\n".join(failed)
        return f"Python-синтаксис в порядке: {len(files)} файл(ов)."

    def _run_tests(self, args: dict) -> str:
        ignore = shutil.ignore_patterns(
            "data", "logs", "downloads", ".venv", "venv", ".git", ".idea", ".kotlin",
            "__pycache__", "*.pyc", "config.yaml", ".test-tmp", "dist", "build",
        )
        tmp = Path(tempfile.mkdtemp(prefix="vhs_ai_tests_"))
        copy_root = tmp / "project"
        try:
            shutil.copytree(self.root, copy_root, ignore=ignore, symlinks=False)
            env = dict(os.environ)
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            try:
                proc = subprocess.run(
                    [sys.executable, "-X", "utf8", "-m", "unittest", "discover", "-s", "tests"],
                    cwd=str(copy_root), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, encoding="utf-8", errors="replace", timeout=120,
                )
                output = redact_text(proc.stdout or "", 14_000)
                tail = output[-6500:]
                status = "Успешно" if proc.returncode == 0 else "ЕСТЬ ОШИБКИ"
                return f"Изолированные тесты: {status} (exit={proc.returncode}).\n{tail}"
            except subprocess.TimeoutExpired as exc:
                out = exc.stdout or ""
                if isinstance(out, bytes):
                    out = out.decode("utf-8", "replace")
                return "Тесты не уложились в 120с (timeout).\n" + redact_text(out[-2000:])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def _list_backups(self, args: dict) -> str:
        backups = list_backups(12, self.root)
        if not backups:
            return "Резервных копий пока нет."
        lines = []
        for b in backups:
            files = ", ".join(f["path"] for f in b.get("files", []))
            lines.append(f"{b.get('id')} · {b.get('created_at')} · {b.get('actor')} · {b.get('kind')} · {files} · {b.get('note','')}")
        return "\n".join(lines)

    # -------------------------- mutations --------------------------
    def _write_content(self, args: dict, *, replace_only_old: str | None = None) -> ToolOutcome:
        raw = str(args.get("path") or "")
        reason = str(args.get("reason") or "").strip()
        if not reason:
            raise ToolError("Укажите reason — зачем изменяется файл.")
        p = _resolve(self.root, raw, for_write=True)
        old_existed = p.is_file()
        old_text = p.read_text(encoding="utf-8") if old_existed else None
        if old_existed and old_text is None:
            raise ToolError("Не удалось прочитать исходный файл.")
        if replace_only_old is not None:
            if not old_existed:
                raise ToolError("edit_file работает только с существующим файлом.")
            old_text = old_text or ""
            needle = str(args.get("old_text") or "")
            if not needle:
                raise ToolError("old_text не должен быть пустым.")
            count = old_text.count(needle)
            if count != 1:
                raise ToolError(f"old_text должен встречаться ровно один раз; найдено {count}. Добавьте контекст.")
            text = old_text.replace(needle, str(args.get("new_text") or ""), 1)
            if text == old_text:
                raise ToolError("Новый текст совпадает со старым — изменение не нужно.")
        else:
            text = args.get("content")
            if not isinstance(text, str) or not text.strip():
                raise ToolError("content должен быть непустой текстовой строкой.")
            if old_existed and text == old_text:
                raise ToolError("Содержимое не изменилось.")
        if len(text) > MAX_WRITE_CHARS:
            raise ToolError(f"Слишком большой файл для записи моделью: {len(text)} > {MAX_WRITE_CHARS} символов.")
        _validate_content(p, text)
        rel = p.relative_to(self.root).as_posix()
        with _lock:
            backup_id = make_backup([p], actor=self.actor,
                                    kind="edit_file" if replace_only_old is not None else "write_file",
                                    note=reason, root=self.root)
            try:
                _atomic_write(p, text)
            except Exception as exc:  # noqa: BLE001
                raise ToolError(f"Запись не удалась: {exc}") from None
            append_audit(self.actor, "edit_file" if replace_only_old is not None else "write_file",
                         f"{rel}: {reason}", {
                             "path": rel, "backup_id": backup_id,
                             "old_bytes": len((old_text or "").encode("utf-8")),
                             "new_bytes": len(text.encode("utf-8")),
                             "created": not old_existed,
                         }, root=self.root)
        action = "Изменён" if old_existed else "Создан"
        self._last_changed = True
        return ToolOutcome(
            name="edit_file" if replace_only_old is not None else "write_file", ok=True,
            summary=f"{action} {rel} · бэкап {backup_id}",
            model_text=json.dumps({
                "ok": True, "path": rel, "action": "edited" if old_existed else "created",
                "bytes": len(text.encode("utf-8")), "backup_id": backup_id,
                "validation": "syntax ok" if p.suffix.lower() in (".py", ".html", ".json", ".yaml", ".yml") else "written",
                "next": "Запустите syntax_check/run_tests. Для применения Python-кода нужен restart_platform.",
            }, ensure_ascii=False),
            backup_id=backup_id, changed=[rel], restart_required=True,
        )

    def _set_config(self, args: dict) -> ToolOutcome:
        path = str(args.get("path") or "").strip()
        reason = str(args.get("reason") or "").strip()
        if not reason:
            raise ToolError("Укажите reason для изменения настройки.")
        if not re.fullmatch(r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)*", path) or len(path) > 120:
            raise ToolError("Некорректный точечный путь настройки.")
        parts = path.split(".")
        low_parts = [p.lower() for p in parts]
        if low_parts[0] in _FORBIDDEN_PREFIXES:
            raise ToolError("Настройки AI и security изменяются только администратором в UI, не моделью.")
        if path in _FORBIDDEN_EXACT or any(p in _SENSITIVE_PATH_PARTS for p in low_parts):
            raise ToolError("Этот путь/секрет защищён от изменения моделью.")
        cur: Any = config.data
        old: Any = None
        for part in parts:
            if not isinstance(cur, dict) or part not in cur:
                raise ToolError(f"Настройка не найдена: {path}. Новые ключи задавать нельзя, только менять существующие.")
            cur = cur[part]
        old = cur
        raw_value = args.get("value")
        if isinstance(raw_value, str):
            try:
                new_value = json.loads(raw_value)
            except (ValueError, TypeError):
                new_value = raw_value
        else:
            new_value = raw_value
        # Conservative type/range validation.
        if isinstance(old, bool):
            if not isinstance(new_value, bool):
                raise ToolError("Для этой настройки нужно булево значение true/false.")
        elif isinstance(old, (int, float)) and not isinstance(old, bool):
            if isinstance(new_value, bool) or not isinstance(new_value, (int, float)):
                raise ToolError("Для этой настройки нужно число.")
            if isinstance(old, int) and isinstance(new_value, float) and not new_value.is_integer():
                raise ToolError("Для этой настройки нужно целое число.")
        elif isinstance(old, str) and not isinstance(new_value, str):
            raise ToolError("Для этой настройки нужна строка.")
        elif isinstance(old, list) and not isinstance(new_value, list):
            raise ToolError("Для этой настройки нужен JSON-массив.")
        elif isinstance(old, dict) and not isinstance(new_value, dict):
            raise ToolError("Для этой настройки нужен JSON-объект.")
        if path in ("server.port", "viewer.port", "discovery.port") and not (1 <= int(new_value) <= 65535):
            raise ToolError("Порт должен быть в диапазоне 1..65535.")
        if path == "server.threads" and not (1 <= int(new_value) <= 64):
            raise ToolError("server.threads должен быть 1..64.")
        if path == "limits.max_running_channels" and not (0 <= int(new_value) <= 500):
            raise ToolError("Лимит каналов должен быть 0..500.")
        if path == "on_demand.idle_timeout_sec" and not (1 <= float(new_value) <= 86400):
            raise ToolError("idle_timeout_sec должен быть 1..86400 секунд.")
        if path == "on_demand.poll_interval_sec" and not (0.1 <= float(new_value) <= 60):
            raise ToolError("poll_interval_sec должен быть 0.1..60.")
        if path == "server.host" and not re.fullmatch(r"[0-9A-Za-z.:\-]+", str(new_value)):
            raise ToolError("Некорректный host.")
        cfg_path = Path(config.path).resolve()
        try:
            cfg_rel = cfg_path.relative_to(self.root)
        except ValueError:
            raise ToolError("config.yaml находится вне рабочего каталога платформы.") from None
        restart_required = not any(path == fixed or path.startswith(fixed + ".") for fixed in _IMMEDIATE_PREFIXES)
        with _lock:
            backup_id = make_backup([cfg_path], actor=self.actor, kind="set_config", note=reason, root=self.root)
            previous_bytes = cfg_path.read_bytes()
            try:
                config.set(*parts, value=new_value)
                config.load()
            except Exception as exc:  # noqa: BLE001
                try:
                    cfg_path.write_bytes(previous_bytes)
                    config.load()
                except Exception:  # noqa: BLE001
                    pass
                raise ToolError(f"Не удалось сохранить настройку: {exc}") from None
            append_audit(self.actor, "set_config", f"{path}: {reason}", {
                "path": path, "old": sanitized_config({"v": old}).get("v"),
                "new": sanitized_config({"v": new_value}).get("v"),
                "backup_id": backup_id, "restart_required": restart_required,
            }, root=self.root)
        return ToolOutcome(
            name="set_config", ok=True,
            summary=f"{path}: {old!r} → {new_value!r} · бэкап {backup_id}",
            model_text=json.dumps({
                "ok": True, "path": path, "old": old, "new": new_value,
                "backup_id": backup_id, "restart_required": restart_required,
            }, ensure_ascii=False),
            backup_id=backup_id, changed=[str(cfg_rel).replace(os.sep, "/")],
            restart_required=restart_required,
        )

    def _restore_backup(self, args: dict) -> ToolOutcome:
        reason = str(args.get("reason") or "").strip()
        if not reason:
            raise ToolError("Укажите reason для отката.")
        result = restore_backup(str(args.get("backup_id") or ""), self.actor, root=self.root, reason=reason)
        return ToolOutcome(
            name="restore_backup", ok=True,
            summary=f"Откат {result['restored_from']} · страховочная копия {result['safety_backup']}",
            model_text=json.dumps({"ok": True, **result}, ensure_ascii=False),
            backup_id=result["safety_backup"], changed=result["files"],
            restart_required=bool(result["restart_required"]),
        )

    def execute(self, name: str, args: dict | None, allow_changes: bool) -> ToolOutcome:
        args = args if isinstance(args, dict) else {}
        allowed = {s["name"] for s in self.specs(allow_changes)}
        if name not in allowed:
            return ToolOutcome(
                name, False, f"Инструмент {name!r} недоступен в текущем режиме.",
                f"ОШИБКА: инструмент {name!r} недоступен в текущем режиме.",
            )
        if args.get("_parse_error"):
            raise ToolError(f"Некорректные JSON-аргументы инструмента: {args.get('_parse_error')}.")
        try:
            if name == "diagnose_system":
                return ToolOutcome(name, True, "Локальная диагностика выполнена", self._diagnose(args)[:14_000])
            if name == "list_files":
                return ToolOutcome(name, True, f"Список файлов {args.get('path') or '.'}", self._list_files(args))
            if name == "read_file":
                out = self._read_file(args)
                return ToolOutcome(name, True, f"Прочитан {args.get('path')}", out)
            if name == "search_code":
                out = self._search_code(args)
                count = out.count("\n") + 1 if out.startswith(tuple(f.name for f in [Path('x.py')])) else 0
                return ToolOutcome(name, True, f"Поиск {str(args.get('query'))[:70]!r}", out)
            if name == "get_config":
                return ToolOutcome(name, True, f"Конфигурация {args.get('path') or '(вся)'}", self._get_config(args))
            if name == "syntax_check":
                out = self._syntax_check(args)
                return ToolOutcome(name, "НЕ пройден" not in out, out.splitlines()[0], out)
            if name == "run_tests":
                out = self._run_tests(args)
                ok = out.startswith("Изолированные тесты: Успешно")
                # Extract "Ran N tests" / OK for the compact UI step.
                m = re.search(r"Ran (\d+) tests?", out)
                summary = f"Изолированные тесты: {m.group(1)} шт. — {'OK' if ok else 'есть ошибки'}"
                return ToolOutcome(name, ok, summary, out)
            if name == "list_backups":
                return ToolOutcome(name, True, "Список резервных копий", self._list_backups(args))
            if not allow_changes:
                raise ToolError("Изменения запрещены администратором (режим только чтение).")
            if name == "edit_file":
                return self._write_content(args, replace_only_old="yes")
            if name == "write_file":
                return self._write_content(args)
            if name == "set_config":
                return self._set_config(args)
            if name == "restore_backup":
                return self._restore_backup(args)
            if name == "restart_platform":
                reason = str(args.get("reason") or "применить изменения").strip()
                if platform.system() != "Linux" or not Path("/run/systemd/system").is_dir():
                    raise ToolError("Перезапуск сервиса через systemd доступен только в Linux-развёртывании.")
                self.restart_requested = True
                append_audit(self.actor, "restart_requested", f"Запланирован перезапуск: {reason}", {}, root=self.root)
                return ToolOutcome(
                    name, True, "Перезапуск будет запланирован после ответа ассистента",
                    "Перезапуск принят к исполнению после завершения этого ответа модели. Не вызывай инструмент повторно.",
                    restart_required=True,
                )
            raise ToolError("Инструмент не реализован.")
        except ToolError as exc:
            append_audit(self.actor, "tool_rejected", f"{name}: {exc}", {"tool": name}, root=self.root)
            return ToolOutcome(name, False, f"Отклонено: {exc}", f"ОШИБКА: {exc}")
        except (ValueError, TypeError, KeyError) as exc:
            return ToolOutcome(name, False, f"Ошибка аргументов: {exc}", f"ОШИБКА аргументов: {type(exc).__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001
            return ToolOutcome(name, False, f"Ошибка инструмента: {type(exc).__name__}: {exc}",
                               f"ОШИБКА инструмента: {type(exc).__name__}: {redact_text(exc)}")


def reset_restart_timer_for_tests() -> None:
    global _restart_timer
    _restart_timer = None


def schedule_platform_restart(actor: str, reason: str = "", delay: float = 2.5) -> bool:
    """Schedule SIGTERM after the HTTP response has had time to flush.

    systemd unit has Restart=always/RestartSec=4; config/logs/DB persist.
    Returns False if a restart was already scheduled.
    """
    global _restart_timer
    if platform.system() != "Linux" or not Path("/run/systemd/system").is_dir():
        raise ToolError("Перезапуск сервиса доступен только в systemd Linux-развёртывании.")
    with _lock:
        if _restart_timer is not None and _restart_timer.is_alive():
            return False
        append_audit(actor, "restart_scheduled", reason or "Перезапуск сервиса", {"delay_sec": delay})

        def _stop_for_systemd():
            import signal
            try:
                from event_writer import events
                events.info("ai_assistant", f"restart requested by {actor}: {reason}")
            except Exception:  # noqa: BLE001
                pass
            os.kill(os.getpid(), signal.SIGTERM)

        timer = threading.Timer(delay, _stop_for_systemd)
        timer.daemon = True
        _restart_timer = timer
        timer.start()
        return True


def reset_changed_state(tools: AssistantTools) -> None:
    tools._last_changed = False
