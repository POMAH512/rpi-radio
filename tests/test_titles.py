"""Тесты titles.py: нормализация названий и подбор из библиотеки."""

from __future__ import annotations

import pytest

from radio.titles import (
    alnum_tokens,
    clean_display,
    fold_norm,
    library_match_one,
    match_library,
    normalize_title,
    search_query,
)


# --- normalize_title -----------------------------------------------------

def test_normalize_lowercases_and_trims():
    assert normalize_title("  Song Name ") == "song name"


def test_normalize_drops_round_duration():
    assert normalize_title("Track (3:45)") == "track"


def test_normalize_drops_square_duration():
    assert normalize_title("Track [12:03]") == "track"


def test_normalize_replaces_punctuation():
    assert normalize_title("AC/DC - Back in Black!!!") == "ac dc back in black"


def test_normalize_collapses_spaces():
    assert normalize_title("a    --   b") == "a b"


def test_normalize_empty():
    assert normalize_title("") == ""
    assert normalize_title("   ") == ""


# --- normalize_title: шум/скобки/годы не должны мешать дедупу -------------

def test_normalize_strips_bracket_noise_and_year():
    """Скобочные группы шума, годы и видео-теги не должны различать один трек."""
    assert normalize_title(
        "Кристина Орбакайте - Пьяная Вишня (official video 2018 год)"
    ) == normalize_title("Кристина Орбакайте - Пьяная Вишня (LIVE)") == (
        "кристина орбакайте пьяная вишня"
    )


def test_normalize_bracket_year_matches_clean_title():
    assert normalize_title("Би-2 - Лайки (2016)") == normalize_title("БИ-2 - Лайки")


def test_normalize_keeps_meaningful_square_bracket():
    """Консервативные скобки: значимую группу сохраняем (год внутри срезаем).

    Регресс «слишком агрессивной» чистки: ``[Big Love Show 2020]`` - это событие,
    а не шум, поэтому его нельзя выбрасывать целиком (иначе разные треки
    схлопывались в один ключ/обнулялись).
    """
    assert normalize_title("X - Y [Big Love Show 2020]") == "x y big love show"


def test_normalize_drops_pure_date_square_bracket():
    assert normalize_title("X - Y [2020]") == "x y"


def test_normalize_noise_only_brackets_not_empty():
    """Название из одних скобок/эмодзи-шума НЕ обнуляется (непустой фолбэк)."""
    assert normalize_title("(Official Video) 🎬🎵") == "official video"
    assert normalize_title("(Official Video) 🎬🎵") != ""
    assert normalize_title("@channel") == "channel"       # пусто до @ -> фолбэк
    assert normalize_title("@channel") != ""


def test_normalize_keeps_meaningful_group_inner_text():
    """Значимую скобку снимаем, текст внутри сохраняем."""
    assert normalize_title("Artist - Song (Acoustic Version)") == (
        "artist song acoustic version"
    )


def test_normalize_distinct_titles_do_not_collapse():
    """Два разных трека не должны схлопываться в один ключ."""
    a = normalize_title("Band - Song (Part 1)")
    b = normalize_title("Band - Song (Part 2)")
    assert a != b
    assert a == "band song part 1"
    assert b == "band song part 2"


def test_noise_only_title_remains_resolvable():
    """«Мусорное» название не обнуляется и резолвится в реальный файл."""
    assert normalize_title("(Official Video) 🎬") != ""
    assert library_match_one(
        "(Official Video)", ["(Official Video).ogg"]
    ) == "(Official Video).ogg"


