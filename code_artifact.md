# 自动化公司投研分析报告系统：数据收集、复用架构与落地方案

本方案基于“多源数据抓取 + 确定性代码校验/计算 + LLM 结构化分析 + 前端可视化渲染”的四层解耦架构，支持从单一标的（如泡泡玛特 `09992.HK`）一键复用到全市场（港股/美股/A股）公司。

---

## 一、 数据收集方案（四层数据管道）

单一数据源必然存在缺失与口径冲突，系统需采用**多源互补 + 自动交叉校验**的数据采集管道：

| 数据层级 | 具体采集内容 | 推荐数据源 / 工具 | 自动化处理要点 |
| :--- | :--- | :--- | :--- |
| **1. 行情与技术面** | 历史日线（量价）、均线（SMA5/10/20/50/200）、布林带、RSI、20日波动率 | AkShare（含腾讯/东财接口）、Yahoo Finance (`yfinance`)、Polygon | 统一清洗为标准 OHLCV 时序表；使用 Python (`pandas`/`pandas-ta`) 本地计算所有技术指标，**严禁由 LLM 计算涨跌幅与均线**。 |
| **2. 财报与经营明细** | 利润表、资产负债表、现金流量表、**分部收入/利润**（国内 vs 海外、线上 vs 线下）、存货与减值附注 | 港交所披露易 (HKEXnews) / SEC EDGAR / 巨潮资讯 PDF + 标准化财务 API | 标准化三表走 API；**细分业务、存货减值、租赁负债等附注**需下载最新财报 PDF，通过目录定位切出关键页，用解析器（`Docling` / `MinerU`）提取为 Markdown 表格再喂给模型。 |
| **3. 卖方预期与估值** | 一致预期 EPS（FY26E/27E）、机构目标价区间、大行熊市/牛市预测、回购公告 | Yahoo Finance (`analysis` 模块)、SeekingAlpha、研报检索 API (`Tavily` / `Exa`) | 提取机构预测的最高/最低/中位数，由 Python 自动计算隐含 P/E 矩阵与汇率敏感性。 |
| **4. 替代数据与新闻** | 突发公告、高管动态、二手市场溢价、同店销售 (SSSG) | 新闻聚合 API、定向爬虫或垂直数据接口 | **接口受限或拿不到时，直接记录为 `null` 并写入“缺失清单”**，严禁主观编造。 |

---

## 二、 复用架构设计（从单公司到全市场）

将应用拆分为 4 个标准化可复用模块：

1. **数据清洗与校验引擎（Python 脚本层）**
   * **币种与口径对齐器**：自动识别“财报币种”（如 CNY）与“交易币种”（如 HKD），拉取实时汇率；若接口失败则触发备用公式（如 PB/BPS 反推）并记录警告。
   * **量化估值与收敛计算器**：将三档参考价位区间（区间 A/B/C）的推导逻辑（布林带下轨、SMA200 折价、历史极端跳空回撤、熊市 EPS × 目标 PE）封装为纯数学函数。
2. **行业分析模板（Prompt + Schema 层）**
   * **通用固定模块（跨行业复用）**：核心定性结论、数据边界校准、估值矩阵与敏感性、技术面量价复盘、三档价位推导与失效条件 (Falsification)、决策触发清单、数据审计备忘。
   * **行业动态插件（按赛道配置）**：通过 `industry_profiles/*.yaml` 动态注入分析维度：
     * 消费/潮玩：分渠道/分区域收入、存货周转天数、IP 生命周期、同店销售。
     * SaaS/互联网：ARR、NDR（净美元留存率）、获客成本 (CAC)、研发费用率。
     * 半导体/制造业：产能利用率、资本开支 (CapEx)、毛利率周期、应收账款周转。
3. **强制审计与防幻觉机制（Workflow 层）**
   * 维护全局 `AuditContext` 对象，接口返回空值、超时或财报未披露某指标时，自动追加审计记录而不中断流程。
   * 将 `AuditLog` 强制注入 System Prompt，约束模型严禁估算缺失维度，并在报告末尾独立渲染“审计备忘”章节。
4. **数据驱动的前端模板（UI 渲染层）**
   * 强制 LLM 按 Pydantic Schema 输出 JSON（Structured Outputs）。
   * 前端使用 Next.js + ECharts 映射固定组件库，通过动态路由（如 `/stock-reports/[ticker]`）一键渲染新公司报告，并配合 Playwright 导出样式 100% 一致的 PDF。

---

## 三、 技术栈与项目目录结构

### 推荐技术栈
* **后端与编排**：Python 3.11+、FastAPI、Pydantic v2、`asyncio`
* **采集与解析**：`akshare`、`yfinance`、`docling`（MIT 协议）或 `MinerU`、`Tavily`/`Exa`
* **量化计算**：`pandas`、`numpy`、`pandas-ta`
* **数据存储**：PostgreSQL（利用 `JSONB` 存储每期报告快照，支持历史版本对比）
* **前端与导出**：Next.js (App Router) + Tailwind CSS + ECharts + Playwright

### 目录结构
```text
invest-report-system/
├── backend/
│   ├── config/
│   │   └── industry_profiles/      # 行业分析插件（YAML）
│   │       ├── consumer_retail.yaml
│   │       ├── internet_saas.yaml
│   │       └── default.yaml
│   ├── collectors/                 # 1. 多源数据采集层
│   │   ├── base.py                 # AuditContext 实现
│   │   ├── market_data.py          # 腾讯/Yahoo 日线抓取
│   │   ├── financials.py           # 标准化三表抓取
│   │   ├── pdf_extractor.py        # 财报 PDF 目录定位 + 附注提取
│   │   └── consensus.py            # 卖方预期、目标价、新闻抓取
│   ├── quant/                      # 2. 确定性计算与校验层
│   │   ├── validator.py            # 币种对齐、汇率反推、多源纠偏
│   │   ├── technicals.py           # SMA/布林带/RSI/波动率/量能比
│   │   └── valuation.py            # P/E 矩阵、汇率敏感性、三档价位推导
│   ├── schemas/                    # 3. 前后端 & LLM 共享数据契约
│   │   └── report_schema.py
│   ├── synthesizer/                # 4. LLM 分析合成层
│   │   ├── prompts.py              # 分章节 Prompt
│   │   └── generator.py            # 并发生成各章节 JSON
│   └── pipeline.py                 # 总控入口
└── frontend/                       # 5. 纯数据驱动渲染层
    ├── app/stock-reports/[ticker]/page.tsx
    └── components/                 # 9 大标准可视化卡片与图表组件
```

---

## 四、 核心工程避坑指南

1. **职责硬隔离**：Python 负责所有加减乘除、均线、波动率、汇率换算和历史跌幅扫描并锁死 JSON；LLM 只负责文字归因、风险提炼、多空逻辑和触发清单。
2. **AuditLog 容错模式**：单个接口失败绝不抛出异常中断整个流水线，而是降级并写入 `AuditContext`。
3. **财报 PDF 精准切片**：先用 `pypdf` / `pdfplumber` 扫描目录页定位“分部资料”、“存货”、“租赁负债”等页码区间，只切出 10~20 页交给解析器转 Markdown，避免整本 200 页财报稀释上下文。
4. **分章节并发生成**：使用 `asyncio.gather` 将报告拆成 4~5 个独立异步任务并发生成，最后汇总顶层结论。

---

## 五、 GitHub 可参考的开源项目与工具

### 1. 多智能体投研架构（参考编排与审计设计）
* **`KylinMountain/TradingAgents-AShare`**：多智能体协作深度投研系统，包含多空辩论与风控博弈，适合参考多角色 Prompt 拆分与结论收敛逻辑。
* **`MarvekG/BestAITrader`**：主打投研、长期记忆、后验复盘与**可审计前端体验**，适合参考历史追踪与审计展示设计。
* **`DojoAgents`**：金融投研场景开源 Agent 框架，适合参考金融工具调用封装。

### 2. 财报 PDF 附注与表格解析（直接集成）
* **`docling-project/docling`**：**MIT 协议**，纯 CPU 运行轻量快速，支持 PDF 表格结构与 XBRL 财报解析，内置 MCP Server，适合商业化与快速原型。
* **`opendatalab/MinerU`**：对中英文混排（CJK）和复杂财报表格还原度极高（支持保留 HTML 表格结构），适合中文/港股财报深度解析（注意其为 AGPL-3.0 协议）。

