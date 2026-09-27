"""Офлайн-тесты schedule.py (парсинг, срабатывание, cooldown)."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

from radio.schedule import due_items, parse_schedule

SAMPLE = """\
# расписание
08:00
/home/pi/radio/sounds/08.mp3

08:35
holyday
11:55
weather
"""


def _write(cfg, text: str) -> None:
    Path(cfg.paths.schedule_file).write_text(text, encoding="utf-8")


def test_parse_pairs_and_kinds(cfg) -> None:
    _write(cfg, SAMPLE)
    items = parse_schedule(cfg.paths.schedule_file)
    assert len(items) == 3
    assert [i.kind for i in items] == ["file", "holyday", "weather"]
    assert items[0].time.hour == 8 and items[0].time.minute == 0
    assert items[0].action == "/home/pi/radio/sounds/08.mp3"
    assert items[1].action == "holyday"
    assert items[2].action == "weather"


def test_parse_missing_file(cfg) -> None:
    assert parse_schedule(cfg.paths.schedule_file) == []


def test_due_in_matching_minute(cfg) -> None:
    _write(cfg, SAMPLE)
    items = parse_schedule(cfg.paths.schedule_file)
    now = datetime(2024, 1, 1, 8, 0, 30)  # та же минута 08:00
    due = due_items(items, now, cooldown_seconds=61.0, last_run={})
    assert [i.action for i in due] == ["/home/pi/radio/sounds/08.mp3"]


def test_not_due_wrong_minute(cfg) -> None:
    _write(cfg, SAMPLE)
    items = parse_schedule(cfg.paths.schedule_file)
    now = datetime(2024, 1, 1, 8, 1, 0)
    assert due_items(items, now, cooldown_seconds=61.0, last_run={}) == []


def test_cooldown_blocks_repeat(cfg) -> None:
    _write(cfg, SAMPLE)
    items = parse_schedule(cfg.paths.schedule_file)
    now = datetime(2024, 1, 1, 8, 0, 30)
    # пункт уже запускался в эту же минуту → блокируем
    assert due_items(items, now, 61.0, last_run={"08:00": now}) == []
    # ключ по действию тоже учитывается
    action = items[0].action
    assert due_items(items, now, 61.0, last_run={action: now}) == []


def test_cooldown_expired_allows(cfg) -> None:
    _write(cfg, SAMPLE)
    items = parse_schedule(cfg.paths.schedule_file)
    now = datetime(2024, 1, 1, 8, 0, 30)
    old = now - timedelta(seconds=120)
    due = due_items(items, now, 61.0, last_run={"08:00": old})
    assert [i.action for i in due] == ["/home/pi/radio/sounds/08.mp3"]


def test_same_minute_multiple_items(cfg) -> None:
    _write(cfg, "12:00\nweather\n12:00\nholyday\n")
    items = parse_schedule(cfg.paths.schedule_file)
    now = datetime(2024, 1, 1, 12, 0, 5)
    due = due_items(items, now, 61.0, last_run={})
    assert [i.kind for i in due] == ["weather", "holyday"]