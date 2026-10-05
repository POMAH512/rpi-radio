"""Автопродление «бесконечного радио».

Идея (как в старом Pi-side `yt.py`): когда на внешнем сервере **почти не осталось**
незабранных треков, мы сами отправляем ``request.txt`` с сидом — «исполнитель +
название» последнего игравшего трека. Сервер делает по нему YouTube-Mix, и его
подхватывает фетчер, наполняя «Мой плейлист».

Правила запроса (важно!): сервер при новой пачке **стирает** всё, что лежало в
обменной папке. Поэтому запрос шлём ТОЛЬКО когда:
- незабранных ``.ogg`` на сервере осталось ``<= autoplay.server_refill_at`` (1), и
- нет висящего ``request.txt`` (нашего или Telegram-бота).

Поведение при пустой очереди:
- сид помнится в ``data/autoplay_state.json`` (переживает перезапуск сервиса);
- пока пачка едет, включается ``fallback_station`` из каталога (без тишины);
- как только локальные треки появились — возвращаемся к «Моему плейлисту».
"""

from __future__ import annotations

import json
import logging
import os
import time

from . import queue_ops, wavestate
from .mpd import MPDClient, MPDError
from .. import stations as stations_mod
from ..config import Config
from ..server_client import MusicServer

log = logging.getLogger(__name__)

_HTTP_PREFIXES = ("http://", "https://")
_STATE_NAME = "autoplay_state.json"


def _state_path(cfg: Config) -> str:
    return os.path.join(cfg.paths.data, _STATE_NAME)


