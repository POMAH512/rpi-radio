"""Локальный обработчик запросов на плейлист библиотеки (8082).

На вход — текстовый запрос пользователя; на выход — плейлист, собранный
алгоритмом из доступных файлов РПи (``library/``) и SSD (``archive``).

Сейчас реализована заглушка ``"stub"``: подтверждает приём запроса
(``message="Запрос принят"``) и отдаёт ``count`` случайных треков с РПи.
Будущие генераторы («под настроение» и т.п.) подключаются через
:func:`get_handler` / конфиг ``browser.playlist_handler`` — интерфейс
:func:`handle` при этом не меняется.
"""

from __future__ import annotations

import json
import os
import random
import urllib.error
import urllib.request

from . import library_util

#: Имя реализации-заглушки (по умолчанию).
STUB = "stub"

#: Обработчик, который зовёт движок reco-api (CLAP/BPM-подбор из
#: проанализированной библиотеки ``music_things`` на SSD).
RECO = "reco"

#: Базовый URL движка reco-api (порт 8090 на самом Pi).
RECO_API_URL = os.environ.get("RECO_API_URL", "http://127.0.0.1:8090").rstrip("/")
#: Необязательный токен: если движок его требует — передаём заголовком.
RECO_API_TOKEN = os.environ.get("RECO_API_TOKEN", "").strip()
#: Сколько секунд ждать ответ движка (первый запрос греет CLAP).
RECO_TIMEOUT = float(os.environ.get("RECO_TIMEOUT", "180"))


def _stub(query: str, library: str, archive: str, count: int, sid: str, rng) -> dict:
    """Заглушка: N случайных треков с РПи (детерминированно по ``sid``+``query``)."""
    names = library_util.audio_files_in(library)
    n = max(0, int(count))
    if not names or n == 0:
        picked: list[str] = []
    else:
        r = rng if rng is not None else random.Random(f"{sid}:{query}")
        picked = r.sample(names, min(n, len(names)))
    tracks = [library_util.make_entry("internal", library, name) for name in picked]
    return {"accepted": True, "message": "Запрос принят", "tracks": tracks}


def _reco_entry(archive: str, item: dict) -> dict:
    """Пункт плейлиста 8082 из элемента ответа reco-api (source='disk')."""
    rel = str(item.get("file") or "").replace("\\", "/")
    base = library_util.basename_no_ext(rel)
    artist = str(item.get("artist") or "").strip()
    title = str(item.get("title") or "").strip() or base
    return {
        "id": f"disk:{rel}",
        "source": "disk",
        "file": rel,
        "title": title,
        "artist": artist or (base.split(" - ", 1)[0] if " - " in base else ""),
        "cover": os.path.isfile(library_util.cover_path_for(os.path.join(archive, rel))),
        "duration": item.get("duration_s"),
    }


def _reco(query: str, library: str, archive: str, count: int, sid: str, rng) -> dict:
    """Плейлист из движка reco-api (CLAP, при желании BPM).

    При любой ошибке движка деградируем к заглушке, чтобы канал не ломался.
    """
    n = max(1, int(count or 10))
    payload = json.dumps({"query": query, "top": n}).encode("utf-8")
    req = urllib.request.Request(
        f"{RECO_API_URL}/playlist",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    if RECO_API_TOKEN:
        req.add_header("Authorization", f"Bearer {RECO_API_TOKEN}")
    try:
        with urllib.request.urlopen(req, timeout=RECO_TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        tracks = [
            _reco_entry(archive, it)
            for it in (data.get("items") or [])
            if it.get("file")
        ]
        if not tracks:
            return _stub(query, library, archive, count, sid, rng)
        return {"accepted": True, "message": "Подборка готова", "tracks": tracks}
    except (urllib.error.URLError, OSError, ValueError):
        return _stub(query, library, archive, count, sid, rng)


_HANDLERS = {STUB: _stub, RECO: _reco}


def get_handler(name: str | None):
    """Вернуть реализацию обработчика по имени (неизвестное → заглушка)."""
    return _HANDLERS.get(str(name or "").strip().lower(), _stub)


def handle(
    query: str,
    *,
    library: str,
    archive: str,
    count: int = 5,
    sid: str = "public",
    handler: str = STUB,
    rng=None,
) -> dict:
    """Сгенерировать плейлист под запрос ``query``.

    Возвращает ``{"accepted": bool, "message": str, "tracks": list[dict]}``.
    ``rng`` — необязательный ``random.Random`` (для тестов/детерминизма).
    """
    return get_handler(handler)(query, library, archive, count, sid, rng)
