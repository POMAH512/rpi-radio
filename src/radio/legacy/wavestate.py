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

Логика волны/pending — в общем :mod:`radio.wave_store`; этот модуль лишь хранит
состояние в одном файле ``wave_state.json`` под локом.
"""

from __future__ import annotations

import json
import logging
import os
import threading

from .. import wave_store
from ..config import Config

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
        wave_store.pending_set(data, pending, ttl)
        _save(cfg, data)


def is_pending(cfg: Config) -> bool:
    """Идёт ли загрузка новой волны (с учётом TTL)."""
    return wave_store.pending_get(_load(cfg))


# --- курсор волны ---------------------------------------------------------
def wave(cfg: Config) -> tuple[str, list[str], int, float | None]:
    """Прочитать волну: ``(sig, titles, cursor, stall_since)``."""
    return wave_store.wave_read(_load(cfg))


def set_wave(cfg: Config, sig: str, titles: list[str]) -> bool:
    """Зафиксировать манифест волны.

    Если содержимое (``sig``) изменилось — это новая волна: курсор и отметка
    «застряли» сбрасываются. Пустой ``titles`` игнорируем (манифест мог быть
    временно удалён другим клиентом) — текущую волну не стираем.

    Возвращает ``True``, если это действительно новая волна (манифест изменился) —
    по этому признаку снимается флаг «грузится волна».
    """
    with _LOCK:
        data = _load(cfg)
        changed = wave_store.wave_set(data, sig, titles)
        if changed:
            _save(cfg, data)
        return changed


def advance(cfg: Config, n: int = 1) -> None:
    """Сдвинуть курсор волны на ``n`` пунктов (пункт забран или пропущен)."""
    with _LOCK:
        data = _load(cfg)
        wave_store.wave_advance(data, n)
        _save(cfg, data)


def set_stall(cfg: Config, ts: float | None) -> None:
    """Запомнить/сбросить момент «упёрлись в недоступный пункт волны»."""
    with _LOCK:
        data = _load(cfg)
        wave_store.wave_stall(data, ts)
        _save(cfg, data)


def remaining(cfg: Config) -> list[str]:
    """Названия волны, которые ещё не забраны (для UI)."""
    _sig, titles, cursor, _stall = wave_store.wave_read(_load(cfg))
    return titles[cursor:]
