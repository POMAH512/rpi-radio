"""Flask-приложение браузерного канала (порт 8082). Отдельно от 8081.

Отдаёт своё UI (``browser.html``) и API ``/api/browser/*``. Звук выводит клиент;
сервер лишь ведёт свою очередь (``browser.state``) и свой канал сервера.
"""

from __future__ import annotations

import hashlib
import logging
import os

from flask import Flask, abort, jsonify, render_template, request, send_file

from .. import stations as stations_mod, titles
from ..server_client import MusicServer
from . import state
from .config import session_server_cfg

logger = logging.getLogger(__name__)

_AUDIO_EXT = (".ogg", ".mp3", ".flac", ".m4a", ".aac", ".opus", ".wav")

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
        try:
            with open(os.path.join(app.static_folder, name), "rb") as fh:
                return hashlib.sha256(fh.read()).hexdigest()[:12]
        except OSError:
            return "0"

    def _basename(path: str) -> str:
        name = path.replace("\\", "/").rsplit("/", 1)[-1]
        for ext in _AUDIO_EXT:
            if name.lower().endswith(ext):
                return name[: -len(ext)]
        return name

    def _song_view(name: str) -> dict:
        cover = os.path.splitext(name)[0] + ".jpg"
        return {
            "id": name,
            "title": titles.clean_display(_basename(name)),
            "subtitle": "",
            "duration": 0,
            "cover": os.path.isfile(os.path.join(cfg.paths.library, cover)),
        }

    def _library_files() -> list[str]:
        library = cfg.paths.library
        if not os.path.isdir(library):
            return []
        return [
            n for n in sorted(os.listdir(library))
            if n.lower().endswith(_AUDIO_EXT) and os.path.isfile(os.path.join(library, n))
        ]

    def _library_path(rel) -> str | None:
        name = str(rel or "").strip().replace("\\", "/")
        if not name or name.startswith("/") or ".." in name.split("/"):
            return None
        if not name.lower().endswith(_AUDIO_EXT):
            return None
        base = os.path.realpath(cfg.paths.library)
        full = os.path.realpath(os.path.join(base, name))
        if full != base and not full.startswith(base + os.sep):
            return None
        return full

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
            cover = os.path.splitext(path)[0] + ".jpg"
            if os.path.isfile(cover):
                return send_file(cover, conditional=True)
        abort(404)

    # --- чтение -----------------------------------------------------------
    @app.get("/api/browser/radio")
    def api_radio():
        return jsonify({"genres": _radio_payload()})

    @app.get("/api/browser/library")
    def api_library():
        return jsonify({"items": [_song_view(n) for n in _library_files()]})

    @app.get("/api/browser/queue")
    def api_queue():
        sid = _sid()
        items = [_song_view(n) for n in state.get_queue(cfg, sid)]
        # Хвост — весь манифест волны без дублей с локальными (как на 8081).
        local_norms = [titles.normalize_title(_basename(it["id"])) for it in items]
        library_names = _library_files()
        for i, title in enumerate(state.wave(cfg, sid)[1]):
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
        return jsonify({"items": items, "pending": pending, "fallback": fallback})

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
            return jsonify({"ok": True, "item": _song_view(name)})
        if source == "library":
            files = _library_files()
            if not files:
                return jsonify({"ok": False, "error": "Библиотека пуста"}), 400
            index = max(0, min(int(data.get("index") or 0), len(files) - 1))
            name = files[index]
            state.move_to_front(cfg, name, sid)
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
            cover = os.path.splitext(path)[0] + ".jpg"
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
