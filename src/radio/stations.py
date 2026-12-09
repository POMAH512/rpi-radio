"""Курированный каталог радиостанций РФ, сгруппированный по жанрам.

Список намеренно небольшой («как в приложении», без тысяч станций). Потоки
проверены воспроизведением через MPD на самом Raspberry Pi. Если станция
перестала играть - поправьте URL здесь и перезапустите `radio.service`.

Источники: Radio Record (https://www.radiorecord.ru), открытые потоки
hostingradio.ru / streamr.ru.
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = ["Station", "GENRE_NAMES", "STATIONS", "genres_payload", "by_id", "by_url", "neighbour"]

GENRE_NAMES: dict[str, str] = {
    "pop": "Поп и хиты",
    "retro": "Ретро и 90-е",
    "rock": "Рок",
    "chanson": "Шансон и дорога",
    "dance": "Танцевальное",
    "rap": "Рэп и хип-хоп",
    "chill": "Спокойное",
    "kids": "Детям",
}


@dataclass(frozen=True)
class Station:
    id: str
    name: str
    url: str
    genre: str


_RR = "https://radiorecord.hostingradio.ru/"

STATIONS: list[Station] = [
    # Поп и хиты
    Station("europa-plus", "Европа Плюс", "http://ep128.hostingradio.ru:8030/ep128", "pop"),
    Station("russkoe-radio", "Русское Радио", "https://rusradio.hostingradio.ru/rusradio96.aacp", "pop"),
    Station("hit-fm", "Хит FM", "https://hitfm.hostingradio.ru/hitfm96.aacp", "pop"),
    Station("dfm", "DFM", "https://dfm.hostingradio.ru/dfm96.aacp", "pop"),
    Station("record", "Record", _RR + "rr_main96.aacp", "pop"),
    Station("record-bighits", "Record Big Hits", _RR + "bighits96.aacp", "pop"),
    Station("record-russian-hits", "Record Русские хиты", _RR + "russianhits96.aacp", "pop"),
    # Ретро и 90-е
    Station("retro-fm", "Ретро FM", "http://retroserver.streamr.ru:8043/retro256.mp3", "retro"),
    Station("sd90", "Супердискотека 90-х", _RR + "sd9096.aacp", "retro"),
    Station("record-gold", "Record Gold", _RR + "gold96.aacp", "retro"),
    Station("eurodance", "Eurodance", _RR + "eurodance96.aacp", "retro"),
    Station("dancecore", "Dancecore", _RR + "dc96.aacp", "retro"),
    Station("record-80", "Record 80-е", _RR + "198096.aacp", "retro"),
    # Рок
    Station("nashe-radio", "Наше Радио", "http://nashe1.hostingradio.ru/nashe-128.mp3", "rock"),
    Station("maximum", "Радио Максимум", "http://maximum.hostingradio.ru/maximum128.mp3", "rock"),
    Station("record-rock", "Record Rock", _RR + "rock96.aacp", "rock"),
    # Шансон и дорога
    Station("chanson", "Радио Шансон", "http://chanson.hostingradio.ru:8041/chanson256.mp3", "chanson"),
    Station("dorozhnoe", "Дорожное радио", "http://dorognoe.hostingradio.ru:8000/dorognoe", "chanson"),
    # Танцевальное
    Station("record-deep", "Record Deep", _RR + "deep96.aacp", "dance"),
    Station("house-hits", "House Hits", _RR + "househits96.aacp", "dance"),
    Station("club-edm", "Club (EDM)", _RR + "club96.aacp", "dance"),
    Station("techno", "Techno", _RR + "techno96.aacp", "dance"),
    Station("trance-classics", "Trance Classics", _RR + "trancehits96.aacp", "dance"),
    Station("lofi", "Lo-Fi", _RR + "lofi96.aacp", "dance"),
    # Рэп и хип-хоп
    Station("rap-hits", "Rap Hits", _RR + "rap96.aacp", "rap"),
    Station("rap-classics", "Rap Classics", _RR + "rapclassics96.aacp", "rap"),
    Station("phonk", "Phonk", _RR + "phonk96.aacp", "rap"),
    Station("gop-fm", "Гоп FM", _RR + "gop96.aacp", "rap"),
    # Спокойное
    Station("chill-out", "Chill-Out", _RR + "chil96.aacp", "chill"),
    Station("dream-pop", "Dream Pop", _RR + "dreampop96.aacp", "chill"),
    Station("ambient", "Ambient", _RR + "ambient96.aacp", "chill"),
    # Детям
    Station("kids-record", "Детское (Record)", _RR + "deti96.aacp", "kids"),
    Station("skazki", "Сказки (Record)", _RR + "skazki96.aacp", "kids"),
]

_BY_ID = {s.id: s for s in STATIONS}
_BY_URL = {s.url: s for s in STATIONS}


def by_id(station_id: str) -> Station | None:
    return _BY_ID.get(station_id)


def by_url(url: str) -> Station | None:
    return _BY_URL.get(url)


def neighbour(station_id: str, step: int) -> Station | None:
    """Соседняя станция в ПЛОСКОМ порядке каталога (жанр за жанром), с зацикливанием.

    Если ``station_id`` неизвестен (напр. поток вне каталога), ``step > 0`` даёт
    первую станцию, ``step < 0`` - последнюю.
    """
    if not STATIONS:
        return None
    ids = [s.id for s in STATIONS]
    try:
        index = ids.index(station_id)
    except ValueError:
        return STATIONS[0] if step >= 0 else STATIONS[-1]
    return STATIONS[(index + step) % len(STATIONS)]


def genres_payload() -> list[dict]:
    """Данные для /api/radio: жанры в порядке GENRE_NAMES, внутри - станции."""
    out: list[dict] = []
    for genre_id, genre_name in GENRE_NAMES.items():
        items = [s for s in STATIONS if s.genre == genre_id]
        if not items:
            continue
        out.append(
            {
                "id": genre_id,
                "name": genre_name,
                "stations": [{"id": s.id, "name": s.name} for s in items],
            }
        )
    return out
