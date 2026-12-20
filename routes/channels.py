from __future__ import annotations

import json
import os
import platform
import shutil
from pathlib import Path

from flask import (
    Blueprint, abort, flash, jsonify, redirect, render_template,
    request, url_for,
)

from auth import login_required
from channel_utils import invalidate_folder_stats
from config import config
from db import (
    add_mosaic_source, check_ticker_overlap, create_channel, create_schedule,
    create_ticker, delete_channel, delete_mosaic_source, delete_schedule,
    delete_ticker, find_channel_by_number, find_channels_by_folder,
    find_channels_by_stream_url, get_channel, get_default_ticker,
    get_mosaic_source, get_schedule, get_ticker, list_channels,
    list_mosaic_sources, list_schedules, list_tickers, move_mosaic_source,
    next_free_number, update_channel, update_mosaic_source, update_schedule,
    update_ticker,
)
from event_writer import events
from frozen_utils import APP_ROOT, detect_lite_tools
from helpers import (
    to_int, to_bool, channel_view, validate_channel_payload,
    parse_schedule_time, parse_schedule_days,
)
from iptv_parser import fetch_playlist, parse_m3u
import media_library
from runtime import DATA_DIR, supervisor

bp = Blueprint("channels", __name__)

_CHANNEL_TYPES = ("folder", "iptv", "camera", "mosaic")


def _video_uploads() -> list:
    return [
        f for f in request.files.getlist("videos")
        if f is not None and f.filename
    ]


def _wants_upload_json() -> bool:
    return (
        request.headers.get("X-Requested-With") == "XMLHttpRequest"
        or request.headers.get("Accept", "").startswith("application/json")
    )


def _folder_form_context(ch: dict | None = None) -> dict:
    folder = (ch or {}).get("folder") or ""
    rel = media_library.relative_to_root(folder) if folder else ""
    return {
        "media_root": str(media_library.library_root()),
        "initial_rel": rel or "",
        "max_upload_label": media_library.max_upload_label(),
        "max_upload_bytes": media_library.max_upload_bytes(),
        "upload_extensions_text": ", ".join(sorted(media_library.VIDEO_EXTENSIONS)),
        "upload_accept": ",".join(sorted(media_library.VIDEO_EXTENSIONS)),
    }


def _bulk_type_filter() -> str:
    value = (request.form.get("type") or "").strip().lower()
    return value if value in _CHANNEL_TYPES else ""


def _bulk_channels(type_filter: str) -> list[dict]:
    channels = list_channels()
    if type_filter:
        channels = [c for c in channels if c.get("source_type") == type_filter]
    return channels


def _bulk_redirect(type_filter: str):
    if type_filter:
        return redirect(url_for("channels.channels_page", type=type_filter))
    return redirect(url_for("channels.channels_page"))


def _start_channels(
    channels: list[dict],
) -> tuple[list[int], list[int], list[int], list[int]]:
    """Start channels through the normal Supervisor.start() path.

    Returns (started ids, already running ids, failed ids, deferred by global
    limit ids). One bad channel does not prevent the rest from starting.
    """
    started: list[int] = []
    already: list[int] = []
    failed: list[int] = []
    limited: list[int] = []
    for ch in channels:
        cid = ch["id"]
        if supervisor.get_state(cid).get("running"):
            already.append(cid)
            continue
        if supervisor.capacity_reached():
            limited.append(cid)
            continue
        try:
            if supervisor.start(ch):
                started.append(cid)
            elif supervisor.get_state(cid).get("running"):
                already.append(cid)
            elif supervisor.capacity_reached():
                limited.append(cid)
            else:
                already.append(cid)
        except Exception as exc:  # noqa: BLE001
            failed.append(cid)
            events.warn("channels", f"bulk start: channel {cid} failed: {exc}")
    return started, already, failed, limited


