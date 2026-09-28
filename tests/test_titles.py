"""Тесты titles.py: нормализация названий и подбор из библиотеки."""

from __future__ import annotations

from radio.titles import match_library, normalize_title


# --- normalize_title -----------------------------------------------------

def test_normalize_lowercases_and_trims():
    assert normalize_title("  Song Name ") == "song name"


def test_normalize_drops_round_duration():
    assert normalize_title("Track (3:45)") == "track"


def test_normalize_drops_square_duration():
    assert normalize_title("Track [12:03]") == "track"


def test_normalize_replaces_punctuation():
    assert normalize_title("AC/DC - Back in Black!!!") == "ac dc back in black"


def test_normalize_collapses_spaces():
    assert normalize_title("a    --   b") == "a b"


def test_normalize_empty():
    assert normalize_title("") == ""
    assert normalize_title("   ") == ""


# --- match_library -------------------------------------------------------

def test_match_exact():
    names = ["Song One.ogg", "Song Two.ogg"]
    assert match_library("Song One", names) == ["Song One.ogg"]


def test_match_substring():
    names = ["Dire Straits - Brothers In Arms.ogg"]
    assert match_library("brothers", names) == ["Dire Straits - Brothers In Arms.ogg"]


def test_match_tokens():
    names = ["Dire Straits - Brothers In Arms.ogg"]
    assert match_library("arms straits", names) == ["Dire Straits - Brothers In Arms.ogg"]


def test_match_ignores_non_ogg():
    names = ["a.mp3", "a.flac", "a.ogg"]
    assert match_library("a", names) == ["a.ogg"]


def test_match_ogg_extension_case_insensitive():
    names = ["Track.OGG"]
    assert match_library("track", names) == ["Track.OGG"]


def test_match_priority_exact_before_substring():
    names = ["My Song Remix.ogg", "My Song.ogg", "song demo.ogg"]
    assert match_library("my song", names) == ["My Song.ogg", "My Song Remix.ogg"]


def test_match_dedup_preserves_order():
    # одно и то же имя не должно попасть в результат дважды
    names = ["My Song.ogg"]
    assert match_library("my song", names) == ["My Song.ogg"]


def test_match_empty_query():
    assert match_library("", ["a.ogg"]) == []
    assert match_library("   ", ["a.ogg"]) == []


def test_match_no_match():
    assert match_library("zzz", ["a.ogg", "b.ogg"]) == []
