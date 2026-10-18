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

Политики (самопродление и локальная волна/fallback) вынесены в
:mod:`radio.browser.fetcher_policies` и смешиваются в ``_BrowserWaveFetcher``;
состояние остаётся в экземпляре фетчера (поведение не меняется).
"""

from __future__ import annotations

import faulthandler
import logging
import os
import time

from .. import library_util, titles
from ..config import Config
from ..server_client import MusicServer
from ..wave_fetcher import AUDIO_EXT, WaveFetcher
from . import state
from .config import session_server_cfg
from .fetcher_policies import (  # noqa: F401 — реэкспорт для тестов/роутов (fetcher.merged_audio_names и т.п.)
    AutoplayPolicy,
    LocalWavePolicy,
    merged_audio_names,
    select_local_wave_titles,
)

log = logging.getLogger(__name__)

#: Как часто (сек) в многопользовательском режиме чистим старые сессии.
_GC_INTERVAL = 3600.0
#: Пустые сессии (нет очереди/волны/pending) удаляем раньше общего TTL.
_EMPTY_TTL = 3600.0
#: Через сколько секунд без удара heartbeat считать фетчер зависшим (0 = выключить).
DEFAULT_WATCHDOG_SECONDS = 300.0


class Watchdog:
    """Монотонный watchdog фетчер-потока («heartbeat»).

    Фетчер (см. :meth:`BrowserFetcher.run_forever`) зовёт :meth:`beat` в начале
    каждого такта. Если удар запаздывает дольше ``timeout`` секунд, значит цикл
    завис (напр. SFTP-вызов без прогресса) — :func:`check_watchdog` принудительно
    завершает процесс, чтобы systemd перезапустил сервис (``Restart=on-failure``).
    ``timeout <= 0`` отключает watchdog.

    ``clock`` инъектируется (по умолчанию :func:`time.monotonic`) — для тестов.
    """

    def __init__(self, timeout: float, clock=time.monotonic):
        self._timeout = float(timeout)
        self._clock = clock
        self._last = clock()

    @property
    def timeout(self) -> float:
        return self._timeout

    @property
    def enabled(self) -> bool:
        return self._timeout > 0

    def beat(self) -> None:
        """Отметить «живость» цикла (монотонная метка времени)."""
        self._last = self._clock()

    def elapsed(self) -> float:
        """Сколько секунд прошло с последнего удара."""
        return self._clock() - self._last

    def stale(self) -> bool:
        """Истёк ли лимит тишины (watchdog выключен → всегда ``False``)."""
        return self.enabled and self.elapsed() >= self._timeout


def check_watchdog(watchdog: Watchdog, exit_func=os._exit) -> bool:
    """При зависании фетчера дампнуть стек и аварийно выйти.

    Возвращает ``True``, если watchdog сработал (процесс завершается аварийно).
    ``exit_func`` инъектируется — тесты подменяют :func:`os._exit`, чтобы не
    убить pytest.
    """
    if not watchdog.stale():
        return False
    log.error(
        "watchdog: heartbeat протух (%.0fs без удара, лимит %.0fs) — выход для рестарта",
        watchdog.elapsed(),
        watchdog.timeout,
    )
    try:
        faulthandler.dump_traceback()
    except Exception:  # noqa: BLE001 — дамп не должен мешать аварийному выходу
        pass
    exit_func(1)
    return True


class _BrowserWaveFetcher(LocalWavePolicy, AutoplayPolicy, WaveFetcher):
    """Фетчер ОДНОЙ сессии браузерного канала (``sid``).

    Политики (``LocalWavePolicy``/``AutoplayPolicy``) дают локальную волну/fallback
    и самопродление; здесь — привязка к сессии/серверу и хуки хранилища.
    """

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
        #: Свежий листинг ``.ogg`` сервера за текущий такт (для чурн-гварда
        #: ``_set_wave``): пока файлов нет — локальную волну не вытесняем.
        self._tick_files: list[str] = []
        #: Счётчик «сервер чурнит без доставки»: смена sig'а playlist.txt без .ogg.
        self._last_server_sig: str = ""
        self._sig_changes: int = 0
        #: Был ли request.txt в прошлом такте (детект свежего заказа по переходу).
        self._request_present: bool = False
        #: Когда request.txt появился и висит непрерывно (для таймаута takeover).
        self._request_seen_since: float | None = None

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
        try:
            raw = srv.list_files()
        except Exception:  # noqa: BLE001 — листинг внешнего сервера
            # fail-closed: ошибка листинга = «чурн» -> локальную волну НЕ вытесняем.
            # Поля счётчика НЕ трогаем (сохраняем прошлое свидетельство).
            self._tick_files = []
            return
        # Свежий снимок серверных .ogg: используется чурн-гвардом в ``_set_wave``.
        self._tick_files = [n for n in raw if n.lower().endswith(AUDIO_EXT)]
        # Свежий заказ (веб-форма/Telegram/наш re-issue) = request.txt absent->present:
        # сбрасываем счётчик чурна, чтобы не подменить добросовестно качающий сервер.
        # Заодно ведём часы «request.txt висит непрерывно» (таймаут takeover).
        now_present = self._b.request_name in raw
        if now_present:
            if not self._request_present:
                self._sig_changes = 0
            if self._request_seen_since is None:
                # absent->present ИЛИ холодный старт с уже висящим request.txt.
                self._request_seen_since = time.time()
        else:
            self._request_seen_since = None
        self._request_present = now_present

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
            # ВАЖНО: таймер «голодания» здесь НЕ сбрасываем. Библиотечная
            # подстановка (сервер не привёз файл) — не прогресс сервера; иначе
            # чурн-манифест с одним резолвимым титулом вечно сбрасывал бы часы.
            # Часы снимает реальная доставка (``_take_from_server``) и полный
            # буфер (``_drain_when_full``).
        return ok

    def _wave(self) -> tuple[str, list[str], int, float | None]:
        return state.wave(self._cfg, self._sid)

    def _set_wave(self, sig: str, titles: list[str]) -> bool:
        # Чурн-счётчик: новый СЕРВЕРНЫЙ sig без единого .ogg = свидетельство
        # «сервер застыл». Любая доставка .ogg обнуляет счётчик.
        if sig and not sig.startswith("local:"):
            if self._tick_files:
                self._sig_changes = 0
            elif self._last_server_sig and sig != self._last_server_sig:
                self._sig_changes += 1
            self._last_server_sig = sig
        # Чурн-гвард: застрявший сервер переписывает манифест (новый sig) без
        # единого .ogg. Пока установлена ЛОКАЛЬНАЯ волна, такой серверный sig её
        # не вытесняет — ротация только при реальной доставке (``_tick_files``
        # непуст). Fail-closed: ошибка листинга оставляет локальную волну живой.
        cur_sig = state.wave(self._cfg, self._sid)[0]
        if (
            cur_sig.startswith("local:")
            and not sig.startswith("local:")
            and not self._tick_files
        ):
            return False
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

    def _library_match(self, title: str) -> str | None:
        """Резолв титула волны против Библиотеки.

        ЛОКАЛЬНАЯ волна + флаг all-format: сопоставляем ВСЕ аудиоформаты, но
        ТОЛЬКО точным совпадением нормализованного имени (титул построен из stem'а
        этого же кандидата — exact гарантирован). Серверная волна (или флаг off) —
        базовый ogg-only путь без изменений.
        """
        if self._b.local_wave_any_format and state.wave(self._cfg, self._sid)[0].startswith("local:"):
            want = titles.normalize_title(title)
            if not want:
                return None
            for name in self._library_match_names():          # SSD-first + SD, все AUDIO_EXTS
                if titles.normalize_title(os.path.splitext(name)[0]) == want:
                    return name
            return None
        return super()._library_match(title)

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
            # Реальная доставка (SSD-substitute) — прогресс: часы сбрасываем.
            self._starve_since = None
            return True
        ok = super()._take_from_server(srv, name)
        if ok:
            # Реальная доставка серверного файла — прогресс: часы сбрасываем.
            self._starve_since = None
        return ok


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
    def run_forever(self, heartbeat=None) -> None:
        """Бесконечно крутить :meth:`tick` с паузой ``poll_interval``.

        ``heartbeat`` (если задан) вызывается в НАЧАЛЕ каждой итерации — по нему
        watchdog понимает, что цикл жив. Зовём ДО ``tick``: даже если сам такт
        зависнет в сетевом вызове, удар уже отправлен, а следующий не придёт —
        watchdog сработает по таймауту.
        """
        self._stop = False
        interval = max(2, int(self._b.poll_interval or 10))
        while not self._stop:
            if heartbeat is not None:
                heartbeat()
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
        else:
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
        # GC сессий — НЕЗАВИСИМО от режима. В single-user ``tick`` раньше выходил
        # ДО этого вызова, поэтому ``browser_sessions/`` никогда не чистились
        # (утечка sid-хранилищ). Теперь уборка идёт на каждом такте во всех режимах.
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
