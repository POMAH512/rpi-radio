"""Кэш mp3-транскода для внешних клиентов (Range/перемотка).

Живой ffmpeg-поток нельзя перематывать: у него нет ``Content-Length`` и
``Accept-Ranges``. Поэтому трек один раз перегоняется в обычный mp3-файл
(``<base>/cache/transcode/<hash>.mp3``) и дальше отдаётся
``send_file(conditional=True)`` - браузер видит длительность и умеет Range.

Первый запрос трека ждёт транскод (~5 с на 4-минутный FLAC), последующие -
мгновенные. Кэш ограничен ``browser.transcode_cache_mb`` (0 = выключить) и
чистится по LRU. Фоновый прогрев после заказа/загрузки плейлиста прячет
первую задержку: пока играют mp3, FLAC-и уже перегнаны.
"""

from __future__ import annotations

import hashlib
import logging
import os
import queue
import subprocess
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)

#: Битрейт кэшируемого mp3 (как у живого потока).
MP3_BITRATE = "192k"

#: Таймаут одного транскода (сек): с запасом на длинные FLAC.
TRANSCODE_TIMEOUT = 300.0

#: Брошенный ``.part`` старше этого возраста удаляем при чистке.
_PART_TTL = 3600.0

#: Один ffmpeg за раз: Pi не должен получить CPU-шторм из параллельных транскодов.
_transcode_lock = threading.Lock()

#: Очередь фонового прогрева + один daemon-воркер.
_queue: queue.Queue = queue.Queue()
_queued_lock = threading.Lock()
_queued: set[str] = set()
_worker_lock = threading.Lock()
_worker: threading.Thread | None = None


def _limit_mb(bcfg) -> int:
    """Потолок кэша в МБ; мусор/None -> 512, отрицательное -> 0, максимум 8192."""
    try:
        value = int(getattr(bcfg, "transcode_cache_mb", 512) or 0)
    except (TypeError, ValueError):
        value = 512
    return max(0, min(value, 8192))


def cache_root(cfg, bcfg) -> Path:
    """Каталог кэша: ``transcode_cache_dir`` или ``<paths.base>/cache/transcode``."""
    raw = str(getattr(bcfg, "transcode_cache_dir", "") or "").strip()
    if raw:
        return Path(raw).expanduser()
    base = str(getattr(getattr(cfg, "paths", None), "base", "") or "").strip()
    if not base:
        data = str(getattr(getattr(cfg, "paths", None), "data", "") or "").strip()
        base = os.path.dirname(data) if data else "."
    return Path(base) / "cache" / "transcode"


def cache_file(cfg, bcfg, src_path: str) -> Path:
    """Имя кэш-файла: путь + mtime + размер + битрейт (правка файла = новый ключ)."""
    st = os.stat(src_path)
    raw = (
        f"{os.path.abspath(src_path)}\0{st.st_mtime_ns}\0{st.st_size}\0{MP3_BITRATE}"
    )
    key = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return cache_root(cfg, bcfg) / f"{key}.mp3"


