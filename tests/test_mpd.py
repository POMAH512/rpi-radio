"""Тесты mpd.py: переподключение при обрыве сокета (MPD рвёт простой)."""

from __future__ import annotations

import pytest

from radio.config import MPDConfig
from radio.mpd import MPDClient, MPDConnectionError, MPDError


class _FakeSock:
    def settimeout(self, _value):
        pass

    def close(self):
        pass


class FlakyMPD(MPDClient):
    """Первые ``fail_times`` отправок падают, как при оборванном сокете."""

    def __init__(self, fail_times: int = 1, response: list[str] | None = None):
        super().__init__(MPDConfig())
        self.fail_times = fail_times
        self.sends = 0
        self.reconnects = 0
        self._response = response or []

    def connect(self) -> "FlakyMPD":
        self.reconnects += 1
        self._sock = _FakeSock()  # type: ignore[assignment]
        return self

    def _send(self, line: str) -> None:
        self.sends += 1
        if self.sends <= self.fail_times:
            raise MPDConnectionError("broken pipe")

    def _read_response(self) -> list[str]:
        return list(self._response)


def test_command_reconnects_and_retries():
    client = FlakyMPD(fail_times=1, response=["volume: 20"])
    rows = client.command("status")
    assert rows == [("volume", "20")]
    assert client.sends == 2  # вторая попытка после реконнекта
    assert client.reconnects == 1


def test_command_gives_up_after_two_attempts():
    client = FlakyMPD(fail_times=99)
    with pytest.raises(MPDConnectionError):
        client.command("status")
    assert client.sends == 2
    assert client.reconnects == 1


def test_protocol_ack_is_not_retried():
    class AckMPD(MPDClient):
        def __init__(self):
            super().__init__(MPDConfig())
            self.sends = 0

        def connect(self):
            self._sock = _FakeSock()  # type: ignore[assignment]
            return self

        def _send(self, line: str) -> None:
            self.sends += 1

        def _read_response(self) -> list[str]:
            raise MPDError("ACK [50@0] {playlistclear} No such playlist")

    client = AckMPD()
    with pytest.raises(MPDError):
        client.command("playlistclear", "nope")
    assert client.sends == 1  # ACK — не повод переподключаться


def test_idle_reconnects_after_drop():
    class IdleMPD(MPDClient):
        def __init__(self):
            super().__init__(MPDConfig())
            self.sends = 0
            self.reconnects = 0

        def connect(self):
            self.reconnects += 1
            self._sock = _FakeSock()  # type: ignore[assignment]
            return self

        def _send(self, line: str) -> None:
            self.sends += 1
            if self.sends == 1:
                raise MPDConnectionError("idle connection dropped")

        def _read_response(self) -> list[str]:
            return ["changed: player"]

    client = IdleMPD()
    changed = client.idle("player")
    assert changed == {"player"}
    assert client.sends == 2
    assert client.reconnects == 2  # первичный connect + реконнект
