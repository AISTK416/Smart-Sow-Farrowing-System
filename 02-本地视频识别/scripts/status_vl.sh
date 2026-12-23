#!/usr/bin/env bash
# 查看 Qwen3-VL 服务状态与资源占用（EC5500）
set -u
cd "$HOME/qwen3vl" || exit 1
PORT="${PORT:-8000}"

if [ -f vl_server.pid ] && kill -0 "$(cat vl_server.pid)" 2>/dev/null; then
  echo "process: running pid=$(cat vl_server.pid)"
else
  echo "process: not running"
fi

echo -n "health : "
curl -s -m 3 "http://127.0.0.1:${PORT}/healthz" || echo "no response"
echo
echo -n "models : "
curl -s -m 3 "http://127.0.0.1:${PORT}/v1/models" || echo "no response"
echo
echo "--- mem (MB) ---"; free -m | head -2
echo "--- disk ---"; df -h / | tail -1
echo "--- last log ---"; tail -5 logs/vl_server.log
