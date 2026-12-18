"""Admin API for the managed server media library (folder picker)."""
from __future__ import annotations

from flask import Blueprint, jsonify, request

from auth import login_required
from event_writer import events
from media_library import MediaLibraryError, browse, library_root, mkdir

bp = Blueprint("media", __name__, url_prefix="/media")


@bp.route("/browse")
@login_required
def media_browse():
    try:
        data = browse(request.args.get("path", ""))
    except MediaLibraryError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    except OSError as exc:
        return jsonify(ok=False, error=f"Ошибка чтения медиатеки: {exc}"), 500
    return jsonify(ok=True, **data)


@bp.route("/mkdir", methods=["POST"])
@login_required
def media_mkdir():
    payload = request.get_json(silent=True) or request.form
    parent = payload.get("path", "")
    try:
        created = mkdir(parent, payload.get("name", ""))
    except MediaLibraryError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    events.info("media", f"folder created: {created['path']}")
    return jsonify(ok=True, root=str(library_root()), **created), 201
