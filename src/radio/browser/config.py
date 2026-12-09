"""Конфиг браузерного канала: читает общий ``config.yaml`` + секцию ``browser``.

Намеренно НЕ трогаем ``radio.config`` (он общий с 8081): берём из него только
пути/каталоги, а свой канал описываем отдельной секцией ``browser`` в том же
YAML. Секреты/остальные поля (host/user/key сервера) наследуются от
``music_server`` - отличается лишь ``remote_dir`` (и, при желании, имена файлов).
"""

from __future__ import annotations

import dataclasses
import os
import posixpath
from dataclasses import dataclass
from types import SimpleNamespace

import yaml

from ..config import DEFAULT_CONFIG_PATH, Config


@dataclass
class BrowserConfig:
    """Настройки браузерного канала (8082)."""

    host: str = "0.0.0.0"
    port: int = 8082
    #: Общий секрет для мутирующих API. Пусто = гейт выключен (только для доверенной LAN).
    admin_token: str = ""
    #: Обменная папка ВТОРОГО канала на внешнем сервере (пишет request.txt, читает playlist.txt).
    remote_dir: str = "/home/user/youtubot/downloads/pi-browser"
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
    #: Сколько секунд сессия считается «активной» после ПОЛЬЗОВАТЕЛЬСКОГО
    #: действия (``state.last_seen``): старше - спящий такт без SFTP. Служебные
    #: записи фетчера активность НЕ продлевают. ``state.touch`` от HTTP-действия
    #: (заказ/advance/правка очереди) просыпает сессию.
    session_active_seconds: float = 900.0
    #: Сколько СЕТЕВЫХ тактов подряд ``pending_order`` может не давать прогресса
    #: (нет новой волны/роста очереди/активности), прежде чем залипший заказ
    #: снимем вместе с ``pending`` (0 = не снимать автоматически).
    pending_drop_ticks: int = 6
    #: Запрашивать новую пачку, когда на сервере осталось <= N незабранных .ogg.
    server_refill_at: int = 1
    #: Сколько ждать пункт волны, которого нет ни на сервере, ни в Библиотеке.
    wave_stall_seconds: float = 120.0
    #: Антиповтор: пункт волны, звучавший последние N минут, повторно не ставим
    #: и не качаем (сервер строит волну вокруг сида и не всегда это исключает).
    #: ``0`` - выключено; клампится в 0..1440.
    repeat_guard_minutes: int = 240
    #: Синтетическая «локальная волна» при бане сервера: манифест из библиотеки.
    local_wave: bool = True
    #: Сколько пунктов в локальной волне (контракт сервера: 1 сид + 5 = 6).
    local_wave_size: int = 6
    #: Локальная волна тянет ВСЕ аудиоформаты (mp3/flac/ogg); false = только .ogg
    #: (строгий ogg-контракт сервера). Влияет и на пул, и на резолв - всегда вместе.
    local_wave_any_format: bool = True
    #: Смена sig'а playlist.txt без единого .ogg, N раз подряд => сервер «застыл»:
    #: ставить disk-волну сразу, не платя wave_stall_seconds. 0 = выключить.
    local_wave_fast_churn: int = 2
    #: Сколько секунд request.txt висит непрерывно => считаем залежавшимся и
    #: перезаписываем отложенным пользовательским заказом.
    order_takeover_seconds: float = 180.0
    #: Если сервер не смог отдать волну (bot-check) - добирать очередь из
    #: локальной Библиотеки, чтобы буфер не голодал.
    fallback_to_library: bool = True
    #: Пока очередь пуста - играть эту станцию, чтобы не было тишины.
    fallback_enabled: bool = True
    fallback_station: str = "europa-plus"
    #: Как часто фетчер проверяет канал, сек.
    poll_interval: int = 10
    #: Многопользовательский режим: у каждого `sid` - своя очередь/волна/канал.
    multiuser: bool = False
    #: Корень per-user каналов на сервере; канал = ``channels_root/<sid>``.
    channels_root: str = "/home/user/youtubot/downloads/web"
    #: Через сколько секунд без активности сессию можно чистить (7 дней).
    session_ttl_seconds: float = 604800.0
    #: Готовый JSON-плейлист библиотеки для легаси-сессии ``"public"``.
    #: У остальных sid - свой файл ``data/library_playlists/<sid>.json``.
    playlist_path: str = "/home/pi/radio/data/library_playlist.json"
    #: Корень «дисковой» ветки библиотеки (source="disk").
    archive_dir: str = "/media/pi/1TB/Music"
    #: Каталог для временного ZIP-экспорта подборки (пусто = ``<data>/export_tmp``,
    #: где ``<data>`` - каталог ``playlist_path``). Специально НЕ ``/tmp``: на Pi
    #: это tmpfs всего на 256 МБ, и несжатый архив туда не влезает (ENOSPC).
    export_temp_dir: str = ""
    #: Формат экспорта подборки: ``"mp3"`` (не-mp3 треки перекодируются в MP3;
    #: магнитола играет только MP3) или ``"original"`` (исходные файлы). Дефолт
    #: используется, если запрос не задал ``format``; веб-UI формат не шлёт -> MP3.
    export_format: str = "mp3"
    #: Качество MP3-транскодинга: ``"V0"`` (LAME VBR ~245 kbps) | ``"320k"`` | ``"192k"``.
    export_mp3_quality: str = "V0"
    #: Путь к ``ffmpeg`` (пусто -> искать в PATH через ``shutil.which("ffmpeg")``).
    ffmpeg_path: str = ""
    #: Что отдавать ВНЕШНему клиенту без явного ``?q=``: ``"mp3"`` - транскод
    #: на лету (192 кбит/с, мобильный интернет не тянет FLAC 30-40 МБ) или
    #: ``"original"`` - байты файла. «Внешний» = запрос пришёл через обратный
    #: SSH-туннель на релей (для Pi это ``remote_addr`` 127.0.0.1/::1).
    #: LAN-клиенты и явный ``q=high|orig`` всегда получают исходный файл.
    external_stream: str = "mp3"
    #: Каталог кэша mp3-транскода (пусто -> ``<paths.base>/cache/transcode``).
    #: Внешний клиент получает готовый mp3 с Range - перемотка работает.
    transcode_cache_dir: str = ""
    #: Потолок кэша в МБ (0 = выключить кэш и живой поток без Range).
    #: При переполнении старейшие mp3 удаляются (LRU).
    transcode_cache_mb: int = 512
    #: Обработчик запросов на плейлист Библиотеки: "reco" (движок на Pi) или "stub" (встроенная заглушка).
    playlist_handler: str = "stub"
    #: Сколько треков отдаёт обработчик на один запрос, если размер не задан.
    default_playlist_size: int = 20
    #: Верхняя граница запрошенного размера плейлиста (защита от «count=100000»).
    max_playlist_size: int = 100

    def __post_init__(self) -> None:
        """Санитайз границ: окно антиповтора - 0..1440 минут (сутки).

        ``0`` - антиповтор выключен. Мусор/``None`` в конфиге даёт дефолт, а не
        «выключено»: иначе опечатка в YAML тихо вернула бы повтор самого сида.

        Заодно режим внешнего потока: неизвестное значение -> ``"mp3"``.
        Опять же без «тихого оригинала»: опечатка в YAML не должна вернуть
        внешнему клиенту FLAC, из-за которого и появился mp3-поток.
        """
        try:
            minutes = int(self.repeat_guard_minutes)
        except (TypeError, ValueError):
            minutes = 240
        self.repeat_guard_minutes = max(0, min(1440, minutes))
        mode = str(self.external_stream or "").strip().lower()
        self.external_stream = "original" if mode == "original" else "mp3"
        try:
            cache_mb = int(self.transcode_cache_mb)
        except (TypeError, ValueError):
            cache_mb = 512
        self.transcode_cache_mb = max(0, min(cache_mb, 8192))
        self.transcode_cache_dir = str(self.transcode_cache_dir or "").strip()


def load(path: str | os.PathLike | None = None):
    """Вернуть ``(base_cfg, browser_cfg, server_cfg)``.

    ``base_cfg`` - общий ``Config`` (пути, станции); ``server_cfg`` - копия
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


def session_server_cfg(server_cfg, bcfg, sid):
    """Конфиг сервера для сессии ``sid``.

    В однопользовательском режиме (или для ``"public"``) отдаём базовый
    ``server_cfg`` без изменений. Иначе подменяем ``remote_dir`` на
    ``<channels_root>/<sid>`` - своя обменная папка у каждого устройства.
    """
    if not bcfg.multiuser or sid in ("", "public"):
        return server_cfg
    return dataclasses.replace(server_cfg, remote_dir=posixpath.join(bcfg.channels_root, sid))
