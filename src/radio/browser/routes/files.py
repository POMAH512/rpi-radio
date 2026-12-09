"""Blueprint ``files``: страница UI и отдача медиа/каталога станций.

Роуты: ``GET /`` (index), ``GET /api/browser/stream|cover|track|trackcover``
(медиа, Range) и ``GET /api/browser/radio`` (каталог станций + заглушка).
Корень трека выбирает сервер (SSD-архив → SD-Библиотека).

У ``track`` есть переключатель качества ``?q=low|high|orig``: ``low`` отдаёт тот
же трек mp3 (~192 кбит/с) из кэша ``transcode_cache`` - обычный файл, поэтому
работает Range/перемотка. Первый запрос ждёт транскод, дальше кэш; при сбое
ffmpeg - живой поток (без Range), как раньше. ``high``/``orig`` - байты файла.
Без ``q`` внешний клиент (обратный SSH-туннель на релей, для Pi это
``remote_addr`` 127.0.0.1) получает mp3 по ``browser.external_stream``, а
LAN-клиент - исходник (FLAC не трогаем).
"""

from __future__ import annotations

import logging
import os
import subprocess

from flask import (
    Blueprint,
    Response,
    abort,
    jsonify,
    make_response,
    render_template,
    request,
    send_file,
)

from ... import library_util
from .. import transcode_cache
from ..context import _radio_payload
from ..export import _ffmpeg_bin

logger = logging.getLogger(__name__)

#: Адреса, с которых приходят запросы через обратный SSH-туннель на релей: для
#: Pi TCP-соединение локальное, но клиент за ним - внешний (LTE, чужой Wi-Fi).
_TUNNEL_ADDRS = frozenset({"127.0.0.1", "::1"})

#: Явный ``q``, требующий транскода; ``high``/``orig`` = исходный файл.
_QUALITY_LOW = "low"

#: Кусок mp3-потока: крупнее - заметный старт-ап, мельче - лишние итерации.
_CHUNK_SIZE = 64 * 1024

#: Битрейт транскода: 192 кбит/с хватает для телефона, FLAC-источник жмётся в ~7 раз.
_MP3_BITRATE = transcode_cache.MP3_BITRATE

#: Предупреждение об отсутствии ffmpeg - один раз на процесс (иначе каждый
#: трек внешнего клиента писал бы в журнал одно и то же).
_no_ffmpeg_warned = False


def _external_stream(bcfg) -> str:
    """Режим внешних клиентов из конфига: ``"mp3"`` (дефолт) или ``"original"``.

    Читаем защитно (у фейковых конфигов в тестах поля может не быть): всё, что
    не явное ``original``, считается ``mp3``.
    """
    value = str(getattr(bcfg, "external_stream", "mp3") or "").strip().lower()
    return "original" if value == "original" else "mp3"


def _is_external() -> bool:
    """Клиент пришёл НЕ из локальной сети (через обратный туннель на релей)."""
    return (request.remote_addr or "") in _TUNNEL_ADDRS


def _requested_quality(bcfg) -> str:
    """Качество потока для текущего запроса: ``"low"`` (mp3) или ``"high"``.

    Явный ``q`` важнее автовыбора: ``q=low`` сжимает и на LAN, ``q=high|orig``
    отдаёт исходник даже через туннель. Мусор в ``q`` = параметра нет.
    """
    raw = str(request.args.get("q") or "").strip().lower()
    if raw == _QUALITY_LOW:
        return _QUALITY_LOW
    if raw in ("high", "orig"):
        return "high"
    if _is_external() and _external_stream(bcfg) == "mp3":
        return _QUALITY_LOW
    return "high"


def _warn_no_ffmpeg() -> None:
    """Сказать про отсутствующий ffmpeg ровно один раз на процесс."""
    global _no_ffmpeg_warned
    if _no_ffmpeg_warned:
        return
    _no_ffmpeg_warned = True
    logger.warning(
        "transcode: ffmpeg не найден - отдаю исходные файлы "
        "(проверьте browser.ffmpeg_path или PATH)"
    )


def _send_original(path: str):
    """Отдать файл как есть (Range поддерживается) + пометка в заголовке."""
    resp = send_file(path, conditional=True)
    resp.headers["X-Stream"] = "original"
    return resp


def _send_cached(path):
    """Отдать готовый mp3 из кэша: обычный файл, Range/перемотка работают."""
    resp = send_file(str(path), conditional=True, mimetype="audio/mpeg")
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["X-Stream"] = "transcode-mp3-cache"
    return resp


def _transcode_response(bcfg, path: str):
    """``Response`` с mp3-потоком из ffmpeg либо ``None`` (транскод невозможен).

    Range здесь НЕ поддерживается: ffmpeg отдаёт поток без знания о размере, а
    клиент не может перескочить. Chromium это переживает (начинает с нуля и
    играет), а на мобильном поток всё равно стартует с начала трека.

    Процесс обязательно гасим в ``finally`` генератора: клиент с LTE обрывает
    поток штатно, и без ``kill`` брошенный ffmpeg продолжал бы читать файл и
    жечь CPU на Pi.
    """
    ffmpeg = _ffmpeg_bin(bcfg)
    if not ffmpeg:
        _warn_no_ffmpeg()
        return None
    cmd = [
        ffmpeg, "-v", "error", "-nostdin", "-i", path, "-vn", "-map", "0:a:0",
        "-c:a", "libmp3lame", "-b:a", _MP3_BITRATE, "-f", "mp3", "-",
    ]
    try:
        proc = subprocess.Popen(  # noqa: S603 - путь пришёл из резолвера, без shell
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,  # unbuffered: читаем то, что уже готово (без задержки)
        )
    except (OSError, ValueError) as exc:
        logger.warning("transcode: ffmpeg не запустился (%s) - отдаю исходник", exc)
        return None

    out = proc.stdout
    if out is None:  # pragma: no cover - с ``stdout=PIPE`` поток есть всегда
        try:
            proc.kill()
            proc.wait()
        except OSError:
            pass
        return None

    def _stream():
        try:
            while True:
                chunk = out.read(_CHUNK_SIZE)
                if not chunk:
                    break
                yield chunk
        finally:
            # Обрыв клиента/ошибка отдачи закрывает генератор -> гасим ffmpeg.
            try:
                proc.kill()
            except OSError:
                pass
            try:
                out.close()
            except OSError:
                pass
            try:
                proc.wait()
            except OSError:
                pass

    resp = Response(_stream(), mimetype="audio/mpeg")
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Stream"] = "transcode-mp3"
    return resp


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
        """Стримить аудио из корня источника (Range); иначе 404.

        Качество - ``?q=low|high|orig`` (см. ``_requested_quality``). ``low`` -
        mp3 192 кбит/с из кэша (Range работает); при сбое кэша - живой поток
        (без Range). Остальное - байты файла как раньше. Уже-.mp3 не
        транскодируем: те же байты, но бесплатно по CPU.
        """
        root = ctx.root_for(source)
        if root is None:
            abort(404)
        path = library_util.resolve_in(root, rel)
        if path is None or not os.path.isfile(path):
            abort(404)
        if _requested_quality(ctx.bcfg) == _QUALITY_LOW and not str(
            path
        ).lower().endswith(".mp3"):
            cached = transcode_cache.ensure_cached(
                ctx.cfg, ctx.bcfg, path, _ffmpeg_bin(ctx.bcfg)
            )
            if cached is not None:
                return _send_cached(cached)
            resp = _transcode_response(ctx.bcfg, path)
            if resp is not None:
                return resp
        return _send_original(path)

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
