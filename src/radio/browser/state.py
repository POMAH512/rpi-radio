"""Состояние браузерного канала: своя очередь + свой курсор волны.

Однопользовательский режим (как раньше) живёт в ``data/browser_state.json``.
В многопользовательском режиме у каждой сессии ``sid`` - свой файл
``data/browser_sessions/<sid>.json``; ``"public"`` всегда указывает на легаси-файл
(обратная совместимость: запросы без ``sid`` работают как раньше).

Структура файла::

    {
      "queue": ["track1.ogg", ...],   # локальные треки браузера в порядке игры
      "sig": "<hash>",                # подпись манифеста (playlist.txt)
      "titles": ["..."],              # названия текущей волны
      "cursor": 2,                    # сколько пунктов волны уже забрано
      "pending": false,               # «Загружаю волну…»
      "until": 0.0,                   # TTL pending
      "stall_since": null,            # упёрлись в недоступный пункт
      "seed": "Last Track",           # последний трек (заказ волны при пустой очереди)
      "last_seen": 1712345678.9,      # активность ПОЛЬЗОВАТЕЛЯ (epoch, см. touch)
      "wave_ids": {"норма": "videoId"},   # контракт v2: id пунктов манифеста
      "wave_hints": {"норма": "норма локального файла"},   # «пункт уже на диске»
      "played": {"норма": 1712345678.9},   # история прослушиваний (антиповтор)
      "last_head": "track1.ogg"       # голова очереди, уже отмеченная в played
    }

``last_seen`` - единственный признак «пользователь здесь»: его обновляет только
:func:`touch` (HTTP-контекст/действия пользователя). Служебные записи фетчера
(pending/волна/очередь/сид) поле НЕ трогают, иначе окно активности никогда не
истекало бы и спящая сессия вечно держала SFTP.

``wave_ids``/``wave_hints`` пишутся только при СМЕНЕ волны (``_set_wave``), поэтому
подсказки не «протекают» из прошлого манифеста в новый/локальный. ``played`` -
история для окна антиповтора (:func:`note_played`/:func:`note_head`): пункт,
звучавший последние ``browser.repeat_guard_minutes``, повторно не ставится.

Хранилище - за границей ``state_backend`` (по умолчанию
:class:`~.state_backend.JsonBackend`): файл на сессию, атомарная запись. Тесты
подменяют бэкенд на :class:`~.state_backend.InMemoryBackend` через
:func:`set_backend`.
"""

from __future__ import annotations

import json
import logging
import os
import time
from contextlib import AbstractContextManager

from .. import titles, wave_store
from ..config import Config
from ..library_util import AUDIO_EXTS, basename_no_ext, is_audio
from .state_backend import (
    FILE_LOCK,
    JsonBackend,
    SessionBackend,
    safe_sid,
    session_path,
    sessions_dir,
)

log = logging.getLogger(__name__)

#: Лок health-файлов: тот же объект, что у файлового бэкенда (как прежний
#: единый ``_LOCK``). Сессионные read-modify-write идут через ``backend.lock``.
_LOCK = FILE_LOCK

#: Явный override бэкенда (тесты): см. :func:`set_backend`/:func:`reset_backend`.
_backend: SessionBackend | None = None
#: Кэш файлового бэкенда: ``(cfg.paths.data, backend)``.
_backend_cfg: tuple[str, SessionBackend] | None = None


def set_backend(backend: SessionBackend | None) -> None:
    """Подменить бэкенд хранения сессий (для тестов).

    ``None`` - снять override (эквивалент :func:`reset_backend`). Экземпляр
    отдаётся как есть, поэтому его состояние живёт между вызовами.
    """
    global _backend
    _backend = backend


def reset_backend() -> None:
    """Вернуть файловый бэкенд по умолчанию (сбросить override и кэш)."""
    global _backend, _backend_cfg
    _backend = None
    _backend_cfg = None


def _get_backend(cfg: Config) -> SessionBackend:
    """Бэкенд сессий: явный override, иначе кэшированный ``JsonBackend``.

    Кэш - по ``cfg.paths.data``: у всех вызовов с одним каталогом данных один
    и тот же объект (и его лок).
    """
    global _backend_cfg
    if _backend is not None:
        return _backend
    data_dir = cfg.paths.data
    if _backend_cfg is None or _backend_cfg[0] != data_dir:
        _backend_cfg = (data_dir, JsonBackend(cfg))
    return _backend_cfg[1]


