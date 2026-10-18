"""Юнит-тесты вынесенного экспорта подборки (``browser.export``)."""

from __future__ import annotations

import os
import time
from types import SimpleNamespace

from radio.browser import export


# --- имена внутри ZIP -------------------------------------------------------

def test_safe_zip_name_strips_forbidden_and_control_chars():
    assert export._safe_zip_name('a/b\\c:d*e?f"g<h>i|j\x00k') == "abcdefghijk"


def test_safe_zip_name_normalizes_whitespace_and_trailing_dots():
    assert export._safe_zip_name("  Art  ist \t -  Title. ") == "Art ist - Title"


def test_safe_zip_name_none_and_limit():
    assert export._safe_zip_name(None) == ""
    assert export._safe_zip_name("a" * 99 + ".b") == "a" * 99
    assert len(export._safe_zip_name("b" * 120)) == 100


def test_unique_zip_name_numbers_collisions_and_keeps_extension():
    used: set = set()
    assert export._unique_zip_name("A - B.mp3", used) == "A - B.mp3"
    assert export._unique_zip_name("A - B.mp3", used) == "A - B (2).mp3"
    assert export._unique_zip_name("A - B.mp3", used) == "A - B (3).mp3"
    # другие расширения не конфликтуют
    assert export._unique_zip_name("A - B.ogg", used) == "A - B.ogg"


# --- качество MP3 -----------------------------------------------------------

def test_mp3_quality_args_known_values():
    assert export._mp3_quality_args("V0") == ["-q:a", "0"]
    assert export._mp3_quality_args("320k") == ["-b:a", "320k"]
    assert export._mp3_quality_args(" 192k ") == ["-b:a", "192k"]


def test_mp3_quality_args_unknown_falls_back_to_v0():
    assert export._mp3_quality_args(None) == ["-q:a", "0"]
    assert export._mp3_quality_args("") == ["-q:a", "0"]
    assert export._mp3_quality_args("bogus") == ["-q:a", "0"]


# --- временный каталог / уборка --------------------------------------------

def test_export_temp_dir_uses_configured_dir_and_creates_it(tmp_path):
    want = tmp_path / "nested" / "export_tmp"
    bcfg = SimpleNamespace(export_temp_dir=str(want), playlist_path="")
    assert export._export_temp_dir(bcfg) == str(want)
    assert want.is_dir()


def test_export_temp_dir_falls_back_next_to_playlist_path(tmp_path):
    playlist = tmp_path / "data" / "playlist.json"
    bcfg = SimpleNamespace(export_temp_dir="", playlist_path=str(playlist))
    assert export._export_temp_dir(bcfg) == str(tmp_path / "data" / "export_tmp")


def test_cleanup_stale_archives_removes_only_old_zips(tmp_path):
    old_zip = tmp_path / "old.zip"
    fresh_zip = tmp_path / "fresh.zip"
    old_txt = tmp_path / "old.txt"
    for path in (old_zip, fresh_zip, old_txt):
        path.write_bytes(b"x")

    old = time.time() - 1000
    os.utime(old_zip, (old, old))
    os.utime(old_txt, (old, old))

    export._cleanup_stale_archives(str(tmp_path), max_age=100)

    assert not old_zip.exists()
    assert fresh_zip.exists()
    assert old_txt.exists()


def test_remove_file_is_silent_for_missing_and_removes_existing(tmp_path):
    export._remove_file(str(tmp_path / "missing.bin"))  # не бросает
    path = tmp_path / "tmp.bin"
    path.write_bytes(b"x")
    export._remove_file(str(path))
    assert not path.exists()


# --- ffmpeg -----------------------------------------------------------------

def test_ffmpeg_bin_prefers_config_then_path(monkeypatch):
    monkeypatch.setattr(export.shutil, "which", lambda name: "C:/bin/ffmpeg")
    assert export._ffmpeg_bin(SimpleNamespace(ffmpeg_path="")) == "C:/bin/ffmpeg"

    def _unexpected(_name):
        raise AssertionError("which не должен вызываться при явном пути")

    monkeypatch.setattr(export.shutil, "which", _unexpected)
    assert export._ffmpeg_bin(SimpleNamespace(ffmpeg_path=" /opt/ffmpeg ")) == "/opt/ffmpeg"


def test_ffmpeg_prefix_uses_nice_and_ionice_when_available(monkeypatch):
    monkeypatch.setattr(
        export.shutil, "which", lambda name: name if name in ("nice", "ionice") else None
    )
    assert export._ffmpeg_prefix("ffmpeg") == [
        "nice", "-n", "10", "ionice", "-c", "2", "-n", "7", "ffmpeg",
    ]


def test_ffmpeg_prefix_degrades_to_bare_binary(monkeypatch):
    monkeypatch.setattr(export.shutil, "which", lambda _name: None)
    assert export._ffmpeg_prefix("ffmpeg") == ["ffmpeg"]
