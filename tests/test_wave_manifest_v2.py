"""Контракт v2 манифеста волны: подсказки «пункт уже на диске», антиповтор, сид.

Сервер (`youtubot`) при ``known.txt`` с первой строкой ``#v2`` отвечает
манифестом-ПЛЕЙЛИСТОМ: пункт — ``название<TAB>video_id<TAB>длительность``, а
для уже имеющихся у клиента треков добавляется 4-е поле — норма ЛОКАЛЬНОГО
файла. По этой подсказке клиент играет трек с диска (SD-стейджинг или
SSD-архив) и не качает его с сервера. Порядок манифеста — порядок плейлиста.

Здесь проверяются: разбор манифеста (v2 и легаси v1), выкладка ``known.txt``
с маркером/``id``, игра с SSD по подсказке, антиповтор, сид новой волны
(последний пункт плейлиста) и регрессия обычной серверной волны.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

from radio import known_ids
from radio import titles as titles_mod
from radio.browser import state
from radio.browser.config import BrowserConfig
from radio.browser.fetcher import BrowserFetcher


class FakeServer:
    """Fake SFTP-канала: манифест + файлы + приём ``request.txt``/``known.txt``."""

    def __init__(self, files=None, manifest=""):
        self.files = dict(files or {})
        self.manifest = manifest
        self.requests: list[str] = []
        self.deleted: list[str] = []
        self.texts: dict[str, str] = {}
        self.ops: list[str] = []
        self._put: set[str] = set()
        self.ensured = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def ensure_dir(self):
        self.ensured += 1

    def list_files(self):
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
        self.ops.append("request.txt")
        self._put.add("request.txt")

    def put_text(self, name, text):
        self.texts[name] = text
        self.ops.append(name)
        self._put.add(name)

    def download(self, name, dest_dir):
        Path(dest_dir).mkdir(parents=True, exist_ok=True)
        local = Path(dest_dir) / name
        local.write_bytes(self.files.get(name, b"x"))
        return str(local)

    def delete(self, name):
        self.deleted.append(name)
        self.files.pop(name, None)


def _bcfg(archive_dir: str = "") -> BrowserConfig:
    """BrowserConfig канала; ``archive_dir`` — второй корень («SSD»)."""
    if archive_dir:
        return BrowserConfig(remote_dir="/tmp/chan", archive_dir=archive_dir)
    return BrowserConfig(remote_dir="/tmp/chan")


def _scfg(cfg, remote_dir="/tmp/chan"):
    return dataclasses.replace(cfg.music_server, remote_dir=remote_dir)


def _fetcher(cfg, bcfg, server):
    """``(BrowserFetcher, фетчер сессии public)`` на одном FakeServer."""
    f = BrowserFetcher(cfg, bcfg, _scfg(cfg), server_factory=lambda _sc: server)
    return f, f._fetcher("public")


# --- 1. разбор манифеста ---------------------------------------------------

def test_read_manifest_v2_fields(cfg):
    """v2: ``название<TAB>id<TAB>длит<TAB>норма`` → titles + ids + hints."""
    title_new = "Григорий Лепс - Waterfall"
    title_local = "Григорий Лепс - Vodopadom"           # локализованный заголовок
    hint = titles_mod.normalize_title("Григорий Лепс - Водопадом")   # наш файл
    server = FakeServer(
        files={},
        manifest=f"{title_new}\tVID1\t215\n{title_local}\tVID2\t200\t{hint}\n\n",
    )
    _f, fe = _fetcher(cfg, _bcfg(), server)

    sig, titles_list, ids, hints = fe._read_manifest(server)

    want_local = titles_mod.normalize_title(title_local)
    assert titles_list == [title_new, title_local]      # порядок манифеста сохранён
    assert ids == {titles_mod.normalize_title(title_new): "VID1", want_local: "VID2"}
    assert hints == {want_local: hint}                  # подсказка — норма файла
    assert sig and sig == sig.strip()                   # хэш содержимого


def test_read_manifest_legacy_single_column(cfg):
    """Легаси-манифест (одно поле) работает как раньше: ids/hints пустые."""
    server = FakeServer(files={}, manifest="A\nB\n")
    _f, fe = _fetcher(cfg, _bcfg(), server)

    _sig, titles_list, ids, hints = fe._read_manifest(server)

    assert titles_list == ["A", "B"]
    assert ids == {}
    assert hints == {}


# --- 2. known.txt v2 -------------------------------------------------------

def test_sync_known_writes_v2_marker_and_ids(cfg):
    """``known.txt``: первой строкой ``#v2``, для известного id — ``id|норма``."""
    (Path(cfg.paths.library) / "Alpha Track.ogg").write_bytes(b"x")
    (Path(cfg.paths.library) / "Beta Track.ogg").write_bytes(b"x")
    known_ids.record(cfg, "Alpha Track.ogg", "vidA")
    server = FakeServer(files={}, manifest="")
    f, _fe = _fetcher(cfg, _bcfg(), server)

    f.tick()                                            # known.txt — раз за такт

    lines = (server.texts.get("known.txt") or "").splitlines()
    assert lines[0] == "#v2"                            # маркер присутствует ВСЕГДА
    assert "vidA|alpha track" in lines                  # id|норма
    assert "beta track" in lines                        # без id — просто норма
    assert "Beta Track" not in lines                    # показное имя не уходит


