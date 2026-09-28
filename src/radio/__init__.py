"""
Радио на Raspberry Pi 5: интернет-радио (MPD) + Bluetooth-колонка JBL,
расписание, погода, праздники, громкие джинглы и заказы музыки с внешнего сервера.

Пакет намеренно состоит из небольших тестируемых модулей (см. <notes-file>).
"""

__all__ = [
    "config",
    "mpd",
    "playqueue",
    "server_client",
    "music_fetcher",
    "autoplay",
    "tts",
    "weather",
    "holidays",
    "schedule",
    "announcements",
    "jingles",
    "stations",
    "webapp",
    "service",
]
