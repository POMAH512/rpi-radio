"""Единый каталог медиафайлов: SD-стейджинг и SSD-архив.

Файлы живут в двух корнях: библиотека-стейджинг на SD (``cfg.paths.library``)
и архив на SSD (``bcfg.archive_dir``). Ночная выкладка переносит треки
SD → SSD, а пользователь может удалить файл мимо приложения, поэтому индекс
не считается истиной: записи проверяются на диске и «самолечатся» при
обращении.

Индекс — один JSON ``<cfg.paths.data>/media_index.json``::

    {"schema": 1, "built_at": 1.0, "roots": {"sd": "...", "ssd": "..."},
     "entries": [{"key": "Artist - Song.ogg", "root": "sd", "name": ...,
                  "stem": ..., "norm": ..., "size": 1, "mtime": 1,
                  "bitrate": None}]}

``key`` — путь внутри своего корня в posix-форме. Одинаковый ``key`` может
встречаться в обоих корнях (двойники): при поиске SSD предпочтительнее.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import threading
import time
from typing import Any

from . import titles
from .config import Config
from .library_util import AUDIO_EXTS

log = logging.getLogger(__name__)

#: Текущая версия формата индекса.
SCHEMA = 1

#: Сериализует чтение-изменение-запись индекса.
_LOCK = threading.RLock()

#: Сколько ключей упоминать в INFO-логе.
_LOG_KEYS = 5

#: root-имя -> источник для плеера.
_SOURCES = {"ssd": "disk", "sd": "internal"}

#: Приоритет корней при дедупе по norm: SSD-архив — master.
_ROOT_RANK = {"ssd": 0, "sd": 1}

#: Приоритет форматов при дедупе по norm: сначала то, что браузер играет наверняка.
_EXT_RANK = {
    ext: i
    for i, ext in enumerate((".ogg", ".mp3", ".m4a", ".aac", ".opus", ".flac", ".wav"))
}


def index_path(cfg: Config) -> str:
    """Путь к файлу индекса: ``<cfg.paths.data>/media_index.json``."""
    return os.path.join(str(cfg.paths.data), "media_index.json")


def _empty() -> dict:
    """Пустой скелет индекса."""
    return {"schema": SCHEMA, "built_at": 0.0, "roots": {}, "entries": []}


def _audio_exts() -> tuple[str, ...]:
    """Допустимые аудио-расширения (весь набор проекта, а не только ``.ogg``)."""
    raw: Any = AUDIO_EXTS
    if isinstance(raw, str):
        return (raw.lower(),)
    return tuple(str(ext).lower() for ext in raw)


def _is_audio(name: str) -> bool:
    """Похоже ли имя на аудиофайл."""
    low = str(name or "").lower()
    return bool(low) and low.endswith(_audio_exts())


def _norm_key(key: str) -> str:
    """Ключ в posix-форме без ведущего ``./``."""
    out = str(key or "").replace("\\", "/")
    while out.startswith("./"):
        out = out[2:]
    return out


def _key_variants(key: str) -> set[str]:
    """Варианты ключа для сопоставления: как есть и нормализованный."""
    return {str(key or "").replace("\\", "/"), _norm_key(key)}


def _sd_root(cfg: Config) -> str:
    """Корень SD-стейджинга (пустая строка, если не задан)."""
    paths = getattr(cfg, "paths", None)
    return str(getattr(paths, "library", "") or "")


def _ssd_root(bcfg: Any) -> str:
    """Корень SSD-архива (пустая строка, если не задан)."""
    return str(getattr(bcfg, "archive_dir", "") or "")


def _root_paths(cfg: Config, bcfg: Any) -> dict[str, str]:
    """Текущие пути корней: ``{"sd": ..., "ssd": ...}`` без пустых."""
    out: dict[str, str] = {}
    sd = _sd_root(cfg)
    ssd = _ssd_root(bcfg)
    if sd:
        out["sd"] = sd
    if ssd:
        out["ssd"] = ssd
    return out


def _inside(path: str, root: str) -> bool:
    """Лежит ли ``path`` внутри ``root`` (по префиксу, без учёта регистра)."""
    p = os.path.normcase(os.path.abspath(path))
    r = os.path.normcase(os.path.abspath(root))
    if not r.endswith(os.sep):
        r += os.sep
    return p.startswith(r)


def _entry(root_name: str, root: str, abs_path: str) -> dict | None:
    """Собрать запись индекса по абсолютному пути или ``None``."""
    try:
        st = os.stat(abs_path)
    except OSError:
        return None
    name = os.path.basename(abs_path)
    stem = os.path.splitext(name)[0]
    norm = titles.normalize_title(stem)
    if not norm:
        return None
    key = os.path.relpath(abs_path, root).replace(os.sep, "/")
    return {
        "key": key,
        "root": root_name,
        "name": name,
        "stem": stem,
        "norm": norm,
        "size": int(st.st_size),
        "mtime": int(st.st_mtime),
        "bitrate": None,
    }


def _entry_key(entry: dict) -> str:
    """Нормализованный ключ записи (для сравнения)."""
    return _norm_key(str(entry.get("key") or ""))


def _join_key(root: str, key: str) -> str:
    """Собрать путь из корня и posix-ключа (родные разделители ОС)."""
    parts = [p for p in _norm_key(key).split("/") if p]
    return os.path.join(root, *parts) if parts else root


def _entry_abs(entry: dict, roots: dict[str, str], data: dict) -> str | None:
    """Абсолютный путь записи или ``None``, если корень неизвестен."""
    root_name = str(entry.get("root") or "")
    root = roots.get(root_name)
    if not root:
        root = str((data.get("roots") or {}).get(root_name) or "")
    if not root:
        return None
    return _join_key(root, _entry_key(entry))


def _source(root_name: Any) -> str:
    """Источник плеера для root-имени: ``disk`` или ``internal``."""
    return _SOURCES.get(str(root_name or ""), "internal")


#: Кэш разобранного индекса: путь -> (mtime, size, данные).
#:
#: Индекс на живой библиотеке — мегабайты JSON, а читается он на КАЖДЫЙ запрос
#: трека/очереди. Без кэша это парсинг мегабайтов на каждое открытие аудио.
#: ``load`` отдаёт разделяемый объект: его НЕЛЬЗЯ мутировать — для изменений есть
#: :func:`_mutable`.
_CACHE: dict[str, tuple[float, int, dict]] = {}


def _mutable(cfg: Config) -> dict:
    """Глубокая копия индекса для чтения-изменения-записи."""
    return copy.deepcopy(load(cfg))


def load(cfg: Config) -> dict:
    """Прочитать индекс (с кэшем по mtime/size); при ошибке — пустой скелет.

    Возвращаемый словарь разделяемый и доступен только для чтения. Нужны
    изменения — :func:`_mutable` и :func:`save`.
    """
    path = index_path(cfg)
    try:
        st = os.stat(path)
    except OSError:
        log.debug("media_index: нет файла %s", path)
        return _empty()
    cached = _CACHE.get(path)
    if cached is not None and cached[0] == st.st_mtime and cached[1] == st.st_size:
        return cached[2]
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        log.debug("media_index: не читается %s: %s", path, exc)
        return _empty()
    if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
        log.debug("media_index: неверная структура %s", path)
        return _empty()
    if not isinstance(data.get("roots"), dict):
        data["roots"] = {}
    data.setdefault("schema", SCHEMA)
    data.setdefault("built_at", 0.0)
    data["entries"] = [e for e in data["entries"] if isinstance(e, dict)]
    _CACHE[path] = (st.st_mtime, st.st_size, data)
    return data


def save(cfg: Config, data: dict) -> None:
    """Атомарно записать индекс (``.tmp`` + ``os.replace``); не бросает."""
    path = index_path(cfg)
    with _LOCK:
        try:
            folder = os.path.dirname(path)
            if folder:
                os.makedirs(folder, exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=1)
            os.replace(tmp, path)
        except Exception as exc:  # noqa: BLE001 - индекс не должен ронять канал
            log.exception("media_index: не удалось сохранить индекс: %s", exc)
            return
        # Кэш сразу отражает записанное: иначе следующий lookup подхватит
        # старую копию по mtime (в пределах одной секунды mtime мог не измениться).
        try:
            st = os.stat(path)
            _CACHE[path] = (st.st_mtime, st.st_size, data)
        except OSError:
            _CACHE.pop(path, None)
        # Записи изменились — карту ключей пересоберём при следующем поиске.
        _BYKEY.pop(path, None)


def _scan(root_name: str, root: str, *, recursive: bool) -> list[dict]:
    """Собрать аудио-записи корня (SSD — рекурсивно, SD — верхний уровень)."""
    out: list[dict] = []
    if not root or not os.path.isdir(root):
        return out
    if recursive:
        for dirpath, _dirs, files in os.walk(root):
            for name in files:
                if not _is_audio(name):
                    continue
                entry = _entry(root_name, root, os.path.join(dirpath, name))
                if entry:
                    out.append(entry)
    else:
        try:
            names = os.listdir(root)
        except OSError as exc:
            log.debug("media_index: не читается каталог %s: %s", root, exc)
            return out
        for name in names:
            if not _is_audio(name):
                continue
            abs_path = os.path.join(root, name)
            if not os.path.isfile(abs_path):
                continue
            entry = _entry(root_name, root, abs_path)
            if entry:
                out.append(entry)
    out.sort(key=lambda e: e["key"])
    return out


def sync(cfg: Config, bcfg: Any) -> dict:
    """Полностью перестроить индекс по диску и сохранить его."""
    with _LOCK:
        roots: dict[str, str] = {}
        entries: list[dict] = []
        for root_name, root, recursive in (
            ("ssd", _ssd_root(bcfg), True),
            ("sd", _sd_root(cfg), False),
        ):
            if not root or not os.path.isdir(root):
                log.debug("media_index: корень %s недоступен: %r", root_name, root)
                continue
            roots[root_name] = root
            entries.extend(_scan(root_name, root, recursive=recursive))
        data = {
            "schema": SCHEMA,
            "built_at": time.time(),
            "roots": roots,
            "entries": entries,
        }
        save(cfg, data)
    log.info(
        "media_index: индекс перестроен, записей %d (sd %d, ssd %d)",
        len(entries),
        sum(1 for e in entries if e["root"] == "sd"),
        sum(1 for e in entries if e["root"] == "ssd"),
    )
    return data


#: Карта ``key -> записи`` по пути индекса: поиск по ключу за O(1).
#:
#: Раньше ``lookup`` обходил ВСЕ записи (7700+) на каждый вызов — при сборке
#: списка Библиотеки это давало десятки секунд.
_BYKEY: dict[str, dict[str, list[dict]]] = {}


def _by_key(cfg: Config, entries: list[dict]) -> dict[str, list[dict]]:
    """Карта ``key -> записи`` (SSD раньше SD); строится один раз на индекс."""
    path = index_path(cfg)
    idx = _BYKEY.get(path)
    if idx is not None:
        return idx
    idx = {}
    for entry in entries:
        idx.setdefault(_entry_key(entry), []).append(entry)
    for bucket in idx.values():
        bucket.sort(key=lambda e: 0 if e.get("root") == "ssd" else 1)
    _BYKEY[path] = idx
    return idx


def _candidates(cfg: Config, data: dict, keys: set[str]) -> list[dict]:
    """Записи с нужным ключом; SSD раньше SD, внутри — порядок индекса."""
    idx = _by_key(cfg, data.get("entries") or [])
    hits: list[dict] = []
    for key in keys:
        hits.extend(idx.get(_norm_key(key), ()))
    hits.sort(key=lambda e: 0 if e.get("root") == "ssd" else 1)
    return hits


def _drop_dead(cfg: Config, data: dict, dead: list[dict]) -> None:
    """Убрать исчезнувшие записи из индекса и сохранить его (без мутации входа).

    ``data`` может быть разделяемым кэшем из :func:`load` — поэтому правим
    копию, а не исходный словарь.
    """
    if not dead:
        return
    dead_ids = {id(e) for e in dead}
    pruned = dict(data)
    pruned["entries"] = [
        e for e in data.get("entries", []) if id(e) not in dead_ids
    ]
    save(cfg, pruned)


def _resolve(
    cfg: Config, bcfg: Any, data: dict, candidates: list[dict]
) -> tuple[str, str] | None:
    """Первый живой кандидат с самолечением исчезнувших записей."""
    roots = _root_paths(cfg, bcfg)
    dead: list[dict] = []
    found: tuple[str, str] | None = None
    for entry in candidates:
        path = _entry_abs(entry, roots, data)
        if path and os.path.isfile(path):
            found = (path, _source(entry.get("root")))
            break
        dead.append(entry)
        log.info("media_index: пропал файл %s", path or entry.get("key"))
    _drop_dead(cfg, data, dead)
    return found


def lookup(cfg: Config, bcfg: Any, key: str) -> tuple[str, str] | None:
    """Найти трек по ключу: ``(abs_path, "disk"|"internal")`` или ``None``."""
    norm = _norm_key(key)
    if not norm:
        return None
    data = load(cfg)
    found = _resolve(cfg, bcfg, data, _candidates(cfg, data, _key_variants(key)))
    if found:
        return found
    roots = _root_paths(cfg, bcfg)
    for root_name in ("ssd", "sd"):
        root = roots.get(root_name)
        if not root:
            continue
        path = _join_key(root, norm)
        if os.path.isfile(path):
            add(cfg, bcfg, path)
            log.debug("media_index: добавлен по запросу ключа %s", norm)
            return path, _source(root_name)
    return None


def resolve_by_title(cfg: Config, bcfg: Any, title: str) -> tuple[str, str] | None:
    """Найти трек по нормализованному названию (SSD, затем первый по ключу)."""
    norm = titles.normalize_title(title or "")
    if not norm:
        return None
    data = load(cfg)
    hits = [e for e in data["entries"] if str(e.get("norm") or "") == norm]
    hits.sort(
        key=lambda e: (0 if e.get("root") == "ssd" else 1, str(e.get("key") or ""))
    )
    return _resolve(cfg, bcfg, data, hits)


def match_query_keys(
    cfg: Config, query: str, limit: int = 5, exclude_norms=()
) -> list[str]:
    """Ключи трекей каталога под текст заказа (тиры как ``match_library`` 8081).

    Точное равенство норм → вхождение запроса подстрокой → наличие всех токенов
    запроса. Отличия от :func:`titles.match_library` продиктованы заказом:
    форматы — весь ``AUDIO_EXTS`` (каталог видит и SSD-архив), токены сравниваются
    со свёрткой э/ё→е и разрезом «буквы/цифры» (``ак47`` ≡ ``ак 47``). Дубли по
    ``norm`` схлопываются: остаётся запись SSD-first с самым «играбельным»
    форматом. Индекс берём как есть (без пересборки): заказ не должен ходить
    по диску. Пустой запрос/каталог → ``[]``.

    :param query: текст заказа пользователя.
    :param limit: сколько находок вернуть (``ORDER_LOCAL_MAX`` = 5, как 8081).
    :param exclude_norms: нормы, которые не подставлять (уже в голове очереди).
    """
    q = titles.normalize_title(query)
    if not q or limit <= 0:
        return []
    skip = {str(n) for n in exclude_norms if n}
    q_toks = titles.alnum_tokens(q)
    exact: list[dict] = []
    substr: list[dict] = []
    tokens: list[dict] = []
    for entry in load(cfg).get("entries", []):
        norm = str(entry.get("norm") or "")
        if not norm or norm in skip:
            continue
        if norm == q:
            exact.append(entry)
        elif q in norm:
            substr.append(entry)
        elif q_toks and all(t in titles.fold_norm(norm) for t in q_toks):
            tokens.append(entry)

    def _rank(entry: dict) -> tuple:
        key = _entry_key(entry)
        ext = os.path.splitext(key)[1].lower()
        return (_ROOT_RANK.get(str(entry.get("root")), 9), _EXT_RANK.get(ext, 9), key)

    out: list[str] = []
    for bucket in (exact, substr, tokens):
        # Дедуп по norm внутри тира: лучшая запись — SSD и «играбельный» формат.
        best: dict[str, tuple[tuple, dict]] = {}
        for entry in bucket:
            norm = str(entry.get("norm") or "")
            rank = _rank(entry)
            if norm not in best or rank < best[norm][0]:
                best[norm] = (rank, entry)
        out.extend(_entry_key(entry) for _rank_v, entry in best.values())
        if len(out) >= limit:
            break
    return out[:limit]


def known_titles(cfg: Config) -> list[str]:
    """Отсортированные уникальные stem'ы (payload ``known.txt``)."""
    data = load(cfg)
    by_norm: dict[str, str] = {}
    for entry in data["entries"]:
        norm = str(entry.get("norm") or "")
        stem = str(entry.get("stem") or "").strip()
        if not norm or not stem or norm in by_norm:
            continue
        by_norm[norm] = stem
    return sorted(set(by_norm.values()))


