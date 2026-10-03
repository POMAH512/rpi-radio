# Эксплуатация и деплой (`radio`)

Runbook для Pi и внешнего сервера. Секреты — только в `config.yaml`/env, в git не попадают.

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
  library/         аудио .ogg + .jpg (MPD music_directory; cap 500)
  playlists/       MPD playlist_directory
  data/            MPD db/log/pid/state + wave_state.json, autoplay_state.json,
                   browser_state.json, browser_sessions/<sid>.json
  tts_cache/       кэш gTTS
  sounds/          джинглы (легаси, не используются)
  deploy/          bin/*.sh, systemd/, samba/ (копии из repo deploy/)
  bin/             ensure-jbl.sh, snapshot-src.sh, restore-src.sh
  backups/         снапшоты src-<ts>.tar.gz (последние 5)
  mpd.conf, schedule.txt, holiday.txt, birthday.txt, config.yaml(секреты, НЕ в git)
  .venv/           Python 3.11 venv
```

## Сервисы

User‑systemd под `pi` (linger включён, все `enabled`):
`radio-bluetooth.service` (ensure-jbl.sh), `radio-mpd.service`, `radio.service` (8081),
`radio-browser.service` (8082).
System‑таймер: `radio-music-copy.timer` (копия библиотеки на SSD в 03:00).

```bash
export XDG_RUNTIME_DIR=/run/user/1000
export DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus
systemctl --user status radio.service radio-browser.service
journalctl --user -u radio.service -f          # логи 8081 (+ watchdog-дампы)
journalctl --user -u radio-browser.service -f  # логи 8082
```

## Деплой кода

### Полный (Python/шаблоны/юниты) с откатом
1. Снапшот: `python ..\tools\rpi_run.py deploy\bin\snapshot-src.sh` → печатает путь `.../backups/src-<ts>.tar.gz`.
2. Залить `src/`: `python ..\tools\rpi_put_dir.py src /home/pi/radio/src`.
3. Почистить кэш: на Pi `find /home/pi/radio/src -type d -name __pycache__ -prune -exec rm -rf {} +`.
4. Рестарт: `systemctl --user restart radio.service radio-browser.service` (с XDG env).
5. Проверка: `curl -s -o /dev/null -w '%{http_code}' 127.0.0.1:8081/` и `.../8082/` → 200.
6. Откат: `bash /home/pi/radio/bin/restore-src.sh --list` → выбрать архив →
   `bash /home/pi/radio/bin/restore-src.sh <archive.tar.gz>` (чистит `__pycache__` и рестартит).
   Резерв — git (`git switch main`, теги `v0.2-working`, `v0.3-working`).

### Только статика (CSS/JS) — без рестарта
Файлы отдаются Flask с `?v=<sha256[:12]>` (см. `webapp._asset_ver`), поэтому хэш меняется сам:
```powershell
.\.venv\Scripts\python.exe ..\tools\rpi_put.py src\radio\static\app.css /home/pi/radio/src/radio/static/app.css
```
Проверить в браузере/через `curl`, что `app.js?v=<hash>` == локальному `sha256[:12]`.

### Конфиг и deploy‑файлы
| repo | Pi |
|---|---|
| `src/radio/` | `/home/pi/radio/src/` |
| `config.example.yaml` | копия → `/home/pi/radio/config.yaml` (прописать секреты) |
| `deploy/mpd.conf` | `/home/pi/radio/mpd.conf` |
| `deploy/schedule.txt` | `/home/pi/radio/schedule.txt` |
| `deploy/bin/*.sh` | `/home/pi/radio/bin/` (chmod 0755) |
| `deploy/systemd/radio*.service` | `/home/pi/.config/systemd/user/` → `systemctl --user daemon-reload` |

Правка `config.yaml` на Pi — текстовым инсертом с бэкапом `config.yaml.bak.<ts>`; после — рестарт
затронутого сервиса и проверка загрузки (например, `multiuser: true`).

### Samba‑шара «Music» + ночное копирование
Установка/обновление (нужен root, ~под `admin`):
`sudo bash /home/pi/radio/deploy/bin/install-music-share.sh` (идемпотентно). Детали — в
[<notes-file>](../../<notes-file>) §«Шара Music».

## Внешний доступ и админ (кратко)

- Наружу выставлен **только 8082** через обратный SSH‑туннель на релей + Caddy (HTTPS +
  Basic‑auth). **8081 — LAN‑only**. Полная схема и команды — в `../../../<notes-file>`
  (папка `rpi_audio`, вне git).
- На Pi заведён локальный админ `admin` (sudo+docker); `pi` демоушен (без `sudo`/`docker`), но
  остаётся пользователем радио‑сессии (PipeWire/BlueZ/MPD/user‑units). Привилегированные операции
  (apt, install‑music‑share, music‑copy) — под `admin`.
- Колонка JBL: `radio-bluetooth.service` каждые 30 c держит её подключённой и дефолтным sink
  (`bin/ensure-jbl.sh`, без sudo).

## Диагностика (частые проверки)

```bash
# сервисы/порты
systemctl --user is-active radio.service radio-browser.service
curl -s -o /dev/null -w '8081=%{http_code}\n' 127.0.0.1:8081/
curl -s -o /dev/null -w '8082=%{http_code}\n' 127.0.0.1:8082/
# аудио
pactl get-default-sink                       # не парсить 'pactl info' — локаль ru
bluetoothctl info <MAC> | grep -E 'Paired|Trusted|Connected'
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
# логи фетчера/autoplay (без параметiko-шума)
journalctl --user -u radio-browser.service --since '5 min ago' --no-pager | grep -v -i 'paramiko\|werkzeug'
```

## Грабли

- **Docker на Pi не трогать**: `flat_finder_bot/parser/torrent`, `hiddify`. Никаких `docker`,
  rebuild, compose.
- **PowerShell и кавычки**: не гонять сложные команды через `ssh "..."` — только хелперы.
- **Торрент на Pi** насыщает сеть → SSH‑дропы (ConnectionReset), `rpi_put_dir` может оборваться
  на середине (залить остаток точечно `rpi_put.py`). Подождать/повторить.
- **`pactl info` локализован** (рус.) → использовать `pactl get-default-sink`.
- LF→CRLF предупреждения git при коммите — безвредны.
- Перед коммитом/пушем — `D:\AI\.opencode\scripts\secret_scan.ps1` (обязательно).
