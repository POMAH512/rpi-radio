# SPEC — контракты модулей браузерного канала радио (8082)

Единый источник правды по публичным интерфейсам живых модулей `src/radio/*`. Проект сейчас —
**браузерный канал 8082**; старый канал 8081 (MPD/BT/расписание/погода/TTS/объявления) вынесен
в отдельный проект для Raspberry Pi 3 и в этом репозитории не хранится (см.
[ARCHITECTURE.md](ARCHITECTURE.md) §«Архив 8081»).

## Общие правила
- Python 3.11+, только stdlib + зависимости из `pyproject.toml` (`[project].dependencies`);
  `requirements.txt` — синхронизированное зеркало для venv на Pi.
- Никаких хардкодов путей/секретов — всё через `Config`/`BrowserConfig`.
- Модули тестируемы офлайн: сетевые вызовы (paramiko/urllib) мокаются, реальный Pi/сервер не
  нужен.
- Публичные функции/классы — с type hints и кратким docstring.
- Плейлисты/stateful-запросы идентифицируют устройство заголовком `X-Client-Id` (`sid`); пусто →
  `public` (легаси-канал).

---

## server_client.py

SFTP к внешнему серверу (paramiko) по ключу `cfg.music_server.key`. Канал открывается
**с таймаутом** (`transport.open_session(timeout=OP_TIMEOUT)` + `transport.set_keepalive(15)` +
`chan.settimeout(OP_TIMEOUT)`), а не через `ssh.open_sftp()`: у paramiko SFTP-вызовы без таймаута
на «полумёртвом» TCP ждут вечно.

```python
class MusicServer:
    def __init__(self, cfg: Config)
    def connect(self) -> "MusicServer"
    def close(self) -> None
    def __enter__(self) -> "MusicServer"
    def __exit__(self, exc_type, exc, tb) -> None
    def ensure_dir(self) -> None                       # создать канал на сервере
    def put_request(self, text: str) -> None           # request.txt; пустой текст → ValueError
    def put_text(self, name: str, text: str) -> None
    def read_text(self, name: str) -> str | None
    def exists(self, name: str) -> bool
    def list_files(self) -> list[str]
    def download(self, name: str, dest_dir: str) -> str
    def delete(self, name: str) -> None
```

- `download` качает в `.<name>.part` и делает `os.replace` — атомарно (сбой/рестарт не оставит
  битый `.ogg`, который иначе попал бы в `known.txt`).
- Пароль (`password`) — только если ключа нет; в норме — ключ.
- Адрес/логин/ключ — из `music_server.*` (`config.yaml`), в git не попадают.

---

## library_util.py

Общие файловые утилиты библиотеки (`library/` + SSD-архив `browser.archive_dir`); единая точка
правды для имён, path-safe путей, обложек и cache-busting.

```python
AUDIO_EXTS = (".ogg", ".mp3", ".flac", ".m4a", ".aac", ".opus", ".wav")
OGG_EXT = ".ogg"          # основное расширение заказов и сопоставления волны
COVER_EXT = ".jpg"
SSD_INDEX_TTL = 300.0     # TTL-кэш рекурсивного листинга/индекса SSD

def is_audio(name: str) -> bool
def basename_no_ext(path: str) -> str
def audio_files_in(root: str) -> list[str]          # отсортированные имена аудио в каталоге
def library_files(library: str) -> list[str]
def audio_files_recursive(root: str, ttl: float = SSD_INDEX_TTL) -> list[str]
def make_entry(source: str, root: str, name: str) -> dict
def library_ogg_names(library: str) -> list[str]    # базовые имена .ogg без расширения
def resolve_in(root: str, rel, exts=AUDIO_EXTS) -> str | None   # path-traversal-safe
def library_path(library: str, rel) -> str | None
def resolve_across(roots, rel) -> tuple[str, str] | None
def resolve_track(library_root: str, archive_root: str, rel) -> tuple[str, str] | None
def cover_path_for(audio_path: str) -> str
def cover_exists(library: str, audio_name: str) -> bool
def cover_url(file: str, library: str, prefix: str) -> str | None
def remove_cover(audio_path: str) -> None
def asset_ver(static_folder: str, name: str) -> str   # ?v=<sha256[:12]> cache-busting
```

---

## wave_store.py