### 3. 金融数据底座与量化计算（直接集成）
* **`akfamily/akshare`**：A股、港股（含腾讯/东财接口）及宏观数据最全的 Python 库。
* **`ranaroussi/yfinance`**：免费获取美股/港股行情、分析师一致预期与基础三表。
* **`OpenBB-finance/OpenBB`**：开源金融数据聚合平台，适合参考其多 Provider 统一封装架构。
* **`twopirllc/pandas-ta`**：纯 Python 技术指标计算库，易于部署。

---

## 六、 4 阶段开发路线图

* **Phase 1（跑通底座）**：完成 `market_data.py` + `technicals.py` + `valuation.py`，输入代码即可输出准确的量化指标与三档参考价位 JSON。
* **Phase 2（接入 LLM 与审计）**：定义 `report_schema.py` 与 `AuditContext`，接入大模型 Structured Outputs 输出完整报告 JSON。
* **Phase 3（前端大屏与 PDF）**：搭建 Next.js + Tailwind + ECharts 深色主题页面，接入 Playwright 实现一键导出 PDF。
* **Phase 4（泛化复用）**：接入 `docling` 财报 PDF 解析，完善 `industry_profiles/*.yaml`，扩展至多行业多市场测试。

---

## 七、 Phase 1 核心代码 (`phase1_quant_pipeline.py`)

### 依赖安装
```bash
pip install akshare yfinance pandas numpy pandas-ta pydantic
```

### 完整脚本
```python
import json
from datetime import datetime, timedelta
from typing import List, Dict, Any
import numpy as np
import pandas as pd
import pandas_ta as ta
import akshare as ak
import yfinance as yf
from pydantic import BaseModel


# ==========================================
# 1. 审计上下文（自动记录接口缺失与降级）
# ==========================================
class AuditItem(BaseModel):
    code: str
    title: str
    detail: str
    severity: str = "medium"  # high / medium / info


class AuditContext:
    def __init__(self):
        self.items: List[AuditItem] = []

    def add(self, title: str, detail: str, severity: str = "medium"):
        code = f"{len(self.items) + 1:02d}"
        self.items.append(AuditItem(code=code, title=title, detail=detail, severity=severity))


# ==========================================
# 2. 多源数据采集层 (AkShare + yfinance)
# ==========================================
def fetch_hk_daily_bars(hk_code: str, audit: AuditContext, days: int = 500) -> pd.DataFrame:
    """
    优先用 AkShare 拉取港股前复权日线；失败则自动降级至 yfinance 并写入审计日志。
    hk_code 示例: "09992"
    """
    end_date = datetime.now().strftime("%Y%m%d")
    start_date = (datetime.now() - timedelta(days=days)).strftime("%Y%m%d")

    try:
        df = ak.stock_hk_hist(
            symbol=hk_code,
            period="daily",
            start_date=start_date,
            end_date=end_date,
            adjust="qfq",
        )
        if df is None or df.empty:
            raise ValueError("AkShare 返回空数据")

        df = df.rename(columns={
            "日期": "date", "开盘": "open", "收盘": "close",
            "最高": "high", "最低": "low", "成交量": "volume"
        })
        df["date"] = pd.to_datetime(df["date"])
        df = df.sort_values("date").reset_index(drop=True)
        return df[["date", "open", "high", "low", "close", "volume"]]

    except Exception as e:
        audit.add(
            title="AkShare 港股日线接口异常，已降级至 yfinance",
            detail=f"报错信息: {str(e)}",
            severity="medium"
        )
        yf_ticker = f"{hk_code.lstrip('0').zfill(4)}.HK"
        df = yf.download(yf_ticker, period="2y", progress=False)
        if df.empty:
            audit.add("行情日线完全缺失", f"AkShare 与 yfinance 均无法获取 {yf_ticker}", severity="high")
            return pd.DataFrame()
        df = df.reset_index()
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = [c[0].lower() for c in df.columns]
        else:
            df.columns = [c.lower() for c in df.columns]
        return df[["date", "open", "high", "low", "close", "volume"]]


def fetch_consensus_and_fx(yf_ticker: str, audit: AuditContext) -> Dict[str, Any]:
    """
    拉取 yfinance 的卖方一致预期、目标价区间、基础估值与实时汇率
    """
    stock = yf.Ticker(yf_ticker)
    info = {}
    try:
        info = stock.info or {}
    except Exception as e:
        audit.add("Yahoo Finance 基础信息获取失败", str(e), severity="high")

    try:
        news = stock.news
        if not news:
            audit.add("个股新闻流为空", "Yahoo 返回 news 为空，需依赖第三方新闻检索补充", severity="info")
    except Exception:
        audit.add("个股新闻流接口受限", "无法从 Yahoo 获取新闻列表", severity="info")

    fx_rate = None
    try:
        fx_df = yf.download("CNYHKD=X", period="5d", progress=False)
        if not fx_df.empty:
            close_col = fx_df["Close"]
            fx_rate = float(close_col.iloc[-1].iloc[0] if isinstance(close_col, pd.DataFrame) else close_col.iloc[-1])
    except Exception as e:
        audit.add("CNY/HKD 实时汇率获取失败", f"原因: {e}，将采用默认参考汇率 1.09", severity="medium")

    if not fx_rate:
        fx_rate = 1.09

    return {
        "company_name": info.get("shortName", yf_ticker),
        "trailing_pe": info.get("trailingPE"),
        "forward_pe": info.get("forwardPE"),
        "trailing_eps": info.get("trailingEps"),
        "forward_eps": info.get("forwardEps"),
        "target_low_price": info.get("targetLowPrice"),
        "target_mean_price": info.get("targetMeanPrice"),
        "target_high_price": info.get("targetHighPrice"),
        "fx_cny_to_hkd": round(fx_rate, 5),
    }


# ==========================================
# 3. 确定性量化与技术面计算层
# ==========================================
def compute_technicals(df: pd.DataFrame) -> Dict[str, Any]:
    """
    计算均线、布林带(2σ/3σ)、RSI、20日年化波动率、量能结构及历史极端跳空
    """
    df = df.copy()
    df["pct_change"] = df["close"].pct_change()

    for length in [5, 10, 20, 50, 200]:
        df[f"sma{length}"] = ta.sma(df["close"], length=length)

    bb2 = ta.bbands(df["close"], length=20, std=2.0)
    bb3 = ta.bbands(df["close"], length=20, std=3.0)
    df["bb_lower_2s"] = bb2.iloc[:, 0]
    df["bb_lower_3s"] = bb3.iloc[:, 0]
    df["rsi14"] = ta.rsi(df["close"], length=14)

    vol_20d_daily = df["pct_change"].tail(20).std()
    vol_20d_annual = float(vol_20d_daily * np.sqrt(252))
    latest_close = float(df["close"].iloc[-1])
    one_sigma_20d_pct = float(vol_20d_daily * np.sqrt(20))
    one_sigma_20d_price = round(latest_close * one_sigma_20d_pct, 2)

    recent_20 = df.tail(20)
    down_vol = recent_20[recent_20["pct_change"] < 0]["volume"].mean()
    up_vol = recent_20[recent_20["pct_change"] > 0]["volume"].mean()
    down_up_vol_ratio = round(float(down_vol / up_vol), 2) if up_vol and not np.isnan(up_vol) else None

    worst_idx = df["pct_change"].idxmin()
    worst_row = df.loc[worst_idx]
    extreme_drop = {
        "date": worst_row["date"].strftime("%Y-%m-%d"),
        "drop_pct": round(float(worst_row["pct_change"] * 100), 2),
        "close_price": round(float(worst_row["close"]), 2),
    }

    latest = df.iloc[-1]
    recent_10_series = [
        {
            "date": row["date"].strftime("%m-%d"),
            "close": round(float(row["close"]), 2),
            "volume": int(row["volume"]),
            "pct_change": round(float(row["pct_change"] * 100), 2) if pd.notna(row["pct_change"]) else 0.0,
        }
        for _, row in df.tail(10).iterrows()
    ]

    return {
        "latest_date": latest["date"].strftime("%Y-%m-%d"),
        "latest_close": round(latest_close, 2),
        "period_low_ytd": round(float(df[df["date"].dt.year == latest["date"].year]["low"].min()), 2),
        "indicators": {
            "sma5": round(float(latest["sma5"]), 2),
            "sma10": round(float(latest["sma10"]), 2),
            "sma20": round(float(latest["sma20"]), 2),
            "sma50": round(float(latest["sma50"]), 2),
            "sma200": round(float(latest["sma200"]), 2),
            "bb_lower_2s": round(float(latest["bb_lower_2s"]), 2),
            "bb_lower_3s": round(float(latest["bb_lower_3s"]), 2),
            "rsi14": round(float(latest["rsi14"]), 2),
        },
        "volatility": {
            "annualized_20d_pct": round(vol_20d_annual * 100, 2),
            "one_sigma_20d_pct": round(one_sigma_20d_pct * 100, 2),
            "one_sigma_20d_price": one_sigma_20d_price,
        },
        "volume_structure": {
            "down_up_vol_ratio_20d": down_up_vol_ratio,
        },
        "extreme_drop_history": extreme_drop,
        "recent_10_series": recent_10_series,
    }


def derive_price_zones(tech: Dict[str, Any], consensus: Dict[str, Any], audit: AuditContext) -> List[Dict[str, Any]]:
    """
    基于技术锚点 + 估值锚点，纯数学推导三档参考价位区间 (A/B/C)
    """
    close = tech["latest_close"]
    ind = tech["indicators"]
    fwd_eps = consensus.get("forward_eps")
    target_low = consensus.get("target_low_price")

    if not fwd_eps:
        audit.add("前瞻一致预期 EPS 缺失", "无法计算基于 Forward EPS 的估值锚点，仅使用技术面推导", severity="high")

    zone_a_low = min(tech["period_low_ytd"], ind["bb_lower_2s"])
    zone_a_high = max(tech["period_low_ytd"], ind["bb_lower_2s"])

    b_anchors = [
        ("SMA200 × 70%", ind["sma200"] * 0.70),
        ("SMA50 × 80%", ind["sma50"] * 0.80),
        ("布林带 3σ 下轨", ind["bb_lower_3s"]),
    ]
    if fwd_eps:
        b_anchors.append(("12x 一致预期 EPS", fwd_eps * 12))

    b_vals = [v for _, v in b_anchors]
    zone_b_low, zone_b_high = round(min(b_vals), 2), round(max(b_vals), 2)

    c_anchors = [("SMA200 × 60%", ind["sma200"] * 0.60)]
    if target_low:
        c_anchors.append(("Yahoo 分析师最低目标价", target_low))
    if fwd_eps:
        c_anchors.append(("10x 一致预期 EPS", fwd_eps * 10))

    c_vals = [v for _, v in c_anchors]
    zone_c_low, zone_c_high = round(min(c_vals), 2), round(max(c_vals), 2)

    def build_zone(tier, label, low, high, anchors):
        mid = round((low + high) / 2, 2)
        dist_pct = round((mid / close - 1) * 100, 2)
        return {
            "tier": tier,
            "label": label,
            "range": [round(low, 2), round(high, 2)],
            "mid_price": mid,
            "distance_from_close_pct": dist_pct,
            "anchoring_models": [f"{k} = {round(v, 2)}" for k, v in anchors],
        }

    return [
        build_zone("A_aggressive", "区间 A · 激进档", zone_a_low, zone_a_high, [
            ("年内盘中低点", tech["period_low_ytd"]),
            ("布林带 2σ 下轨", ind["bb_lower_2s"]),
        ]),
        build_zone("B_base", "区间 B · 基准档（核心收敛）", zone_b_low, zone_b_high, b_anchors),
        build_zone("C_deep_value", "区间 C · 深度价值档", zone_c_low, zone_c_high, c_anchors),
    ]


# ==========================================
# 4. 主流水线入口
# ==========================================
def run_phase1_pipeline(hk_code: str = "09992") -> Dict[str, Any]:
    audit = AuditContext()
    yf_ticker = f"{hk_code.lstrip('0').zfill(4)}.HK"

    df = fetch_hk_daily_bars(hk_code, audit)
    if df.empty:
        return {"error": "无法获取日线数据", "audit_log": [a.model_dump() for a in audit.items]}

    consensus = fetch_consensus_and_fx(yf_ticker, audit)
    technicals = compute_technicals(df)
    price_zones = derive_price_zones(technicals, consensus, audit)

    return {
        "meta": {
            "ticker": yf_ticker,
            "company_name": consensus["company_name"],
            "generated_at": datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC"),
            "bars_verified": len(df),
        },
        "consensus_and_fx": consensus,
        "technicals": technicals,
        "price_zones": price_zones,
        "audit_log": [item.model_dump() for item in audit.items],
    }


if __name__ == "__main__":
    report_data = run_phase1_pipeline("09992")
    print(json.dumps(report_data, ensure_ascii=False, indent=2))
```

