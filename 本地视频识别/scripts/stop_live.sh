#!/bin/bash
# 停止在线识别（含 supervisor 包装进程）
set -u
cd "$(dirname "$0")" || exit 1

PIDF=live.pid
if [ -f "$PIDF" ]; then
  PID=$(cat "$PIDF")
  if kill -0 "$PID" 2>/dev/null; then
    kill "$PID" 2>/dev/null
    for _ in $(seq 1 10); do
      kill -0 "$PID" 2>/dev/null || break
      sleep 1
    done
    kill -9 "$PID" 2>/dev/null
    echo "[live] 已停止 supervisor pid=$PID"
  else
    echo "[live] 进程 $PID 已经不在了"
  fi
  rm -f "$PIDF"
else
  echo "[live] 没有 $PIDF，可能没启动过"
fi

# supervisor 被强杀时子进程会留下，这里补一刀（只匹配流水线本身）
if pgrep -f "qwen3vl_stream/stream_analyze.py" >/dev/null 2>&1; then
  pkill -f "qwen3vl_stream/stream_analyze.py" 2>/dev/null
  sleep 1
  echo "[live] 已清理残留的流水线进程"
fi
