#!/bin/bash
# 一键启动「在线视频流识别」
#   bash start_live.sh
# 可用环境变量覆盖：
#   SOURCE=rtsp://...  IR_SOURCE=rtsp://...  EVERY=5  OUT=outputs/live
#   FEISHU_WEBHOOK=...   PUSH_URL=...
# 摄像机地址放在 cam.env（600 权限）里，避免明文密码进命令行/仓库：
#   CAM_URL="rtsp://user:pass@host:554/cam/realmonitor?channel=1&subtype=1"
#   CAM_IR_URL=""      # 留空 = 订阅后台本机的热成像 MJPEG（需 PIG_INGEST_KEY）
set -u
cd "$(dirname "$0")" || exit 1

if [ -f cam.env ]; then
  set -a
  . ./cam.env
  set +a
fi

SOURCE=${SOURCE:-${CAM_URL:-rtsp://192.168.4.142:8554/cam_ch1}}
IR_SOURCE=${IR_SOURCE:-${CAM_IR_URL:-}}
# 热成像默认订阅后台已经拉好的那一路 MJPEG：这台双光机的热成像通道只吃一路会话，
# 页面和 AI 各拉一次会互相抢，结果是两边都黑屏。要直连就显式填 CAM_IR_URL。
if [ -z "$IR_SOURCE" ] && [ -n "${PIG_INGEST_KEY:-}" ]; then
  IR_SOURCE="http://127.0.0.1:${API_PORT:-8090}/api/live/stream-thermal.mjpg?key=$PIG_INGEST_KEY"
fi
OUT=${OUT:-outputs/live}
# 这台双光机同一路码流只允许一个会话：页面和 AI 各拉一次会互相挤掉。
# 所以 AI 默认订阅 pigapi 已经拉好的 MJPEG（页面也看这一路），单会话共用。
SOURCE_LABEL=${SOURCE_LABEL:-${CAM_URL:-$SOURCE}}
if [ -z "${AI_SOURCE:-}" ] && [ -n "${PIG_INGEST_KEY:-}" ]; then
  AI_SOURCE="http://127.0.0.1:${API_PORT:-8090}/api/live/stream.mjpg?key=$PIG_INGEST_KEY"
fi
SOURCE=${AI_SOURCE:-$SOURCE}

EVERY=${EVERY:-5}
PIDF=live.pid
mkdir -p logs "$OUT"

# MinIO 凭据放在 minio.env 里（600 权限），set -a 让变量自动进入子进程环境，
# 这样密钥不会出现在 ps 的命令行里。文件不存在就自动降级为"只落本地"。
if [ -f minio.env ]; then
  set -a
  . ./minio.env
  set +a
  echo "[live] 已加载 minio.env  endpoint=${MINIO_ENDPOINT:-未设置}"
fi

if [ -f "$PIDF" ] && kill -0 "$(cat "$PIDF")" 2>/dev/null; then
  echo "[live] 已在运行，pid=$(cat "$PIDF")。要重启先执行 bash stop_live.sh"
  exit 1
fi

if ! curl -s -m 3 http://127.0.0.1:8000/healthz >/dev/null 2>&1; then
  echo "[live] 推理服务 127.0.0.1:8000 没响应，先执行 bash start_vl.sh"
  exit 1
fi

# 拉不到流不阻塞启动：脚本内部会退避重连，正好适合"先开脚本、后开摄像头"的场景。
# 外面再套一层 supervisor：这台盒子内存紧，流水线偶发被拖死/被 OOM 杀掉时
# 3 秒后原地重启，帧号从 images/ 续上，不会重头再来。
# 默认把结果推进本机 pigapi：没有它流水线只在本地写文件/日志，页面永远收不到数据。
API_PORT=${API_PORT:-8090}
PUSH_URL=${PUSH_URL:-"http://127.0.0.1:${API_PORT}/api/ingest${PIG_INGEST_KEY:+?key=$PIG_INGEST_KEY}"}

# 飞书告警 webhook：优先环境变量，其次 smart-farrowing/feishu.env（FEISHU_WEBHOOK 逗号分隔可多个群）
if [ -z "${FEISHU_WEBHOOK:-}" ] && [ -f /home/edge/smart-farrowing/feishu.env ]; then
  FEISHU_WEBHOOK=$(grep -E '^FEISHU_WEBHOOK=' /home/edge/smart-farrowing/feishu.env | head -1 | cut -d= -f2- | tr -d '"' | tr -d "'" | tr -d '\r')
fi

ARGS=(--source "$SOURCE" \
      --source-label "$SOURCE_LABEL" \
      --source-thermal "$IR_SOURCE" \
      --out-dir "$OUT" \
      --every-sec "$EVERY" \
      --prompt compact \
      --feishu-webhook "$FEISHU_WEBHOOK" \
      --push-url "$PUSH_URL")


nohup bash -c '
  child=""
  trap "[ -n \"$child\" ] && kill $child 2>/dev/null; exit 0" TERM INT
  while :; do
    ./venv/bin/python qwen3vl_stream/stream_analyze.py "$@" &
    child=$!
    wait $child; rc=$?
    echo "[live] 流水线退出 rc=$rc，3 秒后自动重启（断点续跑）"
    sleep 3
  done
' _ "${ARGS[@]}" >> logs/live.log 2>&1 &
echo $! > "$PIDF"
sleep 2
echo "[live] 已启动 pid=$(cat "$PIDF")"
# 地址里带摄像机密码，回显时遮掉，免得日志/截图泄密
mask() { echo "$1" | sed -E 's#//([^:@/]+):[^@/]+@#//\1:***@#'; }
echo "       source = $(mask "$SOURCE")"
echo "       ir     = $(mask "${IR_SOURCE:-自动按 channel=2 推导}")"
echo "       out    = $OUT   (每 ${EVERY}s 抽一帧)"
echo "       日志   = logs/live.log"
echo "       查看   = bash status_live.sh"
