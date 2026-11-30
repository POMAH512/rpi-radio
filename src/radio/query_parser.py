"""Разбор свободного запроса пользователя в структуру (фронтенд запроса).

Модуль разбирает фразу на радио (RU/EN) в :class:`Intent`:

* сколько песен ``count`` / длительность ``minutes``;
* очищенный смысловой ``query`` (без слов про количество/длительность,
  но с сохранением жанра, настроения, эпохи и исполнителя);
* фильтры: ``year_lo/hi``, ``bpm_lo/hi/target_bpm``, ``exclude_genre/artist``.

Основной путь — локальная LLM (``llama.cpp llama-server`` на
``127.0.0.1:8091``, JSON-схема → детерминированный вывод). Если LLM недоступна,
вернула мусор или отключена (``QUERY_PARSER=rules``) — используется
rule-based fallback. Смысловой ``query`` остаётся на исходном языке: перевод
RU→EN делает движок подбора (MarianMT), а не мы.

Модуль ничего, кроме разбора запроса, не трогает.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field

#: Адрес локального LLM-сервера (llama.cpp ``llama-server``).
QUERY_LLM_URL = os.environ.get("QUERY_LLM_URL", "http://127.0.0.1:8091").rstrip("/")
#: Необязательный токен (если сервер попросит) — передаётся заголовком.
QUERY_LLM_TOKEN = os.environ.get("QUERY_LLM_TOKEN", "").strip()
#: Сколько секунд ждать ответ LLM (короткий таймаут; иначе — rules-fallback).
QUERY_LLM_TIMEOUT = float(os.environ.get("QUERY_LLM_TIMEOUT", "5.0"))

RULES = "rules"
LLM = "llm"


@dataclass
class Intent:
    """Структурированный разбор запроса пользователя."""

    count: int | None = None
    minutes: int | None = None
    query: str = ""
    year_lo: int | None = None
    year_hi: int | None = None
    bpm_lo: int | None = None
    bpm_hi: int | None = None
    target_bpm: int | None = None
    tol: int | None = None
    half_time: bool = False
    exclude_genre: str | None = None
    exclude_artist: str | None = None
    #: Включаемый жанр (Discogs400 top-level, напр. ``"Jazz"``). None — не
    #: жанровый запрос; тогда reco ищет только по настроению (как раньше).
    genre: str | None = None
    source: str = RULES
    raw: str = field(default="", repr=False)

    def to_dict(self) -> dict:
        """Плоский dict (для отладки/логов/тестов)."""
        return asdict(self)


# ---------------------------------------------------------------------------
# Правила (rule-based fallback) — самодостаточно, без импорта playlist_handler
# ---------------------------------------------------------------------------

_NUM_WORDS = {
    "ноль": 0, "один": 1, "одна": 1, "одну": 1, "одного": 1, "два": 2, "две": 2,
    "двух": 2, "три": 3, "четыре": 4, "пять": 5, "шесть": 6, "семь": 7,
    "восемь": 8, "девять": 9, "десять": 10, "одиннадцать": 11, "двенадцать": 12,
    "тринадцать": 13, "четырнадцать": 14, "пятнадцать": 15, "шестнадцать": 16,
    "семнадцать": 17, "восемнадцать": 18, "девятнадцать": 19, "двадцать": 20,
    "тридцать": 30, "сорок": 40, "пятьдесят": 50, "шестьдесят": 60,
    "семьдесят": 70, "восемьдесят": 80, "девяносто": 90, "сто": 100,
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12,
    "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
    "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20,
    "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70,
    "eighty": 80, "ninety": 90, "hundred": 100,
}

_WORD = (
    r"(?<!\w)(?:"
    + "|".join(re.escape(w) for w in sorted(_NUM_WORDS, key=len, reverse=True))
    + r")(?!\w)"
)
_NUM = rf"(?:\d+(?:[.,]\d+)?|{_WORD}(?:\s+{_WORD})*)"
_PREP = r"(?:(?:на|for|of)\s+)?"
_HALF = r"(?<!\w)half(?:\s+an)?(?!\w)"
_AN = r"(?<!\w)an?(?!\w)"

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
#: Число ПЕРЕД счётным словом (сохраняем слова между ними — «50 энергичных песен»).
_COUNT_FWD_RE = re.compile(
    rf"(?<!\w){_PREP}(?P<num>{_NUM})(?P<mid>(?:\s+(?!\d)[\w\-]+){{0,3}}?)\s+"
    r"(?P<noun>трек\w*|пес\w*|штук\w*|tracks?|songs?|items?)(?!\w)",
    re.IGNORECASE,
)
#: Счётное слово ПЕРЕД числом — «энергичных песен 50».
_COUNT_REV_RE = re.compile(
    r"(?<!\w)(?P<noun>трек\w*|пес\w*|штук\w*|tracks?|songs?|items?)"
    rf"(?P<mid>(?:\s+(?!\d)[\w\-]+){{0,3}}?)\s+(?P<num>{_NUM})(?!\w)",
    re.IGNORECASE,
)

_ERA_RANGE_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})\s*[-–—]\s*((?:19|20)\d{2})(?!\d)")
_ERA_DECADE_RE = re.compile(
    r"(?<!\w)((?:19|20)\d0|\d0)\s*[-–—]?\s*(?:х|е|ых|ые|s|х-е)(?!\w)", re.IGNORECASE
)
_ERA_YEAR_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")
_BPM_RE = re.compile(r"(?<!\w)(?P<n>\d{2,3})\s*(?:bpm|бпм|уд/мин)(?!\w)", re.IGNORECASE)
_TEMPO_RE = re.compile(r"(?:темп|tempo|под)\D{0,6}(?P<n>\d{2,3})(?!\w)", re.IGNORECASE)
_EXCLUDE_RE = re.compile(
    r"(?<!\w)(?:без|кроме|не|without|except)\s+"
    r"(?P<what>[A-Za-zА-Яа-я0-9][\w\-']*(?:\s+[A-Za-zА-Яа-я0-9][\w\-']*){0,2})",
    re.IGNORECASE,
)

#: Стем-слова десятилетий (RU) → базовый год.
_DECADE_WORDS = {
    "пятидесят": 1950, "шестидесят": 1960, "семидесят": 1970,
    "восьмидесят": 1980, "девяност": 1990, "двухтысяч": 2000,
    "нулев": 2000, "двадцат": 2020, "десят": 2010,
}
#: Десятилетия (EN).
_DECADE_EN = {
    "fifties": 1950, "sixties": 1960, "seventies": 1970, "eighties": 1980,
    "nineties": 1990, "2000s": 2000, "2010s": 2010, "2020s": 2020,
}
#: Жанры (для классификации «без X» → genre vs artist).
_GENRES = (
    "рэп", "rap", "хип-хоп", "хипхоп", "hip-hop", "trap", "трэп", "поп", "pop",
    "рок", "rock", "джаз", "jazz", "блюз", "blues", "классик", "classical",
    "электрон", "electronic", "techno", "house", "хаус", "регги", "reggae",
    "кантри", "country", "метал", "metal", "панк", "punk", "диско", "disco",
    "фанк", "funk", "лоу-фай", "лоуфай", "lofi", "lo-fi", "ambient", "эмбиент",
    "драм", "dnb", "drum and bass", "шансон", "инди", "indie", "r&b", "rnb",
)
#: Жанровые токены (RU/EN) -> top-level ``genre_top`` в reco.db (Discogs400).
#: Используется для include-жанра: «джаз на вечер» -> genre="Jazz" (строгий
#: жанровый режим); без этого reco ранжирует только по CLAP-настроению.
_GENRE_TO_DB = {
    "рэп": "Hip Hop", "rap": "Hip Hop", "хип-хоп": "Hip Hop",
    "хипхоп": "Hip Hop", "hip-hop": "Hip Hop", "trap": "Hip Hop",
    "трэп": "Hip Hop",
    "поп": "Pop", "pop": "Pop",
    "рок": "Rock", "rock": "Rock",
    "джаз": "Jazz", "jazz": "Jazz",
    "блюз": "Blues", "blues": "Blues",
    "классик": "Classical", "classical": "Classical",
    "электрон": "Electronic", "electronic": "Electronic",
    "techno": "Electronic", "house": "Electronic", "хаус": "Electronic",
    "регги": "Reggae", "reggae": "Reggae",
    "кантри": "Folk, World, & Country", "country": "Folk, World, & Country",
    "метал": "Rock", "metal": "Rock", "панк": "Rock", "punk": "Rock",
    "диско": "Funk / Soul", "disco": "Funk / Soul",
    "фанк": "Funk / Soul", "funk": "Funk / Soul",
    "лоу-фай": "Electronic", "лоуфай": "Electronic", "lofi": "Electronic",
    "lo-fi": "Electronic",
    "ambient": "Electronic", "эмбиент": "Electronic",
    "драм": "Electronic", "dnb": "Electronic",
    "drum and bass": "Electronic",
    "шансон": "Pop",
    "инди": "Rock", "indie": "Rock",
    "r&b": "Funk / Soul", "rnb": "Funk / Soul",
}

#: «Висячие» глаголы-просьбы в начале запроса (убираем из смыслового текста).
_LEAD_VERB_RE = re.compile(
    r"^(?:дай|поставь|включи|хочу|нужно|надо|сделай|собери|подбери|найди|"
    r"сыграй|запусти|играй|поищи|give|play|put|make|find|build|create|"
    r"i want|i'd like|please|pls)\b[\s,]*",
    re.IGNORECASE,
)


def _num_value(text: str) -> float:
    """Числовое значение цифровой/словесной группы (составные слова суммируются)."""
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
        total += 1.0 if tok in ("a", "an") else float(_NUM_WORDS.get(tok, 0))
    return total


def _clean(text: str) -> str:
    """Схлопнуть пробелы и убрать «висячий» глагол-просьбу в начале."""
    text = re.sub(r"\s+", " ", text or "").strip()
    text = _LEAD_VERB_RE.sub("", text).strip(" ,;-")
    return re.sub(r"\s+", " ", text).strip()


def _remove_spans(text: str, spans: list[tuple[int, int]]) -> str:
    """Удалить из ``text`` заданные диапазоны (по убыванию позиции)."""
    for start, end in sorted(spans, reverse=True):
        text = text[:start] + " " + text[end:]
    return text


def _detect_genre(text: str) -> str | None:
    """Найти включаемый жанр в тексте (RU/EN) -> top-level ``genre_top``.

    Границы — только латиница: русские суффиксы («джазовый») допускаем, но
    «Animal ДжаZ» (латинская Z в конце) не считаем джазом.
    """
    low = (text or "").lower()
    for token, db_genre in _GENRE_TO_DB.items():
        if re.search(rf"(?<![A-Za-z]){re.escape(token)}(?![A-Za-z])", low):
            return db_genre
    return None


def _era(text: str) -> tuple[int | None, int | None]:
    """Определить диапазон лет (явный диапазон > десятилетие > одиночный год)."""
    m = _ERA_RANGE_RE.search(text)
    if m:
        return int(m.group(1)), int(m.group(2))
    m = _ERA_DECADE_RE.search(text)
    if m:
        token = m.group(1)
        base = int(token) if len(token) == 4 else (2000 + int(token) if int(token) <= 20 else 1900 + int(token))
        return base, base + 9
    low = text.lower()
    for stem, base in _DECADE_WORDS.items():
        if stem in low:
            return base, base + 9
    for word, base in _DECADE_EN.items():
        if word in low:
            return base, base + 9
    m = _ERA_YEAR_RE.search(text)
    if m:
        year = int(m.group(1))
        return year, year
    return None, None


def _rules_intent(query: str) -> Intent:
    """Rule-based разбор: количество/длительность + эра/BPM/исключения.

    Ключевое отличие от старого ``parse_size``: при удалении размера сохраняются
    слова-настроения между числом и счётным словом («50 энергичных песен» →
    count=50, query содержит «энергичных»), и ловится число ПОСЛЕ счётного слова.
    """
    original = query or ""
    intent = Intent(source=RULES, raw=original)
    work = original

    minutes: int | None = None
    count: int | None = None

    m = _HOURS_RE.search(original)
    if m:
        hours = _num_value(m.group("num") or "1")
        minutes = int(round(max(0.0, hours * 60.0)))
        work = _remove_spans(original, [(m.start(), m.end())])
    else:
        m = _MINUTES_RE.search(original)
        if m:
            val = 30.0 if m.group("halfhour") else _num_value(m.group("num"))
            minutes = int(round(max(0.0, val)))
            work = _remove_spans(original, [(m.start(), m.end())])
        else:
            m = _COUNT_FWD_RE.search(original)
            if m:
                count = max(0, int(_num_value(m.group("num"))))
                # вырезаем только число и счётное слово, слова между ними — оставляем
                work = _remove_spans(
                    original, [(m.start("num"), m.end("num")), (m.start("noun"), m.end("noun"))]
                )
            else:
                m = _COUNT_REV_RE.search(original)
                if m:
                    count = max(0, int(_num_value(m.group("num"))))
                    work = _remove_spans(
                        original,
                        [(m.start("noun"), m.end("noun")), (m.start("num"), m.end("num"))],
                    )

    intent.count = count or None
    intent.minutes = minutes or None
    intent.query = _clean(work) or _clean(original)

    # эра / темп / исключения разбираем по исходной фразе
    intent.year_lo, intent.year_hi = _era(original)

    m = _BPM_RE.search(original) or _TEMPO_RE.search(original)
    if m:
        intent.target_bpm = int(m.group("n"))

    genre_text = original
    m = _EXCLUDE_RE.search(original)
    if m:
        what = _clean(m.group("what"))
        low = what.lower()
        if any(g in low for g in _GENRES):
            intent.exclude_genre = what
        else:
            intent.exclude_artist = what
        # «без джаза» — это не запрос джаза: исключённый фрагмент не учитываем.
        genre_text = _remove_spans(original, [(m.start(), m.end())])

    intent.genre = _detect_genre(genre_text)

    return intent


# ---------------------------------------------------------------------------
# LLM-путь
# ---------------------------------------------------------------------------

#: JSON-схема вывода (llama.cpp ``json_schema`` → GBNF). 0 = «не задано».
#: Намеренно ТОЛЬКО count/minutes/query: литеральные фильтры (эра/BPM/исключения)
#: берём из правил, чтобы 1.5B не выдумывала диапазоны и не портила подбор.
INTENT_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "count": {"type": "integer"},
        "minutes": {"type": "integer"},
        "query": {"type": "string"},
    },
    "required": ["count", "minutes", "query"],
    "additionalProperties": False,
}

_LLM_SYSTEM = (
    "Ты разбираешь музыкальный запрос для радио. Верни ТОЛЬКО JSON по схеме.\n"
    "count — сколько песен просят (целое; 0 если не задано).\n"
    "minutes — длительность в минутах (целое; 0 если не задано).\n"
    "query — запрос БЕЗ слов про количество/длительность (убери только число и слово "
    "«песен/треков/штук»), но СОХРАНИ жанр, настроение, эпоху и исполнителя. "
    "НЕ переводи: оставь язык пользователя как есть.\n"
    "Не выдумывай. Число песен НЕ является исполнителем."
)


def _llm_prompt(query: str) -> str:
    return f"{_LLM_SYSTEM}\n\nЗапрос: {query}\nJSON:"


def _llm_enabled() -> bool:
    val = os.environ.get("QUERY_PARSER", LLM).strip().lower()
    return val in ("llm", "1", "true", "yes", "on")


def _post_json(url: str, payload: dict, timeout: float) -> dict:
    """POST JSON и вернуть разобранный ответ (тесты мокают ``urlopen``)."""
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}, method="POST"
    )
    if QUERY_LLM_TOKEN:
        req.add_header("Authorization", f"Bearer {QUERY_LLM_TOKEN}")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _as_int(value) -> int | None:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def _as_str(value) -> str | None:
    text = str(value or "").strip()
    return text or None


def _llm_intent(query: str, endpoint: str, timeout: float) -> Intent | None:
    """Спросить LLM; вернуть ``Intent`` или ``None`` (тогда — rules-fallback)."""
    payload = {
        "prompt": _llm_prompt(query),
        "n_predict": 220,
        "temperature": 0.0,
        "top_p": 1.0,
        "cache_prompt": True,
        "stream": False,
        "json_schema": INTENT_JSON_SCHEMA,
    }
    try:
        raw = _post_json(f"{endpoint}/completion", payload, timeout)
    except (urllib.error.URLError, OSError, ValueError):
        return None

    content = raw.get("content")
    if content is None and isinstance(raw.get("choices"), list) and raw["choices"]:
        content = (raw["choices"][0].get("message") or {}).get("content")
    if not isinstance(content, str):
        return None
    try:
        data = json.loads(content)
    except (TypeError, ValueError):
        return None
    # Защита от «чужого» JSON (напр. ответ reco-api): обязателен ключ query.
    if not isinstance(data, dict) or "query" not in data:
        return None

    return Intent(
        count=_as_int(data.get("count")),
        minutes=_as_int(data.get("minutes")),
        query=str(data.get("query") or ""),
        source=LLM,
        raw=query,
    )


#: Литеральный признак длительности (минуты от LLM принимаем только при нём).
_DURATION_EVIDENCE_RE = re.compile(
    r"(?:час|полчас|мин|hour|minute|\bmin\b)", re.IGNORECASE
)
_CYRILLIC_RE = re.compile(r"[А-Яа-яЁё]")


def _query_ok(text: str, raw: str) -> bool:
    """Смысловой запрос от LLM пригоден? (непустой, не переведён на другой шрифт)."""
    text = (text or "").strip()
    if len(text) < 2:
        return False
    if _CYRILLIC_RE.search(raw or "") and not _CYRILLIC_RE.search(text):
        return False  # LLM перевела RU→EN: движку нужен исходный язык
    return True


#: Счётное слово: без него число из LLM («count») доверять нельзя.
_SONG_NOUN_RE = re.compile(r"(?:трек|пес|штук|\bшт\b|tracks?|songs?|items?)", re.IGNORECASE)
#: Токены смыслового текста (для проверки, что LLM ничего не потеряла).
_TOKEN_RE = re.compile(r"[A-Za-zА-Яа-яЁё0-9][\w\-]*")
#: Слова, которые LLM вправе убрать как размер/просьбу/служебные.
_SKIP_TOKENS = {
    "дай", "поставь", "включи", "хочу", "нужно", "надо", "сделай", "собери",
    "подбери", "найди", "сыграй", "запусти", "играй", "поищи", "give", "play",
    "put", "make", "find", "build", "create", "please", "pls", "песен", "песня",
    "песни", "песенку", "трек", "трека", "треков", "треки", "штук", "шт",
    "song", "songs", "track", "tracks", "item", "items", "час", "часа", "часов",
    "минут", "минуты", "минуту", "полчаса", "hour", "hours", "minute", "minutes",
    "min", "на", "для", "for", "of", "the", "и", "a", "an",
}


def _content_tokens(text: str) -> list[str]:
    """Смысловые токены (без размера/просьб/служебных слов)."""
    return [
        tok
        for tok in _TOKEN_RE.findall((text or "").lower())
        if len(tok) >= 3 and tok not in _SKIP_TOKENS
    ]


def _preserves_content(raw: str, candidate: str) -> bool:
    """LLM не выбросила ли смысловые слова (иначе — берём правила)."""
    raw_tokens = _content_tokens(raw)
    if not raw_tokens:
        return True
    cand = _content_tokens(candidate)
    if not cand:
        return False
    for rt in raw_tokens:
        if not any(rt in ct or ct in rt for ct in cand):
            return False
    return True


def _merge(llm: Intent, rules: Intent, raw: str) -> Intent:
    """Собрать итог: литеральные поля — из правил, ``count/minutes/query`` — умно.

    Так 1.5B не может «додумать» эру/BPM/исключения: они берутся только из
    детерминированного rule-based разбора. ``count`` — правила приоритетны (точные),
    иначе значение LLM; ``minutes`` — правила, иначе LLM лишь при явном слове-длительности
    в тексте; ``query`` — правила, если они вообще распознали размер, иначе проверенный
    ответ LLM.
    """
    out = Intent(source=LLM, raw=raw)
    # count: правила точнее; LLM — только если правила молчат, число > 1 и в
    # тексте реально есть счётное слово (иначе 1.5B выдаёт «count=1» на «джаз»).
    out.count = rules.count
    if out.count is None and _SONG_NOUN_RE.search(raw or "") and llm.count and llm.count > 1:
        out.count = llm.count
    if rules.minutes:
        out.minutes = rules.minutes
    elif llm.minutes and _DURATION_EVIDENCE_RE.search(raw or ""):
        out.minutes = llm.minutes
    out.year_lo, out.year_hi = rules.year_lo, rules.year_hi
    out.bpm_lo, out.bpm_hi = rules.bpm_lo, rules.bpm_hi
    out.target_bpm = rules.target_bpm
    out.tol = llm.tol
    out.half_time = llm.half_time
    out.exclude_genre, out.exclude_artist = rules.exclude_genre, rules.exclude_artist
    out.genre = rules.genre
    # query: правила, если они распознали размер; иначе LLM — но лишь если она не
    # выбросила смысловые слова (1.5B склонна терять «спокойный»/«музыка»).
    if rules.count or rules.minutes:
        out.query = rules.query
    elif llm.query and _query_ok(llm.query, raw) and _preserves_content(raw, llm.query):
        out.query = llm.query
    else:
        out.query = rules.query
    return out


def _clamp(value: int | None, low: int, high: int) -> int | None:
    if value is None:
        return None
    return max(low, min(high, value))


def _finalize(intent: Intent, original: str, default_count: int, max_count: int) -> Intent:
    """Здравые границы + непустой смысловой запрос."""
    intent.count = _clamp(intent.count, 1, max(1, int(max_count)))
    intent.minutes = _clamp(intent.minutes, 1, 24 * 60)
    intent.year_lo = _clamp(intent.year_lo, 1900, 2100)
    intent.year_hi = _clamp(intent.year_hi, 1900, 2100)
    if intent.year_lo and intent.year_hi and intent.year_lo > intent.year_hi:
        intent.year_lo, intent.year_hi = intent.year_hi, intent.year_lo
    for attr in ("bpm_lo", "bpm_hi", "target_bpm"):
        setattr(intent, attr, _clamp(getattr(intent, attr), 30, 300))
    intent.tol = _clamp(intent.tol, 1, 80)
    if not (intent.query or "").strip():
        intent.query = _clean(original) or original
    if not intent.raw:
        intent.raw = original
    return intent


def parse_intent(
    query: str,
    *,
    default_count: int = 20,
    max_count: int = 100,
    enabled: bool | None = None,
    endpoint: str | None = None,
    timeout: float | None = None,
) -> Intent:
    """Разобрать запрос в :class:`Intent` (LLM → при неудаче rules).

    ``default_count`` оставлен для совместимости с вызывающим кодом (реально
    используется там же — при пустом размере); ``max_count`` ограничивает
    ``count`` сверху.
    """
    original = query or ""
    rules = _rules_intent(original)
    use_llm = _llm_enabled() if enabled is None else bool(enabled)
    if use_llm:
        got = _llm_intent(
            original,
            endpoint or QUERY_LLM_URL,
            QUERY_LLM_TIMEOUT if timeout is None else timeout,
        )
        if got is not None:
            return _finalize(_merge(got, rules, original), original, default_count, max_count)
    return _finalize(rules, original, default_count, max_count)
