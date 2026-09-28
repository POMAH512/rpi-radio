"""Сопоставление названий треков с текстом заказа.

Нормализация :func:`normalize_title` намеренно совпадает с патчем внешнего
``pi.py`` (дедуп заказов): важно, чтобы «наши» и «серверные» сравнения давали
одинаковый ключ. Формула: ``lower()`` → выбросить длительности ``(3:45)``/
``[3:45]`` → ``[^\\w\\s]+`` в пробел (``re.UNICODE``) → схлопнуть пробелы → strip.
"""

from __future__ import annotations

import os
import re

#: Длительности в круглых/квадратных скобках, напр. ``Song (3:45)``.
_RE_DURATION_ROUND = re.compile(r"\(\d+:\d+\)")
_RE_DURATION_SQUARE = re.compile(r"\[\d+:\d+\]")
#: Вся пунктуация/символы (кроме букв, цифр и пробелов) → пробел.
_RE_NON_WORD = re.compile(r"[^\w\s]+", re.UNICODE)
_RE_SPACES = re.compile(r"\s+")

#: Расширения, которые участвуют в сопоставлении.
_OGG_EXT = ".ogg"

#: Аудио-расширения, которые срезаем при показе названия.
_AUDIO_EXTS = (".ogg", ".mp3", ".flac", ".m4a", ".aac", ".opus", ".wav")

#: «Шумовые» основы слов из YouTube-заголовков — сравниваем по началу слова,
#: чтобы ловить словоформы («клип», «клипа», «премьера», «качестве»).
_NOISE_STEMS = (
    "клип", "премьер", "качеств", "высок", "официальн", "ремастер", "видео",
    "музык", "аудио", "новинк",
    "premiere", "quality", "official", "remaster", "video", "music", "audio",
    "lyric", "skit", "feat", "clip", "mood",
)
#: Точечные «шумовые» токены.
_NOISE_EXACT = frozenset({"hd", "hq", "4k", "ft", "re", "rec"})
#: Разделители «хвостов»: всё после них — кредиты/канал, не название.
_TAIL_SEPS = ("•", "@")
_RE_PIPE = re.compile(r"[|｜]")
_RE_BRACKET = re.compile(r"[\(\[\{]([^\(\)\[\]\{\}]*)[\)\]\}]")
_RE_YEAR = re.compile(r"(?:19|20)\d{2}")
_RE_TOKENS = re.compile(r"[\s,;:/\-\u2013\u2014|•]+")
_RE_SPACED_DASH = re.compile(r"\s+[\-\u2013\u2014]+\s+")
_RE_EDGE_JUNK = " —-–—•|@,.;:"


def _is_noise_token(token: str) -> bool:
    """Служебное ли слово (премьера, клипа, официальный, качество, год)."""
    clean = token.strip(".,!?()[]{}«»\"'").lower()
    if not clean:
        return True
    if _RE_YEAR.fullmatch(clean) or clean in _NOISE_EXACT:
        return True
    return any(clean.startswith(stem) for stem in _NOISE_STEMS)


def _is_noise_group(text: str) -> bool:
    """Целиком ли кусок текста «шумом» (ключевые слова, годы, пунктуация)."""
    tokens = [t for t in _RE_TOKENS.split(text) if t]
    if not tokens:
        return True
    return all(_is_noise_token(tok) for tok in tokens)


def clean_display(name: str) -> str:
    """Причесать название для показа (файлы и теги НЕ меняем).

    Убирает из YouTube-заголовков «шум»: хвосты после ``•``/``@`` (skit., feat.,
    ``@канал``), сегменты между ``|`` и разделённые тире куски, а также скобки —
    если они состоят только из служебных слов (премьера, official video, высокое
    качество, HD, музыка) и годов. Осмысленные скобки (``(OST «Метро»)``,
    ``(Медлячок)``) сохраняются. Тире приводится к ``—``. Пустая строка → ``""``.
    """
    text = (name or "").strip()
    if not text:
        return ""
    stem, ext = os.path.splitext(text)
    if ext.lower() in _AUDIO_EXTS:
        text = stem

    for sep in _TAIL_SEPS:
        if sep in text:
            text = text.split(sep, 1)[0]

    segments = [seg for seg in _RE_PIPE.split(text)]
    meaningful = [seg for seg in segments if seg.strip() and not _is_noise_group(seg)]
    if meaningful:
        text = " ".join(meaningful)

    text = _RE_BRACKET.sub(
        lambda m: "" if _is_noise_group(m.group(1)) else m.group(0), text
    )

    # «Тире-сегменты»: выбрасываем те, что целиком из служебных слов.
    dash_parts = [p for p in _RE_SPACED_DASH.split(text) if p.strip()]
    kept = [p for p in dash_parts if not _is_noise_group(p)]
    if kept:
        text = " — ".join(kept)

    text = _RE_SPACED_DASH.sub(" — ", text)
    text = _RE_SPACES.sub(" ", text).strip(_RE_EDGE_JUNK)
    return _RE_SPACES.sub(" ", text).strip()


def normalize_title(title: str) -> str:
    """Нормализовать название для сравнения.

    Приводит регистр к нижнему, удаляет длительности вида ``(3:45)`` и
    ``[3:45]``, заменяет пунктуацию на пробелы и схлопывает повторные пробелы.
    Пустая строка/``None`` дают ``""``.
    """
    text = (title or "").lower()
    text = _RE_DURATION_ROUND.sub(" ", text)
    text = _RE_DURATION_SQUARE.sub(" ", text)
    text = _RE_NON_WORD.sub(" ", text)
    return _RE_SPACES.sub(" ", text).strip()


def match_library(query: str, names: list[str]) -> list[str]:
    """Подобрать имена файлов библиотеки, подходящие под текст запроса.

    Учитываются только имена с расширением ``.ogg`` (регистронезависимо);
    расширение отрезается, а остаток нормализуется. Приоритет совпадений:
    точное равенство нормализованных названий, затем вхождение запроса как
    подстроки, затем наличие всех токенов запроса. Результат дедуплицирован
    с сохранением порядка (exact → substring → tokens). Пустой запрос → ``[]``.

    :param query: текст заказа (может содержать пунктуацию/длительности).
    :param names: имена файлов (как в библиотеке, с расширением).
    :returns: подходящие исходные имена в порядке приоритета.
    """
    q = normalize_title(query)
    if not q:
        return []

    q_tokens = q.split()
    candidates: list[tuple[str, str]] = []  # (норм. название, исходное имя)
    for name in names:
        if not str(name).lower().endswith(_OGG_EXT):
            continue
        stem = os.path.splitext(name)[0]
        norm = normalize_title(stem)
        if norm:
            candidates.append((norm, name))

    exact: list[str] = []
    substring: list[str] = []
    tokens: list[str] = []
    for norm, name in candidates:
        if norm == q:
            exact.append(name)
        elif q in norm:
            substring.append(name)
        elif q_tokens and all(tok in norm for tok in q_tokens):
            tokens.append(name)

    result: list[str] = []
    seen: set[str] = set()
    for group in (exact, substring, tokens):
        for name in group:
            if name not in seen:
                seen.add(name)
                result.append(name)
    return result
