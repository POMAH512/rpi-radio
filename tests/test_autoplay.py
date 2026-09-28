"""Офлайн-тесты autoplay.Autoplay (MPD и музыкальный сервер — фейки)."""

from __future__ import annotations

from radio.autoplay import Autoplay


class FakeMPD:
    def __init__(self, *, state="play", song=None, playlistlength=10, position=9, local_files=()):
        self._status = {
            "state": state,
            "playlistlength": str(playlistlength),
            "song": str(position),
        }
        self._song = song if song is not None else {"file": "track.ogg", "Title": "Song", "Artist": "Band"}
        self._local = list(local_files)
        self.calls: list = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def status(self):
        return dict(self._status)

    def currentsong(self):
        return dict(self._song)

    def command(self, name, *args):
        self.calls.append((name,) + tuple(args))
        if name == "listplaylistinfo":
            if not self._local:
                from radio.mpd import MPDError

                raise MPDError("ACK [50@0] No such playlist")
            return [("file", n) for n in self._local]
        return []

    def clear(self):
        self.calls.append("clear")

    def playlist_load(self, name):
        self.calls.append(("load", name))

    def play(self):
        self.calls.append("play")

    def add(self, uri):
        self.calls.append(("add", uri))


class FakeServer:
    def __init__(self, files=(), request_exists=False):
        self.files = list(files)
        self.request_exists = request_exists
        self.requests: list[str] = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def list_files(self):
        return list(self.files)

    def exists(self, name):
        return self.request_exists

    def put_request(self, text):
        self.requests.append(text)


def _autoplay(cfg, mpd, server, clock=None):
    kwargs = {
        "mpd_factory": lambda _cfg: mpd,
        "server_factory": lambda _cfg: server,
    }
    if clock is not None:
        kwargs["clock"] = clock
    return Autoplay(cfg, **kwargs)


def test_requests_seed_when_queue_low_and_server_empty(cfg):
    server = FakeServer()
    _autoplay(cfg, FakeMPD(), server).tick()
    assert server.requests == ["Band Song"]


def test_does_not_request_while_server_has_unfetched(cfg):
    server = FakeServer(files=["a.ogg", "a.jpg"])
    _autoplay(cfg, FakeMPD(), server).tick()
    assert server.requests == []


def test_does_not_request_when_request_txt_pending(cfg):
    server = FakeServer(request_exists=True)
    _autoplay(cfg, FakeMPD(), server).tick()
    assert server.requests == []


def test_does_not_request_when_queue_is_long(cfg):
    server = FakeServer()
    mpd = FakeMPD(playlistlength=10, position=0)  # осталось 9
    _autoplay(cfg, mpd, server).tick()
    assert server.requests == []


def test_does_not_request_for_radio_stream(cfg):
    server = FakeServer()
    mpd = FakeMPD(song={"file": "http://ep128.hostingradio.ru:8030/ep128"})
    _autoplay(cfg, mpd, server).tick()
    assert server.requests == []


def test_does_not_request_when_stopped(cfg):
    server = FakeServer()
    _autoplay(cfg, FakeMPD(state="stop"), server).tick()
    assert server.requests == []


def test_seed_uses_filename_without_metadata(cfg):
    server = FakeServer()
    mpd = FakeMPD(song={"file": "My Track.ogg"})
    _autoplay(cfg, mpd, server).tick()
    assert server.requests == ["My Track"]


def test_cooldown_blocks_second_request(cfg):
    now = [1000.0]
    server = FakeServer()
    autoplay = _autoplay(cfg, FakeMPD(), server, clock=lambda: now[0])
    autoplay.tick()
    autoplay.tick()  # сразу же — должен быть заблокирован cooldown/pending
    assert server.requests == ["Band Song"]


def test_same_seed_not_repeated_after_pending(cfg):
    now = [1000.0]
    server = FakeServer()
    autoplay = _autoplay(cfg, FakeMPD(), server, clock=lambda: now[0])
    autoplay.tick()
    # прошли pending(300) и cooldown(180), но меньше seed_cooldown(1800)
    now[0] = 1301.0
    autoplay.tick()
    assert server.requests == ["Band Song"]


def test_disabled_autoplay_does_nothing(cfg):
    cfg.autoplay.enabled = False
    server = FakeServer()
    _autoplay(cfg, FakeMPD(), server).tick()
    assert server.requests == []


def test_seed_remembered_when_nothing_plays(cfg):
    # первый прогон: играл локальный трек — сид запоминается в файле состояния
    _autoplay(cfg, FakeMPD(playlistlength=1, position=0), FakeServer(), clock=lambda: 1_000_000.0).tick()
    # "рестарт" (новый экземпляр читает состояние), очередь пуста, ничего не играет
    server = FakeServer()
    mpd = FakeMPD(state="stop", song={}, playlistlength=0, position=-1)
    _autoplay(cfg, mpd, server, clock=lambda: 2_000_000.0).tick()
    assert server.requests == ["Band Song"]


def test_fallback_station_played_when_empty(cfg):
    server = FakeServer()
    mpd = FakeMPD(state="stop", song={}, playlistlength=0, position=-1)
    _autoplay(cfg, mpd, server).tick()
    assert ("add", "https://hitfm.hostingradio.ru/hitfm96.aacp") in mpd.calls
    assert "play" in mpd.calls
    assert server.requests == []  # сида ещё нет


def test_returns_to_local_when_tracks_arrive(cfg):
    server = FakeServer()
    empty = FakeMPD(state="stop", song={}, playlistlength=0, position=-1)
    _autoplay(cfg, empty, server).tick()  # включает fallback, состояние сохраняется

    # треки подъехали, но всё ещё играет fallback-станция
    mpd = FakeMPD(
        state="play",
        song={"file": "https://hitfm.hostingradio.ru/hitfm96.aacp"},
        playlistlength=1,
        position=0,
        local_files=["a.ogg"],
    )
    _autoplay(cfg, mpd, server).tick()
    assert ("load", cfg.mpd.orders_playlist) in mpd.calls
    assert "clear" in mpd.calls
    assert "play" in mpd.calls


def test_fallback_disabled_does_nothing(cfg):
    cfg.autoplay.fallback_enabled = False
    mpd = FakeMPD(state="stop", song={}, playlistlength=0, position=-1)
    _autoplay(cfg, mpd, FakeServer()).tick()
    assert "play" not in mpd.calls
