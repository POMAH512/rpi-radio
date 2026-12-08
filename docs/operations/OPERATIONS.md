# Эксплуатация и деплой (`radio`)

Runbook для Pi и внешнего сервера. Браузерный канал 8082: RPi5 отдаёт веб-приложение, звук
играет в браузере клиента. Секреты — только в `config.yaml`/env, в git не попадают.

## Доступ к Pi

- Хост `raspberrypi` (LAN), реальный IP/логин — в локальных настройках (по умолчанию хелперы
  идут на `192.168.1.180`, `pi`; переопределяются env `RPI_IP`, `RPI_USER`, `RPI_PASS`).
- ОС: Raspberry Pi OS/Debian bookworm, aarch64, Python 3.11.2, `sudo -n` (под `pi` — уже НЕТ,
  см. «Админ»).
- Управление — **только по SSH** с Windows. Прямой `ssh "..."` ломает кавычки/`$()`/`%`
  в PowerShell, поэтому используем хелперы из `../tools/` (paramiko, base64‑обёртка):

```powershell
# из папки radio/
.\.venv\Scripts\python.exe ..\tools\rpi_run.py <script.sh> [timeout_sec]   # выполнить файл на Pi
.\.venv\Scripts\python.exe ..\tools\rpi_put.py <local> <remote>            # залить файл (SFTP)
.\.venv\Scripts\python.exe ..\tools\rpi_put_dir.py <localdir> <remotedir>  # залить каталог
```
`rpi_put.py` НЕ ретраит; `rpi_run.py` пробует коннект 4 раза. При торрент‑нагрузке на Pi SSH
может отвалиться — дождись/повтори (см. «Грабли»).

## Раскладка на Pi

```
/home/pi/radio/
  src/radio/       код (заливается из repo src/)
  library/         аудио .ogg + .jpg (общая библиотека)
  data/            browser_state.json, browser_sessions/<sid>.json,
                   library_playlists/<sid>.json, download_health.json
  deploy/          bin/*.sh, systemd/, samba/ (копии из repo deploy/)
  bin/             snapshot-src.sh, restore-src.sh
  backups/         снапшоты src-<ts>.tar.gz (последние 5)
  config.yaml      секреты (НЕ в git)
  .venv/           Python 3.11 venv
```

## Сервисы

User‑systemd под `pi` (linger включён):
- `radio-browser.service` — Flask + фетчер браузерного канала (`python -m radio.browser.app`, порт 8082);
- `radio-tunnel.service` — `autossh`-обратный SSH-туннель (внешний доступ, HTTPS + Basic-auth);
- `radio-relay-watchdog.service` + `.timer` — сторож внешнего доступа (раз в минуту).

System‑таймер: `radio-music-copy.timer` (копия библиотеки на SSD в 03:00).

### Сторож внешнего доступа (`radio-relay-watchdog`)

Раз в минуту `bin/relay-watchdog.sh` смотрит три вещи и чинит их сам:

| Проверка | Условие срабатывания | Действие |
|---|---|---|
| `curl http://127.0.0.1:8082/` | 2 замера подряд не 200 | `restart radio-browser` |
| сокет туннеля (`ss -tin dst <релей>`) | нет ESTAB-сокета **или** `Send-Q > 1 МиБ` 2 раза подряд | `restart radio-tunnel` |
| плановая замена | раз в 6 часов | `restart radio-tunnel` |

Каскад ограничен: не чаще одного перезапуска в 10 минут (счётчик в
`/run/user/1000/relay-watchdog/`). Каждый прогон пишет строку
`watchdog: app=ok tunnel=ok(send-q=0) relay=...` в журнал юнита.

Зачем: 12.11.2026 внешний доступ «немел» с 12:55 до 16:50 — SSH формально жив,
`autossh` не перезапускался, а запросы клиента до приложения не доходили
(в журнале 8082 ни одной строки). Сторож ловит именно это состояние.

Опционально — сквозная проверка через релей (без неё проверяется только сокет):
создать `~/.config/radio/relay.env` (chmod 600)

```
RELAY_URL=https://<релей>/
RELAY_AUTH=<логин>:<пароль Basic-auth>
```

Без `RELAY_URL` в логе будет `relay=не настроен`, с `RELAY_URL` и без
`RELAY_AUTH` — `relay=ok(401)` (релей жив).

Отладка: `bash /home/pi/radio/bin/relay-watchdog.sh --check` — показать
состояние, ничего не перезапуская.

### Качество потока: mp3-кэш для внешних клиентов (12.11.2026; кэш — 30.11.2026)

Через релей с LTE FLAC 30–40 МБ обрывался у клиента. Теперь трек отдаётся
сжатым mp3, но не живым потоком, а готовым файлом:

