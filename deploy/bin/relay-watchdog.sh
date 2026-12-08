#!/bin/sh
# Сторож внешнего доступа: приложение 8082 и обратный SSH-туннель на релей.
#
#   --check   только показать состояние, ничего не перезапускать (для отладки)
#
# Правила (запуск раз в минуту по systemd-таймеру):
#   1. Приложение не отвечает на 127.0.0.1:8082 два замера подряд -> restart radio-browser.
#   2. У сокета туннеля Send-Q > 1 МиБ два замера подряд (данные копятся и не уходят)
#      -> restart radio-tunnel. Это и есть «путь немеет»: запросы висят, клиент
#      получает тишину, а SSH формально жив.
#   3. Плановый перезапуск туннеля раз в 6 часов (долгоживущее соединение копит
#      схлопнутое cwnd после потерь; свежее соединение стартует чисто).
# Каскадный рестарт: больше одного раза в 10 минут, чтобы не уйти в цикл.
#
# Адрес релея для внешней проверки (необязательно) — в
#   ~/.config/radio/relay.env   (RELAY_URL=https://host/ , RELAY_AUTH=user:pass)
# Без него проверяется только локальное приложение и состояние сокета.

set -u

CHECK_ONLY=0
[ "${1:-}" = "--check" ] && CHECK_ONLY=1

APP_URL="http://127.0.0.1:8082/"
TUN_HOST="${RADIO_RELAY_HOST:-relay.example.com}"
STATE="/run/user/$(id -u)/relay-watchdog"
mkdir -p "$STATE" 2>/dev/null || STATE="/tmp/relay-watchdog-$(id -u)"
mkdir -p "$STATE" 2>/dev/null || exit 0

APP_FAIL="$STATE/app_fail"
TUN_STALL="$STATE/tun_stall"
LAST_RESTART="$STATE/last_restart"
LAST_RECYCLE="$STATE/last_recycle"

now() { date +%s; }
NOW=$(now)

log() { echo "watchdog: $*"; }

# shellcheck disable=SC1090
[ -f "$HOME/.config/radio/relay.env" ] && . "$HOME/.config/radio/relay.env"

app_alive() {
  code=$(curl -s -o /dev/null -m 5 -w '%{http_code}' "$APP_URL" 2>/dev/null)
  [ "$code" = "200" ]
}

# Send-Q сокета туннеля (байт): третье поле строки ESTAB в `ss -tin`.
# Печатает 0, если сокета нет или он не разбирается.
tunnel_sendq() {
  ss -tin dst "$TUN_HOST" 2>/dev/null | awk -v h="$TUN_HOST:22" '
    index($0, h) > 0 { if ($3 ~ /^[0-9]+$/) { print $3; exit } }
  ' | head -1
}

# Сколько установленных TCP-сокетов к релею (0 = туннеля нет).
tunnel_estab() {
  ss -tn 2>/dev/null | awk -v h="$TUN_HOST:22" 'index($0, h) > 0 { c++ } END { print c + 0 }'
}

restart_unit() {
  unit=$1
  reason=$2
  last=$(cat "$LAST_RESTART" 2>/dev/null || echo 0)
  if [ $((NOW - last)) -lt 600 ]; then
    log "$unit — перезапуск в карантине ($reason), пропускаю"
    return 1
  fi
  log "перезапускаю $unit — $reason"
  if [ "$CHECK_ONLY" = "1" ]; then
    return 0
  fi
  systemctl --user restart "$unit" && echo "$NOW" > "$LAST_RESTART"
}

bump() {  # bump FILE — вернуть новое значение счётчика
  f=$1
  v=$(cat "$f" 2>/dev/null || echo 0)
  v=$((v + 1))
  echo "$v" > "$f"
  echo "$v"
}

reset() { echo 0 > "$1" 2>/dev/null; }

# --- 1. приложение ---------------------------------------------------------
if app_alive; then
  [ "$(cat "$APP_FAIL" 2>/dev/null || echo 0)" != "0" ] && log "приложение снова отвечает"
  reset "$APP_FAIL"
  APP_STATE="ok"
else
  n=$(bump "$APP_FAIL")
  APP_STATE="FAIL($n)"
  if [ "$n" -ge 2 ]; then
    restart_unit radio-browser "8082 не отвечает $n раза подряд" && reset "$APP_FAIL"
  fi
fi

# --- 2. застрявший сокет туннеля -------------------------------------------
ESTAB=$(tunnel_estab)
SQ=$(tunnel_sendq)
SQ=${SQ:-0}
[ "$SQ" -ge 0 ] 2>/dev/null || SQ=0
if [ "$ESTAB" -eq 0 ]; then
  n=$(bump "$TUN_STALL")
  TUN_STATE="НЕТ СОКЕТА($n)"
  if [ "$n" -ge 2 ]; then
    restart_unit radio-tunnel "нет TCP-соединения с релеем" && reset "$TUN_STALL"
  fi
elif [ "$SQ" -gt 1048576 ]; then
  n=$(bump "$TUN_STALL")
  TUN_STATE="STALL($n, send-q=$SQ)"
  if [ "$n" -ge 2 ]; then
    restart_unit radio-tunnel "в очереди $SQ байт не уходят" && reset "$TUN_STALL"
  fi
else
  reset "$TUN_STALL"
  TUN_STATE="ok(send-q=$SQ)"
fi

# --- 3. плановая замена долгоживущего туннеля ------------------------------
last_rec=$(cat "$LAST_RECYCLE" 2>/dev/null || echo 0)
if [ "$last_rec" = "0" ]; then
  echo "$NOW" > "$LAST_RECYCLE"
elif [ $((NOW - last_rec)) -ge 21600 ]; then
  if restart_unit radio-tunnel "плановая замена туннеля (6 ч)"; then
    echo "$NOW" > "$LAST_RECYCLE"
  fi
fi

# --- 4. внешний путь через релей (если задан RELAY_URL) --------------------
if [ -n "${RELAY_URL:-}" ]; then
  if [ -n "${RELAY_AUTH:-}" ]; then
    code=$(curl -s -o /dev/null -m 10 -u "$RELAY_AUTH" -w '%{http_code}' "$RELAY_URL" 2>/dev/null)
  else
    code=$(curl -s -o /dev/null -m 10 -w '%{http_code}' "$RELAY_URL" 2>/dev/null)
  fi
  case "$code" in
    200|401) RELAY_STATE="ok($code)" ;;   # 401 = релей жив, auth не передан
    *)       RELAY_STATE="FAIL($code)" ;;
  esac
else
  RELAY_STATE="не настроен"
fi

log "app=$APP_STATE tunnel=$TUN_STATE relay=$RELAY_STATE"
exit 0
