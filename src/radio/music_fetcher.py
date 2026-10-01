"""Цикл наполнения «Моего плейлиста» (живой очереди MPD) и библиотеки.

Тонкая обёртка над общим :class:`radio.wave_fetcher.WaveFetcher`: очередь —
живая очередь MPD (``queue_ops``), курсор волны — ``wavestate``, канал сервера —
``config.music_server``. Плюс cap библиотеки (``enforce_cap``) — его ведёт только
8081 (браузерный канал пользуется общей ``library/`` как есть).

Наш фетчер — **только «забиратель»**: он не пишет ``request.txt`` (это веб-форма
или автопродление из ``autoplay``).
"""

from __future__ import annotations

import logging
import os

from . import library_util, queue_ops, wavestate
from .config import Config
from .mpd import MPDClient, MPDError
from .server_client import MusicServer
from .wave_fetcher import AUDIO_EXT, WaveFetcher

log = logging.getLogger(__name__)


class MusicFetcher(WaveFetcher):
    """Наполняет «Мой плейлист» и локальную библиотеку (канал 8081)."""

    label = "music fetch"

    def __init__(self, cfg: Config, mpd: MPDClient):
        super().__init__(cfg)
        self._mpd = mpd

    # --- хуки: очередь MPD + wavestate + music_server ---------------------
    def _server(self) -> MusicServer:
        return MusicServer(self._cfg)

    def _list_target(self) -> int:
        return int(self._cfg.autoplay.list_target)

    def _stall_seconds(self) -> float:
        return float(self._cfg.autoplay.wave_stall_seconds)

    def _poll_interval(self) -> int:
        return int(self._cfg.music_server.poll_interval or 30)

    def _request_name(self) -> str:
        return self._cfg.music_server.request_name

    def _playlist_name(self) -> str:
        return self._cfg.music_server.playlist_name

    def _known_name(self) -> str:
        return self._cfg.music_server.known_name

    def _push_known(self) -> bool:
        return bool(self._cfg.music_server.push_known)

    def _queue_files(self) -> list[str]:
        return queue_ops.local_files(self._mpd)

    def _add_local(self, name: str) -> bool:
        return queue_ops.add_local(self._mpd, name)

    def _wave(self) -> tuple[str, list[str], int, float | None]:
        return wavestate.wave(self._cfg)

    def _set_wave(self, sig: str, titles: list[str]) -> bool:
        return wavestate.set_wave(self._cfg, sig, titles)

    def _advance(self, n: int = 1) -> None:
        wavestate.advance(self._cfg, n)

    def _set_stall(self, ts: float | None) -> None:
        wavestate.set_stall(self._cfg, ts)

    def _is_pending(self) -> bool:
        return wavestate.is_pending(self._cfg)

    def _set_pending(self, pending: bool, ttl: float | None = None) -> None:
        wavestate.set_pending(self._cfg, pending, ttl)

    def _after_download(self, name: str) -> None:
        # Новый файл — обновляем базу MPD, чтобы он стал доступен в очереди.
        self._mpd.update("")
        self._mpd.wait_update()

    def _after_tick(self) -> None:
        self.enforce_cap()

    # --- cap --------------------------------------------------------------
    def enforce_cap(self) -> None:
        """Удалить самые старые треки, если превышен ``cfg.library.cap``."""
        cap = int(self._cfg.library.cap or 0)
        if cap <= 0:
            return

        library = self._cfg.paths.library
        if not os.path.isdir(library):
            return

        entries: list[tuple[float, str, str]] = []
        for name in os.listdir(library):
            path = os.path.join(library, name)
            if os.path.isfile(path) and name.lower().endswith(AUDIO_EXT):
                entries.append((os.path.getmtime(path), path, name))

        overflow = len(entries) - cap
        if overflow <= 0:
            return

        favorites = self._favorites() if self._cfg.library.keep_favorites else set()
        entries.sort(key=lambda item: item[0])
        for _, path, name in entries:
            if overflow <= 0:
                break
            if name in favorites:
                continue
            # Не трогаем трек, который сейчас играет.
            try:
                if self._mpd.currentsong().get("file") == name:
                    continue
            except (MPDError, OSError):
                pass
            os.remove(path)
            library_util.remove_cover(path)
            overflow -= 1
            log.info("music fetch: removed old track %s", name)

    def _favorites(self) -> set[str]:
        """Имена треков, упомянутых в плейлистах MPD (``cfg.paths.playlists``)."""
        favorites: set[str] = set()
        playlists_dir = self._cfg.paths.playlists
        if not os.path.isdir(playlists_dir):
            return favorites
        for fname in os.listdir(playlists_dir):
            path = os.path.join(playlists_dir, fname)
            if not os.path.isfile(path):
                continue
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    for raw in fh:
                        line = raw.strip()
                        if not line or line.startswith("#"):
                            continue
                        favorites.add(os.path.basename(line))
            except OSError:
                log.debug("music fetch: cannot read playlist %s", path, exc_info=True)
        return favorites
