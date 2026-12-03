#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Phase 1 量化管线 v2（可离线自测，核心计算零第三方依赖）

相对 code_artifact.md 中 v1 的实质修复：
1. 核心计算改为纯标准库，pandas/yfinance/akshare 仅作为可选数据适配器；未安装依赖也能跑通全流程。
2. 不再产出 NaN/Inf：所有指标缺失一律为 None，并可被 json.dumps(allow_nan=False) 校验。
3. 行情行级校验与去重；SMA200/布林带样本不足时降级为 None 并写审计，而不是抛异常或伪造数字。
4. 币种对齐真正落地：EPS/目标价按 financialCurrency -> tradingCurrency 汇率换算，汇率缺失则跳过对应锚点并审计，不再静默硬编码 1.09。
5. 三档区间：过滤无效锚点、限制锚点分歧、检查 C<B<A 顺序（C 为深度价值最低档），分歧过大显式标记而非伪装成“核心收敛”。
6. 配置驱动锚点乘数（12x/10x PE、70%/80%/60% 折价等），不再散落在代码里。
7. yfinance 列结构用列名探测而非 c[0] 硬取，规避不同版本 MultiIndex 差异。
8. 全流水线容错：任一数据源失败只降级 + 审计，不中断。

用法：
    python3 phase1_quant_pipeline_v2.py --self-test          # 离线自检，无需网络/依赖
    python3 phase1_quant_pipeline_v2.py --demo               # 离线样例报告 JSON
    python3 phase1_quant_pipeline_v2.py --ticker 09992 --html report.html   # 生成单文件 HTML 报告
    python3 phase1_quant_pipeline_v2.py --ticker 09992       # 真实数据（需 pip install akshare yfinance）

