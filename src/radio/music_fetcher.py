"""Цикл наполнения «Моего плейлиста» (живой очереди MPD) и библиотеки.

Наш фетчер — **только «забиратель»**: он не пишет ``request.txt`` (это веб-форма
или автопродление). За такт он:

- выкладывает на сервер ``known.txt`` — список уже имеющихся треков (дедуп:
  сервер не качает то, что у нас уже есть);
- держит «Мой плейлист» (живую очередь MPD) в размере ``autoplay.list_target``,
  добирая треки по одному: сначала незабранный ``.ogg`` с сервера (скачать →
  удалить на сервере → в список), иначе — **подстановка из Библиотеки** по
  манифесту ``playlist.txt`` (трек, который сервер предлагал, но не качал,
  потому что он уже есть);
- снимает флаг «грузится волна», как только в список пришёл первый трек;
- держит cap ``cfg.library.cap`` (самые старые треки удаляются; избранное — нет).

Проигранное из списка уходит само (MPD ``consume``), файлы в Библиотеке остаются.
"""

from __future__ import annotations

import hashlib
import logging
import os
import time

from . import queue_ops, titles, wavestate
from .config import Config
from .mpd import MPDClient, MPDError
from .server_client import MusicServer

log = logging.getLogger(__name__)

AUDIO_EXT = ".ogg"
COVER_EXT = ".jpg"


class MusicFetcher:
    """Наполняет «Мой плейлист» и локальную библиотеку."""

    def __init__(self, cfg: Config, mpd: MPDClient):
        self._cfg = cfg
        self._mpd = mpd
        self._stop = False
        self._known_sig: str | None = None
        self._manifest_sig: str | None = None
        self._substituted: set[str] = set()

    # --- одна итерация ----------------------------------------------------
    def tick(self) -> None:
        """Одна попытка добрать треки в «Мой плейлист»."""
        added = False
        with MusicServer(self._cfg) as srv:
            self._sync_known(srv)
            available = [n for n in srv.list_files() if n.lower().endswith(AUDIO_EXT)]
            manifest = self._manifest(srv)
            added = self._replenish(srv, available, manifest)
        if added:
            wavestate.set_pending(self._cfg, False)
        self.enforce_cap()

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

    # --- пополнение списка ------------------------------------------------
    def _replenish(self, srv: MusicServer, available: list[str], manifest: list[str]) -> bool:
        """Добрать список до ``list_target``: сначала файлы, затем подстановки."""
        target = max(0, int(self._cfg.autoplay.list_target))
        need = target - len(queue_ops.local_files(self._mpd))
        if need <= 0:
            return False

        added = False

        # 1) Уже скачанное сервером (незабранные .ogg) — забираем по одному.
        for name in sorted(available):
            if need <= 0:
                break
            if not self._take_from_server(srv, name):
                continue
            added = True
            need -= 1

        # 2) Подстановка из Библиотеки: сервер предлагал трек, но не качал (он есть).
        for title in manifest:
            if need <= 0:
                break
            name = self._library_match(title)
            if not name or name in self._substituted:
                continue
            if queue_ops.add_local(self._mpd, name):
                self._substituted.add(name)
                added = True
                need -= 1

        return added

    def _take_from_server(self, srv: MusicServer, name: str) -> bool:
        """Скачать ``name`` в библиотеку, забрать обложку, удалить на сервере."""
        try:
            srv.download(name, self._cfg.paths.library)
        except Exception:
            log.exception("music fetch: download failed for %s", name)
            return False
        self._mpd.update("")
        self._mpd.wait_update()
        try:
            srv.delete(name)
        except Exception:
            log.exception("music fetch: не удалось удалить %s на сервере", name)
        self._maybe_cover(srv, name)
        return queue_ops.add_local(self._mpd, name)

    def _maybe_cover(self, srv: MusicServer, audio_name: str) -> None:
        """Забрать парную ``.jpg``-обложку, если она есть (и не забрана)."""
        cover = os.path.splitext(audio_name)[0] + COVER_EXT
        dest = os.path.join(self._cfg.paths.library, cover)
        try:
            if os.path.exists(dest) or not srv.exists(cover):
                return
            srv.download(cover, self._cfg.paths.library)
            srv.delete(cover)
        except Exception:
            log.debug("music fetch: обложку %s не забрали", cover, exc_info=True)

    # --- манифест (что сервер выбрал) -------------------------------------
    def _manifest(self, srv: MusicServer) -> list[str]:
        """Прочитать ``playlist.txt`` (по одному названию на строку).

        Смена содержимого сбрасывает отметки подстановок.
        """
        text = srv.read_text(self._cfg.music_server.playlist_name) or ""
        sig = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if sig != self._manifest_sig:
            self._manifest_sig = sig
            self._substituted = set()
        return [line.strip() for line in text.splitlines() if line.strip()]

    def _library_match(self, title: str) -> str | None:
        """Найти в библиотеке файл, соответствующий названию из манифеста."""
        want = titles.normalize_title(title)
        if not want:
            return None
        library = self._cfg.paths.library
        if not os.path.isdir(library):
            return None
        names = [
            n for n in sorted(os.listdir(library))
            if n.lower().endswith(AUDIO_EXT)
            and os.path.isfile(os.path.join(library, n))
        ]
        # сначала точное совпадение, затем вхождение
        for name in names:
            if titles.normalize_title(os.path.splitext(name)[0]) == want:
                return name
        for name in names:
            if want in titles.normalize_title(os.path.splitext(name)[0]):
                return name
        return None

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
        пропускает такие треки при скачивании (экономия yt-dlp), а мы подставляем
        их из Библиотеки по манифесту. Пишем только при изменении (сравниваем хэш).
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
            self._remove_cover(library, name)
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
