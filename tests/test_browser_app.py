"""Тесты отдельного браузерного канала (radio.browser): state, fetcher, webapp."""

from __future__ import annotations

import dataclasses
import io
import json
import logging
import os
import re
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

from radio.browser import state
from radio.browser import export as export_mod
from radio.browser import webapp as webapp_mod
from radio.browser.routes import clientlog as clientlog_routes
from radio.browser.routes import files as files_routes
from radio.browser.routes import library as library_routes
from radio.browser.config import BrowserConfig
from radio.browser import fetcher as fetcher_mod
from radio.browser.fetcher import BrowserFetcher
from radio.browser.webapp import create_app
from radio import library_util
from radio import media_index
from radio import titles as titles_mod


class FakeServer:
    """Fake SFTP-канала: манифест + файлы + приём request.txt."""

    def __init__(self, files=None, manifest=""):
        self.files = dict(files or {})
        self.manifest = manifest
        self.requests: list[str] = []
        self.deleted: list[str] = []
        self.texts: dict[str, str] = {}
        self._put: set[str] = set()
        self.ensured = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def ensure_dir(self):
        self.ensured += 1

    def list_files(self):
        # Реальный ``MusicServer.listdir`` отдаёт ВСЕ файлы папки, включая
        # ``request.txt``/``known.txt`` (см. server_client.list_files).
        names = list(self.files)
        for extra in (*self._put, *self.texts):
            if extra not in names:
                names.append(extra)
        return names

    def read_text(self, name):
        if name == "playlist.txt":
            return self.manifest
        return self.texts.get(name)

    def exists(self, name):
        return name in self.files or name in self._put or name in self.texts

    def put_request(self, text):
        if not text.strip():
            raise ValueError("empty")
        self.requests.append(text)
        self._put.add("request.txt")

    def put_text(self, name, text):
        self.texts[name] = text
        self._put.add(name)

    def download(self, name, dest_dir):
        Path(dest_dir).mkdir(parents=True, exist_ok=True)
        local = Path(dest_dir) / name
        local.write_bytes(self.files.get(name, b"x"))
        return str(local)

    def delete(self, name):
        self.deleted.append(name)
        self.files.pop(name, None)


def _bcfg(remote_dir="/tmp/chan") -> BrowserConfig:
    return BrowserConfig(remote_dir=remote_dir, playlist_handler="stub")


def _scfg(cfg, remote_dir="/tmp/chan"):
    return dataclasses.replace(cfg.music_server, remote_dir=remote_dir)


# --- state ----------------------------------------------------------------

def test_state_queue_ops(cfg):
    assert state.add_local(cfg, "a.ogg") is True
    assert state.add_local(cfg, "a.ogg") is False
    assert state.add_local(cfg, "b.ogg") is True
    assert state.get_queue(cfg) == ["a.ogg", "b.ogg"]
    assert state.move_to_front(cfg, "b.ogg") is True
    assert state.get_queue(cfg) == ["b.ogg", "a.ogg"]
    assert state.remove_items(cfg, ["b.ogg"]) == 1
    assert state.get_queue(cfg) == ["a.ogg"]
    assert state.add_local(cfg, "note.txt") is False


def test_state_wave_and_pending(cfg):
    assert state.set_wave(cfg, "s1", ["A", "B"]) is True
    assert state.set_wave(cfg, "s1", ["A", "B"]) is False  # тот же манифест
    assert state.wave(cfg)[2] == 0
    state.advance(cfg, 1)
    assert state.wave(cfg)[2] == 1
    assert state.remaining(cfg) == ["B"]
    state.set_pending(cfg, True, ttl=100)
    assert state.is_pending(cfg) is True
    state.set_pending(cfg, False)
    assert state.is_pending(cfg) is False


def test_state_seed(cfg):
    assert state.get_seed(cfg) == ""
    state.set_seed(cfg, "Track")
    assert state.get_seed(cfg) == "Track"
    state.set_seed(cfg, "   ")  # пустое значение игнорируем
    assert state.get_seed(cfg) == "Track"


def test_state_download_health_roundtrip_and_partial_update(cfg):
    assert state.get_download_health(cfg) == (None, None)
    state.set_download_health(cfg, "aaa", last_server_ok_ts=111.0)
    # здоровье ГЛОБАЛЬНОЕ: другой sid видит те же значения
    assert state.get_download_health(cfg, "bbb") == (111.0, None)
    state.set_download_health(cfg, "ccc", last_fallback_ts=222.0)
    # частичное обновление сохранило первый ключ
    assert state.get_download_health(cfg, "bbb") == (111.0, 222.0)
    state.set_download_health(cfg, "aaa", last_server_ok_ts=333.0)
    assert state.get_download_health(cfg, "zzz") == (333.0, 222.0)


def test_state_download_health_self_heals_from_sessions(cfg):
    """Нет глобального файла, но есть легаси per-session записи → переносим."""
    data_dir = Path(cfg.paths.data)
    (data_dir / "browser_sessions").mkdir(parents=True, exist_ok=True)
    (data_dir / "browser_sessions" / "old.json").write_text(
        json.dumps({"download_last_server_ok": 42.0}), encoding="utf-8"
    )
    (data_dir / "browser_state.json").write_text(
        json.dumps({"download_last_fallback": 7.0}), encoding="utf-8"
    )
    assert not (data_dir / "download_health.json").exists()

    assert state.get_download_health(cfg, "fresh") == (42.0, 7.0)
    # персистится глобально и виден любому sid
    assert (data_dir / "download_health.json").exists()
    assert state.get_download_health(cfg, "anyone") == (42.0, 7.0)


# --- fetcher --------------------------------------------------------------

def test_fetcher_downloads_manifest_into_queue(cfg):
    server = FakeServer(files={"A.ogg": b"data"}, manifest="A\nB\n")
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)
    f.tick()
    assert state.get_queue(cfg) == ["A.ogg"]
    assert "A.ogg" in server.deleted          # забрали и удалили на сервере
    assert (Path(cfg.paths.library) / "A.ogg").exists()


def test_fetcher_substitutes_from_shared_library(cfg):
    (Path(cfg.paths.library) / "A.ogg").write_bytes(b"x")
    server = FakeServer(files={}, manifest="A\n")
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)
    f.tick()
    assert "A.ogg" in state.get_queue(cfg)
    assert server.deleted == []               # качать нечего - подставили из Библиотеки


def test_fetcher_takes_leftover_files_when_manifest_unmatched(cfg):
    """Сервер пишет в манифест транслит, а файлы качает кириллицей - сопоставить
    нельзя, но файлы той же волны надо забрать (иначе очередь пустеет)."""
    server = FakeServer(
        files={"Полина Гагарина - Кукушка.ogg": b"x", "Би-2 - Молитва.ogg": b"y"},
        manifest="Polina Gagarina - The Cuckoo\nB-2 - Molitva\n",
    )
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)
    f.tick()
    q = state.get_queue(cfg)
    assert len(q) == 2
    assert "Полина Гагарина - Кукушка.ogg" in q
    assert set(server.deleted) == {"Полина Гагарина - Кукушка.ogg", "Би-2 - Молитва.ogg"}
    # Регресс: забор «несовпавшего» файла должен приписываться пункту манифеста и
    # двигать курсор, иначе пункт залипает на stall и очередь остаётся недобранной.
    assert state.wave(cfg)[2] == 2
    assert state.wave(cfg)[3] is None


def test_fetcher_leftover_advances_cursor_and_fills_target(cfg):
    """Манифест со смешанными пунктами: часть - из Библиотеки, один скачан сервером
    под несовпадающим (локализованным) именем. Курсор не должен застревать, а очередь
    должна дойти до ``list_target`` за один такт."""
    for stem in ("A", "C", "D"):
        (Path(cfg.paths.library) / f"{stem}.ogg").write_bytes(b"x")
    server = FakeServer(files={"B_X.ogg": b"x"}, manifest="A\nB English\nC\nD\n")
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)

    f.tick()
    assert state.get_queue(cfg) == ["A.ogg", "B_X.ogg", "C.ogg"]
    assert state.wave(cfg)[2] == 3          # курсор прошёл и «B English», и хвост
    assert state.wave(cfg)[3] is None        # stall снят
    assert "B_X.ogg" in server.deleted       # файл забрали с сервера


def test_fetcher_does_not_steal_file_needed_by_later_slot(cfg):
    """Незабранный файл, совпадающий с ПОСЛЕДУЮЩИМ пунктом, нельзя приписывать
    текущему - иначе последующий пункт останется без файла."""
    server = FakeServer(files={"B.ogg": b"x"}, manifest="A English\nB\n")
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)

    f.tick()
    assert state.get_queue(cfg) == ["B.ogg"]
    assert state.wave(cfg)[2] == 2          # «A English» пропущен, затем B взят


def test_fetcher_waits_fresh_wave_then_skips_unreachable(cfg, monkeypatch):
    """Пустой сервер: свежую волну НЕ выжигаем сразу (сервер может ещё качать),
    но после окна wave_stall_seconds пустой манифест пропускаем разом."""
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    bcfg = _bcfg()
    server = FakeServer(files={}, manifest="X\nY\nZ\n")
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)

    f.tick()
    assert state.wave(cfg)[2] == 0            # свежую волну не пропускаем

    t[0] += bcfg.wave_stall_seconds + 1
    f.tick()
    assert state.wave(cfg)[2] == 3            # пусто - пропускаем весь хвост разом


def test_fetcher_autoplay_requests_when_empty(cfg):
    state.set_queue(cfg, ["seed.ogg"])
    state.set_wave(cfg, "s", ["seed"])        # волна исчерпана
    server = FakeServer(files={}, manifest="seed\n")
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)
    f._fetcher("public")._maybe_request()
    assert server.requests == ["seed"]


def test_fetcher_autoplay_seed_strips_catalogue_path(cfg):
    """Сид из relpath-ключа - только имя трека, без пути каталога.

    Регресс (31.10.2026): ключи очереди стали relpath'ами внутри корня, а сид
    брался как ``splitext(queue[0])[0]`` - в запрос уходил весь путь
    («music things music yandexmusic …»), и сервер возвращал случайные минусовки.
    Манифеста нет - сид берётся из головы очереди (см. ``_tail_seed``).
    """
    key = "music_things/music/YandexMusic/Party Tyme Karaoke - Señorita.mp3"
    state.set_queue(cfg, [key])
    server = FakeServer(files={}, manifest="")
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)

    f._fetcher("public")._maybe_request()

    assert server.requests == ["Party Tyme Karaoke Señorita"]


def test_fetcher_autoplay_seed_from_remembered_key(cfg):
    """Пустая очередь: запомненный сид-ключ тоже обрезается до имени."""
    state.set_queue(cfg, [])
    state.set_seed(cfg, "dir/sub/Artist - Song.ogg")
    server = FakeServer(files={}, manifest="")
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)

    f._fetcher("public")._maybe_request()

    assert server.requests == ["Artist Song"]


def test_fetcher_autoplay_waits_while_wave_not_exhausted(cfg):
    """На сервере 1 незабранный файл, но волна ещё не пройдена - новую не заказываем.

    Регресс: раньше условие порога проверяло ``remaining`` только при ``untaken == 0``,
    поэтому один оставшийся файл (сервер ещё качал свежую волну) запускал лишний
    заказ - «Загружаю волну» висело при полном буфере, а текущая волна заменялась.
    """
    state.set_queue(cfg, ["seed.ogg"])
    state.set_wave(cfg, "s", ["A", "B", "C", "D", "E", "F"])
    server = FakeServer(files={"leftover.ogg": b"x"}, manifest="A\nB\nC\nD\nE\nF\n")
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)
    f._fetcher("public")._maybe_request()
    assert server.requests == []


def test_fetcher_does_not_order_while_server_file_left(cfg):
    """Последний незабранный файл сервера: новую волну НЕ заказываем.

    Регресс: раньше заказ шёл, пока на сервере был 1 файл (порог
    ``server_refill_at``), а сервер при новой пачке СТИРАЕТ старые файлы -
    последний трек исчезал, не попав ни в очередь, ни в Библиотеку.
    """
    state.set_queue(cfg, ["seed.ogg"])
    state.set_wave(cfg, "s", ["seed"])          # волна исчерпана
    state.advance(cfg, 1)
    assert state.remaining(cfg) == []
    server = FakeServer(files={"last.ogg": b"x"}, manifest="seed\n")
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)
    f._fetcher("public")._maybe_request()
    assert server.requests == []


def test_fetcher_resets_throttle_when_wave_arrives(cfg, monkeypatch):
    """Регресс: после выдачи волны внутренние гейты самопродления снимаются.

    Иначе сессия ещё ждёт ``pending_until`` (pending_seconds) / ``cooldown`` и
    залипает на последнем треке или заглушке, хотя сервер уже свободен.
    """
    import radio.browser.fetcher as bf

    t = [1_000_000.0]
    monkeypatch.setattr(bf.time, "time", lambda: t[0])
    state.set_queue(cfg, [])
    state.set_seed(cfg, "X")
    server = FakeServer(files={})
    bcfg = dataclasses.replace(_bcfg(), list_target=1)
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)
    fe = f._fetcher("public")

    fe._maybe_request()
    assert server.requests == ["X"]
    assert fe._pending_until > t[0]

    # Волна пришла (манифест + 1 файл сервера + 2 трека из Библиотеки),
    # сервер скушал request.txt. Добор её НЕ исчерпывает (остаток > порога).
    for stem in ("Y", "Z"):
        (Path(cfg.paths.library) / f"{stem}.ogg").write_bytes(b"x")
    server.manifest = "X\nY\nZ\n"
    server.files["X.ogg"] = b"x"
    server._put.discard("request.txt")
    f.tick()                                   # non-multiuser → public
    assert state.get_queue(cfg) == ["X.ogg"]
    assert state.remaining(cfg) == ["Y", "Z"]
    assert fe._pending_until == 0.0
    assert fe._last_request_at == 0.0

    # Волна выедена, сервер пуст - заказ уходит сразу (без паузы 300с).
    # Сид - ПОСЛЕДНИЙ пункт манифеста (``Z``), а не голова очереди.
    server.files.clear()
    server.manifest = ""
    state.advance(cfg, 2)
    fe._maybe_request()
    assert server.requests == ["X", "Z"]


def test_fetcher_autoplay_uses_remembered_seed_when_queue_empty(cfg):
    """Очередь проиграна в ноль и манифеста нет - заказываем по запомненному сиду.

    Регресс: без сида из очереди автопродление молчало и канал залипал на заглушке.
    Если манифест есть, сид берётся из его последнего пункта (``_tail_seed``) -
    запомненный трек нужен, когда волны уже нет (рестарт/GC сессии).
    """
    state.set_queue(cfg, [])
    state.set_seed(cfg, "Last Played")
    server = FakeServer(files={})
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)
    f._fetcher("public")._maybe_request()
    assert server.requests == ["Last Played"]


def test_fetcher_records_seed_on_add(cfg):
    """Каждый добавленный в очередь трек запоминается как сид."""
    server = FakeServer(files={"A.ogg": b"x"}, manifest="A\n")
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)
    f.tick()
    assert state.get_seed(cfg) == "A"


def _stalled_server():
    """Сервер, который не смог скачать волну: манифест есть, файлов нет,
    ``request.txt`` остался (сервер удаляет его только при успехе)."""
    srv = FakeServer(files={}, manifest="X\nY\nZ\n")
    srv.put_request("seed")
    return srv


def test_fetcher_falls_back_to_library_when_wave_stalled(cfg, monkeypatch):
    """Волна не доставлена (bot-check): через wave_stall_seconds ставим локальную
    волну, а следующий такт добирает буфер из Библиотеки в её порядке."""
    import radio.browser.fetcher as bf

    t = [1_000_000.0]
    monkeypatch.setattr(bf.time, "time", lambda: t[0])
    lib_names = {f"L{i}.ogg" for i in range(1, 7)}   # ровно 6 -> local_wave_size
    for name in lib_names:
        (Path(cfg.paths.library) / name).write_bytes(b"x")
    bcfg = _bcfg()
    server = _stalled_server()
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)

    f.tick()                                   # окно ожидания - ещё не добираем
    assert state.get_queue(cfg) == []
    assert not state.wave(cfg)[0].startswith("local:")

    t[0] += bcfg.wave_stall_seconds + 1
    f.tick()                                   # такт УСТАНОВКИ локальной волны
    sig, wave_titles, cursor, _stall = state.wave(cfg)
    assert sig.startswith("local:")            # синтетический манифест
    assert len(wave_titles) == bcfg.local_wave_size == 6
    assert cursor == 0                         # ещё не потребляли
    assert state.get_queue(cfg) == []          # install-такт очередь не заполняет

    f.tick()                                   # следующий такт - добор до target
    q = state.get_queue(cfg)
    assert len(q) == bcfg.list_target          # ровно до list_target
    assert len(set(q)) == len(q)               # без дублей
    assert set(q).issubset(lib_names)          # source - только локальная Библиотека


def test_incoming_request_timeout_skips_wave(cfg, monkeypatch):
    """Залежавшийся ``request.txt`` не должен стопорить волну навсегда.

    Регресс: раньше ``_wave_incoming`` (True лишь из-за наличия ``request.txt``)
    давал безусловный ``break`` - курсор не доходил до конца, новый заказ не шёл,
    буфер вечно висел пустым. После ``wave_stall_seconds`` пункты пропускаются
    разом (пустой сервер), курсор доходит до конца, добор идёт из Библиотеки.
    """
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    lib_names = {f"L{i}.ogg" for i in range(1, 7)}   # 6 -> полная локальная волна
    for name in lib_names:
        (Path(cfg.paths.library) / name).write_bytes(b"x")
    bcfg = dataclasses.replace(_bcfg(), wave_stall_seconds=10.0)
    server = FakeServer(files={}, manifest="U1\nU2\nU3\nU4\nU5\nU6\n")
    server.put_request("seed")                        # залежавшийся «входящий» запрос
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)

    f.tick()                                         # окно ожидания - ещё не пропускаем
    assert state.wave(cfg)[2] == 0
    assert len(state.remaining(cfg)) == 6

    t[0] += bcfg.wave_stall_seconds + 1
    f.tick()                                         # таймаут -> локальная волна
    sig, wave_titles, cursor, _stall = state.wave(cfg)
    assert sig.startswith("local:")                  # синтетический манифест
    assert cursor == 0
    assert state.remaining(cfg) == wave_titles       # remaining = 6 локальных заголовков
    assert len(state.remaining(cfg)) == 6

    f.tick()                                         # следующий такт - добор
    q = state.get_queue(cfg)
    assert len(q) == bcfg.list_target                # библиотечный fallback заполнил
    assert set(q).issubset(lib_names)


def test_incoming_cleared_before_timeout_waits(cfg, monkeypatch):
    """Если ``request.txt`` исчез/файлы приехали до таймаута - ждём, без пропуска.

    Порядок манифеста сохраняется: пункты забираются с сервера по порядку.
    """
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    server = _stalled_server()                       # файлов нет + request.txt
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)

    f.tick()                                         # взводим окно ожидания
    assert state.get_queue(cfg) == []

    # До таймаута запрос скушен и файлы приехали - ждём, не пропускаем пункты.
    t[0] += _bcfg().wave_stall_seconds / 2
    server._put.discard("request.txt")
    server.files.update({"X.ogg": b"x", "Y.ogg": b"y", "Z.ogg": b"z"})
    f.tick()

    assert state.get_queue(cfg) == ["X.ogg", "Y.ogg", "Z.ogg"]   # порядок сохранён
    assert state.remaining(cfg) == []


def test_churning_manifest_still_falls_back(cfg, monkeypatch):
    """Застрявший сервер переписывает ``playlist.txt`` (новый sig без файлов) -
    это НЕ новая волна: таймер «голодания» НЕ сбрасывается на каждом чурне, и
    после ``wave_stall_seconds`` буфер добирается из Библиотеки.

    Регресс: ``_set_wave`` обнулял ``_starve_since`` на любом изменении sig,
    поэтому таймер не успевал истечь и fallback был недостижим (E1).
    """
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    for name in ("Head.ogg", "L1.ogg", "L2.ogg", "L3.ogg", "L4.ogg", "L5.ogg"):
        (Path(cfg.paths.library) / name).write_bytes(b"x")
    bcfg = dataclasses.replace(
        _bcfg(), wave_stall_seconds=60.0, local_wave_fast_churn=0
    )
    server = FakeServer(files={}, manifest="Head\nA1\nA2\n")
    server.put_request("чужой")                      # залежавшийся request.txt
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)

    f.tick()
    assert state.get_queue(cfg) == ["Head.ogg"]      # реальный трек забран

    # Внутри окна сервер дважды переписал манифест - преждевременного добора нет.
    t[0] += bcfg.wave_stall_seconds / 2 + 1
    server.manifest = "Head\nA1b\nA2b\n"
    f.tick()
    server.manifest = "Head\nA1c\nA2c\n"
    f.tick()
    assert state.get_queue(cfg) == ["Head.ogg"]      # окно ещё не истекло

    # Окно истекло - фиксируется «бан» и ставится локальная волна (сид = Head).
    t[0] = 1_000_000.0 + bcfg.wave_stall_seconds + 1
    server.manifest = "Head\nA1d\nA2d\n"
    f.tick()                                         # такт установки локальной волны
    sig, wave_titles, cursor, _stall = state.wave(cfg)
    assert sig.startswith("local:")
    assert cursor == 0
    assert state.get_queue(cfg) == ["Head.ogg"]      # install-такт очередь не трогает

    # Следующий такт - добор СТРОГО в порядке локальной волны (не случайный L*).
    f.tick()
    q = state.get_queue(cfg)
    assert len(q) == bcfg.list_target
    assert q[0] == "Head.ogg"
    assert [library_util.basename_no_ext(n) for n in q[1:]] == wave_titles[1:3]


def test_stale_request_overwritten_by_seed_after_stall(cfg, monkeypatch):
    """После истечения окна «голодания» заказ-сид перезаписывает залежавшийся
    ``request.txt``, даже если манифест ещё «не исчерпан».

    ``fallback_to_library=False``: добор не помогает, но таймер обязан дожить до
    окна (E1) и разрешить перевыставить заказ (E4).
    """
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    bcfg = dataclasses.replace(
        _bcfg(), wave_stall_seconds=20.0, fallback_to_library=False
    )
    state.set_seed(cfg, "MySeed")
    server = FakeServer(files={}, manifest="Head\nA1\nA2\n")
    server.put_request("Ева власова")                # чужой/залежавшийся запрос
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)

    f.tick()
    assert server.requests == ["Ева власова"]

    # Половина окна: чурн не должен сбрасывать таймер и слать новый заказ.
    t[0] += 11.0
    server.manifest = "Head\nA1b\nA2b\n"
    f.tick()
    assert server.requests == ["Ева власова"]

    # Окно истекло (суммарно > 20с) - перевыставляем заказ поверх stale request.
    # Сид - последний пункт манифеста (``A2c``): продолжение строится от конца
    # плейлиста, а не от запомненного трека (``_tail_seed``).
    t[0] += 11.0
    server.manifest = "Head\nA1c\nA2c\n"
    f.tick()
    assert server.requests == ["Ева власова", "A2c"]
    assert state.get_queue(cfg) == []


def test_churn_then_real_delivery_resumes(cfg, monkeypatch):
    """Чурн без файлов не «портит» таймер: как только сервер реально отдаёт
    ``.ogg`` (запрос скушен), добор не подменяет, а таймер снимается."""
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    for name in ("Head.ogg", "L1.ogg", "L2.ogg", "L3.ogg", "L4.ogg", "L5.ogg"):
        (Path(cfg.paths.library) / name).write_bytes(b"x")
    bcfg = dataclasses.replace(_bcfg(), wave_stall_seconds=60.0)
    server = FakeServer(files={}, manifest="Head\nA1\nA2\n")
    server.put_request("чужой")
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)

    f.tick()
    assert state.get_queue(cfg) == ["Head.ogg"]

    # До окна: чужой запрос скушен, приехал реальный .ogg под новым манифестом.
    t[0] += bcfg.wave_stall_seconds / 2 + 1
    server._put.discard("request.txt")
    server.files["B.ogg"] = b"x"
    server.manifest = "Head\nB\n"
    f.tick()

    assert state.get_queue(cfg) == ["Head.ogg", "B.ogg"]
    assert f._fetcher("public")._starve_since is None


def test_fetcher_normal_delivery_skips_library_fallback(cfg):
    """Сервер отдал файл: очередь не разбавляется локальными треками."""
    for i in range(1, 6):
        (Path(cfg.paths.library) / f"L{i}.ogg").write_bytes(b"x")
    server = FakeServer(files={"A.ogg": b"x"}, manifest="A\n")
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)

    f.tick()
    assert state.get_queue(cfg) == ["A.ogg"]   # только серверный, без добора
    assert "A.ogg" in server.deleted


def test_wave_fetcher_base_fallback_is_noop(cfg):
    """База (8081) не заполняет из Библиотеки - хук по умолчанию ничего не делает."""
    from radio.wave_fetcher import WaveFetcher

    w = WaveFetcher(cfg)
    assert w._fallback_fill(FakeServer(), 3) == 0


def test_fetcher_fallback_disabled_by_flag(cfg, monkeypatch):
    """``fallback_to_library=false`` полностью отключает добор из Библиотеки."""
    import radio.browser.fetcher as bf

    t = [1_000_000.0]
    monkeypatch.setattr(bf.time, "time", lambda: t[0])
    for i in range(1, 4):
        (Path(cfg.paths.library) / f"L{i}.ogg").write_bytes(b"x")
    bcfg = dataclasses.replace(_bcfg(), fallback_to_library=False)
    server = _stalled_server()
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)

    f.tick()
    t[0] += bcfg.wave_stall_seconds + 1
    f.tick()
    assert state.get_queue(cfg) == []


