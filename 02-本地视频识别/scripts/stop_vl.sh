#!/usr/bin/env bash
# 停止 Qwen3-VL 本地服务（EC5500）
set -u
cd "$HOME/qwen3vl" || exit 1
if [ -f vl_server.pid ]; then
  PID=$(cat vl_server.pid)
  if kill -0 "$PID" 2>/dev/null; then
    kill "$PID" 2>/dev/null
    for _ in $(seq 1 20); do kill -0 "$PID" 2>/dev/null || break; sleep 0.5; done
    kill -9 "$PID" 2>/dev/null || true
    echo "stopped pid=$PID"
  else
    echo "pid=$PID not alive"
  fi
  rm -f vl_server.pid
else
  pkill -f '[v]l_server.py' && echo "stopped by pattern" || echo "not running"
fi
