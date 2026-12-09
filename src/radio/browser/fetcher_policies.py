"""Политики браузерного фетчера: самопродление и локальная волна/fallback.

Вынесены из ``browser/fetcher.py`` (SRP), чтобы разгрузить ``_BrowserWaveFetcher``:

* :class:`AutoplayPolicy` - заказ-сид/отложенный заказ, троттлинг и перевыставление
  заказа при «голодании» (``_maybe_request``/``_request_stale``);
* :class:`LocalWavePolicy` - синтетическая «локальная волна» из Библиотеки и добор
  при сбое сервера (``_fallback_fill``/``_ensure_local_wave``/``_fill_from_library``).

Политики смешиваются в ``_BrowserWaveFetcher`` (``LocalWavePolicy, AutoplayPolicy,
WaveFetcher``); состояние продолжает жить в экземпляре фетчера (``_starve_since``,
``_sig_changes``, ``_pending_until``, ``_last_request_at`` и т.д.), поэтому поведение
и контракт тестов не меняются. Общие функции :func:`merged_audio_names` и
:func:`select_local_wave_titles` (плюс ``_fold_norm``) реэкспортируются из ``fetcher``.
"""

from __future__ import annotations

import hashlib
import logging
import os
import random
import time
from contextlib import nullcontext

from .. import library_util, titles
from ..wave_fetcher import AUDIO_EXT
from . import state

log = logging.getLogger(__name__)


