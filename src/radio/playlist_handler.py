"""Локальный обработчик запросов на плейлист библиотеки (8082).

На вход - текстовый запрос пользователя; на выход - плейлист, собранный
алгоритмом из доступных файлов РПи (``library/``) и SSD (``archive``).

Сейчас реализована заглушка ``"stub"``: подтверждает приём запроса
(``message="Запрос принят"``) и отдаёт ``count`` случайных треков с РПи.
Будущие генераторы («под настроение» и т.п.) подключаются через
:func:`get_handler` / конфиг ``browser.playlist_handler`` - интерфейс
:func:`handle` при этом не меняется.
"""

from __future__ import annotations

import json
import os
import random
import urllib.error
import urllib.request

from . import library_util, query_parser

#: Имя реализации-заглушки (по умолчанию).
STUB = "stub"

#: Обработчик, который зовёт движок reco-api (CLAP/BPM-подбор из
#: проанализированной библиотеки ``music_things`` на SSD).
RECO = "reco"

#: Базовый URL движка reco-api (порт 8090 на самом Pi).
RECO_API_URL = os.environ.get("RECO_API_URL", "http://127.0.0.1:8090").rstrip("/")
#: Необязательный токен: если движок его требует - передаём заголовком.
RECO_API_TOKEN = os.environ.get("RECO_API_TOKEN", "").strip()
#: Сколько секунд ждать ответ движка (первый запрос греет CLAP).
RECO_TIMEOUT = float(os.environ.get("RECO_TIMEOUT", "180"))


def _stub(
    query: str, library: str, archive: str, count: int, sid: str, rng,
    max_count: int | None = None, genre_mode: str = "strict",
) -> dict:
    """Заглушка: N случайных треков с РПи (детерминированно по ``sid``+``query``).

    ``max_count`` принимается для единого интерфейса с ``_reco``, но игнорируется:
    заглушка уже ограничена ``count`` на входе.
    """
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


def _reco(
    query: str, library: str, archive: str, count: int, sid: str, rng,
    max_count: int | None = None, genre_mode: str = "strict",
) -> dict:
    """Плейлист из движка reco-api (CLAP, при желании BPM).

    Результат не подменяется случайными треками: пустой ответ движка и его
    недоступность честно сообщаются вызывающей стороне (``tracks=[]``),
    чтобы вызывающий код сам решил, трогать ли текущий плейлист.

    ``max_count`` ограничивает сверху запрошенное из текста число треков
    (``top``); ``top == 0`` (режим длительности) не трогаем.
    """
    default_count = max(1, int(count or 20))
    # Разбор фразы: LLM-фронтенд (с откатом на правила) -> count/minutes/фильтры.
    intent = query_parser.parse_intent(
        query,
        default_count=default_count,
        max_count=max_count or 10**9,
    )
    clean = intent.query or (query or "")
    if intent.minutes:
        minutes = float(intent.minutes)
        top = intent.count or 0
    else:
        minutes = 0.0
        top = intent.count or default_count
    if max_count and top > max_count:
        top = max_count
    payload_obj: dict = {"query": clean, "top": top, "minutes": minutes}
    if intent.genre:
        # Жанровый запрос: reco ограничивает пул genre_top до ранжирования.
        # strict - только сам жанр; soft - жанр + смежные (funk/soul/blues).
        payload_obj["genre"] = intent.genre
        payload_obj["genre_mode"] = (
            "soft"
            if str(genre_mode or "").strip().lower() == "soft"
            else "strict"
        )
    for key in (
        "year_lo", "year_hi", "bpm_lo", "bpm_hi",
        "target_bpm", "tol", "exclude_genre", "exclude_artist",
    ):
        value = getattr(intent, key, None)
        if value not in (None, "", False):
            payload_obj[key] = value
    payload = json.dumps(payload_obj, ensure_ascii=False).encode("utf-8")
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
            return {"accepted": True, "message": "По запросу ничего не найдено", "tracks": []}
        return {"accepted": True, "message": "Подборка готова", "tracks": tracks}
    except (urllib.error.URLError, OSError, ValueError):
        return {"accepted": False, "message": "Движок подбора недоступен", "tracks": []}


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
    max_count: int | None = None,
    genre_mode: str = "strict",
) -> dict:
    """Сгенерировать плейлист под запрос ``query``.

    Возвращает ``{"accepted": bool, "message": str, "tracks": list[dict]}``.
    ``rng`` - необязательный ``random.Random`` (для тестов/детерминизма).
    ``max_count`` - необязательный верхний предел для числа треков, заданного
    текстом запроса (``None`` - поведение как раньше).
    """
    return get_handler(handler)(
        query, library, archive, count, sid, rng, max_count=max_count,
        genre_mode=genre_mode,
    )
