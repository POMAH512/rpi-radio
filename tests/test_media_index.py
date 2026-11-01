"""Тесты единого каталога медиафайлов (``radio.media_index``)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from radio import media_index
from radio.browser.config import BrowserConfig
from radio.config import Config


@pytest.fixture
def env(tmp_path: Path) -> tuple[Config, BrowserConfig]:
    """Конфиг SD-стейджинга, SSD-архива и каталога state."""
    cfg = Config()
    cfg.paths.base = str(tmp_path)
    cfg.paths.library = str(tmp_path / "library")
    cfg.paths.data = str(tmp_path / "data")
    for folder in (cfg.paths.library, cfg.paths.data):
        Path(folder).mkdir(parents=True, exist_ok=True)
    ssd = tmp_path / "ssd"
    ssd.mkdir()
    return cfg, BrowserConfig(archive_dir=str(ssd))


def _make(root: str, rel: str, payload: bytes = b"x") -> str:
    """Создать файл (с подкаталогами) и вернуть его путь."""
    path = os.path.join(root, *rel.replace("\\", "/").split("/"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(payload)
    return path


def _entries(cfg: Config, key: str | None = None) -> list[dict]:
    """Записи сохранённого индекса (можно отфильтровать по ключу)."""
    data = media_index.load(cfg)
    if key is None:
        return data["entries"]
    return [e for e in data["entries"] if e["key"] == key]


def test_sync_scans_ssd_recursively_and_sd_top_level(env):
    """SSD обходится рекурсивно, SD — только верхний уровень; не-аудио мимо."""
    cfg, bcfg = env
    _make(cfg.paths.library, "root.ogg")
    _make(cfg.paths.library, "sub/nested.ogg")          # SD: подкаталог не читаем
    _make(cfg.paths.library, "cover.jpg")
    _make(cfg.paths.library, "notes.txt")
    _make(bcfg.archive_dir, "top.ogg")
    _make(bcfg.archive_dir, "disc/deep/track.ogg")
    _make(bcfg.archive_dir, "disc/deep/cover.jpg")

    data = media_index.sync(cfg, bcfg)

    keys = sorted(e["key"] for e in data["entries"])
    assert keys == ["disc/deep/track.ogg", "root.ogg", "top.ogg"]
    assert data["roots"] == {"sd": cfg.paths.library, "ssd": bcfg.archive_dir}
    assert data["schema"] == media_index.SCHEMA
    assert data["built_at"] > 0

    root = next(e for e in data["entries"] if e["key"] == "root.ogg")
    assert root["root"] == "sd"
    assert root["name"] == "root.ogg"
    assert root["stem"] == "root"
    assert root["norm"] == "root"
    assert root["size"] == 1
    assert isinstance(root["mtime"], int)
    assert root["bitrate"] is None

    deep = next(e for e in data["entries"] if e["key"] == "disc/deep/track.ogg")
    assert deep["root"] == "ssd" and deep["stem"] == "track"

    assert media_index.load(cfg)["entries"] == data["entries"]


def test_sync_skips_root_outside_disk(env, tmp_path):
    """Несуществующий корень не попадает в ``roots`` и в записи."""
    cfg, bcfg = env
    _make(cfg.paths.library, "a.ogg")
    bcfg.archive_dir = str(tmp_path / "no-such-ssd")

    data = media_index.sync(cfg, bcfg)

    assert data["roots"] == {"sd": cfg.paths.library}
    assert [e["key"] for e in data["entries"]] == ["a.ogg"]


def test_twins_are_stored_in_both_roots_and_lookup_prefers_ssd(env):
    """Одинаковый ключ в двух корнях хранится дважды; поиск берёт SSD."""
    cfg, bcfg = env
    sd_path = _make(cfg.paths.library, "twin.ogg")
    ssd_path = _make(bcfg.archive_dir, "twin.ogg")
    media_index.sync(cfg, bcfg)

    twins = _entries(cfg, "twin.ogg")
    assert sorted(e["root"] for e in twins) == ["sd", "ssd"]

    assert media_index.lookup(cfg, bcfg, "twin.ogg") == (ssd_path, "disk")
    # ключ с ведущим «./» и обратными слэшами тоже распознаётся
    assert media_index.lookup(cfg, bcfg, ".\\twin.ogg") == (ssd_path, "disk")
    assert media_index.lookup(cfg, bcfg, "./twin.ogg") == (ssd_path, "disk")
    assert sd_path != ssd_path


def test_lookup_falls_back_to_sd_and_drops_dead_entry(env):
    """Исчезнувший SSD-файл выпадает из индекса, находится SD-двойник."""
    cfg, bcfg = env
    sd_path = _make(cfg.paths.library, "twin.ogg")
    ssd_path = _make(bcfg.archive_dir, "twin.ogg")
    media_index.sync(cfg, bcfg)
    os.remove(ssd_path)

    assert media_index.lookup(cfg, bcfg, "twin.ogg") == (sd_path, "internal")

    twins = _entries(cfg, "twin.ogg")
    assert [e["root"] for e in twins] == ["sd"]


def test_lookup_unknown_key_self_heals_index(env):
    """Ключ, которого нет в индексе, но есть на диске, добавляется сам."""
    cfg, bcfg = env
    _make(cfg.paths.library, "seed.ogg")
    media_index.sync(cfg, bcfg)
    late = _make(bcfg.archive_dir, "fresh/added.ogg")

    assert _entries(cfg, "fresh/added.ogg") == []

    assert media_index.lookup(cfg, bcfg, "fresh/added.ogg") == (late, "disk")

    healed = _entries(cfg, "fresh/added.ogg")
    assert len(healed) == 1
    assert healed[0]["root"] == "ssd"
    assert healed[0]["stem"] == "added"


def test_lookup_returns_none_when_file_exists_nowhere(env):
    """Если файла нет нигде — ``None`` и записей не появляется."""
    cfg, bcfg = env
    _make(cfg.paths.library, "a.ogg")
    media_index.sync(cfg, bcfg)
    before = len(_entries(cfg))

    assert media_index.lookup(cfg, bcfg, "ghost.ogg") is None
    assert media_index.lookup(cfg, bcfg, "") is None
    assert len(_entries(cfg)) == before


def test_resolve_by_title_matches_noisy_suffix_and_prefers_ssd(env):
    """Название с шумом ``(Official Video)`` совпадает по норме; SSD первый."""
    cfg, bcfg = env
    _make(cfg.paths.library, "Artist - Song (Official Video).ogg")
    ssd_path = _make(bcfg.archive_dir, "Artist - Song.ogg")
    media_index.sync(cfg, bcfg)

    assert media_index.resolve_by_title(
        cfg, bcfg, "Artist - Song (Official Video)"
    ) == (ssd_path, "disk")

    os.remove(ssd_path)
    found = media_index.resolve_by_title(cfg, bcfg, "Artist - Song")
    assert found is not None
    assert found[0] == os.path.join(
        cfg.paths.library, "Artist - Song (Official Video).ogg"
    )
    assert found[1] == "internal"
    # мёртвая SSD-запись вычищена, SD осталась
    norms = sorted(e["root"] for e in _entries(cfg))
    assert norms == ["sd"]


def test_resolve_by_title_without_match_or_empty_title(env):
    """Пустое/несовпадающее название — ``None``."""
    cfg, bcfg = env
    _make(cfg.paths.library, "Artist - Song.ogg")
    media_index.sync(cfg, bcfg)

    assert media_index.resolve_by_title(cfg, bcfg, "!!!") is None
    assert media_index.resolve_by_title(cfg, bcfg, "Other Track") is None


def test_known_titles_sorted_unique_stems_without_empties(env):
    """``known_titles`` — сортированные уникальные stem'ы, без пустых."""
    cfg, bcfg = env
    _make(cfg.paths.library, "b.ogg")
    _make(cfg.paths.library, "a.ogg")
    _make(bcfg.archive_dir, "a.ogg")                    # двойник — один stem
    _make(bcfg.archive_dir, "!!!.ogg")                  # норма пустая — мимо
    _make(bcfg.archive_dir, "folder/c.ogg")
    media_index.sync(cfg, bcfg)

    titles = media_index.known_titles(cfg)

    assert titles == ["a", "b", "c"]
    assert all(t.strip() for t in titles)
    assert len(titles) == len(set(titles))