def keys(cfg: Config) -> list[str]:
    """Ключи всех треков каталога (posix relpath), SSD-first, без повторов.

    Это «Библиотека» для UI: ключ самодостаточен (в нём есть подпапки), поэтому
    резолв не зависит от совпадения basename'ов.
    """
    data = load(cfg)
    out: list[str] = []
    seen: set[str] = set()
    for root_name in ("ssd", "sd"):
        for entry in data["entries"]:
            if entry.get("root") != root_name:
                continue
            key = _entry_key(entry)
            if not key or key in seen:
                continue
            seen.add(key)
            out.append(key)
    return out


def add(cfg: Config, bcfg: Any, abs_path: str) -> None:
    """Добавить/обновить одну запись по абсолютному пути."""
    if not abs_path:
        return
    path = os.path.abspath(str(abs_path))
    root_name = ""
    root = ""
    for name, candidate in (("sd", _sd_root(cfg)), ("ssd", _ssd_root(bcfg))):
        if candidate and _inside(path, candidate):
            root_name, root = name, os.path.abspath(candidate)
            break
    if not root_name:
        log.debug("media_index: путь вне корней, пропуск: %s", path)
        return
    if not _is_audio(path) or not os.path.isfile(path):
        return
    entry = _entry(root_name, root, path)
    if entry is None:
        return
    with _LOCK:
        data = _mutable(cfg)
        kept = [
            e
            for e in data["entries"]
            if not (e.get("root") == root_name and _entry_key(e) == entry["key"])
        ]
        kept.append(entry)
        data["entries"] = kept
        data["roots"][root_name] = root
        save(cfg, data)


