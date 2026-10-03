"""Flask-приложение браузерного канала (порт 8082). Отдельно от 8081.

Отдаёт своё UI (``browser.html``) и API ``/api/browser/*``. Звук выводит клиент;
сервер лишь ведёт свою очередь (``browser.state``) и свой канал сервера.
"""

from __future__ import annotations

import logging
import os
from urllib.parse import quote

from flask import Flask, abort, jsonify, render_template, request, send_file

from .. import library_util
from .. import playlist_handler
from .. import stations as stations_mod, titles
from ..server_client import MusicServer
from . import metadata
from . import playlists
from . import state
from .config import session_server_cfg

logger = logging.getLogger(__name__)

#: Шаблоны/статика берём из общего пакета radio/ (browser.html, app.css, browser.js).
_RADIO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _radio_payload() -> list[dict]:
    """Каталог станций с URL (свой, не трогаем общий stations.genres_payload)."""
    out: list[dict] = []
    for genre_id, genre_name in stations_mod.GENRE_NAMES.items():
        items = [s for s in stations_mod.STATIONS if s.genre == genre_id]
        if not items:
            continue
        out.append({
            "id": genre_id,
            "name": genre_name,
            "stations": [{"id": s.id, "name": s.name, "url": s.url} for s in items],
        })
    return out


