"""Тесты tts.py: кэш-хит, ретраи, мягкая деградация."""

from __future__ import annotations

from pathlib import Path
from unittest import mock

import radio.tts as tts


def _fake_save(path: str) -> None:
    Path(path).write_bytes(b"ID3fake")


def test_synthesize_creates_file(cfg):
    with mock.patch.object(tts, "gTTS") as g:
        g.return_value.save.side_effect = _fake_save
        path = tts.synthesize("Привет, мир", cfg)

    assert path is not None
    assert Path(path).is_file()
    assert Path(path).parent == Path(cfg.paths.tts_cache)
    g.assert_called_once_with(text="Привет, мир", lang=cfg.tts.lang, slow=cfg.tts.slow)


def test_synthesize_cache_hit_does_not_resynthesize(cfg):
    with mock.patch.object(tts, "gTTS") as g:
        g.return_value.save.side_effect = _fake_save
        first = tts.synthesize("Повтор", cfg)
        second = tts.synthesize("Повтор", cfg)

    assert first == second
    assert g.call_count == 1


def test_synthesize_returns_none_on_persistent_failure(cfg):
    cfg.tts.retries = 3
    cfg.tts.backoff = 0.0
    with mock.patch.object(tts, "gTTS") as g, mock.patch.object(tts.time, "sleep") as sleep:
        g.return_value.save.side_effect = RuntimeError("network down")
        result = tts.synthesize("Не получится", cfg)

    assert result is None
    assert g.return_value.save.call_count == 3
    # backoff между попытками, но не после последней
    assert sleep.call_count == 2


def test_synthesize_retry_then_success(cfg):
    cfg.tts.retries = 3
    cfg.tts.backoff = 0.0
    calls = {"n": 0}

    def maybe_fail(path: str) -> None:
        calls["n"] += 1
        if calls["n"] < 2:
            raise RuntimeError("temporary")
        _fake_save(path)

    with mock.patch.object(tts, "gTTS") as g, mock.patch.object(tts.time, "sleep"):
        g.return_value.save.side_effect = maybe_fail
        path = tts.synthesize("Со второго раза", cfg)

    assert path is not None
    assert Path(path).is_file()
    assert calls["n"] == 2
