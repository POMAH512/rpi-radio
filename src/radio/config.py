"""Загрузка конфигурации браузерного радио (8082) из YAML + перекрытие секретов из env.

Приоритет: значения по умолчанию < config.yaml < переменные окружения (секреты).

Секции старого канала 8081 (mpd/weather/tts/schedule/autoplay/announcements/webapp)
удалены — их код законсервирован в :mod:`radio.legacy`.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

import yaml

DEFAULT_CONFIG_PATH = os.environ.get("RADIO_CONFIG", "/home/pi/radio/config.yaml")


@dataclass
class Paths:
    base: str = "/home/pi/radio"
    library: str = "/home/pi/radio/library"
    playlists: str = "/home/pi/radio/playlists"
    sounds: str = "/home/pi/radio/sounds"
    tts_cache: str = "/home/pi/radio/tts_cache"
    data: str = "/home/pi/radio/data"
    schedule_file: str = "/home/pi/radio/schedule.txt"
    holiday_file: str = "/home/pi/radio/holiday.txt"
    birthday_file: str = "/home/pi/radio/birthday.txt"


@dataclass
class MusicServerConfig:
    host: str = "music.example.com"
    port: int = 22
    user: str = "user"
    key: str = "/home/pi/.ssh/id_ed25519_music"
    remote_dir: str = "/home/user/youtubot/downloads/pi"
    request_name: str = "request.txt"
    playlist_name: str = "playlist.txt"
    known_name: str = "known.txt"      # список имеющихся треков (дедуп на сервере)
    push_known: bool = True            # выкладывать known.txt на сервер
    poll_interval: int = 30
    request_timeout: int = 180
    password: str = ""  # только для первичной установки ключа; обычно пусто


@dataclass
class LibraryConfig:
    cap: int = 500
    keep_favorites: bool = True
    #: Сколько библиотечных совпадений максимум сразу ставить в очередь при заказе.
    order_match_limit: int = 5


@dataclass
class Config:
    paths: Paths = field(default_factory=Paths)
    music_server: MusicServerConfig = field(default_factory=MusicServerConfig)
    library: LibraryConfig = field(default_factory=LibraryConfig)

    @classmethod
    def load(cls, path: str | os.PathLike | None = None) -> "Config":
        """Прочитать YAML (если есть) и наложить env-секреты."""
        raw: dict[str, Any] = {}
        cfg_path = Path(path or DEFAULT_CONFIG_PATH)
        if cfg_path.is_file():
            with cfg_path.open("r", encoding="utf-8") as fh:
                raw = yaml.safe_load(fh) or {}

        cfg = cls(
            paths=_build(Paths, raw.get("paths")),
            music_server=_build(MusicServerConfig, raw.get("music_server")),
            library=_build(LibraryConfig, raw.get("library")),
        )

        # env-секреты перекрывают YAML
        if pw := os.environ.get("RADIO_SERVER_PASSWORD"):
            cfg.music_server.password = pw
        return cfg


def _build(dc_type: type, data: dict[str, Any] | None):
    """Собрать dataclass из словаря, игнорируя неизвестные ключи."""
    if not data:
        return dc_type()
    allowed = {f.name for f in fields(dc_type)}
    return dc_type(**{k: v for k, v in data.items() if k in allowed})
