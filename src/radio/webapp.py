"""Flask-приложение мини-радио: мобильный UI + JSON API.

API (контракт зафиксирован, UI в `templates/index.html` + `static/`):

    GET  /                 → страница приложения
    GET  /api/now          → что играет сейчас + состояние
    GET  /api/radio        → каталог станций по жанрам
    GET  /api/library      → локальная библиотека (архив)
    GET  /api/orders       → «Мой плейлист» (живая очередь) + флаг загрузки волны
    POST /api/play         → играть станцию / трек библиотеки / трек плейлиста
    POST /api/control      → play/pause/toggle/stop/next/prev
    POST /api/volume       → установить громкость
    POST /api/order        → отправить заказ (смена волны) на внешний сервер
    POST /api/orders/remove → убрать треки из «Моего плейлиста»
    POST /api/announce     → озвучить погоду/праздники (кнопки в плеере)
    POST /api/library/delete → удалить выбранные треки из библиотеки
"""

from __future__ import annotations

import hashlib
import logging
import os
from contextlib import contextmanager
from urllib.parse import quote

from flask import Flask, abort, jsonify, render_template, request, send_file

from . import announcements, autoplay, queue_ops, stations as stations_mod, titles, wavestate
from .config import Config
from .mpd import MPDClient, MPDError
from .server_client import MusicServer

logger = logging.getLogger(__name__)

_AUDIO_EXT = (".ogg", ".mp3", ".flac", ".m4a", ".aac", ".opus", ".wav")


