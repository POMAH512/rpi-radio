"""Тесты webapp.py: JSON API мини-радио на фейковом MPD и фейковом сервере."""

from __future__ import annotations

import radio.webapp as webapp


class FakeMPD:
    def __init__(self, *, status=None, song=None, lsinfo=None, playlist=None, queue=None, fail=False):
        self._status = status or {"state": "stop", "volume": "0", "playlistlength": "0", "song": "-1"}
        self._song = song or {}
        self._lsinfo = lsinfo or []
        self._playlist = playlist or []
        self._queue = queue or []
        self.fail = fail
        self.calls: list = []

    def connect(self):
        if self.fail:
            raise OSError("MPD down")
        return self

    def close(self):
        self.calls.append("close")

    def command(self, name, *args):
        self.calls.append((name,) + tuple(args))
        if name == "lsinfo":
            return self._lsinfo
        if name == "playlistinfo":
            return self._queue
        if name == "listplaylistinfo":
            if not self._playlist:
                from radio.mpd import MPDError

                raise MPDError("ACK [50@0] No such playlist")
            return self._playlist
        if name == "listplaylist":
            if not self._playlist:
                from radio.mpd import MPDError

                raise MPDError("ACK [50@0] No such playlist")
            return [(k, v) for k, v in self._playlist if k == "file"]
        if name == "playlistinfo":
            return self._queue
        return []

    def status(self):
        return dict(self._status)

    def currentsong(self):
        return dict(self._song)

    def state(self):
        return self._status.get("state", "stop")

    def play(self, pos=None):
        self.calls.append(("play", pos))

    def pause(self, value=True):
        self.calls.append(("pause", value))

    def stop(self):
        self.calls.append("stop")

    def next(self):
        self.calls.append("next")

    def previous(self):
        self.calls.append("previous")

    def set_volume(self, volume):
        self.calls.append(("setvol", volume))

    def clear(self):
        self.calls.append("clear")

    def add(self, uri):
        self.calls.append(("add", uri))

    def delete(self, pos):
        self.calls.append(("delete", pos))

    def playlist_load(self, name):
        self.calls.append(("load", name))

    def playlist_clear(self, name):
        self.calls.append(("playlistclear", name))
        if not self._playlist:
            from radio.mpd import MPDError

            raise MPDError("ACK [50@0] No such playlist")

    def playlist_add(self, name, uri):
        self.calls.append(("playlistadd", name, uri))

    def playlist_delete(self, name, pos):
        self.calls.append(("playlistdelete", name, pos))
        files = [v for k, v in self._playlist if k == "file"]
        if 0 <= pos < len(files):
            target = files[pos]
            self._playlist = [
                (k, v) for (k, v) in self._playlist if not (k == "file" and v == target)
            ]

    def playlist_move(self, name, from_pos, to_pos):
        self.calls.append(("playlistmove", name, from_pos, to_pos))

    def update(self, path=""):
        self.calls.append(("update", path))
        return 1

    def wait_update(self, timeout=15.0):
        self.calls.append("wait_update")
        return True


class FakeServer:
    def __init__(self, cfg):
        self.cfg = cfg
        self.requests: list[str] = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def put_request(self, text):
        if not text.strip():
            raise ValueError("empty")
        self.requests.append(text)


def _client(cfg, fake_mpd, server=None):
    server = server or FakeServer(cfg)
    app = webapp.create_app(
        cfg,
        server_factory=lambda _cfg: server,
        mpd_factory=lambda _cfg: fake_mpd,
    )
    app.testing = True
    return app.test_client(), fake_mpd, server


RADIO_URL = "http://ep128.hostingradio.ru:8030/ep128"


def test_api_radio_lists_genres(cfg):
    client, _, _ = _client(cfg, FakeMPD())
    data = client.get("/api/radio").get_json()
    genres = {g["id"] for g in data["genres"]}
    assert {"pop", "retro", "rock"} <= genres
    pop = next(g for g in data["genres"] if g["id"] == "pop")
    assert any(s["id"] == "europa-plus" for s in pop["stations"])


def test_api_now_reports_station(cfg):
    mpd = FakeMPD(
        status={"state": "play", "volume": "30", "playlistlength": "1", "song": "0"},
        song={"file": RADIO_URL},
    )
    client, _, _ = _client(cfg, mpd)
    data = client.get("/api/now").get_json()
    assert data["source"] == "radio"
    assert data["station_id"] == "europa-plus"
    assert data["title"] == "Европа Плюс"
    assert data["state"] == "play"
    assert data["volume"] == 30


