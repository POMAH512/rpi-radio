"""Поддержание плейлиста «Заказы (с сервера)» как очереди.

Семантика: «Заказы» — это то, что **ещё предстоит проиграть**, а не весь архив
(архив — вкладка «Библиотека»). Поэтому трек удаляется из плейлиста заказов,
как только он закончил играть: примерно как старый Pi-side буфер (`music/`),
где проигранное удалялось.

Класс слушает MPD `idle("player")`: при смене трека убирает **предыдущий**
локальный файл из плейлиста ``cfg.mpd.orders_playlist``. Потоки/радио не трогаем.
"""

from __future__ import annotations

import logging
import time

from .config import Config
from .mpd import MPDClient, MPDError

log = logging.getLogger(__name__)

_HTTP_PREFIXES = ("http://", "https://")


class QueueKeeper:
    """Убирает проигранные треки из очереди заказов."""

    def __init__(self, cfg: Config, mpd_factory=MPDClient) -> None:
        self._cfg = cfg
        self._factory = mpd_factory
        self._stop = False

    def stop(self) -> None:
        self._stop = True

    # --- очередь ----------------------------------------------------------
    def remove_from_orders(self, mpd: MPDClient, file: str) -> bool:
        """Удалить ``file`` из плейлиста заказов. ``True`` — если был удалён."""
        if not file or file.startswith(_HTTP_PREFIXES):
            return False
        orders = self._cfg.mpd.orders_playlist
        try:
            rows = mpd.command("listplaylist", orders)
        except MPDError:
            return False
        files = [v for k, v in rows if k == "file"]
        if file not in files:
            return False
        pos = files.index(file)
        try:
            mpd.playlist_delete(orders, pos)
        except MPDError as exc:
            log.debug("queue: не удалось убрать %s: %s", file, exc)
            return False
        log.info("queue: проигран и убран из очереди: %s", file)
        return True

    @staticmethod
    def _local_file(song: dict) -> str:
        file = song.get("file", "")
        if file and not file.startswith(_HTTP_PREFIXES):
            return file
        return ""

    def remove_from_live_queue(self, mpd: MPDClient, file: str) -> bool:
        """Убрать ``file`` из ТЕКУЩЕЙ очереди MPD (играющий сейчас не трогаем)."""
        try:
            status = mpd.status()
            rows = mpd.command("playlistinfo")
        except (MPDError, OSError):
            return False
        songs: list[dict] = []
        cur: dict | None = None
        for k, v in rows:
            if k == "file":
                cur = {"file": v}
                songs.append(cur)
            elif cur is not None:
                cur[k] = v
        playing_id = status.get("songid")
        for song in songs:
            if song.get("file") != file:
                continue
            if playing_id and song.get("Id") == playing_id:
                return False  # играет сейчас — не выбрасываем из-под ног
            pos = song.get("Pos")
            if pos is None:
                return False
            try:
                mpd.delete(int(pos))
            except MPDError:
                return False
            return True
        return False

    # --- цикл -------------------------------------------------------------
    def run_forever(self) -> None:
        mpd = self._factory(self._cfg.mpd).connect()
        try:
            prev = self._local_file(mpd.currentsong())
            while not self._stop:
                try:
                    changed = mpd.idle("player")
                except (MPDError, OSError) as exc:
                    log.warning("queue: idle оборвался: %s", exc)
                    time.sleep(2)
                    continue
                if "player" not in changed:
                    continue
                cur = self._local_file(mpd.currentsong())
                if prev and prev != cur:
                    self.remove_from_orders(mpd, prev)
                prev = cur
        finally:
            mpd.close()
