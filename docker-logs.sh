#!/usr/bin/env bash
# 实时查看容器日志（Ctrl+C 退出，不会停止服务）。
set -euo pipefail
cd "$(dirname "$0")"
exec docker compose logs -f research-report