# --- 3. подсказка: играем с диска, не качаем -------------------------------

def test_hint_plays_from_ssd_without_download(cfg, tmp_path):
    """Пункт с подсказкой, файл которого лежит на «SSD», не качается с сервера."""
    arc = tmp_path / "archive"
    arc.mkdir()
    local_name = "АК-47 - Александр.flac"
    (arc / local_name).write_bytes(b"x")
    hint = titles_mod.normalize_title("АК-47 - Александр")
    # Название в миксе — локализованное (английское): строкой не свести,
    # поэтому сервер и прислал подсказку-норму нашего файла (совпал по id).
    known_ids.record(cfg, local_name, "JVCGfAcSXNc")
    server = FakeServer(files={}, manifest=f"AK-47 Alexander\tJVCGfAcSXNc\t215\t{hint}\n")
    f, _fe = _fetcher(cfg, _bcfg(str(arc)), server)

    f.tick()

    assert [Path(x).name for x in state.get_queue(cfg)] == [local_name]
    assert server.deleted == []                         # серверного файла не было
    assert not (Path(cfg.paths.library) / local_name).exists()   # на SD не качали
    _ids, hints = state.wave_meta(cfg)                  # подсказка сохранена в сессии
    assert hints.get(titles_mod.normalize_title("AK-47 Alexander")) == hint
    # id запомнен: со следующей выкладкой сервер отсечёт трек по video_id.
    assert known_ids.load(cfg).get(hint) == "JVCGfAcSXNc"


# --- 4. антиповтор ---------------------------------------------------------

def test_repeat_guard_skips_recent_item(cfg):
    """Пункт, звучавший в окне антиповтора, пропускается и курсор сдвигается."""
    state.note_played(cfg, "Old Track.ogg")             # играл только что
    server = FakeServer(
        files={}, manifest="Old Track\tVID9\t200\nNext Track\tVID10\t210\n"
    )
    f, _fe = _fetcher(cfg, _bcfg(), server)             # repeat_guard_minutes=240

    f.tick()

    assert state.wave(cfg)[2] == 1                      # курсор прошёл пропущенный
    assert "Old Track.ogg" not in state.get_queue(cfg)  # в очередь не попал
    assert server.deleted == []
    # id пропущенного всё равно запоминаем (дедуп по id на сервере).
    assert known_ids.load(cfg).get(titles_mod.normalize_title("Old Track")) == "VID9"


