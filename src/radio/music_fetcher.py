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


def _is_error_manifest(text: str) -> bool:
    """Похоже ли содержимое ``playlist.txt`` на сообщение об ошибке сервера.

    Сервер в редкой ветке «не найдено ни по одному запросу» пишет в
    ``playlist.txt`` текст ошибки, а не список песен.
    """
    head = (text or "")[:400]
    return "НЕ НАЙДЕНО" in head or "🚫" in head


class MusicFetcher:
    """Наполняет «Мой плейлист» и локальную библиотеку."""

    def __init__(self, cfg: Config, mpd: MPDClient):
        self._cfg = cfg
        self._mpd = mpd
        self._stop = False
        self._known_sig: str | None = None

    # --- одна итерация ----------------------------------------------------
    def tick(self) -> None:
        """Одна попытка добрать треки в «Мой плейлист»."""
        added = False
        with MusicServer(self._cfg) as srv:
            self._sync_known(srv)
            available = [n for n in srv.list_files() if n.lower().endswith(AUDIO_EXT)]
            sig, titles = self._read_manifest(srv)
            new_wave = wavestate.set_wave(self._cfg, sig, titles)
            added = self._replenish(srv, available)
            # Запрос сервер уже скушал (нет request.txt) — значит волна сформирована.
            request_gone = bool(titles) and not srv.exists(self._cfg.music_server.request_name)
        if added or new_wave or request_gone:
            # Волна пришла или в список добавился трек — загрузка окончена.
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
    def _replenish(self, srv: MusicServer, available: list[str]) -> bool:
        """Добрать список до ``list_target`` строго в порядке манифеста волны.

        Для пункта волны по курсору: если файл уже скачан сервером — забираем его
        (скачать → удалить на сервере); если пункт есть в Библиотеке (сервер его не
        качал, потому что он «известен») — подставляем оттуда. Пункт, которого пока
        нет нигде, ждём (волна ещё едет); если он так и не появился дольше
        ``autoplay.wave_stall_seconds`` — пропускаем, чтобы не застрять навсегда.
        """
        cfg = self._cfg
        target = max(0, int(cfg.autoplay.list_target))
        need = target - len(queue_ops.local_files(self._mpd))
        if need <= 0:
            return False

        server_files = [n for n in available if n.lower().endswith(AUDIO_EXT)]
        _sig, titles, cursor, stall_since = wavestate.wave(cfg)
        now = time.time()
        stall_limit = max(1.0, float(cfg.autoplay.wave_stall_seconds))
        added = False
        present = set(queue_ops.local_files(self._mpd))

        while need > 0 and cursor < len(titles):
            title = titles[cursor]
            resolved = self._resolve_title(title, server_files)

            if resolved is None:
                if self._later_file_exists(titles, cursor, server_files):
                    # Сервер качает волну по порядку: если файл любого следующего
                    # пункта уже приехал, текущий он пропустил (неизвестен/сбой) —
                    # ждать его бессмысленно, иначе очередь так и останется пустой.
                    log.info("music fetch: пункт волны пропущен (сервер его не качал): %r", title)
                    cursor += 1
                    wavestate.advance(cfg, 1)
                    stall_since = None
                    continue
                if self._wave_incoming(srv):
                    break  # волна ещё едет — подождём следующий такт
                if stall_since is None:
                    wavestate.set_stall(cfg, now)
                    break
                if now - stall_since < stall_limit:
                    break
                log.info("music fetch: пункт волны пропущен (нет нигде): %r", title)
                cursor += 1
                wavestate.advance(cfg, 1)
                stall_since = None
                continue

            kind, name = resolved
            if name in present:
                # Пункт волны уже стоит в очереди (частый случай: волна начинается
                # с играющего трека) — добавлять нечего, просто идём к следующему.
                cursor += 1
                wavestate.advance(cfg, 1)
                stall_since = None
                continue

            if kind == "library":
                ok = queue_ops.add_local(self._mpd, name)
            else:
                ok = self._take_from_server(srv, name)
                try:
                    server_files.remove(name)
                except ValueError:
                    pass
            if not ok:
                if name in queue_ops.local_files(self._mpd):
                    # add_local отказал, потому что трек уже в очереди, — не сбой.
                    present.add(name)
                    cursor += 1
                    wavestate.advance(cfg, 1)
                    stall_since = None
                    continue
                wavestate.set_stall(cfg, now)
                break

            present.add(name)
            added = True
            need -= 1
            cursor += 1
            wavestate.advance(cfg, 1)
            stall_since = None

        # Страховка: манифест кончился, а на сервере остались незабранные файлы
        # (например, имя файла не совпало с названием в манифесте) — забираем,
        # чтобы они не пропали и не мешали следующей волне.
        if need > 0 and cursor >= len(titles):
            for name in sorted(server_files):
                if need <= 0:
                    break
                if self._take_from_server(srv, name):
                    added = True
                    need -= 1

        return added

    def _resolve_title(self, title: str, server_files: list[str]) -> tuple[str, str] | None:
        """Откуда взять пункт волны: ``("server", файл)`` / ``("library", файл)``.

        ``None`` — пункта нет ни на сервере, ни в Библиотеке (может быть ещё в пути).
        Сначала точное совпадение с серверным файлом, затем Библиотека, затем
        серверный файл по вхождению.
        """
        want = titles.normalize_title(title)
        if not want:
            return None
        for name in server_files:
            if titles.normalize_title(os.path.splitext(name)[0]) == want:
                return "server", name
        name = self._library_match(title)
        if name:
            return "library", name
        for name in server_files:
            if want in titles.normalize_title(os.path.splitext(name)[0]):
                return "server", name
        return None

    def _later_file_exists(
        self, titles_list: list[str], cursor: int, server_files: list[str]
    ) -> bool:
        """Есть ли на сервере файл любого пункта волны ПОСЛЕ текущего.

        Сервер качает отобранные треки по порядку манифеста, поэтому такой файл
        означает: сервер уже перешагнул текущий пункт (он неизвестен или сбой) —
        значит, текущий пункт не приедет.
        """
        for title in titles_list[cursor + 1:]:
            want = titles.normalize_title(title)
            if not want:
                continue
            for name in server_files:
                if want in titles.normalize_title(os.path.splitext(name)[0]):
                    return True
        return False

    def _wave_incoming(self, srv: MusicServer) -> bool:
        """Волна ещё в пути: висит запрос на сервере или поднят флаг загрузки.

        Присутствие «каких-то» файлов на сервере само по себе ничего не значит —
        они могут относиться к другим пунктам волны или остаться от прошлой.
        """
        if wavestate.is_pending(self._cfg):
            return True
        try:
            return srv.exists(self._cfg.music_server.request_name)
        except Exception:  # noqa: BLE001 — сервер внешний
            return False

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
    def _read_manifest(self, srv: MusicServer) -> tuple[str, list[str]]:
        """Прочитать ``playlist.txt`` → ``(sig, titles)``.

        Манифест машинный: одно название на строку. Редкую ветку ошибки сервера
        («НЕ НАЙДЕНО») считаем пустой волной. ``sig`` — хэш содержимого; по нему
        :mod:`wavestate` понимает, что пришла новая волна (и сбрасывает курсор).
        """
        text = srv.read_text(self._cfg.music_server.playlist_name) or ""
        sig = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if _is_error_manifest(text):
            return sig, []
        return sig, [line.strip() for line in text.splitlines() if line.strip()]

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
