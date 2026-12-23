#!/usr/bin/env bash
# 备份 /data 卷到宿主机目录，保留最近 7 份
set -euo pipefail

BACKUP_DIR="${BACKUP_DIR:-/opt/prizm-backups}"
RETENTION="${RETENTION:-7}"
STAMP="$(date +%Y%m%d-%H%M%S)"

mkdir -p "$BACKUP_DIR"
docker run --rm \
  -v prizm-data:/data:ro \
  -v "$BACKUP_DIR:/backup" \
  python:3.11-slim \
  tar czf "/backup/prizm-data-${STAMP}.tar.gz" -C /data .
ls -1t "$BACKUP_DIR"/prizm-data-*.tar.gz | tail -n +$((RETENTION + 1)) | xargs -r rm -f
echo "backup done: $BACKUP_DIR/prizm-data-${STAMP}.tar.gz"