def test_repeat_guard_disabled_puts_item_back(cfg):
    """``repeat_guard_minutes: 0`` — антиповтор выключен, пункт снова играется."""
    state.note_played(cfg, "Old Track.ogg")
    (Path(cfg.paths.library) / "Old Track.ogg").write_bytes(b"x")
    bcfg = dataclasses.replace(_bcfg(), repeat_guard_minutes=0)
    server = FakeServer(files={}, manifest="Old Track\tVID9\t200\n")
    f, _fe = _fetcher(cfg, bcfg, server)

    f.tick()

    assert [Path(x).name for x in state.get_queue(cfg)] == ["Old Track.ogg"]


# --- 5. сид новой волны = последний пункт манифеста ------------------------

def test_tail_seed_is_last_manifest_item(cfg, tmp_path):
    """Заказ новой волны уходит с сидом = ПОСЛЕДНИЙ пункт плейлиста (и с диска)."""
    (Path(cfg.paths.library) / "Первый трек.ogg").write_bytes(b"x")
    arc = tmp_path / "archive"
    arc.mkdir()
    (arc / "Второй трек.flac").write_bytes(b"x")
    hint = titles_mod.normalize_title("Второй трек")
    known_ids.record(cfg, "Второй трек.flac", "id2")     # id подтверждает подсказку
    server = FakeServer(
        files={},
        manifest=f"Первый трек\tid1\t100\nSecond Track\tid2\t200\t{hint}\n",
    )
    f, _fe = _fetcher(cfg, _bcfg(str(arc)), server)

    f.tick()

    # Оба пункта плейлиста сыграны (первый с SD, второй с SSD), волна исчерпана.
    assert [Path(x).name for x in state.get_queue(cfg)] == [
        "Первый трек.ogg",
        "Второй трек.flac",
    ]
    assert state.remaining(cfg) == []
    # Сид — последний пункт манифеста; у него есть подсказка, поэтому в запрос
    # уходит настоящее имя файла, а не локализованное название из микса.
    assert server.requests == ["Второй трек"]


# --- 6. регрессия: обычная (v1) волна с сервера ---------------------------

def test_v1_manifest_still_plays_from_server(cfg):
    """Манифест из одних названий: файлы качаются с сервера и играются."""
    server = FakeServer(files={"A.ogg": b"a", "B.ogg": b"b"}, manifest="A\nB\n")
    f, _fe = _fetcher(cfg, _bcfg(), server)

    f.tick()

    assert state.get_queue(cfg) == ["A.ogg", "B.ogg"]
    assert set(server.deleted) == {"A.ogg", "B.ogg"}    # забрали и удалили
    assert (Path(cfg.paths.library) / "A.ogg").exists()
    assert (Path(cfg.paths.library) / "B.ogg").exists()
    _ids, hints = state.wave_meta(cfg)
    assert hints == {}                                  # v1 подсказок не несёт


def test_v2_hints_replace_local_wave(cfg):
    """Волна v2 с подсказками вытесняет локальную волну.

    Плейлист из 6 может целиком состоять из треков, которые у нас уже есть:
    скачивать нечего, ``.ogg`` в канале нет. Чурн-гвард («сервер застыл») не
    должен считать такую волну пустышкой и держать локальную подмену.
    """
    state.set_wave(cfg, "local:deadbeef", ["Случайный трек"])
    (Path(cfg.paths.library) / "Наш трек.ogg").write_bytes(b"x")
    hint = titles_mod.normalize_title("Наш трек")
    server = FakeServer(files={}, manifest=f"Наш трек\tvidX\t200\t{hint}\n")
    f, _fe = _fetcher(cfg, _bcfg(), server)

    f.tick()

    assert not state.wave(cfg)[0].startswith("local:")
    assert [Path(x).name for x in state.get_queue(cfg)] == ["Наш трек.ogg"]


# --- 7. защита от мусорных подсказок (живой случай 11.11.2026) -------------

