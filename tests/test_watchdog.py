"""Тесты watchdog/heartbeat браузерного канала (M3) и GC в single-user.

Без реальных зависших потоков: часы и ``exit`` инъектируются, чтобы проверять
логику детерминированно.
"""

from __future__ import annotations

import dataclasses
import threading

from radio.browser import app as app_mod
from radio.browser import fetcher as fetcher_mod
from radio.browser import state
from radio.browser.config import BrowserConfig
from radio.browser.fetcher import (
    DEFAULT_WATCHDOG_SECONDS,
    BrowserFetcher,
    Watchdog,
    check_watchdog,
)


class _Clock:
    """Управляемые монотонные часы: без реальных ``sleep``."""

    def __init__(self, t: float = 1000.0):
        self.t = float(t)

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


class _DummyFetcher:
    """Заглушка ``_BrowserWaveFetcher``: ``tick`` без сети."""

    def __init__(self, calls=None):
        self._calls = calls

    def tick(self) -> None:
        if self._calls is not None:
            self._calls.append("tick")


def _bcfg(remote_dir="/tmp/chan", **overrides) -> BrowserConfig:
    return BrowserConfig(remote_dir=remote_dir, playlist_handler="stub", **overrides)


def _scfg(cfg, remote_dir="/tmp/chan"):
    return dataclasses.replace(cfg.music_server, remote_dir=remote_dir)


# --- Watchdog (чистая логика) --------------------------------------------

def test_watchdog_stale_after_timeout_and_beat_resets():
    clk = _Clock()
    wd = Watchdog(30.0, clock=clk)
    assert wd.enabled is True
    assert wd.stale() is False

    clk.advance(29.9)
    assert wd.stale() is False
    clk.advance(0.2)  # перешагнули лимит
    assert wd.stale() is True

    wd.beat()  # удар сбрасывает дедлайн
    assert wd.stale() is False
    assert wd.elapsed() == 0.0


def test_watchdog_disabled_never_stale():
    clk = _Clock()
    wd = Watchdog(0, clock=clk)
    assert wd.enabled is False
    clk.advance(1_000_000)
    assert wd.stale() is False


def test_check_watchdog_triggers_exit_only_when_stale(monkeypatch):
    clk = _Clock()
    wd = Watchdog(30.0, clock=clk)
    exits: list[int] = []
    dumps: list[int] = []
    monkeypatch.setattr(fetcher_mod.faulthandler, "dump_traceback", lambda: dumps.append(1))

    # Живой - выхода нет, дампа нет.
    assert check_watchdog(wd, exit_func=exits.append) is False
    assert exits == []
    assert dumps == []

    # Протух - ровно один аварийный выход (код 1) и дамп стека.
    clk.advance(30.0)
    assert check_watchdog(wd, exit_func=exits.append) is True
    assert exits == [1]
    assert dumps == [1]


# --- heartbeat прокидывается в цикл фетчера --------------------------------

def test_run_forever_calls_heartbeat_each_tick(cfg, monkeypatch):
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg))
    ticks: list[int] = []
    beats: list[int] = []
    monkeypatch.setattr(f, "tick", lambda: ticks.append(1))

    def fake_sleep(_seconds):
        if len(ticks) >= 3:
            f.stop()

    monkeypatch.setattr(fetcher_mod.time, "sleep", fake_sleep)

    # heartbeat вызывается В НАЧАЛЕ итерации - до соответствующего tick.
    f.run_forever(heartbeat=lambda: beats.append(len(ticks)))

    assert len(ticks) == 3
    assert beats == [0, 1, 2]


def test_run_forever_heartbeat_refreshes_watchdog(cfg, monkeypatch):
    clk = _Clock()
    wd = Watchdog(5.0, clock=clk)
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg))
    seen: list[int] = []

    def tick():
        seen.append(1)
        clk.advance(1.0)  # такт «съедает» секунду
        if len(seen) >= 3:
            f.stop()

    monkeypatch.setattr(f, "tick", tick)
    monkeypatch.setattr(fetcher_mod.time, "sleep", lambda _s: clk.advance(0.1))

    f.run_forever(heartbeat=wd.beat)

    assert len(seen) == 3
    assert wd.stale() is False  # удар каждый такт не даёт дедлайну истечь