# --- синтетическая «локальная волна» (бан сервера) ------------------------

def _blocked_server(manifest="S1\nS2\n"):
    """«Забаненный» сервер: манифест есть, ``.ogg`` нет, ``request.txt`` не скушен."""
    srv = FakeServer(files={}, manifest=manifest)
    srv.put_request("чужой")
    return srv


def test_local_wave_parity_manifest_shape(cfg, monkeypatch):
    """Локальная волна хранится в ТОМ ЖЕ формате, что серверная (sig/titles/cursor)."""
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    for i in range(1, 7):
        (Path(cfg.paths.library) / f"L{i}.ogg").write_bytes(b"x")
    bcfg = dataclasses.replace(_bcfg(), wave_stall_seconds=10.0)
    server = _blocked_server()
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)
    f.tick()
    t[0] += bcfg.wave_stall_seconds + 1
    f.tick()

    sig, wave_titles, cursor, stall = state.wave(cfg)
    assert sig.startswith("local:")
    assert isinstance(wave_titles, list) and len(wave_titles) == bcfg.local_wave_size
    assert cursor == 0 and stall is None
    for title in wave_titles:
        assert not title.endswith(".ogg")
        assert "/" not in title and "\\" not in title
        assert titles_mod.normalize_title(title)     # непустые/резолвимые


def test_local_wave_tail_renders_like_server_wave(cfg, monkeypatch):
    """Хвост локальной волны рендерится как серверный: state=wave, removable=False,
    title=clean_display(stem), source=disk, никаких новых JSON-полей."""
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    for i in range(1, 7):
        (Path(cfg.paths.library) / f"L{i}.ogg").write_bytes(b"x")
    bcfg = dataclasses.replace(_bcfg(), wave_stall_seconds=10.0)
    server = _blocked_server()
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)
    f.tick()
    t[0] += bcfg.wave_stall_seconds + 1
    f.tick()
    _sig, wave_titles, _cursor, _stall = state.wave(cfg)

    client = _client(cfg, server)
    data = client.get("/api/browser/queue").get_json()
    wave_items = [it for it in data["items"] if it.get("state") == "wave"]
    assert [it["title"] for it in wave_items] == [
        titles_mod.clean_display(x) for x in wave_titles
    ]
    for it in wave_items:
        assert it["removable"] is False
        assert it["source"] == "disk"
        assert set(it.keys()) == {
            "id", "title", "subtitle", "duration", "state", "source", "removable",
        }


def test_local_wave_seed_is_front(cfg, monkeypatch):
    """Сид = queue[0] (или запомненный) встаёт головой; стухший сид отбрасывается."""
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    for name in ("Head.ogg", "L1.ogg", "L2.ogg", "L3.ogg", "L4.ogg", "L5.ogg"):
        (Path(cfg.paths.library) / name).write_bytes(b"x")
    server = _blocked_server()
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)
    fe = f._fetcher("public")

    # queue[0] как сид
    state.set_queue(cfg, ["Head.ogg"])
    assert fe._ensure_local_wave() is True
    assert state.wave(cfg)[1][0] == "Head"

    # пустая очередь + запомненный сид
    t[0] += 1
    state.set_queue(cfg, [])
    state.set_seed(cfg, "Head")
    assert fe._ensure_local_wave() is True
    assert state.wave(cfg)[1][0] == "Head"

    # стухший сид не из пула -> голова без него, установка успешна
    t[0] += 1
    state.set_queue(cfg, [])
    state.set_seed(cfg, "Несуществующий")
    assert fe._ensure_local_wave() is True
    wave_titles = state.wave(cfg)[1]
    assert "Несуществующий" not in wave_titles
    assert wave_titles and wave_titles[0] != "Несуществующий"


def test_noisy_stem_normalizes_nonempty_and_resolvable(cfg, monkeypatch):
    """Стемы вида «@канал …»/эмодзи больше НЕ обнуляются (непустой фолбэк) и
    резолвятся в свой файл - иначе пункт волны пропускался и очередь пустела."""
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    (Path(cfg.paths.library) / "@канал - трек.ogg").write_bytes(b"x")
    for i in range(1, 7):
        (Path(cfg.paths.library) / f"L{i}.ogg").write_bytes(b"x")
    server = _blocked_server()
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)
    fe = f._fetcher("public")

    assert titles_mod.normalize_title("@канал - трек") == "канал трек"   # не пусто
    assert fe._resolve_title("@канал - трек", []) == ("library", "@канал - трек.ogg")

    assert fe._ensure_local_wave() is True
    wave_titles = state.wave(cfg)[1]
    assert all(titles_mod.normalize_title(x) for x in wave_titles)


def test_local_wave_dedups_by_normalized_title(cfg, monkeypatch):
    """Дедуп по НОРМАЛИЗОВАННОМУ названию: «(2020 Remaster)» не создаёт дубль."""
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    (Path(cfg.paths.library) / "Song.ogg").write_bytes(b"x")
    (Path(cfg.paths.library) / "Song (2020 Remaster).ogg").write_bytes(b"x")
    for i in range(1, 5):
        (Path(cfg.paths.library) / f"L{i}.ogg").write_bytes(b"x")
    server = _blocked_server()
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)
    fe = f._fetcher("public")

    assert fe._ensure_local_wave() is True
    wave_titles = state.wave(cfg)[1]
    assert sum(1 for x in wave_titles if titles_mod.normalize_title(x) == "song") <= 1


def test_local_wave_uses_merged_ssd_pool(cfg, tmp_path, monkeypatch):
    """SSD-only стемы участвуют в пуле локальной волны (SSD-first + SD)."""
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    arc = tmp_path / "archive"
    arc.mkdir()
    for i in range(1, 7):
        (arc / f"S{i}.ogg").write_bytes(b"x")
    bcfg = dataclasses.replace(_bcfg(), archive_dir=str(arc))
    server = _blocked_server()
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)
    fe = f._fetcher("public")

    assert fe._ensure_local_wave() is True
    wave_titles = state.wave(cfg)[1]
    assert wave_titles
    assert set(wave_titles).issubset({f"S{i}" for i in range(1, 7)})


def test_local_wave_dedup_against_queue(cfg, monkeypatch):
    """Треки из очереди (кроме сида-головы) в хвост волны не дублируются."""
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    for i in range(1, 7):
        (Path(cfg.paths.library) / f"L{i}.ogg").write_bytes(b"x")
    server = _blocked_server()
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)
    fe = f._fetcher("public")

    state.set_queue(cfg, ["L1.ogg", "L2.ogg"])
    assert fe._ensure_local_wave() is True
    wave_titles = state.wave(cfg)[1]
    assert wave_titles[0] == "L1"              # сид = queue[0]
    assert "L2" not in wave_titles             # queue-трек не дублируется
    assert len(wave_titles) == len(set(wave_titles))


def test_local_wave_survives_manifest_churn(cfg, monkeypatch):
    """Локальная волна не вытесняется чурном серверного манифеста без файлов."""
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    for i in range(1, 7):
        (Path(cfg.paths.library) / f"L{i}.ogg").write_bytes(b"x")
    bcfg = dataclasses.replace(_bcfg(), wave_stall_seconds=60.0)
    server = _blocked_server(manifest="S1\nS2\n")
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)
    f.tick()
    t[0] += bcfg.wave_stall_seconds + 1
    f.tick()                                   # install
    assert state.wave(cfg)[0].startswith("local:")
    f.tick()                                   # заполняем буфер (курсор идёт вперёд)
    assert len(state.get_queue(cfg)) == bcfg.list_target
    frozen = state.wave(cfg)                   # (sig, titles, cursor, stall)

    server.manifest = "S1b\nS2b\n"
    f.tick()
    server.manifest = "S1c\nS2c\n"
    f.tick()
    assert state.wave(cfg) == frozen           # чурн не вытеснил локальную волну
    assert frozen[0].startswith("local:")


def test_local_wave_reverts_on_files(cfg, monkeypatch):
    """Первый серверный ``.ogg`` под новым манифестом возвращает серверную волну."""
    import hashlib
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    for name in ("Head.ogg", "L1.ogg", "L2.ogg", "L3.ogg", "L4.ogg", "L5.ogg"):
        (Path(cfg.paths.library) / name).write_bytes(b"x")
    bcfg = dataclasses.replace(_bcfg(), wave_stall_seconds=60.0)
    server = FakeServer(files={}, manifest="Head\nA1\nA2\n")
    server.put_request("чужой")
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)
    f.tick()
    assert state.get_queue(cfg) == ["Head.ogg"]
    t[0] += bcfg.wave_stall_seconds + 1
    f.tick()                                   # install local wave
    assert state.wave(cfg)[0].startswith("local:")

    server.manifest = "Head\nB\n"
    server.files["B.ogg"] = b"x"
    server._put.discard("request.txt")
    f.tick()

    sig, _wave_titles, _cursor, _stall = state.wave(cfg)
    assert not sig.startswith("local:")
    assert sig == hashlib.sha256(server.manifest.encode("utf-8")).hexdigest()
    q = state.get_queue(cfg)
    assert q == ["Head.ogg", "B.ogg"]          # порядок серверного манифеста
    assert len(q) == len(set(q))               # без дублей (Head не задвоен)


def test_local_wave_rotation_immediate_when_exhausted(cfg, monkeypatch):
    """Исчерпанная локальная волна ротируется БЕЗ ожидания wave_stall_seconds."""
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    for i in range(1, 7):
        (Path(cfg.paths.library) / f"L{i}.ogg").write_bytes(b"x")
    bcfg = dataclasses.replace(_bcfg(), wave_stall_seconds=60.0)
    server = _blocked_server()
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)
    f.tick()
    t[0] += bcfg.wave_stall_seconds + 1
    f.tick()                                   # install
    f.tick()                                   # fill (cursor 3)
    state.remove_items(cfg, list(state.get_queue(cfg)))
    f.tick()                                   # cursor -> 6 (волна исчерпана)
    assert state.wave(cfg)[2] == 6

    state.remove_items(cfg, list(state.get_queue(cfg)))
    old_sig = state.wave(cfg)[0]
    t[0] += 1                                  # гарантируем новый sig (окно НЕ ждём)
    f.tick()                                   # A: немедленная ротация
    new_sig, _titles_after, cursor_after, _ = state.wave(cfg)
    assert new_sig.startswith("local:") and new_sig != old_sig
    assert cursor_after == 0
    assert state.get_queue(cfg) == []          # install-такт не заполняет
    f.tick()                                   # следующий такт - refill
    assert len(state.get_queue(cfg)) == bcfg.list_target


def test_local_wave_short_library_cycles(cfg, monkeypatch):
    """Короткий пул (3 уникальных) -> волна из 3 пунктов, ротация работает."""
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    for i in range(1, 4):
        (Path(cfg.paths.library) / f"L{i}.ogg").write_bytes(b"x")
    bcfg = dataclasses.replace(_bcfg(), wave_stall_seconds=10.0, list_target=2)
    server = _blocked_server()
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)
    f.tick()
    t[0] += bcfg.wave_stall_seconds + 1
    f.tick()                                   # install
    sig0, titles0, _cursor0, _ = state.wave(cfg)
    assert sig0.startswith("local:")
    assert len(titles0) == 3                   # min(size, unique) = 3
    f.tick()                                   # fill -> queue 2
    assert len(state.get_queue(cfg)) == 2

    state.remove_items(cfg, list(state.get_queue(cfg)))
    state.advance(cfg, 3)                      # волна исчерпана
    t[0] += 1
    f.tick()                                   # ротация короткого пула
    sig1, titles1, _cursor1, _ = state.wave(cfg)
    assert sig1.startswith("local:") and sig1 != sig0
    assert len(titles1) == 3
    f.tick()
    assert len(state.get_queue(cfg)) == 2


def test_local_wave_empty_pool_no_thrash(cfg, monkeypatch):
    """Пустой пул «прочих» (все стемы уже в очереди) -> seed-only волну НЕ ставим."""
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    (Path(cfg.paths.library) / "L1.ogg").write_bytes(b"x")
    bcfg = dataclasses.replace(_bcfg(), wave_stall_seconds=20.0)
    state.set_queue(cfg, ["L1.ogg"])
    server = _blocked_server()
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)
    fe = f._fetcher("public")

    f.tick()
    assert fe._starve_since is not None        # таймер взведён, локальной волны нет
    assert not state.wave(cfg)[0].startswith("local:")
    sig_before = state.wave(cfg)[0]

    t[0] += bcfg.wave_stall_seconds + 1
    f.tick()                                   # пул пуст -> без локальной волны
    assert not state.wave(cfg)[0].startswith("local:")
    assert state.wave(cfg)[0] == sig_before    # sig не менялся (нет тряски)

    t[0] += 1
    f.tick()
    t[0] += 1
    f.tick()
    assert not state.wave(cfg)[0].startswith("local:")
    # E4 перевыставил сид ровно один раз; сид - последний пункт манифеста.
    assert server.requests == ["чужой", state.wave(cfg)[1][-1]]


def test_local_wave_restart_resilient(cfg, monkeypatch):
    """После рестарта фетчера локальная волна сохраняется (маркер - ``local:`` sig)."""
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    for i in range(1, 7):
        (Path(cfg.paths.library) / f"L{i}.ogg").write_bytes(b"x")
    bcfg = dataclasses.replace(_bcfg(), wave_stall_seconds=10.0)
    server = _blocked_server()
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)
    f.tick()
    t[0] += bcfg.wave_stall_seconds + 1
    f.tick()                                   # install
    frozen = state.wave(cfg)

    server.manifest = "N1\nN2\n"               # чурн: новый серверный sig без файлов
    f2 = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)
    f2.tick()                                  # свежий RAM-стейт, тот же state-dir
    sig, wave_titles, _cursor, _stall = state.wave(cfg)
    assert sig == frozen[0] and sig.startswith("local:")
    assert wave_titles == frozen[1]


def test_local_wave_kill_switches(cfg, monkeypatch):
    """``local_wave=false`` -> синтетики нет, работает старый добор из Библиотеки."""
    import radio.browser.fetcher as bf

    t = [1_000_000.0]
    monkeypatch.setattr(bf.time, "time", lambda: t[0])
    lib_names = {f"L{i}.ogg" for i in range(1, 7)}
    for name in lib_names:
        (Path(cfg.paths.library) / name).write_bytes(b"x")
    bcfg = dataclasses.replace(_bcfg(), local_wave=False)
    server = _stalled_server()
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)

    f.tick()
    t[0] += bcfg.wave_stall_seconds + 1
    f.tick()
    assert not state.wave(cfg)[0].startswith("local:")   # синтетика выключена
    q = state.get_queue(cfg)
    assert len(q) == bcfg.list_target
    assert set(q).issubset(lib_names)


def test_maybe_request_gates_during_local_wave(cfg, monkeypatch):
    """Активная локальная волна заказ не шлёт; при «голодании» E4 шлёт сид один раз."""
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    for i in range(1, 7):
        (Path(cfg.paths.library) / f"L{i}.ogg").write_bytes(b"x")
    bcfg = _bcfg()
    server = _blocked_server()
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)
    fe = f._fetcher("public")
    state.set_seed(cfg, "L1")
    assert fe._ensure_local_wave() is True
    fe._starve_since = None
    assert state.wave(cfg)[0].startswith("local:")

    # Активная (не исчерпанная) локальная волна: remaining > порога -> тишина.
    fe._maybe_request()
    fe._maybe_request()
    assert server.requests == ["чужой"]

    # Исчерпали + «голодание»: E4 перевыставляет сид ровно один раз.
    # Сид - последний пункт локальной волны (``_tail_seed``).
    state.advance(cfg, 6)
    tail = state.wave(cfg)[1][-1]
    fe._starve_since = t[0] - bcfg.wave_stall_seconds - 1
    fe._maybe_request()
    assert server.requests == ["чужой", tail]
    fe._maybe_request()                        # pending-гейт: без повтора
    assert server.requests == ["чужой", tail]


def test_local_wave_all_formats_install_and_resolve(cfg, monkeypatch):
    """Локальная волна тянет ВСЕ форматы; каждый титул резолвится в свой файл."""
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    for name in ("A.ogg", "B.mp3", "C.flac", "D.ogg", "E.mp3", "F.flac"):
        (Path(cfg.paths.library) / name).write_bytes(b"x")
    bcfg = dataclasses.replace(_bcfg(), wave_stall_seconds=10.0)
    server = _blocked_server()
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)
    fe = f._fetcher("public")
    f.tick()
    t[0] += bcfg.wave_stall_seconds + 1
    f.tick()

    sig, wave_titles, _cursor, _stall = state.wave(cfg)
    assert sig.startswith("local:")
    assert len(wave_titles) == 6
    exts: set[str] = set()
    for title in wave_titles:
        hit = fe._resolve_title(title, [])
        assert hit is not None, title
        kind, name = hit
        assert kind == "library"
        assert library_util.basename_no_ext(name) == title
        exts.add(os.path.splitext(name)[1].lower())
    assert exts == {".ogg", ".mp3", ".flac"}


def test_local_wave_next_tick_no_crawl(cfg, monkeypatch):
    """mp3/flac-пул: следующий такт добирает буфер сразу, без окна на каждый формат."""
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    for name in ("Seed.ogg", "M1.mp3", "M2.mp3", "M3.flac", "M4.flac", "M5.mp3"):
        (Path(cfg.paths.library) / name).write_bytes(b"x")
    bcfg = dataclasses.replace(_bcfg(), wave_stall_seconds=10.0, list_target=3)
    state.set_queue(cfg, ["Seed.ogg"])           # сид - единственный ogg
    server = _blocked_server()
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)
    f.tick()
    t[0] += bcfg.wave_stall_seconds + 1
    f.tick()                                     # install (окно оплачено)
    assert state.wave(cfg)[0].startswith("local:")

    f.tick()                                     # часы НЕ двигаем
    q = state.get_queue(cfg)
    assert len(q) == bcfg.list_target
    assert any(os.path.splitext(n)[1].lower() in (".mp3", ".flac") for n in q)
    assert state.wave(cfg)[2] == 3               # курсор прошёл 3 пункта


def test_resolve_title_prefers_exact_real_server_name(cfg, monkeypatch):
    """Манифест несёт РЕАЛЬНОЕ имя файла: пункт матчится точным именем раньше
    нормализованных тиров (иначе «Song.ogg» мог приклеиться к «Song Live.ogg»,
    у которого тот же нормализованный ключ «song»)."""
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    server = FakeServer(files={}, manifest="")
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)
    fe = f._fetcher("public")

    files = ["Song Live.ogg", "Song.ogg"]
    # С расширением: норм-тир по расширению не совпал бы, точное имя - да.
    assert fe._resolve_title("Song.ogg", files) == ("server", "Song.ogg")
    # Без расширения: точное реальное имя выигрывает у норм-тира (он бы взял «Song Live»).
    assert fe._resolve_title("Song", files) == ("server", "Song.ogg")
    # Регистронезависимо.
    assert fe._resolve_title("song.OGG", files) == ("server", "Song.ogg")


def test_wave_item_real_name_resolves_no_fallback(cfg):
    """Пункт волны с реальным (неочищенным) именем файла резолвится, попадает в
    очередь - курсор не пропускает его, заглушка не включается."""
    real = "Artist - Song (Official Video) 🎬.ogg"
    server = FakeServer(files={real: b"x"}, manifest=real[:-4] + "\n")
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)
    f.tick()

    assert state.get_queue(cfg) == [real]
    assert state.wave(cfg)[2] == 1               # пункт пройден, не пропущен
    client = _client(cfg, server)
    data = client.get("/api/browser/queue").get_json()
    assert data["fallback"] is None              # очередь непуста - заглушки нет


def test_handler_wave_titles_uses_real_resolution(cfg):
    """Резолвимость в takeover-обработчике - по РЕАЛЬНОЙ логике (точное all-format
    ИЛИ ``library_match_one`` substring), а не строгим норма-множеством."""
    (Path(cfg.paths.library) / "Dire Straits - Brothers In Arms.ogg").write_bytes(b"x")
    pool = _pool_of(cfg, _bcfg())

    out = webapp_mod._handler_wave_titles([{"file": "brothers"}], pool, [], True, 6)
    assert out == ["brothers"]                   # substring-резолв (было бы [])


def test_server_wave_matching_stays_ogg_only(cfg, monkeypatch):
    """Не-локальная волна: сопоставление остаётся строго ogg-only."""
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    (Path(cfg.paths.library) / "Song.mp3").write_bytes(b"x")
    server = FakeServer(files={}, manifest="Song\n")
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)
    fe = f._fetcher("public")

    f.tick()
    assert not state.wave(cfg)[0].startswith("local:")
    assert fe._library_match("Song") is None
    assert fe._resolve_title("Song", []) is None
    assert state.get_queue(cfg) == []


def test_local_wave_any_format_off_is_ogg_only(cfg, monkeypatch):
    """``local_wave_any_format=False`` -> пул/резолв строго .ogg."""
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    for name in ("A.ogg", "B.mp3", "C.ogg", "D.flac", "E.ogg", "F.mp3", "Mp3Only.mp3"):
        (Path(cfg.paths.library) / name).write_bytes(b"x")
    bcfg = dataclasses.replace(
        _bcfg(), wave_stall_seconds=10.0, local_wave_any_format=False
    )
    server = _blocked_server()
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)
    fe = f._fetcher("public")
    f.tick()
    t[0] += bcfg.wave_stall_seconds + 1
    f.tick()                                     # install (только ogg-стемы)

    sig, wave_titles, _c, _s = state.wave(cfg)
    assert sig.startswith("local:")
    assert set(wave_titles).issubset({"A", "C", "E"})
    for title in wave_titles:
        hit = fe._resolve_title(title, [])
        assert hit is not None and hit[1].lower().endswith(".ogg")

    # Принудительно mp3-only титул в локальной волне: при флаге off не резолвится.
    state.set_wave(cfg, "local:manual", ["Mp3Only"])
    assert fe._library_match("Mp3Only") is None
    assert fe._resolve_title("Mp3Only", []) is None


def test_library_substitute_does_not_reset_starve(cfg, monkeypatch):
    """C2: библиотечная подстановка в серверную волну НЕ сбрасывает часы
    «голодания» - чурн копит треки, но окно истекает и ставится локальная волна."""
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    for name in ("Hit1.ogg", "Hit2.ogg", "Hit3.ogg", "L1.ogg", "L2.ogg", "L3.ogg"):
        (Path(cfg.paths.library) / name).write_bytes(b"x")
    bcfg = dataclasses.replace(_bcfg(), wave_stall_seconds=60.0, list_target=5)
    server = FakeServer(files={}, manifest="Hit1\nU1\nU2\n")
    server.put_request("чужой")
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)
    fe = f._fetcher("public")

    f.tick()
    assert state.get_queue(cfg) == ["Hit1.ogg"]
    assert fe._starve_since is not None                    # часы взведены

    t[0] += 3.0
    server.manifest = "Hit2\nU2\nU3\n"
    f.tick()
    assert state.get_queue(cfg) == ["Hit1.ogg", "Hit2.ogg"]   # подстановка копится
    assert fe._starve_since is not None                    # ...но часы НЕ сброшены

    t[0] += 3.0
    server.manifest = "Hit3\nU3\nU4\n"
    f.tick()
    assert state.get_queue(cfg) == ["Hit1.ogg", "Hit2.ogg", "Hit3.ogg"]
    assert fe._starve_since is not None

    # Окно истекло -> локальная волна.
    t[0] = 1_000_000.0 + bcfg.wave_stall_seconds + 1
    server.manifest = "Hit1\nU9\nU9b\n"
    f.tick()
    assert state.wave(cfg)[0].startswith("local:")


def test_server_delivery_resets_starve(cfg, monkeypatch):
    """C2: реальная серверная доставка сбрасывает часы «голодания»; локальной
    волны и случайного добора нет."""
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    bcfg = dataclasses.replace(_bcfg(), list_target=1, wave_stall_seconds=60.0)
    server = FakeServer(files={}, manifest="S1\nS2\n")
    server.put_request("чужой")
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)
    fe = f._fetcher("public")

    f.tick()
    assert fe._starve_since is not None

    t[0] += 5.0
    server.files["S1.ogg"] = b"x"                # сервер реально привёз файл
    f.tick()
    assert state.get_queue(cfg) == ["S1.ogg"]
    assert fe._starve_since is None              # доставка -> часы сброшены
    assert not state.wave(cfg)[0].startswith("local:")


def test_local_wave_twin_ext_single_title(cfg, tmp_path, monkeypatch):
    """``Twin.ogg`` + ``Twin.mp3`` -> ОДИН титул, резолв - первый (SSD-first)."""
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    arc = tmp_path / "archive"
    arc.mkdir()
    (arc / "Twin.ogg").write_bytes(b"x")         # SSD - первый в пуле
    for name in ("Twin.mp3", "L1.ogg", "L2.ogg"):
        (Path(cfg.paths.library) / name).write_bytes(b"x")
    bcfg = dataclasses.replace(_bcfg(), archive_dir=str(arc))
    server = _blocked_server()
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)
    fe = f._fetcher("public")

    assert fe._ensure_local_wave() is True
    wave_titles = state.wave(cfg)[1]
    assert sum(1 for x in wave_titles if titles_mod.normalize_title(x) == "twin") == 1
    assert fe._library_match("Twin") == "Twin.ogg"
    assert fe._resolve_title("Twin", []) == ("library", "Twin.ogg")


