"""Погода для озвучки: цепочка провайдеров OWM → wttr.in → met.no.

Топоним не озвучиваем. При недоступности всех провайдеров — короткая мягкая фраза.
Реализация чистая и тестируемая: сеть изолирована в `_http_json` (мокается в тестах).
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

import requests

from ..config import Config

log = logging.getLogger("radio.weather")

__all__ = ["WeatherData", "fetch_weather", "get_weather_text"]

_CACHE_NAME = "weather_cache.json"


@dataclass
class WeatherData:
    """Нормализованное представление погоды (независимо от провайдера)."""

    temp: float
    feels_like: float
    wind_speed: float  # м/с
    weather_id: int | None  # код OWM (для wttr/met.no — смаплен)
    description: str  # русское описание
    provider: str
    humidity: float | None = None  # относительная влажность, %
    feels_like_provided: bool = False  # провайдер сам посчитал «ощущается»


# ---------------------------------------------------------------------------
# Склонения и текстовые добавки
# ---------------------------------------------------------------------------

def _num_forms(n: float, one: str, few: str, many: str) -> str:
    value = abs(int(round(n))) % 100
    if 11 <= value <= 14:
        return many
    value %= 10
    if value == 1:
        return one
    if 2 <= value <= 4:
        return few
    return many


def _wind_chill(temp: float, wind_ms: float) -> float:
    """Ветро-холодовой индекс JAG/TI (для T ≤ 10° и заметного ветра)."""
    v_kmh = max(0.0, wind_ms) * 3.6
    if temp > 10.0 or v_kmh <= 4.8:
        return temp
    v = v_kmh ** 0.16
    return 13.12 + 0.6215 * temp - 11.37 * v + 0.3965 * temp * v


def _heat_index(temp: float, humidity: float | None) -> float:
    """Индекс жары (Ротфуз, °C): влажность мешает испарению пота — душно.

    Осмысленно от ~26.7° и при влажности ≥ 40%; иначе возвращаем температуру.
    """
    if humidity is None or temp < 26.7 or humidity < 40.0:
        return temp
    t, r = temp, humidity
    return (
        -8.78469475556
        + 1.61139411 * t
        + 2.33854883889 * r
        - 0.14611605 * t * r
        - 0.012308094 * t * t
        - 0.0164248277778 * r * r
        + 0.002211732 * t * t * r
        + 0.00072546 * t * r * r
        - 0.000003582 * t * t * r * r
    )


def _computed_feels(temp: float, wind_ms: float, humidity: float | None) -> float:
    """Своя «ощущаемая» температура (для met.no, который её не даёт).

    До 10° — ветро-холодовой индекс; от 20° — индекс жары по влажности;
    в промежутке 10–20° — линейная интерполяция (как в модели Met Office).
    """
    if temp <= 10.0:
        return _wind_chill(temp, wind_ms)
    if temp >= 20.0:
        return _heat_index(temp, humidity)
    chill = _wind_chill(temp, wind_ms)
    heat = _heat_index(temp, humidity)
    k = (temp - 10.0) / 10.0
    return chill * (1.0 - k) + heat * k


def _is_wet(weather_id: int | None) -> bool:
    """Есть ли осадки (дождь/морось/ливень/снег/гроза)."""
    if weather_id is None:
        return False
    wid = weather_id
    return (
        200 <= wid <= 232
        or 300 <= wid <= 321
        or 500 <= wid <= 531
        or 600 <= wid <= 622
    )


def _effective(data: "WeatherData") -> float:
    """Эффективная температура для выбора одежды (с поправкой на мокрость)."""
    if data.feels_like_provided:
        effective = data.feels_like
    else:
        effective = _computed_feels(data.temp, data.wind_speed, data.humidity)
    if _is_wet(data.weather_id):
        effective -= 3.0  # промокнешь — почувствуешь холоднее
    return effective


def _clothing(feels_like: float) -> str:
    """Совет по одежде по эффективной (ощущаемой) температуре.

    Правило владельца: «тепло» — когда можно без куртки (с 20°).
    """
    t = feels_like
    if t < -20:
        return ("Очень холодно! Наденьте тёплое термобельё, тёплую зимнюю куртку "
                "с ветрозащитой, шапку, шарф, варежки и утеплённые непромокаемые ботинки.")
    if t < -10:
        return ("Морозно. Наденьте зимнюю куртку, шапку, шарф, перчатки и тёплую "
                "непромокаемую обувь.")
    if t < 0:
        return "Холодно. Наденьте тёплую куртку или пуховик, шапку, шарф и тёплую обувь."
    if t < 15:
        return "Свежо. Нужна куртка или пальто и свитер."
    if t < 20:
        return "Прохладно. Нужна лёгкая куртка или ветровка, свитер."
    if t < 28:
        return "Тепло. Можно без куртки: джинсы, футболка или худи."
    if t < 33:
        return "Жарко. Наденьте футболку, шорты или лёгкие брюки и головной убор."
    return ("Очень жарко! Наденьте лёгкую одежду и головной убор, не забудьте "
            "солнцезащитные очки; пейте больше воды.")


def _wind_advice(wind_speed: float, feels_like: float) -> str | None:
    """Конкретный совет по ветру (ветер уже измерен — никаких «если ветрено»).

    В прохладную погоду (``feels_like < 15``) ветер добавляет потребность в
    шапке/шарфе; в тёплую — достаточно ветрозащиты.
    """
    if wind_speed >= 10:
        if feels_like < 15:
            return "Ветер сильный — куртка с ветрозащитой, а также шапка и шарф."
        return "Ветер сильный — наденьте что-нибудь с ветрозащитой."
    if wind_speed >= 5:
        if feels_like < 15:
            return "Ветрено — добавьте шапку и лёгкий шарф."
        return "Ветер ощутимый — наденьте что-нибудь поплотнее."
    return None


def _precip_advice(weather_id: int | None) -> str | None:
    if weather_id is None:
        return None
    wid = weather_id
    if 200 <= wid <= 232:
        return "Гроза — возьмите дождевик и держитесь подальше от открытых мест."
    if 300 <= wid <= 321:
        return "Морось — возьмите зонт, наденьте непромокаемую обувь и куртку."
    if 502 <= wid <= 504:
        return "Сильный ливень — лучше переждать, возьмите дождевик."
    if wid == 511:
        return "Ледяной дождь — скользко, наденьте нескользящую обувь."
    if wid == 500 or wid == 501 or 520 <= wid <= 531:
        return "Идёт дождь — возьмите зонт, наденьте непромокаемую обувь и куртку."
    if 600 <= wid <= 622:
        return ("Идёт снег — наденьте тёплую непромокаемую обувь и куртку, "
                "не забудьте перчатки.")
    if wid in (701, 741):
        return "Туман — наденьте светоотражающие элементы и будьте осторожны на дороге."
    if wid in (711, 721, 731, 751, 761, 762):
        return "В воздухе дымка или пыль — наденьте очки или маску."
    if wid == 771:
        return "Шквалистый ветер — держитесь подальше от деревьев и конструкций."
    if wid == 781:
        return "Смерч — укройтесь в капитальном здании!"
    return None


def _describe_by_id(weather_id: int) -> str:
    """Русское описание по коду OWM — фолбэк, когда провайдер не дал своего."""
    for lo, hi, text in (
        (200, 232, "гроза"),
        (300, 321, "морось"),
        (500, 501, "небольшой дождь"),
        (502, 504, "сильный ливень"),
        (511, 511, "ледяной дождь"),
        (520, 531, "ливневый дождь"),
        (600, 622, "снег"),
        (701, 741, "туман"),
        (751, 762, "дымка"),
        (771, 771, "шквалистый ветер"),
        (781, 781, "смерч"),
        (800, 800, "ясно"),
        (801, 801, "малооблачно"),
        (802, 802, "переменная облачность"),
        (803, 803, "облачно с прояснениями"),
        (804, 804, "пасмурно"),
    ):
        if lo <= weather_id <= hi:
            return text
    return "без осадков"


# ---------------------------------------------------------------------------
# Провайдеры
# ---------------------------------------------------------------------------

def _http_json(url: str, headers: dict[str, str] | None, timeout: float) -> dict:
    resp = requests.get(url, headers=headers, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


def _fetch_owm(cfg: Config) -> WeatherData:
    w = cfg.weather
    url = (
        "https://api.openweathermap.org/data/2.5/weather"
        f"?lat={w.latitude}&lon={w.longitude}&units=metric&lang=ru&appid={w.owm_api_key}"
    )
    data = _http_json(url, None, w.timeout)
    main = data["main"]
    weather = (data.get("weather") or [{}])[0]
    return WeatherData(
        temp=float(main["temp"]),
        feels_like=float(main.get("feels_like", main["temp"])),
        wind_speed=float((data.get("wind") or {}).get("speed", 0.0)),
        weather_id=int(weather["id"]) if weather.get("id") is not None else None,
        description=str(weather.get("description") or "без осадков").lower(),
        provider="owm",
        humidity=float(main["humidity"]) if main.get("humidity") is not None else None,
        feels_like_provided="feels_like" in main,
    )


# wttr.in weatherCode → OWM id (минимально необходимый маппинг)
_WTTR_CODES = {
    113: 800,
    116: 802, 119: 803, 122: 804,
    143: 741, 248: 741, 260: 741,
    176: 500,
    179: 600, 182: 600, 185: 600,
    200: 200,
    263: 300, 266: 300,
    281: 600, 284: 600,
    293: 500, 296: 500, 299: 500,
    302: 502, 305: 502, 308: 502,
    311: 511, 314: 511,
    317: 600, 320: 600,
    323: 600, 326: 600, 329: 600,
    332: 602, 335: 602, 338: 602,
    350: 600,
    353: 500, 356: 502, 359: 502,
    362: 600, 365: 600,
    368: 600, 371: 602,
    374: 600, 377: 600,
    386: 200, 389: 201, 392: 200, 395: 201,
}


def _fetch_wttr(cfg: Config) -> WeatherData:
    w = cfg.weather
    url = f"https://wttr.in/{w.latitude},{w.longitude}?format=j1"
    data = _http_json(url, {"User-Agent": "radio-pi/1.0"}, w.timeout)
    cur = data["current_condition"][0]
    code = int(cur.get("weatherCode", 113))
    weather_id = _WTTR_CODES.get(code, 800)
    return WeatherData(
        temp=float(cur["tempC"]),
        feels_like=float(cur.get("FeelsLikeC", cur["tempC"])),
        wind_speed=float(cur.get("windspeedKmph", 0)) / 3.6,
        weather_id=weather_id,
        description=_describe_by_id(weather_id),
        provider="wttr",
        humidity=float(cur["humidity"]) if cur.get("humidity") is not None else None,
        feels_like_provided="FeelsLikeC" in cur,
    )


def _metno_symbol(symbol_code: str) -> tuple[int, str]:
    code = (symbol_code or "").lower()
    if "thunder" in code:
        return 200, "гроза"
    if "sleet" in code:
        return 600, "мокрый снег"
    if "snow" in code:
        return 600, "снег"
    if "heavyrain" in code:
        return 502, "сильный ливень"
    if "rain" in code or "shower" in code:
        return 500, "дождь"
    if "drizzle" in code:
        return 300, "морось"
    if "fog" in code:
        return 741, "туман"
    if "cloudy" in code:
        return 803, "облачно с прояснениями"
    if "partlycloudy" in code:
        return 802, "переменная облачность"
    if "fair" in code:
        return 801, "малооблачно"
    return 800, "ясно"


def _fetch_metno(cfg: Config) -> WeatherData:
    w = cfg.weather
    url = (
        "https://api.met.no/weatherapi/locationforecast/2.0/compact"
        f"?lat={w.latitude}&lon={w.longitude}"
    )
    data = _http_json(url, {"User-Agent": "radio-pi/1.0 (home radio)"}, w.timeout)
    first = data["properties"]["timeseries"][0]
    details = first["data"]["instant"]["details"]
    symbol_code = (
        first["data"].get("next_1_hours", {}).get("summary", {}).get("symbol_code")
        or first["data"].get("next_6_hours", {}).get("summary", {}).get("symbol_code")
        or ""
    )
    weather_id, description = _metno_symbol(symbol_code)
    return WeatherData(
        temp=float(details["air_temperature"]),
        feels_like=float(details.get("air_temperature")),
        wind_speed=float(details.get("wind_speed", 0.0)),
        weather_id=weather_id,
        description=description,
        provider="metno",
        humidity=(
            float(details["relative_humidity"])
            if details.get("relative_humidity") is not None
            else None
        ),
        feels_like_provided=False,
    )


_PROVIDERS = {"owm": _fetch_owm, "wttr": _fetch_wttr, "metno": _fetch_metno}


# ---------------------------------------------------------------------------
# Кэш и публичный API
# ---------------------------------------------------------------------------

def _cache_path(cfg: Config) -> Path:
    return Path(cfg.paths.data) / _CACHE_NAME


def _cache_key(cfg: Config) -> str:
    return f"{cfg.weather.latitude:.3f},{cfg.weather.longitude:.3f}"


def _read_cache(cfg: Config) -> WeatherData | None:
    path = _cache_path(cfg)
    try:
        with path.open("r", encoding="utf-8") as fh:
            raw = json.load(fh)
        entry = raw.get(_cache_key(cfg))
        if not entry or time.time() - entry["ts"] > cfg.weather.cache_ttl:
            return None
        return WeatherData(**entry["data"])
    except (FileNotFoundError, OSError, KeyError, TypeError, ValueError):
        return None


def _write_cache(cfg: Config, data: WeatherData) -> None:
    path = _cache_path(cfg)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        raw: dict = {}
        if path.is_file():
            try:
                with path.open("r", encoding="utf-8") as fh:
                    raw = json.load(fh)
            except (OSError, ValueError):
                raw = {}
        raw[_cache_key(cfg)] = {"ts": time.time(), "data": asdict(data)}
        with path.open("w", encoding="utf-8") as fh:
            json.dump(raw, fh, ensure_ascii=False)
    except OSError as exc:
        log.warning("не удалось записать кэш погоды: %s", exc)


def fetch_weather(cfg: Config) -> WeatherData | None:
    """Собрать погоду: кэш → провайдеры по порядку. None, если все упали."""
    cached = _read_cache(cfg)
    if cached is not None:
        return cached

    for name in cfg.weather.providers:
        fetch = _PROVIDERS.get(name)
        if fetch is None:
            log.warning("неизвестный провайдер погоды: %s", name)
            continue
        try:
            data = fetch(cfg)
            _write_cache(cfg, data)
            return data
        except Exception as exc:  # noqa: BLE001 — любой сбой → следующий провайдер
            log.warning("провайдер погоды %s не сработал: %s", name, exc)
    return None


def get_weather_text(cfg: Config, now: datetime | None = None) -> str:
    """Готовая фраза прогноза для озвучки (мягкая деградация при сбое)."""
    data = fetch_weather(cfg)
    if data is None:
        return "Не удалось узнать погоду."

    temp = round(data.temp)
    feels = round(data.feels_like)
    degrees = lambda n: _num_forms(n, "градус", "градуса", "градусов")

    parts = [f"Сейчас на улице {data.description}."]
    temp_phrase = f"Температура воздуха {temp} {degrees(temp)}"
    if temp != feels:
        temp_phrase += f", ощущается как {feels} {degrees(feels)}"
    parts.append(temp_phrase + ".")

    wind = round(data.wind_speed)
    if wind < 1:
        parts.append("Ветра почти нет.")
    else:
        parts.append(f"Ветер {wind} {_num_forms(wind, 'метр', 'метра', 'метров')} в секунду.")

    effective = _effective(data)
    advice = [_clothing(effective)]
    if data.temp >= 25 and (data.humidity or 0) >= 70:
        advice.append("Душно: влажно и тяжело — наденьте что-то дышащее и пейте больше воды.")
    if wind_advice := _wind_advice(data.wind_speed, effective):
        advice.append(wind_advice)
    if precip := _precip_advice(data.weather_id):
        advice.append(precip)
    parts.append(" ".join(advice))
    return " ".join(parts)