def create_app(cfg: Config, server_factory=MusicServer, mpd_factory=MPDClient) -> Flask:
    app = Flask(__name__)
    app.config["RADIO_CFG"] = cfg

    # --- helpers ---------------------------------------------------------
    @contextmanager
    def mpd():
        client = mpd_factory(cfg.mpd)
        client.connect()
        try:
            yield client
        finally:
            client.close()

    def _asset_ver(name: str) -> str:
        """Хэш статики для cache-busting (?v=…), как в браузерном канале."""
        try:
            with open(os.path.join(app.static_folder, name), "rb") as fh:
                return hashlib.sha256(fh.read()).hexdigest()[:12]
        except OSError:
            return "0"

    def _songs(rows, key: str = "file") -> list[dict]:
        items: list[dict] = []
        cur: dict | None = None
        for k, v in rows:
            if k == key:
                cur = {key: v}
                items.append(cur)
            elif cur is not None:
                cur[k] = v
        return items

    def _song_view(entry: dict) -> dict:
        path = entry.get("file", "")
        title = titles.clean_display(
            entry.get("Title") or entry.get("Name") or _basename(path)
        )
        extra = titles.clean_display(entry.get("Artist", ""))
        return {"id": path, "title": title, "subtitle": extra, "duration": _secs(entry)}

    def _library_files(client: MPDClient) -> list[str]:
        files = []
        for entry in _songs(client.command("lsinfo")):
            path = entry.get("file", "")
            if path.lower().endswith(_AUDIO_EXT):
                files.append(path)
        return files

    def _library_names() -> list[str]:
        """Имена ``.ogg`` в локальной библиотеке (без обращения к MPD).

        Нужны, чтобы понять происхождение пункта волны для UI: если название
        матчится с файлом Библиотеки — сервер его не качает, трек «с диска».
        """
        library = cfg.paths.library
        if not os.path.isdir(library):
            return []
        return [
            n for n in sorted(os.listdir(library))
            if n.lower().endswith(".ogg") and os.path.isfile(os.path.join(library, n))
        ]

    def _library_path(rel) -> str | None:
        """Безопасно превратить id трека в путь внутри ``library/``.

        Отклоняем пустое, абсолютное, с ``..``, не-аудио и всё, что выходит за
        пределы каталога библиотеки (защита от path traversal).
        """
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

    def _cover_url(file: str) -> str | None:
        """URL обложки для локального трека (``None``, если парного ``.jpg`` нет)."""
        if not file:
            return None
        base = os.path.splitext(os.path.basename(file))[0]
        if not os.path.isfile(os.path.join(cfg.paths.library, base + ".jpg")):
            return None
        return "/api/cover/" + quote(file)

    def _remove_cover(audio_path: str) -> None:
        cover = os.path.splitext(audio_path)[0] + ".jpg"
        if os.path.isfile(cover):
            try:
                os.remove(cover)
            except OSError:
                logger.debug("library delete: не удалось удалить обложку %s", cover, exc_info=True)

    def _purge_from_live_queue(client: MPDClient, names: list[str]) -> None:
        """Убрать удалённые треки из ТЕКУЩЕЙ очереди MPD (если там остались).

        Вызывается после ``stop()``, поэтому можно смело убирать и позицию
        удалённого играющего трека — висячих ссылок остаться не должно.
        """
        wanted = {n for n in names if n}
        if not wanted:
            return
        try:
            rows = client.command("playlistinfo")
        except (MPDError, OSError):
            return
        songs: list[dict] = []
        cur: dict | None = None
        for k, v in rows:
            if k == "file":
                cur = {"file": v}
                songs.append(cur)
            elif cur is not None:
                cur[k] = v
        positions = [
            int(s["Pos"])
            for s in songs
            if s.get("file") in wanted and s.get("Pos") is not None
        ]
        # с конца — чтобы удаление не сдвигало позиции ещё не обработанных
        for pos in sorted(positions, reverse=True):
            try:
                client.delete(pos)
            except MPDError as exc:
                logger.debug("library delete: не удалось убрать позицию %s: %s", pos, exc)

    def _now(client: MPDClient) -> dict:
        status = client.status()
        song = client.currentsong()
        file = song.get("file", "")
        state = status.get("state", "stop")
        volume = _int(status.get("volume"), -1)
        cur = _int(status.get("song"), -1)
        station = stations_mod.by_url(file) if file else None

        # Радио: «вперёд/назад» листают каталог станций по кругу — всегда доступны.
        if file and queue_ops.is_stream(file):
            nav = bool(stations_mod.STATIONS)
            return {
                "state": state,
                "volume": volume,
                "source": "radio",
                "station_id": station.id if station else None,
                "title": station.name if station else "Радио",
                "subtitle": stations_mod.GENRE_NAMES.get(station.genre, "") if station else "",
                "cover": None,
                "has_next": nav,
                "has_prev": nav,
            }

        # Локальный трек: «вперёд/назад» ходят по локальным записям списка.
        if file:
            positions = [
                p
                for p in (_int(entry.get("Pos"), -1) for entry in queue_ops.local_entries(client))
                if p >= 0
            ]
            return {
                "state": state,
                "volume": volume,
                "source": "song",
                "station_id": None,
                "title": titles.clean_display(song.get("Title") or _basename(file)),
                "subtitle": titles.clean_display(song.get("Artist", "")),
                "cover": _cover_url(file),
                "has_next": any(p > cur for p in positions),
                "has_prev": any(p < cur for p in positions),
            }

        return {
            "state": state,
            "volume": volume,
            "source": None,
            "station_id": None,
            "title": "",
            "subtitle": "",
            "cover": None,
            "has_next": False,
            "has_prev": False,
        }

    def _switch_context(client: MPDClient, step: int) -> bool:
        """«Вперёд/назад» в текущем контексте: станции по каталогу или локальные треки.

        Играет станция → следующая/предыдущая станция каталога (по кругу).
        Играет локальный трек → следующий/предыдущий локальный (потоки вычищаются).
        """
        try:
            file = client.currentsong().get("file", "")
        except (MPDError, OSError):
            return False
        if queue_ops.is_stream(file):
            station = stations_mod.by_url(file)
            nxt = stations_mod.neighbour(station.id if station else "", step)
            return bool(nxt) and queue_ops.play_station(client, nxt.url)
        if step > 0:
            return queue_ops.next_local(client)
        return queue_ops.prev_local(client)

    # --- страница --------------------------------------------------------
    @app.get("/")
    def index():
        return render_template(
            "index.html",
            asset_css=_asset_ver("app.css"),
            asset_js=_asset_ver("app.js"),
        )

    # --- чтение ----------------------------------------------------------
    @app.get("/api/now")
    def api_now():
        try:
            with mpd() as client:
                return jsonify(_now(client))
        except (MPDError, OSError) as exc:
            logger.warning("now: MPD недоступен: %s", exc)
            return jsonify(_offline())

    @app.get("/api/radio")
    def api_radio():
        return jsonify({"genres": stations_mod.genres_payload()})

    @app.get("/api/cover/<path:rel>")
    def api_cover(rel: str):
        """Парная обложка ``.jpg`` для трека библиотеки (404, если нет)."""
        path = _library_path(rel)
        if path is not None:
            cover = os.path.splitext(path)[0] + ".jpg"
            if os.path.isfile(cover):
                return send_file(cover, conditional=True)
        abort(404)

    @app.get("/api/library")
    def api_library():
        try:
            with mpd() as client:
                items = [_song_view(e) for e in _songs(client.command("lsinfo"))
                         if e.get("file", "").lower().endswith(_AUDIO_EXT)]
            return jsonify({"items": items})
        except (MPDError, OSError) as exc:
            return jsonify({"items": [], "error": str(exc)})

    @app.get("/api/orders")
    def api_orders():
        """«Мой плейлист» — живая очередь MPD + остаток волны + флаг загрузки."""
        try:
            with mpd() as client:
                cur = _int(client.status().get("song"), -1)
                items = []
                for entry in queue_ops.local_entries(client):
                    view = _song_view(entry)
                    view["removable"] = _int(entry.get("Pos"), -1) != cur
                    items.append(view)
        except (MPDError, OSError) as exc:
            return jsonify({"items": [], "pending": False, "error": str(exc)})

        # «Хвост» списка: названия волны, ещё не ставшие локальными треками.
        # Показываем их, чтобы весь список из 9 (3 локальных + 6 волны) был на
        # экране. Они пассивны: не удаляются и не запускаются вручную.
        # ``source`` — откуда приедет пункт: совпал с Библиотекой → «с диска»
        # (сервер его не качает), иначе его скачает сервер → «с сервера».
        library_names = _library_names()
        for i, title in enumerate(wavestate.remaining(cfg)):
            items.append({
                "id": f"wave:{i}",
                "title": titles.clean_display(title),
                "subtitle": "",
                "duration": 0,
                "state": "wave",
                "source": "disk" if titles.library_match_one(title, library_names) else "server",
                "removable": False,
            })
        return jsonify({"items": items, "pending": wavestate.is_pending(cfg)})

    # --- управление ------------------------------------------------------
    @app.post("/api/play")
    def api_play():
        data = _payload()
        try:
            with mpd() as client:
                source = data.get("source")
                if source == "radio" or data.get("station_id"):
                    station = stations_mod.by_id(str(data.get("station_id", "")))
                    if station is None:
                        return jsonify({"ok": False, "error": "Неизвестная станция"}), 400
                    # Станция дописывается в очередь и играет — «Мой плейлист» не стирается.
                    queue_ops.play_station(client, station.url)
                elif source == "orders":
                    # Тек. контекст — список: станции из очереди убираем заранее,
                    # чтобы позиции не сдвинулись и MPD не ушёл в поток.
                    queue_ops.purge_streams(client)
                    entries = queue_ops.local_entries(client)
                    if not entries:
                        return jsonify({"ok": False, "error": "Список пуст"}), 400
                    index = max(0, min(_int(data.get("index"), 0), len(entries) - 1))
                    pos = _int(entries[index].get("Pos"), 0)
                    # Тап = «играть сейчас»: трек встаёт в начало списка и играет.
                    queue_ops.play_position(client, pos)
                elif source == "library":
                    files = _library_files(client)
                    if not files:
                        return jsonify({"ok": False, "error": "Библиотека пуста"}), 400
                    index = max(0, min(_int(data.get("index"), 0), len(files) - 1))
                    # Тап по треку в Библиотеке: он становится ПЕРВЫМ в списке и играет.
                    queue_ops.play_local_now(client, files[index])
                else:
                    return jsonify({"ok": False, "error": "Не указан источник"}), 400
            # Пользователь сам включил воспроизведение — снимаем «ручную паузу».
            autoplay.set_user_paused(cfg, False)
            return jsonify({"ok": True})
        except (MPDError, OSError) as exc:
            logger.warning("play: %s", exc)
            return jsonify({"ok": False, "error": str(exc)}), 502

    @app.post("/api/control")
    def api_control():
        action = str(_payload().get("action", ""))
        paused = False
        try:
            with mpd() as client:
                if action == "play":
                    client.play()
                elif action == "pause":
                    client.pause(True)
                    paused = True
                elif action == "toggle":
                    if client.state() == "play":
                        client.pause(True)
                        paused = True
                    else:
                        client.play()
                elif action == "stop":
                    client.stop()
                    paused = True
                elif action == "next":
                    _switch_context(client, 1)
                elif action == "prev":
                    _switch_context(client, -1)
                else:
                    return jsonify({"ok": False, "error": f"Неизвестное действие: {action}"}), 400
            # Ручной стоп/пауза запоминаем, чтобы автовозобновление не спорило.
            autoplay.set_user_paused(cfg, paused)
            return jsonify({"ok": True})
        except (MPDError, OSError) as exc:
            return jsonify({"ok": False, "error": str(exc)}), 502

    @app.post("/api/announce")
    def api_announce():
        """Кнопки «погода»/«праздники»: озвучить то же, что делает расписание."""
        kind = str(_payload().get("kind", "")).strip()
        if kind not in announcements.KINDS:
            return jsonify({"ok": False, "error": "Неизвестный вид объявления"}), 400
        if announcements.is_busy():
            return jsonify({"ok": False, "error": "Уже говорю"}), 409
        try:
            with mpd() as client:
                ok = announcements.announce_kind(kind, cfg, client, blocking=False)
        except (MPDError, OSError) as exc:
            logger.warning("announce: %s", exc)
            return jsonify({"ok": False, "error": str(exc)}), 502
        if not ok:
            return jsonify({"ok": False, "error": "Уже говорю"}), 409
        return jsonify({"ok": True})

    @app.post("/api/volume")
    def api_volume():
        volume = _int(_payload().get("volume"), -1)
        if not 0 <= volume <= 100:
            return jsonify({"ok": False, "error": "Громкость 0..100"}), 400
        try:
            with mpd() as client:
                client.set_volume(volume)
            return jsonify({"ok": True, "volume": volume})
        except (MPDError, OSError) as exc:
            return jsonify({"ok": False, "error": str(exc)}), 502

    @app.post("/api/order")
    def api_order():
        query = str(_payload().get("query", "")).strip()
        if not query:
            return jsonify({"ok": False, "error": "Пустой запрос"}), 400

        # 1) Смена волны: старая не проигранная очередь уходит (играющий и
        #    следующий за ним остаются «дождаться волны»), затем сразу
        #    подставляем уже имеющиеся в Библиотеке совпадения по запросу.
        queued: list[str] = []
        try:
            with mpd() as client:
                queue_ops.clear_pending(client)
                names = _library_files(client)
                matches = titles.match_library(query, names)
                limit = max(0, int(cfg.library.order_match_limit))
                matches = matches[:limit] if limit else []
                for name in matches:
                    if queue_ops.add_local(client, name):
                        queued.append(name)
        except (MPDError, OSError) as exc:
            # MPD мог отвалиться — заказ на сервер всё равно отправляем.
            logger.warning("order: MPD недоступен: %s", exc)

        # 2) Отправить запрос на внешний сервер (новая волна).
        try:
            with server_factory(cfg) as server:
                server.put_request(query)
        except Exception as exc:  # noqa: BLE001 — сервер внешний, любые ошибки наружу
            logger.warning("order: %s", exc)
            return jsonify({"ok": False, "error": str(exc)}), 502

        wavestate.set_pending(cfg, True, ttl=cfg.autoplay.pending_seconds)
        return jsonify({"ok": True, "queued": queued})

    @app.post("/api/orders/remove")
    def api_orders_remove():
        data = _payload()
        raw = data.get("items")
        if isinstance(raw, str):
            raw = [raw]
        if not isinstance(raw, list) or not raw:
            return jsonify({"ok": False, "error": "Не выбраны треки"}), 400

        requested = [str(x) for x in raw]
        try:
            with mpd() as client:
                cur = _int(client.status().get("song"), -1)
                by_name: dict[str, int] = {}
                for entry in client.songs():
                    pos = _int(entry.get("Pos"), -1)
                    if pos >= 0 and entry.get("file"):
                        by_name.setdefault(entry["file"], pos)
                hit_playing = any(by_name.get(name) == cur for name in requested)
                positions = {
                    by_name[name] for name in requested
                    if name in by_name and by_name[name] != cur
                }
                removed = 0
                # с конца — чтобы удаление не сдвигало ещё не обработанные позиции
                for pos in sorted(positions, reverse=True):
                    try:
                        client.delete(pos)
                        removed += 1
                    except MPDError as exc:
                        logger.debug("orders remove: позиция %s: %s", pos, exc)
        except (MPDError, OSError) as exc:
            return jsonify({"ok": False, "error": str(exc)}), 502

        if removed == 0:
            error = "Играет сейчас — убрать нельзя" if hit_playing else "Нечего убирать"
            return jsonify({"ok": False, "error": error}), 400
        return jsonify({"ok": True, "removed": removed})

    @app.post("/api/library/delete")
    def api_library_delete():
        data = _payload()
        raw = data.get("items")
        if isinstance(raw, str):
            raw = [raw]
        if not isinstance(raw, list) or not raw:
            return jsonify({"ok": False, "error": "Не выбраны треки"}), 400

        deleted: list[str] = []
        for rel in raw:
            path = _library_path(rel)
            if path is None:
                logger.warning("library delete: отклонён путь %r", rel)
                continue
            try:
                os.remove(path)
            except FileNotFoundError:
                pass  # уже нет — считаем удалённым
            except OSError as exc:
                logger.warning("library delete: не удалось удалить %s: %s", rel, exc)
                continue
            _remove_cover(path)
            deleted.append(str(rel))

        if not deleted:
            return jsonify({"ok": False, "error": "Нечего удалять"}), 400

        try:
            with mpd() as client:
                current = client.currentsong().get("file", "")
                if current and current in deleted:
                    client.stop()
                client.update("")
                client.wait_update()
                _purge_from_live_queue(client, deleted)
        except (MPDError, OSError) as exc:
            logger.warning("library delete: MPD не обновился: %s", exc)
            return jsonify({"ok": True, "deleted": len(deleted)})

        return jsonify({"ok": True, "deleted": len(deleted)})

    return app


def run(cfg: Config) -> None:
    """Запустить dev/standalone-сервер (используется сервисом)."""
    app = create_app(cfg)
    app.run(host=cfg.webapp.host, port=cfg.webapp.port, threaded=True)


# --- утилиты -------------------------------------------------------------
def _payload() -> dict:
    data = request.get_json(silent=True)
    if isinstance(data, dict):
        return data
    return request.form.to_dict()


def _basename(path: str) -> str:
    name = path.replace("\\", "/").rsplit("/", 1)[-1]
    for ext in _AUDIO_EXT:
        if name.lower().endswith(ext):
            return name[: -len(ext)]
    return name


def _int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _secs(entry: dict) -> int:
    for key in ("duration", "Time"):
        if key in entry:
            raw = entry[key]
            if isinstance(raw, str) and "." in raw:
                try:
                    return int(float(raw))
                except ValueError:
                    continue
            return _int(raw, 0)
    return 0


def _offline() -> dict:
    return {
        "state": "stop",
        "volume": 0,
        "source": None,
        "station_id": None,
        "title": "",
        "subtitle": "",
        "has_next": False,
        "has_prev": False,
        "error": "MPD недоступен",
    }