def _lock(cfg: Config) -> AbstractContextManager[bool]:
    """Лок бэкенда для read-modify-write последовательностей."""
    return _get_backend(cfg).lock


def _sessions_dir(cfg: Config) -> str:
    return sessions_dir(cfg)


def _path(cfg: Config, sid: str = "public") -> str:
    return session_path(cfg, sid)


def _load(cfg: Config, sid: str = "public") -> dict:
    """Совместимость: чтение состояния через бэкенд (``{}`` - нет данных)."""
    return _get_backend(cfg).load(sid)


def _save(cfg: Config, data: dict, sid: str = "public") -> None:
    """Совместимость: запись состояния через бэкенд."""
    _get_backend(cfg).save(sid, data)


# --- сессии ---------------------------------------------------------------
def _as_timestamp(value) -> float | None:
    """Привести значение к epoch-времени (``None`` - нет/мусор/отрицательное)."""
    try:
        ts = float(value)
    except (TypeError, ValueError):
        return None
    # NaN/бесконечность/0 - не валидная отметка активности.
    if not ts > 0 or ts == float("inf"):
        return None
    return ts


def touch(cfg: Config, sid: str = "public") -> None:
    """Отметить активность ПОЛЬЗОВАТЕЛЯ (``last_seen`` = сейчас).

    Единственный писатель ``last_seen``. Нет файла - создаём его сразу с
    ``last_seen`` (момент появления пользователя); есть - переписываем поле
    атомарно (mtime тоже обновляется, по нему работает :func:`gc`).

    Служебные записи фетчера (``set_pending``/``set_wave``/``set_queue``/
    ``set_seed``/``set_stall``/``set_download_health``) сюда НЕ ходят, поэтому
    окно ``browser.session_active_seconds`` реально истекает.
    """
    now = time.time()
    with _lock(cfg):
        try:
            data = _load(cfg, sid)
            data["last_seen"] = now
            _save(cfg, data, sid)
        except OSError:
            log.debug("browser state: не удалось обновить сессию %s", sid, exc_info=True)


def last_seen(cfg: Config, sid: str = "public") -> float | None:
    """Момент последней пользовательской активности (``None`` - файла нет).

    Для старых файлов без поля - одноразовая миграция ``last_seen = mtime``
    (НЕ «сейчас»: иначе давно спящая сессия проснулась бы от самого чтения).
    Значение сохраняется в файл, чтобы дальше не зависеть от mtime (его меняют
    и служебные записи).
    """
    data = _load(cfg, sid)
    ts = _as_timestamp(data.get("last_seen"))
    if ts is not None:
        return ts
    mtime = session_mtime(cfg, sid)
    if mtime is None:
        return None
    with _lock(cfg):
        data = _load(cfg, sid)
        ts = _as_timestamp(data.get("last_seen"))
        if ts is None:
            data["last_seen"] = float(mtime)
            _save(cfg, data, sid)
            ts = float(mtime)
    return ts


def list_sessions(cfg: Config) -> list[str]:
    """Список активных сессий: ``"public"`` (если есть легаси-файл) + сессии."""
    out: list[str] = []
    if os.path.isfile(_path(cfg, "public")):
        out.append("public")
    try:
        names = os.listdir(_sessions_dir(cfg))
    except OSError:
        names = []
    stems = sorted(os.path.splitext(n)[0] for n in names if n.endswith(".json"))
    out.extend(stems)
    return out


def session_mtime(cfg: Config, sid: str = "public") -> float | None:
    """mtime файла сессии (``None`` - файла нет/не читается).

    ``public`` живёт в легаси ``data/browser_state.json``, остальные - в
    ``data/browser_sessions/<sid>.json``. Это время ЛЮБОЙ записи файла
    (включая служебные записи фетчера) - для окна активности используйте
    :func:`last_seen`/:func:`is_active`.
    """
    try:
        return os.path.getmtime(_path(cfg, sid))
    except OSError:
        return None


