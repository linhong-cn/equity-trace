# 港股 / A 股个股投研报告生成器

一套「输入公司名/代码 → 输出 12 章完整 HTML 研报」的本地工具，同时支持**港股**（HKD）与**中国 A 股**（CNY），提供命令行与本地 Web 两种用法，并已打包为 Docker 服务。

## 文档导航

| 文档 | 内容 |
| :-- | :-- |
| [快速开始](QUICKSTART.md) | 三种启动方式、第一份报告、主题切换、市场与行情源选择 |
| [Docker 部署与运维](DOCKER.md) | 构建/启动/停止/日志/缓存/端口/环境变量 |
| [功能说明](FEATURES.md) | 12 章结构、进度条、LLM 归因、打印导出 |
| [数据源与计算口径](DATA_SOURCES.md) | 港股/A 股双源校验、TTM 滚动、字段映射、缺失边界 |
| [常见问题](FAQ.md) | 限流、指标缺失、缓存、打印等排障 |
| [开源对标审核](OPEN_SOURCE_AUDIT_2026-12-01.md) | 开源项目调研、代码证据、P0–P3 改进路线图与验收标准 |

## 核心文件

| 文件 | 作用 |
| :-- | :-- |
| `phase1_quant_pipeline_v2.py` | 纯标准库量化管线：行情、技术指标、价格区间 |
| `research_full.py` | 数据层 + 12 章 HTML 渲染 + 自检 + CLI |
| `web_app.py` | 零依赖本地 Web 服务（任务制真实进度） |
| `fixtures/09992_snapshot.json` | 真实数据快照，供离线回归自检 |
| `requirements.txt` / `Dockerfile` / `docker-compose.yml` | 容器运行所需 |
| `docker-start.sh` / `docker-stop.sh` / `docker-logs.sh` | 服务启停脚本 |

## 一句话说明口径

财报以 **AkShare 东方财富**（港股长表 / A 股宽表）为计算源，yfinance 作并列校验与一致预期来源：

- **港股（HKD）**：TTM = 最新年度 − 上年同期 H1 + 本期 H1，存量取最新中期末。
- **A 股（CNY）**：TTM = 最新年度 − 上年同期 Q3 + 本期 Q3（Q3 优先，无则 H1），存量取最新季报期末；同币种不做汇率折算。

缺失字段显式标注、不填 0、不估算。所有输出为研究性推演，不构成投资建议。
