"""Тесты отдельного браузерного канала (radio.browser): state, fetcher, webapp."""

from __future__ import annotations

import dataclasses
from pathlib import Path

from radio.browser import state
from radio.browser.config import BrowserConfig
from radio.browser.fetcher import BrowserFetcher
from radio.browser.webapp import create_app


class FakeServer:
    """Fake SFTP-канала: манифест + файлы + приём request.txt."""

    def __init__(self, files=None, manifest=""):
        self.files = dict(files or {})
        self.manifest = manifest
        self.requests: list[str] = []
        self.deleted: list[str] = []
        self.texts: dict[str, str] = {}
        self._put: set[str] = set()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def list_files(self):
        return list(self.files)

    def read_text(self, name):
        if name == "playlist.txt":
            return self.manifest
        return self.texts.get(name)

    def exists(self, name):
        return name in self.files or name in self._put or name in self.texts

    def put_request(self, text):
        if not text.strip():
            raise ValueError("empty")
        self.requests.append(text)
        self._put.add("request.txt")

    def put_text(self, name, text):
        self.texts[name] = text
        self._put.add(name)

    def download(self, name, dest_dir):
        Path(dest_dir).mkdir(parents=True, exist_ok=True)
        local = Path(dest_dir) / name
        local.write_bytes(self.files.get(name, b"x"))
        return str(local)

    def delete(self, name):
        self.deleted.append(name)
        self.files.pop(name, None)


def _bcfg(remote_dir="/tmp/chan") -> BrowserConfig:
    return BrowserConfig(remote_dir=remote_dir)


def _scfg(cfg, remote_dir="/tmp/chan"):
    return dataclasses.replace(cfg.music_server, remote_dir=remote_dir)


# --- state ----------------------------------------------------------------

def test_state_queue_ops(cfg):
    assert state.add_local(cfg, "a.ogg") is True
    assert state.add_local(cfg, "a.ogg") is False
    assert state.add_local(cfg, "b.ogg") is True
    assert state.get_queue(cfg) == ["a.ogg", "b.ogg"]
    assert state.move_to_front(cfg, "b.ogg") is True
    assert state.get_queue(cfg) == ["b.ogg", "a.ogg"]
    assert state.remove_items(cfg, ["b.ogg"]) == 1
    assert state.get_queue(cfg) == ["a.ogg"]
    assert state.add_local(cfg, "note.txt") is False


def test_state_wave_and_pending(cfg):
    assert state.set_wave(cfg, "s1", ["A", "B"]) is True
    assert state.set_wave(cfg, "s1", ["A", "B"]) is False  # тот же манифест
    assert state.wave(cfg)[2] == 0
    state.advance(cfg, 1)
    assert state.wave(cfg)[2] == 1
    assert state.remaining(cfg) == ["B"]
    state.set_pending(cfg, True, ttl=100)
    assert state.is_pending(cfg) is True
    state.set_pending(cfg, False)
    assert state.is_pending(cfg) is False


# --- fetcher --------------------------------------------------------------

def test_fetcher_downloads_manifest_into_queue(cfg):
    server = FakeServer(files={"A.ogg": b"data"}, manifest="A\nB\n")
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)
    f.tick()
    assert state.get_queue(cfg) == ["A.ogg"]
    assert "A.ogg" in server.deleted          # забрали и удалили на сервере
    assert (Path(cfg.paths.library) / "A.ogg").exists()


def test_fetcher_substitutes_from_shared_library(cfg):
    (Path(cfg.paths.library) / "A.ogg").write_bytes(b"x")
    server = FakeServer(files={}, manifest="A\n")
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)
    f.tick()
    assert "A.ogg" in state.get_queue(cfg)
    assert server.deleted == []               # качать нечего — подставили из Библиотеки


def test_fetcher_takes_leftover_files_when_manifest_unmatched(cfg):
    """Сервер пишет в манифест транслит, а файлы качает кириллицей — сопоставить
    нельзя, но файлы той же волны надо забрать (иначе очередь пустеет)."""
    server = FakeServer(
        files={"Полина Гагарина - Кукушка.ogg": b"x", "Би-2 – Молитва.ogg": b"y"},
        manifest="Polina Gagarina - The Cuckoo\nB-2 — Molitva\n",
    )
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)
    f.tick()
    q = state.get_queue(cfg)
    assert len(q) == 2
    assert "Полина Гагарина - Кукушка.ogg" in q
    assert set(server.deleted) == {"Полина Гагарина - Кукушка.ogg", "Би-2 – Молитва.ogg"}


def test_fetcher_skips_unreachable_titles_when_nothing_to_fetch(cfg):
    """Нет файлов и волна не едет — пункты манифеста пропускаем, не ждём 120с."""
    server = FakeServer(files={}, manifest="X\nY\nZ\n")
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)
    f.tick()
    _sig, titles, cursor, _stall = state.wave(cfg)
    assert cursor == 3  # все недостижимые пункты пропущены


def test_fetcher_autoplay_requests_when_empty(cfg):
    state.set_queue(cfg, ["seed.ogg"])
    state.set_wave(cfg, "s", ["seed"])        # волна исчерпана
    server = FakeServer(files={}, manifest="seed\n")
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)
    f._maybe_request()
    assert server.requests == ["seed"]


# --- webapp ---------------------------------------------------------------

def _client(cfg, server):
    app = create_app(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)
    app.testing = True
    return app.test_client()


