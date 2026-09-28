"""Тесты каталога станций: переключение по кругу для кнопок «вперёд/назад»."""

from __future__ import annotations

from radio import stations as stations_mod


def test_neighbour_forward_within_catalog():
    first = stations_mod.STATIONS[0]
    second = stations_mod.neighbour(first.id, 1)
    assert second is stations_mod.STATIONS[1]


def test_neighbour_backward_within_catalog():
    second = stations_mod.STATIONS[1]
    prev = stations_mod.neighbour(second.id, -1)
    assert prev is stations_mod.STATIONS[0]


def test_neighbour_wraps_forward_from_last():
    last = stations_mod.STATIONS[-1]
    nxt = stations_mod.neighbour(last.id, 1)
    assert nxt is stations_mod.STATIONS[0]


def test_neighbour_wraps_backward_from_first():
    first = stations_mod.STATIONS[0]
    prev = stations_mod.neighbour(first.id, -1)
    assert prev is stations_mod.STATIONS[-1]


def test_neighbour_unknown_id_goes_to_edges():
    assert stations_mod.neighbour("", 1) is stations_mod.STATIONS[0]
    assert stations_mod.neighbour("", -1) is stations_mod.STATIONS[-1]
    assert stations_mod.neighbour("nope", 5) is stations_mod.STATIONS[0]
