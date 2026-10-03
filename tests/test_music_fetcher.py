"""Офлайн-тесты music_fetcher.MusicFetcher (SFTP внутри MusicServer замокан).

Модель: «Мой плейлист» — живая очередь MPD. Фетчер держит в ней
``autoplay.list_target`` треков, забирая незабранные ``.ogg`` с сервера, а
известные (по манифесту ``playlist.txt``) подставляет из Библиотеки.
"""

from __future__ import annotations

import os
import threading
import types
from pathlib import Path

import pytest

from radio import server_client, wavestate
from radio.music_fetcher import MusicFetcher
from radio.server_client import MusicServer


class FakeSSHException(Exception):
    pass


class FakeChannel:
    def settimeout(self, value) -> None:
        self.timeout = value

    def invoke_subsystem(self, name: str) -> None:
        self.subsystem = name


class FakeTransport:
    def __init__(self, channel: FakeChannel) -> None:
        self.channel = channel
        self.keepalive = None

    def set_keepalive(self, value) -> None:
        self.keepalive = value

    def open_session(self, timeout=None) -> FakeChannel:
        self.session_timeout = timeout
        return self.channel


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
        self.channel = FakeChannel()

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

    def stat(self, path: str) -> object:
        name = path.rsplit("/", 1)[-1]
        if name not in self.files:
            raise IOError(f"no such file: {path}")
        return object()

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
        self.transport = FakeTransport(self.sftp.channel)
        self.closed = False

    def set_missing_host_key_policy(self, policy) -> None:
        pass

    def connect(self, **kwargs) -> None:
        pass

    def get_transport(self) -> FakeTransport:
        return self.transport

    def open_sftp(self) -> FakeSFTP:
        return self.sftp

    def close(self) -> None:
        self.closed = True


class FakeMPD:
    """Минимальная модель живой очереди MPD."""

    def __init__(self, queue=(), current: str = "") -> None:
        self.calls: list[tuple] = []
        self._queue = list(queue)
        self._current = current

    def update(self, path: str = "") -> int:
        self.calls.append(("update", path))
        return 1

    def wait_update(self, timeout: float = 15.0) -> bool:
        self.calls.append(("wait_update",))
        return True

    def currentsong(self) -> dict:
        return {"file": self._current} if self._current else {}

    def songs(self) -> list:
        return [{"file": f, "Pos": str(i)} for i, f in enumerate(self._queue)]

    def add(self, uri: str) -> None:
        self._queue.append(uri)
        self.calls.append(("add", uri))

    def delete(self, pos: int) -> None:
        self.calls.append(("delete", pos))
        del self._queue[int(pos)]

    def command(self, name: str, *args) -> list:
        self.calls.append((name,) + args)
        return []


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
            SFTPClient=lambda chan: ssh.sftp,
        ),
    )
    return ssh


def _added(mpd: FakeMPD) -> list[str]:
    return [c[1] for c in mpd.calls if c[0] == "add"]


def test_tick_with_no_media_exits_without_side_effects(cfg, fake_ssh):
    cfg.music_server.remote_dir = "/remote"
    fake_ssh.sftp.files = {"readme.txt": b"x"}
    mpd = FakeMPD()
    MusicFetcher(cfg, mpd).tick()

    # фетчер НЕ пишет request.txt и не трогает очередь, если забирать нечего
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

    assert sorted(fake_ssh.sftp.removed) == ["track1.jpg", "track1.ogg"]
    assert "orphan.jpg" in fake_ssh.sftp.files
    assert "notes.txt" in fake_ssh.sftp.files

    assert ("update", "") in mpd.calls
    assert _added(mpd) == ["track1.ogg"]
    assert "request.txt" not in fake_ssh.sftp.files


