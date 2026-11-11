"""Клиентский индекс «норма названия → ``video_id``» (контракт v2 манифеста).

Сервер (`youtubot`) понимает ``known.txt`` двух видов: старый (просто нормы, по
одной на строку) и v2 — с первой строкой-маркером ``#v2``, где строка выглядит
как ``video_id|норма``. Маркер говорит серверу, что клиент умеет манифест с
``video_id``/длительностью: тогда в ``playlist.txt`` идёт **вся** выборка (а не
только реально скачанное), для имеющихся пунктов — с подсказкой «норма
локального файла», и дедуп делается по ``video_id``.

Зачем индекс: названия в миксе YouTube приходят локализованными
(``Grigory Leps - Waterfall``), а файл yt-dlp сохраняет с оригинальным титулом
(``Григорий Лепс - Водопадом``) — строками их не свести. Как только сервер
прислал ``id``, запоминаем связку «норма локального файла → id» и дальше
отсекаем трек по id.

Хранилище — ``<paths.data>/known_ids.json`` (``{"норма": "videoId"}``), запись
атомарная (``.tmp`` + ``os.replace``). Битый/отсутствующий файл читается как
пустой индекс: индекс вспомогательный и не должен ломать забор музыки.
"""

from __future__ import annotations

import json
import logging
import os
from . import library_util, titles
from .config import Config

log = logging.getLogger(__name__)

#: Имя файла индекса в каталоге данных.
KNOWN_IDS_FILENAME = "known_ids.json"

#: Маркер версии контракта — ПЕРВАЯ строка ``known.txt``.
KNOWN_V2_MARKER = "#v2"

#: Потолок размера индекса: старые связки вытесняются (файл не должен расти вечно).
MAX_ENTRIES = 20000

#: Минимальная длина нормы для ``known.txt``. Более короткие — мусор (одинокие
#: цифры/буквы из имён файлов вроде ``3.mp3``): серверный ``is_known``/
#: ``known_norm`` делает ``k in n``, и норма ``3`` «подходит» любому треку с
#: цифрой 3 — сервер не качает трек, а в манифест кладёт подсказку на
#: посторонний файл (живой случай 11.11.2026: «Город 312 — Фонари» при
#: подсказке ``3``).
MIN_KNOWN_NORM = 4


def known_ids_path(cfg: Config) -> str:
    """Путь к файлу индекса (``<data>/known_ids.json``)."""
    return os.path.join(cfg.paths.data, KNOWN_IDS_FILENAME)


def load(cfg: Config) -> dict[str, str]:
    """Индекс ``{норма названия: video_id}``; при ошибке/отсутствии — пусто."""
    try:
        with open(known_ids_path(cfg), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        str(key): str(value)
        for key, value in data.items()
        if str(key).strip() and str(value).strip()
    }


def _save(cfg: Config, ids: dict[str, str]) -> None:
    """Атомарно сохранить индекс (``.tmp`` + ``os.replace``); не бросает."""
    path = known_ids_path(cfg)
    try:
        folder = os.path.dirname(path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(ids, fh, ensure_ascii=False, sort_keys=True)
        os.replace(tmp, path)
    except OSError:
        log.debug("known_ids: не удалось сохранить индекс", exc_info=True)


def record(cfg: Config, name: str, video_id: str) -> None:
    """Связать локальный файл с ``video_id`` (дедуп по id на сервере).

    ``name`` — имя файла (можно с расширением и каталогом): норма считается от
    имени без каталога и аудио-расширения (``library_util.basename_no_ext``).
    Пустой ``id``/пустая норма — no-op. Если связка уже такая же, файл не
    перезаписываем (на каждый такт лишней записи не нужно).
    Размер ограничен :data:`MAX_ENTRIES` (вытесняются самые старые записи).
    """
    video_id = str(video_id or "").strip()
    if not video_id:
        return
    stem = library_util.basename_no_ext(str(name or ""))
    if not stem:
        return
    norm = titles.normalize_title(stem)
    if not norm:
        return
    ids = load(cfg)
    if ids.get(norm) == video_id:
        return
    ids[norm] = video_id
    if len(ids) > MAX_ENTRIES:
        # dict сохраняет порядок вставки: оставляем самые свежие записи.
        ids = dict(list(ids.items())[-MAX_ENTRIES:])
    _save(cfg, ids)


def snapshot_lines(cfg: Config, names: list[str]) -> list[str]:
    """Строки ``known.txt`` v2: маркер ``#v2`` + ``id|норма`` (или просто норма).

    Маркер присутствует ВСЕГДА: иначе сервер ответит старым (v1) манифестом —
    только реально скачанными именами, без ``id`` и без подсказок «это уже есть
    у клиента». Пока индекс пуст, строки идут как раньше (только норма).

    Имена с пустой нормализованной формой пропускаем: серверный ``is_known``
    делает ``k in n`` → ``"" in n`` = True для любого длинного названия и счёл
    бы «известным» ВСЁ (сервер ничего не качает, волна вырождается). По той же
    причине отбрасываем слишком короткие нормы (:data:`MIN_KNOWN_NORM`): норма
    ``3`` — подстрока почти любого названия с цифрой 3.

    ВАЖНО (11.11.2026): канон нормализации НЕ идемпотентен, а сервер
    нормализует каждую строку ``known.txt`` ещё раз (``load_known``). Пример:
    файл ``music (2).mp3`` → норма ``music 2``, а повторная нормализация даёт
    ``2`` — и такая норма «входит» в любое название с цифрой 2 (сервер не
    качал трек и присылал подсказку на чужой файл). Поэтому выкладываем только
    УСТОЙЧИВЫЕ формы: если повторная нормализация меняет строку — пропускаем.
    """
    ids = load(cfg)
    lines = [KNOWN_V2_MARKER]
    seen: set[str] = set()
    for name in names:
        norm = titles.normalize_title(library_util.basename_no_ext(str(name or "")))
        if len(norm) < MIN_KNOWN_NORM or norm in seen:
            continue
        if titles.normalize_title(norm) != norm:
            continue
        seen.add(norm)
        video_id = ids.get(norm, "")
        lines.append(f"{video_id}|{norm}" if video_id else norm)
    return lines