---

## 八、实施复核与 v2 修订

> v1 的架构分层是合理的，但第七节脚本存在若干会直接影响报告可信度的问题。修订版见同目录 `phase1_quant_pipeline_v2.py`（`--self-test` 可离线运行）。

| # | v1 问题 | 影响 | v2 处理 |
| :-- | :-- | :-- | :-- |
| 1 | 样本不足时 SMA200 / 布林带为 `NaN`，直接 `round()` | `json.dumps` 产出非法 JSON | 统一置 `None` 并写审计，自检强制 `allow_nan=False` |
| 2 | `fx_cny_to_hkd` 算了但从未用于 EPS / 目标价 | 币种口径与文档承诺不符，估值锚可能错 9% | 按 `financialCurrency → tradingCurrency` 换算；汇率缺失则跳过锚点，不再硬编码 1.09 |
| 3 | yfinance 回退用 `c[0].lower()` 猜列名 | 不同 yfinance 版本 MultiIndex 结构不同会 KeyError | 按列名探测展平列；日期/字段映射统一 |
| 4 | 无行级清洗与去重 | 坏行、重复交易日污染均线与波动率 | 行级 OHLC 校验、坏行隔离 + 审计、按日期去重排序 |
| 5 | B/C 区间直接取锚点 min/max，锚点分歧可达 180%+ | “核心收敛”是伪收敛，中位价失去意义 | 过滤无效锚点、计算分歧率、超阈值显式告警 |
| 6 | 档位顺序未校验 | A/B/C 可能倒挂（正确应为 **C < B < A**，C 是深度价值最低档） | 输出 `zone_order_valid` 与告警 |
| 7 | 12x/10x PE、70%/80%/60% 折价硬编码在函数体 | 改一个假设要改代码，无法做敏感性 | 抽为 `ZONE_CONFIG` 配置驱动 |
| 8 | 任一接口异常可中断整条流水线 | 与文档“AuditLog 容错”承诺冲突 | 采集层全量 try/except 降级；核心计算零第三方依赖，可离线自测 |

### 实测记录（2026-11-30）

**离线自检**：`python3 phase1_quant_pipeline_v2.py --self-test` → **10/10 通过**（代码映射、严格 JSON、指标可用性、C<B<A 顺序、币种换算、短样本降级、汇率缺失、高位锚点过滤、坏行隔离、HTML 渲染与转义）。`--demo` 三档中位价 36.83 / 35.25 / 29.83，审计为空。

**真实数据端到端**（`pip install yfinance`，AkShare 未装时自动降级）：

| 标的 | 有效日线 | 最新收盘 | 三档中位价 A/B/C | 顺序 | 关键审计 |
| :-- | --: | --: | :-- | :-- | :-- |
| 泡泡玛特 09992.HK | 339 | 139.90 HKD | 130.06 / 124.36 / 105.00 | 正常 | AkShare 未安装 |
| 腾讯控股 00700.HK | 339 | 359.20 HKD | 325.48 / 303.87 / 272.47 | 正常 | 3 个高于现价的锚点被过滤 |

**测试中额外发现并修复的两个 bug**：

1. 5 位港股代码未去前导 0，`09992` 被拼成 `09992.HK`（Yahoo 实际为 `9992.HK`），导致真实行情全部拉取失败；已加映射自检。
2. 腾讯的机构最低目标价 367.74 HKD 高于现价 359.20 HKD，却被当成“深度价值买入锚”，把 B 档中位价抬到 379 并造成档位倒挂；已改为过滤所有 `>= 现价` 的买入区间锚点并写审计。

非法代码用例 `--ticker NOT_A_CODE`：返回结构化 `error` + 审计日志，退出码 1，无 traceback。

---

## 九、HTML 报告输出

