#!/bin/sh
# Снапшот кода на Pi перед заливкой: создаёт tar.gz из /home/pi/radio/src.
#
#   snapshot-src.sh
#
# Хранит последние 5 снапшотов в /home/pi/radio/backups и печатает путь нового.
# Откат - restore-src.sh <archive.tar.gz>.
set -e

BASE=/home/pi/radio
BACKUPS="$BASE/backups"
mkdir -p "$BACKUPS"

ARC="$BACKUPS/src-$(date +%Y%m%d-%H%M%S).tar.gz"
tar czf "$ARC" -C "$BASE" src
echo "$ARC"

# оставляем только 5 свежих снапшотов
ls -1t "$BACKUPS"/src-*.tar.gz 2>/dev/null | tail -n +6 | while read -r old; do
    rm -f "$old"
done
