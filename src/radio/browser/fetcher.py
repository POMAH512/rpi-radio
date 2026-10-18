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

import faulthandler
import hashlib
import logging
import os
import random
import time

from .. import library_util, titles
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


def merged_audio_names(library: str, archive: str) -> list[str]:
    """Кандидаты из ОБОИХ корней: SSD-архив (master), затем SD-Библиотека.

    Дедуп — по разрешённому пути (SSD приоритетнее): трек, уже лежащий на SSD,
    из SD не добавляем. В результат идёт «голое» basename (в т.ч. для вложенных
    SSD-треков) — его резолвит :func:`library_util.resolve_track`.
    """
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


#: Свёртка е/э и ё/е ТОЛЬКО для сравнения запроса в tier-2 селекторе (движок
#: покрывает фаззи, когда жив; фолбэк должен ловить «дефо»->«дэфо»). Нормализацию
#: ``titles.normalize_title`` (общий контракт с сервером) не трогаем.
_FOLD_MAP = str.maketrans("эё", "ее")


def _fold_norm(s: str) -> str:
    """Свернуть е/э и ё/е в строке (уже нормализованной/нижнем регистре)."""
    return s.translate(_FOLD_MAP)


def select_local_wave_titles(
    pool, query, queue, size, any_format, seed_stem=""
) -> list[str]:
    """Собрать титулы локальной волны: query-матчи -> сид -> случайный добор.

    Титулы — ЧИСТЫЕ стемы. Дедуп по нормализованному названию (первый побеждает),
    стемы/нормы уже стоящих в очереди исключаются. При ``query == ""`` — ровно
    сегодняшнее поведение (сид + случайный добор).
    """
    # (stem, norm, fold) в порядке пула; сравнение запроса идёт по fold.
    norm_keys: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for c in pool:
        if not any_format and not str(c).lower().endswith(AUDIO_EXT):
            continue
        stem = library_util.basename_no_ext(c)
        norm = titles.normalize_title(stem)
        if not norm or norm in seen:
            continue
        seen.add(norm)
        norm_keys.append((stem, norm, _fold_norm(norm)))

    q_stems = {library_util.basename_no_ext(x) for x in queue}
    q_norms = {titles.normalize_title(library_util.basename_no_ext(x)) for x in queue}

    chosen: list[str] = []
    chosen_norms: set[str] = set()

    def _take(stem: str, norm: str) -> None:
        if norm in chosen_norms or stem in q_stems or norm in q_norms:
            return
        chosen.append(stem)
        chosen_norms.add(norm)

    q = titles.normalize_title(query)
    if q:
        # Сравниваем по fold-ключу (е/э, ё/е), installed stems остаются raw.
        qf = _fold_norm(q)
        q_tokens = qf.split()
        tiers = (
            lambda n: n == qf,                         # точное
            lambda n: qf in n,                         # вхождение запроса
            lambda n: n in qf and len(qf) >= 10,       # обратное вхождение (фаззи)
            lambda n: bool(q_tokens) and all(t in n for t in q_tokens),  # все токены
        )
        for pred in tiers:
            for stem, norm, norm_fold in norm_keys:
                if pred(norm_fold):
                    _take(stem, norm)

    # Добор до ``size``: сид (если резолвится) первым — как голова серверной
    # волны (present-skip дальше его пропустит), затем случайные.
    seed_norm = titles.normalize_title(seed_stem) if seed_stem else ""
    if seed_stem and seed_norm in seen and seed_norm not in chosen_norms:
        chosen.append(seed_stem)
        chosen_norms.add(seed_norm)
    rest = [(s, n) for s, n, _f in norm_keys if n not in chosen_norms]
    rng = random.Random(f"local:{time.time_ns()}")
    rng.shuffle(rest)
    for stem, norm in rest:
        if len(chosen) >= size:
            break
        _take(stem, norm)
    return chosen[: max(1, int(size))]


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

        _sig, titles, cursor, _stall = self._wave()

        # A. Ротация локальной волны: текущая ЛОКАЛЬНАЯ волна уже исчерпана
        # (курсор в конце), а сервер по-прежнему пуст — перегенерируем НЕМЕДЛЕННО,
        # без окна ``wave_stall_seconds`` (окно платится один раз при установке).
        if _sig.startswith("local:") and cursor >= len(titles):
            self._ensure_local_wave()
            return 0

        # A2. Быстрый переход на диск-волну: сервер «застыл» — манифест чурнит без
        # .ogg N раз подряд. Ставим локальную волну сразу, не платя wave_stall_seconds.
        # ``_starve_since`` НЕ трогаем: при реальной доставке .ogg счётчик обнулится
        # и серверная волна вернётся штатным путём (revert).
        if (
            self._b.local_wave_fast_churn
            and self._sig_changes >= self._b.local_wave_fast_churn
            and self._ensure_local_wave()
        ):
            return 0

        now = time.time()
        incoming = self._wave_incoming(srv)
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
            # B. Бан сервера подтверждён — ставим синтетическую локальную волну.
            # ``_starve_since`` НЕ чистим: реальный прогресс (следующий такт ->
            # ``_replenish`` -> ``_add_local``) снимет его сам.
            if self._ensure_local_wave():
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
        # C. Локальная волна как штатный генератор (вместо произвольного добора).
        if self._ensure_local_wave():
            self._starve_since = None
            return 0
        self._starve_since = None
        return self._fill_from_library(need)

    def _candidate_names(self) -> list[str]:
        """Кандидаты из ОБОИХ корней (SSD-first + SD) — см. merged_audio_names."""
        return merged_audio_names(self._cfg.paths.library, self._b.archive_dir)

    def _library_match_names(self) -> list[str]:
        """Имена для сопоставления волны: SSD-first + SD (см. ``_candidate_names``)."""
        return self._candidate_names()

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

    def _ensure_local_wave(self) -> bool:
        """Синтетическая «локальная волна»: манифест из локальной Библиотеки.

        Тот же формат хранения, что и у серверной волны (``state.titles``/
        ``cursor`` через ``self._set_wave``), поэтому дальнейший конвейер
        (``_replenish`` -> буфер, ``state.remaining`` -> хвост) работает без
        изменений. Заголовки — ЧИСТЫЕ показные стемы (без ``.ogg``/relpath);
        первым идёт сид (как у серверной волны), он проходит present-skip и не
        дублируется в очереди.

        Возвращает ``True``, если манифест реально установлен. Пустой пул
        «прочих» (все стемы уже в очереди) -> ``False`` и НЕ ставим seed-only
        волну (иначе она бы чурнила каждый такт).
        """
        if not self._b.local_wave or not self._b.fallback_to_library:
            return False
        pool = merged_audio_names(self._cfg.paths.library, self._b.archive_dir)
        queue = state.get_queue(self._cfg, self._sid)
        seed_stem = (library_util.basename_no_ext(queue[0]) if queue else "")
        if not seed_stem:
            s = state.get_seed(self._cfg, self._sid)
            seed_stem = library_util.basename_no_ext(s) if s else ""
        # Резолвимость сида — по тому же (формат-фильтрованному) пулу.
        pool_norms = {
            titles.normalize_title(library_util.basename_no_ext(c))
            for c in pool
            if self._b.local_wave_any_format or str(c).lower().endswith(AUDIO_EXT)
        }
        seed_ok = (
            seed_stem
            if seed_stem and titles.normalize_title(seed_stem) in pool_norms
            else ""
        )
        titles_list = select_local_wave_titles(
            pool, "", queue, self._b.local_wave_size, self._b.local_wave_any_format, seed_ok
        )
        # ANTI-THRASH: волна из одного сида (или пустая) запрещена — иначе чурн.
        if not [t for t in titles_list if t != seed_ok]:
            return False
        sig = "local:" + hashlib.sha256(
            ("\n".join(titles_list) + "|" + str(time.time())).encode("utf-8")
        ).hexdigest()[:16]
        ok = self._set_wave(sig, titles_list)
        if ok:
            # Переключились на диск-волну: «Загружаю серверную…» и «сервер жив»
            # больше не соответствуют реальности — снимаем pending и метим
            # откат в Библиотеку (здоровье станет 'down'/красным).
            state.set_pending(self._cfg, False, sid=self._sid)
            state.set_download_health(
                self._cfg, self._sid, last_fallback_ts=time.time()
            )
        return ok

    # --- самопродление ----------------------------------------------------
    def _request_stale(self, now) -> bool:
        """Считать ли висящий ``request.txt`` залежавшимся/чурнящим.

        Истина, если сервер чурнит манифест без доставки (``_sig_changes``) ИЛИ
        ``request.txt`` висит непрерывно дольше ``order_takeover_seconds``.
        """
        return (
            bool(self._b.local_wave_fast_churn)
            and self._sig_changes >= self._b.local_wave_fast_churn
        ) or (
            self._request_seen_since is not None
            and now - self._request_seen_since
            >= max(1.0, float(self._b.order_takeover_seconds))
        )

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
        # Сид отправляем как ЧИСТЫЙ поисковый запрос (буквы/цифры/пробелы, без
        # эмодзи/символов/хвостов) — сервер ищет на YouTube именно по этому тексту.
        # Пустой после чистки сид (один мусор) отправлять нельзя: ``put_request``
        # бросает ValueError на пустой запрос.
        seed_query = titles.search_query(seed) if seed else ""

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
            # Отложенный пользовательский заказ — приоритетнее сида. Отправляем,
            # только когда канал свободен (нет request.txt) ИЛИ висящий запрос
            # залежавшийся/сервер чурнит (put_request перезаписывает файл).
            order = state.get_pending_order(self._cfg, self._sid)
            if order:
                if not srv.exists(self._b.request_name) or self._request_stale(now):
                    srv.put_request(order)
                    state.clear_pending_order(self._cfg, self._sid)
                    self._sig_changes = 0
                    self._request_seen_since = now
                    self._last_request_at = now
                    self._pending_until = now + float(self._b.pending_seconds)
                    # Локальная (диск) волна уже играет — «Загружаю волну…» не
                    # подделываем: музыку пользователь и так слышит.
                    if not state.wave(self._cfg, self._sid)[0].startswith("local:"):
                        state.set_pending(
                            self._cfg, True, ttl=self._b.pending_seconds, sid=self._sid
                        )
                return  # ещё небезопасно — ждём следующий такт
            # Сид-путь: без чистого сида заказывать нечего (проверяем ПОСЛЕ
            # отложенного заказа — он приоритетнее сида).
            if not seed_query:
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
            srv.put_request(seed_query)

        self._last_request_at = now
        self._pending_until = now + float(self._b.pending_seconds)
        state.set_pending(self._cfg, True, ttl=self._b.pending_seconds, sid=self._sid)
        # Заказ перевыставлен — «голодание» отработано, таймер снимаем.
        self._starve_since = None
        log.info("browser autoplay: отправлен запрос-сид %r (sid=%s)", seed_query, self._sid)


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
