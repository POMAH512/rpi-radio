"""Наполнение браузерной очереди из своего канала сервера.

Полностью независимо от 8081: свой канал (``remote_dir``), своя очередь
(``browser.state``), свой курсор волны. Файлы качаются в ОБЩУЮ ``library/``
(её ведёт 8081), поэтому браузерный канал отдаёт треки и из уже скачанного.

Также содержит простое самопродление: когда очередь/сервер пустеют — шлём
``request.txt`` с сидом (первый трек очереди). Признак «сервер занят» —
висящий ``request.txt``; тогда просто ждём (клиент в это время играет fallback).

В многопользовательском режиме (``browser.multiuser``) у каждой сессии ``sid``
свой канал ``<channels_root>/<sid>`` и своя очередь; ``tick()`` обходит все
активные сессии (:func:`state.list_sessions`). ``"public"`` — легаси-канал.
"""

from __future__ import annotations

import hashlib
import logging
import os
import time

from .. import titles
from ..config import Config
from ..server_client import MusicServer
from . import state
from .config import session_server_cfg

log = logging.getLogger(__name__)

AUDIO_EXT = ".ogg"
COVER_EXT = ".jpg"

#: Как часто (сек) в многопользовательском режиме чистим старые сессии.
_GC_INTERVAL = 3600.0