def test_tick_takes_only_missing_up_to_target(cfg, fake_ssh):
    """К списку добавляется ровно столько, сколько нужно до list_target."""
    cfg.music_server.remote_dir = "/remote"
    cfg.autoplay.list_target = 3
    fake_ssh.sftp.files = {"a.ogg": b"a", "b.ogg": b"b", "c.ogg": b"c"}
    # два трека уже в списке -> добираем только один
    mpd = FakeMPD(queue=["x.ogg", "y.ogg"], current="x.ogg")
    MusicFetcher(cfg, mpd).tick()

    assert len(_added(mpd)) == 1


def test_tick_does_nothing_when_target_reached(cfg, fake_ssh):
    cfg.music_server.remote_dir = "/remote"
    cfg.autoplay.list_target = 3
    fake_ssh.sftp.files = {"a.ogg": b"a"}
    mpd = FakeMPD(queue=["x.ogg", "y.ogg", "z.ogg"], current="x.ogg")
    MusicFetcher(cfg, mpd).tick()
    assert _added(mpd) == []
    assert fake_ssh.sftp.removed == []


def test_full_queue_drains_ready_wave_files_to_library(cfg, fake_ssh):
    """Регресс «заморозки 8081»: очередь полна, а на сервере — готовые файлы волны.

    Раньше ``_replenish`` при ``need <= 0`` выходил сразу: готовые ``.ogg`` висели
    на сервере (а новый заказ их сотрёт), при этом автозаказ из-за них же был
    заблокирован (``untaken > 0``). Теперь фетчер «спасает» их в Библиотеку, не
    трогая очередь и курсор.
    """
    cfg.music_server.remote_dir = "/remote"
    cfg.autoplay.list_target = 3
    fake_ssh.sftp.files = {
        "playlist.txt": "Wave A\nWave B\nWave C\n".encode("utf-8"),
        "Wave A.ogg": b"a",
        "Wave A.jpg": b"img",
        "Wave B.ogg": b"b",
        "Wave C.ogg": b"c",
    }
    mpd = FakeMPD(queue=["x.ogg", "y.ogg", "z.ogg"], current="x.ogg")
    MusicFetcher(cfg, mpd).tick()

    lib = Path(cfg.paths.library)
    # (a) файлы спасены, сервер очищен от .ogg, обложка подтянута
    assert (lib / "Wave A.ogg").read_bytes() == b"a"
    assert (lib / "Wave B.ogg").read_bytes() == b"b"
    assert (lib / "Wave C.ogg").read_bytes() == b"c"
    assert (lib / "Wave A.jpg").read_bytes() == b"img"
    assert not [n for n in fake_ssh.sftp.files if n.endswith(".ogg")]
    assert "Wave A.ogg" in fake_ssh.sftp.removed
    # (b) очередь НЕ тронута/не перезаполнена, курсор НЕ сдвинут
    assert _added(mpd) == []
    assert wavestate.wave(cfg)[2] == 0
    # (c) known.txt уже знает спасённые имена
    assert b"Wave A" in fake_ssh.sftp.files.get("known.txt", b"")

    # (d) «нажали play»: очередь опустела — добор из Библиотеки, в порядке манифеста
    mpd2 = FakeMPD(queue=[])
    MusicFetcher(cfg, mpd2).tick()
    assert _added(mpd2) == ["Wave A.ogg", "Wave B.ogg", "Wave C.ogg"]
    assert wavestate.wave(cfg)[2] == 3


def test_substitutes_known_track_from_library(cfg, fake_ssh):
    """Трек из манифеста, который сервер не качал (он уже есть), берём из Библиотеки."""
    cfg.music_server.remote_dir = "/remote"
    Path(cfg.paths.library, "Already Track.ogg").write_bytes(b"x")
    fake_ssh.sftp.files = {"playlist.txt": b"Already Track\nGhost Track\n"}

    mpd = FakeMPD()
    MusicFetcher(cfg, mpd).tick()

    assert _added(mpd) == ["Already Track.ogg"]
    assert fake_ssh.sftp.removed == []  # ничего не скачивали и не удаляли
    assert "request.txt" not in fake_ssh.sftp.files


