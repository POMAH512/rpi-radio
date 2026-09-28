"""Офлайн-тесты music_fetcher.MusicFetcher (SFTP внутри MusicServer замокан)."""

from __future__ import annotations

import os
import types
from pathlib import Path

import pytest

from radio import server_client
from radio.mpd import MPDError
from radio.music_fetcher import MusicFetcher


class FakeSSHException(Exception):
    pass


class FakeChannel:
    def settimeout(self, value) -> None:
        self.timeout = value


class FakeSFTPFile:
    def __init__(self, data: bytes = b"") -> None:
        self._data = data
        self.written = b""
        self._on_close = None

    def write(self, data: bytes) -> None:
        self.written += data

    def read(self) -> bytes:
        return self._data

    def close(self) -> None:
        if self._on_close is not None:
            self._on_close()


class FakeSFTP:
    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.removed: list[str] = []
        self.closed = False

    def listdir(self, path: str) -> list[str]:
        return list(self.files)

    def open(self, path: str, mode: str) -> FakeSFTPFile:
        name = path.rsplit("/", 1)[-1]
        if "r" in mode:
            if name not in self.files:
                raise IOError(f"no such file: {path}")
            return FakeSFTPFile(self.files[name])
        fh = FakeSFTPFile()
        fh._on_close = lambda n=name, f=fh: self.files.__setitem__(n, f.written)
        return fh

    def get(self, remote: str, local: str) -> None:
        name = remote.rsplit("/", 1)[-1]
        with open(local, "wb") as out:
            out.write(self.files.get(name, b""))

    def remove(self, path: str) -> None:
        name = path.rsplit("/", 1)[-1]
        self.removed.append(name)
        self.files.pop(name, None)

    def close(self) -> None:
        self.closed = True

    def get_channel(self) -> FakeChannel:
        return FakeChannel()


class FakeSSH:
    def __init__(self) -> None:
        self.sftp = FakeSFTP()
        self.closed = False

    def set_missing_host_key_policy(self, policy) -> None:
        pass

    def connect(self, **kwargs) -> None:
        pass

    def open_sftp(self) -> FakeSFTP:
        return self.sftp

    def close(self) -> None:
        self.closed = True


class FakeMPD:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def update(self, path: str = "") -> int:
        self.calls.append(("update", path))
        return 1

    def wait_update(self, timeout: float = 15.0) -> bool:
        self.calls.append(("wait_update",))
        return True

    def playlist_clear(self, name: str) -> None:
        self.calls.append(("clear", name))

    def playlist_add(self, name: str, uri: str) -> None:
        self.calls.append(("add", name, uri))

    def currentsong(self) -> dict:
        return {}

    def command(self, name: str, *args) -> list:
        self.calls.append((name,) + args)
        return []

    def add(self, uri: str) -> None:
        self.calls.append(("queue_add", uri))


class PlayingMPD(FakeMPD):
    """MPD, у которого сейчас играет локальный трек (или поток)."""

    def __init__(self, current: str = "playing.ogg", queue=()) -> None:
        super().__init__()
        self._current = current
        self._queue = list(queue)

    def currentsong(self) -> dict:
        return {"file": self._current}

    def command(self, name: str, *args) -> list:
        self.calls.append((name,) + args)
        if name == "playlistinfo":
            return [("file", f) for f in self._queue]
        return []


class MissingPlaylistMPD(FakeMPD):
    """MPD, у которого плейлиста заказов ещё нет (первый запуск)."""

    def playlist_clear(self, name: str) -> None:
        self.calls.append(("clear", name))
        raise MPDError("ACK [50@0] {playlistclear} No such playlist")


@pytest.fixture
def fake_ssh(monkeypatch) -> FakeSSH:
    ssh = FakeSSH()
    monkeypatch.setattr(
        server_client,
        "paramiko",
        types.SimpleNamespace(
            SSHClient=lambda: ssh,
            AutoAddPolicy=lambda: "auto-add-policy",
            SSHException=FakeSSHException,
        ),
    )
    return ssh


def test_tick_with_no_media_exits_without_side_effects(cfg, fake_ssh):
    cfg.music_server.remote_dir = "/remote"
    fake_ssh.sftp.files = {"readme.txt": b"x"}
    mpd = FakeMPD()
    MusicFetcher(cfg, mpd).tick()

    # наш фетчер НЕ пишет request.txt и не трогает MPD, если забирать нечего
    assert "request.txt" not in fake_ssh.sftp.files
    assert fake_ssh.sftp.removed == []
    assert mpd.calls == []
    assert list(Path(cfg.paths.library).iterdir()) == []


def test_tick_collects_ogg_and_paired_jpg(cfg, fake_ssh):
    cfg.music_server.remote_dir = "/remote"
    fake_ssh.sftp.files = {
        "track1.ogg": b"OGGDATA",
        "track1.jpg": b"JPGDATA",
        "orphan.jpg": b"JPGDATA2",  # без парного .ogg — не забираем
        "notes.txt": b"x",
    }
    mpd = FakeMPD()
    MusicFetcher(cfg, mpd).tick()

    lib = Path(cfg.paths.library)
    assert (lib / "track1.ogg").read_bytes() == b"OGGDATA"
    assert (lib / "track1.jpg").read_bytes() == b"JPGDATA"
    assert not (lib / "orphan.jpg").exists()
    assert not (lib / "notes.txt").exists()

    # забираем и удаляем на сервере только выбранное
    assert sorted(fake_ssh.sftp.removed) == ["track1.jpg", "track1.ogg"]
    assert "orphan.jpg" in fake_ssh.sftp.files
    assert "notes.txt" in fake_ssh.sftp.files

    orders = cfg.mpd.orders_playlist
    assert ("update", "") in mpd.calls
    assert ("add", orders, "track1.ogg") in mpd.calls
    assert ("add", orders, "track1.jpg") not in mpd.calls
    # очередь НЕ пересобирается из библиотеки (архив — отдельно)
    assert ("clear", orders) not in mpd.calls
    # request.txt наш фетчер не создаёт
    assert "request.txt" not in fake_ssh.sftp.files


