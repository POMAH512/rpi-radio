# Radio на Raspberry Pi 5

Домашнее интернет-радио: **MPD** на Raspberry Pi 5, звук на Bluetooth-колонку
**JBL GO**, заказ музыки с внешнего сервера, расписание / погода / праздники
на русском. Управление — через собственное мобильное веб-приложение (LAN). Кнопок/GPIO нет.

![Мобильный интерфейс: таб «Радио»](docs/images/ui-radio.png)

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)

Работает на Raspberry Pi (user `pi`). Подробности по устройству и граблям — в
[`<notes-file>`](<notes-file>), спецификация модулей — в [`docs/architecture/SPEC.md`](docs/architecture/SPEC.md).

## Что открыто в сети (LAN)

| URL | Что |
|---|---|
| `http://192.168.1.50:8081` | **Домашнее Радио** — мобильное веб-приложение (табы: Радио / Мой плейлист / Библиотека, плеер сверху) |
| `http://192.168.1.50:8082` | **Радио в браузере** — тот же вид, но **звук играет в браузере**; своя очередь/волна/канал (независимо от 8081). Вкладка «Библиотека» — **персональный плейлист**: у каждого устройства свой список, запрос собирает его локальный обработчик (сейчас заглушка: 5 случайных треков с Pi) |
| `192.168.1.50:6600` | MPD (только `127.0.0.1`, наружу не публикуется) |

> Порт `8080` свободен (myMPD удалён за ненадобностью — управление полностью своё).
> На `:8082` погода/праздники и сэмплы по расписанию — **только на Pi (`:8081`)**.

## Как пользоваться

Приложение (`:8081`) устроено как обычное мобильное: снизу три таба, сверху плашка
«сейчас играет» с кнопками play/pause/next/prev и ползунком громкости. В плашке
показывается обложка трека (парный `.jpg` от сервера), при отсутствии — заглушка.

1. **Радио** — станции сгруппированы по жанрам (Поп, Ретро, Рок, Шансон, Танцевальное,
   Рэп, Спокойное, Детям). Тап по станции — играет.
2. **Мой плейлист** — форма «Исполнитель, песня…» отправляет запрос на внешний сервер; ниже —
   **очередь**: то, что ещё предстоит проиграть, в порядке проигрывания. Проигранное уходит
   из списка само, файлы остаются в Библиотеке.
   Тап по треку — играть сейчас (трек встаёт в начало очереди, остальные сохраняют порядок);
   свайп вправо — «Убрать» из очереди (файл остаётся в «Библиотеке»); последние 2 трека
   убрать нельзя — это буфер для подкачки.
3. **Библиотека** — локальный архив (файлы живут постоянно, cap 500). Долгий тап — режим
   выбора нескольких треков; свайп вправо — удалить один трек (файл стирается с Pi).

Расписание: файл `schedule.txt` — пары строк «HH:MM + действие» (путь к mp3 либо
метка `weather`/`holyday`). Погода/праздники озвучиваются голосом (gTTS) поверх музыки.

## Сервисы (user-systemd, linger включён)

```
radio-bluetooth.service   # держит JBL подключённой и дефолтным sink
radio-mpd.service         # сам MPD (вывод type "pulse" → pipewire-pulse → JBL)
radio.service             # оркестратор: fetcher + autoplay + scheduler + webapp (8081)
radio-browser.service     # браузерный канал 8082 (свой стек, отдельный процесс)
```

Управление (по SSH, нужен runtime-окружение):

```bash
export XDG_RUNTIME_DIR=/run/user/1000
export DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus
systemctl --user status radio.service
journalctl --user -u radio.service -f
```

## Samba-шара «Music» и ночное копирование

На внешнем SSD (`/media/pi/1TB`) подняты SMB-шары `video`, `backups` и `music`.
`music` — read-write guest (как `video`). Раз в сутки **в 03:00** в него копируются
новые файлы библиотеки радио (только новые, без удаления):

```
radio-music-copy.timer   # system systemd-таймер, ежедневно 03:00, Persistent=true
/usr/local/bin/radio-music-copy.sh   # rsync -rt --ignore-existing (без --delete)
```

Установка/обновление на Pi: `sudo bash /home/pi/radio/deploy/bin/install-music-share.sh`.
Копия только добавляет новые файлы — правки/удаления в самой шаре не затрагиваются.

## Конфигурация

Рабочий конфиг — `/home/pi/radio/config.yaml` (секреты: OWM-ключ, доступ к серверу музыки).
Образец — [`config.example.yaml`](config.example.yaml). Секреты **не коммитить**.

## Разработка и тесты (Windows)

```powershell
cd D:\AI\rpi_audio\radio
.venv\Scripts\python.exe -m pytest tests -q      # ожидаемо: 334 passed
```

Модули — чистый Python, тестируются локально (сеть и MPD мокаются).
Деплой кода на Pi: залить `src/` через `..\tools\rpi_put_dir.py`, затем
`systemctl --user restart radio.service`.

## Состав

```
src/radio/   config, mpd, server_client, library_util, wave_store, wave_fetcher,
             music_fetcher, autoplay, queue_ops, wavestate, titles, weather,
             holidays, schedule, tts, announcements, jingles, stations, webapp, service,
             playlist_handler   # локальный обработчик запросов на плейлист Библиотеки
             browser/    # отдельный канал 8082 (config, state, playlists, fetcher, webapp, app)
             templates/index.html, static/app.css, static/app.js   # UI 8081
             templates/browser.html, static/browser.js             # UI 8082
deploy/      mpd.conf, schedule.txt, bin/*.sh, systemd/*, samba/*
docs/        INDEX, images/
             architecture/  ARCHITECTURE, SPEC
             operations/    OPERATIONS, SERVER_CONTRACT, TESTING
             history/       CHANGELOG, ROADMAP, LEGACY_NOTES
tests/       pytest (unit)
```

## Документация

- [`<notes-file>`](<notes-file>) — хэндбук агента (правила, доступ, инварианты).
- [`docs/INDEX.md`](docs/INDEX.md) — карта всех доков.
- [`docs/architecture/ARCHITECTURE.md`](docs/architecture/ARCHITECTURE.md) · [`docs/operations/OPERATIONS.md`](docs/operations/OPERATIONS.md) ·
  [`docs/operations/SERVER_CONTRACT.md`](docs/operations/SERVER_CONTRACT.md) · [`docs/operations/TESTING.md`](docs/operations/TESTING.md) ·
  [`docs/history/CHANGELOG.md`](docs/history/CHANGELOG.md) · [`docs/history/ROADMAP.md`](docs/history/ROADMAP.md).

## Что НЕ трогать

На этом же Pi работают чужие docker-контейнеры: `flat_finder_bot`, `flat_finder_parser`,
`flat_finder_torrent`, `hiddify`. **Никаких `docker`-команд**, rebuild, compose.

## Лицензия

MIT — см. [LICENSE](LICENSE). Это личный домашний проект.