def test_local_wave_dedup_nonogg_queue(cfg, monkeypatch):
    """Не-ogg трек в очереди тоже исключается из «прочих» (стем+нормализация)."""
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    for name in ("Dup.mp3", "L1.ogg", "L2.ogg", "L3.ogg", "L4.ogg", "L5.ogg"):
        (Path(cfg.paths.library) / name).write_bytes(b"x")
    server = _blocked_server()
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)
    fe = f._fetcher("public")
    state.set_queue(cfg, ["Dup.mp3"])

    assert fe._ensure_local_wave() is True
    wave_titles = state.wave(cfg)[1]
    assert wave_titles[0] == "Dup"               # сид-голова
    assert "Dup" not in wave_titles[1:]          # в «прочих» нет
    assert wave_titles.count("Dup") == 1


def test_local_wave_short_all_formats_pool(cfg, monkeypatch):
    """4 уникальных стема (разные форматы) -> короткая волна; пустая Библиотека
    -> ``False`` без установки и без чурна sig."""
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    for name in ("A.ogg", "B.mp3", "C.flac", "D.ogg"):
        (Path(cfg.paths.library) / name).write_bytes(b"x")
    server = _blocked_server()
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)
    fe = f._fetcher("public")

    assert fe._ensure_local_wave() is True
    sig0, titles0, _c0, _s0 = state.wave(cfg)
    assert sig0.startswith("local:")
    assert 1 <= len(titles0) <= 4

    # Пустая Библиотека -> нет установки и нет тряски sig.
    for p in Path(cfg.paths.library).glob("*"):
        p.unlink()
    state.set_wave(cfg, "server:seed", ["X"])
    sig_before = state.wave(cfg)[0]
    assert fe._ensure_local_wave() is False
    assert state.wave(cfg)[0] == sig_before
    assert fe._ensure_local_wave() is False
    assert state.wave(cfg)[0] == sig_before


def test_local_wave_deleted_file_bounds_to_one_skip(cfg, monkeypatch):
    """Удалённый из Библиотеки файл локальной волны: в пределах одного окна волна
    ротируется уже без него (безопасная деградация, без зависания)."""
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    for name in ("A.ogg", "B.ogg", "C.ogg", "D.mp3", "E.mp3", "F.flac"):
        (Path(cfg.paths.library) / name).write_bytes(b"x")
    bcfg = dataclasses.replace(_bcfg(), wave_stall_seconds=10.0, list_target=3)
    server = _blocked_server()
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)
    fe = f._fetcher("public")
    f.tick()
    t[0] += bcfg.wave_stall_seconds + 1
    f.tick()                                     # install
    sig0, titles0, _c0, _s0 = state.wave(cfg)
    assert sig0.startswith("local:")

    victim = titles0[2]
    hit = fe._resolve_title(victim, [])
    assert hit is not None
    _kind, victim_name = hit
    (Path(cfg.paths.library) / victim_name).unlink()
    assert fe._resolve_title(victim, []) is None          # файл исчез

    # Ставим курсор на удалённый титул и прокручиваем окно - ротация без зависания.
    # Окон два: первый такт после установки локальной волны перевыставляет сид
    # серверу (сид - последний пункт волны), и таймер «голодания» стартует заново.
    state.set_queue(cfg, [])
    state.advance(cfg, 2)
    t[0] += bcfg.wave_stall_seconds + 1
    f.tick()
    t[0] += bcfg.wave_stall_seconds + 1
    f.tick()

    sig1, titles1, _c1, _s1 = state.wave(cfg)
    assert sig1.startswith("local:")
    assert victim not in titles1                          # удалённый стем выпал
    assert not (Path(cfg.paths.library) / victim_name).exists()


# --- быстрый чурн-детект: диск-волна без wave_stall_seconds ---------------

def test_disk_wave_fast_install_on_churn_no_window(cfg, monkeypatch):
    """Сервер чурнит манифест без .ogg: диск-волна ставится за ~1 такт, БЕЗ окна."""
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    for i in range(1, 7):
        (Path(cfg.paths.library) / f"L{i}.ogg").write_bytes(b"x")
    bcfg = dataclasses.replace(_bcfg(), wave_stall_seconds=120.0, list_target=3)
    server = _blocked_server()                     # stale request.txt, 0 .ogg
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)
    fe = f._fetcher("public")

    f.tick()                                       # counter 0
    assert state.get_queue(cfg) == []
    assert not state.wave(cfg)[0].startswith("local:")

    t[0] += 1.0
    server.manifest = "S1b\nS2b\n"
    f.tick()                                       # counter 1
    assert not state.wave(cfg)[0].startswith("local:")

    t[0] += 1.0
    server.manifest = "S1c\nS2c\n"
    f.tick()                                       # counter 2 -> fast install
    assert t[0] - 1_000_000.0 < bcfg.wave_stall_seconds   # окно НЕ платили
    assert fe._sig_changes >= bcfg.local_wave_fast_churn
    assert state.wave(cfg)[0].startswith("local:")

    f.tick()                                       # часы НЕ двигаем - добор сразу
    assert len(state.get_queue(cfg)) == bcfg.list_target


def test_disk_wave_does_not_preempt_fresh_order(cfg, monkeypatch):
    """Свежий заказ (request.txt absent->present) сбрасывает счётчик: сервер
    остаётся первым - диск-волна не подменяет добросовестную загрузку."""
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    bcfg = dataclasses.replace(_bcfg(), wave_stall_seconds=120.0, list_target=3)
    server = FakeServer(files={}, manifest="S1\nS2\n")   # без request.txt
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)
    fe = f._fetcher("public")

    f.tick()                                       # M0 -> counter 0
    t[0] += 1.0
    server.manifest = "S1b\nS2b\n"
    f.tick()                                       # counter 1
    assert fe._sig_changes == 1
    assert not state.wave(cfg)[0].startswith("local:")

    # Свежий заказ: переход absent->present сбрасывает счётчик, затем один sig.
    t[0] += 1.0
    server._put.add("request.txt")
    server.manifest = "S1c\nS2c\n"
    f.tick()
    assert fe._sig_changes == 1                    # reset(0) + один новый серверный sig
    assert not state.wave(cfg)[0].startswith("local:")

    # Два такта без .ogg: sig тот же -> счётчик не растёт, диск-волны нет.
    for _ in range(2):
        t[0] += 1.0
        f.tick()
        assert not state.wave(cfg)[0].startswith("local:")
    assert fe._sig_changes == 1

    # Сервер реально привёз файлы -> серверная волна в порядке манифеста.
    t[0] += 1.0
    server.manifest = "A1\nA2\nA3\n"
    server.files.update({"A1.ogg": b"x", "A2.ogg": b"y", "A3.ogg": b"z"})
    f.tick()
    assert not state.wave(cfg)[0].startswith("local:")
    assert state.get_queue(cfg) == ["A1.ogg", "A2.ogg", "A3.ogg"]


def test_disk_wave_preempt_after_second_churn_of_wedged_recovery_attempt(
    cfg, monkeypatch,
):
    """Заказ отправлен, но сервер чурнит без .ogg дважды -> диск-волна; при
    реальной доставке файлов обычный revert побеждает."""
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    for i in range(1, 7):
        (Path(cfg.paths.library) / f"L{i}.ogg").write_bytes(b"x")
    bcfg = dataclasses.replace(_bcfg(), wave_stall_seconds=120.0, list_target=3)
    server = FakeServer(files={}, manifest="S1\nS2\n")
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)

    f.tick()                                       # counter 0
    t[0] += 1.0
    server._put.add("request.txt")                 # заказ
    server.manifest = "S1b\nS2b\n"
    f.tick()                                       # reset + 1
    assert not state.wave(cfg)[0].startswith("local:")

    t[0] += 1.0
    server.manifest = "S1c\nS2c\n"
    f.tick()                                       # counter 2 -> fast install
    assert state.wave(cfg)[0].startswith("local:")

    # Разморозка: файлы + новый sig -> обычный revert серверной волны.
    t[0] += 1.0
    server.manifest = "A1\nA2\n"
    server.files["A1.ogg"] = b"x"
    f.tick()
    assert not state.wave(cfg)[0].startswith("local:")
    assert "A1.ogg" in state.get_queue(cfg)


def test_churn_counter_resets_on_request_transition_and_on_files(cfg, monkeypatch):
    """Счётчик чурна сбрасывается и переходом request.txt, и доставкой .ogg."""
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    for i in range(1, 7):
        (Path(cfg.paths.library) / f"L{i}.ogg").write_bytes(b"x")
    bcfg = dataclasses.replace(_bcfg(), local_wave_fast_churn=5)
    server = FakeServer(files={}, manifest="M0\n")
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)
    fe = f._fetcher("public")

    f.tick()                                       # M0 -> 0
    for m in ("M1\n", "M2\n"):
        t[0] += 1.0
        server.manifest = m
        f.tick()
    assert fe._sig_changes == 2                    # горячий, но < 5
    assert not state.wave(cfg)[0].startswith("local:")

    # request.txt absent -> present сбрасывает счётчик.
    server._put.discard("request.txt")
    t[0] += 1.0
    f.tick()
    server._put.add("request.txt")
    t[0] += 1.0
    f.tick()
    assert fe._sig_changes == 0

    # Доставка .ogg тоже обнуляет счётчик.
    for m in ("M3\n", "M4\n"):
        t[0] += 1.0
        server.manifest = m
        f.tick()
    assert fe._sig_changes == 2
    t[0] += 1.0
    server.files["X.ogg"] = b"x"
    server.manifest = "M5\n"
    f.tick()
    assert fe._sig_changes == 0


def test_fast_churn_disabled_by_zero(cfg, monkeypatch):
    """``local_wave_fast_churn=0`` -> старая семантика: установка только по окну."""
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    for i in range(1, 7):
        (Path(cfg.paths.library) / f"L{i}.ogg").write_bytes(b"x")
    bcfg = dataclasses.replace(
        _bcfg(), wave_stall_seconds=120.0, local_wave_fast_churn=0
    )
    server = _blocked_server()
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)

    f.tick()
    t[0] += 1.0
    server.manifest = "S1b\nS2b\n"
    f.tick()
    t[0] += 1.0
    server.manifest = "S1c\nS2c\n"
    f.tick()
    assert not state.wave(cfg)[0].startswith("local:")   # fast-путь выключен

    t[0] = 1_000_000.0 + bcfg.wave_stall_seconds + 1
    f.tick()
    assert state.wave(cfg)[0].startswith("local:")       # только по окну


def test_fast_churn_respects_kill_switches(cfg, monkeypatch):
    """Быстрый путь чтит kill-свитчи: ``local_wave=False`` и
    ``fallback_to_library=False`` -> диск-волна не ставится; во втором случае
    бэкстоп E4 всё равно перевыставляет сид."""
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    for i in range(1, 7):
        (Path(cfg.paths.library) / f"L{i}.ogg").write_bytes(b"x")

    # --- часть A: local_wave=False ---
    bcfg_a = dataclasses.replace(
        _bcfg(), local_wave=False, wave_stall_seconds=120.0
    )
    srv_a = _blocked_server()
    fa = BrowserFetcher(cfg, bcfg_a, _scfg(cfg), server_factory=lambda _sc: srv_a)
    fa.tick()
    t[0] += 1.0
    srv_a.manifest = "S1b\nS2b\n"
    fa.tick()
    t[0] += 1.0
    srv_a.manifest = "S1c\nS2c\n"
    fa.tick()
    assert not state.wave(cfg)[0].startswith("local:")

    # --- часть B: fallback_to_library=False -> E4-бэкстоп шлёт сид ---
    state.set_queue(cfg, [])
    state.set_wave(cfg, "server:reset", ["Z"])
    state.set_seed(cfg, "Seed")
    bcfg_b = dataclasses.replace(
        _bcfg(), fallback_to_library=False, wave_stall_seconds=20.0
    )
    srv_b = _blocked_server()
    fb = BrowserFetcher(cfg, bcfg_b, _scfg(cfg), server_factory=lambda _sc: srv_b)
    fb.tick()
    t[0] += 1.0
    srv_b.manifest = "S1b\nS2b\n"
    fb.tick()
    t[0] += 1.0
    srv_b.manifest = "S1c\nS2c\n"
    fb.tick()
    assert not state.wave(cfg)[0].startswith("local:")

    before = list(srv_b.requests)
    t[0] += bcfg_b.wave_stall_seconds + 1
    fb.tick()
    assert not state.wave(cfg)[0].startswith("local:")
    assert len(srv_b.requests) > len(before)       # E4 перевыставил сид


def test_disk_wave_stale_request_is_the_queued_job(cfg, monkeypatch):
    """После быстрой установки stale request.txt считается «заказом в очереди»:
    новый ``put_request`` не шлётся; при разморозке обычный revert побеждает."""
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    for i in range(1, 7):
        (Path(cfg.paths.library) / f"L{i}.ogg").write_bytes(b"x")
    bcfg = dataclasses.replace(_bcfg(), wave_stall_seconds=120.0, list_target=3)
    server = FakeServer(files={}, manifest="S1\nS2\n")
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)
    fe = f._fetcher("public")

    f.tick()                                       # counter 0
    t[0] += 1.0
    server.manifest = "S1b\nS2b\n"
    f.tick()                                       # counter 1
    t[0] += 1.0
    server.manifest = "S1c\nS2c\n"
    f.tick()                                       # counter 2 -> fast install
    assert state.wave(cfg)[0].startswith("local:")
    assert fe._starve_since is None                # fast-путь не взводил таймер

    # Чужой/залежавшийся request.txt как «уже поставленный заказ»: put_request не шлём.
    server._put.add("request.txt")
    reqs = list(server.requests)
    t[0] += 1.0
    f.tick()
    assert server.requests == reqs                 # в пределах cooldown не шлём

    # Разморозка: файлы + новый sig -> штатный revert. Буфер опустошаем, чтобы
    # серверному треку было куда попасть (иначе он полон локальными).
    state.remove_items(cfg, list(state.get_queue(cfg)))
    t[0] += 1.0
    server.manifest = "A1\nA2\n"
    server.files["A1.ogg"] = b"x"
    f.tick()
    assert not state.wave(cfg)[0].startswith("local:")
    assert "A1.ogg" in state.get_queue(cfg)


def test_quiet_wedge_uses_backstop_window(cfg, monkeypatch):
    """Тихий клин (request.txt, ПОСТОЯННЫЙ манифест, 0 файлов): A2 молчит, но
    установка всё равно происходит по старому окну ``_starve_since``."""
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    for i in range(1, 7):
        (Path(cfg.paths.library) / f"L{i}.ogg").write_bytes(b"x")
    bcfg = dataclasses.replace(_bcfg(), wave_stall_seconds=60.0)
    server = _blocked_server()                     # request + постоянный манифест
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)

    f.tick()
    t[0] += 1.0
    f.tick()
    t[0] += 1.0
    f.tick()
    assert not state.wave(cfg)[0].startswith("local:")   # чурна нет -> A2 молчит

    t[0] = 1_000_000.0 + bcfg.wave_stall_seconds + 1
    f.tick()
    assert state.wave(cfg)[0].startswith("local:")        # бэкстоп-окно


def test_fetcher_download_health_timestamps(cfg, monkeypatch):
    """``_after_download`` штампует серверный успех; draw из Библиотеки - fallback."""
    import radio.browser.fetcher as bf

    t = [5000.0]
    monkeypatch.setattr(bf.time, "time", lambda: t[0])
    (Path(cfg.paths.library) / "L1.ogg").write_bytes(b"x")
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: FakeServer())
    fe = f._fetcher("public")

    fe._after_download("A.ogg")
    assert state.get_download_health(cfg) == (5000.0, None)

    t[0] = 6000.0
    assert fe._fill_from_library(1) == 1
    assert state.get_download_health(cfg) == (5000.0, 6000.0)


# --- webapp ---------------------------------------------------------------

def _client(cfg, server):
    app = create_app(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)
    app.testing = True
    return app.test_client()


def _library_files(cfg, *names):
    """Создать реальные файлы пунктов очереди (очередь без файла = «призрак»,
    такие пункты ``/api/browser/queue`` вычищает - см. 28.10.2026)."""
    for name in names:
        path = Path(cfg.paths.library) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")


def test_queue_view_drops_missing_files(cfg):
    """Пункт без файла не отдаём клиенту (иначе play молча не работает)."""
    (Path(cfg.paths.library) / "here.ogg").write_bytes(b"x")
    state.set_queue(cfg, ["gone.ogg", "here.ogg"], sid="alice")
    client = _client(cfg, FakeServer())
    data = client.get("/api/browser/queue", headers={"X-Client-Id": "alice"}).get_json()
    ids = [it["id"] for it in data["items"]]
    assert "gone.ogg" not in ids
    assert ids[0] == "here.ogg"
    assert state.get_queue(cfg, "alice") == ["here.ogg"]


def test_reconcile_queue_logs_dropped_names(cfg, caplog):
    """Имя вычищенного пункта попадает в лог (след, кто убрал файл)."""
    (Path(cfg.paths.library) / "here.ogg").write_bytes(b"x")
    state.set_queue(cfg, ["gone.ogg", "here.ogg"], sid="alice")
    with caplog.at_level(logging.INFO, logger="radio.browser.fetcher"):
        live = fetcher_mod.reconcile_queue(cfg, _bcfg(), "alice")
    assert live == ["here.ogg"]
    assert state.get_queue(cfg, "alice") == ["here.ogg"]
    assert any("gone.ogg" in r.getMessage() for r in caplog.records)


def test_webapp_has_no_test_only_reexports():
    """Продакшн-модуль не должен держать швы «только для тестов».

    Регресс: ``webapp`` импортировал ``shutil``/``subprocess`` с ``noqa: F401``
    исключительно чтобы тесты патчили ``webapp.subprocess``. Тесты должны
    патчить место реального использования (``radio.browser.export``).
    """
    from radio.browser import webapp as webapp_module

    assert not hasattr(webapp_module, "subprocess")
    assert not hasattr(webapp_module, "shutil")


def test_index_has_audio_and_cache_bust(cfg):
    client = _client(cfg, FakeServer())
    html = client.get("/").get_data(as_text=True)
    assert 'id="audio"' in html
    assert "browser.js?v=" in html
    assert 'id="btn-weather"' not in html   # погода/праздники - только Pi


def test_radio_payload_has_url(cfg):
    data = _client(cfg, FakeServer()).get("/api/browser/radio").get_json()
    station = data["genres"][0]["stations"][0]
    assert "url" in station and station["url"]
    # fallback-станция отдаётся клиенту (для заглушки в конце плейлиста)
    assert data["fallback"]["id"] == "europa-plus"
    assert data["fallback"]["url"]


def test_queue_download_health_states(cfg):
    client = _client(cfg, FakeServer())

    # нет данных → unknown
    d = client.get("/api/browser/queue", headers={"X-Client-Id": "alice"}).get_json()["download"]
    assert d == {"state": "unknown", "last_server_ok": None, "last_fallback": None}

    # fallback новее → down
    state.set_download_health(cfg, "alice", last_server_ok_ts=100.0, last_fallback_ts=200.0)
    d = client.get("/api/browser/queue", headers={"X-Client-Id": "alice"}).get_json()["download"]
    assert d["state"] == "down"
    assert d["last_server_ok"] == 100.0 and d["last_fallback"] == 200.0

    # серверный успех новее → ok
    state.set_download_health(cfg, "alice", last_server_ok_ts=300.0)
    d = client.get("/api/browser/queue", headers={"X-Client-Id": "alice"}).get_json()["download"]
    assert d["state"] == "ok"

    # только fallback (серверного успеха не было) → down
    # здоровье теперь ГЛОБАЛЬНОЕ: чистим общий файл, иначе останется ok от alice
    (Path(cfg.paths.data) / "download_health.json").unlink(missing_ok=True)
    state.set_download_health(cfg, "bob", last_fallback_ts=50.0)
    d = client.get("/api/browser/queue", headers={"X-Client-Id": "bob"}).get_json()["download"]
    assert d["state"] == "down"
    assert d["last_server_ok"] is None and d["last_fallback"] == 50.0


def test_queue_shows_local_and_wave_tail_and_fallback(cfg):
    _library_files(cfg, "A.ogg")
    state.set_wave(cfg, "sig", ["A", "B", "C"])
    state.set_queue(cfg, ["A.ogg"])
    client = _client(cfg, FakeServer())
    data = client.get("/api/browser/queue").get_json()
    ids = [it["id"] for it in data["items"]]
    wave_titles = [it["title"] for it in data["items"] if it.get("state") == "wave"]
    assert "A.ogg" in ids
    assert "B" in wave_titles and "C" in wave_titles and "A" not in wave_titles
    # волновые пункты пассивны - не свайпаются (removable=false)
    for it in data["items"]:
        if it.get("state") == "wave":
            assert it.get("removable") is False
            assert it.get("source") in ("disk", "server")
    # очередь непуста → заглушка не нужна
    assert data["fallback"] is None


def test_queue_wave_tail_source_disk_when_in_library(cfg):
    """Пункт волны, совпавший с Библиотекой, помечается «с диска»."""
    (Path(cfg.paths.library) / "B.ogg").write_bytes(b"x")
    state.set_wave(cfg, "sig", ["B", "C"])
    client = _client(cfg, FakeServer())
    data = client.get("/api/browser/queue").get_json()
    sources = {it["title"]: it["source"] for it in data["items"] if it.get("state") == "wave"}
    assert sources == {"B": "disk", "C": "server"}


def test_queue_local_wave_tail_all_disk(cfg):
    """Хвост дисковой волны (sig ``local:``) - целиком «с диска», включая mp3/flac.

    Регресс: подпись считалась ``library_match_one`` (ogg-only), поэтому не-ogg
    титулы локальной волны ошибочно показывались «с сервера».
    """
    (Path(cfg.paths.library) / "Track.mp3").write_bytes(b"x")
    state.set_wave(cfg, "local:deadbeef", ["Track", "Another"])
    client = _client(cfg, FakeServer())
    data = client.get("/api/browser/queue").get_json()
    sources = {it["title"]: it["source"] for it in data["items"] if it.get("state") == "wave"}
    assert sources == {"Track": "disk", "Another": "disk"}


def test_queue_server_wave_ignores_nonogg_library_match(cfg):
    """Серверная волна остаётся ogg-only: mp3 в Библиотеке не делает пункт «с диска»."""
    (Path(cfg.paths.library) / "B.mp3").write_bytes(b"x")
    state.set_wave(cfg, "sig", ["B"])
    client = _client(cfg, FakeServer())
    data = client.get("/api/browser/queue").get_json()
    src = [it["source"] for it in data["items"] if it.get("state") == "wave"]
    assert src == ["server"]


def test_queue_fallback_when_empty(cfg):
    client = _client(cfg, FakeServer())
    data = client.get("/api/browser/queue").get_json()
    assert data["items"] == []
    assert data["fallback"] and data["fallback"]["url"]


def test_queue_hides_consumed_wave_items(cfg):
    """Проигранные/забранные пункты волны не должны всплывать в хвосте заново.

    Регресс: хвост строился из ВСЕГО манифеста, поэтому при пустой очереди в нём
    висели уже израсходованные строки - список выглядел полным, хотя играть нечего.
    """
    state.set_wave(cfg, "sig", ["A", "B", "C"])
    state.advance(cfg, 3)                       # волна целиком пройдена
    _library_files(cfg, "A.ogg")
    state.set_queue(cfg, ["A.ogg"])             # остался один реальный трек
    client = _client(cfg, FakeServer())
    data = client.get("/api/browser/queue").get_json()
    assert [it["id"] for it in data["items"]] == ["A.ogg"]
    assert all(it.get("state") != "wave" for it in data["items"])


def test_play_orders_moves_to_front(cfg):
    state.set_queue(cfg, ["a.ogg", "b.ogg", "c.ogg"])
    client = _client(cfg, FakeServer())
    data = client.post("/api/browser/play", json={"source": "orders", "index": 1}).get_json()
    assert data["ok"] and data["item"]["id"] == "b.ogg"
    assert state.get_queue(cfg)[0] == "b.ogg"


def test_play_library_moves_to_front(cfg):
    (Path(cfg.paths.library) / "x.ogg").write_bytes(b"x")
    client = _client(cfg, FakeServer())
    data = client.post("/api/browser/play", json={"source": "library", "index": 0}).get_json()
    assert data["item"]["id"] == "x.ogg"
    assert state.get_queue(cfg)[0] == "x.ogg"


def test_advance_consumes_and_returns_next(cfg):
    state.set_queue(cfg, ["a.ogg", "b.ogg"])
    client = _client(cfg, FakeServer())
    data = client.post("/api/browser/advance", json={"id": "a.ogg"}).get_json()
    assert data["item"]["id"] == "b.ogg"
    assert state.get_queue(cfg) == ["b.ogg"]


def test_remove_from_queue(cfg):
    # Передний пункт (a.ogg) убрать нельзя - цель свайпа берём не с фронта.
    state.set_queue(cfg, ["a.ogg", "b.ogg"])
    client = _client(cfg, FakeServer())
    data = client.post("/api/browser/remove", json={"items": ["b.ogg"]}).get_json()
    assert data["ok"] and state.get_queue(cfg) == ["a.ogg"]


