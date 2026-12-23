#!/bin/bash
# 以 root 执行：安装 MinIO systemd 服务并设为开机自启
set -e

# 停掉手动启动的实例
cd /home/edge/minio
if [ -f minio.pid ]; then
  OLD=$(cat minio.pid)
  kill "$OLD" 2>/dev/null || true
  rm -f minio.pid
fi
pkill -f 'minio server /home/edge/minio/data' 2>/dev/null || true
sleep 2

cp /home/edge/minio.service /etc/systemd/system/minio.service
chmod 644 /etc/systemd/system/minio.service
systemctl daemon-reload
systemctl enable minio.service
systemctl start minio.service
sleep 5

echo "=== enabled: $(systemctl is-enabled minio.service) ==="
echo "=== active:  $(systemctl is-active minio.service) ==="
echo "=== 健康检查 ==="
curl -s -o /dev/null -m 3 -w 'HTTP=%{http_code}\n' http://127.0.0.1:9000/minio/health/live
echo "=== 进程 ==="
systemctl show -p MainPID --value minio.service
