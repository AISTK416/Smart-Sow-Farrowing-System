#!/usr/bin/env bash
# 启动 Qwen3-VL 本地 OpenAI 兼容服务（EC5500）
set -u
cd "$HOME/qwen3vl" || exit 1
mkdir -p logs

PORT="${PORT:-8000}"
MODEL_PATH="${MODEL_PATH:-$HOME/project/qwen3-vl-2b-instruct}"

if [ -f vl_server.pid ] && kill -0 "$(cat vl_server.pid)" 2>/dev/null; then
  echo "already running pid=$(cat vl_server.pid)"
  exit 0
fi

nohup ./venv/bin/python vl_server.py \
  --model-path "$MODEL_PATH" \
  --host "${HOST:-127.0.0.1}" \
  --port "$PORT" \
  >> logs/vl_server.log 2>&1 < /dev/null &
echo $! > vl_server.pid
echo "started pid=$(cat vl_server.pid) port=$PORT model=$MODEL_PATH"