# --- normalize_title: паритет с сервером youtubot и aiy-radio -------------
# Ключ ``normalize_title`` общий с сервером (``youtubot/library.py``) и клиентом
# RPi3 (``aiy-radio/yt_fetcher.py``). Любое расхождение = «сервер не узнаёт трек
# и качает его повторно». Кейсы - те же «золотые пары», что в обоих проектах
# (замер 24.10.2026: 21 трек из 341 сервер не узнавал).


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        # Шумные скобки удаляются целиком.
        ("Kino - Gruppa Krovi (Official Video)", "kino gruppa krovi"),
        ("Песня [Live 2019]", "песня"),
        # Значимая скобка СОХРАНЯЕТСЯ - иначе дедуп разъезжается с сервером.
        ("Песня (Remix)", "песня remix"),
        (
            "Tiësto - In My Memory (DJ Vegas Remix) ｜ Mohib Beats",
            "tiësto in my memory dj vegas remix mohib beats",
        ),
        (
            "SEVILLE (ARTIK & ASTI) - БРИЛЛИАНТ (Official Visualizer 2026)",
            "seville artik asti бриллиант visualizer",
        ),
        (
            "Armin Van Buuren - Fine Without You (Amelie Tens Remix) - "
            "Armin Van Buuren Meets Amelie Tens",
            "armin van buuren fine without you amelie tens remix "
            "armin van buuren meets amelie tens",
        ),
        # Скобка в середине: обе части названия остаются.
        ("A (B) C", "a b c"),
        # Подчёркивание - разделитель слов (сервер делает так же).
        ("Clean_Name", "clean name"),
        # Хвост после •/@ обрезается.
        ("Artik & Asti - Грустный дэнс • Official", "artik asti грустный дэнс"),
        # Числа и длительности в скобках - шум.
        ("Song (3:45)", "song"),
        # Год вне скобок - шум.
        ("HammAli & Navai - Ноты (2018)", "hammali navai ноты"),
        # Непустой результат даже из чистого шума: пустой ключ ломает дедуп.
        ("Official Video", "official video"),
        ("", ""),
    ],
)
def test_normalize_title_matches_server_canon(title, expected):
    """Канон совпадает с сервером и aiy-radio посимвольно."""
    assert normalize_title(title) == expected


def test_normalize_title_never_empty_for_non_empty_input():
    """Вход с буквами/цифрами не должен давать пустой ключ."""
    for title in ("HD", "4K", "Official Video (Premiere 2025)"):
        assert normalize_title(title) != ""


def test_normalize_title_emoji_only_is_empty_like_server():
    """Только эмодзи → пустой ключ (так же на сервере); клиент такие не пишет."""
    assert normalize_title("🔥") == ""


def test_normalize_title_date_group_follows_canon():
    """Дата в скобках: канон НЕ знает месяцев и сохраняет значимые токены.

    Раньше здесь была «умная» дата-логика (месяцы), которой нет на сервере:
    ключи расходились, и сервер не узнавал трек.
    """
    assert normalize_title("Песня (24 мая 1992 года)") == "песня 24 мая"
    assert normalize_title("Песня (3:45)") == "песня"


# --- search_query: чистый поисковый запрос (сид) --------------------------

def test_search_query_keeps_letters_digits_and_case():
    assert search_query("Кристина Орбакайте - Пьяная Вишня (official video 2018 год)") == (
        "Кристина Орбакайте Пьяная Вишня"
    )
    assert search_query("Artist - Track 2020") == "Artist Track 2020"


def test_search_query_drops_emoji_symbols_brackets():
    assert search_query("Artist - Track 🎵🔥 [Official Video] (2018)") == "Artist Track"
    assert search_query("Song_name") == "Song name"       # ``_`` -> пробел


def test_search_query_cuts_tail_after_bullet_and_at():
    assert search_query("Artist - Track • skit. feat. X @channel") == "Artist Track"
    assert search_query("Artist - Track @channel") == "Artist Track"


def test_search_query_never_empty_for_noisy_input():
    assert search_query("(Official Video)") == "Official Video"   # фолбэк, регистр сохранён
    assert search_query("(Official Video)") != ""
    assert search_query("") == ""
    assert search_query("   ") == ""


# --- match_library -------------------------------------------------------

def test_match_exact():
    names = ["Song One.ogg", "Song Two.ogg"]
    assert match_library("Song One", names) == ["Song One.ogg"]


def test_match_substring():
    names = ["Dire Straits - Brothers In Arms.ogg"]
    assert match_library("brothers", names) == ["Dire Straits - Brothers In Arms.ogg"]


def test_match_tokens():
    names = ["Dire Straits - Brothers In Arms.ogg"]
    assert match_library("arms straits", names) == ["Dire Straits - Brothers In Arms.ogg"]


def test_match_ignores_non_ogg():
    names = ["a.mp3", "a.flac", "a.ogg"]
    assert match_library("a", names) == ["a.ogg"]


def test_match_ogg_extension_case_insensitive():
    names = ["Track.OGG"]
    assert match_library("track", names) == ["Track.OGG"]


