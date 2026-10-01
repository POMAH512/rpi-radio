"""Тесты погоды (сеть замокана)."""

from __future__ import annotations

import pytest

from radio import weather

OWM_OK = {
    "main": {"temp": 12.0, "feels_like": 9.0},
    "wind": {"speed": 3.2},
    "weather": [{"id": 500, "description": "небольшой дождь"}],
}


class FakeResp:
    def __init__(self, payload=None, status: int = 200) -> None:
        self._payload = payload
        self.status_code = status

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload


@pytest.fixture()
def cfg_owm(cfg):
    cfg.weather.owm_api_key = "TESTKEY"
    cfg.weather.providers = ["owm", "wttr", "metno"]
    cfg.weather.cache_ttl = 0  # по умолчанию не полагаемся на кэш
    return cfg


def _patch_owm(monkeypatch, payload, status=200, calls=None):
    def fake_get(url, headers=None, timeout=None):
        if calls is not None:
            calls.append(url)
        assert "openweathermap.org" in url
        assert "lang=ru" in url and "units=metric" in url
        return FakeResp(payload, status)

    monkeypatch.setattr(weather.requests, "get", fake_get)


def test_owm_phrase(cfg_owm, monkeypatch):
    _patch_owm(monkeypatch, OWM_OK)
    text = weather.get_weather_text(cfg_owm)
    assert "Сейчас на улице небольшой дождь." in text
    assert "Температура воздуха 12 градусов, ощущается как 9 градусов." in text
    assert "Ветер 3 метра в секунду." in text
    assert "Свежо. Нужна куртка или пальто и свитер" in text
    assert "Идёт дождь — возьмите зонт" in text


def test_snow_branch_reachable(cfg_owm, monkeypatch):
    payload = dict(OWM_OK)
    payload["weather"] = [{"id": 601, "description": "снег"}]
    _patch_owm(monkeypatch, payload)
    assert "Идёт снег" in weather.get_weather_text(cfg_owm)


def test_no_wind_phrase(cfg_owm, monkeypatch):
    payload = dict(OWM_OK)
    payload["wind"] = {"speed": 0.4}
    _patch_owm(monkeypatch, payload)
    assert "Ветра почти нет." in weather.get_weather_text(cfg_owm)


def test_metadata_degrades(cfg_owm, monkeypatch):
    def boom(url, headers=None, timeout=None):
        raise RuntimeError("network down")

    monkeypatch.setattr(weather.requests, "get", boom)
    assert weather.get_weather_text(cfg_owm) == "Не удалось узнать погоду."


def test_fallback_to_wttr(cfg_owm, monkeypatch):
    def fake_get(url, headers=None, timeout=None):
        if "openweathermap.org" in url:
            raise RuntimeError("owm down")
        assert "wttr.in" in url
        return FakeResp({"current_condition": [{
            "tempC": "5", "FeelsLikeC": "2", "windspeedKmph": "18",
            "weatherCode": "296", "weatherDesc": [{"value": "Light rain"}],
        }]})

    monkeypatch.setattr(weather.requests, "get", fake_get)
    data = weather.fetch_weather(cfg_owm)
    assert data is not None
    assert data.provider == "wttr"
    assert data.weather_id == 500
    assert data.wind_speed == pytest.approx(5.0)


def test_cache_avoids_second_call(cfg_owm, monkeypatch):
    cfg_owm.weather.cache_ttl = 3600
    calls: list[str] = []
    _patch_owm(monkeypatch, OWM_OK, calls=calls)
    weather.fetch_weather(cfg_owm)
    weather.fetch_weather(cfg_owm)
    assert len(calls) == 1


@pytest.mark.parametrize(
    "value,expected",
    [(1, "градус"), (2, "градуса"), (5, "градусов"),
     (11, "градусов"), (21, "градус"), (22, "градуса"), (0, "градусов")],
)
def test_degree_declension(value, expected):
    assert weather._num_forms(value, "градус", "градуса", "градусов") == expected


# --- шкала одежды, ветер/влажность/осадки ---------------------------------

@pytest.mark.parametrize(
    "t,word",
    [
        (-25, "Очень холодно!"),
        (-15, "Морозно."),
        (-5, "Холодно."),
        (5, "Свежо."),
        (17, "Прохладно."),
        (22, "Тепло."),
        (30, "Жарко."),
        (35, "Очень жарко!"),
    ],
)
def test_clothing_terms(t, word):
    assert weather._clothing(t).startswith(word)


def test_clothing_warm_allows_no_jacket():
    assert "Можно без куртки" in weather._clothing(22)
    assert "худи" in weather._clothing(22)
    assert "свитер" not in weather._clothing(22)


def test_wind_chill_colder_than_air():
    # 0°, ветер 10 м/с (36 км/ч) — ощущается заметно холоднее
    assert weather._wind_chill(0.0, 10.0) < -5


def test_wind_chill_ignored_when_warm_or_calm():
    assert weather._wind_chill(15.0, 10.0) == 15.0
    assert weather._wind_chill(5.0, 1.0) == 5.0


def test_heat_index_humidity_makes_hotter():
    assert weather._heat_index(32.0, 80.0) > 35.0
    assert weather._heat_index(32.0, 20.0) == 32.0


