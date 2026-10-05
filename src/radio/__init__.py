"""
Радио на Raspberry Pi 5: браузерный канал (8082) — звук играет в браузере клиента.

Старый канал 8081 (MPD + Bluetooth-колонка JBL, расписание/погода/праздники/TTS)
законсервирован в :mod:`radio.legacy` и на RPi5 не используется (цель переноса —
Raspberry Pi 3 + AIY Voice Kit). Из живого кода legacy не импортируется.

Пакет намеренно состоит из небольших тестируемых модулей (см. <notes-file>).
"""

__all__ = [
    "config",
    "server_client",
    "library_util",
    "wave_store",
    "wave_fetcher",
    "playlist_handler",
    "stations",
    "titles",
]
