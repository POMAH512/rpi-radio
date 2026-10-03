# Архитектура (`radio`)

Домашнее интернет‑радио: Raspberry Pi 5 (host‑OS, без docker) + MPD → Bluetooth‑колонка JBL,
заказы музыки с внешнего сервера, расписание/погода/праздники/TTS по‑русски, собственное
мобильное веб‑приложение. Два независимых канала: **8081** (звук на Pi/MPD→JBL) и
**8082** (звук в браузере клиента).

Оглавление: [Компоненты](#компоненты) · [Два канала](#два-канала-8081-и-8082) ·
[Процессы и потоки](#процессы-и-потоки) · [Хранилища/состояния](#хранилища-и-состояния) ·
[Алгоритм волны](#алгоритм-волны-wave_fetcher) · [Мультиюзер](#мультипользовательский-8082) ·
[Названия](#названия-titles) · [Обложки](#обложки) · [API](#http-api-сводка).

## Компоненты

```
src/radio/
  config.py            конфиг из config.yaml (+ env RADIO_*); пути/лимиты/провайдеры
  mpd.py               минимальный MPD-клиент (TCP), команды + idle
  server_client.py     SFTP к внешнему серверу музыки (put_request/exists/download/delete/...)
  library_util.py      ОБЩИЕ файловые утилиты (имена, path-safe пути, обложки, asset_ver)
  wave_store.py        ОБЩАЯ логика волны/pending над dict
  wave_fetcher.py      ОБЩИЙ алгоритм фетчера волны (база WaveFetcher + хуки)
  music_fetcher.py     8081-фетчер (тонкий подкласс) + enforce_cap
  wavestate.py         8081-хранилище волны (файл+лок над wave_store)
  queue_ops.py         операции живой очереди MPD
  autoplay.py          «бесконечное радио» для 8081 (триггеры заказа, сид, фолбэк)
  titles.py            нормализация/матчинг названий + clean_display
  weather.py           OWM → wttr.in → met.no, совет по одежде
  holidays.py          holiday.txt / birthday.txt (Пасха православная)
  schedule.py          schedule.txt (пары время/действие)
  tts.py               gTTS (кэш, backoff)
  announcements.py     объявление поверх музыки (pause → pw-play → resume)
  jingles.py           джинглы станций/громкости (НЕ подключены)
  stations.py          каталог РФ-станций по жанрам
  webapp.py            Flask 8081: UI + /api/*
  service.py           оркестратор 8081 (threads) + watchdog
  browser/
    config.py          BrowserConfig + session_server_cfg (канал сервера на сессию)
    state.py           очередь/волна/pending на сессию (+ gc/is_empty)
    fetcher.py         BrowserFetcher (менеджер сессий) → _BrowserWaveFetcher
    webapp.py          Flask 8082: /api/browser/*
    app.py             точка входа юнита radio-browser.service
  static/…             app.css, app.js (8081), browser.js (8082), cover.jpg
  templates/…          index.html (8081), browser.html (8082)
```

## Два канала (8081 и 8082)

| | 8081 | 8082 |
|---|---|---|
| Юнит | `radio.service` | `radio-browser.service` |
| Звук | MPD на Pi → JBL | `<audio>` в браузере клиента |
| Очередь | живая очередь MPD (`consume 1`) | JSON `data/browser_state.json` / `browser_sessions/<sid>.json` |
| Волна | `data/wave_state.json` | на сессию (тот же `wave_store`) |
| Канал сервера | `music_server.remote_dir` (обычно `downloads/pi`) | `browser.remote_dir` (`downloads/pi-browser`) или `channels_root/<sid>` (мультиюзер) |
| Автопродление | `autoplay.py` (на сервере 0 файлов → сид) | самопродление в браузерном фетчере |
| Погода/праздники/TTS/расписание | да | нет |

Общие: папка `library/` (файлы качает любой канал; удаление физического файла доступно обоим) и
SSH‑доступ (`music_server.*`). **Плейлисты Библиотеки на 8082 — персональные** (см. ниже).
Файлы 8081 логики (`service.py`, `webapp.py`, `queue_ops.py`, `autoplay.py`,
`wavestate.py`, `stations.py`, `config.py`) каналом 8082 не импортируются.

## Процессы и потоки

**radio.service** (`service.py`): поток на компонент — `fetcher` (`MusicFetcher.run_forever`),
`autoplay` (`Autoplay.run_forever`), `scheduler` (расписание), `webapp` (Flask 8081) и
`watchdog`. Фетчер и autoplay зовут `Service._beat(name)`; если пульс пропал дольше
`LOOP_STALE_SECONDS=600`, watchdog пишет `faulthandler.dump_traceback()` и `os._exit(1)`
(systemd `Restart=on-failure` поднимает за ~10 c). Проверка раз в `WATCHDOG_CHECK_INTERVAL=30`.

**radio-browser.service** (`browser/app.py`): один поток `BrowserFetcher.run_forever`
(менеджер сессий) + Flask 8082. Watchdog на 8082 НЕ подключён (см. ROADMAP).

## Хранилища и состояния

```
/home/pi/radio/
  library/                     аудио (.ogg) + парные .jpg (общая для обоих каналов)
  data/mpd.*                   MPD db/log/pid/state/socket
  data/wave_state.json         8081: sig/titles/cursor/stall + pending (см. wave_store)
  data/autoplay_state.json     8081: сид, cooldown, user_paused
  data/browser_state.json      8082 legacy-канал "public"
  data/browser_sessions/<sid>.json  8082 мультиюзер: по файлу на устройство
  tts_cache/                   кэш gTTS
  sounds/                      джинглы (легаси; не используются)
  config.yaml                  рабочий конфиг с секретами (НЕ в git)
```

`wave_store` хранит по волне: `sig` (sha256 содержимого `playlist.txt`), `titles` (манифест),
`cursor` (сколько пунктов уже забрано/пропущено), `stall_since`, плюс `pending`+`until` (флаг
«едет волна» для UI). Смена `sig` сбрасывает `cursor`/`stall` — это новая волна.

## Алгоритм волны (`wave_fetcher`)

Фетчер каждые `poll_interval` сек: читает `playlist.txt` канала → при новой волне сбрасывает
курсор → добирает очередь до `list_target`, строго в порядке манифеста:
- пункт есть точным/подстрочным совпадением на сервере → **скачать** (`.ogg` + опц. `.jpg`),
  удалить на сервере, добавить в очередь;
- иначе есть в Библиотеке (`titles.library_match_one`) → **подставить** (сервер его не качал,
  т.к. он в `known.txt`) → в UI помечается `source:"disk"`, иначе `"server"`;
- пункт уже стоит в очереди → просто идём дальше (не блокируемся);
- пункт нигде не найден → ждём, пока волна «в пути» (`pending` или висит `request.txt`);
  если «следующий» пункт манифеста уже приехал — текущий сервер пропустил → пропускаем сразу.

**Окно загрузки (важно).** Сервер выкладывает `playlist.txt` и качает `.ogg` **асинхронно**;
в этот промежуток на канале нет файлов. Поэтому «нет файлов» ≠ «волна пустая». Логика:
- 8081 (`SKIP_WHEN_NO_SERVER_FILES=False`): ждёт `wave_stall_seconds`, потом пропускает по одному;
- 8082 (`SKIP_WHEN_NO_SERVER_FILES=True`, `LEFTOVER_ANYTIME=True`): сперва тоже ждёт окно
  `wave_stall_seconds`; если файлов так и нет — пропускает **весь остаток манифеста разом**
  (чтобы дойти до автозаказа новой волны). Раньше пропускал сразу — из‑за этого свежая волна
  «выгорала» за один тик, и очередь оставалась недобранной (см. CHANGELOG `58afd90`).

`known.txt` выкладывается на сервер **сразу после каждого скачанного трека** (eager) и при
старте такта (`_sync_known` пишет только при изменении — сравнивает sha256). Это уменьшает
повторные скачивания yt‑dlp.

Различия каналов спрятаны в хуках подклассов: `_server()`, `_queue_files()`, `_add_local()`,
`_wave()/_set_wave()/_advance()/_set_stall()`, `_is_pending()/_set_pending()`,
`_after_download()` (8081: `mpd.update("")+wait_update()`), `_after_tick()` (8081: `enforce_cap`;
8082: самопродление `_maybe_request`), `_ensure_remote_dir()`.

## Мультипользовательский 8082

Включается `browser.multiuser: true` (`channels_root`, `session_ttl_seconds`). Тогда:
- `sid` = заголовок `X-Client-Id` (фронт хранит в `localStorage.radio_sid`, генерит UUID);
  санитайз `[A-Za-z0-9_-]{1,64}`, пусто → `public`;
- у каждого `sid` свой канал сервера `channels_root/<sid>` и свой JSON состояния;
- `public` — легаси‑канал `pi-browser`; в мультиюзере фетчер его **не обслуживает**;
- пустые сессии (`is_empty`: нет queue/titles и не pending) пропускаются фетчером (SFTP не
  открываем) и GC‑чистятся раньше (`empty_ttl`, по умолч. 3600 c); неактивные — по
  `session_ttl_seconds` (7 дней). GC — раз в час.
- Требует серверного патча `pi.py` (авто‑обнаружение `channels_root/*`) — см.
  [SERVER_CONTRACT.md](../operations/SERVER_CONTRACT.md).

## Персональные плейлисты Библиотеки (8082)

Вкладка «Библиотека» играет JSON-плейлист ВЛАДЕЛЬЦА (`sid`), а не общий список:

- Пути (`browser/playlists.py`): `public` → легаси `data/library_playlist.json`; остальные →
  `data/library_playlists/<sid>.json`. Структура `{version, name, updated_at, tracks:[…]}`;
  чтение/запись — атомарно (`.tmp`+`os.replace`) под локом. `GET` файлов не создаёт.
- **Физические файлы общие** (`library/` + SSD `browser.archive_dir`); удаление строки из
  плейлиста правит только JSON владельца и файлы не трогает.
- **Обработчик запросов** (`playlist_handler.py`): `handle(query, *, library, archive, count, sid,
  handler, rng)` → `{accepted, message, tracks}`. Заглушка `"stub"` (`browser.playlist_handler`):
  «Запрос принят» + `default_playlist_size` (5) случайных треков РПи (детерминированно по
  `sid`+`query`). Будущая генерация «под настроение» — новый handler за тем же интерфейсом.
- `POST /api/browser/playlist/order {query}` прогоняет обработчик и **заменяет** личный плейлист.
- `library_util.audio_files_in(root)` / `make_entry(source, root, name)` — общий перебор/формат
  пункта (использует обработчик).

## Названия (`titles`)

- `normalize_title` — ключ сопоставления, **идентичен на обеих сторонах** (Pi и сервер): lower →
  выбросить целиком скобочные группы `(...)`, `[...]`, `{...}` → обрезать хвост после `•`/`@` →
  пунктуация → пробел → выбросить токены‑шум (годы `19xx/20xx`, `hd/hq/4k/ft/…`, слова
  `клип/премьера/official/live/…`). Цель — схлопнуть разные видео одной песни и не перекачивать.
- `library_match_one` — ОДИН библиотечный файл (exact → substring по `.ogg`), как в фетчере.
- `match_library` — список совпадений (добавляет token‑match; шире, чем фетчер).
- `clean_display` — **только показ**: снимает YouTube‑шум; файлы/теги не трогает. Скобки
  снимаются ДО обрезки хвостов `•`/`@`, плюс режется «висячая» непарная скобка (чтобы не
  оставалось `(LIVE`).

## Обложки

Сервер кладёт рядом с `.ogg` парный `.jpg` (реальный thumb либо свою заглушку). Фетчеры забирают
(`_maybe_cover`). Отдача: 8081 `GET /api/cover/<path>`, 8082 `GET /api/browser/cover/<path>`
(path‑safe). `/api/now` (8081) отдаёт `cover` (URL/null); `_song_view` (8082) — `cover: true/false`.
Фронт: `<img id="player-cover">` — ambient‑фон всей страницы (blur) на обоих каналах; без обложки —
плейсхолдер `static/cover.jpg`. MediaSession (локскрин 8082) управляет play/pause/next/prev
(seek убран); на http/LAN API недоступен (secure context only) — молча no‑op.

## HTTP API (сводка)

**8081** `webapp.py`: `GET /` (UI), `GET /api/now|radio|library|orders`, `GET /api/cover/<path>`,
`POST /api/play|control|volume|order|orders/remove|announce|library/delete`.
`/api/orders` = `{items, pending}` — живая очередь + волновой хвост (`state:"wave"`, поле
`source:"disk"|"server"`); `pending` — «едет волна».

**8082** `browser/webapp.py`: `GET /`, `GET /api/browser/radio|queue|library|stream/<file>|cover/<file>`,
`GET /api/browser/playlist|track/<source>/<file>|trackcover/<source>/<file>` (API плеера
библиотеки; `track`/`trackcover` — без состояния),
`POST /api/browser/playlist/remove` (правит JSON-плейлист владельца),
`POST /api/browser/playlist/order {query}` (обработчик → заменяет личный плейлист),
`POST /api/browser/play|advance|remove|order`. Плейлисты и stateful‑запросы читают
`X-Client-Id` (для `playlist*` без заголовка → `public`).
`/api/browser/queue` = `{items, pending, fallback}`.

## Где что менять

- логика волны/добора — `wave_fetcher.py` (+ хуки в `music_fetcher.py` / `browser/fetcher.py`);
- состояние волны — `wave_store.py`; очереди — `queue_ops.py` (8081) / `browser/state.py` (8082);
- названия/показ — `titles.py`;
- UI 8081 — `webapp.py` + `templates/index.html` + `static/app.js`; UI 8082 —
  `browser/webapp.py` + `templates/browser.html` + `static/browser.js`; стили общие `static/app.css`.