说明：报告仅供研究，不构成投资建议。
"""

from __future__ import annotations

import argparse
import html as html_lib
import json
import math
import random
import statistics
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Optional

# ---------------------------------------------------------------- 审计


@dataclass
class AuditItem:
    code: str
    title: str
    detail: str
    severity: str = "medium"  # high / medium / info


class AuditContext:
    def __init__(self) -> None:
        self.items: list[AuditItem] = []

    def add(self, title: str, detail: str, severity: str = "medium") -> None:
        """幂等写入：同一 (title, detail) 只保留一条，严重级取最高。

        缓存回放 + 重新探测会让同一条审计被写两遍（例如「缺失：分部/区域」），
        直接 append 会把 13 条唯一审计灌水成 24 条，并让 01 章缺失卡重复。
        """
        detail = str(detail)
        rank = {"info": 0, "medium": 1, "high": 2}
        for item in self.items:
            if item.title == title and item.detail == detail:
                if rank.get(severity, 1) > rank.get(item.severity, 1):
                    item.severity = severity
                return
        self.items.append(
            AuditItem(code=f"A{len(self.items) + 1:02d}", title=title, detail=detail, severity=severity)
        )

    def dump(self) -> list[dict[str, Any]]:
        return [item.__dict__.copy() for item in self.items]


# ---------------------------------------------------------------- 数据结构与校验


@dataclass(frozen=True)
class Bar:
    date: date
    open: float
    high: float
    low: float
    close: float
    volume: float


_BAR_KEYS = {
    "date": ("date", "日期", "Date", "Datetime"),
    "open": ("open", "开盘", "Open"),
    "high": ("high", "最高", "High"),
    "low": ("low", "最低", "Low"),
    "close": ("close", "收盘", "Close"),
    "volume": ("volume", "成交量", "Volume"),
}


def _pick(row: dict[str, Any], key: str) -> Any:
    for candidate in _BAR_KEYS[key]:
        if candidate in row:
            return row[candidate]
    raise KeyError(key)


def _as_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value)[:10].replace("/", "-")
    return date.fromisoformat(text)


def normalize_bars(raw: list[dict[str, Any]], audit: AuditContext) -> list[Bar]:
    """行级校验 + 去重 + 排序；坏行只丢弃并写审计，不中断。"""
    accepted: dict[date, Bar] = {}
    for idx, row in enumerate(raw):
        try:
            bar_date = _as_date(_pick(row, "date"))
            o, h, l, c, v = (float(_pick(row, k)) for k in ("open", "high", "low", "close", "volume"))
            values = {"open": o, "high": h, "low": l, "close": c, "volume": v}
            if not all(math.isfinite(x) for x in values.values()):
                raise ValueError("存在 NaN/Inf")
            if min(o, h, l, c) <= 0 or v < 0:
                raise ValueError("价格必须为正、成交量必须非负")
            if h < max(o, c) or l > min(o, c) or h < l:
                raise ValueError("OHLC 关系不成立")
            accepted[bar_date] = Bar(bar_date, o, h, l, c, v)
        except Exception as exc:  # noqa: BLE001 - 单行失败必须降级
            audit.add("行情行被丢弃", f"第 {idx} 行: {exc}", "medium")

    if not accepted:
        audit.add("行情清洗后为空", "没有任何可用日线", "high")
        return []
    if len(accepted) < 20:
        audit.add("行情样本过短", f"仅 {len(accepted)} 根日线，长周期指标不可信", "high")
    return [accepted[d] for d in sorted(accepted)]


# ---------------------------------------------------------------- 确定性指标


def _sma(values: list[float], n: int) -> Optional[float]:
    if len(values) < n:
        return None
    return sum(values[-n:]) / n


def _bollinger_lower(values: list[float], n: int, k: float) -> Optional[float]:
    if len(values) < n:
        return None
    window = values[-n:]
    mean = sum(window) / n
    # 用总体标准差，与常见布林带口径一致（ddof=0）
    sd = math.sqrt(sum((x - mean) ** 2 for x in window) / n)
    return mean - k * sd


def _rsi_wilder(closes: list[float], n: int = 14) -> Optional[float]:
    if len(closes) < n + 1:
        return None
    changes = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    avg_gain = sum(max(x, 0.0) for x in changes[:n]) / n
    avg_loss = sum(max(-x, 0.0) for x in changes[:n]) / n
    for ch in changes[n:]:
        avg_gain = (avg_gain * (n - 1) + max(ch, 0.0)) / n
        avg_loss = (avg_loss * (n - 1) + max(-ch, 0.0)) / n
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - 100.0 / (1.0 + rs)


def _r2(value: Optional[float], digits: int = 2) -> Optional[float]:
    return None if value is None or not math.isfinite(value) else round(value, digits)


def compute_technicals(bars: list[Bar], audit: AuditContext) -> dict[str, Any]:
    if not bars:
        return {}
    closes = [b.close for b in bars]
    returns = [(closes[i] / closes[i - 1] - 1.0) for i in range(1, len(closes))]
    latest = bars[-1]

    sma_values = {n: _r2(_sma(closes, n)) for n in (5, 10, 20, 50, 200)}
    for n, val in sma_values.items():
        if val is None:
            audit.add(f"SMA{n} 不可计算", f"需要至少 {n} 根日线，当前 {len(bars)} 根", "medium")

    bb2 = _r2(_bollinger_lower(closes, 20, 2.0))
    bb3 = _r2(_bollinger_lower(closes, 20, 3.0))
    rsi = _r2(_rsi_wilder(closes, 14))

    daily_sd = statistics.stdev(returns[-20:]) if len(returns) >= 20 else None
    vol_annual = _r2(daily_sd * math.sqrt(252) * 100) if daily_sd is not None else None
    one_sigma_pct = _r2(daily_sd * math.sqrt(20) * 100) if daily_sd is not None else None
    one_sigma_price = _r2(latest.close * daily_sd * math.sqrt(20)) if daily_sd is not None else None
    if daily_sd is None:
        audit.add("20日波动率不可计算", "有效收益率样本不足 20 个", "medium")

    recent_pairs = list(zip(bars[-20:], returns[-20:]))
    up_vols = [b.volume for b, r in recent_pairs if r > 0]
    down_vols = [b.volume for b, r in recent_pairs if r < 0]
    if not up_vols or not down_vols:
        ratio = None
        audit.add("量能比不可计算", "近 20 日缺少上涨或下跌样本", "info")
    else:
        up_mean = statistics.fmean(up_vols)
        ratio = _r2(down_vols and statistics.fmean(down_vols) / up_mean if up_mean else None)

    if returns:
        worst_i = min(range(len(returns)), key=lambda i: returns[i])
        extreme = {
            "date": bars[worst_i + 1].date.isoformat(),
            "drop_pct": _r2(returns[worst_i] * 100),
            "close": _r2(closes[worst_i + 1]),
        }
    else:
        extreme = {}

    ytd = [b.low for b in bars if b.date.year == latest.date.year]
    period_low_ytd = _r2(min(ytd)) if ytd else None
    if not ytd:
        audit.add("年内低点缺失", "当前样本内没有本年度日线", "medium")

    recent_10 = []
    for bar, ret in zip(bars[-10:], returns[-10:]):
        recent_10.append(
            {
                "date": bar.date.isoformat(),
                "close": _r2(bar.close),
                "volume": int(bar.volume),
                "pct_change": _r2(ret * 100),
            }
        )

    recent_120 = []
    start_120 = max(1, len(bars) - 120)
    for i in range(start_120, len(bars)):
        bar = bars[i]
        ret = returns[i - 1]
        sma20_pt = _r2(sum(closes[i - 19 : i + 1]) / 20) if i >= 19 else None
        recent_120.append(
            {
                "date": bar.date.isoformat(),
                "close": _r2(bar.close),
                "volume": int(bar.volume),
                "pct_change": _r2(ret * 100),
                "sma20": sma20_pt,
            }
        )

    return {
        "latest_date": latest.date.isoformat(),
        "latest_close": _r2(latest.close),
        "bars_verified": len(bars),
        "period_low_ytd": period_low_ytd,
        "indicators": {
            "sma5": sma_values[5],
            "sma10": sma_values[10],
            "sma20": sma_values[20],
            "sma50": sma_values[50],
            "sma200": sma_values[200],
            "bb_lower_2s": bb2,
            "bb_lower_3s": bb3,
            "rsi14": rsi,
        },
        "volatility": {
            "annualized_20d_pct": vol_annual,
            "one_sigma_20d_pct": one_sigma_pct,
            "one_sigma_20d_price": one_sigma_price,
        },
        "volume_structure": {"down_up_vol_ratio_20d": ratio},
        "extreme_drop_history": extreme,
        "recent_10_series": recent_10,
        "recent_120_series": recent_120,
    }


# ---------------------------------------------------------------- 币种对齐


def align_currency(consensus: dict[str, Any], audit: AuditContext) -> dict[str, Any]:
    """EPS 与机构目标价统一换算到交易币种；汇率缺失就置 None，绝不硬编码。"""
    trading = consensus.get("trading_currency") or "HKD"

    def convert(value: Any, source_ccy: Any, label: str) -> Optional[float]:
        if value is None:
            return None
        value = float(value)
        if not source_ccy or source_ccy == trading:
            return value
        fx = consensus.get("fx_to_trading")
        if fx is None:
            audit.add(
                f"{label}币种换算失败",
                f"{source_ccy} -> {trading} 汇率缺失，已跳过相关锚点（未使用默认汇率）",
                "high",
            )
            return None
        return value * float(fx)

    eps = convert(
        consensus.get("forward_eps"),
        consensus.get("eps_currency") or consensus.get("financial_currency"),
        "前瞻EPS",
    )
    target_low = convert(consensus.get("target_low"), consensus.get("target_currency"), "机构最低目标价")
    return {"forward_eps_adj": _r2(eps), "target_low_adj": _r2(target_low), "trading_currency": trading}


# ---------------------------------------------------------------- 三档区间


ZONE_CONFIG = {
    "A_aggressive": {
        "label": "区间 A · 激进档",
        "max_spread_pct": 150.0,
        "anchors": [
            ("年内盘中低点", "period_low_ytd", 1.0),
            ("布林带 2σ 下轨", "bb_lower_2s", 1.0),
        ],
    },
    "B_base": {
        "label": "区间 B · 基准档（核心收敛）",
        "max_spread_pct": 100.0,
        "anchors": [
            ("SMA200 × 70%", "sma200", 0.70),
            ("SMA50 × 80%", "sma50", 0.80),
            ("布林带 3σ 下轨", "bb_lower_3s", 1.0),
            ("12x 一致预期 EPS", "forward_eps_adj", 12.0),
        ],
    },
    "C_deep_value": {
        "label": "区间 C · 深度价值档",
        "max_spread_pct": 100.0,
        "anchors": [
            ("SMA200 × 60%", "sma200", 0.60),
            ("机构最低目标价", "target_low_adj", 1.0),
            ("10x 一致预期 EPS", "forward_eps_adj", 10.0),
        ],
    },
}


def derive_price_zones(
    tech: dict[str, Any],
    aligned: dict[str, Any],
    audit: AuditContext,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    config = config or ZONE_CONFIG
    close = tech.get("latest_close")
    ind = tech.get("indicators", {})
    ctx = {
        **ind,
        "period_low_ytd": tech.get("period_low_ytd"),
        "forward_eps_adj": aligned.get("forward_eps_adj"),
        "target_low_adj": aligned.get("target_low_adj"),
    }

    zones: list[dict[str, Any]] = []
    for tier, cfg in config.items():
        valid: list[tuple[str, float]] = []
        for name, key, multiplier in cfg["anchors"]:
            raw = ctx.get(key)
            if raw is None or not math.isfinite(float(raw)) or float(raw) <= 0:
                audit.add(f"{tier} 锚点缺失", f"{name}（{key}）无有效值，未参与计算", "medium")
                continue
            value = float(raw) * multiplier
            # 买入区间锚点必须低于现价；机构目标价高于现价时（分析师看多）不能当深度价值锚
            if close is not None and value >= close:
                audit.add(
                    f"{tier} 锚点高于现价",
                    f"{name} = {_r2(value)} >= 现价 {close}，不适合作为买入区间锚点，已跳过",
                    "info",
                )
                continue
            valid.append((name, value))

        if not valid:
            audit.add(f"{tier} 区间不可推导", "没有任何有效锚点", "high")
            zones.append({"tier": tier, "label": cfg["label"], "range": None, "valid_anchor_count": 0})
            continue

        low, high = min(v for _, v in valid), max(v for _, v in valid)
        spread_pct = round((high / low - 1.0) * 100, 2) if low > 0 else None
        if spread_pct is not None and spread_pct > cfg["max_spread_pct"]:
            audit.add(
                f"{tier} 锚点分歧过大",
                f"最高/最低锚点相差 {spread_pct}%，区间不应视为“收敛”结果",
                "medium",
            )
        mid = round((low + high) / 2, 2)
        zones.append(
            {
                "tier": tier,
                "label": cfg["label"],
                "range": [_r2(low), _r2(high)],
                "mid_price": mid,
                "distance_from_close_pct": _r2((mid / close - 1.0) * 100) if close else None,
                "valid_anchor_count": len(valid),
                "anchor_spread_pct": spread_pct,
                "anchoring_models": [f"{name} = {_r2(v)}" for name, v in valid],
            }
        )

    mids = [z.get("mid_price") for z in zones]
    # C 是深度价值档（最低），A 是激进档（最高）：正确顺序为 C < B < A
    ordered = all(m is not None for m in mids) and mids[2] < mids[1] < mids[0]
    if not ordered:
        audit.add("三档区间顺序异常", f"各档中位价未按 C<B<A 排列: {mids}", "medium")

    return {"zones": zones, "zone_order_valid": ordered, "currency": aligned.get("trading_currency")}


# ---------------------------------------------------------------- 可选数据适配器


def detect_market(code: str, explicit: Optional[str] = None) -> str:
    """按代码形态判定市场：6 位为 A 股，其余（4/5 位）为港股。"""
    if explicit in ("hk", "cn"):
        return explicit
    digits = "".join(ch for ch in str(code) if ch.isdigit())
    return "cn" if len(digits) == 6 else "hk"


def to_yf_symbol(code: str, market: Optional[str] = None) -> str:
    """统一代码转换：港股 09992→9992.HK；A 股 600519→600519.SS、000001→000001.SZ。"""
    digits = "".join(ch for ch in str(code) if ch.isdigit())
    if not digits:
        raise ValueError(f"代码中无数字: {code}")
    mkt = detect_market(code, market)
    if mkt == "cn":
        if len(digits) != 6:
            raise ValueError(f"非法 A 股代码（需 6 位）: {code}")
        suffix = "SS" if digits[0] in "69" else "BJ" if digits[0] in "48" else "SZ"
        return f"{digits}.{suffix}"
    if len(digits) > 5:
        raise ValueError(f"非法港股代码: {code}")
    # 港交所 5 位代码（如 09992）在 Yahoo 用 4 位代码（9992.HK）
    if len(digits) == 5 and digits.startswith("0"):
        digits = digits[1:]
    if len(digits) > 4:
        raise ValueError(f"非法港股代码: {code}")
    return f"{digits.zfill(4)}.HK"


def to_yf_hk(code: str) -> str:
    """兼容旧调用：始终按港股转换。"""
    return to_yf_symbol(code, "hk")


def _bar_meta(actual_source: str = "", failure_reason: Optional[list[str]] = None,
              adjust_mode: str = "qfq", source_requested: str = "auto") -> dict[str, Any]:
    """行情来源元数据：报告只认这里回传的真实来源，不再从审计标题猜测。"""
    return {
        "actual_source": actual_source,
        "failure_reason": failure_reason or [],
        "adjust_mode": adjust_mode,
        "source_requested": source_requested,
        "fetched_at": datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds"),
    }


def _fetch_a_bars_detailed(code: str, days: int, audit: AuditContext,
                           source: str = "auto") -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """A 股 AkShare 行情：sina / em；失败原因显式回传，不静默换源。"""
    digits = "".join(ch for ch in str(code) if ch.isdigit()).zfill(6)
    prefix = "sh" if digits[0] in "69" else "bj" if digits[0] in "48" else "sz"
    source = (source or "auto").strip().lower()
    if source not in ("auto", "sina", "em"):
        return [], _bar_meta(source_requested=source)

    def from_sina() -> list[dict[str, Any]]:
        import akshare as ak  # type: ignore

        hist_fn = getattr(ak, "stock_zh_a_hist_sina", None)
        if hist_fn is None:
            raise AttributeError("AkShare 中找不到新浪 A 股行情接口")
        df = hist_fn(symbol=f"{prefix}{digits}", adjust="qfq")
        if df is None or df.empty:
            raise ValueError("新浪 A 股行情返回空数据")
        return df.to_dict("records")[-days:]

    def from_em() -> list[dict[str, Any]]:
        import akshare as ak  # type: ignore

        hist_fn = getattr(ak, "stock_zh_a_hist_em", None) or getattr(ak, "stock_zh_a_hist", None)
        if hist_fn is None:
            raise AttributeError("AkShare 中找不到东财 A 股行情接口")
        end = datetime.now().strftime("%Y%m%d")
        start = (datetime.now() - timedelta(days=days)).strftime("%Y%m%d")
        df = hist_fn(symbol=digits, period="daily", start_date=start, end_date=end, adjust="qfq")
        if df is None or df.empty:
            raise ValueError("东财 A 股行情返回空数据")
        return df.to_dict("records")

    forced = source != "auto"
    failures: list[str] = []
    attempts = (("sina", from_sina),) if source == "sina" else (
        (("em", from_em),) if source == "em" else (("sina", from_sina), ("em", from_em)))
    for name, fn in attempts:
        try:
            rows = fn()
            if rows:
                return rows, _bar_meta(name, failures, "qfq", source)
            failures.append(f"{name}: 返回空数据")
        except ImportError as exc:
            msg = f"{name}: AkShare 未安装（{exc}）"
            failures.append(msg)
            audit.add(f"{name} A 股行情跳过", msg, "high" if forced else "info")
        except Exception as exc:  # noqa: BLE001
            msg = f"{name}: {type(exc).__name__}: {exc}"
            failures.append(msg)
            audit.add(f"{name} A 股行情失败", str(exc), "high" if forced else "medium")
    return [], _bar_meta("", failures, "", source)


def _fetch_a_bars(code: str, days: int, audit: AuditContext,
                  source: str = "auto") -> list[dict[str, Any]]:
    """兼容旧接口：只返回行情行；来源元数据请用 fetch_bars_detailed。"""
    rows, _ = _fetch_a_bars_detailed(code, days, audit, source)
    return rows


def _fetch_yfinance_bars(code: str, days: int, mkt: str,
                         audit: AuditContext) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    try:
        import yfinance as yf  # type: ignore

        ticker = to_yf_symbol(code, mkt)
        end = datetime.now()
        start = end - timedelta(days=days)
        df = yf.download(ticker, start=start, end=end, progress=False, auto_adjust=True)
        if df is None or df.empty:
            raise ValueError("yfinance 返回空数据")
        if isinstance(df.columns, __import__("pandas").MultiIndex):
            first = [str(c[0]).strip() for c in df.columns]
            if "Close" in first or "close" in first:
                df = df.copy()
                df.columns = [str(c[0]).strip() for c in df.columns]
        df = df.reset_index()
        df.columns = [str(c).strip() for c in df.columns]
        return df.to_dict("records"), _bar_meta("yfinance", [], "auto_adjust", "yfinance")
    except ImportError:
        msg = "yfinance: 未安装，请 pip install yfinance"
        audit.add("yfinance 未安装", "无可用行情源", "high")
        return [], _bar_meta("", [msg], "", "yfinance")
    except Exception as exc:  # noqa: BLE001
        msg = f"yfinance: {type(exc).__name__}: {exc}"
        audit.add("yfinance 行情失败", str(exc), "high")
        return [], _bar_meta("", [msg], "", "yfinance")


def fetch_bars_detailed(
    code: str, days: int, audit: AuditContext, market: Optional[str] = None,
    quote_source: Optional[str] = None,
) -> dict[str, Any]:
    """返回 {"rows", "meta"}；meta 中 actual_source 为真正产出数据的源。"""
    mkt = detect_market(code, market)
    qs = (quote_source or "auto").strip().lower()
    if qs not in ("auto", "sina", "em", "yfinance"):
        qs = "auto"
    failures: list[str] = []

    if mkt == "cn" and qs in ("auto", "sina", "em"):
        rows, meta = _fetch_a_bars_detailed(code, days, audit, qs)
        if rows:
            return {"rows": rows, "meta": meta}
        failures.extend(meta.get("failure_reason") or [])
        if qs in ("sina", "em"):
            return {"rows": [], "meta": _bar_meta("", failures, "", qs)}

    if mkt == "hk" and qs in ("auto", "em"):
        if qs == "em":
            failures.append("em: 东财数据源仅用于 A 股，港股按 AkShare 港股接口采集")
        try:
            import akshare as ak  # type: ignore

            hist_fn = getattr(ak, "stock_hk_hist_em", None) or getattr(ak, "stock_hk_hist", None)
            if hist_fn is None:
                raise AttributeError("AkShare 中找不到港股历史行情接口")
            digits = "".join(ch for ch in str(code) if ch.isdigit()).zfill(5)
            end = datetime.now().strftime("%Y%m%d")
            start = (datetime.now() - timedelta(days=days)).strftime("%Y%m%d")
            df = hist_fn(symbol=digits, period="daily", start_date=start, end_date=end, adjust="qfq")
            if df is None or df.empty:
                raise ValueError("AkShare 返回空数据")
            return {"rows": df.to_dict("records"), "meta": _bar_meta("akshare_hk", failures, "qfq", qs)}
        except ImportError as exc:
            msg = f"akshare_hk: 未安装（{exc}）"
            failures.append(msg)
            audit.add("AkShare 未安装", "跳过 AkShare 港股行情源", "info")
        except Exception as exc:  # noqa: BLE001
            msg = f"akshare_hk: {type(exc).__name__}: {exc}"
            failures.append(msg)
            audit.add("AkShare 行情失败", str(exc), "medium")

    if qs in ("auto", "yfinance") or (mkt == "hk" and qs == "em"):
        rows, meta = _fetch_yfinance_bars(code, days, mkt, audit)
        if rows:
            meta["failure_reason"] = failures + (meta.get("failure_reason") or [])
            return {"rows": rows, "meta": meta}
        failures.extend(meta.get("failure_reason") or [])

    return {"rows": [], "meta": _bar_meta("", failures, "", qs)}


def fetch_bars_default(
    code: str, days: int, audit: AuditContext, market: Optional[str] = None,
    quote_source: Optional[str] = None,
) -> list[dict[str, Any]]:
    """兼容旧接口：只返回行情行；来源元数据请用 fetch_bars_detailed。"""
    return fetch_bars_detailed(code, days, audit, market, quote_source)["rows"]


def fetch_consensus_default(
    code: str, audit: AuditContext, market: Optional[str] = None
) -> dict[str, Any]:
    mkt = detect_market(code, market)
    default_trading_ccy = "CNY" if mkt == "cn" else "HKD"
    result: dict[str, Any] = {"trading_currency": default_trading_ccy,
                              "financial_currency": default_trading_ccy}
    try:
        import yfinance as yf  # type: ignore

        ticker = to_yf_symbol(code, mkt)
        info = yf.Ticker(ticker).info or {}
        trading_ccy = str(info.get("currency") or default_trading_ccy)
        eps_ccy = str(info.get("financialCurrency") or trading_ccy)
        result.update(
            {
                "company_name": info.get("shortName", ticker),
                "trailing_pe": info.get("trailingPE"),
                "forward_pe": info.get("forwardPE"),
                "forward_eps": info.get("forwardEps"),
                "eps_currency": eps_ccy,
                "financial_currency": eps_ccy,
                "trading_currency": trading_ccy,
                "target_low": info.get("targetLowPrice"),
                "target_currency": trading_ccy,
            }
        )
    except ImportError:
        audit.add("yfinance 未安装", "一致预期全部缺失", "info")
    except Exception as exc:  # noqa: BLE001
        audit.add("一致预期获取失败", str(exc), "medium")

    # 只在 EPS 币种与交易币种不同时才需要汇率；按实际币种对动态取数
    eps_ccy = str(result.get("eps_currency") or result["financial_currency"])
    trading_ccy = str(result["trading_currency"])
    if eps_ccy and trading_ccy and eps_ccy != trading_ccy:
        pair = f"{eps_ccy}{trading_ccy}=X"
        try:
            import yfinance as yf  # type: ignore

            fx_df = yf.download(pair, period="5d", progress=False)
            if fx_df is None or fx_df.empty:
                raise ValueError("汇率序列为空")
            last = fx_df["Close"].iloc[-1]
            if hasattr(last, "iloc"):
                last = last.iloc[0]
            result["fx_to_trading"] = float(last)
            result["fx_pair"] = pair
        except Exception as exc:  # noqa: BLE001
            audit.add(f"{pair} 汇率获取失败", f"{exc}，相关锚点将被跳过", "medium")
    return result


# ---------------------------------------------------------------- 主流程


def run_pipeline(
    code: str = "09992",
    *,
    raw_bars: Optional[list[dict[str, Any]]] = None,
    consensus: Optional[dict[str, Any]] = None,
    bars_provider: Optional[Callable[[str, int, AuditContext], list[dict[str, Any]]]] = None,
    consensus_provider: Optional[Callable[[str, AuditContext], dict[str, Any]]] = None,
    days: int = 500,
    market: Optional[str] = None,
    quote_source: Optional[str] = None,
) -> dict[str, Any]:
    audit = AuditContext()
    mkt = detect_market(code, market)
    if raw_bars is not None:
        raw = raw_bars
        bar_source = _bar_meta("injected", [], "caller-supplied", quote_source or "injected")
    elif bars_provider is not None:
        raw = bars_provider(code, days, audit)
        bar_source = _bar_meta("bars_provider", [], "caller-supplied", quote_source or "provider")
    else:
        detailed = fetch_bars_detailed(code, days, audit, market=mkt, quote_source=quote_source)
        raw = detailed["rows"]
        bar_source = detailed["meta"]
    bars = normalize_bars(raw, audit)
    if not bars:
        return {"error": "无可用行情数据", "audit_log": audit.dump()}

    if consensus is not None:
        cons = consensus
    elif consensus_provider is not None:
        cons = consensus_provider(code, audit)
    else:
        cons = fetch_consensus_default(code, audit, market=mkt)
    tech = compute_technicals(bars, audit)
    aligned = align_currency(cons, audit)
    zones = derive_price_zones(tech, aligned, audit)

    return {
        "meta": {
            "ticker": to_yf_symbol(code, mkt),
            "market": mkt,
            "company_name": cons.get("company_name", code),
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "trading_currency": aligned["trading_currency"],
        },
        "consensus_and_fx": {**cons, **aligned},
        "technicals": tech,
        "price_zones": zones,
        "bar_source": bar_source,
        "audit_log": audit.dump(),
    }


# ---------------------------------------------------------------- 离线样例与自检


def demo_bars(code: str = "09992", days: int = 500) -> list[dict[str, Any]]:
    rng = random.Random(sum(ord(c) for c in code) + days)
    start = date.today() - timedelta(days=int(days * 1.45))
    price = 100.0
    out: list[dict[str, Any]] = []
    d = start
    while len(out) < days:
        if d.weekday() < 5:
            price *= 1.0 + rng.gauss(0.0004, 0.022)
            o = price * (1 + rng.gauss(0, 0.004))
            c = price
            hi = max(o, c) * (1 + abs(rng.gauss(0, 0.006)))
            lo = min(o, c) * (1 - abs(rng.gauss(0, 0.006)))
            out.append(
                {
                    "date": d.isoformat(),
                    "open": round(o, 3),
                    "high": round(hi, 3),
                    "low": round(lo, 3),
                    "close": round(c, 3),
                    "volume": int(rng.uniform(2e6, 9e6)),
                }
            )
        d += timedelta(days=1)
    return out


def demo_consensus() -> dict[str, Any]:
    return {
        "company_name": "DEMO_TOY（离线样例）",
        "trading_currency": "HKD",
        "eps_currency": "CNY",
        "financial_currency": "CNY",
        "fx_to_trading": 1.09,
        "forward_eps": 3.1,
        "target_low": 34.0,
        "target_mean": 46.0,
        "target_high": 62.0,
    }


# ---------------------------------------------------------------- HTML 报告渲染


_REPORT_CSS = """
:root{--ink:#0f172a;--muted:#64748b;--line:#e2e8f0;--bg:#f1f5f9;--card:#ffffff;
--blue:#1d4ed8;--red:#c0392b;--green:#1e8449;}
*{box-sizing:border-box;}
body{margin:0;padding:28px 18px 48px;background:var(--bg);color:var(--ink);
font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;
font-size:14px;line-height:1.6;}
.report{max-width:980px;margin:0 auto;}
header{padding:26px 30px;background:var(--card);border:1px solid var(--line);border-radius:14px;
box-shadow:0 1px 3px rgba(15,23,42,.05);}
.eyebrow{font-size:11px;letter-spacing:.16em;text-transform:uppercase;color:var(--blue);font-weight:700;}
h1{margin:8px 0 4px;font-size:28px;line-height:1.25;}
h1 span{font-size:15px;color:var(--muted);font-weight:500;margin-left:10px;}
.meta{color:var(--muted);font-size:12px;}
h2{font-size:15px;margin:0 0 14px;padding-left:10px;border-left:3px solid var(--blue);}
.stats{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin:16px 0;}
.stat{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px;}
.stat .label{font-size:11px;color:var(--muted);}
.stat .value{font-size:21px;font-weight:700;margin:4px 0 2px;font-variant-numeric:tabular-nums;}
.stat .sub{font-size:11px;color:var(--muted);}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:20px 22px;margin-bottom:16px;}
.grid2{display:grid;grid-template-columns:1.05fr .95fr;gap:16px;}
table{width:100%;border-collapse:collapse;font-size:13px;}
th,td{text-align:left;padding:8px 10px;border-bottom:1px solid var(--line);vertical-align:top;}
th{color:var(--muted);font-weight:600;font-size:11px;letter-spacing:.04em;background:#f8fafc;}
td.num{text-align:right;font-variant-numeric:tabular-nums;}
.zone-A{border-left:3px solid #3b82f6;}.zone-B{border-left:3px solid #8b5cf6;}
.zone-C{border-left:3px solid #64748b;}
.anchors{font-size:11px;color:var(--muted);line-height:1.5;}
.pill{display:inline-block;padding:1px 8px;border-radius:999px;font-size:11px;font-weight:600;}
.pill.ok{background:#dcfce7;color:#166534;}.pill.warn{background:#fef3c7;color:#92400e;}
.up{color:var(--red);font-weight:600;}.down{color:var(--green);font-weight:600;}
.flat{color:var(--muted);}
.empty{padding:30px;text-align:center;color:var(--muted);background:#f8fafc;border-radius:8px;}
.audit{display:flex;gap:10px;padding:10px 12px;border:1px solid var(--line);border-radius:8px;margin-bottom:8px;}
.audit .code{font-size:11px;color:var(--muted);min-width:32px;font-family:ui-monospace,monospace;}
.audit .body{flex:1;}.audit .title{font-weight:600;font-size:13px;}
.audit .detail{font-size:12px;color:var(--muted);}
.sev-high{color:var(--red);}.sev-medium{color:#b45309;}.sev-info{color:var(--blue);}
footer{color:var(--muted);font-size:11px;text-align:center;padding:10px 4px;}
@media(max-width:760px){.stats{grid-template-columns:repeat(2,1fr);}.grid2{grid-template-columns:1fr;}}
"""


def _fmt(value: Any, digits: int = 2, suffix: str = "") -> str:
    if value is None:
        return "—"
    if isinstance(value, float) and not math.isfinite(value):
        return "—"
    if isinstance(value, (int, float)):
        return f"{value:,.{digits}f}{suffix}"
    return html_lib.escape(str(value))


def _sign_class(value: Any) -> str:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "flat"
    return "up" if v > 0 else "down" if v < 0 else "flat"


def _sparkline(series: list[dict[str, Any]]) -> str:
    if not series:
        return '<div class="empty">近 10 日走势数据缺失</div>'
    closes = [float(s["close"]) for s in series if s.get("close") is not None]
    if len(closes) < 2:
        return '<div class="empty">走势样本不足</div>'
    width, height = 620, 210
    left, right, top, bottom = 52, 16, 18, 30
    pw, ph = width - left - right, height - top - bottom
    lo, hi = min(closes), max(closes)
    pad = (hi - lo) * 0.18 if hi > lo else max(hi * 0.01, 1.0)
    lo, hi = lo - pad, hi + pad

    def xpos(i: int) -> float:
        return left + (pw * i / (len(closes) - 1) if len(closes) > 1 else pw / 2)

    def ypos(v: float) -> float:
        return top + ph * (1 - (v - lo) / (hi - lo))

    parts = [
        f'<svg viewBox="0 0 {width} {height}" width="100%" height="auto" '
        f'role="img" aria-label="近 10 日收盘价走势">'
    ]
    for i in range(5):
        gy = top + ph * i / 4
        label = hi - (hi - lo) * i / 4
        parts.append(
            f'<line x1="{left}" y1="{gy:.1f}" x2="{width-right}" y2="{gy:.1f}" stroke="#e2e8f0" stroke-width="1"/>'
            f'<text x="{left-8}" y="{gy+4:.1f}" text-anchor="end" font-size="10" fill="#64748b">{label:.1f}</text>'
        )
    points = " ".join(f"{xpos(i):.1f},{ypos(v):.1f}" for i, v in enumerate(closes))
    parts.append(f'<polyline points="{points}" fill="none" stroke="#2563eb" stroke-width="2.5" stroke-linejoin="round"/>')
    for i, v in enumerate(closes):
        color = "#c0392b" if i > 0 and v > closes[i - 1] else "#1e8449" if i > 0 and v < closes[i - 1] else "#64748b"
        parts.append(f'<circle cx="{xpos(i):.1f}" cy="{ypos(v):.1f}" r="3.5" fill="{color}"/>')
    for idx in (0, len(series) - 1):
        if 0 <= idx < len(series):
            label = html_lib.escape(str(series[idx].get("date", "")))
            anchor = "start" if idx == 0 else "end"
            parts.append(
                f'<text x="{xpos(idx):.1f}" y="{height-8}" text-anchor="{anchor}" font-size="10" fill="#64748b">{label}</text>'
            )
    parts.append("</svg>")
    return "".join(parts)


def render_html(result: dict[str, Any]) -> str:
    """把 run_pipeline 的结果渲染为单文件 HTML（内联 CSS/SVG，无外部依赖）。"""
    esc = html_lib.escape

    def shell(title: str, body: str) -> str:
        return (
            "<!DOCTYPE html>\n<html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            f"<title>{esc(title)}</title><style>{_REPORT_CSS}</style></head><body>"
            f"<div class=\"report\">{body}</div></body></html>\n"
        )

    if result.get("error"):
        body = (
            '<header><div class="eyebrow">EQUITY RESEARCH · PHASE 1 QUANT</div>'
            "<h1>报告生成失败</h1></header>"
            f'<section class="card"><p>{esc(str(result["error"]))}</p></section>'
        )
        return shell("报告生成失败", body)

    meta = result.get("meta", {})
    tech = result.get("technicals", {})
    cons = result.get("consensus_and_fx", {})
    zone_data = result.get("price_zones", {})
    audits = result.get("audit_log", [])
    ind = tech.get("indicators", {})
    vol = tech.get("volatility", {})
    zones = zone_data.get("zones", [])
    currency = meta.get("trading_currency", "")
    latest = tech.get("latest_close")

    company = esc(str(meta.get("company_name", "未知公司")))
    ticker = esc(str(meta.get("ticker", "")))
    title = f"{meta.get('company_name', '研究报告')} {meta.get('ticker', '')} 量化报告"

    def stat(label: str, value: str, sub: str = "") -> str:
        return (
            f'<div class="stat"><div class="label">{esc(label)}</div>'
            f'<div class="value">{value}</div><div class="sub">{sub}</div></div>'
        )

    mid_by_tier = {z.get("tier"): z.get("mid_price") for z in zones}
    a_mid, b_mid = mid_by_tier.get("A_aggressive"), mid_by_tier.get("B_base")
    dist_a = (a_mid / latest - 1) * 100 if a_mid and latest else None
    dist_b = (b_mid / latest - 1) * 100 if b_mid and latest else None
    stats = (
        '<div class="stats">'
        + stat("最新收盘", f"{_fmt(latest)}{esc(' ' + currency) if currency else ''}",
               f"截至 {esc(str(tech.get('latest_date', '—')))}")
        + stat("A 档中位价", _fmt(a_mid), f'<span class="{_sign_class(dist_a)}">{_fmt(dist_a, suffix="%")}</span> 距现价')
        + stat("B 档中位价", _fmt(b_mid), f'<span class="{_sign_class(dist_b)}">{_fmt(dist_b, suffix="%")}</span> 距现价')
        + stat("20 日年化波动", _fmt(vol.get("annualized_20d_pct"), suffix="%"),
               f"{tech.get('bars_verified', '—')} 根有效日线")
        + "</div>"
    )

    zone_rows = []
    for z in zones:
        tier = esc(str(z.get("tier", "")))
        key = "A" if "A_" in tier else "B" if "B_" in tier else "C"
        rng = z.get("range")
        rng_text = f"{_fmt(rng[0])} – {_fmt(rng[1])}" if rng and len(rng) == 2 else "—"
        dist = z.get("distance_from_close_pct")
        anchors = "<br>".join(esc(str(a)) for a in z.get("anchoring_models", [])) or "—"
        zone_rows.append(
            f'<tr class="zone-{key}"><td><strong>{esc(str(z.get("label", tier)))}</strong></td>'
            f'<td class="num">{rng_text}</td><td class="num">{_fmt(z.get("mid_price"))}</td>'
            f'<td class="num"><span class="{_sign_class(dist)}">{_fmt(dist, suffix="%")}</span></td>'
            f'<td class="num">{z.get("valid_anchor_count", 0)}</td>'
            f'<td class="num">{_fmt(z.get("anchor_spread_pct"), suffix="%")}</td>'
            f'<td class="anchors">{anchors}</td></tr>'
        )
    order_ok = zone_data.get("zone_order_valid")
    pill = '<span class="pill ok">顺序正常 C&lt;B&lt;A</span>' if order_ok else '<span class="pill warn">档位倒挂 / 锚点异常</span>'
    zone_table = (
        '<section class="card"><h2>三档参考价位</h2>' + pill
        + '<table><thead><tr><th>档位</th><th>锚点区间</th><th>中位价</th><th>距现价</th>'
          '<th>有效锚点</th><th>锚点分歧</th><th>锚点明细</th></tr></thead><tbody>'
        + "".join(zone_rows) + "</tbody></table></section>"
    )

    chart = (
        '<section class="card"><h2>近 10 日收盘走势</h2>'
        + _sparkline(tech.get("recent_10_series", []))
        + '<div class="anchors">红点/红线表示上涨，绿点表示下跌（A 股/港股习惯配色）。</div></section>'
    )

    indicator_rows = [
        ("最新收盘", _fmt(latest)), ("年内盘中低点", _fmt(tech.get("period_low_ytd"))),
        ("SMA5 / SMA10 / SMA20", f"{_fmt(ind.get('sma5'))} / {_fmt(ind.get('sma10'))} / {_fmt(ind.get('sma20'))}"),
        ("SMA50 / SMA200", f"{_fmt(ind.get('sma50'))} / {_fmt(ind.get('sma200'))}"),
        ("布林下轨 2σ / 3σ", f"{_fmt(ind.get('bb_lower_2s'))} / {_fmt(ind.get('bb_lower_3s'))}"),
        ("RSI(14)", _fmt(ind.get("rsi14"))),
        ("20 日年化波动 / 1σ", f"{_fmt(vol.get('annualized_20d_pct'), suffix='%')} / {_fmt(vol.get('one_sigma_20d_price'))}"),
        ("近 20 日跌/涨量比", _fmt(tech.get("volume_structure", {}).get("down_up_vol_ratio_20d"))),
    ]
    extreme = tech.get("extreme_drop_history", {})
    indicator_rows.append(("区间最大单日跌幅", f"{_fmt(extreme.get('drop_pct'), suffix='%')} ({esc(str(extreme.get('date', '—')))})"))
    ind_table = (
        '<section class="card"><h2>技术指标</h2><table><tbody>'
        + "".join(f"<tr><td>{esc(k)}</td><td class=\"num\">{v}</td></tr>" for k, v in indicator_rows)
        + "</tbody></table></section>"
    )

    fx_rows = [
        ("交易币种 / 财报币种", f"{esc(str(cons.get('trading_currency', '—')))} / {esc(str(cons.get('eps_currency', '—')))}"),
        ("汇率（财报→交易）", _fmt(cons.get("fx_to_trading"), digits=4)),
        ("前瞻 EPS（原币 → 折算）", f"{_fmt(cons.get('forward_eps'), digits=3)} → {_fmt(cons.get('forward_eps_adj'), digits=3)}"),
        ("机构目标价 低 / 中 / 高", f"{_fmt(cons.get('target_low'))} / {_fmt(cons.get('target_mean'))} / {_fmt(cons.get('target_high'))}"),
        ("TTM PE / Forward PE", f"{_fmt(cons.get('trailing_pe'))} / {_fmt(cons.get('forward_pe'))}"),
    ]
    cons_table = (
        '<section class="card"><h2>一致预期与汇率</h2><table><tbody>'
        + "".join(f"<tr><td>{esc(k)}</td><td class=\"num\">{v}</td></tr>" for k, v in fx_rows)
        + "</tbody></table></section>"
    )

    audit_items = []
    for item in audits:
        sev = str(item.get("severity", "info"))
        cn = {"high": "高", "medium": "中", "info": "提示"}.get(sev, sev)
        audit_items.append(
            f'<div class="audit"><span class="code">{esc(str(item.get("code", "")))}</span>'
            f'<span class="body"><span class="title sev-{esc(sev)}">[{cn}] {esc(str(item.get("title", "")))}</span>'
            f'<div class="detail">{esc(str(item.get("detail", "")))}</div></span></div>'
        )
    audit_section = (
        '<section class="card"><h2>审计备忘</h2>'
        + ("".join(audit_items) if audit_items else '<div class="empty">本次运行无审计告警</div>')
        + "</section>"
    )

    header = (
        '<header><div class="eyebrow">EQUITY RESEARCH · PHASE 1 QUANT</div>'
        f'<h1>{company}<span>{ticker}</span></h1>'
        f'<div class="meta">生成于 {esc(str(meta.get("generated_at", "—")))} · '
        f'交易币种 {esc(currency or "—")} · 数据为多源采集后确定性计算结果</div></header>'
    )
    footer = '<footer>本报告仅供研究参考，不构成任何投资建议。价位区间为模型推导结果，非目标价预测。</footer>'
    body = (
        header + stats
        + '<div class="grid2">' + zone_table + chart + '</div>'
        + '<div class="grid2">' + ind_table + cons_table + '</div>'
        + audit_section + footer
    )
    return shell(title, body)


def self_test() -> None:
    checks: list[str] = []

    mapped = {c: to_yf_hk(c) for c in ("09992", "00700", "00005", "0700")}
    assert mapped == {"09992": "9992.HK", "00700": "0700.HK", "00005": "0005.HK", "0700": "0700.HK"}
    checks.append("代码映射: 09992->9992.HK 等 5 位港股代码转 Yahoo 4 位正确")

    bars = normalize_bars(demo_bars(), AuditContext())
    assert len(bars) == 500
    checks.append("行情清洗: 500 根有效日线")

    result = run_pipeline(raw_bars=demo_bars(), consensus=demo_consensus())
    json.dumps(result, ensure_ascii=False, allow_nan=False)  # 关键：输出必须是合法 JSON
    checks.append("全流程输出: 无 NaN/Inf，严格 JSON 合法")

    tech = result["technicals"]
    assert tech["indicators"]["sma200"] is not None
    assert tech["volatility"]["annualized_20d_pct"] is not None
    assert result["price_zones"]["zone_order_valid"] is True
    checks.append("指标与区间: SMA200/波动率可用，C<B<A 顺序成立")

    eps_anchor = [a for z in result["price_zones"]["zones"] if z["tier"] == "B_base" for a in z["anchoring_models"]]
    assert result["consensus_and_fx"]["forward_eps_adj"] == 3.38  # 3.1 CNY * 1.09 = 3.379 HKD
    assert any("40.56" in a for a in eps_anchor), eps_anchor  # 3.38 HKD * 12 = 40.56
    checks.append("币种对齐: 3.1 CNY EPS 已换算为 3.38 HKD 后参与锚点")

    short = run_pipeline(raw_bars=demo_bars(days=30), consensus=demo_consensus())
    json.dumps(short, ensure_ascii=False, allow_nan=False)
    assert short["technicals"]["indicators"]["sma200"] is None
    checks.append("短样本降级: SMA200 置 None 并写审计，不抛异常")

    no_fx = dict(demo_consensus())
    no_fx.pop("fx_to_trading")
    audit = AuditContext()
    aligned = align_currency(no_fx, audit)
    assert aligned["forward_eps_adj"] is None and any("换算失败" in i.title for i in audit.items)
    checks.append("汇率缺失: 跳过 EPS 锚点并审计，未使用硬编码 1.09")

    high_target = dict(demo_consensus())
    high_target["target_low"] = 200.0  # 远高于样例现价 43 左右
    hi_audit = AuditContext()
    hi_zones = derive_price_zones(result["technicals"], align_currency(high_target, hi_audit), hi_audit)
    c_zone = next(z for z in hi_zones["zones"] if z["tier"] == "C_deep_value")
    assert "机构最低目标价" not in " ".join(c_zone["anchoring_models"])
    assert any("高于现价" in i.title for i in hi_audit.items)
    checks.append("高位锚点过滤: 高于现价的机构目标价不作为深度价值买入锚")

    bad_audit = AuditContext()
    bad_raw = demo_bars()[:3] + [{"date": "2026-01-05", "open": 10, "high": 9, "low": 11, "close": 10, "volume": 1}]
    cleaned = normalize_bars(bad_raw, bad_audit)
    assert len(cleaned) == 3 and bad_audit.items
    checks.append("坏行隔离: OHLC 非法行被丢弃并记录审计")

    html_text = render_html(result)
    assert html_text.startswith("<!DOCTYPE html>") and "DEMO_TOY" in html_text
    assert "NaN" not in html_text and "None" not in html_text
    evil = dict(result)
    evil["meta"] = dict(result["meta"])
    evil["meta"]["company_name"] = "<script>alert(1)</script>"
    assert "<script>" not in render_html(evil)
    assert "报告生成失败" in render_html({"error": "no data"})
    checks.append("HTML 报告: 单文件生成、无 NaN、公司名转义与错误页正常")

    for line in checks:
        print(f"PASS  {line}")
    print(f"\n{len(checks)}/{len(checks)} 项自检通过")


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Phase 1 量化管线 v2")
    parser.add_argument("--ticker", default="09992", help="港股代码，如 09992")
    parser.add_argument("--days", type=int, default=500)
    parser.add_argument("--demo", action="store_true", help="使用离线样例数据")
    parser.add_argument("--self-test", action="store_true", help="运行离线自检")
    parser.add_argument("--out", help="将 JSON 写入文件")
    parser.add_argument("--html", help="输出单文件 HTML 报告到指定路径")
    args = parser.parse_args(argv)

    if args.self_test:
        self_test()
        return 0

    if args.demo:
        result = run_pipeline(args.ticker, raw_bars=demo_bars(args.ticker, args.days), consensus=demo_consensus())
    else:
        result = run_pipeline(args.ticker, days=args.days)

    text = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
        print(f"JSON 已写入 {args.out}")
    if args.html:
        with open(args.html, "w", encoding="utf-8") as fh:
            fh.write(render_html(result))
        print(f"HTML 报告已写入 {args.html}")
    if not args.out and not args.html:
        print(text)
    return 0 if "error" not in result else 1


if __name__ == "__main__":
    sys.exit(main())
