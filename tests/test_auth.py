"""B1: общий секрет (X-Admin-Token), Origin-проверка и guard'ы разрушающих API."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from radio.browser import state
from radio.browser.config import BrowserConfig
from radio.browser.webapp import create_app

TOKEN = "s3cret-token"
TOKEN_HEADERS = {"X-Admin-Token": TOKEN}

MUTATING_PATHS = [
    "/api/browser/play",
    "/api/browser/advance",
    "/api/browser/remove",
    "/api/browser/order",
    "/api/browser/playlist/remove",
    "/api/browser/playlist/order",
    "/api/browser/export-zip",
    "/api/browser/library/delete",
]

DESTRUCTIVE_PATHS = ["/api/browser/export-zip", "/api/browser/library/delete"]


class FakeServer:
    """Минимальный SFTP-канал: свободен, заказы принимает в список."""

    def __init__(self):
        self.requests: list[str] = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def ensure_dir(self):
        pass

    def exists(self, name):
        return False

    def put_request(self, text):
        self.requests.append(text)


def _prepare(cfg) -> None:
    """Два трека в Библиотеке + непустая очередь (для remove/play)."""
    (Path(cfg.paths.library) / "a.ogg").write_bytes(b"A")
    (Path(cfg.paths.library) / "b.ogg").write_bytes(b"B")
    state.set_queue(cfg, ["a.ogg", "b.ogg"])


def _body(path: str) -> dict:
    return {
        "/api/browser/play": {"source": "orders", "index": 1},
        "/api/browser/advance": {"id": ""},
        "/api/browser/remove": {"items": ["b.ogg"]},
        "/api/browser/order": {"query": "jazz"},
        "/api/browser/playlist/remove": {"items": []},
        "/api/browser/playlist/order": {"query": "q"},
        "/api/browser/export-zip": {
            "source": "internal",
            "format": "original",
            "files": [{"file": "a.ogg", "artist": "", "title": "A"}],
        },
        "/api/browser/library/delete": {"items": ["a.ogg"], "confirm": True},
    }[path]


def _make_app(cfg, tmp_path, *, admin_token=TOKEN, host=None):
    bcfg = dataclasses.replace(
        BrowserConfig(),
        admin_token=admin_token,
        playlist_path=str(tmp_path / "playlist.json"),
        archive_dir=str(tmp_path / "archive"),
        export_temp_dir=str(tmp_path / "export_tmp"),
    )
    if host is not None:
        bcfg = dataclasses.replace(bcfg, host=host)
    server = FakeServer()
    app = create_app(cfg, bcfg, cfg.music_server, server_factory=lambda _sc: server)
    app.testing = True
    return app, server


# --- токен-гейт: все 8 мутирующих роутов ----------------------------------

@pytest.mark.parametrize("path", MUTATING_PATHS)
def test_mutating_without_token_is_401(cfg, tmp_path, path):
    _prepare(cfg)
    app, _server = _make_app(cfg, tmp_path)
    resp = app.test_client().post(path, json=_body(path))
    assert resp.status_code == 401
    assert resp.get_json()["ok"] is False


@pytest.mark.parametrize("path", MUTATING_PATHS)
def test_mutating_with_token_is_200(cfg, tmp_path, path):
    _prepare(cfg)
    app, _server = _make_app(cfg, tmp_path)
    resp = app.test_client().post(path, json=_body(path), headers=TOKEN_HEADERS)
    assert resp.status_code == 200


def test_mutating_with_wrong_token_is_401(cfg, tmp_path):
    _prepare(cfg)
    app, _server = _make_app(cfg, tmp_path)
    resp = app.test_client().post(
        "/api/browser/play", json=_body("/api/browser/play"),
        headers={"X-Admin-Token": "wrong"},
    )
    assert resp.status_code == 401


@pytest.mark.parametrize("path", MUTATING_PATHS)
def test_empty_admin_token_disables_gate(cfg, tmp_path, path):
    _prepare(cfg)
    app, _server = _make_app(cfg, tmp_path, admin_token="")
    resp = app.test_client().post(path, json=_body(path))
    assert resp.status_code == 200


def test_index_renders_token_meta_only_when_gate_enabled(cfg, tmp_path):
    _prepare(cfg)
    app_on, _ = _make_app(cfg, tmp_path)
    html_on = app_on.test_client().get("/").get_data(as_text=True)
    assert 'name="admin-token"' in html_on
    assert f'content="{TOKEN}"' in html_on

    app_off, _ = _make_app(cfg, tmp_path, admin_token="")
    html_off = app_off.test_client().get("/").get_data(as_text=True)
    assert 'name="admin-token"' not in html_off


# --- разрушающие роуты: JSON-only + confirm + Origin -----------------------

def test_library_delete_requires_confirm_true(cfg, tmp_path):
    _prepare(cfg)
    app, _ = _make_app(cfg, tmp_path)
    client = app.test_client()
    target = Path(cfg.paths.library) / "a.ogg"

    for body in (
        {"items": ["a.ogg"]},
        {"items": ["a.ogg"], "confirm": False},
        {"items": ["a.ogg"], "confirm": "true"},
    ):
        resp = client.post(
            "/api/browser/library/delete", json=body, headers=TOKEN_HEADERS
        )
        assert resp.status_code == 400
        assert resp.get_json()["ok"] is False
    assert target.exists()                       # ничего не удалено


def test_destructive_routes_reject_form_encoded_body(cfg, tmp_path):
    _prepare(cfg)
    app, _ = _make_app(cfg, tmp_path)
    client = app.test_client()

    resp = client.post(
        "/api/browser/library/delete",
        data={"items": "a.ogg", "confirm": "true"},
        headers=TOKEN_HEADERS,
    )
    assert resp.status_code == 400

    payload = json.dumps(_body("/api/browser/export-zip"))
    resp = client.post(
        "/api/browser/export-zip",
        data={"payload": payload},
        headers=TOKEN_HEADERS,
    )
    assert resp.status_code == 400
    assert (Path(cfg.paths.library) / "a.ogg").exists()


@pytest.mark.parametrize("path", DESTRUCTIVE_PATHS)
def test_wrong_origin_is_rejected(cfg, tmp_path, path):
    _prepare(cfg)
    app, _ = _make_app(cfg, tmp_path)
    resp = app.test_client().post(
        path,
        json=_body(path),
        headers={**TOKEN_HEADERS, "Origin": "http://evil.example"},
    )
    assert resp.status_code == 403


@pytest.mark.parametrize("path", DESTRUCTIVE_PATHS)
def test_same_origin_and_referer_are_accepted(cfg, tmp_path, path):
    _prepare(cfg)
    app, _ = _make_app(cfg, tmp_path)
    client = app.test_client()

    resp = client.post(
        path, json=_body(path),
        headers={**TOKEN_HEADERS, "Origin": "http://localhost"},
    )
    assert resp.status_code == 200

    # Referer проверяется, когда Origin не прислан.
    _prepare(cfg)
    resp = client.post(
        path, json=_body(path),
        headers={**TOKEN_HEADERS, "Referer": "http://localhost/some/page"},
    )
    assert resp.status_code == 200


def test_origin_accepts_configured_browser_host(cfg, tmp_path):
    _prepare(cfg)
    app, _ = _make_app(cfg, tmp_path, host="192.168.1.50")
    resp = app.test_client().post(
        "/api/browser/library/delete",
        json=_body("/api/browser/library/delete"),
        headers={**TOKEN_HEADERS, "Origin": "http://192.168.1.50:8082"},
    )
    assert resp.status_code == 200


# --- sid-гигиена: read-only чужой sid не создаёт файл сессии ---------------

def _session_file(cfg, sid: str) -> Path:
    return Path(cfg.paths.data) / "browser_sessions" / f"{sid}.json"


def test_read_only_foreign_sid_does_not_create_session(cfg, tmp_path):
    app, _ = _make_app(cfg, tmp_path, admin_token="")
    client = app.test_client()
    resp = client.get("/api/browser/queue", headers={"X-Client-Id": "foreign"})
    assert resp.status_code == 200
    assert not _session_file(cfg, "foreign").exists()


def test_mutating_operation_touches_session(cfg, tmp_path):
    app, _ = _make_app(cfg, tmp_path, admin_token="")
    state.set_queue(cfg, ["a.ogg"], sid="device1")
    resp = app.test_client().post(
        "/api/browser/play",
        json={"source": "orders", "index": 0},
        headers={"X-Client-Id": "device1"},
    )
    assert resp.status_code == 200
    assert _session_file(cfg, "device1").exists()


def test_gate_active_read_touches_session(cfg, tmp_path):
    app, _ = _make_app(cfg, tmp_path)
    resp = app.test_client().get(
        "/api/browser/queue",
        headers={"X-Client-Id": "known", "X-Admin-Token": TOKEN},
    )
    assert resp.status_code == 200
    assert _session_file(cfg, "known").exists()


def test_public_read_keeps_legacy_state_file(cfg, tmp_path):
    app, _ = _make_app(cfg, tmp_path, admin_token="")
    assert app.test_client().get("/api/browser/queue").status_code == 200
    assert (Path(cfg.paths.data) / "browser_state.json").exists()
