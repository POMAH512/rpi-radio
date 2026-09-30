"""Тесты webapp.py: JSON API мини-радио на фейковом MPD и фейковом сервере.

Модель: «Мой плейлист» (/api/orders) — живая очередь MPD (локальные файлы),
станции дописываются в конец и не стирают список.
"""

from __future__ import annotations

from pathlib import Path

import radio.webapp as webapp
from radio.mpd import MPDError


def _parse(rows):
    items: list[dict] = []
    cur: dict | None = None
    for k, v in rows:
        if k == "file":
            cur = {"file": v}
            items.append(cur)
        elif cur is not None:
            cur[k] = v
    return items


class FakeMPD:
    """Модель живой очереди: список словарей + позиция играющего."""

    def __init__(self, *, status=None, song=None, lsinfo=None, queue=None, fail=False):
        self._status = status or {"state": "stop", "volume": "0", "playlistlength": "0", "song": "-1"}
        self._song = song or {}
        self._lsinfo = lsinfo or []
        self.queue = _parse(queue or [])
        self.fail = fail
        self.calls: list = []

    # --- соединение ---
    def connect(self):
        if self.fail:
            raise OSError("MPD down")
        return self

    def close(self):
        self.calls.append("close")

    # --- чтение ---
    def status(self):
        return dict(self._status)

    def currentsong(self):
        return dict(self._song)

    def state(self):
        return self._status.get("state", "stop")

    def songs(self):
        out = []
        for i, s in enumerate(self.queue):
            item = dict(s)
            item["Pos"] = str(i)
            out.append(item)
        return out

    def command(self, name, *args):
        self.calls.append((name,) + tuple(args))
        if name == "lsinfo":
            return self._lsinfo
        if name == "playlistinfo":
            rows = []
            for s in self.songs():
                rows.append(("file", s["file"]))
                for k in ("Title", "Artist", "Pos", "Id"):
                    if k in s:
                        rows.append((k, s[k]))
            return rows
        return []

    # --- изменения очереди ---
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

    def add(self, uri):
        self.queue.append({"file": uri})
        self.calls.append(("add", uri))

    def delete(self, pos):
        self.calls.append(("delete", pos))
        del self.queue[int(pos)]

    def move(self, a, b):
        self.calls.append(("move", a, b))
        item = self.queue.pop(int(a))
        self.queue.insert(int(b), item)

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


# --- станции / now / library ---------------------------------------------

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
        status={"state": "play", "volume": "40", "playlistlength": "2", "song": "0"},
        song={"file": "Dire Straits - Brothers In Arms.ogg", "Title": "Brothers In Arms", "Artist": "Dire Straits"},
        queue=[("file", "Dire Straits - Brothers In Arms.ogg"), ("file", "b.ogg")],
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


def test_api_now_reports_cover_when_present(cfg):
    (Path(cfg.paths.library) / "song.jpg").write_bytes(b"JPG")
    mpd = FakeMPD(
        status={"state": "play", "volume": "40", "playlistlength": "1", "song": "0"},
        song={"file": "song.ogg", "Title": "Song", "Artist": "Art"},
        queue=[("file", "song.ogg")],
    )
    client, _, _ = _client(cfg, mpd)
    data = client.get("/api/now").get_json()
    assert data["cover"] == "/api/cover/song.ogg"


def test_api_now_cover_is_null_without_jpg(cfg):
    mpd = FakeMPD(
        status={"state": "play", "volume": "40", "playlistlength": "1", "song": "0"},
        song={"file": "song.ogg", "Title": "Song"},
        queue=[("file", "song.ogg")],
    )
    client, _, _ = _client(cfg, mpd)
    assert client.get("/api/now").get_json()["cover"] is None


def test_api_library_lists_audio(cfg):
    mpd = FakeMPD(
        lsinfo=[("file", "a.ogg"), ("Title", "A"), ("file", "cover.jpg"), ("file", "b.ogg"), ("Artist", "B")]
    )
    client, _, _ = _client(cfg, mpd)
    items = client.get("/api/library").get_json()["items"]
    assert [i["title"] for i in items] == ["A", "b"]
    assert all(i["id"].endswith(".ogg") for i in items)