def test_substitution_not_repeated(cfg, fake_ssh):
    cfg.music_server.remote_dir = "/remote"
    Path(cfg.paths.library, "Already Track.ogg").write_bytes(b"x")
    fake_ssh.sftp.files = {"playlist.txt": b"Already Track\n"}
    mpd = FakeMPD()
    fetcher = MusicFetcher(cfg, mpd)

    fetcher.tick()
    fetcher.tick()  # то же содержимое манифеста — повторно не подставляем
    assert _added(mpd) == ["Already Track.ogg"]


def test_wave_title_already_in_queue_does_not_stall_refill(cfg, fake_ssh):
    """Первый пункт волны уже стоит в очереди — он не должен блокировать добор.

    Регресс: раньше ``add_local`` отказывал на дубликате, фетчер считал это сбоем,
    взводил stall и стоял на этом пункте, поэтому список не добирался до target.
    """
    cfg.music_server.remote_dir = "/remote"
    cfg.autoplay.list_target = 3
    cfg.autoplay.wave_stall_seconds = 10
    Path(cfg.paths.library, "Paskha.ogg").write_bytes(b"x")
    Path(cfg.paths.library, "Java.ogg").write_bytes(b"x")
    fake_ssh.sftp.files = {"playlist.txt": b"Paskha\nJava\n"}
    mpd = FakeMPD(queue=["Paskha.ogg"], current="Paskha.ogg")

    fetcher = MusicFetcher(cfg, mpd)
    fetcher.tick()

    assert _added(mpd) == ["Java.ogg"]
    _sig, _titles, cursor, stall_since = wavestate.wave(cfg)
    assert cursor == 2  # обе позиции пройдены, на «Paskha» не залипли
    assert stall_since is None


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


def test_cap_does_not_remove_currently_playing(cfg):
    cfg.library.cap = 1
    cfg.library.keep_favorites = False
    lib = Path(cfg.paths.library)
    _make_track(lib / "old.ogg", 1000)
    _make_track(lib / "new.ogg", 3000)

    # old.ogg играет сейчас — его не трогаем, удаляем следующий старейший (new.ogg)
    MusicFetcher(cfg, FakeMPD(current="old.ogg")).enforce_cap()

    assert (lib / "old.ogg").exists()
    assert not (lib / "new.ogg").exists()


def test_cap_keeps_favorites(cfg):
    cfg.library.cap = 2
    cfg.library.keep_favorites = True
    lib = Path(cfg.paths.library)
    _make_track(lib / "old.ogg", 1000)
    _make_track(lib / "mid.ogg", 2000)
    _make_track(lib / "new.ogg", 3000)

    (Path(cfg.paths.playlists) / "Избранное.m3u").write_text("old.ogg\n", encoding="utf-8")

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


def test_known_skips_empty_normalized_names(cfg, fake_ssh):
    """Имя, нормализующееся в пустую строку, НЕ попадает в known.txt.

    Иначе серверный ``is_known`` через ``"" in n`` счёл бы «известным» любой
    длинный трек и ничего не качал (наблюдалось на 8082: волна вырождалась).
    """
    cfg.music_server.remote_dir = "/remote"
    lib = Path(cfg.paths.library)
    (lib / "good.ogg").write_bytes(b"x")
    (lib / "@FILATOV & KARAS feat. Masha – Лирика ｜ Премьера клипа.ogg").write_bytes(b"x")
    fake_ssh.sftp.files = {"readme.txt": b"x"}

    MusicFetcher(cfg, FakeMPD()).tick()

    content = fake_ssh.sftp.files["known.txt"].decode("utf-8")
    assert "good" in content
    assert "FILATOV" not in content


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


def test_known_pushed_eagerly_after_server_download(cfg, fake_ssh):
    """Сразу после забора трека known.txt уже содержит его (закрываем гонку волны)."""
    cfg.music_server.remote_dir = "/remote"
    cfg.autoplay.list_target = 1
    fake_ssh.sftp.files = {"Fresh.ogg": b"x"}
    mpd = FakeMPD()

    MusicFetcher(cfg, mpd).tick()

    assert _added(mpd) == ["Fresh.ogg"]
    assert fake_ssh.sftp.files["known.txt"] == b"Fresh"


