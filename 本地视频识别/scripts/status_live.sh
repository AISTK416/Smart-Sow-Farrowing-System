#!/bin/bash
# 查看在线识别状态
set -u
cd "$(dirname "$0")" || exit 1

PIDF=live.pid
if [ -f "$PIDF" ] && kill -0 "$(cat "$PIDF")" 2>/dev/null; then
  echo "[进程] 运行中 pid=$(cat "$PIDF")"
else
  echo "[进程] 未运行"
fi

echo "[推理服务]"
curl -s -m 3 http://127.0.0.1:8000/healthz || echo "  无响应（bash start_vl.sh）"
echo

OUT=${OUT:-outputs/live}
if [ -f "$OUT/status.json" ]; then
  echo "[识别状态] $OUT/status.json"
  cat "$OUT/status.json"
  echo
else
  echo "[识别状态] 还没有 $OUT/status.json"
fi

echo "[最近 5 条结果]"
tail -5 "$OUT/analysis.log" 2>/dev/null || echo "  暂无"
echo "[资源]"
free -m | head -2
df -h / | tail -1
