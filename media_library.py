"""Safe server-side media library for folder channels.

The admin UI can browse/create subfolders inside one managed library root and
upload videos into a selected folder. Only authenticated admin routes use this
module. User-controlled names never become paths outside the root.
"""
from __future__ import annotations

import os
import re
import shutil
import threading
import unicodedata
import uuid
from pathlib import Path

from channel_utils import humanize_size
from config import config
from frozen_utils import APP_ROOT

# Tests override this to keep the real application tree untouched.
BASE_DIR = APP_ROOT

VIDEO_EXTENSIONS = frozenset({
    ".mp4", ".mkv", ".avi", ".ts", ".mov", ".m4v", ".webm",
    ".mpg", ".mpeg", ".wmv", ".flv",
})
MAX_FILES_PER_UPLOAD = 20
_WRITE_LOCK = threading.Lock()
_CHUNK = 1024 * 1024


class MediaLibraryError(ValueError):
    """A user-facing validation error for media browsing/uploading."""


def library_root() -> Path:
    raw = str(config.get("local_media", "root", default="media") or "media").strip()
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = BASE_DIR / p
    p = p.resolve()
    p.mkdir(parents=True, exist_ok=True)
    return p


def _is_inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (OSError, ValueError):
        return False


def relative_to_root(folder: str | Path | None) -> str | None:
    """Return POSIX relative path inside the library, or None if outside."""
    if not folder:
        return ""
    try:
        rel = Path(folder).resolve().relative_to(library_root())
    except (OSError, ValueError):
        return None
    return "" if rel == Path(".") else rel.as_posix()