def is_active(cfg: Config, sid: str = "public", max_age: float = 900.0) -> bool:
    """Была ли ПОЛЬЗОВАТЕЛЬСКАЯ активность за последние ``max_age`` секунд.

    Признак - ``last_seen`` (обновляет только :func:`touch` на HTTP-действии
    пользователя), а НЕ mtime: служебные записи фетчера меняют mtime каждые
    ~10-20 с, и по нему сессия никогда не «засыпала» (замер 27.10.2026: один
    залипший sid держал ~190-200 SFTP/ч).

    Файла нет - считаем сессию активной (неизвестность не должна глушить первый
    такт/новую установку). Старый файл без ``last_seen`` мигрирует от mtime.
    ``max_age <= 0`` отключает окно (всегда активно).
    """
    try:
        max_age = float(max_age)
    except (TypeError, ValueError):
        return True
    if max_age <= 0:
        return True
    seen = last_seen(cfg, sid)
    if seen is None:
        return True
    return (time.time() - seen) <= max_age


def _is_empty_data(data: dict) -> bool:
    """Сессия без очереди, волны и pending - фактически пустой огрызок."""
    if not data:
        return True
    if data.get("queue") or data.get("titles"):
        return False
    return not wave_store.pending_get(data)


def is_empty(cfg: Config, sid: str = "public") -> bool:
    """Пустая ли сессия (нет очереди/волны/pending).

    Фетчер такие сессии пропускает (не открывает лишних SFTP-соединений), а GC
    удаляет их раньше общего TTL - см. :func:`gc`.
    """
    return _is_empty_data(_load(cfg, sid))


def gc(cfg: Config, ttl_seconds: float, empty_ttl: float = 3600.0) -> int:
    """Удалить устаревшие файлы сессий. Легаси-файл ``browser_state.json`` не трогаем.

    Файл удаляется, если он не трогали дольше ``ttl_seconds`` ИЛИ если он
    **пустой** (нет очереди/волны/pending) и не тронут дольше ``empty_ttl``
    (пустые огрызки вроде оставшегося от старого устройства ``{}``).
    Возвращает число удалённых файлов.
    """
    d = _sessions_dir(cfg)
    try:
        names = os.listdir(d)
    except OSError:
        return 0
    now = time.time()
    removed = 0
    for name in names:
        if not name.endswith(".json"):
            continue
        path = os.path.join(d, name)
        try:
            age = now - os.path.getmtime(path)
        except OSError:
            continue
        try:
            if age > float(ttl_seconds):
                os.remove(path)
                removed += 1
                continue
            if age > float(empty_ttl):
                try:
                    with open(path, "r", encoding="utf-8") as fh:
                        data = json.load(fh)
                except (OSError, ValueError):
                    data = {}
                if _is_empty_data(data if isinstance(data, dict) else {}):
                    os.remove(path)
                    removed += 1
        except OSError:
            continue
    return removed


# --- очередь --------------------------------------------------------------
def get_queue(cfg: Config, sid: str = "public") -> list[str]:
    return [str(x) for x in (_load(cfg, sid).get("queue") or []) if str(x)]


def add_local(cfg: Config, name: str, sid: str = "public") -> bool:
    """Дописать трек в конец очереди (без дублей). ``True`` - добавили."""
    if not is_audio(name):
        return False
    with _lock(cfg):
        data = _load(cfg, sid)
        queue = [str(x) for x in (data.get("queue") or []) if str(x)]
        if name in queue:
            return False
        queue.append(name)
        data["queue"] = queue
        _save(cfg, data, sid)
        return True


def move_to_front(cfg: Config, name: str, sid: str = "public") -> bool:
    """Поставить трек первым (добавив, если его нет)."""
    if not is_audio(name):
        return False
    with _lock(cfg):
        data = _load(cfg, sid)
        queue = [str(x) for x in (data.get("queue") or []) if str(x)]
        queue = [x for x in queue if x != name]
        queue.insert(0, name)
        data["queue"] = queue
        _save(cfg, data, sid)
        return True


def remove_items(cfg: Config, names: list[str], sid: str = "public") -> int:
    """Убрать перечисленные треки из очереди. Возвращает число удалённых."""
    wanted = {n for n in names if n}
    if not wanted:
        return 0
    with _lock(cfg):
        data = _load(cfg, sid)
        queue = [str(x) for x in (data.get("queue") or []) if str(x)]
        new = [x for x in queue if x not in wanted]
        removed = len(queue) - len(new)
        data["queue"] = new
        _save(cfg, data, sid)
        return removed


