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
import re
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
#: Необязательный токен: если движок его требует — передаём заголовком.
RECO_API_TOKEN = os.environ.get("RECO_API_TOKEN", "").strip()
#: Сколько секунд ждать ответ движка (первый запрос греет CLAP).
RECO_TIMEOUT = float(os.environ.get("RECO_TIMEOUT", "180"))


#: Числительные словами (RU+EN) для распознавания размера запроса.
_NUM_WORDS = {
    "ноль": 0.0,
    "один": 1.0, "одна": 1.0, "одну": 1.0, "одного": 1.0,
    "два": 2.0, "две": 2.0, "двух": 2.0,
    "три": 3.0, "четыре": 4.0, "пять": 5.0, "шесть": 6.0,
    "семь": 7.0, "восемь": 8.0, "девять": 9.0, "десять": 10.0,
    "одиннадцать": 11.0, "двенадцать": 12.0, "тринадцать": 13.0,
    "четырнадцать": 14.0, "пятнадцать": 15.0, "шестнадцать": 16.0,
    "семнадцать": 17.0, "восемнадцать": 18.0, "девятнадцать": 19.0,
    "двадцать": 20.0, "тридцать": 30.0, "сорок": 40.0,
    "пятьдесят": 50.0, "шестьдесят": 60.0, "семьдесят": 70.0,
    "восемьдесят": 80.0, "девяносто": 90.0, "сто": 100.0,
    "полтора": 1.5, "полторы": 1.5,
    "zero": 0.0, "one": 1.0, "two": 2.0, "three": 3.0, "four": 4.0,
    "five": 5.0, "six": 6.0, "seven": 7.0, "eight": 8.0, "nine": 9.0,
    "ten": 10.0, "eleven": 11.0, "twelve": 12.0, "thirteen": 13.0,
    "fourteen": 14.0, "fifteen": 15.0, "sixteen": 16.0,
    "seventeen": 17.0, "eighteen": 18.0, "nineteen": 19.0,
    "twenty": 20.0, "thirty": 30.0, "forty": 40.0, "fifty": 50.0,
    "sixty": 60.0, "seventy": 70.0, "eighty": 80.0, "ninety": 90.0,
    "hundred": 100.0, "couple": 2.0,
}

#: Одно слово-числительное с границами (не матчится внутри других слов).
_WORD = (
    r"(?<!\w)(?:"
    + "|".join(re.escape(w) for w in sorted(_NUM_WORDS, key=len, reverse=True))
    + r")(?!\w)"
)
#: Числовая группа: цифры или одно/несколько числительных слов (составные: «двадцать пять»).
_NUM = rf"(?:\d+(?:[.,]\d+)?|{_WORD}(?:\s+{_WORD})*)"
#: Предлог непосредственно перед числом («на два часа») — поглощается в матч.
_PREP = r"(?:(?:на|for|of)\s+)?"
#: «half (an)» и «a/an» — единица только перед часовой/минутной единицей.
_HALF = r"(?<!\w)half(?:\s+an)?(?!\w)"
_AN = r"(?<!\w)an?(?!\w)"

#: Размер запроса в тексте: часы / минуты / число треков (RU+EN, цифры и слова).
_HOURS_RE = re.compile(
    rf"(?<!\w){_PREP}(?:(?P<num>{_NUM}|{_HALF}|{_AN})\s+)?"
    r"(?:ч\.?|час(?:ов|а)?|h(?:ours?|rs?)?)(?!\w)",
    re.IGNORECASE,
)
_MINUTES_RE = re.compile(
    rf"(?<!\w){_PREP}(?:"
    rf"(?P<num>{_NUM}|{_AN})\s+(?:мин(?:ут\w*)?|min(?:ute)?s?|m)(?!\w)"
    r"|(?P<halfhour>полчаса)(?!\w))",
    re.IGNORECASE,
)
_COUNT_RE = re.compile(
    rf"(?<!\w){_PREP}(?P<num>{_NUM})"
    r"(?:\s+(?!\d)\w+){0,3}\s+"
    r"(?:трек\w*|пес(?:ен|н)\w*|штук\w*|tracks?|songs?|items?)(?!\w)",
    re.IGNORECASE,
)
#: «Висячий» предлог, оставшийся после вырезания фразы размера.
_LEAD_RE = re.compile(r"^(?:на|for|of)\b\s*", re.IGNORECASE)


def _num_value(text: str) -> float:
    """Числовое значение цифровой или словесной группы (RU/EN).

    Слова суммируются (составные tens+unit: «двадцать пять» → 25); «half»
    даёт 0.5, «a»/«an» — 1 (в часовой/минутной группе).
    """
    text = (text or "").strip().lower()
    if not text:
        return 0.0
    try:
        return float(text.replace(",", "."))
    except ValueError:
        pass
    tokens = text.split()
    if "half" in tokens:
        return 0.5
    total = 0.0
    for tok in tokens:
        total += 1.0 if tok in ("a", "an") else _NUM_WORDS.get(tok, 0.0)
    return total


def _strip_size(query: str, match: re.Match, original: str) -> str:
    """Вырезать найденную фразу размера, схлопнуть пробелы, убрать висячий предлог.

    Возвращает исходный запрос только если реально ничего не вырезано (пустой
    матч). Если фраза размера покрывала весь запрос — отдаём пустую строку, а не
    исходник (иначе «5 треков» вернулось бы целиком и размер вернулся бы в запрос).
    """
    if match.start() == match.end():
        return original
    cleaned = query[: match.start()] + " " + query[match.end() :]
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    cleaned = _LEAD_RE.sub("", cleaned).strip()
    return cleaned


def parse_size(query: str, default_count: int) -> tuple[int, float, str]:
    """Разобрать запрошенный размер плейлиста из текста запроса.

    Возвращает ``(top, minutes, cleaned_query)``:

    * длительность (часы/минуты) → ``top=0``, ``minutes`` задаёт общий лимит;
    * число треков → ``top=N``, ``minutes=0``;
    * ничего не найдено → ``top=default_count``, ``minutes=0``, запрос без изменений.

    Число распознаётся и цифрами, и словами (RU+EN), включая составные
    («двадцать пять» → 25). ``cleaned_query`` — запрос с вырезанной фразой
    размера вместе с предлогом; если ничего не осталось — исходный запрос.
    """
    original = query or ""
    m = _HOURS_RE.search(original)
    if m:
        hours = _num_value(m.group("num") or "1")
        return (0, max(0.0, hours * 60.0), _strip_size(original, m, original))
    m = _MINUTES_RE.search(original)
    if m:
        minutes = 30.0 if m.group("halfhour") else _num_value(m.group("num"))
        return (0, max(0.0, minutes), _strip_size(original, m, original))
    m = _COUNT_RE.search(original)
    if m:
        top = int(_num_value(m.group("num")))
        return (max(0, top), 0.0, _strip_size(original, m, original))
    return (max(0, int(default_count)), 0.0, original)


def _stub(
    query: str, library: str, archive: str, count: int, sid: str, rng,
    max_count: int | None = None,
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
    max_count: int | None = None,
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
) -> dict:
    """Сгенерировать плейлист под запрос ``query``.

    Возвращает ``{"accepted": bool, "message": str, "tracks": list[dict]}``.
    ``rng`` — необязательный ``random.Random`` (для тестов/детерминизма).
    ``max_count`` — необязательный верхний предел для числа треков, заданного
    текстом запроса (``None`` — поведение как раньше).
    """
    return get_handler(handler)(
        query, library, archive, count, sid, rng, max_count=max_count
    )
