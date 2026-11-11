"""Сопоставление названий треков с текстом заказа.

Нормализация :func:`normalize_title` — **канон сервера** ``youtubot``
(``src/youtubot/library.py``) и клиента RPi3 (``aiy-radio/src/radio/yt_fetcher.py``):
все три реализации обязаны давать одинаковый ключ посимвольно, иначе разъезжается
дедуп ``known.txt``/``is_known`` (сервер качает уже имеющееся или не узнаёт трек).
Формула: ``lower()`` → скобки ``(…)``/``[…]``/``{…}`` снимаются, а группа
выбрасывается ЦЕЛИКОМ только если все её токены шумные (шумовые слова/годы/числа/
длительности), иначе внутренний текст сохраняется без скобок → обрезать хвост
после ``•``/``@`` → оставить только буквы, цифры и пробелы → выбросить
токены-шум → схлопнуть пробелы → непустой фолбэк.

⚠️ Менять нормализацию — только СИНХРОННО в трёх местах (этот файл, aiy-radio,
youtubot) и с тестом-паритетом: иначе дедуп молча расходится.

:func:`search_query` — отдельная функция для чистого поискового запроса (сид
автопродления): те же шаги, но регистр СОХРАНЯЕТСЯ и токены-шум НЕ срезаются.
"""

from __future__ import annotations

import os
import re

from .library_util import AUDIO_EXTS

#: Длительности в круглых/квадратных скобках, напр. ``Song (3:45)``.
_RE_DURATION_ROUND = re.compile(r"\(\d+:\d+\)")
_RE_DURATION_SQUARE = re.compile(r"\[\d+:\d+\]")
#: Вся пунктуация/символы (кроме букв, цифр и пробелов) → пробел.
_RE_NON_WORD = re.compile(r"[^\w\s]+", re.UNICODE)
_RE_SPACES = re.compile(r"\s+")
#: Скобочная группа: как в каноне сервера (внутри допускаются другие открывающие).
_RE_BRACKET_CANON = re.compile(r"[\(\[\{][^\)\]\}]*[\)\]\}]")
#: Год и просто число; ``\d+:\d+`` — длительность. В каноне это шум ВНУТРИ скобок.
_RE_NUMBER = re.compile(r"\d+")
_RE_DURATION = re.compile(r"\d+:\d+")

#: Расширения, которые участвуют в сопоставлении.
_OGG_EXT = ".ogg"

#: «Шумовые» основы слов из YouTube-заголовков — сравниваем по началу слова,
#: чтобы ловить словоформы («клип», «клипа», «премьера», «качестве»).
_NOISE_STEMS = (
    "клип", "премьер", "качеств", "высок", "официальн", "ремастер", "видео",
    "музык", "аудио", "новинк", "трек",
    "premiere", "quality", "official", "remaster", "video", "music", "audio",
    "lyric", "skit", "feat", "clip", "mood", "live",
)
#: Точечные «шумовые» токены. ``mv`` добавлен для синхронизации с сервером
#: (серверный ``_NOISE_EXACT`` уже содержит ``mv`` — устранён дрейф).
_NOISE_EXACT = frozenset({"hd", "hq", "4k", "ft", "re", "rec", "mv"})
#: Разделители «хвостов»: всё после них — кредиты/канал, не название.
_TAIL_SEPS = ("•", "@")
_RE_PIPE = re.compile(r"[|｜]")
_RE_BRACKET = re.compile(r"[\(\[\{]([^\(\)\[\]\{\}]*)[\)\]\}]")
#: Непарная открывающая скобка в хвосте (битый/обрезанный источник) — срезаем.
_RE_UNCLOSED_TAIL = re.compile(r"\s*[\(\[\{][^\)\]\}]*$")
#: Хэштеги YouTube (#music, #hit …).
_RE_HASHTAG = re.compile(r"#\S+")
#: Отдельные слова-«годы» (год/года/…) — при показе считаем шумом.
_RE_YEAR_WORD = re.compile(r"\b(?:годов|годы|года|году|год|гг|г)\b", re.IGNORECASE)
_RE_YEAR = re.compile(r"(?:19|20)\d{2}")
_RE_TOKENS = re.compile(r"[\s,;:/\-\u2013\u2014|•]+")
#: Месяцы (им. и род. падежи) — для распознавания «дата-скобок».
_MONTHS = frozenset({
    "январь", "января", "февраль", "февраля", "март", "марта", "апрель", "апреля",
    "май", "мая", "июнь", "июня", "июль", "июля", "август", "августа",
    "сентябрь", "сентября", "октябрь", "октября", "ноябрь", "ноября", "декабрь", "декабря",
    "january", "february", "march", "april", "may", "june", "july", "august",
    "september", "october", "november", "december",
})
#: Слова-«годы» (для дат).
_YEAR_WORDS = frozenset({"год", "года", "году", "годов", "годы", "лет", "г", "гг"})
_RE_DOTTED_DATE = re.compile(r"\d{1,2}[.\-/]\d{1,2}(?:[.\-/]\d{2,4})?")
_RE_SPACED_DASH = re.compile(r"\s+[\-\u2013\u2014]+\s+")
_RE_EDGE_JUNK = " —-–—•|@,.;:"