@bp.route("/channels")
@login_required
def channels_page():
    from epg_utils import now_next

    all_view = []
    for ch in list_channels():
        cv = channel_view(ch)
        if ch.get("source_type") == "folder" and cv.get("running"):
            try:
                cv["epg_now"], cv["epg_next"] = now_next(
                    ch, supervisor.get_state(ch["id"]),
                )
            except Exception:  # noqa: BLE001
                cv["epg_now"] = cv["epg_next"] = None
        all_view.append(cv)

    counts = {
        "total": len(all_view),
        "folder": sum(1 for c in all_view if c.get("source_type") == "folder"),
        "iptv": sum(1 for c in all_view if c.get("source_type") == "iptv"),
        "camera": sum(1 for c in all_view if c.get("source_type") == "camera"),
        "mosaic": sum(1 for c in all_view if c.get("source_type") == "mosaic"),
    }

    type_filter = (request.args.get("type") or "").strip().lower()
    if type_filter in ("folder", "iptv", "camera", "mosaic"):
        view = [c for c in all_view if c.get("source_type") == type_filter]
    else:
        type_filter = ""
        view = all_view

    view.sort(key=lambda c: (
        0 if c.get("running") else 1,
        c.get("channel_number") or 9999,
    ))

    live = [c for c in view if c.get("running")]
    offline = [c for c in view if not c.get("running")]
    genre_order = ["Эфирные", "Информационные", "Документальные", "Детские", "Кино", "Спортивные", "Музыкальные", "Познавательные", "Развлекательные", "Региональные", "Инфоканалы", "Увлечения", "ТуганТЕЛ", "Телемагазины"]
    present_genres = {c.get("genre") for c in all_view if c.get("genre")}
    genres = [g for g in genre_order if g in present_genres] + sorted(present_genres - set(genre_order))

    return render_template(
        "channels.html",
        live=live, offline=offline,
        counts=counts, current_type=type_filter,
        genres=genres,
        tools=detect_lite_tools(),
        on_demand_enabled=bool(config.get("on_demand", "enabled", default=True)),
        idle_timeout_sec=float(config.get("on_demand", "idle_timeout_sec", default=90.0)),
    )


@bp.route("/channels/new")
@login_required
def channels_new_choice():
    return render_template("channels_new.html")


@bp.route("/channels/new/<source_type>")
@login_required
def channel_new_form(source_type):
    if source_type not in ("folder", "iptv", "camera", "mosaic"):
        abort(404)
    context = {"form_type": source_type}
    if source_type == "folder":
        context.update(_folder_form_context())
    return render_template("channel_new.html", **context)


