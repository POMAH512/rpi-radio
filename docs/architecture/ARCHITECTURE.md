# Архитектура (`radio`)

Домашнее интернет‑радио: Raspberry Pi 5 (host‑OS, без docker) отдаёт веб‑приложение на
порту **8082** (`python -m radio.browser.app`), а звук играет **в браузере клиента**
(телефон/ПК). Пи держит серверную очередь и общую библиотеку, заказывает музыку с внешнего
сервера. Домашняя сеть — основной сценарий; при желании 8082 открывается наружу через релей
(HTTPS + Basic‑auth). Это единственный боевой канал.

Старый канал **8081** (MPD на Pi + Bluetooth‑колонка JBL GO, расписание/погода/праздники/TTS,
автопродление, watchdog) вынесен в отдельный проект для Raspberry Pi 3 + AIY Voice Kit и в
этом репозитории не хранится (см. «Архив 8081»).

Оглавление: [Компоненты](#компоненты) · [Процессы и потоки](#процессы-и-потоки) ·
[Хранилища/состояния](#хранилища-и-состояния) · [Алгоритм волны](#алгоритм-волны-wave_fetcher) ·
[Мультиюзер](#мультипользовательский-8082) · [Названия](#названия-titles) · [Обложки](#обложки) ·
[API](#http-api-сводка).

## Компоненты

```
src/radio/
  config.py            конфиг из config.yaml (+ env RADIO_*); пути/лимиты/music_server
  server_client.py     SFTP к внешнему серверу музыки (put_request/read_text/download/delete/...)
  library_util.py      ОБЩИЕ файловые утилиты (имена, path-safe пути, обложки, asset_ver)
  wave_store.py        ОБЩАЯ логика волны/pending над dict
  wave_fetcher.py      ОБЩИЙ алгоритм фетчера волны (база WaveFetcher + хуки)
  titles.py            нормализация/матчинг названий + clean_display
  stations.py          каталог РФ-станций по жанрам
  playlist_handler.py  обработчик запросов на плейлист Библиотеки ("stub"/"reco")
  query_parser.py      LLM-фронтенд запроса: правила + локальная LLM (Intent; фолбэк на правила)
  browser/
    config.py          BrowserConfig + session_server_cfg (канал сервера на сессию)
    state.py           очередь/волна/сид/health на сессию (+ gc/is_empty)
    playlists.py       персональные JSON-плейлисты Библиотеки (public + <sid>)
    metadata.py        artist/title (имя " - " → теги/БД; ffprobe с мягкой деградацией)
    fetcher.py         BrowserFetcher (менеджер сессий) → _BrowserWaveFetcher
    fetcher_policies.py  политики фетчера: AutoplayPolicy + LocalWavePolicy/fallback
    context.py         WebContext: разделяемые помощники Flask-приложения (song_view, sid, ...)
    webapp.py          Flask 8082: create_app + токен-гейт + регистрация блюпринтов
    routes/            блюпринты: files.py, library.py, queue.py, order.py (URL-правила)
    app.py             точка входа юнита radio-browser.service
  static/…             browser.js, library_player.js, app.css, cover.jpg
  templates/…          browser.html
```

## Процессы и потоки

**radio-browser.service** (`browser/app.py`): один процесс — поток
`BrowserFetcher.run_forever` (менеджер сессий; каждая сессия — свой
`_BrowserWaveFetcher`) + Flask 8082. Watchdog на 8082 НЕ подключён (см. ROADMAP).

Порт **8082** — веб‑приложение радио. Локальный движок подбора (при
`browser.playlist_handler: reco`) слушает `127.0.0.1:8090` и наружу не выставляется.

**radio-tunnel.service** — `autossh`‑обратный SSH‑туннель (внешний доступ, HTTPS +
Basic‑auth).

System (root): `radio-music-copy.timer` — ночное копирование `library/` на SSD в 03:00
(см. `docs/operations/OPERATIONS.md`, раздел про Samba).

## Хранилища и состояния

```
/home/pi/radio/
  library/                     аудио (.ogg) + парные .jpg (общая библиотека)
  data/browser_state.json      канал "public" (легаси-канал pi-browser)
  data/browser_sessions/<sid>.json   мультиюзер: по файлу состояния на устройство
  data/library_playlist.json   персональный плейлист "public"
  data/library_playlists/<sid>.json  персональные плейлисты устройств
  data/download_health.json    глобальное здоровье серверной загрузки/отката
  bin/                         snapshot-src.sh, restore-src.sh
  deploy/                      bin/, systemd/, samba/
  backups/                     tar-снапшоты src (хранятся последние 5)
  config.yaml                  рабочий конфиг с секретами (НЕ в git)
```

`wave_store` хранит по волне: `sig` (sha256 содержимого `playlist.txt`), `titles` (манифест),
`cursor` (сколько пунктов уже забрано/пропущено), `stall_since`, плюс `pending`+`until` (флаг
«едет волна» для UI). Смена `sig` сбрасывает `cursor`/`stall` — это новая волна. Хранилище
браузерного канала — `browser/state.py` (тонкая обёртка над `wave_store` + свой файл/лок на
сессию).

## Алгоритм волны (`wave_fetcher`)

Фетчер каждые `poll_interval` сек: читает `playlist.txt` СВОЕГО канала → при новой волне
сбрасывает курсор → добирает очередь до `list_target`, строго в порядке манифеста:
- пункт пришёл с 4-м полем-подсказкой (контракт v2 — норма локального файла) → **играем
  с диска** (`_local_by_hint`, SD/SSD), не качаем;
- пункт есть точным/подстрочным совпадением на сервере → **скачать** (`.ogg` + опц. `.jpg`),
  удалить на сервере, добавить в очередь;
- иначе есть в Библиотеке (`titles.library_match_one`) → **подставить** (сервер его не качал,
  т.к. он в `known.txt`) → в UI помечается `source:"disk"`, иначе `"server"`;
- пункт уже звучал в окне антиповтора (`browser.repeat_guard_minutes`) → **пропускаем**
  (второй раз не ставим и не качаем);
- пункт уже стоит в очереди → просто идём дальше (не блокируемся);
- пункт нигде не найден → ждём, пока волна «в пути» (`pending` или висит `request.txt`);
  если «следующий» пункт манифеста уже приехал — текущий сервер пропустил → пропускаем сразу.

**Окно загрузки (важно).** Сервер выкладывает `playlist.txt` и качает `.ogg` **асинхронно**;
в этот промежуток на канале нет файлов. Поэтому «нет файлов» ≠ «волна пустая». Браузерный
канал (`SKIP_WHEN_NO_SERVER_FILES=True`, `LEFTOVER_ANYTIME=True`): сперва тоже ждёт окно
`wave_stall_seconds`; если файлов так и нет — пропускает **весь остаток манифеста разом**
(чтобы дойти до автозаказа новой волны). Раньше пропускал сразу — из‑за этого свежая волна
«выгорала» за один тик, и очередь оставалась недобранной (см. CHANGELOG `58afd90`).

`known.txt` выкладывается на сервер **сразу после каждого скачанного трека** (eager) и при
старте такта (`_sync_known` пишет только при изменении — сравнивает sha256). Это уменьшает
повторные скачивания yt‑dlp. Формат — контракт v2 (`radio.known_ids.snapshot_lines`): первая
строка `#v2`, далее `video_id|норма` (или просто норма). Маркер говорит серверу отдавать
манифест-плейлист с `id` и подсказками «пункт уже есть у клиента»; связки «норма → id»
клиент копит в `data/known_ids.json` (по ним дедуп переживает локализованные названия).

**Сид новой волны** — последний пункт текущего манифеста (`_tail_seed`): продолжение
строится от конца плейлиста. Если манифеста нет — голова очереди, затем запомненный
`state.seed`. У пункта с подсказкой сидом идёт настоящее имя локального файла.

**Локализованный заголовок.** Сервер пишет в манифест локализованное название (часто англ.),
а файл сохраняет под реальным (рус.) — сопоставить по имени нельзя. Такому неразобранному
пункту фетчер приписывает незабранный файл сервера, не нужный следующим пунктам
(`_claimable_server_file`), и двигает курсор (иначе буфер залипал на 1 треке).

Различия каналов (теперь — только одной сессии от другой) спрятаны в хуках подкласса
`_BrowserWaveFetcher`: `_server()`, `_queue_files()`, `_add_local()`,
`_wave()/_set_wave()/_advance()/_set_stall()`, `_is_pending()/_set_pending()`,
`_after_tick()` (самопродление `_maybe_request`), `_ensure_remote_dir()`,
`_fallback_fill()` (добор из Библиотеки при сбое сервера).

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
- **Обработчик запросов** (`playlist_handler.py`): `handle(query, *, library, archive, count,
  sid, handler, rng)` → `{accepted, message, tracks}`. Заглушка `"stub"` (`browser.playlist_handler`):
  «Запрос принят» + `default_playlist_size` случайных треков РПи (детерминированно по
  `sid`+`query`); `"reco"` — движок подбора reco-api на `127.0.0.1:8090`. Будущая генерация
  «под настроение» — новый handler за тем же интерфейсом.
- **LLM‑фронтенд запроса** (`query_parser.py`): `parse_intent(phrase)` разбирает свободную фразу
  в `Intent{count, minutes, query, year_lo/hi, bpm_lo/hi, target_bpm, tol, half_time,
  exclude_genre/artist, source}`. Гибрид: быстрые правила + локальная LLM (Qwen2.5‑1.5B Q4 через
  llama.cpp, юнит `query-llm.service` на `127.0.0.1:8091`; env `QUERY_LLM_URL`/`QUERY_PARSER`).
  LLM структурирует только число/минуты/чистый текст, фильтры берутся из правил; при сбое LLM —
  тихий фолбэк на правила. `playlist_handler._reco` использует `parse_intent` и шлёт в reco‑api
  чистый запрос + фильтры (`year_lo/hi`, `bpm_lo/hi`, `target_bpm`, `tol`, `exclude_genre/artist`).
- `POST /api/browser/playlist/order {query}` прогоняет обработчик и **заменяет** личный плейлист.
- **Занятость/бан сервера → локальная волна.** Когда внешний сервер уходит в bot-check (чурн
  манифеста без `.ogg`, залипший `request.txt`), браузерный канал ставит синтетическую волну
  ≤`local_wave_size` из локального пула (сид — фронт очереди/запомненный сид) через обычный
  `_set_wave`; чурн-гард не даёт серверу её вытеснить, откат — на первой волне с реальным `.ogg`.
  Конфиг: `local_wave`, `local_wave_size`, `local_wave_any_format`, `local_wave_fast_churn`;
  `order_takeover_seconds` задаёт, через сколько висящего `request.txt` серверный заказ
  перезаписывается пользовательским.
- **«Мой плейлист» при занятости = тот же движок, что у вкладки «Библиотека».** Local takeover
  (`routes.order._order_takeover`) вызывает `playlist_handler.handle()` с **теми же kwargs**, что
  `POST /api/browser/playlist/order`, и проецирует результат в ≤`local_wave_size` реально
  разрешаемых стемов (`_handler_wave_titles`). Неблокирующий `_HANDLER_WAVE_LOCK` не даёт
  наложить второй тяжёлый вызов движка (до 180 c); при недоступности движка — tier-2 фолбэк
  `fetcher.select_local_wave_titles` (со свёрткой `э/ё→е` только на сравнении).
- `library_util.audio_files_in(root)` / `make_entry(source, root, name)` — общий перебор/формат
  пункта (использует обработчик).

## Названия (`titles`)

- `normalize_title` — ключ сопоставления, **идентичен на обеих сторонах** (Pi и сервер): lower →
  **консервативно** снять скобочные группы `(...)`, `[...]`, `{...}` (группа выбрасывается целиком,
  только если её содержимое — целиком шум/дата/длительность, иначе текст внутри СОХРАНЯЕТСЯ) →
  обрезать хвост после `•`/`@` → оставить только буквы+цифры+пробелы (эмодзи/символы/`_` → пробел) →
  выбросить токены‑шум (годы `19xx/20xx`, `hd/hq/4k/ft/re/rec/mv`, слова
  `клип/премьера/official/live/…`) → непустой фолбэк. Цель — схлопнуть разные видео одной песни,
  но НЕ обнулять «мусорные» заголовки и не схлопывать разные треки в один ключ.
- `search_query` — чистый поисковый запрос-сид автопродления: те же шаги, но регистр сохранён и
  токены-шум не срезаются.
- `library_match_one` — ОДИН библиотечный файл (exact → substring по `.ogg`), как в фетчере.
- `match_library` — список совпадений (добавляет token‑match; шире, чем фетчер).
- `clean_display` — **только показ**: снимает YouTube‑шум; файлы/теги не трогает. Скобки
  снимаются ДО обрезки хвостов `•`/`@`, плюс режется «висячая» непарная скобка (чтобы не
  оставалось `(LIVE`).

## Обложки

Сервер кладёт рядом с `.ogg` парный `.jpg` (реальный thumb либо свою заглушку). Фетчер забирает
(`_maybe_cover`) в общую `library/`. Отдача: `GET /api/browser/cover/<path>` (по имени аудио →
соседний `<base>.jpg`, path‑safe; 404 если нет); для персонального плейлиста Библиотеки —
`GET /api/browser/trackcover/<source>/<file>`. Признак наличия: `_song_view` отдаёт
`cover: true/false` (клиент строит URL сам). Фронт: `<img id="player-cover">` слева от названия
(`.player-main`/`.player-cover`); без обложки — плейсхолдер `static/cover.jpg`. MediaSession
(локскрин) управляет play/pause/next/prev (seek убран); на http/LAN API недоступен
(secure context only) — молча no‑op; через релей по https — работает.

## HTTP API (сводка)

**8082** `browser/webapp.py` (+ блюпринты `browser/routes/*`):
- `GET /` (UI), `GET /api/browser/radio` (каталог: `url` + `fallback`),
  `GET /api/browser/queue` (`{items, pending, fallback, download}`),
  `GET /api/browser/library` (+ `POST /api/browser/library/delete`),
  `GET /api/browser/stream/<file>` (Range), `GET /api/browser/cover/<file>`,
  `GET /api/browser/playlist`, `GET /api/browser/track/<source>/<file>` (Range,
  `source`=`internal|disk`), `GET /api/browser/trackcover/<source>/<file>` (API плеера
  библиотеки, без состояния), `POST /api/browser/export-zip` (подборка одним ZIP;
  `format`=`mp3` — дефолт: не-mp3 → MP3 через ffmpeg/libmp3lame, mp3 — как есть;
  `original` — исходные файлы; веб-UI всегда `mp3`),
  `POST /api/browser/playlist/remove` (правит только JSON-плейлист владельца),
  `POST /api/browser/playlist/order {query}` (обработчик → новый личный плейлист),
  `POST /api/browser/play|advance|remove|order`.

Плейлисты и stateful‑запросы читают `X-Client-Id` (для `playlist*` без заголовка →
`public`). Статика/`stream`/`cover`/`track` — без него.

## Где что менять

- логика волны/добора — `wave_fetcher.py` (+ хуки/политики `browser/fetcher.py`,
  `browser/fetcher_policies.py`);
- состояние волны — `wave_store.py`; очередь — `browser/state.py`;
- названия/показ — `titles.py`; метаданные (artist/title) — `browser/metadata.py`;
- плейлисты Библиотеки — `browser/playlists.py` + `playlist_handler.py`;
- HTTP-роуты — `browser/routes/*` (общие помощники — `browser/context.py`);
- UI — `browser/webapp.py` + `templates/browser.html` + `static/browser.js` +
  `static/library_player.js`; стили общие `static/app.css`.

## Архив 8081

Канал 8081 (MPD + Bluetooth JBL GO, расписание/погода/праздники, TTS/объявления/джинглы,
автопродление «бесконечное радио», watchdog) вынесен в **отдельный проект** для Raspberry Pi 3 +
AIY Voice Kit (звук через AIY-боннет, без JBL/BT) и в этом репозитории больше не хранится.
Здесь остаётся только браузерный канал 8082.