def test_queue_front_not_removable(cfg):
    """Флаг removable решает сервер: только НЕ передние локальные пункты.

    ``queue[0]`` - текущий/следующий трек (при длине 1 - единственный): его
    свайпом убирать нельзя. Волновой хвост по-прежнему ``removable=false``.
    """
    state.set_wave(cfg, "sig", ["X", "Y"])          # хвост волны
    _library_files(cfg, "a.ogg", "b.ogg", "c.ogg")
    state.set_queue(cfg, ["a.ogg", "b.ogg", "c.ogg"])
    client = _client(cfg, FakeServer())
    data = client.get("/api/browser/queue").get_json()

    local = [it for it in data["items"] if it.get("state") != "wave"]
    wave = [it for it in data["items"] if it.get("state") == "wave"]
    assert [it["id"] for it in local] == ["a.ogg", "b.ogg", "c.ogg"]
    assert local[0]["removable"] is False            # играющий/первый
    assert local[1]["removable"] is True
    assert local[2]["removable"] is True
    assert wave                                       # хвост присутствует
    for it in wave:
        assert it["removable"] is False


def test_remove_front_rejected(cfg):
    """Передний пункт очереди через API убрать нельзя - 400 и без мутации."""
    state.set_queue(cfg, ["a.ogg", "b.ogg", "c.ogg"])
    client = _client(cfg, FakeServer())
    resp = client.post("/api/browser/remove", json={"items": ["a.ogg"]})
    assert resp.status_code == 400
    assert resp.get_json()["ok"] is False
    assert state.get_queue(cfg) == ["a.ogg", "b.ogg", "c.ogg"]


def test_remove_single_item_rejected(cfg):
    """Единственный/последний пункт (он же передний) убрать нельзя."""
    state.set_queue(cfg, ["only.ogg"])
    client = _client(cfg, FakeServer())
    resp = client.post("/api/browser/remove", json={"items": ["only.ogg"]})
    assert resp.status_code == 400
    assert state.get_queue(cfg) == ["only.ogg"]


def test_remove_non_front_still_works(cfg):
    """Не-передний пункт убирается как раньше."""
    state.set_queue(cfg, ["a.ogg", "b.ogg", "c.ogg"])
    client = _client(cfg, FakeServer())
    data = client.post("/api/browser/remove", json={"items": ["c.ogg"]}).get_json()
    assert data["ok"] is True and data["removed"] == 1
    assert state.get_queue(cfg) == ["a.ogg", "b.ogg"]


def test_order_writes_request(cfg):
    server = FakeServer()
    client = _client(cfg, server)
    data = client.post("/api/browser/order", json={"query": "jazz"}).get_json()
    assert data["ok"] and server.requests == ["jazz"]
    assert state.is_pending(cfg) is True


# --- заказ: локальная подстановка из каталога (как place_order_now на 8081) ---

def _catalog_with_ak47(cfg):
    """Каталог: SSD-флак «Александра» (живой кейс 29.10.2026) + SD-огг."""
    media_index.save(cfg, {
        "schema": 1,
        "built_at": 1.0,
        "roots": {},
        "entries": [
            {
                "key": "Yandex/АК-47, Триагрутрика - Александр.flac",
                "root": "ssd",
                "name": "АК-47, Триагрутрика - Александр.flac",
                "stem": "АК-47, Триагрутрика - Александр",
                "norm": "ак 47 триагрутрика александр",
                "size": 1,
                "mtime": 1,
                "bitrate": None,
            },
            {
                "key": "АК-47 - Александр (2022).ogg",
                "root": "sd",
                "name": "АК-47 - Александр (2022).ogg",
                "stem": "АК-47 - Александр (2022)",
                "norm": "ак 47 александр",
                "size": 1,
                "mtime": 1,
                "bitrate": None,
            },
        ],
    })


def test_order_queues_local_hits_next(cfg):
    """Заказ ушёл на сервер И локальные находки встали следующими после текущего."""
    _catalog_with_ak47(cfg)
    state.set_queue(cfg, ["cur.ogg", "next.ogg", "tail.ogg"])
    client = _client(cfg, FakeServer())

    data = client.post("/api/browser/order", json={"query": "ак47 александр"}).get_json()

    assert data["ok"] and data["queued_local"] == 2
    # Голова (играющий) на месте, находки - следующими, далее один прежний трек.
    assert state.get_queue(cfg) == [
        "cur.ogg",
        "Yandex/АК-47, Триагрутрика - Александр.flac",
        "АК-47 - Александр (2022).ogg",
        "next.ogg",
    ]
    assert state.is_pending(cfg) is True
    assert state.get_seed(cfg) == "АК-47, Триагрутрика - Александр"


def test_order_local_hits_fill_empty_queue(cfg):
    """Пустая очередь: находки становятся всей очередью (клиент подхватит)."""
    _catalog_with_ak47(cfg)
    state.set_queue(cfg, [])
    client = _client(cfg, FakeServer())

    data = client.post("/api/browser/order", json={"query": "ак47 александр"}).get_json()

    assert data["ok"] and data["queued_local"] == 2
    assert state.get_queue(cfg) == [
        "Yandex/АК-47, Триагрутрика - Александр.flac",
        "АК-47 - Александр (2022).ogg",
    ]


def test_order_local_hit_in_head_not_duplicated(cfg):
    """Находка уже в голове очереди - не дублируется, очередь просто обрезана."""
    _catalog_with_ak47(cfg)
    state.set_queue(cfg, ["АК-47 - Александр (2022).ogg", "next.ogg", "tail.ogg"])
    client = _client(cfg, FakeServer())

    data = client.post("/api/browser/order", json={"query": "ак 47 александр"}).get_json()

    # Exact-находка «ак 47 александр» уже первый трек - исключена, осталась
    # только token-находка с SSD.
    assert data["ok"] and data["queued_local"] == 1
    assert state.get_queue(cfg) == [
        "АК-47 - Александр (2022).ogg",
        "Yandex/АК-47, Триагрутрика - Александр.flac",
        "next.ogg",
    ]


def test_order_without_local_match_unchanged(cfg):
    """Нет находок - поведение прежнее: обрезка до двух и pending."""
    state.set_queue(cfg, ["a.ogg", "b.ogg", "c.ogg"])
    client = _client(cfg, FakeServer())

    data = client.post("/api/browser/order", json={"query": "jazz noise"}).get_json()

    assert data["ok"] and data["queued_local"] == 0
    assert state.get_queue(cfg) == ["a.ogg", "b.ogg"]
    assert state.is_pending(cfg) is True


def test_order_busy_when_request_pending(cfg):
    server = FakeServer()
    server._put.add("request.txt")   # сервер занят
    # С выключенной локальной волной форма ответа - прежняя «чистая busy».
    bcfg = dataclasses.replace(_bcfg(), local_wave=False)
    client = _client_for(cfg, bcfg, server)
    data = client.post("/api/browser/order", json={"query": "jazz"}).get_json()
    assert data["ok"] and data.get("busy") is True
    assert not data.get("local")
    assert server.requests == []
    assert state.get_pending_order(cfg) == "jazz"   # заказ отложен фетчеру


def test_stream_and_library_delete(cfg):
    f = Path(cfg.paths.library) / "track.ogg"
    f.write_bytes(b"OGG")
    client = _client(cfg, FakeServer())
    assert client.get("/api/browser/stream/track.ogg").data == b"OGG"
    assert client.get("/api/browser/stream/../secret.txt").status_code == 404
    assert client.post(
        "/api/browser/library/delete",
        json={"items": ["track.ogg"], "confirm": True},
    ).status_code == 200
    assert not f.exists()


def test_browser_cover_route(cfg):
    (Path(cfg.paths.library) / "track.ogg").write_bytes(b"OGG")
    (Path(cfg.paths.library) / "track.jpg").write_bytes(b"JPG")
    client = _client(cfg, FakeServer())
    assert client.get("/api/browser/cover/track.ogg").data == b"JPG"
    assert client.get("/api/browser/cover/none.ogg").status_code == 404
    assert client.get("/api/browser/cover/../secret.jpg").status_code == 404


def test_stream_resolves_ssd_archive_first(cfg, tmp_path):
    """Стрим резолвит трек по ОБОИМ корням (SSD-first); клиент корень не выбирает."""
    arc = tmp_path / "archive"
    (arc / "sub").mkdir(parents=True)
    (arc / "sub" / "ssd.ogg").write_bytes(b"SSD")
    (arc / "ssd.jpg").write_bytes(b"SSDJ")          # парная обложка (top-level)
    (Path(cfg.paths.library) / "sd.ogg").write_bytes(b"SD")
    bcfg = dataclasses.replace(_bcfg(), archive_dir=str(arc))
    client = _client_for(cfg, bcfg, FakeServer())

    # SSD-only трек (relpath с '/') отдаётся
    assert client.get("/api/browser/stream/sub/ssd.ogg").data == b"SSD"
    # «голое» basename вложенного SSD-трека тоже резолвится (SSD basename-индекс)
    assert client.get("/api/browser/stream/ssd.ogg").data == b"SSD"
    # SD-Библиотека по-прежнему работает
    assert client.get("/api/browser/stream/sd.ogg").data == b"SD"
    # несуществующий трек / traversal → 404
    assert client.get("/api/browser/stream/missing.ogg").status_code == 404
    assert client.get("/api/browser/stream/../secret.txt").status_code == 404


def test_cover_resolves_ssd_archive(cfg, tmp_path):
    arc = tmp_path / "archive"
    arc.mkdir()
    (arc / "disk.ogg").write_bytes(b"D")
    (arc / "disk.jpg").write_bytes(b"DJ")
    bcfg = dataclasses.replace(_bcfg(), archive_dir=str(arc))
    client = _client_for(cfg, bcfg, FakeServer())
    assert client.get("/api/browser/cover/disk.ogg").data == b"DJ"


def test_queue_ssd_only_track_streams_with_source_disk(cfg, tmp_path):
    """Очередь из SSD-трека: item помечен source=disk и стримится из архива."""
    arc = tmp_path / "archive"
    (arc / "sub").mkdir(parents=True)
    (arc / "sub" / "ssd.ogg").write_bytes(b"SSD")
    bcfg = dataclasses.replace(_bcfg(), archive_dir=str(arc))
    client = _client_for(cfg, bcfg, FakeServer())

    state.set_queue(cfg, ["sub/ssd.ogg"])
    item = client.get("/api/browser/queue").get_json()["items"][0]
    assert item["id"] == "sub/ssd.ogg"       # id = сохранённое в очереди имя
    assert item["source"] == "disk"
    assert client.get("/api/browser/stream/sub/ssd.ogg").data == b"SSD"
    # очередь остаётся списком имён (формат не менялся)
    assert state.get_queue(cfg) == ["sub/ssd.ogg"]


def test_fetcher_uses_ssd_instead_of_redownloading(cfg, tmp_path):
    """Файл волны уже есть на SSD - не качаем его на SD, ставим SSD-пункт."""
    arc = tmp_path / "archive"
    arc.mkdir()
    (arc / "A.ogg").write_bytes(b"SSD")
    bcfg = dataclasses.replace(_bcfg(), archive_dir=str(arc))
    server = FakeServer(files={"A.ogg": b"NEW"}, manifest="A\n")
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)

    f.tick()
    assert state.get_queue(cfg) == ["A.ogg"]
    assert "A.ogg" in server.deleted                       # серверный дубль убран
    assert not (Path(cfg.paths.library) / "A.ogg").exists()  # на SD не качали


def test_fetcher_fill_from_library_includes_ssd(cfg, tmp_path, monkeypatch):
    """Добор буфера при сбое сервера агрегирует ОБА корня (SSD-first)."""
    import radio.browser.fetcher as bf

    t = [1_000_000.0]
    monkeypatch.setattr(bf.time, "time", lambda: t[0])
    arc = tmp_path / "archive"
    (arc / "deep").mkdir(parents=True)
    (arc / "deep" / "S1.ogg").write_bytes(b"x")
    bcfg = dataclasses.replace(_bcfg(), archive_dir=str(arc))
    server = _stalled_server()
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)

    f.tick()                                   # окно ожидания - ещё не добираем
    assert state.get_queue(cfg) == []

    t[0] += bcfg.wave_stall_seconds + 1
    f.tick()                                   # установка локальной волны (SSD-пул)
    assert state.wave(cfg)[0].startswith("local:")
    f.tick()                                   # добор: SSD-трек попадает в очередь
    assert state.get_queue(cfg) == ["S1.ogg"]


def test_library_items_report_cover_flag(cfg):
    (Path(cfg.paths.library) / "a.ogg").write_bytes(b"x")
    (Path(cfg.paths.library) / "a.jpg").write_bytes(b"x")
    (Path(cfg.paths.library) / "b.ogg").write_bytes(b"x")
    client = _client(cfg, FakeServer())
    items = client.get("/api/browser/library").get_json()["items"]
    assert {it["id"]: it["cover"] for it in items} == {"a.ogg": True, "b.ogg": False}


# --- многопользовательские сессии -----------------------------------------

def _session_dir(cfg, sid):
    return Path(cfg.paths.data) / "browser_sessions" / f"{sid}.json"


def test_state_sessions_are_isolated(cfg):
    state.add_local(cfg, "pub.ogg")                      # public (легаси)
    state.add_local(cfg, "a.ogg", sid="alice")
    state.add_local(cfg, "b.ogg", sid="bob")

    assert state.get_queue(cfg) == ["pub.ogg"]
    assert state.get_queue(cfg, sid="alice") == ["a.ogg"]
    assert state.get_queue(cfg, sid="bob") == ["b.ogg"]

    state.set_wave(cfg, "ws", ["X"], sid="alice")
    assert state.wave(cfg, sid="alice")[1] == ["X"]
    assert state.wave(cfg, sid="bob")[1] == []

    state.set_pending(cfg, True, ttl=100, sid="bob")
    assert state.is_pending(cfg, sid="bob") is True
    assert state.is_pending(cfg, sid="alice") is False
    assert state.is_pending(cfg) is False

    # public пишет в легаси-файл, сессии - в свои
    assert (Path(cfg.paths.data) / "browser_state.json").exists()
    assert _session_dir(cfg, "alice").exists()
    assert _session_dir(cfg, "bob").exists()


def test_state_sid_sanitized_and_empty_falls_back_to_public(cfg):
    state.add_local(cfg, "x.ogg", sid="../../evil")
    assert state.get_queue(cfg, sid="evil") == ["x.ogg"]

    state.add_local(cfg, "y.ogg", sid="невалид !!!")
    # кириллица/пробелы/«!» вырезаны → пусто → public
    assert state.get_queue(cfg) == ["y.ogg"]

    # контракт: sid ≤ 64 символов
    state.add_local(cfg, "z.ogg", sid="a" * 100)
    assert state.get_queue(cfg, sid="a" * 64) == ["z.ogg"]


def test_state_touch_creates_and_lists_sessions(cfg):
    assert state.list_sessions(cfg) == []          # нет ни легаси, ни сессий

    state.touch(cfg, "carol")
    assert _session_dir(cfg, "carol").exists()
    assert "carol" in state.list_sessions(cfg)

    state.touch(cfg, "public")                     # создаёт легаси-файл
    assert (Path(cfg.paths.data) / "browser_state.json").exists()
    assert "public" in state.list_sessions(cfg)
    # активность бампает mtime
    old = time.time() - 10_000
    os.utime(_session_dir(cfg, "carol"), (old, old))
    state.touch(cfg, "carol")
    assert os.path.getmtime(_session_dir(cfg, "carol")) > old


def test_state_list_sessions_sorted_and_gc_removes_only_old(cfg):
    state.add_local(cfg, "pub.ogg")                # public - неприкосновенный
    for sid in ("zeta", "alpha", "mid"):
        state.add_local(cfg, "t.ogg", sid=sid)

    sids = state.list_sessions(cfg)
    assert sids[0] == "public"
    assert [s for s in sids if s != "public"] == ["alpha", "mid", "zeta"]

    old = time.time() - 10_000
    os.utime(_session_dir(cfg, "alpha"), (old, old))
    os.utime(_session_dir(cfg, "mid"), (old, old))
    os.utime(Path(cfg.paths.data) / "browser_state.json", (old, old))

    removed = state.gc(cfg, ttl_seconds=3600)
    assert removed == 2
    remaining = state.list_sessions(cfg)
    assert "alpha" not in remaining and "mid" not in remaining
    assert "zeta" in remaining
    assert "public" in remaining                   # легаси-файл не удаляем
    assert (Path(cfg.paths.data) / "browser_state.json").exists()

    # слишком большой ttl - ничего не удаляем
    assert state.gc(cfg, ttl_seconds=10**9) == 0


def test_fetcher_multiuser_independent_sessions(cfg):
    bcfg = BrowserConfig(
        multiuser=True,
        channels_root="/tmp/web",
        list_target=3,
    )
    alice = FakeServer(files={"Alice - One.ogg": b"a"}, manifest="Alice - One\n")
    bob = FakeServer(files={"Bob - Two.ogg": b"b"}, manifest="Bob - Two\n")
    mapping = {"/tmp/web/alice": alice, "/tmp/web/bob": bob}
    seen: list[str] = []

    def factory(scfg):
        seen.append(scfg.remote_dir)
        return mapping[scfg.remote_dir]

    state.set_wave(cfg, "seed", ["Seed"], sid="alice")
    state.set_wave(cfg, "seed", ["Seed"], sid="bob")
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=factory)
    f.tick()

    assert state.get_queue(cfg, sid="alice") == ["Alice - One.ogg"]
    assert state.get_queue(cfg, sid="bob") == ["Bob - Two.ogg"]
    assert "Alice - One.ogg" in alice.deleted
    assert "Bob - Two.ogg" in bob.deleted
    # у каждой сессии - свой канал на сервере
    assert set(mapping).issubset(set(seen))
    # базовый канал остаётся нетронутым (используется только public)
    assert _scfg(cfg).remote_dir not in mapping


def test_fetcher_multiuser_does_not_touch_base_channel_without_public(cfg):
    bcfg = BrowserConfig(multiuser=True, channels_root="/tmp/web")
    base = FakeServer()
    calls = []

    def factory(scfg):
        calls.append(scfg.remote_dir)
        return base

    state.set_wave(cfg, "seed", ["Seed"], sid="alice")
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=factory)
    f.tick()
    assert calls and all(c == "/tmp/web/alice" for c in calls)


def test_session_server_cfg_helper(cfg):
    from radio.browser.config import session_server_cfg

    base = _scfg(cfg, remote_dir="/base")
    off = BrowserConfig(multiuser=False, channels_root="/tmp/web")
    assert session_server_cfg(base, off, "alice").remote_dir == "/base"
    on = BrowserConfig(multiuser=True, channels_root="/tmp/web")
    assert session_server_cfg(base, on, "alice").remote_dir == "/tmp/web/alice"
    assert session_server_cfg(base, on, "public").remote_dir == "/base"
    assert session_server_cfg(base, on, "").remote_dir == "/base"


def _client_for(cfg, bcfg, server):
    app = create_app(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)
    app.testing = True
    return app.test_client()


def test_webapp_queue_isolated_by_client_id(cfg):
    _library_files(cfg, "pub.ogg", "alice.ogg")
    state.set_queue(cfg, ["pub.ogg"])
    state.set_queue(cfg, ["alice.ogg"], sid="alice")
    client = _client(cfg, FakeServer())

    alice = client.get("/api/browser/queue", headers={"X-Client-Id": "alice"}).get_json()
    pub = client.get("/api/browser/queue").get_json()
    assert [it["id"] for it in alice["items"]] == ["alice.ogg"]
    assert [it["id"] for it in pub["items"]] == ["pub.ogg"]


def test_webapp_missing_header_behaves_as_public(cfg):
    _library_files(cfg, "pub.ogg")
    state.set_queue(cfg, ["pub.ogg"])
    client = _client(cfg, FakeServer())
    data = client.get("/api/browser/queue").get_json()
    assert [it["id"] for it in data["items"]] == ["pub.ogg"]
    assert (Path(cfg.paths.data) / "browser_state.json").exists()


def test_webapp_invalid_client_id_falls_back_to_public(cfg):
    _library_files(cfg, "pub.ogg")
    state.set_queue(cfg, ["pub.ogg"])
    client = _client(cfg, FakeServer())
    data = client.get("/api/browser/queue", headers={"X-Client-Id": "./../"}).get_json()
    assert [it["id"] for it in data["items"]] == ["pub.ogg"]


def test_webapp_play_and_remove_use_session(cfg):
    state.set_queue(cfg, ["a.ogg", "b.ogg"], sid="alice")
    state.set_queue(cfg, ["pub.ogg"])
    client = _client(cfg, FakeServer())

    data = client.post(
        "/api/browser/play",
        json={"source": "orders", "index": 1},
        headers={"X-Client-Id": "alice"},
    ).get_json()
    assert data["ok"] and data["item"]["id"] == "b.ogg"
    assert state.get_queue(cfg, sid="alice") == ["b.ogg", "a.ogg"]
    assert state.get_queue(cfg) == ["pub.ogg"]           # public не тронут

    # b.ogg теперь передний (играющий) - убираем не с фронта, а a.ogg.
    client.post(
        "/api/browser/remove",
        json={"items": ["a.ogg"]},
        headers={"X-Client-Id": "alice"},
    )
    assert state.get_queue(cfg, sid="alice") == ["b.ogg"]


def test_order_writes_into_session_dir(cfg):
    bcfg = BrowserConfig(multiuser=True, channels_root="/tmp/web")
    servers: dict[str, FakeServer] = {}

    def factory(scfg):
        return servers.setdefault(scfg.remote_dir, FakeServer())

    app = create_app(cfg, bcfg, _scfg(cfg), server_factory=factory)
    app.testing = True
    client = app.test_client()

    state.set_queue(cfg, ["a.ogg", "b.ogg", "c.ogg"], sid="alice")
    data = client.post(
        "/api/browser/order",
        json={"query": "jazz"},
        headers={"X-Client-Id": "alice"},
    ).get_json()

    assert data["ok"]
    assert "/tmp/web/alice" in servers
    assert servers["/tmp/web/alice"].requests == ["jazz"]
    assert servers["/tmp/web/alice"].ensured >= 1
    # хвост обрезан, pending выставлен (запрос реально ушёл)
    assert state.get_queue(cfg, sid="alice") == ["a.ogg", "b.ogg"]
    assert state.is_pending(cfg, sid="alice") is True


def test_order_busy_does_not_trim_or_pend(cfg):
    bcfg = BrowserConfig(multiuser=True, channels_root="/tmp/web")
    srv = FakeServer()
    srv._put.add("request.txt")     # сервер занят
    app = create_app(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: srv)
    app.testing = True
    client = app.test_client()

    state.set_queue(cfg, ["a.ogg", "b.ogg", "c.ogg"], sid="alice")
    data = client.post(
        "/api/browser/order",
        json={"query": "jazz"},
        headers={"X-Client-Id": "alice"},
    ).get_json()

    assert data["ok"] and data.get("busy") is True
    assert srv.requests == []
    # заказ не отправлен - очередь не трогаем и pending не ставим
    assert state.get_queue(cfg, sid="alice") == ["a.ogg", "b.ogg", "c.ogg"]
    assert state.is_pending(cfg, sid="alice") is False


# --- занятый сервер: заказ чтится локально + откладывается на потом --------

def test_order_busy_installs_query_wave_local(cfg):
    """Сервер занят -> сразу ставим локальную волну (через обработчик, как вкладка
    Библиотеки), заказ откладываем; на сервер НИЧЕГО не шлём."""
    names = (
        "Queen - We Will Rock You.ogg",
        "Kino - Ya spasibo.mp3",
        "Рок - Н - Ролл.ogg",
    )
    for name in names:
        (Path(cfg.paths.library) / name).write_bytes(b"x")
    server = FakeServer(files={}, manifest="S1\nS2\n")
    server._put.add("request.txt")               # залежавшийся запрос
    client = _client(cfg, server)

    data = client.post("/api/browser/order", json={"query": "рок н ролл"}).get_json()

    assert data == {"ok": True, "local": True, "busy": True}
    sig, wave_titles, _cursor, _stall = state.wave(cfg)
    assert sig.startswith("local:")
    # Дефолтный stub игнорирует query -> обе вкладки получают те же случайные стемы.
    assert set(wave_titles) == {library_util.basename_no_ext(n) for n in names}
    assert len(state.get_queue(cfg)) <= 2
    assert state.get_pending_order(cfg) == "рок н ролл"
    assert state.is_pending(cfg) is False        # серверных файлов ещё нет
    assert server.requests == []                 # на сервер НЕ отправляли


# --- takeover через обработчик (общий селектор с вкладкой «Библиотека») -----

def _pool_of(cfg, bcfg):
    return fetcher_mod.merged_audio_names(cfg.paths.library, bcfg.archive_dir)


def _pool_norms(pool, any_format=True):
    return {
        titles_mod.normalize_title(library_util.basename_no_ext(c))
        for c in pool
        if any_format or str(c).lower().endswith(".ogg")
    }


def _norm_dedup_resolvable(items, pool, size=6):
    """Независимый эталон: norm-dedup резолвимых стемов из элементов плейлиста."""
    pn = _pool_norms(pool)
    seen: set[str] = set()
    out: list[str] = []
    for it in items:
        f = str(it.get("file") or "")
        if not f:
            continue
        stem = library_util.basename_no_ext(f)
        norm = titles_mod.normalize_title(stem)
        if not norm or norm in seen or norm not in pn:
            continue
        seen.add(norm)
        out.append(stem)
        if len(out) >= size:
            break
    return out


def _reco_capture(monkeypatch, payload, bodies):
    """Замокать urlopen движка, СНИМАЯ байты POST (для байт-равенства тел)."""
    from radio import playlist_handler as ph

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return json.dumps(payload).encode("utf-8")

    def _urlopen(req, *a, **k):
        bodies.append(getattr(req, "data", None))
        return _Resp()

    monkeypatch.setattr(ph.urllib.request, "urlopen", _urlopen)


