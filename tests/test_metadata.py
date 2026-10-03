"""Тесты вывода исполнителя/названия для 8082 (``radio.browser.metadata``)."""

from __future__ import annotations

from pathlib import Path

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
    # всё — шум: возвращаем исходное, не обнуляем
    assert metadata.clean_title("(Official Video)") == "(Official Video)"
    assert metadata.clean_title("") == ""


def test_clean_title_keeps_meaningful_pipe_segments():
    assert metadata.clean_title("Intro | Main Theme") == "Intro Main Theme"


# --- resolve: два пути -----------------------------------------------------

def test_resolve_separator_split_primary_youtube_path():
    artist, title = metadata.resolve(
        "7Б - Молодые ветра | Official Video | 2001.ogg"
    )
    assert artist == "7Б"
    assert title == "Молодые ветра"


def test_resolve_no_separator_tag_fallback():
    # имени-разделителя нет — исполнитель из тега, название из имени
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
    # нет файла / битый файл / ffprobe отсутствует — не падаем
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