@bp.route("/channels/create", methods=["POST"])
@login_required
def channels_create():
    source_type = request.form.get("source_type", "folder").lower()
    if source_type not in ("folder", "mosaic"):
        source_type = "folder"
    data = {
        "name": request.form.get("name", "").strip(),
        "source_type": source_type,
        "folder": request.form.get("folder", "").strip() or None,
        "rotation": request.form.get("rotation", "random"),
        "reshuffle_on_loop": 1 if to_bool(request.form.get("reshuffle_on_loop")) else 0,
        "file_extensions": request.form.get("file_extensions", "mp4,mkv,avi,ts,mov,m4v,webm"),
        "codec_strategy": request.form.get("codec_strategy", "auto"),
        "bumper_enabled": 1 if to_bool(request.form.get("bumper_enabled")) else 0,
        "bumper_duration_sec": to_int(request.form.get("bumper_duration_sec"), 5),
        "stream_url": None,
        "stream_user": None,
        "stream_pass": None,
        "channel_number": to_int(request.form.get("channel_number"), None),
        "hls_enabled": 1 if to_bool(request.form.get("hls_enabled", "on")) else 0,
        "multicast_enabled": 1 if to_bool(request.form.get("multicast_enabled")) else 0,
        "multicast_addr": request.form.get("multicast_addr", "239.1.1.1").strip(),
        "multicast_port": to_int(request.form.get("multicast_port"), 5000),
        "preview_enabled": 1 if to_bool(request.form.get("preview_enabled")) else 0,
        "preview_lead_sec": to_int(request.form.get("preview_lead_sec"), 60),
        "ticker_enabled": 1 if to_bool(request.form.get("ticker_enabled")) else 0,
        "ticker_text": request.form.get("ticker_text", "").strip(),
        "ticker_speed": to_int(request.form.get("ticker_speed"), 100),
        "ticker_fontsize": to_int(request.form.get("ticker_fontsize"), 24),
        "ticker_color": request.form.get("ticker_color", "white").strip() or "white",
        "ticker_bgcolor": request.form.get("ticker_bgcolor", "black@0.5").strip() or "black@0.5",
        "pip_enabled": 1 if to_bool(request.form.get("pip_enabled")) else 0,
        "pip_mode": request.form.get("pip_mode", "none").strip() or "none",
        "pip_source": request.form.get("pip_source", "").strip(),
        "pip_position": request.form.get("pip_position", "top-right").strip() or "top-right",
        "pip_width": to_int(request.form.get("pip_width"), 320),
        "pip_margin": to_int(request.form.get("pip_margin"), 16),
        "enabled": 1,
    }
    uploads = _video_uploads() if source_type == "folder" else []
    err = validate_channel_payload(data, allow_empty_folder=bool(uploads))
    if err:
        flash(err, "error")
        return redirect(url_for("channels.channels_page"))
    saved: list[dict] = []
    if uploads:
        try:
            target = media_library.ensure_upload_folder(data.get("folder"))
            saved = media_library.store_uploads(
                uploads, target, media_library.video_extensions_for(data)
            )
        except media_library.MediaLibraryError as exc:
            flash(str(exc), "error")
            return redirect(url_for("channels.channel_new_form", source_type="folder"))
    if not data.get("channel_number"):
        data["channel_number"] = next_free_number()
    try:
        cid = create_channel(data)
    except Exception as exc:  # noqa: BLE001
        for item in saved:
            try:
                Path(item["path"]).unlink(missing_ok=True)
            except OSError:
                pass
        flash(f"Ошибка создания канала: {exc}", "error")
        return redirect(url_for("channels.channels_page"))
    if saved:
        events.info(
            "media",
            f"channel {cid}: uploaded {len(saved)} video(s) into {data.get('folder')}",
        )
        flash(f"Загружено видео: {len(saved)}", "info")
    events.info("channels", f"created {source_type} channel {cid} '{data['name']}'")
    flash(f"Канал «{data['name']}» создан", "info")
    if source_type == "mosaic":
        flash("Добавьте камеры на странице редактирования канала", "info")
        return redirect(url_for("channels.channel_edit_form", cid=cid))
    return redirect(url_for("channels.channels_page"))