def test_add_remove_roundtrip(env):
    """``add`` вставляет/обновляет запись, ``remove`` убирает все корни."""
    cfg, bcfg = env
    media_index.sync(cfg, bcfg)
    ssd_path = _make(bcfg.archive_dir, "new.ogg")
    sd_path = _make(cfg.paths.library, "new.ogg")

    media_index.add(cfg, bcfg, ssd_path)
    media_index.add(cfg, bcfg, sd_path)
    media_index.add(cfg, bcfg, str(Path(bcfg.archive_dir) / "outside.jpg"))
    media_index.add(cfg, bcfg, str(Path(cfg.paths.data) / "outside.ogg"))

    added = _entries(cfg, "new.ogg")
    assert sorted(e["root"] for e in added) == ["sd", "ssd"]

    assert media_index.remove(cfg, "new.ogg") == 2
    assert _entries(cfg, "new.ogg") == []
    assert media_index.remove(cfg, "new.ogg") == 0


def test_prune_removes_vanished_entries_and_reports_them(env):
    """``prune`` вычищает пропавшие файлы и возвращает их ключи."""
    cfg, bcfg = env
    _make(cfg.paths.library, "stay.ogg")
    gone_sd = _make(cfg.paths.library, "gone-sd.ogg")
    gone_ssd = _make(bcfg.archive_dir, "disc/gone-ssd.ogg")
    media_index.sync(cfg, bcfg)
    os.remove(gone_sd)
    os.remove(gone_ssd)

    removed = media_index.prune(cfg, bcfg)

    assert sorted(removed) == ["disc/gone-ssd.ogg", "gone-sd.ogg"]
    assert [e["key"] for e in _entries(cfg)] == ["stay.ogg"]
    assert media_index.prune(cfg, bcfg) == []