def test_index_has_audio_and_cache_bust(cfg):
    client = _client(cfg, FakeServer())
    html = client.get("/").get_data(as_text=True)
    assert 'id="audio"' in html
    assert "browser.js?v=" in html
    assert 'id="btn-weather"' not in html   # погода/праздники — только Pi


def test_radio_payload_has_url(cfg):
    data = _client(cfg, FakeServer()).get("/api/browser/radio").get_json()
    station = data["genres"][0]["stations"][0]
    assert "url" in station and station["url"]


def test_queue_shows_local_and_wave_tail_and_fallback(cfg):
    state.set_wave(cfg, "sig", ["A", "B", "C"])
    state.set_queue(cfg, ["A.ogg"])
    client = _client(cfg, FakeServer())
    data = client.get("/api/browser/queue").get_json()
    ids = [it["id"] for it in data["items"]]
    wave_titles = [it["title"] for it in data["items"] if it.get("state") == "wave"]
    assert "A.ogg" in ids
    assert "B" in wave_titles and "C" in wave_titles and "A" not in wave_titles
    # волновые пункты пассивны — не свайпаются (removable=false)
    for it in data["items"]:
        if it.get("state") == "wave":
            assert it.get("removable") is False
            assert it.get("source") in ("disk", "server")
    # очередь непуста → заглушка не нужна
    assert data["fallback"] is None


def test_queue_wave_tail_source_disk_when_in_library(cfg):
    """Пункт волны, совпавший с Библиотекой, помечается «с диска»."""
    (Path(cfg.paths.library) / "B.ogg").write_bytes(b"x")
    state.set_wave(cfg, "sig", ["B", "C"])
    client = _client(cfg, FakeServer())
    data = client.get("/api/browser/queue").get_json()
    sources = {it["title"]: it["source"] for it in data["items"] if it.get("state") == "wave"}
    assert sources == {"B": "disk", "C": "server"}


def test_queue_fallback_when_empty(cfg):
    client = _client(cfg, FakeServer())
    data = client.get("/api/browser/queue").get_json()
    assert data["items"] == []
    assert data["fallback"] and data["fallback"]["url"]


def test_play_orders_moves_to_front(cfg):
    state.set_queue(cfg, ["a.ogg", "b.ogg", "c.ogg"])
    client = _client(cfg, FakeServer())
    data = client.post("/api/browser/play", json={"source": "orders", "index": 1}).get_json()
    assert data["ok"] and data["item"]["id"] == "b.ogg"
    assert state.get_queue(cfg)[0] == "b.ogg"


def test_play_library_moves_to_front(cfg):
    (Path(cfg.paths.library) / "x.ogg").write_bytes(b"x")
    client = _client(cfg, FakeServer())
    data = client.post("/api/browser/play", json={"source": "library", "index": 0}).get_json()
    assert data["item"]["id"] == "x.ogg"
    assert state.get_queue(cfg)[0] == "x.ogg"


def test_advance_consumes_and_returns_next(cfg):
    state.set_queue(cfg, ["a.ogg", "b.ogg"])
    client = _client(cfg, FakeServer())
    data = client.post("/api/browser/advance", json={"id": "a.ogg"}).get_json()
    assert data["item"]["id"] == "b.ogg"
    assert state.get_queue(cfg) == ["b.ogg"]


def test_remove_from_queue(cfg):
    state.set_queue(cfg, ["a.ogg", "b.ogg"])
    client = _client(cfg, FakeServer())
    data = client.post("/api/browser/remove", json={"items": ["a.ogg"]}).get_json()
    assert data["ok"] and state.get_queue(cfg) == ["b.ogg"]


def test_order_writes_request(cfg):
    server = FakeServer()
    client = _client(cfg, server)
    data = client.post("/api/browser/order", json={"query": "jazz"}).get_json()
    assert data["ok"] and server.requests == ["jazz"]
    assert state.is_pending(cfg) is True


def test_order_busy_when_request_pending(cfg):
    server = FakeServer()
    server._put.add("request.txt")   # сервер занят
    client = _client(cfg, server)
    data = client.post("/api/browser/order", json={"query": "jazz"}).get_json()
    assert data["ok"] and data.get("busy") is True
    assert server.requests == []


def test_stream_and_library_delete(cfg):
    f = Path(cfg.paths.library) / "track.ogg"
    f.write_bytes(b"OGG")
    client = _client(cfg, FakeServer())
    assert client.get("/api/browser/stream/track.ogg").data == b"OGG"
    assert client.get("/api/browser/stream/../secret.txt").status_code == 404
    assert client.post("/api/browser/library/delete", json={"items": ["track.ogg"]}).status_code == 200
    assert not f.exists()


def test_browser_cover_route(cfg):
    (Path(cfg.paths.library) / "track.ogg").write_bytes(b"OGG")
    (Path(cfg.paths.library) / "track.jpg").write_bytes(b"JPG")
    client = _client(cfg, FakeServer())
    assert client.get("/api/browser/cover/track.ogg").data == b"JPG"
    assert client.get("/api/browser/cover/none.ogg").status_code == 404
    assert client.get("/api/browser/cover/../secret.jpg").status_code == 404


def test_library_items_report_cover_flag(cfg):
    (Path(cfg.paths.library) / "a.ogg").write_bytes(b"x")
    (Path(cfg.paths.library) / "a.jpg").write_bytes(b"x")
    (Path(cfg.paths.library) / "b.ogg").write_bytes(b"x")
    client = _client(cfg, FakeServer())
    items = client.get("/api/browser/library").get_json()["items"]
    assert {it["id"]: it["cover"] for it in items} == {"a.ogg": True, "b.ogg": False}
