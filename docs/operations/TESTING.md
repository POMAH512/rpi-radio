# Тесты (`radio`)

## Запуск (Windows)

```powershell
cd D:\python\Ai\rpi-radio
.\.venv\Scripts\python.exe -m pytest tests -q      # ожидаемо: весь набор зелёный
```

Число тестов в доках не фиксируем - единственный актуальный источник это вывод `pytest`.
Dev-окружение: `radio\.venv` (Python 3.12), зависимости - `requirements.txt` (+ `requirements-dev.txt`).
`pyproject.toml` в корне (`[tool.pytest.ini_options]`: `pythonpath=src`, `testpaths=tests`,
`addopts=-q`). Модули - чистый Python;
сеть/SFTP подменяются заглушками, реальный Pi/сервер не нужен. Тесты покрывают **браузерный канал 8082**;
кода старого канала 8081 в репозитории больше нет (вынесен в отдельный проект RPi3).

## Фикстуры (`tests/conftest.py`)

- `cfg` - `Config` с временными путями (`tmp_path`): `library/`, `data/` создаются сразу.
  Браузерные тесты используют `library/`, `data/`.

## Файлы и что покрывают

| Файл | Покрытие |
|---|---|
| `test_browser_app.py` | 8082: `state` (сессии/gc/is_empty/health), `fetcher` (добор, подстановка, окно волны, самопродление, fallback, мультиюзер), `webapp` API, плейлисты, экспорт ZIP |
| `test_server_client.py` | SFTP-клиент (fake transport: таймауты, key-auth, `.part`+replace, ошибки) |
| `test_wave_store.py` | чистая логика волны/pending над dict |
| `test_titles.py` | нормализация, `clean_display`, `match_library`, `library_match_one` |
| `test_library_util.py` | path-safe пути, обложки, `asset_ver`, имена |
| `test_metadata.py` | artist/title из имени файла и тегов, `clean_title` |
| `test_playlist_handler.py` | обработчик запросов (`stub`/`reco`), разбор размера, ошибки движка |
| `test_query_parser.py` | LLM-фронтенд запроса: правила + LLM-путь (мок HTTP), гарды мерджа, фолбэк |
| `test_stations.py` | каталог станций |
| `test_packaging.py` | wheel/package-data: `static/browser.js`, `static/app.css`, `templates/browser.html` через `importlib.resources` |

## Приёмы мокинга

- **Сервер/SSH**: `FakeServer` (браузерный канал; есть
  `ensure_dir/list_files/exists/put_request/read_text/put_text/download/delete`) и
  `fake_ssh`/`FakeSSH` (fake transport для `test_server_client.py`). `create_app(..., server_factory=...)`
  и `BrowserFetcher(..., server_factory=...)` позволяют подсунуть фейки.
- **Время**: `monkeypatch.setattr("radio.wave_fetcher.time.time", lambda: t[0])` - для окна волны
  (`wave_stall_seconds`) и «пустой волны». ВАЖНО: `time` живёт в `wave_fetcher`, не в подклассах.
- **Сессии 8082**: хелперы `_bcfg()`, `_scfg(cfg)`, `_session_dir(cfg, sid)`; непустую сессию
  заводить через `state.set_wave(cfg, "seed", ["Seed"], sid=...)`, а не `state.touch` (touch даёт
  пустой `{}`, который фетчер пропускает).

## Чего НЕТ

- JS не покрыт юнит-тестами - только `node --check` на `static/browser.js` и
  `static/library_player.js`. UI-правки проверяем вручную в браузере/на телефоне.
- Нет интеграционного теста против реального сервера/Pi (по возможности - read-only проверки на Pi).