# --- GC сессий в single-user (раньше никогда не запускался) -----------------

def test_tick_runs_gc_in_single_user(cfg, monkeypatch):
    f = BrowserFetcher(cfg, _bcfg(multiuser=False), _scfg(cfg))
    calls: list[str] = []
    monkeypatch.setattr(f, "_fetcher", lambda _sid: _DummyFetcher(calls))
    monkeypatch.setattr(f, "_maybe_gc", lambda: calls.append("gc"))

    f.tick()

    # Раньше single-user возвращался ПОСЛЕ tick и до gc - теперь gc идёт всегда.
    assert calls == ["tick", "gc"]


def test_tick_runs_real_gc_in_single_user(cfg, monkeypatch):
    f = BrowserFetcher(cfg, _bcfg(multiuser=False), _scfg(cfg))
    monkeypatch.setattr(f, "_fetcher", lambda _sid: _DummyFetcher())
    assert f._last_gc == 0.0

    f.tick()

    assert f._last_gc > 0.0  # реальный _maybe_gc отработал (пустой data → 0 removed)


def test_tick_runs_gc_in_multiuser(cfg, monkeypatch):
    f = BrowserFetcher(cfg, _bcfg(multiuser=True), _scfg(cfg))
    monkeypatch.setattr(state, "list_sessions", lambda _cfg: [])
    calls: list[str] = []
    monkeypatch.setattr(f, "_maybe_gc", lambda: calls.append("gc"))

    f.tick()

    assert calls == ["gc"]


# --- app.py: timeout/env, sd_notify, сторож, heartbeat-хук -----------------

def test_watchdog_timeout_env(monkeypatch):
    monkeypatch.delenv("RADIO_WATCHDOG_SECONDS", raising=False)
    assert app_mod._watchdog_timeout() == DEFAULT_WATCHDOG_SECONDS
    monkeypatch.setenv("RADIO_WATCHDOG_SECONDS", "42")
    assert app_mod._watchdog_timeout() == 42.0
    monkeypatch.setenv("RADIO_WATCHDOG_SECONDS", "0")
    assert app_mod._watchdog_timeout() == 0.0
    monkeypatch.setenv("RADIO_WATCHDOG_SECONDS", "junk")
    assert app_mod._watchdog_timeout() == DEFAULT_WATCHDOG_SECONDS
    monkeypatch.setenv("RADIO_WATCHDOG_SECONDS", "-5")
    assert app_mod._watchdog_timeout() == DEFAULT_WATCHDOG_SECONDS


def test_sd_notify_noop_without_socket(monkeypatch):
    monkeypatch.delenv("NOTIFY_SOCKET", raising=False)
    assert app_mod._sd_notify("READY=1") is False


def test_watchdog_loop_exits_when_stale(monkeypatch):
    calls: list[int] = []
    # check_watchdog сработал -> _watchdog_loop выходит (без спящих потоков).
    # Патчим имя в namespace app (там его резолвит тело цикла).
    monkeypatch.setattr(app_mod, "check_watchdog", lambda _wd: calls.append(1) or True)
    app_mod._watchdog_loop(Watchdog(1.0), threading.Event())
    assert calls == [1]


def test_heartbeat_beats_watchdog_and_notifies(monkeypatch):
    clk = _Clock()
    wd = Watchdog(10.0, clock=clk)
    clk.advance(5.0)
    notes: list[str] = []
    monkeypatch.setattr(app_mod, "_sd_notify", lambda m: notes.append(m) or True)
    monkeypatch.setattr(app_mod.faulthandler, "dump_traceback_later", lambda *a, **k: None)
    monkeypatch.setattr(app_mod.faulthandler, "cancel_dump_traceback_later", lambda: None)

    app_mod._heartbeat(wd)()

    assert wd.stale() is False
    assert notes == ["WATCHDOG=1"]