Чистая логика волны/pending над `dict` (без файлов/локов — хранилище накладывает
`browser/state.py`). «Волна» — это манифест `playlist.txt`: `sig` + `titles` + `cursor`.

```python
def wave_read(data: dict) -> tuple[str, list[str], int, float | None]   # (sig, titles, cursor, stall_since)
def wave_set(data: dict, sig: str, titles: list[str]) -> bool           # True — новая волна (sig сменился)
def wave_advance(data: dict, n: int = 1) -> None
def wave_stall(data: dict, ts: float | None) -> None
def pending_set(data: dict, pending: bool, ttl: float | None = None) -> None
def pending_get(data: dict) -> bool
```

Смена `sig` сбрасывает `cursor`/`stall` — это новая волна.

---

## wave_fetcher.py

Общий алгоритм фетчера волны: чтение манифеста, сопоставление «сервер/Библиотека», ожидание
волны, добор в порядке манифеста, забор файлов (+парная обложка) и выкладку `known.txt`.
Различия каналов/сессий — в хуках подкласса.

```python
class WaveFetcher:
    label = "fetch"
    SKIP_WHEN_NO_SERVER_FILES = False   # True: пункт при пустом сервере пропускаем после окна
    LEFTOVER_ANYTIME = False            # True: «спасать» остатки файлов сервера всегда

    def __init__(self, cfg: Config)
    def tick(self) -> None
    def run_forever(self, heartbeat=None) -> None
    def stop(self) -> None
```

Хуки (переопределяет `_BrowserWaveFetcher`): `_server()`, `_list_target()`,
`_stall_seconds()`, `_poll_interval()`, `_request_name()/_playlist_name()/_known_name()`,
`_push_known()`, `_queue_files()`, `_add_local()`, `_wave()/_set_wave()/_advance()/_set_stall()`,
`_is_pending()/_set_pending()`, `_ensure_remote_dir()`, `_after_download()`, `_after_tick()`,
`_fallback_fill()`, `_drain_when_full()`.

- `_read_manifest` → `(sig, titles)`: манифест машинный (одно название на строку); редкую ветку
  ошибки сервера («НЕ НАЙДЕНО»/🚫) считает пустой волной.
- `_sync_known` выкладывает базовые имена `.ogg` (без расширения) и **не выкладывает** имена,
  нормализующиеся в пустую строку (иначе серверный `is_known` сочтёт «известным» ВСЁ).
- `is_error_manifest(text) -> bool` — распознать ветку ошибки в `playlist.txt`.

---

## titles.py

Работа с названиями. `normalize_title` — ключ сопоставления, идентичный на стороне Pi и в патче
сервера (менять только синхронно).

```python
def normalize_title(title: str) -> str
def search_query(title: str) -> str
def match_library(query: str, names: list[str]) -> list[str]
def library_match_one(query: str, names: list[str]) -> str | None
def clean_display(name: str) -> str
```

- `normalize_title`: lower → **консервативно** снять скобочные группы `(...)`/`[...]`/`{...}`
  (группа выбрасывается целиком, только если содержимое — целиком шум/дата/длительность, иначе
  текст внутри сохраняется) → обрезать хвост после `•`/`@` → оставить только буквы+цифры+пробелы →
  выбросить токены-шум (годы `19xx/20xx`, `hd/hq/4k/ft/re/rec/mv`, слова `клип/премьера/official/live/…`)
  → непустой фолбэк.
- `search_query` — чистый поисковый запрос-сид: буквы/цифры/пробелы, регистр сохранён, шум не срезается.
- `library_match_one` — один файл: exact → substring (для длинных запросов) → обратное вхождение.
- `match_library` — список совпадений (token-match; шире).
- `clean_display` — **только показ**: снимает YouTube-шум; файлы/теги не трогает.

---

## stations.py

Каталог РФ-станций по жанрам (используется как заглушка/«Радио»).

```python
class Station: ...
STATIONS: list[Station]
GENRE_NAMES: ...
def by_id(station_id: str) -> Station | None
def by_url(url: str) -> Station | None
def neighbour(station_id: str, step: int) -> Station | None
def genres_payload() -> list[dict]
```

---

## playlist_handler.py

Локальный обработчик запросов на плейлист Библиотеки. Выбор реализации —
`browser.playlist_handler` (`"stub"` или `"reco"`); неизвестное имя → `"stub"`.

