#!/usr/bin/env bash
# Установка локального LLM-сервера разбора запросов на Raspberry Pi 5.
# Идемпотентно: собирает llama.cpp (llama-server из исходников - prebuilt под
# bookworm не подходит из-за glibc 2.39 vs 2.36), качает модель Qwen2.5-1.5B-Instruct
# Q4_K_M, ставит user-юнит query-llm.service на 127.0.0.1:8091 и ждёт /health.
# Запуск (с ПК): python ../tools/rpi_run.py install-llm.sh 3600
set -euo pipefail

export XDG_RUNTIME_DIR="/run/user/$(id -u)"

BASE="/home/pi/llm"
LLAMA_DIR="$BASE/llama.cpp"
MODELS="$BASE/models"
MODEL_NAME="qwen2.5-1.5b-instruct-q4_k_m.gguf"
MODEL_URL="https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF/resolve/main/${MODEL_NAME}"
UNIT_DIR="/home/pi/.config/systemd/user"
UNIT="query-llm.service"
PORT=8091
THREADS=3
THREADS_BATCH=4
CTX=4096

mkdir -p "$MODELS" "$UNIT_DIR"

echo "== 1/5 llama.cpp source =="
if [ ! -d "$LLAMA_DIR/.git" ]; then
  git clone --depth 1 https://github.com/ggml-org/llama.cpp.git "$LLAMA_DIR"
fi
cd "$LLAMA_DIR"

echo "== 2/5 build llama-server =="
if [ ! -x "$LLAMA_DIR/build/bin/llama-server" ]; then
  cmake -B build -DCMAKE_BUILD_TYPE=Release -DGGML_CUDA=OFF -DGGML_NATIVE=ON -DLLAMA_OPENSSL=OFF
  cmake --build build --config Release -j4 --target llama-server
fi
ls -l "$LLAMA_DIR/build/bin/llama-server"

echo "== 3/5 model =="
if [ ! -s "$MODELS/$MODEL_NAME" ]; then
  curl -L --fail --retry 3 -o "$MODELS/$MODEL_NAME.part" "$MODEL_URL"
  mv "$MODELS/$MODEL_NAME.part" "$MODELS/$MODEL_NAME"
fi
ls -lh "$MODELS/$MODEL_NAME"

echo "== 4/5 systemd user unit =="
cat > "$UNIT_DIR/$UNIT" <<EOF
[Unit]
Description=Local LLM query parser (llama.cpp llama-server)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$LLAMA_DIR
ExecStart=$LLAMA_DIR/build/bin/llama-server -m $MODELS/$MODEL_NAME --host 127.0.0.1 --port $PORT -t $THREADS -tb $THREADS_BATCH -c $CTX -np 1 --no-ui
Restart=on-failure
RestartSec=5
MemoryMax=1800M

[Install]
WantedBy=default.target
EOF

systemctl --user daemon-reload
systemctl --user enable "$UNIT"
systemctl --user restart "$UNIT"

echo "== 5/5 health =="
for i in $(seq 1 120); do
  if curl -s "http://127.0.0.1:$PORT/health" | grep -q '"ok"'; then
    echo "LLM OK: $(curl -s "http://127.0.0.1:$PORT/health")"
    exit 0
  fi
  sleep 2
done
echo "TIMEOUT waiting for health"
systemctl --user status "$UNIT" --no-pager || true
exit 1