def _is_noise_token(token: str) -> bool:
    """Служебное ли слово (премьера, клипа, официальный, качество, год)."""
    clean = token.strip(".,!?()[]{}«»\"'").lower()
    if not clean:
        return True
    if _RE_YEAR.fullmatch(clean) or clean in _NOISE_EXACT:
        return True
    if clean in _YEAR_WORDS:
        return True
    return any(clean.startswith(stem) for stem in _NOISE_STEMS)


def _is_remix_group(text: str) -> bool:
    """Скобка — ровно «remix» (регистр/пробелы/пунктуация не важны)."""
    return _RE_NON_WORD.sub(" ", text.lower()).strip() == "remix"


def _is_noise_group(text: str) -> bool:
    """Целиком ли кусок текста «шумом» (ключевые слова, годы, пунктуация)."""
    tokens = [t for t in _RE_TOKENS.split(text) if t]
    if not tokens:
        return True
    return all(_is_noise_token(tok) for tok in tokens)


def _is_date_token(token: str) -> bool:
    """Служебный ли токен даты: число, год, месяц, «года» или 29.06.19."""
    clean = token.strip(".,!?()[]{}«»\"'").lower()
    if not clean:
        return True
    if clean.isdigit() or _RE_YEAR.fullmatch(clean):
        return True
    if clean in _MONTHS or clean in _YEAR_WORDS:
        return True
    return bool(_RE_DOTTED_DATE.fullmatch(clean))


def _is_date_group(text: str) -> bool:
    """Целиком ли скобка — это дата/месяц-год (напр. «24 мая 1992 года»)."""
    tokens = [t for t in _RE_TOKENS.split(text) if t]
    return bool(tokens) and all(_is_date_token(tok) for tok in tokens)


def _letters_digits_spaces(text: str) -> str:
    """Оставить только буквы, цифры и пробелы (``re.UNICODE``).

    Всё прочее — эмодзи/«цветочки», символы, пунктуация и подчёркивание — уходит
    в пробел; пробелы схлопываются, края обрезаются. Кириллица сохраняется
    (``\\w`` при ``re.UNICODE``). ``_`` входит в ``\\w``, поэтому снимаем отдельно.
    """
    text = re.sub(r"[^\w\s]", " ", text)
    text = text.replace("_", " ")
    return _RE_SPACES.sub(" ", text).strip()


def _strip_noise_brackets(text: str) -> str:
    """КОНСЕРВАТИВНО снять скобки ``(…)``/``[…]``/``{…}``.

    Группа выбрасывается ЦЕЛИКОМ, только если её содержимое — полностью шум
    (:func:`_is_noise_group` — клип/premiere/official/год/…) или дата/длительность
    (:func:`_is_date_group` — «24 мая 1992 года», ``3:45``). Если внутри есть
    смысловой текст — сохраняем его, убирая лишь сами скобки (напр.
    ``(Official Music Video)`` уходит, а ``(Live at Wembley)`` — остаётся как
    ``Live at Wembley``). Так «мусорные» заголовки не обнуляются и не схлопывают
    разные треки в один ключ.
    """
    def _repl(match: re.Match) -> str:
        inner = match.group(1)
        if _is_noise_group(inner) or _is_date_group(inner):
            return " "
        return f" {inner} "

    return _RE_BRACKET.sub(_repl, text)


