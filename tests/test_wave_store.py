"""Тесты общего модуля ``radio.wave_store`` (логика волны/pending поверх dict)."""

from __future__ import annotations

from radio import wave_store as ws


def test_wave_read_defaults():
    assert ws.wave_read({}) == ("", [], 0, None)


def test_wave_set_and_identity():
    d: dict = {}
    assert ws.wave_set(d, "s1", ["A", "B"]) is True
    assert d["titles"] == ["A", "B"] and d["cursor"] == 0
    assert ws.wave_set(d, "s1", ["A", "B"]) is False   # тот же манифест
    assert ws.wave_set(d, "s2", ["C"]) is True          # новая волна
    assert ws.wave_set(d, "s3", []) is False            # пустой манифест — не стираем


def test_wave_set_resets_cursor_and_stall():
    d = {"titles": ["A"], "cursor": 5, "stall_since": 1.0, "sig": "old"}
    assert ws.wave_set(d, "new", ["X"]) is True
    assert d["cursor"] == 0 and "stall_since" not in d


def test_wave_advance_clamps():
    d = {"titles": ["A", "B"], "cursor": 0}
    ws.wave_advance(d, 5)
    assert d["cursor"] == 2
    ws.wave_advance(d, -3)   # не уходит ниже нуля
    assert d["cursor"] == 2


def test_wave_stall():
    d: dict = {}
    ws.wave_stall(d, 123.0)
    assert d["stall_since"] == 123.0
    ws.wave_stall(d, None)
    assert "stall_since" not in d


def test_wave_read_clamps_cursor_and_bad_stall():
    _sig, titles, cursor, stall = ws.wave_read(
        {"titles": ["A"], "cursor": 99, "stall_since": "bad"}
    )
    assert cursor == 1 and stall is None


def test_pending_ttl():
    d: dict = {}
    ws.pending_set(d, True, ttl=100)
    assert ws.pending_get(d) is True
    ws.pending_set(d, False)
    assert ws.pending_get(d) is False
    assert ws.pending_get({"pending": True, "until": 0.0}) is False  # TTL истёк
