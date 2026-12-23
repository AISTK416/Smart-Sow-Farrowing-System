#!/bin/bash
# 停止 MinIO
set -u
cd "$(dirname "$0")"
if [ -f minio.pid ] && kill -0 "$(cat minio.pid)" 2>/dev/null; then
  PID=$(cat minio.pid)
  kill "$PID" 2>/dev/null
  for _ in $(seq 1 10); do
    sleep 1
    kill -0 "$PID" 2>/dev/null || break
  done
  kill -0 "$PID" 2>/dev/null && kill -9 "$PID" 2>/dev/null
  echo "[minio] 已停止 pid=$PID"
else
  if pkill -f 'bin/minio server' 2>/dev/null; then
    echo "[minio] 已按进程名停止"
  else
    echo "[minio] 没在运行"
  fi
fi
rm -f minio.pid
