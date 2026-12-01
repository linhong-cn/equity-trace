# Docker 部署与运维

## 前置条件

- Docker 24+ 与 Docker Compose v2（`docker compose version` 可验证）；
- 容器需要访问公网（AkShare、yfinance 数据源）；离线自检不依赖公网。

## 启动 / 停止

```bash
./docker-start.sh        # 构建 + 启动 + 等待 /health 通过（最多 60 秒）
./docker-stop.sh         # 停止并移除容器，保留 ./.cache
./docker-logs.sh         # 跟踪日志，Ctrl+C 退出但不停服务
```

等价的原生命令：

```bash
docker compose up -d --build
docker compose down
docker compose logs -f research-report
```

服务地址：<http://127.0.0.1:8765>；健康检查：<http://127.0.0.1:8765/health> 返回 `{"ok":true}`。

## 配置

| 项 | 默认值 | 修改方式 |
| :-- | :-- | :-- |
| 宿主端口 | 8765 | `PORT=8888 ./docker-start.sh`（映射 `8888:8765`） |
| 容器内端口 | 8765 | 固定，无需改 |
| 时区 | Asia/Shanghai | 镜像内 `ENV TZ`；compose 亦注入 |
| 缓存目录 | `./.cache:/app/.cache` | 改 `docker-compose.yml` 的 volumes |
| LLM 密钥 | 本地 `.env` | DeepSeek 默认 Key 保存在项目根目录 `.env`（已加入 `.dockerignore`，不会进镜像）；compose 通过 `${DEEPSEEK_API_KEY:-}` 注入容器。修改 `.env` 后需 `./docker-start.sh` 重建容器才生效。OpenAI 可同样配置 `OPENAI_API_KEY`；页面输入优先级更高 |

镜像内已安装 `ca-certificates`、`tzdata`、`fonts-noto-cjk`（避免中文打印出现方框），Python 依赖版本见 `requirements.txt`：yfinance 1.8.0、akshare 1.20.70。

## 数据与持久化

- 6 小时数据缓存保存在宿主 `./.cache`，**容器重建不会丢失**。已实测：强制刷新约 20 秒，容器重建后命中缓存约 0.3 秒。
- 页面勾选「强制刷新」或命令行加 `--no-cache` 会忽略缓存重新采集。
- `fixtures/09992_snapshot.json` 被复制进镜像，容器内可直接跑离线自检：

```bash
docker exec hk-research-report python3 research_full.py --self-test
# 预期：15/15 项自检通过
```

## 运维检查

```bash
docker ps --filter name=hk-research-report     # 状态应为 Up (healthy)
docker stats hk-research-report                # 资源占用
docker compose images                          # 镜像版本
```

## 常见问题

**端口被占用**：`PORT=8888 ./docker-start.sh`，然后访问 <http://127.0.0.1:8888>。

**改了 Python 代码但页面没变**：镜像里是构建时的代码快照，重新执行 `./docker-start.sh` 会重建镜像。主题、缓存这类前端偏好不受影响。

**容器里生成很慢或报行情失败**：东方财富 push2 行情有 IP 限流，程序会自动降级 yfinance 并在报告中标注；财报接口不受影响。等待 5–40 分钟或换网络后恢复。

**完全离线运行**：容器可启动，演示模式（`{"company":"腾讯","demo":true}`）和离线自检都能跑；真实模式需要公网。
