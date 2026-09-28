"""Цикл наполнения ``library/`` и плейлиста «Заказы (с сервера)».

Наш фетчер — **только «забиратель»**: он не пишет ``request.txt`` (это делает
веб-форма/Telegram) и не ориентируется на ``playlist.txt`` (он человекочитаемый,
не список имён файлов). Один :meth:`MusicFetcher.tick`:
- листит обменную папку и выбирает появившиеся ``.ogg`` (+ парные ``.jpg``);
- если выбирать нечего — выходит, ничего не трогая;
- скачивает выбранное в ``cfg.paths.library``, ``mpd.update("")``, удаляет
  скачанное на сервере;
- пересобирает плейлист заказов из всех ``.ogg`` библиотеки (чтобы не было
  висячих записей после чистки по cap);
- держит cap ``cfg.library.cap``: удаляет самые старые треки по mtime, не трогая
  избранное при ``cfg.library.keep_favorites``.
"""

from __future__ import annotations

import hashlib
import logging
import os
import time

from .config import Config
from .mpd import MPDClient, MPDError
from .playqueue import QueueKeeper
from .server_client import MusicServer

log = logging.getLogger(__name__)

AUDIO_EXT = ".ogg"
COVER_EXT = ".jpg"


class MusicFetcher:
    """Забирает готовые заказы с внешнего сервера в локальную библиотеку."""

    def __init__(self, cfg: Config, mpd: MPDClient):
        self._cfg = cfg
        self._mpd = mpd
        self._stop = False
        self._queue = QueueKeeper(cfg)
        self._known_sig: str | None = None

    # --- одна итерация ----------------------------------------------------
    def tick(self) -> None:
        """Одна попытка забрать появившиеся на сервере медиафайлы."""
        with MusicServer(self._cfg) as srv:
            # Держим на сервере список уже имеющихся треков (дедуп до скачивания).
            self._sync_known(srv)
            wanted = self._select_files(srv.list_files())
            if not wanted:
                return  # забирать нечего — выходим, ничего не трогая

            fetched: list[str] = []
            for name in wanted:
                try:
                    srv.download(name, self._cfg.paths.library)
                except Exception:
                    log.exception("music fetch: download failed for %s", name)
                    continue
                fetched.append(name)

            if not fetched:
                return

            self._mpd.update("")
            # Дождаться индексации БД, иначе playlistadd упадёт на новом файле.
            self._mpd.wait_update()
            # Мы сами чистим сервер после забора.
            for name in fetched:
                srv.delete(name)

        # Сначала держим cap, затем дописываем свежее в очередь заказов.
        self.enforce_cap()
        self._enqueue_orders(fetched)
        # И в конец ЖИВОЙ очереди MPD (чтобы автопродление играло без паузы).
        self._append_to_queue(fetched)

    def run_forever(self) -> None:
        """Бесконечно крутить :meth:`tick` с паузой ``poll_interval``."""
        self._stop = False
        interval = max(1, int(self._cfg.music_server.poll_interval or 30))
        while not self._stop:
            try:
                self.tick()
            except Exception:
                log.exception("music fetch tick failed")
            for _ in range(interval):
                if self._stop:
                    break
                time.sleep(1)

    def stop(self) -> None:
        """Попросить :meth:`run_forever` завершиться после текущего цикла."""
        self._stop = True

    # --- выбор файлов -----------------------------------------------------
    @staticmethod
    def _select_files(available: list[str]) -> list[str]:
        """Выбрать ``.ogg`` и парные им ``.jpg`` из листинга обменной папки."""
        names = set(available)
        audios = sorted(
            n for n in available if n.lower().endswith(AUDIO_EXT)
        )
        result: list[str] = []
        for name in audios:
            result.append(name)
            cover = os.path.splitext(name)[0] + COVER_EXT
            if cover in names and cover not in result:
                result.append(cover)
        return result

    # --- дедуп: known.txt на сервере --------------------------------------
    def _library_names(self) -> list[str]:
        """Базовые имена (без расширения) всех ``.ogg`` библиотеки, отсортированы."""
        library = self._cfg.paths.library
        if not os.path.isdir(library):
            return []
        return sorted(
            os.path.splitext(name)[0]
            for name in os.listdir(library)
            if name.lower().endswith(AUDIO_EXT)
            and os.path.isfile(os.path.join(library, name))
        )

    def _sync_known(self, srv: MusicServer) -> None:
        """Выложить на сервер ``known.txt`` — список уже имеющихся треков.

        Содержимое — базовые имена без расширения, по одному на строку. Сервер
        (после патча) пропускает такие треки при подборе, экономя yt-dlp.
        Пишем только при изменении (сравниваем хэш).
        """
        if not self._cfg.music_server.push_known:
            return
        text = "\n".join(self._library_names())
        sig = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if sig == self._known_sig:
            return
        try:
            srv.put_text(self._cfg.music_server.known_name, text)
            self._known_sig = sig
        except Exception:  # noqa: BLE001 — не ломаем забор музыки из-за служебного файла
            log.exception("music fetch: не удалось выложить known.txt")

    # --- плейлист заказов (очередь) --------------------------------------
    def _orders_files(self) -> list[str]:
        """Содержимое плейлиста заказов (порядок = порядок очереди)."""
        try:
            rows = self._mpd.command("listplaylist", self._cfg.mpd.orders_playlist)
        except MPDError:
            return []
        return [v for k, v in rows if k == "file"]

    def _enqueue_orders(self, names: list[str]) -> None:
        """Дописать свежие треки в конец очереди «Заказы (с сервера)».

        Очередь — это то, что ещё не играло (архив живёт в «Библиотеке»),
        поэтому пересборку из всей библиотеки НЕ делаем.
        """
        audio = [n for n in names if n.lower().endswith(AUDIO_EXT)]
        if not audio:
            return
        orders = self._cfg.mpd.orders_playlist
        existing = set(self._orders_files())
        for name in audio:
            if name in existing:
                continue
            try:
                self._mpd.playlist_add(orders, name)
                existing.add(name)
            except MPDError as exc:
                log.debug("music fetch: playlistadd %s: %s", name, exc)

    # --- живая очередь ----------------------------------------------------
    def _append_to_queue(self, names: list[str]) -> None:
        """Дописать новые треки в конец ТЕКУЩЕЙ очереди MPD.

        Очередь MPD статична, поэтому для автопродления свежие треки надо
        добавлять в неё явно. Трогаем очередь только если сейчас играет
        локальный трек (а не поток/радио).
        """
        audio = [n for n in names if n.lower().endswith(AUDIO_EXT)]
        if not audio:
            return
        try:
            current = self._mpd.currentsong().get("file", "")
        except MPDError:
            return
        if not current or current.startswith(("http://", "https://")):
            return
        try:
            in_queue = {v for k, v in self._mpd.command("playlistinfo") if k == "file"}
        except MPDError:
            in_queue = set()
        for name in audio:
            if name not in in_queue:
                self._mpd.add(name)
                in_queue.add(name)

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
            os.remove(path)
            self._remove_cover(library, name)
            self._queue.remove_from_orders(self._mpd, name)
            overflow -= 1
            log.info("music fetch: removed old track %s", name)

    @staticmethod
    def _remove_cover(library: str, audio_name: str) -> None:
        base = os.path.splitext(audio_name)[0]
        cover = os.path.join(library, base + COVER_EXT)
        if os.path.isfile(cover):
            try:
                os.remove(cover)
            except OSError:
                log.debug("music fetch: cannot remove cover %s", cover, exc_info=True)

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
