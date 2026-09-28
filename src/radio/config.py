"""Загрузка конфигурации радио из YAML + перекрытие секретов из env.

Приоритет: значения по умолчанию < config.yaml < переменные окружения (секреты).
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
class MPDConfig:
    host: str = "127.0.0.1"
    port: int = 6600
    socket: str = "/run/user/1000/mpd/socket"
    volume_default: int = 60
    connect_timeout: float = 5.0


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
class WeatherConfig:
    providers: list[str] = field(default_factory=lambda: ["owm", "wttr", "metno"])
    latitude: float = 55.7558   # пример; задайте свои координаты в config.yaml
    longitude: float = 37.6173
    owm_api_key: str = ""
    timeout: float = 10.0
    cache_ttl: int = 1800


@dataclass
class TTSConfig:
    lang: str = "ru"
    slow: bool = False
    retries: int = 3
    backoff: float = 2.0


@dataclass
class ScheduleConfig:
    cooldown_seconds: float = 61.0


@dataclass
class AutoplayConfig:
    enabled: bool = True
    #: Целевой размер «Моего плейлиста» (живой очереди MPD): держим столько треков.
    list_target: int = 3
    #: Запрашивать новую пачку, когда в обменной папке сервера осталось <= N незабранных .ogg.
    server_refill_at: int = 1
    #: Не чаще одного автозапроса за N секунд.
    cooldown_seconds: float = 180.0
    #: Пауза после отправки запроса, пока сервер готовит пачку (сек).
    pending_seconds: float = 300.0
    #: Не повторять один и тот же сид чаще, чем раз в N секунд.
    seed_cooldown_seconds: float = 1800.0
    #: Сколько секунд ждать пункт волны, которого нет ни на сервере, ни в
    #: Библиотеке, прежде чем пропустить его (чтобы не застрять навсегда).
    wave_stall_seconds: float = 120.0
    #: Если локальная очередь пуста — играть станцию, чтобы не было тишины.
    fallback_enabled: bool = True
    #: id станции из stations.py для этого фолбэка.
    fallback_station: str = "europa-plus"


@dataclass
class AnnouncementsConfig:
    player: str = "pw-play"
    volume: int = 100
    # Подгонять громкость sink под эффективную громкость музыки (MPD × sink),
    # чтобы объявления не звучали громче/тише. См. announcements.py.
    match_mpd_volume: bool = True
    # Явный sink для подгонки; пусто → default sink.
    sink: str = ""


@dataclass
class WebappConfig:
    host: str = "0.0.0.0"
    port: int = 8081


@dataclass
class Config:
    paths: Paths = field(default_factory=Paths)
    mpd: MPDConfig = field(default_factory=MPDConfig)
    music_server: MusicServerConfig = field(default_factory=MusicServerConfig)
    library: LibraryConfig = field(default_factory=LibraryConfig)
    weather: WeatherConfig = field(default_factory=WeatherConfig)
    tts: TTSConfig = field(default_factory=TTSConfig)
    schedule: ScheduleConfig = field(default_factory=ScheduleConfig)
    autoplay: AutoplayConfig = field(default_factory=AutoplayConfig)
    announcements: AnnouncementsConfig = field(default_factory=AnnouncementsConfig)
    webapp: WebappConfig = field(default_factory=WebappConfig)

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
            mpd=_build(MPDConfig, raw.get("mpd")),
            music_server=_build(MusicServerConfig, raw.get("music_server")),
            library=_build(LibraryConfig, raw.get("library")),
            weather=_build(WeatherConfig, raw.get("weather")),
            tts=_build(TTSConfig, raw.get("tts")),
            schedule=_build(ScheduleConfig, raw.get("schedule")),
            autoplay=_build(AutoplayConfig, raw.get("autoplay")),
            announcements=_build(AnnouncementsConfig, raw.get("announcements")),
            webapp=_build(WebappConfig, raw.get("webapp")),
        )

        # env-секреты перекрывают YAML
        if key := os.environ.get("RADIO_OWM_KEY"):
            cfg.weather.owm_api_key = key
        if pw := os.environ.get("RADIO_SERVER_PASSWORD"):
            cfg.music_server.password = pw
        return cfg


def _build(dc_type: type, data: dict[str, Any] | None):
    """Собрать dataclass из словаря, игнорируя неизвестные ключи."""
    if not data:
        return dc_type()
    allowed = {f.name for f in fields(dc_type)}
    return dc_type(**{k: v for k, v in data.items() if k in allowed})
