#!/usr/bin/env bash
# 停止并移除容器；不会删除 .cache 数据缓存。
set -euo pipefail
cd "$(dirname "$0")"
echo "==> 停止服务..."
docker compose down
echo "服务已停止。缓存保留在 ./.cache"
