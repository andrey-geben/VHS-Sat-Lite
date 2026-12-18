#!/usr/bin/env python3
"""Fetch a pinned tv-logo/tv-logos snapshot into src/logo_catalog.

Kept in the distribution so the bundled PNG catalog and aliases can be refreshed
without rewriting the application. Original repo: https://github.com/tv-logo/tv-logos
The logos are trademarks of their owners; see SOURCE_README.md / ATTRIBUTION.md.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import pathlib
import shutil
import urllib.request
from datetime import datetime, timezone

from PIL import Image

API = "https://api.github.com/repos/tv-logo/tv-logos"
RAW = "https://raw.githubusercontent.com/tv-logo/tv-logos"
REPO = "tv-logo/tv-logos"
EXTRAS = [
    "countries/international/extreme-sports-channel-int.png",
    "countries/international/fashion-tv-int.png",
    "countries/international/rt-documentary-int.png",
]

# Deliberately explicit aliases: only transmit a logo when the identity is clear.
# Keys are paths relative to countries/<dirname>/ or the full origin for extras.
ALIASES: dict[str, list[str]] = {
    "russia/2x2-ru.png": ["2x2", "2х2"],
    "russia/365-dney-ru.png": ["365 Дней", "365 дней", "365 Дней HD"],
    "russia/auto-plus-ru.png": ["Авто Плюс", "Автоплюс", "Авто Плюс HD"],
    "russia/boks-tv-ru.png": ["Бокс ТВ", "Бокс ТВ HD"],
    "russia/bridge-ru.png": ["BRIDGE", "BRIDGE HD"],
    "russia/channel-5-ru.png": ["5 канал", "Пятый канал", "5 канал HD"],
    "russia/channel-one-ru.png": ["Первый канал", "Первый канал HD", "Первый"],
    "russia/che-ru.png": ["ЧЕ", "Че!"],
    "russia/domashniy-ru.png": ["Домашний", "Домашний HD"],
    "russia/fon-music-ru.png": ["FON Music", "FON Music HD"],
    "russia/kanal-disney-ru.png": ["Канал Disney", "Disney", "Disney Channel"],
    "russia/karusel-ru.png": ["Карусель", "Карусель HD"],
    "russia/khl-prime-ru.png": ["KHL Prime", "КХЛ Прайм", "KHL Prime HD"],
    "russia/khl-ru.png": ["KHL", "КХЛ", "KHL HD"],
    "russia/kukhnya-ru.png": ["Кухня ТВ", "Кухня", "Кухня HD"],
    "russia/match-arena-ru.png": ["МАТЧ! АРЕНА", "МАТЧ! АРЕНА HD", "Матч! Арена"],
    "russia/match-boets-ru.png": ["МАТЧ! БОЕЦ", "МАТЧ! БОЕЦ HD", "Матч! Боец"],
    "russia/match-futbol-1-ru.png": ["МАТЧ! ФУТБОЛ 1", "МАТЧ! ФУТБОЛ 1 HD", "Матч! Футбол 1"],
    "russia/match-futbol-2-ru.png": ["МАТЧ! ФУТБОЛ 2", "МАТЧ! ФУТБОЛ 2 HD", "Матч! Футбол 2"],
    "russia/match-futbol-3-ru.png": ["МАТЧ! ФУТБОЛ 3", "МАТЧ! ФУТБОЛ 3 HD", "Матч! Футбол 3"],
    "russia/match-igra-ru.png": ["МАТЧ! ИГРА", "МАТЧ! ИГРА HD", "Матч! Игра"],
    "russia/match-planeta-ru.png": ["МАТЧ! ПЛАНЕТА", "Матч! Планета"],
    "russia/match-premier-ru.png": ["МАТЧ! ПРЕМЬЕР", "Матч! Премьер"],
    "russia/match-ru.png": ["Матч ТВ", "МАТЧ ТВ", "Матч! ТВ", "Матч!", "Матч ТВ HD"],
    "russia/match-strana-ru.png": ["МАТЧ! СТРАНА", "Матч! Страна"],
    "russia/mini-jam-ru.png": ["Mini Jam", "Мини Джем"],
    "russia/muz-tv-ru.png": ["Муз-ТВ", "МУЗ-ТВ", "Муз ТВ"],
    "russia/muzyka-live-ru.png": ["МУЗЫКА LIVE", "Музыка Live", "МУЗЫКА LIVE HD"],
    "russia/nostalgiya-ru.png": ["Ностальгия", "Ностальгия ТВ"],
    "russia/ntv-hit-ru.png": ["НТВ-ХИТ", "НТВ ХИТ", "НТВ-Хит"],
    "russia/ntv-pravo-ru.png": ["НТВ Право", "НТВ-ПРАВО", "НТВ Право HD"],
    "russia/ntv-ru.png": ["НТВ", "НТВ HD"],
    "russia/ntv-serial-ru.png": ["НТВ Сериал", "НТВ-СЕРИАЛ", "НТВ Сериал HD"],
    "russia/ntv-stil-ru.png": ["НТВ Стиль", "НТВ-СТИЛЬ", "НТВ Стиль HD"],
    "russia/otr-ru.png": ["ОТР", "ОТР HD"],
    "russia/pyatnitsa-ru.png": ["Пятница", "Пятница!", "Пятница HD"],
    "russia/russkaya-istoriya-ru.png": ["Русская история"],
    "russia/russkaya-noch-ru.png": ["Русская ночь"],
    "russia/solntse-ru.png": ["Солнце", "Солнце HD"],
    "russia/sts-kids-ru.png": ["СТС Kids", "СТС Kids HD"],
    "russia/sts-love-ru.png": ["СТС Love", "СТС Love HD"],
    "russia/sts-ru.png": ["СТС", "СТС HD"],
    "russia/subbota-ru.png": ["Суббота!", "Суббота", "Суббота HD"],
    "russia/supergeroi-ru.png": ["Супергерои", "СуперГерои"],
    "russia/tnt-music-ru.png": ["ТНТ Music", "ТНТ MUSIC", "ТНТ Музыка"],
    "russia/tnt-ru.png": ["ТНТ", "ТНТ HD"],
    "russia/tnt4-ru.png": ["ТНТ4", "ТНТ4 HD", "ТНТ-4"],
    "russia/tv3_1-ru.png": ["ТВ-3", "ТВ3", "ТВ-3 HD"],
    "russia/viju-explore-ru.png": ["viju Explore", "viju Explore HD"],
    "russia/viju-history-ru.png": ["viju History", "viju History HD"],
    "russia/viju-nature-ru.png": ["viju Nature", "viju Nature HD"],
    "russia/viju-plus-sport-ru.png": ["viju+ Sport", "viju+ Sport HD", "viju Sport"],
    "russia/viju-plus-comedy-ru.png": ["viju+ Comedy"],
    "russia/viju-plus-megahit-ru.png": ["viju+ Megahit"],
    "russia/viju-plus-planet-ru.png": ["viju+ Planet"],
    "russia/viju-plus-premiere-ru.png": ["viju+ Premiere"],
    "russia/viju-plus-serial-ru.png": ["viju+ Serial"],
    "russia/viju-tv1000-action-ru.png": ["viju TV1000 Action", "viju TV1000 Action HD"],
    "russia/viju-tv1000-ru.png": ["viju TV1000", "viju TV1000 HD"],
    "russia/viju-tv1000-russkoe-ru.png": ["viju TV1000 русское", "viju TV1000 русское HD", "viju TV1000 Русское"],
    "russia/viju-tv1000-novella-ru.png": ["viju TV1000 новелла"],
    "russia/zee-tv-ru.png": ["Zee TV", "Зи ТВ"],
    "russia/zhara-ru.png": ["ЖАРА", "ЖАРА HD", "Жара"],
    "russia/zvezda-plus-ru.png": ["Звезда Плюс", "Звезда+", "Звезда Плюс HD"],
    "international/extreme-sports-channel-int.png": ["Extreme Sports", "Extreme Sports Channel", "Extreme Sports HD"],
    "international/fashion-tv-int.png": ["Fashion TV", "FashionTV", "Fashion TV HD"],
    "international/rt-documentary-int.png": ["RT Documentary", "RT Documentary HD", "RTД", "RT Doc"],
}


def fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "VHS-Sat-logo-catalog-sync"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--output", default=str(pathlib.Path(__file__).parent / "src" / "logo_catalog"))
    p.add_argument("--ref", default="main", help="branch/tag/commit; use a commit SHA for a reproducible snapshot")
    args = p.parse_args()
    out = pathlib.Path(args.output).resolve()
    png_root = out / "png"
    out.mkdir(parents=True, exist_ok=True)
    if png_root.exists():
        shutil.rmtree(png_root)
    (png_root / "russia").mkdir(parents=True)
    (png_root / "international").mkdir(parents=True)

    commit = json.loads(fetch(f"https://api.github.com/repos/{REPO}/commits/{args.ref}"))["sha"]
    tree = json.loads(fetch(f"{API}/git/trees/{commit}?recursive=1"))
    relevant = [x["path"] for x in tree["tree"] if x["type"] == "blob" and x["path"].startswith("countries/russia/") and x["path"].lower().endswith(".png")]
    relevant += [x for x in EXTRAS if any(t["path"] == x and t["type"] == "blob" for t in tree["tree"])]
    relevant = sorted(set(relevant))

    def one(origin: str):
        data = fetch(f"{RAW}/{commit}/{origin}")
        if not data.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError(f"not PNG: {origin}")
        with Image.open(__import__("io").BytesIO(data)) as im:
            w, h = im.size
        if origin.startswith("countries/russia/"):
            rel = "russia/" + origin[len("countries/russia/"):]
        else:
            rel = "international/" + origin.rsplit("/", 1)[-1]
        dest = png_root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        return rel, {"origin": origin, "sha256": hashlib.sha256(data).hexdigest(), "width": w, "height": h, "bytes": len(data)}

    files = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        for rel, meta in ex.map(one, relevant):
            files[rel] = meta
    files = dict(sorted(files.items()))
    aliases = {k: v for k, v in sorted(ALIASES.items()) if k in files and v}
    catalog = {
        "schema": 1,
        "source": {
            "repository": "https://github.com/tv-logo/tv-logos",
            "snapshot_commit": commit,
            "russia_origin": "countries/russia",
            "extra_origins": [x for x in EXTRAS if x in relevant],
            "fetched_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "license_note": "Free for personal use; attribution requested on redistribution. Logos are trademarks of broadcasters. See ATTRIBUTION.md and SOURCE_README.md.",
        },
        "files": files,
        "aliases": aliases,
    }
    (out / "catalog.json").write_text(json.dumps(catalog, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    (out / "SOURCE_README.md").write_bytes(fetch(f"{RAW}/{commit}/README.md"))
    print(json.dumps({"commit": commit, "files": len(files), "bytes": sum(x["bytes"] for x in files.values()), "aliases_for_files": len(aliases), "output": str(out)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
