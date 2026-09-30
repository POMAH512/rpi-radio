"""Состояние браузерного канала: своя очередь + свой курсор волны.

Живёт в ``data/browser_state.json`` и никак не пересекается с ``wave_state.json``
и живой очередью MPD (8081). Структура:

    {
      "queue": ["track1.ogg", ...],   # локальные треки браузера в порядке игры
      "sig": "<hash>",                # подпись манифеста (playlist.txt)
      "titles": ["..."],              # названия текущей волны
      "cursor": 2,                    # сколько пунктов волны уже забрано
      "pending": false,               # «Загружаю волну…»
      "until": 0.0,                   # TTL pending
      "stall_since": null             # упёрлись в недоступный пункт
    }
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time

from ..config import Config

log = logging.getLogger(__name__)

_NAME = "browser_state.json"
_LOCK = threading.Lock()

AUDIO_EXTS = (".ogg", ".mp3", ".flac", ".m4a", ".aac", ".opus", ".wav")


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
        log.debug("browser state: не удалось сохранить", exc_info=True)


def is_audio(name: str) -> bool:
    return bool(name) and name.lower().endswith(AUDIO_EXTS)


# --- очередь --------------------------------------------------------------
def get_queue(cfg: Config) -> list[str]:
    return [str(x) for x in (_load(cfg).get("queue") or []) if str(x)]


def add_local(cfg: Config, name: str) -> bool:
    """Дописать трек в конец очереди (без дублей). ``True`` — добавили."""
    if not is_audio(name):
        return False
    with _LOCK:
        data = _load(cfg)
        queue = [str(x) for x in (data.get("queue") or []) if str(x)]
        if name in queue:
            return False
        queue.append(name)
        data["queue"] = queue
        _save(cfg, data)
        return True


def move_to_front(cfg: Config, name: str) -> bool:
    """Поставить трек первым (добавив, если его нет)."""
    if not is_audio(name):
        return False
    with _LOCK:
        data = _load(cfg)
        queue = [str(x) for x in (data.get("queue") or []) if str(x)]
        queue = [x for x in queue if x != name]
        queue.insert(0, name)
        data["queue"] = queue
        _save(cfg, data)
        return True


def remove_items(cfg: Config, names: list[str]) -> int:
    """Убрать перечисленные треки из очереди. Возвращает число удалённых."""
    wanted = {n for n in names if n}
    if not wanted:
        return 0
    with _LOCK:
        data = _load(cfg)
        queue = [str(x) for x in (data.get("queue") or []) if str(x)]
        new = [x for x in queue if x not in wanted]
        removed = len(queue) - len(new)
        data["queue"] = new
        _save(cfg, data)
        return removed


def set_queue(cfg: Config, names: list[str]) -> None:
    with _LOCK:
        data = _load(cfg)
        data["queue"] = [str(n) for n in names if str(n)]
        _save(cfg, data)


# --- волна ----------------------------------------------------------------
def wave(cfg: Config) -> tuple[str, list[str], int, float | None]:
    data = _load(cfg)
    titles = [str(t) for t in (data.get("titles") or []) if str(t).strip()]
    try:
        cursor = int(data.get("cursor") or 0)
    except (TypeError, ValueError):
        cursor = 0
    cursor = max(0, min(cursor, len(titles)))
    raw = data.get("stall_since")
    try:
        stall = float(raw) if raw is not None else None
    except (TypeError, ValueError):
        stall = None
    return str(data.get("sig") or ""), titles, cursor, stall


def set_wave(cfg: Config, sig: str, titles: list[str]) -> bool:
    """Зафиксировать манифест. ``True`` — это новая волна (sig изменился)."""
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
    with _LOCK:
        data = _load(cfg)
        if ts is None:
            data.pop("stall_since", None)
        else:
            data["stall_since"] = float(ts)
        _save(cfg, data)


def remaining(cfg: Config) -> list[str]:
    _sig, titles, cursor, _stall = wave(cfg)
    return titles[cursor:]


def set_pending(cfg: Config, pending: bool, ttl: float | None = None) -> None:
    with _LOCK:
        data = _load(cfg)
        data["pending"] = bool(pending)
        if pending and ttl:
            data["until"] = time.time() + float(ttl)
        else:
            data.pop("until", None)
        _save(cfg, data)


def is_pending(cfg: Config) -> bool:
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
