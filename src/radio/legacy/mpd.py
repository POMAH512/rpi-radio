"""Минимальный клиент MPD (протокол поверх TCP/Unix-сокета).

Реализует ровно то, что нужно радио: очередь, плейлисты, громкость, состояние,
`idle` для реакции на изменение громкости/трека. Без внешних зависимостей.
Документация протокола: https://mpd.readthedocs.io/en/latest/protocol.html
"""

from __future__ import annotations

import logging
import socket
import time
from typing import TYPE_CHECKING, Iterable

if TYPE_CHECKING:  # MPDConfig removed from radio.config (8081-only); kept for type checkers
    from ..config import MPDConfig

log = logging.getLogger(__name__)


class MPDError(RuntimeError):
    """Ошибка протокола MPD (ACK ...)."""


class MPDConnectionError(MPDError):
    """Соединение с MPD потеряно (сокет закрыт/оборван).

    MPD закрывает простаивающие клиентские соединения (``connection_timeout``),
    поэтому клиент обязан уметь переподключаться, а не падать.
    """


def _escape(token: str) -> str:
    """Заключить аргумент MPD в кавычки, если нужно, экранируя " и \\."""
    if token == "" or any(c in token for c in ' "' + "\t\n"):
        return '"' + token.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return token


class MPDClient:
    def __init__(self, cfg: MPDConfig, timeout: float | None = None):
        self._cfg = cfg
        self._timeout = timeout if timeout is not None else cfg.connect_timeout
        self._sock: socket.socket | None = None
        self._rfile = None
        self._version: str | None = None

    # --- соединение -------------------------------------------------------
    def connect(self) -> "MPDClient":
        af_unix = getattr(socket, "AF_UNIX", None)
        if self._cfg.socket and af_unix is not None:
            sock = socket.socket(af_unix, socket.SOCK_STREAM)
            sock.settimeout(self._timeout)
            sock.connect(self._cfg.socket)
        else:
            sock = socket.create_connection((self._cfg.host, self._cfg.port), self._timeout)
        self._sock = sock
        self._rfile = sock.makefile("rb")
        greeting = self._rfile.readline().decode("utf-8", "replace").strip()
        if not greeting.startswith("OK MPD"):
            raise MPDError(f"Некорректное приветствие MPD: {greeting!r}")
        self._version = greeting.split(" ", 2)[2] if " " in greeting else None
        return self

    def close(self) -> None:
        try:
            if self._rfile is not None:
                self._rfile.close()
        finally:
            self._rfile = None
            if self._sock is not None:
                self._sock.close()
                self._sock = None

    def __enter__(self) -> "MPDClient":
        return self.connect()

    def __exit__(self, *exc) -> None:
        self.close()

    # --- низкий уровень ---------------------------------------------------
    def _send(self, line: str) -> None:
        if self._sock is None:
            raise MPDConnectionError("MPD не подключён")
        try:
            self._sock.sendall((line + "\n").encode("utf-8"))
        except OSError as exc:  # BrokenPipe/ECONNRESET и пр.
            raise MPDConnectionError(str(exc)) from exc

    def _read_response(self) -> list[str]:
        assert self._rfile is not None, "MPD не подключён"
        lines: list[str] = []
        while True:
            try:
                raw = self._rfile.readline()
            except OSError as exc:
                raise MPDConnectionError(str(exc)) from exc
            if not raw:
                raise MPDConnectionError("Соединение с MPD закрыто")
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if line == "OK":
                return lines
            if line.startswith("ACK "):
                raise MPDError(line)
            lines.append(line)

    @staticmethod
    def _parse(lines: Iterable[str]) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        for line in lines:
            key, _, value = line.partition(": ")
            out.append((key, value))
        return out

    def command(self, name: str, *args: str) -> list[tuple[str, str]]:
        cmd = name + ("" if not args else " " + " ".join(_escape(a) for a in args))
        last: Exception | None = None
        for attempt in range(2):
            try:
                self._send(cmd)
                return self._parse(self._read_response())
            except MPDConnectionError as exc:
                last = exc
                if attempt == 0:
                    log.warning("MPD: соединение оборвалось (%s) — переподключаюсь", exc)
                    self._reconnect()
        raise MPDConnectionError(f"MPD недоступен: {last}")

    def _reconnect(self) -> None:
        """Пересоздать соединение после обрыва."""
        try:
            self.close()
        finally:
            self.connect()

    def command_ok(self, name: str, *args: str) -> None:
        self.command(name, *args)

    # --- семантика --------------------------------------------------------
    def status(self) -> dict[str, str]:
        return dict(self.command("status"))

    def currentsong(self) -> dict[str, str]:
        return dict(self.command("currentsong"))

    def state(self) -> str:
        return self.status().get("state", "stop")

    # воспроизведение
    def play(self, pos: int | None = None) -> None:
        self.command_ok("play", *([] if pos is None else [str(pos)]))

    def stop(self) -> None:
        self.command_ok("stop")

    def pause(self, value: bool = True) -> None:
        self.command_ok("pause", "1" if value else "0")

    def next(self) -> None:
        self.command_ok("next")

    def previous(self) -> None:
        self.command_ok("previous")

    def consume(self, enabled: bool = True) -> None:
        """Режим ``consume``: проигранный трек сам уходит из очереди."""
        self.command_ok("consume", "1" if enabled else "0")

    # громкость (software mixer)
    def set_volume(self, volume: int) -> None:
        self.command_ok("setvol", str(max(0, min(100, int(volume)))))

    def get_volume(self) -> int:
        raw = self.status().get("volume", "-1")
        try:
            return int(raw)
        except ValueError:
            return -1

    # очередь / плейлисты
    def clear(self) -> None:
        self.command_ok("clear")

    def add(self, uri: str) -> None:
        self.command_ok("add", uri)

    def playlist_clear(self, name: str) -> None:
        self.command_ok("playlistclear", name)

    def playlist_add(self, name: str, uri: str) -> None:
        self.command_ok("playlistadd", name, uri)

    def playlist_delete(self, name: str, pos: int) -> None:
        """Удалить позицию ``pos`` из сохранённого плейлиста ``name``."""
        self.command_ok("playlistdelete", name, str(int(pos)))

    def delete(self, pos: int) -> None:
        """Удалить позицию ``pos`` из ТЕКУЩЕЙ очереди воспроизведения."""
        self.command_ok("delete", str(int(pos)))

    def move(self, from_pos: int, to_pos: int) -> None:
        """Переставить позицию в ТЕКУЩЕЙ очереди воспроизведения."""
        self.command_ok("move", str(int(from_pos)), str(int(to_pos)))

    def songs(self) -> list[dict]:
        """Разобрать ``playlistinfo`` текущей очереди в список словарей.

        Каждый элемент — трек с ключами ``file``, ``Pos``, ``Id``, ``Title`` и т.д.
        """
        rows = self.command("playlistinfo")
        items: list[dict] = []
        cur: dict | None = None
        for k, v in rows:
            if k == "file":
                cur = {"file": v}
                items.append(cur)
            elif cur is not None:
                cur[k] = v
        return items

    def playlist_rm(self, name: str) -> None:
        """Удалить сохранённый плейлист ``name`` (если есть)."""
        self.command_ok("rm", name)

    def playlist_move(self, name: str, from_pos: int, to_pos: int) -> None:
        """Переставить позицию в сохранённом плейлисте ``name``."""
        self.command_ok("playlistmove", name, str(int(from_pos)), str(int(to_pos)))

    def playlist_save(self, name: str) -> None:
        self.command_ok("save", name)

    def playlist_load(self, name: str) -> None:
        self.command_ok("load", name)

    def list_playlists(self) -> list[str]:
        return [v for _, v in self.command("listplaylists")]

    def update(self, path: str = "") -> int:
        # возвращает job id
        rows = self.command("update", *([path] if path else []))
        for k, v in rows:
            if k == "updating_db":
                return int(v)
        return -1

    def wait_update(self, timeout: float = 15.0) -> bool:
        """Дождаться окончания фонового обновления БД (``update``).

        Нужно, чтобы ``playlistadd`` не упал с «No such song» на ещё не
        проиндексированном файле. Возвращает ``True``, если обновление
        завершилось (или не шло), ``False`` — при таймауте.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if "updating_db" not in self.status():
                return True
            time.sleep(0.2)
        return False

    # ожидание событий (для реакции на громкость/смену трека)
    def idle(self, *subsystems: str) -> set[str]:
        cmd = "idle" + ("" if not subsystems else " " + " ".join(subsystems))
        while True:
            if self._sock is None:  # соединение было закрыто
                self.connect()
            sock = self._sock
            # idle ждёт события потенциально неограниченно долго — обычный короткий
            # таймаут сокета здесь не годится, иначе read падает с TimeoutError.
            assert sock is not None, "MPD не подключён"
            sock.settimeout(None)
            try:
                self._send(cmd)
                rows = self._parse(self._read_response())
            except MPDConnectionError as exc:
                log.warning("MPD: idle оборвался (%s) — переподключаюсь", exc)
                self._reconnect()
                continue
            finally:
                cur = self._sock
                if cur is not None:
                    cur.settimeout(self._timeout)
            return {v for k, v in rows if k == "changed"}
