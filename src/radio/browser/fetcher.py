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

from .. import library_util, media_index, titles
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


def _rel_key(cfg: Config, bcfg, abs_path: str) -> str:
    """Ключ трека — posix-relpath внутри СВОЕГО корня (SSD приоритетнее)."""
    for root in (getattr(bcfg, "archive_dir", "") or "", cfg.paths.library):
        if not root:
            continue
        base = os.path.realpath(str(root))
        full = os.path.realpath(str(abs_path))
        if full.startswith(base + os.sep):
            return os.path.relpath(full, base).replace(os.sep, "/")
    return os.path.basename(str(abs_path))


def reconcile_queue(cfg: Config, bcfg, sid: str = "public") -> list[str]:
    """Очередь сессии: только живые треки, ключи канонизированы (relpath).

    Единственная точка сверки состояния с диском. Делает три вещи:

    * вычищает «призраков» — пункты, чьего файла больше нет (файлы исчезают
      снаружи: ночная выкладка SD→SSD, чистка дублей, правки по шаре);
    * переводит старые ключи (basename) в позиционные relpath'ы внутри корня —
      это убирает неоднозначность «два файла с одним именем» и делает «где
      лежит» данными каталога, а не догадкой;
    * схлопывает дубли по ключу.

    Каталог (``media_index``) сам лечит протухшие записи и пишет лог, поэтому
    здесь достаточно INFO о том, что именно изменилось в очереди.
    """
    names = state.get_queue(cfg, sid)
    if not names:
        return names
    out: list[str] = []
    seen: set[str] = set()
    dropped: list[str] = []
    remapped: list[tuple[str, str]] = []
    for name in names:
        hit = media_index.lookup(cfg, bcfg, name)
        if hit is None and "/" not in name:
            # Легаси-ключ: голый basename мог указывать на вложенный SSD-трек.
            hit = media_index.resolve_by_title(
                cfg, bcfg, library_util.basename_no_ext(name)
            )
        if hit is None:
            dropped.append(name)
            continue
        key = _rel_key(cfg, bcfg, hit[0])
        if key != name:
            remapped.append((name, key))
        if key in seen:
            continue
        seen.add(key)
        out.append(key)
    if dropped or remapped:
        state.set_queue(cfg, out, sid=sid)
        if dropped:
            # Имена в логе — единственный след, если файл убрал кто-то снаружи.
            log.info(
                "browser queue[sid=%s]: вычищено исчезнувших файлов: %d (%s)",
                sid,
                len(dropped),
                "; ".join(dropped[:5]) + (" …" if len(dropped) > 5 else ""),
            )
        if remapped:
            log.info(
                "browser queue[sid=%s]: ключи переведены на relpath: %d (%s)",
                sid,
                len(remapped),
                "; ".join(f"{old} -> {new}" for old, new in remapped[:3]),
            )
    return out


#: Как часто (сек) в многопользовательском режиме чистим старые сессии.
_GC_INTERVAL = 3600.0
#: Как часто (сек) пересобираем каталог медиа ПОЛНЫМ обходом.
#:
#: Полный обход — 7700 файлов на HDD, а меняется библиотека только ночью (перенос
#: SD→SSD в 03:00 + чистка дублей) и по мере скачивания с сервера. Скачивание и
#: удаление обновляют каталог ТОЧЕЧНО (`add`/`remove`), пропавшие файлы ловит
#: самолечение при первом обращении, поэтому частый полный скан не нужен — он тут
#: только страховка от «тихих» изменений снаружи (руками по шаре, мимо радио).
_INDEX_INTERVAL = 6 * 3600.0
#: Пустые сессии (нет очереди/волны/pending) удаляем раньше общего TTL.
_EMPTY_TTL = 3600.0
#: Через сколько секунд без удара heartbeat считать фетчер зависшим (0 = выключить).
DEFAULT_WATCHDOG_SECONDS = 300.0

