"""Тесты ``radio.query_parser`` - разбор запроса (правила + LLM-путь)."""

from __future__ import annotations

import json

import pytest

from radio import query_parser as qp


# ---------------------------------------------------------------------------
# Rule-based путь (enabled=False)
# ---------------------------------------------------------------------------

def _rules(query: str) -> qp.Intent:
    return qp.parse_intent(query, enabled=False)


def test_count_with_mood_words_is_preserved():
    # Ключевой сценарий из жалобы: число не должно съедать настроение/музыку.
    intent = _rules("50 энергичных песен в дорогу")
    assert intent.count == 50
    assert intent.minutes is None
    assert "энергичн" in intent.query
    assert "в дорогу" in intent.query
    assert "50" not in intent.query
    assert "песен" not in intent.query


def test_count_after_noun_is_detected():
    intent = _rules("энергичных песен 50")
    assert intent.count == 50
    assert "энергичн" in intent.query


def test_count_basic_forms():
    assert _rules("50 песен").count == 50
    assert _rules("дай 20 треков").count == 20
    assert _rules("give me ten songs").count == 10
    assert _rules("пятьдесят пять песен").count == 55


def test_count_not_confused_by_years_or_bpm():
    for phrase in ("трэп 2015-2020", "170 bpm", "музыка 90-х", "50-летие", "5 километров"):
        assert _rules(phrase).count is None


def test_duration_minutes_and_clean():
    intent = _rules("3 часа рока")
    assert intent.minutes == 180
    assert intent.count is None
    assert intent.query == "рока"
    assert _rules("на 45 минут джаза").minutes == 45
    assert _rules("полчаса блюза").minutes == 30
    assert _rules("half an hour").minutes == 30


def test_era_decade_and_range():
    lo, hi = _rules("музыка 90-х").year_lo, _rules("музыка 90-х").year_hi
    assert (lo, hi) == (1990, 1999)
    assert (_rules("треки 1980-е").year_lo, _rules("треки 1980-е").year_hi) == (1980, 1989)
    assert (_rules("музыка 1985-1995").year_lo, _rules("музыка 1985-1995").year_hi) == (1985, 1995)
    assert (_rules("восьмидесятые").year_lo, _rules("восьмидесятые").year_hi) == (1980, 1989)
    # «50» без суффикса - это НЕ эра
    assert _rules("50 треков").year_lo is None


@pytest.mark.parametrize("dash", ["-", "\u2013", "\u2014"])
def test_era_range_dash_variants(dash):
    text = f"музыка 1985{dash}1995"
    intent = _rules(text)
    assert (intent.year_lo, intent.year_hi) == (1985, 1995)


@pytest.mark.parametrize("dash", ["-", "\u2013", "\u2014"])
def test_era_decade_dash_variants(dash):
    text = f"музыка 90{dash}х"
    intent = _rules(text)
    assert (intent.year_lo, intent.year_hi) == (1990, 1999)


def test_bpm_extraction():
    assert _rules("энергичный трек 128 bpm").target_bpm == 128
    assert _rules("темп 120 рок").target_bpm == 120
    assert _rules("рок без темпа").target_bpm is None


def test_exclusions_classified():
    assert _rules("рок без рэпа").exclude_genre == "рэпа"
    assert _rules("что-нибудь кроме 50 Cent").exclude_artist == "50 Cent"
    assert _rules("jazz").exclude_genre is None


def test_include_genre_extracted():
    """«джаз» - это include-жанр, а «без джаза» - только exclude."""
    assert _rules("джаз на вечер").genre == "Jazz"
    assert _rules("вечерний джаз").genre == "Jazz"
    assert _rules("рок баллады").genre == "Rock"
    assert _rules("без джаза").genre is None
    assert _rules("без джаза").exclude_genre == "джаза"


def test_leading_verb_stripped():
    assert _rules("дай 50 энергичных песен в дорогу").query.startswith("энергичн")


def test_defaults_when_nothing_requested():
    intent = _rules("лоу-фай")
    assert intent.count is None
    assert intent.minutes is None
    assert intent.query == "лоу-фай"


# ---------------------------------------------------------------------------
# LLM путь
# ---------------------------------------------------------------------------

def _fake_llm(monkeypatch, content: str):
    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return json.dumps({"content": content}).encode("utf-8")

    monkeypatch.setattr(qp.urllib.request, "urlopen", lambda *a, **k: _Resp())


