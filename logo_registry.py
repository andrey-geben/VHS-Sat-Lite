"""Bundled TV logo catalog and channel-name resolver.

The PNG files come from a pinned snapshot of tv-logo/tv-logos and live inside
the application distribution (``logo_catalog``).  Resolution happens by channel
name on every API request, so adding/renaming a channel does not require an APK
rebuild. Unknown channels simply have no logo and keep their gradient card.
"""
from __future__ import annotations

import json
import re
import threading
from pathlib import Path

from frozen_utils import RESOURCE_ROOT

CATALOG_DIR = RESOURCE_ROOT / "logo_catalog"
PNG_DIR = CATALOG_DIR / "png"
CATALOG_PATH = CATALOG_DIR / "catalog.json"

_lock = threading.Lock()
_cache_key: tuple[str, int] | None = None
_aliases: dict[str, str] = {}


def _normalize(name: str) -> str:
    s = str(name or "").strip().casefold().replace("ё", "е")
    return re.sub(r"[^a-zа-я0-9+]+", "", s)


def _variants(name: str) -> list[str]:
    base = _normalize(name)
    if not base:
        return []
    out = [base]
    for suffix in ("ultrahd", "fullhd", "fhd", "uhd", "hevc", "h265", "4k", "hd"):
        if base.endswith(suffix) and len(base) > len(suffix):
            out.append(base[: -len(suffix)])
    return list(dict.fromkeys(out))


def _load_aliases() -> dict[str, str]:
    global _cache_key, _aliases
    try:
        st = CATALOG_PATH.stat()
        key = (str(CATALOG_PATH), st.st_mtime_ns)
    except OSError:
        return {}
    with _lock:
        if key == _cache_key:
            return _aliases
        try:
            data = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        mapping: dict[str, str] = {}
        for rel, names in (data.get("aliases") or {}).items():
            if not (PNG_DIR / rel).is_file():
                continue
            for name in names or []:
                for variant in _variants(name):
                    mapping.setdefault(variant, rel)
        _aliases = mapping
        _cache_key = key
        return _aliases


def resolve_logo_url(name: str) -> str | None:
    """Return a same-origin viewer URL for a channel's bundled PNG, if known."""
    mapping = _load_aliases()
    for variant in _variants(name):
        rel = mapping.get(variant)
        if rel and (PNG_DIR / rel).is_file():
            return "/logos/" + rel
    return None


def catalog_info() -> dict:
    """Metadata for diagnostics/tests (source revision and file count)."""
    try:
        data = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
        return {
            "source": data.get("source") or {},
            "files": len(data.get("files") or {}),
            "aliases": len(data.get("aliases") or {}),
        }
    except (OSError, ValueError):
        return {"source": {}, "files": 0, "aliases": 0}