def test_tick_appends_only_fetched_to_queue(cfg, fake_ssh):
    cfg.music_server.remote_dir = "/remote"
    lib = Path(cfg.paths.library)
    (lib / "already.ogg").write_bytes(b"old")
    fake_ssh.sftp.files = {"fresh.ogg": b"new"}

    mpd = FakeMPD()
    MusicFetcher(cfg, mpd).tick()

    orders = cfg.mpd.orders_playlist
    added = [c for c in mpd.calls if c[0] == "add" and c[1] == orders]
    # в очередь «Заказы» попадает ТОЛЬКО свежий трек; архив не воскрешаем
    assert added == [("add", orders, "fresh.ogg")]


def test_tick_tolerates_missing_playlist(cfg, fake_ssh):
    """Первый запуск: плейлиста ещё нет — просто создаём его добавлением."""
    cfg.music_server.remote_dir = "/remote"
    fake_ssh.sftp.files = {"fresh.ogg": b"new"}

    mpd = MissingPlaylistMPD()
    MusicFetcher(cfg, mpd).tick()

    orders = cfg.mpd.orders_playlist
    assert ("add", orders, "fresh.ogg") in mpd.calls


def _make_track(path: Path, mtime: float) -> None:
    path.write_bytes(b"x")
    os.utime(path, (mtime, mtime))


def test_cap_removes_oldest_ogg_and_its_cover(cfg):
    cfg.library.cap = 2
    cfg.library.keep_favorites = False
    lib = Path(cfg.paths.library)
    _make_track(lib / "old.ogg", 1000)
    _make_track(lib / "old.jpg", 1000)
    _make_track(lib / "mid.ogg", 2000)
    _make_track(lib / "new.ogg", 3000)

    MusicFetcher(cfg, FakeMPD()).enforce_cap()

    assert not (lib / "old.ogg").exists()
    assert not (lib / "old.jpg").exists()  # парная обложка тоже удалена
    assert (lib / "mid.ogg").exists()
    assert (lib / "new.ogg").exists()


def test_append_new_tracks_to_live_queue(cfg, fake_ssh):
    cfg.music_server.remote_dir = "/remote"
    fake_ssh.sftp.files = {"fresh.ogg": b"new"}
    mpd = PlayingMPD(current="playing.ogg", queue=["playing.ogg"])
    MusicFetcher(cfg, mpd).tick()
    assert ("queue_add", "fresh.ogg") in mpd.calls


def test_no_queue_append_for_radio(cfg, fake_ssh):
    cfg.music_server.remote_dir = "/remote"
    fake_ssh.sftp.files = {"fresh.ogg": b"new"}
    mpd = PlayingMPD(current="http://stream.example/x", queue=[])
    MusicFetcher(cfg, mpd).tick()
    assert not any(c[0] == "queue_add" for c in mpd.calls)


def test_cap_keeps_favorites(cfg):
    cfg.library.cap = 2
    cfg.library.keep_favorites = True
    lib = Path(cfg.paths.library)
    _make_track(lib / "old.ogg", 1000)
    _make_track(lib / "mid.ogg", 2000)
    _make_track(lib / "new.ogg", 3000)

    # old.ogg числится в плейлисте -> избранное, удалять нельзя
    (Path(cfg.paths.playlists) / "Избранное.m3u").write_text(
        "old.ogg\n", encoding="utf-8"
    )

    MusicFetcher(cfg, FakeMPD()).enforce_cap()

    assert (lib / "old.ogg").exists()
    assert not (lib / "mid.ogg").exists()
    assert (lib / "new.ogg").exists()


# --- дедуп: known.txt на сервере -----------------------------------------

def test_tick_pushes_known_list(cfg, fake_ssh):
    """В known.txt уходят базовые имена треков библиотеки (без расширения)."""
    cfg.music_server.remote_dir = "/remote"
    lib = Path(cfg.paths.library)
    (lib / "b.ogg").write_bytes(b"b")
    (lib / "a.ogg").write_bytes(b"a")
    fake_ssh.sftp.files = {"readme.txt": b"x"}  # медиа нет, но known всё равно выкладываем

    MusicFetcher(cfg, FakeMPD()).tick()

    assert fake_ssh.sftp.files["known.txt"] == b"a\nb"


def test_known_not_rewritten_when_unchanged(cfg, fake_ssh):
    cfg.music_server.remote_dir = "/remote"
    Path(cfg.paths.library, "a.ogg").write_bytes(b"a")
    fake_ssh.sftp.files = {}
    fetcher = MusicFetcher(cfg, FakeMPD())

    fetcher.tick()
    assert fake_ssh.sftp.files["known.txt"] == b"a"

    fake_ssh.sftp.files["known.txt"] = b"sentinel"
    fetcher.tick()  # список не менялся — повторно не пишем
    assert fake_ssh.sftp.files["known.txt"] == b"sentinel"


def test_known_push_can_be_disabled(cfg, fake_ssh):
    cfg.music_server.remote_dir = "/remote"
    cfg.music_server.push_known = False
    Path(cfg.paths.library, "a.ogg").write_bytes(b"a")
    fake_ssh.sftp.files = {}

    MusicFetcher(cfg, FakeMPD()).tick()

    assert "known.txt" not in fake_ssh.sftp.files
