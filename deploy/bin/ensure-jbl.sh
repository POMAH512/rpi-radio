#!/bin/bash
# ensure-jbl.sh — держит колонку JBL GO подключённой и делает её дефолтным sink PipeWire.
#
# Запускается как user-сервис radio-bluetooth.service (цикл). Один проход: --once.
# Колонка (BR/EDR, sink bluez_output.<MAC>.1) сама не инициирует подключение к Pi,
# поэтому после перезагрузки/выключения её нужно подключать нам.
set -u

MAC="${JBL_MAC:-AA:BB:CC:DD:EE:FF}"
SINK_PREFIX="${JBL_SINK_PREFIX:-bluez_output.AA_BB_CC_DD_EE_FF}"
VOLUME="${JBL_VOLUME:-70%}"
INTERVAL="${JBL_INTERVAL:-30}"
CONNECT_TIMEOUT="${JBL_CONNECT_TIMEOUT:-20}"

log() { echo "[ensure-jbl $(date '+%H:%M:%S')] $*"; }

# Подключена ли колонка прямо сейчас.
is_connected() {
  bluetoothctl info "$MAC" 2>/dev/null | grep -q "Connected: yes"
}

# Имя текущего bluez-sink (меняется при реконнекте, поэтому ищем по префиксу).
find_sink() {
  pactl list short sinks 2>/dev/null | awk '{print $2}' | grep -E "^${SINK_PREFIX}" | head -n1
}

current_default() {
  pactl get-default-sink 2>/dev/null
}

# Включить звук, выставить громкость и (при необходимости) сделать sink дефолтным.
# Громкость/mute трогаем ТОЛЬКО при смене sink (реконнект/новый sink): иначе
# каждые 30с затираем громкость, которую выставило объявление (погода/джингл)
# или пользователь через веб-приложение.
LAST_SINK=""
apply_sink() {
  local sink="$1"
  [ -z "$sink" ] && return 1
  if [ "$sink" != "$LAST_SINK" ]; then
    pactl set-sink-mute "$sink" 0 2>/dev/null
    pactl set-sink-volume "$sink" "$VOLUME" 2>/dev/null
    LAST_SINK="$sink"
  fi
  if [ "$(current_default)" != "$sink" ]; then
    log "default sink -> $sink"
    pactl set-default-sink "$sink" 2>/dev/null
  fi
}

ensure_once() {
  if ! is_connected; then
    log "connecting $MAC ..."
    timeout "$CONNECT_TIMEOUT" bluetoothctl connect "$MAC" >/dev/null 2>&1
    LAST_SINK=""  # после (пере)подключения выставить громкость заново
  fi
  local sink
  sink="$(find_sink)"
  if [ -n "$sink" ]; then
    apply_sink "$sink"
  fi
}

if [ "${1:-}" = "--once" ]; then
  ensure_once
  exit 0
fi

log "watcher started (mac=$MAC, sink=$SINK_PREFIX, interval=${INTERVAL}s)"
while true; do
  ensure_once
  sleep "$INTERVAL"
done