def test_load_corrupt_json_returns_empty_skeleton(env):
    """Битый JSON не бросает, а даёт пустой скелет."""
    cfg, _bcfg = env
    path = Path(media_index.index_path(cfg))
    path.write_text('{"schema": 1, "entries": [', encoding="utf-8")

    data = media_index.load(cfg)

    assert data == {
        "schema": media_index.SCHEMA,
        "built_at": 0.0,
        "roots": {},
        "entries": [],
    }
    assert media_index.stats(cfg) == {
        "entries": 0,
        "sd": 0,
        "ssd": 0,
        "built_at": 0.0,
        "age_s": None,
    }


def test_load_missing_file_returns_empty_skeleton(env):
    """Отсутствующий индекс читается как пустой."""
    cfg, _bcfg = env
    assert not os.path.exists(media_index.index_path(cfg))

    assert media_index.load(cfg)["entries"] == []
    assert media_index.stats(cfg)["age_s"] is None


def test_save_is_atomic_and_keeps_cyrillic(env):
    """``save`` пишет UTF-8 без escape'ов и не оставляет ``.tmp``."""
    cfg, _bcfg = env
    data = media_index.load(cfg)
    data["entries"] = [
        {"key": "Песня.ogg", "root": "sd", "stem": "Песня", "norm": "песня"}
    ]

    media_index.save(cfg, data)

    raw = Path(media_index.index_path(cfg)).read_text(encoding="utf-8")
    assert "Песня" in raw and "\\u" not in raw
    assert json.loads(raw)["entries"][0]["key"] == "Песня.ogg"
    assert not os.path.exists(media_index.index_path(cfg) + ".tmp")


def test_stats_counts_per_root(env):
    """``stats`` считает записи по корням и возраст индекса."""
    cfg, bcfg = env
    _make(cfg.paths.library, "sd1.ogg")
    _make(bcfg.archive_dir, "ssd1.ogg")
    _make(bcfg.archive_dir, "disc/ssd2.ogg")
    media_index.sync(cfg, bcfg)

    info = media_index.stats(cfg)

    assert info["entries"] == 3
    assert info["sd"] == 1
    assert info["ssd"] == 2
    assert info["built_at"] > 0
    assert info["age_s"] is not None and info["age_s"] >= 0


# --- match_query_keys: локальная подстановка заказа (как match_library 8081) ---

def _entry(key, root, norm, **extra):
    name = key.rsplit("/", 1)[-1]
    entry = {
        "key": key,
        "root": root,
        "name": name,
        "stem": os.path.splitext(name)[0],
        "norm": norm,
        "size": 1,
        "mtime": 1,
        "bitrate": None,
    }
    entry.update(extra)
    return entry