def _read_state(cfg: Config) -> dict:
    try:
        with open(_state_path(cfg), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (FileNotFoundError, OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_state(cfg: Config, data: dict) -> None:
    path = _state_path(cfg)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError:
        log.debug("autoplay: не удалось сохранить состояние", exc_info=True)


def set_user_paused(cfg: Config, paused: bool) -> None:
    """Запомнить ручной стоп/паузу — автовозобновление не должно с ним спорить."""
    data = _read_state(cfg)
    data["user_paused"] = bool(paused)
    _write_state(cfg, data)


def is_user_paused(cfg: Config) -> bool:
    """True, если пользователь сам остановил/поставил на паузу (ждём его «play»)."""
    return bool(_read_state(cfg).get("user_paused"))


class Autoplay:
    """Дозаказывает «похожее» и не даёт эфиру замолчать."""

    def __init__(
        self,
        cfg: Config,
        mpd_factory=MPDClient,
        server_factory=MusicServer,
        clock=time.monotonic,
    ) -> None:
        self._cfg = cfg
        self._mpd_factory = mpd_factory
        self._server_factory = server_factory
        self._clock = clock
        self._last_request_at = 0.0
        self._pending_until = 0.0
        self._seeds: dict[str, float] = {}
        self._seed: str | None = None
        self._fallback_active = False
        self._state_path = os.path.join(cfg.paths.data, _STATE_NAME)
        self._load_state()

    # --- одна проверка ----------------------------------------------------
    def tick(self) -> None:
        if not self._cfg.autoplay.enabled:
            return
        self._maybe_resume()
        self._maybe_fallback()
        self._maybe_request()

    # --- не оставляем тишину при непустой очереди -------------------------
    def _maybe_resume(self) -> None:
        """Если очередь не пуста, а плеер стоит — запустить первый трек.

        Не срабатывает, если пользователь сам нажал «стоп»/«пауза»
        (флаг ``user_paused``), иначе автоматика спорила бы с человеком.
        """
        cfg = self._cfg
        if is_user_paused(cfg):
            return
        try:
            with self._mpd_factory(cfg.mpd) as mpd:
                if mpd.status().get("state") != "stop":
                    return
                if not queue_ops.local_files(mpd):
                    return
                if queue_ops.play_first_local(mpd):
                    log.info("autoplay: плеер стоял, а очередь не пуста — возобновляю")
        except (MPDError, OSError) as exc:
            log.debug("autoplay: возобновление: MPD недоступен: %s", exc)

    # --- запрос продолжения ----------------------------------------------
    def _maybe_request(self) -> None:
        cfg = self._cfg
        now = self._clock()
        if now < self._pending_until:
            return
        if now - self._last_request_at < cfg.autoplay.cooldown_seconds:
            return

        seed = self._pick_seed()
        if seed is None or not self._seed_allowed(seed, now):
            return

        threshold = max(0, int(cfg.autoplay.server_refill_at))
        remaining = len(wavestate.remaining(cfg))
        with self._server_factory(cfg) as srv:
            files = srv.list_files()
            untaken = sum(1 for n in files if n.lower().endswith(".ogg"))
            # Пока на сервере есть незабранные .ogg — новую волну не заказываем:
            # сервер при новой пачке СТИРАЕТ старые файлы, и последний трек ушёл бы
            # в никуда (в легаси файл сначала забирали, а потом слали запрос).
            if untaken > 0:
                log.debug("autoplay: на сервере ещё %s незабранных — жду фетчер", untaken)
                return
            if remaining > threshold:
                # Текущая волна ещё не исчерпана (её пункты есть в манифесте,
                # но сервер их не качал — они «известны»). Не меняем волну зря.
                log.debug("autoplay: в волне ещё %s непройденных пунктов — жду", remaining)
                return
            if srv.exists(cfg.music_server.request_name):
                log.debug("autoplay: request.txt уже висит — не мешаю")
                return
            srv.put_request(seed)

        self._last_request_at = now
        self._pending_until = now + cfg.autoplay.pending_seconds
        self._seeds[seed] = now
        self._save_state()
        wavestate.set_pending(cfg, True, ttl=cfg.autoplay.pending_seconds)
        log.info("autoplay: отправлен запрос-сид %r", seed)

    def _pick_seed(self) -> str | None:
        """Сид для запроса: текущий локальный трек или запомненный ранее."""
        remembered = self._seed
        try:
            with self._mpd_factory(self._cfg.mpd) as mpd:
                status = mpd.status()
                song = mpd.currentsong()
                file = song.get("file", "")
                state = status.get("state")
                if file.startswith(_HTTP_PREFIXES):
                    # играет поток: не мешаем пользователю, если это не наш фолбэк
                    return remembered if self._fallback_active else None
                if file:
                    seed = self._seed_from(song, file)
                    if seed and seed != self._seed:
                        self._seed = seed
                        self._save_state()
                    if state not in ("play", "pause"):
                        return remembered  # на паузе/стопе учиться нечему
                    return seed
                return remembered
        except (MPDError, OSError) as exc:
            log.debug("autoplay: MPD недоступен: %s", exc)
            return None

    @staticmethod
    def _seed_from(song: dict, file: str) -> str | None:
        title = song.get("Title") or song.get("Name") or file.rsplit("/", 1)[-1]
        if title.lower().endswith(".ogg"):
            title = title[:-4]
        artist = song.get("Artist", "")
        seed = f"{artist} {title}".strip()
        return seed or None

    def _seed_allowed(self, seed: str, now: float) -> bool:
        last = self._seeds.get(seed)
        if last is None or now - last >= self._cfg.autoplay.seed_cooldown_seconds:
            return True
        log.debug("autoplay: сид %r недавно уже заказывали — пропускаю", seed)
        return False

    # --- не даём эфиру замолчать -----------------------------------------
    def _maybe_fallback(self) -> None:
        cfg = self._cfg
        if not cfg.autoplay.fallback_enabled:
            return
        try:
            with self._mpd_factory(cfg.mpd) as mpd:
                local = queue_ops.local_files(mpd)
                file = mpd.currentsong().get("file", "")
                if local:
                    if self._fallback_active and file.startswith(_HTTP_PREFIXES):
                        queue_ops.play_first_local(mpd)
                        self._fallback_active = False
                        self._save_state()
                        log.info("autoplay: локальные треки появились — возвращаюсь к списку")
                    return
                # локальных треков нет
                if self._fallback_active:
                    return
                if file:
                    return  # что-то играет (локальный трек или выбор пользователя)
                self._play_fallback(mpd)
        except (MPDError, OSError) as exc:
            log.debug("autoplay: fallback MPD недоступен: %s", exc)

    def _play_fallback(self, mpd: MPDClient) -> None:
        station = stations_mod.by_id(self._cfg.autoplay.fallback_station)
        if station is None:
            log.warning("autoplay: fallback-станция %r не найдена", self._cfg.autoplay.fallback_station)
            return
        if not queue_ops.play_station(mpd, station.url):
            return
        self._fallback_active = True
        self._save_state()
        log.info("autoplay: список пуст — включаю станцию %s", station.name)

    # --- состояние --------------------------------------------------------
    def _load_state(self) -> None:
        data = _read_state(self._cfg)
        self._seed = data.get("seed") or None
        self._fallback_active = bool(data.get("fallback_active"))
        self._seeds = {str(k): float(v) for k, v in (data.get("seeds") or {}).items()}

    def _save_state(self) -> None:
        # Сохраняем поверх существующего файла: чужие поля (напр. user_paused)
        # не затираем.
        data = _read_state(self._cfg)
        data.update(
            {
                "seed": self._seed,
                "fallback_active": self._fallback_active,
                "seeds": self._seeds,
            }
        )
        _write_state(self._cfg, data)