def set_queue(cfg: Config, names: list[str], sid: str = "public") -> None:
    with _lock(cfg):
        data = _load(cfg, sid)
        data["queue"] = [str(n) for n in names if str(n)]
        _save(cfg, data, sid)


def apply_order(
    cfg: Config, hits: list[str], keep: int = 2, sid: str = "public"
) -> list[str]:
    """Вставить локальные находки заказа следующими после текущего трека.

    Как ``place_order_now`` канала 8081: голова (играющий трек) остаётся,
    находки идут сразу за ней, за ними - не более ``keep - 1`` прежних треков
    (хвост доберёт волна сервера). Пустая очередь → находки становятся всей
    очередью. Одна транзакция read-modify-write: фетчер не вклинится между
    обрезкой и вставкой. Возвращает новую очередь.
    """
    names = [str(x) for x in hits if str(x)]
    with _lock(cfg):
        data = _load(cfg, sid)
        queue = [str(x) for x in (data.get("queue") or []) if str(x)]
        base = queue[: max(1, int(keep))]
        head, rest = base[:1], base[1:]
        data["queue"] = head + [h for h in names if h not in base] + rest
        _save(cfg, data, sid)
        return list(data["queue"])


# --- сид автопродления ----------------------------------------------------
def get_seed(cfg: Config, sid: str = "public") -> str:
    """Последний запомненный трек (для заказа новой волны, когда очередь пуста)."""
    return str(_load(cfg, sid).get("seed") or "")


def set_seed(cfg: Config, seed: str, sid: str = "public") -> None:
    """Запомнить трек-сид (имя без расширения). Пустое значение игнорируем."""
    seed = str(seed or "").strip()
    if not seed:
        return
    with _lock(cfg):
        data = _load(cfg, sid)
        data["seed"] = seed
        _save(cfg, data, sid)


# --- отложенный пользовательский заказ ------------------------------------
def set_pending_order(cfg: Config, text, sid: str = "public") -> None:
    """Запомнить отложенный заказ (отправим, когда канал сервера безопасен).

    Пустой текст очищает поле. Длина ограничена (200) - это поисковый запрос.
    """
    text = str(text or "").strip()[:200]
    with _lock(cfg):
        data = _load(cfg, sid)
        if text:
            data["pending_order"] = text
        else:
            data.pop("pending_order", None)
        _save(cfg, data, sid)


def get_pending_order(cfg: Config, sid: str = "public") -> str:
    """Отложенный заказ (пустая строка - нет)."""
    return str(_load(cfg, sid).get("pending_order") or "")


def clear_pending_order(cfg: Config, sid: str = "public") -> None:
    """Очистить отложенный заказ (уже отправлен/неактуален)."""
    with _lock(cfg):
        data = _load(cfg, sid)
        data.pop("pending_order", None)
        _save(cfg, data, sid)


# --- здоровье загрузки (сервер vs откат в Библиотеку) ----------------------
#: Здоровье серверной загрузки - ГЛОБАЛЬНОЕ (свойство сервера/YouTube, не сессии).
def _health_path(cfg: Config) -> str:
    return os.path.join(cfg.paths.data, "download_health.json")


def _load_health(cfg: Config) -> dict:
    """Прочитать глобальный файл здоровья (``{}`` если нет/битый)."""
    try:
        with open(_health_path(cfg), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_health(cfg: Config, data: dict) -> None:
    """Атомарно записать глобальный файл здоровья (tmp + ``os.replace``)."""
    path = _health_path(cfg)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError:
        log.debug("browser state: не удалось сохранить download_health", exc_info=True)


def _legacy_health(cfg: Config) -> tuple[float | None, float | None]:
    """Максимумы timestamp'ов из старых PER-SESSION записей (для self-heal)."""
    best_ok: float | None = None
    best_fb: float | None = None

    def _scan(data) -> None:
        nonlocal best_ok, best_fb
        if not isinstance(data, dict):
            return
        ok = data.get("download_last_server_ok")
        fb = data.get("download_last_fallback")
        if ok is not None:
            best_ok = float(ok) if best_ok is None else max(best_ok, float(ok))
        if fb is not None:
            best_fb = float(fb) if best_fb is None else max(best_fb, float(fb))

    _scan(_load(cfg, "public"))
    sessions = _sessions_dir(cfg)
    try:
        names = os.listdir(sessions)
    except OSError:
        names = []
    for name in names:
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(sessions, name), "r", encoding="utf-8") as fh:
                _scan(json.load(fh))
        except (OSError, ValueError):
            continue
    return best_ok, best_fb


