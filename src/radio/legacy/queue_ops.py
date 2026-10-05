"""Операции над «Моим плейлистом» — живой очередью MPD.

Модель: «Мой плейлист» — это ЕДИНСТВЕННЫЙ список того, что нужно проиграть,
и он же — живая очередь MPD (переживает рестарт через ``state_file``).
Проигранное уходит из очереди сам (MPD ``consume``), файлы при этом остаются
в Библиотеке.

Станции (потоки) играем, ДОБАВЛЯЯ их в конец очереди и переключаясь на них —
так локальный список не стирается (в отличие от ``clear``).
"""

from __future__ import annotations

import logging

from .mpd import MPDClient, MPDError

log = logging.getLogger(__name__)

#: Префиксы потоков (радио) — их не считаем локальными треками списка.
HTTP_PREFIXES = ("http://", "https://")
AUDIO_EXTS = (".ogg", ".mp3", ".flac", ".m4a", ".aac", ".opus", ".wav")


def _is_stream(file: str) -> bool:
    return file.startswith(HTTP_PREFIXES)


def is_stream(file: str) -> bool:
    """Публичная проверка: запись очереди — поток (радио), а не локальный файл."""
    return _is_stream(file)


def _is_audio(file: str) -> bool:
    return bool(file) and file.lower().endswith(AUDIO_EXTS)


def _pos(entry: dict) -> int | None:
    raw = entry.get("Pos")
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _sort_key(entry: dict) -> int:
    pos = _pos(entry)
    return pos if pos is not None else -1


def local_entries(client: MPDClient) -> list[dict]:
    """Треки очереди, которые не потоки (в порядке проигрывания)."""
    try:
        return [s for s in client.songs() if _is_audio(s.get("file", ""))]
    except (MPDError, OSError):
        return []


def local_files(client: MPDClient) -> list[str]:
    """Имена локальных треков «Моего плейлиста» в порядке проигрывания."""
    return [s["file"] for s in local_entries(client)]


def has_stream(client: MPDClient) -> bool:
    """Есть ли в очереди поток (значит, играет радио)."""
    try:
        return any(_is_stream(s.get("file", "")) for s in client.songs())
    except (MPDError, OSError):
        return False


def purge_streams(client: MPDClient) -> int:
    """Убрать из очереди все потоковые записи (станции). ``int`` — сколько убрали.

    Станция — транзитная запись: она нужна MPD, чтобы «сыграть» поток, но не
    должна жить в списке между треками (иначе MPD сам перейдёт на неё после
    последнего локального трека).
    """
    try:
        entries = client.songs()
    except (MPDError, OSError):
        return 0
    removed = 0
    for entry in sorted(entries, key=_sort_key, reverse=True):
        if not _is_stream(entry.get("file", "")):
            continue
        pos = _pos(entry)
        if pos is None:
            continue
        try:
            client.delete(pos)
            removed += 1
        except MPDError as exc:
            log.debug("queue: не удалось убрать поток %s: %s", pos, exc)
    if removed:
        log.info("queue: убрано потоков: %s", removed)
    return removed


def _current_pos(client: MPDClient) -> int | None:
    try:
        status = client.status()
    except (MPDError, OSError):
        return None
    raw = status.get("song")
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _find_pos(client: MPDClient, name: str) -> int | None:
    for s in client.songs():
        if s.get("file") == name:
            return _pos(s)
    return None


def add_local(client: MPDClient, name: str) -> bool:
    """Дописать локальный трек в конец списка (без дублей). ``True`` — добавили."""
    if not _is_audio(name):
        return False
    try:
        if any(s.get("file") == name for s in client.songs()):
            return False
        client.add(name)
        return True
    except (MPDError, OSError) as exc:
        log.debug("queue: не удалось добавить %s: %s", name, exc)
        return False


def play_local_now(client: MPDClient, name: str) -> bool:
    """Тап по треку: он становится ПЕРВЫМ в списке и играет."""
    if not _is_audio(name):
        return False
    purge_streams(client)
    try:
        pos = _find_pos(client, name)
        if pos is None:
            client.add(name)
            pos = _find_pos(client, name)
        if pos is None:
            return False
        if pos != 0:
            client.move(pos, 0)
        client.play(0)
        return True
    except (MPDError, OSError) as exc:
        log.warning("queue: не удалось включить %s: %s", name, exc)
        return False


