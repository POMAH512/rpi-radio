#!/bin/sh
# Быстрый откат кода на Pi: восстановить /home/pi/radio/src из tar-снапшота
# (сделанного snapshot-src.sh) и перезапустить сервис.
#
#   restore-src.sh --list                 # какие снапшоты есть
#   restore-src.sh <archive.tar.gz>       # откатиться на выбранный
#
# Снапшоты: /home/pi/radio/backups/src-*.tar.gz
set -e

export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/1000}"
export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=/run/user/1000/bus}"

BASE=/home/pi/radio
BACKUPS="$BASE/backups"

if [ "$1" = "--list" ] || [ -z "$1" ]; then
    echo "Снапшоты в $BACKUPS:"
    ls -1t "$BACKUPS"/src-*.tar.gz 2>/dev/null || echo "  (нет)"
    echo "Использование: restore-src.sh <archive.tar.gz>"
    exit 0
fi

ARC="$1"
[ -f "$ARC" ] || { echo "Нет файла: $ARC" >&2; exit 1; }

echo "Восстанавливаю $BASE/src из $ARC"
rm -rf "$BASE/src"
tar xzf "$ARC" -C "$BASE"
find "$BASE/src" -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true

systemctl --user restart radio-browser.service
sleep 3
echo -n "radio-browser.service: "; systemctl --user is-active radio-browser.service
echo -n "http: "; curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8082/