def _reco_down(monkeypatch):
    """urlopen движка всегда падает (движок недоступен)."""
    import urllib.error
    from radio import playlist_handler as ph

    def _urlopen(req, *a, **k):
        raise urllib.error.URLError("down")

    monkeypatch.setattr(ph.urllib.request, "urlopen", _urlopen)


def _arc(tmp_path, root_names=(), nested=()):
    arc = tmp_path / "archive"
    arc.mkdir()
    for n in root_names:
        (arc / n).write_bytes(b"x")
    for rel in nested:
        p = arc / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x")
    return arc


def _reco_bcfg(tmp_path, arc):
    return dataclasses.replace(
        _bcfg(), playlist_handler="reco", archive_dir=str(arc),
        playlist_path=str(tmp_path / "playlist.json"),
    )


def test_takeover_defo_wave_matches_library_tab(cfg, tmp_path, monkeypatch):
    """Флагман: busy-takeover ставит ровно голову БИБЛИОТЕЧНОЙ выдачи движка."""
    monkeypatch.setenv("QUERY_PARSER", "rules")
    nested_rel = "music_things/music/YandexMusic/the pak - ДЭФО.flac"
    distractors = [f"Distractor {i:02d}.ogg" for i in range(1, 11)]
    arc = _arc(
        tmp_path,
        root_names=["the pak - ДЭФО (Official Music Video).ogg", *distractors],
        nested=[nested_rel],
    )
    items = [
        {"file": nested_rel, "title": "ДЭФО", "artist": "the pak", "duration_s": 200.0},
        {"file": "the pak - ДЭФО (Official Music Video).ogg",
         "title": "ДЭФО", "artist": "the pak"},
        *[{"file": n} for n in distractors],
        {"file": "ghost/nowhere - Ghost.ogg", "title": "Ghost"},   # нет на диске
    ]
    bodies: list = []
    _reco_capture(monkeypatch, {"count": len(items), "items": items}, bodies)

    bcfg = _reco_bcfg(tmp_path, arc)
    server = FakeServer(files={}, manifest="S1\nS2\n")
    server._put.add("request.txt")
    client = _client_for(cfg, bcfg, server)

    L = client.post(
        "/api/browser/playlist/order", json={"query": "дефо"}
    ).get_json()["items"]
    data = client.post("/api/browser/order", json={"query": "дефо"}).get_json()

    assert data == {"ok": True, "local": True, "busy": True}
    _sig, W, _c, _s = state.wave(cfg)
    pool = _pool_of(cfg, bcfg)
    assert W[0] == "the pak - ДЭФО"
    assert "the pak - ДЭФО (Official Music Video)" not in W     # norm-twin dedup
    assert W == _norm_dedup_resolvable(L, pool, 6)              # == голова вкладки
    pn = _pool_norms(pool, True)
    assert W and all(titles_mod.normalize_title(w) in pn for w in W)
    assert len(bodies) == 2 and bodies[0] == bodies[1]          # POST-тела байт-равны
    assert len(state.get_queue(cfg)) <= 2
    assert state.get_pending_order(cfg) == "дефо"
    assert server.requests == []


def test_takeover_unresolvable_handler_tracks_skipped(cfg, tmp_path, monkeypatch):
    """Призрачные файлы движка не попадают ни в волну, ни в очередь."""
    from test_playlist_handler import _patch_urlopen

    monkeypatch.setenv("QUERY_PARSER", "rules")
    real = [f"Real {i:02d}.ogg" for i in range(1, 9)]
    arc = _arc(tmp_path, root_names=real)
    items = [
        {"file": "ghost1.ogg"},
        {"file": "ghost/deep.ogg"},
        *[{"file": n} for n in real],
    ]
    _patch_urlopen(monkeypatch, {"items": items})

    bcfg = _reco_bcfg(tmp_path, arc)
    server = FakeServer(files={}, manifest="S1\nS2\n")
    server._put.add("request.txt")
    client = _client_for(cfg, bcfg, server)

    data = client.post("/api/browser/order", json={"query": "anything"}).get_json()
    assert data.get("local") is True
    _sig, W, _c, _s = state.wave(cfg)
    assert W and len(W) <= 6
    assert all(w != "ghost1" and w != "deep" for w in W)

    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)
    f.tick()
    q = state.get_queue(cfg)
    assert q
    for name in q:
        assert library_util.resolve_track(cfg.paths.library, str(arc), name) is not None


def test_takeover_engine_down_falls_back_to_selector(cfg, tmp_path, monkeypatch):
    """Движок недоступен -> legacy-селектор, форма ответа та же."""
    monkeypatch.setenv("QUERY_PARSER", "rules")
    arc = _arc(tmp_path, root_names=["Rock Hit.ogg", "Ballad.ogg"])
    _reco_down(monkeypatch)
    bcfg = _reco_bcfg(tmp_path, arc)
    server = FakeServer(files={}, manifest="S1\nS2\n")
    server._put.add("request.txt")
    client = _client_for(cfg, bcfg, server)

    data = client.post("/api/browser/order", json={"query": "rock"}).get_json()
    assert data == {"ok": True, "local": True, "busy": True}
    _sig, W, _c, _s = state.wave(cfg)
    assert W[0] == "Rock Hit"
    assert state.get_pending_order(cfg) == "rock"


def test_takeover_defo_fallback_folds_e(cfg, tmp_path, monkeypatch):
    """Движок мёртв: е/э-свёртка ловит «дефо»->«дэфо»; стем остаётся raw."""
    monkeypatch.setenv("QUERY_PARSER", "rules")
    arc = _arc(
        tmp_path,
        root_names=[f"Unrelated {i}.ogg" for i in range(1, 5)],
        nested=["the pak - ДЭФО.flac"],
    )
    _reco_down(monkeypatch)
    bcfg = _reco_bcfg(tmp_path, arc)
    server = FakeServer(files={}, manifest="S1\nS2\n")
    server._put.add("request.txt")
    client = _client_for(cfg, bcfg, server)

    data = client.post("/api/browser/order", json={"query": "дефо"}).get_json()
    assert data.get("local") is True
    _sig, W, _c, _s = state.wave(cfg)
    assert W[0] == "the pak - ДЭФО"                 # свёртка сработала
    assert titles_mod.normalize_title(W[0]) == "the pak дэфо"   # стем raw

    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)
    fe = f._fetcher("public")
    assert fe._library_match("the pak - ДЭФО") is not None      # резолвится


def test_takeover_handler_lock_busy_uses_legacy(cfg, tmp_path, monkeypatch):
    """Лок занят -> движок не зовём, legacy-селектор, ответ сразу."""
    import urllib.error
    from radio import playlist_handler as ph

    monkeypatch.setenv("QUERY_PARSER", "rules")
    arc = _arc(tmp_path, root_names=["Rock Hit.ogg"])
    calls = []

    def _down(req, *a, **k):
        calls.append(req)
        raise urllib.error.URLError("down")

    monkeypatch.setattr(ph.urllib.request, "urlopen", _down)
    bcfg = _reco_bcfg(tmp_path, arc)
    server = FakeServer(files={}, manifest="S1\nS2\n")
    server._put.add("request.txt")
    client = _client_for(cfg, bcfg, server)

    webapp_mod._HANDLER_WAVE_LOCK.acquire()
    try:
        data = client.post("/api/browser/order", json={"query": "rock"}).get_json()
    finally:
        webapp_mod._HANDLER_WAVE_LOCK.release()

    assert data.get("local") is True
    assert calls == []                              # движок не звался
    _sig, W, _c, _s = state.wave(cfg)
    assert W[0] == "Rock Hit"                       # legacy-селектор


def test_takeover_stub_handler_agrees_with_library_tab(cfg, tmp_path, monkeypatch):
    """Согласие «по построению» и для stub: голова библиотеки == голова волны."""
    monkeypatch.setenv("QUERY_PARSER", "rules")
    for i in range(10):
        (Path(cfg.paths.library) / f"{i:02d} - Song.ogg").write_bytes(b"x")
    bcfg = dataclasses.replace(_bcfg(), playlist_path=str(tmp_path / "playlist.json"))
    server = FakeServer(files={}, manifest="S1\nS2\n")
    server._put.add("request.txt")
    client = _client_for(cfg, bcfg, server)

    L = client.post("/api/browser/playlist/order", json={"query": "q"}).get_json()["items"]
    data = client.post("/api/browser/order", json={"query": "q"}).get_json()
    assert data.get("local") is True
    _sig, W, _c, _s = state.wave(cfg)

    assert len(L) == 10
    stems = [library_util.basename_no_ext(it["file"]) for it in L]
    assert len(W) == 6
    assert stems[: len(W)] == W


def test_deferred_sent_on_churn_stale(cfg, monkeypatch):
    """Отложенный заказ отправляется, когда сервер чурнит манифест без .ogg."""
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    state.set_pending_order(cfg, "рок н ролл")
    server = FakeServer(files={}, manifest="M0\n")
    server._put.add("request.txt")
    bcfg = dataclasses.replace(_bcfg(), wave_stall_seconds=120.0)
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)
    fe = f._fetcher("public")

    f.tick()                                     # counter 0
    t[0] += 1.0
    server.manifest = "M1\n"
    f.tick()                                     # counter 1
    t[0] += 1.0
    server.manifest = "M2\n"
    f.tick()                                     # counter 2 -> отправка

    assert server.requests == ["рок н ролл"]
    assert state.get_pending_order(cfg) == ""
    assert state.is_pending(cfg) is True
    assert fe._sig_changes == 0


def test_deferred_sent_on_takeover_timeout(cfg, monkeypatch):
    """Постоянный манифест, request.txt висит непрерывно: через
    ``order_takeover_seconds`` отложенный заказ всё равно уходит."""
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    state.set_pending_order(cfg, "рок н ролл")
    server = FakeServer(files={}, manifest="M0\n")
    server._put.add("request.txt")               # висит непрерывно
    bcfg = dataclasses.replace(_bcfg(), order_takeover_seconds=180.0)
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)

    f.tick()                                     # seen=t0
    assert server.requests == []                 # < 180с - ждём

    t[0] += 181.0
    f.tick()                                     # окно истекло -> отправка
    assert server.requests == ["рок н ролл"]
    assert state.get_pending_order(cfg) == ""
    assert state.is_pending(cfg) is True


def test_deferred_does_not_preempt_fresh_inflight(cfg, monkeypatch):
    """Свежий inflight-запрос (<окна) не перебиваем; когда сервер освободился -
    шлём ИМЕННО текст запроса (а не сид)."""
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    state.set_pending_order(cfg, "mz query")
    state.set_seed(cfg, "Seed")
    server = FakeServer(files={}, manifest="M0\n")
    server._put.add("request.txt")               # свежий запрос в полёте
    bcfg = dataclasses.replace(_bcfg(), order_takeover_seconds=180.0)
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)

    f.tick()
    assert server.requests == []                  # запрос в полёте - не трогаем

    # Сервер отдал .ogg (запрос ещё висит) - по-прежнему не отправляем.
    t[0] += 5.0
    server.files["A.ogg"] = b"x"
    server.manifest = "A\n"
    f.tick()
    assert server.requests == []
    assert "A.ogg" in state.get_queue(cfg)

    # Запрос скушен (удалён) -> отправляем отложенный заказ, не сид.
    t[0] += 5.0
    server._put.discard("request.txt")
    server.manifest = "B\n"
    f.tick()
    assert server.requests == ["mz query"]
    assert state.get_pending_order(cfg) == ""


def test_busy_zero_matches_random_wave(cfg):
    """Неподбираемый запрос -> сегодняшняя случайная волна из всего пула."""
    for i in range(1, 6):
        (Path(cfg.paths.library) / f"L{i}.ogg").write_bytes(b"x")
    server = FakeServer(files={}, manifest="S1\nS2\n")
    server._put.add("request.txt")
    client = _client(cfg, server)

    data = client.post(
        "/api/browser/order", json={"query": "zzzunmatchable"}
    ).get_json()
    assert data == {"ok": True, "local": True, "busy": True}
    sig, wave_titles, _c, _s = state.wave(cfg)
    assert sig.startswith("local:")
    assert set(wave_titles) == {f"L{i}" for i in range(1, 6)}


def test_busy_all_format_matching(cfg):
    """mp3/flac-совпадения входят при ``local_wave_any_format=True`` и
    исключаются при ``False`` (ogg-only)."""
    (Path(cfg.paths.library) / "Rock Hit.mp3").write_bytes(b"x")
    (Path(cfg.paths.library) / "Rock Anthem.ogg").write_bytes(b"x")
    (Path(cfg.paths.library) / "Rock Ballad.flac").write_bytes(b"x")

    srv_on = FakeServer(files={}, manifest="S1\nS2\n")
    srv_on._put.add("request.txt")
    data = _client_for(cfg, _bcfg(), srv_on).post(
        "/api/browser/order", json={"query": "rock"}
    ).get_json()
    assert data.get("local") is True
    titles_on = state.wave(cfg)[1]
    assert "Rock Hit" in titles_on and "Rock Ballad" in titles_on

    state.set_wave(cfg, "reset", ["X"])          # сброс перед вторым заходом
    srv_off = FakeServer(files={}, manifest="S1\nS2\n")
    srv_off._put.add("request.txt")
    data2 = _client_for(
        cfg, dataclasses.replace(_bcfg(), local_wave_any_format=False), srv_off
    ).post("/api/browser/order", json={"query": "rock"}).get_json()
    assert data2.get("local") is True
    titles_off = state.wave(cfg)[1]
    assert "Rock Anthem" in titles_off
    assert "Rock Hit" not in titles_off
    assert "Rock Ballad" not in titles_off


def test_busy_no_library_pure_busy(cfg):
    """Нет пула/``local_wave=False`` -> чистая busy-форма; заказ всё равно отложен."""
    server = FakeServer(files={}, manifest="S1\nS2\n")
    server._put.add("request.txt")
    client = _client(cfg, server)
    data = client.post("/api/browser/order", json={"query": "jazz"}).get_json()
    assert data == {"ok": True, "busy": True}     # без поля local
    assert not state.wave(cfg)[0].startswith("local:")
    assert state.get_queue(cfg) == []
    assert state.get_pending_order(cfg) == "jazz"

    # Kill switch: непустая Библиотека, но local_wave=False -> тоже чистая busy.
    (Path(cfg.paths.library) / "Song.ogg").write_bytes(b"x")
    state.clear_pending_order(cfg)
    srv2 = FakeServer(files={}, manifest="S1\nS2\n")
    srv2._put.add("request.txt")
    client2 = _client_for(cfg, dataclasses.replace(_bcfg(), local_wave=False), srv2)
    data2 = client2.post("/api/browser/order", json={"query": "jazz"}).get_json()
    assert data2 == {"ok": True, "busy": True}
    assert not state.wave(cfg)[0].startswith("local:")
    assert state.get_pending_order(cfg) == "jazz"


def test_sftp_dead_order_still_local(cfg):
    """Мёртвый SFTP (``exists`` бросает) -> заказ всё равно чтится локально."""
    (Path(cfg.paths.library) / "Hit Song.ogg").write_bytes(b"x")

    class _DeadServer(FakeServer):
        def exists(self, name):
            raise OSError("sftp dead")

    server = _DeadServer(files={}, manifest="")
    client = _client(cfg, server)
    data = client.post("/api/browser/order", json={"query": "hit song"}).get_json()

    assert data.get("local") is True and data.get("busy") is True
    assert state.wave(cfg)[0].startswith("local:")
    assert state.get_pending_order(cfg) == "hit song"


def test_deferred_survives_refetcher_restart(cfg, monkeypatch):
    """Отложенный заказ персистится: свежий фетчер ждёт окно заново, затем шлёт."""
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    state.set_pending_order(cfg, "persist me")
    server = FakeServer(files={}, manifest="M0\n")
    server._put.add("request.txt")
    bcfg = dataclasses.replace(_bcfg(), order_takeover_seconds=180.0)

    f1 = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)
    f1.tick()                                     # seen=t0
    assert server.requests == []

    # Рестарт: свежий фетчер (RAM-часы сброшены) поверх того же data-каталога.
    t[0] += 1.0
    f2 = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)
    f2.tick()                                     # cold-start: seen=t1, < окна
    assert server.requests == []                  # ещё рано
    assert state.get_pending_order(cfg) == "persist me"

    t[0] += 181.0
    f2.tick()                                     # окно истекло -> отправка
    assert server.requests == ["persist me"]
    assert state.get_pending_order(cfg) == ""


# --- честный статус: локальная волна -> без «Загружаю…» и без зелёного -----

def test_queue_pending_hidden_when_local_wave(cfg):
    """Пока играет локальная волна, /queue не сигналит pending=true."""
    (Path(cfg.paths.library) / "A.ogg").write_bytes(b"x")
    state.set_wave(cfg, "local:abc", ["A"])
    state.set_queue(cfg, ["A.ogg"])
    state.set_pending(cfg, True, ttl=300)
    assert state.is_pending(cfg) is True          # флаг в состоянии есть

    data = _client(cfg, FakeServer()).get("/api/browser/queue").get_json()
    assert data["pending"] is False               # но наружу не отдаём


def test_deferred_order_does_not_set_pending_when_local(cfg, monkeypatch):
    """Отложенный заказ уходит на сервер, но local-волна не подделывает pending."""
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    (Path(cfg.paths.library) / "A.ogg").write_bytes(b"x")
    state.set_wave(cfg, "local:seed", ["A"])
    state.set_queue(cfg, ["A.ogg"])
    state.set_pending_order(cfg, "my order")
    bcfg = dataclasses.replace(_bcfg(), order_takeover_seconds=180.0)
    server = FakeServer(files={}, manifest="M0\n")
    server._put.add("request.txt")
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)

    f.tick()                                      # seen=t0, заказ ещё не шлём
    assert server.requests == []
    t[0] += 181.0
    f.tick()                                      # stale request -> отправка

    assert server.requests == ["my order"]        # заказ ушёл
    assert state.get_pending_order(cfg) == ""
    assert state.is_pending(cfg) is False         # локальная волна -> без pending


def test_takeover_sets_health_down(cfg):
    """Busy-заказ с локальной подменой -> download.state == 'down' (не зелёный)."""
    (Path(cfg.paths.library) / "Hit Song.ogg").write_bytes(b"x")
    server = FakeServer(files={}, manifest="S1\nS2\n")
    server._put.add("request.txt")
    client = _client(cfg, server)

    data = client.post("/api/browser/order", json={"query": "hit"}).get_json()
    assert data.get("local") is True

    ok, fb = state.get_download_health(cfg)
    assert fb is not None and (ok is None or fb >= ok)
    q = client.get("/api/browser/queue").get_json()
    assert q["download"]["state"] == "down"


def test_local_wave_clears_pending(cfg, monkeypatch):
    """Установка локальной волны снимает устаревший «Загружаю волну…»."""
    import radio.wave_fetcher as wf

    t = [1_000_000.0]
    monkeypatch.setattr(wf.time, "time", lambda: t[0])
    for i in range(1, 7):
        (Path(cfg.paths.library) / f"L{i}.ogg").write_bytes(b"x")
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: FakeServer())
    fe = f._fetcher("public")

    state.set_pending(cfg, True, ttl=300)
    assert state.is_pending(cfg) is True
    assert fe._ensure_local_wave() is True
    assert state.is_pending(cfg) is False


# --- пустые сессии: is_empty / gc / пропуск в фетчере --------------------

def test_is_empty_session(cfg):
    assert state.is_empty(cfg, "brandnew") is True     # нет файла -> пусто
    state.set_queue(cfg, ["a.ogg"], sid="brandnew")
    assert state.is_empty(cfg, "brandnew") is False


def test_is_empty_false_when_wave_titles(cfg):
    state.set_wave(cfg, "sig", ["Track"], sid="wavesid")
    assert state.is_empty(cfg, "wavesid") is False


def test_gc_removes_old_empty_session(cfg):
    p = _session_dir(cfg, "oldempty")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("{}", encoding="utf-8")
    old = time.time() - 7200
    os.utime(p, (old, old))
    assert state.gc(cfg, ttl_seconds=604800, empty_ttl=3600) == 1
    assert not p.exists()


def test_gc_keeps_recent_empty_session(cfg):
    p = _session_dir(cfg, "fresh")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("{}", encoding="utf-8")
    assert state.gc(cfg, ttl_seconds=604800, empty_ttl=3600) == 0
    assert p.exists()


def test_gc_keeps_old_nonempty_session(cfg):
    p = _session_dir(cfg, "busy")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('{"queue": ["a.ogg"]}', encoding="utf-8")
    old = time.time() - 7200
    os.utime(p, (old, old))
    assert state.gc(cfg, ttl_seconds=604800, empty_ttl=3600) == 0
    assert p.exists()


def test_fetcher_skips_empty_session(cfg):
    """Пустую сессию (touch без заказа) фетчер не обслуживает - без SFTP."""
    bcfg = BrowserConfig(multiuser=True, channels_root="/tmp/web")
    calls: list[str] = []

    def factory(scfg):
        calls.append(scfg.remote_dir)
        return FakeServer()

    state.touch(cfg, "ghost")
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=factory)
    f.tick()
    assert calls == []


# --- изолированный read-only API плейлиста библиотеки --------------------

def _playlist_bcfg(tmp_path, playlist_path=None):
    """BrowserConfig с временными ``playlist_path``/``archive_dir``.

    Кэш mp3 по умолчанию выключен: тесты не должны запускать ffmpeg/греть
    каталог. Тесты кэша включают его явно (``transcode_cache_mb``).
    """
    return dataclasses.replace(
        _bcfg(),
        playlist_path=str(playlist_path or (tmp_path / "playlist.json")),
        archive_dir=str(tmp_path / "archive"),
        transcode_cache_mb=0,
    )


def _write_playlist(path, tracks, version=1):
    path.write_text(
        json.dumps({"version": version, "name": "library", "tracks": tracks}),
        encoding="utf-8",
    )


def test_playlist_endpoint_items_with_url_and_cover(cfg, tmp_path):
    arc = tmp_path / "archive"
    arc.mkdir()
    (arc / "disk song.ogg").write_bytes(b"D")
    (arc / "disk song.jpg").write_bytes(b"DJ")
    (Path(cfg.paths.library) / "int song.ogg").write_bytes(b"I")

    p = tmp_path / "playlist.json"
    _write_playlist(
        p,
        [
            {"id": "disk:disk song.ogg", "source": "disk", "file": "disk song.ogg",
             "title": "D", "artist": "A", "cover": True, "duration": None},
            {"id": "internal:int song.ogg", "source": "internal", "file": "int song.ogg",
             "title": "I", "artist": "B", "cover": True, "duration": None},
        ],
        version=2,
    )
    bcfg = _playlist_bcfg(tmp_path, p)
    data = _client_for(cfg, bcfg, FakeServer()).get("/api/browser/playlist").get_json()

    assert data["version"] == 2 and data["count"] == 2
    by_id = {it["id"]: it for it in data["items"]}
    disk = by_id["disk:disk song.ogg"]
    assert disk["url"] == "/api/browser/track/disk/disk%20song.ogg"
    assert disk["cover_url"] == "/api/browser/trackcover/disk/disk%20song.jpg"
    internal = by_id["internal:int song.ogg"]
    assert internal["url"] == "/api/browser/track/internal/int%20song.ogg"
    assert internal["cover_url"] is None            # нет парного .jpg
    # исходные ключи трека сохранены
    assert disk["duration"] is None and disk["artist"] == "A"
    assert internal["source"] == "internal" and internal["file"] == "int song.ogg"


def test_playlist_missing_or_invalid_returns_empty(cfg, tmp_path):
    client = _client_for(cfg, _playlist_bcfg(tmp_path), FakeServer())
    assert client.get("/api/browser/playlist").get_json() == {
        "version": 1, "count": 0, "items": [],
    }

    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    client = _client_for(cfg, _playlist_bcfg(tmp_path, bad), FakeServer())
    assert client.get("/api/browser/playlist").get_json() == {
        "version": 1, "count": 0, "items": [],
    }


def test_track_route_serves_both_roots(cfg, tmp_path):
    arc = tmp_path / "archive"
    arc.mkdir()
    (arc / "disk.ogg").write_bytes(b"DISK")
    (Path(cfg.paths.library) / "int.ogg").write_bytes(b"INT")
    client = _client_for(cfg, _playlist_bcfg(tmp_path), FakeServer())

    assert client.get("/api/browser/track/internal/int.ogg").data == b"INT"
    assert client.get("/api/browser/track/disk/disk.ogg").data == b"DISK"


def test_track_route_rejects_traversal_absolute_and_non_audio(cfg, tmp_path):
    arc = tmp_path / "archive"
    arc.mkdir()
    (arc / "ok.ogg").write_bytes(b"x")
    client = _client_for(cfg, _playlist_bcfg(tmp_path), FakeServer())

    for source in ("internal", "disk"):
        assert client.get(f"/api/browser/track/{source}/../../etc/passwd").status_code == 404
        assert client.get(f"/api/browser/track/{source}/notaudio.txt").status_code == 404
    assert client.get("/api/browser/track/disk/missing.ogg").status_code == 404

    # Абсолютный путь через HTTP всегда приходит без ведущего «/» (слаг пути),
    # поэтому защиту от него проверяем на самом резолвере - он же используется
    # обоими корнями.
    assert library_util.resolve_in(cfg.paths.library, "/etc/passwd") is None
    assert library_util.resolve_in(str(arc), "/etc/passwd") is None


def test_track_route_unknown_source_is_404(cfg, tmp_path):
    client = _client_for(cfg, _playlist_bcfg(tmp_path), FakeServer())
    assert client.get("/api/browser/track/bogus/x.ogg").status_code == 404
    assert client.get("/api/browser/trackcover/bogus/x.jpg").status_code == 404


