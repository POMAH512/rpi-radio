"""Сопоставление станции/громкости с файлами джинглов в sounds.

Публичный API::

    station_jingle(station, cfg) -> str | None
    volume_jingle(volume, cfg) -> str | None

Файлы громкостей называются ``Громкость-N .mp3`` (обратите внимание на пробел
перед расширением), поэтому имя разбирается регулярным выражением, а не
``Path.stem``.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

from ..config import Config

logger = logging.getLogger(__name__)

_VOLUME_RE = re.compile(r"громкость[-\s]*(\d+)")


def _normalize(name: str) -> str:
    """Привести имя к сравнимому виду: регистр, ё→е, пробелы."""
    return " ".join(name.lower().replace("ё", "е").split())


def _audio_files(cfg: Config) -> list[Path]:
    """Все .mp3 в каталоге джинглов (пусто, если каталога нет)."""
    sounds = Path(cfg.paths.sounds)
    if not sounds.is_dir():
        return []
    return sorted(p for p in sounds.iterdir() if p.is_file() and p.suffix.lower() == ".mp3")


def station_jingle(station: str, cfg: Config) -> str | None:
    """Найти джингл станции по имени (регистр/пробелы нормализуем)."""
    if not station:
        return None
    target = _normalize(station)
    target_nospace = target.replace(" ", "")

    fallback: Path | None = None
    for path in _audio_files(cfg):
        stem = _normalize(path.stem)
        if stem == target:
            return str(path)
        if fallback is None and stem.replace(" ", "") == target_nospace:
            fallback = path

    if fallback is not None:
        return str(fallback)
    logger.debug("Джингл станции не найден: %r", station)
    return None


def _volume_options(cfg: Config) -> list[tuple[int, Path]]:
    """Все доступные файлы громкости как пары ``(число, путь)``."""
    options: list[tuple[int, Path]] = []
    for path in _audio_files(cfg):
        match = _VOLUME_RE.match(_normalize(path.stem))
        if match:
            options.append((int(match.group(1)), path))
    return options


def volume_jingle(volume: int, cfg: Config) -> str | None:
    """Выбрать файл громкости, ближайший к ``volume`` (иначе ``None``)."""
    options = _volume_options(cfg)
    if not options:
        return None
    try:
        value = int(volume)
    except (TypeError, ValueError):
        return None
    best = min(options, key=lambda item: (abs(item[0] - value), item[0]))
    return str(best[1])