def clean_display(name: str) -> str:
    """Причесать название для показа (файлы и теги НЕ меняем).

    Убирает из YouTube-заголовков «шум»: хвосты после ``•``/``@`` (skit., feat.,
    ``@канал``), сегменты между ``|`` и разделённые тире куски, **хэштеги**
    (``#music`` …) и слова-«годы» (``год/года/…``). **Все** группы в скобках
    ``(…)``/``[…]``/``{…}`` удаляются вместе со скобками — **кроме** ровно
    ``(Remix)``; если после удаления не остаётся ни букв, ни цифр, название
    сохраняется как есть. Тире приводится к ``—``. Пустая строка → ``""``.
    """
    text = (name or "").strip()
    if not text:
        return ""
    stem, ext = os.path.splitext(text)
    if ext.lower() in AUDIO_EXTS:
        text = stem

    # Скобки: убираем содержимое и сами скобки. Исключение — ровно ``(Remix)``.
    # ВАЖНО: делаем это ДО обрезки хвостов ``•``/``@`` — иначе хвост ВНУТРИ
    # скобок (напр. ``(LIVE @ Авторадио)``) оставлял бы висячую ``(LIVE``.
    # Если после удаления не остаётся ни букв, ни цифр — не трогаем (не обнуляем).
    stripped = _RE_BRACKET.sub(
        lambda m: m.group(0) if _is_remix_group(m.group(1)) else "",
        text,
    )
    if any(ch.isalnum() for ch in stripped):
        text = stripped

    for sep in _TAIL_SEPS:
        if sep in text:
            text = text.split(sep, 1)[0]

    segments = [seg for seg in _RE_PIPE.split(text)]
    meaningful = [seg for seg in segments if seg.strip() and not _is_noise_group(seg)]
    if meaningful:
        text = " ".join(meaningful)

    # Хэштеги YouTube (#music, #hit …) — убираем.
    text = _RE_HASHTAG.sub(" ", text)
    # Слова-«годы» (год/года/…) — шум.
    text = _RE_YEAR_WORD.sub(" ", text)

    # «Тире-сегменты»: выбрасываем те, что целиком из служебных слов.
    dash_parts = [p for p in _RE_SPACED_DASH.split(text) if p.strip()]
    kept = [p for p in dash_parts if not _is_noise_group(p)]
    if kept:
        text = " — ".join(kept)

    text = _RE_SPACED_DASH.sub(" — ", text)
    # Непарная открывающая скобка в хвосте (битый/обрезанный источник) — срезаем.
    text = _RE_UNCLOSED_TAIL.sub("", text)
    text = _RE_SPACES.sub(" ", text).strip(_RE_EDGE_JUNK)
    return _RE_SPACES.sub(" ", text).strip()


def _strip_noise_tokens(text: str) -> str:
    """Выбросить токены-шум (клип/premiere/official/…), годы и слова-«годы»."""
    out = []
    for tok in text.split():
        if _RE_YEAR.fullmatch(tok):
            continue
        if _matches_noise_word(tok):
            continue
        out.append(tok)
    return " ".join(out)


# --- канон нормализации (посимвольно как youtubot и aiy-radio) ------------


def _matches_noise_word(token: str) -> bool:
    """Токен — шумовое слово из списков канона (точное/основа/слово-год)."""
    return (
        token in _NOISE_EXACT
        or token in _YEAR_WORDS
        or any(token.startswith(stem) for stem in _NOISE_STEMS)
    )