def test_match_priority_exact_before_substring():
    names = ["My Song Remix.ogg", "My Song.ogg", "song demo.ogg"]
    assert match_library("my song", names) == ["My Song.ogg", "My Song Remix.ogg"]


def test_match_dedup_preserves_order():
    # одно и то же имя не должно попасть в результат дважды
    names = ["My Song.ogg"]
    assert match_library("my song", names) == ["My Song.ogg"]


def test_match_empty_query():
    assert match_library("", ["a.ogg"]) == []
    assert match_library("   ", ["a.ogg"]) == []


def test_match_no_match():
    assert match_library("zzz", ["a.ogg", "b.ogg"]) == []


# --- clean_display: чистка YouTube-шума для показа -------------------------

@pytest.mark.parametrize(
    "raw,expected",
    [
        ("Лисицын - Глаза твои • skit. Михаил Круг (премьера, высокое качество, 2025)",
         "Лисицын — Глаза твои"),
        ("Lisitsyn - Lilies of the Valley • skit. Mikhail Krug (premiere, high quality, 2026)",
         "Lisitsyn — Lilies of the Valley"),
        ("David Bowie - Space Oddity (Official Video)", "David Bowie — Space Oddity"),
        ("Земфира - ПММЛ (Official Video)", "Земфира — ПММЛ"),
        ("7Б - Молодые ветра ｜ Official Video ｜ 2001", "7Б — Молодые ветра"),
        ("MACHETE  - Нежность (Official Music Video)", "MACHETE — Нежность"),
        ("Би-2 - Я никому не верю (2022)", "Би-2 — Я никому не верю"),
        ("Стас Михайлов, Artik&Asti - Возьми мою руку @StasMihailov",
         "Стас Михайлов, Artik&Asti — Возьми мою руку"),
        ("ANNA ASTI - ЦАРИЦА ( Премьера клипа 2023 )", "ANNA ASTI — ЦАРИЦА"),
        ("Группа «Воскресение» - Один взгляд назад (24 мая 1992 года)",
         "Группа «Воскресение» — Один взгляд назад"),
        ("Исполнитель - Песня (29 июня 2019)", "Исполнитель — Песня"),
        ("Kate Bush - Running Up That Hill - Official Music Video",
         "Kate Bush — Running Up That Hill"),
        ("track1.ogg", "track1"),
    ],
)
def test_clean_display_strips_noise(raw, expected):
    assert clean_display(raw) == expected


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("Би-2 - Молитва (OST «Метро»)", "Би-2 — Молитва"),
        ("Баста - Выпускной (Медлячок)", "Баста — Выпускной"),
        ("Мумий Тролль - Дельфины", "Мумий Тролль — Дельфины"),
        ("Заточка - Человечек (альбом «Как в американском фильме», 2019)",
         "Заточка — Человечек"),
        ("Л.В. Бетховен - К Элизе - Beethoven - Fur Elise",
         "Л.В. Бетховен — К Элизе — Beethoven — Fur Elise"),
        ("Dan Balan - Hold on love ( Крутое выступление в Казахстане)",
         "Dan Balan — Hold on love"),
        ("КРАСАВЦЫ LOVE RADIO - РАНДЕВУ [Big Love Show 2020]",
         "КРАСАВЦЫ LOVE RADIO — РАНДЕВУ"),
        ("Кристина Орбакайте - Пьяная Вишня (official video 2018 год)",
         "Кристина Орбакайте — Пьяная Вишня"),
        ("(Live)", "(Live)"),                       # только скобка — не обнуляем
        ("(KalashnikoFF Eurodance mix)", "(KalashnikoFF Eurodance mix)"),  # не ровно remix
    ],
)
def test_clean_display_removes_all_brackets(raw, expected):
    assert clean_display(raw) == expected


@pytest.mark.parametrize(
    "raw,expected",
    [
        # ровно (Remix) сохраняется (в т.ч. регистр), прочие скобки - режутся
        ("Galibri & Mavik - Взгляни на небо (Remix) (Mood Video)",
         "Galibri & Mavik — Взгляни на небо (Remix)"),
        ("Исполнитель - Песня (remix)", "Исполнитель — Песня (remix)"),
        ("Исполнитель - Песня (DJ Remix)", "Исполнитель — Песня"),
        # хэштеги и слова-«годы» убираем, кавычки оставляем
        ('НОВЫЙ хит 2026 года "КАПКАН" #music #lovesong #2026song',
         'НОВЫЙ хит 2026 "КАПКАН"'),
    ],
)
def test_clean_display_remix_hashtags_yearwords(raw, expected):
    assert clean_display(raw) == expected