- маршрут `GET /api/browser/track/<source>/<rel>` понимает `?q=low|high|orig`:
  `low` — mp3 192 кбит/с из кэша `<paths.base>/cache/transcode/<sha256>.mp3`
  (первый запрос ждёт транскод ~5 с на 4-минутный FLAC; дальше — обычный файл
  с `Content-Length`/`Accept-Ranges`, поэтому перемотка работает). При сбое
  ffmpeg — прежний живой поток без Range; `high`/`orig` — байты файла;
- **без `q`** решает `browser.external_stream`: клиент, пришедший через туннель
  (`remote_addr` 127.0.0.1/::1), получает `mp3` (дефолт), LAN-клиент — исходник
  (домашний FLAC не трогаем); `external_stream: original` возвращает прежнее
  поведение для всех. **С 30.11.2026 на Pi: `external_stream: mp3` и
  `transcode_cache_mb: 0`** — внешний клиент получает живой mp3 192k без
  Range/перемотки (как до кэша); кэш-код остаётся, но выключен. LAN — исходный
  FLAC; `?q=high|orig` — исходник, `?q=low` — живой mp3;
- кэш: `browser.transcode_cache_mb` (дефолт 512 МБ; 0 = выключить) и
  `browser.transcode_cache_dir` (пусто = `<paths.base>/cache/transcode`);
  при переполнении старые mp3 удаляются по LRU, брошенные `.part` — по TTL;
- после `GET /api/browser/playlist` и заказа плейлиста FLAC-и прогреваются в
  фоне: пока играют mp3, они уже в кэше — на переходе нет паузы;
- уже-`.mp3` не транскодируется (отдаётся как есть, `X-Stream: original`);
- признак в ответе: `X-Stream: transcode-mp3-cache|transcode-mp3|original`.

Замеры на Pi (30.11.2026): FLAC «Ямайка» 48.5 МБ → 5.55 МБ mp3 за 5.15 с;
повторный Range — 0.01 с; фоновый прогрев 6 FLAC-ов плейлиста — 34 МБ, ~40 с.
Живой фолбэк (кэш выключен/сбой): первый байт через 0.17 с, весь трек за 3.3 с
(старый замер 24-битного FLAC 31 МБ, 149 с).

Диагностика обрывов на клиенте: `<audio>` при `error` шлёт
`POST /api/browser/clientlog` (без авторизации, ≤60 записей/час), в журнале
появляется строка `clientlog: code=… network=… ready=… buffered=… t=… url=… ua=…`.

Ограничение: транскод есть только у `track` (вкладка «Библиотека»/«Мой плейлист»).
Очередь волны играет через `/api/browser/stream/<rel>` — там исходные файлы
(обычно `.ogg` из youtubot, они и так небольшие).

### Жанровый режим подбора (30.11.2026)

`query_parser` определяет жанр из запроса (`_GENRE_TO_DB`: «джаз» → `Jazz`,
«рок» → `Rock`, ...), `playlist_handler._reco` шлёт в reco-api `genre` и
`genre_mode: strict`. Сервер (`music_pipeline/reco_api.py` +
`query2.select_playlist`) фильтрует `genre_top` **до** CLAP-ранжирования, поэтому
в жанровую подборку не попадают «похожие по звуку» треки других жанров. Для
жанровых запросов literal-anchor отключён: короткий «джаз» больше не превращается
в «Animal ДжаZ»/«Tanin Jazz».

- strict (авто, UI-переключателя нет): только найденный жанр. «джаз на вечер» →
  15 jazz-треков (ATL нет); «рок баллады» → 20 rock.
- soft — только ручной API (`genre_mode: "soft"`): жанр + смежные из
  `GENRE_RELATED` (для jazz — funk/soul/blues); «джаз на вечер» → 20, ATL нет.
- Если в запросе нет жанра из списка — поведение прежнее (CLAP-настроение).
- Бэкапы на Pi: `music_pipeline/{query2,reco_api}.py.bak-20261130-genre`,
  клиент `src/radio/*.bak-20261130-genre`.

```bash
export XDG_RUNTIME_DIR=/run/user/1000
export DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus
systemctl --user status radio-browser.service
journalctl --user -u radio-browser.service -f   # логи 8082
journalctl --user -u radio-relay-watchdog -n 20 # отчёт сторожа
```

```bash
export XDG_RUNTIME_DIR=/run/user/1000
export DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus
systemctl --user status radio-browser.service
journalctl --user -u radio-browser.service -f   # логи 8082
```

## Деплой кода

