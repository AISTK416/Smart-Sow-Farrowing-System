#!/bin/bash
# 产房原始视频录制：从本机 mediamtx 拉主码流，按 10 分钟分段存 mp4，不转码（CPU 占用接近 0）
# 环境变量来自 recorder.env：RTSP_URL / REC_SEG_S / REC_MAX_BYTES
# 启停开关：data/recorder.stop 存在 = 暂停（网页「录像回放」里的开关写这个文件），删除 = 继续
set -u

DIR=/home/edge/smart-farrowing/recordings
STOP=/home/edge/smart-farrowing/data/recorder.stop
SEG=${REC_SEG_S:-600}
MAX=${REC_MAX_BYTES:-6442450944}      # 默认 6G 上限，超出删最旧的
CLEAN=/home/edge/smart-farrowing/scripts/clean_recordings.py
LOGF=/home/edge/smart-farrowing/logs/recorder.log

mkdir -p "$DIR"

cleanup() {
  [ -f "$CLEAN" ] && python3 "$CLEAN" "$DIR" "$MAX" >>"$LOGF" 2>&1
}

# 后台每小时清一次；录制中断时也会清
( while :; do sleep 1800; cleanup; done ) &

if [ -z "${RTSP_URL:-}" ]; then
  echo "[recorder] 没有配 RTSP_URL，退出" >&2
  exit 1
fi

# 日志对外可见，摄像机地址里的账号密码必须打码（ffmpeg 报错会把整条 URL 打出来）
MASK='s#//([^:@/]+):[^@/]+@#//\1:***@#g'

PAUSED_LOGGED=0
while :; do
  if [ -f "$STOP" ]; then
    if [ "$PAUSED_LOGGED" = 0 ]; then
      echo "[recorder] $(date '+%F %T') 录制已暂停（$STOP 存在），等待网页开启" >>"$LOGF"
      PAUSED_LOGGED=1
    fi
    sleep 2
    continue
  fi
  PAUSED_LOGGED=0
  /usr/bin/ffmpeg -hide_banner -loglevel warning -nostdin -rtsp_transport tcp \
    -i "$RTSP_URL" \
    -an -c copy -f segment -segment_format mp4 -segment_time "$SEG" \
    -reset_timestamps 1 -strftime 1 \
    "$DIR/%Y%m%d_%H%M%S.mp4" 2>&1 | sed -uE "$MASK" >>"$LOGF" &
  FPID=$!
  while kill -0 "$FPID" 2>/dev/null; do
    if [ -f "$STOP" ]; then
      echo "[recorder] $(date '+%F %T') 收到暂停开关，停止当前录制" >>"$LOGF"
      # 先找 recorder 的 ffmpeg 发 TERM（管道里 $! 是 sed，ffmpeg 是 sed 的父进程）
      pkill -TERM -f "ffmpeg .*$DIR" 2>/dev/null
      sleep 3
      pkill -KILL -f "ffmpeg .*$DIR" 2>/dev/null
      break
    fi
    sleep 2
  done
  wait "$FPID" 2>/dev/null
  rc=$?
  echo "[recorder] $(date '+%F %T') ffmpeg 退出 rc=$rc，5 秒后重连" >>"$LOGF"
  cleanup
  sleep 5
done
