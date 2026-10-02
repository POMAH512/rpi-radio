# Тесты (`radio`)

## Запуск (Windows)

```powershell
cd D:\AI\rpi_audio\radio
.\.venv\Scripts\python.exe -m pytest tests -q      # ожидаемо: 321 passed
```

Dev‑окружение: `radio\.venv` (Python 3.12), зависимости — `requirements.txt` (+ `requirements-dev.txt`).
`pytest.ini` в корне. Модули — чистый Python; сеть/MPD/SFTP мокаются, реальный Pi не нужен.

## Фикстуры (`tests/conftest.py`)

- `cfg` — `Config` с временными путями (`tmp_path`): `library/`, `playlists/`, `sounds/`,
  `tts_cache/`, `data/`, `schedule_file`, `holiday_file`, `birthday_file` создаются сразу.

## Файлы и что покрывают

| Файл | Покрытие |
|---|---|
| `test_titles.py` | нормализация, `clean_display`, `match_library`, `library_match_one` |
| `test_library_util.py` | path‑safe пути, обложки, `asset_ver`, имена |
| `test_wave_store.py` | чистая логика волны/pending над dict |
| `test_music_fetcher.py` | фетчер 8081: добор, подстановка, cap, known, волна |
| `test_browser_app.py` | 8082: `state` (сессии/gc/is_empty), `fetcher` (в т.ч. мультиюзер), `webapp` API |
| `test_webapp.py` | 8081 Flask API (FakeMPD) |
| `test_server_client.py` | SFTP‑клиент (fake transport: таймауты, `.part`+replace) |
| `test_service.py` | watchdog: `stale_loops`, heartbeat |
| `test_autoplay.py` | триггеры заказа, сид, фолбэк, авто‑возобновление |
| `test_mpd.py` | MPD‑клиент |
| `test_weather.py` | провайдеры, шкала одежды, ветер/влажность |
| `test_holidays.py` | праздники/дни рождения, Пасха |
| `test_schedule.py` | расписание, cooldown |
| `test_announcements.py` | объявления поверх музыки, `announce_kind` |
| `test_jingles.py` | подбор джинглов |
| `test_stations.py` | каталог станций |
| `test_tts.py` | gTTS (кэш/backoff) |

## Приёмы мокинга

- **MPD**: `FakeMPD` (в `test_webapp.py`, `test_music_fetcher.py`) — очередь/статус/`lsinfo`.
- **Сервер/SSH**: `FakeServer` (браузерный канал; есть `ensure_dir/list_files/exists/put_request`)
  и `fake_ssh`/`FakeSSH` (SFTP 8081). `create_app(..., server_factory=..., mpd_factory=...)`
  и `BrowserFetcher(..., server_factory=...)` позволяют подсунуть фейки.
- **Время**: `monkeypatch.setattr("radio.wave_fetcher.time.time", lambda: t[0])` — для окна волны
  (`wave_stall_seconds`) и «пустой волны». ВАЖНО: `time` живёт в `wave_fetcher`, не в подклассах.
- **Сессии 8082**: хелперы `_bcfg()`, `_scfg(cfg)`, `_session_dir(cfg, sid)`; непустую сессию
  заводить через `state.set_wave(cfg, "seed", ["Seed"], sid=...)`, а не `state.touch` (touch даёт
  пустой `{}`, который фетчер пропускает).

## Чего НЕТ

- JS не покрыт юнит‑тестами — только `node --check` на `app.js`/`browser.js`. UI‑правки проверяем
  вручную в браузере/на телефоне.
- Нет интеграционного теста против реального сервера/Pi (по возможности — read‑only проверки на Pi).