def test_trackcover_route_serves_and_404(cfg, tmp_path):
    arc = tmp_path / "archive"
    arc.mkdir()
    (arc / "d.ogg").write_bytes(b"D")
    (arc / "d.jpg").write_bytes(b"DJ")
    (Path(cfg.paths.library) / "i.ogg").write_bytes(b"I")
    client = _client_for(cfg, _playlist_bcfg(tmp_path), FakeServer())

    # контракт: URL строится как quote(base + '.jpg')
    assert client.get("/api/browser/trackcover/disk/d.jpg").data == b"DJ"
    # и по имени аудио парная обложка тоже выводится
    assert client.get("/api/browser/trackcover/disk/d.ogg").data == b"DJ"
    assert client.get("/api/browser/trackcover/internal/i.jpg").status_code == 404
    assert client.get("/api/browser/trackcover/internal/i.ogg").status_code == 404


# --- экспорт подборки одним ZIP (POST .../export-zip) ---------------------

def _zip_payload(folder, records, fmt=None):
    payload = {"source": "disk", "folder": folder, "files": records}
    if fmt is not None:
        payload["format"] = fmt
    return payload


def test_export_zip_packages_disk_tracks(cfg, tmp_path):
    """ZIP: disk-треки переименованы (артист-название), коллизии - ``(2)``,
    не-аудио/битые/выходящие за корень пропущены, есть ``.m3u8``."""
    arc = tmp_path / "archive"
    arc.mkdir()
    (arc / "a1.ogg").write_bytes(b"ONE")
    (arc / "a2.ogg").write_bytes(b"TWO")
    (arc / "a1.jpg").write_bytes(b"COVER")            # обложку не пакуем
    (arc / "notes.txt").write_bytes(b"x")             # не аудио
    client = _client_for(cfg, _playlist_bcfg(tmp_path), FakeServer())

    payload = _zip_payload("Моя подборка", [
        {"file": "a1.ogg", "artist": "Артист", "title": "Песня", "ext": ".ogg"},
        {"file": "a2.ogg", "artist": "Артист", "title": "Песня", "ext": ".ogg"},
        {"file": "a1.jpg", "artist": "X", "title": "Y", "ext": ".jpg"},
        {"file": "notes.txt", "artist": "X", "title": "Y", "ext": ".txt"},
        {"file": "missing.ogg", "artist": "X", "title": "Y", "ext": ".ogg"},
        {"file": "../../etc/passwd", "artist": "X", "title": "Y", "ext": ""},
    ], fmt="original")
    resp = client.post("/api/browser/export-zip", json=payload)

    assert resp.status_code == 200
    assert resp.headers["Content-Type"].startswith("application/zip")
    assert "attachment" in resp.headers["Content-Disposition"]

    with zipfile.ZipFile(io.BytesIO(resp.data)) as zf:
        names = zf.namelist()
        base = "Моя подборка/"
        assert f"{base}Артист - Песня.ogg" in names
        assert f"{base}Артист - Песня (2).ogg" in names     # коллизия имён
        assert not any(n.endswith(".jpg") for n in names)
        assert not any(n.endswith(".txt") for n in names)
        assert not any("passwd" in n for n in names)
        assert any(n.endswith(".m3u8") for n in names)
        assert zf.read(f"{base}Артист - Песня.ogg") == b"ONE"
        m3u = zf.read(next(n for n in names if n.endswith(".m3u8"))).decode("utf-8")
        assert "#EXTM3U" in m3u and "Артист - Песня.ogg" in m3u


def test_export_zip_accepts_json_body_and_internal_source(cfg, tmp_path):
    """JSON-тело вместо form-поля; источник ``internal`` (library) тоже работает."""
    (Path(cfg.paths.library) / "int.ogg").write_bytes(b"INT")
    client = _client_for(cfg, _playlist_bcfg(tmp_path), FakeServer())
    payload = {
        "source": "internal",
        "folder": "",
        "format": "original",
        "files": [{"file": "int.ogg", "artist": "", "title": "", "ext": ".ogg"}],
    }
    resp = client.post("/api/browser/export-zip", json=payload)
    assert resp.status_code == 200
    with zipfile.ZipFile(io.BytesIO(resp.data)) as zf:
        names = zf.namelist()
    assert any(n.endswith("/int.ogg") for n in names)      # пустые теги → имя файла
    assert any(n.endswith(".m3u8") for n in names)


def test_export_zip_validation_errors(cfg, tmp_path):
    client = _client_for(cfg, _playlist_bcfg(tmp_path), FakeServer())
    base = "/api/browser/export-zip"

    assert client.post(base).status_code == 400                       # нет payload
    assert client.post(base, data={"payload": "{not json"}).status_code == 400
    assert client.post(
        base, json={"source": "bogus", "files": [{"file": "x.ogg"}]}
    ).status_code == 400
    assert client.post(base, json={"source": "disk", "files": []}).status_code == 400
    assert client.post(
        base, json={"source": "disk", "files": [{"file": "missing.ogg"}]}
    ).status_code == 400


def test_export_zip_spools_into_export_temp_dir_and_cleans_up(cfg, tmp_path, monkeypatch):
    """Временный ZIP пишется в ``export_temp_dir`` и удаляется после ответа."""
    arc = tmp_path / "archive"
    arc.mkdir()
    (arc / "a.ogg").write_bytes(b"ONE")
    export_dir = tmp_path / "export_spool"
    bcfg = dataclasses.replace(_playlist_bcfg(tmp_path), export_temp_dir=str(export_dir))
    client = _client_for(cfg, bcfg, FakeServer())

    # Ловим настоящий Response: тестовый клиент оборачивает его и теряет
    # call_on_close, поэтому проверяем очистку на нём напрямую.
    captured = {}
    real_send = library_routes.send_file

    def _capture(*args, **kwargs):
        response = real_send(*args, **kwargs)
        captured["response"] = response
        return response

    monkeypatch.setattr(library_routes, "send_file", _capture)

    payload = _zip_payload("Подборка", [
        {"file": "a.ogg", "artist": "A", "title": "B", "ext": ".ogg"},
    ], fmt="original")
    resp = client.post("/api/browser/export-zip", json=payload)

    assert resp.status_code == 200
    assert resp.headers["Content-Type"].startswith("application/zip")
    assert resp.data[:2] == b"PK"
    # архив собран внутри export_temp_dir (а не в системном /tmp)
    assert len(list(export_dir.glob("*.zip"))) == 1
    # после закрытия ответа временный архив убран (call_on_close)
    captured["response"].close()
    assert list(export_dir.glob("*.zip")) == []


def test_export_zip_insufficient_storage_returns_507(cfg, tmp_path, monkeypatch):
    """Не хватает места (pre-flight) -> 507 JSON, без частичного файла и без 500."""
    arc = tmp_path / "archive"
    arc.mkdir()
    (arc / "a.ogg").write_bytes(b"ONE")
    export_dir = tmp_path / "export_spool"
    bcfg = dataclasses.replace(_playlist_bcfg(tmp_path), export_temp_dir=str(export_dir))
    client = _client_for(cfg, bcfg, FakeServer())

    # Свободного места меньше, чем нужно (+ запас) - срабатывает guard.
    monkeypatch.setattr(
        "radio.browser.export.shutil.disk_usage",
        lambda _path: SimpleNamespace(total=1, used=1, free=1024),
    )
    payload = _zip_payload("Подборка", [
        {"file": "a.ogg", "artist": "A", "title": "B", "ext": ".ogg"},
    ], fmt="original")
    resp = client.post("/api/browser/export-zip", json=payload)

    assert resp.status_code == 507
    body = resp.get_json()
    assert body["ok"] is False and body["error"]
    # частичный архив не создан
    assert list(export_dir.glob("*.zip")) == []


def test_export_zip_creates_missing_export_temp_dir(cfg, tmp_path):
    """Если каталог экспорта отсутствует - он создаётся на лету."""
    arc = tmp_path / "archive"
    arc.mkdir()
    (arc / "a.ogg").write_bytes(b"ONE")
    export_dir = tmp_path / "nested" / "export_spool"
    assert not export_dir.exists()
    bcfg = dataclasses.replace(_playlist_bcfg(tmp_path), export_temp_dir=str(export_dir))
    client = _client_for(cfg, bcfg, FakeServer())

    payload = _zip_payload("Подборка", [
        {"file": "a.ogg", "artist": "A", "title": "B", "ext": ".ogg"},
    ], fmt="original")
    resp = client.post("/api/browser/export-zip", json=payload)

    assert resp.status_code == 200
    assert export_dir.is_dir()


def _fake_ffmpeg_run(calls):
    """Фейковый ``subprocess.run``: пишет байты в выходной файл (последний арг)."""
    def run(cmd, **kwargs):
        calls.append(list(cmd))
        Path(cmd[-1]).write_bytes(b"MP3DATA")
        return SimpleNamespace(returncode=0)
    return run


def _ffmpeg_only(name):
    """``shutil.which``-заглушка: доступен только ffmpeg (без nice/ionice)."""
    return "ffmpeg" if name == "ffmpeg" else None


def test_export_zip_mp3_default_transcodes_non_mp3(cfg, tmp_path, monkeypatch):
    """Без ``format`` -> дефолт mp3: не-mp3 перекодируется (libmp3lame, V0),
    в ZIP и ``.m3u8`` попадает ``.mp3``-имя."""
    arc = tmp_path / "archive"
    arc.mkdir()
    (arc / "a.flac").write_bytes(b"FLACDATA")
    client = _client_for(cfg, _playlist_bcfg(tmp_path), FakeServer())

    calls = []
    monkeypatch.setattr(export_mod.shutil, "which", _ffmpeg_only)
    monkeypatch.setattr(export_mod.subprocess, "run", _fake_ffmpeg_run(calls))

    payload = _zip_payload("Подборка", [
        {"file": "a.flac", "artist": "A", "title": "B", "ext": ".flac"},
    ])
    resp = client.post("/api/browser/export-zip", json=payload)

    assert resp.status_code == 200
    assert resp.headers.get("X-Skipped-Tracks") == "0"
    with zipfile.ZipFile(io.BytesIO(resp.data)) as zf:
        names = zf.namelist()
        assert "Подборка/A - B.mp3" in names
        assert not any(n.endswith(".flac") for n in names)
        assert zf.read("Подборка/A - B.mp3") == b"MP3DATA"
        m3u = zf.read(next(n for n in names if n.endswith(".m3u8"))).decode("utf-8")
    assert "A - B.mp3" in m3u
    assert calls, "ffmpeg должен быть вызван"
    assert "libmp3lame" in calls[0]
    assert "-q:a" in calls[0] and "0" in calls[0]        # V0 по умолчанию
    assert calls[0][-1].endswith(".mp3")


def test_export_zip_mp3_source_passthrough_no_transcode(cfg, tmp_path, monkeypatch):
    """mp3-источник копируется как есть: ffmpeg не вызывается, байты не меняются."""
    arc = tmp_path / "archive"
    arc.mkdir()
    (arc / "a.mp3").write_bytes(b"ID3ORIGINAL")
    client = _client_for(cfg, _playlist_bcfg(tmp_path), FakeServer())

    calls = []
    monkeypatch.setattr(export_mod.shutil, "which", _ffmpeg_only)
    monkeypatch.setattr(export_mod.subprocess, "run", _fake_ffmpeg_run(calls))

    payload = _zip_payload("Подборка", [
        {"file": "a.mp3", "artist": "A", "title": "B", "ext": ".mp3"},
    ])
    resp = client.post("/api/browser/export-zip", json=payload)

    assert resp.status_code == 200
    with zipfile.ZipFile(io.BytesIO(resp.data)) as zf:
        assert zf.read("Подборка/A - B.mp3") == b"ID3ORIGINAL"
    assert calls == []                                    # без транскода


def test_export_zip_original_format_keeps_source(cfg, tmp_path, monkeypatch):
    """``format: "original"`` -> исходные файлы, без транскода."""
    arc = tmp_path / "archive"
    arc.mkdir()
    (arc / "a.flac").write_bytes(b"FLACDATA")
    client = _client_for(cfg, _playlist_bcfg(tmp_path), FakeServer())

    calls = []
    monkeypatch.setattr(export_mod.shutil, "which", _ffmpeg_only)
    monkeypatch.setattr(export_mod.subprocess, "run", _fake_ffmpeg_run(calls))

    payload = _zip_payload("Подборка", [
        {"file": "a.flac", "artist": "A", "title": "B", "ext": ".flac"},
    ], fmt="original")
    resp = client.post("/api/browser/export-zip", json=payload)

    assert resp.status_code == 200
    with zipfile.ZipFile(io.BytesIO(resp.data)) as zf:
        names = zf.namelist()
        assert zf.read("Подборка/A - B.flac") == b"FLACDATA"
        assert not any(n.endswith(".mp3") for n in names)
    assert calls == []                                    # original не транскодит


def test_export_zip_ffmpeg_missing_skips_non_mp3(cfg, tmp_path, monkeypatch):
    """Нет ffmpeg -> не-mp3 пропускается, mp3 отдаётся, запрос успешен (200)."""
    arc = tmp_path / "archive"
    arc.mkdir()
    (arc / "a.flac").write_bytes(b"FLACDATA")
    (arc / "b.mp3").write_bytes(b"MP3ORIG")
    client = _client_for(cfg, _playlist_bcfg(tmp_path), FakeServer())

    monkeypatch.setattr(export_mod.shutil, "which", lambda name: None)   # нет ffmpeg
    payload = _zip_payload("Подборка", [
        {"file": "a.flac", "artist": "A", "title": "B", "ext": ".flac"},
        {"file": "b.mp3", "artist": "C", "title": "D", "ext": ".mp3"},
    ])
    resp = client.post("/api/browser/export-zip", json=payload)

    assert resp.status_code == 200
    assert resp.headers.get("X-Skipped-Tracks") == "1"
    with zipfile.ZipFile(io.BytesIO(resp.data)) as zf:
        names = zf.namelist()
        assert "Подборка/C - D.mp3" in names
        assert zf.read("Подборка/C - D.mp3") == b"MP3ORIG"
        assert not any(n.endswith(".flac") for n in names)


def test_export_zip_mp3_embeds_sibling_cover(cfg, tmp_path, monkeypatch):
    """Парная ``.jpg`` встраивается в MP3 как attached_pic (map 0:a + 1:v)."""
    arc = tmp_path / "archive"
    arc.mkdir()
    (arc / "a.flac").write_bytes(b"FLACDATA")
    (arc / "a.jpg").write_bytes(b"COVERJPG")
    client = _client_for(cfg, _playlist_bcfg(tmp_path), FakeServer())

    calls = []
    monkeypatch.setattr(export_mod.shutil, "which", _ffmpeg_only)
    monkeypatch.setattr(export_mod.subprocess, "run", _fake_ffmpeg_run(calls))

    payload = _zip_payload("Подборка", [
        {"file": "a.flac", "artist": "A", "title": "B", "ext": ".flac"},
    ])
    resp = client.post("/api/browser/export-zip", json=payload)

    assert resp.status_code == 200
    assert calls
    cmd = calls[0]
    assert str(arc / "a.jpg") in cmd                     # обложка вторым -i
    assert "attached_pic" in cmd
    assert "0:a" in cmd and "1:v" in cmd                 # -map 0:a -map 1:v
    assert "artist=A" in cmd and "title=B" in cmd


def test_playlist_api_is_read_only(cfg, tmp_path):
    """Три новых роута не создают состояние/очередь/sid и ничего не пишут."""
    arc = tmp_path / "archive"
    arc.mkdir()
    (arc / "d.ogg").write_bytes(b"D")
    p = tmp_path / "playlist.json"
    _write_playlist(p, [{"id": "disk:d.ogg", "source": "disk", "file": "d.ogg",
                         "title": "D", "artist": "", "cover": False, "duration": None}])
    client = _client_for(cfg, _playlist_bcfg(tmp_path, p), FakeServer())

    assert client.get("/api/browser/playlist").status_code == 200
    assert client.get("/api/browser/track/disk/d.ogg").status_code == 200
    assert not (Path(cfg.paths.data) / "browser_state.json").exists()
    assert not (Path(cfg.paths.data) / "browser_sessions").exists()


# --- удаление из JSON-плейлиста (POST .../playlist/remove) -----------------

def _track(tid, source, file):
    return {"id": tid, "source": source, "file": file, "title": file,
            "artist": "", "cover": False, "duration": None}


def _three_track_playlist(tmp_path, version=3):
    p = tmp_path / "playlist.json"
    _write_playlist(
        p,
        [_track("disk:a.ogg", "disk", "a.ogg"),
         _track("internal:b.ogg", "internal", "b.ogg"),
         _track("disk:c.ogg", "disk", "c.ogg")],
        version=version,
    )
    return p


def test_playlist_remove_one(cfg, tmp_path):
    arc = tmp_path / "archive"
    arc.mkdir()
    p = _three_track_playlist(tmp_path)
    client = _client_for(cfg, _playlist_bcfg(tmp_path, p), FakeServer())

    data = client.post(
        "/api/browser/playlist/remove", json={"items": ["disk:a.ogg"]}
    ).get_json()

    assert data["ok"] is True and data["count"] == 2
    ids = [it["id"] for it in data["items"]]
    assert "disk:a.ogg" not in ids
    assert ids == ["internal:b.ogg", "disk:c.ogg"]
    # оставшиеся пункты - того же shape, что у GET
    assert data["items"][0]["url"] == "/api/browser/track/internal/b.ogg"

    # файл на диске обновлён, сырая структура сохранена
    raw = json.loads(p.read_text(encoding="utf-8"))
    assert raw["version"] == 3 and raw["name"] == "library"
    assert [t["id"] for t in raw["tracks"]] == ["internal:b.ogg", "disk:c.ogg"]
    assert not (tmp_path / "playlist.json.tmp").exists()   # tmp убран

    # последующий GET отражает удаление
    assert client.get("/api/browser/playlist").get_json()["count"] == 2


def test_playlist_remove_multiple(cfg, tmp_path):
    arc = tmp_path / "archive"
    arc.mkdir()
    p = _three_track_playlist(tmp_path)
    client = _client_for(cfg, _playlist_bcfg(tmp_path, p), FakeServer())

    data = client.post(
        "/api/browser/playlist/remove",
        json={"items": ["disk:a.ogg", "internal:b.ogg"]},
    ).get_json()

    assert data["count"] == 1
    assert [it["id"] for it in data["items"]] == ["disk:c.ogg"]
    raw = json.loads(p.read_text(encoding="utf-8"))
    assert [t["id"] for t in raw["tracks"]] == ["disk:c.ogg"]


def test_playlist_remove_unknown_and_malformed_is_noop(cfg, tmp_path):
    arc = tmp_path / "archive"
    arc.mkdir()
    p = _three_track_playlist(tmp_path)
    before = p.read_text(encoding="utf-8")
    client = _client_for(cfg, _playlist_bcfg(tmp_path, p), FakeServer())

    data = client.post(
        "/api/browser/playlist/remove", json={"items": ["bogus:id"]}
    ).get_json()
    assert data["ok"] is True and data["count"] == 3
    assert [it["id"] for it in data["items"]] == [
        "disk:a.ogg", "internal:b.ogg", "disk:c.ogg",
    ]
    # неизвестный id - действительно no-op: файл побайтово не изменился
    assert p.read_text(encoding="utf-8") == before

    # отсутствующий/не-список items - тоже no-op
    for body in ({}, {"items": "disk:a.ogg"}, {"items": None}):
        resp = client.post("/api/browser/playlist/remove", json=body).get_json()
        assert resp["ok"] is True and resp["count"] == 3
    assert p.read_text(encoding="utf-8") == before


def test_playlist_remove_missing_or_invalid_file(cfg, tmp_path):
    # файла нет
    client = _client_for(cfg, _playlist_bcfg(tmp_path), FakeServer())
    assert client.post(
        "/api/browser/playlist/remove", json={"items": ["disk:a.ogg"]}
    ).get_json() == {"ok": True, "count": 0, "items": []}

    # файл битый
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    client = _client_for(cfg, _playlist_bcfg(tmp_path, bad), FakeServer())
    assert client.post(
        "/api/browser/playlist/remove", json={"items": ["disk:a.ogg"]}
    ).get_json() == {"ok": True, "count": 0, "items": []}


def test_playlist_remove_is_isolated_from_state(cfg, tmp_path):
    arc = tmp_path / "archive"
    arc.mkdir()
    p = _three_track_playlist(tmp_path)
    client = _client_for(cfg, _playlist_bcfg(tmp_path, p), FakeServer())

    assert client.post(
        "/api/browser/playlist/remove", json={"items": ["disk:a.ogg"]}
    ).status_code == 200
    # волна/очередь/sid не созданы и не тронуты
    assert not (Path(cfg.paths.data) / "browser_state.json").exists()
    assert not (Path(cfg.paths.data) / "browser_sessions").exists()
    assert state.get_queue(cfg) == []


# --- персональные плейлисты (сид-изоляция + обработчик запросов) ----------

def _sid_playlist_path(cfg, sid):
    return Path(cfg.paths.data) / "library_playlists" / f"{sid}.json"


def test_playlist_get_and_remove_isolated_by_sid(cfg, tmp_path):
    arc = tmp_path / "archive"
    arc.mkdir()
    p = tmp_path / "playlist.json"  # легаси "public"
    _write_playlist(p, [_track("disk:pub.ogg", "disk", "pub.ogg")])
    bcfg = _playlist_bcfg(tmp_path, p)
    client = _client_for(cfg, bcfg, FakeServer())

    alice_path = _sid_playlist_path(cfg, "alice")
    alice_path.parent.mkdir(parents=True, exist_ok=True)
    alice_path.write_text(json.dumps({
        "version": 1, "name": "alice",
        "tracks": [_track("internal:a1.ogg", "internal", "a1.ogg"),
                   _track("internal:a2.ogg", "internal", "a2.ogg")],
    }), encoding="utf-8")

    # GET отдаёт каждому свой список
    alice = client.get("/api/browser/playlist", headers={"X-Client-Id": "alice"}).get_json()
    pub = client.get("/api/browser/playlist").get_json()
    assert [it["id"] for it in alice["items"]] == ["internal:a1.ogg", "internal:a2.ogg"]
    assert [it["id"] for it in pub["items"]] == ["disk:pub.ogg"]

    # remove у alice не трогает public и наоборот
    client.post("/api/browser/playlist/remove", json={"items": ["internal:a1.ogg"]},
                headers={"X-Client-Id": "alice"})
    assert client.get("/api/browser/playlist",
                      headers={"X-Client-Id": "alice"}).get_json()["count"] == 1
    assert client.get("/api/browser/playlist").get_json()["count"] == 1
    raw_pub = json.loads(p.read_text(encoding="utf-8"))
    assert [t["id"] for t in raw_pub["tracks"]] == ["disk:pub.ogg"]
    # физических файлов не касаемся
    assert not (Path(cfg.paths.library) / "a1.ogg").exists()


def test_playlist_order_replaces_only_caller_and_stores_per_sid(cfg, tmp_path):
    for n in ("A - One.ogg", "B - Two.ogg", "C - Three.ogg", "D - Four.ogg",
              "E - Five.ogg", "F - Six.ogg"):
        (Path(cfg.paths.library) / n).write_bytes(b"x")
    bcfg = _playlist_bcfg(tmp_path)
    client = _client_for(cfg, bcfg, FakeServer())

    data = client.post("/api/browser/playlist/order", json={"query": "рок"},
                       headers={"X-Client-Id": "alice"}).get_json()
    assert data["ok"] is True and data["accepted"] is True
    assert data["message"] == "Запрос принят"
    assert data["count"] == 6  # дефолт 20, в библиотеке всего 6 файлов
    assert all(it["source"] == "internal" for it in data["items"])
    for it in data["items"]:
        assert it["url"].startswith("/api/browser/track/internal/")

    # файл появился именно у alice, public не создан
    assert _sid_playlist_path(cfg, "alice").exists()
    assert not (tmp_path / "playlist.json").exists()

    # повторный GET alice возвращает тот же список
    again = client.get("/api/browser/playlist",
                       headers={"X-Client-Id": "alice"}).get_json()
    assert [it["id"] for it in again["items"]] == [it["id"] for it in data["items"]]

    # другой sid не затронут и получает свой (иной) список
    bob = client.post("/api/browser/playlist/order", json={"query": "рок"},
                      headers={"X-Client-Id": "bob"}).get_json()
    assert [it["id"] for it in bob["items"]] != [it["id"] for it in data["items"]]
    assert client.get("/api/browser/playlist",
                      headers={"X-Client-Id": "alice"}).get_json()["count"] == 6


def _ten_track_library(cfg):
    for n in range(10):
        (Path(cfg.paths.library) / f"{n:02d} - Song.ogg").write_bytes(b"x")


def test_playlist_order_honors_requested_count(cfg, tmp_path):
    """``count`` из тела (JSON и form) задаёт размер подборки, а не дефолт."""
    _ten_track_library(cfg)
    bcfg = _playlist_bcfg(tmp_path)
    client = _client_for(cfg, bcfg, FakeServer())

    data = client.post("/api/browser/playlist/order", json={"query": "рок", "count": 3},
                       headers={"X-Client-Id": "alice"}).get_json()
    assert data["ok"] is True and data["accepted"] is True
    assert data["count"] == 3
    assert len(data["items"]) == 3

    # form-тело читается так же, как query
    form = client.post("/api/browser/playlist/order",
                       data={"query": "рок", "count": "4"},
                       headers={"X-Client-Id": "bob"}).get_json()
    assert form["count"] == 4
    assert len(form["items"]) == 4

    # count не больше, чем файлов в библиотеке
    size = client.post("/api/browser/playlist/order",
                       json={"query": "рок", "count": 100000},
                       headers={"X-Client-Id": "carol"}).get_json()
    assert size["count"] == 10