def test_llm_count_used_when_rules_miss(monkeypatch):
    # «полусотни» правила не понимают - count берём из ответа LLM (есть счётное слово).
    _fake_llm(monkeypatch, json.dumps({"count": 50, "minutes": 0, "query": "сборник лёгкой музыки"}))
    intent = qp.parse_intent("сборник из полусотни треков", enabled=True)
    assert intent.source == qp.LLM
    assert intent.count == 50
    assert "сборник" in intent.query  # смысл сохранён


def test_llm_count_one_rejected_for_bare_genre(monkeypatch):
    # 1.5B любит возвращать count=1 на голый жанр - это не «одна песня».
    _fake_llm(monkeypatch, json.dumps({"count": 1, "minutes": 0, "query": "джаз"}))
    assert qp.parse_intent("джаз", enabled=True).count is None


def test_llm_count_needs_song_noun(monkeypatch):
    # «музыка 90-х»: число 9 - часть десятилетия, счётного слова нет -> count нет.
    _fake_llm(monkeypatch, json.dumps({"count": 9, "minutes": 0, "query": "90-х"}))
    intent = qp.parse_intent("музыка 90-х", enabled=True)
    assert intent.count is None
    assert (intent.year_lo, intent.year_hi) == (1990, 1999)
    assert "музыка" in intent.query  # LLM не вправе потерять «музыка»


def test_llm_query_rejected_when_content_dropped(monkeypatch):
    # LLM выбросила «спокойный»/«музыка» - берём исходный смысл из правил.
    _fake_llm(monkeypatch, json.dumps({"count": 0, "minutes": 0, "query": "джаз вечер"}))
    intent = qp.parse_intent("спокойный джаз на вечер", enabled=True)
    assert intent.query == "спокойный джаз на вечер"


def test_llm_cannot_hallucinate_filters(monkeypatch):
    # Схема LLM не содержит фильтров, а её текст не перебивает правила:
    # эра/BPM/исключения берутся только из детерминированных правил.
    _fake_llm(monkeypatch, json.dumps({"count": 50, "minutes": 0, "query": "энергичная музыка"}))
    intent = qp.parse_intent("50 энергичных песен в дорогу", enabled=True)
    assert intent.year_lo is None and intent.year_hi is None
    assert intent.target_bpm is None and intent.bpm_lo is None
    assert intent.exclude_genre is None and intent.exclude_artist is None
    assert intent.query == "энергичных в дорогу"  # правила сохраняют смысл


def test_llm_translation_rejected_when_rules_miss(monkeypatch):
    # Правила не нашли размер, а LLM перевела RU→EN - берём исходный текст правил.
    _fake_llm(monkeypatch, json.dumps({"count": 0, "minutes": 0, "query": "something"}))
    intent = qp.parse_intent("что-нибудь весёлое", enabled=True)
    assert intent.query == "что-нибудь весёлое"


def test_llm_minutes_ignored_without_evidence(monkeypatch):
    _fake_llm(monkeypatch, json.dumps({"count": 0, "minutes": 90, "query": "джаз"}))
    assert qp.parse_intent("джаз", enabled=True).minutes is None


def test_llm_unavailable_falls_back_to_rules(monkeypatch):
    def boom(*a, **k):
        raise OSError("connection refused")

    monkeypatch.setattr(qp.urllib.request, "urlopen", boom)
    intent = qp.parse_intent("50 энергичных песен в дорогу", enabled=True)
    assert intent.source == qp.RULES
    assert intent.count == 50


def test_llm_foreign_json_falls_back_to_rules(monkeypatch):
    # Ответ без ключа query (напр. от другого сервиса) - это не Intent.
    _fake_llm(monkeypatch, json.dumps({"items": []}))
    intent = qp.parse_intent("50 песен", enabled=True)
    assert intent.source == qp.RULES
    assert intent.count == 50


def test_llm_garbage_falls_back_to_rules(monkeypatch):
    _fake_llm(monkeypatch, "not json at all")
    intent = qp.parse_intent("50 песен", enabled=True)
    assert intent.source == qp.RULES


def test_disabled_never_calls_llm(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("LLM must not be called when disabled")

    monkeypatch.setattr(qp.urllib.request, "urlopen", boom)
    intent = qp.parse_intent("50 песен", enabled=False)
    assert intent.source == qp.RULES
    assert intent.count == 50


def test_max_count_clamps(monkeypatch):
    _fake_llm(monkeypatch, json.dumps({"count": 5000, "minutes": 0, "query": "рок"}))
    assert qp.parse_intent("5000 треков", enabled=True, max_count=100).count == 100


def test_to_dict_roundtrip():
    intent = _rules("50 песен")
    data = intent.to_dict()
    assert data["count"] == 50
    assert data["source"] == qp.RULES