@bp.route("/channels/create-stream", methods=["POST"])
@login_required
def channels_create_stream():
    source_type = request.form.get("source_type", "camera").lower()
    if source_type not in ("iptv", "camera"):
        source_type = "camera"
    data = {
        "name": request.form.get("name", "").strip(),
        "source_type": source_type,
        "folder": None,
        "rotation": "random",
        "reshuffle_on_loop": 0,
        "file_extensions": "mp4,mkv,avi,ts,mov,m4v,webm",
        "codec_strategy": request.form.get("codec_strategy", "auto"),
        "bumper_enabled": 0,
        "bumper_duration_sec": 5,
        "stream_url": request.form.get("stream_url", "").strip(),
        "stream_user": request.form.get("stream_user", "").strip() or None,
        "stream_pass": request.form.get("stream_pass", "").strip() or None,
        "channel_number": to_int(request.form.get("channel_number"), None),
        "hls_enabled": 1 if to_bool(request.form.get("hls_enabled", "on")) else 0,
        "multicast_enabled": 1 if to_bool(request.form.get("multicast_enabled")) else 0,
        "multicast_addr": request.form.get("multicast_addr", "239.1.1.1").strip(),
        "multicast_port": to_int(request.form.get("multicast_port"), 5000),
        "preview_enabled": 0,
        "preview_lead_sec": 60,
        "ticker_enabled": 1 if to_bool(request.form.get("ticker_enabled")) else 0,
        "ticker_text": request.form.get("ticker_text", "").strip(),
        "ticker_speed": to_int(request.form.get("ticker_speed"), 100),
        "ticker_fontsize": to_int(request.form.get("ticker_fontsize"), 24),
        "ticker_color": request.form.get("ticker_color", "white").strip() or "white",
        "ticker_bgcolor": request.form.get("ticker_bgcolor", "black@0.5").strip() or "black@0.5",
        "pip_enabled": 1 if to_bool(request.form.get("pip_enabled")) else 0,
        "pip_mode": request.form.get("pip_mode", "none").strip() or "none",
        "pip_source": request.form.get("pip_source", "").strip(),
        "pip_position": request.form.get("pip_position", "top-right").strip() or "top-right",
        "pip_width": to_int(request.form.get("pip_width"), 320),
        "pip_margin": to_int(request.form.get("pip_margin"), 16),
        "enabled": 1,
    }
    err = validate_channel_payload(data)
    if err:
        flash(err, "error")
        return redirect(url_for("channels.channels_page"))
    if not data.get("channel_number"):
        data["channel_number"] = next_free_number()
    cid = create_channel(data)
    events.info("channels",
                f"created {source_type} channel {cid} '{data['name']}'")
    flash(f"Канал «{data['name']}» создан", "info")
    return redirect(url_for("channels.channels_page"))


@bp.route("/channels/<int:cid>/edit", methods=["GET"])
@login_required
def channel_edit_form(cid):
    ch = get_channel(cid)
    if not ch:
        abort(404)
    cams = []
    if ch.get("source_type") == "mosaic":
        cams = list_mosaic_sources(cid)
    context = {"channel": channel_view(ch), "mosaic_cameras": cams}
    if ch.get("source_type") == "folder":
        context.update(_folder_form_context(ch))
    return render_template("channel_edit.html", **context)


@bp.route("/channels/<int:cid>/pip/upload", methods=["POST"])
@login_required
def channels_pip_upload(cid):
    ch = get_channel(cid)
    if not ch:
        abort(404)
    f = request.files.get("pip_file")
    if not f or not f.filename:
        flash("Файл не выбран", "error")
        return redirect(url_for("channels.channel_edit_form", cid=cid))
    ext = f.filename.rsplit(".", 1)[-1].lower()
    if ext not in ("png", "jpg", "jpeg"):
        flash("Только PNG или JPEG", "error")
        return redirect(url_for("channels.channel_edit_form", cid=cid))
    f.seek(0, 2)
    size = f.tell()
    f.seek(0)
    if size > 5 * 1024 * 1024:
        flash("Файл больше 5 МБ", "error")
        return redirect(url_for("channels.channel_edit_form", cid=cid))
    pip_dir = DATA_DIR / "pip"
    pip_dir.mkdir(parents=True, exist_ok=True)
    target = pip_dir / f"{cid}.png"
    if target.exists():
        try:
            target.unlink()
        except OSError:
            pass
    f.save(str(target))
    events.info("pip", f"channel {cid}: pip image uploaded ({size} bytes)")
    flash("Картинка PiP загружена", "info")
    return redirect(url_for("channels.channel_edit_form", cid=cid))


