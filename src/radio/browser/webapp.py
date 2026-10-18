"""Flask-приложение браузерного канала (порт 8082). Отдельно от 8081.

Отдаёт своё UI (``browser.html``) и API ``/api/browser/*``. Звук выводит клиент;
сервер лишь ведёт свою очередь (``browser.state``) и свой канал сервера.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import zipfile
from urllib.parse import quote

from flask import Flask, abort, jsonify, render_template, request, send_file

from .. import library_util
from .. import playlist_handler
from .. import stations as stations_mod, titles
from ..server_client import MusicServer
from . import fetcher as fetcher_mod
from . import metadata
from . import playlists
from . import state
from .config import session_server_cfg

logger = logging.getLogger(__name__)

#: Глобальный (не per-sid) неблокирующий лок отложенного takeover: движок reco-api
#: один на процесс, второй одновременный заказ не должен стекать второй долгий вызов.
#: Проигравший берёт legacy-селектор и отвечает сразу.
_HANDLER_WAVE_LOCK = threading.Lock()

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


_UNSAFE_ZIP_NAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def _safe_zip_name(name, limit: int = 100) -> str:
    """Санитайз имени внутри ZIP: без недопустимых/управляющих символов."""
    cleaned = _UNSAFE_ZIP_NAME.sub("", str(name or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip().rstrip(". ")
    if len(cleaned) > limit:
        cleaned = cleaned[:limit].strip().rstrip(". ")
    return cleaned


def _unique_zip_name(name: str, used: set) -> str:
    """Уникальное имя в архиве: ``Имя (2).ext`` при коллизии."""
    if name not in used:
        used.add(name)
        return name
    base, ext = os.path.splitext(name)
    n = 2
    while f"{base} ({n}){ext}" in used:
        n += 1
    candidate = f"{base} ({n}){ext}"
    used.add(candidate)
    return candidate


def _remove_file(path: str) -> None:
    """Молча удалить временный файл (после отдачи ответа)."""
    try:
        os.remove(path)
    except OSError:
        pass


#: Запас свободного места в каталоге экспорта, который не трогаем (256 МБ).
_EXPORT_FREE_MARGIN = 256 * 1024 * 1024
#: Возраст (сек), после которого подвисший ``*.zip`` экспорта можно удалять.
_EXPORT_STALE_AGE = 30 * 60


def _export_temp_dir(bcfg) -> str:
    """Каталог для временного ZIP-экспорта подборки (НЕ ``/tmp``).

    Приоритет: ``browser.export_temp_dir`` из конфига → подкаталог ``export_tmp``
    рядом с ``playlist_path`` (обычно ``/home/pi/radio/data/export_tmp``). При
    невозможности создать каталог — откат на системный temp. Каталог создаётся
    идемпотентно.
    """
    want = str(getattr(bcfg, "export_temp_dir", "") or "").strip()
    if not want:
        playlist_path = str(getattr(bcfg, "playlist_path", "") or "")
        data_dir = os.path.dirname(playlist_path) if playlist_path else ""
        want = os.path.join(data_dir, "export_tmp") if data_dir else tempfile.gettempdir()
    try:
        os.makedirs(want, exist_ok=True)
        return want
    except OSError as exc:
        logger.warning("export-zip: не удалось создать каталог %s: %s", want, exc)
        return tempfile.gettempdir()


def _cleanup_stale_archives(temp_dir: str, max_age: float = _EXPORT_STALE_AGE) -> None:
    """Best-effort удалить подвисшие ``*.zip`` старше ``max_age`` (прерванные скачивания)."""
    try:
        now = time.time()
        for entry in os.scandir(temp_dir):
            if not entry.name.endswith(".zip") or not entry.is_file():
                continue
            try:
                if now - entry.stat().st_mtime > max_age:
                    os.remove(entry.path)
            except OSError:
                pass
    except OSError:
        pass


#: Качество MP3-транскодинга -> аргументы ffmpeg (``V0`` = LAME VBR ~245 kbps).
_MP3_QUALITY_ARGS: dict[str, list[str]] = {
    "V0": ["-q:a", "0"],
    "320k": ["-b:a", "320k"],
    "192k": ["-b:a", "192k"],
}


def _mp3_quality_args(quality) -> list[str]:
    """Аргументы качества ffmpeg по имени из конфига (неизвестное -> ``V0``)."""
    return _MP3_QUALITY_ARGS.get(str(quality or "").strip(), _MP3_QUALITY_ARGS["V0"])


def _ffmpeg_bin(bcfg) -> str | None:
    """Путь к ``ffmpeg``: из ``bcfg.ffmpeg_path`` или из PATH; ``None`` — нет."""
    want = str(getattr(bcfg, "ffmpeg_path", "") or "").strip()
    if want:
        return want
    return shutil.which("ffmpeg")


def _ffmpeg_prefix(ffmpeg: str) -> list[str]:
    """Команда ffmpeg с пониженным приоритетом (не задушить радиопоток).

    Понижаем через ``nice``/``ionice``, если оба есть; иначе — голый ffmpeg
    (мягкая деградация: лучше медленнее, чем совсем никак).
    """
    if shutil.which("nice") and shutil.which("ionice"):
        return ["nice", "-n", "10", "ionice", "-c", "2", "-n", "7", ffmpeg]
    return [ffmpeg]


def _transcode_to_mp3(
    bcfg, temp_dir: str, src_path: str, artist: str, title: str, ffmpeg: str,
) -> str | None:
    """Перекодировать ``src_path`` в MP3 во временный файл ``temp_dir``.

    Теги (``artist``/``title``, ID3v2.3) и парная обложка (``<base>.jpg``) — если
    есть. Возвращает путь к готовому ``.mp3`` либо ``None`` (нет ffmpeg/сбой) —
    вызывающий просто пропускает трек. Огрызки удаляются.
    """
    try:
        fd, out_path = tempfile.mkstemp(suffix=".mp3", dir=temp_dir)
        os.close(fd)
    except OSError as exc:
        logger.warning("export-zip: не создать временный .mp3: %s", exc)
        return None

    cover = library_util.cover_path_for(src_path)
    if not os.path.isfile(cover):
        cover = None

    cmd = [*_ffmpeg_prefix(ffmpeg), "-y", "-i", src_path]
    if cover:
        cmd += ["-i", cover]
    cmd += ["-vn", "-c:a", "libmp3lame", "-id3v2_version", "3"]
    if artist:
        cmd += ["-metadata", f"artist={artist}"]
    if title:
        cmd += ["-metadata", f"title={title}"]
    cmd += _mp3_quality_args(getattr(bcfg, "export_mp3_quality", "V0"))
    if cover:
        cmd += ["-map", "0:a", "-map", "1:v", "-c:v", "copy",
                "-disposition:v", "attached_pic"]
    cmd += [out_path]

    try:
        proc = subprocess.run(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False
        )
    except (OSError, ValueError) as exc:
        logger.warning("export-zip: ffmpeg не запустился: %s", exc)
        _remove_file(out_path)
        return None
    if proc.returncode != 0 or not os.path.isfile(out_path) or os.path.getsize(out_path) == 0:
        _remove_file(out_path)
        return None
    return out_path


def _handler_wave_titles(tracks, pool, queue, any_format, size) -> list[str]:
    """Спроецировать треки обработчика на показные стемы локальной волны.

    Порядок движка = порядок волны. Оставляем только РЕЗОЛВИМЫЕ стемы — по
    РЕАЛЬНОЙ логике сопоставления, а не строгим равенством норма-множеству:
    стем резолвим, если он точно совпадает по нормализованному имени с аудио-именем
    пула (browser-override ``_library_match`` при ``local_wave_any_format``:
    SSD+SD, все ``AUDIO_EXTS``) ИЛИ ``titles.library_match_one`` даёт попадание
    (ogg-only: exact → substring → обратное вхождение). Плюс: не стоять в очереди;
    дедуп по нормализованному названию; стоп на ``size``. Возвращаются RAW стемы.
    """
    # Точное совпадение нормализованного имени по всем аудио-именам пула
    # (эквивалент browser-override ``_library_match`` при ``any_format``).
    exact_all = (
        {
            titles.normalize_title(library_util.basename_no_ext(c))
            for c in pool
            if any_format or str(c).lower().endswith(fetcher_mod.AUDIO_EXT)
        }
        if any_format
        else set()
    )
    q_norms = {
        titles.normalize_title(library_util.basename_no_ext(x)) for x in queue
    }
    out: list[str] = []
    seen: set[str] = set()
    for t in tracks:
        f = str(t.get("file") or "")
        if not f:
            continue
        stem = library_util.basename_no_ext(f)
        norm = titles.normalize_title(stem)
        if not norm or norm in seen or norm in q_norms:
            continue
        # Резолвимость: точное all-format совпадение (browser-override) ИЛИ
        # ogg-путь ``library_match_one`` (exact/substring/reverse).
        if norm not in exact_all and titles.library_match_one(stem, pool) is None:
            logger.debug("takeover handler: нерезолвимый стем %r", stem)
            continue
        seen.add(norm)
        out.append(stem)
        if len(out) >= size:
            break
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

    def _resolve_track(rel) -> tuple[str, str] | None:
        """Разрешить трек по ОБОИМ корням: SSD-архив (master) → SD-Библиотека.

        Клиент присылает только имя/relpath и НЕ выбирает корень — это делает
        сервер. Возвращает ``(abs_path, "disk"|"internal")`` либо ``None``.
        """
        return library_util.resolve_track(cfg.paths.library, bcfg.archive_dir, rel)

    def _song_view(name: str) -> dict:
        # Верхняя строка — название песни, нижняя — исполнитель. Источник
        # (диск/РПи) в подпись НЕ попадает. Файл может быть как именем внутри
        # ``library/``/SSD-архива, так и абсолютным путём — пробуем прочитать теги.
        # ``id`` всегда равно сохранённому в очереди имени (формат не меняем).
        path = name if os.path.isabs(name) else None
        source = None
        if path is not None and os.path.isfile(path):
            source = "internal"
        else:
            hit = _resolve_track(name)
            if hit is not None:
                path, source = hit
            else:
                path = None
        if path and os.path.isfile(path):
            artist, song_title = metadata.resolve_file(path)
            cover = os.path.isfile(library_util.cover_path_for(path))
        else:
            artist, song_title = metadata.resolve(name)
            cover = library_util.cover_exists(cfg.paths.library, name)
        return {
            "id": name,
            "title": song_title,
            "subtitle": artist,
            "duration": 0,
            "cover": cover,
            "source": source,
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
        """Стримить трек очереди. Корень выбирает сервер: SSD (master) → SD."""
        hit = _resolve_track(rel)
        if hit is None:
            abort(404)
        return send_file(hit[0], conditional=True)

    @app.get("/api/browser/cover/<path:rel>")
    def api_cover(rel: str):
        """Парная обложка ``.jpg`` для трека (404, если нет)."""
        hit = _resolve_track(rel)
        if hit is not None:
            cover = library_util.cover_path_for(hit[0])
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
        # Размер запрошенной подборки: из тела (JSON/form), иначе — дефолт; clamp.
        raw_count = data.get("count")
        try:
            count = int(raw_count) if raw_count not in (None, "") else bcfg.default_playlist_size
        except (TypeError, ValueError):
            count = bcfg.default_playlist_size
        count = max(1, min(count, bcfg.max_playlist_size))
        sid = _sid_ro()
        result = playlist_handler.handle(
            query,
            library=cfg.paths.library,
            archive=bcfg.archive_dir,
            count=count,
            sid=sid,
            handler=bcfg.playlist_handler,
            max_count=bcfg.max_playlist_size,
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

    @app.post("/api/browser/export-zip")
    def api_export_zip():
        """Собрать подборку в один ZIP и отдать файлом (окно «Сохранить как»).

        Принимает JSON телом или form-поле ``payload``: ``{source, folder,
        files:[{file,artist,title,ext}]}`` + необязательный ``format``
        (``"mp3"`` | ``"original"``; отсутствует/невалиден -> ``bcfg.export_format``).
        Формат ``mp3`` (дефолт; веб-UI его не шлёт) отдаёт MP3: mp3-источники
        копируются как есть, остальные перекодируются ffmpeg в MP3 (libmp3lame,
        теги, парная обложка). Сбой/отсутствие ffmpeg -> трек пропускается, запрос
        не срывается. В архив попадают только реально существующие аудиофайлы
        источника; имена — ``Исполнитель - Название.ext`` (+ ``.m3u8``). Файлы
        РПи/битые/выходящие за корень — пропускаются.
        """
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raw = request.form.get("payload")
            if raw:
                try:
                    data = json.loads(raw)
                except (ValueError, TypeError):
                    data = None
        if not isinstance(data, dict):
            return jsonify({"ok": False, "error": "Некорректный запрос"}), 400

        root = _root_for(str(data.get("source") or "disk"))
        if root is None:
            return jsonify({"ok": False, "error": "Неизвестный источник"}), 400

        files = data.get("files")
        if not isinstance(files, list) or not files:
            return jsonify({"ok": False, "error": "Список треков пуст"}), 400

        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        zip_root = _safe_zip_name(data.get("folder")) or f"podborka_{stamp}"

        # Куда класть временный архив/транскоды. НЕ /tmp: на Pi это tmpfs на
        # 256 МБ, и несжатый ZIP подборки туда не влезает (ENOSPC). См.
        # _export_temp_dir. Нужен до транскодинга (пишем .mp3 туда же).
        temp_dir = _export_temp_dir(bcfg)
        _cleanup_stale_archives(temp_dir)

        # Формат вывода: из JSON-тела/payload (или отдельного form-поля), иначе
        # из конфига. Невалидное значение -> дефолт конфига -> mp3.
        fmt = str(data.get("format") or request.form.get("format") or "").strip().lower()
        if fmt not in ("mp3", "original"):
            fmt = str(getattr(bcfg, "export_format", "mp3") or "mp3").strip().lower()
        if fmt not in ("mp3", "original"):
            fmt = "mp3"

        # ffmpeg нужен только для mp3-режима и только для не-mp3 источников.
        ffmpeg = _ffmpeg_bin(bcfg) if fmt == "mp3" else None

        used: set = set()
        plan: list = []       # {src, arcname, src_ext}
        skipped = 0           # пропущенные треки (нет ffmpeg/сбой транскода)
        needed = 0            # оценка размера (исходники >= mp3 — консервативно)
        for it in files:
            if not isinstance(it, dict):
                continue
            rel = str(it.get("file") or "")
            path = library_util.resolve_in(root, rel) if rel else None
            if path is None or not os.path.isfile(path):
                continue
            src_ext = os.path.splitext(path)[1]
            # mp3-режим без ffmpeg: не-mp3 треки сразу пропускаем (без транскода).
            if fmt == "mp3" and src_ext.lower() != ".mp3" and not ffmpeg:
                skipped += 1
                continue
            out_ext = ".mp3" if fmt == "mp3" else src_ext
            artist = _safe_zip_name(it.get("artist"))
            title = _safe_zip_name(it.get("title")) or _safe_zip_name(
                os.path.splitext(os.path.basename(path))[0]
            )
            base = f"{artist} - {title}" if artist else title
            name = _unique_zip_name(
                _safe_zip_name(base + out_ext) or ("track" + out_ext), used
            )
            plan.append({
                "src": path,
                "arcname": f"{zip_root}/{name}",
                "src_ext": src_ext,
                "artist": artist,
                "title": title,
            })
            try:
                needed += os.path.getsize(path)
            except OSError:
                pass

        if not plan:
            return jsonify({"ok": False, "error": "Нет доступных файлов"}), 400

        # Pre-flight: оцениваем суммарный размер и свободное место. Лучше
        # вернуть понятный 507, чем словить ENOSPC на середине записи и отдать 500.
        try:
            free = shutil.disk_usage(temp_dir).free
        except OSError as exc:
            logger.warning("export-zip: не удалось оценить место: %s", exc)
            needed = free = None
        if needed is not None and free is not None and needed + _EXPORT_FREE_MARGIN > free:
            return jsonify({
                "ok": False,
                "error": "Подборка слишком большая для сохранения — уменьшите список треков",
            }), 507

        tmp_path = None
        tmp_mp3: set = set()   # временные .mp3 — чистим на любой ошибке
        names: list = []
        try:
            tmp = tempfile.NamedTemporaryFile(
                delete=False, suffix=".zip", dir=temp_dir
            )
            tmp_path = tmp.name
            tmp.close()
            with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_STORED) as zf:
                for item in plan:
                    disk_path = item["src"]
                    if fmt == "mp3" and item["src_ext"].lower() != ".mp3":
                        if not ffmpeg:
                            skipped += 1
                            continue
                        # Не-mp3 -> транскод во временный .mp3 в ТОМ ЖЕ каталоге;
                        # после записи в ZIP сразу удаляем (не плодим копии).
                        disk_path = _transcode_to_mp3(
                            bcfg, temp_dir, item["src"],
                            item["artist"], item["title"], ffmpeg,
                        )
                        if disk_path is None:
                            skipped += 1
                            continue
                        tmp_mp3.add(disk_path)
                    zf.write(disk_path, item["arcname"])
                    names.append(os.path.basename(item["arcname"]))
                    if disk_path in tmp_mp3:
                        _remove_file(disk_path)
                        tmp_mp3.discard(disk_path)
                if not names:
                    _remove_file(tmp_path)
                    tmp_path = None
                    return jsonify({"ok": False, "error": "Нет доступных файлов"}), 400
                m3u = "#EXTM3U\n" + "".join(n + "\n" for n in names)
                zf.writestr(f"{zip_root}/podborka_{stamp}.m3u8", m3u.encode("utf-8"))
        except OSError as exc:
            # ENOSPC и прочие ошибки ФС: чистим огрызки и отвечаем JSON, а не 500.
            if tmp_path:
                _remove_file(tmp_path)
            for p in tmp_mp3:
                _remove_file(p)
            logger.warning("export-zip: %s", exc)
            return jsonify({
                "ok": False,
                "error": "Подборка слишком большая для сохранения — уменьшите список треков",
            }), 507
        except Exception as exc:  # noqa: BLE001 — не отдаём HTML-500 наружу
            if tmp_path:
                _remove_file(tmp_path)
            for p in tmp_mp3:
                _remove_file(p)
            logger.warning("export-zip: неожиданная ошибка: %s", exc)
            return jsonify({"ok": False, "error": "Не удалось собрать архив"}), 500

        response = send_file(
            tmp_path,
            mimetype="application/zip",
            as_attachment=True,
            download_name=f"podborka_{zip_root}.zip",
        )
        response.call_on_close(lambda: _remove_file(tmp_path))
        # Диагностика: сколько треков не удалось перекодировать (тело не меняем).
        response.headers["X-Skipped-Tracks"] = str(skipped)
        return response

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
        queue = state.get_queue(cfg, sid)
        # Локальные пункты: удаляемость решает СЕРВЕР, а не клиент. ``queue[0]`` —
        # канонически текущий/следующий (а при длине 1 — единственный) трек: его
        # свайпом убирать нельзя, иначе очередь/волна теряют «текущий» пункт.
        items = []
        for idx, name in enumerate(queue):
            view = _song_view(name)
            view["removable"] = idx > 0
            items.append(view)
        # Хвост — только ЕЩЁ НЕ забранные пункты волны (от курсора), как на 8081.
        # Если показывать весь манифест, уже проигранные/забранные пункты всплывают
        # в хвосте заново — список выглядит полным, хотя очередь пуста.
        local_norms = [titles.normalize_title(_basename(it["id"])) for it in items]
        library_names = _library_files()
        # Дисковая волна (sig ``local:``) целиком собрана из Библиотеки — её хвост
        # по определению «с диска» (в т.ч. mp3/flac, которые ``library_match_one``,
        # зеркалящий серверный ogg-контракт, не видит). Серверная волна — как раньше.
        local_wave = state.wave(cfg, sid)[0].startswith("local:")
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
                "source": "disk" if local_wave or titles.library_match_one(title, library_names) else "server",
                # Волновой хвост пассивен: без этого клиент рисовал бы
                # свайп-подложку «Убрать» (и она просвечивала через opacity волны).
                "removable": False,
            })
        # Пока играет локальная (диск) волна — «Загружаю волну…» не показываем:
        # пользователь уже слышит музыку, а серверный pending истечёт по TTL.
        pending = state.is_pending(cfg, sid) and not local_wave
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
        # Серверный guard: первый пункт очереди — играющий/следующий (а при
        # длине 1 — единственный/последний) трек. По свайпу его убирать нельзя,
        # иначе очередь/волна теряют «текущий». Отбрасываем его из запроса; если
        # ничего не осталось — 400 и НЕ трогаем состояние (трек-энд идёт через
        # отдельный api_advance, там снятие переднего легально).
        requested = [str(x) for x in raw]
        queue = state.get_queue(cfg, sid)
        if queue:
            requested = [x for x in requested if x != queue[0]]
        if not requested:
            return jsonify({
                "ok": False,
                "error": "нельзя убрать играющий/первый трек",
            }), 400
        removed = state.remove_items(cfg, requested, sid)
        if removed == 0:
            return jsonify({"ok": False, "error": "Нечего убирать"}), 400
        return jsonify({"ok": True, "removed": removed})

    def _order_takeover(sid: str, query: str):
        """Сервер занят/недоступен: чтим заказ ЛОКАЛЬНО, отправку откладываем.

        Всегда сохраняем отложенный заказ (его отправит фетчер, когда канал
        освободится/перестанет чурнить). Если разрешено — сразу ставим
        query-подобранную локальную волну (`local:`), чтобы пользователь не ждал
        молча. ``set_pending`` НЕ трогаем (серверных файлов ещё нет).
        """
        state.set_pending_order(cfg, query, sid)
        queue = state.get_queue(cfg, sid)
        if bcfg.local_wave and bcfg.fallback_to_library:
            pool = fetcher_mod.merged_audio_names(cfg.paths.library, bcfg.archive_dir)
            titles_: list[str] = []
            lock_busy = not _HANDLER_WAVE_LOCK.acquire(blocking=False)
            if not lock_busy:
                try:
                    # ЗЕРКАЛО библиотечной вкладки (api_playlist_order): те же
                    # kwargs => тот же POST/ранжирование у движка.
                    result = playlist_handler.handle(
                        query,
                        library=cfg.paths.library,
                        archive=bcfg.archive_dir,
                        count=bcfg.default_playlist_size,
                        sid=sid,
                        handler=bcfg.playlist_handler,
                        max_count=bcfg.max_playlist_size,
                    )
                    # Пустой/отклонённый результат -> [] -> legacy-фолбэк ниже.
                    titles_ = _handler_wave_titles(
                        result.get("tracks") or [], pool, queue,
                        bcfg.local_wave_any_format, bcfg.local_wave_size,
                    )
                except Exception as exc:  # noqa: BLE001 — заказ не должен падать
                    logger.warning("takeover handler: %s", exc)
                    titles_ = []
                finally:
                    _HANDLER_WAVE_LOCK.release()
            if not titles_:
                # Tier-2: legacy-селектор (движок недоступен/пуст/лок занят).
                titles_ = fetcher_mod.select_local_wave_titles(
                    pool, query, queue, bcfg.local_wave_size, bcfg.local_wave_any_format
                )
            if titles_:
                sig = "local:" + hashlib.sha256(
                    f"{query}|{time.time()}|{chr(10).join(titles_)}".encode()
                ).hexdigest()[:16]
                state.set_wave(cfg, sig, titles_, sid=sid)
                state.set_queue(cfg, queue[:2], sid=sid)
                # Отдаём из Библиотеки → сервер явно «down» (красный, а не зелёный).
                state.set_download_health(
                    cfg, sid, last_fallback_ts=time.time()
                )
                return jsonify({"ok": True, "local": True, "busy": True})
        return jsonify({"ok": True, "busy": True})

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
                    # Сервер занят (чужой/наш запрос уже висит) — чтим заказ
                    # локально и откладываем отправку (а не молча роняем).
                    return _order_takeover(sid, query)
                srv.put_request(query)
        except Exception as exc:  # noqa: BLE001 — сервер внешний
            logger.warning("browser order: %s", exc)
            # SFTP мёртв — всё равно чтим заказ локально (раньше был 502-drop).
            return _order_takeover(sid, query)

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
