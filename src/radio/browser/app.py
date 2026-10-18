"""Точка входа браузерного канала (отдельный процесс/юнит на порту 8082)."""

from __future__ import annotations

import faulthandler
import logging
import os
import socket
import threading
from contextlib import suppress

from .config import load
from .fetcher import DEFAULT_WATCHDOG_SECONDS, BrowserFetcher, Watchdog, check_watchdog
from .webapp import create_app

log = logging.getLogger("radio.browser")

#: Как часто фоновый сторож сверяет heartbeat (сек).
_WATCHDOG_POLL = 5.0


def _watchdog_timeout() -> float:
    """Лимит тишины фетчера (сек).

    Override — env ``RADIO_WATCHDOG_SECONDS`` (``0`` отключает watchdog). Пустое/
    нечисловое значение → :data:`DEFAULT_WATCHDOG_SECONDS`; отрицательное → тоже
    дефолт (защита от опечатки в юните).
    """
    raw = os.environ.get("RADIO_WATCHDOG_SECONDS", "")
    if not raw:
        return DEFAULT_WATCHDOG_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_WATCHDOG_SECONDS
    return value if value >= 0 else DEFAULT_WATCHDOG_SECONDS


def _sd_notify(message: str) -> bool:
    """Best-effort ``sd_notify`` (``READY=1``/``WATCHDOG=1``) в systemd.

    Без ``NOTIFY_SOCKET`` (запуск вручную) тихо ничего не делает. Абстрактный
    сокет systemd начинается с ``@`` — в пути это NUL вместо ведущего байта.
    """
    addr = os.environ.get("NOTIFY_SOCKET", "")
    if not addr:
        return False
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    af_unix = getattr(socket, "AF_UNIX", None)
    if af_unix is None:  # платформа без unix-сокетов (systemd и так недоступен)
        return False
    try:
        with socket.socket(af_unix, socket.SOCK_DGRAM) as sock:
            sock.connect(addr)
            sock.sendall(message.encode("utf-8"))
        return True
    except OSError:
        log.debug("sd_notify(%r) failed", message, exc_info=True)
        return False


def _heartbeat(watchdog: Watchdog):
    """Собрать heartbeat-хук для фетчера: бьёт watchdog и sd_notify.

    Заодно перезаводит ``faulthandler``-таймер: он дампнет трейсбек всех потоков
    и завершит процесс, если цикл не «бьётся» дольше ``timeout`` (вторая,
    независимая от сторожа страховка).
    """

    def beat() -> None:
        watchdog.beat()
        _sd_notify("WATCHDOG=1")
        if watchdog.enabled:
            with suppress(Exception):
                faulthandler.cancel_dump_traceback_later()
                faulthandler.dump_traceback_later(watchdog.timeout, exit=True)

    return beat


def _watchdog_loop(watchdog: Watchdog, stop: threading.Event) -> None:
    """Фоновый сторож: протух heartbeat → дамп стека и аварийный ``os._exit(1)``.

    ``os._exit`` минует обработчики/финализаторы — это намеренно: зависшие
    потоки могут блокировать корректное завершение, а systemd всё равно
    перезапустит сервис (``Restart=on-failure``).
    """
    while not stop.wait(_WATCHDOG_POLL):
        if check_watchdog(watchdog):
            return


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    cfg, bcfg, server_cfg = load()
    log.info("Браузерный канал: порт %s, канал %s", bcfg.port, bcfg.remote_dir)

    timeout = _watchdog_timeout()
    watchdog = Watchdog(timeout)

    fetcher = BrowserFetcher(cfg, bcfg, server_cfg)
    # Поток фетчера — НЕ демон: зависший фетчер не должен «тихо» умереть вместе с
    # main-потоком/интерпретатором. Ошибку делает видимой watchdog (см. ниже).
    th = threading.Thread(
        target=fetcher.run_forever,
        kwargs={"heartbeat": _heartbeat(watchdog)},
        name="browser-fetcher",
        daemon=False,
    )
    th.start()

    stop = threading.Event()
    if watchdog.enabled:
        with suppress(Exception):
            faulthandler.dump_traceback_later(watchdog.timeout, exit=True)
        threading.Thread(
            target=_watchdog_loop,
            args=(watchdog, stop),
            name="browser-watchdog",
            daemon=True,
        ).start()
        log.info("Watchdog включён: лимит тишины фетчера %.0fс", timeout)
    else:
        log.info("Watchdog выключен (RADIO_WATCHDOG_SECONDS=0)")

    # Type=notify: сообщаем systemd, что сервис готов (после старта потоков).
    _sd_notify("READY=1")

    app = create_app(cfg, bcfg, server_cfg)
    try:
        app.run(host=bcfg.host, port=bcfg.port, debug=False, use_reloader=False, threaded=True)
    finally:
        stop.set()
        fetcher.stop()


if __name__ == "__main__":
    main()