def test_playlist_order_count_clamped_to_max(cfg, tmp_path):
    """Запрошенный размер обрезается до ``max_playlist_size``."""
    _ten_track_library(cfg)
    bcfg = dataclasses.replace(_playlist_bcfg(tmp_path), max_playlist_size=4)
    client = _client_for(cfg, bcfg, FakeServer())

    data = client.post("/api/browser/playlist/order", json={"query": "рок", "count": 999},
                       headers={"X-Client-Id": "alice"}).get_json()
    assert data["count"] == 4

    # нижняя граница - 1 (0/отрицательное не обнуляет подборку)
    zero = client.post("/api/browser/playlist/order", json={"query": "рок", "count": 0},
                       headers={"X-Client-Id": "bob"}).get_json()
    assert zero["count"] == 1


def test_playlist_order_count_falls_back_to_default(cfg, tmp_path):
    """Отсутствующий/невалидный ``count`` → ``default_playlist_size``."""
    _ten_track_library(cfg)
    bcfg = dataclasses.replace(_playlist_bcfg(tmp_path), default_playlist_size=3)
    client = _client_for(cfg, bcfg, FakeServer())

    missing = client.post("/api/browser/playlist/order", json={"query": "рок"},
                          headers={"X-Client-Id": "alice"}).get_json()
    assert missing["count"] == 3

    for bad in ("abc", None, [], {}):
        data = client.post("/api/browser/playlist/order",
                           json={"query": "рок", "count": bad},
                           headers={"X-Client-Id": "bob"}).get_json()
        assert data["count"] == 3


def test_playlist_order_engine_empty_keeps_existing(cfg, tmp_path, monkeypatch):
    from radio import playlist_handler as ph

    alice_path = _sid_playlist_path(cfg, "alice")
    alice_path.parent.mkdir(parents=True, exist_ok=True)
    _write_playlist(alice_path, [_track("disk:keep.ogg", "disk", "keep.ogg")])

    bcfg = dataclasses.replace(_playlist_bcfg(tmp_path), playlist_handler="reco")

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return json.dumps({"items": []}).encode("utf-8")

    monkeypatch.setattr(ph.urllib.request, "urlopen", lambda *a, **k: _Resp())

    client = _client_for(cfg, bcfg, FakeServer())
    data = client.post("/api/browser/playlist/order", json={"query": "рок"},
                       headers={"X-Client-Id": "alice"}).get_json()

    assert data["ok"] is True
    assert data["accepted"] is True
    assert data["count"] == 0 and data["items"] == []
    # существующий плейлист НЕ затёрт пустым ответом движка
    kept = client.get("/api/browser/playlist",
                      headers={"X-Client-Id": "alice"}).get_json()
    assert [it["id"] for it in kept["items"]] == ["disk:keep.ogg"]


def test_playlist_order_requires_query(cfg, tmp_path):
    client = _client_for(cfg, _playlist_bcfg(tmp_path), FakeServer())
    resp = client.post("/api/browser/playlist/order", json={"query": "  "})
    assert resp.status_code == 400
    assert resp.get_json()["ok"] is False


def test_playlist_order_empty_library_accepted_without_touching_playlist(cfg, tmp_path):
    (tmp_path / "archive").mkdir()
    client = _client_for(cfg, _playlist_bcfg(tmp_path), FakeServer())
    data = client.post("/api/browser/playlist/order", json={"query": "q"},
                       headers={"X-Client-Id": "alice"}).get_json()
    assert data["accepted"] is True and data["count"] == 0
    # пустой результат не создаёт/не трогает персональный плейлист
    assert not _sid_playlist_path(cfg, "alice").exists()


def test_playlist_order_does_not_touch_state_or_files(cfg, tmp_path):
    (Path(cfg.paths.library) / "X - Song.ogg").write_bytes(b"x")
    client = _client_for(cfg, _playlist_bcfg(tmp_path), FakeServer())
    client.post("/api/browser/playlist/order", json={"query": "q"},
                headers={"X-Client-Id": "alice"})
    # read-only sid: сессия/очередь не создаются
    assert not (Path(cfg.paths.data) / "browser_state.json").exists()
    assert not (Path(cfg.paths.data) / "browser_sessions").exists()
    # физический файл на месте
    assert (Path(cfg.paths.library) / "X - Song.ogg").exists()


def test_playlist_order_warms_flac_transcode_cache(cfg, tmp_path, monkeypatch):
    """Заказ плейлиста фоново греет mp3-кэш только для FLAC-ов."""
    from radio import playlist_handler as ph
    from radio.browser.routes import order as order_routes

    arc = tmp_path / "archive"
    arc.mkdir()
    (arc / "song.flac").write_bytes(b"FLACDATA")
    bcfg = dataclasses.replace(_playlist_bcfg(tmp_path), transcode_cache_mb=64)
    monkeypatch.setattr(order_routes, "_ffmpeg_bin", lambda _b: "ffmpeg")
    calls = []
    monkeypatch.setattr(
        order_routes.transcode_cache, "warm_async", lambda *a: calls.append(a)
    )
    monkeypatch.setattr(
        ph,
        "handle",
        lambda *a, **k: {
            "accepted": True,
            "message": "ok",
            "tracks": [_track("disk:song.flac", "disk", "song.flac")],
        },
    )
    client = _client_for(cfg, bcfg, FakeServer())

    data = client.post(
        "/api/browser/playlist/order",
        json={"query": "джаз"},
        headers={"X-Client-Id": "alice"},
    ).get_json()

    assert data["count"] == 1
    assert calls and calls[0][2] == [str(arc / "song.flac")]


def test_playlist_get_warms_flac_transcode_cache(cfg, tmp_path, monkeypatch):
    """Открытие вкладки (GET плейлиста) тоже греет FLAC-и в фоне."""
    from radio.browser.routes import order as order_routes

    arc = tmp_path / "archive"
    arc.mkdir()
    (arc / "song.flac").write_bytes(b"FLACDATA")
    p = tmp_path / "playlist.json"
    _write_playlist(p, [_track("disk:song.flac", "disk", "song.flac")])
    bcfg = dataclasses.replace(_playlist_bcfg(tmp_path), transcode_cache_mb=64)
    monkeypatch.setattr(order_routes, "_ffmpeg_bin", lambda _b: "ffmpeg")
    calls = []
    monkeypatch.setattr(
        order_routes.transcode_cache, "warm_async", lambda *a: calls.append(a)
    )
    client = _client_for(cfg, bcfg, FakeServer())

    data = client.get("/api/browser/playlist").get_json()

    assert data["count"] == 1
    assert calls and calls[0][2] == [str(arc / "song.flac")]


def test_playlist_warm_skipped_when_external_stream_original(
    cfg, tmp_path, monkeypatch
):
    """external_stream=original -> внешний идёт во FLAC, кэш не греем."""
    from radio.browser.routes import order as order_routes

    arc = tmp_path / "archive"
    arc.mkdir()
    (arc / "song.flac").write_bytes(b"FLACDATA")
    p = tmp_path / "playlist.json"
    _write_playlist(p, [_track("disk:song.flac", "disk", "song.flac")])
    bcfg = dataclasses.replace(
        _playlist_bcfg(tmp_path),
        transcode_cache_mb=64,
        external_stream="original",
    )
    monkeypatch.setattr(order_routes, "_ffmpeg_bin", lambda _b: "ffmpeg")
    calls = []
    monkeypatch.setattr(
        order_routes.transcode_cache, "warm_async", lambda *a: calls.append(a)
    )
    client = _client_for(cfg, bcfg, FakeServer())

    data = client.get("/api/browser/playlist").get_json()

    assert data["count"] == 1
    assert calls == []


# --- волна: одна сессия на такт, лог прихода, backoff ----------------------

class CountingServer(FakeServer):
    """FakeServer, считающий открытия сессии (``__enter__``)."""

    def __init__(self, files=None, manifest=""):
        super().__init__(files=files, manifest=manifest)
        self.opened = 0
        self.listed = 0
        self.text_puts: list[str] = []

    def __enter__(self):
        self.opened += 1
        return self

    def list_files(self):
        self.listed += 1
        return super().list_files()

    def put_text(self, name, text):
        self.text_puts.append(name)
        return super().put_text(name, text)



def test_tick_uses_one_server_session(cfg):
    """Такт открывает РОВНО одну сессию: автозаказ идёт в ней же."""
    (Path(cfg.paths.library) / "Seed.ogg").write_bytes(b"x")
    assert state.add_local(cfg, "Seed.ogg") is True
    server = CountingServer(files={}, manifest="")
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)

    f.tick()

    assert server.opened == 1
    assert len(server.requests) == 1          # заказ ушёл в сессии такта


def test_wave_arrival_log_reports_breakdown(cfg, caplog):
    """INFO о волне: пунктов/с диска/с сервера и время ожидания."""
    (Path(cfg.paths.library) / "A.ogg").write_bytes(b"x")
    server = FakeServer(files={"B.ogg": b"x"}, manifest="A\nB\n")
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)
    state.set_pending(cfg, True, ttl=300)
    f._fetcher("public")._last_request_at = time.time() - 19

    with caplog.at_level(logging.INFO, logger="radio.wave_fetcher"):
        f.tick()

    lines = [r.getMessage() for r in caplog.records if "волна" in r.getMessage()]
    assert lines, caplog.text
    assert "пунктов 2" in lines[0]
    assert "с диска 1" in lines[0]
    assert "с сервера 1" in lines[0]
    # Время ожидания - с допуском: сам такт занимает доли секунды.
    match = re.search(r"за (\d+) с", lines[0])
    assert match, lines[0]
    assert 19 <= int(match.group(1)) <= 21


def test_wave_empty_warns_once_per_manifest(cfg, caplog):
    """Пустой манифест: одно предупреждение на содержимое, не каждые 30 с."""
    server = FakeServer(files={}, manifest="")
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)

    with caplog.at_level(logging.WARNING, logger="radio.wave_fetcher"):
        f.tick()
        f.tick()

    warnings = [r for r in caplog.records if "волна пустая" in r.getMessage()]
    assert len(warnings) == 1


def test_next_interval_backs_off_while_pending(cfg):
    """Период опроса растёт со ВРЕМЕНЕМ ожидания волны и упирается в потолок."""
    server = FakeServer()
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)
    fe = f._fetcher("public")

    assert fe.next_interval(30) == 30                   # не ждём - база
    state.set_pending(cfg, True, ttl=300)
    assert fe.next_interval(30) == 30                   # первый опрос сразу
    fe._pending_since = time.time() - 20
    assert fe.next_interval(30) == 45                   # 20 с >= 15 -> x1.5
    fe._pending_since = time.time() - 40
    assert fe.next_interval(30) == 60                   # 40 с >= 30 -> x2, кап 60
    state.set_pending(cfg, False)
    assert fe.next_interval(30) == 30                   # волна пришла - снова база
    assert fe._pending_since is None


def test_next_interval_takes_min_across_sessions(cfg):
    """Одна ждущая сессия не тормозит остальные: берём минимальный период."""
    bcfg = dataclasses.replace(_bcfg(), poll_interval=30)
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: FakeServer())
    public = f._fetcher("public")
    other = f._fetcher("bob")

    state.set_pending(cfg, True, ttl=300, sid="public")
    public._pending_since = time.time() - 90
    other._pending_since = None
    assert f._next_interval() == 30                     # bob не ждёт -> база

    state.set_pending(cfg, True, ttl=300, sid="bob")
    other._pending_since = time.time() - 90
    assert f._next_interval() == 60                     # ждут все -> backoff

    state.set_pending(cfg, False, sid="bob")
    assert f._next_interval() == 30


# --- экономия подключений: гейт «сеть не нужна», один листинг/known на такт ---

def _idle_fetcher(cfg):
    """Фетчер с полной очередью и неисчерпанной волной (сеть не нужна)."""
    _library_files(cfg, "Q1.ogg", "Q2.ogg", "Q3.ogg")
    state.set_queue(cfg, ["Q1.ogg", "Q2.ogg", "Q3.ogg"])
    state.set_wave(cfg, "full", ["T1", "T2", "T3"])   # remaining 3 > refill_at
    server = CountingServer(files={}, manifest="T1\nT2\nT3\n")
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)
    fe = f._fetcher("public")
    fe.tick()                                          # первый такт: манифест ещё не читали
    return f, fe, server


def test_idle_tick_does_not_open_sftp(cfg):
    """Насыщенная сессия в простое не открывает SFTP вообще (ноль connect)."""
    f, fe, server = _idle_fetcher(cfg)
    assert fe.network_needed() is False
    opened, listed = server.opened, server.listed
    f.tick()
    assert server.opened == opened                      # нового connect() нет
    assert server.listed == listed                      # и list_files тоже
    assert f._next_interval() == int(fetcher_mod.IDLE_POLL_INTERVAL)
    assert fe.next_interval(10) == int(fetcher_mod.IDLE_POLL_INTERVAL)


def test_network_needed_reasons(cfg):
    """Гейт включает сеть на pending, request.txt, недобор и отложенный заказ."""
    f, fe, server = _idle_fetcher(cfg)
    assert fe.network_needed() is False

    state.set_pending(cfg, True, ttl=100)
    assert fe.network_needed() is True
    state.set_pending(cfg, False)

    fe._request_present = True                          # из прошлого листинга
    assert fe.network_needed() is True
    fe._request_present = False

    state.set_pending_order(cfg, "рок")
    assert fe.network_needed() is True
    state.clear_pending_order(cfg)

    state.remove_items(cfg, ["Q3.ogg"])                 # очередь < list_target
    assert fe.network_needed() is True


def test_tick_uses_one_list_and_one_known_push(cfg):
    """Успешный такт: ровно один ``list_files`` и один push ``known.txt``."""
    (Path(cfg.paths.library) / "A.ogg").write_bytes(b"x")
    server = CountingServer(files={"A.ogg": b"x"}, manifest="A\n")
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)

    f.tick()

    assert server.opened == 1
    assert server.listed == 1
    assert server.text_puts.count("known.txt") == 1
    assert state.get_queue(cfg) == ["A.ogg"]


def test_known_includes_merged_sd_ssd_pool(cfg, tmp_path):
    """known.txt: SSD-треки тоже, дубли SD+SSD схлопнуты, мусор отфильтрован."""
    (Path(cfg.paths.library) / "SD Only.ogg").write_bytes(b"x")
    (Path(cfg.paths.library) / "Both.ogg").write_bytes(b"x")
    (Path(cfg.paths.library) / "@@@.ogg").write_bytes(b"x")
    arc = tmp_path / "archive"
    (arc / "nested").mkdir(parents=True)
    (arc / "SSD Only.ogg").write_bytes(b"x")
    (arc / "Both.mp3").write_bytes(b"x")                # тот же стем иной формат
    (arc / "nested" / "Deep SSD.ogg").write_bytes(b"x")
    bcfg = dataclasses.replace(_bcfg(), archive_dir=str(arc))
    server = FakeServer(files={}, manifest="")
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)
    fe = f._fetcher("public")

    names = fe._library_names()
    assert "SD Only" in names
    assert "SSD Only" in names
    assert "Deep SSD" in names                          # вложенный SSD - по basename
    assert names.count("Both") == 1                     # дедуп SD+SSD
    assert "@@@" not in names                           # пустая нормализация

    f.tick()                                           # known.txt уходит за такт
    known_lines = (server.texts.get("known.txt") or "").splitlines()
    assert known_lines[0] == "#v2"                       # маркер контракта v2
    known = set(known_lines)
    # Строки - НОРМЫ названий (контракт v2), а не показные имена файлов.
    assert {"sd only", "ssd only", "deep ssd", "both"} <= known
    assert "@@@@" not in known
    assert not any(not line.strip() for line in known_lines)


def test_library_files_merges_ssd_first(cfg, tmp_path):
    """«Библиотека» видит оба корня: SSD-first, без дублей, source disk/internal."""
    (Path(cfg.paths.library) / "ZZZ SD.ogg").write_bytes(b"x")
    (Path(cfg.paths.library) / "Dup.ogg").write_bytes(b"x")
    arc = tmp_path / "archive"
    arc.mkdir()
    (arc / "AAA SSD.ogg").write_bytes(b"x")
    (arc / "Dup.ogg").write_bytes(b"x")
    bcfg = dataclasses.replace(_bcfg(), archive_dir=str(arc))
    client = _client_for(cfg, bcfg, FakeServer())

    items = client.get("/api/browser/library").get_json()["items"]
    ids = [it["id"] for it in items]
    assert ids == ["AAA SSD.ogg", "Dup.ogg", "ZZZ SD.ogg"]   # SSD-first, дубль один
    sources = {it["id"]: it["source"] for it in items}
    assert sources["AAA SSD.ogg"] == "disk"
    assert sources["Dup.ogg"] == "disk"                      # SSD приоритетнее SD
    assert sources["ZZZ SD.ogg"] == "internal"


def test_gc_drops_fetchers_of_removed_sessions(cfg):
    """GC удаляет RAM-записи сессий, которых больше нет в state.list_sessions."""
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: FakeServer())
    f._fetcher("stale")
    f._fetcher("live")
    state.touch(cfg, "live")                            # живая сессия на диске

    f._last_gc = 0.0                                    # форсируем GC
    f._maybe_gc()

    assert "stale" not in f._fetchers
    assert "live" in f._fetchers


def test_run_forever_gc_once_at_startup(cfg, monkeypatch):
    """Гигиена сессий выполняется сразу при старте цикла (один раз)."""
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg))
    calls: list[int] = []
    monkeypatch.setattr(f, "_maybe_gc", lambda: calls.append(1))
    monkeypatch.setattr(f, "tick", lambda: f.stop())

    f.run_forever()

    assert calls == [1]


def test_wave_state_logged_on_arrival_not_idle(cfg, caplog):
    """INFO о волне - на изменение (приход/доставка), не на каждом такте."""
    (Path(cfg.paths.library) / "A.ogg").write_bytes(b"x")
    server = CountingServer(files={"B.ogg": b"x"}, manifest="A\nB\n")
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)

    with caplog.at_level(logging.INFO, logger="radio.browser.fetcher"):
        f.tick()
    lines = [r.getMessage() for r in caplog.records if "wave:" in r.getMessage()]
    assert len(lines) == 1
    assert "пунктов 2" in lines[0]
    assert "пришло 2" in lines[0]
    assert "pending=False" in lines[0]

    # В простое такта нет вовсе - новых строк не появляется.
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="radio.browser.fetcher"):
        f.tick()
    assert not [r for r in caplog.records if "wave:" in r.getMessage()]


# --- окно активности сессии и сброс залипшего pending ----------------------

def _session_file(cfg, sid="public") -> Path:
    if sid == "public":
        return Path(cfg.paths.data) / "browser_state.json"
    return _session_dir(cfg, sid)


def _age_session(cfg, seconds, sid="public") -> None:
    """Сделать файл сессии «старым» (mtime в прошлом)."""
    path = _session_file(cfg, sid)
    assert path.exists(), path
    ts = time.time() - seconds
    os.utime(path, (ts, ts))


def _server_wave_sig(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_sleeping_session_tick_has_no_sftp(cfg):
    """Старый mtime -> спящий такт без connect() даже при queue < list_target."""
    bcfg = _bcfg()
    bcfg = dataclasses.replace(bcfg, pending_drop_ticks=3)
    manifest = "T1\nT2\nT3\n"
    state.set_queue(cfg, ["A.ogg", "B.ogg"])              # 2 < list_target
    state.set_wave(cfg, _server_wave_sig(manifest), ["T1", "T2", "T3"])
    _age_session(cfg, bcfg.session_active_seconds + 60)

    server = CountingServer(files={}, manifest=manifest)
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)
    fe = f._fetcher("public")
    fe._manifest_seen = True                              # причина - только недобор

    f.tick()

    assert server.opened == 0
    assert server.listed == 0
    assert fe.network_needed() is False
    assert f._next_interval() == int(fetcher_mod.IDLE_POLL_INTERVAL)


def test_active_session_with_partial_queue_uses_sftp(cfg):
    """Свежий mtime + queue < list_target -> SFTP открывается (добор)."""
    manifest = "T1\nT2\nT3\n"
    state.set_queue(cfg, ["A.ogg", "B.ogg"])
    state.set_wave(cfg, _server_wave_sig(manifest), ["T1", "T2", "T3"])
    state.touch(cfg, "public")                            # свежая активность

    server = CountingServer(files={}, manifest=manifest)
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)
    f._fetcher("public")._manifest_seen = True

    f.tick()

    assert server.opened == 1
    assert server.listed == 1


def test_touch_wakes_sleeping_session(cfg):
    """state.touch (любой HTTP-запрос) будит спящую сессию."""
    manifest = "T1\nT2\nT3\n"
    state.set_queue(cfg, ["A.ogg", "B.ogg"])
    state.set_wave(cfg, _server_wave_sig(manifest), ["T1", "T2", "T3"])
    _age_session(cfg, _bcfg().session_active_seconds + 60)

    server = CountingServer(files={}, manifest=manifest)
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)
    f._fetcher("public")._manifest_seen = True

    f.tick()
    assert server.opened == 0

    state.touch(cfg, "public")
    f.tick()
    assert server.opened == 1


def test_stuck_pending_and_order_are_dropped(cfg, caplog):
    """pending_order ждёт волну N тактов -> pending снят, заказ пуст, WARNING."""
    bcfg = dataclasses.replace(
        _bcfg(), pending_drop_ticks=3, order_takeover_seconds=9999
    )
    manifest = "T1\nT2\nT3\n"
    state.set_queue(cfg, ["A.ogg", "B.ogg", "C.ogg"])
    state.set_wave(cfg, _server_wave_sig(manifest), ["T1", "T2", "T3"])
    state.set_pending(cfg, True, ttl=300)
    state.set_pending_order(cfg, "Nirvana - Smells Like Teen Spirit")

    server = CountingServer(files={}, manifest=manifest)
    server._put.add("request.txt")                        # сервер «занят», волны нет
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)
    fe = f._fetcher("public")
    fe._manifest_seen = True

    with caplog.at_level(logging.WARNING, logger="radio.browser.fetcher"):
        for _ in range(bcfg.pending_drop_ticks):
            f.tick()

    assert state.is_pending(cfg) is False
    assert state.get_pending_order(cfg) == ""
    warnings = [
        r.getMessage() for r in caplog.records if "pending висит" in r.getMessage()
    ]
    assert len(warnings) == 1
    assert "public" in warnings[0]
    assert "Nirvana" in warnings[0]


def test_wave_arrival_resets_pending_drop_counter(cfg):
    """Приход волны обнуляет счётчик «pending без волны» (pending не снимаем)."""
    bcfg = dataclasses.replace(
        _bcfg(), pending_drop_ticks=5, order_takeover_seconds=9999
    )
    manifest = "T1\nT2\nT3\n"
    state.set_queue(cfg, ["A.ogg", "B.ogg", "C.ogg"])
    state.set_wave(cfg, _server_wave_sig(manifest), ["T1", "T2", "T3"])
    state.set_pending(cfg, True, ttl=300)
    state.set_pending_order(cfg, "Order")

    server = CountingServer(files={}, manifest=manifest)
    server._put.add("request.txt")
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)
    fe = f._fetcher("public")
    fe._manifest_seen = True

    f.tick()
    f.tick()
    assert fe._pending_drop_ticks == 2                   # ждём, ещё не снимаем

    # Волна пришла (новый манифест + файлы), request.txt ещё висит.
    server.manifest = "A\nB\n"
    server.files.update({"A.ogg": b"x", "B.ogg": b"y"})
    f.tick()

    assert fe._pending_drop_ticks == 0                   # прогресс сбросил счётчик
    assert state.is_pending(cfg) is False                # волна пришла - pending снят


def test_public_sleeping_without_pending_never_connects(cfg):
    """public: старый mtime + pending снят -> 0 коннектов даже при недоборе."""
    manifest = "T1\nT2\nT3\n"
    state.set_queue(cfg, ["A.ogg", "B.ogg"])
    state.set_wave(cfg, _server_wave_sig(manifest), ["T1", "T2", "T3"])
    state.set_pending(cfg, False)
    _age_session(cfg, _bcfg().session_active_seconds + 60)

    server = CountingServer(files={}, manifest=manifest)
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)
    f._fetcher("public")._manifest_seen = True

    for _ in range(5):
        f.tick()

    assert server.opened == 0
    assert server.listed == 0


# --- last_seen: активность только от пользователя, не от записей фетчера ----

def _age_last_seen(cfg, seconds, sid="public") -> None:
    """Сделать пользовательскую активность «старой» (last_seen в прошлом)."""
    path = _session_file(cfg, sid)
    assert path.exists(), path
    data = json.loads(path.read_text(encoding="utf-8"))
    data["last_seen"] = time.time() - seconds
    path.write_text(json.dumps(data), encoding="utf-8")


def _disable_autoplay(fe) -> None:
    """Изолировать счётчик залипания от самопродления (не шлём заказ в тесте)."""
    fe._after_tick = lambda srv=None: None


def test_touch_sets_last_seen_on_new_session(cfg):
    """Новая сессия (HTTP-touch) получает last_seen ≈ сейчас."""
    assert state.last_seen(cfg, "public") is None
    state.touch(cfg, "public")
    seen = state.last_seen(cfg, "public")
    assert seen is not None
    assert abs(seen - time.time()) < 5


