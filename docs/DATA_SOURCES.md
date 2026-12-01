# 数据源与计算口径

## 数据源清单

| 用途 | 来源 | 说明 |
| :-- | :-- | :-- |
| 年度/中期三表 | AkShare `stock_financial_hk_report_em` | 东财港股财报，金额单位为**元**，代码内转「百万元」；最新年度 2025 完整可用 |
| 行情日线 | AkShare 港股前复权（`stock_hk_hist_em`，兼容旧名） | 有 IP 限流；失败自动降级 yfinance，并在溯源卡与审计中标注 |
| 公司信息/一致预期 | yfinance `info`、`earnings_estimate` | `trailingEps` 已是交易币种（HKD），不可再乘汇率；`earnings_estimate` 为 CNY |
| 券商预测 | AkShare `stock_hk_profit_forecast_et` | EPS 单位为**分**，代码内除 100；按更新日期倒序展示 |
| 估值校验 | yfinance `grossMargins` / `netMargins` / `returnOnEquity` | 仅用于自动对账，差异 >2% 写审计，>10% 以校验角标出现 |

字段映射使用显式中文映射表（`AK_MAP` / `AK_EPS_FIELDS` / `AK_OUTFLOW_FIELDS`）。**映射不上的科目一律进缺失审计，绝不填 0。**

## 核心口径

- **TTM 滚动**：`最新年度 − 上年同期累计期 + 本期累计期`。逐字段记录 `basis/period/formula/reason`；滚动组件缺失时该字段保持缺失，不回退年度值。示例（09992）：收入 404.17 亿、净利 132.40 亿、毛利率 71.68%。
- **存量项**：取最新中期末（如 2026-06-30 存货 61.0 亿）。
- **ROE**：TTM 净利 ÷ 期初期末平均权益，期初取「上年同期中期末」（2025-06-30），而非上年年末。
- **币种**：按 `financialCurrency → currency` 动态选择 Yahoo 汇率对（如 `CNYHKD=X`、`USDHKD=X`），汇率缺失则跳过锚点，不再写死 CNY/HKD。
- **来源追踪**：行情适配器显式返回 `actual_source/failure_reason/adjust_mode/fetched_at`；报告显示真实来源，不从审计标题猜测。缓存 v2 加入市场、行情源与 schema 版本，并改为原子写。
- **价格区间**：C 深度价值（最低） < B 基准 < A 激进（最高）；高于现价的锚点会被过滤并写审计。

## 口径自证

09992 实测自算与 Yahoo TTM 高度吻合：

| 指标 | 自算 | Yahoo |
| :-- | :-- | :-- |
| 毛利率 | 0.7168 | 0.71677 |
| 净利率 | 0.32758 | 0.32758 |
| ROE | 71.10% | 71.22% |

双源重叠年度（2024-12-31）7 项核心指标差异均 <5%；yfinance 最新有效年度止于 2024，AkShare 已含 2025，故计算口径取 AkShare。

## 已知不可得维度

以下字段接口确实没有返回，报告中保持「未覆盖」标注，**不做估算**：

- 分部收入 / 区域收入拆分；
- 港股沽空数据与南向持仓；
- 同店销售 SSSG / 二手溢价；
- 回购与高管增减持逐笔明细（仅汇总可得）。

## 限流与降级

AkShare 东方财富 push2 行情接口有 IP 限流，触发时自动降级到 yfinance，报告溯源卡写明「yfinance 前复权日线（AkShare 本轮限流已降级）」，审计中记录 A01。限流通常 5 分钟后恢复，反复触发可能延长到 40 分钟；期间不要重复调用该行情接口。财报接口不受影响。

## A 股数据源与口径（新增）

### 采集链路