v2 内置 `render_html()`，把 `run_pipeline()` 的结果渲染为**单文件 HTML**：内联 CSS 与 SVG，不依赖任何 CDN 或前端构建，离线可直接打开/转发。

```bash
# 输入公司代码，直接输出 HTML 报告
python3 phase1_quant_pipeline_v2.py --ticker 09992 --html report_09992.html

# 离线样例（无需网络与依赖）
python3 phase1_quant_pipeline_v2.py --demo --html demo_report.html
```

报告包含：公司/代码/币种抬头、4 个关键指标卡、三档价位表（区间/中位价/距现价/锚点分歧/锚点明细）、近 10 日收盘 SVG 走势（涨红跌绿）、技术指标表、一致预期与汇率表、审计备忘、免责声明。

已生成实例：`report_09992.html`、`report_00700.html`。两份文件均通过标签闭合检查（无未闭合/错配标签）、无 `NaN`，抬头/币种/审计区完整。HTML 中的所有外部文本（公司名、审计详情等）均经转义，防止 Yahoo 返回内容注入。
---

## 十、完整版 9 章节报告（参考用户提供的 5 张截图）

用户提供了 5 张深色主题完整研报截图，包含 9 大章节。据此新增 `research_full.py`，复用 v2 量化底座，扩展财报三表与一致预期采集，渲染完整版 HTML。

**截图结构 → 实现映射**：

| 截图章节 | 实现 | 数据来源 |
| :-- | :-- | :-- |
| 00 核心结论 | 数据驱动规则生成（非 LLM 主观判断） | 技术面 + 估值矩阵 |
| 01 数据边界校准 | 行情/财报口径 + 缺失维度清单 | 元数据 + 审计 |
| 02 业务结构拆解 | 年度三表整体口径 + 分部数据缺失标注 | 利润表 |
| 03 财务质量透视 | 毛利率/经营利润率/净利率/ROE/FCF | 三表 + info |
| 04 存货与现金流危机 | 存货周转天数/现金流转化/净现金 | 资产负债表 + 现金流 |
| 05 估值与汇率敏感性 | 五口径 PE 矩阵 + ±5% 汇率敏感性 | earnings_estimate |
| 06 价格复盘与均线 | 均线压制体系 + RSI + 极端跌幅 | v2 技术面 |
| 07 三档价位与失效条件 | A/B/C 区间 + Falsification + 跳空警示 | v2 价位推导 |
| 08 决策触发清单 | 四级优先级规则 | 上述指标综合 |
| 09 审计备忘 | 全量审计项独立渲染 | AuditContext |

**数据边界**：截图中的 FY2025/2026H1 数字、分部收入、存货减值明细、JPM 熊市预测、二手市场溢价、南向持仓等，yfinance 未覆盖（FY2025 列为空、无分部数据），一律标注缺失，未编造。实测泡泡玛特最新完整年度为 FY2024：营收 130.38 亿 CNY、净利 31.25 亿、存货周转 128.5 天。

**用法**：
```bash
python3 research_full.py --self-test
python3 research_full.py --ticker 09992 --html full_09992.html
python3 research_full.py --ticker 00700 --demo --html full_demo.html
```

**产物**：`full_09992.html`、`full_00700.html`（各约 20KB，单文件深色主题，自检 4/4 通过，HTML 标签闭合、无 NaN/None）。

---

## 十一、research_full.py 重写：数据自洽修复 + LLM 双后端归因（grill-me 共识落地）

按 grill-me 五项共识重写 `research_full.py`，验收线为「数据自洽 + 结构齐全 + 缺失显式」。

### 11.1 修复的三个数据正确性 bug

| Bug | 原实现 | 修复后 |
| :-- | :-- | :-- |
| 演示单位错误 | demo 三表写「百万」但统一除 `1e6`，金额缩小 1e6 倍 | demo 原始值统一写为「元」，与 yfinance 口径一致；`_latest_filled` 统一除 `1e6`。自检确认收入 13037.7 百万、存货周转 128.5 天 |
| TTM PE 双重换算 | `trailingEps` 已是 HKD 却按 CNY 乘汇率，抬头 12.33x 与矩阵 10.47x 打架 | 矩阵 TTM 行改为 `现价 / trailingPE` 反推（HKD 口径，不参与汇率折算），标注口径；FY26E/FY27E 用 `earnings_estimate` 的 CNY EPS × 汇率。实测 09992 抬头 12.326x 与矩阵 12.33x 一致 |
| 假审计 | `for label, cond in [...]: if cond:` 把 `True` 写死，无论数据是否可得都报告缺失 | 新增 `_probe_coverage()` 实际探测 `info.segments`、`quarterly_income_stmt`、三表字段、`earnings_estimate` 情景、`sharesShort`、`insider_transactions`；仅对探测为不可得的维度写审计。实测缺失项从硬编码 7 条降为 09992 4 条 / 00700 3 条 |

### 11.2 LLM 归因：本地 Ollama + 网络 API 双后端

- **默认关闭**：不传 `--llm` 时使用确定性模板，离线 `--demo` 照常可用。
- **后端路由**：
  - `--llm-backend ollama`（默认本地）：`POST {OLLAMA_HOST}/api/chat`，默认 `qwen2.5:7b`，走 `format:json`。
  - `--llm-backend deepseek`：走 OpenAI 兼容 `/chat/completions`，默认 `https://api.deepseek.com/v1` + `deepseek-chat`，读 `DEEPSEEK_API_KEY`。
  - `--llm-backend openai`：读 `OPENAI_API_KEY` / `OPENAI_BASE_URL` / `OPENAI_MODEL`，也支持 `--llm-base-url` / `--llm-model` 覆盖。
  - `--llm-backend auto`：有 API key 走网络，否则走本地 Ollama。
- **硬隔离**：Prompt 只注入「已锁定事实的文字化描述」与审计标题，不传具体数字；要求输出 `thesis/risk/triggers` 三个纯文字字段。输出含阿拉伯数字、超长或解析失败 → 自动回退模板并写审计。
- 自检覆盖：含数字回退、合法输出采纳、后端切换。

### 11.3 其他变更

- 新增 3 张内联 SVG：近 10 日量价双轴（涨红跌绿）、收入 vs 净利柱状、多口径 PE 对比；每图标注来源与口径；缺失分部数据不画饼图。
- 措辞弱化：「买入价位推导」→「参考区间推导」、「决策分析框架」→「跟踪观察清单」，首尾加深免责，数字与逻辑全保留。
- 财报基准卡明确「年度口径，非中期；季度/半年度数据不混用」。

### 11.4 用法与验证

```bash
python3 research_full.py --self-test                                    # 8/8 通过
python3 research_full.py --ticker 09992 --html full_09992.html
python3 research_full.py --ticker 09992 --llm --llm-backend ollama \
    --llm-model qwen2.5:7b --html full_ollama.html                      # 本地
DEEPSEEK_API_KEY=xxx python3 research_full.py --ticker 09992 \
    --llm --llm-backend deepseek --html full_deepseek.html              # 网络
```

**实测**：自检 8/8；09992 与 00700 两份真实 HTML 各含 3 张 SVG、标签闭合、无 NaN/None、无旧行动指引措辞；三种后端配置路由均验证通过。

---

## 十二、本地 Web 应用（web_app.py）

零额外依赖的本地 Web 应用，输入公司名或港股代码，直接出力 9 章节完整报告。

**启动**：
```bash
python3 web_app.py --port 8765     # 默认 127.0.0.1:8765
```
浏览器打开 `http://127.0.0.1:8765`，Ctrl+C 停止。

**公司名解析**（`resolve_company`）：
1. 内置 60+ 常见港股中文别名表（泡泡玛特→09992、腾讯→00700、小米→01810 等），含中英文别名与部分匹配；
2. 纯数字输入补 5 位视为港股代码；
3. 其余走 `yf.Search` 英文名搜索，只取 `.HK` 港股代码；
4. 全部失败返回明确错误提示，不生成报告。

**接口**：
- `GET /` — 单文件前端页面（浅色外壳 + 深色报告 iframe 预览）
- `GET /health` — 健康检查
- `POST /api/report` — 入参 `company/days/demo/llm/llm_backend/llm_model/llm_base_url`，返回 `{ok, html, code, company, close, bars, data_mode, llm_backend, llm_used, audit_count}` 或 `{ok:false, error}`。

