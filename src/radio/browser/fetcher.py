"""Наполнение браузерной очереди из своего канала сервера.

Тонкая обёртка над общим :class:`radio.wave_fetcher.WaveFetcher`: очередь и
курсор волны живут в ``browser.state`` (свой файл на сессию), канал сервера —
``<channels_root>/<sid>``. Файлы качаются в ОБЩУЮ ``library/`` (её ведёт 8081),
поэтому браузерный канал отдаёт и уже скачанное.

Дополнительно — простое самопродление: когда очередь/сервер пустеют, шлём
``request.txt`` с сидом. Сид — первый трек очереди, а если очередь пуста (всё
прослушали, новой волны ещё нет) — последний запомненный трек (см.
``state.set_seed``). Признак «сервер занят» — висящий ``request.txt``; тогда просто
ждём (клиент в это время играет fallback).

В многопользовательском режиме (``browser.multiuser``) у каждой сессии ``sid``
свой канал ``<channels_root>/<sid>`` и своя очередь; ``tick()`` обходит все
активные сессии (:func:`state.list_sessions`). ``"public"`` — легаси-канал.
"""

from __future__ import annotations

import logging
import os
import random
import time

from .. import library_util
from ..config import Config
from ..server_client import MusicServer
from ..wave_fetcher import AUDIO_EXT, WaveFetcher
from . import state
from .config import session_server_cfg

log = logging.getLogger(__name__)

#: Как часто (сек) в многопользовательском режиме чистим старые сессии.
_GC_INTERVAL = 3600.0
#: Пустые сессии (нет очереди/волны/pending) удаляем раньше общего TTL.
_EMPTY_TTL = 3600.0


