"""Волна и флаг «грузится волна» поверх обычного ``dict``.

Общая логика для двух хранилищ: ``radio.wavestate`` (8081, файл
``wave_state.json``) и ``radio.browser.state`` (8082, по файлу на сессию).
Модуль НЕ трогает диск и локи - только читает/меняет переданный словарь
(``sig``/``titles``/``cursor``/``stall_since``/``pending``/``until``), поэтому
оба хранилища остаются тонкими обёртками над своим файлом.
"""

from __future__ import annotations

import time


def wave_read(data: dict) -> tuple[str, list[str], int, float | None]:
    """Прочитать волну: ``(sig, titles, cursor, stall_since)``."""
    titles = [str(t) for t in (data.get("titles") or []) if str(t).strip()]
    try:
        cursor = int(data.get("cursor") or 0)
    except (TypeError, ValueError):
        cursor = 0
    cursor = max(0, min(cursor, len(titles)))
    raw = data.get("stall_since")
    try:
        stall: float | None = float(raw) if raw is not None else None
    except (TypeError, ValueError):
        stall = None
    return str(data.get("sig") or ""), titles, cursor, stall


def wave_set(data: dict, sig: str, titles: list[str]) -> bool:
    """Зафиксировать манифест волны. ``True`` - это новая волна (``sig`` изменился).

    Пустой ``titles`` игнорируем (манифест мог быть временно удалён другим
    клиентом) - текущую волну не стираем. При новой волне курсор и ``stall``
    сбрасываются.
    """
    titles = [str(t) for t in titles if str(t).strip()]
    if not titles:
        return False
    if str(data.get("sig") or "") == sig:
        return False
    data["sig"] = sig
    data["titles"] = titles
    data["cursor"] = 0
    data.pop("stall_since", None)
    return True


def wave_advance(data: dict, n: int = 1) -> None:
    """Сдвинуть курсор волны на ``n`` пунктов (пункт забран или пропущен)."""
    titles = [str(t) for t in (data.get("titles") or [])]
    try:
        cursor = int(data.get("cursor") or 0)
    except (TypeError, ValueError):
        cursor = 0
    data["cursor"] = max(0, min(len(titles), cursor + max(0, int(n))))
    data.pop("stall_since", None)


def wave_stall(data: dict, ts: float | None) -> None:
    """Запомнить/сбросить момент «упёрлись в недоступный пункт волны»."""
    if ts is None:
        data.pop("stall_since", None)
    else:
        data["stall_since"] = float(ts)


def pending_set(data: dict, pending: bool, ttl: float | None = None) -> None:
    """Выставить/снять флаг «грузится волна» (``ttl`` - авто-снятие, сек)."""
    data["pending"] = bool(pending)
    if pending and ttl:
        data["until"] = time.time() + float(ttl)
    else:
        data.pop("until", None)


def pending_get(data: dict) -> bool:
    """Идёт ли загрузка новой волны (с учётом TTL)."""
    if not data.get("pending"):
        return False
    until = data.get("until")
    if until is not None:
        try:
            if time.time() >= float(until):
                return False
        except (TypeError, ValueError):
            return False
    return True
