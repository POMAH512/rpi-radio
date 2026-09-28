"""Маленький файл состояния «грузится новая волна» для UI.

Модель: «Мой плейлист» — это живая очередь MPD. Когда пользователь делает
явный заказ (или автопродление шлёт запрос), список какое-то время наполняется,
и UI показывает подсказку «Загружаю волну…». Флаг общий для процессов, поэтому
хранится в файле в ``cfg.paths.data``.

Флаг выставляется при отправке ``request.txt`` и снимается, когда фетчер
добавил в список первый трек (или по истечении TTL).
"""

from __future__ import annotations

import json
import logging
import os
import time

from .config import Config

log = logging.getLogger(__name__)

_NAME = "wave_state.json"


def _path(cfg: Config) -> str:
    return os.path.join(cfg.paths.data, _NAME)


def set_pending(cfg: Config, pending: bool, ttl: float | None = None) -> None:
    """Выставить/снять флаг «грузится волна» (``ttl`` — авто-снятие, сек)."""
    data: dict = {"pending": bool(pending)}
    if pending and ttl:
        data["until"] = time.time() + float(ttl)
    try:
        os.makedirs(cfg.paths.data, exist_ok=True)
        tmp = _path(cfg) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp, _path(cfg))
    except OSError:
        log.debug("wavestate: не удалось сохранить состояние", exc_info=True)


def is_pending(cfg: Config) -> bool:
    """Идёт ли загрузка новой волны (с учётом TTL)."""
    try:
        with open(_path(cfg), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return False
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
