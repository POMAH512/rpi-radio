#!/usr/bin/env bash
# Smoke-проверка локального LLM-сервера: /health + /completion с json_schema
# (тем же набором полей, что и Intent в query_parser.py). Печатает ответ и задержку.
# Запуск (с ПК): python ../tools/rpi_run.py smoke-llm.sh 120
set -euo pipefail
PORT=8091
QUERY="${1:-50 энергичных песен в дорогу}"
SCHEMA='{"type":"object","properties":{"count":{"type":"integer"},"minutes":{"type":"integer"},"query":{"type":"string"}},"required":["count","minutes","query"]}'

echo "== health =="
curl -s "http://127.0.0.1:$PORT/health" || true
echo
echo "== completion =="
START=$(date +%s%3N)
curl -s "http://127.0.0.1:$PORT/completion" -H 'Content-Type: application/json' \
  --data-binary @- <<JSON
{"prompt":"Разбери музыкальный запрос, верни ТОЛЬКО JSON {count,minutes,query}. count — число песен (0 если нет), minutes — длительность (0 если нет), query — текст без слов про количество (не переводи, сохрани жанр/настроение/исполнителя). Запрос: $QUERY","n_predict":128,"temperature":0.0,"stream":false,"json_schema":$SCHEMA}
JSON
END=$(date +%s%3N)
echo
echo "elapsed_ms: $((END-START))"
