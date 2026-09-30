#!/bin/sh
# Ежедневно копирует библиотеку радио на SSD в шаренный каталог Music.
#
# Только НОВЫЕ файлы (--ignore-existing); НЕ удаляет то, что появилось в Music
# от других пользователей (без --delete) и не переписывает существующее.
set -eu

SRC=/home/pi/radio/library
DST=/media/pi/1TB/Music

log() { echo "$(date '+%F %T') $*"; }

# SSD не смонтирован — ничего не делаем (защита от копирования «в пустоту»).
if ! findmnt -rn -o TARGET /media/pi/1TB >/dev/null 2>&1; then
    log "SSD /media/pi/1TB не смонтирован — пропуск"
    exit 0
fi

[ -d "$SRC" ] || { log "нет $SRC — пропуск"; exit 0; }

# Пустая библиотека — пропуск (нечего копировать).
count=$(find "$SRC" -maxdepth 1 -type f | wc -l)
if [ "$count" -eq 0 ]; then
    log "библиотека пуста — пропуск"
    exit 0
fi

mkdir -p "$DST"
rsync -rt --ignore-existing --no-perms --no-owner --no-group \
    --exclude '*.tmp' --exclude '*.part' \
    "$SRC/" "$DST/"

log "готово; файлов в library: $count, в Music: $(find "$DST" -maxdepth 1 -type f | wc -l)"
