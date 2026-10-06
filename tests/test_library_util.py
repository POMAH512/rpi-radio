"""Тесты общего модуля ``radio.library_util`` (файловые/библиотечные утилиты)."""

from __future__ import annotations

from radio import library_util as lu


def test_is_audio():
    assert lu.is_audio("a.Ogg") and lu.is_audio("b.mp3") and lu.is_audio("c.flac")
    assert not lu.is_audio("c.jpg") and not lu.is_audio("") and not lu.is_audio(None)


def test_basename_no_ext():
    assert lu.basename_no_ext("dir/Name.ogg") == "Name"
    assert lu.basename_no_ext("dir\\Name.mp3") == "Name"
    assert lu.basename_no_ext("plain") == "plain"


def test_library_files_and_ogg_names(tmp_path):
    for name in ("b.ogg", "a.ogg", "c.mp3", "d.jpg"):
        (tmp_path / name).write_bytes(b"x")
    assert lu.library_files(str(tmp_path)) == ["a.ogg", "b.ogg", "c.mp3"]
    assert lu.library_ogg_names(str(tmp_path)) == ["a", "b"]


def test_library_files_missing_dir(tmp_path):
    assert lu.library_files(str(tmp_path / "nope")) == []
    assert lu.library_ogg_names(str(tmp_path / "nope")) == []


def test_audio_files_in_any_root(tmp_path):
    for name in ("b.ogg", "a.ogg", "c.mp3", "d.jpg"):
        (tmp_path / name).write_bytes(b"x")
    assert lu.audio_files_in(str(tmp_path)) == ["a.ogg", "b.ogg", "c.mp3"]
    assert lu.audio_files_in(str(tmp_path / "nope")) == []


def test_make_entry_shape_and_cover(tmp_path):
    (tmp_path / "Artist - Song.ogg").write_bytes(b"x")
    (tmp_path / "Artist - Song.jpg").write_bytes(b"y")
    (tmp_path / "Plain.ogg").write_bytes(b"x")

    entry = lu.make_entry("internal", str(tmp_path), "Artist - Song.ogg")
    assert entry == {
        "id": "internal:Artist - Song.ogg",
        "source": "internal",
        "file": "Artist - Song.ogg",
        "title": "Artist - Song",
        "artist": "Artist",
        "cover": True,
        "duration": None,
    }

    plain = lu.make_entry("disk", str(tmp_path), "Plain.ogg")
    assert plain["id"] == "disk:Plain.ogg"
    assert plain["artist"] == "" and plain["cover"] is False


def test_library_path_safety(tmp_path):
    (tmp_path / "a.ogg").write_bytes(b"x")
    assert lu.library_path(str(tmp_path), "a.ogg") == str(tmp_path / "a.ogg")
    assert lu.library_path(str(tmp_path), "../secret.ogg") is None
    assert lu.library_path(str(tmp_path), "/abs.ogg") is None
    assert lu.library_path(str(tmp_path), "cover.jpg") is None
    assert lu.library_path(str(tmp_path), "") is None


def test_resolve_in_any_root_and_exts(tmp_path):
    (tmp_path / "a.ogg").write_bytes(b"x")
    (tmp_path / "a.jpg").write_bytes(b"y")
    assert lu.resolve_in(str(tmp_path), "a.ogg") == str(tmp_path / "a.ogg")
    assert lu.resolve_in(str(tmp_path), "../secret.ogg") is None
    assert lu.resolve_in(str(tmp_path), "/abs.ogg") is None
    assert lu.resolve_in(str(tmp_path), "a.jpg") is None          # по умолчанию только аудио
    assert lu.resolve_in(str(tmp_path), "a.jpg", exts=(lu.COVER_EXT,)) == str(tmp_path / "a.jpg")
    assert lu.resolve_in(str(tmp_path), "") is None


def test_resolve_across_prefers_first_root(tmp_path):
    one = tmp_path / "one"
    two = tmp_path / "two"
    one.mkdir()
    two.mkdir()
    (two / "a.ogg").write_bytes(b"x")
    # в первом корне нет — берём второй
    assert lu.resolve_across([str(one), str(two)], "a.ogg") == (str(two / "a.ogg"), str(two))
    # появился в первом (приоритетном) — берём его
    (one / "a.ogg").write_bytes(b"y")
    assert lu.resolve_across([str(one), str(two)], "a.ogg") == (str(one / "a.ogg"), str(one))
    # пустой/None-корень пропускается, несуществующий — тоже
    assert lu.resolve_across([None, "", str(tmp_path / "nope")], "a.ogg") is None