def test_eager_known_failure_does_not_break_take(cfg, fake_ssh, monkeypatch):
    """Сбой немедленной выкладки known.txt не должен ломать забор трека."""
    cfg.music_server.remote_dir = "/remote"
    fake_ssh.sftp.files = {"Fresh.ogg": b"x"}
    fetcher = MusicFetcher(cfg, FakeMPD())

    def boom(_srv):
        raise RuntimeError("known push down")

    monkeypatch.setattr(fetcher, "_sync_known", boom)
    with MusicServer(cfg) as srv:
        assert fetcher._take_from_server(srv, "Fresh.ogg") is True


# --- флаг «грузится волна» ------------------------------------------------

def test_pending_cleared_after_first_track_arrives(cfg, fake_ssh):
    cfg.music_server.remote_dir = "/remote"
    fake_ssh.sftp.files = {"fresh.ogg": b"new"}
    wavestate.set_pending(cfg, True, ttl=300)

    MusicFetcher(cfg, FakeMPD()).tick()

    assert wavestate.is_pending(cfg) is False


def test_pending_cleared_when_new_wave_arrives_without_adds(cfg, fake_ssh):
    """Волна пришла, но очередь уже полна — флаг снимаем всё равно (не висим до TTL)."""
    cfg.music_server.remote_dir = "/remote"
    cfg.autoplay.list_target = 3
    fake_ssh.sftp.files = {"playlist.txt": "A Title\nB Title\n".encode("utf-8")}
    wavestate.set_pending(cfg, True, ttl=300)
    mpd = FakeMPD(queue=["x.ogg", "y.ogg", "z.ogg"])

    MusicFetcher(cfg, mpd).tick()

    assert _added(mpd) == []
    assert wavestate.is_pending(cfg) is False


def test_takes_server_files_in_manifest_order(cfg, fake_ssh):
    """Файлы с сервера берём в порядке манифеста, а не по алфавиту."""
    cfg.music_server.remote_dir = "/remote"
    cfg.autoplay.list_target = 1
    fake_ssh.sftp.files = {
        "A Title.ogg": b"a",
        "B Title.ogg": b"b",
        "playlist.txt": "B Title\nA Title\n".encode("utf-8"),
    }
    mpd = FakeMPD()
    MusicFetcher(cfg, mpd).tick()

    assert _added(mpd) == ["B Title.ogg"]


def test_new_wave_resets_cursor(cfg, fake_ssh):
    """Новый манифест (другое содержимое) — новая волна, курсор с нуля."""
    cfg.music_server.remote_dir = "/remote"
    cfg.autoplay.list_target = 1
    lib = Path(cfg.paths.library)
    (lib / "T1.ogg").write_bytes(b"x")
    (lib / "T2.ogg").write_bytes(b"x")
    fake_ssh.sftp.files = {"playlist.txt": "T1\n".encode("utf-8")}
    mpd1 = FakeMPD()

    MusicFetcher(cfg, mpd1).tick()
    assert _added(mpd1) == ["T1.ogg"]

    fake_ssh.sftp.files["playlist.txt"] = "T2\n".encode("utf-8")
    mpd2 = FakeMPD()
    MusicFetcher(cfg, mpd2).tick()
    assert _added(mpd2) == ["T2.ogg"]


def test_unavailable_wave_title_skipped_after_stall(cfg, fake_ssh, monkeypatch):
    """Пункт, которого нет нигде, пропускаем только после wave_stall_seconds."""
    cfg.music_server.remote_dir = "/remote"
    cfg.autoplay.list_target = 1
    cfg.autoplay.wave_stall_seconds = 10
    Path(cfg.paths.library, "Real.ogg").write_bytes(b"x")
    fake_ssh.sftp.files = {"playlist.txt": "Ghost\nReal\n".encode("utf-8")}

    t = [1000.0]
    monkeypatch.setattr("radio.wave_fetcher.time.time", lambda: t[0])
    mpd = FakeMPD()
    fetcher = MusicFetcher(cfg, mpd)

    fetcher.tick()
    assert _added(mpd) == []  # упёрлись в Ghost, ждём
    t[0] = 1005.0
    fetcher.tick()
    assert _added(mpd) == []  # ещё не истёк stall
    t[0] = 1011.0
    fetcher.tick()
    assert _added(mpd) == ["Real.ogg"]  # Ghost пропущен, берём следующий пункт


