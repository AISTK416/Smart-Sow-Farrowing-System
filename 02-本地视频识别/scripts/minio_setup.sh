#!/bin/bash
# MinIO 一次性初始化（幂等，可重复执行）
#   - 建目录 bin/ data/ logs/
#   - 生成服务端凭据 minio.env (600)
#   - 生成推理端读取的 ~/qwen3vl/minio.env
#   - 校验二进制可执行
set -eu
cd "$(dirname "$0")"
ROOT=$(pwd)

mkdir -p bin data logs

if [ ! -s minio.env ]; then
  umask 077
  cat > minio.env <<'ENVEOF'
# ---- MinIO 服务端 ----
MINIO_ROOT_USER=pigadmin
MINIO_ROOT_PASSWORD=CHANGE_ME_MINIO_PASSWORD
# ---- 推理端上传用（与上面保持一致）----
MINIO_ENDPOINT=127.0.0.1:9000
MINIO_ACCESS_KEY=pigadmin
MINIO_SECRET_KEY=CHANGE_ME_MINIO_PASSWORD
MINIO_BUCKET=pigcam
ENVEOF
fi
chmod 600 minio.env

chmod +x bin/minio start_minio.sh stop_minio.sh status_minio.sh 2>/dev/null || true

# 推理端读取的凭据文件：不含 ROOT_* 服务端口令，只给客户端三要素
QL_ENV="$HOME/qwen3vl/minio.env"
if [ -d "$HOME/qwen3vl" ]; then
  if [ ! -s "$QL_ENV" ]; then
    umask 077
    { echo "# 抽帧图片上传用，由 minio/minio_setup.sh 生成"
      echo "MINIO_ENDPOINT=127.0.0.1:9000"
      echo "MINIO_ACCESS_KEY=$(grep '^MINIO_ACCESS_KEY=' minio.env | cut -d= -f2)"
      echo "MINIO_SECRET_KEY=$(grep '^MINIO_SECRET_KEY=' minio.env | cut -d= -f2)"
      echo "MINIO_BUCKET=$(grep '^MINIO_BUCKET=' minio.env | cut -d= -f2)"
    } > "$QL_ENV"
  fi
  chmod 600 "$QL_ENV"
fi

echo "[setup] 目录   $ROOT"
echo "[setup] 数据   $(du -sh data 2>/dev/null | cut -f1)   磁盘剩余 $(df -h . | awk 'NR==2{print $4}')"
echo "[setup] 凭据   $ROOT/minio.env (600)"
echo "[setup] 客户端 ${QL_ENV}"
echo "[setup] 下一步 bash start_minio.sh"