class _BrowserWaveFetcher(WaveFetcher):
    """Фетчер ОДНОЙ сессии браузерного канала (``sid``)."""

    label = "browser fetch"
    # 8082: пункт волны при пустом сервере пропускаем сразу (чтобы дойти до
    # автозаказа новой волны); остатки забираем и не дожидаясь конца курсора.
    SKIP_WHEN_NO_SERVER_FILES = True
    LEFTOVER_ANYTIME = True

    def __init__(self, cfg: Config, bcfg, server_cfg, sid: str, server_factory=None):
        super().__init__(cfg)
        self._b = bcfg
        self._server_cfg = server_cfg
        self._sid = sid
        self._server_factory = server_factory
        # Троттлинг самопродления — на сессию.
        self._last_request_at = 0.0
        self._pending_until = 0.0
        #: Когда заметили «голодание» (очередь < target, а волна не отдаёт
        #: файлы из-за сбоя сервера). Через ``wave_stall_seconds`` — fallback.
        self._starve_since: float | None = None

    # --- сервер -----------------------------------------------------------
    def _server(self) -> MusicServer:
        scfg = session_server_cfg(self._server_cfg, self._b, self._sid)
        if self._server_factory is not None:
            return self._server_factory(scfg)
        from .config import server_holder
        return MusicServer(server_holder(scfg))

    # --- хуки: очередь/волна в browser.state (на сессию) ------------------
    def _ensure_remote_dir(self, srv: MusicServer) -> None:
        srv.ensure_dir()

    def _list_target(self) -> int:
        return int(self._b.list_target)

    def _stall_seconds(self) -> float:
        return float(self._b.wave_stall_seconds)

    def _poll_interval(self) -> int:
        return int(self._b.poll_interval or 10)

    def _request_name(self) -> str:
        return self._b.request_name

    def _playlist_name(self) -> str:
        return self._b.playlist_name

    def _known_name(self) -> str:
        return self._b.known_name

    def _push_known(self) -> bool:
        return bool(self._b.push_known)

    def _queue_files(self) -> list[str]:
        return state.get_queue(self._cfg, self._sid)

    def _add_local(self, name: str) -> bool:
        ok = state.add_local(self._cfg, name, self._sid)
        if ok:
            # Запоминаем трек-сид: если очередь позже проиграется «в ноль»,
            # автопродление сможет заказать новую волну (см. ``_maybe_request``).
            state.set_seed(
                self._cfg, os.path.splitext(os.path.basename(name))[0], self._sid
            )
            # Прогресс есть — таймер «голодания» сбрасываем.
            self._starve_since = None
        return ok

    def _wave(self) -> tuple[str, list[str], int, float | None]:
        return state.wave(self._cfg, self._sid)

    def _set_wave(self, sig: str, titles: list[str]) -> bool:
        # Косметический «чурн» застрявшего сервера (новый ``playlist.txt`` каждые
        # ~30-45с без единого ``.ogg``) НЕ новая волна: сбрасывать здесь таймер
        # «голодания» нельзя — он не успеет истечь, и локальное восстановление
        # (fallback/перезаказ) будет недостижимо. Часы снимает только реальный
        # прогресс: добавленный трек (``_add_local``), полный буфер
        # (``_drain_when_full``) или успешный добор. Сброс ``cursor``/
        # ``stall_since`` в ``state.set_wave`` (для настоящих волн) не трогаем.
        return state.set_wave(self._cfg, sig, titles, sid=self._sid)

    def _advance(self, n: int = 1) -> None:
        state.advance(self._cfg, n, self._sid)

    def _set_stall(self, ts: float | None) -> None:
        state.set_stall(self._cfg, ts, self._sid)

    def _is_pending(self) -> bool:
        return state.is_pending(self._cfg, self._sid)

    def _set_pending(self, pending: bool, ttl: float | None = None) -> None:
        state.set_pending(self._cfg, pending, ttl=ttl, sid=self._sid)
        if not pending:
            # Волна пришла (или добор сдвинулся) — снимаем внутренние гейты
            # самопродления. Иначе после выдачи волны сессия ещё ждёт
            # ``pending_until`` (pending_seconds) и ``cooldown`` и залипает на
            # последнем треке/заглушке, хотя сервер уже свободен и буфер пуст.
            # Защита от лишних заказов остаётся: не шлём, пока в текущем
            # манифесте/на сервере есть незабранные пункты (см. ``_maybe_request``).
            self._pending_until = 0.0
            self._last_request_at = 0.0

    def _after_tick(self) -> None:
        self._maybe_request()

    def _after_download(self, name: str) -> None:
        """Серверный файл реально скачан → сервер/YouTube отработал."""
        state.set_download_health(self._cfg, self._sid, last_server_ok_ts=time.time())

    def _drain_when_full(self, srv: MusicServer, available: list[str]) -> None:
        """Буфер полон — «голодания» нет: снимаем устаревший таймер.

        Иначе застрявший таймер позже мог бы ложно «сработать» и заставить
        ``_maybe_request`` перевыставить заказ при уже заполненной очереди.
        """
        self._starve_since = None

    # --- fallback: не даём очереди голодать при сбое сервера ---------------
    def _fallback_fill(self, srv: MusicServer, need: int, available=None) -> int:
        """Добрать ``need`` треков из локальной Библиотеки, если волну не отдали.

        Срабатывает только когда сервер не в силах доставить волну:

        * на старте такта на сервере НЕ было ни одного ``.ogg`` (иначе сервер
          работает — не подменяем) — ``available`` пуст;
        * и либо висит незавершённый запрос/``pending`` (``_wave_incoming``) дольше
          ``wave_stall_seconds`` (сервер застрял на bot-check и оставил
          ``request.txt``), либо манифест уже исчерпан без доставленных файлов.

        Флаг ``browser.fallback_to_library`` отключает только сам добор; таймер
        «голодания» ведётся независимо, чтобы заказ-сид всё равно мог перебить
        залежавшийся ``request.txt`` (см. ``_maybe_request``). Возвращает число
        добавленных треков (source — ``internal``).
        """
        if need <= 0:
            self._starve_since = None
            return 0
        server_files = [n for n in (available or []) if n.lower().endswith(AUDIO_EXT)]
        if server_files:
            # Сервер отдал (или ещё может отдать) файлы — fallback не нужен.
            self._starve_since = None
            return 0

        now = time.time()
        incoming = self._wave_incoming(srv)
        _sig, titles, cursor, _stall = self._wave()
        exhausted = cursor >= len(titles)
        if incoming:
            if self._starve_since is None:
                self._starve_since = now
                return 0
            if now - self._starve_since < max(1.0, float(self._stall_seconds())):
                return 0
            # Окно истекло, а сервер за это время так и не отдал файлов.
            if not self._b.fallback_to_library:
                # Добор выключен — таймер НЕ снимаем: ``_maybe_request`` должен
                # успеть перевыставить заказ поверх залежавшегося ``request.txt``.
                return 0
            added = self._fill_from_library(need)
            if added:
                # Буфер подпёрли локально — «голодания» больше нет.
                self._starve_since = None
            # Если не добрали (``added == 0``) — таймер оставляем по той же
            # причине: перевыставление заказа в ``_maybe_request`` ещё нужно.
            return added

        if not exhausted:
            # Волна ещё может приехать (манифест не исчерпан) — ждём такт.
            self._starve_since = None
            return 0

        # Манифест исчерпан без доставленных файлов (``incoming`` уже False).
        if not self._b.fallback_to_library:
            return 0
        self._starve_since = None
        return self._fill_from_library(need)

    def _candidate_names(self) -> list[str]:
        """Кандидаты для очереди из ОБОИХ корней: SSD-архив (master), затем SD.

        Дедуп — по разрешённому пути (SSD приоритетнее): трек, уже лежащий на SSD,
        из SD не добавляем. В очередь кладём «голое» basename (в т.ч. для вложенных
        SSD-треков) — его резолвит ``library_util.resolve_track`` через SSD
        basename-индекс и SD-Библиотеку.
        """
        archive = self._b.archive_dir
        library = self._cfg.paths.library
        out: list[str] = []
        seen_paths: set[str] = set()
        seen_names: set[str] = set()

        def _add(queue_name: str, resolved: str) -> None:
            name_key = queue_name.lower()
            path_key = os.path.normcase(os.path.realpath(resolved))
            if not name_key or name_key in seen_names or path_key in seen_paths:
                return
            seen_names.add(name_key)
            seen_paths.add(path_key)
            out.append(queue_name)

        for rel in library_util.audio_files_recursive(archive):
            _add(os.path.basename(rel), os.path.join(archive, rel.replace("/", os.sep)))
        for name in library_util.library_files(library):
            hit = library_util.resolve_track(library, archive, name)
            if hit is not None and hit[1] == "disk":
                continue  # SSD — master: в очередь пойдёт SSD-вариант
            _add(name, hit[0] if hit is not None else os.path.join(library, name))
        return out

    def _library_match_names(self) -> list[str]:
        """Имена для сопоставления волны: SSD-first + SD (см. ``_candidate_names``)."""
        return self._candidate_names()

    def _take_from_server(self, srv: MusicServer, name: str) -> bool:
        """Забрать волновой файл; если он уже есть на SSD — не качать на SD.

        SSD — master: трек, найденный в архиве, ставим в очередь из архива
        (``source=disk``), а серверный файл удаляем, чтобы канал не тянул его
        повторно. На SD качаем только то, чего нет на SSD.
        """
        hit = library_util.resolve_track(
            self._cfg.paths.library, self._b.archive_dir, name
        )
        if hit is not None and hit[1] == "disk":
            queue_name = os.path.basename(str(name).replace("\\", "/"))
            if queue_name not in self._queue_files():
                self._add_local(queue_name)
            try:
                srv.delete(name)
            except Exception:  # noqa: BLE001 — сервер внешний
                log.debug("%s: не удалось удалить %s (есть на SSD)", self.label, name, exc_info=True)
            return True
        return super()._take_from_server(srv, name)

    def _fill_from_library(self, need: int) -> int:
        """Добавить до ``need`` случайных локальных треков (SSD + SD, без дублей)."""
        names = self._candidate_names()
        if not names:
            return 0
        in_queue = set(self._queue_files())
        candidates = [n for n in names if n not in in_queue]
        if not candidates:
            return 0
        rng = random.Random(self._sid)
        rng.shuffle(candidates)
        added = 0
        for name in candidates:
            if added >= need:
                break
            if self._add_local(name):
                added += 1
        if added > 0:
            # Волну не отдали — отметили откат в Библиотеку.
            state.set_download_health(self._cfg, self._sid, last_fallback_ts=time.time())
        return added

    # --- самопродление ----------------------------------------------------
    def _maybe_request(self) -> None:
        now = time.time()
        if now < self._pending_until:
            return
        if now - self._last_request_at < max(1.0, float(self._b.cooldown_seconds)):
            return

        # «Голодание» с истёкшим окном: добор не помог (или выключен), а на
        # сервере залежался ``request.txt`` (застрявший сервер). Разрешаем
        # перевыставить заказ поверх него — ``put_request`` перезаписывает файл,
        # так что чужой stale-запрос не блокирует восстановление навсегда.
        stalled = (
            self._starve_since is not None
            and now - self._starve_since >= max(1.0, float(self._stall_seconds()))
        )

        # Сид — первый трек очереди (что слушается/будет слушаться). Если очередь
        # пуста (всё прослушали, а новая волна ещё не пришла), берём последний
        # запомненный трек — иначе автопродление навсегда застревало на заглушке.
        queue = state.get_queue(self._cfg, self._sid)
        if queue:
            seed = os.path.splitext(queue[0])[0]
        else:
            seed = state.get_seed(self._cfg, self._sid)
        if not seed:
            return

        threshold = max(0, int(self._b.server_refill_at))
        remaining = len(state.remaining(self._cfg, self._sid))
        with self._server() as srv:
            files = srv.list_files()
            untaken = sum(1 for n in files if n.lower().endswith(AUDIO_EXT))
            # НЕ заказываем новую волну, пока на сервере остались незабранные .ogg:
            # сервер при новой пачке СТИРАЕТ старые файлы, и последний трек текущей
            # волны исчез бы, не попав ни в очередь, ни в Библиотеку (в легаси файл
            # сначала забирали, а уже потом слали запрос). Сначала фетчер добирает
            # их в очередь (`_replenish`/страховочный забор), только затем заказ.
            if untaken > 0:
                return
            # Текущая волна ещё не исчерпана — не заменяем её зря. Но при
            # подтверждённом «голодании» (окно истекло, файлов нет) перевыставляем
            # заказ даже поверх неисчерпанного манифеста.
            if remaining > threshold and not stalled:
                return
            # Залежавшийся ``request.txt`` в норме означает «сервер занят». При
            # «голодании» считаем его чужым/stale и перезаписываем (put_request
            # truncate) своим сидом — иначе восстановление невозможно.
            if srv.exists(self._b.request_name) and not stalled:
                return
            srv.put_request(seed)

        self._last_request_at = now
        self._pending_until = now + float(self._b.pending_seconds)
        state.set_pending(self._cfg, True, ttl=self._b.pending_seconds, sid=self._sid)
        # Заказ перевыставлен — «голодание» отработано, таймер снимаем.
        self._starve_since = None
        log.info("browser autoplay: отправлен запрос-сид %r (sid=%s)", seed, self._sid)