def test_server_files_alone_do_not_hold_cursor(cfg, fake_ssh):
    """Серверные файлы сами по себе не удерживают курсор (они могут быть чужими)."""
    cfg.music_server.remote_dir = "/remote"
    cfg.autoplay.list_target = 1
    fake_ssh.sftp.files = {
        "playlist.txt": "Ghost\n".encode("utf-8"),
        "Some Other.ogg": b"x",
    }
    mpd = FakeMPD()
    MusicFetcher(cfg, mpd).tick()

    assert _added(mpd) == []
    assert wavestate.wave(cfg)[2] == 0  # курсор не сдвинулся (ждём волну)


def test_waits_while_request_pending(cfg, fake_ssh):
    """Пока на сервере висит запрос/флаг волны — пункт не пропускаем."""
    cfg.music_server.remote_dir = "/remote"
    cfg.autoplay.list_target = 1
    fake_ssh.sftp.files = {"playlist.txt": "Ghost\n".encode("utf-8")}
    wavestate.set_pending(cfg, True, ttl=300)

    MusicFetcher(cfg, FakeMPD()).tick()

    _sig, _titles, cursor, stall_since = wavestate.wave(cfg)
    assert cursor == 0
    assert stall_since is None  # даже таймер ожидания не запускаем


def test_skips_title_already_passed_by_server(cfg, fake_ssh):
    """Пункт, который сервер уже перешагнул, пропускаем сразу (без stall)."""
    cfg.music_server.remote_dir = "/remote"
    cfg.autoplay.list_target = 1
    fake_ssh.sftp.files = {
        "playlist.txt": "Ghost\nReal\n".encode("utf-8"),
        "Real.ogg": b"x",
    }
    mpd = FakeMPD()
    MusicFetcher(cfg, mpd).tick()

    assert _added(mpd) == ["Real.ogg"]
    assert wavestate.wave(cfg)[2] == 2  # Ghost пропущен, Real взят


def test_error_manifest_is_ignored(cfg, fake_ssh):
    """Ветка ошибки сервера в playlist.txt — это не волна."""
    cfg.music_server.remote_dir = "/remote"
    fake_ssh.sftp.files = {
        "playlist.txt": "🚫 НЕ НАЙДЕНО ТРЕКОВ НИ ПО ОДНОМУ ЗАПРОСУ!".encode("utf-8")
    }
    mpd = FakeMPD()
    MusicFetcher(cfg, mpd).tick()

    assert _added(mpd) == []
    assert wavestate.wave(cfg)[1] == []


# --- heartbeat / остановка run_forever ------------------------------------

def test_run_forever_calls_heartbeat_and_stops(cfg, fake_ssh, monkeypatch):
    """watchdog-пульс вызывается каждую итерацию; stop() завершает цикл быстро."""
    cfg.music_server.poll_interval = 1
    fetcher = MusicFetcher(cfg, FakeMPD())
    calls: list[int] = []
    monkeypatch.setattr(fetcher, "tick", lambda: None)
    monkeypatch.setattr("radio.wave_fetcher.time.sleep", lambda _s: None)

    def heartbeat() -> None:
        calls.append(1)
        fetcher.stop()  # выставляем stop — цикл должен завершиться сразу

    th = threading.Thread(target=fetcher.run_forever, kwargs={"heartbeat": heartbeat})
    th.start()
    th.join(timeout=2)

    assert not th.is_alive()
    assert calls, "heartbeat должен быть вызван хотя бы раз"