```python
STUB, RECO = ...
RECO_API_URL: str            # движок подбора reco-api на 127.0.0.1:8090
RECO_API_TOKEN: str | None
RECO_TIMEOUT: float          # сколько ждать ответ движка (первый запрос греет CLAP)

def get_handler(name: str | None)
def handle(
    query: str, *,
    library: str,
    archive: str,
    count: int = 5,
    sid: str = "public",
    handler: str = STUB,
    rng=None,
    max_count: int | None = None,
) -> dict   # {"accepted": bool, "message": str, "tracks": list[dict]}
```

- `"stub"`: «Запрос принят» + `count` случайных треков РПи (детерминированно по `sid`+`query`;
  `rng` — для тестов).
- `"reco"`: разбирает запрос через `query_parser.parse_intent`, затем POST `{query, top, minutes}`
  + фильтры (`year_lo/hi`, `bpm_lo/hi`, `target_bpm`, `tol`, `exclude_genre/artist`) на reco-api;
  `max_count` ограничивает сверху число треков из текста запроса.
  Движок недоступен → `accepted=False`, `message="Движок подбора недоступен"`, `tracks=[]`.
  Движок ответил пусто → `accepted=True`, `message="По запросу ничего не найдено"`, `tracks=[]`.
  В обоих случаях webapp не подменяет текущий плейлист (см. `POST /api/browser/playlist/order`).
- Пункты имеют `id`, `source` (`internal`/`disk`), `file`, `artist`, `title`, `cover`, `duration`.

---

## query_parser.py

LLM‑фронтенд запроса: превращает свободную фразу в структурированный `Intent`. Гибрид «быстрые
правила + локальная LLM», при сбое LLM — тихий фолбэк на правила (правила самодостаточны).

```python
RULES, LLM = ...
QUERY_LLM_URL: str          # llama.cpp llama-server, дефолт 127.0.0.1:8091
QUERY_PARSER: str           # "llm" (дефолт) | "rules" (env)

@dataclass
class Intent:
    count: int | None
    minutes: int | None
    query: str
    year_lo: int | None
    year_hi: int | None
    bpm_lo: int | None
    bpm_hi: int | None
    target_bpm: int | None
    tol: int | None
    half_time: bool
    exclude_genre: str | None
    exclude_artist: str | None
    source: str              # "rules" | "llm"
    raw: str
    def to_dict(self) -> dict

def parse_intent(
    query: str, *,
    default_count: int = 20,
    max_count: int = 100,
    enabled: bool | None = None,
    endpoint: str | None = None,
    timeout: float | None = None,
) -> Intent
```

- LLM отдаёт строго `{count, minutes, query}` (JSON schema; `llama-server` `/completion` с
  `json_schema`). Фильтры (год/BPM/жанр/исключения) — **только из правил** (LLM их не выдумывает).
- Гарды мерджа: `count` от LLM принимается лишь при счётном слове в исходнике и `>1`; `minutes` —
  лишь при явном признаке длительности; `query` от LLM — лишь если не сменился алфавит и не
  потеряны смысловые слова, иначе берётся чистый запрос правил.
- Запуск рантайма: юнит `query-llm.service` (`deploy/llm/install-llm.sh`), смоук `smoke-llm.sh`.

---

## browser/config.py

Секция `browser` YAML + конфиг сервера на сессию. Наследует `music_server` из общего `Config`,
подменяя `remote_dir` (и имена файлов) каналом браузера.

```python
@dataclass
class BrowserConfig: ...     # host, port, admin_token, remote_dir/request_name/playlist_name/
                             # known_name/push_known, list_target, cooldown_seconds, pending_seconds,
                             # server_refill_at, wave_stall_seconds, local_wave*,
                             # order_takeover_seconds, fallback_to_library, fallback_enabled/station,
                             # poll_interval, multiuser, channels_root, session_ttl_seconds,
                             # playlist_path, archive_dir, playlist_handler, default_playlist_size,
                             # max_playlist_size, export_temp_dir, export_format,
                             # export_mp3_quality, ffmpeg_path, ...

def load(path=None) -> tuple[Config, BrowserConfig, server_cfg]
def server_holder(server_cfg)                 # обёртка для MusicServer (cfg.music_server)
def session_server_cfg(server_cfg, bcfg, sid) # multiuser/<sid> → remote_dir=<channels_root>/<sid>
```