def test_api_now_reports_song(cfg):
    mpd = FakeMPD(
        status={"state": "play", "volume": "40", "playlistlength": "6", "song": "1"},
        song={"file": "Dire Straits - Brothers In Arms.ogg", "Title": "Brothers In Arms", "Artist": "Dire Straits"},
    )
    client, _, _ = _client(cfg, mpd)
    data = client.get("/api/now").get_json()
    assert data["source"] == "song"
    assert data["title"] == "Brothers In Arms"
    assert data["subtitle"] == "Dire Straits"
    assert data["has_next"] is True


def test_api_now_reports_offline(cfg):
    client, _, _ = _client(cfg, FakeMPD(fail=True))
    data = client.get("/api/now").get_json()
    assert data["error"]
    assert data["state"] == "stop"


def test_api_library_lists_audio(cfg):
    mpd = FakeMPD(
        lsinfo=[("file", "a.ogg"), ("Title", "A"), ("file", "cover.jpg"), ("file", "b.ogg"), ("Artist", "B")]
    )
    client, _, _ = _client(cfg, mpd)
    items = client.get("/api/library").get_json()["items"]
    assert [i["title"] for i in items] == ["A", "b"]
    assert all(i["id"].endswith(".ogg") for i in items)


def test_api_orders_empty_is_ok(cfg):
    client, _, _ = _client(cfg, FakeMPD())
    assert client.get("/api/orders").get_json() == {"items": []}


def test_api_orders_lists_items(cfg):
    mpd = FakeMPD(playlist=[("file", "x.ogg"), ("Title", "X")])
    client, _, _ = _client(cfg, mpd)
    items = client.get("/api/orders").get_json()["items"]
    assert items == [
        {"id": "x.ogg", "title": "X", "subtitle": "", "duration": 0, "removable": False}
    ]


def test_api_orders_marks_protected_tail(cfg):
    playlist = [("file", f"{c}.ogg") for c in "abcd"]
    client, _, _ = _client(cfg, FakeMPD(playlist=playlist))
    items = client.get("/api/orders").get_json()["items"]
    # последние min_remaining(2) — буфер подкачки, убирать нельзя
    assert [i["removable"] for i in items] == [True, True, False, False]


def test_api_orders_remove_first(cfg):
    playlist = [("file", f"{c}.ogg") for c in "abcd"]
    mpd = FakeMPD(playlist=playlist)
    client, _, _ = _client(cfg, mpd)
    resp = client.post("/api/orders/remove", json={"items": ["a.ogg"]})
    assert resp.get_json() == {"ok": True, "removed": 1}
    assert ("playlistdelete", cfg.mpd.orders_playlist, 0) in mpd.calls


def test_api_orders_remove_protected_is_400(cfg):
    playlist = [("file", f"{c}.ogg") for c in "abcd"]
    client, _, _ = _client(cfg, FakeMPD(playlist=playlist))
    resp = client.post("/api/orders/remove", json={"items": ["d.ogg"]})
    assert resp.status_code == 400
    assert resp.get_json()["ok"] is False


def test_api_play_orders_moves_tapped_to_front(cfg):
    playlist = [("file", f"{c}.ogg") for c in "abcd"]
    mpd = FakeMPD(playlist=playlist)
    client, _, _ = _client(cfg, mpd)
    resp = client.post("/api/play", json={"source": "orders", "index": 2})
    assert resp.get_json() == {"ok": True}
    assert ("playlistmove", cfg.mpd.orders_playlist, 2, 0) in mpd.calls
    assert ("play", 0) in mpd.calls


def test_api_play_station(cfg):
    mpd = FakeMPD()
    client, _, _ = _client(cfg, mpd)
    resp = client.post("/api/play", json={"station_id": "retro-fm"})
    assert resp.get_json() == {"ok": True}
    assert "clear" in mpd.calls
    assert ("add", "http://retroserver.streamr.ru:8043/retro256.mp3") in mpd.calls
    assert ("play", None) in mpd.calls


def test_api_play_unknown_station_400(cfg):
    client, _, _ = _client(cfg, FakeMPD())
    assert client.post("/api/play", json={"station_id": "nope"}).status_code == 400


def test_api_play_library_index(cfg):
    mpd = FakeMPD(lsinfo=[("file", "a.ogg"), ("file", "b.ogg")])
    client, _, _ = _client(cfg, mpd)
    resp = client.post("/api/play", json={"source": "library", "index": 1})
    assert resp.get_json() == {"ok": True}
    assert ("add", "a.ogg") in mpd.calls and ("add", "b.ogg") in mpd.calls
    assert ("play", 1) in mpd.calls


