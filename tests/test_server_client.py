"""Офлайн-тесты server_client.MusicServer (paramiko полностью замокан)."""

from __future__ import annotations

import types
from pathlib import Path
from typing import Callable

import pytest

from radio import server_client
from radio.config import Config
from radio.server_client import MusicServer


class FakeSSHException(Exception):
    pass


class FakeChannel:
    def __init__(self) -> None:
        self.timeout = None
        self.subsystem = None

    def settimeout(self, value) -> None:
        self.timeout = value

    def invoke_subsystem(self, name: str) -> None:
        self.subsystem = name


class FakeTransport:
    def __init__(self, channel: FakeChannel) -> None:
        self.channel = channel
        self.keepalive = None
        self.session_timeout = None

    def set_keepalive(self, value) -> None:
        self.keepalive = value

    def open_session(self, timeout=None) -> FakeChannel:
        self.session_timeout = timeout
        return self.channel


class FakeSFTPFile:
    def __init__(self, data: bytes = b"") -> None:
        self._data = data
        self.written = b""
        self.closed = False
        self._on_close: Callable[[], None] | None = None

    def write(self, data: bytes) -> None:
        self.written += data

    def read(self) -> bytes:
        return self._data

    def close(self) -> None:
        self.closed = True
        if self._on_close is not None:
            self._on_close()


class FakeSFTP:
    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.calls: list[tuple] = []
        self.removed: list[str] = []
        self.closed = False
        self.channel = FakeChannel()

    def listdir(self, path: str) -> list[str]:
        self.calls.append(("listdir", path))
        return list(self.files)

    def open(self, path: str, mode: str) -> FakeSFTPFile:
        self.calls.append(("open", path, mode))
        name = path.rsplit("/", 1)[-1]
        if "r" in mode:
            if name not in self.files:
                raise IOError(f"no such file: {path}")
            return FakeSFTPFile(self.files[name])
        fh = FakeSFTPFile()
        fh._on_close = lambda n=name, f=fh: self.files.__setitem__(n, f.written)
        return fh

    def get(self, remote: str, local: str) -> None:
        self.calls.append(("get", remote, local))
        name = remote.rsplit("/", 1)[-1]
        with open(local, "wb") as out:
            out.write(self.files.get(name, b""))

    def remove(self, path: str) -> None:
        self.calls.append(("remove", path))
        name = path.rsplit("/", 1)[-1]
        self.removed.append(name)
        self.files.pop(name, None)

    def stat(self, path: str):
        self.calls.append(("stat", path))
        name = path.rsplit("/", 1)[-1]
        if name not in self.files:
            raise IOError(f"no such file: {path}")
        return object()

    def close(self) -> None:
        self.closed = True

    def get_channel(self) -> FakeChannel:
        return self.channel


class FakeSSH:
    def __init__(self) -> None:
        self.connect_kwargs: dict | None = None
        self.sftp = FakeSFTP()
        self.transport = FakeTransport(self.sftp.channel)
        self.closed = False
        self.policy = None
        self.system_host_keys_loaded = 0
        self.host_keys_files: list[str] = []

    def load_system_host_keys(self) -> None:
        self.system_host_keys_loaded += 1

    def load_host_keys(self, filename: str) -> None:
        self.host_keys_files.append(filename)

    def set_missing_host_key_policy(self, policy) -> None:
        self.policy = policy

    def connect(self, **kwargs) -> None:
        self.connect_kwargs = kwargs

    def get_transport(self) -> FakeTransport:
        return self.transport

    def open_sftp(self) -> FakeSFTP:
        return self.sftp

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def fake_ssh(monkeypatch) -> FakeSSH:
    ssh = FakeSSH()
    fake_paramiko = types.SimpleNamespace(
        SSHClient=lambda: ssh,
        RejectPolicy=lambda: "reject-policy",
        SSHException=FakeSSHException,
        SFTPClient=lambda chan: ssh.sftp,
    )
    monkeypatch.setattr(server_client, "paramiko", fake_paramiko)
    return ssh


def _cfg(tmp_path: Path) -> Config:
    cfg = Config()
    cfg.music_server.remote_dir = "/home/user/youtubot/downloads/pi"
    cfg.music_server.key = str(tmp_path / "id_key")
    cfg.music_server.password = ""
    cfg.music_server.poll_interval = 1
    return cfg


def test_connect_uses_key_and_sets_timeout(tmp_path, fake_ssh):
    cfg = _cfg(tmp_path)
    with MusicServer(cfg) as srv:
        assert srv is not None
        assert fake_ssh.connect_kwargs["key_filename"] == cfg.music_server.key
        assert fake_ssh.connect_kwargs["look_for_keys"] is False
        assert fake_ssh.sftp.channel.timeout == server_client.OP_TIMEOUT
    # контекстный менеджер аккуратно всё закрыл
    assert fake_ssh.sftp.closed is True
    assert fake_ssh.closed is True


def test_connect_sets_reject_policy_and_loads_system_host_keys(tmp_path, fake_ssh):
    """Строгая проверка host key: RejectPolicy + системные known_hosts."""
    cfg = _cfg(tmp_path)
    with MusicServer(cfg):
        pass
    assert fake_ssh.policy == "reject-policy"
    assert fake_ssh.system_host_keys_loaded == 1


def test_connect_loads_extra_known_hosts_when_file_exists(tmp_path, fake_ssh):
    cfg = _cfg(tmp_path)
    known = tmp_path / "known_hosts"
    known.write_text("music.example.com ssh-ed25519 AAAA\n", encoding="utf-8")
    cfg.music_server.known_hosts = str(known)
    with MusicServer(cfg):
        pass
    assert fake_ssh.host_keys_files == [str(known)]