def test_api_cover_serves_paired_jpg(cfg):
    (Path(cfg.paths.library) / "song.ogg").write_bytes(b"OGG")
    (Path(cfg.paths.library) / "song.jpg").write_bytes(b"JPGDATA")
    client, _, _ = _client(cfg, FakeMPD())
    resp = client.get("/api/cover/song.ogg")
    assert resp.status_code == 200
    assert resp.data == b"JPGDATA"
    # нет парного jpg -> 404; traversal и не-аудио -> 404
    assert client.get("/api/cover/other.ogg").status_code == 404
    assert client.get("/api/cover/../secret.jpg").status_code == 404


# --- «Мой плейлист» (/api/orders) ----------------------------------------

def test_api_orders_empty_is_ok(cfg):
    client, _, _ = _client(cfg, FakeMPD())
    assert client.get("/api/orders").get_json() == {"items": [], "pending": False}


def test_api_orders_lists_local_queue(cfg):
    mpd = FakeMPD(queue=[("file", "x.ogg"), ("Title", "X")])
    client, _, _ = _client(cfg, mpd)
    data = client.get("/api/orders").get_json()
    # ничего не играет -> всё убираемо
    assert data["items"] == [
        {"id": "x.ogg", "title": "X", "subtitle": "", "duration": 0, "removable": True}
    ]


def test_api_orders_marks_only_playing_not_removable(cfg):
    mpd = FakeMPD(
        status={"state": "play", "volume": "10", "playlistlength": "4", "song": "1"},
        queue=[("file", f"{c}.ogg") for c in "abcd"],
    )
    client, _, _ = _client(cfg, mpd)
    items = client.get("/api/orders").get_json()["items"]
    assert [i["removable"] for i in items] == [True, False, True, True]


def test_api_orders_ignores_streams(cfg):
    mpd = FakeMPD(queue=[("file", RADIO_URL), ("file", "a.ogg")])
    client, _, _ = _client(cfg, mpd)
    items = client.get("/api/orders").get_json()["items"]
    assert [i["id"] for i in items] == ["a.ogg"]


def test_api_orders_reports_pending(cfg):
    from radio import wavestate

    wavestate.set_pending(cfg, True, ttl=300)
    client, _, _ = _client(cfg, FakeMPD())
    assert client.get("/api/orders").get_json()["pending"] is True


def test_api_orders_includes_wave_tail(cfg):
    """В хвосте списка — оставшиеся пункты волны (пассивные, не удаляются)."""
    from radio import wavestate

    wavestate.set_wave(cfg, "sig", ["Wave A", "Wave B"])
    client, _, _ = _client(cfg, FakeMPD(queue=[("file", "x.ogg"), ("Title", "X")]))
    items = client.get("/api/orders").get_json()["items"]

    assert [i["id"] for i in items] == ["x.ogg", "wave:0", "wave:1"]
    assert items[1]["state"] == "wave"
    assert items[1]["title"] == "Wave A"
    assert items[1]["source"] == "server"
    assert items[1]["removable"] is False


def test_api_orders_wave_tail_source_disk_when_in_library(cfg):
    """Пункт волны, совпавший с Библиотекой, помечается «с диска»."""
    from radio import wavestate

    (Path(cfg.paths.library) / "Wave A.ogg").write_bytes(b"x")
    wavestate.set_wave(cfg, "sig", ["Wave A", "Wave B"])
    client, _, _ = _client(cfg, FakeMPD())
    items = client.get("/api/orders").get_json()["items"]

    sources = {i["title"]: i["source"] for i in items if i["state"] == "wave"}
    assert sources == {"Wave A": "disk", "Wave B": "server"}


def test_api_orders_omits_passed_wave_titles(cfg):
    from radio import wavestate

    wavestate.set_wave(cfg, "sig", ["Wave A", "Wave B"])
    wavestate.advance(cfg, 1)
    client, _, _ = _client(cfg, FakeMPD())
    items = client.get("/api/orders").get_json()["items"]

    assert [i["title"] for i in items] == ["Wave B"]


