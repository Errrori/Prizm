#!/usr/bin/env bash
# 构建并启动/重建 Prizm 容器（在仓库根目录执行）
set -euo pipefail

cd "$(dirname "$0")/.."
docker build -t prizm .
docker volume create prizm-data >/dev/null
docker rm -f prizm >/dev/null 2>&1 || true
docker run -d --name prizm --restart unless-stopped --memory=1200m \
  -p 127.0.0.1:8000:8000 --env-file .env -v prizm-data:/data \
  --read-only --tmpfs /tmp --cap-drop ALL --security-opt no-new-privileges prizm
docker ps --filter name=prizm
