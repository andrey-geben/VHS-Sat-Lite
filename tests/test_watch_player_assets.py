"""Regression guards for the browser watch player.

Desktop Chrome advertises native HLS as "maybe" but cannot play it. The player
must prefer MSE/hls.js (vendored locally, no internet dependency) and only use
native HLS as a fallback. Also keep audible autoplay fallback and the rule that
the web screensaver never covers actively playing video.
"""
from __future__ import annotations

import hashlib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class WatchPlayerAssetsTest(unittest.TestCase):
    def test_hls_library_is_vendored_and_pinned(self):
        asset = ROOT / "static" / "hls.min.js"
        raw = asset.read_bytes()
        self.assertEqual(len(raw), 413952)
        self.assertEqual(hashlib.sha256(raw).hexdigest(), "a91c218fd92b39c2c929b1a08400bc8e85df34a5d474dece920103a2c51675df")
        self.assertTrue(raw.startswith(b"!function t(e)"))
        license_text = (ROOT / "static" / "hls.LICENSE.txt").read_text(encoding="utf-8")
        self.assertIn("Apache License", license_text)
        self.assertIn("Dailymotion", license_text)

    def test_player_loads_local_hls_js_before_native_fallback(self):
        html = (ROOT / "templates" / "watch_player.html").read_text(encoding="utf-8")
        self.assertIn('/static/hls.min.js?v=1.5.15', html)
        self.assertNotIn("cdn.jsdelivr.net", html)
        hls_branch = html.index("if (window.Hls && Hls.isSupported())")
        native_branch = html.index("else if (video.canPlayType('application/vnd.apple.mpegurl'))")
        self.assertLess(hls_branch, native_branch)
        self.assertIn("NotAllowedError", html)
        self.assertIn("video.muted = true", html)

    def test_web_screensaver_skips_active_playback(self):
        html = (ROOT / "templates" / "watch_player.html").read_text(encoding="utf-8")
        idx = html.index("function startScreensaverWatcher()")
        block = html[idx:idx + 800]
        self.assertIn("if (!video.paused && !video.ended && video.readyState >= 2)", block)
        self.assertIn("lastActivityAt = Date.now();", block)
        self.assertLess(block.index("!video.paused"), block.index("showScreensaver();"))

    def test_fullscreen_button_targets_player_wrapper_with_overlays(self):
        html = (ROOT / "templates" / "watch_player.html").read_text(encoding="utf-8")
        for needle in (
            'id="fullscreen-btn"', 'id="fullscreen-label"',
            'class="player-control-btn"', "Во весь экран",
        ):
            self.assertIn(needle, html)
        self.assertIn("playerWrap.requestFullscreen({ navigationUI: 'hide' })", html)
        self.assertIn("nativeFullscreenElement() === playerWrap", html)
        self.assertIn("document.exitFullscreen()", html)
        self.assertIn("pseudo-fullscreen", html)
        self.assertIn("video.webkitEnterFullscreen()", html)
        self.assertIn("fullscreenchange", html)
        self.assertIn("webkitfullscreenchange", html)
        # The video element alone must not be used first: the wrapper contains
        # channel menu/info/toasts and they need to stay available in fullscreen.
        self.assertNotIn("await video.requestFullscreen", html)

    def test_fullscreen_hotkey_and_escape_do_not_conflict_with_menu_or_navigation(self):
        html = (ROOT / "templates" / "watch_player.html").read_text(encoding="utf-8")
        self.assertIn("F во весь экран", html)
        self.assertIn("e.code === 'KeyF'", html)
        self.assertIn("!menuOpen && fsKey", html)
        self.assertIn("exitFullscreen();", html)
        # Existing Esc/Back and menu search behavior remain present.
        self.assertIn("if (action === 'back')", html)
        self.assertIn("handleSearchChar(action.slice(7))", html)
        self.assertIn("loadChannel(ch.id);", html)

    def test_fullscreen_css_fills_viewport_and_styles_button(self):
        css = (ROOT / "static" / "watch.css").read_text(encoding="utf-8")
        for needle in (
            ".player-control-btn", ".player-wrap:fullscreen",
            "width: 100vw; height: 100vh", "object-fit: contain",
            ".player-wrap::backdrop", "pseudo-fullscreen",
        ):
            self.assertIn(needle, css)
        self.assertIn(".player-control-btn .icon-exit { display: none; }", css)
        self.assertIn(".player-control-btn.is-fullscreen .icon-exit { display: block; }", css)


if __name__ == "__main__":
    unittest.main()
