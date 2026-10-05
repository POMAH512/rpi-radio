"""Праздники и дни рождения для озвучки.

Источники данных:
- ``cfg.paths.holiday_file``  — праздники (``DD:MM`` и плавающие ``M:W:D``);
- ``cfg.paths.birthday_file`` — дни рождения (``ФИО<TAB>DD.MM.YYYY``).

Православная Пасха считается по Юлианскому алгоритму (Меёс) и переводится
в Григорианский календарь; от неё зависят Вербное воскресенье, Вознесение,
Троица и День Святого Духа.
"""

from __future__ import annotations

import calendar
import re
from datetime import date, datetime, timedelta

from ..config import Config

__all__ = [
    "get_holiday_text",
    "orthodox_easter",
    "orthodox_movable_holidays",
    "age_suffix",
]

_DATE_RE = re.compile(r"^(\d{1,2})\.(\d{1,2})\.(\d{4})$")


def _clean_lines(path: str) -> list[str]:
    """Прочитать непустые строки файла без комментариев (``#``)."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = fh.readlines()
    except (FileNotFoundError, OSError):
        return []
    lines: list[str] = []
    for line in raw:
        line = line.split("#", 1)[0].strip()
        if line:
            lines.append(line)
    return lines


def _parse_holidays(
    path: str,
) -> tuple[dict[tuple[int, int], list[str]], list[tuple[int, int, int, str]]]:
    """Разобрать файл праздников.

    Возвращает ``(fixed, floating)``, где ``fixed`` — ``(месяц, день) -> [названия]``,
    ``floating`` — список ``(месяц, неделя, день_недели, название)``.
    """
    fixed: dict[tuple[int, int], list[str]] = {}
    floating: list[tuple[int, int, int, str]] = []
    for line in _clean_lines(path):
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        date_part, name = parts[0], parts[1].strip()
        if not name:
            continue
        if date_part.count(":") == 2:
            try:
                month, week, weekday = (int(x) for x in date_part.split(":"))
            except ValueError:
                continue
            floating.append((month, week, weekday, name))
        elif date_part.count(":") == 1:
            try:
                day, month = (int(x) for x in date_part.split(":"))
            except ValueError:
                continue
            fixed.setdefault((month, day), []).append(name)
    return fixed, floating


def _parse_birthdays(path: str) -> list[tuple[str, date]]:
    """Разобрать файл дней рождения: имя — всё до последнего токена-даты."""
    result: list[tuple[str, date]] = []
    for line in _clean_lines(path):
        parts = line.split()
        if len(parts) < 2:
            continue
        match = _DATE_RE.match(parts[-1])
        if not match:
            continue
        name = " ".join(parts[:-1]).strip()
        if not name:
            continue
        try:
            bday = date(int(match.group(3)), int(match.group(2)), int(match.group(1)))
        except ValueError:
            continue
        result.append((name, bday))
    return result


def _floating_date(year: int, month: int, week: int, weekday: int) -> date | None:
    """Дата плавающего праздника.

    ``week == 0`` — последняя неделя месяца; ``1..5`` — N-я неделя;
    ``weekday``: 0=Пн .. 6=Вс.
    """
    try:
        last_day = calendar.monthrange(year, month)[1]
    except calendar.IllegalMonthError:
        return None
    if week == 0:
        last_date = date(year, month, last_day)
        diff = (last_date.weekday() - weekday) % 7
        return last_date - timedelta(days=diff)
    if week < 1:
        return None
    first = date(year, month, 1)
    add = (weekday - first.weekday()) % 7
    return first + timedelta(days=add, weeks=week - 1)


def orthodox_easter(year: int) -> date:
    """Дата православной Пасхи в Григорианском календаре.

    Используется Юлианский алгоритм (Меёс); результат переводится прибавлением
    разницы между Юлианским и Григорианским календарями (13 дней для 1900–2099).
    """
    a = year % 4
    b = year % 7
    c = year % 19
    d = (19 * c + 15) % 30
    e = (2 * a + 4 * b - d + 34) % 7
    month = (d + e + 114) // 31
    day = ((d + e + 114) % 31) + 1
    julian = date(year, month, day)
    offset = year // 100 - year // 400 - 2
    return julian + timedelta(days=offset)


def orthodox_movable_holidays(year: int) -> dict[str, date]:
    """Православные праздники, зависящие от Пасхи (по названию → дате)."""
    easter = orthodox_easter(year)
    return {
        "Пасха (православный)": easter,
        "Вербное воскресенье (православный)": easter - timedelta(days=7),
        "Вознесение Господне (православный)": easter + timedelta(days=39),
        "День Святой Троицы (православный)": easter + timedelta(days=49),
        "День Святого Духа (православный)": easter + timedelta(days=50),
    }


def age_suffix(age: int) -> str:
    """Склонение слова «год» для возраста: 1→год, 2–4→года, иначе→лет."""
    if 11 <= age % 100 <= 19:
        return "лет"
    last = age % 10
    if last == 1:
        return "год"
    if 2 <= last <= 4:
        return "года"
    return "лет"


def _holiday_names(cfg: Config, target: date) -> list[str]:
    """Все названия праздников на указанную дату (фикс + плавающие + Пасха)."""
    names: list[str] = []
    fixed, floating = _parse_holidays(cfg.paths.holiday_file)
    names.extend(fixed.get((target.month, target.day), []))
    for month, week, weekday, name in floating:
        if month != target.month:
            continue
        if _floating_date(target.year, month, week, weekday) == target:
            names.append(name)
    for name, hdate in orthodox_movable_holidays(target.year).items():
        if hdate == target:
            names.append(name)
    return names


def _birthday_entries(cfg: Config, target: date) -> list[str]:
    """Строки вида ``N лет отмечает Имя`` для целевой даты."""
    entries: list[str] = []
    for name, bday in _parse_birthdays(cfg.paths.birthday_file):
        if (bday.month, bday.day) == (target.month, target.day):
            age = target.year - bday.year
            entries.append(f"{age} {age_suffix(age)} отмечает {name}")
    return entries


def _join(entries: list[str]) -> str:
    """Собрать перечисление: ``A, B и C``."""
    if not entries:
        return ""
    if len(entries) == 1:
        return entries[0]
    return ", ".join(entries[:-1]) + " и " + entries[-1]


def get_holiday_text(cfg: Config, now: datetime | None = None) -> str:
    """Фраза о праздниках и днях рождения на сегодня/завтра.

    Если ``now.hour < 12`` — «Сегодня», иначе — «Завтра».
    """
    now = now or datetime.now()
    if now.hour < 12:
        target = now.date()
        prefix = "Сегодня"
    else:
        target = (now + timedelta(days=1)).date()
        prefix = "Завтра"

    holidays = _join(_holiday_names(cfg, target))
    birthdays = _join(_birthday_entries(cfg, target))

    if holidays and birthdays:
        return f"{prefix} праздник: {holidays}. Также {birthdays}."
    if holidays:
        return f"{prefix} праздник: {holidays}."
    if birthdays:
        return f"{prefix} {birthdays}."
    return f"{prefix} праздников и дней рождения нет."