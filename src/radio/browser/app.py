"""Точка входа браузерного канала (отдельный процесс/юнит на порту 8082)."""

from __future__ import annotations

import logging
import threading

from .config import load
from .fetcher import BrowserFetcher
from .webapp import create_app

log = logging.getLogger("radio.browser")


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    cfg, bcfg, server_cfg = load()
    log.info("Браузерный канал: порт %s, канал %s", bcfg.port, bcfg.remote_dir)

    fetcher = BrowserFetcher(cfg, bcfg, server_cfg)
    th = threading.Thread(target=fetcher.run_forever, name="browser-fetcher", daemon=True)
    th.start()

    app = create_app(cfg, bcfg, server_cfg)
    app.run(host=bcfg.host, port=bcfg.port, debug=False, use_reloader=False, threaded=True)


if __name__ == "__main__":
    main()