**前端能力**：快捷公司 chips、真实/演示模式切换、天数设置、LLM 开关与后端配置、iframe 内预览、一键下载 HTML、新标签打开。API key 只从服务端环境变量读取，不下发浏览器。

**验证**：别名解析 6 例正确；demo/真实/错误路径均通过；真实 09992 返回 339 根日线、收盘 139.9、25KB 报告；LLM 后端不可用时自动回退模板、报告仍生成。

### 12.1 生成进度提示（用户预期）

「生成报告」按钮下方新增分阶段进度条：
- 进度条 + 阶段文字（如「拉取行情日线」「采集财报三表」「计算估值矩阵」「渲染 HTML」），百分比随阶段推进。
- 后端为同步生成、无法回传真实进度，故为**预估进度**：真实模式封顶 92%，响应到达后才置 100% 并变绿；失败置红并提示。
- 启用 LLM 时插入「调用 LLM 生成定性归因」阶段；演示模式阶段更快。
- 验证：`node --check` 通过；重启后页面含三个进度元素，demo 端到端正常。

---

## 十三、新数据渠道补缺：中期业绩 + 券商级预测（2026-12-01）

针对「指标缺失」，实测 AkShare 新渠道并补入报告。

### 13.1 可得性实测结论

| 缺失维度 | 结论 | 渠道 |
| :-- | :-- | :-- |
| 中期报告（H1） | ✅ 可补 | `stock_financial_hk_report_em(symbol, indicator, period="中期")` 有完整中期三表，含 2026-06-30：营业额、毛利、股东应占溢利、EPS、存货、减值及拨备 |
| 大行盈利预测 | ✅ 可补（比原汇总更细） | `stock_hk_profit_forecast_et(symbol, "盈利预测概览")` 有 41~47 行券商级数据：摩根士丹利/瑞银/交银国际等，含各自目标价、评级、EPS |
| 财务分析指标 | ✅ 可补（未纳入） | `stock_financial_hk_analysis_indicator_em` 有 BPS/EPS/每股经营现金流历史序列 |
| 分部收入/区域拆分 | ❌ 无 | 中期利润表仅 27 项，无分部/地区/产品拆分 |
| 港股沽空/南向持仓 | ❌ 无 | AkShare 无个股级接口 |
| 二手溢价/SSSG | ❌ 无 | 非公开数据 |

### 13.2 实现

- `research_full.py` 新增 `collect_akshare_extras(code, audit)` 与 `demo_extras()`；单位处理：中期金额「元→百万」，券商 EPS「分→元」、纯利「百万」。
- 新增两个独立区块：`05b 券商级盈利预测与目标价分歧`、`05c 中期业绩快照（H1）`；**明确标注独立口径，不与年度三表混算**（遵守 grill-me 的 B 分支决策）。
- `_probe_coverage` 改为结合 extras 判定：H1、大行预测采到后从缺失审计移除；修正 probe 在 `t=None` 时不执行导致减值误判的 bug；收紧二手/SSSG 关键词避免子串误匹配。
- 实测：09992 H1=2026-06-30（营业额 171.73 亿、股东应占溢利 50.38 亿）、41 家券商；00700 H1=2026-09-30、47 家券商。缺失审计从 7 条硬编码 → 4 条探测 → 现 3 条真实不可得。
- 自检 9/9；两份 HTML 标签闭合、无 NaN；Web 接口返回新区块。

## 十四、二轮审核：数据口径重建（TTM + 双源）与 12 章改版（2026-12-01）

第二轮 grill-me 审核没有再谈架构，而是**把真实数据跑出来对账**，结果发现报告主体是错的。

### 14.1 审核发现（均有实测证据）

| # | 问题 | 证据 | 影响 |
| :-- | :-- | :-- | :-- |
| 1 | 主体财务落后两个财年 | yfinance 三表首列 `2025-12-31` 全为空，`_latest_filled` 回退到 2024；而 AkShare 2025 年报为营业额 371.2 亿、净利 127.8 亿（vs 报告中的 130.4 亿 / 31.3 亿） | 收入差 2.85 倍、净利差 4.08 倍；与 05c 中期「半年 171.7 亿」直接打架 |
| 2 | 结论方向反了 | 报告称「OCF/净利 158.5%，覆盖较好」；2025 实际 108.7/127.8=85% | 定性结论从「现金覆盖优秀」反转为「含金量下降」 |
| 3 | 风险被低估 | 存货周转 128.5 天（2024 存货 15.2 亿）；2025 存货 54.7 亿 → 192.7 天，中期末 61.0 亿 → 194.6 天 | 04 节被标 danger 的风险卡用的是两年前数据 |
| 4 | 同一指标三个值只展示一个 | ROE 自算 29.3% vs Yahoo 71.2%；毛利率 66.8% / 71.7% / 69.7% | `x or info.get(x)` 静默丢弃供应商值，读者对照其他平台会认为数据错 |
| 5 | 目标价恒缺 | `analyze_valuation` 从 `consensus` 取 mean/high，而 `consensus_and_fx` 只有 `target_low` | 头部显示「100.02 – —」 |
| 6 | 采集未用 | beta / dividendYield / 52 周高低 / ROA / D-E 全部采集后从未渲染 | 现价距 52 周高 −49% 这种事实缺席 |
| 7 | 五年数据只用一年 | `income` 有 2021–2025 五期，图上只有 2 根柱 | 收入 44.9→371.2 亿的轨迹缺失 |
| 8 | 预期背离未提 | FY26E 一致预期净利 93.4 亿（−26.9%），而 2026H1 实际 +10.1% | 隐含下半年 −47.6%，是全篇最重要的分歧信号，原文零字 |
| 9 | 结构性隐患 | `_latest_filled` 逐字段找首个非空 → 可能「2025 收入 ÷ 2024 存货」跨年混算 | 本次因整列为空侥幸未触发 |
| 10 | 自检盲区 | 9 项自检全跑 demo，上述问题一条都没拦住 | 换股票出现空列仍会漏 |

### 14.2 决策（5 个分支收敛）

| 分支 | 决策 |
| :-- | :-- |
| 财报源 | AkShare 与 yfinance **双源并列 + 差异率表**；差异 >5% 标红并写审计 |
| 计算口径 | 计算层统一取 **AkShare**，yfinance 仅作校验列 |
| 指标冲突 | **自算为主**；供应商值仅在差异 >10% 时以校验角标出现，>2% 写审计 |
| 时效 | **TTM 滚动**：`最新年度 − 上年同期 H1 + 本期 H1`；存量项取最新中期末；并与 Yahoo 比率自动对账 |
| 工程 | 真实阶段进度回调、磁盘缓存 TTL 6h、录制真实 fixture 做离线回归 |

自定细则：中文项目名走显式映射表，映射不上**一律进缺失审计、绝不填 0**；ROE 用期初期末平均权益且期初取「上年同期中期末」。

### 14.3 实现

**数据层（重写）**
- `collect_akshare_reports`：年度/中期三表长表转规范键，金额「元→百万」、EPS 保持「元」；`AK_MAP` / `AK_EPS_FIELDS` / `AK_OUTFLOW_FIELDS` 三张显式映射表。
- `compute_ttm`：自动配对 `2025-06-30` 与 `2026-06-30` 做滚动；中期缺失时降级年度并写审计。
- `build_source_diff`：只在**两源都有实际数值**的年度比较（修复初次实现误比 2025 导致整表 None）。
- `analyze_fundamentals`：全部比率改用 TTM；ROE 期初取上年同期中期末；新增与 Yahoo 的四项自动对账。
- `analyze_valuation`：TTM EPS 自算（净利/股本）**再乘汇率折交易币种**（修复把 CNY 当 HKD 直接除现价的币种 bug）；目标价三档改由 `info` 取。
- `analyze_expectation`：拆出「一致预期 / 上半年实际 / 隐含下半年 / 剪刀差」，并生成 PE×EPS 隐含价格矩阵。
- `analyze_market_risk`：52 周区间、价格分位、最大回撤（基于完整日线，非近 10 日）、Beta、股息率、D/E、ROA。
- `collect_broker_forecasts`：按更新日期倒序，评级 `--` 归一为「未评级」。

**渲染层（12 章）**
`00 核心结论 / 01 数据边界与双源校验 / 02 业务结构与五年趋势 / 03 财务质量(TTM) / 04 预期缺口与隐含价格 / 05 营运资本 / 06 估值与券商共识 / 07 中期业绩 / 08 技术面与风险面板 / 09 参考区间 / 10 观察清单 / 11 审计备忘`

