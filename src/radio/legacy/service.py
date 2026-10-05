"""Сборка и запуск всех циклов радио в одном процессе.

Потоки:
- fetcher   — `MusicFetcher.run_forever` (забор заказов с сервера, cap библиотеки);
- autoplay  — `Autoplay.tick` (дозаказ «похожего», когда очередь подходит к концу);
- scheduler — расписание `schedule.txt` (файл / погода / праздники) с cooldown;
- webapp    — Flask-форма заказа (LAN-only).

Каждый поток использует СВОЙ `MPDClient` (один сокет — один поток).
Остановка — через `threading.Event` и сигналы SIGINT/SIGTERM.
"""

from __future__ import annotations

import faulthandler
import logging
import os
import signal
import threading
import time
from datetime import datetime

from . import announcements
from .autoplay import Autoplay
from .mpd import MPDClient, MPDError
from .music_fetcher import MusicFetcher
from .schedule import due_items, parse_schedule
from ..config import Config

log = logging.getLogger("radio.service")

SCHEDULER_INTERVAL = 15.0  # как часто проверяем расписание, сек
AUTOPLAY_INTERVAL = 20.0  # как часто проверяем, пора ли дозаказать похожее

LOOP_STALE_SECONDS = 600.0     # тик фетчера/autoplay не должен висеть дольше
WATCHDOG_CHECK_INTERVAL = 30.0


class RadioService:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._beats: dict[str, float] = {}

    # --- жизненный цикл ---
    def start(self) -> None:
        log.info("Запуск сервиса радио")
        # «Мой плейлист» = живая очередь; проигранное уходит из неё само (consume).
        self._apply_consume()
        now = time.monotonic()
        self._beats = {"fetcher": now, "autoplay": now}
        specs = [
            ("fetcher", self._run_fetcher),
            ("autoplay", self._run_autoplay),
            ("scheduler", self._run_scheduler),
            ("webapp", self._run_webapp),
            ("watchdog", self._run_watchdog),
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
            MusicFetcher(self.cfg, mpd).run_forever(
                heartbeat=lambda: self._beat("fetcher")
            )
        finally:
            mpd.close()

    def _run_autoplay(self) -> None:
        """Периодически проверять, не пора ли дозаказать «похожее»."""
        autoplay = Autoplay(self.cfg)
        while not self._stop.is_set():
            self._beat("autoplay")
            try:
                autoplay.tick()
            except Exception:  # noqa: BLE001
                log.exception("Ошибка автопродления")
            self._stop.wait(AUTOPLAY_INTERVAL)

    def _beat(self, name: str) -> None:
        self._beats[name] = time.monotonic()

    def stale_loops(self, now: float | None = None) -> list[str]:
        """Имена циклов, которые давно не давали пульс (для watchdog и тестов)."""
        now = time.monotonic() if now is None else now
        return [n for n, ts in self._beats.items() if now - ts > LOOP_STALE_SECONDS]

    def _run_watchdog(self) -> None:
        log.info("Watchdog: слежу за пульсом (стале=%.0fs)", LOOP_STALE_SECONDS)
        while not self._stop.wait(WATCHDOG_CHECK_INTERVAL):
            stale = self.stale_loops()
            if stale:
                log.critical(
                    "Watchdog: циклы зависли (%s) — дамп стеков и перезапуск",
                    ", ".join(stale),
                )
                faulthandler.dump_traceback()
                os._exit(1)  # не 0: systemd Restart=on-failure перезапустит сервис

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
            if item.action:
                announcements.announce(item.action, self.cfg, mpd)
            else:
                log.warning("Нечего озвучивать для расписания")
        elif item.kind == "weather":
            announcements.announce_kind("weather", self.cfg, mpd)
        elif item.kind == "holyday":
            announcements.announce_kind("holidays", self.cfg, mpd)
        else:
            log.warning("Неизвестный kind=%s", item.kind)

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