def test_api_orders_remove_by_position(cfg):
    mpd = FakeMPD(
        status={"state": "play", "volume": "10", "playlistlength": "4", "song": "0"},
        queue=[("file", f"{c}.ogg") for c in "abcd"],
    )
    client, _, _ = _client(cfg, mpd)
    resp = client.post("/api/orders/remove", json={"items": ["c.ogg"]})
    assert resp.get_json() == {"ok": True, "removed": 1}
    assert ("delete", 2) in mpd.calls
    assert [s["file"] for s in mpd.queue] == ["a.ogg", "b.ogg", "d.ogg"]


def test_api_orders_remove_playing_is_400(cfg):
    mpd = FakeMPD(
        status={"state": "play", "volume": "10", "playlistlength": "4", "song": "0"},
        queue=[("file", f"{c}.ogg") for c in "abcd"],
    )
    client, _, _ = _client(cfg, mpd)
    resp = client.post("/api/orders/remove", json={"items": ["a.ogg"]})
    assert resp.status_code == 400
    assert resp.get_json()["ok"] is False


# --- воспроизведение ------------------------------------------------------

def test_api_play_station_does_not_clear_list(cfg):
    mpd = FakeMPD(queue=[("file", "keep.ogg")])
    client, _, _ = _client(cfg, mpd)
    resp = client.post("/api/play", json={"station_id": "retro-fm"})
    assert resp.get_json() == {"ok": True}
    assert "clear" not in mpd.calls
    assert ("add", "http://retroserver.streamr.ru:8043/retro256.mp3") in mpd.calls
    assert ("play", 1) in mpd.calls  # станция встала в конец и играет
    assert [s["file"] for s in mpd.queue][0] == "keep.ogg"


def test_api_play_unknown_station_400(cfg):
    client, _, _ = _client(cfg, FakeMPD())
    assert client.post("/api/play", json={"station_id": "nope"}).status_code == 400


def test_api_play_orders_moves_tapped_to_front(cfg):
    mpd = FakeMPD(
        status={"state": "play", "volume": "10", "playlistlength": "4", "song": "0"},
        queue=[("file", f"{c}.ogg") for c in "abcd"],
    )
    client, _, _ = _client(cfg, mpd)
    resp = client.post("/api/play", json={"source": "orders", "index": 2})
    assert resp.get_json() == {"ok": True}
    assert ("move", 2, 0) in mpd.calls
    assert ("play", 0) in mpd.calls
    assert [s["file"] for s in mpd.queue][0] == "c.ogg"


def test_api_play_library_tap_becomes_first(cfg):
    mpd = FakeMPD(lsinfo=[("file", "a.ogg"), ("file", "b.ogg")], queue=[("file", "a.ogg")])
    client, _, _ = _client(cfg, mpd)
    resp = client.post("/api/play", json={"source": "library", "index": 1})
    assert resp.get_json() == {"ok": True}
    assert ("add", "b.ogg") in mpd.calls
    assert ("play", 0) in mpd.calls
    assert [s["file"] for s in mpd.queue][0] == "b.ogg"


# --- управление -----------------------------------------------------------

def test_api_control_toggle_pauses_when_playing(cfg):
    mpd = FakeMPD(status={"state": "play", "volume": "20", "playlistlength": "1", "song": "0"})
    client, _, _ = _client(cfg, mpd)
    assert client.post("/api/control", json={"action": "toggle"}).get_json() == {"ok": True}
    assert ("pause", True) in mpd.calls


def test_api_control_unknown_400(cfg):
    client, _, _ = _client(cfg, FakeMPD())
    assert client.post("/api/control", json={"action": "boom"}).status_code == 400


def test_api_control_stop_remembers_user_pause(cfg):
    from radio import autoplay

    client, _, _ = _client(cfg, FakeMPD())
    assert client.post("/api/control", json={"action": "stop"}).get_json() == {"ok": True}
    assert autoplay.is_user_paused(cfg) is True