新增：五年收入/净利/毛利率 SVG、隐含价格矩阵（PE×EPS，±10% 高亮）、口径对账表、数据溯源卡、`@media print` 打印样式（白底深字、卡片不跨页）。

**工程层**
- `--no-cache` + 磁盘缓存（`.cache/`，TTL 6h，仅缓存采集阶段审计，避免命中后审计重复）。
- `--record-fixture` 录制真实快照 → `fixtures/09992_snapshot.json`（338 根日线 + 9 期年报 + 中期 + 41 条券商），`--self-test` 自动优先用它做离线回归。
- `web_app.py` 改任务制：`POST /api/report` 返回 `job_id`，`GET /api/job/<id>` 回传**真实阶段**（8 阶段），前端 300ms 轮询；新增「强制刷新」与「导出 PDF（打印）」。

### 14.4 验证

- **口径自证**：自算 TTM 毛利率 0.7168 vs Yahoo `grossMargins` 0.71677；净利率 0.32758 vs 0.32758；ROE 71.10% vs 71.22%——三项吻合到小数点后 2~4 位，反证 TTM 公式与平均权益口径正确。
- **双源校验**：2024 年度两源 7 项核心指标差异 0.00%；yfinance 最新有效年度止于 2024，AkShare 至 2025。
- **自检**：14/14（跑真实 fixture，覆盖 2025 不回退、TTM 毛利率区间、存货周转区间、OCF/净利区间、目标价三档、双源差异、预期缺口、风险面板、打印样式、LLM 回退、转义、错误页）。
- **泛化**：00700 同样通过（TTM 收入 7785.6 亿、净利 2355.1 亿、毛利率 57.4%、PE 11.67x vs Yahoo 12.01x、25 期年报）。
- **打印**：Chrome `--print-to-pdf` 输出 1.6MB PDF，白底深字可读，卡片不跨页。
- **Web**：实测进度 24% 拉行情 → 36% AkShare 三表 → 48% yfinance → 100%，耗时 19.9s（无缓存）。

### 14.5 已知边界

- 分部/区域收入、港股沽空与南向持仓、SSSG/二手溢价：接口确实没有，保持缺失标注。
- AkShare 东财 `push2` 行情接口有 IP 限流，触发时自动降级 yfinance 并在溯源卡与审计中标注。
- 「核心科目未映射」仍会列出若干未参与计算的科目（如保留溢利、其他收入），属真实边界，不做填充。

## 十五、主题切换 + Docker 服务化 + docs 文档（2026-12-01）

### 15.1 主题切换（暗黑 / 浅色 / 随机）

- 用户选择：**两层都切**（外壳表单页 + 报告 iframe）、**每次打开页面随机抽签**。
- 报告层：`research_full.py` 新增 `_CSS_LIGHT_OVERRIDES` 与 `_css_for(theme)`；浅色覆盖 `:root` 变量、`warnbar/hero/strip/th/bar/td.hl/pill` 等硬编码色，并针对内联 SVG 的文字与线条加属性选择器改写。**浅色块插入在 `@media print` 之前**，保证打印白底深字始终是最后一层。
- `render_full_html(rep, theme="dark")`；CLI 新增 `--theme dark|light|random`（random 在进程启动时抽签一次）。
- Web 层：页面右上角图标按钮（月亮/太阳/半填充圆），每点击一次按 `dark → light → random → dark` 循环；偏好写入 `localStorage['report_theme']`；`resolveTheme()` 对 random 每次页面加载抽签。切换主题时外壳即时换色，已生成的报告通过 `generate(true)` **静默重绘**（走缓存，约 0.3s），不闪进度条。
- 自检扩到 **15/15**（新增浅色覆盖、SVG 适配、打印样式顺序断言）。用 Chrome CDP 实测：初始 dark → 切 light 两层同步 → 切 random 刷新后重新抽签；控制台零错误。

实现中修掉的一个真 bug：改写生成函数时多留了一层 `if (!silent) {`，导致整段前端脚本语法错误（`node --check` 报 Unexpected end of input），页面主题切换完全失效。已修正，并把 `node --check` 提取脚本的检查纳入验证流程。

### 15.4 主题控件改为图标按钮（2026-12-01 补充）
按用户要求去掉下拉框，改为右上角圆形图标按钮：暗黑=月亮、浅色=太阳、随机=半填充圆，右侧小字显示当前模式，悬停 title 提示下一次切换到哪里。点击循环 `dark → light → random → dark`，其余行为（localStorage、静默重绘、打印白底）不变。同步更新 `docs/QUICKSTART.md` 与本节。`node --check` 验证前端脚本语法通过。

### 15.2 Docker 服务化

新增文件：

| 文件 | 作用 |
| :-- | :-- |
| `requirements.txt` | yfinance==1.8.0、akshare==1.20.70（实测版本） |
| `Dockerfile` | Python 3.12 slim + tzdata/fonts-noto-cjk + 内联 fixtures；HEALTHCHECK `/health`；`--host 0.0.0.0 --port 8765` |
| `docker-compose.yml` | 端口 `${PORT:-8765}:8765`、`.cache` 卷持久化、时区、LLM 密钥透传、`stop_grace_period: 3s` |
| `.dockerignore` | 排除 .cache/.workbuddy/生成报告/文档 |
| `docker-start.sh` / `docker-stop.sh` / `docker-logs.sh` | 构建启动+等待健康检查 / 停止 / 日志 |

实测：

- 镜像构建约 40 秒；容器 `Up (healthy)`，映射 `0.0.0.0:8765->8765/tcp`。
- 容器内自检 15/15 通过（fixtures 已复制进镜像）。
- 容器强制刷新真实数据 20.3s、缓存命中 0.3s；主题参数在容器内同样生效（light/dark 实测）。
- `./docker-stop.sh` → `./docker-start.sh` 重建容器后缓存仍命中，验证 `./.cache` 卷持久化有效。
- 第一次 compose 启动失败：`environment` 同时用了映射与序列语法，go-yaml 报 `did not find expected key`；已统一为列表形式。

### 15.3 docs 目录

新建 `docs/`：`README.md`（导航）、`QUICKSTART.md`（三种用法与主题）、`DOCKER.md`（部署运维）、`FEATURES.md`（12 章/进度/LLM/自检）、`DATA_SOURCES.md`（口径与缺失边界）、`FAQ.md`（排障）。`code_artifact.md` 保持技术演进流水账，docs 面向使用者。

## 十六、扩展 A 股（中国国内公司）报告（2026-12-01）

### 16.1 决策（grill-me 三分支）
| 分支 | 决策 |
| :-- | :-- |
| 市场识别 | 一个输入框自动识别；6 位 A 股 / 5 位港股；两地上市默认 A 股，加「港股」后缀强制港股 |
| TTM 口径 | Q3 滚动：`FY2025 + 2026Q3 − 2025Q3`，存量取 Q3 期末；无 Q3 退 H1 |
| 新增内容 | 12 章结构不变，只替换数据源与口径，不加 A 股特有板块 |

### 16.2 数据源实测（AkShare 1.20.70）
- 接口改名带来三处坑：`stock_financial_report_sina(stock=...)` → 参数实为 `symbol=`；`stock_zh_a_hist` → `stock_zh_a_hist_em`；`stock_zh_a_daily` → `stock_zh_a_hist_sina`。`stock_financial_abstract_ths` 已在 1.20.41 移除。
- 东财三表 `stock_{profit,balance,cash_flow}_sheet_by_report_em(symbol='SH600519')`：104 期（年报 + Q1/H1/Q3），203/319/254 列，金额「元」。最终选它作为 A 股权威源，与港股同为东财口径。
- 行情：东财 push2 仍在限流期；新浪 `stock_zh_a_hist_sina(adjust='qfq')` 返回 6053 根日线，作为 A 股主源，东财/yfinance 依次兜底。
- yfinance `600519.SS`：info 完整（currency=CNY、目标价 1458/1705.34/2000）、三表有 2025 年度、`earnings_estimate` 可用。
- 研报：`stock_research_report_em`（783 条，含机构/评级/日期/FY26-28 EPS，无目标价）+ `stock_profit_forecast_ths`（按年度机构数与 EPS 最小/均值/最大）。

