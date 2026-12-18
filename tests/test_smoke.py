"""Smoke tests for VHS-Sat-Lite.

Run:  .venv/Scripts/python.exe -m unittest discover -s tests -v
Тесты используют временную БД и временную папку HLS, реальные данные не трогают.
"""
from __future__ import annotations

import sys
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from werkzeug.datastructures import MultiDict

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import db  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="vhs_test_"))
db.DB_PATH = TMP / "test.db"

import server  # noqa: E402  (импорт после подмены БД)

server.DATA_DIR = TMP / "data"
for _name, _mod in list(sys.modules.items()):
    if _name.startswith("routes."):
        _mod.DATA_DIR = TMP / "data"
server.app.config["TESTING"] = True


class VhsSmokeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = server.app
        # These tests exercise the configured application. Make them independent
        # of whether a real admin already exists in the local config.yaml.
        cls._users_patch = patch.object(type(server.config), "has_users", return_value=True)
        cls._users_patch.start()
        cls.addClassCleanup(cls._users_patch.stop)

    TOKEN = "test-csrf-token"

    def _client(self, admin: bool = True):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["_csrf_token"] = self.TOKEN
            if admin:
                sess["user"] = {"username": "admin", "role": "admin"}
        return client

    def test_setup_cannot_overwrite_admin(self):
        with patch.object(type(server.config), "has_users", return_value=True), \
             patch.object(type(server.config), "set") as set_mock:
            r = self._client(admin=False).post(
                "/setup",
                data={"username": "HACKER", "password": "secret1",
                      "password2": "secret1", "csrf_token": self.TOKEN},
                follow_redirects=False,
            )
        self.assertEqual(r.status_code, 302)
        set_mock.assert_not_called()

    def test_events_limit_is_safe(self):
        client = self._client()
        for url in ("/events?limit=abc", "/events?limit=99999", "/events?limit=-5"):
            self.assertEqual(client.get(url).status_code, 200, url)

    def test_create_channel_defaults(self):
        cid = db.create_channel({
            "name": "TEST-DEFAULTS", "source_type": "folder", "folder": "X",
        })
        try:
            ch = db.get_channel(cid)
            self.assertEqual(ch["rotation"], "random")
            self.assertEqual(ch["reshuffle_on_loop"], 0)
            self.assertEqual(ch["hls_enabled"], 1)
            self.assertEqual(ch["enabled"], 1)
        finally:
            db.delete_channel(cid)

    def test_delete_channel_removes_files(self):
        cid = db.create_channel({
            "name": "TEST-DELETE", "source_type": "folder", "folder": "X",
        })
        hls_dir = server.DATA_DIR / "hls" / str(cid)
        hls_dir.mkdir(parents=True, exist_ok=True)
        (hls_dir / "index.m3u8").write_text("#EXTM3U", encoding="utf-8")
        ticker = server.DATA_DIR / "ticker" / f"{cid}.txt"
        ticker.parent.mkdir(parents=True, exist_ok=True)
        ticker.write_text("test", encoding="utf-8")

        r = self._client().post(f"/channels/{cid}/delete",
                                data={"csrf_token": self.TOKEN},
                                follow_redirects=False)
        self.assertEqual(r.status_code, 302)
        self.assertIsNone(db.get_channel(cid))
        self.assertFalse(hls_dir.exists())
        self.assertFalse(ticker.exists())

    def test_post_without_csrf_rejected(self):
        r = self._client(admin=False).post("/setup", data={
            "username": "x", "password": "secret1", "password2": "secret1",
        })
        self.assertEqual(r.status_code, 400)

    def _make_bulk_channel(self, name: str, source_type: str = "folder") -> int:
        data = {"name": name, "source_type": source_type, "folder": "X"}
        if source_type == "iptv":
            data["stream_url"] = "http://example.invalid/live.m3u8"
        return db.create_channel(data)

    def test_channels_page_has_bulk_start_controls(self):
        cid = self._make_bulk_channel("TEST-BULK-UI")
        try:
            r = self._client().get("/channels")
            self.assertEqual(r.status_code, 200)
            html = r.get_data(as_text=True)
            self.assertIn("Запустить всё", html)
            self.assertIn("Выбрать", html)
            self.assertIn("Запустить выбранное", html)
            self.assertIn('id="ch-bulk-bar"', html)
            self.assertIn('action="/channels/start-all"', html)
            self.assertIn('action="/channels/start-selected"', html)
            self.assertRegex(html, re.compile(
                rf'class="ch-select-box"\s+name="cid"\s+value="{cid}"', re.S))
            self.assertIn('form="bulk-start-form"', html)
        finally:
            db.delete_channel(cid)

    def test_bulk_start_all_respects_current_type_and_skips_running(self):
        first = self._make_bulk_channel("TEST-BULK-ALL-1")
        second = self._make_bulk_channel("TEST-BULK-ALL-2")
        iptv = self._make_bulk_channel("TEST-BULK-ALL-IPTV", "iptv")
        try:
            # second is already running -> Supervisor.start returns False
            with patch.object(server.supervisor, "start",
                              side_effect=lambda ch: ch["id"] != second) as start:
                r = self._client().post("/channels/start-all", data={
                    "csrf_token": self.TOKEN, "type": "folder",
                }, follow_redirects=True)
            self.assertEqual(r.history[0].status_code, 302)
            self.assertIn("/channels?type=folder", r.history[0].headers["Location"])
            called = [call.args[0]["id"] for call in start.call_args_list]
            self.assertCountEqual(called, [first, second])
            self.assertNotIn(iptv, called)
            html = r.get_data(as_text=True)
            self.assertIn("Запущено каналов: 1", html)
            self.assertIn("уже работали: 1", html)
        finally:
            for cid in (first, second, iptv):
                db.delete_channel(cid)

    def test_bulk_start_selected_only_starts_checked_visible_channels(self):
        first = self._make_bulk_channel("TEST-BULK-SEL-1")
        second = self._make_bulk_channel("TEST-BULK-SEL-2")
        iptv = self._make_bulk_channel("TEST-BULK-SEL-IPTV", "iptv")
        try:
            data = MultiDict([
                ("csrf_token", self.TOKEN), ("type", "folder"),
                ("cid", str(second)), ("cid", "999999"),
                ("cid", "junk"), ("cid", str(iptv)), ("cid", str(second)),
            ])
            with patch.object(server.supervisor, "start", return_value=True) as start:
                r = self._client().post("/channels/start-selected", data=data,
                                        follow_redirects=True)
            self.assertEqual(r.history[0].status_code, 302)
            self.assertIn("/channels?type=folder", r.history[0].headers["Location"])
            self.assertEqual([c.args[0]["id"] for c in start.call_args_list], [second])
            self.assertNotEqual(first, second)
            html = r.get_data(as_text=True)
            self.assertIn("Запущено выбранных: 1 из 1", html)
            self.assertIn("пропущено недоступных: 2", html)
        finally:
            for cid in (first, second, iptv):
                db.delete_channel(cid)

    def test_bulk_start_selected_without_selection_is_rejected(self):
        with patch.object(server.supervisor, "start") as start:
            r = self._client().post("/channels/start-selected", data={
                "csrf_token": self.TOKEN,
            }, follow_redirects=True)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Ничего не выбрано", r.get_data(as_text=True))
        start.assert_not_called()

    def test_bulk_start_requires_csrf(self):
        r = self._client(admin=False).post("/channels/start-all", data={})
        self.assertEqual(r.status_code, 400)

    def test_bulk_start_all_respects_concurrency_limit(self):
        first = self._make_bulk_channel("TEST-LIMIT-1")
        second = self._make_bulk_channel("TEST-LIMIT-2")
        third = self._make_bulk_channel("TEST-LIMIT-3")
        previous_limit = server.supervisor.max_channels
        server.supervisor.max_channels = 1
        try:
            with patch.object(server.supervisor, "capacity_reached",
                              side_effect=[False, True, True]), \
                 patch.object(server.supervisor, "start", return_value=True) as start:
                r = self._client().post("/channels/start-all", data={
                    "csrf_token": self.TOKEN,
                }, follow_redirects=True)
            self.assertEqual(r.history[0].status_code, 302)
            self.assertEqual([c.args[0]["id"] for c in start.call_args_list], [first])
            html = r.get_data(as_text=True)
            self.assertIn("Запущено каналов: 1 из 3", html)
            self.assertIn("лимит одновременно работающих 1", html)
            self.assertIn("не запущено 2", html)
        finally:
            server.supervisor.max_channels = previous_limit
            for cid in (first, second, third):
                db.delete_channel(cid)

    def test_single_channel_start_shows_limit_message(self):
        cid = self._make_bulk_channel("TEST-LIMIT-SINGLE")
        previous_limit = server.supervisor.max_channels
        server.supervisor.max_channels = 1
        try:
            with patch.object(server.supervisor, "capacity_reached", return_value=True), \
                 patch.object(server.supervisor, "start") as start:
                r = self._client().post(f"/channels/{cid}/start", data={
                    "csrf_token": self.TOKEN,
                }, follow_redirects=True)
            self.assertEqual(r.status_code, 200)
            self.assertIn("Достигнут лимит одновременно работающих каналов (1)",
                          r.get_data(as_text=True))
            start.assert_not_called()
        finally:
            server.supervisor.max_channels = previous_limit
            db.delete_channel(cid)

    def test_supervisor_start_refuses_when_capacity_full(self):
        Supervisor = type(server.supervisor)
        sup = Supervisor()
        sup.max_channels = 1

        class AliveRunner:
            def is_alive(self):
                return True

        sup.runners[999] = AliveRunner()
        self.assertTrue(sup.capacity_reached())
        self.assertEqual(sup.active_count(), 1)
        self.assertFalse(sup.start({"id": 1}))
        sup.max_channels = None
        self.assertFalse(sup.capacity_reached())

    def test_viewer_on_demand_starts_only_when_hls_requested(self):
        import viewer

        cid = self._make_bulk_channel("TEST-ON-DEMAND")

        class FakeSupervisor:
            def __init__(self):
                self.active = set()
                self.start_calls = []
                self.touches = []

            def get_state(self, channel_id):
                return {"running": channel_id in self.active}

            def touch(self, channel_id):
                self.touches.append(channel_id)
                return channel_id in self.active

            def is_active(self, channel_id):
                return channel_id in self.active

            def capacity_reached(self):
                return False

            def start(self, channel):
                self.start_calls.append(channel["id"])
                self.active.add(channel["id"])
                out = server.DATA_DIR / "hls" / str(channel["id"])
                out.mkdir(parents=True, exist_ok=True)
                lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:6"]
                for i in range(4):
                    (out / f"seg_{i:05d}.ts").write_bytes(b"ts" * 600)
                    lines += ["#EXTINF:6.0,", f"seg_{i:05d}.ts"]
                (out / "index.m3u8").write_text("\n".join(lines) + "\n", encoding="utf-8")
                return True

        fake = FakeSupervisor()
        try:
            with patch.object(viewer, "supervisor", fake), \
                 patch.object(viewer, "DATA_DIR", server.DATA_DIR):
                vapp = viewer.create_viewer_app()
                vapp.config["TESTING"] = True
                vc = vapp.test_client()
                api = vc.get("/api/channels")
                self.assertEqual(api.status_code, 200)
                item = next(c for c in api.get_json() if c["id"] == cid)
                self.assertFalse(item["running"])
                self.assertTrue(item["on_demand"])
                self.assertEqual(fake.start_calls, [], "channel list must not start streams")

                r = vc.get(f"/hls/{cid}/index.m3u8")
                self.assertEqual(r.status_code, 200)
                self.assertIn(b"EXTINF", r.data)
                self.assertEqual(fake.start_calls, [cid])
                self.assertIn(cid, fake.active)

                self.assertEqual(vc.get(f"/hls/{cid}/index.m3u8").status_code, 200)
                self.assertEqual(fake.start_calls, [cid], "repeat requests reuse runner")
                seg_response = vc.get(f"/hls/{cid}/seg_00000.ts")
                self.assertEqual(seg_response.status_code, 200)
                seg_response.close()
                self.assertEqual(fake.touches[-1], cid)

                logo_response = vc.get("/logos/russia/channel-one-ru.png")
                self.assertEqual(logo_response.status_code, 200)
                self.assertEqual(logo_response.mimetype, "image/png")
                self.assertTrue(logo_response.data.startswith(b"\x89PNG\r\n\x1a\n"))
                logo_response.close()
                self.assertEqual(vc.get("/logos/russia/missing.png").status_code, 404)
                self.assertEqual(vc.get("/logos/../audio/voice.ogg").status_code, 404)

                item = next(c for c in vc.get("/api/channels").get_json() if c["id"] == cid)
                self.assertTrue(item["running"])
                self.assertTrue(item["on_demand"])
        finally:
            db.delete_channel(cid)

    def test_login_redirects_to_dashboard(self):
        # Regression: after the blueprints refactor the endpoint is main.dashboard,
        # not the legacy unprefixed "dashboard".
        with patch("auth.authenticate", return_value={"username": "admin", "role": "admin"}):
            r = self._client(admin=False).post("/login", data={
                "csrf_token": self.TOKEN, "username": "admin", "password": "correct",
            }, follow_redirects=False)
        self.assertEqual(r.status_code, 302)
        self.assertEqual(r.headers["Location"], "/")

    def test_channel_lifecycle_via_http(self):
        folder = TMP / "clips"
        folder.mkdir(exist_ok=True)
        (folder / "a.mp4").write_bytes(b"x")
        client = self._client()
        r = client.post("/channels/create", data={
            "csrf_token": self.TOKEN, "name": "TEST-HTTP",
            "source_type": "folder", "folder": str(folder),
            "rotation": "random", "file_extensions": "mp4",
            "codec_strategy": "auto", "hls_enabled": "on",
        }, follow_redirects=False)
        self.assertEqual(r.status_code, 302)
        cid = next(c["id"] for c in db.list_channels() if c["name"] == "TEST-HTTP")
        for url in (f"/channels/{cid}/edit", f"/channels/{cid}/overlays",
                    f"/api/channels/{cid}/state"):
            self.assertEqual(client.get(url).status_code, 200, url)
        r = client.post(f"/channels/{cid}/delete",
                        data={"csrf_token": self.TOKEN}, follow_redirects=False)
        self.assertEqual(r.status_code, 302)
        self.assertIsNone(db.get_channel(cid))


    def test_event_log_rotation(self):
        import event_writer as ew

        class Cfg:
            def get(self, section, key, default=None):
                values = {"level": "INFO", "events_max_bytes": 200,
                          "events_backup_count": 2}
                return values.get(key, default)

        old = ew.config
        ew.config = Cfg()
        try:
            path = TMP / "events_rotate.jsonl"
            writer = ew.EventWriter(path)
            for _ in range(30):
                writer.info("test", "x" * 40)
            self.assertTrue(Path(str(path) + ".1").exists())
        finally:
            ew.config = old

    def test_pages_render(self):
        client = self._client()
        for url in ("/", "/channels", "/settings", "/about", "/events"):
            self.assertEqual(client.get(url).status_code, 200, url)
        self.assertEqual(self._client(admin=False).get("/login").status_code, 200)

    def _media_test_base(self, suffix: str) -> Path:
        base = TMP / f"media-base-{suffix}"
        base.mkdir(parents=True, exist_ok=True)
        return base

    def test_media_browse_stays_inside_library_and_hides_non_videos(self):
        import media_library
        base = self._media_test_base("browse")
        outside = base / "outside-secret"
        outside.mkdir(exist_ok=True)
        (outside / "secret.mp4").write_bytes(b"secret")
        with patch.object(media_library, "BASE_DIR", base):
            root = media_library.library_root()
            (root / "Кино").mkdir(exist_ok=True)
            (root / "Кино" / "film.mp4").write_bytes(b"123")
            (root / "Кино" / "passwords.txt").write_text("not a video", encoding="utf-8")
            client = self._client()
            data = client.get("/media/browse").get_json()
            self.assertTrue(data["ok"])
            self.assertEqual(data["root"], str(root))
            self.assertEqual([d["name"] for d in data["dirs"]], ["Кино"])
            self.assertNotIn("outside-secret", [d["name"] for d in data["dirs"]])
            child = client.get("/media/browse", query_string={"path": "Кино"}).get_json()
            self.assertEqual(child["video_count"], 1)
            self.assertEqual([v["name"] for v in child["videos"]], ["film.mp4"])
            self.assertNotIn("passwords", str(child))
            for bad in ("..", "../outside-secret", "..\\outside-secret", "/etc", "нет-такой"):
                with self.subTest(path=bad):
                    r = client.get("/media/browse", query_string={"path": bad})
                    self.assertEqual(r.status_code, 400)
                    self.assertFalse(r.get_json()["ok"])
            self.assertEqual(
                self._client(admin=False).get("/media/browse").status_code, 302
            )

    def test_media_mkdir_validation_and_csrf(self):
        import media_library
        base = self._media_test_base("mkdir")
        with patch.object(media_library, "BASE_DIR", base):
            root = media_library.library_root()
            client = self._client()
            r = client.post("/media/mkdir", json={"path": "", "name": "Новая папка"},
                            headers={"X-CSRF-Token": self.TOKEN})
            self.assertEqual(r.status_code, 201, r.get_data(as_text=True))
            created = r.get_json()
            self.assertEqual(created["rel"], "Новая папка")
            self.assertTrue((root / "Новая папка").is_dir())
            r = client.post("/media/mkdir", json={"path": "", "name": "Новая папка"},
                            headers={"X-CSRF-Token": self.TOKEN})
            self.assertEqual(r.status_code, 400)
            for bad in ("../escape", "a/b", "..", ".hidden", ""):
                r = client.post("/media/mkdir", json={"path": "", "name": bad},
                                headers={"X-CSRF-Token": self.TOKEN})
                self.assertEqual(r.status_code, 400, bad)
            self.assertFalse((base / "escape").exists())
            # JSON body has no form token: CSRF must still require X-CSRF-Token.
            r = client.post("/media/mkdir", json={"path": "", "name": "CSRF-test"})
            self.assertEqual(r.status_code, 400)
            self.assertFalse((root / "CSRF-test").exists())

    def test_folder_upload_saves_multiple_files_without_overwrite(self):
        import io
        import media_library
        base = self._media_test_base("upload")
        with patch.object(media_library, "BASE_DIR", base):
            root = media_library.library_root()
            folder = root / "Детский"
            folder.mkdir()
            cid = db.create_channel({
                "name": "TEST-MEDIA-UPLOAD", "source_type": "folder",
                "folder": str(folder), "file_extensions": "mp4,mkv",
            })
            try:
                client = self._client()
                r = client.post(
                    f"/channels/{cid}/folder/upload",
                    data={"csrf_token": self.TOKEN, "videos": [
                        (io.BytesIO(b"first-video"), "Клип.mp4"),
                        (io.BytesIO(b"second-video"), "clip.mp4"),
                    ]},
                    content_type="multipart/form-data", follow_redirects=False,
                )
                self.assertEqual(r.status_code, 302, r.get_data(as_text=True))
                self.assertIn(f"/channels/{cid}/edit", r.headers["Location"])
                self.assertEqual((folder / "Клип.mp4").read_bytes(), b"first-video")
                self.assertEqual((folder / "clip.mp4").read_bytes(), b"second-video")
                self.assertFalse(list(folder.glob(".upload-*.part")))

                # Same name again: existing file stays intact, new one gets suffix.
                r = client.post(
                    f"/channels/{cid}/folder/upload",
                    data={"csrf_token": self.TOKEN, "videos": [
                        (io.BytesIO(b"new-content"), "clip.mp4"),
                    ]},
                    content_type="multipart/form-data",
                    headers={"X-Requested-With": "XMLHttpRequest",
                             "Accept": "application/json"},
                )
                self.assertEqual(r.status_code, 200)
                answer = r.get_json()
                self.assertTrue(answer["ok"])
                self.assertEqual(answer["files"], ["clip (1).mp4"])
                self.assertEqual((folder / "clip.mp4").read_bytes(), b"second-video")
                self.assertEqual((folder / "clip (1).mp4").read_bytes(), b"new-content")

                # A browser-supplied path or dangerous name can never escape the folder.
                r = client.post(
                    f"/channels/{cid}/folder/upload",
                    data={"csrf_token": self.TOKEN, "videos": [
                        (io.BytesIO(b"safe"), "../../evil.mp4"),
                    ]},
                    content_type="multipart/form-data",
                    headers={"X-Requested-With": "XMLHttpRequest"},
                )
                self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
                self.assertTrue((folder / "evil.mp4").is_file())
                self.assertFalse((base / "evil.mp4").exists())
            finally:
                db.delete_channel(cid)

    def test_folder_upload_rejects_bad_format_missing_file_and_outside_folder(self):
        import io
        import media_library
        base = self._media_test_base("reject")
        with patch.object(media_library, "BASE_DIR", base):
            root = media_library.library_root()
            folder = root / "Valid"
            folder.mkdir()
            outside = base / "outside"
            outside.mkdir()
            cid = db.create_channel({
                "name": "TEST-MEDIA-REJECT", "source_type": "folder",
                "folder": str(folder), "file_extensions": "mp4",
            })
            cid_out = db.create_channel({
                "name": "TEST-MEDIA-OUTSIDE", "source_type": "folder",
                "folder": str(outside), "file_extensions": "mp4",
            })
            try:
                client = self._client()
                headers = {"X-Requested-With": "XMLHttpRequest"}
                r = client.post(
                    f"/channels/{cid}/folder/upload",
                    data={"csrf_token": self.TOKEN, "videos": [
                        (io.BytesIO(b"<script>"), "evil.html"),
                    ]},
                    content_type="multipart/form-data", headers=headers,
                )
                self.assertEqual(r.status_code, 400)
                self.assertIn("Формат файла не разрешён", r.get_json()["error"])
                self.assertFalse((folder / "evil.html").exists())
                r = client.post(f"/channels/{cid}/folder/upload",
                                data={"csrf_token": self.TOKEN},
                                content_type="multipart/form-data", headers=headers)
                self.assertEqual(r.status_code, 400)
                self.assertIn("Файл не выбран", r.get_json()["error"])
                r = client.post(
                    f"/channels/{cid_out}/folder/upload",
                    data={"csrf_token": self.TOKEN, "videos": [
                        (io.BytesIO(b"video"), "ok.mp4"),
                    ]},
                    content_type="multipart/form-data", headers=headers,
                )
                self.assertEqual(r.status_code, 400)
                self.assertIn("только в папки медиатеки", r.get_json()["error"])
                self.assertFalse((outside / "ok.mp4").exists())
                # CSRF is still enforced on multipart upload.
                r = client.post(
                    f"/channels/{cid}/folder/upload",
                    data={"videos": [(io.BytesIO(b"video"), "no-csrf.mp4")]},
                    content_type="multipart/form-data", headers=headers,
                )
                self.assertEqual(r.status_code, 400)
                self.assertFalse((folder / "no-csrf.mp4").exists())
            finally:
                db.delete_channel(cid)
                db.delete_channel(cid_out)

    def test_folder_upload_budget_and_batch_rollback(self):
        import io
        from werkzeug.datastructures import FileStorage
        import media_library
        base = self._media_test_base("budget")
        with patch.object(media_library, "BASE_DIR", base), \
             patch.object(media_library, "max_upload_bytes", return_value=10):
            root = media_library.library_root()
            folder = root / "Budget"
            folder.mkdir()
            files = [
                FileStorage(stream=io.BytesIO(b"123456"), filename="first.mp4"),
                FileStorage(stream=io.BytesIO(b"123456"), filename="second.mp4"),
            ]
            with self.assertRaises(media_library.MediaLibraryError):
                media_library.store_uploads(files, folder, {".mp4"})
            self.assertEqual(list(folder.iterdir()), [])

    def test_folder_upload_restarts_running_channel(self):
        import io
        import media_library
        import routes.channels as channels_routes
        base = self._media_test_base("restart")
        with patch.object(media_library, "BASE_DIR", base):
            root = media_library.library_root()
            folder = root / "Live"
            folder.mkdir()
            cid = db.create_channel({
                "name": "TEST-MEDIA-RESTART", "source_type": "folder",
                "folder": str(folder), "file_extensions": "mp4",
            })
            try:
                client = self._client()
                with patch.object(channels_routes.supervisor, "get_state",
                                  return_value={"running": True}) as get_state, \
                     patch.object(channels_routes.supervisor, "stop") as stop, \
                     patch.object(channels_routes.supervisor, "start",
                                  return_value=True) as start:
                    r = client.post(
                        f"/channels/{cid}/folder/upload",
                        data={"csrf_token": self.TOKEN, "videos": [
                            (io.BytesIO(b"new-live-video"), "Live.mp4"),
                        ]},
                        content_type="multipart/form-data",
                        headers={"X-Requested-With": "XMLHttpRequest"},
                    )
                self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
                answer = r.get_json()
                self.assertTrue(answer["restarted"])
                self.assertIn("канал перезапущен", answer["message"])
                stop.assert_called_once_with(cid)
                start.assert_called_once()
                self.assertEqual(start.call_args.args[0]["id"], cid)
                self.assertTrue(get_state.called)
            finally:
                db.delete_channel(cid)

    def test_create_folder_channel_with_initial_videos(self):
        import io
        import media_library
        base = self._media_test_base("create-upload")
        with patch.object(media_library, "BASE_DIR", base):
            root = media_library.library_root()
            folder = root / "Новый канал"
            folder.mkdir()
            client = self._client()
            r = client.post(
                "/channels/create",
                data={
                    "csrf_token": self.TOKEN, "name": "TEST-MEDIA-CREATE",
                    "source_type": "folder", "folder": str(folder),
                    "rotation": "name", "file_extensions": "mp4,mkv",
                    "codec_strategy": "auto", "hls_enabled": "on",
                    "videos": [(io.BytesIO(b"initial-video"), "Первый фильм.mp4")],
                },
                content_type="multipart/form-data", follow_redirects=False,
            )
            self.assertEqual(r.status_code, 302, r.get_data(as_text=True))
            ch = next(c for c in db.list_channels() if c["name"] == "TEST-MEDIA-CREATE")
            try:
                self.assertEqual((folder / "Первый фильм.mp4").read_bytes(), b"initial-video")
                view = __import__("helpers").channel_view(ch)
                self.assertEqual(view["folder_files"], 1)
            finally:
                db.delete_channel(ch["id"])

    def test_folder_channel_forms_have_picker_and_upload_controls(self):
        import media_library
        base = self._media_test_base("forms")
        with patch.object(media_library, "BASE_DIR", base):
            root = media_library.library_root()
            folder = root / "Формы"
            folder.mkdir()
            client = self._client()
            page = client.get("/channels/new/folder")
            self.assertEqual(page.status_code, 200)
            html = page.get_data(as_text=True)
            for needle in ("data-media-open", 'name="videos" multiple',
                           'enctype="multipart/form-data"', 'id="media-picker"',
                           "media_center.js", "Выбрать папку", "Загрузить видео"):
                self.assertIn(needle, html)
            cid = db.create_channel({
                "name": "TEST-MEDIA-FORM", "source_type": "folder",
                "folder": str(folder),
            })
            try:
                html = client.get(f"/channels/{cid}/edit").get_data(as_text=True)
                for needle in (f"/channels/{cid}/folder/upload", 'data-upload-form',
                               'name="videos" multiple', 'id="media-picker"',
                               "data-media-open", "media_center.js", "Видеофайлы канала"):
                    self.assertIn(needle, html)
            finally:
                db.delete_channel(cid)


if __name__ == "__main__":
    unittest.main()