class BrowserFetcher:
    """Держит очередь браузера в размере ``list_target`` и заказывает новые волны."""

    def __init__(self, cfg: Config, bcfg, server_cfg, server_factory=None):
        self._cfg = cfg          # общий Config (пути)
        self._b = bcfg           # BrowserConfig
        self._server_cfg = server_cfg
        self._server_factory = server_factory
        self._stop = False
        # Состояние — по сессиям (ключом служит ``sid``).
        self._known_sig: dict[str, str | None] = {}
        self._last_request_at: dict[str, float] = {}
        self._pending_until: dict[str, float] = {}
        self._last_gc = 0.0

    # --- сервер -----------------------------------------------------------
    def _server(self, sid: str = "public") -> MusicServer:
        scfg = session_server_cfg(self._server_cfg, self._b, sid)
        if self._server_factory is not None:
            return self._server_factory(scfg)
        from .config import server_holder
        return MusicServer(server_holder(scfg))

    # --- цикл -------------------------------------------------------------
    def run_forever(self) -> None:
        self._stop = False
        interval = max(2, int(self._b.poll_interval or 10))
        while not self._stop:
            try:
                self.tick()
            except Exception:
                log.exception("browser fetch tick failed")
            for _ in range(interval):
                if self._stop:
                    break
                time.sleep(1)

    def stop(self) -> None:
        self._stop = True

    def tick(self) -> None:
        if not self._b.multiuser:
            self._tick_session("public")
            return
        for sid in state.list_sessions(self._cfg):
            if sid == "public":
                # Легаси-канал `pi-browser` в мультиюзере не обслуживаем: иначе
                # фетчер вечно гоняет волны для канала без слушателя.
                continue
            try:
                self._tick_session(sid)
            except Exception:
                log.exception("browser fetch tick failed for sid %s", sid)
        self._maybe_gc()

    def _maybe_gc(self) -> None:
        now = time.time()
        if now - self._last_gc < _GC_INTERVAL:
            return
        self._last_gc = now
        try:
            removed = state.gc(self._cfg, self._b.session_ttl_seconds)
            if removed:
                log.info("browser sessions gc: removed %d", removed)
        except Exception:  # noqa: BLE001 — уборка не должна ронять цикл
            log.debug("browser sessions gc failed", exc_info=True)

    def _tick_session(self, sid: str) -> None:
        added = False
        new_wave = False
        request_gone = False
        with self._server(sid) as srv:
            srv.ensure_dir()
            self._sync_known(srv, sid)
            available = [n for n in srv.list_files() if n.lower().endswith(AUDIO_EXT)]
            sig, titles_list = self._read_manifest(srv)
            new_wave = state.set_wave(self._cfg, sig, titles_list, sid=sid)
            added = self._replenish(srv, available, sid)
            request_gone = bool(titles_list) and not srv.exists(self._b.request_name)
        if added or new_wave or request_gone:
            state.set_pending(self._cfg, False, sid=sid)
        self._maybe_request(sid)

    # --- добор ------------------------------------------------------------
    def _replenish(self, srv: MusicServer, available: list[str], sid: str = "public") -> bool:
        target = max(0, int(self._b.list_target))
        queue = state.get_queue(self._cfg, sid)
        need = target - len(queue)
        if need <= 0:
            return False

        server_files = [n for n in available if n.lower().endswith(AUDIO_EXT)]
        _sig, wave_titles, cursor, stall_since = state.wave(self._cfg, sid)
        now = time.time()
        stall_limit = max(1.0, float(self._b.wave_stall_seconds))
        added = False
        present = set(queue)

        while need > 0 and cursor < len(wave_titles):
            title = wave_titles[cursor]
            resolved = self._resolve_title(title, server_files)
            if resolved is None:
                if self._later_file_exists(wave_titles, cursor, server_files):
                    cursor += 1
                    state.advance(self._cfg, 1, sid)
                    stall_since = None
                    continue
                if self._wave_incoming(srv, sid):
                    break
                if not server_files:
                    # Скачивать нечего и волна не едет — пункт недостижим
                    # (напр. транслит в манифесте не совпал с именем файла).
                    # Не ждём зря: пропускаем, чтобы дойти до автозаказа новой волны.
                    cursor += 1
                    state.advance(self._cfg, 1, sid)
                    stall_since = None
                    continue
                if stall_since is None:
                    state.set_stall(self._cfg, now, sid)
                    break
                if now - stall_since < stall_limit:
                    break
                cursor += 1
                state.advance(self._cfg, 1, sid)
                stall_since = None
                continue

            kind, name = resolved
            if name in present:
                cursor += 1
                state.advance(self._cfg, 1, sid)
                stall_since = None
                continue

            if kind == "library":
                ok = state.add_local(self._cfg, name, sid)
            else:
                ok = self._take_from_server(srv, name, sid)
                try:
                    server_files.remove(name)
                except ValueError:
                    pass
            if not ok:
                if name in state.get_queue(self._cfg, sid):
                    present.add(name)
                    cursor += 1
                    state.advance(self._cfg, 1, sid)
                    stall_since = None
                    continue
                state.set_stall(self._cfg, now, sid)
                break

            present.add(name)
            added = True
            need -= 1
            cursor += 1
            state.advance(self._cfg, 1, sid)
            stall_since = None

        # Страховка: сервер пишет в манифест названия транслитом
        # (``Polina Gagarina - The Cuckoo``), а файлы качает с кириллическим
        # именем (``Полина Гагарина - Кукушка``) — сопоставить их нельзя. Но
        # незабранные ``.ogg`` на сервере — это содержимое ТЕКУЩЕЙ волны, поэтому
        # забираем их сами (иначе очередь так и осталась бы пустой).
        if need > 0:
            for name in sorted(server_files):
                if need <= 0:
                    break
                if self._take_from_server(srv, name, sid):
                    added = True
                    need -= 1

        return added

    def _resolve_title(self, title: str, server_files: list[str]):
        want = titles.normalize_title(title)
        if not want:
            return None
        for name in server_files:
            if titles.normalize_title(os.path.splitext(name)[0]) == want:
                return "server", name
        name = self._library_match(title)
        if name:
            return "library", name
        for name in server_files:
            if want in titles.normalize_title(os.path.splitext(name)[0]):
                return "server", name
        return None

    def _later_file_exists(self, wave_titles: list[str], cursor: int, server_files: list[str]) -> bool:
        for title in wave_titles[cursor + 1:]:
            want = titles.normalize_title(title)
            if not want:
                continue
            for name in server_files:
                if want in titles.normalize_title(os.path.splitext(name)[0]):
                    return True
        return False

    def _wave_incoming(self, srv: MusicServer, sid: str = "public") -> bool:
        if state.is_pending(self._cfg, sid):
            return True
        try:
            return srv.exists(self._b.request_name)
        except Exception:  # noqa: BLE001 — сервер внешний
            return False

    def _take_from_server(self, srv: MusicServer, name: str, sid: str = "public") -> bool:
        try:
            srv.download(name, self._cfg.paths.library)
        except Exception:
            log.exception("browser fetch: download failed for %s", name)
            return False
        try:
            srv.delete(name)
        except Exception:
            log.exception("browser fetch: не удалось удалить %s на сервере", name)
        self._maybe_cover(srv, name, sid)
        return state.add_local(self._cfg, name, sid)

    def _maybe_cover(self, srv: MusicServer, audio_name: str, sid: str = "public") -> None:
        cover = os.path.splitext(audio_name)[0] + COVER_EXT
        dest = os.path.join(self._cfg.paths.library, cover)
        try:
            if os.path.exists(dest) or not srv.exists(cover):
                return
            srv.download(cover, self._cfg.paths.library)
            srv.delete(cover)
        except Exception:
            log.debug("browser fetch: обложку %s не забрали", cover, exc_info=True)

    # --- манифест ---------------------------------------------------------
    def _read_manifest(self, srv: MusicServer) -> tuple[str, list[str]]:
        text = srv.read_text(self._b.playlist_name) or ""
        sig = hashlib.sha256(text.encode("utf-8")).hexdigest()
        head = text[:400]
        if "НЕ НАЙДЕНО" in head or "🚫" in head:
            return sig, []
        return sig, [line.strip() for line in text.splitlines() if line.strip()]

    def _library_match(self, title: str) -> str | None:
        want = titles.normalize_title(title)
        if not want:
            return None
        library = self._cfg.paths.library
        if not os.path.isdir(library):
            return None
        names = [
            n for n in sorted(os.listdir(library))
            if n.lower().endswith(AUDIO_EXT) and os.path.isfile(os.path.join(library, n))
        ]
        for name in names:
            if titles.normalize_title(os.path.splitext(name)[0]) == want:
                return name
        for name in names:
            if want in titles.normalize_title(os.path.splitext(name)[0]):
                return name
        return None

    def _library_names(self) -> list[str]:
        library = self._cfg.paths.library
        if not os.path.isdir(library):
            return []
        return sorted(
            os.path.splitext(name)[0]
            for name in os.listdir(library)
            if name.lower().endswith(AUDIO_EXT) and os.path.isfile(os.path.join(library, name))
        )

    def _sync_known(self, srv: MusicServer, sid: str = "public") -> None:
        if not self._b.push_known:
            return
        text = "\n".join(self._library_names())
        sig = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if sig == self._known_sig.get(sid):
            return
        try:
            srv.put_text(self._b.known_name, text)
            self._known_sig[sid] = sig
        except Exception:
            log.exception("browser fetch: не удалось выложить known.txt")

    # --- самопродление ----------------------------------------------------
    def _maybe_request(self, sid: str = "public") -> None:
        now = time.time()
        if now < self._pending_until.get(sid, 0.0):
            return
        if now - self._last_request_at.get(sid, 0.0) < max(1.0, float(self._b.cooldown_seconds)):
            return

        # Сид — первый трек очереди (что слушается/будет слушаться).
        queue = state.get_queue(self._cfg, sid)
        if not queue:
            return
        seed = os.path.splitext(queue[0])[0]
        if not seed:
            return

        threshold = max(0, int(self._b.server_refill_at))
        remaining = len(state.remaining(self._cfg, sid))
        with self._server(sid) as srv:
            files = srv.list_files()
            untaken = sum(1 for n in files if n.lower().endswith(AUDIO_EXT))
            if untaken > threshold:
                return
            if untaken == 0 and remaining > threshold:
                return
            if srv.exists(self._b.request_name):
                return
            srv.put_request(seed)

        self._last_request_at[sid] = now
        self._pending_until[sid] = now + float(self._b.pending_seconds)
        state.set_pending(self._cfg, True, ttl=self._b.pending_seconds, sid=sid)
        log.info("browser autoplay: отправлен запрос-сид %r (sid=%s)", seed, sid)