### Полный (Python/шаблоны/юниты) с откатом
1. Снапшот: `python ..\tools\rpi_run.py deploy\bin\snapshot-src.sh` → печатает путь `.../backups/src-<ts>.tar.gz`.
2. Залить `src/`: `python ..\tools\rpi_put_dir.py src /home/pi/radio/src`.
3. Почистить кэш: на Pi `find /home/pi/radio/src -type d -name __pycache__ -prune -exec rm -rf {} +`.
4. Рестарт: `systemctl --user restart radio-browser.service` (с XDG env).
5. Проверка: `curl -s -o /dev/null -w '%{http_code}' 127.0.0.1:8082/` → 200.
6. Откат: `bash /home/pi/radio/bin/restore-src.sh --list` → выбрать архив →
   `bash /home/pi/radio/bin/restore-src.sh <archive.tar.gz>` (чистит `__pycache__` и рестартит).
   Резерв — git (`git switch main`, теги `v0.x-step-1.0` и др.).

### Только статика (CSS/JS) — без рестарта
Файлы отдаются Flask с `?v=<sha256[:12]>` (см. `webapp._asset_ver`), поэтому хэш меняется сам:
```powershell
.\.venv\Scripts\python.exe ..\tools\rpi_put.py src\radio\static\app.css /home/pi/radio/src/radio/static/app.css
```
Проверить в браузере/через `curl`, что `app.css?v=<hash>` == локальному `sha256[:12]`.

### Конфиг и deploy‑файлы
| repo | Pi |
|---|---|
| `src/radio/` | `/home/pi/radio/src/` |
| `config.example.yaml` | копия → `/home/pi/radio/config.yaml` (прописать секреты) |
| `deploy/bin/snapshot-src.sh`, `deploy/bin/restore-src.sh` | `/home/pi/radio/bin/` (chmod 0755) |
| `deploy/bin/install-music-share.sh`, `deploy/bin/radio-music-copy.sh` | ставит `install-music-share.sh` (root) |
| `deploy/systemd/radio-browser.service` | `/home/pi/.config/systemd/user/` → `systemctl --user daemon-reload` |
| `deploy/systemd/radio-music-copy.{service,timer}`, `deploy/samba/music-share.conf` | ставит `install-music-share.sh` (system) |

Правка `config.yaml` на Pi — текстовым инсертом с бэкапом `config.yaml.bak.<ts>`; после — рестарт
`radio-browser.service` и проверка загрузки (например, `multiuser: true`).

### Samba‑шара «Music» + ночное копирование
Установка/обновление (нужен root, ~под `admin`):
`sudo bash /home/pi/radio/deploy/bin/install-music-share.sh` (идемпотентно). Конфиг шары —
`deploy/samba/music-share.conf`; таймер и юнит копирования — `deploy/systemd/radio-music-copy.{service,timer}`.

## Внешний доступ и админ (кратко)

- Наружу выставлен **только 8082** через обратный SSH‑туннель на релей + Caddy (HTTPS +
  Basic‑auth). Полная схема и команды — в `../../../<notes-file>` (папка `rpi_audio`, вне git).
- На Pi заведён локальный админ `admin` (sudo+docker); `pi` демоушен (без `sudo`/`docker`), но
  остаётся пользователем радио‑стека (user‑units). Привилегированные операции
  (apt, install‑music‑share, music‑copy) — под `admin`.

## Секреты и доступы (НЕ в git)

Реальные значения — только на Pi/VPS и в локальных заметках; в репозиторий не попадают.
Инвентаризация и порядок ротации — в локальной папке `..\_secrets\INVENTORY.md` (вне git).

| Что | Где должно лежать | Как получить/сменить | Потребитель |
|---|---|---|---|
| Данные сервера музыки (`music_server.host/user/key`, опц. `password`) | `/home/pi/radio/config.yaml` | серверные данные; пароль — env `RADIO_SERVER_PASSWORD` | `radio.server_client` (SFTP) |
| SSH-ключ к серверу музыки | `/home/pi/.ssh/id_ed25519_music` | `ssh-keygen -t ed25519`; публичную часть добавить в `authorized_keys` сервера (метка `pi-music-fetch`) | `server_client` |
| Ключ туннеля наружу | `/home/pi/.ssh/<tunnel-key>` | выдаётся владельцем релея | `radio-tunnel.service` |
| Basic-auth релея (внешний 8082) | конфиг релея (вне репо) | задаёт владелец релея | релей (Caddy) |
| `RPI_IP` / `RPI_USER` / `RPI_PASS` | env / локальные заметки | данные вашего Pi (дефолт хелперов — `192.168.1.180`) | `tools/rpi_*.py` |
| `RECO_API_TOKEN` (опц.) | env на Pi | задаёт движок reco-api | `playlist_handler._reco` |

- Локальный хендбук `<notes-file>` (IP/хосты/секреты) **никогда не коммитится** и держится в `.gitignore`.
- Перед коммитом/пушем: `D:\AI\.opencode\scripts\secret_scan.ps1` (вне репо) → 0 находок.