def test_junk_hint_rejected(cfg):
    """Подсказка-мусор (норма ``3``) отклоняется: чужой файл не играет.

    Сервер находит подсказку вхождением нормы в название, и короткая норма
    ``3`` «подходит» любому треку с цифрой 3 («ГОРОД 312 — Фонари»).
    """
    (Path(cfg.paths.library) / "3.ogg").write_bytes(b"x")
    server = FakeServer(files={}, manifest="ГОРОД 312 - Фонари\tidF\t3:31\t3\n")
    f, _fe = _fetcher(cfg, _bcfg(), server)

    f.tick()

    assert state.get_queue(cfg) == []


def test_hint_from_ssd_subfolder(cfg, tmp_path):
    """Файл во вложенной папке SSD находится по базовому имени, не по всему пути."""
    arc = tmp_path / "archive"
    sub = arc / "music" / "YandexMusic"
    sub.mkdir(parents=True)
    (sub / "Наш трек.flac").write_bytes(b"x")
    hint = titles_mod.normalize_title("Наш трек")
    server = FakeServer(files={}, manifest=f"Наш трек\tvidS\t200\t{hint}\n")
    f, _fe = _fetcher(cfg, _bcfg(str(arc)), server)

    f.tick()

    assert "music/YandexMusic/Наш трек.flac" in state.get_queue(cfg)


def test_hint_confirmed_by_video_id(cfg):
    """Локализованное название: подсказку подтверждает наш же ``video_id``."""
    (Path(cfg.paths.library) / "Григорий Лепс - Водопадом.ogg").write_bytes(b"x")
    hint = titles_mod.normalize_title("Григорий Лепс - Водопадом")
    known_ids.record(cfg, "Григорий Лепс - Водопадом.ogg", "JVCGfAcSXNc")
    server = FakeServer(
        files={},
        manifest=f"Grigory Leps - Waterfall\tJVCGfAcSXNc\t200\t{hint}\n",
    )
    f, _fe = _fetcher(cfg, _bcfg(), server)

    f.tick()

    assert [Path(x).name for x in state.get_queue(cfg)] == [
        "Григорий Лепс - Водопадом.ogg"
    ]


def test_snapshot_skips_junk_norm(cfg):
    """``known.txt`` не выкладывает короткие нормы: они «известны» любому треку."""
    lines = known_ids.snapshot_lines(cfg, ["3.ogg", "Нормальный трек.ogg"])

    assert lines[0] == "#v2"
    assert "3" not in lines
    assert titles_mod.normalize_title("Нормальный трек") in lines


def test_snapshot_skips_non_idempotent_norm(cfg):
    """Норма, которая МЕНЯЕТСЯ при повторной нормализации, не выкладывается.

    Канон не идемпотентен, а сервер нормализует строки ``known.txt`` повторно:
    ``music (2).mp3`` → ``music 2`` → (на сервере) ``2`` — норма, «входящая» в
    любое название с цифрой 2 (живой случай 11.11.2026, подсказки ``2``).
    """
    lines = known_ids.snapshot_lines(cfg, ["music (2).mp3", "music (10).mp3"])

    assert "music 2" not in lines
    assert "music 10" not in lines
    assert "2" not in lines


# --- 8. порядок: known.txt ДО request.txt ---------------------------------

def test_order_pushes_known_before_request(cfg):
    """Заказ сперва выкладывает ``known.txt`` (с ``#v2``), потом ``request.txt``.

    Иначе сервер читает канал без маркера и отвечает манифестом v1 — только
    скачанными именами (живой случай 11.11.2026: первая волна пришла v1).
    """
    from radio.browser.webapp import create_app

    (Path(cfg.paths.library) / "Alpha Track.ogg").write_bytes(b"x")
    server = FakeServer(files={})
    app = create_app(cfg, _bcfg(), _scfg(cfg), server_factory=lambda _sc: server)
    app.testing = True
    client = app.test_client()

    resp = client.post(
        "/api/browser/order",
        json={"query": "alpha"},
        headers={"X-Client-Id": "v2order"},
    )

    assert resp.get_json()["ok"] is True
    assert server.ops.index("known.txt") < server.ops.index("request.txt")
    assert (server.texts.get("known.txt") or "").startswith("#v2")