### 16.3 实现
- `phase1_quant_pipeline_v2.py`：新增 `detect_market()`、`to_yf_symbol()`（600519→600519.SS、000001→000001.SZ、688981→.SS、83xxxx→.BJ），`to_yf_hk()` 保留为兼容包装；`fetch_bars_default`/`fetch_consensus_default`/`run_pipeline` 加 `market` 参数，A 股交易币种 CNY 不做汇率换算。
- `research_full.py`：新增 `A_MAP` 显式字段映射 + `_canonicalize_a()` + `collect_akshare_a_reports()`（宽表转规范键，金额 ÷1e6、EPS 保持元，毛利用收入−成本推导）；`collect_akshare_reports` / `collect_broker_forecasts` 改为按市场分派；A 股研报展开 FY2026/2027 两年、取最近 28 篇；`_probe_coverage` 中「港股沽空与南向持仓」在 A 股换成「融资融券与陆股通持股」。
- 渲染层：`render_full_html` 引入 `mkt/ccy/mkt_name/period_name/cur_label/next_label` 变量，消除全部 HKD/港股/上半年硬编码；06 章 A 股去掉汇率敏感性卡改为「本币估值说明」；07 章改「最新业绩快照（最新季报）」；09 章区间与跳空价格随币种变化；新增长周期存货提示（>365 天）。
- 缓存兼容：旧缓存 `meta` 无 `market` 字段，构造 `rep` 时强制按代码重写。
- `web_app.py`：新增 `A_ALIASES`（约 50 个）；`resolve_company` 支持「港股」后缀、6/5 位代码、英文名 A 股优先兜底；示例 chip 加入贵州茅台、宁德时代、比亚迪港股；提示文案说明双市场规则。
- CLI 新增 `--market auto|hk|cn`。

### 16.4 验证
- 港股零回归：`--self-test` 15/15；09992 缓存命中后 market=hk、HKD、TTM 仍为 H1 滚动、PE 11.79x、12 章。
- 贵州茅台：TTM 收入 1744.34 亿、净利 821.61 亿、毛利率 90.05%、ROE 31.11%、PE 22.30x；自算 vs Yahoo 毛利率 90.05/89.89、净利率 47.10/47.95、经营利润率 65.53/64.57、ROE 31.11/31.18、PE 22.30/22.37，全部吻合；双源 2025 年报 7 项差异 0.00%。
- 宁德时代泛化：TTM 收入 5827.7 亿、净利 877.0 亿、PE 11.0x vs Yahoo 10.75x。
- 报告渲染：12 章、HKD 残留 0、上半年/H1 残留 0、标题「A股 · 600519.SS」、价格「1,465.50 CNY」；Chrome 截图检查顶部、预期缺口、估值三处排版无溢出。
- 名称解析：贵州茅台/茅台/600519→600519；比亚迪→002594、比亚迪港股→01211；中芯国际→688981、中芯国际港股→00981；腾讯/09992→港股，全部符合预期。

### 16.5 已知边界
- A 股研报接口无目标价，券商卡明示「研报未给目标价；见 EPS 均值」；yfinance 目标价三档独立展示。
- 融资融券与陆股通持股、分部/区域收入、SSSG/二手溢价无可用渠道，保持缺失标注。
- 新浪行情为全历史返回后截取末尾 N 根，日线样本少于港股东财接口时仍会按实际根数计算。

---

## 十七、主页市场选项、行情源可选与 Ollama 默认模型（2026-12-01 10:3x）

### 17.1 用户诉求
- 主页面应有明确的「港股」和「A股」选项，而不是只能靠代码位数/别名后缀隐式识别。
- Ollama 默认模型改为 `qwen3.8:27b`。
- A 股是否需要把新浪财经做成可选数据源（而非只作为自动链的首位）。

### 17.2 决策
- 主页增加三段式分段按钮「自动识别 / 港股 / A股」（非下拉框，与主题按钮交互风格一致）；保留自动识别为默认，避免破坏既有"一个输入框自动识别"约定。
- 输入文本里的「港股」「A股」后缀优先级高于页面按钮；强制市场时代码位数必须匹配（港股 5 位 / A 股 6 位），不匹配给明确错误而不是猜。
- 行情源做成第二段分段按钮「自动 / 新浪 / 东财 / yfinance」，仅在市场为 A 股或自动时显示，港股模式隐藏并强制回 auto。财报三表仍固定走 AkShare 东财，不随行情源切换。
- 强制行情源失败时不静默换源，审计写 high 级告警；自动模式保留新浪→东财→yfinance 降级链。
- Ollama 默认模型由 `qwen2.5:7b` 改为 `qwen3.8:27b`，仍可用 `OLLAMA_MODEL` / `LLM_MODEL` 覆盖。

### 17.3 实现
- `web_app.py`：
  - `resolve_company(name, market='auto')` 新增 market 参数，按后缀优先→按钮强制→自动识别的顺序解析；英文名 yfinance 兜底也按市场过滤 `.HK` / `.SS/.SZ/.BJ`。
  - `generate_report()` 读取 `market`、`quote_source`，透传给 `rf.build_full_report()`；结果新增 `market`、`quote_source` 字段。
  - 主页新增 `.market-line` + `.segment` 控件，示例 chip 带 `data-market` 并同步市场按钮；localStorage 保存 `report_market` / `report_quote_source`。
  - 结果 meta 增加「市场」「行情源」两列；模型输入框 placeholder 改为 `qwen3.8:27b（Ollama 默认）`。
- `phase1_quant_pipeline_v2.py`：
  - `_fetch_a_bars(code, days, audit, source='auto')` 抽出 `from_sina()` / `from_em()`；`source='sina'|'em'` 为强制模式，失败仅审计不换源；`source='yfinance'` 跳过 AkShare。
  - `fetch_bars_default(..., quote_source=None)` 与 `run_pipeline(..., quote_source=None)` 透传；港股选新浪时写 info 审计并忽略。
- `research_full.py`：
  - `build_full_report(..., quote_source=None)`；`_cache_path(..., quote_source)` 把行情源写入 key 和文件名，避免强制源命中自动源缓存。
  - `meta.quote_source` 记录实际选择；CLI 新增 `--quote-source auto|sina|em|yfinance`。
  - `LLM_DEFAULTS` 与 `resolve_llm_config()` 的 Ollama 默认模型改为 `qwen3.8:27b`。
- 文档：`QUICKSTART.md`（市场/行情源按钮表与 CLI 参数）、`FEATURES.md`（Web 端两项能力 + 默认模型）、`DATA_SOURCES.md`（A 股行情链可选说明）、`FAQ.md`（新浪/东财优先级问答）、`README.md`（导航描述）。

### 17.4 验证
- `python3 -m py_compile` 三模块通过；内嵌 JS `node --check` 通过。
- `research_full.py --self-test`：15/15 全过（港股零回归）。
- 名称解析 10 个断言全过：比亚迪→auto/cn 均 002594、比亚迪→hk 01211、比亚迪港股+cn 后缀优先→01211、泡泡玛特+cn 无 A 股别名报错、600519+hk 位数不符报错等。
- Docker 镜像重建并重启，容器 healthy；`curl /` 确认页面含 `data-market="hk"`、`data-market="cn"`、`data-source="sina"`、`行情源`、`qwen3.8:27b`。
- 容器端到端真实请求：`600519` + `market=cn` + `quote_source=sina` + `no_cache=true`，返回 `close=1465.5`、`bars=500`、`audit_count=9`，耗时 30.4s，无错误。

### 17.5 边界
- 行情源只影响日线，不影响 AkShare 财报三表、券商预测与 yfinance 一致预期。
- 强制新浪/东财失败时报告生成会失败（无可用行情数据），不会偷偷退回另一个源；用户可切回自动或勾选强制刷新后重试。
- 自动识别 + 强制新浪：若最终标的为港股，行情源选项自动忽略并写 info 审计。

---

## 十八、Web 页面 API Key 输入框（2026-12-01 14:3x）

### 18.1 用户反馈
本地 Ollama 测试正常，但切到 DeepSeek API / OpenAI 兼容后端时，页面没有输入 API Key 的地方；此前只支持服务端环境变量。

