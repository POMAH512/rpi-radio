"""Общие фикстуры тестов радио (пути, конфиг)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from radio.config import Config  # noqa: E402


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    """Конфиг с временными путями, пригодный для офлайн-тестов."""
    c = Config()
    c.paths.base = str(tmp_path)
    c.paths.library = str(tmp_path / "library")
    c.paths.playlists = str(tmp_path / "playlists")
    c.paths.sounds = str(tmp_path / "sounds")
    c.paths.tts_cache = str(tmp_path / "tts_cache")
    c.paths.data = str(tmp_path / "data")
    c.paths.schedule_file = str(tmp_path / "schedule.txt")
    c.paths.holiday_file = str(tmp_path / "holiday.txt")
    c.paths.birthday_file = str(tmp_path / "birthday.txt")
    for p in (c.paths.library, c.paths.playlists, c.paths.sounds, c.paths.tts_cache, c.paths.data):
        Path(p).mkdir(parents=True, exist_ok=True)
    return c