def resolve_relative(rel: str | None) -> Path:
    """Resolve a browser-supplied library-relative path without escaping root."""
    root = library_root()
    raw = str(rel or "").strip().replace("\\", "/")
    if "\x00" in raw:
        raise MediaLibraryError("Недопустимый путь")
    parts = [part for part in raw.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise MediaLibraryError("Выход за пределы медиатеки запрещён")
    candidate = root.joinpath(*parts).resolve()
    if not _is_inside(candidate, root):
        raise MediaLibraryError("Выход за пределы медиатеки запрещён")
    if not candidate.is_dir():
        raise MediaLibraryError("Папка не найдена")
    return candidate


def _video_count(folder: Path) -> tuple[int, int]:
    count = total = 0
    try:
        for f in folder.iterdir():
            if f.is_file() and not f.is_symlink() and f.suffix.lower() in VIDEO_EXTENSIONS:
                try:
                    total += f.stat().st_size
                    count += 1
                except OSError:
                    pass
    except OSError:
        pass
    return count, total


def browse(rel: str | None = "") -> dict:
    root = library_root()
    current = resolve_relative(rel)
    dirs = []
    try:
        children = sorted(current.iterdir(), key=lambda p: p.name.casefold())
    except OSError as exc:
        raise MediaLibraryError(f"Не удалось прочитать папку: {exc}") from exc
    for child in children:
        if child.name.startswith(".") or child.is_symlink() or not child.is_dir():
            continue
        resolved = child.resolve()
        if not _is_inside(resolved, root):
            continue
        direct_count, _ = _video_count(resolved)
        dirs.append({
            "name": child.name,
            "rel": relative_to_root(resolved) or "",
            "video_count": direct_count,
        })

    videos = []
    total_count = total_size = 0
    for f in children:
        if f.name.startswith(".") or f.is_symlink() or not f.is_file():
            continue
        if f.suffix.lower() not in VIDEO_EXTENSIONS:
            continue
        try:
            size = f.stat().st_size
        except OSError:
            continue
        total_count += 1
        total_size += size
        if len(videos) < 100:
            videos.append({"name": f.name, "size": humanize_size(size), "bytes": size})
    videos.sort(key=lambda item: item["name"].casefold())
    rel_current = relative_to_root(current) or ""
    parent = None
    if current != root:
        parent = relative_to_root(current.parent)
    return {
        "root": str(root),
        "path": str(current),
        "rel": rel_current,
        "parent": parent,
        "dirs": dirs,
        "videos": videos,
        "video_count": total_count,
        "video_size": humanize_size(total_size),
    }


def mkdir(rel: str | None, name: str) -> dict:
    parent = resolve_relative(rel)
    folder_name = str(name or "").strip()
    if not folder_name:
        raise MediaLibraryError("Введите имя новой папки")
    if len(folder_name) > 100:
        raise MediaLibraryError("Имя папки слишком длинное (максимум 100 символов)")
    if folder_name.startswith("."):
        raise MediaLibraryError("Имя папки не может начинаться с точки")
    if any(ord(ch) < 32 or ch in '/\\:*?"<>|' for ch in folder_name):
        raise MediaLibraryError('Имя папки содержит недопустимые символы: / \\ : * ? " < > |')
    if folder_name in (".", ".."):
        raise MediaLibraryError("Недопустимое имя папки")
    target = (parent / folder_name).resolve()
    if not _is_inside(target, library_root()) or target.parent != parent.resolve():
        raise MediaLibraryError("Недопустимое имя папки")
    try:
        target.mkdir(mode=0o755)
    except FileExistsError as exc:
        raise MediaLibraryError(f"Папка «{folder_name}» уже существует") from exc
    except OSError as exc:
        raise MediaLibraryError(f"Не удалось создать папку: {exc}") from exc
    return {"rel": relative_to_root(target) or "", "path": str(target), "name": folder_name}


def ensure_upload_folder(folder: str | None) -> Path:
    """Folder must be an existing directory inside the managed library."""
    root = library_root()
    raw = str(folder or "").strip()
    if not raw:
        raise MediaLibraryError("Сначала выберите папку для видео")
    try:
        target = Path(raw).expanduser().resolve()
    except OSError as exc:
        raise MediaLibraryError(f"Недопустимый путь: {exc}") from exc
    if not target.is_dir():
        raise MediaLibraryError(f"Папка не найдена: {raw}")
    if not _is_inside(target, root):
        raise MediaLibraryError(
            f"Загружать видео можно только в папки медиатеки сервера: {root}"
        )
    return target


def video_extensions_for(channel: dict) -> set[str]:
    configured = {
        "." + part.strip().lower().lstrip(".")
        for part in (channel.get("file_extensions") or "").split(",")
        if part.strip()
    }
    return configured & VIDEO_EXTENSIONS


def clean_video_filename(filename: str, allowed_extensions: set[str]) -> str:
    s = unicodedata.normalize("NFC", str(filename or ""))
    s = s.replace("\\", "/").rsplit("/", 1)[-1]
    s = "".join(ch for ch in s if ord(ch) >= 32 and ch != "\x7f")
    s = re.sub(r'[<>:"/\\|?*]', "_", s).strip().strip(".")
    path = Path(s)
    ext = path.suffix.lower()
    stem = path.stem.strip().strip(".")
    if not stem or not ext:
        raise MediaLibraryError("Недопустимое имя файла")
    if ext not in allowed_extensions:
        raise MediaLibraryError(
            "Формат файла не разрешён для этого канала. Допустимо: "
            + ", ".join(sorted(allowed_extensions))
        )
    stem = stem[:160].rstrip()
    if not stem:
        raise MediaLibraryError("Недопустимое имя файла")
    return stem + ext


def max_upload_bytes() -> int:
    try:
        mb = int(config.get("local_media", "max_upload_mb", default=32768))
    except (TypeError, ValueError):
        mb = 32768
    return max(1, mb) * 1024 * 1024


def max_request_bytes() -> int:
    # Small reserve for multipart boundaries and ordinary form fields.
    return max_upload_bytes() + 64 * 1024 * 1024


def max_upload_label() -> str:
    return humanize_size(max_upload_bytes()).replace("GB", "ГБ").replace("MB", "МБ")


def _unique_destination(folder: Path, filename: str) -> Path:
    p = Path(filename)
    stem, ext = p.stem, p.suffix
    candidate = folder / filename
    counter = 1
    while os.path.lexists(candidate):
        candidate = folder / f"{stem} ({counter}){ext}"
        counter += 1
        if counter > 9999:
            raise MediaLibraryError("Слишком много файлов с одинаковым именем")
    return candidate


def _store_one(file_storage, folder: Path, cleaned_name: str, max_bytes: int) -> tuple[Path, int]:
    part = folder / f".upload-{uuid.uuid4().hex}.part"
    total = 0
    try:
        stream = file_storage.stream
        try:
            stream.seek(0)
        except (AttributeError, OSError):
            pass
        with part.open("xb") as out:
            while True:
                chunk = stream.read(_CHUNK)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise MediaLibraryError(
                        f"Загрузка превышает допустимый размер ({max_upload_label()})"
                    )
                out.write(chunk)
        if total <= 0:
            raise MediaLibraryError(f"Файл «{cleaned_name}» пуст")
        with _WRITE_LOCK:
            destination = _unique_destination(folder, cleaned_name)
            os.replace(part, destination)
        return destination, total
    except Exception:
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def store_uploads(files, folder: Path, allowed_extensions: set[str]) -> list[dict]:
    """Save a batch. All files are validated first; partial batch is rolled back."""
    files = [f for f in files if f is not None and getattr(f, "filename", "")]
    if not files:
        raise MediaLibraryError("Файл не выбран")
    if len(files) > MAX_FILES_PER_UPLOAD:
        raise MediaLibraryError(
            f"За одну загрузку можно передать не более {MAX_FILES_PER_UPLOAD} файлов"
        )
    if not allowed_extensions:
        raise MediaLibraryError(
            "В настройках расширений канала нет поддерживаемых видеоформатов"
        )
    folder = Path(folder).resolve()
    if not folder.is_dir():
        raise MediaLibraryError("Папка назначения не найдена")
    cleaned_names = [clean_video_filename(f.filename, allowed_extensions) for f in files]
    budget = max_upload_bytes()
    saved: list[tuple[Path, int]] = []
    try:
        for file_storage, cleaned in zip(files, cleaned_names):
            remaining = budget - sum(size for _, size in saved)
            if remaining <= 0:
                raise MediaLibraryError(
                    f"Загрузка превышает допустимый размер ({max_upload_label()})"
                )
            dest, size = _store_one(file_storage, folder, cleaned, remaining)
            saved.append((dest, size))
    except Exception:
        for path, _ in saved:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        raise
    return [{"name": p.name, "path": str(p), "bytes": size} for p, size in saved]


def free_bytes(folder: Path) -> int:
    try:
        return shutil.disk_usage(folder).free
    except OSError:
        return 0