def test_resolve_track_ssd_only(tmp_path):
    lib = tmp_path / "library"
    arc = tmp_path / "archive"
    lib.mkdir()
    arc.mkdir()
    (arc / "disk.ogg").write_bytes(b"d")
    assert lu.resolve_track(str(lib), str(arc), "disk.ogg") == (
        str(arc / "disk.ogg"), "disk",
    )
    assert lu.resolve_track(str(lib), str(arc), "missing.ogg") is None


def test_resolve_track_both_roots_ssd_wins(tmp_path):
    lib = tmp_path / "library"
    arc = tmp_path / "archive"
    lib.mkdir()
    arc.mkdir()
    (lib / "same.ogg").write_bytes(b"l")
    (arc / "same.ogg").write_bytes(b"a")
    (lib / "only.ogg").write_bytes(b"l")
    # SSD — master: при наличии в обоих корнях побеждает архив (source="disk")
    assert lu.resolve_track(str(lib), str(arc), "same.ogg") == (
        str(arc / "same.ogg"), "disk",
    )
    # только SD → source="internal"
    assert lu.resolve_track(str(lib), str(arc), "only.ogg") == (
        str(lib / "only.ogg"), "internal",
    )


def test_resolve_track_bare_name_nested_on_ssd(tmp_path):
    lib = tmp_path / "library"
    arc = tmp_path / "archive"
    lib.mkdir()
    (arc / "sub" / "deep").mkdir(parents=True)
    (arc / "sub" / "deep" / "nested.ogg").write_bytes(b"n")
    # «голое» имя без '/' → SSD basename-индекс находит вложенный путь
    assert lu.resolve_track(str(lib), str(arc), "nested.ogg") == (
        str(arc / "sub" / "deep" / "nested.ogg"), "disk",
    )
    # и явный relpath с '/' тоже резолвится
    assert lu.resolve_track(str(lib), str(arc), "sub/deep/nested.ogg") == (
        str(arc / "sub" / "deep" / "nested.ogg"), "disk",
    )


def test_resolve_track_rejects_traversal_and_absolute(tmp_path):
    lib = tmp_path / "library"
    arc = tmp_path / "archive"
    lib.mkdir()
    arc.mkdir()
    (arc / "ok.ogg").write_bytes(b"x")
    assert lu.resolve_track(str(lib), str(arc), "../secret.ogg") is None
    assert lu.resolve_track(str(lib), str(arc), "/abs.ogg") is None
    assert lu.resolve_track(str(lib), str(arc), "") is None


def test_audio_files_recursive_sees_nested(tmp_path):
    arc = tmp_path / "archive"
    (arc / "sub").mkdir(parents=True)
    (arc / "top.ogg").write_bytes(b"x")
    (arc / "sub" / "deep.mp3").write_bytes(b"x")
    (arc / "sub" / "cover.jpg").write_bytes(b"x")
    assert lu.audio_files_recursive(str(arc)) == ["sub/deep.mp3", "top.ogg"]
    assert lu.audio_files_recursive(str(arc / "nope")) == []


def test_cover_helpers(tmp_path):
    (tmp_path / "a.ogg").write_bytes(b"x")
    assert lu.cover_path_for(str(tmp_path / "a.ogg")) == str(tmp_path / "a.jpg")
    assert not lu.cover_exists(str(tmp_path), "a.ogg")
    assert lu.cover_url("a.ogg", str(tmp_path), "/api/cover/") is None

    (tmp_path / "a.jpg").write_bytes(b"y")
    assert lu.cover_exists(str(tmp_path), "a.ogg")
    assert lu.cover_url("a.ogg", str(tmp_path), "/api/cover/") == "/api/cover/a.ogg"
    assert lu.cover_url("", str(tmp_path), "/api/cover/") is None

    lu.remove_cover(str(tmp_path / "a.ogg"))
    assert not (tmp_path / "a.jpg").exists()


def test_asset_ver(tmp_path):
    (tmp_path / "a.css").write_text("hi", encoding="utf-8")
    assert len(lu.asset_ver(str(tmp_path), "a.css")) == 12
    assert lu.asset_ver(str(tmp_path), "missing.css") == "0"
