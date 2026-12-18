"""VHS-Sat Lite — локальные каналы, IPTV, камеры, мозаика.

Точка входа PyInstaller. Маршруты вынесены в пакет `routes/` (Flask blueprints),
общие помощники — в `helpers.py`, объекты времени выполнения — в `runtime.py`.

Работает из исходников на Windows и Linux. Для headless-сервера на Linux
открытие браузера по умолчанию отключено (можно включить open_browser_on_start).
Production mode uses waitress WSGI.
"""
from __future__ import annotations

import platform
import threading
import webbrowser

from flask import Flask, flash, jsonify, redirect, render_template, request, url_for

from auth import auth_bp, current_user, hash_password
from config import config
from csrf import csrf_protect, get_csrf_token
from db import init_db
from event_writer import events
from frozen_utils import APP_ROOT, RESOURCE_ROOT
import media_library
from runtime import DATA_DIR, supervisor
from settings_page import settings_bp

from routes.api import bp as api_bp
from routes.assistant import bp as assistant_bp
from routes.channels import bp as channels_bp
from routes.epg import bp as epg_bp
from routes.events import bp as events_bp
from routes.iptv import bp as iptv_bp
from routes.main import bp as main_bp
from routes.media import bp as media_bp
from routes.mosaic import bp as mosaic_bp
from routes.overlays import bp as overlays_bp
from routes.system import bp as system_bp


def create_lite_app() -> Flask:
    app = Flask(
        __name__,
        template_folder=str(RESOURCE_ROOT / "templates"),
        static_folder=str(RESOURCE_ROOT / "static"),
    )
    app.config["SECRET_KEY"] = config.get("server", "secret_key")
    app.jinja_env.globals["csrf_token"] = get_csrf_token

    @app.template_filter("fromjson_safe")
    def _fromjson_safe(value):
        try:
            return json.loads(value or "{}")
        except (ValueError, TypeError):
            return {}

    init_db()
    media_library.library_root()
    # Allow real video files (many GB), not only small admin forms. Per-request
    # rules are also enforced in media_library.store_uploads().
    app.config["MAX_CONTENT_LENGTH"] = media_library.max_request_bytes()

    for sub in ("hls", "bumpers", "playlists", "ticker", "pip"):
        (DATA_DIR / sub).mkdir(parents=True, exist_ok=True)
    (APP_ROOT / "logs").mkdir(parents=True, exist_ok=True)
    (APP_ROOT / "downloads").mkdir(parents=True, exist_ok=True)

    app.register_blueprint(auth_bp)
    app.register_blueprint(settings_bp)
    app.register_blueprint(assistant_bp)
    for bp in (main_bp, channels_bp, iptv_bp, overlays_bp, mosaic_bp,
               events_bp, epg_bp, system_bp, api_bp, media_bp):
        app.register_blueprint(bp)

    @app.errorhandler(413)
    def _request_too_large(_exc):
        message = (
            "Загрузка слишком большая. Допустимый размер одной загрузки: "
            + media_library.max_upload_label()
        )
        if (request.path.startswith("/api/")
                or request.headers.get("X-Requested-With") == "XMLHttpRequest"
                or request.accept_mimetypes.best == "application/json"):
            return jsonify(ok=False, error=message), 413
        return (
            '<!doctype html><html lang="ru"><meta charset="utf-8">'
            '<title>Файл слишком большой</title><body style="font:16px system-ui;padding:2rem">'
            f"<h1>Файл слишком большой</h1><p>{message}</p>"
            '<p><a href="/channels">← К списку каналов</a></p></body></html>'
        ), 413

    @app.context_processor
    def inject_globals():
        admin_port = config.get("server", "port", default=8300)
        viewer_port = config.get("viewer", "port", default=8301)
        viewer_enabled = config.get("viewer", "enabled", default=True)
        host = request.host.split(":")[0]
        playlist_token = (config.get("viewer", "playlist_token", default="") or "").strip()
        playlist_base = f"http://{host}:{viewer_port}/playlist.m3u"
        playlist_url = (
            f"{playlist_base}?token={playlist_token}" if playlist_token else playlist_base
        )
        return {
            "title": config.get("server", "title", default="VHS-Sat"),
            "current_user": current_user(),
            "backend_name": "lokalchanel (windows-lite)",
            "platform": platform.system(),
            "viewer_enabled": viewer_enabled,
            "viewer_port": viewer_port,
            "viewer_url": f"http://{host}:{viewer_port}/",
            "admin_port": admin_port,
            "admin_url": f"http://{host}:{admin_port}/",
            "playlist_url": playlist_url,
            "about": config.get("about", default={}),
            "edition": "lite",
        }

    @app.before_request
    def _force_setup():
        allowed = {"setup", "static", "auth.login", "api.api_status"}
        if request.endpoint in allowed:
            return None
        if not config.has_users():
            return redirect(url_for("setup"))
        return None

    app.before_request(csrf_protect)

    @app.route("/setup", methods=["GET", "POST"])
    def setup():
        # Повторная первичная настройка запрещена: иначе любой в сети может
        # перезаписать администратора через POST /setup.
        if config.has_users():
            if request.method == "POST":
                flash("Первичная настройка уже выполнена", "warn")
            return redirect(url_for("main.dashboard"))
        if request.method == "POST":
            username = request.form.get("username", "").strip()
            password = request.form.get("password", "")
            password2 = request.form.get("password2", "")
            if not username or len(password) < 6:
                flash("Имя пользователя обязательно, пароль ≥ 6 символов", "error")
                return render_template("setup.html"), 400
            if password != password2:
                flash("Пароли не совпадают", "error")
                return render_template("setup.html"), 400
            config.set("security", "users", value=[{
                "username": username,
                "password": hash_password(password),
                "role": "admin",
            }])
            events.info("setup", f"admin user '{username}' created")
            flash("Администратор создан. Войдите.", "info")
            return redirect(url_for("auth.login"))
        return render_template("setup.html")

    return app


