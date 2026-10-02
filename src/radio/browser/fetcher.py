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
        return ok

    def _wave(self) -> tuple[str, list[str], int, float | None]:
        return state.wave(self._cfg, self._sid)

    def _set_wave(self, sig: str, titles: list[str]) -> bool:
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

    # --- самопродление ----------------------------------------------------
    def _maybe_request(self) -> None:
        now = time.time()
        if now < self._pending_until:
            return
        if now - self._last_request_at < max(1.0, float(self._b.cooldown_seconds)):
            return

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
            # Текущая волна ещё не исчерпана — не заменяем её зря.
            if remaining > threshold:
                return
            if srv.exists(self._b.request_name):
                return
            srv.put_request(seed)

        self._last_request_at = now
        self._pending_until = now + float(self._b.pending_seconds)
        state.set_pending(self._cfg, True, ttl=self._b.pending_seconds, sid=self._sid)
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
