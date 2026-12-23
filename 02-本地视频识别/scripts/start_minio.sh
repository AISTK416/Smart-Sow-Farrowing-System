#!/bin/bash
# 启动 MinIO 单节点（后台常驻，SSH 断开不影响）
set -u
cd "$(dirname "$0")"
if [ ! -s minio.env ]; then
  echo "[minio] 缺少 minio.env，先执行 bash minio_setup.sh"
  exit 1
fi
set -a
. ./minio.env
set +a
mkdir -p data logs

if [ -f minio.pid ] && kill -0 "$(cat minio.pid)" 2>/dev/null; then
  echo "[minio] 已在运行 pid=$(cat minio.pid)"
  exit 0
fi
rm -f minio.pid

# setsid 让进程脱离当前 SSH 会话，退出登录也不会被带走
setsid ./bin/minio server ./data \
  --address ":9000" --console-address ":9001" \
  >> logs/minio.log 2>&1 < /dev/null &
echo $! > minio.pid

for _ in $(seq 1 15); do
  sleep 1
  if curl -sf -m 2 http://127.0.0.1:9000/minio/health/live >/dev/null 2>&1; then
    IP=$(hostname -I 2>/dev/null | awk '{print $1}')
    echo "[minio] 启动成功 pid=$(cat minio.pid)"
    echo "        API      http://${IP:-127.0.0.1}:9000"
    echo "        Console  http://${IP:-127.0.0.1}:9001"
    echo "        bucket   ${MINIO_BUCKET}   账号 ${MINIO_ROOT_USER}"
    exit 0
  fi
done

echo "[minio] 15s 内没起来，最近日志："
tail -25 logs/minio.log
exit 1