В однопользовательском режиме (или `sid == "public"`) отдаётся базовый `server_cfg` без
изменений.

---

## browser/state.py

Очередь/волна/сид/health на сессию. `public` → `data/browser_state.json`; остальные →
`data/browser_sessions/<sid>.json`. Запись атомарная (`.tmp` + `os.replace`) под локом.

```python
def safe_sid(sid) -> str                     # [A-Za-z0-9_-]{1,64}; пусто → "public"
def touch(cfg, sid="public") -> None         # создать файл / обновить mtime (активность)
def list_sessions(cfg) -> list[str]
def is_empty(cfg, sid="public") -> bool
def gc(cfg, ttl_seconds, empty_ttl=3600.0) -> int

def get_queue(cfg, sid="public") -> list[str]
def add_local(cfg, name, sid="public") -> bool
def move_to_front(cfg, name, sid="public") -> bool
def remove_items(cfg, names, sid="public") -> int
def set_queue(cfg, names, sid="public") -> None

def get_seed(cfg, sid="public") -> str
def set_seed(cfg, seed, sid="public") -> None

def set_pending_order(cfg, text, sid="public") -> None
def get_pending_order(cfg, sid="public") -> str
def clear_pending_order(cfg, sid="public") -> None

def set_download_health(cfg, sid="public", *, last_server_ok_ts=None, last_fallback_ts=None) -> None
def get_download_health(cfg, sid="public") -> tuple[float | None, float | None]

def wave(cfg, sid="public")
def set_wave(cfg, sig, titles, sid="public") -> bool
def advance(cfg, n=1, sid="public") -> None
def set_stall(cfg, ts, sid="public") -> None
def remaining(cfg, sid="public") -> list[str]
def set_pending(cfg, pending, ttl=None, sid="public") -> None
def is_pending(cfg, sid="public") -> bool
```

`download_health.json` — **глобальное** (свойство сервера, не сессии); `sid` в сигнатуре — для
совместимости. Есть self-heal из старых per-session записей.

---

## browser/playlists.py

Персональные JSON-плейлисты Библиотеки. `public` → легаси `data/library_playlist.json`;
остальные → `data/library_playlists/<sid>.json`. Структура
`{version, name, updated_at, tracks:[…]}`; чтение/запись атомарно. `GET` файлов не создаёт;
физические файлы общие и плейлист-операциями не удаляются.

```python
def path(data_dir, legacy_path, sid) -> str
def load(data_dir, legacy_path, sid="public") -> tuple[int, list[dict]]
def remove(data_dir, legacy_path, sid, ids) -> list[dict]
def replace_tracks(data_dir, legacy_path, sid, tracks) -> list[dict]
```

---

## browser/metadata.py

Вывод `artist`/`title` двумя путями: имя файла с `" - "` → теги/БД; `ffprobe` с мягкой
деградацией (ошибки/таймаут/битый JSON → `("", "")`). Кэш по `(path, mtime, size)`.

```python
def read_tags(path: str) -> tuple[str, str]
def clean_title(text: str) -> str
def resolve(
    name_or_path: str, *,
    tag_artist: str = "",
    tag_title: str = "",
    db_artist: str = "",
    db_title: str = "",
) -> tuple[str, str]
def resolve_file(path: str) -> tuple[str, str]
```

---

## browser/fetcher.py

Наполнение браузерной очереди из своего канала сервера. `BrowserFetcher` — менеджер:
держит по одному `_BrowserWaveFetcher` (подкласс `WaveFetcher`) на сессию; очередь/курсор — в
`browser.state`, канал — `<channels_root>/<sid>` (или `browser.remote_dir`). Файлы качаются в
**общую** `library/`. Политики фетчера вынесены в `browser/fetcher_policies.py` и смешиваются в
`_BrowserWaveFetcher` (`LocalWavePolicy, AutoplayPolicy, WaveFetcher`); состояние остаётся в
экземпляре. Оттуда же реэкспортируются `merged_audio_names`/`select_local_wave_titles`
(контракт тестов/роутов).

```python
class BrowserFetcher:
    def __init__(self, cfg, bcfg, server_cfg, server_factory=None)
    def tick(self) -> None          # обойти активные сессии (или public в однопользователе)
    def run_forever(self) -> None
    def stop(self) -> None
```

`browser/fetcher_policies.py`:

