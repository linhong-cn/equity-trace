#!/usr/bin/env bash
# 构建并启动 Docker 服务，等待健康检查通过。
set -euo pipefail
cd "$(dirname "$0")"

PORT="${PORT:-8765}"
echo "==> 构建并启动容器（端口 ${PORT}）..."
docker compose up -d --build

echo "==> 等待服务就绪..."
for i in $(seq 1 60); do
  if curl -fsS "http://127.0.0.1:${PORT}/health" >/dev/null 2>&1; then
    echo "服务已就绪：http://127.0.0.1:${PORT}"
    echo "停止服务：./docker-stop.sh"
    exit 0
  fi
  sleep 1
done

echo "服务未在 60 秒内就绪，请查看日志：./docker-logs.sh" >&2
exit 1
