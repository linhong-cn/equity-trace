# 个股投研报告生成器（港股 / A 股）

> 本机单人、Docker 部署的投研报告生成器：输入公司名或代码，输出一份**单文件 HTML**（内联 CSS + SVG，无 CDN）的 12 章研报。数字全部由 Python 确定性计算，**LLM 只写文字归因，不算数、不给买卖建议**。

## 核心特性

- **数据可信**：财报三表以 AkShare 东方财富为计算源，yfinance 并列校验；双源差异分为通过 / 失败 / 缺失 / 不可比，缺失字段显式标注，不填 0、不估算。
- **可复核**：每份报告生成 `run_id` 与原始快照 SHA-256，关键数字落为 Fact / Calculation / Claim 三类证据，写入 `.cache/evidence/<run_id>.json`；01 章交互式证据抽屉支持分类筛选、关键词搜索与一键复制 JSON，Web 端支持直接导出证据 JSON。
- **A/H 双市场**：自动识别港股（HKD）与 A 股（CNY），两地上市默认 A 股；TTM 口径按市场分别推导，不做跨币种硬折算。
- **单文件 HTML 与交互**：下载即得，内联 CSS 与 SVG 图表；内置吸顶章节导航条、滚轮缩放/拖拽/十字准星图表、可折叠无障碍数据表；打印 / PDF 强制白底深字、卡片不跨页并自动隐藏交互控件。
- **LLM 只写文字**：可选 Ollama / DeepSeek / OpenAI 兼容后端；Prompt 只传文字化事实，输出含数字或建议词即回退确定性模板并写审计。
- **历史时点**：`--as-of YYYY-MM-DD`（Web 页面提供日期选择器）裁剪未来数据；因数据源无真实公告披露日，报告会显式标注这一边界并隐藏估值结论，不冒充严格 PIT。
- **Web 工作台与对比**：任务制 8 阶段真实进度、会话历史记录切换、任意两份报告（跨时点或跨标的）15 项核心指标并排对比，以及结构化指标摘要复制。
- **离线自检**：`--self-test` 用真实快照跑 30 项回归，不依赖网络。

## 界面与报告预览

### 本地 Web 工作台
支持市场/行情源切换、历史时点 `as_of` 回溯、会话历史记录切换、任意两份报告 15 项指标并排对比，以及 HTML / 证据链 JSON / PDF 导出。

![Web 工作台预览](docs/images/web_ui.png)

### 单文件 HTML 研报（深色 / 浅色主题）
内置吸顶章节导航条、交互式 SVG 图表（滚轮缩放、拖拽、十字准星、可折叠数据表）、01 章交互式证据检查器与 06 章估值敏感性矩阵。

| 深色主题 | 浅色主题 |
| :--: | :--: |
| ![深色主题研报](docs/images/report_dark.png) | ![浅色主题研报](docs/images/report_light.png) |

### 样本报告（开箱即看）
- [演示公司研报 · 深色主题](samples/demo_company_dark.html)
- [演示公司研报 · 浅色主题](samples/demo_company_light.html)

## 快速开始

### 1. 命令行（CLI）

```bash
# 港股：泡泡玛特 09992
python3 research_full.py --ticker 09992 --html report_hk.html

# A 股：贵州茅台 600519（6 位代码自动判为 A 股）
python3 research_full.py --ticker 600519 --market cn --html report_cn.html

# 演示模式
python3 research_full.py --demo --html report_demo.html

# 其他常用：浅色主题 / 强制重采 / 导出 JSON / 历史时点 / 自检
python3 research_full.py --ticker 00700 --theme light --html report_light.html
python3 research_full.py --ticker 09992 --no-cache --json data.json
python3 research_full.py --ticker 600519 --as-of 2026-01-01 --html asof.html
python3 research_full.py --self-test
```

完整参数见 `python3 research_full.py --help`：`--ticker`、`--market {auto,hk,cn}`、`--quote-source {auto,sina,em,yfinance}`、`--days`（默认 500）、`--demo`、`--html`、`--json`、`--no-cache`、`--as-of`、`--theme {dark,light,random}`、`--self-test`、`--record-fixture`，以及 `--llm`、`--llm-backend {auto,ollama,deepseek,openai}`、`--llm-model`、`--llm-api-key`、`--llm-base-url`、`--llm-timeout`。未指定输出路径时 HTML 直接打到标准输出。