def _unlink(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def _cleanup(root: Path, limit_mb: int) -> None:
    """Удалить старейшие mp3, пока сумма не влезет в 80% лимита; убрать ``.part``."""
    if limit_mb <= 0:
        return
    now = time.time()
    try:
        parts = list(root.glob(".*.part"))
    except OSError:
        parts = []
    for part in parts:
        try:
            if now - part.stat().st_mtime > _PART_TTL:
                _unlink(part)
        except OSError:
            continue

    files: list[tuple[float, int, Path]] = []
    total = 0
    try:
        entries = list(root.glob("*.mp3"))
    except OSError:
        return
    for path in entries:
        try:
            st = path.stat()
        except OSError:
            continue
        files.append((st.st_mtime, st.st_size, path))
        total += st.st_size

    limit = limit_mb * 1024 * 1024
    if total <= limit:
        return
    target = int(limit * 0.8)
    files.sort(key=lambda item: item[0])  # старые первыми
    for _mtime, size, path in files:
        if total <= target:
            break
        try:
            path.unlink()
        except OSError:
            continue
        total -= size


def ensure_cached(cfg, bcfg, src_path: str, ffmpeg: str | None) -> Path | None:
    """Вернуть готовый mp3-файл; ``None`` - кэш выключен или транскод не удался.

    Один ffmpeg за раз (``_transcode_lock``). Если файл уже в кэше - отдаём его
    без блокировки. Ошибка/таймаут - ``None``, вызывающий откатывается на живой
    поток или исходник.
    """
    if _limit_mb(bcfg) <= 0 or not ffmpeg:
        return None
    try:
        target = cache_file(cfg, bcfg, src_path)
    except OSError as exc:
        logger.warning("transcode cache: не прочитать исходник (%s)", exc)
        return None
    try:
        if target.is_file() and target.stat().st_size > 0:
            return target
    except OSError:
        pass

    with _transcode_lock:
        try:
            if target.is_file() and target.stat().st_size > 0:
                return target
        except OSError:
            pass
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            logger.warning("transcode cache: не создать каталог (%s)", exc)
            return None

        tmp = target.with_name(
            f".{target.name}.{os.getpid()}.{threading.get_ident()}.part"
        )
        cmd = [
            ffmpeg, "-v", "error", "-nostdin", "-y", "-i", src_path,
            "-vn", "-map", "0:a:0", "-c:a", "libmp3lame",
            "-b:a", MP3_BITRATE, "-f", "mp3", str(tmp),
        ]
        started = time.monotonic()
        try:
            proc = subprocess.run(  # noqa: S603 - путь из резолвера, без shell
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=TRANSCODE_TIMEOUT,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            _unlink(tmp)
            logger.warning("transcode cache: ffmpeg не отработал (%s)", exc)
            return None
        if proc.returncode != 0:
            _unlink(tmp)
            err = (proc.stderr or b"")[-300:].decode("utf-8", "replace").strip()
            logger.warning("transcode cache: ffmpeg rc=%s %s", proc.returncode, err)
            return None
        try:
            size = tmp.stat().st_size
            if size <= 0:
                _unlink(tmp)
                return None
            os.replace(tmp, target)
        except OSError as exc:
            _unlink(tmp)
            logger.warning("transcode cache: не сохранить файл (%s)", exc)
            return None

        logger.info(
            "transcode cache: %s -> %.1f МБ за %.1f с",
            os.path.basename(src_path), size / 1048576, time.monotonic() - started,
        )
        _cleanup(target.parent, _limit_mb(bcfg))
        return target


def _worker_loop() -> None:
    while True:
        key, cfg, bcfg, src, ffmpeg = _queue.get()
        try:
            ensure_cached(cfg, bcfg, src, ffmpeg)
        except Exception:  # noqa: BLE001 - фон не должен ронять процесс
            logger.exception("transcode cache: ошибка прогрева %s", src)
        finally:
            with _queued_lock:
                _queued.discard(key)
            _queue.task_done()


def warm_async(cfg, bcfg, paths, ffmpeg: str | None) -> None:
    """Поставить FLAC-и в фоновый прогрев (идемпотентно, без ожидания)."""
    global _worker
    if _limit_mb(bcfg) <= 0 or not ffmpeg:
        return
    added = False
    for src in paths:
        try:
            key_path = cache_file(cfg, bcfg, src)
        except OSError:
            continue
        try:
            if key_path.is_file() and key_path.stat().st_size > 0:
                continue
        except OSError:
            pass
        key = str(key_path)
        with _queued_lock:
            if key in _queued:
                continue
            _queued.add(key)
        _queue.put((key, cfg, bcfg, src, ffmpeg))
        added = True
    if not added:
        return
    with _worker_lock:
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(
                target=_worker_loop, name="transcode-cache", daemon=True
            )
            _worker.start()
