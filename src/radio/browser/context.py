"""Общий контекст Flask-приложения браузерного канала (8082).

Держит разделяемое состояние/помощники, которые раньше замыкались внутри
``webapp.create_app``: разрешение треков, представление песни, sid-гигиена,
плейлисты, ORIGIN/JSON-guard'ы и фабрику :class:`MusicServer`. Блюпринты
(``browser/routes/*``) получают экземпляр :class:`WebContext` и регистрируют свои
маршруты, не дублируя логику.

Публичные имена ``_handler_wave_titles`` и ``_HANDLER_WAVE_LOCK`` остаются здесь и
реэкспортируются из :mod:`radio.browser.webapp` (на них ссылаются тесты).
"""

from __future__ import annotations

import logging
import os
import threading
import time
from urllib.parse import quote, urlsplit

from flask import request

from .. import library_util, media_index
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


class WebContext:
    """Разделяемое состояние и помощники браузерного приложения.

    Экземпляр создаётся в :func:`radio.browser.webapp.create_app` и передаётся в
    фабрики блюпринтов. Держит ``cfg``/``bcfg``/``server_cfg``/``server_factory`` и
    ``admin_token`` (последний нужен sid-гигиене: при включённом гейте read-only
    запрос аутентифицирован → сессию создаём).
    """

    def __init__(self, cfg, bcfg, server_cfg, server_factory, admin_token, static_folder):
        self.cfg = cfg
        self.bcfg = bcfg
        self.server_cfg = server_cfg
        self.server_factory = server_factory
        self.admin_token = admin_token
        self.static_folder = static_folder

    # --- статика/представление -------------------------------------------
    def asset_ver(self, name: str) -> str:
        return library_util.asset_ver(self.static_folder, name)

    def basename(self, path: str) -> str:
        return library_util.basename_no_ext(path)

    def resolve_track(self, rel) -> tuple[str, str] | None:
        """Разрешить трек по каталогу (SSD-архив master → SD-Библиотека).

        Клиент присылает только ключ (relpath внутри корня) и НЕ выбирает корень —
        это делает сервер. Сначала спрашиваем каталог ``media_index`` (там же
        живёт самолечение протухших записей), затем — живой обход корней: так
        работает и легаси-ключ (голый basename), и первый запуск без каталога.
        Возвращает ``(abs_path, "disk"|"internal")`` либо ``None``.
        """
        hit = media_index.lookup(self.cfg, self.bcfg, rel)
        if hit is not None:
            return hit
        return library_util.resolve_track(
            self.cfg.paths.library, self.bcfg.archive_dir, rel
        )

    def song_view(self, name: str) -> dict:
        # Верхняя строка — название песни, нижняя — исполнитель. Источник
        # (диск/РПи) в подпись НЕ попадает. Файл может быть как именем внутри
        # ``library/``/SSD-архива, так и абсолютным путём — пробуем прочитать теги.
        # ``id`` всегда равно сохранённому в очереди имени (формат не меняем).
        path = name if os.path.isabs(name) else None
        source = None
        if path is not None and os.path.isfile(path):
            source = "internal"
        else:
            hit = self.resolve_track(name)
            if hit is not None:
                path, source = hit
            else:
                path = None
        if path and os.path.isfile(path):
            artist, song_title = metadata.resolve_file(path)
            cover = os.path.isfile(library_util.cover_path_for(path))
        else:
            artist, song_title = metadata.resolve(name)
            cover = library_util.cover_exists(self.cfg.paths.library, name)
        return {
            "id": name,
            "title": song_title,
            "subtitle": artist,
            "duration": 0,
            "cover": cover,
            "source": source,
        }

    def library_files(self) -> list[str]:
        """Ключи Библиотеки из ОБОИХ корней (SSD-first), как ``resolve_track``.

        Источник — каталог ``media_index``: элемент — полный relpath внутри
        своего корня (включая вложенные подпапки SSD), поэтому два разных трека
        с одинаковым basename больше не схлопываются. Если каталога ещё нет
        (первый запуск), падаем на живой обход ``merged_audio_names``.
        """
        keys = media_index.keys(self.cfg)
        if keys:
            return keys
        return fetcher_mod.merged_audio_names(
            self.cfg.paths.library, self.bcfg.archive_dir
        )

    def library_path(self, rel) -> str | None:
        return library_util.library_path(self.cfg.paths.library, rel)

    def root_for(self, source: str) -> str | None:
        """Корень для источника трека: ``internal`` → library, ``disk`` → архив."""
        if source == "internal":
            return self.cfg.paths.library
        if source == "disk":
            return self.bcfg.archive_dir
        return None

    def warm_metadata(self, delay: float = 0.02) -> int:
        """Прогреть кэш тегов по всему каталогу (фоновая нить после старта).

        ``ffprobe`` на файл стоит ~150 мс (в основном запуск процесса), поэтому
        первый проход по большой библиотеке идёт минутами — делаем его в фоне, а
        результат складываем в дисковый кэш (``metadata.configure_cache``), чтобы
        рестарты были дешёвыми. Возвращает число обработанных файлов.
        """
        done = 0
        for key in self.library_files():
            hit = self.resolve_track(key)
            if hit is None:
                continue
            metadata.resolve_file(hit[0])
            done += 1
            if delay:
                time.sleep(delay)
        metadata.save_cache()
        return done

    # --- library playlist (read-only, НЕ трогает очередь/состояние) -------
    def playlist_item(self, track: dict) -> dict:
        """Пункт плейлиста: исходные ключи трека + ``url`` + ``cover_url``."""
        item = dict(track)
        source = str(track.get("source") or "")
        file = str(track.get("file") or "")
        item["url"] = f"/api/browser/track/{source}/{quote(file)}"
        item["cover_url"] = None
        root = self.root_for(source)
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

    def load_playlist(self, sid: str) -> dict:
        """Плейлист сессии ``sid``; при любой ошибке — пустой ответ (без краха)."""
        version, tracks = playlists.load(self.cfg.paths.data, self.bcfg.playlist_path, sid)
        items = [self.playlist_item(t) for t in tracks]
        return {"version": version, "count": len(items), "items": items}

    # --- сервер/сессии ----------------------------------------------------
    def server(self, sid: str = "public"):
        scfg = session_server_cfg(self.server_cfg, self.bcfg, sid)
        if self.server_factory is not None:
            return self.server_factory(scfg)
        from .config import server_holder
        return MusicServer(server_holder(scfg))

    def sid(self, touch: bool = True) -> str:
        """Идентификатор устройства из заголовка ``X-Client-Id``.

        Санитизируем (``[A-Za-z0-9_-]``, ≤64); пусто/невалидно -> ``"public"``
        (легаси-канал). Файл сессии создаём/трогаем только когда это осмысленно:
        мутирующий запрос (``touch=True``), включённый токен-гейт (запрос
        аутентифицирован) или легаси-``public`` (его поведение не меняем).
        Read-only запросы чужого sid больше не плодят пустые JSON в
        ``data/browser_sessions/``.
        """
        sid = state.safe_sid(request.headers.get("X-Client-Id", ""))
        if touch or sid == "public" or self.admin_token:
            state.touch(self.cfg, sid)
        return sid

    def sid_ro(self) -> str:
        """Санитизированный ``sid`` без отметки активности (для read-only роутов)."""
        return state.safe_sid(request.headers.get("X-Client-Id", ""))

    def fallback_view(self, name):
        st = stations_mod.by_id(name) if name else None
        if st is None:
            return None
        return {"id": st.id, "name": st.name, "url": st.url}

    # --- guards разрушающих роутов ---------------------------------------
    def origin_ok(self) -> bool:
        """Origin/Referer (если прислан) должен указывать на наш хост.

        Разрешаем ``Host`` запроса (с портом) и настроенный ``browser.host``
        (если это не wildcard). Браузерные same-origin POST присылают Origin;
        не-браузерные клиенты могут его не слать — тогда решает токен-гейт.
        """
        hosts: set[str] = set()

        def _add_host(host: str) -> None:
            """Добавить хост и его вариант с портом приложения."""
            host = str(host or "").strip().lower()
            if not host:
                return
            hosts.add(host)
            if ":" not in host:
                try:
                    hosts.add(f"{host}:{int(getattr(self.bcfg, 'port', 8082))}")
                except (TypeError, ValueError):
                    pass

        _add_host(request.host)
        bhost = str(getattr(self.bcfg, "host", "") or "").strip()
        if bhost and bhost not in ("0.0.0.0", "::", "*"):
            _add_host(bhost)
        for header in ("Origin", "Referer"):
            value = request.headers.get(header)
            if value:
                return urlsplit(value).netloc.lower() in hosts
        return True

    def json_body(self) -> dict | None:
        """Тело только ``application/json`` (form-фолбэка у разрушающих нет)."""
        if not request.is_json:
            return None
        data = request.get_json(silent=True)
        return data if isinstance(data, dict) else None