def test_match_query_keys_real_case_ssd_flac(env):
    """Живой кейс 29.10.2026: «ак47 александр» находит SSD-флак «Александра».

    Слитное «ак47» и норма «ак 47 триагрутрика…» сходятся тиром all-tokens
    (разрез букв/цифр), хотя ``titles.match_library`` (ogg-only) их не видит.
    """
    cfg, _bcfg = env
    media_index.save(cfg, {
        "schema": 1,
        "built_at": 1.0,
        "roots": {"ssd": _bcfg.archive_dir, "sd": cfg.paths.library},
        "entries": [
            _entry(
                "Yandex/АК-47, Триагрутрика, Витя АК, VibeTGK, Jahmal TGK - Александр.flac",
                "ssd",
                "ак 47 триагрутрика витя ак vibetgk jahmal tgk александр",
            ),
            _entry("АК-47, Триагрутрика - Картель.ogg", "ssd", "ак 47 триагрутрика картель"),
        ],
    })

    keys = media_index.match_query_keys(cfg, "ак47 александр")

    assert keys == [
        "Yandex/АК-47, Триагрутрика, Витя АК, VibeTGK, Jahmal TGK - Александр.flac"
    ]
    # «Картель» не содержит «александр» — не подходит (нужны ВСЕ токены).
    assert media_index.match_query_keys(cfg, "картель") == [
        "АК-47, Триагрутрика - Картель.ogg"
    ]


def test_match_query_keys_tier_order_exact_first(env):
    """Exact-норма идёт раньше token-совпадений."""
    cfg, _bcfg = env
    media_index.save(cfg, {
        "schema": 1,
        "built_at": 1.0,
        "roots": {},
        "entries": [
            _entry("zz-token/АК-47 - Александр Токен.ogg", "ssd",
                   "ак 47 александр токен"),
            _entry("АК-47 - Александр.ogg", "sd", "ак 47 александр"),
        ],
    })

    keys = media_index.match_query_keys(cfg, "ак 47 александр")

    assert keys[0] == "АК-47 - Александр.ogg"      # exact
    assert keys[1] == "zz-token/АК-47 - Александр Токен.ogg"  # substring


def test_match_query_keys_dedupe_prefers_ssd_then_ext(env):
    """Дубли по norm схлопываются: SSD приоритетнее SD, .ogg приоритетнее .flac."""
    cfg, _bcfg = env
    media_index.save(cfg, {
        "schema": 1,
        "built_at": 1.0,
        "roots": {},
        "entries": [
            _entry("dup/Песня.flac", "ssd", "песня"),
            _entry("Песня.ogg", "ssd", "песня"),
            _entry("Песня.mp3", "sd", "песня"),
        ],
    })

    assert media_index.match_query_keys(cfg, "песня") == ["Песня.ogg"]
    # SSD-flac выигрывает у SD-mp3 (master — архив):
    media_index.save(cfg, {
        "schema": 1,
        "built_at": 1.0,
        "roots": {},
        "entries": [
            _entry("dup/Песня.flac", "ssd", "песня"),
            _entry("Песня.mp3", "sd", "песня"),
        ],
    })
    assert media_index.match_query_keys(cfg, "песня") == ["dup/Песня.flac"]


def test_match_query_keys_limit_and_exclude(env):
    cfg, _bcfg = env
    media_index.save(cfg, {
        "schema": 1,
        "built_at": 1.0,
        "roots": {},
        "entries": [
            _entry("a/Один.ogg", "ssd", "ак 47 один"),
            _entry("b/Два.ogg", "ssd", "ак 47 два"),
            _entry("c/Три.ogg", "ssd", "ак 47 три"),
        ],
    })

    keys = media_index.match_query_keys(cfg, "ак 47", limit=2)
    assert len(keys) == 2
    assert media_index.match_query_keys(cfg, "ак 47", limit=1,
                                        exclude_norms={"ак 47 один"}) == ["b/Два.ogg"]


def test_match_query_keys_empty_query_and_catalog(env):
    cfg, _bcfg = env
    assert media_index.match_query_keys(cfg, "   ") == []
    assert media_index.match_query_keys(cfg, "ак 47", limit=0) == []


def test_lookup_uses_key_map_and_refreshes_after_save(env):
    """``lookup`` ищет по карте ключей и видит записи, добавленные после save()."""
    cfg, bcfg = env
    deep = _make(bcfg.archive_dir, "a/b/track.ogg")
    media_index.sync(cfg, bcfg)
    assert media_index.lookup(cfg, bcfg, "a/b/track.ogg") == (deep, "disk")

    added = _make(cfg.paths.library, "two.ogg")
    media_index.add(cfg, bcfg, added)
    assert media_index.lookup(cfg, bcfg, "two.ogg") == (added, "internal")