def remove(cfg: Config, key: str) -> int:
    """Убрать все записи с этим ключом (оба корня); вернуть их число."""
    want = _key_variants(key)
    if not _norm_key(key):
        return 0
    with _LOCK:
        data = _mutable(cfg)
        kept = [e for e in data["entries"] if _entry_key(e) not in want]
        removed = len(data["entries"]) - len(kept)
        if removed:
            data["entries"] = kept
            save(cfg, data)
    return removed


def prune(cfg: Config, bcfg: Any) -> list[str]:
    """Вычистить записи, чьих файлов больше нет; вернуть их ключи."""
    with _LOCK:
        data = _mutable(cfg)
        roots = _root_paths(cfg, bcfg)
        kept: list[dict] = []
        removed: list[str] = []
        for entry in data["entries"]:
            path = _entry_abs(entry, roots, data)
            if path and os.path.isfile(path):
                kept.append(entry)
            else:
                removed.append(_entry_key(entry))
        if removed:
            data["entries"] = kept
            save(cfg, data)
    if removed:
        shown = ", ".join(removed[:_LOG_KEYS])
        tail = " …" if len(removed) > _LOG_KEYS else ""
        log.info(
            "media_index: вычищено исчезнувших записей %d: %s%s",
            len(removed),
            shown,
            tail,
        )
    return removed


def stats(cfg: Config) -> dict:
    """Сводка по индексу: всего записей, по корням, возраст."""
    data = load(cfg)
    sd = sum(1 for e in data["entries"] if e.get("root") == "sd")
    ssd = sum(1 for e in data["entries"] if e.get("root") == "ssd")
    try:
        built_at = float(data.get("built_at") or 0.0)
    except (TypeError, ValueError):
        built_at = 0.0
    age_s = max(0.0, time.time() - built_at) if built_at else None
    return {
        "entries": len(data["entries"]),
        "sd": sd,
        "ssd": ssd,
        "built_at": built_at,
        "age_s": age_s,
    }
