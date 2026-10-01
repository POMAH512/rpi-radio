"""Офлайн-тесты watchdog-логики RadioService (без запуска потоков)."""

from __future__ import annotations

from radio.service import LOOP_STALE_SECONDS, RadioService


def test_stale_loops_reports_old_beat(cfg):
    """Цикл, давно не дававший пульс, попадает в список зависших."""
    svc = RadioService(cfg)
    svc._beats = {"fetcher": 100.0, "autoplay": 1100.0}

    stale = svc.stale_loops(now=1000.0 + LOOP_STALE_SECONDS + 1.0)

    assert stale == ["fetcher"]


def test_stale_loops_empty_when_fresh(cfg):
    svc = RadioService(cfg)
    svc._beats = {"fetcher": 1000.0, "autoplay": 1000.0}

    assert svc.stale_loops(now=1000.0 + 1.0) == []


def test_beat_refreshes_timestamp(cfg, monkeypatch):
    svc = RadioService(cfg)
    svc._beats = {"fetcher": 0.0}
    monkeypatch.setattr("radio.service.time.monotonic", lambda: 5000.0)

    svc._beat("fetcher")

    assert svc._beats["fetcher"] == 5000.0
