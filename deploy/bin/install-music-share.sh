#!/bin/sh
# Установка на Pi: шара [music] в Samba + ежедневное копирование библиотеки радио
# на SSD в /media/pi/1TB/Music (только новые файлы, без удаления).
#
# Запуск: sudo bash /home/pi/radio/deploy/bin/install-music-share.sh
# Идемпотентно: повторный запуск не ломает конфиг. Перед правкой smb.conf — бэкап.
set -eu

D=$(cd "$(dirname "$0")" && pwd)     # .../deploy/bin
ROOT=$(dirname "$D")                 # .../deploy
SNIPPET="$ROOT/samba/music-share.conf"

MUSIC=/media/pi/1TB/Music
SMB=/etc/samba/smb.conf
TS=$(date '+%Y%m%d-%H%M%S')

echo "== 1/5 каталог Music =="
sudo mkdir -p "$MUSIC"
sudo chown pi:pi "$MUSIC"
sudo chmod 0777 "$MUSIC"

echo "== 2/5 вставка [music] в smb.conf =="
sudo cp -a "$SMB" "$SMB.bak.$TS"
sudo python3 - "$SNIPPET" "$SMB" <<'PY'
import sys
snippet_path, smb_path = sys.argv[1], sys.argv[2]
snippet = open(snippet_path, encoding="utf-8").read().strip("\n")
text = open(smb_path, encoding="utf-8").read()
if "\n[music]\n" in text or text.startswith("[music]\n"):
    print("music-share: [music] уже есть — пропуск")
    sys.exit(0)
marker = "### FFB_DISABLE_HOMES ###"
idx = text.find(marker)
if idx == -1:
    text = text.rstrip("\n") + "\n\n" + snippet + "\n"
    print("music-share: маркер не найден — добавлено в конец")
else:
    text = text[:idx] + snippet + "\n\n" + text[idx:]
    print("music-share: [music] добавлен перед FFB_DISABLE_HOMES")
open(smb_path, "w", encoding="utf-8").write(text)
PY

echo "== 3/5 проверка и перезапуск Samba =="
sudo testparm -s 2>/dev/null | grep -q '\[music\]' && echo "testparm: [music] ок"
sudo systemctl restart smbd
sudo systemctl restart nmbd 2>/dev/null || true

echo "== 4/5 скрипт и systemd-юниты =="
sudo install -m 0755 "$ROOT/bin/radio-music-copy.sh" /usr/local/bin/radio-music-copy.sh
sudo install -m 0644 "$ROOT/systemd/radio-music-copy.service" /etc/systemd/system/radio-music-copy.service
sudo install -m 0644 "$ROOT/systemd/radio-music-copy.timer" /etc/systemd/system/radio-music-copy.timer
sudo systemctl daemon-reload
sudo systemctl enable --now radio-music-copy.timer

echo "== 5/5 первый прогон =="
sudo systemctl start radio-music-copy.service
sleep 2
journalctl -u radio-music-copy.service -n 6 --no-pager 2>/dev/null || true

echo "== таймер =="
systemctl list-timers radio-music-copy.timer --no-pager 2>/dev/null || true
echo "== файлы =="
echo "library: $(find /home/pi/radio/library -maxdepth 1 -type f | wc -l)"
echo "Music:   $(find "$MUSIC" -maxdepth 1 -type f | wc -l)"