def test_clean_display_empty():
    assert clean_display("") == ""
    assert clean_display("   ") == ""


@pytest.mark.parametrize("dash", ["-", "\u2013", "\u2014"])
def test_clean_display_strips_edge_dashes(dash):
    assert clean_display(f"{dash} Song {dash}") == "Song"


@pytest.mark.parametrize("dash", ["-", "\u2013", "\u2014"])
def test_clean_display_normalizes_spaced_dash(dash):
    assert clean_display(f"Artist {dash} Track") == "Artist \u2014 Track"


# --- library_match_one ---------------------------------------------------

def test_library_match_one_exact_preferred():
    names = ["My Song Remix.ogg", "My Song.ogg"]
    assert library_match_one("My Song", names) == "My Song.ogg"


def test_library_match_one_substring():
    names = ["Dire Straits - Brothers In Arms.ogg"]
    assert library_match_one("brothers", names) == "Dire Straits - Brothers In Arms.ogg"


def test_library_match_one_reverse_substring():
    # Библиотечное имя - подстрока длинного названия из манифеста (серверный
    # ``is_known`` фаззи считает такой трек «known» и не качает его).
    names = ["Хали-гали, паратрупер.ogg"]
    assert library_match_one(
        "ЛЕПРИКОНСЫ - Хали-гали, паратрупер. 1999", names
    ) == "Хали-гали, паратрупер.ogg"


def test_library_match_one_reverse_needs_long_query():
    # Обратное вхождение включается только для длинных запросов (как is_known ≥10).
    names = ["Хит.ogg"]
    assert library_match_one("хит", names) == "Хит.ogg"  # exact
    assert library_match_one("Мой хит", names) is None   # короткий запрос - без фаззи


def test_library_match_one_no_match():
    assert library_match_one("Unknown", ["Other.ogg"]) is None
    assert library_match_one("", ["Other.ogg"]) is None


def test_library_match_one_ignores_tokens_only():
    # token-матч (как в match_library) здесь НЕ применяется - иначе UI врал бы
    names = ["Dire Straits - Brothers In Arms.ogg"]
    assert library_match_one("arms straits", names) is None


def test_library_match_one_ignores_non_ogg():
    assert library_match_one("a", ["a.mp3", "a.flac"]) is None
    assert library_match_one("a", ["a.ogg"]) == "a.ogg"


# --- fold_norm / alnum_tokens: мягкое сравнение для заказа -----------------

def test_fold_norm_collapses_e_yo():
    assert fold_norm("Дэфо Ёлка") == "дефо елка"
    assert fold_norm("") == ""


def test_alnum_tokens_splits_digit_boundaries():
    # «ак47» ≡ «ак 47»: слитный запрос сопоставим с нормой из каталога
    assert alnum_tokens("ак47 александр") == ["ак", "47", "александр"]
    assert alnum_tokens("ак 47 александр") == ["ак", "47", "александр"]
    assert alnum_tokens("2pac changes") == ["2", "pac", "changes"]


def test_alnum_tokens_folds_e_yo_and_empty():
    assert alnum_tokens("Ёлкин хит") == ["елкин", "хит"]
    assert alnum_tokens("") == []


# --- clean_display: хвосты внутри скобок / непарные скобки ---------------

def test_clean_display_tail_inside_brackets_no_dangling():
    # ``@`` был внутри ``( … )`` - скобки снимаем ДО обрезки хвоста,
    # чтобы не осталось висячей ``(LIVE``.
    assert clean_display("Zivert - ЯТЛ (LIVE @ Авторадио)") == "Zivert — ЯТЛ"


def test_clean_display_bullet_inside_brackets():
    assert clean_display("Artist - Track (X • Y)") == "Artist — Track"


def test_clean_display_unclosed_bracket_tail_removed():
    assert clean_display("Artist - Song (LIVE") == "Artist — Song"


def test_clean_display_remix_kept_with_tail():
    assert clean_display("Song (Remix) @channel") == "Song (Remix)"