@bp.route("/channels/<int:cid>/folder/upload", methods=["POST"])
@login_required
def channels_folder_upload(cid):
    """Upload one or more video files directly into this folder channel."""
    ch = get_channel(cid)
    if not ch or ch.get("source_type") != "folder":
        abort(404)
    wants_json = _wants_upload_json()

    def fail(message: str, status: int = 400):
        if wants_json:
            return jsonify(ok=False, error=message), status
        flash(message, "error")
        return redirect(url_for("channels.channel_edit_form", cid=cid))

    uploads = _video_uploads()
    if not uploads:
        return fail("Файл не выбран")
    if request.content_length and request.content_length > media_library.max_request_bytes():
        return fail(
            "Загрузка слишком большая. Допустимый размер одной загрузки: "
            + media_library.max_upload_label(),
            413,
        )
    try:
        folder = media_library.ensure_upload_folder(ch.get("folder"))
        saved = media_library.store_uploads(
            uploads, folder, media_library.video_extensions_for(ch)
        )
    except media_library.MediaLibraryError as exc:
        return fail(str(exc))
    except OSError as exc:
        events.warn("media", f"channel {cid}: upload failed: {exc}")
        return fail(f"Не удалось сохранить видео: {exc}", 500)

    names = [item["name"] for item in saved]
    invalidate_folder_stats(cid)
    was_running = bool(supervisor.get_state(cid).get("running"))
    restarted = False
    if was_running:
        try:
            supervisor.stop(cid)
            restarted = bool(supervisor.start(get_channel(cid)))
        except Exception as exc:  # noqa: BLE001
            events.warn("media", f"channel {cid}: restart after upload failed: {exc}")
    events.info(
        "media",
        f"channel {cid}: uploaded {len(saved)} video(s) into {folder}: {names}",
    )
    message = f"Загружено видео: {len(saved)} — {', '.join(names)}"
    if was_running:
        message += "; канал перезапущен с новым списком" if restarted else (
            "; канал остановлен — запустите его вручную"
        )
    flash(message, "info" if (restarted or not was_running) else "warn")
    if wants_json:
        return jsonify(
            ok=True, message=message, folder=str(folder), files=names,
            count=len(names), restarted=restarted,
        )
    return redirect(url_for("channels.channel_edit_form", cid=cid))


@bp.route("/channels/<int:cid>/edit", methods=["POST"])
@login_required
def channels_edit(cid):
    ch = get_channel(cid)
    if not ch:
        abort(404)
    st = ch["source_type"]
    data = {
        "name": request.form.get("name", "").strip() or ch["name"],
        "rotation": request.form.get("rotation", ch["rotation"]),
        "reshuffle_on_loop": 1 if to_bool(request.form.get("reshuffle_on_loop")) else 0,
        "file_extensions": request.form.get("file_extensions", ch["file_extensions"]),
        "codec_strategy": request.form.get("codec_strategy", ch["codec_strategy"]),
        "bumper_enabled": 1 if to_bool(request.form.get("bumper_enabled")) else 0,
        "bumper_duration_sec": to_int(request.form.get("bumper_duration_sec"), ch["bumper_duration_sec"]),
        "channel_number": to_int(request.form.get("channel_number"),
                                  ch.get("channel_number")),
        "hls_enabled": 1 if to_bool(request.form.get("hls_enabled")) else 0,
        "multicast_enabled": 1 if to_bool(request.form.get("multicast_enabled")) else 0,
        "multicast_addr": request.form.get("multicast_addr", ch["multicast_addr"]).strip(),
        "multicast_port": to_int(request.form.get("multicast_port"), ch["multicast_port"]),
        "preview_enabled": 1 if to_bool(request.form.get("preview_enabled")) else 0,
        "preview_lead_sec": to_int(request.form.get("preview_lead_sec"), ch.get("preview_lead_sec", 60)),
        "ticker_enabled": 1 if to_bool(request.form.get("ticker_enabled")) else 0,
        "ticker_text": request.form.get("ticker_text", ch.get("ticker_text") or "").strip(),
        "ticker_speed": to_int(request.form.get("ticker_speed"), ch.get("ticker_speed", 100)),
        "ticker_fontsize": to_int(request.form.get("ticker_fontsize"), ch.get("ticker_fontsize", 24)),
        "ticker_color": request.form.get("ticker_color", ch.get("ticker_color") or "white").strip() or "white",
        "ticker_bgcolor": request.form.get("ticker_bgcolor",
                                           ch.get("ticker_bgcolor") or "black@0.5").strip() or "black@0.5",
        "pip_enabled": 1 if to_bool(request.form.get("pip_enabled")) else 0,
        "pip_mode": request.form.get("pip_mode", ch.get("pip_mode") or "none").strip() or "none",
        "pip_source": request.form.get("pip_source", ch.get("pip_source") or "").strip(),
        "pip_position": request.form.get("pip_position",
                                         ch.get("pip_position") or "top-right").strip() or "top-right",
        "pip_width": to_int(request.form.get("pip_width"), ch.get("pip_width", 320)),
        "pip_margin": to_int(request.form.get("pip_margin"), ch.get("pip_margin", 16)),
    }
    if st == "folder":
        data["folder"] = request.form.get("folder", "").strip() or ch["folder"]
    elif st in ("iptv", "camera"):
        data["stream_url"] = (request.form.get("stream_url", "").strip()
                              or ch["stream_url"])
        if request.form.get("stream_user") is not None:
            data["stream_user"] = request.form.get("stream_user", "").strip() or None
        if request.form.get("stream_pass"):
            data["stream_pass"] = request.form.get("stream_pass", "").strip() or None

    err = validate_channel_payload({**ch, **data}, exclude_id=cid)
    if err:
        flash(err, "error")
        return redirect(url_for("channels.channels_page"))
    was_running = supervisor.get_state(cid).get("running")
    if was_running:
        supervisor.stop(cid)
    update_channel(cid, data)
    if st == "folder":
        invalidate_folder_stats(cid)
    if was_running:
        supervisor.start(get_channel(cid))
    flash(f"Канал «{data['name']}» обновлён", "info")
    return redirect(url_for("channels.channels_page"))


