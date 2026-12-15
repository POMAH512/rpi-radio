"""Тесты вывода исполнителя/названия для 8082 (``radio.browser.metadata``)."""

from __future__ import annotations

from pathlib import Path

import pytest

from radio.browser import metadata


# --- clean_title -----------------------------------------------------------

def test_clean_title_strips_pipe_noise_and_year():
    assert metadata.clean_title(
        "Молодые ветра | Official Video | 2001"
    ) == "Молодые ветра"


def test_clean_title_strips_bracket_noise():
    assert metadata.clean_title("Song (Official Video)") == "Song"
    assert metadata.clean_title("Song [Official Audio]") == "Song"
    assert metadata.clean_title("Song (Lyrics)") == "Song"
    assert metadata.clean_title("Song (Lyric Video)") == "Song"
    assert metadata.clean_title("Song (Audio)") == "Song"
    assert metadata.clean_title("Song (HD)") == "Song"
    assert metadata.clean_title("Song (4K)") == "Song"


def test_clean_title_fullwidth_pipes():
    assert metadata.clean_title("Песня ｜ Official Video ｜") == "Песня"


def test_clean_title_never_empty():
    # всё - шум: возвращаем исходное, не обнуляем
    assert metadata.clean_title("(Official Video)") == "(Official Video)"
    assert metadata.clean_title("") == ""


def test_clean_title_keeps_meaningful_pipe_segments():
    assert metadata.clean_title("Intro | Main Theme") == "Intro Main Theme"


@pytest.mark.parametrize("dash", ["-", "\u2013", "\u2014"])
def test_clean_title_strips_edge_dashes(dash):
    assert metadata.clean_title(f"{dash} Song {dash}") == "Song"


# --- resolve: два пути -----------------------------------------------------

def test_resolve_separator_split_primary_youtube_path():
    artist, title = metadata.resolve(
        "7Б - Молодые ветра | Official Video | 2001.ogg"
    )
    assert artist == "7Б"
    assert title == "Молодые ветра"


def test_resolve_no_separator_tag_fallback():
    # имени-разделителя нет - исполнитель из тега, название из имени
    artist, title = metadata.resolve("Какая-то песня", tag_artist="Кино")
    assert artist == "Кино"
    assert title == "Какая-то песня"


def test_resolve_no_separator_tag_title_used():
    artist, title = metadata.resolve("file123", tag_artist="A", tag_title="Real Title")
    assert artist == "A"
    assert title == "Real Title"


def test_resolve_db_fields_preferred():
    artist, title = metadata.resolve(
        "Wrong - Name", tag_artist="TA", tag_title="TT",
        db_artist="DA", db_title="DT",
    )
    assert artist == "DA"
    assert title == "DT"


def test_resolve_db_artist_beats_split_artist():
    artist, title = metadata.resolve("Split - Song", db_artist="DA")
    assert artist == "DA"
    assert title == "Song"


def test_resolve_db_title_beats_split_title():
    artist, title = metadata.resolve("Split - Song (Official Video)", db_title="Clean")
    assert artist == "Split"
    assert title == "Clean"


def test_resolve_artist_precedence_when_split():
    # db_artist or split_artist or tag_artist
    assert metadata.resolve("S - T", tag_artist="TA")[0] == "S"
    assert metadata.resolve("S - T", db_artist="DA", tag_artist="TA")[0] == "DA"


def test_resolve_never_empty_title_falls_back_to_base():
    artist, title = metadata.resolve("(Official Video)")
    assert title == "(Official Video)"
    # без разделителя и без тегов название = базовое имя
    assert metadata.resolve("JustAName") == ("", "JustAName")


# --- resolve_file / read_tags ---------------------------------------------

def test_read_tags_missing_or_invalid_file_returns_empty(tmp_path: Path):
    # нет файла / битый файл / ffprobe отсутствует - не падаем
    assert metadata.read_tags(str(tmp_path / "nope.ogg")) == ("", "")
    bad = tmp_path / "bad.ogg"
    bad.write_bytes(b"not audio")
    assert metadata.read_tags(str(bad)) == ("", "")


