"""Тесты ``radio.playlist_handler`` — локальный обработчик запросов (заглушка/движок)."""

from __future__ import annotations

import json
import random
import urllib.error

from radio import playlist_handler as ph


def _library(tmp_path, names):
    lib = tmp_path / "library"
    lib.mkdir()
    for n in names:
        (lib / n).write_bytes(b"x")
    return str(lib)


def test_stub_returns_count_internal_tracks(tmp_path):
    lib = _library(tmp_path, [f"{i:02d} - Song.ogg" for i in range(20)])
    result = ph.handle("любой запрос", library=lib, archive="/nope", count=5, sid="alice")
    assert result["accepted"] is True
    assert result["message"] == "Запрос принят"
    assert len(result["tracks"]) == 5
    assert all(t["source"] == "internal" for t in result["tracks"])
    assert len({t["id"] for t in result["tracks"]}) == 5
    for t in result["tracks"]:
        assert t["file"].endswith(".ogg") and t["id"] == f"internal:{t['file']}"


def test_stub_deterministic_per_sid_and_query(tmp_path):
    lib = _library(tmp_path, [f"{i:02d}.ogg" for i in range(30)])
    a1 = ph.handle("rock", library=lib, archive="/nope", count=5, sid="alice")["tracks"]
    a2 = ph.handle("rock", library=lib, archive="/nope", count=5, sid="alice")["tracks"]
    b = ph.handle("rock", library=lib, archive="/nope", count=5, sid="bob")["tracks"]
    assert [t["id"] for t in a1] == [t["id"] for t in a2]
    assert [t["id"] for t in a1] != [t["id"] for t in b]  # другой sid -> другое


def test_stub_returns_all_when_fewer_than_count(tmp_path):
    lib = _library(tmp_path, ["a.ogg", "b.ogg"])
    result = ph.handle("q", library=lib, archive="/nope", count=5, sid="s")
    assert len(result["tracks"]) == 2


