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
