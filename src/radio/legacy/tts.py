"""Синтез речи (gTTS) с дисковым кэшем и мягкой деградацией.

Публичный API::

    synthesize(text, cfg) -> str | None

Кэш — по SHA-256 от ``text + lang``; при полном провале синтеза возвращается
``None`` (вызывающий просто молчит), исключения наружу не пробрасываются.
"""

from __future__ import annotations

import hashlib
import logging
import os
import time
from pathlib import Path

from gtts import gTTS

from ..config import Config

logger = logging.getLogger(__name__)


def _cache_path(text: str, cfg: Config) -> Path:
    """Путь к mp3 в tts_cache по SHA-256 от текста и языка."""
    key = hashlib.sha256((text + cfg.tts.lang).encode("utf-8")).hexdigest()
    return Path(cfg.paths.tts_cache) / f"{key}.mp3"


def synthesize(text: str, cfg: Config) -> str | None:
    """Озвучить ``text`` и вернуть путь к mp3 (или ``None`` при провале).

    Кэш-хит — синтез не выполняется. Ретраи ``cfg.tts.retries`` с
    экспоненциальным backoff ``cfg.tts.backoff``.
    """
    if not text:
        return None

    path = _cache_path(text, cfg)
    if path.is_file():
        logger.debug("TTS cache hit: %s", path)
        return str(path)

    path.parent.mkdir(parents=True, exist_ok=True)

    attempts = max(1, int(cfg.tts.retries))
    for attempt in range(1, attempts + 1):
        try:
            gTTS(text=text, lang=cfg.tts.lang, slow=cfg.tts.slow).save(str(path))
            if path.is_file():
                return str(path)
            raise RuntimeError("gTTS не создал файл")
        except Exception as exc:  # noqa: BLE001 — нужна мягкая деградация
            logger.warning(
                "TTS: попытка %d/%d не удалась: %s", attempt, attempts, exc
            )
            _remove_partial(path)
            if attempt < attempts:
                time.sleep(cfg.tts.backoff * (2 ** (attempt - 1)))

    logger.error("TTS: синтез не удался после %d попыток", attempts)
    return None


def _remove_partial(path: Path) -> None:
    """Удалить недописанный файл, если он остался после сбоя."""
    try:
        if path.is_file():
            os.remove(path)
    except OSError:
        logger.debug("TTS: не удалось удалить частичный файл %s", path)