def test_stub_empty_library_is_accepted_with_no_tracks(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    result = ph.handle("q", library=str(empty), archive="/nope", count=5, sid="s")
    assert result["accepted"] is True
    assert result["message"] == "Запрос принят"
    assert result["tracks"] == []


def test_rng_override_is_used(tmp_path):
    lib = _library(tmp_path, [f"{i:02d}.ogg" for i in range(10)])
    rng = random.Random(1234)
    result = ph.handle("q", library=lib, archive="/nope", count=3, sid="s", rng=rng)
    expected = random.Random(1234).sample([f"{i:02d}.ogg" for i in range(10)], 3)
    assert [t["file"] for t in result["tracks"]] == expected


def test_get_handler_unknown_falls_back_to_stub(tmp_path):
    assert ph.get_handler("stub") is ph._stub
    assert ph.get_handler("nope") is ph._stub
    assert ph.get_handler(None) is ph._stub


def test_get_handler_reco():
    assert ph.get_handler("reco") is ph._reco
    assert ph.get_handler("RECO") is ph._reco


def _patch_urlopen(monkeypatch, payload):
    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return json.dumps(payload).encode("utf-8")

    monkeypatch.setattr(ph.urllib.request, "urlopen", lambda *a, **k: _Resp())


def test_reco_maps_api_items_to_disk_entries(tmp_path, monkeypatch):
    archive = tmp_path / "archive"
    nested = archive / "music_things" / "music" / "YandexMusic"
    nested.mkdir(parents=True)
    name = "Artist - Song.flac"
    (nested / name).write_bytes(b"x")
    (nested / "Artist - Song.jpg").write_bytes(b"j")
    rel = "music_things/music/YandexMusic/" + name
    _patch_urlopen(monkeypatch, {
        "count": 1,
        "items": [{"file": rel, "title": "Song", "artist": "Artist", "duration_s": 200.0}],
    })

    result = ph.handle("q", library="/nope", archive=str(archive), count=10, sid="s", handler=ph.RECO)

    assert result["accepted"] is True
    assert len(result["tracks"]) == 1
    t = result["tracks"][0]
    assert t["source"] == "disk"
    assert t["file"] == rel
    assert t["id"] == "disk:" + rel
    assert t["title"] == "Song"
    assert t["artist"] == "Artist"
    assert t["cover"] is True
    assert t["duration"] == 200.0


def test_reco_derives_artist_when_missing(tmp_path, monkeypatch):
    archive = tmp_path / "archive"
    archive.mkdir()
    (archive / "Some Artist - Some Song.ogg").write_bytes(b"x")
    _patch_urlopen(monkeypatch, {"items": [{"file": "Some Artist - Some Song.ogg"}]})

    result = ph.handle("q", library="/nope", archive=str(archive), count=5, sid="s", handler=ph.RECO)

    t = result["tracks"][0]
    assert t["title"] == "Some Artist - Some Song"
    assert t["artist"] == "Some Artist"
    assert t["cover"] is False


def test_reco_error_returns_unavailable(tmp_path, monkeypatch):
    lib = _library(tmp_path, ["a.ogg", "b.ogg"])

    def boom(*a, **k):
        raise urllib.error.URLError("engine down")

    monkeypatch.setattr(ph.urllib.request, "urlopen", boom)

    result = ph.handle("q", library=lib, archive="/nope", count=5, sid="s", handler=ph.RECO)

    assert result["accepted"] is False
    assert result["message"] == "Движок подбора недоступен"
    assert result["tracks"] == []
    assert all(t["source"] != "internal" for t in result["tracks"])


def test_reco_empty_items_returns_not_found(tmp_path, monkeypatch):
    lib = _library(tmp_path, ["a.ogg", "b.ogg", "c.ogg"])
    _patch_urlopen(monkeypatch, {"items": []})

    result = ph.handle("q", library=lib, archive="/nope", count=5, sid="s", handler=ph.RECO)

    assert result["accepted"] is True
    assert result["message"] == "По запросу ничего не найдено"
    assert result["tracks"] == []
    assert all(t["source"] != "internal" for t in result["tracks"])


def test_stub_handler_still_returns_internal_tracks(tmp_path):
    lib = _library(tmp_path, [f"{i:02d}.ogg" for i in range(10)])
    result = ph.handle("q", library=lib, archive="/nope", count=4, sid="s", handler="stub")

    assert result["accepted"] is True
    assert result["message"] == "Запрос принят"
    assert len(result["tracks"]) == 4
    assert all(t["source"] == "internal" for t in result["tracks"])


def test_reco_sends_parsed_size_in_post_body(tmp_path, monkeypatch):
    captured = {}

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return json.dumps({"items": []}).encode("utf-8")

    def fake_urlopen(req, *a, **k):
        captured["body"] = json.loads(req.data.decode("utf-8"))
        return _Resp()

    monkeypatch.setattr(ph.urllib.request, "urlopen", fake_urlopen)

    ph._reco("3 часа рока", _library(tmp_path, ["a.ogg"]), "/nope", 20, "public", None)

    body = captured["body"]
    assert body["top"] == 0
    assert body["minutes"] == 180.0
    assert body["query"] == "рока"


def _capture_reco_body(monkeypatch):
    captured = {}

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return json.dumps({"items": []}).encode("utf-8")

    def fake_urlopen(req, *a, **k):
        captured["body"] = json.loads(req.data.decode("utf-8"))
        return _Resp()

    monkeypatch.setattr(ph.urllib.request, "urlopen", fake_urlopen)
    return captured


def test_reco_sends_genre_and_mode(monkeypatch):
    """Жанровый запрос уходит в reco с genre/genre_mode (strict/soft)."""
    captured = _capture_reco_body(monkeypatch)

    ph.handle(
        "джаз на вечер",
        library="/nope",
        archive="/nope",
        count=20,
        sid="s",
        handler=ph.RECO,
        genre_mode="soft",
    )

    body = captured["body"]
    assert body["genre"] == "Jazz"
    assert body["genre_mode"] == "soft"


def test_reco_clamps_parsed_count_to_max_count(monkeypatch):
    captured = _capture_reco_body(monkeypatch)

    result = ph.handle(
        "5000 треков",
        library="/nope",
        archive="/nope",
        count=20,
        sid="s",
        handler=ph.RECO,
        max_count=100,
    )

    assert result["accepted"] is True
    assert captured["body"]["top"] == 100


def test_reco_without_max_count_keeps_parsed_count(monkeypatch):
    captured = _capture_reco_body(monkeypatch)

    ph.handle(
        "5000 треков",
        library="/nope",
        archive="/nope",
        count=20,
        sid="s",
        handler=ph.RECO,
    )

    assert captured["body"]["top"] == 5000


def test_reco_duration_mode_not_clamped(monkeypatch):
    captured = _capture_reco_body(monkeypatch)

    ph.handle(
        "3 часа рока",
        library="/nope",
        archive="/nope",
        count=20,
        sid="s",
        handler=ph.RECO,
        max_count=100,
    )

    assert captured["body"]["top"] == 0
    assert captured["body"]["minutes"] == 180.0
