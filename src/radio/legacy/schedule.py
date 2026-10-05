"""Расписание событий (бывший ``rasp.txt``).

Файл ``cfg.paths.schedule_file`` состоит из пар строк: чётная — время ``HH:MM``,
нечётная — действие. Действие либо абсолютный путь к файлу (озвучить), либо
ключевое слово ``weather`` / ``holyday``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from datetime import time as dtime

__all__ = ["ScheduleItem", "parse_schedule", "due_items"]


@dataclass
class ScheduleItem:
    """Один пункт расписания."""

    time: dtime
    action: str
    kind: str  # "file" | "weather" | "holyday"

    def key(self) -> str:
        """Ключ пункта для ``last_run`` (время ``HH:MM``, как в прототипе)."""
        return self.time.strftime("%H:%M")


def parse_schedule(path: str) -> list[ScheduleItem]:
    """Разобрать файл расписания в список пунктов.

    Пустые строки и комментарии (``#``) пропускаются, после чего оставшиеся
    строки попарно группируются «время → действие». Некорректные пары
    пропускаются без исключения.
    """
    lines: list[str] = []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for raw in fh:
                line = raw.split("#", 1)[0].strip()
                if line:
                    lines.append(line)
    except (FileNotFoundError, OSError):
        return []

    items: list[ScheduleItem] = []
    for i in range(0, len(lines) - 1, 2):
        try:
            item_time = datetime.strptime(lines[i], "%H:%M").time()
        except ValueError:
            continue
        action = lines[i + 1].strip()
        if not action:
            continue
        if action == "weather":
            kind = "weather"
        elif action == "holyday":
            kind = "holyday"
        else:
            kind = "file"
        items.append(ScheduleItem(time=item_time, action=action, kind=kind))
    return items


def _last_run_for(item: ScheduleItem, last_run: dict[str, datetime]) -> datetime | None:
    """Последний запуск пункта: ищем по ключу-времени и по действию."""
    candidates: list[datetime] = []
    for key in (item.key(), item.action):
        value = last_run.get(key)
        if isinstance(value, datetime):
            candidates.append(value)
    return max(candidates) if candidates else None


def due_items(
    items: list[ScheduleItem],
    now: datetime,
    cooldown_seconds: float,
    last_run: dict[str, datetime],
) -> list[ScheduleItem]:
    """Пункты, которые пора выполнить в ``now``.

    Срабатывает при совпадении ``HH:MM`` и если с последнего запуска этого
    пункта прошло больше ``cooldown_seconds`` (защита от повтора в ту же минуту).
    """
    result: list[ScheduleItem] = []
    for item in items:
        if (item.time.hour, item.time.minute) != (now.hour, now.minute):
            continue
        last = _last_run_for(item, last_run)
        if last is None:
            result.append(item)
            continue
        try:
            elapsed = (now - last).total_seconds()
        except TypeError:  # несовместимые типы datetime — считаем, что пора
            result.append(item)
            continue
        if elapsed > cooldown_seconds:
            result.append(item)
    return result