| 用途 | 接口 | 实测结果 |
| :-- | :-- | :-- |
| 三表 | `stock_profit_sheet_by_report_em` / `stock_balance_sheet_by_report_em` / `stock_cash_flow_sheet_by_report_em`（symbol=`SH600519` / `SZ300750`） | 104 期，年报 + Q1/H1/Q3，字段 203/319/254 列，金额单位「元」 |
| 行情 | `stock_zh_a_hist_sina(symbol='sh600519', adjust='qfq')` → 东财 `stock_zh_a_hist_em` → yfinance `600519.SS` | 默认链；新浪返回 6053 根前复权日线；东财 push2 限流时自动降级。Web「行情源」可强制 `sina`/`em`/`yfinance`，强制源失败不静默换源，CLI 用 `--quote-source` |
| info / 目标价 / 一致预期 | yfinance `600519.SS` | currency=CNY、financialCurrency=CNY，目标价三档齐全，`earnings_estimate` 可用 |
| 研报 | `stock_research_report_em(symbol='600519')` | 783 条，含机构、评级、日期、FY26/27/28 EPS 与 PE；无目标价 |
| 一致预期汇总 | `stock_profit_forecast_ths(symbol, '预测年报每股收益')` | 按年度给机构数与最小/均值/最大 EPS |

### 字段映射（显式表，映射不上进审计、绝不填 0）

- 利润：`TOTAL_OPERATE_INCOME`→收入，`OPERATE_COST`→成本，`PARENT_NETPROFIT`→归母净利，`BASIC_EPS`→EPS（元）
- 资产负债：`INVENTORY`→存货，`MONETARYFUNDS`→现金，`TOTAL_CURRENT_ASSETS`→流动资产，`TOTAL_CURRENT_LIAB`→流动负债，`TOTAL_PARENT_EQUITY`→归母权益，`TOTAL_EQUITY`→总权益，`ACCOUNTS_RECE/PAYABLE`→应收/应付；有息负债汇总短借、长借、债券、短融、租赁负债与一年内到期非流动负债
- 现金流：`NETCASH_OPERATE`→经营现金流，`CONSTRUCT_LONG_ASSET`→资本开支；原始正值统一规范为现金流出负值，`FCF = OCF + capex`
- 毛利：东财宽表无直接毛利字段，用 `收入 − 营业成本` 推导

金额统一「元 → 百万元」（÷1e6），EPS 保持「元」。

### TTM 口径

`TTM = FY2025 + 2026Q3 − 2025Q3`（累计口径相减），存量取 2026-09-30。贵州茅台实测：收入 1744.34 亿、归母净利 821.61 亿、毛利率 90.05%、ROE 31.11%。

### 自动对账（实测吻合）

| 指标 | 自算 | Yahoo | 偏差 |
| :-- | :-- | :-- | :-- |
| 毛利率 | 90.05% | 89.89% | 0.2% |
| 净利率 | 47.10% | 47.95% | 1.8% |
| 经营利润率 | 65.53% | 64.57% | 1.5% |
| ROE | 31.11% | 31.18% | 0.2% |
| PE | 22.30x | 22.37x | 0.3% |

东财与 yfinance 的 2025 年报重叠 7 项核心指标差异均为 0.00%。

### 已知边界

- A 股研报接口不给目标价，券商卡显示「研报未给目标价；见 EPS 均值」，目标价三档仍取 yfinance info。
- 融资融券与陆股通持股、分部/区域收入、SSSG/二手溢价无可用渠道，保持缺失标注。
- 长周期行业（基酒/地产/造船）存货周转可超 365 天，报告 05 章会提示需结合存货构成判断，不等同滞销。

## 历史时点（as_of）

CLI 的 `--as-of YYYY-MM-DD` 与 Web API 的 `as_of` 字段会裁剪未来财报期、日线和研报，并移除 yfinance 实时 info 与 `0y/+1y` 一致预期（接口无披露日字段，不能作为历史时点证据）。这是简化 PIT，目标是避免历史报告看到未来数据；它不替代完整逐笔公告日数据库，也不应作为当前估值结论。
