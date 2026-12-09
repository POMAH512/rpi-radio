"""Общие файловые/библиотечные утилиты для 8081 и 8082.

Единая точка правды для работы с общей ``library/``: имена аудио/``.ogg``,
безопасный путь внутри библиотеки (защита от path traversal), парные обложки
``.jpg``, удаление обложки и cache-busting хэш статики. Используется обоими
веб-приложениями (``radio.webapp``, ``radio.browser.webapp``) и обоими
фетчерами (``radio.music_fetcher``, ``radio.browser.fetcher``).
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
from urllib.parse import quote

#: Аудио-расширения библиотеки (тот же набор, что и в MPD-архиве).
AUDIO_EXTS = (".ogg", ".mp3", ".flac", ".m4a", ".aac", ".opus", ".wav")
#: Основное расширение заказов сервера и сопоставления волны.
OGG_EXT = ".ogg"
#: Расширение парной обложки.
COVER_EXT = ".jpg"

#: Сколько секунд живёт TTL-кэш рекурсивного листинга/индекса SSD-архива.
SSD_INDEX_TTL = 300.0
#: root -> (timestamp, ['/'-relpaths]) - рекурсивный листинг аудио SSD.
_LISTING_CACHE: dict[str, tuple[float, list[str]]] = {}
#: root -> (timestamp, {basename.lower(): '/'-relpath}) - индекс вложенных SSD-треков.
_INDEX_CACHE: dict[str, tuple[float, dict[str, str]]] = {}
_CACHE_LOCK = threading.Lock()


def is_audio(name: str) -> bool:
    """Похоже ли имя на аудиофайл библиотеки."""
    return bool(name) and name.lower().endswith(AUDIO_EXTS)


def basename_no_ext(path: str) -> str:
    """Имя файла без каталога и аудио-расширения."""
    name = (path or "").replace("\\", "/").rsplit("/", 1)[-1]
    for ext in AUDIO_EXTS:
        if name.lower().endswith(ext):
            return name[: -len(ext)]
    return name


def audio_files_in(root: str) -> list[str]:
    """Отсортированные имена аудио-файлов в каталоге ``root`` (только файлы).

    Обобщение :func:`library_files` на любой корень (внутренняя библиотека или
    архив на SSD) - используется обработчиком плейлистов и генератором.
    """
    if not os.path.isdir(root):
        return []
    return [
        n for n in sorted(os.listdir(root))
        if n.lower().endswith(AUDIO_EXTS) and os.path.isfile(os.path.join(root, n))
    ]


def library_files(library: str) -> list[str]:
    """Отсортированные имена аудио-файлов библиотеки (только существующие)."""
    return audio_files_in(library)


def _scan_audio_recursive(root: str) -> list[str]:
    """Рекурсивно обойти ``root`` и вернуть отсортированные ``/``-relpaths аудио."""
    out: list[str] = []
    if not os.path.isdir(root):
        return out
    for dirpath, _dirs, files in os.walk(root):
        for fn in files:
            if fn.lower().endswith(AUDIO_EXTS):
                rel = os.path.relpath(os.path.join(dirpath, fn), root)
                out.append(rel.replace(os.sep, "/"))
    out.sort()
    return out


def audio_files_recursive(root: str, ttl: float = SSD_INDEX_TTL) -> list[str]:
    """Аудио-файлы ПОД ``root`` рекурсивно как ``/``-relpaths (TTL-кэш).

    В отличие от :func:`audio_files_in` (один уровень) видит и вложенные
    подпапки SSD-архива. Результат кэшируется на ``ttl`` секунд (обход дерева
    на большой SSD не должен происходить каждый такт фетчера).
    """
    now = time.time()
    with _CACHE_LOCK:
        cached = _LISTING_CACHE.get(root)
        if cached is not None and now - cached[0] < ttl:
            return list(cached[1])
    listing = _scan_audio_recursive(root)
    with _CACHE_LOCK:
        _LISTING_CACHE[root] = (now, listing)
        _INDEX_CACHE.pop(root, None)
    return list(listing)


def _ssd_basename_index(root: str, ttl: float = SSD_INDEX_TTL) -> dict[str, str]:
    """``basename.lower() → '/'-relpath`` для аудио под ``root`` (TTL-кэш).

    Обход рекурсивный (см. :func:`audio_files_recursive`); при коллизии базовых
    имён побеждает первый по алфавиту relpath. Индекс нужен, чтобы разрешать
    треки, лежащие во вложенных подпапках SSD, по «голому» имени файла.
    """
    now = time.time()
    with _CACHE_LOCK:
        cached = _INDEX_CACHE.get(root)
        if cached is not None and now - cached[0] < ttl:
            return cached[1]
    index: dict[str, str] = {}
    for rel in audio_files_recursive(root, ttl=ttl):
        index.setdefault(os.path.basename(rel).lower(), rel)
    with _CACHE_LOCK:
        _INDEX_CACHE[root] = (now, index)
    return index


def make_entry(source: str, root: str, name: str) -> dict:
    """Пункт плейлиста для аудио ``name`` из корня ``root`` источника ``source``.

    Формат совпадает с ``library_playlist.json`` (генератор
    ``tools/build_library_playlist.py``): ``id`` = ``<source>:<file>``,
    ``cover`` - есть ли парная ``.jpg``. ``duration`` пока неизвестна (``None``).
    """
    base = basename_no_ext(name)
    artist = base.split(" - ", 1)[0] if " - " in base else ""
    return {
        "id": f"{source}:{name}",
        "source": source,
        "file": name,
        "title": base,
        "artist": artist,
        "cover": os.path.isfile(cover_path_for(os.path.join(root, name))),
        "duration": None,
    }


def library_ogg_names(library: str) -> list[str]:
    """Отсортированные базовые имена ``.ogg`` (без расширения) - для ``known.txt``."""
    if not os.path.isdir(library):
        return []
    return sorted(
        os.path.splitext(n)[0]
        for n in os.listdir(library)
        if n.lower().endswith(OGG_EXT) and os.path.isfile(os.path.join(library, n))
    )


def resolve_in(root: str, rel, exts=AUDIO_EXTS) -> str | None:
    """Безопасно превратить относительный путь в путь внутри ``root``.

    Обобщение :func:`library_path` на любой корень: отклоняем пустое, абсолютное,
    с ``..``, не-аудио (по умолчанию) и всё, что выходит за пределы ``root``
    (защита от path traversal). ``None`` - невалидно.

    ``exts`` - допустимые расширения (по умолчанию :data:`AUDIO_EXTS`); например,
    для парной обложки можно передать ``(COVER_EXT,)``.
    """
    name = str(rel or "").strip().replace("\\", "/")
    if not name or name.startswith("/") or ".." in name.split("/"):
        return None
    if not name.lower().endswith(tuple(exts)):
        return None
    base = os.path.realpath(root)
    full = os.path.realpath(os.path.join(base, name))
    if full != base and not full.startswith(base + os.sep):
        return None
    return full


def library_path(library: str, rel) -> str | None:
    """Безопасно превратить id трека в путь внутри ``library/``.

    Тонкая обёртка над :func:`resolve_in` (тот же корень, те же проверки).
    """
    return resolve_in(library, rel)


def resolve_across(roots, rel) -> tuple[str, str] | None:
    """Разрешить ``rel`` по roots по порядку → ``(abs, root)`` либо ``None``.

    ``roots`` - итерируемое корней, САМЫЙ ПРИОРИТЕТНЫЙ первым. Возвращаем первый
    существующий аудиофайл; traversal-безопасность делегируем :func:`resolve_in`.
    Пустые/``None`` корни пропускаем.
    """
    for root in roots:
        if not root:
            continue
        path = resolve_in(root, rel)
        if path is not None and os.path.isfile(path):
            return path, root
    return None


def resolve_track(
    library_root: str, archive_root: str, rel
) -> tuple[str, str] | None:
    """Разрешить трек очереди по ОБОИМ корням: SSD-архив (master) → SD-Библиотека.

    Поддерживаются и relpath с ``/`` (в т.ч. вложенные), и «голые» basename: для
    последних вложенный SSD-трек находится через TTL-кэш basename-индекса
    (:func:`_ssd_basename_index`). Traversal-защита - из :func:`resolve_in`.

    :returns: ``(abs_path, source)``, где ``source`` ∈ ``{"disk", "internal"}``
        (``disk`` - SSD-архив, ``internal`` - SD-Библиотека); ``None`` - не найден.
    """
    name = str(rel or "").strip().replace("\\", "/")
    if not name or name.startswith("/") or ".." in name.split("/"):
        return None

    # 1) SSD как явный relpath (в т.ч. с '/' - вложенные подпапки).
    hit = resolve_across([archive_root], name)
    if hit is not None:
        return hit[0], "disk"
    # 2) «Голое» имя → ищем вложенный SSD-трек по basename-индексу.
    if archive_root and "/" not in name and is_audio(name):
        nested = _ssd_basename_index(archive_root).get(name.lower())
        if nested:
            full = resolve_in(archive_root, nested)
            if full is not None and os.path.isfile(full):
                return full, "disk"
    # 3) SD-Библиотека.
    hit = resolve_across([library_root], name)
    if hit is not None:
        return hit[0], "internal"
    return None


def cover_path_for(audio_path: str) -> str:
    """Путь парной обложки ``.jpg`` для аудиофайла (существование не проверяем)."""
    return os.path.splitext(audio_path)[0] + COVER_EXT


def cover_exists(library: str, audio_name: str) -> bool:
    """Есть ли парная ``.jpg``-обложка для ``audio_name`` в ``library``."""
    if not audio_name:
        return False
    return os.path.isfile(cover_path_for(os.path.join(library, audio_name)))


def cover_url(file: str, library: str, prefix: str) -> str | None:
    """URL обложки для трека (``prefix`` - например ``/api/cover/``).

    ``None``, если парной ``.jpg`` нет (нет файла или имя пустое).
    """
    if not file:
        return None
    if not cover_exists(library, os.path.basename(file)):
        return None
    return prefix + quote(file)


def remove_cover(audio_path: str) -> None:
    """Удалить парную обложку, если есть (best-effort, без исключений)."""
    cover = cover_path_for(audio_path)
    if os.path.isfile(cover):
        try:
            os.remove(cover)
        except OSError:
            pass


def asset_ver(static_folder: str, name: str) -> str:
    """Короткий sha256-хэш файла статики для cache-busting (``?v=…``)."""
    try:
        with open(os.path.join(static_folder, name), "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()[:12]
    except OSError:
        return "0"
