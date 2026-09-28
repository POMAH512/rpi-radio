"""Тесты playqueue.QueueKeeper: проигранное убирается из очереди заказов."""

from __future__ import annotations

from radio.playqueue import QueueKeeper


class FakeQueueMPD:
    """MPD-фейк: очередь плейлиста + последовательность «играющих» песен."""

    def __init__(self, songs, playlist):
        self._songs = list(songs)
        self._playlist = list(playlist)
        self.calls: list = []

    def connect(self):
        return self

    def close(self):
        self.calls.append("close")

    def currentsong(self):
        return dict(self._songs[0]) if self._songs else {}

    def idle(self, *subs):
        if len(self._songs) > 1:
            self._songs.pop(0)
        return {"player"}

    def command(self, name, *args):
        self.calls.append((name,) + tuple(args))
        if name == "listplaylist":
            return [("file", f) for f in self._playlist]
        return []

    def playlist_delete(self, name, pos):
        self.calls.append(("playlistdelete", name, pos))
        self._playlist.pop(pos)


def test_remove_from_orders_by_position(cfg):
    mpd = FakeQueueMPD(songs=[], playlist=["a.ogg", "b.ogg", "c.ogg"])
    keeper = QueueKeeper(cfg, mpd_factory=lambda _c: mpd)

    assert keeper.remove_from_orders(mpd, "b.ogg") is True
    assert ("playlistdelete", cfg.mpd.orders_playlist, 1) in mpd.calls
    assert mpd._playlist == ["a.ogg", "c.ogg"]


def test_remove_from_orders_ignores_radio(cfg):
    mpd = FakeQueueMPD(songs=[], playlist=["a.ogg"])
    keeper = QueueKeeper(cfg, mpd_factory=lambda _c: mpd)
    assert keeper.remove_from_orders(mpd, "http://stream.example/x") is False
    assert not any(c[0] == "playlistdelete" for c in mpd.calls)


def test_remove_from_orders_absent_returns_false(cfg):
    mpd = FakeQueueMPD(songs=[], playlist=["a.ogg"])
    keeper = QueueKeeper(cfg, mpd_factory=lambda _c: mpd)
    assert keeper.remove_from_orders(mpd, "nope.ogg") is False


def test_run_forever_prunes_finished_track(cfg):
    mpd = FakeQueueMPD(
        songs=[{"file": "a.ogg"}, {"file": "b.ogg"}],
        playlist=["a.ogg", "b.ogg"],
    )
    keeper = QueueKeeper(cfg, mpd_factory=lambda _c: mpd)

    state = {"n": 0}
    original = mpd.idle

    def idle(*subs):
        state["n"] += 1
        if state["n"] >= 3:
            keeper.stop()
        return original(*subs)

    mpd.idle = idle
    keeper.run_forever()

    # a.ogg закончил играть -> убран из очереди заказов
    assert ("playlistdelete", cfg.mpd.orders_playlist, 0) in mpd.calls
    assert mpd._playlist == ["b.ogg"]
