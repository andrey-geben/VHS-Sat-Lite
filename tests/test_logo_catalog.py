"""Integrity and matching tests for the bundled tv-logos snapshot."""
from __future__ import annotations

import hashlib
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import logo_registry  # noqa: E402


class LogoCatalogTest(unittest.TestCase):
    def test_pinned_catalog_files_exist_and_hashes_match(self):
        info = logo_registry.catalog_info()
        self.assertEqual(info["files"], 88)
        self.assertEqual(info["source"]["snapshot_commit"], "d32e347bb7c4c640dceec23957802ad9182f58a6")
        self.assertEqual(info["source"]["repository"], "https://github.com/tv-logo/tv-logos")
        data = __import__("json").loads(logo_registry.CATALOG_PATH.read_text(encoding="utf-8"))
        for rel, meta in data["files"].items():
            with self.subTest(rel=rel):
                path = logo_registry.PNG_DIR / rel
                raw = path.read_bytes()
                self.assertTrue(raw.startswith(b"\x89PNG\r\n\x1a\n"))
                self.assertEqual(hashlib.sha256(raw).hexdigest(), meta["sha256"])
                self.assertEqual(len(raw), meta["bytes"])
                self.assertGreaterEqual(meta["width"], 100)
                self.assertGreaterEqual(meta["height"], 20)

    def test_channel_names_resolve_to_local_logo_urls(self):
        expected = {
            "Первый канал": "/logos/russia/channel-one-ru.png",
            "Первый канал HD": "/logos/russia/channel-one-ru.png",
            "НТВ": "/logos/russia/ntv-ru.png",
            "нтв hd": "/logos/russia/ntv-ru.png",
            "Матч ТВ": "/logos/russia/match-ru.png",
            "МАТЧ! ИГРА HD": "/logos/russia/match-igra-ru.png",
            "viju+ Sport": "/logos/russia/viju-plus-sport-ru.png",
            "  viju TV1000 русское  ": "/logos/russia/viju-tv1000-russkoe-ru.png",
            "Fashion TV": "/logos/international/fashion-tv-int.png",
            "Extreme Sports HD": "/logos/international/extreme-sports-channel-int.png",
            "RT Documentary HD": "/logos/international/rt-documentary-int.png",
            "365 Дней": "/logos/russia/365-dney-ru.png",
        }
        for name, url in expected.items():
            with self.subTest(name=name):
                self.assertEqual(logo_registry.resolve_logo_url(name), url)

    def test_unknown_or_ambiguous_channel_gets_no_logo(self):
        for name in ("Россия 1", "РЕН ТВ", "Звезда", "Т-free канал", "", None):
            with self.subTest(name=name):
                self.assertIsNone(logo_registry.resolve_logo_url(name))

    def test_catalog_is_much_larger_than_current_grid(self):
        # The whole Russian directory is bundled so new/renamed channels can
        # start using a logo without fetching anything at runtime.
        self.assertEqual(len(list((logo_registry.PNG_DIR / "russia").glob("*.png"))), 85)
        self.assertEqual(len(list((logo_registry.PNG_DIR / "international").glob("*.png"))), 3)


if __name__ == "__main__":
    unittest.main()
