"""Packaging contract: the wheel must ship the Flask static assets and templates.

These assertions read the installed/source package through :mod:`importlib.resources`
(not the repository paths), so they also catch missing ``package-data`` entries
when the suite is run against an installed wheel.
"""

from __future__ import annotations

from importlib import resources


def test_radio_package_includes_static_assets():
    root = resources.files("radio")
    for name in ("static/browser.js", "static/app.css"):
        asset = root / name
        assert asset.is_file(), f"missing packaged asset: {name}"
        assert asset.read_bytes(), f"packaged asset is empty: {name}"


def test_radio_package_includes_templates():
    template = resources.files("radio") / "templates" / "browser.html"
    assert template.is_file(), "missing packaged template: templates/browser.html"
    assert b"<html" in template.read_bytes().lower()
