"""Blueprint ``clientlog``: диагностика ошибок плеера с устройства клиента.

На Pi обрыв трека на телефоне часто не виден вообще: запрос просто не доходит
до конца, и в журнале нет ни строки. Поэтому браузер перед пропуском трека
шлёт состояние ``<audio>`` на ``POST /api/browser/clientlog``, а мы пишем одну
WARNING-строку в логгер ``radio.browser``.

Роут диагностический: без авторизации, ничего не меняет, на битом/пустом теле
отвечает ``{"ok": true}`` (иначе клиент начнёт сыпать ошибками в консоль).
"""

from __future__ import annotations

import logging
import threading
import time

from flask import Blueprint, jsonify, request

logger = logging.getLogger(__name__)

#: Потолок записей в час на процесс: телефон в плохой сети иначе зальёт журнал.
_LIMIT = 60
_WINDOW = 3600.0

#: Длина полей в логе: url - адрес трека, остальное - короткие значения.
_URL_MAX = 200
_FIELD_MAX = 120

#: Окно антиспама (общее на процесс; сбрасывается само через ``_WINDOW``).
_window_start = 0.0
_window_count = 0
_window_lock = threading.Lock()


def _reset_window() -> None:
    """Сбросить счётчик антиспама (используется тестами)."""
    global _window_start, _window_count
    with _window_lock:
        _window_start = 0.0
        _window_count = 0


def _allowed(now: float | None = None) -> bool:
    """Можно ли записать ещё одну строку (не больше ``_LIMIT`` в час)."""
    global _window_start, _window_count
    moment = time.monotonic() if now is None else now
    with _window_lock:
        if moment - _window_start >= _WINDOW:
            _window_start = moment
            _window_count = 0
        if _window_count >= _LIMIT:
            return False
        _window_count += 1
        return True


def _cut(value, limit: int) -> str:
    """Короткое однострочное представление значения (произвольное не логируем)."""
    if value is None:
        return "-"
    text = value if isinstance(value, str) else str(value)
    return " ".join(text.split())[:limit]


def _log_payload(data: dict) -> None:
    """Одна WARNING-строка по ошибке плеера (все поля обрезаны)."""
    logger.warning(
        "clientlog: code=%s msg=%s network=%s ready=%s buffered=%s t=%s "
        "source=%s url=%s ua=%s",
        _cut(data.get("code"), _FIELD_MAX),
        _cut(data.get("message"), _FIELD_MAX),
        _cut(data.get("networkState"), _FIELD_MAX),
        _cut(data.get("readyState"), _FIELD_MAX),
        _cut(data.get("buffered"), _FIELD_MAX),
        _cut(data.get("currentTime"), _FIELD_MAX),
        _cut(data.get("source"), _FIELD_MAX),
        _cut(data.get("url"), _URL_MAX),
        _cut(data.get("ua"), _FIELD_MAX),
    )


def create_clientlog_bp(ctx) -> Blueprint:
    bp = Blueprint("clientlog", __name__)

    @bp.post("/api/browser/clientlog")
    def api_clientlog():
        # ``force=True``: sendBeacon может прислать Blob без корректного
        # Content-Type - тело всё равно пробуем разобрать как JSON.
        data = request.get_json(silent=True, force=True)
        if isinstance(data, dict) and _allowed():
            _log_payload(data)
        return jsonify({"ok": True})

    return bp