def _is_canon_noise_token(token: str) -> bool:
    """Шумен ли токен ВНУТРИ скобки по канону: слово-шум / год / число / длительность."""
    return (
        _RE_YEAR.fullmatch(token) is not None
        or _RE_NUMBER.fullmatch(token) is not None
        or _RE_DURATION.fullmatch(token) is not None
        or _matches_noise_word(token)
    )


def _is_canon_noise_only_group(content: str) -> bool:
    """True, только если КАЖДЫЙ токен группы шумный (тогда группа дропается)."""
    return all(_is_canon_noise_token(tok) for tok in content.split())


def normalize_title(title: str) -> str:
    """Нормализовать название для сравнения/дедупа — КАНОН сервера youtubot.

    Должна совпадать с ``youtubot/src/youtubot/library.py:normalize_title`` и
    ``aiy-radio/src/radio/yt_fetcher.py:normalize_title`` **посимвольно**: по
    этому ключу сервер понимает ``known.txt`` (что у нас уже есть) и матчит
    пункты манифеста. Расхождение хотя бы в одном правиле разъезжает дедуп.

    Порядок: ``lower()`` → скобки ``(…)``/``[…]``/``{…}`` снимаются, а группа
    выбрасывается ЦЕЛИКОМ только если все её токены шумные (шумовые слова/годы/
    числа/длительности), иначе внутренний текст сохраняется → обрезка хвоста
    после ``•``/``@`` → только буквы+цифры+пробелы → выкидывание шумовых токенов.

    Гарантия: для НЕПУСТОГО входа результат НЕ пустой (иначе ``"" in n`` на
    сервере счёл бы «известным» всё); если после чистки пусто — фолбэк
    ``_letters_digits_spaces(original)``. Пустой/пробельный вход даёт ``""``
    (как на сервере).
    """
    original = (title or "").lower()
    if not original:
        return ""

    def _replace_bracket(match: re.Match) -> str:
        inner = match.group(0)[1:-1]
        return " " if _is_canon_noise_only_group(inner) else inner

    text = _RE_BRACKET_CANON.sub(_replace_bracket, original)
    for sep in _TAIL_SEPS:
        if sep in text:
            text = text.split(sep, 1)[0]
    text = _letters_digits_spaces(text)
    result = _RE_SPACES.sub(" ", _strip_noise_tokens(text)).strip()
    if result:
        return result
    return _letters_digits_spaces(original).strip()


def search_query(title: str) -> str:
    """Чистый поисковый запрос (сид автопродления) для отправки на сервер.

    Консервативно снимает скобки (группа-шум/дата выкидывается, значимая —
    остаётся без скобок), режет хвост после ``•``/``@`` и оставляет только буквы,
    цифры и пробелы (эмодзи/«цветочки»/символы/пунктуация/``_`` → пробел).

    В отличие от :func:`normalize_title` регистр СОХРАНЯЕТСЯ и токены-шум НЕ
    срезаются: это текст для поиска на YouTube, а не ключ дедупа. Непустая
    гарантия та же. Пустой/пробельный вход → ``""``.
    """
    raw = title or ""
    text = _strip_noise_brackets(raw)
    for sep in _TAIL_SEPS:
        if sep in text:
            text = text.split(sep, 1)[0]
    text = _letters_digits_spaces(text)
    if not text:
        text = _letters_digits_spaces(raw)
    return text


#: Свёртка для «мягкого» сравнения названий (э/ё → е), как в локальной волне.
_FOLD_MAP = str.maketrans({"э": "е", "ё": "е"})


def fold_norm(s: str) -> str:
    """Свёртка э/ё → е в нормализованной строке (нижний регистр)."""
    return str(s or "").lower().translate(_FOLD_MAP)


def alnum_tokens(norm: str) -> list[str]:
    """Токены нормы с разрезом по границе «буквы|цифры» и свёрткой э/ё.

    ``"ак47 александр"`` → ``["ак", "47", "александр"]``: так слитно набранный
    запрос сопоставляется с нормой «ак 47 триагрутрика …», где цифры — отдельный
    токен. Для матчинга заказа (см. ``media_index.match_query_keys``).
    """
    out: list[str] = []
    for tok in fold_norm(norm).split():
        cur = ""
        prev_digit: bool | None = None
        for ch in tok:
            digit = ch.isdigit()
            if cur and digit is not prev_digit:
                out.append(cur)
                cur = ""
            cur += ch
            prev_digit = digit
        if cur:
            out.append(cur)
    return out


