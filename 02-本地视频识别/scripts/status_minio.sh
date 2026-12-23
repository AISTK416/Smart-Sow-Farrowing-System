#!/bin/bash
# 查看 MinIO 运行状态、数据占用、bucket 内对象数量
set -u
cd "$(dirname "$0")"
set -a
[ -f minio.env ] && . ./minio.env
set +a

if [ -f minio.pid ] && kill -0 "$(cat minio.pid)" 2>/dev/null; then
  echo "[minio] 进程     运行中 pid=$(cat minio.pid)"
else
  echo "[minio] 进程     未运行"
fi
if curl -sf -m 2 http://127.0.0.1:9000/minio/health/live >/dev/null 2>&1; then
  echo "        健康检查 OK"
else
  echo "        健康检查失败"
fi
echo "        数据     $(du -sh data 2>/dev/null | cut -f1)   磁盘剩余 $(df -h . | awk 'NR==2{print $4}')"

PY="$HOME/qwen3vl/venv/bin/python"
[ -x "$PY" ] || PY=python3
"$PY" - <<'PY'
import os
try:
    from minio import Minio
except Exception as e:
    print("  对象统计跳过（SDK 不可用）:", e)
    raise SystemExit

ep = os.environ.get("MINIO_ENDPOINT", "127.0.0.1:9000")
host = ep.split("://", 1)[-1].strip("/")
secure = ep.startswith("https")
c = Minio(host, access_key=os.environ.get("MINIO_ACCESS_KEY", ""),
          secret_key=os.environ.get("MINIO_SECRET_KEY", ""), secure=secure)
b = os.environ.get("MINIO_BUCKET", "pigcam")
try:
    if not c.bucket_exists(b):
        print(f"  bucket {b} 还不存在（等第一帧上传后自动创建）")
        raise SystemExit
    objs = list(c.list_objects(b, recursive=True))
    jpg = [o for o in objs if o.object_name.endswith(".jpg")]
    js = [o for o in objs if o.object_name.endswith(".json")]
    print(f"  bucket {b}: {len(jpg)} 张图 / {len(js)} 条结果")
    for o in objs[-6:]:
        print(f"    {o.object_name}   {o.size}B")
except Exception as e:
    print("  对象统计失败:", type(e).__name__, e)
PY