### 2. 本机 Web

```bash
python3 -m pip install -r requirements.txt   # 已装可跳过
python3 web_app.py                            # 默认 127.0.0.1:8765
```

浏览器打开 <http://127.0.0.1:8765>。可加 `--port 8888 --host 0.0.0.0`；默认只监听回环地址，暴露到局域网前请自行加认证。

### 3. Docker

```bash
./docker-start.sh     # 构建 + 后台启动 + 等待 /health 通过
./docker-stop.sh      # 停止并移除容器（保留 ./.cache）
./docker-logs.sh      # 跟踪日志
```

服务地址 <http://127.0.0.1:8765>。详见 [Docker 部署与运维](docs/DOCKER.md)。

## 报告章节导览

| 章节 | 看点 |
| :-- | :-- |
| 00 核心结论 | 一句话结论、研究摘要、目标价分位、预期缺口 |
| 01 数据边界与双源校验 | 口径声明、双源差异状态、数据完整度门禁、TTM 逐字段口径、证据链哈希 |
| 02 业务结构与五年趋势 | 五年收入 / 净利 / 毛利率 SVG 与年度明细 |
| 03 财务质量透视（TTM） | 毛利率、净利率、ROE、现金转化，与 Yahoo 对账 |
| 04 预期缺口专题 | 一致预期 vs 已披露中期、隐含下半期、剪刀差 |
| **04b 预期修正雷达** | 研报日期序列 × 同期股价：EPS / 目标均价修正、离散度演化、评级极性迁移、五类象限判定；样本不足显式降级 |
| 05 营运资本拆解 | 存货 / 应收 / 应付周转天数、现金转换周期 |
| 06 估值矩阵与券商共识 | 方法选择理由、多口径 PE、**EPS × PE 估值敏感性矩阵**、动态预测期、目标价三档、机构×财年去重评级、同花顺一致预期、券商 DPS 预测观察卡 |
| 07 最新业绩快照 | 中期三表关键科目，与年度分列不混算 |
| 08 技术面与风险面板 | **近 120 日量价 + SMA20 趋势图**、均线压制、52 周分位、最大回撤、单日 VaR/CVaR、Beta、股息率 |
| 09 参考区间推导 | C / B / A 三档（C < B < A），过滤高于现价的买入锚 |
| 10 跟踪观察清单 | 可验证的后续观察项 |
| 11 审计备忘 | 探测驱动的缺失、偏差、降级与口径说明 |
| **证据抽屉** | 01 章内默认折叠的 Fact / Calculation / Claim 交互式检查器（支持筛选、搜索、复制 JSON），打印自动隐藏 |

## 数据来源

| 来源 | 用途 | 说明 |
| :-- | :-- | :-- |
| AkShare · 东方财富财报 | 港股长表 / A 股宽表三表 | 计算主源；金额统一「元 → 百万元」，EPS 保留元 |
| AkShare · 东方财富行情 | 港股 / A 股前复权日线 | push2 接口有 IP 限流，触发时自动降级并在报告中标注 |
| 新浪财经（`stock_zh_a_hist_sina`） | A 股前复权日线 | A 股默认行情链首选，可用 `--quote-source sina` 强制 |
| yfinance | 公司信息、一致预期、目标价、估值对账、港股行情兜底 | `trailingEps` 已是交易币种，不重复乘汇率；对账差异写审计 |
| 经济通（`stock_hk_profit_forecast_et`） | 港股券商预测 | EPS 单位「分」→ 元，按更新日期倒序，供 04b 雷达 |
| 同花顺（`stock_profit_forecast_ths`） | A 股一致预期汇总 | 按年度展示机构数与最小 / 均值 / 最大 EPS |
| 东方财富研报（`stock_research_report_em`） | 券商研报日期、评级、EPS | A 股接口不给目标价，显示「—」并写审计 |

字段映射使用显式中文映射表，映射不上的科目一律进缺失审计。详细口径见 [数据源与计算口径](docs/DATA_SOURCES.md)。

## 方法论出处与致谢

本项目**只借鉴思想，未复制下列项目的代码**。

### 直接对标（投研报告 / 研究 Agent）