def create_app(cfg, bcfg, server_cfg, server_factory=None) -> Flask:
    app = Flask(
        __name__,
        template_folder=os.path.join(_RADIO_DIR, "templates"),
        static_folder=os.path.join(_RADIO_DIR, "static"),
    )
    app.config["RADIO_BASE_CFG"] = cfg
    app.config["RADIO_BROWSER_CFG"] = bcfg

    def _asset_ver(name: str) -> str:
        return library_util.asset_ver(app.static_folder, name)

    def _basename(path: str) -> str:
        return library_util.basename_no_ext(path)

    def _song_view(name: str) -> dict:
        # Верхняя строка — название песни, нижняя — исполнитель. Источник
        # (диск/РПи) в подпись НЕ попадает. Файл может быть как именем внутри
        # ``library/``, так и абсолютным путём — пробуем прочитать теги.
        path = name if os.path.isabs(name) else os.path.join(cfg.paths.library, name)
        if path and os.path.isfile(path):
            artist, song_title = metadata.resolve_file(path)
        else:
            artist, song_title = metadata.resolve(name)
        return {
            "id": name,
            "title": song_title,
            "subtitle": artist,
            "duration": 0,
            "cover": library_util.cover_exists(cfg.paths.library, name),
        }

    def _library_files() -> list[str]:
        return library_util.library_files(cfg.paths.library)

    def _library_path(rel) -> str | None:
        return library_util.library_path(cfg.paths.library, rel)

    # --- library playlist (read-only, НЕ трогает очередь/состояние) --------
    def _root_for(source: str) -> str | None:
        """Корень для источника трека: ``internal`` → library, ``disk`` → архив."""
        if source == "internal":
            return cfg.paths.library
        if source == "disk":
            return bcfg.archive_dir
        return None

    def _playlist_item(track: dict) -> dict:
        """Пункт плейлиста: исходные ключи трека + ``url`` + ``cover_url``."""
        item = dict(track)
        source = str(track.get("source") or "")
        file = str(track.get("file") or "")
        item["url"] = f"/api/browser/track/{source}/{quote(file)}"
        item["cover_url"] = None
        root = _root_for(source)
        if root is not None and file:
            audio_path = library_util.resolve_in(root, file)
            if audio_path is not None:
                cover = library_util.cover_path_for(audio_path)
                if os.path.isfile(cover):
                    cover_name = os.path.splitext(file)[0] + library_util.COVER_EXT
                    item["cover_url"] = (
                        f"/api/browser/trackcover/{source}/{quote(cover_name)}"
                    )
        return item

    # --- library playlist: у каждого sid свой JSON (см. browser.playlists) ---
    def _load_playlist(sid: str) -> dict:
        """Плейлист сессии ``sid``; при любой ошибке — пустой ответ (без краха)."""
        version, tracks = playlists.load(cfg.paths.data, bcfg.playlist_path, sid)
        items = [_playlist_item(t) for t in tracks]
        return {"version": version, "count": len(items), "items": items}

    def _server(sid: str = "public"):
        scfg = session_server_cfg(server_cfg, bcfg, sid)
        if server_factory is not None:
            return server_factory(scfg)
        from .config import server_holder
        return MusicServer(server_holder(scfg))

    def _sid() -> str:
        """Идентификатор устройства из заголовка ``X-Client-Id``.

        Санитизируем (``[A-Za-z0-9_-]``, ≤64); пусто/невалидно -> ``"public"``
        (легаси-канал). Отмечаем активность сессии (``state.touch``).
        """
        sid = state.safe_sid(request.headers.get("X-Client-Id", ""))
        state.touch(cfg, sid)
        return sid

    def _sid_ro() -> str:
        """Санитизированный ``sid`` без отметки активности (для read-only роутов)."""
        return state.safe_sid(request.headers.get("X-Client-Id", ""))

    def _fallback_view(name):
        st = stations_mod.by_id(name) if name else None
        if st is None:
            return None
        return {"id": st.id, "name": st.name, "url": st.url}

    # --- страница ---------------------------------------------------------
    @app.get("/")
    def index():
        from flask import make_response
        resp = make_response(render_template(
            "browser.html",
            asset_js=_asset_ver("browser.js"),
            asset_css=_asset_ver("app.css"),
            asset_lib=_asset_ver("library_player.js"),
        ))
        resp.headers["Cache-Control"] = "no-cache, must-revalidate"
        return resp

    # --- файлы ------------------------------------------------------------
    @app.get("/api/browser/stream/<path:rel>")
    def api_stream(rel: str):
        path = _library_path(rel)
        if path is None or not os.path.isfile(path):
            abort(404)
        return send_file(path, conditional=True)

    @app.get("/api/browser/cover/<path:rel>")
    def api_cover(rel: str):
        """Парная обложка ``.jpg`` для трека библиотеки (404, если нет)."""
        path = _library_path(rel)
        if path is not None:
            cover = library_util.cover_path_for(path)
            if os.path.isfile(cover):
                return send_file(cover, conditional=True)
        abort(404)

    # --- плейлист библиотеки: у каждого sid свой JSON ---------------------
    @app.get("/api/browser/playlist")
    def api_playlist():
        """Плейлист текущего sid (read-only; файлов не создаёт)."""
        return jsonify(_load_playlist(_sid_ro()))

    @app.post("/api/browser/playlist/remove")
    def api_playlist_remove():
        """Убрать треки из плейлиста ТЕКУЩЕГО sid по ``id`` и вернуть остаток.

        Правится только JSON владельца; физические файлы не трогаются. При
        отсутствии/битом файле — пустой ответ (HTTP 200, без 500).
        """
        data = request.get_json(silent=True) or request.form.to_dict()
        raw = data.get("items")
        remove_ids = {str(x) for x in raw} if isinstance(raw, list) else set()
        sid = _sid_ro()
        remaining = playlists.remove(cfg.paths.data, bcfg.playlist_path, sid, remove_ids)
        items = [_playlist_item(t) for t in remaining]
        return jsonify({"ok": True, "count": len(items), "items": items})

    @app.post("/api/browser/playlist/order")
    def api_playlist_order():
        """Запрос в обработчик: сгенерированный плейлист становится личным.

        Тело ``{"query": "<текст>"}``. Заменяет плейлист ТЕКУЩЕГО sid.
        """
        data = request.get_json(silent=True) or request.form.to_dict()
        query = str(data.get("query", "")).strip()
        if not query:
            return jsonify({"ok": False, "error": "Пустой запрос"}), 400
        sid = _sid_ro()
        result = playlist_handler.handle(
            query,
            library=cfg.paths.library,
            archive=bcfg.archive_dir,
            count=bcfg.default_playlist_size,
            sid=sid,
            handler=bcfg.playlist_handler,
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
            cfg.paths.data, bcfg.playlist_path, sid, result["tracks"]
        )
        items = [_playlist_item(t) for t in tracks]
        return jsonify({
            "ok": True,
            "accepted": result["accepted"],
            "message": result["message"],
            "count": len(items),
            "items": items,
        })

    @app.get("/api/browser/track/<source>/<path:rel>")
    def api_track(source: str, rel: str):
        """Стримить аудио из корня источника (Range); иначе 404."""
        root = _root_for(source)
        if root is None:
            abort(404)
        path = library_util.resolve_in(root, rel)
        if path is None or not os.path.isfile(path):
            abort(404)
        return send_file(path, conditional=True)

    @app.get("/api/browser/trackcover/<source>/<path:rel>")
    def api_trackcover(source: str, rel: str):
        """Стримить парную ``.jpg``-обложку трека (404, если нет)."""
        root = _root_for(source)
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

    # --- чтение -----------------------------------------------------------
    @app.get("/api/browser/radio")
    def api_radio():
        # Заодно отдаём заглушку (fallback), чтобы клиент мог включить её по
        # окончании плейлиста Библиотеки, не полагаясь на состояние очереди.
        fallback = _fallback_view(bcfg.fallback_station) if bcfg.fallback_enabled else None
        return jsonify({"genres": _radio_payload(), "fallback": fallback})

    @app.get("/api/browser/library")
    def api_library():
        return jsonify({"items": [_song_view(n) for n in _library_files()]})

    @app.get("/api/browser/queue")
    def api_queue():
        sid = _sid()
        items = [_song_view(n) for n in state.get_queue(cfg, sid)]
        # Хвост — только ЕЩЁ НЕ забранные пункты волны (от курсора), как на 8081.
        # Если показывать весь манифест, уже проигранные/забранные пункты всплывают
        # в хвосте заново — список выглядит полным, хотя очередь пуста.
        local_norms = [titles.normalize_title(_basename(it["id"])) for it in items]
        library_names = _library_files()
        for i, title in enumerate(state.remaining(cfg, sid)):
            want = titles.normalize_title(title)
            if not want:
                continue
            if any(want == ln or want in ln or ln in want for ln in local_norms if ln):
                continue
            items.append({
                "id": f"wave:{i}",
                "title": titles.clean_display(title),
                "subtitle": "",
                "duration": 0,
                "state": "wave",
                # Откуда приедет пункт: совпал с Библиотекой → «с диска»,
                # иначе его скачает сервер → «с сервера».
                "source": "disk" if titles.library_match_one(title, library_names) else "server",
                # Волновой хвост пассивен: без этого клиент рисовал бы
                # свайп-подложку «Убрать» (и она просвечивала через opacity волны).
                "removable": False,
            })
        pending = state.is_pending(cfg, sid)
        fallback = None
        if not state.get_queue(cfg, sid) and bcfg.fallback_enabled:
            fallback = _fallback_view(bcfg.fallback_station)
        last_ok, last_fb = state.get_download_health(cfg, sid)
        if last_ok is not None and (last_fb is None or last_ok >= last_fb):
            health = "ok"
        elif last_fb is not None:
            health = "down"
        else:
            health = "unknown"
        return jsonify({
            "items": items,
            "pending": pending,
            "fallback": fallback,
            "download": {
                "state": health,
                "last_server_ok": last_ok,
                "last_fallback": last_fb,
            },
        })

    # --- управление -------------------------------------------------------
    @app.post("/api/browser/play")
    def api_play():
        sid = _sid()
        data = request.get_json(silent=True) or request.form.to_dict()
        source = data.get("source")
        if source == "orders":
            queue = state.get_queue(cfg, sid)
            if not queue:
                return jsonify({"ok": False, "error": "Список пуст"}), 400
            index = max(0, min(int(data.get("index") or 0), len(queue) - 1))
            name = queue[index]
            state.move_to_front(cfg, name, sid)
            state.set_seed(cfg, os.path.splitext(os.path.basename(name))[0], sid)
            return jsonify({"ok": True, "item": _song_view(name)})
        if source == "library":
            files = _library_files()
            if not files:
                return jsonify({"ok": False, "error": "Библиотека пуста"}), 400
            index = max(0, min(int(data.get("index") or 0), len(files) - 1))
            name = files[index]
            state.move_to_front(cfg, name, sid)
            state.set_seed(cfg, os.path.splitext(os.path.basename(name))[0], sid)
            return jsonify({"ok": True, "item": _song_view(name)})
        if source == "radio":
            st = stations_mod.by_id(str(data.get("station_id", "")))
            if st is None:
                return jsonify({"ok": False, "error": "Неизвестная станция"}), 400
            return jsonify({"ok": True, "item": None, "url": st.url})
        return jsonify({"ok": False, "error": "Не указан источник"}), 400

    @app.post("/api/browser/advance")
    def api_advance():
        sid = _sid()
        data = request.get_json(silent=True) or request.form.to_dict()
        name = str(data.get("id", "")).strip()
        if name:
            state.remove_items(cfg, [name], sid)
        queue = state.get_queue(cfg, sid)
        return jsonify({"ok": True, "item": _song_view(queue[0]) if queue else None})

    @app.post("/api/browser/remove")
    def api_remove():
        sid = _sid()
        data = request.get_json(silent=True) or request.form.to_dict()
        raw = data.get("items")
        if isinstance(raw, str):
            raw = [raw]
        if not isinstance(raw, list) or not raw:
            return jsonify({"ok": False, "error": "Не выбраны треки"}), 400
        removed = state.remove_items(cfg, [str(x) for x in raw], sid)
        if removed == 0:
            return jsonify({"ok": False, "error": "Нечего убирать"}), 400
        return jsonify({"ok": True, "removed": removed})

    @app.post("/api/browser/order")
    def api_order():
        sid = _sid()
        data = request.get_json(silent=True) or request.form.to_dict()
        query = str(data.get("query", "")).strip()
        if not query:
            return jsonify({"ok": False, "error": "Пустой запрос"}), 400

        try:
            with _server(sid) as srv:
                srv.ensure_dir()
                if srv.exists(bcfg.request_name):
                    # Сервер занят (чужой/наш запрос уже висит) — не мешаем и
                    # НЕ трогаем очередь/pending: заказ фактически не отправлен.
                    return jsonify({"ok": True, "busy": True})
                srv.put_request(query)
        except Exception as exc:  # noqa: BLE001 — сервер внешний
            logger.warning("browser order: %s", exc)
            return jsonify({"ok": False, "error": str(exc)}), 502

        # Запрос реально отправлен — только теперь меняем волну: текущий и
        # следующий треки остаются, хвост уходит.
        queue = state.get_queue(cfg, sid)
        state.set_queue(cfg, queue[:2], sid=sid)
        state.set_pending(cfg, True, ttl=bcfg.pending_seconds, sid=sid)
        return jsonify({"ok": True})

    @app.post("/api/browser/library/delete")
    def api_library_delete():
        data = request.get_json(silent=True) or request.form.to_dict()
        raw = data.get("items")
        if isinstance(raw, str):
            raw = [raw]
        if not isinstance(raw, list) or not raw:
            return jsonify({"ok": False, "error": "Не выбраны треки"}), 400
        deleted = []
        for rel in raw:
            path = _library_path(rel)
            if path is None:
                continue
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
            except OSError as exc:
                logger.warning("browser library delete: %s: %s", rel, exc)
                continue
            cover = library_util.cover_path_for(path)
            if os.path.isfile(cover):
                try:
                    os.remove(cover)
                except OSError:
                    pass
            deleted.append(str(rel))
        if not deleted:
            return jsonify({"ok": False, "error": "Нечего удалять"}), 400
        return jsonify({"ok": True, "deleted": len(deleted)})

    return app
