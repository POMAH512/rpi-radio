"""Blueprint ``order``: заказ волны и персональные плейлисты Библиотеки.

Роуты: ``POST /api/browser/order`` и ``GET /api/browser/playlist`` /
``POST /api/browser/playlist/remove|order``. Плейлисты персональные (по ``sid``);
Busy-takeover обслуживает тот же ``playlist_handler.handle``, что и вкладка
Библиотеки (см. ``_handler_wave_titles``).
"""

from __future__ import annotations

import hashlib
import logging
import os
import time

from flask import Blueprint, jsonify, request

from ... import known_ids, library_util, media_index, playlist_handler, titles
from .. import playlists
from .. import state
from .. import transcode_cache
from .. import fetcher as fetcher_mod
from ..context import _HANDLER_WAVE_LOCK, _handler_wave_titles
from ..export import _ffmpeg_bin

logger = logging.getLogger(__name__)

#: Сколько локальных находок заказа ставить в очередь (как ``ORDER_MATCH_LIMIT``
#: на канале 8081).
ORDER_LOCAL_MAX = 5


def _warm_playlist_cache(ctx, items) -> None:
    """Фоново перегнать FLAC-и плейлиста в mp3-кэш (внешний путь).

    Пока играют mp3, FLAC-и уже готовы: перемотка работает без 5-секундной
    паузы на переходе. Ошибки прогрева не влияют на ответ и на плейлист.
    """
    # При external_stream=original внешний клиент получает FLAC; кэш/прогрев
    # не нужны (остаются только для явного ?q=low).
    if str(getattr(ctx.bcfg, "external_stream", "mp3")).strip().lower() != "mp3":
        return
    if int(getattr(ctx.bcfg, "transcode_cache_mb", 0) or 0) <= 0:
        return
    ffmpeg = _ffmpeg_bin(ctx.bcfg)
    if not ffmpeg:
        return
    paths: list[str] = []
    for item in items or []:
        file = str(item.get("file") or "")
        if not file.lower().endswith(".flac"):
            continue
        root = ctx.root_for(item.get("source"))
        if root is None:
            continue
        path = library_util.resolve_in(root, file)
        if path is not None and os.path.isfile(path):
            paths.append(path)
    if paths:
        transcode_cache.warm_async(ctx.cfg, ctx.bcfg, paths, ffmpeg)


def _push_known_before_request(ctx, srv) -> bool:
    """Выложить ``known.txt`` ДО ``request.txt`` (иначе сервер ответит манифестом v1).

    Формат манифеста сервер выбирает по маркеру ``#v2`` в ``known.txt``. Если
    заказ уйдёт раньше (новый канал: фетчер ещё не сделал свой такт), воркер
    прочитает канал без ``known.txt``, скачает всю выборку и выложит старый
    манифест — только реальные имена файлов, без ``id`` и без подсказок «этот
    трек у нас уже есть». Ровно так 11.11.2026 первая волна пришла в формате v1.
    """
    try:
        names = media_index.known_titles(ctx.cfg)
        text = "\n".join(known_ids.snapshot_lines(ctx.cfg, names))
        srv.put_text(ctx.bcfg.known_name, text)
        return True
    except Exception as exc:  # noqa: BLE001 — служебный файл не блокирует заказ
        logger.warning("order: known.txt не выложен: %s", exc)
        return False


