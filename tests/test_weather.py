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
    assert "Прохладно. Наденьте пальто или ветровку" in text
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
