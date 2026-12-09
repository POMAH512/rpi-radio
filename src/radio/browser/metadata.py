"""Извлечение исполнителя/названия треков библиотеки (8082).

Треки приходят из двух источников:

* обычные файлы коллекции - с корректными тегами (``artist``/``title``);
* файлы, скачанные с YouTube, - имя файла = сырой заголовок ролика
  (часто «Исполнитель - Название …»), а теги ``artist`` часто содержат канал/
  загрузчика (``GAZ LIVE``, ``МЕДИАТЕКА ДЖЕМ``), то есть *худшего* кандидата.

Поэтому исполнитель/название выводятся **двумя путями** (:func:`resolve`):
имя файла с разделителем « - » - основной путь; иначе - теги/явные поля базы
(``db_artist``/``db_title``). Модуль без новых pip-зависимостей: теги читаются
через ``ffprobe`` (есть на Pi), с мягкой деградацией при любой ошибке.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading

from .. import library_util

#: Таймаут ffprobe на один файл (сек).
_FFPROBE_TIMEOUT = 10.0

#: Фразы-шум YouTube (в нижнем регистре, без пунктуации/скобок).
_NOISE_PHRASES = frozenset({
    "official video",
    "official audio",
    "official music video",
    "official hd",
    "official 4k",
    "official",
    "lyric video",
    "lyrics",
    "lyric",
    "audio",
    "video",
    "music video",
    "hd",
    "4k",
    "премьера",
    "premiere",
    "клип",
})

#: Шумовые группы внутри названия: ``(Official Video)``, ``[Lyrics]`` и т.п.
_BRACKET_NOISE_RE = re.compile(
    r"[\(\[\{]\s*(?:"
    r"official\s+music\s+video|official\s+video|official\s+audio|"
    r"official\s+hd|official\s+4k|official|"
    r"lyric\s+video|lyrics?|audio|video|music\s+video|hd|4k|"
    r"премьера|premiere|клип"
    r")\s*[\)\]\}]",
    re.IGNORECASE,
)

_PIPE_RE = re.compile(r"[|｜]")
_YEAR_RE = re.compile(r"^(?:19|20)\d{2}$")
_WS_RE = re.compile(r"\s+")
_EDGE_JUNK = " ---·•_|/\\\t"


def read_tags(path: str) -> tuple[str, str]:
    """Прочитать ``(artist, title)`` из stream-тегов файла через ``ffprobe``.

    Ошибки (нет файла, нет ``ffprobe``, таймаут, битый JSON) не поднимаем -
    возвращаем ``("", "")``. Метаданные YouTube-файлов ``.ogg`` лежат в
    stream-тегах, а не format-тегах, поэтому запрашиваем ``stream_tags``.
    """
    cmd = [
        "ffprobe", "-v", "error",
        "-select_streams", "a:0",
        "-show_entries", "stream_tags=artist,title",
        "-of", "json",
        str(path),
    ]
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=_FFPROBE_TIMEOUT,
            check=False,
        )
        if proc.returncode != 0:
            return "", ""
        data = json.loads(proc.stdout.decode("utf-8", "replace") or "{}")
    except Exception:  # noqa: BLE001 - внешний процесс/JSON/таймаут
        return "", ""

    streams = data.get("streams") or []
    tags = {}
    for stream in streams:
        tags = stream.get("tags") or {}
        if tags:
            break
    artist = str(tags.get("artist") or "").strip()
    title = str(tags.get("title") or "").strip()
    return artist, title


def _normalize_segment(seg: str) -> str:
    """Сегмент к сравнимому виду: без скобок/пунктуации, нижний регистр."""
    text = seg.strip().strip("()[]{}").strip().lower()
    text = re.sub(r"[^\w\s]+", " ", text)
    return _WS_RE.sub(" ", text).strip()


def _is_noise_segment(seg: str) -> bool:
    """Является ли сегмент целиком «шумом» YouTube (Official Video, год и т.п.)."""
    norm = _normalize_segment(seg)
    return bool(norm) and norm in _NOISE_PHRASES


def clean_title(text: str) -> str:
    """Консервативно убрать YouTube-шум из *названия* песни.

    Убираем шумовые pipe-сегменты (``| Official Video |``, ``｜ … ｜``) и
    отдельные годы, а внутри сегментов - шумовые скобочные группы
    (``(Official Video)``, ``[Official Audio]``, ``(Lyrics)``, ``(HD)``, ``(4K)``).
    Остальные сегменты сохраняем, лишние пробелы/разделители схлопываем.
    Никогда не обнуляет название: если после чистки пусто - вернём исходное.
    """
    raw = str(text or "").strip()
    if not raw:
        return raw

    kept: list[str] = []
    for part in _PIPE_RE.split(raw):
        seg = part.strip()
        if not seg:
            continue
        if _YEAR_RE.match(seg) or _is_noise_segment(seg):
            continue
        seg = _BRACKET_NOISE_RE.sub(" ", seg)
        seg = _WS_RE.sub(" ", seg).strip(_EDGE_JUNK).strip()
        if seg and not _is_noise_segment(seg):
            kept.append(seg)

    result = _WS_RE.sub(" ", " ".join(kept)).strip(_EDGE_JUNK).strip()
    return result or raw


def resolve(
    name_or_path: str,
    *,
    tag_artist: str = "",
    tag_title: str = "",
    db_artist: str = "",
    db_title: str = "",
) -> tuple[str, str]:
    """Вывести ``(artist, title)`` двумя путями.

    Приоритет (по убыванию):

    * artist с разделителем « - » в имени: ``db_artist or split_artist or tag_artist``;
    * artist без разделителя: ``db_artist or tag_artist``;
    * title: явный ``db_title`` (уже чистый) в обоих путях; иначе у пути с
      разделителем - очищенная правая часть, у пути без разделителя -
      ``clean_title(tag_title or base)``.

    Название никогда не пустое: фолбэк - базовое имя файла.
    """
    base = library_util.basename_no_ext(name_or_path)
    db_artist = str(db_artist or "").strip()
    db_title = str(db_title or "").strip()
    tag_artist = str(tag_artist or "").strip()
    tag_title = str(tag_title or "").strip()

    if " - " in base:
        split_artist, rest = base.split(" - ", 1)
        split_artist = split_artist.strip()
        artist = db_artist or split_artist or tag_artist
        title = db_title or clean_title(rest)
    else:
        artist = db_artist or tag_artist
        title = db_title or clean_title(tag_title or base)

    return artist, title or base


#: In-process кэш ``(abspath, mtime_ns, size) -> (artist, title)``.
_CACHE: dict[tuple[str, int, int], tuple[str, str]] = {}

#: Дисковый кэш тегов (JSON между рестартами); ``None`` - выключен.
_DISK_PATH: str | None = None

#: Сколько новых записей накопить до сброса дискового кэша.
_DISK_SAVE_EVERY = 200

#: Накоплено новых записей с последнего сброса.
_DISK_PENDING = 0

#: Сериализует запись дискового кэша.
_DISK_LOCK = threading.Lock()


def _disk_key(key: tuple[str, int, int]) -> str:
    """Ключ кэша в виде строки для JSON: ``path|mtime_ns|size``."""
    path, mtime, size = key
    return f"{path}|{mtime}|{size}"


def _disk_parse(raw: object) -> tuple[str, int, int] | None:
    """Разобрать строковый ключ обратно (мусор → ``None``)."""
    head, sep, size_s = str(raw).rpartition("|")
    if not sep:
        return None
    path, sep, mtime_s = head.rpartition("|")
    if not sep:
        return None
    try:
        return path, int(mtime_s), int(size_s)
    except ValueError:
        return None


def configure_cache(path: str | None) -> None:
    """Подключить дисковый кэш тегов; ``None`` - только память.

    ``ffprobe`` на один файл стоит ~150 мс (в основном запуск процесса), поэтому
    полная библиотека без кэша собирается минутами. Кэш переживает рестарт:
    читаем его один раз при старте, пишем порциями (см. :func:`_touch_disk`).
    """
    global _DISK_PATH
    _DISK_PATH = str(path) if path else None
    if not _DISK_PATH:
        return
    try:
        with open(_DISK_PATH, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return
    if not isinstance(raw, dict):
        return
    for key_s, value in raw.items():
        if not isinstance(value, list) or len(value) != 2:
            continue
        key = _disk_parse(key_s)
        if key is None:
            continue
        _CACHE.setdefault(key, (str(value[0]), str(value[1])))


def save_cache() -> None:
    """Атомарно записать дисковый кэш (``.tmp`` + ``os.replace``); не бросает."""
    path = _DISK_PATH
    if not path:
        return
    try:
        with _DISK_LOCK:
            payload = {_disk_key(k): [v[0], v[1]] for k, v in list(_CACHE.items())}
        folder = os.path.dirname(path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError:
        pass


def _touch_disk() -> None:
    """Новая запись в кэш: раз в ``_DISK_SAVE_EVERY`` штук сбрасываем на диск."""
    global _DISK_PENDING
    if not _DISK_PATH:
        return
    _DISK_PENDING += 1
    if _DISK_PENDING >= _DISK_SAVE_EVERY:
        _DISK_PENDING = 0
        save_cache()


def resolve_file(path: str) -> tuple[str, str]:
    """``resolve`` для реального файла: теги через :func:`read_tags` + кэш.

    Кэш по ``(abspath, mtime, size)`` защищает от повторного ``ffprobe`` при
    частых запросах списка библиотеки; при включённом дисковом кэше
    (:func:`configure_cache`) результат переживает рестарт процесса.
    """
    key = None
    try:
        st = os.stat(path)
        key = (os.path.abspath(path), st.st_mtime_ns, st.st_size)
        cached = _CACHE.get(key)
        if cached is not None:
            return cached
    except OSError:
        key = None

    # Имя файла с разделителем « - » уже даёт и исполнителя, и название -
    # ``resolve`` в этой ветке теги ИГНОРИРУЕТ, поэтому ``ffprobe`` (≈150 мс
    # на запуск процесса!) не нужен вовсе. Без этой ветки список библиотеки
    # собирался минутами и грел Pi.
    if " - " in library_util.basename_no_ext(path):
        return resolve(path)

    tag_artist, tag_title = read_tags(path)
    result = resolve(path, tag_artist=tag_artist, tag_title=tag_title)
    if key is not None:
        _CACHE[key] = result
        _touch_disk()
    return result