| 项目 | 借鉴的思想 | 链接 |
| :-- | :-- | :-- |
| FinRobot | 计算与叙述彻底分离、纯 Python 金融算子、provenance、输出契约门禁 | [GitHub](https://github.com/AI4Finance-Foundation/FinRobot) |
| TradingAgents | 每个数字带来源编号；来源清单含工具、查询、数据源与日期 | [GitHub](https://github.com/TauricResearch/TradingAgents) · [使用文档](https://github.com/TauricResearch/TradingAgents/blob/main/docs/usage.md) |
| Vibe Research | `evidence.json` / `calculations.json` / `conflicts.json` / `manifest.json` 的分层证据结构 → 本项目的 Fact / Calculation / Claim 与快照哈希 | [GitHub](https://github.com/simonlin1212/Vibe-Research) |
| Equity Research Agent (ERA) | AsOf 时点隔离、claim auditing、未验证声明显式保留 | [GitHub](https://github.com/Michae1Park/equity-research-agent) |
| FinRpt | 研报生成的评测意识；本项目不照搬文本相似度指标，而以数字准确性与来源可追溯为目标 | [GitHub](https://github.com/jinsong8/FinRpt) · [论文](https://arxiv.org/abs/2511.07322) |
| FinSight AI | 快照哈希绑定报告、Evidence Trace、确定性降级；原链接 2026-12-01 访问返回 404，**仅作历史设计参考** | [历史仓库](https://github.com/juanjuandog/FinSight-AI) |

### 能力与工程参考

| 项目 | 借鉴的思想 | 链接 |
| :-- | :-- | :-- |
| OpenBB | 统一数据访问入口、数据层与展示层解耦、provider 目录 | [GitHub](https://github.com/OpenBB-finance/OpenBB) |
| Qlib | PIT 数据库、报告日与日历偏移归一化 → 本项目的简化 `as_of` | [GitHub](https://github.com/microsoft/qlib) |
| Backtrader / Freqtrade | 指标、回测与风险工程经验；本项目不引入交易系统 | [Backtrader](https://github.com/mementum/backtrader) · [Freqtrade](https://github.com/freqtrade/freqtrade) |
| LangGraph / LlamaIndex | 阶段状态与失败恢复、文档结构化抽取的思想；当前未引入框架与 RAG | [LangGraph](https://github.com/langchain-ai/langgraph) · [LlamaIndex](https://github.com/run-llama/llama_index) |

同时致谢 AkShare、yfinance、新浪财经、东方财富、经济通、同花顺等数据接口提供方。

## 开源协议与重要声明

- **开源协议**：本项目代码采用 [MIT License](LICENSE) 开源，仅供**个人学习与研究使用**。
- **仅供研究**：所有输出为研究性推演，不构成投资建议，不含买卖指令或确定性操作建议；`as_of` 历史时点报告不可作为当前估值结论。
2. **LLM 密钥安全**：密钥只随本次请求进入本地服务内存，不写入报告、缓存或浏览器 `localStorage`。CLI 的 `--llm-api-key` 会留在 shell 历史中，建议改用环境变量或页面输入；本地 `.env` 已加入 `.dockerignore`，不进镜像。
3. **数据授权**：AkShare / yfinance 的**软件许可**与东方财富、Yahoo 等**数据源使用条款**是两回事；代码许可不代表数据可自由再分发，商用或再分发前请分别确认。
4. **已知边界**：分部 / 区域收入、港股沽空与南向持仓、SSSG、逐笔增减持、A 股目标价与 DPS 等字段接口不可得，报告保持「未覆盖 / —」并写入审计，不做估算。

## 文档导航

- [快速开始](docs/QUICKSTART.md) — 三种启动方式、主题切换、市场与行情源选择
- [功能说明](docs/FEATURES.md) — 12 章结构、04b 预期修正雷达、证据链、自检与回归
- [数据源与计算口径](docs/DATA_SOURCES.md) — 双源校验、TTM 滚动、字段映射、缺失边界
- [Docker 部署与运维](docs/DOCKER.md) — 构建 / 启停 / 日志 / 缓存 / 端口 / 环境变量
- [常见问题](docs/FAQ.md) — 限流、指标缺失、缓存、打印等排障

---

## 关于作者

- **B站**：[深圳砖工](https://space.bilibili.com/1064646720)
- **知乎**：[深圳砖工](https://www.zhihu.com/people/szbrickworker)
- **微信公众号**：深圳砖工（`sz_brickwork`）
- **GitHub**：[Brick Worker](https://github.com/linhong-cn)
