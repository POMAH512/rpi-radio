"""Сборка и запуск всех циклов радио в одном процессе.

Потоки:
- fetcher   — `MusicFetcher.run_forever` (забор заказов с сервера, cap библиотеки);
- autoplay  — `Autoplay.tick` (дозаказ «похожего», когда очередь подходит к концу);
- scheduler — расписание `schedule.txt` (файл / погода / праздники) с cooldown;
- jingles   — MPD `idle`: джингл при смене станции и при изменении громкости;
- webapp    — Flask-форма заказа (LAN-only).

Каждый поток использует СВОЙ `MPDClient` (один сокет — один поток).
Остановка — через `threading.Event` и сигналы SIGINT/SIGTERM.
"""

from __future__ import annotations

import logging
import signal
import threading
import time
from datetime import datetime

from . import announcements, holidays, jingles, tts, weather
from .autoplay import Autoplay
from .config import Config
from .mpd import MPDClient, MPDError
from .music_fetcher import MusicFetcher
from .schedule import due_items, parse_schedule

log = logging.getLogger("radio.service")

SCHEDULER_INTERVAL = 15.0  # как часто проверяем расписание, сек
AUTOPLAY_INTERVAL = 20.0  # как часто проверяем, пора ли дозаказать похожее


class RadioService:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._last_volume: int | None = None

    # --- жизненный цикл ---
    def start(self) -> None:
        log.info("Запуск сервиса радио")
        # «Мой плейлист» = живая очередь; проигранное уходит из неё само (consume).
        self._apply_consume()
        specs = [
            ("fetcher", self._run_fetcher),
            ("autoplay", self._run_autoplay),
            ("scheduler", self._run_scheduler),
            ("jingles", self._run_jingles),
            ("webapp", self._run_webapp),
        ]
        for name, target in specs:
            th = threading.Thread(target=self._guard(target, name), name=name, daemon=True)
            th.start()
            self._threads.append(th)
        log.info("Все потоки запущены: %s", ", ".join(n for n, _ in specs))

    def stop(self) -> None:
        log.info("Останов сервиса радио")
        self._stop.set()

    def wait(self) -> None:
        """Блокироваться до остановки (Ctrl+C / SIGTERM)."""
        try:
            while not self._stop.wait(1.0):
                pass
        except KeyboardInterrupt:
            self.stop()

    # --- обёртка с логом ошибок ---
    def _guard(self, target, name: str):
        def wrapper() -> None:
            try:
                target()
            except Exception:  # noqa: BLE001
                log.exception("Поток %s упал", name)
        return wrapper

    # --- потоки ---
    def _apply_consume(self) -> None:
        """Включить MPD ``consume``: проигранный трек сам уходит из списка."""
        try:
            with MPDClient(self.cfg.mpd) as mpd:
                mpd.consume(True)
            log.info("MPD: consume включён (проигранное уходит из плейлиста)")
        except (MPDError, OSError) as exc:
            log.warning("Не удалось включить consume: %s", exc)

    def _run_fetcher(self) -> None:
        mpd = MPDClient(self.cfg.mpd).connect()
        try:
            MusicFetcher(self.cfg, mpd).run_forever()
        finally:
            mpd.close()

    def _run_autoplay(self) -> None:
        """Периодически проверять, не пора ли дозаказать «похожее»."""
        autoplay = Autoplay(self.cfg)
        while not self._stop.is_set():
            try:
                autoplay.tick()
            except Exception:  # noqa: BLE001
                log.exception("Ошибка автопродления")
            self._stop.wait(AUTOPLAY_INTERVAL)

    def _run_scheduler(self) -> None:
        mpd = MPDClient(self.cfg.mpd).connect()
        last_run: dict[str, datetime] = {}
        try:
            while not self._stop.is_set():
                try:
                    items = parse_schedule(self.cfg.paths.schedule_file)
                    now = datetime.now()
                    for item in due_items(items, now, self.cfg.schedule.cooldown_seconds, last_run):
                        last_run[item.key()] = now
                        self._play_schedule_item(item, mpd)
                except FileNotFoundError:
                    log.debug("schedule.txt не найден")
                except Exception:  # noqa: BLE001
                    log.exception("Ошибка планировщика")
                self._stop.wait(SCHEDULER_INTERVAL)
        finally:
            mpd.close()

    def _play_schedule_item(self, item, mpd: MPDClient) -> None:
        log.info("Расписание: %s (%s)", item.action, item.kind)
        if item.kind == "file":
            path = item.action
        elif item.kind == "weather":
            path = tts.synthesize(weather.get_weather_text(self.cfg), self.cfg)
        elif item.kind == "holyday":
            path = tts.synthesize(holidays.get_holiday_text(self.cfg), self.cfg)
        else:
            log.warning("Неизвестный kind=%s", item.kind)
            return
        if path:
            announcements.announce(path, self.cfg, mpd)
        else:
            log.warning("Нечего озвучивать для %s", item.action)

    def _run_jingles(self) -> None:
        mpd = MPDClient(self.cfg.mpd).connect()
        try:
            self._last_volume = mpd.get_volume()
            while not self._stop.is_set():
                try:
                    changed = mpd.idle("mixer", "player")
                except (MPDError, OSError) as exc:
                    log.warning("MPD idle: %s", exc)
                    time.sleep(2)
                    continue
                if "mixer" in changed:
                    self._maybe_volume_jingle(mpd)
                if "player" in changed:
                    self._maybe_station_jingle(mpd)
        finally:
            mpd.close()

    def _maybe_volume_jingle(self, mpd: MPDClient) -> None:
        try:
            vol = mpd.get_volume()
        except MPDError:
            return
        if vol == self._last_volume:
            return
        self._last_volume = vol
        path = jingles.volume_jingle(vol, self.cfg)
        if path:
            announcements.announce(path, self.cfg, mpd)

    def _maybe_station_jingle(self, mpd: MPDClient) -> None:
        try:
            song = mpd.currentsong()
        except MPDError:
            return
        station = song.get("name") or song.get("title")
        if not station:
            return
        path = jingles.station_jingle(station, self.cfg)
        if path:
            announcements.announce(path, self.cfg, mpd)

    def _run_webapp(self) -> None:
        from .webapp import create_app

        app = create_app(self.cfg)
        app.run(
            host=self.cfg.webapp.host,
            port=self.cfg.webapp.port,
            debug=False,
            use_reloader=False,
            threaded=True,
        )


def _install_signals(service: RadioService) -> None:
    def handler(signum, _frame) -> None:
        log.info("Сигнал %s — останавливаюсь", signum)
        service.stop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, handler)
        except (ValueError, AttributeError):  # не главный поток / Windows
            pass


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    cfg = Config.load()
    service = RadioService(cfg)
    _install_signals(service)
    service.start()
    service.wait()


if __name__ == "__main__":
    main()
