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
from urllib.parse import quote

#: Аудио-расширения библиотеки (тот же набор, что и в MPD-архиве).
AUDIO_EXTS = (".ogg", ".mp3", ".flac", ".m4a", ".aac", ".opus", ".wav")
#: Основное расширение заказов сервера и сопоставления волны.
OGG_EXT = ".ogg"
#: Расширение парной обложки.
COVER_EXT = ".jpg"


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
    архив на SSD) — используется обработчиком плейлистов и генератором.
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


def make_entry(source: str, root: str, name: str) -> dict:
    """Пункт плейлиста для аудио ``name`` из корня ``root`` источника ``source``.

    Формат совпадает с ``library_playlist.json`` (генератор
    ``tools/build_library_playlist.py``): ``id`` = ``<source>:<file>``,
    ``cover`` — есть ли парная ``.jpg``. ``duration`` пока неизвестна (``None``).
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
    """Отсортированные базовые имена ``.ogg`` (без расширения) — для ``known.txt``."""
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
    (защита от path traversal). ``None`` — невалидно.

    ``exts`` — допустимые расширения (по умолчанию :data:`AUDIO_EXTS`); например,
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


def cover_path_for(audio_path: str) -> str:
    """Путь парной обложки ``.jpg`` для аудиофайла (существование не проверяем)."""
    return os.path.splitext(audio_path)[0] + COVER_EXT


def cover_exists(library: str, audio_name: str) -> bool:
    """Есть ли парная ``.jpg``-обложка для ``audio_name`` в ``library``."""
    if not audio_name:
        return False
    return os.path.isfile(cover_path_for(os.path.join(library, audio_name)))


def cover_url(file: str, library: str, prefix: str) -> str | None:
    """URL обложки для трека (``prefix`` — например ``/api/cover/``).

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