def play_position(client: MPDClient, pos: int) -> bool:
    """Играть трек по позиции, поставив его в начало списка."""
    try:
        if pos > 0:
            client.move(pos, 0)
        client.play(0)
        return True
    except (MPDError, OSError) as exc:
        log.warning("queue: не удалось играть позицию %s: %s", pos, exc)
        return False


def play_station(client: MPDClient, url: str) -> bool:
    """Включить станцию, не стирая список: поток дописывается и играет.

    Прежние потоки убираются, чтобы в очереди не копились разные станции.
    """
    try:
        pos = _find_pos(client, url)
        if pos is None:
            purge_streams(client)
            client.add(url)
            pos = _find_pos(client, url)
        if pos is None:
            return False
        client.play(pos)
        return True
    except (MPDError, OSError) as exc:
        log.warning("queue: не удалось включить станцию %s: %s", url, exc)
        return False


def play_first_local(client: MPDClient) -> bool:
    """Вернуться к списку: играть первый локальный трек очереди."""
    purge_streams(client)
    entries = local_entries(client)
    if not entries:
        return False
    pos = _pos(entries[0])
    if pos is None:
        return False
    try:
        client.play(pos)
        return True
    except (MPDError, OSError) as exc:
        log.warning("queue: не удалось вернуться к списку: %s", exc)
        return False


def next_local(client: MPDClient) -> bool:
    """Следующий локальный трек списка (потоки вычищаются).

    Трек, с которого ушли (промотанный), убираем из списка — как это делает
    MPD ``consume`` при естественном переходе. Иначе промотанное «висит» в
    начале списка и занимает место в очереди.

    ``False`` — если локальных дальше нет (кнопка «вперёд» должна быть неактивна).
    """
    purge_streams(client)
    entries = local_entries(client)
    cur = _current_pos(client)
    if not entries or cur is None:
        return False
    target: dict | None = None
    for entry in entries:
        pos = _pos(entry)
        if pos is not None and pos > cur:
            target = entry
            break
    if target is None:
        return False
    target_pos = _pos(target)
    target_name = target.get("file")
    cur_name = next((e.get("file") for e in entries if _pos(e) == cur), None)
    if target_pos is None:
        return False
    try:
        client.play(target_pos)
    except (MPDError, OSError) as exc:
        log.warning("queue: не удалось играть дальше (%s): %s", target_pos, exc)
        return False
    if cur_name and cur_name != target_name:
        old_pos = _find_pos(client, cur_name)
        if old_pos is not None:
            try:
                client.delete(old_pos)
            except MPDError as exc:
                log.debug("queue: не удалось убрать промотанный трек %s: %s", old_pos, exc)
    return True


def prev_local(client: MPDClient) -> bool:
    """Предыдущий локальный трек списка (потоки вычищаются)."""
    purge_streams(client)
    entries = local_entries(client)
    cur = _current_pos(client)
    if not entries or cur is None:
        return False
    target: int | None = None
    for entry in entries:
        pos = _pos(entry)
        if pos is not None and pos < cur:
            target = pos
    if target is None:
        return False
    try:
        client.play(target)
        return True
    except (MPDError, OSError) as exc:
        log.warning("queue: не удалось играть назад (%s): %s", target, exc)
        return False


def clear_pending(client: MPDClient, keep_ahead: int = 1) -> int:
    """Смена волны: убрать всё из очереди, кроме играющего и следующего за ним.

    ``keep_ahead`` — сколько треков после играющего оставить «на дождаться волну».
    Возвращает число удалённых позиций.
    """
    try:
        status = client.status()
        entries = client.songs()
    except (MPDError, OSError):
        return 0

    try:
        cur_pos = int(status["song"]) if "song" in status else None
    except (TypeError, ValueError):
        cur_pos = None

    keep: set[int] = set()
    if cur_pos is not None:
        keep.add(cur_pos)
        for k in range(1, max(0, int(keep_ahead)) + 1):
            keep.add(cur_pos + k)

    removed = 0
    for entry in sorted(entries, key=_sort_key, reverse=True):
        pos = _pos(entry)
        if pos is None or pos in keep:
            continue
        try:
            client.delete(pos)
            removed += 1
        except MPDError as exc:
            log.debug("queue: не удалось убрать позицию %s: %s", pos, exc)
    if removed:
        log.info("queue: смена волны — убрано %s трек(ов)", removed)
    return removed