def merged_audio_names(library: str, archive: str) -> list[str]:
    """Кандидаты из ОБОИХ корней: SSD-архив (master), затем SD-Библиотека.

    Дедуп - по разрешённому пути (SSD приоритетнее): трек, уже лежащий на SSD,
    из SD не добавляем. В результат идёт «голое» basename (в т.ч. для вложенных
    SSD-треков) - его резолвит :func:`library_util.resolve_track`.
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
            continue  # SSD - master: в очередь пойдёт SSD-вариант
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

    Титулы - ЧИСТЫЕ стемы. Дедуп по нормализованному названию (первый побеждает),
    стемы/нормы уже стоящих в очереди исключаются. При ``query == ""`` - ровно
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

    # Добор до ``size``: сид (если резолвится) первым - как голова серверной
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


class AutoplayPolicy:
    """Самопродление очереди: заказ-сид/отложенный заказ и троттлинг.

    Смешивается в ``_BrowserWaveFetcher``; читает/пишет состояние экземпляра
    (``_b``, ``_pending_until``, ``_last_request_at``, ``_starve_since``,
    ``_sig_changes``, ``_request_seen_since``) и зовёт хуки подкласса
    (``_server``/``_stall_seconds``/``_request_stale``).
    """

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

    def _waited_seconds(self) -> float | None:
        """Сколько ждём текущую волну: от последнего выставленного ``request.txt``."""
        if not self._last_request_at:
            return None
        return max(0.0, time.time() - self._last_request_at)

    def _tail_seed(self) -> str:
        """Сид новой волны - последний пункт манифеста (``""`` - нет подсказки).

        База - пусто: конкретный сид знает только браузерный фетчер
        (``_BrowserWaveFetcher._tail_seed``, там же подсказки контракта v2).
        """
        return ""

    def _maybe_request(self, srv=None) -> None:
        """Отправить запрос-сид/отложенный заказ, если канал исчерпан.

        ``srv`` - уже открытая сессия такта (её даёт ``WaveFetcher.tick``).
        Тогда второй SSH не открывается; без неё заводим свою сессию и закрываем.
        """
        now = time.time()
        if now < self._pending_until:
            return
        if now - self._last_request_at < max(1.0, float(self._b.cooldown_seconds)):
            return

        # «Голодание» с истёкшим окном: добор не помог (или выключен), а на
        # сервере залежался ``request.txt`` (застрявший сервер). Разрешаем
        # перевыставить заказ поверх него - ``put_request`` перезаписывает файл,
        # так что чужой stale-запрос не блокирует восстановление навсегда.
        stalled = (
            self._starve_since is not None
            and now - self._starve_since >= max(1.0, float(self._stall_seconds()))
        )

        # Сид - ПОСЛЕДНИЙ пункт текущего плейлиста (манифеста): продолжение
        # строится от конца, как и задумано. Если манифеста нет - первый трек
        # очереди (что слушается/будет слушаться), а при пустой очереди (всё
        # прослушали, новой волны ещё нет) - последний запомненный трек, иначе
        # автопродление навсегда застревало бы на заглушке.
        # ВАЖНО: ключи очереди - relpath внутри корня каталога, поэтому сид берём
        # как ``basename_no_ext``: иначе в запрос уходил весь путь
        # («music things music yandexmusic …») и сервер возвращал мусор.
        queue = state.get_queue(self._cfg, self._sid)
        seed = self._tail_seed() or ""
        if not seed and queue:
            seed = library_util.basename_no_ext(queue[0])
        if not seed:
            seed = library_util.basename_no_ext(
                state.get_seed(self._cfg, self._sid)
            )
        # Сид отправляем как ЧИСТЫЙ поисковый запрос (буквы/цифры/пробелы, без
        # эмодзи/символов/хвостов) - сервер ищет на YouTube именно по этому тексту.
        # Пустой после чистки сид (один мусор) отправлять нельзя: ``put_request``
        # бросает ValueError на пустой запрос.
        seed_query = titles.search_query(seed) if seed else ""

        threshold = max(0, int(self._b.server_refill_at))
        remaining = len(state.remaining(self._cfg, self._sid))
        # Сессия такта уже открыта (``WaveFetcher.tick`` передал её) - свою не заводим.
        server_ctx = nullcontext(srv) if srv is not None else self._server()
        with server_ctx as server:
            # Переиспользуем листинг такта (ОДИН ``list_files`` на такт); вне
            # такта (прямой вызов) берём свежий снимок.
            cached = getattr(self, "_tick_listing", None)
            files = cached if cached is not None else server.list_files()
            untaken = sum(1 for n in files if n.lower().endswith(AUDIO_EXT))
            # НЕ заказываем новую волну, пока на сервере остались незабранные .ogg:
            # сервер при новой пачке СТИРАЕТ старые файлы, и последний трек текущей
            # волны исчез бы, не попав ни в очередь, ни в Библиотеку (в легаси файл
            # сначала забирали, а уже потом слали запрос). Сначала фетчер добирает
            # их в очередь (`_replenish`/страховочный забор), только затем заказ.
            if untaken > 0:
                return
            # Отложенный пользовательский заказ - приоритетнее сида. Отправляем,
            # только когда канал свободен (нет request.txt) ИЛИ висящий запрос
            # залежавшийся/сервер чурнит (put_request перезаписывает файл).
            order = state.get_pending_order(self._cfg, self._sid)
            if order:
                if not server.exists(self._b.request_name) or self._request_stale(now):
                    server.put_request(order)
                    state.clear_pending_order(self._cfg, self._sid)
                    self._sig_changes = 0
                    self._request_seen_since = now
                    self._last_request_at = now
                    self._pending_until = now + float(self._b.pending_seconds)
                    # Локальная (диск) волна уже играет - «Загружаю волну…» не
                    # подделываем: музыку пользователь и так слышит.
                    if not state.wave(self._cfg, self._sid)[0].startswith("local:"):
                        state.set_pending(
                            self._cfg, True, ttl=self._b.pending_seconds, sid=self._sid
                        )
                return  # ещё небезопасно - ждём следующий такт
            # Сид-путь: без чистого сида заказывать нечего (проверяем ПОСЛЕ
            # отложенного заказа - он приоритетнее сида).
            if not seed_query:
                return
            # Текущая волна ещё не исчерпана - не заменяем её зря. Но при
            # подтверждённом «голодании» (окно истекло, файлов нет) перевыставляем
            # заказ даже поверх неисчерпанного манифеста.
            if remaining > threshold and not stalled:
                return
            # Залежавшийся ``request.txt`` в норме означает «сервер занят». При
            # «голодании» считаем его чужым/stale и перезаписываем (put_request
            # truncate) своим сидом - иначе восстановление невозможно.
            if server.exists(self._b.request_name) and not stalled:
                return
            server.put_request(seed_query)

        self._last_request_at = now
        self._pending_until = now + float(self._b.pending_seconds)
        state.set_pending(self._cfg, True, ttl=self._b.pending_seconds, sid=self._sid)
        # Заказ перевыставлен - «голодание» отработано, таймер снимаем.
        self._starve_since = None
        log.info("browser autoplay: отправлен запрос-сид %r (sid=%s)", seed_query, self._sid)


class LocalWavePolicy:
    """Синтетическая локальная волна и добор из Библиотеки при сбое сервера.

    Смешивается в ``_BrowserWaveFetcher``; читает/пишет ``_b``/``_cfg``/``_sid``,
    ``_starve_since``/``_sig_changes`` и зовёт хуки подкласса (``_wave``,
    ``_set_wave``, ``_add_local``, ``_queue_files``, ``_stall_seconds``,
    ``_wave_incoming``).
    """

    def _candidate_names(self) -> list[str]:
        """Кандидаты из ОБОИХ корней (SSD-first + SD) - см. merged_audio_names."""
        return merged_audio_names(self._cfg.paths.library, self._b.archive_dir)

    def _library_match_names(self) -> list[str]:
        """Имена для сопоставления волны: SSD-first + SD (см. ``_candidate_names``)."""
        return self._candidate_names()

    def _drain_when_full(self, srv, available: list[str]) -> None:
        """Буфер полон - «голодания» нет: снимаем устаревший таймер.

        Иначе застрявший таймер позже мог бы ложно «сработать» и заставить
        ``_maybe_request`` перевыставить заказ при уже заполненной очереди.
        """
        self._starve_since = None

    def _fallback_fill(self, srv, need: int, available=None) -> int:
        """Добрать ``need`` треков из локальной Библиотеки, если волну не отдали.

        Срабатывает только когда сервер не в силах доставить волну:

        * на старте такта на сервере НЕ было ни одного ``.ogg`` (иначе сервер
          работает - не подменяем) - ``available`` пуст;
        * и либо висит незавершённый запрос/``pending`` (``_wave_incoming``) дольше
          ``wave_stall_seconds`` (сервер застрял на bot-check и оставил
          ``request.txt``), либо манифест уже исчерпан без доставленных файлов.

        Флаг ``browser.fallback_to_library`` отключает только сам добор; таймер
        «голодания» ведётся независимо, чтобы заказ-сид всё равно мог перебить
        залежавшийся ``request.txt`` (см. ``_maybe_request``). Возвращает число
        добавленных треков (source - ``internal``).
        """
        if need <= 0:
            self._starve_since = None
            return 0
        server_files = [n for n in (available or []) if n.lower().endswith(AUDIO_EXT)]
        if server_files:
            # Сервер отдал (или ещё может отдать) файлы - fallback не нужен.
            self._starve_since = None
            return 0

        _sig, titles, cursor, _stall = self._wave()

        # A. Ротация локальной волны: текущая ЛОКАЛЬНАЯ волна уже исчерпана
        # (курсор в конце), а сервер по-прежнему пуст - перегенерируем НЕМЕДЛЕННО,
        # без окна ``wave_stall_seconds`` (окно платится один раз при установке).
        if _sig.startswith("local:") and cursor >= len(titles):
            self._ensure_local_wave()
            return 0

        # A2. Быстрый переход на диск-волну: сервер «застыл» - манифест чурнит без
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
                # Добор выключен - таймер НЕ снимаем: ``_maybe_request`` должен
                # успеть перевыставить заказ поверх залежавшегося ``request.txt``.
                return 0
            # B. Бан сервера подтверждён - ставим синтетическую локальную волну.
            # ``_starve_since`` НЕ чистим: реальный прогресс (следующий такт ->
            # ``_replenish`` -> ``_add_local``) снимет его сам.
            if self._ensure_local_wave():
                return 0
            added = self._fill_from_library(need)
            if added:
                # Буфер подпёрли локально - «голодания» больше нет.
                self._starve_since = None
            # Если не добрали (``added == 0``) - таймер оставляем по той же
            # причине: перевыставление заказа в ``_maybe_request`` ещё нужно.
            return added

        if not exhausted:
            # Волна ещё может приехать (манифест не исчерпан) - ждём такт.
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
            # Волну не отдали - отметили откат в Библиотеку.
            state.set_download_health(self._cfg, self._sid, last_fallback_ts=time.time())
        return added

    def _ensure_local_wave(self) -> bool:
        """Синтетическая «локальная волна»: манифест из локальной Библиотеки.

        Тот же формат хранения, что и у серверной волны (``state.titles``/
        ``cursor`` через ``self._set_wave``), поэтому дальнейший конвейер
        (``_replenish`` -> буфер, ``state.remaining`` -> хвост) работает без
        изменений. Заголовки - ЧИСТЫЕ показные стемы (без ``.ogg``/relpath);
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
        # Резолвимость сида - по тому же (формат-фильтрованному) пулу.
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
        # ANTI-THRASH: волна из одного сида (или пустая) запрещена - иначе чурн.
        if not [t for t in titles_list if t != seed_ok]:
            return False
        sig = "local:" + hashlib.sha256(
            ("\n".join(titles_list) + "|" + str(time.time())).encode("utf-8")
        ).hexdigest()[:16]
        ok = self._set_wave(sig, titles_list)
        if ok:
            # Переключились на диск-волну: «Загружаю серверную…» и «сервер жив»
            # больше не соответствуют реальности - снимаем pending и метим
            # откат в Библиотеку (здоровье станет 'down'/красным).
            state.set_pending(self._cfg, False, sid=self._sid)
            state.set_download_health(
                self._cfg, self._sid, last_fallback_ts=time.time()
            )
        return ok