def test_api_control_play_clears_user_pause(cfg):
    from radio import autoplay

    autoplay.set_user_paused(cfg, True)
    client, _, _ = _client(cfg, FakeMPD())
    assert client.post("/api/control", json={"action": "play"}).get_json() == {"ok": True}
    assert autoplay.is_user_paused(cfg) is False


def test_api_play_clears_user_pause(cfg):
    from radio import autoplay

    autoplay.set_user_paused(cfg, True)
    mpd = FakeMPD(
        queue=[("file", "a.ogg")],
        status={"state": "stop", "volume": "40", "playlistlength": "1", "song": "0"},
    )
    client, _, _ = _client(cfg, mpd)
    assert client.post("/api/play", json={"source": "orders", "index": 0}).get_json()["ok"] is True
    assert autoplay.is_user_paused(cfg) is False



def test_api_volume_sets_and_validates(cfg):
    mpd = FakeMPD()
    client, _, _ = _client(cfg, mpd)
    assert client.post("/api/volume", json={"volume": 15}).get_json() == {"ok": True, "volume": 15}
    assert ("setvol", 15) in mpd.calls
    assert client.post("/api/volume", json={"volume": 150}).status_code == 400


# --- заказ (смена волны) --------------------------------------------------

def test_api_order_sends_request(cfg):
    client, _, server = _client(cfg, FakeMPD())
    assert client.post("/api/order", json={"query": "Dire Straits"}).get_json() == {
        "ok": True,
        "queued": [],
    }
    assert server.requests == ["Dire Straits"]
    assert client.post("/api/order", json={"query": "   "}).status_code == 400


def test_api_order_sets_pending(cfg):
    from radio import wavestate

    client, _, _ = _client(cfg, FakeMPD())
    client.post("/api/order", json={"query": "Dire Straits"})
    assert wavestate.is_pending(cfg) is True


def test_api_order_queues_library_match(cfg):
    track = "Dire Straits - Brothers In Arms.ogg"
    mpd = FakeMPD(lsinfo=[("file", track)])
    client, _, server = _client(cfg, mpd)
    data = client.post("/api/order", json={"query": "brothers in arms"}).get_json()
    assert data == {"ok": True, "queued": [track]}
    assert ("add", track) in mpd.calls
    assert server.requests == ["brothers in arms"]


def test_api_order_replaces_wave(cfg):
    # старая волна: играющий (0) и следующий (1) остаются «дождаться волны»,
    # остальное уходит; затем подставляется локальное совпадение по запросу.
    track = "Dire Straits - Brothers In Arms.ogg"
    mpd = FakeMPD(
        status={"state": "play", "volume": "10", "playlistlength": "4", "song": "0"},
        song={"file": "playing.ogg"},
        lsinfo=[("file", track)],
        queue=[("file", "playing.ogg"), ("file", "next.ogg"), ("file", "old2.ogg"), ("file", "old3.ogg")],
    )
    client, _, server = _client(cfg, mpd)
    data = client.post("/api/order", json={"query": "brothers in arms"}).get_json()
    assert data == {"ok": True, "queued": [track]}
    files = [s["file"] for s in mpd.queue]
    assert files[0] == "playing.ogg"  # играющий не тронут
    assert "next.ogg" in files        # следующий остался (буфер «дождаться волны»)
    assert "old2.ogg" not in files
    assert "old3.ogg" not in files
    assert track in files
    assert server.requests == ["brothers in arms"]


def test_api_order_respects_match_limit(cfg):
    cfg.library.order_match_limit = 1
    mpd = FakeMPD(lsinfo=[("file", "a one.ogg"), ("file", "a two.ogg")])
    client, _, _ = _client(cfg, mpd)
    data = client.post("/api/order", json={"query": "a"}).get_json()
    assert data["ok"] is True
    assert len(data["queued"]) == 1


def test_api_order_survives_mpd_failure(cfg):
    client, _, server = _client(cfg, FakeMPD(fail=True))
    data = client.post("/api/order", json={"query": "anything"}).get_json()
    assert data == {"ok": True, "queued": []}
    assert server.requests == ["anything"]


# --- удаление из библиотеки ----------------------------------------------

