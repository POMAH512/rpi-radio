"""Офлайн-тесты holidays.py (фикс/плавающие праздники, ДР, Пасха)."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

from radio.config import Config
from radio.holidays import age_suffix, get_holiday_text, orthodox_easter


def _write(path: str, text: str) -> None:
    Path(path).write_text(text, encoding="utf-8")


def test_fixed_holiday_today(cfg: Config) -> None:
    _write(cfg.paths.holiday_file, "# комментарий\n12:06 День России\n")
    text = get_holiday_text(cfg, now=datetime(2024, 6, 12, 10, 0))
    assert text == "Сегодня праздник: День России."


def test_fixed_holiday_tomorrow(cfg: Config) -> None:
    _write(cfg.paths.holiday_file, "12:06 День России\n")
    text = get_holiday_text(cfg, now=datetime(2024, 6, 11, 13, 0))
    assert text == "Завтра праздник: День России."


def test_floating_holiday(cfg: Config) -> None:
    # Последнее воскресенье мая 2024 — 26 мая.
    _write(cfg.paths.holiday_file, "5:0:6 День химика\n")
    text = get_holiday_text(cfg, now=datetime(2024, 5, 26, 9, 30))
    assert text == "Сегодня праздник: День химика."


def test_floating_holiday_other_day_not_matched(cfg: Config) -> None:
    _write(cfg.paths.holiday_file, "5:0:6 День химика\n")
    text = get_holiday_text(cfg, now=datetime(2024, 5, 19, 9, 30))
    assert text == "Сегодня праздников и дней рождения нет."


def test_birthday_with_age_and_declension(cfg: Config) -> None:
    # 24 года
    _write(cfg.paths.birthday_file, "Пётр Петрович Петров\t01.01.2000\n")
    text = get_holiday_text(cfg, now=datetime(2024, 1, 1, 10, 0))
    assert text == "Сегодня 24 года отмечает Пётр Петрович Петров."

    # 21 год
    _write(cfg.paths.birthday_file, "Анна\t01.01.2003\n")
    text = get_holiday_text(cfg, now=datetime(2024, 1, 1, 10, 0))
    assert text == "Сегодня 21 год отмечает Анна."

    # 14 лет (11–19)
    _write(cfg.paths.birthday_file, "Илья\t01.01.2010\n")
    text = get_holiday_text(cfg, now=datetime(2024, 1, 1, 10, 0))
    assert text == "Сегодня 14 лет отмечает Илья."


def test_age_suffix_table() -> None:
    assert age_suffix(1) == "год"
    assert age_suffix(2) == "года"
    assert age_suffix(4) == "года"
    assert age_suffix(5) == "лет"
    assert age_suffix(11) == "лет"
    assert age_suffix(14) == "лет"
    assert age_suffix(21) == "год"
    assert age_suffix(22) == "года"
    assert age_suffix(25) == "лет"
    assert age_suffix(111) == "лет"


def test_birthday_multiple_and_holiday(cfg: Config) -> None:
    _write(cfg.paths.holiday_file, "12:06 День России\n")
    _write(
        cfg.paths.birthday_file,
        "Пётр Петров\t12.06.2000\nМария Сидорова\t\t12.06.1999\n",
    )
    text = get_holiday_text(cfg, now=datetime(2024, 6, 12, 10, 0))
    assert text == (
        "Сегодня праздник: День России. "
        "Также 24 года отмечает Пётр Петров и 25 лет отмечает Мария Сидорова."
    )


def test_nothing(cfg: Config) -> None:
    text = get_holiday_text(cfg, now=datetime(2024, 6, 12, 10, 0))
    assert text == "Сегодня праздников и дней рождения нет."


def test_orthodox_easter_reference_dates() -> None:
    assert orthodox_easter(2024) == date(2024, 5, 5)
    assert orthodox_easter(2025) == date(2025, 4, 20)
    assert orthodox_easter(2026) == date(2026, 4, 12)


def test_orthodox_easter_text(cfg: Config) -> None:
    text = get_holiday_text(cfg, now=datetime(2024, 5, 5, 10, 0))
    assert text == "Сегодня праздник: Пасха (православный)."
    assert "Пасха" in text