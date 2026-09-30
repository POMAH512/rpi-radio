"""Конфиг браузерного канала: читает общий ``config.yaml`` + секцию ``browser``.

Намеренно НЕ трогаем ``radio.config`` (он общий с 8081): берём из него только
пути/каталоги, а свой канал описываем отдельной секцией ``browser`` в том же
YAML. Секреты/остальные поля (host/user/key сервера) наследуются от
``music_server`` — отличается лишь ``remote_dir`` (и, при желании, имена файлов).
"""

from __future__ import annotations

import dataclasses
import os
from dataclasses import dataclass
from types import SimpleNamespace

import yaml

from ..config import DEFAULT_CONFIG_PATH, Config


@dataclass
class BrowserConfig:
    """Настройки браузерного канала (8082)."""

    host: str = "0.0.0.0"
    port: int = 8082
    #: Обменная папка ВТОРОГО канала на внешнем сервере (пишет request.txt, читает playlist.txt).
    remote_dir: str = "/home/Roman/youtubot/downloads/pi-browser"
    request_name: str = "request.txt"
    playlist_name: str = "playlist.txt"
    known_name: str = "known.txt"
    push_known: bool = True
    #: Сколько локальных треков держать в очереди браузера.
    list_target: int = 3
    #: Не чаще одного автозапроса за N секунд.
    cooldown_seconds: float = 180.0
    #: Пауза после запроса, пока сервер готовит пачку (сек).
    pending_seconds: float = 300.0
    #: Запрашивать новую пачку, когда на сервере осталось <= N незабранных .ogg.
    server_refill_at: int = 1
    #: Сколько ждать пункт волны, которого нет ни на сервере, ни в Библиотеке.
    wave_stall_seconds: float = 120.0
    #: Пока очередь пуста — играть эту станцию, чтобы не было тишины.
    fallback_enabled: bool = True
    fallback_station: str = "europa-plus"
    #: Как часто фетчер проверяет канал, сек.
    poll_interval: int = 10


def load(path: str | os.PathLike | None = None):
    """Вернуть ``(base_cfg, browser_cfg, server_cfg)``.

    ``base_cfg`` — общий ``Config`` (пути, станции); ``server_cfg`` — копия
    ``music_server`` с подменённым ``remote_dir`` (канал браузера).
    """
    cfg_path = str(path or DEFAULT_CONFIG_PATH)
    raw: dict = {}
    if os.path.isfile(cfg_path):
        with open(cfg_path, "r", encoding="utf-8") as fh:
            raw = yaml.safe_load(fh) or {}

    base = Config.load(cfg_path)
    braw = raw.get("browser") or {}
    allowed = {f.name for f in dataclasses.fields(BrowserConfig)}
    bcfg = BrowserConfig(**{k: v for k, v in braw.items() if k in allowed})

    server = dataclasses.replace(
        base.music_server,
        remote_dir=bcfg.remote_dir,
        request_name=bcfg.request_name,
        playlist_name=bcfg.playlist_name,
        known_name=bcfg.known_name,
        push_known=bcfg.push_known,
        poll_interval=bcfg.poll_interval,
    )
    return base, bcfg, server


def server_holder(server_cfg):
    """Обёртка для ``MusicServer``: он читает ``cfg.music_server``."""
    return SimpleNamespace(music_server=server_cfg)