def test_api_play_orders(cfg):
    mpd = FakeMPD(playlist=[("file", "x.ogg")])
    client, _, _ = _client(cfg, mpd)
    resp = client.post("/api/play", json={"source": "orders", "index": 0})
    assert resp.get_json() == {"ok": True}
    assert ("load", cfg.mpd.orders_playlist) in mpd.calls
    assert ("play", 0) in mpd.calls


def test_api_control_toggle_pauses_when_playing(cfg):
    mpd = FakeMPD(status={"state": "play", "volume": "20", "playlistlength": "1", "song": "0"})
    client, _, _ = _client(cfg, mpd)
    assert client.post("/api/control", json={"action": "toggle"}).get_json() == {"ok": True}
    assert ("pause", True) in mpd.calls


def test_api_control_unknown_400(cfg):
    client, _, _ = _client(cfg, FakeMPD())
    assert client.post("/api/control", json={"action": "boom"}).status_code == 400


def test_api_volume_sets_and_validates(cfg):
    mpd = FakeMPD()
    client, _, _ = _client(cfg, mpd)
    assert client.post("/api/volume", json={"volume": 15}).get_json() == {"ok": True, "volume": 15}
    assert ("setvol", 15) in mpd.calls
    assert client.post("/api/volume", json={"volume": 150}).status_code == 400


def test_api_order_sends_request(cfg):
    client, _, server = _client(cfg, FakeMPD())
    assert client.post("/api/order", json={"query": "Dire Straits"}).get_json() == {"ok": True}
    assert server.requests == ["Dire Straits"]
    assert client.post("/api/order", json={"query": "   "}).status_code == 400


def test_api_library_delete_removes_files(cfg):
    from pathlib import Path

    lib = Path(cfg.paths.library)
    (lib / "a.ogg").write_bytes(b"a")
    (lib / "a.jpg").write_bytes(b"cover")
    (lib / "b.ogg").write_bytes(b"b")
    mpd = FakeMPD(lsinfo=[("file", "a.ogg"), ("file", "b.ogg")])
    client, _, _ = _client(cfg, mpd)

    resp = client.post("/api/library/delete", json={"items": ["a.ogg", "b.ogg"]})
    assert resp.get_json() == {"ok": True, "deleted": 2}
    assert not (lib / "a.ogg").exists()
    assert not (lib / "b.ogg").exists()
    assert not (lib / "a.jpg").exists()  # парная обложка тоже удалена
    assert ("update", "") in mpd.calls
    assert "wait_update" in mpd.calls


def test_api_library_delete_rejects_traversal(cfg):
    from pathlib import Path

    outside = Path(cfg.paths.base) / "evil.ogg"
    outside.write_bytes(b"x")
    client, _, _ = _client(cfg, FakeMPD())
    resp = client.post("/api/library/delete", json={"items": ["../evil.ogg"]})
    assert resp.status_code == 400
    assert outside.exists()


def test_api_library_delete_empty_400(cfg):
    client, _, _ = _client(cfg, FakeMPD())
    assert client.post("/api/library/delete", json={"items": []}).status_code == 400


def test_api_library_delete_stops_current(cfg):
    from pathlib import Path

    lib = Path(cfg.paths.library)
    (lib / "a.ogg").write_bytes(b"a")
    mpd = FakeMPD(song={"file": "a.ogg"}, lsinfo=[("file", "a.ogg")])
    client, _, _ = _client(cfg, mpd)
    assert client.post("/api/library/delete", json={"items": ["a.ogg"]}).get_json()["deleted"] == 1
    assert "stop" in mpd.calls


def test_api_library_delete_purges_live_queue(cfg):
    from pathlib import Path

    lib = Path(cfg.paths.library)
    (lib / "a.ogg").write_bytes(b"a")
    (lib / "b.ogg").write_bytes(b"b")
    mpd = FakeMPD(
        song={"file": "a.ogg"},
        lsinfo=[("file", "a.ogg"), ("file", "b.ogg")],
        queue=[
            ("file", "a.ogg"), ("Pos", "0"), ("Id", "10"),
            ("file", "b.ogg"), ("Pos", "2"), ("Id", "11"),
        ],
    )
    client, _, _ = _client(cfg, mpd)
    resp = client.post("/api/library/delete", json={"items": ["a.ogg", "b.ogg"]})
    assert resp.get_json() == {"ok": True, "deleted": 2}
    assert "stop" in mpd.calls
    dels = [c for c in mpd.calls if isinstance(c, tuple) and c[0] == "delete"]
    # с конца, чтобы удаление не сдвигало позиции ещё не обработанных
    assert dels == [("delete", 2), ("delete", 0)]
