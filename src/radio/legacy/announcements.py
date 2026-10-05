"""Объявления поверх музыки: пауза → проигрывание файла → возобновление.

Публичный API::

    announce(audio_path, cfg, mpd) -> None

Файл проигрывается внешним плеером ``cfg.announcements.player`` (``pw-play``).
Плеер пишет звук напрямую в sink, минуя программный регулятор MPD, поэтому
объявление звучит на громкости sink, а музыка — на ``MPD × sink``. Чтобы
объявление не оказывалось громче музыки, перед воспроизведением sink
подгоняется под эффективную громкость музыки
(``round(громкость MPD × текущая громкость sink / 100)``), а после — возвращается
в исходное значение.

Любые ошибки логируются и не пробрасываются наружу.
"""

from __future__ import annotations

import logging
import re
import subprocess
import threading
from typing import Callable

from . import holidays, tts, weather
from .mpd import MPDClient
from ..config import Config

logger = logging.getLogger(__name__)

#: Функция запуска процесса; вынесена для подмены в тестах.
Run = Callable[..., object]

_VOLUME_RE = re.compile(r"(\d+)\s*%")
_PACTL = "pactl"

#: Одновременно звучит только одно объявление (RLock — ``announce_kind``
#: держит его и вызывает ``announce`` в том же потоке).
_LOCK = threading.RLock()

#: Виды тематических объявлений для кнопок и расписания.
KINDS = ("weather", "holidays")


def is_busy() -> bool:
    """``True``, если объявление звучит прямо сейчас."""
    if _LOCK.acquire(blocking=False):
        _LOCK.release()
        return False
    return True


def announce_kind(
    kind: str, cfg: Config, mpd: MPDClient, *, blocking: bool = True
) -> bool:
    """Озвучить тематическое объявление: ``weather`` или ``holidays``.

    Текст берётся из :mod:`weather`/:mod:`holidays`, синтезируется через
    :func:`tts.synthesize` и играется поверх музыки. Возвращает ``False``,
    если объявление уже идёт (при ``blocking=False``), вид неизвестен или
    не удалось подготовить озвучку.
    """
    if not _LOCK.acquire(blocking=blocking):
        logger.info("Объявление уже идёт — %s пропущено", kind)
        return False
    try:
        if kind == "weather":
            text = weather.get_weather_text(cfg)
        elif kind == "holidays":
            text = holidays.get_holiday_text(cfg)
        else:
            logger.warning("Неизвестный вид объявления: %s", kind)
            return False
        path = tts.synthesize(text, cfg)
        if not path:
            logger.warning("Не удалось подготовить озвучку: %s", kind)
            return False
        announce(path, cfg, mpd)
        return True
    finally:
        _LOCK.release()


def announce(audio_path: str, cfg: Config, mpd: MPDClient) -> None:
    """Проиграть ``audio_path`` поверх музыки, вернув прежнее состояние MPD."""
    run: Run = subprocess.run  # type: ignore[assignment]
    was_playing = False
    sink: str | None = None
    restore: int | None = None
    with _LOCK:
        try:
            was_playing = mpd.state() == "play"
            mpd.pause(True)

            if cfg.announcements.match_mpd_volume:
                sink, restore = _match_music_volume(cfg, mpd, run)

            logger.info("Объявление: играю %s через %s", audio_path, cfg.announcements.player)
            run([cfg.announcements.player, audio_path], check=False)
        except Exception:  # noqa: BLE001 — объявление не должно ломать эфир
            logger.exception("Объявление не удалось: %s", audio_path)
        finally:
            if sink is not None and restore is not None:
                try:
                    _set_sink_volume(sink, restore, run)
                except Exception:  # noqa: BLE001
                    logger.exception("Не удалось вернуть громкость sink %s", sink)
            if was_playing:
                try:
                    mpd.pause(False)
                except Exception:  # noqa: BLE001
                    logger.exception("Не удалось возобновить воспроизведение MPD")


def _match_music_volume(
    cfg: Config, mpd: MPDClient, run: Run
) -> tuple[str | None, int | None]:
    """Опустить sink до эффективной громкости музыки.

    Возвращает ``(sink, restore)``: имя sink и его прежнюю громкость, чтобы
    вернуть её после объявления. Если что-то недоступно — ``(None, None)``
    (объявление просто играет как раньше).
    """
    volume = _safe_volume(mpd)
    if volume is None:
        logger.debug("Громкость MPD недоступна — объявление сыграет на уровне sink")
        return None, None

    sink = cfg.announcements.sink or _default_sink(run)
    if not sink:
        return None, None

    current = _sink_volume(sink, run)
    if current is None:
        return None, None

    target = max(0, min(100, round(volume * current / 100)))
    try:
        _set_sink_volume(sink, target, run)
    except Exception:  # noqa: BLE001
        logger.exception("Не удалось понизить громкость sink %s до %s%%", sink, target)
        return None, None
    logger.info("Объявление: sink %s %s%% → %s%% (MPD %s%%)", sink, current, target, volume)
    return sink, current


def _safe_volume(mpd: MPDClient) -> int | None:
    try:
        value = mpd.get_volume()
    except Exception:  # noqa: BLE001
        logger.debug("get_volume() не сработал", exc_info=True)
        return None
    if value is None:
        return None
    try:
        return max(0, min(100, int(value)))
    except (TypeError, ValueError):
        return None


def _default_sink(run: Run) -> str | None:
    try:
        out = run([_PACTL, "get-default-sink"], check=True, capture_output=True, text=True)
    except Exception:  # noqa: BLE001
        logger.exception("Не удалось определить default sink")
        return None
    name = _text(getattr(out, "stdout", "")).strip()
    return name or None


def _sink_volume(sink: str, run: Run) -> int | None:
    try:
        out = run([_PACTL, "get-sink-volume", sink], check=True, capture_output=True, text=True)
    except Exception:  # noqa: BLE001
        logger.exception("Не удалось прочитать громкость sink %s", sink)
        return None
    match = _VOLUME_RE.search(_text(getattr(out, "stdout", "")))
    return int(match.group(1)) if match else None


def _set_sink_volume(sink: str, percent: int, run: Run) -> None:
    run(
        [_PACTL, "set-sink-volume", sink, f"{percent}%"],
        check=False,
        capture_output=True,
        text=True,
    )


def _text(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)