def test_session_without_last_seen_migrates_from_mtime(cfg):
    """Старый файл без last_seen: миграция от mtime, а НЕ «сейчас»."""
    path = Path(cfg.paths.data) / "browser_state.json"
    path.write_text(json.dumps({"queue": ["A.ogg"]}), encoding="utf-8")
    old = time.time() - 10_000
    os.utime(path, (old, old))

    assert state.is_active(cfg, "public", max_age=900) is False
    data = json.loads(path.read_text(encoding="utf-8"))
    assert abs(float(data["last_seen"]) - old) < 1.0      # именно mtime, не now
    assert os.path.getmtime(path) > old                  # миграция записала файл
    assert state.last_seen(cfg, "public") == data["last_seen"]


def test_service_state_writes_do_not_wake_sleeping_session(cfg):
    """Служебные записи фетчера меняют mtime, но спящую сессию не будят (0 SFTP)."""
    bcfg = _bcfg()
    manifest = "T1\nT2\nT3\n"
    state.set_queue(cfg, ["A.ogg", "B.ogg"])              # 2 < list_target
    state.set_wave(cfg, _server_wave_sig(manifest), ["T1", "T2", "T3"])
    state.touch(cfg, "public")
    _age_last_seen(cfg, bcfg.session_active_seconds + 60)
    seen_before = state.last_seen(cfg, "public")
    mtime_before = os.path.getmtime(_session_file(cfg))

    server = CountingServer(files={}, manifest=manifest)
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)
    fe = f._fetcher("public")
    fe._manifest_seen = True

    # Служебные записи (как это делает фетчер) - mtime свежий, last_seen старый.
    state.set_seed(cfg, "Noise")
    state.set_stall(cfg, time.time())
    assert os.path.getmtime(_session_file(cfg)) >= mtime_before

    f.tick()

    assert server.opened == 0
    assert server.listed == 0
    assert state.last_seen(cfg, "public") == seen_before


def test_touch_after_last_seen_expiry_wakes_and_uses_sftp(cfg):
    """После state.touch сессия снова активна и добирает очередь через SFTP."""
    manifest = "T1\nT2\nT3\n"
    state.set_queue(cfg, ["A.ogg", "B.ogg"])
    state.set_wave(cfg, _server_wave_sig(manifest), ["T1", "T2", "T3"])
    state.touch(cfg, "public")
    _age_last_seen(cfg, _bcfg().session_active_seconds + 60)

    server = CountingServer(files={}, manifest=manifest)
    f = BrowserFetcher(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)
    f._fetcher("public")._manifest_seen = True

    f.tick()
    assert server.opened == 0                            # last_seen протух

    state.touch(cfg, "public")                           # пользователь вернулся
    f.tick()
    assert server.opened == 1


# --- залипший pending_order: счётчик в памяти, не боится записей state ------

def _stuck_order_fetcher(cfg, limit=3):
    """Сессия с полной очередью и висящим pending_order (pending=False)."""
    bcfg = dataclasses.replace(
        _bcfg(), pending_drop_ticks=limit, order_takeover_seconds=9999
    )
    _library_files(cfg, "A.ogg", "B.ogg", "C.ogg")
    state.set_queue(cfg, ["A.ogg", "B.ogg", "C.ogg"])    # полная очередь
    state.set_pending(cfg, False)                        # «Загружаю…» НЕ висит
    state.set_pending_order(cfg, "заточка пол это лава")
    # Пустой манифест + незабранный файл: сервер занят, заказ отправить нельзя,
    # но очередь полна - прогресса нет.
    server = CountingServer(files={"left.ogg": b"x"}, manifest="")
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)
    fe = f._fetcher("public")
    fe._manifest_seen = True
    _disable_autoplay(fe)
    return f, fe, server


def test_stuck_pending_order_dropped_with_pending_false(cfg, caplog):
    """pending_order снимается ровно за N СЕТЕВЫХ тактов даже при pending=False."""
    f, fe, server = _stuck_order_fetcher(cfg, limit=3)

    with caplog.at_level(logging.WARNING, logger="radio.browser.fetcher"):
        f.tick()
        state.set_seed(cfg, "service write")             # запись state не сбрасывает
        f.tick()
        assert fe._pending_drop_ticks == 2
        state.set_stall(cfg, time.time())                # ещё одна служебная запись
        f.tick()

    assert state.is_pending(cfg) is False
    assert state.get_pending_order(cfg) == ""
    assert fe._pending_drop_ticks == 0
    warnings = [
        r.getMessage() for r in caplog.records if "pending висит" in r.getMessage()
    ]
    assert len(warnings) == 1
    assert "public" in warnings[0]
    assert "заточка пол это лава" in warnings[0]

    # Очередь полна, заказа/pending нет - сеть больше не нужна.
    assert fe.network_needed() is False
    opened, listed = server.opened, server.listed
    f.tick()
    assert server.opened == opened
    assert server.listed == listed


def test_wave_arrival_resets_stuck_order_counter(cfg):
    """Новая волна (новый sig) обнуляет счётчик и НЕ снимает заказ."""
    f, fe, _server = _stuck_order_fetcher(cfg, limit=5)
    f.tick()
    f.tick()
    assert fe._pending_drop_ticks == 2

    _server.manifest = "T1\nT2\n"
    _server.files["T1.ogg"] = b"x"
    f.tick()

    assert fe._pending_drop_ticks == 0
    assert state.get_pending_order(cfg) == "заточка пол это лава"


def test_new_order_resets_stuck_order_counter(cfg):
    """Новый заказ пользователя начинает отсчёт заново (снятия нет)."""
    f, fe, _server = _stuck_order_fetcher(cfg, limit=5)
    f.tick()
    f.tick()
    assert fe._pending_drop_ticks == 2

    state.set_pending_order(cfg, "новый заказ")
    f.tick()

    assert fe._pending_drop_ticks == 0
    assert state.get_pending_order(cfg) == "новый заказ"


def test_queue_growth_resets_stuck_order_counter(cfg):
    """Рост очереди (реальная доставка) обнуляет счётчик и не снимает заказ."""
    bcfg = dataclasses.replace(
        _bcfg(), pending_drop_ticks=5, order_takeover_seconds=9999
    )
    _library_files(cfg, "A.ogg", "B.ogg")
    state.set_queue(cfg, ["A.ogg", "B.ogg"])             # 2 < list_target
    state.set_pending(cfg, False)
    state.set_pending_order(cfg, "заказ")
    server = CountingServer(files={}, manifest="")
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)
    fe = f._fetcher("public")
    fe._manifest_seen = True
    _disable_autoplay(fe)

    f.tick()
    f.tick()
    assert fe._pending_drop_ticks == 2

    server.files["left.ogg"] = b"x"                      # сервер отдал трек
    f.tick()

    assert len(state.get_queue(cfg)) == 3
    assert fe._pending_drop_ticks == 0
    assert state.get_pending_order(cfg) == "заказ"


def test_library_route_lists_index_keys(cfg):
    """Список Библиотеки отдаётся из каталога: ключ, обложка, источник."""
    from pathlib import Path as _P

    lib = _P(cfg.paths.library)
    (lib / "Artist - Song.ogg").write_bytes(b"x")
    (lib / "Artist - Song.jpg").write_bytes(b"j")
    media_index.sync(cfg, _bcfg())
    client = _client(cfg, FakeServer())

    items = client.get("/api/browser/library").get_json()["items"]

    assert [it["id"] for it in items] == ["Artist - Song.ogg"]
    assert items[0]["cover"] is True
    assert items[0]["source"] == "internal"
    assert items[0]["title"] and items[0]["subtitle"]


# --- качество потока трека: mp3 на лету для внешних клиентов ---------------

class _FakeProc:
    """Фейковый процесс ffmpeg: отдаёт поток байтов и помнит kill/wait."""

    def __init__(self, cmd, kwargs, payload=b"MP3STREAM"):
        self.cmd = list(cmd)
        self.kwargs = kwargs
        self.stdout = io.BytesIO(payload)
        self.killed = False
        self.waited = False

    def kill(self):
        self.killed = True

    def wait(self):
        self.waited = True


def _fake_popen(procs, payload=b"MP3STREAM"):
    """Заглушка ``subprocess.Popen``: складывает процессы в ``procs``."""
    def popen(cmd, **kwargs):
        proc = _FakeProc(cmd, kwargs, payload)
        procs.append(proc)
        return proc
    return popen


def _stream_client(cfg, tmp_path, monkeypatch, **bcfg_over):
    """Клиент с SSD-корнем (flac+mp3) и замоканными ffmpeg/Popen."""
    arc = tmp_path / "archive"
    arc.mkdir(exist_ok=True)
    (arc / "song.flac").write_bytes(b"FLACDATA")
    (arc / "song.mp3").write_bytes(b"MP3ORIG")
    bcfg = dataclasses.replace(_playlist_bcfg(tmp_path), **bcfg_over)
    monkeypatch.setattr(files_routes, "_ffmpeg_bin", lambda _b: "ffmpeg")
    procs: list = []
    monkeypatch.setattr(files_routes.subprocess, "Popen", _fake_popen(procs))
    return _client_for(cfg, bcfg, FakeServer()), procs


def test_track_q_low_transcodes_via_ffmpeg(cfg, tmp_path, monkeypatch):
    """``q=low`` -> mp3-поток ffmpeg, без Range, с убийством процесса."""
    client, procs = _stream_client(cfg, tmp_path, monkeypatch)

    resp = client.get("/api/browser/track/disk/song.flac?q=low")

    assert resp.status_code == 200
    assert resp.data == b"MP3STREAM"
    assert resp.headers["Content-Type"].startswith("audio/mpeg")
    assert resp.headers["X-Stream"] == "transcode-mp3"
    assert resp.headers["Cache-Control"] == "no-store"
    assert "Accept-Ranges" not in resp.headers      # транскод не умеет Range

    assert len(procs) == 1
    proc = procs[0]
    assert proc.cmd[0] == "ffmpeg"
    assert proc.cmd[1:3] == ["-v", "error"]
    assert proc.cmd[proc.cmd.index("-i") + 1].endswith("song.flac")
    assert "-vn" in proc.cmd and "-c:a" in proc.cmd
    assert "libmp3lame" in proc.cmd and "192k" in proc.cmd
    assert proc.cmd[-3:] == ["-f", "mp3", "-"]
    # процесс погашен и дождан после отдачи потока (обрыв клиента не течёт)
    assert proc.killed is True and proc.waited is True


def test_track_q_low_streams_large_payload_in_chunks(cfg, tmp_path, monkeypatch):
    """Поток отдаётся кусками по 64 КБ и собирается клиентом без потерь."""
    payload = b"x" * (files_routes._CHUNK_SIZE * 3 + 7)
    arc = tmp_path / "archive"
    arc.mkdir()
    (arc / "song.flac").write_bytes(b"FLACDATA")
    bcfg = _playlist_bcfg(tmp_path)
    monkeypatch.setattr(files_routes, "_ffmpeg_bin", lambda _b: "ffmpeg")
    procs: list = []
    monkeypatch.setattr(
        files_routes.subprocess, "Popen", _fake_popen(procs, payload=payload)
    )
    client = _client_for(cfg, bcfg, FakeServer())

    resp = client.get("/api/browser/track/disk/song.flac?q=low")

    assert resp.data == payload
    assert procs[0].killed is True


def test_track_q_high_orig_and_lan_return_original(cfg, tmp_path, monkeypatch):
    """``q=high|orig`` и LAN-клиент без ``q`` - байты файла, ffmpeg не зовём."""
    client, procs = _stream_client(cfg, tmp_path, monkeypatch)
    lan = {"REMOTE_ADDR": "192.168.1.55"}

    for url in (
        "/api/browser/track/disk/song.flac?q=high",
        "/api/browser/track/disk/song.flac?q=orig",
        "/api/browser/track/disk/song.flac?q=bogus",   # мусор = параметра нет
        "/api/browser/track/disk/song.flac",           # LAN -> исходник
    ):
        resp = client.get(url, environ_base=lan)
        assert resp.status_code == 200, url
        assert resp.data == b"FLACDATA", url
        assert resp.headers["X-Stream"] == "original", url
        assert "Accept-Ranges" in resp.headers, url    # Range как раньше

    assert procs == []


def test_track_default_quality_transcodes_tunnel_client(cfg, tmp_path, monkeypatch):
    """``remote_addr`` 127.0.0.1 (обратный туннель) без ``q`` -> mp3."""
    client, procs = _stream_client(cfg, tmp_path, monkeypatch)

    resp = client.get("/api/browser/track/disk/song.flac")
    assert resp.headers["X-Stream"] == "transcode-mp3"
    assert resp.data == b"MP3STREAM"

    # явный q=high перекрывает автовыбор и на туннеле
    resp = client.get("/api/browser/track/disk/song.flac?q=high")
    assert resp.headers["X-Stream"] == "original"
    assert resp.data == b"FLACDATA"
    assert len(procs) == 1


def test_track_external_stream_original_disables_autotranscode(cfg, tmp_path, monkeypatch):
    """``browser.external_stream: original`` -> туннельный клиент получает файл."""
    client, procs = _stream_client(
        cfg, tmp_path, monkeypatch, external_stream="original"
    )

    for addr in ("127.0.0.1", "::1"):
        resp = client.get(
            "/api/browser/track/disk/song.flac", environ_base={"REMOTE_ADDR": addr}
        )
        assert resp.data == b"FLACDATA"
        assert resp.headers["X-Stream"] == "original"
    assert procs == []


def test_track_mp3_never_transcoded(cfg, tmp_path, monkeypatch):
    """Уже-.mp3 при ``q=low`` отдаётся как есть: CPU не тратим."""
    client, procs = _stream_client(cfg, tmp_path, monkeypatch)

    resp = client.get("/api/browser/track/disk/song.mp3?q=low")

    assert resp.status_code == 200
    assert resp.data == b"MP3ORIG"
    assert resp.headers["X-Stream"] == "original"
    assert procs == []


def test_track_low_without_ffmpeg_falls_back_to_original_once(cfg, tmp_path, monkeypatch, caplog):
    """Нет ffmpeg -> тихий фолбэк на файл + одно предупреждение на процесс."""
    arc = tmp_path / "archive"
    arc.mkdir()
    (arc / "song.flac").write_bytes(b"FLACDATA")
    monkeypatch.setattr(files_routes, "_ffmpeg_bin", lambda _b: None)
    monkeypatch.setattr(files_routes, "_no_ffmpeg_warned", False)
    caplog.set_level(logging.WARNING, logger="radio.browser")
    client = _client_for(cfg, _playlist_bcfg(tmp_path), FakeServer())

    for _ in range(2):
        resp = client.get("/api/browser/track/disk/song.flac?q=low")
        assert resp.data == b"FLACDATA"
        assert resp.headers["X-Stream"] == "original"

    warned = [r for r in caplog.records if "ffmpeg не найден" in r.getMessage()]
    assert len(warned) == 1


def test_track_q_low_404_stays_404(cfg, tmp_path, monkeypatch):
    """Резолв пути - прежний: несуществующий файл/чужой корень не транскодятся."""
    client, procs = _stream_client(cfg, tmp_path, monkeypatch)

    assert client.get("/api/browser/track/disk/missing.flac?q=low").status_code == 404
    assert client.get("/api/browser/track/bogus/song.flac?q=low").status_code == 404
    assert (
        client.get("/api/browser/track/disk/../../etc/passwd?q=low").status_code == 404
    )
    assert procs == []


# --- кэш mp3: первый транскод -> файл, дальше Range/перемотка -------------

def _cache_client(cfg, tmp_path, monkeypatch, payloads=None):
    """Клиент с включённым кэшем и фейковым ffmpeg, пишущим mp3 в файл."""
    arc = tmp_path / "archive"
    arc.mkdir(exist_ok=True)
    (arc / "song.flac").write_bytes(b"FLACDATA")
    (arc / "song.mp3").write_bytes(b"MP3ORIG")
    bcfg = dataclasses.replace(
        _playlist_bcfg(tmp_path),
        transcode_cache_dir=str(tmp_path / "cache"),
        transcode_cache_mb=64,
    )
    monkeypatch.setattr(files_routes, "_ffmpeg_bin", lambda _b: "ffmpeg")
    calls: list[list[str]] = []
    seq = list(payloads or [b"MP3CACHE"])

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        out = Path(cmd[-1])
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(seq[min(len(calls) - 1, len(seq) - 1)])
        return SimpleNamespace(returncode=0, stderr=b"")

    monkeypatch.setattr(files_routes.transcode_cache.subprocess, "run", fake_run)
    return _client_for(cfg, bcfg, FakeServer()), calls


def test_track_q_low_cache_serves_seekable_mp3(cfg, tmp_path, monkeypatch):
    """Первый запрос кэширует mp3; повторный Range -> 206 из кэша."""
    client, calls = _cache_client(cfg, tmp_path, monkeypatch)

    resp = client.get("/api/browser/track/disk/song.flac?q=low")
    assert resp.status_code == 200
    assert resp.data == b"MP3CACHE"
    assert resp.headers["X-Stream"] == "transcode-mp3-cache"
    assert "Accept-Ranges" in resp.headers
    assert "Content-Length" in resp.headers

    assert len(calls) == 1
    assert calls[0][0] == "ffmpeg"
    assert calls[0][calls[0].index("-i") + 1].endswith("song.flac")
    assert calls[0][-1].endswith(".part")          # пишем во временный файл
    assert len(list((tmp_path / "cache").glob("*.mp3"))) == 1

    part = client.get(
        "/api/browser/track/disk/song.flac?q=low",
        headers={"Range": "bytes=2-4"},
    )
    assert part.status_code == 206
    assert part.data == b"3CA"
    assert part.headers["Content-Range"] == "bytes 2-4/8"
    assert part.headers["X-Stream"] == "transcode-mp3-cache"
    assert len(calls) == 1                          # второй раз - кэш, не ffmpeg


def test_track_q_low_cache_invalidated_when_source_changes(cfg, tmp_path, monkeypatch):
    """Правка исходника меняет ключ кэша: старый mp3 не отдаётся."""
    client, calls = _cache_client(
        cfg, tmp_path, monkeypatch, payloads=[b"ONE", b"TWO"]
    )

    assert client.get("/api/browser/track/disk/song.flac?q=low").data == b"ONE"
    (tmp_path / "archive" / "song.flac").write_bytes(b"FLACDATA2")

    assert client.get("/api/browser/track/disk/song.flac?q=low").data == b"TWO"
    assert len(calls) == 2
    assert len(list((tmp_path / "cache").glob("*.mp3"))) == 2


def test_track_q_low_cache_failure_falls_back_to_live(cfg, tmp_path, monkeypatch):
    """Сбой кэш-транскода -> прежний живой поток (без Range)."""
    client, _calls = _cache_client(cfg, tmp_path, monkeypatch)
    monkeypatch.setattr(
        files_routes.transcode_cache.subprocess,
        "run",
        lambda cmd, **kwargs: SimpleNamespace(returncode=1, stderr=b"boom"),
    )
    procs: list = []
    monkeypatch.setattr(files_routes.subprocess, "Popen", _fake_popen(procs))

    resp = client.get("/api/browser/track/disk/song.flac?q=low")

    assert resp.headers["X-Stream"] == "transcode-mp3"
    assert resp.data == b"MP3STREAM"
    assert len(procs) == 1


def test_cache_does_not_touch_lan_flac(cfg, tmp_path, monkeypatch):
    """Дома (LAN) по-прежнему отдаётся исходный FLAC, кэш не трогаем."""
    client, calls = _cache_client(cfg, tmp_path, monkeypatch)

    resp = client.get(
        "/api/browser/track/disk/song.flac",
        environ_base={"REMOTE_ADDR": "192.168.1.55"},
    )

    assert resp.data == b"FLACDATA"
    assert resp.headers["X-Stream"] == "original"
    assert "Accept-Ranges" in resp.headers
    assert calls == []


def test_transcode_cache_cleanup_lru_and_stale_parts(tmp_path):
    """Переполнение -> удаляются старейшие mp3; брошенный .part тоже уходит."""
    from radio.browser import transcode_cache

    root = tmp_path / "cache"
    root.mkdir()
    old = root / "old.mp3"
    old.write_bytes(b"x" * 600_000)
    os.utime(old, (1000, 1000))
    new = root / "new.mp3"
    new.write_bytes(b"x" * 600_000)
    os.utime(new, (2000, 2000))
    part = root / ".stale.part"
    part.write_bytes(b"x")
    os.utime(part, (1000, 1000))

    transcode_cache._cleanup(root, 1)               # лимит 1 МиБ

    assert not old.exists()
    assert new.exists()
    assert not part.exists()


def test_browser_config_external_stream_defaults_and_sanitize():
    """Новый ключ: дефолт ``mp3``, неизвестное значение -> ``mp3``."""
    assert BrowserConfig().external_stream == "mp3"
    assert BrowserConfig(external_stream="original").external_stream == "original"
    assert BrowserConfig(external_stream=" ORIGINAL ").external_stream == "original"
    assert BrowserConfig(external_stream="bogus").external_stream == "mp3"
    assert BrowserConfig(external_stream="").external_stream == "mp3"
    assert BrowserConfig(external_stream=None).external_stream == "mp3"


def test_browser_config_transcode_cache_sanitize():
    """Кэш: дефолт 512 МБ, 0 - выключить, мусор -> 512, излишек -> 8192."""
    assert BrowserConfig().transcode_cache_mb == 512
    assert BrowserConfig().transcode_cache_dir == ""
    assert BrowserConfig(transcode_cache_mb=0).transcode_cache_mb == 0
    assert BrowserConfig(transcode_cache_mb="bogus").transcode_cache_mb == 512
    assert BrowserConfig(transcode_cache_mb=-3).transcode_cache_mb == 0
    assert BrowserConfig(transcode_cache_mb=99999).transcode_cache_mb == 8192
    assert BrowserConfig(transcode_cache_dir=" /tmp/x ").transcode_cache_dir == "/tmp/x"


# --- clientlog: диагностика ошибок плеера с клиента -----------------------

def _clientlog_client(cfg, tmp_path):
    return _client_for(cfg, _playlist_bcfg(tmp_path), FakeServer())


def _clientlog_lines(caplog):
    return [
        r for r in caplog.records if r.getMessage().startswith("clientlog:")
    ]


def test_clientlog_writes_one_warning_line(cfg, tmp_path, caplog):
    clientlog_routes._reset_window()
    caplog.set_level(logging.WARNING, logger="radio.browser")
    client = _clientlog_client(cfg, tmp_path)

    resp = client.post("/api/browser/clientlog", json={
        "url": "/api/browser/track/disk/" + "x" * 400,
        "code": 4,
        "message": "MEDIA_ELEMENT_ERROR: Format error",
        "networkState": 3,
        "readyState": 0,
        "buffered": "0.0-12.5",
        "currentTime": 12.5,
        "source": "song",
        "ua": "Mozilla/5.0 (Linux; Android 14)",
        "ts": 1700000000,
    })

    assert resp.status_code == 200
    assert resp.get_json() == {"ok": True}

    lines = _clientlog_lines(caplog)
    assert len(lines) == 1
    assert lines[0].levelno == logging.WARNING
    text = lines[0].getMessage()
    assert "\n" not in text                     # одна запись = одна строка
    assert "code=4" in text
    assert "msg=MEDIA_ELEMENT_ERROR: Format error" in text
    assert "network=3" in text and "ready=0" in text
    assert "buffered=0.0-12.5" in text
    assert "t=12.5" in text and "source=song" in text
    assert "ua=Mozilla/5.0 (Linux; Android 14)" in text
    # url обрезан до 200 символов, остальные поля - до 120
    url_part = text.split("url=")[1].split(" ua=")[0]
    assert len(url_part) == 200
    long_msg = client.post("/api/browser/clientlog", json={
        "message": "m" * 500, "url": "/x",
    }).get_json()
    assert long_msg == {"ok": True}
    msg_part = _clientlog_lines(caplog)[-1].getMessage().split("msg=")[1].split(" network=")[0]
    assert len(msg_part) == 120


def test_clientlog_tolerates_broken_and_empty_body(cfg, tmp_path, caplog):
    clientlog_routes._reset_window()
    caplog.set_level(logging.WARNING, logger="radio.browser")
    client = _clientlog_client(cfg, tmp_path)

    assert client.post(
        "/api/browser/clientlog", data="{not json", content_type="application/json"
    ).get_json() == {"ok": True}
    assert client.post(
        "/api/browser/clientlog", data=b"", content_type="application/json"
    ).get_json() == {"ok": True}
    assert client.post("/api/browser/clientlog", json=[1, 2, 3]).get_json() == {
        "ok": True
    }
    assert client.post("/api/browser/clientlog").get_json() == {"ok": True}

    assert _clientlog_lines(caplog) == []


def test_clientlog_rate_limited_per_hour(cfg, tmp_path, caplog):
    """Больше 60 записей в час не пишем, но всегда отвечаем ``ok``."""
    clientlog_routes._reset_window()
    caplog.set_level(logging.WARNING, logger="radio.browser")
    client = _clientlog_client(cfg, tmp_path)

    for _ in range(65):
        resp = client.post("/api/browser/clientlog", json={"code": 4})
        assert resp.status_code == 200
        assert resp.get_json() == {"ok": True}

    assert len(_clientlog_lines(caplog)) == 60
    clientlog_routes._reset_window()


def test_clientlog_window_rolls_over_after_hour():
    clientlog_routes._reset_window()
    assert all(clientlog_routes._allowed(1000.0 + i * 0.001) for i in range(60))
    assert clientlog_routes._allowed(1001.0) is False        # лимит исчерпан
    assert clientlog_routes._allowed(1000.0 + 3600.0) is True  # окно сменилось
    clientlog_routes._reset_window()

