#!/usr/bin/env bash
# 清理过期会话、上传文件与 checkpoint（容器内调用独立清理入口）
set -euo pipefail

docker exec prizm python -m prizm.session.cleanup
