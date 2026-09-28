"""Состояние волны и флага «грузится волна» (файл в ``cfg.paths.data``).

Здесь два независимых блока, живущие в одном JSON ``wave_state.json``:

- **флаг «грузится волна»** (``pending``) — для UI: список наполняется, показываем
  «Загружаю волну…». Ставится при отправке ``request.txt``, снимается, когда волна
  пришла (приехал новый манифест или ``request.txt`` уже скушан) либо в список
  добавился трек (или по TTL);
- **курсор волны** — какое место в манифесте сервера (``titles``/``cursor``) мы уже
  забрали. Нужен, потому что проигранные треки уходят из очереди (MPD ``consume``),
  и по одной очереди нельзя понять, что из волны уже взято. При смене содержимого
  манифеста курсор сбрасывается (новая волна). ``stall_since`` — когда мы упёрлись
  в пункт, которого пока нет ни на сервере, ни в Библиотеке (ждём загрузку).
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time

from .config import Config

log = logging.getLogger(__name__)

_NAME = "wave_state.json"
#: Один процесс — берём простой замок, чтобы правки из разных потоков не терялись.
_LOCK = threading.Lock()


def _path(cfg: Config) -> str:
    return os.path.join(cfg.paths.data, _NAME)


def _load(cfg: Config) -> dict:
    try:
        with open(_path(cfg), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(cfg: Config, data: dict) -> None:
    try:
        os.makedirs(cfg.paths.data, exist_ok=True)
        tmp = _path(cfg) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        os.replace(tmp, _path(cfg))
    except OSError:
        log.debug("wavestate: не удалось сохранить состояние", exc_info=True)


# --- флаг «грузится волна» ------------------------------------------------
def set_pending(cfg: Config, pending: bool, ttl: float | None = None) -> None:
    """Выставить/снять флаг «грузится волна» (``ttl`` — авто-снятие, сек)."""
    with _LOCK:
        data = _load(cfg)
        data["pending"] = bool(pending)
        if pending and ttl:
            data["until"] = time.time() + float(ttl)
        else:
            data.pop("until", None)
        _save(cfg, data)


def is_pending(cfg: Config) -> bool:
    """Идёт ли загрузка новой волны (с учётом TTL)."""
    data = _load(cfg)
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


# --- курсор волны ---------------------------------------------------------
def wave(cfg: Config) -> tuple[str, list[str], int, float | None]:
    """Прочитать волну: ``(sig, titles, cursor, stall_since)``."""
    data = _load(cfg)
    titles = [str(t) for t in (data.get("titles") or []) if str(t).strip()]
    try:
        cursor = int(data.get("cursor") or 0)
    except (TypeError, ValueError):
        cursor = 0
    cursor = max(0, min(cursor, len(titles)))
    stall: float | None
    raw = data.get("stall_since")
    try:
        stall = float(raw) if raw is not None else None
    except (TypeError, ValueError):
        stall = None
    return str(data.get("sig") or ""), titles, cursor, stall


def set_wave(cfg: Config, sig: str, titles: list[str]) -> bool:
    """Зафиксировать манифест волны.

    Если содержимое (``sig``) изменилось — это новая волна: курсор и отметка
    «застряли» сбрасываются. Пустой ``titles`` игнорируем (манифест мог быть
    временно удалён другим клиентом) — текущую волну не стираем.

    Возвращает ``True``, если это действительно новая волна (манифест изменился) —
    по этому признаку снимается флаг «грузится волна».
    """
    titles = [str(t) for t in titles if str(t).strip()]
    if not titles:
        return False
    with _LOCK:
        data = _load(cfg)
        if str(data.get("sig") or "") == sig:
            return False
        data["sig"] = sig
        data["titles"] = titles
        data["cursor"] = 0
        data.pop("stall_since", None)
        _save(cfg, data)
        return True


def advance(cfg: Config, n: int = 1) -> None:
    """Сдвинуть курсор волны на ``n`` пунктов (пункт забран или пропущен)."""
    with _LOCK:
        data = _load(cfg)
        titles = [str(t) for t in (data.get("titles") or [])]
        try:
            cursor = int(data.get("cursor") or 0)
        except (TypeError, ValueError):
            cursor = 0
        data["cursor"] = max(0, min(len(titles), cursor + max(0, int(n))))
        data.pop("stall_since", None)
        _save(cfg, data)


def set_stall(cfg: Config, ts: float | None) -> None:
    """Запомнить/сбросить момент «упёрлись в недоступный пункт волны»."""
    with _LOCK:
        data = _load(cfg)
        if ts is None:
            data.pop("stall_since", None)
        else:
            data["stall_since"] = float(ts)
        _save(cfg, data)


def remaining(cfg: Config) -> list[str]:
    """Названия волны, которые ещё не забраны (для UI)."""
    _sig, titles, cursor, _stall = wave(cfg)
    return titles[cursor:]