def set_download_health(
    cfg: Config,
    sid: str = "public",
    *,
    last_server_ok_ts: float | None = None,
    last_fallback_ts: float | None = None,
) -> None:
    """Отметить последнюю удачную серверную загрузку и/или откат в Библиотеку.

    Здоровье ГЛОБАЛЬНОЕ (скачивание с YouTube - свойство сервера, а не сессии),
    поэтому ``sid`` принимается для совместимости сигнатуры, но в хранилище
    игнорируется. Пишем только переданные ключи (частичное обновление не
    затирает второй).
    """
    # Health - отдельный ГЛОБАЛЬНЫЙ файл, не сессия: лок файлового бэкенда,
    # а не подменяемого (иначе InMemoryBackend «развязал» бы запись файла).
    with _LOCK:
        data = _load_health(cfg)
        if last_server_ok_ts is not None:
            data["download_last_server_ok"] = float(last_server_ok_ts)
        if last_fallback_ts is not None:
            data["download_last_fallback"] = float(last_fallback_ts)
        _save_health(cfg, data)


def get_download_health(
    cfg: Config, sid: str = "public"
) -> tuple[float | None, float | None]:
    """Глобальный ``(download_last_server_ok, download_last_fallback)``.

    Читает общий файл ``data/download_health.json`` (``sid`` игнорируется). Если
    в нём нет обоих значений, один раз «самолечится»: сканирует старые
    per-session файлы и переносит максимальные timestamp'ы в глобальный файл.
    ``None`` - значение отсутствует.
    """
    data = _load_health(cfg)
    ok = data.get("download_last_server_ok")
    fb = data.get("download_last_fallback")
    if ok is None and fb is None:
        with _lock(cfg):
            data = _load_health(cfg)
            ok = data.get("download_last_server_ok")
            fb = data.get("download_last_fallback")
            if ok is None and fb is None:
                lok, lfb = _legacy_health(cfg)
                if lok is not None or lfb is not None:
                    if lok is not None:
                        data["download_last_server_ok"] = float(lok)
                    if lfb is not None:
                        data["download_last_fallback"] = float(lfb)
                    _save_health(cfg, data)
                    ok, fb = lok, lfb
    return (
        float(ok) if ok is not None else None,
        float(fb) if fb is not None else None,
    )


# --- волна ----------------------------------------------------------------
def _clean_map(value) -> dict[str, str]:
    """Словарь строк без пустых ключей/значений (``{}`` - не словарь/нет данных)."""
    if not isinstance(value, dict):
        return {}
    return {
        str(key): str(item)
        for key, item in value.items()
        if str(key).strip() and str(item).strip()
    }


def wave(cfg: Config, sid: str = "public") -> tuple[str, list[str], int, float | None]:
    return wave_store.wave_read(_load(cfg, sid))


def set_wave(
    cfg: Config,
    sig: str,
    titles: list[str],
    sid: str = "public",
    ids: dict[str, str] | None = None,
    hints: dict[str, str] | None = None,
) -> bool:
    """Зафиксировать манифест. ``True`` - это новая волна (sig изменился).

    Вместе с названиями сохраняем метаданные контракта v2 (ТОЛЬКО для новой
    волны): ``ids`` - ``{норма названия: video_id}``, ``hints`` - ``{норма
    названия: норма локального файла}``. Для локальной (диск) волны они пустые -
    поля перезаписываются, поэтому старые подсказки не «протекают» в новую волну.
    """
    with _lock(cfg):
        data = _load(cfg, sid)
        changed = wave_store.wave_set(data, sig, titles)
        if changed:
            data["wave_ids"] = _clean_map(ids)
            data["wave_hints"] = _clean_map(hints)
            _save(cfg, data, sid)
        return changed


