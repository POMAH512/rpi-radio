# Radio на Raspberry Pi 5

Самохостящееся домашнее интернет-радио: **звук играет прямо в браузере** телефона или
ПК, а Raspberry Pi 5 отдаёт веб-приложение и держит библиотеку/очередь. Никаких колонок,
Bluetooth и MPD — плеером служит браузер клиента. Плюс персональная подборка из своей
коллекции и обмен заказами музыки с внешним сервером.

Подборку по запросу строит отдельный движок
[music-reco](https://github.com/POMAH512/music-reco): CLAP-эмбеддинги, инкрементальный
индекс, замеренное качество. Здесь — приложение, очередь и раздача.

![Мобильный интерфейс: таб «Радио»](docs/images/ui-radio.png)

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)

Работает на Raspberry Pi (user `pi`). Подробности по устройству и граблям — в
[`docs/`](docs/), карта доков — в [`docs/INDEX.md`](docs/INDEX.md).

## Как это устроено

Raspberry Pi 5 запускает один сервис `radio-browser.service` (`python -m radio.browser.app`)
на порту **8082**. Он отдаёт веб-приложение и JSON API, ведёт серверную очередь, а также
через SFTP обменивается файлами с внешним сервером музыки (`request.txt` / `playlist.txt` /
`known.txt`, треки `.ogg` + обложки `.jpg`). Файлы библиотеки — на Pi (`library/`) и на
внешнем SSD (`/media/pi/1TB/Music`). Аудио стримится в браузер с поддержкой Range.

## Возможности

- **Каталог радиостанций** по жанрам — звук играет в браузере (`<audio>`).
- **«Мой плейлист»** — живая очередь из 3 локальных треков + хвост «волны» с сервера;
  проигранное уходит само, тап — играть сейчас, свайп вправо — «Убрать».
- **Библиотека** — архив треков (внутренние файлы Pi + диск SSD), с обложками; удаление
  физических файлов, сохранение подборки одним ZIP.
- **Персональный плеер Библиотеки** — свой JSON-плейлист у каждого устройства, с режимами
  **перемешать** и **повтор**; файлы общие, списки — личные.
- **Волновое автопродление** — фетчер сам добирает треки по манифесту сервера, дедуп через
  `known.txt`, локальная подстановка уже имеющегося.
- **Мультипользовательский режим** — у каждого устройства (заголовок `X-Client-Id`) своя
  очередь/волна и свой обменный канал; неактивные сессии чистятся (GC).
- **Обложки треков** в плашке «сейчас играет» и на экране блокировки (MediaSession).
- **Локальный обработчик запросов** — подборка под запрос из доступной коллекции
  (`stub` / движок `reco`).
- **Внешний доступ** (опционально) — HTTPS + Basic-auth через релей, наружу выставлен
  только 8082.

## Стек и требования

- Raspberry Pi 5, Raspberry Pi OS (bookworm), Python **3.11+**.
- Python: Flask, PyYAML, paramiko (SFTP); теги читаются через `ffprobe`.
- Внешний сервер музыки — чужой, взаимодействуем только файлами в согласованной папке
  (см. [`docs/operations/SERVER_CONTRACT.md`](docs/operations/SERVER_CONTRACT.md)).

## Быстрый старт

Запуск на Pi (user `pi`):

```bash
cd /home/pi/radio
.venv/bin/python -m radio.browser.app     # слушает 0.0.0.0:8082
```

Открыть в браузере: `http://<IP-Пи>:8082`.

Дев-окружение и тесты (Windows):

```powershell
cd D:\python\Ai\rpi-radio
.venv\Scripts\python.exe -m pytest tests -q      # весь набор зелёный (детали — docs/operations/TESTING.md)
```

Деплой кода: залить `src/` через `..\tools\rpi_put_dir.py`, затем
`systemctl --user restart radio-browser.service` (снапшот/откат — см.
[`docs/operations/OPERATIONS.md`](docs/operations/OPERATIONS.md)).

## Конфигурация

Рабочий конфиг — `/home/pi/radio/config.yaml` (секреты: доступ к серверу музыки).
Образец — [`config.example.yaml`](config.example.yaml); отдельная секция `browser`
описывает канал 8082 (порт, обменная папка, мультиюзер, обработчик плейлиста).
Секреты **не коммитить**.

## Состав

```
src/radio/   config, server_client, library_util, wave_store, wave_fetcher,
             titles, stations, playlist_handler          # живой код канала 8082
             browser/   config, state, playlists, metadata, fetcher, webapp, app
             static/, templates/                         # UI (browser.html, browser.js,
                                                          #   library_player.js, app.css)
deploy/      bin/*.sh, systemd/*, samba/*
docs/        INDEX, architecture/, operations/, history/, images/
tests/       pytest (unit)
```

## Документация

- [`docs/INDEX.md`](docs/INDEX.md) — карта всех доков.
- [`docs/architecture/ARCHITECTURE.md`](docs/architecture/ARCHITECTURE.md) ·
  [`docs/operations/OPERATIONS.md`](docs/operations/OPERATIONS.md) ·
  [`docs/operations/SERVER_CONTRACT.md`](docs/operations/SERVER_CONTRACT.md) ·
  [`docs/operations/TESTING.md`](docs/operations/TESTING.md) ·
  [`docs/history/CHANGELOG.md`](docs/history/CHANGELOG.md) ·
  [`docs/history/ROADMAP.md`](docs/history/ROADMAP.md).

## Что не трогать

На этом же хосте работают другие сервисы в Docker, не относящиеся к проекту.
**Никаких `docker`-команд**, rebuild и compose: изменения проекта — только
`systemd --user` и файлы в каталоге приложения.

## Лицензия

MIT — см. [LICENSE](LICENSE). Это личный домашний проект.