def test_api_library_delete_removes_files(cfg):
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
    lib = Path(cfg.paths.library)
    (lib / "a.ogg").write_bytes(b"a")
    mpd = FakeMPD(song={"file": "a.ogg"}, lsinfo=[("file", "a.ogg")])
    client, _, _ = _client(cfg, mpd)
    assert client.post("/api/library/delete", json={"items": ["a.ogg"]}).get_json()["deleted"] == 1
    assert "stop" in mpd.calls


def test_api_library_delete_purges_live_queue(cfg):
    lib = Path(cfg.paths.library)
    (lib / "a.ogg").write_bytes(b"a")
    (lib / "b.ogg").write_bytes(b"b")
    mpd = FakeMPD(
        song={"file": "a.ogg"},
        lsinfo=[("file", "a.ogg"), ("file", "b.ogg")],
        queue=[("file", "a.ogg"), ("file", "b.ogg")],
    )
    client, _, _ = _client(cfg, mpd)
    resp = client.post("/api/library/delete", json={"items": ["a.ogg", "b.ogg"]})
    assert resp.get_json() == {"ok": True, "deleted": 2}
    assert "stop" in mpd.calls
    dels = [c for c in mpd.calls if isinstance(c, tuple) and c[0] == "delete"]
    # с конца, чтобы удаление не сдвигало позиции ещё не обработанных
    assert dels == [("delete", 1), ("delete", 0)]


# --- «вперёд/назад»: контекстные (станции по каталогу / локальные треки) ----

from radio import stations as stations_mod  # noqa: E402

RUSSKOE_URL = "https://rusradio.hostingradio.ru/rusradio96.aacp"


def test_control_next_switches_station(cfg):
    mpd = FakeMPD(
        status={"state": "play", "volume": "30", "song": "0"},
        song={"file": RADIO_URL},
        queue=[("file", RADIO_URL)],
    )
    client, _, _ = _client(cfg, mpd)
    assert client.post("/api/control", json={"action": "next"}).get_json()["ok"] is True
    # следующая станция после europe-plus в плоском каталоге
    assert ("add", RUSSKOE_URL) in mpd.calls
    assert ("play", 0) in mpd.calls


def test_control_prev_wraps_station_catalog(cfg):
    mpd = FakeMPD(
        status={"state": "play", "song": "0"},
        song={"file": RADIO_URL},
        queue=[("file", RADIO_URL)],
    )
    client, _, _ = _client(cfg, mpd)
    client.post("/api/control", json={"action": "prev"})
    assert ("add", stations_mod.STATIONS[-1].url) in mpd.calls


def test_control_next_local_purges_stream_and_moves(cfg):
    mpd = FakeMPD(
        status={"state": "play", "song": "0"},
        song={"file": "a.ogg"},
        queue=[("file", "a.ogg"), ("file", "b.ogg"), ("file", RADIO_URL)],
    )
    client, _, _ = _client(cfg, mpd)
    client.post("/api/control", json={"action": "next"})
    assert ("delete", 2) in mpd.calls  # поток убран из очереди
    assert ("play", 1) in mpd.calls  # играет следующий локальный
    assert ("delete", 0) in mpd.calls  # промотанный трек убран из списка
    assert [s["file"] for s in mpd.queue] == ["b.ogg"]
    assert "next" not in mpd.calls  # сырой MPD next больше не зовём


def test_control_next_local_noop_at_end(cfg):
    mpd = FakeMPD(
        status={"state": "play", "song": "0"},
        song={"file": "a.ogg"},
        queue=[("file", "a.ogg")],
    )
    client, _, _ = _client(cfg, mpd)
    assert client.post("/api/control", json={"action": "next"}).get_json()["ok"] is True
    assert not any(isinstance(c, tuple) and c[0] == "play" for c in mpd.calls)