def test_resolve_file_falls_back_to_name_without_tags(tmp_path: Path):
    # пустой/битый файл: теги не читаются, но имя с разделителем всё равно
    # даёт исполнителя и название
    f = tmp_path / "Artist - Song.ogg"
    f.write_bytes(b"x")
    assert metadata.resolve_file(str(f)) == ("Artist", "Song")


def test_resolve_file_absolute_and_relative_same():
    # basename_no_ext одинаково работает и с относительным путём
    assert metadata.resolve("a/b/Artist - Song.mp3") == ("Artist", "Song")


# --- скорость: имя с « - » не требует ffprobe ------------------------------

def test_resolve_file_skips_ffprobe_when_filename_has_dash(tmp_path, monkeypatch):
    """Имя с « - » даёт пару целиком - ffprobe не запускается (иначе минуты)."""
    media = tmp_path / "Artist - Song.ogg"
    media.write_bytes(b"x")

    def _boom(_p):
        raise AssertionError("ffprobe не нужен: имя уже содержит исполнителя")

    monkeypatch.setattr(metadata, "read_tags", _boom)
    assert metadata.resolve_file(str(media)) == ("Artist", "Song")


def test_resolve_file_uses_tags_without_dash(tmp_path, monkeypatch):
    """Без разделителя действует прежний путь через теги."""
    media = tmp_path / "Trassa 60.ogg"
    media.write_bytes(b"x")
    monkeypatch.setattr(metadata, "_CACHE", {})
    monkeypatch.setattr(
        metadata, "read_tags", lambda _p: ("Boulevard Depo", "Trassa 60")
    )
    assert metadata.resolve_file(str(media)) == ("Boulevard Depo", "Trassa 60")


# --- дисковый кэш тегов (переживает рестарт) -------------------------------

def test_disk_cache_roundtrip(tmp_path, monkeypatch):
    """Кэш пишется на диск и читается в «новом процессе» без ffprobe."""
    import json

    cache = tmp_path / "metadata_cache.json"
    media = tmp_path / "Song.ogg"
    media.write_bytes(b"x")
    monkeypatch.setattr(metadata, "_CACHE", {})

    metadata.configure_cache(str(cache))
    monkeypatch.setattr(metadata, "read_tags", lambda _p: ("Artist", "Song"))
    assert metadata.resolve_file(str(media)) == ("Artist", "Song")
    metadata.save_cache()

    saved = json.loads(cache.read_text(encoding="utf-8"))
    assert len(saved) == 1

    # Имитация рестарта: память пуста, ffprobe запрещён - данные из кэша.
    monkeypatch.setattr(metadata, "_CACHE", {})
    metadata.configure_cache(str(cache))

    def _boom(_p):
        raise AssertionError("ffprobe не должен вызываться при прогретом кэше")

    monkeypatch.setattr(metadata, "read_tags", _boom)
    assert metadata.resolve_file(str(media)) == ("Artist", "Song")
    metadata.configure_cache(None)


def test_disk_cache_ignores_changed_file(tmp_path, monkeypatch):
    """Изменившийся файл (другой размер) - промах кэша, теги читаются заново."""
    cache = tmp_path / "metadata_cache.json"
    media = tmp_path / "Old.ogg"
    media.write_bytes(b"x")
    monkeypatch.setattr(metadata, "_CACHE", {})

    metadata.configure_cache(str(cache))
    monkeypatch.setattr(metadata, "read_tags", lambda _p: ("A", "B"))
    assert metadata.resolve_file(str(media)) == ("A", "B")
    metadata.save_cache()

    monkeypatch.setattr(metadata, "_CACHE", {})
    metadata.configure_cache(str(cache))
    media.write_bytes(b"xx")
    monkeypatch.setattr(metadata, "read_tags", lambda _p: ("C", "D"))
    assert metadata.resolve_file(str(media)) == ("C", "D")
    metadata.configure_cache(None)