#: Пороги (сек) ожидания волны и множители периода опроса.
#:
#: Пока сессия ждёт волну (``pending``), опрашивать сервер каждые
#: ``poll_interval`` незачем: первый опрос — сразу, дальше период растёт с
#: временем ожидания (30 → 45 → 60 с при базе 30). Растёт по ВРЕМЕНИ, а не по
#: числу тактов: флаг ``pending`` гаснет, как только сервер съел ``request.txt``,
#: и счётчик тактов на этом сбрасывался (замер 26.10.2026 на RPi3).
PENDING_BACKOFF_AFTER = (15.0, 30.0, 50.0, 80.0, 120.0)
PENDING_BACKOFF_STEPS = (1.0, 1.5, 2.0, 3.0, 4.5, 6.0)
#: Потолок периода опроса в ожидании волны, сек.
IDLE_POLL_INTERVAL = 60.0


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
        #: Момент (time.time()), с которого сессия ждёт волну: от него считается
        #: backoff опроса сервера (``next_interval``).
        self._pending_since: float | None = None
        #: Читался ли серверный манифест хотя бы раз в этой сессии. ``False`` —
        #: первый такт всегда идёт в сеть (иначе не узнать, есть ли волна).
        self._manifest_seen: bool = False
        #: Счётчик тактов «pending_order ждёт волну» (для снятия залипшего pending).
        self._pending_drop_ticks: int = 0
        #: Запрос, к которому относится счётчик (сбрасываем при новом заказе).
        self._pending_drop_order: str = ""
        #: Снимок прогресса на прошлом СЕТЕВОМ такте: ``(sig, len(queue),
        #: last_seen, pending)``. Сравниваем с текущим, чтобы отличить реальный
        #: прогресс от служебных записей state (они снимок не меняют).
        self._stuck_snapshot: tuple | None = None
        #: Последнее состояние волны/очереди для INFO-лога (не спамим в простое).
        self._last_wave_log: tuple | None = None
        #: Длина очереди в начале такта — «сколько треков пришло» за такт.
        self._queue_len_before_tick: int = 0

    # --- сервер -----------------------------------------------------------
    def _server(self) -> MusicServer:
        scfg = session_server_cfg(self._server_cfg, self._b, self._sid)
        if self._server_factory is not None:
            return self._server_factory(scfg)
        from .config import server_holder
        return MusicServer(server_holder(scfg))

    # --- активность сессии ------------------------------------------------
    def is_active(self) -> bool:
        """Была ли ПОЛЬЗОВАТЕЛЬСКАЯ активность за ``browser.session_active_seconds``.

        Признак — ``state.last_seen``, который обновляет только ``state.touch``
        (HTTP-действия пользователя: заказ, advance, правка очереди). Служебные
        записи фетчера его НЕ трогают: иначе окно активности не истекало бы
        (замер 27.10.2026: sid с записью каждые ~19 с держал ~190-200 SFTP/ч).
        Вернувшийся пользователь будит сессию через ``touch``.

        Спящая сессия не ходит в сеть и ничего не пишет в state (запись сама по
        себе не должна продлевать активность).
        """
        try:
            return state.is_active(
                self._cfg, self._sid, float(self._b.session_active_seconds)
            )
        except Exception:  # noqa: BLE001 — неизвестность не должна глушить сессию
            return True

    # --- гейт «сеть не нужна» --------------------------------------------
    def network_needed(self) -> bool:
        """Нужен ли этой сессии SFTP на этом такте.

        Сеть нужна, если хотя бы одно:

        * ``pending`` — ждём волну/ответ сервера;
        * в канале висит ``request.txt`` (``_request_present`` из прошлого
          листинга — без нового соединения);
        * сессия АКТИВНА и очередь меньше ``list_target`` — нужен добор
          (у спящей неполная очередь сама по себе сеть не будит);
        * есть отложенный пользовательский заказ (``pending_order``);
        * серверный манифест ещё ни разу не читался в этой сессии.

        Иначе сессия «насыщена»: достаточно локальной логики, соединение не
        открываем (ноль ``connect()`` в простое).
        """
        try:
            if self._is_pending():
                return True
            if self._request_present:
                return True
            if self.is_active() and len(self._queue_files()) < self._list_target():
                return True
            if state.get_pending_order(self._cfg, self._sid):
                return True
            return not self._manifest_seen
        except Exception:  # noqa: BLE001 — состояние может быть недоступно
            # Неизвестность трактуем как «сеть нужна» (лучше лишний опрос, чем
            # залипшая очередь).
            return True

    def tick(self) -> None:
        """Такт сессии: в сеть — только если сессия активна и сеть нужна.

        Спящая сессия (``last_seen`` старше ``session_active_seconds``) не
        открывает SFTP и не пишет state — ноль ``connect()``/``list_files()``.
        Активная, но насыщенная сессия тоже не ходит в сеть (см.
        ``network_needed``).
        """
        if not self.is_active():
            log.debug(
                "%s: сессия спит (sid=%s, last_seen старше %.0f с) — без SFTP",
                self.label,
                self._sid,
                float(self._b.session_active_seconds),
            )
            return
        if not self.network_needed():
            log.debug(
                "%s: сеть не нужна (sid=%s) — локальный такт",
                self.label,
                self._sid,
            )
            return
        self._capture_tick_start()
        try:
            super().tick()
        finally:
            # Счётчик залипания ведём и при сбое такта (сеть/SFTP): «сетевой
            # такт без прогресса» — это ровно наш случай. Хук сам ловит ошибки.
            self._track_stuck_pending()
        # Манифест прочитан в этой сессии: дальше при насыщенной очереди сеть
        # можно не трогать (см. ``network_needed``).
        self._manifest_seen = True
        # Сервер ответил в этом такте (листинг/манифест прошли) — «здоровье»
        # обновляем сразу, а не только при скачивании трека: иначе после одного
        # локального фолбэка флаг ``down`` висел часами, хотя SFTP работал
        # (замер 27.10.2026: ``download.state=down`` при живом канале).
        try:
            state.set_download_health(
                self._cfg, self._sid, last_server_ok_ts=time.time()
            )
        except Exception:  # noqa: BLE001 — здоровье не должно ронять такт
            log.debug("%s: download_health не обновился", self.label, exc_info=True)

    def _capture_tick_start(self) -> None:
        """Запомнить очередь до такта (для «пришло N» в INFO-логе)."""
        try:
            self._queue_len_before_tick = len(self._queue_files())
        except Exception:  # noqa: BLE001 — снимок не должен мешать такту
            self._queue_len_before_tick = 0

    def _reset_pending_drop(self) -> None:
        """Забыть счётчик залипания (снятие/ручной сброс/пустой заказ)."""
        self._pending_drop_ticks = 0
        self._pending_drop_order = ""
        self._stuck_snapshot = None

    def _track_stuck_pending(self) -> None:
        """Снять залипший ``pending_order``, который не приносит прогресса.

        Счётчик живёт в ПАМЯТИ фетчера (per-sid) и сознательно не зависит от
        записей state: ``_save`` из ``set_pending``/``set_wave``/``set_stall``/
        ``set_seed``/``set_queue`` его НЕ сбрасывает (иначе счётчик обнулялся в
        том же такте и заказ висел вечно — дефект 27.10.2026).

        На каждом СЕТЕВОМ такте: если ``pending_order`` непустой и прогресса нет
        (sig волны не сменился, очередь не выросла, пользователь не трогал
        сессию, ``pending`` не снимался) — ``+1``. При
        ``browser.pending_drop_ticks`` подряд снимаем ``pending``, чистим заказ
        и пишем WARNING с sid/текстом. ``0`` — выключено.
        """
        try:
            limit = int(self._b.pending_drop_ticks)
        except (TypeError, ValueError):
            limit = 0
        if limit <= 0:
            return
        try:
            order = state.get_pending_order(self._cfg, self._sid)
            if not order:
                self._reset_pending_drop()
                return
            sig = state.wave(self._cfg, self._sid)[0]
            queue_len = len(self._queue_files())
            seen = state.last_seen(self._cfg, self._sid)
            pending = self._is_pending()
            snapshot = (sig, queue_len, seen, pending)
            if order != self._pending_drop_order:
                had_order = bool(self._pending_drop_order)
                self._pending_drop_order = order
                self._pending_drop_ticks = 0
                self._stuck_snapshot = snapshot
                if had_order:
                    # Новый заказ пользователя: отсчёт с нуля, этот такт не
                    # штрафуем (заказ поставлен только что).
                    return
                # Первый раз видим заказ — текущий такт уже идёт в счёт.
            else:
                prev = self._stuck_snapshot
                progressed = prev is not None and (
                    sig != prev[0]              # пришла/сменилась волна
                    or queue_len > prev[1]      # в очередь добавились треки
                    or seen != prev[2]          # пользователь трогал сессию
                    or (prev[3] and not pending)  # pending сняли вручную/волной
                )
                self._stuck_snapshot = snapshot
                if progressed:
                    self._pending_drop_ticks = 0
                    return
            self._pending_drop_ticks += 1
            if self._pending_drop_ticks < limit:
                return
            query = self._pending_drop_order
            self._set_pending(False)
            state.clear_pending_order(self._cfg, self._sid)
            self._reset_pending_drop()
            log.warning(
                "%s[sid=%s]: pending висит %d тактов без прогресса — снимаю "
                "pending_order (запрос=%r)",
                self.label,
                self._sid,
                limit,
                query,
            )
        except Exception:  # noqa: BLE001 — сброс не должен ломать такт
            log.debug("%s: не удалось отследить pending", self.label, exc_info=True)

    # --- хуки: очередь/волна в browser.state (на сессию) ------------------
    def _ensure_remote_dir(self, srv: MusicServer) -> None:
        srv.ensure_dir()
        try:
            raw = srv.list_files()
        except Exception:  # noqa: BLE001 — листинг внешнего сервера
            # fail-closed: ошибка листинга = «чурн» -> локальную волну НЕ вытесняем.
            # Поля счётчика НЕ трогаем (сохраняем прошлое свидетельство).
            self._tick_files = []
            self._tick_listing = None
            return
        # Листинг такта — один на такт (его же переиспользует ``tick``/автозаказ).
        self._tick_listing = raw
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

    def next_interval(self, base: int) -> int:
        """Период опроса ЭТОЙ сессии: растёт, пока волна в пути.

        Пока ``pending`` поднят, сервер обычно отвечает за секунды-десятки
        секунд; спешить каждые ``poll_interval`` незачем. Первый опрос — сразу
        ``base``, затем множитель по времени ожидания
        (:data:`PENDING_BACKOFF_AFTER` → :data:`PENDING_BACKOFF_STEPS`), потолок —
        :data:`IDLE_POLL_INTERVAL`.

        Считаем по ВРЕМЕНИ, а не по числу тактов: ``_set_pending(False)`` гасит
        флаг, как только сервер съел ``request.txt``, и счётчик тактов сбрасывался.

        Если сеть сессии не нужна (очередь полна, волны/заказа нет), период —
        :data:`IDLE_POLL_INTERVAL` (60 с), иначе ``base``. Спящая сессия тоже
        опрашивается редко: пока её не тронут, SFTP не нужен.
        """
        if not self.is_active():
            # Сессия спит: такт всё равно ничего не сделает — не будим цикл.
            self._pending_since = None
            return int(max(base, IDLE_POLL_INTERVAL))
        try:
            pending = self._is_pending()
        except Exception:  # noqa: BLE001 — состояние может быть недоступно
            return base
        if not pending:
            self._pending_since = None
            try:
                needed = self.network_needed()
            except Exception:  # noqa: BLE001 — гейт не должен ломать цикл
                return base
            return base if needed else int(max(base, IDLE_POLL_INTERVAL))
        now = time.time()
        if self._pending_since is None:
            self._pending_since = now
            return base
        waited = max(0.0, now - self._pending_since)
        index = sum(1 for edge in PENDING_BACKOFF_AFTER if waited >= edge)
        grown = base * PENDING_BACKOFF_STEPS[index]
        return int(min(grown, max(base, IDLE_POLL_INTERVAL)))

    def _request_name(self) -> str:
        return self._b.request_name

    def _playlist_name(self) -> str:
        return self._b.playlist_name

    def _known_name(self) -> str:
        return self._b.known_name

    def _push_known(self) -> bool:
        return bool(self._b.push_known)

    def _queue_files(self) -> list[str]:
        # Сверка с диском на каждом чтении: трек могли удалить прямо на шаре
        # (см. ``prune_missing``). Призрак иначе занимает слот в очереди и как
        # «текущий» ломает play.
        return reconcile_queue(self._cfg, self._b, self._sid)

    def _add_local(self, name: str) -> bool:
        ok = state.add_local(self._cfg, name, self._sid)
        if ok:
            # Каталог — единая правда «что и где лежит»: пополняем сразу, не
            # дожидаясь планового sync.
            hit = library_util.resolve_track(
                self._cfg.paths.library, self._b.archive_dir, name
            )
            if hit is not None:
                media_index.add(self._cfg, self._b, hit[0])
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

    def _wave_meta(self) -> tuple[dict[str, str], dict[str, str]]:
        """``(ids, hints)`` волны из файла сессии (контракт v2)."""
        return state.wave_meta(self._cfg, self._sid)

    def _recent_norms(self) -> set[str]:
        """Нормы треков, игравших в окне антиповтора этой сессии.

        Окно — ``browser.repeat_guard_minutes`` (``0``/``<=0`` — выключено).
        История живёт в файле сессии (``state.played``), её пишут HTTP-действия
        пользователя и ``note_head``.
        """
        try:
            minutes = float(self._b.repeat_guard_minutes or 0)
        except (TypeError, ValueError):
            return set()
        if minutes <= 0:
            return set()
        try:
            return state.recent_norms(self._cfg, self._sid, minutes)
        except Exception:  # noqa: BLE001 — антиповтор не должен ломать такт
            log.debug("%s: не удалось прочитать историю прослушиваний", self.label, exc_info=True)
            return set()

    def _tail_seed(self) -> str:
        """Сид новой волны — ПОСЛЕДНИЙ пункт текущего манифеста (плейлиста).

        Продолжение строим от конца плейлиста: доиграли до последнего трека —
        новая волна вокруг него. Раньше сидом был трек, случайно игравший в
        момент, когда хвост опустел (на 1-2 трека раньше конца). Если у пункта
        есть подсказка «это наш файл» — сидом идёт настоящее имя файла (а не
        локализованный заголовок из микса).
        """
        try:
            _sig, titles_list, _cursor, _stall = self._wave()
            ids, hints = state.wave_meta(self._cfg, self._sid)
        except Exception:  # noqa: BLE001 — сид не должен ломать заказ
            log.debug("%s: не удалось прочитать хвост для сида", self.label, exc_info=True)
            return ""
        for title in reversed(list(titles_list)):
            text = str(title or "").strip()
            if not text:
                continue
            want = titles.normalize_title(text)
            hint = hints.get(want, "") if want else ""
            if hint and self._hint_trusted(want, hint, ids.get(want, "")):
                local = self._local_by_hint(hint)
                if local:
                    return library_util.basename_no_ext(local)
            return text
        return ""

    def _set_wave(
        self,
        sig: str,
        titles: list[str],
        ids: dict[str, str] | None = None,
        hints: dict[str, str] | None = None,
    ) -> bool:
        # Чурн-счётчик: новый СЕРВЕРНЫЙ sig без единого .ogg = свидетельство
        # «сервер застыл». Любая доставка .ogg обнуляет счётчик. Манифест v2 с
        # подсказками — тоже реальная работа сервера: плейлист из 6 может целиком
        # состоять из треков, которые у нас уже есть (скачивать нечего, .ogg в
        # канале нет), и это НЕ «застрявший сервер».
        real_wave = bool(self._tick_files) or bool(hints)
        if sig and not sig.startswith("local:"):
            if real_wave:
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
            and not real_wave
        ):
            return False
        # Косметический «чурн» застрявшего сервера (новый ``playlist.txt`` каждые
        # ~30-45с без единого ``.ogg``) НЕ новая волна: сбрасывать здесь таймер
        # «голодания» нельзя — он не успеет истечь, и локальное восстановление
        # (fallback/перезаказ) будет недостижимо. Часы снимает только реальный
        # прогресс: добавленный трек (``_add_local``), полный буфер
        # (``_drain_when_full``) или успешный добор. Сброс ``cursor``/
        # ``stall_since`` в ``state.set_wave`` (для настоящих волн) не трогаем.
        # ``ids``/``hints`` (контракт v2) пишутся только для новой волны; у
        # локальной волны их нет — прежние подсказки не «протекают».
        return state.set_wave(
            self._cfg, sig, titles, sid=self._sid, ids=ids, hints=hints
        )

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

    def _after_tick(self, srv=None) -> None:
        """Автозаказ в ТОЙ ЖЕ сессии такта (второй SSH не открываем)."""
        self._log_wave_state()
        self._maybe_request(srv=srv)

    def _log_wave_state(self) -> None:
        """INFO о приходе/доставке волны (один раз на изменение состояния).

        Нужен для повторного замера: видно, сколько пунктов в очереди, сколько
        ещё ожидается, был ли ``request.txt``, поднят ли ``pending`` и сколько
        треков реально пришло с прошлого лога. В простое тактов нет вовсе, так
        что строки не спамят.
        """
        try:
            _sig, _titles, _cursor, _stall = state.wave(self._cfg, self._sid)
            queue = state.get_queue(self._cfg, self._sid)
            pending = self._is_pending()
            expected = len(state.remaining(self._cfg, self._sid))
            request = bool(self._request_present)
            snapshot = (tuple(queue), _sig, pending, request)
            if snapshot == self._last_wave_log:
                return
            arrived = max(0, len(queue) - self._queue_len_before_tick)
            self._last_wave_log = snapshot
            log.info(
                "%s[sid=%s]: wave: пунктов %d, expected=%d, pending=%s, "
                "request=%s, пришло %d",
                self.label,
                self._sid,
                len(queue),
                expected,
                pending,
                request,
                arrived,
            )
        except Exception:  # noqa: BLE001 — лог не должен ломать такт
            log.debug("%s: не удалось описать состояние волны", self.label, exc_info=True)

    def _after_download(self, name: str) -> None:
        """Серверный файл реально скачан → сервер/YouTube отработал."""
        state.set_download_health(self._cfg, self._sid, last_server_ok_ts=time.time())

    def _library_names(self) -> list[str]:
        """``known.txt``: всё, что у нас ЕСТЬ (SD-стейджинг + SSD-архив).

        Источник — каталог ``media_index``: единая правда «что и где лежит».
        Отдаём stems (без расширения), дедуплицированные по
        ``normalize_title`` — ровно тот вид, который ждёт серверный
        ``known.txt``. Каталог синкается на старте и по расписанию; если он пуст
        (первый запуск, сбой записи), пересобираем прямо здесь.
        """
        if not media_index.load(self._cfg).get("entries"):
            media_index.sync(self._cfg, self._b)
        return media_index.known_titles(self._cfg)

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
        self._last_index = 0.0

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
        # Каталог медиа — на старте до первого такта: от него зависят known.txt,
        # резолв треков и очередей.
        self._sync_index(force=True)
        # Гигиена на старте: мусорные сессии (``sim-diag-*``, старые UUID) не
        # должны переживать первый такт. Дальше — раз в ``_GC_INTERVAL``.
        self._maybe_gc()
        while not self._stop:
            if heartbeat is not None:
                heartbeat()
            try:
                self.tick()
            except Exception:
                log.exception("browser fetch tick failed")
            interval = self._next_interval()
            for _ in range(interval):
                if self._stop:
                    break
                time.sleep(1)

    def _next_interval(self) -> int:
        """Пауза до следующего такта: минимум по сессиям (backoff в ожидании).

        Одна сессия, ждущая волну, не должна тормозить остальные: берём
        минимальный период среди активных фетчеров. Если сети не ждёт НИ ОДНА
        сессия — спим :data:`IDLE_POLL_INTERVAL` (60 с); новая сессия появится
        из HTTP-запроса и попадёт в следующий такт.
        """
        base = max(2, int(self._b.poll_interval or 10))
        try:
            intervals = [f.next_interval(base) for f in list(self._fetchers.values())]
        except Exception:  # noqa: BLE001 — backoff не должен ломать цикл
            log.debug("browser fetch: не удалось посчитать интервал", exc_info=True)
            return base
        if not intervals:
            return base
        return max(2, min(intervals))

    def stop(self) -> None:
        self._stop = True

    def tick(self) -> None:
        self._sync_index()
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
        except Exception:  # noqa: BLE001 — уборка не должна ронять цикл
            log.debug("browser sessions gc failed", exc_info=True)
            return
        # Записи RAM-фетчеров удалённых сессий больше не нужны: иначе ``_fetchers``
        # копит ``sim-diag-*``/старые UUID (и они участвуют в расчёте интервала).
        try:
            live = set(state.list_sessions(self._cfg))
        except Exception:  # noqa: BLE001 — список сессий не критичен
            live = set(self._fetchers)
        if not self._b.multiuser:
            # Легаси-канал обслуживается всегда, даже если файла состояния ещё нет.
            live.add("public")
        stale = [sid for sid in list(self._fetchers) if sid not in live]
        for sid in stale:
            self._fetchers.pop(sid, None)
        if removed or stale:
            log.info(
                "browser sessions gc: removed %d, fetch state dropped %d",
                removed,
                len(stale),
            )

    def _sync_index(self, force: bool = False) -> None:
        """Плановая пересборка каталога медиа (``media_index``).

        Каталог — единственная правда «что и где лежит»: ``known.txt`` на сервер,
        резолв треков плеером, сверка очередей. Диск меняется снаружи (ночная
        выкладка SD→SSD, чистка дублей, правки по шаре), поэтому полный sync идёт
        регулярно, а не только на старте. Ошибка не должна ронять такт.
        """
        now = time.time()
        if not force and now - self._last_index < _INDEX_INTERVAL:
            return
        self._last_index = now
        try:
            media_index.sync(self._cfg, self._b)
            st = media_index.stats(self._cfg)
        except Exception:  # noqa: BLE001 — каталог вторичен относительно волны
            log.exception("media_index: не удалось пересобрать каталог")
            return
        log.info(
            "media_index: записей %d (sd %d, ssd %d)",
            st.get("entries", 0),
            st.get("sd", 0),
            st.get("ssd", 0),
        )