```python
def merged_audio_names(library: str, archive: str) -> list[str]
def select_local_wave_titles(pool, query, queue, size, any_format, seed_stem="") -> list[str]
class AutoplayPolicy:      # _maybe_request / _request_stale (самопродление)
class LocalWavePolicy:     # _fallback_fill / _ensure_local_wave / _fill_from_library (диск-волна)
```

- **Самопродление**: когда на сервере не осталось незабранных `.ogg` и пройден текущий манифест
  (`remaining <= server_refill_at`), шлёт `request.txt` с сидом. Сид — первый трек очереди, а
  если очередь пуста — последний запомненный трек (`state.set_seed`). Приход волны снимает
  внутренние гейты (`_pending_until`, `_last_request_at`).
- **Fallback в Библиотеку** (`fallback_to_library`): если сервер не отдал волну (bot-check),
  после окна `wave_stall_seconds` очередь добирается случайными локальными треками.
- В мультиюзере `public` пропускается; пустые сессии — тоже (SFTP зря не открывается); GC раз в
  час.

---

## browser/webapp.py

Flask-приложение 8082 (`create_app(cfg, bcfg, server_cfg, server_factory=None) -> Flask`).
Собирает приложение, ставит глобальный токен-гейт мутирующих роутов (`X-Admin-Token`,
`@app.before_request`) и регистрирует блюпринты; URL-правила и поведение не меняются.
Плейлисты и stateful-запросы читают `X-Client-Id` (пусто → `public`).

### browser/context.py

Разделяемое состояние/помощники приложения: класс `WebContext` (`song_view`, `resolve_track`,
`root_for`, `library_files`/`library_path`, `playlist_item`/`load_playlist`, `server`, `sid`/
`sid_ro`, `fallback_view`, `asset_ver`, `origin_ok`, `json_body`) + модульные `_radio_payload`,
`_handler_wave_titles`, `_HANDLER_WAVE_LOCK`, `_RADIO_DIR`. Экземпляр создаётся в `create_app`
и передаётся в фабрики блюпринтов. `_handler_wave_titles`/`_HANDLER_WAVE_LOCK` реэкспортируются
из `webapp` (контракт тестов).

### browser/routes/*

Роуты — фабрики блюпринтов (`create_*_bp(ctx)`):
- `routes/files.py` — `GET /`, `/api/browser/radio`, `/stream|cover|track|trackcover`;
- `routes/library.py` — `/api/browser/library`, `/library/delete`, `/export-zip`;
- `routes/queue.py` — `/api/browser/queue`, `/play|advance|remove`;
- `routes/order.py` — `/api/browser/order`, `/playlist`, `/playlist/remove`, `/playlist/order`.

Маршруты:
- `GET /`, `GET /api/browser/radio`, `GET /api/browser/queue`, `GET /api/browser/library`;
- `GET /api/browser/stream/<path:rel>` (Range), `GET /api/browser/cover/<path:rel>`;
- `GET /api/browser/track/<source>/<path:rel>` (Range; `source`=internal|disk),
  `GET /api/browser/trackcover/<source>/<path:rel>` (без состояния);
- `GET /api/browser/playlist`; `POST /api/browser/playlist/remove`,
  `POST /api/browser/playlist/order {query, count?}` — пустой ответ/сбой движка не стирает
  текущий плейлист;
- `POST /api/browser/export-zip` — подборка одним ZIP. Принимает только JSON и только
  same-origin (`403` — чужой Origin). Поле `format`: `mp3` (дефолт; веб-UI его не шлёт) —
  не-mp3 треки перекодируются в MP3 (ffmpeg/libmp3lame, `-id3v2_version 3`, V0, парная `.jpg`
  как `attached_pic`), mp3 копируются как есть; `original` — исходные файлы. Нет ffmpeg/сбой
  транскода → трек пропускается (счётчик в `X-Skipped-Tracks`), запрос не срывается. `507` —
  мало места (pre-flight), `400` — нет валидных файлов, `500` — прочая ошибка сборки. В ZIP
  кладётся UTF-8 `.m3u8`. Файлово-ffmpeg-механика — в `browser/export.py`;
- `POST /api/browser/play|advance|remove|order`, `POST /api/browser/library/delete`.

`_song_view(name)` отдаёт `cover: true/false` (клиент строит URL сам); `_asset_ver` — cache-busting
`?v=<sha256[:12]>`.