def create_order_bp(ctx) -> Blueprint:
    bp = Blueprint("order", __name__)

    @bp.get("/api/browser/playlist")
    def api_playlist():
        """Плейлист текущего sid (read-only; JSON не меняет)."""
        data = ctx.load_playlist(ctx.sid_ro())
        _warm_playlist_cache(ctx, data.get("items") or [])
        return jsonify(data)

    @bp.post("/api/browser/playlist/remove")
    def api_playlist_remove():
        """Убрать треки из плейлиста ТЕКУЩЕГО sid по ``id`` и вернуть остаток.

        Правится только JSON владельца; физические файлы не трогаются. При
        отсутствии/битом файле — пустой ответ (HTTP 200, без 500).
        """
        data = request.get_json(silent=True) or request.form.to_dict()
        raw = data.get("items")
        remove_ids = {str(x) for x in raw} if isinstance(raw, list) else set()
        sid = ctx.sid_ro()
        remaining = playlists.remove(ctx.cfg.paths.data, ctx.bcfg.playlist_path, sid, remove_ids)
        items = [ctx.playlist_item(t) for t in remaining]
        return jsonify({"ok": True, "count": len(items), "items": items})

    @bp.post("/api/browser/playlist/order")
    def api_playlist_order():
        """Запрос в обработчик: сгенерированный плейлист становится личным.

        Тело ``{"query": "<текст>"}``. Заменяет плейлист ТЕКУЩЕГО sid.
        """
        data = request.get_json(silent=True) or request.form.to_dict()
        query = str(data.get("query", "")).strip()
        if not query:
            return jsonify({"ok": False, "error": "Пустой запрос"}), 400
        # Размер запрошенной подборки: из тела (JSON/form), иначе — дефолт; clamp.
        raw_count = data.get("count")
        try:
            count = int(raw_count) if raw_count not in (None, "") else ctx.bcfg.default_playlist_size
        except (TypeError, ValueError):
            count = ctx.bcfg.default_playlist_size
        count = max(1, min(count, ctx.bcfg.max_playlist_size))
        sid = ctx.sid_ro()
        result = playlist_handler.handle(
            query,
            library=ctx.cfg.paths.library,
            archive=ctx.bcfg.archive_dir,
            count=count,
            sid=sid,
            handler=ctx.bcfg.playlist_handler,
            max_count=ctx.bcfg.max_playlist_size,
        )
        # Пустой ответ/сбой движка не должен молча стирать личный плейлист.
        if not result["tracks"] or not result["accepted"]:
            return jsonify({
                "ok": True,
                "accepted": result["accepted"],
                "message": result["message"],
                "count": 0,
                "items": [],
            })
        tracks = playlists.replace_tracks(
            ctx.cfg.paths.data, ctx.bcfg.playlist_path, sid, result["tracks"]
        )
        items = [ctx.playlist_item(t) for t in tracks]
        _warm_playlist_cache(ctx, items)
        return jsonify({
            "ok": True,
            "accepted": result["accepted"],
            "message": result["message"],
            "count": len(items),
            "items": items,
        })

    def _order_takeover(sid: str, query: str):
        """Сервер занят/недоступен: чтим заказ ЛОКАЛЬНО, отправку откладываем.

        Всегда сохраняем отложенный заказ (его отправит фетчер, когда канал
        освободится/перестанет чурнить). Если разрешено — сразу ставим
        query-подобранную локальную волну (`local:`), чтобы пользователь не ждал
        молча. ``set_pending`` НЕ трогаем (серверных файлов ещё нет).
        """
        state.set_pending_order(ctx.cfg, query, sid)
        queue = state.get_queue(ctx.cfg, sid)
        if ctx.bcfg.local_wave and ctx.bcfg.fallback_to_library:
            pool = fetcher_mod.merged_audio_names(ctx.cfg.paths.library, ctx.bcfg.archive_dir)
            titles_: list[str] = []
            lock_busy = not _HANDLER_WAVE_LOCK.acquire(blocking=False)
            if not lock_busy:
                try:
                    # ЗЕРКАЛО библиотечной вкладки (api_playlist_order): те же
                    # kwargs => тот же POST/ранжирование у движка.
                    result = playlist_handler.handle(
                        query,
                        library=ctx.cfg.paths.library,
                        archive=ctx.bcfg.archive_dir,
                        count=ctx.bcfg.default_playlist_size,
                        sid=sid,
                        handler=ctx.bcfg.playlist_handler,
                        max_count=ctx.bcfg.max_playlist_size,
                    )
                    # Пустой/отклонённый результат -> [] -> legacy-фолбэк ниже.
                    titles_ = _handler_wave_titles(
                        result.get("tracks") or [], pool, queue,
                        ctx.bcfg.local_wave_any_format, ctx.bcfg.local_wave_size,
                    )
                except Exception as exc:  # noqa: BLE001 — заказ не должен падать
                    logger.warning("takeover handler: %s", exc)
                    titles_ = []
                finally:
                    _HANDLER_WAVE_LOCK.release()
            if not titles_:
                # Tier-2: legacy-селектор (движок недоступен/пуст/лок занят).
                titles_ = fetcher_mod.select_local_wave_titles(
                    pool, query, queue, ctx.bcfg.local_wave_size, ctx.bcfg.local_wave_any_format
                )
            if titles_:
                sig = "local:" + hashlib.sha256(
                    f"{query}|{time.time()}|{chr(10).join(titles_)}".encode()
                ).hexdigest()[:16]
                state.set_wave(ctx.cfg, sig, titles_, sid=sid)
                state.set_queue(ctx.cfg, queue[:2], sid=sid)
                # Отдаём из Библиотеки → сервер явно «down» (красный, а не зелёный).
                state.set_download_health(
                    ctx.cfg, sid, last_fallback_ts=time.time()
                )
                return jsonify({"ok": True, "local": True, "busy": True})
        return jsonify({"ok": True, "busy": True})

    @bp.post("/api/browser/order")
    def api_order():
        sid = ctx.sid()
        data = request.get_json(silent=True) or request.form.to_dict()
        query = str(data.get("query", "")).strip()
        if not query:
            return jsonify({"ok": False, "error": "Пустой запрос"}), 400

        try:
            with ctx.server(sid) as srv:
                srv.ensure_dir()
                if srv.exists(ctx.bcfg.request_name):
                    # Сервер занят (чужой/наш запрос уже висит) — чтим заказ
                    # локально и откладываем отправку (а не молча роняем).
                    return _order_takeover(sid, query)
                _push_known_before_request(ctx, srv)
                srv.put_request(query)
        except Exception as exc:  # noqa: BLE001 — сервер внешний
            logger.warning("browser order: %s", exc)
            # SFTP мёртв — всё равно чтим заказ локально (раньше был 502-drop).
            return _order_takeover(sid, query)

        # Запрос реально отправлен — только теперь меняем очередь и волну.
        # Как ``place_order_now`` на 8081: сперва ищем совпадения в СВОЁМ
        # каталоге (SD+SSD, все форматы) и ставим их следующими после текущего.
        # Трек, который уже есть у клиента, сервер в манифест не кладёт
        # (контракт known.txt) — без локальной подстановки заказ молча
        # пропадал, и вместо него играла случайная волна.
        hits: list[str] = []
        try:
            exclude = {
                titles.normalize_title(library_util.basename_no_ext(k))
                for k in state.get_queue(ctx.cfg, sid)[:2]
            }
            hits = media_index.match_query_keys(
                ctx.cfg, query, limit=ORDER_LOCAL_MAX, exclude_norms=exclude
            )
        except Exception as exc:  # noqa: BLE001 — матчинг не должен ронять заказ
            logger.warning("order local match failed: %s", exc)
        state.apply_order(ctx.cfg, hits, sid=sid)
        if hits:
            state.set_seed(
                ctx.cfg, library_util.basename_no_ext(hits[0]), sid=sid
            )
        state.set_pending(ctx.cfg, True, ttl=ctx.bcfg.pending_seconds, sid=sid)
        return jsonify({"ok": True, "queued_local": len(hits)})

    return bp