@bp.route("/channels/<int:cid>/delete", methods=["POST"])
@login_required
def channels_delete(cid):
    ch = get_channel(cid)
    if not ch:
        abort(404)
    supervisor.stop(cid)
    delete_channel(cid)
    # Убираем файлы канала, иначе HLS-сегменты копятся на диске.
    for sub, name in (("hls", str(cid)), ("ticker", f"{cid}.txt")):
        target = DATA_DIR / sub / name
        try:
            if target.is_dir():
                shutil.rmtree(target, ignore_errors=True)
            elif target.exists():
                target.unlink()
        except OSError:
            pass
    events.info("channels", f"deleted channel {cid}")
    flash(f"Канал «{ch['name']}» удалён", "info")
    return redirect(url_for("channels.channels_page"))


@bp.route("/channels/<int:cid>/start", methods=["POST"])
@login_required
def channels_start(cid):
    ch = get_channel(cid)
    if not ch:
        abort(404)
    if supervisor.capacity_reached():
        flash(
            f"Достигнут лимит одновременно работающих каналов "
            f"({supervisor.max_channels}). Остановите один из запущенных каналов.",
            "warn",
        )
    elif supervisor.start(ch):
        events.info("channels", f"channel {cid} started")
        flash(f"Канал «{ch['name']}» запущен", "info")
    else:
        flash(f"Канал «{ch['name']}» уже работает", "warn")
    return redirect(url_for("channels.channels_page"))


@bp.route("/channels/<int:cid>/stop", methods=["POST"])
@login_required
def channels_stop(cid):
    ch = get_channel(cid)
    if not ch:
        abort(404)
    supervisor.stop(cid)
    events.info("channels", f"channel {cid} stopped")
    flash(f"Канал «{ch['name']}» остановлен", "info")
    return redirect(url_for("channels.channels_page"))