def test_computed_feels_uses_wind_chill_when_cold():
    assert weather._computed_feels(0.0, 10.0, 50.0) == weather._wind_chill(0.0, 10.0)


def test_effective_prefers_provider_feels_like():
    data = weather.WeatherData(
        temp=11.0, feels_like=7.0, wind_speed=8.0, weather_id=800,
        description="ясно", provider="owm", humidity=60.0, feels_like_provided=True,
    )
    assert weather._effective(data) == 7.0


def test_effective_computes_for_metno():
    data = weather.WeatherData(
        temp=0.0, feels_like=0.0, wind_speed=10.0, weather_id=800,
        description="ясно", provider="metno", humidity=50.0, feels_like_provided=False,
    )
    assert weather._effective(data) == weather._wind_chill(0.0, 10.0)


def test_effective_wet_penalty():
    dry = weather.WeatherData(
        temp=12.0, feels_like=12.0, wind_speed=1.0, weather_id=800,
        description="ясно", provider="owm", humidity=50.0, feels_like_provided=True,
    )
    wet = weather.WeatherData(
        temp=12.0, feels_like=12.0, wind_speed=1.0, weather_id=500,
        description="дождь", provider="owm", humidity=50.0, feels_like_provided=True,
    )
    assert weather._effective(wet) == weather._effective(dry) - 3.0


def test_humidity_parsed_from_owm(cfg_owm, monkeypatch):
    payload = dict(OWM_OK)
    payload["main"] = {"temp": 20.0, "feels_like": 20.0, "humidity": 77}
    _patch_owm(monkeypatch, payload)
    assert weather.fetch_weather(cfg_owm).humidity == 77


def test_humidity_parsed_from_wttr(cfg_owm, monkeypatch):
    def fake_get(url, headers=None, timeout=None):
        if "openweathermap.org" in url:
            raise RuntimeError("owm down")
        return FakeResp({"current_condition": [{
            "tempC": "20", "FeelsLikeC": "20", "windspeedKmph": "10",
            "humidity": "65", "weatherCode": "113",
        }]})

    monkeypatch.setattr(weather.requests, "get", fake_get)
    data = weather.fetch_weather(cfg_owm)
    assert data.humidity == 65 and data.feels_like_provided is True


def test_humidity_parsed_from_metno(cfg_owm, monkeypatch):
    def fake_get(url, headers=None, timeout=None):
        assert "api.met.no" in url
        return FakeResp({"properties": {"timeseries": [{"data": {
            "instant": {"details": {
                "air_temperature": 18.0, "wind_speed": 2.0,
                "relative_humidity": 55.0,
            }},
            "next_1_hours": {"summary": {"symbol_code": "clearsky_day"}},
        }}]}})

    monkeypatch.setattr(weather.requests, "get", fake_get)
    data = weather.fetch_weather(cfg_owm)
    assert data.provider == "metno"
    assert data.humidity == 55.0 and data.feels_like_provided is False


def test_sultry_clause_when_hot_and_humid(cfg_owm, monkeypatch):
    payload = {
        "main": {"temp": 30.0, "feels_like": 34.0, "humidity": 85},
        "wind": {"speed": 1.0},
        "weather": [{"id": 800, "description": "ясно"}],
    }
    _patch_owm(monkeypatch, payload)
    assert "Душно" in weather.get_weather_text(cfg_owm)


def test_no_sultry_clause_when_dry(cfg_owm, monkeypatch):
    payload = {
        "main": {"temp": 30.0, "feels_like": 30.0, "humidity": 30},
        "wind": {"speed": 1.0},
        "weather": [{"id": 800, "description": "ясно"}],
    }
    _patch_owm(monkeypatch, payload)
    assert "Душно" not in weather.get_weather_text(cfg_owm)


# --- ветер: совет конкретный, без «если ветрено» --------------------------

def test_no_conditional_wind_phrase(cfg_owm, monkeypatch):
    _patch_owm(monkeypatch, OWM_OK)
    assert "если ветрено" not in weather.get_weather_text(cfg_owm).lower()


def test_strong_wind_adds_headwear_when_cold(cfg_owm, monkeypatch):
    payload = {
        "main": {"temp": 5.0, "feels_like": 2.0},
        "wind": {"speed": 12.0},
        "weather": [{"id": 800, "description": "ясно"}],
    }
    _patch_owm(monkeypatch, payload)
    text = weather.get_weather_text(cfg_owm)
    assert "Ветер сильный" in text
    assert "шапка" in text


def test_light_wind_adds_scarf_when_cool(cfg_owm, monkeypatch):
    payload = {
        "main": {"temp": 12.0, "feels_like": 9.0},
        "wind": {"speed": 6.0},
        "weather": [{"id": 800, "description": "ясно"}],
    }
    _patch_owm(monkeypatch, payload)
    assert "Ветрено — добавьте шапку" in weather.get_weather_text(cfg_owm)


def test_wind_advice_has_no_headwear_when_warm(cfg_owm, monkeypatch):
    payload = {
        "main": {"temp": 24.0, "feels_like": 24.0},
        "wind": {"speed": 6.0},
        "weather": [{"id": 800, "description": "ясно"}],
    }
    _patch_owm(monkeypatch, payload)
    text = weather.get_weather_text(cfg_owm)
    assert "Ветер ощутимый" in text
    assert "шапку" not in text
