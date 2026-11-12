"""Flask-приложение браузерного канала (порт 8082). Отдельно от 8081.

Отдаёт своё UI (``browser.html``) и API ``/api/browser/*``. Звук выводит клиент;
сервер лишь ведёт свою очередь (``browser.state``) и свой канал сервера.

Роуты разбиты на блюпринты (``browser/routes/*``), разделяемое состояние/помощники —
в :class:`radio.browser.context.WebContext`. Здесь остаются сборка приложения и
глобальный токен-гейт мутирующих роутов.
"""

from __future__ import annotations

import logging
import os
import secrets
import threading
import time

from flask import Flask, jsonify, request

from . import metadata
from .context import (  # noqa: F401 — _handler_wave_titles/_HANDLER_WAVE_LOCK реэкспортируются для тестов
    _HANDLER_WAVE_LOCK,
    _RADIO_DIR,
    WebContext,
    _handler_wave_titles,
)
from .routes.clientlog import create_clientlog_bp
from .routes.files import create_files_bp
from .routes.library import create_library_bp
from .routes.order import create_order_bp
from .routes.queue import create_queue_bp

log = logging.getLogger(__name__)


#: Прогрев кэша тегов запускается один раз на процесс (в тестах приложений много).
_WARM_STARTED = False


def _start_metadata_warm(ctx) -> None:
    """Фоновый прогрев кэша тегов: не блокирует старт и не роняет канал."""
    global _WARM_STARTED
    if _WARM_STARTED:
        return
    _WARM_STARTED = True

    def _run() -> None:
        try:
            time.sleep(5.0)
            done = ctx.warm_metadata()
            log.info("metadata: кэш тегов прогрет (%d файлов)", done)
        except Exception:  # noqa: BLE001 — фон не должен ломать приложение
            log.debug("metadata: прогрев кэша не удался", exc_info=True)

    threading.Thread(target=_run, name="metadata-warm", daemon=True).start()


def create_app(cfg, bcfg, server_cfg, server_factory=None) -> Flask:
    app = Flask(
        __name__,
        template_folder=os.path.join(_RADIO_DIR, "templates"),
        static_folder=os.path.join(_RADIO_DIR, "static"),
    )
    app.config["RADIO_BASE_CFG"] = cfg
    app.config["RADIO_BROWSER_CFG"] = bcfg

    #: Общий секрет для ВСЕХ мутирующих API. Пусто -> гейт выключен
    #: (доверенная LAN, прежнее поведение). Непусто -> обязателен заголовок
    #: ``X-Admin-Token`` (сравнение постоянного времени).
    admin_token = str(getattr(bcfg, "admin_token", "") or "")

    #: POST-роуты, меняющие состояние/файлы. Гейт проверяется ДО обработчика,
    #: поэтому неавторизованный запрос не успевает ничего создать/изменить.
    _MUTATING_PATHS = frozenset({
        "/api/browser/play",
        "/api/browser/advance",
        "/api/browser/remove",
        "/api/browser/order",
        "/api/browser/playlist/remove",
        "/api/browser/playlist/order",
        "/api/browser/export-zip",
        "/api/browser/library/delete",
    })

    def _token_ok() -> bool:
        if not admin_token:
            return True
        provided = request.headers.get("X-Admin-Token", "") or ""
        return secrets.compare_digest(
            provided.encode("utf-8"), admin_token.encode("utf-8")
        )

    @app.before_request
    def _gate_mutating():
        if request.method != "POST" or request.path not in _MUTATING_PATHS:
            return None
        if _token_ok():
            return None
        return jsonify({
            "ok": False,
            "error": "Требуется корректный заголовок X-Admin-Token",
        }), 401

    ctx = WebContext(
        cfg, bcfg, server_cfg, server_factory, admin_token, app.static_folder
    )
    # Теги треков: дисковый кэш + фоновый прогрев. Без кэша список Библиотеки
    # собирается минутами (ffprobe на файл ≈150 мс, файлов — тысячи).
    metadata.configure_cache(os.path.join(str(cfg.paths.data), "metadata_cache.json"))
    _start_metadata_warm(ctx)
    app.register_blueprint(create_files_bp(ctx))
    app.register_blueprint(create_clientlog_bp(ctx))
    app.register_blueprint(create_library_bp(ctx))
    app.register_blueprint(create_queue_bp(ctx))
    app.register_blueprint(create_order_bp(ctx))

    return app
