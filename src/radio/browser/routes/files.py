"""Blueprint ``files``: страница UI и отдача медиа/каталога станций.

Роуты: ``GET /`` (index), ``GET /api/browser/stream|cover|track|trackcover``
(медиа, Range) и ``GET /api/browser/radio`` (каталог станций + заглушка).
Корень трека выбирает сервер (SSD-архив → SD-Библиотека).
"""

from __future__ import annotations

import os

from flask import Blueprint, abort, jsonify, make_response, render_template, send_file

from ... import library_util
from ..context import _radio_payload


def create_files_bp(ctx) -> Blueprint:
    bp = Blueprint("files", __name__)

    @bp.get("/")
    def index():
        resp = make_response(render_template(
            "browser.html",
            admin_token=ctx.admin_token,
            asset_js=ctx.asset_ver("browser.js"),
            asset_css=ctx.asset_ver("app.css"),
            asset_lib=ctx.asset_ver("library_player.js"),
        ))
        resp.headers["Cache-Control"] = "no-cache, must-revalidate"
        return resp

    @bp.get("/api/browser/stream/<path:rel>")
    def api_stream(rel: str):
        """Стримить трек очереди. Корень выбирает сервер: SSD (master) → SD."""
        hit = ctx.resolve_track(rel)
        if hit is None:
            abort(404)
        return send_file(hit[0], conditional=True)

    @bp.get("/api/browser/cover/<path:rel>")
    def api_cover(rel: str):
        """Парная обложка ``.jpg`` для трека (404, если нет)."""
        hit = ctx.resolve_track(rel)
        if hit is not None:
            cover = library_util.cover_path_for(hit[0])
            if os.path.isfile(cover):
                return send_file(cover, conditional=True)
        abort(404)

    @bp.get("/api/browser/track/<source>/<path:rel>")
    def api_track(source: str, rel: str):
        """Стримить аудио из корня источника (Range); иначе 404."""
        root = ctx.root_for(source)
        if root is None:
            abort(404)
        path = library_util.resolve_in(root, rel)
        if path is None or not os.path.isfile(path):
            abort(404)
        return send_file(path, conditional=True)

    @bp.get("/api/browser/trackcover/<source>/<path:rel>")
    def api_trackcover(source: str, rel: str):
        """Стримить парную ``.jpg``-обложку трека (404, если нет)."""
        root = ctx.root_for(source)
        if root is None:
            abort(404)
        # Контракт допускает и имя аудио, и уже готовое имя ``.jpg``.
        path = library_util.resolve_in(root, rel)
        if path is None:
            path = library_util.resolve_in(root, rel, exts=(library_util.COVER_EXT,))
        if path is None:
            abort(404)
        cover = library_util.cover_path_for(path)
        if not os.path.isfile(cover):
            abort(404)
        return send_file(cover, conditional=True)

    @bp.get("/api/browser/radio")
    def api_radio():
        # Заодно отдаём заглушку (fallback), чтобы клиент мог включить её по
        # окончании плейлиста Библиотеки, не полагаясь на состояние очереди.
        fallback = (
            ctx.fallback_view(ctx.bcfg.fallback_station)
            if ctx.bcfg.fallback_enabled
            else None
        )
        return jsonify({"genres": _radio_payload(), "fallback": fallback})

    return bp
