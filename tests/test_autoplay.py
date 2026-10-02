"""Офлайн-тесты autoplay.Autoplay (MPD и музыкальный сервер — фейки).

Модель: запрос шлём, только когда на сервере НЕ осталось незабранных ``.ogg``
(иначе сервер сотрёт последний файл при новой пачке) и пройдено не больше
``autoplay.server_refill_at`` пунктов волны; плюс нет висящего ``request.txt``.
"""

from __future__ import annotations

from radio.autoplay import Autoplay

EUROPA_URL = "http://ep128.hostingradio.ru:8030/ep128"

_DEFAULT_SONG = {"file": "track.ogg", "Title": "Song", "Artist": "Band"}


class FakeMPD:
    """Простая модель живой очереди MPD (файлы + позиция)."""

    def __init__(self, *, state="play", song=None, queue=(), position=0):
        self._state = state
        self._files = list(queue)
        self._position = position
        self._song = dict(_DEFAULT_SONG) if song is None else song
        self.calls: list = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def status(self):
        return {
            "state": self._state,
            "playlistlength": str(len(self._files)),
            "song": str(self._position),
        }

    def currentsong(self):
        if self._song is not None:
            return dict(self._song)
        if 0 <= self._position < len(self._files):
            f = self._files[self._position]
            return {"file": f, "Title": f.rsplit(".", 1)[0]}
        return {}

    def songs(self):
        return [{"file": f, "Pos": str(i)} for i, f in enumerate(self._files)]

    def command(self, name, *args):
        self.calls.append((name,) + tuple(args))
        return []

    def add(self, uri):
        self._files.append(uri)
        self.calls.append(("add", uri))

    def play(self, pos=None):
        if pos is not None:
            self._position = int(pos)
            self.calls.append(("play", int(pos)))
        else:
            self.calls.append("play")

    def move(self, a, b):
        self.calls.append(("move", a, b))

    def delete(self, pos):
        self.calls.append(("delete", pos))
        del self._files[int(pos)]

    def clear(self):
        self._files = []
        self.calls.append("clear")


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


def test_requests_seed_when_server_empty(cfg):
    server = FakeServer()
    _autoplay(cfg, FakeMPD(), server).tick()
    assert server.requests == ["Band Song"]


def test_does_not_request_while_last_file_unfetched(cfg):
    # Остался ровно один незабранный .ogg — его сперва должен забрать фетчер:
    # при новой пачке сервер сотрёт старый файл, и трек пропал бы бесследно.
    server = FakeServer(files=["last.ogg", "last.jpg"])
    _autoplay(cfg, FakeMPD(), server).tick()
    assert server.requests == []


def test_requests_after_last_file_taken(cfg):
    # Файлов на сервере не осталось — можно заказывать новую пачку.
    server = FakeServer(files=["last.jpg"])
    _autoplay(cfg, FakeMPD(), server).tick()
    assert server.requests == ["Band Song"]


def test_does_not_request_while_two_unfetched(cfg):
    server = FakeServer(files=["a.ogg", "b.ogg"])
    _autoplay(cfg, FakeMPD(), server).tick()
    assert server.requests == []


def test_does_not_request_when_request_txt_pending(cfg):
    server = FakeServer(request_exists=True)
    _autoplay(cfg, FakeMPD(), server).tick()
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
    _autoplay(cfg, FakeMPD(), FakeServer(), clock=lambda: 1_000_000.0).tick()
    # «рестарт» (новый экземпляр читает состояние), очередь пуста, ничего не играет
    server = FakeServer()
    mpd = FakeMPD(state="stop", song={}, queue=(), position=0)
    _autoplay(cfg, mpd, server, clock=lambda: 2_000_000.0).tick()
    assert server.requests == ["Band Song"]


def test_fallback_station_played_when_empty(cfg):
    server = FakeServer()
    mpd = FakeMPD(state="stop", song={}, queue=(), position=0)
    _autoplay(cfg, mpd, server).tick()
    assert ("add", EUROPA_URL) in mpd.calls
    assert ("play", 0) in mpd.calls
    assert server.requests == []  # сида ещё нет


def test_returns_to_local_when_tracks_arrive(cfg):
    server = FakeServer()
    empty = FakeMPD(state="stop", song={}, queue=(), position=0)
    _autoplay(cfg, empty, server).tick()  # включает fallback, состояние сохраняется

    # треки подъехали в список, но всё ещё играет fallback-станция
    mpd = FakeMPD(
        state="play",
        song={"file": EUROPA_URL},
        queue=[EUROPA_URL, "a.ogg"],
        position=0,
    )
    _autoplay(cfg, mpd, server).tick()
    # станция убрана из очереди, возвращаемся к первому локальному треку
    assert ("delete", 0) in mpd.calls
    assert ("play", 0) in mpd.calls


def test_fallback_disabled_does_nothing(cfg):
    cfg.autoplay.fallback_enabled = False
    mpd = FakeMPD(state="stop", song={}, queue=(), position=0)
    _autoplay(cfg, mpd, FakeServer()).tick()
    assert "play" not in mpd.calls


def test_pending_flag_set_on_request(cfg):
    from radio import wavestate

    _autoplay(cfg, FakeMPD(), FakeServer()).tick()
    assert wavestate.is_pending(cfg) is True


def test_does_not_request_while_wave_not_exhausted(cfg):
    """Волна ещё не пройдена (в манифесте есть пункты) — новую не заказываем."""
    from radio import wavestate

    wavestate.set_wave(cfg, "sig", ["A", "B", "C"])
    server = FakeServer()
    _autoplay(cfg, FakeMPD(), server).tick()
    assert server.requests == []


def test_requests_when_wave_exhausted(cfg):
    """Все пункты волны пройдены и сервер пуст — заказываем новую."""
    from radio import wavestate

    wavestate.set_wave(cfg, "sig", ["A", "B", "C"])
    wavestate.advance(cfg, 3)
    server = FakeServer()
    _autoplay(cfg, FakeMPD(), server).tick()
    assert server.requests == ["Band Song"]


# --- автовозобновление (очередь не пуста, а плеер стоит) ------------------

def test_resumes_when_stopped_with_local_tracks(cfg):
    from radio import autoplay

    autoplay.set_user_paused(cfg, False)
    server = FakeServer()
    mpd = FakeMPD(state="stop", song={}, queue=["a.ogg"], position=0)
    _autoplay(cfg, mpd, server).tick()
    assert ("play", 0) in mpd.calls


def test_does_not_resume_after_user_stop(cfg):
    from radio import autoplay

    autoplay.set_user_paused(cfg, True)
    mpd = FakeMPD(state="stop", song={}, queue=["a.ogg"], position=0)
    _autoplay(cfg, mpd, FakeServer()).tick()
    assert ("play", 0) not in mpd.calls


def test_no_resume_when_queue_empty(cfg):
    from radio import autoplay

    cfg.autoplay.fallback_enabled = False  # изолируем: проверяем именно резюм
    autoplay.set_user_paused(cfg, False)
    mpd = FakeMPD(state="stop", song={}, queue=(), position=0)
    _autoplay(cfg, mpd, FakeServer()).tick()
    assert ("play", 0) not in mpd.calls


def test_no_resume_while_playing(cfg):
    from radio import autoplay

    autoplay.set_user_paused(cfg, False)
    mpd = FakeMPD(state="play", queue=["a.ogg"], position=0)
    _autoplay(cfg, mpd, FakeServer()).tick()
    assert ("play", 0) not in mpd.calls