### 18.2 决策
- 在 LLM 面板增加 password 类型的 API Key 输入框，选择 DeepSeek / OpenAI 兼容 / 自动时显示，Ollama 时隐藏。
- 模型和端点占位符随后端切换：DeepSeek 默认 `deepseek-chat` + `https://api.deepseek.com/v1`；OpenAI 默认 `gpt-4o-mini` + `https://api.openai.com/v1`；Ollama 默认 `qwen3.8:27b` + `http://127.0.0.1:11434`。
- 密钥只随本次请求进入本地服务内存，不写报告、缓存、审计或 localStorage；留空时继续回退服务端环境变量。Ollama 后端强制忽略密钥字段，避免误加 Authorization 头。

### 18.3 实现
- `research_full.py`：`resolve_llm_config()` 读取 `args.llm_api_key` 并置于环境变量之前；`auto` 后端在存在传入密钥时解析为 `openai`；新增 CLI `--llm-api-key`（提示会留在 shell 历史中）。
- `web_app.py`：`_Args` 增加 `llm_api_key`；`generate_report()` 从 payload 读取并传入配置；LLM 面板新增 `#apikey` 输入框与 `#apiKeyWrap`，CSS `.llm-box.key-on` 切换四列栅格；JS `BACKEND_HINT` / `syncBackendUI()` 同步提示与显隐；提交时带上 `llm_api_key`。
- 文档：`FEATURES.md`、`QUICKSTART.md`、`FAQ.md`、`DOCKER.md` 同步说明页面填 Key 与环境变量回退的关系。

### 18.4 验证
- py_compile 三模块、内嵌 JS `node --check`、离线自检 15/15 全过。
- 配置解析断言 5 组全过：DeepSeek 页面 Key → backend=openai/base=deepseek/model=deepseek-chat；OpenAI 页面 Key 与自定义端点/模型；Ollama 忽略误填 Key；auto + Key → openai；DeepSeek 留空回退环境变量。
- Docker 镜像重建并重启，容器 healthy；`curl /` 确认页面含 `id="apikey"`、`type="password"`、`BACKEND_HINT`、`llm_api_key`、`apiKeyWrap`。

### 18.5 边界
- 页面 API Key 不做浏览器持久化，刷新即清空；需要长期复用仍建议设置服务端环境变量。
- 本地服务使用 HTTP 回环地址，密钥仅在本机请求链路中传输；不要把 8765 端口暴露给不可信网络。

### 18.6 按钮下方说明按句换行（16:2x）
- 用户反馈「生成报告」按钮下方说明是一整段，要求按句子换行。
- `web_app.py`：把长 `.tip` 拆成 `.tips` 容器下 8 个 `<div>`，一句一行；`.status` 加 `white-space:pre-line`，JS 新增 `asLines()` 按 `。！？；` 断句并统一经 `setStatus()` 输出。
- 验证：py_compile、JS `node --check` 通过；容器重建 healthy；线上页面确认 8 行说明与断句逻辑生效。

### 18.7 DeepSeek 默认 Key 配置（16:2x）
- 用户提供 DeepSeek Key 作为默认值。出于安全，明文只写入项目根目录 `.env`，加入 `.dockerignore` 避免进镜像；不写入源码、文档、报告、缓存或工作日志。
- `docker-compose.yml` 改为 `${DEEPSEEK_API_KEY:-}` 插值注入容器；改 `.env` 后需重建容器。
- 页面 DeepSeek 输入框占位符改为「留空用服务端默认 Key（失败请检查 .env）」，说明区提示鉴权失败请检查本地 `.env`；未把明文回填到浏览器。
- 实测：容器内环境变量存在、配置解析得到 Key（backend=openai / base=deepseek / model=deepseek-chat）；镜像内无 `.env`；全项目仅 `.env` 含该字符串。
- **实测 DeepSeek API 返回 401 Authentication Fails（key 尾号 4f9d invalid）**：当前 Key 无法通过鉴权，报告会自动回退模板并在审计中标注；需用户更新 `.env` 后重建容器。

### 18.8 五年趋势毛利率右轴自适应（16:3x）
- 用户截图宁德时代 A 股报告：02 章毛利率虚线贴在图表底部。根因是 `_svg_multi_year()` 把右轴写死为 30%~85%，而宁德时代年度毛利率约 18%~27%，低于 30% 被压到轴底。
- 修复：按实际年度毛利率序列计算右轴范围（至少 5pp，上下留 18% padding），网格线右侧增加百分比刻度，图注显示真实范围；折线 y 值 clamp 在绘图区内。顺手把净利柱负值时可能出现的负高度改为 0。
- 自检：在原「图表」项内增加断言，用 24%~26% 样本验证不再出现写死的 30%~85%，右轴为 23.1%~28.1%；15/15 仍全过。
- 实测：宁德时代报告右轴变为 `17.9%~27.6%`，折线 y 坐标 `[42.9, 160.4, 181.1, 78.7, 43.1]` 分布在绘图区内；Web API 重新生成同样显示自适应范围，容器已重建 healthy。

---

## 19. 按开源审核路线图实施 P0/P1（17:3x 之后）

### 19.1 Git 备份点

- 本轮开发前项目尚无 Git 仓库。新增 `.gitignore`（排除 `.env` / `.cache` / `__pycache__` / `.DS_Store` / `.workbuddy`）后初始化 `main` 分支。
- 备份提交：`0d06785 backup: snapshot before open-source audit implementation`，共 20 个文件；密钥、缓存、临时文件均未进入提交。

### 19.2 P0：正确性与审计止血

- `A_MAP` / `_canonicalize_a()`：A 股资本开支正值规范为现金流出负值，`FCF = OCF + capex`；补流动资产、流动负债、短借、长借、债券、短融、租赁负债与一年内到期非流动负债。
- `compute_ttm()`：流量字段逐字段计算 `basis/period/formula/reason`；滚动组件缺失保持 `None`，不再把年度值混入 TTM；存量字段年度回退逐项审计。
- `build_full_report()`：合并 `core.run_pipeline()` 审计，坏行情行/短样本/区间告警进入第 11 章与 Web 审计计数。
- 缓存：`CACHE_SCHEMA_VERSION=2`，键加入市场与行情源；临时文件 + fsync + `os.replace`；损坏/旧结构写审计并重采；修复 `date` 对象导致 A 股缓存写入失败的问题。
- 行情来源：`fetch_bars_detailed()` 返回 `actual_source/failure_reason/adjust_mode/fetched_at`；报告从元数据生成来源文案，不再猜测“限流”。
- 双源校验：`pass/fail/missing/not_comparable` 四态；审计和表格不再把缺失计为通过。
- 数据完整度：`data_quality` 三态 `complete/incomplete/insufficient_data`；报告顶部高亮缺失字段，不静默成功。
- 缺失值：移除研究方向判断中的 `value or 0`；现金转换周期、存货长周期提示、LLM 事实、费用率等均区分缺失与零。

### 19.3 P1：证据链与契约核心项

- `build_evidence()`：产出 `run_id`、原始快照 SHA-256、Fact/Calculation/Claim JSON 包，落盘 `.cache/evidence/<run_id>.json`；报告 01 章显示数量与哈希。
- `--as-of YYYY-MM-DD`：裁剪未来财报、日线和研报；移除实时 info 与一致预期，简化 PIT。
- LLM claim 校验：拒绝阿拉伯数字、百分号、货币符号、中文百分比、中文数量词与买卖/仓位建议词。
- 动态化：汇率对从 `financialCurrency → currency` 生成；预测期标签从最新年度推导为 FY2026E/FY2027E；报告不再写死 FY26E/FY27E。
- 券商预测：按「机构 × 财年」保留最新报告；评级按财年分组；同花顺一致预期进入 06 章。
- 风险：加入 VaR/CVaR（95%）、最大回撤持续与修复耗时；估值章节加入方法选择与关键假设说明。

### 19.4 P2 安全与验证

- Web：请求体 64 KB 上限（超限 413）、Origin 校验（跨域 403）、最多 2 个并发任务、LLM 非本机端点必须 HTTPS。
- 自检从 15/15 扩到 **24/24**；移除恒真断言，错误路径自检不再外网请求。
- 五组黄金样例：600519、300750、09992、00700、01211 全部通过；A 股 capex 与流动比率正确，港股限流时来源标记正确。
- Docker 容器重建 healthy；Web API 实测 600519：`data_quality=complete`、`actual_quote_source=sina`、证据哈希与动态 FY 标签正常；HTML 含 TTM 字段口径、证据链与 VaR/CVaR；413/403 安全断言通过。
