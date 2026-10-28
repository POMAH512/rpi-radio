"""Каталог медиа в канале 8082: known.txt, ключи очереди, Библиотека.

Проверяем связку ``media_index`` с фетчером: единая правда «что и где лежит»
(SSD-архив приоритетнее SD-стейджинга), миграция старых ключей (basename) в
relpath и состав ``known.txt`` для сервера.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

from radio import media_index
from radio.browser import fetcher as fetcher_mod, state
from radio.browser.config import BrowserConfig
from radio.browser.fetcher import BrowserFetcher


class _NoServer:
    """Сервер не нужен: тесты работают только с локальными корнями."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def ensure_dir(self):
        pass

    def list_files(self):
        return []

    def read_text(self, name):
        return None

    def exists(self, name):
        return False

    def put_request(self, text):
        pass

    def put_text(self, name, text):
        self.texts = getattr(self, "texts", {})
        self.texts[name] = text

    def download(self, name, dest_dir):
        raise AssertionError("download не ожидается")

    def delete(self, name):
        pass


def _cfg_pair(cfg, tmp_path):
    """BrowserConfig с SSD-корнем во временной папке."""
    ssd = Path(tmp_path) / "ssd"
    ssd.mkdir(parents=True, exist_ok=True)
    bcfg = dataclasses.replace(BrowserConfig(remote_dir="/tmp/chan"), archive_dir=str(ssd))
    return bcfg, ssd


def _fetcher(cfg, bcfg):
    return BrowserFetcher(cfg, bcfg, dataclasses.replace(cfg.music_server, remote_dir="/tmp/chan"),
                          server_factory=lambda _sc: _NoServer())._fetcher("public")


def test_library_names_cover_both_roots(cfg, tmp_path):
    """known.txt: stems из SD-стейджинга и вложенных папок SSD."""
    bcfg, ssd = _cfg_pair(cfg, tmp_path)
    (Path(cfg.paths.library) / "Staging Track.ogg").write_bytes(b"x")
    nested = ssd / "YandexMusic"
    nested.mkdir()
    (nested / "Archive Track.flac").write_bytes(b"x")

    names = _fetcher(cfg, bcfg)._library_names()
    assert "Staging Track" in names
    assert "Archive Track" in names
    assert names == sorted(names)


def test_known_titles_are_stems_and_skip_empties(cfg, tmp_path):
    bcfg, ssd = _cfg_pair(cfg, tmp_path)
    (ssd / "A.ogg").write_bytes(b"x")
    media_index.sync(cfg, bcfg)
    titles = media_index.known_titles(cfg)
    assert titles == ["A"]


def test_reconcile_queue_migrates_basename_to_relpath(cfg, tmp_path):
    """Старый ключ (голый basename) → relpath внутри своего корня."""
    bcfg, ssd = _cfg_pair(cfg, tmp_path)
    nested = ssd / "YandexMusic"
    nested.mkdir()
    (nested / "Nested Song.ogg").write_bytes(b"x")
    media_index.sync(cfg, bcfg)
    state.set_queue(cfg, ["Nested Song.ogg"], sid="alice")

    live = fetcher_mod.reconcile_queue(cfg, bcfg, "alice")
    assert live == ["YandexMusic/Nested Song.ogg"]
    assert state.get_queue(cfg, "alice") == ["YandexMusic/Nested Song.ogg"]


def test_reconcile_queue_drops_missing_and_keeps_live(cfg, tmp_path):
    bcfg, _ssd = _cfg_pair(cfg, tmp_path)
    (Path(cfg.paths.library) / "Alive.ogg").write_bytes(b"x")
    media_index.sync(cfg, bcfg)
    state.set_queue(cfg, ["Alive.ogg", "Vanished.ogg"], sid="bob")

    live = fetcher_mod.reconcile_queue(cfg, bcfg, "bob")
    assert live == ["Alive.ogg"]
    assert state.get_queue(cfg, "bob") == ["Alive.ogg"]


def test_library_files_returns_catalog_keys(cfg, tmp_path):
    bcfg, ssd = _cfg_pair(cfg, tmp_path)
    nested = ssd / "YandexMusic"
    nested.mkdir()
    (nested / "Nested Song.ogg").write_bytes(b"x")
    (Path(cfg.paths.library) / "Staging.ogg").write_bytes(b"x")
    media_index.sync(cfg, bcfg)

    keys = media_index.keys(cfg)
    assert "YandexMusic/Nested Song.ogg" in keys
    assert "Staging.ogg" in keys
