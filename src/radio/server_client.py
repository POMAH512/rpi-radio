"""SFTP-клиент к внешнему серверу музыки (paramiko).

Обмен только файлами в ``cfg.music_server.remote_dir``. Запросы (``request.txt``)
с текстом поискового запроса кладёт веб-форма/Telegram, а наш фетчер — только
«забиратель»: он обнаруживает появившиеся ``.ogg`` (+ парные ``.jpg``), скачивает
их и **сам** удаляет забранное на сервере (сервер не чистит).

Класс :class:`MusicServer` — контекстный менеджер: соединение устанавливается в
``__enter__`` и гарантированно закрывается в ``__exit__``. Аутентификация — по ключу
``cfg.music_server.key``; пароль используется только если ключ не сработал.
"""

from __future__ import annotations

import logging
import os
import posixpath
import time

import paramiko

from .config import Config

log = logging.getLogger(__name__)

#: Таймаут установления SSH-соединения, с.
CONNECT_TIMEOUT = 15.0
#: Таймаут операций SFTP (чтение/запись/передача), с.
OP_TIMEOUT = 30.0


class MusicServer:
    """Контекстный SFTP-клиент обменной папки внешнего сервера."""

    def __init__(self, cfg: Config):
        self._cfg = cfg.music_server
        self._ssh: paramiko.SSHClient | None = None
        self._sftp: paramiko.SFTPClient | None = None

    # --- соединение -------------------------------------------------------
    def connect(self) -> "MusicServer":
        """Установить SSH/SFTP-соединение (строго по ключу, пароль — фолбэк)."""
        ssh = paramiko.SSHClient()
        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())

        password = self._cfg.password or None
        last_err: Exception | None = None
        connected = False

        if self._cfg.key:
            try:
                ssh.connect(
                    hostname=self._cfg.host,
                    port=self._cfg.port,
                    username=self._cfg.user,
                    timeout=CONNECT_TIMEOUT,
                    banner_timeout=CONNECT_TIMEOUT,
                    auth_timeout=CONNECT_TIMEOUT,
                    key_filename=self._cfg.key,
                    look_for_keys=False,
                    allow_agent=False,
                    password=password,
                )
                connected = True
            except (paramiko.SSHException, OSError) as exc:  # ключ не сработал
                last_err = exc
                log.warning("music server: key auth failed: %s", exc)

        if not connected and password:
            try:
                ssh.connect(
                    hostname=self._cfg.host,
                    port=self._cfg.port,
                    username=self._cfg.user,
                    timeout=CONNECT_TIMEOUT,
                    banner_timeout=CONNECT_TIMEOUT,
                    auth_timeout=CONNECT_TIMEOUT,
                    password=password,
                    look_for_keys=False,
                    allow_agent=False,
                )
                connected = True
            except (paramiko.SSHException, OSError) as exc:
                last_err = exc
                log.warning("music server: password auth failed: %s", exc)

        if not connected:
            raise ConnectionError(
                f"Не удалось подключиться к music server {self._cfg.host}:{self._cfg.port}"
            ) from last_err

        transport = ssh.get_transport()
        if transport is None:
            raise ConnectionError("music server: transport not available")
        transport.set_keepalive(15.0)
        # open_sftp() не имеет таймаута и на «полумёртвом» TCP висит вечно;
        # открываем канал с явным сроком (эквивалент SFTPClient.from_transport).
        chan = transport.open_session(timeout=OP_TIMEOUT)
        try:
            chan.settimeout(OP_TIMEOUT)
        except Exception:  # канал может не поддерживать settimeout — не критично
            log.debug("music server: cannot set sftp channel timeout", exc_info=True)
        chan.invoke_subsystem("sftp")
        sftp = paramiko.SFTPClient(chan)

        self._ssh = ssh
        self._sftp = sftp
        return self

    def close(self) -> None:
        """Аккуратно закрыть SFTP и SSH."""
        try:
            if self._sftp is not None:
                try:
                    self._sftp.close()
                except Exception:
                    log.debug("music server: sftp close failed", exc_info=True)
        finally:
            self._sftp = None
            if self._ssh is not None:
                try:
                    self._ssh.close()
                except Exception:
                    log.debug("music server: ssh close failed", exc_info=True)
                self._ssh = None

    def __enter__(self) -> "MusicServer":
        return self.connect()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # --- вспомогательное --------------------------------------------------
    def _require_sftp(self) -> paramiko.SFTPClient:
        if self._sftp is None:
            raise RuntimeError("MusicServer не подключён (вызовите connect/context manager)")
        return self._sftp

    def _remote(self, name: str) -> str:
        return posixpath.join(self._cfg.remote_dir, name)

    def ensure_dir(self) -> None:
        """Создать ``remote_dir`` на сервере (``mkdir -p``, best-effort).

        Нужно перед записью ``request.txt``/``known.txt`` в только что
        заведённый per-user канал. Если каталог уже есть (или создать не
        удалось) — молча продолжаем: реальные операции сами сообщат об ошибке.
        """
        remote = str(self._cfg.remote_dir or "")
        if not remote:
            return
        sftp = self._require_sftp()
        parts = [p for p in remote.split("/") if p]
        cur = "/" if remote.startswith("/") else ""
        for part in parts:
            cur = posixpath.join(cur, part) if cur else part
            try:
                sftp.stat(cur)
            except (IOError, OSError):
                try:
                    sftp.mkdir(cur)
                except (IOError, OSError):
                    log.debug("music server: mkdir %s failed", cur, exc_info=True)

    # --- публичный API ----------------------------------------------------
    def put_request(self, text: str) -> None:
        """Записать текстовый поисковый запрос в remote ``request.txt``.

        ``request.txt`` содержит именно текст запроса; пустой/пробельный запрос
        сервер отбрасывает, поэтому такой вызов считается ошибкой — возбуждаем
        :class:`ValueError`, ничего не отправляя.
        """
        text = (text or "").strip()
        if not text:
            raise ValueError("Пустой поисковый запрос: request.txt не отправлен")
        sftp = self._require_sftp()
        remote = self._remote(self._cfg.request_name)
        fh = sftp.open(remote, "wb")
        try:
            fh.write(text.encode("utf-8"))
        finally:
            fh.close()
        log.info("music server: request file created: %s", remote)

    def put_text(self, name: str, text: str) -> None:
        """Записать произвольный текстовый файл ``name`` в обменную папку.

        Используется для служебных файлов (например ``known.txt`` — список уже
        имеющихся треков, чтобы сервер не качал их повторно).
        """
        sftp = self._require_sftp()
        remote = self._remote(name)
        payload = (text or "").encode("utf-8")
        fh = sftp.open(remote, "wb")
        try:
            fh.write(payload)
        finally:
            fh.close()
        log.info("music server: text file written: %s (%d bytes)", remote, len(payload))

    def read_text(self, name: str) -> str | None:
        """Прочитать текстовый файл ``name`` (``None`` — если его нет)."""
        sftp = self._require_sftp()
        try:
            fh = sftp.open(self._remote(name), "rb")
        except (IOError, OSError):
            return None
        try:
            data = fh.read()
        finally:
            fh.close()
        return data.decode("utf-8", "replace") if isinstance(data, bytes) else str(data)

    def exists(self, name: str) -> bool:
        """Есть ли файл ``name`` в обменной папке на сервере."""
        sftp = self._require_sftp()
        try:
            sftp.stat(self._remote(name))
            return True
        except (IOError, OSError):
            return False

    def wait_playlist(self, timeout: float | None = None) -> str | None:
        """Дождаться появления ``playlist.txt`` и вернуть его содержимое.

        ``None`` — если за ``timeout`` секунд файл так и не появился.
        """
        sftp = self._require_sftp()
        remote = self._remote(self._cfg.playlist_name)
        deadline = time.monotonic() + (self._cfg.request_timeout if timeout is None else timeout)
        poll = max(0.2, float(self._cfg.poll_interval or 1))

        while True:
            try:
                fh = sftp.open(remote, "rb")
            except (IOError, OSError):
                fh = None
            if fh is not None:
                try:
                    data = fh.read()
                finally:
                    fh.close()
                return data.decode("utf-8", "replace") if isinstance(data, bytes) else str(data)

            if time.monotonic() >= deadline:
                return None
            time.sleep(min(poll, max(0.0, deadline - time.monotonic())))

    def list_files(self) -> list[str]:
        """Имена файлов в обменной папке (без путей)."""
        sftp = self._require_sftp()
        return list(sftp.listdir(self._cfg.remote_dir))

    def download(self, name: str, dest_dir: str) -> str:
        """Скачать файл ``name`` в ``dest_dir``; вернуть локальный путь."""
        sftp = self._require_sftp()
        os.makedirs(dest_dir, exist_ok=True)
        local = os.path.join(dest_dir, name)
        tmp = local + ".part"
        sftp.get(self._remote(name), tmp)
        os.replace(tmp, local)
        log.info("music server: downloaded %s -> %s", name, local)
        return local

    def delete(self, name: str) -> None:
        """Удалить файл ``name`` на сервере (мы чистим за собой сами)."""
        sftp = self._require_sftp()
        sftp.remove(self._remote(name))
        log.info("music server: deleted remote %s", name)
