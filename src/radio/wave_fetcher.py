"""Общий алгоритм фетчера волны для 8081 и 8082.

:class:`WaveFetcher` содержит весь «сложный» общий код: чтение манифеста
``playlist.txt``, сопоставление названий (сервер/Библиотека), ожидание волны,
добор в порядке манифеста, забор файлов с сервера (+парная обложка) и выкладку
``known.txt``. Различия каналов (где живёт очередь, где курсор волны, как зовутся
файлы сервера, нужен ли ``mpd.update`` после скачивания, где простаивает сессия)
вынесены в хуки подклассов.
"""

from __future__ import annotations

import hashlib
import logging
import os
import time

from . import known_ids, library_util, titles
from .config import Config
from .server_client import MusicServer

log = logging.getLogger(__name__)

AUDIO_EXT = library_util.OGG_EXT
COVER_EXT = library_util.COVER_EXT


def is_error_manifest(text: str) -> bool:
    """Похоже ли содержимое ``playlist.txt`` на сообщение об ошибке сервера.

    Сервер в редкой ветке «не найдено ни по одному запросу» пишет в
    ``playlist.txt`` текст ошибки, а не список песен.
    """
    head = (text or "")[:400]
    return "НЕ НАЙДЕНО" in head or "🚫" in head


class WaveFetcher:
    """Базовый фетчер: держит очередь в размере ``_list_target()`` по манифесту волны."""

    #: метка для логов
    label = "fetch"
    #: 8082: пункт волны при пустом сервере пропускаем сразу, не ждём ``stall``
    SKIP_WHEN_NO_SERVER_FILES = False
    #: 8082: «страховочный» забор остатков файлов даже если курсор не дошёл до конца
    LEFTOVER_ANYTIME = False

    def __init__(self, cfg: Config):
        self._cfg = cfg
        self._stop = False
        #: Свежий листинг канала за текущий такт: ОДИН ``list_files`` на такт
        #: (заполняет ``_ensure_remote_dir``/``_server_listing``, сбрасывается в
        #: конце такта). ``None`` = листинга ещё не было в этом такте.
        self._tick_listing: list[str] | None = None
        #: хэш последнего выложенного ``known.txt`` (для дедупа записи)
        self._known_sig: str | None = None
        #: подпись последнего ПУСТОГО манифеста: о пустой волне предупреждаем
        #: один раз на содержимое (хранилище пустой манифест игнорирует, поэтому
        #: «новая волна» по нему не видна).
        self._last_empty_sig: str | None = None

    # --- хуки подклассов (что различается между каналами) -----------------
    def _server(self):
        """Контекст-менеджер :class:`MusicServer` (свой канал/сессия)."""
        raise NotImplementedError

    def _list_target(self) -> int:
        raise NotImplementedError

    def _stall_seconds(self) -> float:
        raise NotImplementedError

    def _poll_interval(self) -> int:
        raise NotImplementedError

    def _request_name(self) -> str:
        raise NotImplementedError

    def _playlist_name(self) -> str:
        raise NotImplementedError

    def _known_name(self) -> str:
        raise NotImplementedError

    def _push_known(self) -> bool:
        raise NotImplementedError

    def _queue_files(self) -> list[str]:
        """Локальные треки очереди в порядке проигрывания."""
        raise NotImplementedError

    def _add_local(self, name: str) -> bool:
        raise NotImplementedError

    def _wave(self) -> tuple[str, list[str], int, float | None]:
        raise NotImplementedError

    def _set_wave(
        self,
        sig: str,
        titles: list[str],
        ids: dict[str, str] | None = None,
        hints: dict[str, str] | None = None,
    ) -> bool:
        raise NotImplementedError

    def _advance(self, n: int = 1) -> None:
        raise NotImplementedError

    def _set_stall(self, ts: float | None) -> None:
        raise NotImplementedError

    def _is_pending(self) -> bool:
        raise NotImplementedError

    def _set_pending(self, pending: bool, ttl: float | None = None) -> None:
        raise NotImplementedError

    def _ensure_remote_dir(self, srv: MusicServer) -> None:
        """Подготовить каталог на сервере (по умолчанию ничего не делаем)."""

    def _after_download(self, name: str) -> None:
        """Хук после скачивания файла (напр. ``mpd.update``). По умолчанию — нет."""

    def _after_tick(self, srv: "MusicServer | None" = None) -> None:
        """Хук после такта (напр. cap/автозаказ). По умолчанию — нет.

        ``srv`` — открытая сессия ЭТОГО такта: подкласс переиспользует её вместо
        нового SSH-подключения (замер 26.10.2026: два канала на каждый такт).
        """

    def _waited_seconds(self) -> float | None:
        """Сколько ждём текущую волну (сек) или ``None``, если неизвестно."""
        return None

    def _log_wave_arrival(
        self,
        titles_list: list[str],
        available: list[str],
        waited: float | None,
        hints: dict[str, str] | None = None,
    ) -> None:
        """INFO о новой волне: размер, откуда пункты и сколько ждали.

        Без этой строки не видно ни размера манифеста, ни времени ожидания — а
        именно они нужны, когда заказы идут чаще обычного (пустые манифесты,
        застрявший сервер). ``hints`` (контракт v2) важны для честного счёта:
        пункт с подсказкой играется С ДИСКА, хотя по названию не резолвится.
        """
        try:
            note = f" за {waited:.0f} с" if waited is not None else ""
            if not titles_list:
                log.warning(
                    "%s: волна пустая%s — манифест без пунктов", self.label, note
                )
                return
            server_files = [n for n in available if n.lower().endswith(AUDIO_EXT)]
            hint_map = hints or {}
            disk = 0
            server = 0
            for title in titles_list:
                want = titles.normalize_title(title)
                hint = hint_map.get(want, "") if want else ""
                if hint and self._local_by_hint(hint) is not None:
                    disk += 1
                    continue
                resolved = self._resolve_title(title, server_files)
                if resolved is None:
                    continue
                if resolved[0] == "library":
                    disk += 1
                else:
                    server += 1
            log.info(
                "%s: волна%s: пунктов %d, с диска %d, с сервера %d",
                self.label,
                note,
                len(titles_list),
                disk,
                server,
            )
        except Exception:  # noqa: BLE001 — метрика не должна ломать такт
            log.debug("%s: не удалось описать волну", self.label, exc_info=True)

    def _fallback_fill(self, srv: MusicServer, need: int, available=None) -> int:
        """Хук: добрать ``need`` треков из локальной Библиотеки, когда волну
        доставить не удалось (сервер не смог скачать/отдаёт пусто).

        Базовая реализация — no-op (``0``): 8081 не меняет поведения. Заполнение
        из Библиотеки включает только браузерный канал (см.
        ``browser.fetcher._BrowserWaveFetcher``). Возвращает число добавленных.
        """
        return 0

    def _drain_when_full(self, srv: MusicServer, available: list[str]) -> None:
        """Очередь полна. База — no-op; 8081 выносит готовые файлы волны в библиотеку.

        Вызывается из :meth:`_replenish`, когда ``need <= 0`` (очередь уже
        заполнена до ``_list_target()``). Подкласс может «спасти» готовые файлы
        сервера, которые иначе пропали бы: очередь их не возьмёт, а новый заказ
        заставит сервер стереть папку. База ничего не делает (поведение 8082 не
        меняется).
        """

    # --- цикл -------------------------------------------------------------
    def run_forever(self, heartbeat=None) -> None:
        """Бесконечно крутить :meth:`tick` с паузой ``_poll_interval()``.

        ``heartbeat`` (если задан) вызывается в начале каждой итерации — по нему
        watchdog сервиса понимает, что цикл жив.
        """
        self._stop = False
        interval = max(1, int(self._poll_interval() or 1))
        while not self._stop:
            if heartbeat is not None:
                heartbeat()
            try:
                self.tick()
            except Exception:
                log.exception("%s tick failed", self.label)
            for _ in range(interval):
                if self._stop:
                    break
                time.sleep(1)

    def stop(self) -> None:
        """Попросить :meth:`run_forever` завершиться после текущего цикла."""
        self._stop = True

    def tick(self) -> None:
        """Один такт: манифест → курсор волны → добор → known.txt → pending."""
        added = False
        new_wave = False
        request_gone = False
        waited: float | None = None
        self._tick_listing = None
        try:
            with self._server() as srv:
                self._ensure_remote_dir(srv)
                # ОДИН листинг на такт: ``_ensure_remote_dir`` мог уже получить его
                # (браузерный канал), иначе берём здесь; ``_maybe_request``
                # переиспользует этот же снимок вместо третьего ``list_files``.
                available = [
                    n for n in self._server_listing(srv) if n.lower().endswith(AUDIO_EXT)
                ]
                sig, titles_list, ids, hints = self._read_manifest(srv)
                new_wave = self._set_wave(sig, titles_list, ids, hints)
                added = self._replenish(srv, available)
                # Запрос сервер уже скушал (нет request.txt) — значит волна сформирована.
                request_gone = bool(titles_list) and not srv.exists(self._request_name())
                # Время ожидания считаем ДО снятия pending: ``_set_pending(False)``
                # сбрасывает часы запроса.
                waited = self._waited_seconds()
                if added or new_wave or request_gone:
                    # Волна пришла или в список добавился трек — загрузка окончена.
                    self._set_pending(False)
                if new_wave:
                    self._log_wave_arrival(titles_list, available, waited, hints)
                    self._last_empty_sig = None
                elif not titles_list and sig != self._last_empty_sig:
                    # Пустой манифест хранилище игнорирует (волну не стирает), поэтому
                    # «новым» он виден только по сырому sig — предупреждаем один раз.
                    self._last_empty_sig = sig
                    self._log_wave_arrival(titles_list, available, waited)
                elif titles_list:
                    self._last_empty_sig = None
                # ``known.txt`` — ОДИН раз за такт, в конце (после скачивания):
                # запись на каждый файл давала лишние SFTP-операции.
                self._sync_known(srv)
                # Автозаказ — в ТОЙ ЖЕ сессии такта: второй SSH на такт не нужен.
                self._after_tick(srv)
        finally:
            self._tick_listing = None

    def _server_listing(self, srv: MusicServer) -> list[str]:
        """Файлы канала за такт (кэш такта): ровно один ``list_files``.

        ``_ensure_remote_dir`` подкласса может положить снимок раньше (у браузера
        он нужен для чурн-гварда); здесь — страховка/базовый путь.
        """
        if self._tick_listing is None:
            self._tick_listing = srv.list_files()
        return self._tick_listing

    # --- контракт v2: id, подсказки, антиповтор (база — пусто) -------------
    def _wave_meta(self) -> tuple[dict[str, str], dict[str, str]]:
        """``(ids, hints)`` текущей волны: ``video_id`` и нормы локальных файлов.

        База — пустые словари: канал без хранилища подсказок живёт по старому
        (v1) манифесту. Браузерный подкласс читает их из файла сессии
        (``state.wave_meta``).
        """
        return {}, {}

    def _local_by_hint(self, hint: str) -> str | None:
        """Локальный файл по норме-подсказке сервера (``None`` — такого нет).

        Контракт v2: для пункта манифеста, который у клиента уже есть, сервер
        присылает 4-м полем норму ЛОКАЛЬНОГО файла — по ней и играем с диска,
        не качая. Ищем только ТОЧНЫМ совпадением нормы: подсказка пришла из
        нашего же ``known.txt``, поэтому приблизительное совпадение тут только
        напутало бы («ремикс» ↔ оригинал).

        Норму считаем по БАЗОВОМУ имени (без каталогов): записи SSD-архива —
        relpath вида ``music/…/Трек.flac``, и норма всего пути не совпала бы с
        нормой файла из ``known.txt``.
        """
        want = titles.normalize_title(hint or "")
        if not want:
            return None
        for name in self._library_match_names():
            stem = library_util.basename_no_ext(str(name))
            if titles.normalize_title(stem) == want:
                return name
        return None

    def _hint_trusted(self, want: str, hint: str, video_id: str = "") -> bool:
        """Можно ли верить подсказке сервера (норма нашего файла).

        Сервер ищет подсказку по ``video_id``, затем точным совпадением нормы,
        затем ВХОЖДЕНИЕМ нормы в название. Последнее на большой библиотеке даёт
        мусор: у нас есть файл с нормой ``3`` — и он «подходит» любому треку,
        где встречается цифра 3 (живой случай: «Город 312 — Фонари» →
        подсказка ``3``). Принять её значит сыграть чужой файл, поэтому:

        * совпала норма названия — верим (обычный случай «этот трек у нас есть»);
        * подсказка подтверждена нашим же ``video_id`` — верим (локализованные
          названия иначе не свести: ``Grigory Leps - Waterfall`` ↔ файл
          ``Григорий Лепс - Водопадом``);
        * иначе — только «содержательное» вхождение (обе нормы ≥ 10 символов),
          как в серверном правиле ``is_known``;
        * всё прочее (короткие/шумовые нормы) — отказ: пункт пойдёт обычным
          путём (с сервера), а не сыграет случайный файл.
        """
        hint = titles.normalize_title(hint or "")
        if not hint or not want:
            return False
        if hint == want:
            return True
        if video_id:
            by_id = {vid: norm for norm, vid in known_ids.load(self._cfg).items()}
            if by_id.get(str(video_id)) == hint:
                return True
        return len(hint) >= 10 and len(want) >= 10 and (hint in want or want in hint)

    def _recent_norms(self) -> set[str]:
        """Нормы треков, игравших в окне антиповтора (база — пусто).

        Подкласс 8082 возвращает историю прослушиваний сессии
        (``state.recent_norms``). Сервер строит волну вокруг сида и не всегда
        исключает то, что уже звучало, поэтому фильтруем на клиенте.
        """
        return set()

    def _remember_wave_id(self, name: str, video_id: str) -> None:
        """Запомнить связку «локальное имя ↔ ``video_id``» (дедуп по id, v2).

        Вызывается для каждого ПОТРЕБЛЁННОГО пункта волны: со следующей
        выкладкой ``known.txt`` сервер отсечёт трек по id, даже если название в
        миксе было локализованным (английским) и не совпало с именем файла.
        """
        if not video_id:
            return
        try:
            known_ids.record(self._cfg, name, video_id)
        except Exception:  # noqa: BLE001 — индекс не должен ломать забор музыки
            log.debug(
                "%s: не удалось запомнить id %r", self.label, video_id, exc_info=True
            )

    # --- пополнение списка ------------------------------------------------
    def _replenish(self, srv: MusicServer, available: list[str]) -> bool:
        """Добрать список до ``_list_target()`` строго в порядке манифеста волны.

        Для пункта волны по курсору: если сервер прислал ПОДСКАЗКУ «этот пункт
        уже есть у клиента» (4-е поле манифеста, контракт v2) — играем с диска и
        не качаем; если пункт уже звучал в окне антиповтора — пропускаем; если
        файл уже скачан сервером — забираем его (скачать → удалить на сервере);
        если пункт есть в Библиотеке (сервер его не качал, потому что он
        «известен») — подставляем оттуда. Пункт, которого пока нет нигде, ждём
        (волна ещё едет); если он так и не появился дольше ``_stall_seconds()`` —
        пропускаем, чтобы не застрять навсегда.
        """
        target = max(0, int(self._list_target()))
        need = target - len(self._queue_files())
        if need <= 0:
            # Очередь полна (напр. плеер на паузе/остановлен): добор ничего не
            # добавит. Но на сервере могли остаться готовые .ogg волны, а любой
            # новый заказ (веб-форма/Telegram) заставит сервер их СТЕРЕТЬ. Даём
            # подклассу вынести их в библиотеку, пока они живы.
            self._drain_when_full(srv, available)
            return False

        server_files = [n for n in available if n.lower().endswith(AUDIO_EXT)]
        _sig, titles_list, cursor, stall_since = self._wave()
        ids, hints = self._wave_meta()
        recent = self._recent_norms()
        now = time.time()
        stall_limit = max(1.0, float(self._stall_seconds()))
        added = False
        present = set(self._queue_files())

        while need > 0 and cursor < len(titles_list):
            title = titles_list[cursor]
            want = titles.normalize_title(title)
            if want and want in recent:
                # Уже звучало в окне антиповтора (в т.ч. сам сид запроса —
                # сервер строит волну вокруг него) — второй раз не ставим.
                # Присланный id всё равно запоминаем: в следующий раз сервер
                # отсечёт трек по id, даже если название в миксе было другим.
                log.info(
                    "%s: пункт волны уже играл недавно — пропускаю: %r",
                    self.label,
                    title,
                )
                self._remember_wave_id(title, ids.get(want, ""))
                cursor += 1
                self._advance(1)
                stall_since = None
                continue
            resolved = None
            hint = hints.get(want, "") if want else ""
            if hint and self._hint_trusted(want, hint, ids.get(want, "")):
                # Подсказка сервера (v2): норма локального файла. Пункт уже есть
                # у клиента — играем с диска, сервер его не качал.
                local = self._local_by_hint(hint)
                if local is not None:
                    log.info(
                        "%s: пункт волны есть на диске (подсказка): %r → %r",
                        self.label,
                        title,
                        local,
                    )
                    if hint != want:
                        # Подсказка нашлась по id/вхождению, а не по точной норме
                        # названия — полезный след при разборе «не тот трек».
                        log.info(
                            "%s: подсказка не совпадает с названием (проверить): "
                            "%r → %r",
                            self.label,
                            title,
                            hint,
                        )
                    resolved = ("library", local)
                else:
                    log.info(
                        "%s: подсказка есть, файла на диске нет: %r ← %r",
                        self.label,
                        title,
                        hint,
                    )
            elif hint:
                # Подсказка не прошла проверку (обычно — серверное вхождение
                # короткой/мусорной нормы). Обычный путь: сервер/библиотека.
                log.info(
                    "%s: подсказка отклонена (не наш файл): %r ← %r",
                    self.label,
                    title,
                    hint,
                )
            if resolved is None:
                resolved = self._resolve_title(title, server_files)

            if resolved is None:
                # Сервер пишет в манифест ЛОКАЛИЗОВАННЫЙ заголовок (часто английский),
                # а файл сохраняет под реальным названием видео (обычно русским):
                # «Natasha Koroljova - Blue Swans» ↔ «Наташа Королёва - Синие Лебеди».
                # По имени такой пункт не сопоставить. Тогда приписываем текущему
                # пункту один незабранный файл сервера, который не нужен ни одному
                # СЛЕДУЮЩЕМУ пункту (иначе он их). Так курсор не залипает на stall,
                # а очередь доходит до ``list_target``.
                claim = None
                if self.LEFTOVER_ANYTIME:
                    claim = self._claimable_server_file(titles_list, cursor, server_files)
                if claim is not None and self._take_from_server(srv, claim):
                    try:
                        server_files.remove(claim)
                    except ValueError:
                        pass
                    present.add(claim)
                    added = True
                    need -= 1
                    cursor += 1
                    self._advance(1)
                    stall_since = None
                    continue
                if self._later_file_exists(titles_list, cursor, server_files):
                    # Сервер качает волну по порядку: если файл любого следующего
                    # пункта уже приехал, текущий он пропустил (неизвестен/сбой) —
                    # ждать его бессмысленно, иначе очередь так и останется пустой.
                    log.info("%s: пункт волны пропущен (сервер его не качал): %r", self.label, title)
                    cursor += 1
                    self._advance(1)
                    stall_since = None
                    continue
                if self._wave_incoming(srv):
                    # Волна ещё в пути (висит ``request.txt`` или ``pending``), но
                    # НЕ вечно: если «входящий» признак не сбрасывается дольше
                    # ``stall_limit`` (напр. залежавшийся/чужой ``request.txt``),
                    # не ждём бесконечно — сбрасываем stall и проваливаемся в
                    # логику пропуска ниже (пустой сервер → пропуск остатка
                    # манифеста, иначе → пропуск пункта). Пока ``request.txt``/
                    # pending жив и окно не истекло — просто ждём следующий такт.
                    if stall_since is None:
                        self._set_stall(now)
                        stall_since = now
                    if now - stall_since < stall_limit:
                        break  # волна ещё едет — подождём следующий такт
                    log.info("%s: волна не приезжает (request/pending), пропускаем", self.label)
                    self._set_stall(None)
                    # ``stall_since`` НЕ обнуляем: код ниже увидит истёкший stall
                    # и выполнит пропуск (SKIP_WHEN_NO_SERVER_FILES / по пункту).
                if self.SKIP_WHEN_NO_SERVER_FILES and not server_files:
                    # Файлов на сервере нет. Но при только что пришедшем манифесте
                    # сервер мог ещё качать .ogg (playlist.txt уже есть, файлы — нет):
                    # раньше пункт пропускали сразу, и вся свежая волна «выгорала»,
                    # очередь оставалась пустой. Даём окно ``wave_stall_seconds``;
                    # если файлов так и нет — волна пустая, пропускаем весь остаток
                    # манифеста РАЗОМ (чтобы сразу дойти до автозаказа новой волны).
                    if stall_since is None:
                        self._set_stall(now)
                        break
                    if now - stall_since < stall_limit:
                        break
                    _rem = len(titles_list) - cursor
                    if _rem > 0:
                        self._advance(_rem)
                    cursor = len(titles_list)
                    self._set_stall(None)
                    stall_since = None
                    continue
                if stall_since is None:
                    self._set_stall(now)
                    break
                if now - stall_since < stall_limit:
                    break
                log.info("%s: пункт волны пропущен (нет нигде): %r", self.label, title)
                cursor += 1
                self._advance(1)
                stall_since = None
                continue

            kind, name = resolved
            if name in present:
                # Пункт волны уже стоит в очереди (частый случай: волна начинается
                # с играющего трека) — добавлять нечего, просто идём к следующему.
                self._remember_wave_id(name, ids.get(want, ""))
                cursor += 1
                self._advance(1)
                stall_since = None
                continue

            if kind == "library":
                ok = self._add_local(name)
            else:
                ok = self._take_from_server(srv, name)
                try:
                    server_files.remove(name)
                except ValueError:
                    pass
            if not ok:
                if name in self._queue_files():
                    # Трек уже в очереди — не сбой.
                    present.add(name)
                    self._remember_wave_id(name, ids.get(want, ""))
                    cursor += 1
                    self._advance(1)
                    stall_since = None
                    continue
                self._set_stall(now)
                break

            # Пункт потреблён (с диска или с сервера) — запоминаем id для дедупа.
            self._remember_wave_id(name, ids.get(want, ""))
            present.add(name)
            added = True
            need -= 1
            cursor += 1
            self._advance(1)
            stall_since = None

        # Страховка: на сервере остались незабранные файлы (манифест кончился или
        # имена не совпали) — забираем, чтобы они не пропали и не мешали волне.
        if need > 0 and (self.LEFTOVER_ANYTIME or cursor >= len(titles_list)):
            for name in sorted(server_files):
                if need <= 0:
                    break
                if self._take_from_server(srv, name):
                    added = True
                    need -= 1

        # Волна не смогла наполнить очередь (сервер не отдал файлы): подкласс
        # может добрать из локальной Библиотеки. База — no-op (8081 не тронут).
        if need > 0 and self._fallback_fill(srv, need, available):
            added = True

        return added

    def _claimable_server_file(
        self, titles_list: list[str], cursor: int, server_files: list[str]
    ) -> str | None:
        """Файл сервера, который можно приписать текущему неразобранному пункту.

        Берём файл, не совпадающий по имени ни с одним ПОСЛЕДУЮЩИМ пунктом
        манифеста: такие файлы заведомо не нужны будущим пунктам, значит это
        «сирота» от текущего (или уже пропущенного) — его можно забрать сейчас.
        """
        later = [titles.normalize_title(t) for t in titles_list[cursor + 1:]]
        later = [w for w in later if w]
        for name in sorted(server_files):
            want = titles.normalize_title(os.path.splitext(name)[0])
            if not want:
                continue
            if any(w in want for w in later):
                continue
            return name
        return None

    def _resolve_title(self, title: str, server_files: list[str]) -> tuple[str, str] | None:
        """Откуда взять пункт волны: ``("server", файл)`` / ``("library", файл)``.

        ``None`` — пункта нет ни на сервере, ни в Библиотеке (может быть ещё в пути).
        Приоритет: ТОЧНОЕ совпадение с реальным базовым именем серверного файла
        (регистронезависимо, без расширения — манифест теперь несёт реальные имена
        скачанных файлов) → точное совпадение нормализованных названий → Библиотека
        → серверный файл по вхождению.
        """
        # 0) Точный матч по РЕАЛЬНОМУ имени файла (без чистки/нормализации).
        stem = library_util.basename_no_ext((title or "").strip())
        if stem:
            low = stem.lower()
            for name in server_files:
                if os.path.splitext(name)[0].strip().lower() == low:
                    return "server", name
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
        if self._is_pending():
            return True
        try:
            return srv.exists(self._request_name())
        except Exception:  # noqa: BLE001 — сервер внешний
            return False

    def _download_to_library(self, srv: MusicServer, name: str) -> bool:
        """Скачать ``name`` в библиотеку, забрать обложку, удалить на сервере.

        Очередь/курсор не трогает — вызывающий сам решает, добавлять ли трек в
        список (:meth:`_take_from_server`) или просто «спасти» файл
        (``_drain_when_full``).
        """
        try:
            srv.download(name, self._cfg.paths.library)
        except Exception:
            log.exception("%s: download failed for %s", self.label, name)
            return False
        self._after_download(name)
        try:
            srv.delete(name)
        except Exception:
            log.exception("%s: не удалось удалить %s на сервере", self.label, name)
        self._maybe_cover(srv, name)
        return True

    def _take_from_server(self, srv: MusicServer, name: str) -> bool:
        """Скачать ``name``, забрать обложку, удалить на сервере, добавить в список.

        ``known.txt`` здесь НЕ выкладываем: за такт он пушится один раз в конце
        (:meth:`tick`), если содержимое изменилось (см. ``_sync_known``).
        """
        if not self._download_to_library(srv, name):
            return False
        return self._add_local(name)

    def _maybe_cover(self, srv: MusicServer, audio_name: str) -> None:
        """Забрать парную ``.jpg``-обложку, если она есть (и не забрана)."""
        cover = os.path.splitext(audio_name)[0] + COVER_EXT
        try:
            if library_util.cover_exists(self._cfg.paths.library, audio_name):
                return
            if not srv.exists(cover):
                return
            srv.download(cover, self._cfg.paths.library)
            srv.delete(cover)
        except Exception:
            log.debug("%s: обложку %s не забрали", self.label, cover, exc_info=True)

    # --- манифест (что сервер выбрал) -------------------------------------
    def _read_manifest(
        self, srv: MusicServer
    ) -> tuple[str, list[str], dict[str, str], dict[str, str]]:
        """Прочитать ``playlist.txt`` → ``(sig, titles, ids, hints)``.

        Манифест машинный. Контракт v2 (сервер отдаёт его, если в ``known.txt``
        был маркер ``#v2``): пункт — строка с полями через TAB —
        ``название<TAB>video_id<TAB>длительность<TAB>норма_локального_файла``.
        Для пунктов, которые сервер НЕ качал (они у клиента уже есть), первых
        двух полей может не быть заполнено, а 4-е — норма нашего файла: по ней
        пункт играется с диска. Старый (v1) манифест — просто названия, по
        одному на строку; тогда ``ids``/``hints`` пустые.

        ``ids`` — ``{норма названия: video_id}``, ``hints`` — ``{норма названия:
        норма локального файла}``. Редкую ветку ошибки сервера («НЕ НАЙДЕНО»)
        считаем пустой волной. ``sig`` — хэш содержимого; по нему хранилище
        понимает, что пришла новая волна (и сбрасывает курсор).
        """
        text = srv.read_text(self._playlist_name()) or ""
        sig = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if is_error_manifest(text):
            return sig, [], {}, {}
        titles_list: list[str] = []
        ids: dict[str, str] = {}
        hints: dict[str, str] = {}
        for line in text.splitlines():
            if not line.strip():
                continue
            parts = line.split("\t")
            title = parts[0].strip()
            if not title:
                continue
            titles_list.append(title)
            norm = titles.normalize_title(title)
            if not norm:
                continue
            if len(parts) >= 2 and parts[1].strip():
                ids[norm] = parts[1].strip()
            if len(parts) >= 4 and parts[3].strip():
                hints[norm] = parts[3].strip()
        return sig, titles_list, ids, hints

    def _library_match(self, title: str) -> str | None:
        """Найти в библиотеке файл, соответствующий названию из манифеста."""
        return titles.library_match_one(title, self._library_match_names())

    def _library_match_names(self) -> list[str]:
        """Имена файлов, участвующих в сопоставлении волны (база — SD-Библиотека).

        Подкласс 8082 (``browser.fetcher``) добавляет сюда SSD-архив (SSD-first),
        чтобы волна подставляла и треки, лежащие только на SSD. ``known.txt`` НЕ
        затрагивается — его по-прежнему формирует :meth:`_library_names` (только SD).
        """
        return library_util.library_files(self._cfg.paths.library)

    def _library_names(self) -> list[str]:
        """Базовые имена (без расширения) всех ``.ogg`` библиотеки, отсортированы.

        ВАЖНО: это содержимое ``known.txt`` (дедуп на сервере) — только SD-Библиотека;
        SSD сюда не добавляем (иначе сервер перестал бы качать новые треки).
        """
        return library_util.library_ogg_names(self._cfg.paths.library)

    # --- дедуп: known.txt на сервере --------------------------------------
    def _sync_known(self, srv: MusicServer) -> None:
        """Выложить на сервер ``known.txt`` — что у нас уже есть (контракт v2).

        Содержимое — :func:`radio.known_ids.snapshot_lines`: маркер ``#v2``,
        затем ``video_id|норма`` (или просто норма). Сервер пропускает такие
        треки при скачивании (экономия yt-dlp), а по маркеру отвечает
        манифестом v2 — вся выборка плейлиста, с ``id`` и подсказками «пункт
        уже есть у клиента». Имена с пустой нормой отбрасывает ``snapshot_lines``:
        серверный ``is_known`` делает ``k in n`` → ``"" in n`` = True для любого
        длинного названия и счёл бы «известным» ВСЁ (сервер ничего не качает,
        волна вырождается). Такие «мусорные» заголовки (напр. начинающиеся с
        ``@``) просто пропускаются. Пишем только при изменении (сравниваем хэш).
        """
        if not self._push_known():
            return
        lines = known_ids.snapshot_lines(self._cfg, self._library_names())
        text = "\n".join(lines)
        sig = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if sig == self._known_sig:
            return
        try:
            srv.put_text(self._known_name(), text)
            self._known_sig = sig
        except Exception:  # noqa: BLE001 — не ломаем забор музыки из-за служебного файла
            log.exception("%s: не удалось выложить known.txt", self.label)