def match_library(query: str, names: list[str]) -> list[str]:
    """Подобрать имена файлов библиотеки, подходящие под текст запроса.

    Учитываются только имена с расширением ``.ogg`` (регистронезависимо);
    расширение отрезается, а остаток нормализуется. Приоритет совпадений:
    точное равенство нормализованных названий, затем вхождение запроса как
    подстроки, затем наличие всех токенов запроса. Результат дедуплицирован
    с сохранением порядка (exact → substring → tokens). Пустой запрос → ``[]``.

    :param query: текст заказа (может содержать пунктуацию/длительности).
    :param names: имена файлов (как в библиотеке, с расширением).
    :returns: подходящие исходные имена в порядке приоритета.
    """
    q = normalize_title(query)
    if not q:
        return []

    q_tokens = q.split()
    candidates: list[tuple[str, str]] = []  # (норм. название, исходное имя)
    for name in names:
        if not str(name).lower().endswith(_OGG_EXT):
            continue
        stem = os.path.splitext(name)[0]
        norm = normalize_title(stem)
        if norm:
            candidates.append((norm, name))

    exact: list[str] = []
    substring: list[str] = []
    tokens: list[str] = []
    for norm, name in candidates:
        if norm == q:
            exact.append(name)
        elif q in norm:
            substring.append(name)
        elif q_tokens and all(tok in norm for tok in q_tokens):
            tokens.append(name)

    result: list[str] = []
    seen: set[str] = set()
    for group in (exact, substring, tokens):
        for name in group:
            if name not in seen:
                seen.add(name)
                result.append(name)
    return result


def library_match_one(query: str, names: list[str]) -> str | None:
    """Найти ОДИН наиболее подходящий файл библиотеки (``.ogg``) под запрос.

    Логика совпадает с фетчером (``MusicFetcher._library_match``): сначала точное
    равенство нормализованных названий, затем вхождение запроса как подстроки,
    затем (для длинных запросов, len ≥ 10) — обратное вхождение имени файла в
    запрос. Обратное вхождение зеркалит серверный ``is_known``: если сервер счёл
    пункт «known» по фаззи и не скачал его, мы обязаны подставить его из Библиотеки.
    Token-матч (как в :func:`match_library`) здесь намеренно НЕ используется, чтобы
    подпись источника в UI («с диска»/«с сервера») не расходилась с реальным добором.

    :param query: текст заказа/название пункта волны.
    :param names: имена файлов (как в библиотеке, с расширением).
    :returns: подходящее исходное имя или ``None``. Пустой запрос → ``None``.
    """
    q = normalize_title(query)
    if not q:
        return None

    candidates: list[tuple[str, str]] = []
    for name in names:
        if not str(name).lower().endswith(_OGG_EXT):
            continue
        norm = normalize_title(os.path.splitext(name)[0])
        if norm:
            candidates.append((norm, name))

    for norm, name in candidates:
        if norm == q:
            return name
    for norm, name in candidates:
        if q in norm:
            return name
    # Обратное вхождение — как серверный ``is_known`` (фаззи, len ≥ 10): название
    # из манифеста может содержать более короткое имя файла Библиотеки. Без этого
    # трек, который сервер счёл «known» и НЕ скачал, не подставлялся — очередь
    # недобиралась. Слишком короткие имена (``3``, ``a``) — мусор из имён файлов:
    # норма ``3`` входит в любое название с цифрой 3, поэтому подставлялся чужой
    # трек (живой случай 11.11.2026: «Город 312 — Фонари» → файл ``3.ogg``).
    if len(q) >= 10:
        for norm, name in candidates:
            if len(norm) >= 4 and norm in q:
                return name
    return None
