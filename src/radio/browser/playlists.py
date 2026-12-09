"""Персональные плейлисты библиотеки браузерного канала (8082).

У каждого пользователя (``sid`` из заголовка ``X-Client-Id``) - свой JSON:
в легаси-режиме ``"public"`` это прежний общий ``library_playlist.json``
(обратная совместимость), у остальных - ``data/library_playlists/<sid>.json``.

Плейлист - это ТОЛЬКО список ссылок на треки; физические файлы в общей
``library/`` и на SSD не трогаются. Удаление из плейлиста правит лишь JSON
своего владельца.

Структура файла совместима с генератором ``tools/build_library_playlist.py``::

    {"version": 1, "name": "<sid>", "updated_at": "<iso>",
     "tracks": [{id, source, file, title, artist, cover, duration}, ...]}
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time

from .state import safe_sid

log = logging.getLogger(__name__)

#: Сериализует read-modify-write JSON-плейлиста (две параллельные «свайп-удалялки»
#: не должны потерять одну из правок). Модульный - один на процесс.
_LOCK = threading.Lock()
_DIRNAME = "library_playlists"
_DEFAULT_VERSION = 1


def _dir(data_dir: str) -> str:
    return os.path.join(data_dir, _DIRNAME)


def path(data_dir: str, legacy_path: str, sid: str) -> str:
    """Путь к JSON-плейлисту сессии ``sid``.

    ``"public"`` → легаси ``legacy_path``; иначе
    ``<data_dir>/library_playlists/<sid>.json`` (имя - уже санитизированный sid).
    """
    safe = safe_sid(sid)
    if safe == "public":
        return legacy_path
    return os.path.join(_dir(data_dir), safe + ".json")


def _read(filename: str) -> dict | None:
    try:
        with open(filename, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def _write(filename: str, raw: dict) -> None:
    directory = os.path.dirname(filename)
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp = filename + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(raw, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, filename)


def load(data_dir: str, legacy_path: str, sid: str = "public") -> tuple[int, list[dict]]:
    """Вернуть ``(version, tracks)`` плейлиста сессии.

    Отсутствие/битый файл → ``(1, [])`` (без исключений).
    """
    raw = _read(path(data_dir, legacy_path, sid))
    if raw is None:
        return _DEFAULT_VERSION, []
    tracks = raw.get("tracks")
    if not isinstance(tracks, list):
        return _DEFAULT_VERSION, []
    version = raw.get("version")
    if not isinstance(version, int):
        version = _DEFAULT_VERSION
    return version, [t for t in tracks if isinstance(t, dict)]


def remove(data_dir: str, legacy_path: str, sid: str, ids) -> list[dict]:
    """Убрать из плейлиста сессии треки с ``id`` из ``ids``; вернуть остаток.

    Исходная структура (``version``/``name``/…) сохраняется, фильтруются только
    ``tracks``. Если ничего не совпало - файл НЕ перезаписывается. Ошибки
    чтения/записи не поднимаются наружу.
    """
    remove_ids = {str(i) for i in (ids or [])}
    p = path(data_dir, legacy_path, sid)
    with _LOCK:
        raw = _read(p)
        if raw is None or not isinstance(raw.get("tracks"), list):
            return []
        if not remove_ids:
            return [t for t in raw["tracks"] if isinstance(t, dict)]
        kept = [
            t for t in raw["tracks"]
            if not (isinstance(t, dict) and str(t.get("id")) in remove_ids)
        ]
        if len(kept) == len(raw["tracks"]):
            return [t for t in raw["tracks"] if isinstance(t, dict)]
        raw["tracks"] = kept
        try:
            _write(p, raw)
        except OSError as exc:
            log.warning("playlist remove write: %s", exc)
        return [t for t in kept if isinstance(t, dict)]


def replace_tracks(data_dir: str, legacy_path: str, sid: str, tracks) -> list[dict]:
    """Полностью заменить плейлист сессии на ``tracks``; вернуть сохранённое.

    Используется обработчиком запросов: сгенерированный плейлист становится
    персональным плейлистом пользователя.
    """
    clean = [t for t in (tracks or []) if isinstance(t, dict)]
    safe = safe_sid(sid)
    raw = {
        "version": _DEFAULT_VERSION,
        "name": safe,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "tracks": clean,
    }
    p = path(data_dir, legacy_path, sid)
    with _LOCK:
        try:
            _write(p, raw)
        except OSError as exc:
            log.warning("playlist replace write: %s", exc)
    return clean