def test_connect_skips_missing_extra_known_hosts(tmp_path, fake_ssh):
    """Отсутствующий файл не должен ронять коннект (RejectPolicy остаётся)."""
    cfg = _cfg(tmp_path)
    cfg.music_server.known_hosts = str(tmp_path / "missing_known_hosts")
    with MusicServer(cfg):
        pass
    assert fake_ssh.host_keys_files == []
    assert fake_ssh.policy == "reject-policy"


def test_put_request_writes_text(tmp_path, fake_ssh):
    cfg = _cfg(tmp_path)
    with MusicServer(cfg) as srv:
        srv.put_request("Кино группа крови")
    remote = cfg.music_server.remote_dir + "/request.txt"
    assert ("open", remote, "wb") in fake_ssh.sftp.calls
    assert fake_ssh.sftp.files["request.txt"] == "Кино группа крови".encode("utf-8")


def test_put_request_blank_is_rejected(tmp_path, fake_ssh):
    cfg = _cfg(tmp_path)
    with MusicServer(cfg) as srv:
        with pytest.raises(ValueError):
            srv.put_request("")
        with pytest.raises(ValueError):
            srv.put_request("   ")
    assert "request.txt" not in fake_ssh.sftp.files


def test_exists(tmp_path, fake_ssh):
    cfg = _cfg(tmp_path)
    fake_ssh.sftp.files["song.ogg"] = b"x"
    with MusicServer(cfg) as srv:
        assert srv.exists("song.ogg") is True
        assert srv.exists("missing.ogg") is False


def test_list_files(tmp_path, fake_ssh):
    cfg = _cfg(tmp_path)
    fake_ssh.sftp.files.update({"x.ogg": b"1", "y.jpg": b"2"})
    with MusicServer(cfg) as srv:
        assert sorted(srv.list_files()) == ["x.ogg", "y.jpg"]


def test_download_and_delete(tmp_path, fake_ssh):
    cfg = _cfg(tmp_path)
    fake_ssh.sftp.files["song.ogg"] = b"OGGDATA"
    dest = tmp_path / "library"
    with MusicServer(cfg) as srv:
        local = srv.download("song.ogg", str(dest))
        assert local == str(dest / "song.ogg")
        assert Path(local).read_bytes() == b"OGGDATA"
        srv.delete("song.ogg")
    assert "song.ogg" in fake_ssh.sftp.removed
    assert "song.ogg" not in fake_ssh.sftp.files


def test_download_uses_part_then_atomic_replace(tmp_path, fake_ssh):
    """Скачиваем в ``.part`` и лишь затем атомарно заменяем финальный файл."""
    cfg = _cfg(tmp_path)
    fake_ssh.sftp.files["song.ogg"] = b"OGGDATA"
    dest = tmp_path / "library"
    with MusicServer(cfg) as srv:
        local = srv.download("song.ogg", str(dest))

    get_calls = [c for c in fake_ssh.sftp.calls if c[0] == "get"]
    assert len(get_calls) == 1
    assert get_calls[0][2].endswith(".part")  # временный путь
    assert Path(local).read_bytes() == b"OGGDATA"
    assert not (dest / "song.ogg.part").exists()  # .part не остаётся


def test_download_failure_leaves_no_final_file(tmp_path, fake_ssh):
    """Если sftp.get падает - финальный .ogg не появляется (в очередь не попадёт)."""
    cfg = _cfg(tmp_path)
    fake_ssh.sftp.files["song.ogg"] = b"OGGDATA"
    dest = tmp_path / "library"

    def boom(remote, local):
        raise IOError("connection reset")

    fake_ssh.sftp.get = boom  # type: ignore[assignment]
    with MusicServer(cfg) as srv:
        with pytest.raises(IOError):
            srv.download("song.ogg", str(dest))

    assert not (dest / "song.ogg").exists()


def test_password_used_only_as_fallback(tmp_path, monkeypatch):
    """Если ключ отклонён - повторный connect идёт по паролю."""
    ssh = FakeSSH()
    attempts: list[dict] = []

    def connect(**kwargs):
        attempts.append(kwargs)
        if "key_filename" in kwargs:
            raise FakeSSHException("key rejected")

    ssh.connect = connect  # type: ignore[assignment]
    fake_paramiko = types.SimpleNamespace(
        SSHClient=lambda: ssh,
        RejectPolicy=lambda: "reject-policy",
        SSHException=FakeSSHException,
        SFTPClient=lambda chan: ssh.sftp,
    )
    monkeypatch.setattr(server_client, "paramiko", fake_paramiko)

    cfg = _cfg(tmp_path)
    cfg.music_server.password = "secret"
    with MusicServer(cfg):
        pass

    assert len(attempts) == 2
    assert attempts[0]["key_filename"] == cfg.music_server.key
    assert "key_filename" not in attempts[1]
    assert attempts[1]["password"] == "secret"


def test_connect_without_credentials_raises(tmp_path, monkeypatch):
    ssh = FakeSSH()

    def connect(**kwargs):
        raise FakeSSHException("denied")

    ssh.connect = connect  # type: ignore[assignment]
    monkeypatch.setattr(
        server_client,
        "paramiko",
        types.SimpleNamespace(
            SSHClient=lambda: ssh,
            RejectPolicy=lambda: "reject-policy",
            SSHException=FakeSSHException,
        ),
    )
    cfg = _cfg(tmp_path)
    with pytest.raises(ConnectionError):
        MusicServer(cfg).connect()
