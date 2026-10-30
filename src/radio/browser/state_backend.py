"""Бэкенды хранения состояния браузерных сессий (граница хранения).

:mod:`radio.browser.state` больше не знает, ГДЕ лежит состояние сессии: он
спрашивает бэкенд. Контракт минимальный::

    backend.load(sid) -> dict   # {} — сессии нет / файл битый (не исключение)
    backend.save(sid, data)     # полностью заменить состояние сессии
    backend.lock                # RLock на read-modify-write последовательности

Реализации:

* :class:`JsonBackend` — боевая. Один файл на сессию: ``public`` → легаси
  ``<data>/browser_state.json``, остальные → ``<data>/browser_sessions/<sid>.json``;
  запись атомарная (``.tmp`` + ``os.replace``), JSON — ``ensure_ascii=False``,
  как раньше (формат файла не меняется).
* :class:`InMemoryBackend` — для тестов: ``dict`` в памяти процесса, диск не
  трогается вообще.

Пути и санитизация id вынесены сюда из ``state.py`` без изменения поведения:
``state.py`` оставил тонкие обёртки ``_path``/``_sessions_dir``/``_load``/``_save``.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading

from ..config import Config

log = logging.getLogger(__name__)

#: Имя легаси-файла общей (``public``) сессии.
_NAME = "browser_state.json"
#: Подкаталог с файлами персональных сессий.
_SESSIONS_DIR = "browser_sessions"

#: Один общий лок для всех файловых операций: как прежний ``state._LOCK``
#: (был ``Lock``, стал ``RLock`` — вложенных захватов в коде нет, поведение то же).
FILE_LOCK = threading.RLock()


def safe_sid(sid) -> str:
    """Санитизация id сессии: только ``[A-Za-z0-9_-]``, максимум 64 символа.

    Пусто/невалидно → ``"public"`` (легаси-канал).
    """
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "", str(sid or ""))[:64]
    return cleaned or "public"


def sessions_dir(cfg: Config) -> str:
    """Каталог персональных сессий ``<cfg.paths.data>/browser_sessions``."""
    return os.path.join(cfg.paths.data, _SESSIONS_DIR)


def session_path(cfg: Config, sid: str = "public") -> str:
    """Путь файла состояния сессии (``public`` — легаси-файл в корне ``data``)."""
    safe = safe_sid(sid)
    if safe == "public":
        return os.path.join(cfg.paths.data, _NAME)
    return os.path.join(sessions_dir(cfg), safe + ".json")


class SessionBackend:
    """Контракт хранилища состояния сессий.

    Наследники обязаны дать ``load``/``save`` и собственный ``lock``.
    ``load`` НИКОГДА не бросает из-за отсутствия/порчи данных — пустой ``dict``
    означает «состояния нет». ``save`` заменяет состояние целиком.
    """

    #: Лок для read-modify-write: захватывается вокруг пары ``load`` + ``save``.
    lock: threading.RLock

    def load(self, sid: str = "public") -> dict:
        """Состояние сессии ``sid`` (``{}`` — нет данных)."""
        raise NotImplementedError

    def save(self, sid: str, data: dict) -> None:
        """Полностью заменить состояние сессии ``sid``."""
        raise NotImplementedError


class JsonBackend(SessionBackend):
    """Состояние в JSON-файле на сессию (текущее поведение канала).

    Семантика ровно прежняя: атомарная запись ``<path>.tmp`` → ``os.replace``,
    ``ensure_ascii=False``, UTF-8; ошибки ввода-вывода глотаются (``debug``-лог),
    отсутствующий/битый файл читается как ``{}``.
    """

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.lock = FILE_LOCK

    def path(self, sid: str = "public") -> str:
        """Путь файла сессии (см. :func:`session_path`)."""
        return session_path(self.cfg, sid)

    def load(self, sid: str = "public") -> dict:
        try:
            with open(self.path(sid), "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def save(self, sid: str, data: dict) -> None:
        path = self.path(sid)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False)
            os.replace(tmp, path)
        except OSError:
            log.debug("browser state: не удалось сохранить", exc_info=True)


class InMemoryBackend(SessionBackend):
    """Состояние в памяти процесса: ``dict[sid, dict]``, без файловой системы.

    ``load`` отдаёт ХРАНИМЫЙ словарь (как файловый бэкенд отдаёт свежий объект
    после разбора JSON — мутировать его можно, ``save`` фиксирует результат).
    ``sid`` санитизируется так же, как в :class:`JsonBackend`, поэтому
    ``"weird/id"`` и ``"weirdid"`` — одна и та же сессия.
    """

    def __init__(self) -> None:
        self._data: dict[str, dict] = {}
        self.lock = threading.RLock()

    def load(self, sid: str = "public") -> dict:
        return self._data.get(safe_sid(sid), {})

    def save(self, sid: str, data: dict) -> None:
        self._data[safe_sid(sid)] = data

    def clear(self) -> None:
        """Забыть все сессии (удобно между тестами)."""
        self._data.clear()