def wave_meta(cfg: Config, sid: str = "public") -> tuple[dict[str, str], dict[str, str]]:
    """``(ids, hints)`` текущей волны (контракт v2); нет данных - пустые словари."""
    data = _load(cfg, sid)
    return _clean_map(data.get("wave_ids")), _clean_map(data.get("wave_hints"))


def advance(cfg: Config, n: int = 1, sid: str = "public") -> None:
    with _lock(cfg):
        data = _load(cfg, sid)
        wave_store.wave_advance(data, n)
        _save(cfg, data, sid)


def set_stall(cfg: Config, ts: float | None, sid: str = "public") -> None:
    with _lock(cfg):
        data = _load(cfg, sid)
        wave_store.wave_stall(data, ts)
        _save(cfg, data, sid)


def remaining(cfg: Config, sid: str = "public") -> list[str]:
    _sig, titles, cursor, _stall = wave_store.wave_read(_load(cfg, sid))
    return titles[cursor:]


def set_pending(cfg: Config, pending: bool, ttl: float | None = None, sid: str = "public") -> None:
    with _lock(cfg):
        data = _load(cfg, sid)
        wave_store.pending_set(data, pending, ttl)
        _save(cfg, data, sid)


def is_pending(cfg: Config, sid: str = "public") -> bool:
    return wave_store.pending_get(_load(cfg, sid))


# --- антиповтор (что уже звучало) -----------------------------------------
#: Сколько записей истории прослушиваний держим (самые свежие).
PLAYED_MAX = 500


def _played_norm(name: str) -> str:
    """Норма названия по имени файла (с каталогом/расширением - неважно)."""
    return titles.normalize_title(basename_no_ext(str(name or "")))


def _note_played(data: dict, name: str) -> bool:
    """Отметить трек в истории ``played`` (мутация ``data``, без записи файла).

    История - ``{норма: ts}``, обрезается до :data:`PLAYED_MAX` самых свежих
    записей. ``False`` - норма пустая, отмечать нечего.
    """
    norm = _played_norm(name)
    if not norm:
        return False
    played = data.get("played")
    if not isinstance(played, dict):
        played = {}
    played[norm] = time.time()
    if len(played) > PLAYED_MAX:
        fresh = sorted(
            played.items(),
            key=lambda kv: float(kv[1] or 0),
            reverse=True,
        )[:PLAYED_MAX]
        played = dict(fresh)
    data["played"] = played
    return True


def note_played(cfg: Config, name: str, sid: str = "public") -> None:
    """Запомнить, что трек играл (для окна антиповтора, см. :func:`recent_norms`).

    Зовётся там, где трек реально прозвучал: переход к следующему
    (``api_advance``), ручной выбор (``api_play``) и «что играет сейчас»
    (:func:`note_head`).
    """
    with _lock(cfg):
        data = _load(cfg, sid)
        if not _note_played(data, name):
            return
        _save(cfg, data, sid)


def note_head(cfg: Config, sid: str = "public") -> None:
    """Отметить трек, который играет сейчас (голова очереди).

    Пишем только при СМЕНЕ головы: иначе опрос ``/api/browser/queue`` (каждые
    несколько секунд) переписывал бы файл сессии в простое.
    """
    with _lock(cfg):
        data = _load(cfg, sid)
        queue = [str(x) for x in (data.get("queue") or []) if str(x)]
        if not queue:
            return
        head = queue[0]
        if data.get("last_head") == head:
            return
        data["last_head"] = head
        _note_played(data, head)
        _save(cfg, data, sid)


def recent_norms(cfg: Config, sid: str = "public", minutes: float = 0.0) -> set[str]:
    """Нормы треков, игравших за последние ``minutes`` минут (окно антиповтора).

    ``minutes <= 0`` - антиповтор выключен (пустое множество). История -
    поле ``played`` файла сессии, его пишут :func:`note_played`/:func:`note_head`.
    """
    try:
        window = float(minutes)
    except (TypeError, ValueError):
        return set()
    if window <= 0:
        return set()
    played = _load(cfg, sid).get("played")
    if not isinstance(played, dict):
        return set()
    edge = time.time() - window * 60.0
    out: set[str] = set()
    for norm, ts in played.items():
        try:
            stamp = float(ts)
        except (TypeError, ValueError):
            continue
        if stamp >= edge:
            out.add(str(norm))
    return out