def test_control_prev_local_moves_back(cfg):
    mpd = FakeMPD(
        status={"state": "play", "song": "2"},
        song={"file": "c.ogg"},
        queue=[("file", "a.ogg"), ("file", "b.ogg"), ("file", "c.ogg")],
    )
    client, _, _ = _client(cfg, mpd)
    client.post("/api/control", json={"action": "prev"})
    assert ("play", 1) in mpd.calls
    # «назад» ничего не удаляем: трек, с которого ушли, ещё предстоит проиграть
    assert not any(isinstance(c, tuple) and c[0] == "delete" for c in mpd.calls)


def test_now_local_nav_flags(cfg):
    mid = FakeMPD(
        status={"state": "play", "song": "1"},
        song={"file": "b.ogg"},
        queue=[("file", "a.ogg"), ("file", "b.ogg"), ("file", "c.ogg")],
    )
    data = _client(cfg, mid)[0].get("/api/now").get_json()
    assert data["has_next"] is True and data["has_prev"] is True


def test_now_local_flags_at_edges(cfg):
    first = FakeMPD(
        status={"state": "play", "song": "0"},
        song={"file": "a.ogg"},
        queue=[("file", "a.ogg"), ("file", "b.ogg")],
    )
    data = _client(cfg, first)[0].get("/api/now").get_json()
    assert data["has_prev"] is False and data["has_next"] is True

    last = FakeMPD(
        status={"state": "play", "song": "1"},
        song={"file": "b.ogg"},
        queue=[("file", "a.ogg"), ("file", "b.ogg")],
    )
    data = _client(cfg, last)[0].get("/api/now").get_json()
    assert data["has_next"] is False and data["has_prev"] is True


def test_now_radio_flags_wrap(cfg):
    mpd = FakeMPD(
        status={"state": "play", "song": "0"},
        song={"file": RADIO_URL},
        queue=[("file", RADIO_URL)],
    )
    data = _client(cfg, mpd)[0].get("/api/now").get_json()
    assert data["has_next"] is True and data["has_prev"] is True


def test_now_idle_flags_false(cfg):
    data = _client(cfg, FakeMPD())[0].get("/api/now").get_json()
    assert data["has_next"] is False and data["has_prev"] is False


# --- кнопки погоды/праздников (/api/announce) ----------------------------

def test_api_announce_weather(cfg, monkeypatch):
    calls: list[tuple] = []
    monkeypatch.setattr(webapp.announcements, "is_busy", lambda: False)
    monkeypatch.setattr(
        webapp.announcements,
        "announce_kind",
        lambda kind, _cfg, _mpd, *, blocking=True: (calls.append((kind, blocking)), True)[1],
    )
    client, _, _ = _client(cfg, FakeMPD())
    res = client.post("/api/announce", json={"kind": "weather"})
    assert res.status_code == 200 and res.get_json()["ok"] is True
    assert calls == [("weather", False)]


def test_api_announce_holidays(cfg, monkeypatch):
    calls: list[tuple] = []
    monkeypatch.setattr(webapp.announcements, "is_busy", lambda: False)
    monkeypatch.setattr(
        webapp.announcements,
        "announce_kind",
        lambda kind, _cfg, _mpd, *, blocking=True: (calls.append((kind, blocking)), True)[1],
    )
    client, _, _ = _client(cfg, FakeMPD())
    res = client.post("/api/announce", json={"kind": "holidays"})
    assert res.status_code == 200
    assert calls == [("holidays", False)]


def test_api_announce_rejects_unknown_kind(cfg):
    client, _, _ = _client(cfg, FakeMPD())
    res = client.post("/api/announce", json={"kind": "news"})
    assert res.status_code == 400


def test_api_announce_busy(cfg, monkeypatch):
    monkeypatch.setattr(webapp.announcements, "is_busy", lambda: True)
    client, _, _ = _client(cfg, FakeMPD())
    res = client.post("/api/announce", json={"kind": "holidays"})
    assert res.status_code == 409


def test_api_announce_skip_when_busy_race(cfg, monkeypatch):
    monkeypatch.setattr(webapp.announcements, "is_busy", lambda: False)
    monkeypatch.setattr(webapp.announcements, "announce_kind", lambda *a, **k: False)
    client, _, _ = _client(cfg, FakeMPD())
    res = client.post("/api/announce", json={"kind": "weather"})
    assert res.status_code == 409