### SSH host key music-сервера (TOFU)

`server_client` и `tools/build_library_playlist.py` работают со строгой проверкой host key
(`paramiko.RejectPolicy()`): незнакомый ключ сервера — отказ, **первый коннект падает
намеренно**. Перед первым запуском добавьте ключ в `known_hosts` (на Pi путь задаётся
`music_server.known_hosts`, по умолчанию `/home/pi/.ssh/known_hosts`):

```bash
ssh-keyscan -p 22 <host> >> /home/pi/.ssh/known_hosts
ssh-keygen -lf /home/pi/.ssh/known_hosts   # сверьте отпечаток с сервером
```

Для нестандартного порта `ssh-keyscan -p <port>`, и в файле ключ будет в формате
`[<host>]:<port>` — paramiko ищет именно так. Утилита `tools/build_library_playlist.py`
запускается с Windows и берёт `~/.ssh/known_hosts` (или `--known-hosts <path>`). При ошибке
подключения в логе будет подсказка с этой командой.

## Диагностика (частые проверки)

```bash
# сервис/порт
systemctl --user is-active radio-browser.service
curl -s -o /dev/null -w '8082=%{http_code}\n' 127.0.0.1:8082/
# состояние волны/сессий (лог-инспекция)
PYTHONPATH=/home/pi/radio/src /home/pi/radio/.venv/bin/python - <<'PY'
from radio.config import Config
from radio.browser import state
cfg = Config.load('/home/pi/radio/config.yaml')
for sid in state.list_sessions(cfg):
    d = state._load(cfg, sid)
    print(sid, 'queue=', len(d.get('queue') or []), 'cursor=', d.get('cursor'),
          'titles=', len(d.get('titles') or []), 'pending=', d.get('pending'))
PY
# логи фетчера (без paramiko/werkzeug-шума)
journalctl --user -u radio-browser.service --since '5 min ago' --no-pager | grep -v -i 'paramiko\|werkzeug'
# ошибки плеера с телефона/ПК (обрыв трека на клиенте виден только тут)
journalctl --user -u radio-browser.service --since '1 hour ago' --no-pager | grep clientlog
# отдать трек сжатым (проверка транскода) и убедиться, что отдался mp3
curl -s -D - -o /dev/null 'http://127.0.0.1:8082/api/browser/track/disk/<путь>' | grep -i 'x-stream\|content-type'
# здоровье внешнего туннеля (ключевые метрики TCP-сокета к релею)
PID=$(pgrep -f 'ssh -N -o IPQoS' | head -1)
ss -tin dst relay.example.com | tr '\n' ' ' | grep -oE 'cwnd:[0-9]+|bytes_retrans:[0-9]+|delivery_rate [0-9]+'
awk '/^rchar|^wchar/{printf "%s %s ", $1, $2}' /proc/$PID/io; echo
```

**Признак деградации туннеля:** `cwnd` 1–3 (норма 10+), `bytes_retrans` в мегабайтах,
`delivery_rate` < 2 Мбит/с. Симптом у клиента: плашка «играет», звука нет, время стоит
(Chromium буферизует молча, без `error`) — FLAC 24/48 требует 1.8 Мбит/с.

## Грабли

- **Docker на хосте не трогать**: рядом работают другие сервисы в контейнерах. Никаких
  `docker`, rebuild, compose.
- **PowerShell и кавычки**: не гонять сложные команды через `ssh "..."` — только хелперы.
- **Туннель наружу «тормозит» → IPQoS (10.11.2026).** Симптом: из дома по LAN всё
  летает (42 МБ за 2.7 с), а через сайт треки не играют/висят; в `ss -tin` на сокете к
  релею `cwnd:2`, `bytes_retrans` 1.5 МБ на 10 МБ, `delivery_rate` 1.3 Мбит/с. Причина —
  OpenSSH метит пакеты `IPTOS_LOWDELAY` (DSCP), и CPE/провайдер такое душит. Лечение:
  в `radio-tunnel.service` добавлено `-o IPQoS=0 -o Compression=no`; после рестарта
  `cwnd:292`, ретрансмиссий 104 байта, туннель тянет ~92 Мбит/с. Бэкап юнита —
  `radio-tunnel.service.bak-20261110`. Тот же класс проблемы возможен у любого SSH-туннеля
  на этом хосте.
- **Другие сетевые нагрузки на хосте** насыщают канал → SSH‑дропы (ConnectionReset),
  `rpi_put_dir` может оборваться
  на середине (залить остаток точечно `rpi_put.py`). Подождать/повторить.
- LF→CRLF предупреждения git при коммите — безвредны.
- Перед коммитом/пушем — `D:\AI\.opencode\scripts\secret_scan.ps1` (обязательно).