@bp.route("/channels/start-all", methods=["POST"])
@login_required
def channels_start_all():
    """Start every stopped channel in the current tab (all tabs = all channels)."""
    type_filter = _bulk_type_filter()
    channels = _bulk_channels(type_filter)
    if not channels:
        flash("Каналов для запуска нет", "warn")
        return _bulk_redirect(type_filter)

    started, already, failed, limited = _start_channels(channels)
    events.info(
        "channels",
        f"start-all: started={len(started)} already={len(already)} "
        f"failed={len(failed)} limited={len(limited)} "
        f"(filter={type_filter or 'all'})",
    )
    if not started and not failed and not limited:
        flash(f"Все каналы уже в эфире ({len(already)})", "info")
    else:
        parts = [f"Запущено каналов: {len(started)} из {len(channels)}"]
        if already:
            parts.append(f"уже работали: {len(already)}")
        if limited:
            parts.append(
                f"лимит одновременно работающих {supervisor.max_channels}: "
                f"не запущено {len(limited)}"
            )
        if failed:
            parts.append(f"не удалось запустить: {len(failed)}")
        flash("; ".join(parts), "warn" if (failed or limited) else "info")
    return _bulk_redirect(type_filter)


@bp.route("/channels/start-selected", methods=["POST"])
@login_required
def channels_start_selected():
    """Start only channels whose ids were checked in the bulk-selection UI."""
    type_filter = _bulk_type_filter()
    selected_ids: list[int] = []
    for raw in request.form.getlist("cid"):
        try:
            cid = int(str(raw).strip())
        except (TypeError, ValueError):
            continue
        if cid > 0 and cid not in selected_ids:
            selected_ids.append(cid)
    if not selected_ids:
        flash("Ничего не выбрано — отметьте остановленные каналы", "warn")
        return _bulk_redirect(type_filter)

    allowed = _bulk_channels(type_filter)
    selected_set = set(selected_ids)
    selected = [ch for ch in allowed if ch["id"] in selected_set]
    if not selected:
        flash("Выбранные каналы не найдены в текущем списке", "warn")
        return _bulk_redirect(type_filter)

    started, already, failed, limited = _start_channels(selected)
    events.info(
        "channels",
        f"start-selected: requested={len(selected_ids)} started={len(started)} "
        f"already={len(already)} failed={len(failed)} limited={len(limited)} "
        f"(filter={type_filter or 'all'}) ids={started}",
    )
    parts = [f"Запущено выбранных: {len(started)} из {len(selected)}"]
    if already:
        parts.append(f"уже работали: {len(already)}")
    if failed:
        parts.append(f"не удалось запустить: {len(failed)}")
    if limited:
        parts.append(
            f"лимит одновременно работающих {supervisor.max_channels}: "
            f"не запущено {len(limited)}"
        )
    ignored = len(selected_ids) - len(selected)
    if ignored:
        parts.append(f"пропущено недоступных: {ignored}")
    if failed or ignored or limited or (not started and not already):
        flash("; ".join(parts), "warn")
    else:
        flash("; ".join(parts), "info")
    return _bulk_redirect(type_filter)


@bp.route("/channels/clear", methods=["POST"])
@login_required
def channels_clear():
    type_filter = (request.form.get("type") or "").strip().lower()

    all_channels = list_channels()
    if type_filter in ("folder", "iptv", "camera", "mosaic"):
        to_delete = [c for c in all_channels
                     if c.get("source_type") == type_filter]
    else:
        to_delete = all_channels

    if not to_delete:
        flash("Нечего удалять", "warn")
        return redirect(url_for("channels.channels_page"))

    removed_ids = []
    for ch in to_delete:
        cid = ch["id"]
        try:
            supervisor.stop(cid)
        except Exception:  # noqa: BLE001
            pass
        try:
            delete_channel(cid)
            removed_ids.append(cid)
        except Exception as exc:  # noqa: BLE001
            events.warn("channels",
                        f"clear: failed to delete channel {cid}: {exc}")
            continue

        hls_dir = DATA_DIR / "hls" / str(cid)
        if hls_dir.is_dir():
            shutil.rmtree(hls_dir, ignore_errors=True)

        pl = DATA_DIR / "playlists" / f"channel_{cid}.txt"
        if pl.exists():
            try:
                pl.unlink()
            except OSError:
                pass

    events.info("channels",
                f"cleared {len(removed_ids)} channels "
                f"(filter={type_filter or 'all'})")
    flash(f"Удалено {len(removed_ids)} канал(ов)", "info")
    return redirect(url_for("channels.channels_page"))