def _run_viewer() -> None:
    try:
        from viewer import create_viewer_app

        port = int(config.get("viewer", "port", default=8301))
        host = config.get("server", "host", default="0.0.0.0")
        threads = int(config.get("server", "threads", default=8))
        viewer_app = create_viewer_app()

        try:
            from waitress import serve
            events.info("viewer", f"waitress viewer on {host}:{port} (threads={threads})")
            serve(viewer_app, host=host, port=port, threads=threads,
                  ident="VHS-Sat-viewer", clear_untrusted_proxy_headers=True)
        except ImportError:
            from werkzeug.serving import make_server
            events.warn("viewer", "waitress not installed — falling back to werkzeug")
            server = make_server(host, port, viewer_app, threaded=True)
            server.serve_forever()
    except Exception as exc:  # noqa: BLE001
        events.error("viewer", f"viewer failed to start: {exc}")
        print(f" * FATAL: viewer (port 8301) failed to start: {exc}")


app = create_lite_app()


def main() -> None:
    import atexit
    from scheduler import start_scheduler, shutdown_scheduler
    atexit.register(supervisor.shutdown_all)
    atexit.register(shutdown_scheduler)

    try:
        max_channels = int(config.get("limits", "max_running_channels", default=22) or 0)
        supervisor.max_channels = max_channels if max_channels > 0 else None
        events.info("supervisor", f"max running channels: {supervisor.max_channels or 'unlimited'}")
    except Exception as exc:  # noqa: BLE001
        events.warn("supervisor", f"invalid max_running_channels ignored: {exc}")
        supervisor.max_channels = None

    on_demand_enabled = bool(config.get("on_demand", "enabled", default=True))
    on_demand_reaper = None
    if on_demand_enabled:
        try:
            hls_root = APP_ROOT / "data" / "hls"
            stale_files = 0
            if hls_root.is_dir():
                for channel_dir in hls_root.iterdir():
                    if not channel_dir.is_dir():
                        continue
                    for stale in channel_dir.iterdir():
                        if stale.is_file():
                            try:
                                stale.unlink()
                                stale_files += 1
                            except OSError:
                                pass
            events.info(
                "on_demand",
                f"cleared {stale_files} stale HLS file(s) before serving",
            )
        except Exception as exc:  # noqa: BLE001
            events.warn("on_demand", f"stale HLS cleanup failed: {exc}")
        try:
            from on_demand import OnDemandService
            idle_timeout = float(config.get("on_demand", "idle_timeout_sec", default=90.0))
            poll_interval = float(config.get("on_demand", "poll_interval_sec", default=2.0))
            on_demand_reaper = OnDemandService(
                supervisor, idle_timeout=idle_timeout, poll_interval=poll_interval,
            )
            on_demand_reaper.start()
            atexit.register(on_demand_reaper.stop)
            events.info(
                "on_demand",
                f"policy enabled: start on first HLS request, stop after {idle_timeout:g}s idle",
            )
        except Exception as exc:  # noqa: BLE001
            events.error("on_demand", f"reaper failed to start: {exc}")

    def _autostart():
        import time
        time.sleep(3)
        try:
            from db import get_running_channel_ids, get_channel, set_channel_running
            ids = get_running_channel_ids()
            if on_demand_enabled:
                # Saved flags belong to the old always-on policy. In on-demand
                # mode nothing is pulled until a viewer requests its HLS.
                for cid in ids:
                    set_channel_running(cid, False)
                events.info(
                    "supervisor",
                    f"on-demand policy: {len(ids)} saved running flag(s) cleared; "
                    "channels will start only on viewer request",
                )
                return
            if not ids:
                return
            events.info("supervisor", f"auto-starting {len(ids)} channel(s) after restart")
            started = 0
            for pos, cid in enumerate(ids):
                if supervisor.capacity_reached():
                    skipped = ids[pos:]
                    # These were flagged previously but do not own a runner now.
                    for sid in skipped:
                        set_channel_running(sid, False)
                    events.warn(
                        "supervisor",
                        f"autostart stopped at max_running_channels={supervisor.max_channels}: "
                        f"started={started}, deferred={len(skipped)}",
                    )
                    break
                ch = get_channel(cid)
                if ch and supervisor.start(ch):
                    started += 1
        except Exception as exc:  # noqa: BLE001
            events.error("supervisor", f"autostart failed: {exc}")

    threading.Thread(target=_autostart, daemon=True, name="autostart").start()
    start_scheduler(supervisor)

    events.info("server", f"VHS-Sat Lite starting (platform={platform.system()})")

    if config.get("viewer", "enabled", default=True):
        threading.Thread(
            target=_run_viewer, daemon=True, name="viewer-server",
        ).start()

    discovery_beacon = None
    if config.get("discovery", "enabled", default=True):
        if not config.get("viewer", "enabled", default=True):
            events.warn("discovery", "LAN beacon disabled: viewer is disabled")
        else:
            try:
                from lan_discovery import DISCOVERY_PORT, DiscoveryBeacon

                discovery_beacon = DiscoveryBeacon(
                    viewer_port=int(config.get("viewer", "port", default=8301)),
                    name=config.get("server", "title", default="VHS-Sat"),
                    version=config.get("about", "version", default=""),
                    udp_port=int(config.get("discovery", "port", default=DISCOVERY_PORT)),
                    interval_sec=float(config.get("discovery", "interval_sec", default=2.0)),
                    advertise_host=(config.get("discovery", "advertise_host", default="") or "").strip() or None,
                    on_error=lambda message: events.warn("discovery", message),
                )
                discovery_beacon.start()
                atexit.register(discovery_beacon.stop)
                events.info(
                    "discovery",
                    f"LAN beacon started: UDP {discovery_beacon.udp_port}, "
                    f"interval {discovery_beacon.interval_sec:g}s",
                )
                print(f" * LAN discovery beacon: UDP {discovery_beacon.udp_port} "
                      f"every {discovery_beacon.interval_sec:g}s")
            except Exception as exc:  # noqa: BLE001
                events.warn("discovery", f"LAN beacon not started: {exc}")

    admin_port = int(config.get("server", "port", default=8300))
    host = config.get("server", "host", default="0.0.0.0")
    threads = int(config.get("server", "threads", default=8))

    if config.get("server", "open_browser_on_start", default=(platform.system() == "Windows")):
        threading.Timer(
            1.5, lambda: webbrowser.open(f"http://localhost:{admin_port}/"),
        ).start()

    try:
        from waitress import serve
        events.info("server", f"waitress admin on {host}:{admin_port} (threads={threads})")
        print(f" * Production server (waitress) on http://{host}:{admin_port}")
        print(f" * Threads: {threads}")
        print(" * Press CTRL+C to quit")
        serve(app, host=host, port=admin_port, threads=threads,
              ident="VHS-Sat-Lite", clear_untrusted_proxy_headers=True,
              max_request_body_size=media_library.max_request_bytes())
    except ImportError:
        events.warn("server", "waitress not installed — falling back to Flask dev server")
        print(" * WARNING: waitress not installed, using Flask dev server")
        app.run(host=host, port=admin_port, debug=False, threaded=True)


if __name__ == "__main__":
    main()