class BrowserFetcher:
    """Держит очереди браузера в размере ``list_target`` и заказывает новые волны.

    Управляет набором :class:`_BrowserWaveFetcher` (по одному на сессию) и их
    уборкой по простою.
    """

    def __init__(self, cfg: Config, bcfg, server_cfg, server_factory=None):
        self._cfg = cfg          # общий Config (пути)
        self._b = bcfg           # BrowserConfig
        self._server_cfg = server_cfg
        self._server_factory = server_factory
        self._stop = False
        self._fetchers: dict[str, _BrowserWaveFetcher] = {}
        self._last_gc = 0.0

    def _fetcher(self, sid: str) -> _BrowserWaveFetcher:
        f = self._fetchers.get(sid)
        if f is None:
            f = _BrowserWaveFetcher(self._cfg, self._b, self._server_cfg, sid, self._server_factory)
            self._fetchers[sid] = f
        return f

    # --- цикл -------------------------------------------------------------
    def run_forever(self) -> None:
        self._stop = False
        interval = max(2, int(self._b.poll_interval or 10))
        while not self._stop:
            try:
                self.tick()
            except Exception:
                log.exception("browser fetch tick failed")
            for _ in range(interval):
                if self._stop:
                    break
                time.sleep(1)

    def stop(self) -> None:
        self._stop = True

    def tick(self) -> None:
        if not self._b.multiuser:
            self._fetcher("public").tick()
            return
        for sid in state.list_sessions(self._cfg):
            if sid == "public":
                # Легаси-канал `pi-browser` в мультиюзере не обслуживаем: иначе
                # фетчер вечно гоняет волны для канала без слушателя.
                continue
            if state.is_empty(self._cfg, sid):
                # Пустой огрызок (зашли и не заказывали / остался от устройства):
                # не открываем зря SFTP. Реальная сессия станет непустой после заказа.
                continue
            try:
                self._fetcher(sid).tick()
            except Exception:
                log.exception("browser fetch tick failed for sid %s", sid)
        self._maybe_gc()

    def _maybe_gc(self) -> None:
        now = time.time()
        if now - self._last_gc < _GC_INTERVAL:
            return
        self._last_gc = now
        try:
            removed = state.gc(self._cfg, self._b.session_ttl_seconds, empty_ttl=_EMPTY_TTL)
            if removed:
                log.info("browser sessions gc: removed %d", removed)
        except Exception:  # noqa: BLE001 — уборка не должна ронять цикл
            log.debug("browser sessions gc failed", exc_info=True)
