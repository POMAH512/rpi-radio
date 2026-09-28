"""Автопродление «бесконечного радио».

Идея (как в старом Pi-side `yt.py`, но чище): когда в текущей очереди MPD
остаётся мало треков, мы **сами** отправляем на внешний сервер `request.txt`
с сидом — «исполнитель + название» последнего игравшего трека. Сервер делает по
нему YouTube-Mix и накачивает новую пачку, которую подхватывает фетчер и
дописывает в конец очереди (`music_fetcher._append_to_queue`).

Поведение при пустой очереди:
- сид помнится в ``data/autoplay_state.json`` — продолжение заказывается даже когда
  играть уже нечего (переживает перезапуск сервиса);
- пока пачка едет, включается ``fallback_station`` из каталога (без тишины);
- как только локальные треки появились — возвращаемся к очереди заказов.

Безопасность (важно!): сервер при обработке запроса **стирает** всё, что лежало
в обменной папке в момент чтения запроса. Поэтому запрос отправляется ТОЛЬКО
когда:
- в обменной папке нет незабранных ``.ogg`` (фетчер всё выгреб), и
- там нет уже висящего ``request.txt`` (наш или Telegram-бота).

Никогда не шлём запрос при незабранных файлах — иначе они будут потеряны.
"""

from __future__ import annotations

import json
import logging
import os
import time

from . import stations as stations_mod
from .config import Config
from .mpd import MPDClient, MPDError
from .server_client import MusicServer

log = logging.getLogger(__name__)

_HTTP_PREFIXES = ("http://", "https://")
_STATE_NAME = "autoplay_state.json"


def _int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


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
        self._maybe_fallback()
        self._maybe_request()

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

        with self._server_factory(cfg) as srv:
            files = srv.list_files()
            if any(n.lower().endswith(".ogg") for n in files):
                log.debug("autoplay: на сервере ещё есть незабранные треки — жду фетчер")
                return
            if srv.exists(cfg.music_server.request_name):
                log.debug("autoplay: request.txt уже висит — не мешаю")
                return
            srv.put_request(seed)

        self._last_request_at = now
        self._pending_until = now + cfg.autoplay.pending_seconds
        self._seeds[seed] = now
        self._save_state()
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
                    remaining = _int(status.get("playlistlength")) - 1 - _int(status.get("song"))
                    if remaining > self._cfg.autoplay.min_remaining:
                        return None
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
                local = self._local_files(mpd)
                file = mpd.currentsong().get("file", "")
                if local:
                    if self._fallback_active and file.startswith(_HTTP_PREFIXES):
                        self._play_local(mpd)
                        self._fallback_active = False
                        self._save_state()
                        log.info("autoplay: локальные треки появились — возвращаюсь к ним")
                    return
                # локальных треков нет
                if self._fallback_active:
                    return
                if file:
                    return  # что-то играет (локальный трек или выбор пользователя)
                self._play_fallback(mpd)
        except (MPDError, OSError) as exc:
            log.debug("autoplay: fallback MPD недоступен: %s", exc)

    def _local_files(self, mpd: MPDClient) -> list[str]:
        try:
            rows = mpd.command("listplaylistinfo", self._cfg.mpd.orders_playlist)
        except MPDError:
            return []  # плейлиста ещё нет
        return [v for k, v in rows if k == "file"]

    def _play_local(self, mpd: MPDClient) -> None:
        mpd.clear()
        mpd.playlist_load(self._cfg.mpd.orders_playlist)
        mpd.play()

    def _play_fallback(self, mpd: MPDClient) -> None:
        station = stations_mod.by_id(self._cfg.autoplay.fallback_station)
        if station is None:
            log.warning("autoplay: fallback-станция %r не найдена", self._cfg.autoplay.fallback_station)
            return
        mpd.clear()
        mpd.add(station.url)
        mpd.play()
        self._fallback_active = True
        self._save_state()
        log.info("autoplay: очередь пуста — включаю станцию %s", station.name)

    # --- состояние --------------------------------------------------------
    def _load_state(self) -> None:
        try:
            with open(self._state_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            log.debug("autoplay: не удалось прочитать состояние", exc_info=True)
            return
        self._seed = data.get("seed") or None
        self._fallback_active = bool(data.get("fallback_active"))
        self._seeds = {str(k): float(v) for k, v in (data.get("seeds") or {}).items()}

    def _save_state(self) -> None:
        data = {
            "seed": self._seed,
            "fallback_active": self._fallback_active,
            "seeds": self._seeds,
        }
        try:
            os.makedirs(os.path.dirname(self._state_path), exist_ok=True)
            tmp = self._state_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False)
            os.replace(tmp, self._state_path)
        except OSError:
            log.debug("autoplay: не удалось сохранить состояние", exc_info=True)
