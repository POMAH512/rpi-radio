"""Тесты jingles.py: выбор джингла станции и ближайшей громкости."""

from __future__ import annotations

from pathlib import Path

from radio.jingles import station_jingle, volume_jingle


def _touch(directory: Path, name: str) -> Path:
    p = directory / name
    p.write_bytes(b"ID3")
    return p


def _sounds(cfg) -> Path:
    sounds = Path(cfg.paths.sounds)
    sounds.mkdir(parents=True, exist_ok=True)
    _touch(sounds, "авторадио.mp3")
    _touch(sounds, "европа плюс.mp3")
    _touch(sounds, "радио рекорд.mp3")
    _touch(sounds, "хит эф эм.mp3")
    for n in (15, 20, 25, 30, 35, 40, 50, 60, 70, 80, 90, 100):
        _touch(sounds, f"Громкость-{n} .mp3")
    return sounds


def test_station_jingle_exact(cfg):
    sounds = _sounds(cfg)
    assert station_jingle("Авторадио", cfg) == str(sounds / "авторадио.mp3")


def test_station_jingle_normalizes_case_and_spaces(cfg):
    sounds = _sounds(cfg)
    assert station_jingle("  РАДИО   рекорд ", cfg) == str(sounds / "радио рекорд.mp3")
    assert station_jingle("Хит   Эф Эм", cfg) == str(sounds / "хит эф эм.mp3")


def test_station_jingle_missing_is_none(cfg):
    _sounds(cfg)
    assert station_jingle("Неизвестная станция", cfg) is None
    assert station_jingle("", cfg) is None


def test_volume_jingle_exact_and_nearest(cfg):
    sounds = _sounds(cfg)
    assert volume_jingle(60, cfg) == str(sounds / "Громкость-60 .mp3")
    # 52 ближе к 50, чем к 60
    assert volume_jingle(52, cfg) == str(sounds / "Громкость-50 .mp3")
    # 17 ближе к 15
    assert volume_jingle(17, cfg) == str(sounds / "Громкость-15 .mp3")
    # выше максимума — максимум
    assert volume_jingle(150, cfg) == str(sounds / "Громкость-100 .mp3")
    # ниже минимума — минимум
    assert volume_jingle(1, cfg) == str(sounds / "Громкость-15 .mp3")


def test_volume_jingle_none_without_files(cfg):
    Path(cfg.paths.sounds).mkdir(parents=True, exist_ok=True)
    assert volume_jingle(50, cfg) is None


def test_station_jingle_unknown_station_with_only_volume_files(cfg):
    sounds = Path(cfg.paths.sounds)
    sounds.mkdir(parents=True, exist_ok=True)
    _touch(sounds, "Громкость-50 .mp3")
    assert station_jingle("Авторадио", cfg) is None
    assert station_jingle("что-то другое", cfg) is None
