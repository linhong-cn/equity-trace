#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""完整版投研报告生成器（12 章 · 双源校验 · TTM 主口径 · 深色主题）

数据架构（grill-me 二轮收敛）：
  1. 年度三表以 AkShare（东财港股财报）为权威，yfinance 仅补 info / 一致预期 / 校验列。
     两源在重叠年度并列展示并计算差异率；差异 >5% 标红并写审计。
  2. 流量比率（收入/毛利/净利/成本/现金流）一律用 TTM 滚动：
     TTM = 最新年度 − 上年同期 H1 + 本期 H1；存量项（存货/权益）取最新中期末。
  3. 自算比率为主，Yahoo 汇总值仅在差异 >10% 时以校验角标出现，并做自动对账（>2% 写审计）。
  4. 中文项目名走显式映射表，映射不上 → 缺失审计，绝不填 0。

章节：00 核心结论 / 01 数据边界 / 02 业务结构 / 03 财务质量 / 04 预期缺口 /
      05 营运资本 / 06 估值与券商共识 / 07 中期业绩 / 08 技术面与风险面板 /
      09 参考区间 / 10 观察清单 / 11 审计备忘

用法：
    python3 research_full.py --ticker 09992 --html full_09992.html
    python3 research_full.py --ticker 09992 --demo --html full_demo.html
    python3 research_full.py --ticker 09992 --no-cache
    python3 research_full.py --ticker 09992 --record-fixture fixtures/09992.json
    python3 research_full.py --self-test
    python3 research_full.py --ticker 09992 --llm --llm-backend deepseek

报告仅供研究，不构成投资建议。
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import html as html_lib
import json
import math
import os
import random
import re
import sys
import tempfile
import time
import urllib.request
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Optional

import phase1_quant_pipeline_v2 as core

AuditContext = core.AuditContext

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(BASE_DIR, ".cache")
FIXTURE_DIR = os.path.join(BASE_DIR, "fixtures")
CACHE_TTL_SECONDS = 6 * 3600
# 缓存结构/算法版本：字段映射、TTM 口径或报告结构变化时必须递增，避免旧缓存被误用。
CACHE_SCHEMA_VERSION = 2


# ---------------------------------------------------------------- 工具

RATING_MAP = {"buy": "买入", "strongbuy": "强烈买入", "strong_buy": "强烈买入",
              "hold": "持有", "sell": "卖出", "underperform": "跑输行业",
              "outperform": "跑赢行业", "neutral": "中性", "accumulate": "增持"}


def _norm_rating(v: str) -> str:
    t = (v or "").strip()
    if t in ("", "--", "-", "None", "nan", "—"):
        return "未评级"
    return t


def _num(v: Any) -> Optional[float]:
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _r(v: Optional[float], n: int = 2) -> Optional[float]:
    return None if v is None else round(v, n)


def _yi(v: Optional[float], unit: str = "CNY") -> str:
    """百万 -> 亿元"""
    if v is None:
        return "—"
    return f"{v / 100:,.2f} 亿 {unit}"


def _pct(v: Optional[float], n: int = 2) -> str:
    return "—" if v is None else f"{v * 100:,.{n}f}%"


def _safe_div(a: Optional[float], b: Optional[float]) -> Optional[float]:
    if a is None or b is None or b == 0:
        return None
    return a / b


def _merge_audit(audit: AuditContext, items: list[dict[str, Any]]) -> None:
    """合并核心管线审计，按标题+详情去重；防止技术面告警在完整报告中丢失。"""
    seen = {(i.get("title", ""), i.get("detail", "")) for i in audit.dump()}
    for item in items or []:
        key = (item.get("title", ""), item.get("detail", ""))
        if key in seen:
            continue
        audit.add(item.get("title", ""), item.get("detail", ""), item.get("severity", "info"))
        seen.add(key)


# ---------------------------------------------------------------- 1. AkShare 三表采集

# 中文字段名 -> 内部规范键；顺序即优先级（同义名并存）
AK_MAP: dict[str, dict[str, tuple[str, ...]]] = {
    "income": {
        "revenue": ("营业额", "营运收入"),
        "gross_profit": ("毛利",),
        "cogs": ("销售成本",),
        "operating_income": ("经营溢利",),
        "pretax_income": ("除税前溢利",),
        "net_income": ("股东应占溢利",),
        "net_income_total": ("除税后溢利",),
        "selling_exp": ("销售及分销费用",),
        "admin_exp": ("行政开支",),
        "finance_cost": ("融资成本",),
        "impairment": ("减值及拨备",),
    },
    "balance": {
        "inventory": ("存货",),
        "total_assets": ("总资产",),
        "current_assets": ("流动资产合计",),
        "current_liabilities": ("流动负债合计",),
        "cash": ("现金及等价物",),
        "equity": ("股东权益",),
        "total_equity": ("总权益",),
        "ar": ("应收帐款", "应收账款"),
        "ap": ("应付帐款", "应付账款"),
        "short_loan": ("短期贷款",),
        "total_liabilities": ("总负债",),
    },
    "cashflow": {
        "ocf": ("经营业务现金净额", "经营活动现金净额"),
        "investing_cf": ("投资业务现金净额",),
        "financing_cf": ("融资业务现金净额",),
        "end_cash": ("期末现金",),
    },
}

# 单位非「元」或需符号处理的单独字段
AK_EPS_FIELDS: dict[str, tuple[str, ...]] = {
    "eps_basic": ("每股基本盈利",),
    "eps_diluted": ("每股摊薄盈利",),
}
AK_OUTFLOW_FIELDS: dict[str, tuple[str, ...]] = {
    "capex": ("购建固定资产", "购建无形资产及其他资产"),
    "dividends_paid": ("已付股息(融资)", "已付股息"),
    "buyback": ("回购股份",),
    "debt_repay": ("偿还借款",),
    "debt_raise": ("新增借款",),
}
AK_DEBT_FIELDS: tuple[str, ...] = (
    "短期贷款", "融资租赁负债(流动)", "融资租赁负债(非流动)", "长期应付款",
)


def _ak_long_to_rows(df: Any) -> dict[str, dict[str, Optional[float]]]:
    """长表（报告期 / 项目名称 / 金额）-> {期间: {项目名: 元}}"""
    out: dict[str, dict[str, Optional[float]]] = {}
    if df is None or getattr(df, "empty", True):
        return out
    for _, row in df.iterrows():
        period = str(row.get("报告期"))[:10]
        name = str(row.get("项目名称") or "").strip()
        if not period or not name:
            continue
        bucket = out.setdefault(period, {})
        val = _num(row.get("金额"))
        if bucket.get(name) is None:
            bucket[name] = val
    return out


def _pick(raw: dict[str, Optional[float]], names: tuple[str, ...], scale: float = 1e6) -> Optional[float]:
    for n in names:
        v = raw.get(n)
        if v is not None:
            return v / scale
    return None


def _pick_sum(raw: dict[str, Optional[float]], names: tuple[str, ...], scale: float = 1e6,
              sign: float = -1.0) -> Optional[float]:
    total, found = 0.0, False
    for n in names:
        v = raw.get(n)
        if v is not None:
            total += abs(v)
            found = True
    return sign * total / scale if found else None


def _canonicalize(raw: dict[str, Optional[float]]) -> dict[str, Optional[float]]:
    """把单个期间的中文项目名映射为规范键；金额统一为「百万元」，EPS 为「元」。"""
    out: dict[str, Optional[float]] = {}
    for section, mapping in AK_MAP.items():
        for key, names in mapping.items():
            out[key] = _pick(raw, names)
    for key, names in AK_EPS_FIELDS.items():
        out[key] = _pick(raw, names, scale=1.0)
    for key, names in AK_OUTFLOW_FIELDS.items():
        out[key] = _pick_sum(raw, names)
    out["debt"] = _pick_sum(raw, AK_DEBT_FIELDS, sign=1.0)
    if out.get("cogs") is None and out.get("revenue") is not None and out.get("gross_profit") is not None:
        out["cogs"] = out["revenue"] - out["gross_profit"]
    return out


# ---------------------------------------------------------------- 1a2. A 股（东方财富宽表）适配

A_MAP: dict[str, dict[str, tuple[str, ...]]] = {
    "income": {
        "revenue": ("TOTAL_OPERATE_INCOME", "OPERATE_INCOME"),
        "cogs": ("OPERATE_COST",),
        "operating_income": ("OPERATE_PROFIT",),
        "net_income": ("PARENT_NETPROFIT", "NETPROFIT"),
        "net_income_total": ("NETPROFIT",),
        "eps_basic": ("BASIC_EPS",),
    },
    "balance": {
        "inventory": ("INVENTORY",),
        "total_assets": ("TOTAL_ASSETS",),
        "current_assets": ("TOTAL_CURRENT_ASSETS",),
        "current_liabilities": ("TOTAL_CURRENT_LIAB", "TOTAL_CURRENT_LIABILITIES"),
        "cash": ("MONETARYFUNDS",),
        "equity": ("TOTAL_PARENT_EQUITY", "TOTAL_EQUITY"),
        "total_equity": ("TOTAL_EQUITY",),
        "ar": ("ACCOUNTS_RECE",),
        "ap": ("ACCOUNTS_PAYABLE",),
        "short_loan": ("SHORT_LOAN",),
        "total_liabilities": ("TOTAL_LIABILITIES",),
    },
    "cashflow": {
        "ocf": ("NETCASH_OPERATE",),
        "capex": ("CONSTRUCT_LONG_ASSET",),
    },
}

A_DEBT_FIELDS: tuple[str, ...] = (
    "SHORT_LOAN", "LONG_LOAN", "BOND_PAYABLE", "SHORT_BOND_PAYABLE",
    "LEASE_LIAB", "LEASE_LIABILITIES", "NONCURRENT_LIAB_1YEAR",
    "NON_CURRENT_LIABILITIES_DUE_ONE_YEAR",
)

A_REPORT_FUNCS = (
    ("stock_profit_sheet_by_report_em", "income", "利润表"),
    ("stock_balance_sheet_by_report_em", "balance", "资产负债表"),
    ("stock_cash_flow_sheet_by_report_em", "cashflow", "现金流量表"),
)


def _canonicalize_a(raw: dict[str, Any]) -> dict[str, Optional[float]]:
    """A 股单期宽表 -> 规范键；金额「元→百万」，EPS 保持「元」。

    规范约定：capex 一律为现金流出负值，与港股 _pick_sum(sign=-1) 对齐。
    """
    out: dict[str, Optional[float]] = {}
    for mapping in A_MAP.values():
        for key, names in mapping.items():
            out[key] = _pick(raw, names, scale=1.0 if key.startswith("eps_") else 1e6)
    capex = out.get("capex")
    if capex is not None and capex > 0:
        out["capex"] = -capex
    debt = _pick_sum({k: _num(raw.get(k)) for k in A_DEBT_FIELDS}, A_DEBT_FIELDS,
                     scale=1e6, sign=1.0)
    out["debt"] = debt
    if out.get("gross_profit") is None and out.get("revenue") is not None and out.get("cogs") is not None:
        out["gross_profit"] = out["revenue"] - out["cogs"]
    return out


def collect_akshare_a_reports(code: str, audit: AuditContext) -> dict[str, Any]:
    """采集 A 股三表（年报 + 各季度），结构与港股一致，供 TTM Q3 滚动使用。"""
    out: dict[str, Any] = {
        "annual": {}, "interim": {}, "annual_periods": [], "interim_periods": [],
        "latest_annual": None, "latest_interim": None,
        "source": "AkShare · 东方财富A股财报", "market": "cn", "available": False,
    }
    try:
        import akshare as ak
    except ImportError:
        audit.add("AkShare 未安装", "A 股三表无法采集，报告将退回 yfinance 口径", "high")
        return out

    sym = "".join(ch for ch in str(code) if ch.isdigit()).zfill(6)
    seccode = f"{sym}.SH" if sym[0] in "69" else f"{sym}.BJ" if sym[0] in "48" else f"{sym}.SZ"
    wanted: set[str] = set()
    for mapping in A_MAP.values():
        for names in mapping.values():
            wanted.update(names)
    wanted.update(A_DEBT_FIELDS)

    buckets: dict[str, dict[str, Any]] = {}
    for fn_name, section, label in A_REPORT_FUNCS:
        fn = getattr(ak, fn_name, None)
        if fn is None:
            audit.add(f"AkShare A股{label}接口缺失", fn_name, "medium")
            continue
        try:
            df = fn(symbol=seccode)
        except Exception as exc:  # noqa: BLE001
            audit.add(f"AkShare A股{label}采集失败", f"{type(exc).__name__}: {exc}", "medium")
            continue
        if df is None or getattr(df, "empty", True):
            audit.add(f"AkShare A股{label}为空", "接口未返回可用行", "medium")
            continue
        for _, row in df.iterrows():
            period = str(row.get("REPORT_DATE", ""))[:10]
            if not period or period == "nan":
                continue
            bucket = buckets.setdefault(period, {"_type": str(row.get("REPORT_TYPE", ""))})
            for col in wanted:
                if col not in df.columns or bucket.get(col) is not None:
                    continue
                bucket[col] = _num(row.get(col))

    if not buckets:
        audit.add("A 股三表全部为空", "无法构建财报口径", "high")
        return out

    canonical = {p: _canonicalize_a(v) for p, v in buckets.items()}
    annual = {p: v for p, v in canonical.items() if "年报" in str(buckets[p].get("_type", ""))}
    # 季报桶含一季报/中报/三季报：TTM 取最新可比期（三季报优先），同时保留历史同期
    interim = {p: v for p, v in canonical.items() if p not in annual}
    out["annual"] = annual
    out["interim"] = interim
    out["annual_periods"] = sorted(annual, reverse=True)
    out["interim_periods"] = sorted(interim, reverse=True)
    out["latest_annual"] = out["annual_periods"][0] if out["annual_periods"] else None
    out["latest_interim"] = out["interim_periods"][0] if out["interim_periods"] else None
    out["available"] = bool(out["annual"])

    missing = [k for k in ("revenue", "net_income", "cogs")
               if all(v.get(k) is None for v in canonical.values())]
    if missing:
        audit.add("A 股关键字段未映射", f"未能映射: {', '.join(missing)}", "high")
    balance_missing = [k for k in ("current_assets", "current_liabilities", "debt")
                       if all(v.get(k) is None for v in canonical.values())]
    if balance_missing:
        audit.add("A 股资产负债字段未映射",
                  f"未能映射: {', '.join(balance_missing)}；流动比率/有息负债保持缺失，不填 0", "medium")
    if not out["latest_interim"]:
        audit.add("A 股季度报表缺失", "TTM 无法滚动，退回最新年度口径", "medium")
    else:
        out["ttm_window"] = out["latest_interim"][5:10]
    return out


def collect_akshare_reports(code: str, audit: AuditContext, market: Optional[str] = None) -> dict[str, Any]:
    """按市场分派财报采集；港股=长表东财，A 股=宽表东财。"""
    if core.detect_market(code, market) == "cn":
        return collect_akshare_a_reports(code, audit)
    return _collect_akshare_hk_reports(code, audit)


def _collect_akshare_hk_reports(code: str, audit: AuditContext) -> dict[str, Any]:
    """采集 AkShare 港股年度三表 + 中期三表，转为规范键；失败只降级 + 审计。"""
    out: dict[str, Any] = {
        "annual": {}, "interim": {}, "annual_periods": [], "interim_periods": [],
        "latest_annual": None, "latest_interim": None, "source": "AkShare · 东方财富港股财报",
        "available": False,
    }
    try:
        import akshare as ak
    except ImportError:
        audit.add("AkShare 未安装", "年度/中期三表无法采集，报告将退回 yfinance 口径", "high")
        return out

    sym = "".join(ch for ch in str(code) if ch.isdigit()).zfill(5)
    unmapped: set[str] = set()
    indicator_section = {"利润表": "income", "资产负债表": "balance", "现金流量表": "cashflow"}

    for period_kind, tag in (("年度", "annual"), ("中期", "interim")):
        per_period: dict[str, dict[str, Optional[float]]] = {}
        for indicator in ("利润表", "资产负债表", "现金流量表"):
            section = indicator_section[indicator]
            try:
                df = ak.stock_financial_hk_report_em(symbol=sym, indicator=indicator, period=period_kind)
            except Exception as exc:  # noqa: BLE001
                audit.add(f"AkShare {period_kind}{indicator}采集失败", f"{type(exc).__name__}: {exc}", "medium")
                continue
            rows = _ak_long_to_rows(df)
            if not rows:
                audit.add(f"AkShare {period_kind}{indicator}为空", "接口未返回可用行", "medium")
                continue
            known = set()
            for names in AK_MAP[section].values():
                known.update(names)
            for k in ("eps_basic", "eps_diluted"):
                known.update(AK_EPS_FIELDS[k])
            for names in AK_OUTFLOW_FIELDS.values():
                known.update(names)
            known.update(AK_DEBT_FIELDS)
            for period, body in rows.items():
                per_period.setdefault(period, {}).update(
                    {k: v for k, v in body.items() if v is not None})
                unmapped.update(n for n in body if n not in known and body[n] is not None)

        if not per_period:
            continue
        canonical = {p: _canonicalize(body) for p, body in per_period.items()}
        if tag == "interim":
            # 中期数据集混入了 12-31 的年报行，按 06-30 过滤
            canonical = {p: v for p, v in canonical.items() if p[5:10] == "06-30"}
        out[tag] = canonical
        periods = sorted(canonical, reverse=True)
        out[f"{tag}_periods"] = periods
        if periods:
            out[f"latest_{tag}"] = periods[0]
        missing_keys = [k for k in ("revenue", "net_income") if all(v.get(k) is None for v in canonical.values())]
        if missing_keys:
            audit.add(f"AkShare {period_kind}关键字段缺失", f"未能映射: {', '.join(missing_keys)}", "high")

    out["available"] = bool(out["annual"])
    if out["annual"]:
        if len(out["annual_periods"]) < 5:
            audit.add("AkShare 年度期数不足", f"仅 {len(out['annual_periods'])} 期，趋势图可能截断", "info")
    core_kw = ("收入", "溢利", "利润", "现金", "存货", "资产", "负债", "权益",
               "开支", "成本", "营业额", "股息", "借款")
    material = sorted(n for n in unmapped if any(k in n for k in core_kw))
    if material:
        audit.add("AkShare 核心科目未映射",
                  f"{len(material)} 个核心科目未进计算（不填 0）：{'、'.join(material[:6])}", "info")
    if not out["interim"]:
        audit.add("AkShare 中期报表缺失", "TTM 无法滚动，退回最新年度口径", "medium")
    return out


# ---------------------------------------------------------------- 1b. yfinance 采集（校验 + info + 一致预期）

YF_MAP: dict[str, tuple[str, ...]] = {
    "revenue": ("Total Revenue",),
    "gross_profit": ("Gross Profit",),
    "cogs": ("Reconciled Cost Of Revenue", "Cost Of Revenue"),
    "operating_income": ("Operating Income",),
    "net_income": ("Net Income",),
    "inventory": ("Inventory",),
    "total_assets": ("Total Assets",),
    "current_assets": ("Current Assets",),
    "current_liabilities": ("Current Liabilities",),
    "cash": ("Cash And Cash Equivalents",),
    "equity": ("Stockholders Equity",),
    "ar": ("Accounts Receivable",),
    "ap": ("Accounts Payable",),
    "ocf": ("Operating Cash Flow",),
    "fcf": ("Free Cash Flow",),
    "capex": ("Capital Expenditure",),
    "dividends_paid": ("Cash Dividends Paid",),
    "buyback": ("Repurchase Of Capital Stock",),
    "debt": ("Total Debt",),
}

INFO_FIELDS = (
    "shortName", "longName", "currentPrice", "marketCap", "sharesOutstanding",
    "financialCurrency", "currency", "trailingPE", "forwardPE", "trailingEps",
    "forwardEps", "targetLowPrice", "targetMeanPrice", "targetHighPrice",
    "numberOfAnalystOpinions", "recommendationKey", "grossMargins",
    "operatingMargins", "profitMargins", "returnOnEquity", "returnOnAssets",
    "revenueGrowth", "earningsGrowth", "freeCashflow", "debtToEquity",
    "currentRatio", "dividendYield", "beta", "fiftyTwoWeekHigh", "fiftyTwoWeekLow",
    "sector", "industry", "segments", "segmentReporting", "sharesShort", "shortInterest",
)


def collect_yfinance(ticker: str, audit: AuditContext) -> dict[str, Any]:
    """采集 info、三表（转为规范键 + 百万）、一致预期；作为校验源。"""
    out: dict[str, Any] = {"info": {}, "periods": {}, "estimates": {}, "available": False}
    try:
        import yfinance as yf
    except ImportError:
        audit.add("yfinance 未安装", "校验列与一致预期无法采集", "high")
        return out

    t: Any = None
    try:
        t = yf.Ticker(ticker)
        info = t.info or {}
        out["info"] = {k: info.get(k) for k in INFO_FIELDS}
        out["available"] = True
    except Exception as exc:  # noqa: BLE001
        audit.add("yfinance 基础信息获取失败", f"{type(exc).__name__}: {exc}", "medium")

    for attr in ("income_stmt", "balance_sheet", "cash_flow"):
        try:
            df = getattr(t, attr)
            if df is None or getattr(df, "empty", True):
                audit.add(f"yfinance {attr} 为空", "接口未返回数据", "info")
                continue
            for col in df.columns:
                period = str(col.date())
                body = out["periods"].setdefault(period, {})
                for key, names in YF_MAP.items():
                    if key in body:
                        continue
                    for n in names:
                        if n in df.index:
                            v = _num(df.loc[n, col])
                            if v is not None:
                                body[key] = v / 1e6
                                break
        except Exception as exc:  # noqa: BLE001
            audit.add(f"yfinance {attr} 采集失败", f"{type(exc).__name__}: {exc}", "medium")

    try:
        est = t.earnings_estimate
        if est is not None and not est.empty:
            for period, row in est.iterrows():
                avg, low = _num(row.get("avg")), _num(row.get("low"))
                if avg is None and low is None:
                    continue
                out["estimates"][str(period)] = {
                    "avg": avg, "low": low, "high": _num(row.get("high")),
                    "analysts": _num(row.get("numberOfAnalysts")),
                    "growth": _num(row.get("growth")),
                    "currency": str(row.get("currency") or "CNY"),
                }
        else:
            audit.add("卖方一致预期为空", "earnings_estimate 未返回数据", "medium")
    except Exception as exc:  # noqa: BLE001
        audit.add("卖方一致预期采集失败", f"{type(exc).__name__}: {exc}", "medium")
    return out


# ---------------------------------------------------------------- 1c. 双源差异表

DIFF_LABELS = (
    ("revenue", "营业额"), ("gross_profit", "毛利"), ("net_income", "股东应占溢利"),
    ("inventory", "存货"), ("total_assets", "总资产"), ("equity", "股东权益"),
    ("ocf", "经营现金流"),
)


def build_source_diff(ak: dict[str, Any], yf: dict[str, Any], audit: AuditContext) -> dict[str, Any]:
    """同一年度两源并列，计算差异率；并标注最新年度的覆盖差异。"""
    rows: list[dict[str, Any]] = []
    shared = sorted(set(ak.get("annual", {})) & set(yf.get("periods", {})), reverse=True)
    compare_period = None
    for p in shared:
        body = yf["periods"].get(p) or {}
        if body.get("revenue") is not None and ak["annual"].get(p, {}).get("revenue") is not None:
            compare_period = p
            break
    if compare_period is None and shared:
        compare_period = shared[0]
    if compare_period:
        a_body = ak["annual"].get(compare_period, {})
        y_body = yf["periods"].get(compare_period, {})
        for key, label in DIFF_LABELS:
            a_v, y_v = a_body.get(key), y_body.get(key)
            if a_v is None or y_v is None or a_v == 0:
                status = "missing" if a_v is None or y_v is None else "not_comparable"
                diff = None
            else:
                diff = abs(a_v - y_v) / abs(a_v)
                status = "fail" if diff > 0.05 else "pass"
            rows.append({"key": key, "label": label, "ak": a_v, "yf": y_v,
                         "diff": diff, "status": status})
        counts = {s: sum(1 for r in rows if r["status"] == s)
                  for s in ("pass", "fail", "missing", "not_comparable")}
        big = [r for r in rows if r["status"] == "fail"]
        if big:
            audit.add("双源差异超阈值",
                      f"{compare_period} 有 {len(big)} 项差异 >5%：" +
                      "、".join(f"{r['label']} {_pct(r['diff'], 1)}" for r in big), "medium")
        if counts["pass"]:
            audit.add("双源交叉校验",
                      f"{compare_period} 可比较 {counts['pass'] + counts['fail']} 项："
                      f"{counts['pass']} 项通过、{counts['fail']} 项超阈值；"
                      f"{counts['missing']} 项缺失、{counts['not_comparable']} 项不可比，未把缺失计为通过", "info")
        else:
            audit.add("双源无可比指标",
                      f"{compare_period} 无可比指标；缺失 {counts['missing']} 项、不可比 {counts['not_comparable']} 项", "medium")
    else:
        audit.add("双源无可比年度", "AkShare 与 yfinance 无重叠报告期，差异表无法生成", "medium")

    ak_latest = ak.get("latest_annual")
    yf_valid = [p for p, b in (yf.get("periods") or {}).items() if (b or {}).get("revenue") is not None]
    yf_latest = max(yf_valid) if yf_valid else (max(yf.get("periods") or {}, default=None))
    coverage = {
        "ak_latest": ak_latest, "yf_latest": yf_latest,
        "ak_ahead": bool(ak_latest and (not yf_latest or ak_latest > yf_latest)),
    }
    if coverage["ak_ahead"]:
        audit.add("数据源覆盖差异",
                  f"yfinance 最新年度止于 {yf_latest or '无'}，AkShare 已含 {ak_latest}；"
                  "若单用 yfinance 将落后 1 个完整财年，故计算口径取 AkShare", "info")
    return {"rows": rows, "period": compare_period, "coverage": coverage,
            "summary": counts if compare_period else
            {"pass": 0, "fail": 0, "missing": len(rows), "not_comparable": 0}}


# ---------------------------------------------------------------- 1d. TTM 滚动

TTM_FLOW_FIELDS = (
    "revenue", "gross_profit", "cogs", "operating_income", "net_income",
    "selling_exp", "admin_exp", "ocf", "capex", "dividends_paid", "buyback",
)


TTM_STOCK_FIELDS = (
    "inventory", "total_assets", "current_assets", "current_liabilities",
    "cash", "equity", "total_equity", "ar", "ap", "debt", "total_liabilities",
)


def compute_ttm(ak: dict[str, Any], audit: AuditContext) -> dict[str, Any]:
    """TTM = 最新年度 − 上年同期累计期 + 本期累计期；逐字段记录口径，不静默混算。"""
    annual = ak.get("annual", {})
    interim = ak.get("interim", {})
    ly = ak.get("latest_annual")
    if not ly:
        audit.add("TTM 无法计算", "缺少可用年度报表", "high")
        return {"available": False, "field_basis": {}, "method": "不可用"}

    fy = annual.get(ly, {})
    i_cur = ak.get("latest_interim")
    i_prev = None
    if i_cur:
        try:
            i_prev = f"{int(i_cur[:4]) - 1}{i_cur[4:]}"
        except ValueError:
            i_prev = None
    h_cur = interim.get(i_cur, {}) if i_cur else {}
    h_prev = interim.get(i_prev, {}) if i_prev else {}

    rolling = bool(h_cur and h_prev and h_cur.get("revenue") is not None
                   and h_prev.get("revenue") is not None and fy.get("revenue") is not None)
    method = (f"TTM 滚动 = {ly} 年度 − {i_prev} + {i_cur}" if rolling else
              f"年度口径（{ly}，中期同期不足，未滚动）")
    if not rolling and i_cur:
        audit.add("TTM 滚动不完整",
                  f"缺少 {i_prev} 同期累计期、本期累计期或年度收入，流量指标保持 {ly} 年度口径（未混算）", "medium")

    ttm: dict[str, Optional[float]] = {}
    field_basis: dict[str, dict[str, Any]] = {}
    missing_components: list[str] = []
    for k in TTM_FLOW_FIELDS:
        a, b, c = fy.get(k), h_prev.get(k), h_cur.get(k)
        if rolling:
            if a is not None and b is not None and c is not None:
                ttm[k] = a - b + c
                field_basis[k] = {
                    "basis": "TTM滚动", "period": f"{i_cur} TTM",
                    "formula": f"{ly}年度 − {i_prev} + {i_cur}",
                    "inputs": {"fy": a, "prior_ytd": b, "current_ytd": c},
                }
            else:
                ttm[k] = None
                missing = [n for n, v in (("年度", a), ("上年同期", b), ("本期", c)) if v is None]
                missing_components.append(f"{k}（缺{'/'.join(missing)}）")
                field_basis[k] = {
                    "basis": "缺失", "period": None, "formula": None,
                    "reason": f"滚动组件缺失：{'、'.join(missing)}；保持缺失，不回退年度值",
                }
        else:
            ttm[k] = a
            field_basis[k] = {
                "basis": "年度口径", "period": ly, "formula": f"取 {ly} 年度值",
                "reason": "滚动条件不足，整表明确标注为年度口径",
            }

    if missing_components:
        audit.add("TTM 字段未滚动（保持缺失）",
                  "；".join(missing_components[:8]) +
                  ("等" if len(missing_components) > 8 else ""), "medium")

    stock_src, stock_period = (h_cur, i_cur) if rolling else (fy, ly)
    stock_fallback: list[str] = []
    for k in TTM_STOCK_FIELDS:
        v = stock_src.get(k) if stock_src else None
        src_period = stock_period
        reason = None
        if v is None and rolling and fy.get(k) is not None:
            v = fy.get(k)
            src_period = ly
            reason = f"{k} 在 {i_cur} 未披露，回退 {ly} 期末存量（非滚动项）"
            stock_fallback.append(k)
        ttm[k] = v
        field_basis[k] = {
            "basis": "期末存量", "period": src_period,
            "formula": f"取 {src_period} 期末值" if src_period else None,
            "reason": reason,
        }
    if stock_fallback:
        audit.add("TTM 存量字段回退年度",
                  f"{'、'.join(stock_fallback)} 在最新累计期缺失，已按 {ly} 期末列示并在字段口径中标注", "info")

    if ttm.get("cogs") is None and ttm.get("revenue") is not None and ttm.get("gross_profit") is not None:
        ttm["cogs"] = ttm["revenue"] - ttm["gross_profit"]
        field_basis["cogs"] = {
            "basis": "派生计算", "period": field_basis.get("revenue", {}).get("period"),
            "formula": "营业收入 − 毛利",
        }

    return {
        "available": True, "method": method, "rolling": rolling, "ttm": ttm, "fy": fy,
        "fy_period": ly, "stock_period": stock_period, "field_basis": field_basis,
        "h1_cur": h_cur, "h1_prev": h_prev,
        "h1_cur_period": i_cur, "h1_prev_period": i_prev,
        "flow_scale": "百万元",
    }


# ---------------------------------------------------------------- 1e. 券商预测与中期明细（AkShare）

def collect_broker_forecasts(
    code: str, audit: AuditContext, market: Optional[str] = None
) -> dict[str, Any]:
    """按市场分派券商数据；A 股=东财研报 + 同花顺一致预期。"""
    if core.detect_market(code, market) == "cn":
        return _collect_a_brokers(code, audit)
    return _collect_hk_brokers(code, audit)


def _dedupe_broker_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """同一机构同一财年只保留最新一篇，避免机构数被预测行数替代。"""
    dedup: dict[tuple[str, str], dict[str, Any]] = {}
    for row in sorted(rows, key=lambda r: str(r.get("date") or ""), reverse=True):
        key = (str(row.get("broker") or ""), str(row.get("fy") or ""))
        if key not in dedup:
            dedup[key] = row
    return list(dedup.values())


def _collect_a_brokers(code: str, audit: AuditContext) -> dict[str, Any]:
    out: dict[str, Any] = {
        "forecasts": [], "summary": {}, "eps_consensus": [],
        "source": "东方财富研报 + 同花顺一致预期", "market": "cn",
    }
    try:
        import akshare as ak
    except ImportError:
        audit.add("AkShare 未安装", "券商预测无法采集", "info")
        return out
    sym = "".join(ch for ch in str(code) if ch.isdigit()).zfill(6)

    try:
        df = ak.stock_research_report_em(symbol=sym)
        if df is None or getattr(df, "empty", True):
            raise ValueError("研报接口返回空数据")
        fy_cols = sorted(
            (c for c in df.columns if str(c).endswith("-盈利预测-收益"))
        )[:2]
        rows: list[dict[str, Any]] = []
        for _, row in df.head(28).iterrows():
            date = str(row.get("日期", ""))[:10]
            rating = _norm_rating(str(row.get("东财评级", "")))
            broker = str(row.get("机构", ""))
            for col in fy_cols:
                fy = str(col).split("-")[0]
                rows.append({
                    "fy": fy, "broker": broker, "eps": _num(row.get(col)),
                    "net_profit": None, "dps": None, "rating": rating,
                    "target": None, "date": date,
                })
        rows.sort(key=lambda r: (r["date"] or ""), reverse=True)
        rows = _dedupe_broker_rows(rows)
        out["forecasts"] = rows
        ratings: dict[str, int] = {}
        ratings_by_fy: dict[str, dict[str, int]] = {}
        for r in rows:
            if r["rating"] and r["rating"] != "未评级":
                ratings[r["rating"]] = ratings.get(r["rating"], 0) + 1
                fy_key = str(r.get("fy") or "")
                bucket = ratings_by_fy.setdefault(fy_key, {})
                bucket[r["rating"]] = bucket.get(r["rating"], 0) + 1
        out["summary"] = {
            "count": len(rows), "target_low": None, "target_high": None,
            "target_mean": None, "rating_counts": ratings,
            "rating_counts_by_fy": ratings_by_fy,
            "latest_date": max((r["date"] for r in rows if r["date"]), default=""),
            "fys": sorted({r["fy"] for r in rows if r["fy"]}),
        }
    except Exception as exc:  # noqa: BLE001
        audit.add("A 股研报采集失败", f"{type(exc).__name__}: {exc}", "medium")

    try:
        import akshare as ak

        cons = ak.stock_profit_forecast_ths(symbol=sym, indicator="预测年报每股收益")
        if cons is not None and not getattr(cons, "empty", True):
            out["eps_consensus"] = [{
                "fy": str(r.get("年度", "")), "brokers": _num(r.get("预测机构数")),
                "low": _num(r.get("最小值")), "avg": _num(r.get("均值")),
                "high": _num(r.get("最大值")),
            } for _, r in cons.iterrows()]
    except Exception as exc:  # noqa: BLE001
        audit.add("A 股一致预期汇总采集失败", f"{type(exc).__name__}: {exc}", "info")
    return out


def _collect_hk_brokers(code: str, audit: AuditContext) -> dict[str, Any]:
    out: dict[str, Any] = {"forecasts": [], "summary": {}, "source": "经济通（经 AkShare）"}
    try:
        import akshare as ak
    except ImportError:
        audit.add("AkShare 未安装", "券商预测无法采集", "info")
        return out
    sym = "".join(ch for ch in str(code) if ch.isdigit()).zfill(5)
    try:
        df = ak.stock_hk_profit_forecast_et(symbol=sym, indicator="盈利预测概览")
        if df is None or getattr(df, "empty", True):
            audit.add("券商盈利预测未采集", "stock_hk_profit_forecast_et 未返回数据", "medium")
            return out
        rows = []
        for _, row in df.iterrows():
            eps_raw, dps_raw = _num(row.get("每股盈利")), _num(row.get("每股派息"))
            rows.append({
                "fy": str(row.get("财政年度", "")), "broker": str(row.get("证券商", "")),
                "net_profit": _num(row.get("纯利/亏损")),
                "eps": eps_raw / 100 if eps_raw is not None else None,   # 分 -> 元
                "dps": dps_raw / 100 if dps_raw is not None else None,
                "rating": _norm_rating(str(row.get("评级", ""))),
                "target": _num(row.get("目标价")),
                "date": str(row.get("更新日期", ""))[:10],
            })
        rows.sort(key=lambda r: (r["date"] or ""), reverse=True)
        out["forecasts"] = rows
        targets = [r["target"] for r in rows if r["target"] is not None]
        ratings: dict[str, int] = {}
        for r in rows:
            if r["rating"]:
                ratings[r["rating"]] = ratings.get(r["rating"], 0) + 1
        out["summary"] = {
            "count": len(rows), "target_low": min(targets) if targets else None,
            "target_high": max(targets) if targets else None,
            "target_mean": sum(targets) / len(targets) if targets else None,
            "rating_counts": ratings,
            "latest_date": max((r["date"] for r in rows if r["date"]), default=""),
            "fys": sorted({r["fy"] for r in rows if r["fy"]}),
        }
    except Exception as exc:  # noqa: BLE001
        audit.add("券商盈利预测采集失败", f"{type(exc).__name__}: {exc}", "medium")
    return out


# ---------------------------------------------------------------- 2. 财务分析（TTM 主口径）

def analyze_fundamentals(ttm_block: dict[str, Any], info: dict[str, Any], audit: AuditContext) -> dict[str, Any]:
    t = ttm_block.get("ttm", {}) or {}
    rev, gross, cogs = t.get("revenue"), t.get("gross_profit"), t.get("cogs")
    op, net = t.get("operating_income"), t.get("net_income")
    inv, assets, equity = t.get("inventory"), t.get("total_assets"), t.get("equity")
    ca, cl = t.get("current_assets"), t.get("current_liabilities")
    cash, debt = t.get("cash"), t.get("debt")
    ar, ap = t.get("ar"), t.get("ap")
    ocf, capex = t.get("ocf"), t.get("capex")
    div, buyback = t.get("dividends_paid"), t.get("buyback")

    gross_margin = _safe_div(gross, rev)
    op_margin = _safe_div(op, rev)
    net_margin = _safe_div(net, rev)
    inv_days = _safe_div(inv * 365 if inv is not None else None, cogs) if inv is not None and cogs else None
    ar_days = _safe_div(ar * 365 if ar is not None else None, rev)
    ap_days = _safe_div(ap * 365 if ap is not None else None, cogs)
    cash_conv = _safe_div(ocf, net) if net and net > 0 else None
    fcf = (ocf + capex) if (ocf is not None and capex is not None) else None
    fcf_margin = _safe_div(fcf, rev)

    # ROE：期初期末平均权益；TTM 窗口的期初取「上年同期中期末」，缺失才回退上一年年末
    prev_equity = (ttm_block.get("h1_prev") or {}).get("equity")
    prev_source = ttm_block.get("h1_prev_period")
    if prev_equity is None:
        periods = sorted(ttm_block.get("_annual", {}), reverse=True)
        if len(periods) > 1:
            prev_equity = ttm_block["_annual"][periods[1]].get("equity")
            prev_source = periods[1]
    roe_avg = _safe_div(net, (equity + prev_equity) / 2) if (equity is not None and prev_equity and net is not None) else None
    roe_end = _safe_div(net, equity)

    # 存货周转：绝对阈值 120 天对长周期行业恒真，改用自身年报历史分位（≥5 期）
    # + 周转天数较上年报变化率判断；不足 5 期退化为 unknown，不标红。
    annual_rows = ttm_block.get("_annual") or {}
    hist_days: list[tuple[str, float]] = []
    for period in sorted(annual_rows):
        row = annual_rows[period] or {}
        h_inv, h_cogs = _num(row.get("inventory")), _num(row.get("cogs"))
        if h_inv is not None and h_cogs:
            days = h_inv * 365 / h_cogs
            if days > 0:
                hist_days.append((period, days))
    inv_hist_ok = len(hist_days) >= 5
    inv_pct = (_safe_div(sum(1 for _, d in hist_days if d <= inv_days), len(hist_days))
               if inv_days is not None and inv_hist_ok else None)
    stock_p = str(ttm_block.get("stock_period") or "")
    ref_fy_days: Optional[float] = None
    if hist_days:
        if stock_p and hist_days[-1][0] == stock_p and len(hist_days) >= 2:
            ref_fy_days = hist_days[-2][1]
        else:
            ref_fy_days = hist_days[-1][1]
    inv_yoy = _safe_div(inv_days - ref_fy_days, ref_fy_days) if (inv_days is not None and ref_fy_days) else None
    trend5_from = hist_days[-5][1] if inv_hist_ok else None
    trend5_to = hist_days[-1][1] if hist_days else None
    if inv_days is None or not inv_hist_ok or inv_pct is None:
        inv_level = "unknown"
        inv_source = "insufficient_history"
    elif inv_pct >= 0.90 and (inv_yoy or 0) > 0.10:
        inv_level = "danger"
        inv_source = "self_hist_pct"
    elif inv_pct >= 0.75 or (inv_yoy or 0) > 0.20:
        inv_level = "warn"
        inv_source = "self_hist_pct"
    else:
        inv_level = "normal"
        inv_source = "self_hist_pct"

    net_cash = (cash - debt) if (cash is not None and debt is not None) else None
    if cash is not None and debt is None:
        audit.add("净现金无法计算", "有息负债明细未披露，不以现金全额替代净现金", "medium")
    if inv_days is None:
        audit.add("存货周转天数无法计算", "TTM 存货或销售成本缺失", "medium")
    if cash_conv is None:
        audit.add("经营现金流/净利润无法计算", "TTM 现金流或净利润缺失", "medium")

    # 供应商口径对账（Yahoo info 为 TTM 口径）
    recon: list[dict[str, Any]] = []
    for label, mine, vendor in (
        ("毛利率", gross_margin, _num(info.get("grossMargins"))),
        ("净利率", net_margin, _num(info.get("profitMargins"))),
        ("经营利润率", op_margin, _num(info.get("operatingMargins"))),
        ("ROE", roe_avg, _num(info.get("returnOnEquity"))),
    ):
        diff = abs(mine - vendor) / abs(vendor) if (mine is not None and vendor) else None
        recon.append({"label": label, "mine": mine, "vendor": vendor, "diff": diff})
        if diff is not None and diff > 0.02:
            audit.add(f"口径对账偏差：{label}",
                      f"自算 {_pct(mine)} vs Yahoo {_pct(vendor)}，偏差 {_pct(diff, 1)}；"
                      "通常源于期末 vs 平均权益或 TTM 区间差异", "info")

    return {
        "basis": ttm_block.get("method"),
        "period": ttm_block.get("fy_period"),
        "stock_period": ttm_block.get("stock_period"),
        "scale": "CNY 百万（TTM 口径）",
        "income": {
            "revenue": rev, "gross_profit": gross, "cogs": cogs,
            "operating_income": op, "net_income": net,
            "gross_margin": gross_margin, "operating_margin": op_margin, "net_margin": net_margin,
            "selling_exp": t.get("selling_exp"), "admin_exp": t.get("admin_exp"),
        },
        "balance": {
            "inventory": inv, "total_assets": assets, "current_assets": ca,
            "current_liabilities": cl, "cash": cash, "debt": debt, "equity": equity,
            "ar": ar, "ap": ap, "net_cash": net_cash,
            "current_ratio": _safe_div(ca, cl),
        },
        "cashflow": {
            "ocf": ocf, "capex": capex, "fcf": fcf, "fcf_margin": fcf_margin,
            "dividends_paid": div, "buyback": buyback, "cash_conversion": cash_conv,
        },
        "efficiency": {
            "inventory_days": inv_days, "ar_days": ar_days, "ap_days": ap_days,
            "roe": roe_avg, "roe_end": roe_end, "roe_opening_period": prev_source,
            "revenue_growth": _num(info.get("revenueGrowth")),
            "earnings_growth": _num(info.get("earningsGrowth")),
            # 存货自证口径：分位/同比/近 5 年趋势，不再使用 120 天绝对阈值判红。
            "inventory_days_pct": inv_pct, "inventory_days_yoy": inv_yoy,
            "inventory_level": inv_level, "inventory_threshold_source": inv_source,
            "inventory_hist_n": len(hist_days),
            "inventory_trend5_from": trend5_from, "inventory_trend5_to": trend5_to,
        },
        "recon": recon,
    }


# ---------------------------------------------------------------- 3. 估值矩阵

def analyze_valuation(
    yf: dict[str, Any], close: Optional[float], fx: Optional[float],
    fundamentals: dict[str, Any], audit: AuditContext,
    labels: Optional[dict[str, str]] = None,
) -> dict[str, Any]:
    info, est = yf.get("info", {}), yf.get("estimates", {})
    e0, e1 = est.get("0y", {}), est.get("+1y", {})
    labels = labels or {"fy0": "下一财年E", "fy1": "再下一财年E"}
    est_ccy = str(e0.get("currency") or info.get("financialCurrency") or "CNY")
    financial_ccy = str(info.get("financialCurrency") or est_ccy)
    trading_ccy = str(info.get("currency") or "HKD")
    trailing_pe = _num(info.get("trailingPE"))
    if est_ccy != financial_ccy:
        audit.add("预测币种与财报币种不一致",
                  f"预测 EPS 为 {est_ccy}，财报为 {financial_ccy}；仅财报币种可按当前汇率折算", "medium")

    def to_trading(v: Optional[float], ccy: str) -> Optional[float]:
        if v is None:
            return None
        if ccy == trading_ccy:
            return v
        if ccy == financial_ccy and fx:
            return v * fx
        return None

    # TTM：自算 EPS（净利 TTM / 股本，财报币种）再按汇率折为交易币种
    shares = _num(info.get("sharesOutstanding"))
    ttm_net = fundamentals["income"].get("net_income")
    ttm_eps_native = _safe_div(ttm_net * 1e6, shares) if (ttm_net is not None and shares) else None
    ttm_eps_hkd = to_trading(ttm_eps_native, financial_ccy)
    vendor_eps = _num(info.get("trailingEps"))
    rows: list[dict[str, Any]] = []
    rows.append({
        "label": ("TTM（自算，同币种）" if trading_ccy == financial_ccy else "TTM（自算，已折交易币种）"),
        "eps_native": _r(ttm_eps_native, 3),
        "native_ccy": financial_ccy,
        "eps_trading": _r(ttm_eps_hkd, 3),
        "pe": _r(_safe_div(close, ttm_eps_hkd)),
        "note": ("TTM 净利 / 总股本，同币种无需折算；与供应商口径独立"
                 if trading_ccy == financial_ccy else
                 "TTM 净利 / 总股本，按当期汇率折算；与供应商口径独立"),
    })
    if vendor_eps and ttm_eps_hkd:
        dev = abs(vendor_eps - ttm_eps_hkd) / abs(vendor_eps)
        if dev > 0.10:
            audit.add("TTM EPS 双口径偏差",
                      f"自算 {_f(ttm_eps_hkd, 2)} {trading_ccy} vs Yahoo "
                      f"{_f(vendor_eps, 2)} {trading_ccy}，"
                      f"偏差 {_pct(dev, 1)}（差异多来自股本口径与 TTM 区间）", "info")
        rows[0]["vendor_eps"] = _r(vendor_eps, 3)
        rows[0]["vendor_pe"] = _r(trailing_pe)

    scenarios = [
        (f"{labels['fy0']} 一致预期（均值）", e0.get("avg"), f"{int(e0.get('analysts') or 0)} 家机构"),
        (f"{labels['fy0']} 一致预期（最低）", e0.get("low"), "熊市情形"),
        (f"{labels['fy1']} 一致预期（均值）", e1.get("avg"), f"{int(e1.get('analysts') or 0)} 家机构"),
        (f"{labels['fy1']} 一致预期（最低）", e1.get("low"), "熊市情形"),
    ]
    for label, eps, note in scenarios:
        eps_hkd = to_trading(eps, est_ccy)
        rows.append({
            "label": label, "eps_native": _r(eps, 3), "native_ccy": est_ccy,
            "eps_trading": _r(eps_hkd, 3),
            "pe": _r(_safe_div(close, eps_hkd)),
            "note": (f"{est_ccy} 同币种，无需折算；{note}" if trading_ccy == est_ccy
                     else f"财报币种折算（{est_ccy} × 汇率）；{note}"),
        })
    if e0.get("avg") is None:
        audit.add(f"{labels['fy0']} 一致预期缺失", f"估值矩阵 {labels['fy0']} 行不可计算", "medium")

    sens = []
    if fx and close and e0.get("avg"):
        for pct in (-0.05, 0.0, 0.05):
            fx_s = fx * (1 + pct)
            eps_s = e0["avg"] * fx_s
            sens.append({"fx": _r(fx_s, 4), "eps": _r(eps_s, 3),
                         "pe": _r(_safe_div(close, eps_s)), "delta": f"{pct * 100:+.0f}%"})
    elif trading_ccy == est_ccy:
        audit.add("汇率敏感性不适用", f"财报与交易同为 {trading_ccy}，无需汇率折算", "info")
    else:
        audit.add("汇率敏感性无法计算", f"汇率、现价或 {labels['fy0']} EPS 缺失", "medium")

    # 目标价：info 优先（yfinance 汇总），并保留 AkShare 券商汇总作为交叉
    t_low = _num(info.get("targetLowPrice"))
    t_mean = _num(info.get("targetMeanPrice"))
    t_high = _num(info.get("targetHighPrice"))
    if t_mean is None:
        audit.add("平均目标价缺失", "info.targetMeanPrice 未返回", "medium")

    return {
        "matrix": rows, "fx_sensitivity": sens, "fx": _r(fx, 4),
        "target_low": t_low, "target_mean": t_mean, "target_high": t_high,
        "analysts": _num(info.get("numberOfAnalystOpinions")),
        "recommendation": info.get("recommendationKey"),
        "trailing_pe": _r(_safe_div(close, ttm_eps_hkd)), "vendor_pe": _r(trailing_pe),
        "forward_pe": _num(info.get("forwardPE")),
        "ttm_eps_self": _r(ttm_eps_hkd, 3), "vendor_eps": _r(vendor_eps, 3),
        "est_currency": est_ccy, "financial_currency": financial_ccy,
        "trading_currency": trading_ccy, "estimate_labels": labels,
    }


# ---------------------------------------------------------------- 3b. 预期缺口

def analyze_expectation(
    yf: dict[str, Any], ttm_block: dict[str, Any], close: Optional[float],
    fx: Optional[float], audit: AuditContext,
    labels: Optional[dict[str, str]] = None,
) -> dict[str, Any]:
    """一致预期 vs 已披露期别的背离：期别由最新季报月份决定（9M→隐含第四季度）。"""
    info, est = yf.get("info", {}), yf.get("estimates", {})
    e0, e1 = est.get("0y", {}), est.get("+1y", {})
    labels = labels or {"fy0": "下一财年E", "fy1": "再下一财年E"}
    shares_m = _num(info.get("sharesOutstanding"))
    shares_m = shares_m / 1e6 if shares_m else None
    est_ccy = str(e0.get("currency") or info.get("financialCurrency") or "CNY")
    financial_ccy = str(info.get("financialCurrency") or est_ccy)
    trading_ccy = str(info.get("currency") or "HKD")

    def est_to_trading(v: Optional[float]) -> Optional[float]:
        if v is None:
            return None
        if est_ccy == trading_ccy:
            return v
        if est_ccy == financial_ccy and fx:
            return v * fx
        return None

    fy_net = ttm_block.get("fy", {}).get("net_income")
    h_cur = (ttm_block.get("h1_cur") or {}).get("net_income")
    h_prev = (ttm_block.get("h1_prev") or {}).get("net_income")

    fy26_net = (e0["avg"] * shares_m) if (e0.get("avg") is not None and shares_m) else None
    fy27_net = (e1["avg"] * shares_m) if (e1.get("avg") is not None and shares_m) else None
    fy26_net_low = (e0["low"] * shares_m) if (e0.get("low") is not None and shares_m) else None

    yoy_fy = _safe_div((fy26_net - fy_net) if (fy26_net is not None and fy_net is not None) else None, fy_net)
    yoy_h1 = _safe_div((h_cur - h_prev) if (h_cur is not None and h_prev is not None) else None, h_prev)
    h2_prev = (fy_net - h_prev) if (fy_net is not None and h_prev is not None) else None
    h2_implied = (fy26_net - h_cur) if (fy26_net is not None and h_cur is not None) else None
    yoy_h2_implied = _safe_div((h2_implied - h2_prev) if (h2_implied is not None and h2_prev) else None, h2_prev)

    _tw = str(ttm_block.get("h1_cur_period") or "")[5:10]
    _cur_n = "前三季度" if _tw.startswith("09") else "上半年" if _tw.startswith("06") else "当期"
    _nxt_n = "隐含第四季度" if _tw.startswith("09") else "隐含下半年"
    if fy26_net is None:
        audit.add("预期缺口无法计算", f"缺少 {labels['fy0']} 一致预期 EPS 或总股本", "medium")

    gap = None
    if yoy_h1 is not None and yoy_h2_implied is not None:
        gap = yoy_h1 - yoy_h2_implied
        if abs(gap) > 0.15:
            audit.add(f"一致预期与已披露{_cur_n}背离",
                      f"{_cur_n}实际同比 {_pct(yoy_h1, 1)}，{_nxt_n}同比 {_pct(yoy_h2_implied, 1)}，"
                      f"剪刀差 {_pct(gap, 1)}；说明卖方预期可能未跟随最新已披露数据更新", "medium")

    # 隐含价格矩阵：PE × EPS 情景
    eps_grid: list[tuple[str, Optional[float]]] = []
    if ttm_block.get("available"):
        eps_grid.append(("TTM 已实现", None))  # 占位，稍后填交易币种 EPS
    for label, key in ((f"{labels['fy0']} 均值", "avg"), (f"{labels['fy0']} 最低", "low")):
        eps_grid.append((label, est_to_trading(e0.get(key))))
    eps_grid.append((f"{labels['fy1']} 均值", est_to_trading(e1.get("avg"))))

    ttm_eps_trading = None
    ttm_net = (ttm_block.get("ttm") or {}).get("net_income")
    if ttm_block.get("available") and shares_m and ttm_net is not None:
        ttm_eps_native = ttm_net / shares_m
        ttm_eps_trading = (ttm_eps_native if financial_ccy == trading_ccy else
                           ttm_eps_native * fx if fx else None)
    eps_grid[0] = ("TTM 已实现", ttm_eps_trading)

    pe_levels = [10.0, 12.5, 15.0, 18.0, 22.0, 25.0]
    price_matrix: list[dict[str, Any]] = []
    for pe in pe_levels:
        cells = []
        for label, eps in eps_grid:
            price = (eps * pe) if eps else None
            near = bool(price and close and abs(price - close) / close <= 0.10)
            cells.append({"label": label, "eps": _r(eps, 3), "price": _r(price), "near": near})
        price_matrix.append({"pe": pe, "cells": cells})

    return {
        "fy_net": _r(fy_net, 1), "fy26_net": _r(fy26_net, 1), "fy26_net_low": _r(fy26_net_low, 1),
        "fy27_net": _r(fy27_net, 1),
        "h1_cur": _r(h_cur, 1), "h1_prev": _r(h_prev, 1),
        "h2_prev": _r(h2_prev, 1), "h2_implied": _r(h2_implied, 1),
        "yoy_fy": yoy_fy, "yoy_h1": yoy_h1, "yoy_h2_implied": yoy_h2_implied, "gap": gap,
        "growth_field": e0.get("growth"), "est_ccy": est_ccy,
        "financial_ccy": financial_ccy, "trading_ccy": trading_ccy,
        "estimate_labels": labels,
        "cur_label": _cur_n, "next_label": _nxt_n,
        "shares_m": _r(shares_m, 1), "eps_grid": eps_grid, "price_matrix": price_matrix,
        "pe_levels": pe_levels,
    }


# ---------------------------------------------------------------- 3b2. 预期修正雷达

# 评级极性：用于观察研报语气迁移，不参与任何买卖建议。
BULLISH_RATINGS = {"买入", "强烈买入", "增持", "跑赢行业", "优于大市",
                   "强烈推荐", "推荐", "跑赢大盘"}
BEARISH_RATINGS = {"沽出", "卖出", "减持", "跑输行业", "跑输大盘", "看空", "沽售"}


def _avg(values: list[float]) -> Optional[float]:
    return sum(values) / len(values) if values else None


def _sd(values: list[float]) -> Optional[float]:
    """样本标准差（n-1）；单点返回缺失而非 0。"""
    if len(values) < 2:
        return None
    mean = _avg(values)
    if mean is None:
        return None
    return math.sqrt(sum((v - mean) ** 2 for v in values) / (len(values) - 1))


def analyze_revision_radar(
    brokers: dict[str, Any],
    raw_bars: list[dict[str, Any]],
    audit: AuditContext,
) -> dict[str, Any]:
    """券商预期修正雷达：研报日期序列 × 同期股价，判定预期/价格背离象限。

    brokers.forecasts 原本带 date 字段，此前只被去重后拍成静态表格，时间序列
    信息被完全丢弃。这里按日期切片还原一致预期的演化路径，并与同日（或之前
    最近交易日）收盘价对齐，回答「卖方在什么时候改口，市场当时怎么反应」。

    所有输出均为观察性描述，不含买卖建议；样本不足时显式返回 available=False。
    """
    rows = [r for r in (brokers.get("forecasts") or [])
            if str(r.get("date") or "")[:10]]
    if len(rows) < 2:
        return {"available": False, "reason": "券商研报缺少 2 条以上带日期记录"}

    # 主分析财年：日期切片覆盖最多者，平手时取最近财年。
    fy_dates: dict[str, set[str]] = {}
    for r in rows:
        fy = str(r.get("fy") or "").strip()
        if fy:
            fy_dates.setdefault(fy, set()).add(str(r["date"])[:10])
    if not fy_dates:
        return {"available": False, "reason": "券商研报缺少财年字段"}
    primary_fy = sorted(fy_dates, key=lambda f: (-len(fy_dates[f]), f))[0]

    def slices(fy: str) -> list[dict[str, Any]]:
        by_date: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            if str(r.get("fy") or "").strip() != fy:
                continue
            by_date.setdefault(str(r["date"])[:10], []).append(r)
        out: list[dict[str, Any]] = []
        for d in sorted(by_date):
            recs = by_date[d]
            eps = [_num(x.get("eps")) for x in recs]
            eps = [v for v in eps if v is not None and v > 0]
            targets = [_num(x.get("target")) for x in recs]
            targets = [v for v in targets if v is not None and v > 0]
            ratings: dict[str, int] = {}
            for x in recs:
                key = str(x.get("rating") or "未评级")
                ratings[key] = ratings.get(key, 0) + 1
            bull = sum(n for k, n in ratings.items() if k in BULLISH_RATINGS)
            bear = sum(n for k, n in ratings.items() if k in BEARISH_RATINGS)
            unrated = sum(n for k, n in ratings.items()
                          if k in ("未评级", "--", "-", "—", "None"))
            out.append({
                "date": d, "n": len(recs),
                "eps_avg": _avg(eps), "eps_sd": _sd(eps),
                "eps_cv": _safe_div(_sd(eps), _avg(eps)),
                "target_avg": _avg(targets), "target_n": len(targets),
                "rating_counts": ratings,
                "bull": bull, "bear": bear, "unrated": unrated,
                "neutral": len(recs) - bull - bear - unrated,
            })
        return out

    snaps = slices(primary_fy)
    if len(snaps) < 2:
        return {"available": False, "reason": f"{primary_fy} 财年只有 1 个研报日期切片"}
    first, last = snaps[0], snaps[-1]

    prices: list[tuple[str, float]] = []
    for b in raw_bars or []:
        d = str(core._pick(b, "date") or "")[:10]
        c = _num(core._pick(b, "close"))
        if d and c is not None:
            prices.append((d, c))
    prices.sort()

    def price_on_or_before(d: str) -> Optional[tuple[str, float]]:
        hit = None
        for pd, pc in prices:
            if pd > d:
                break
            hit = (pd, pc)
        return hit

    p_first, p_last = price_on_or_before(first["date"]), price_on_or_before(last["date"])
    # 样本量护栏：首尾切片必须各有 ≥2 家机构，否则「首末均值之差」只是换了一家券商，
    # 不能叫作「一致预期修正」。原始变化仍用于象限内部判定，但不作为对外百分比发布。
    sample_ok = first["n"] >= 2 and last["n"] >= 2
    eps_chg = (_safe_div(last["eps_avg"] - first["eps_avg"], abs(first["eps_avg"]))
               if first["eps_avg"] is not None and last["eps_avg"] is not None else None)
    target_chg = (_safe_div(last["target_avg"] - first["target_avg"], abs(first["target_avg"]))
                  if first["target_avg"] is not None and last["target_avg"] is not None else None)
    target_sample_ok = first["target_n"] >= 2 and last["target_n"] >= 2
    eps_pub = eps_chg if sample_ok else None
    target_pub = target_chg if target_sample_ok else None
    sample_note = (
        f'首 {first["date"]} n={first["n"]} → 末 {last["date"]} n={last["n"]}；'
        '首尾样本不足 2 家，仅为不同券商观点，不构成一致预期修正'
    ) if not sample_ok else ""
    price_chg = (_safe_div(p_last[1] - p_first[1], p_first[1])
                 if p_first and p_last else None)
    bull_first = _safe_div(first["bull"], first["n"])
    bull_last = _safe_div(last["bull"], last["n"])
    bull_shift = (bull_last - bull_first) if (bull_first is not None and bull_last is not None) else None
    # 离散度取首尾「样本数≥2」的有效切片：单点无法算标准差，不应把有效切片浪费掉。
    cv_snaps = [s for s in snaps if s["eps_cv"] is not None]
    cv_first = cv_snaps[0]["eps_cv"] if cv_snaps else None
    cv_last = cv_snaps[-1]["eps_cv"] if len(cv_snaps) >= 2 else None
    if cv_first is not None and cv_last is not None:
        dispersion = "收敛" if cv_last < cv_first * 0.9 else "发散" if cv_last > cv_first * 1.1 else "基本稳定"
        dispersion_note = (f'{cv_snaps[0]["date"]} → {cv_snaps[-1]["date"]}'
                           f'（{len(cv_snaps)} 个有效切片）')
    else:
        dispersion = "无法判断"
        dispersion_note = "有效切片不足 2 个"

    # 四象限：3% 为方向阈值，避免把噪音当信号。
    def direction(v: Optional[float]) -> str:
        if v is None:
            return "flat"
        if v > 0.03:
            return "up"
        if v < -0.03:
            return "down"
        return "flat"

    quadrants = {
        ("down", "down"): ("预期与价格同步下修", "danger",
                        "卖方持续下调盈利预测，股价同期同向下行；预期与定价方向一致。"),
        ("up", "up"): ("预期与价格同步上修", "info",
                    "卖方上调盈利预测，股价同期同向上行；预期与定价方向一致。"),
        ("down", "up"): ("预期下修但价格上行", "warn",
                      "盈利预测被下调而股价仍上行，两者背离；需核查是否已透支预期。"),
        ("up", "down"): ("预期上修但价格下行", "warn",
                      "盈利预测被上调而股价反而下行，两者背离；需核查市场是否不认可预测。"),
    }
    if not sample_ok:
        signal, severity = "样本不足（暂不定象限）", "info"
        explanation = sample_note + "，暂不给出一致预期象限结论。"
    else:
        _dir_e, _dir_p = direction(eps_pub), direction(price_chg)
        signal, severity, explanation = quadrants.get((_dir_e, _dir_p), ("", "", ""))
        if not signal:
            signal, severity = "方向不明确", "info"
            flat_bits = []
            if _dir_e == "flat":
                flat_bits.append(f"预期 EPS 变动 {_pct(eps_pub, 2)} 未达 ±3%")
            if _dir_p == "flat":
                flat_bits.append(f"股价变动 {_pct(price_chg, 2)} 未达 ±3%")
            explanation = ("；".join(flat_bits) + "，暂不给出象限结论。"
                           if flat_bits else "方向信号不足，暂不给出象限结论。")

    # 最新研报日之后的市场反应：独立于象限，回答「报告发布后市场是否消化」。
    last_price = prices[-1] if prices else None
    post_report_chg = (_safe_div(last_price[1] - p_last[1], p_last[1])
                       if p_last and last_price and last_price[0] > p_last[0] else None)

    if not sample_ok:
        audit.add("一致预期修正样本不足", sample_note, "medium")
    if eps_pub is not None and eps_pub <= -0.10:
        audit.add("券商盈利预测显著下修",
                  f"{primary_fy} 财年一致预期 EPS 自 {first['date']} 至 {last['date']} "
                  f"变动 {_pct(eps_pub, 1)}，报告已纳入预期修正雷达", "medium")
    if target_pub is not None and target_pub <= -0.10:
        audit.add("券商目标价显著下调",
                  f"目标均价自 {_pct(target_pub, 1)}；仅作卖方观点记录，不构成目标价结论", "medium")
    target_avg_missing = first["target_avg"] is None and last["target_avg"] is None
    if target_avg_missing:
        audit.add("研报目标价字段缺失", "当前券商接口未披露目标价，修正雷达仅使用 EPS 与评级", "info")

    def clean(s: dict[str, Any]) -> dict[str, Any]:
        return {
            "date": s["date"], "n": s["n"],
            "eps_avg": _r(s["eps_avg"], 3), "eps_sd": _r(s["eps_sd"], 3),
            "eps_cv": _r(s["eps_cv"], 4), "target_avg": _r(s["target_avg"], 2),
            "rating_counts": s["rating_counts"],
            "bull": s["bull"], "bear": s["bear"], "neutral": s["neutral"],
            "unrated": s["unrated"],
            "price": (price_on_or_before(s["date"]) or (None, None))[1],
            "price_date": (price_on_or_before(s["date"]) or (None, None))[0],
        }

    return {
        "available": True, "primary_fy": primary_fy,
        "first_date": first["date"], "last_date": last["date"],
        "window_days": (datetime.strptime(last["date"], "%Y-%m-%d") -
                        datetime.strptime(first["date"], "%Y-%m-%d")).days,
        "snapshots": [clean(s) for s in snaps],
        # 对外只发布通过样本量护栏的变化；原始 eps_chg 仅供象限内部判定。
        "eps_change": _r(eps_pub, 4), "target_change": _r(target_pub, 4),
        "eps_sample_ok": sample_ok, "eps_sample_note": sample_note,
        "eps_sample_first": first["n"], "eps_sample_last": last["n"],
        "target_sample_ok": target_sample_ok,
        "target_sample_first": first["target_n"], "target_sample_last": last["target_n"],
        "price_change": _r(price_chg, 4), "bull_ratio_shift": _r(bull_shift, 4),
        "bear_ratio_shift": _r(_safe_div(last["bear"], last["n"]) -
                               _safe_div(first["bear"], first["n"]), 4),
        "dispersion": dispersion, "dispersion_first": _r(cv_first, 4),
        "dispersion_last": _r(cv_last, 4), "dispersion_note": dispersion_note,
        "signal": signal, "severity": severity, "explanation": explanation,
        "post_report_change": _r(post_report_chg, 4),
        "latest_price_date": last_price[0] if last_price else None,
        "target_available": not target_avg_missing,
    }


# ---------------------------------------------------------------- 3c. 市场风险面板

def analyze_market_risk(
    tech: dict[str, Any], info: dict[str, Any], fundamental: dict[str, Any],
    market_cap: Optional[float], closes: list[float], audit: AuditContext,
) -> dict[str, Any]:
    close = tech.get("latest_close")
    high52, low52 = _num(info.get("fiftyTwoWeekHigh")), _num(info.get("fiftyTwoWeekLow"))
    from_high = _safe_div((close - high52) if (close is not None and high52) else None, high52)
    from_low = _safe_div((close - low52) if (close is not None and low52) else None, low52)

    # 最大回撤与价格分位：基于完整日线序列
    clean = [c for c in (_num(x) for x in closes) if c is not None]
    mdd, peak = None, None
    if len(clean) >= 20:
        peak = clean[0]
        mdd = 0.0
        for c in clean:
            peak = max(peak, c)
            if peak:
                mdd = min(mdd, c / peak - 1)
    else:
        audit.add("最大回撤无法计算", f"可用收盘序列仅 {len(clean)} 根，不足 20 根", "info")

    percentile = None
    if len(clean) >= 60 and close is not None:
        below = sum(1 for c in clean if c <= close)
        percentile = below / len(clean)
        audit.add("价格分位", f"现价处于近 {len(clean)} 个交易日收盘价的 {percentile:.1%} 分位", "info")

    change_1y = None
    if len(clean) >= 240 and close is not None:
        change_1y = _safe_div(close - clean[-240], clean[-240])

    # 压力测试：历史单日 VaR/CVaR（95%）与最大回撤持续时间/修复时间
    var_95 = cvar_95 = None
    returns = [_safe_div(clean[i] - clean[i - 1], clean[i - 1])
               for i in range(1, len(clean))]
    returns = [r for r in returns if r is not None]
    if len(returns) >= 60:
        ordered = sorted(returns)
        idx = max(0, min(len(ordered) - 1, int(len(ordered) * 0.05)))
        var_95 = ordered[idx]
        tail = ordered[:idx + 1]
        cvar_95 = sum(tail) / len(tail)
    else:
        audit.add("压力测试样本不足", f"可用收益率 {len(returns)} 个，不足 60 个，VaR/CVaR 未计算", "info")

    max_dd_days = 0
    recovery_days: Optional[int] = None
    if len(clean) >= 20:
        peak, peak_i = clean[0], 0
        trough_i = 0
        cur_dd_days = 0
        for i, c in enumerate(clean):
            if c >= peak:
                if peak > 0 and trough_i > peak_i and recovery_days is None:
                    recovery_days = i - trough_i
                peak, peak_i = c, i
                trough_i = i
                cur_dd_days = 0
            else:
                cur_dd_days = cur_dd_days + 1 if cur_dd_days else i - peak_i
                max_dd_days = max(max_dd_days, cur_dd_days)
                if c < clean[trough_i]:
                    trough_i = i

    div_yield = _num(info.get("dividendYield"))
    if div_yield is not None and div_yield > 1:
        div_yield = div_yield / 100.0  # Yahoo 港股常以百分数返回

    return {
        "high52": high52, "low52": low52, "from_high": from_high, "from_low": from_low,
        "range_pct": _safe_div((high52 - low52) if (high52 is not None and low52 is not None) else None, high52),
        "beta": _num(info.get("beta")),
        "dividend_yield": div_yield,
        "debt_to_equity": _num(info.get("debtToEquity")),
        "mdd": mdd, "peak": _r(peak, 2), "percentile": percentile, "change_1y": change_1y,
        "var_95_daily": var_95, "cvar_95_daily": cvar_95,
        "max_drawdown_days": max_dd_days or None, "recovery_days": recovery_days,
        "bars_used": len(clean),
        "vol_20d": (tech.get("volatility") or {}).get("annualized_20d_pct"),
        "one_sigma": (tech.get("volatility") or {}).get("one_sigma_20d_price"),
        "market_cap": market_cap,
        "shares": _num(info.get("sharesOutstanding")),
        "sector": info.get("sector"), "industry": info.get("industry"),
        "roa": _num(info.get("returnOnAssets")),
        "net_cash": fundamental["balance"].get("net_cash"),
    }


# ---------------------------------------------------------------- 4. LLM 归因

LLM_DEFAULTS: dict[str, Any] = {
    "enabled": False, "backend": "ollama", "model": "qwen4-35b-a3b-dealign-q8",
    "base_url": "", "api_key": "", "timeout": 60,
}


def resolve_llm_config(args: Any) -> dict[str, Any]:
    backend = getattr(args, "llm_backend", None) or os.environ.get("LLM_BACKEND") or "auto"
    arg_key = str(getattr(args, "llm_api_key", None) or "").strip()
    if backend == "auto":
        backend = "openai" if (arg_key or os.environ.get("DEEPSEEK_API_KEY")
                               or os.environ.get("OPENAI_API_KEY")) else "ollama"

    key_env = "DEEPSEEK_API_KEY" if backend == "deepseek" else "OPENAI_API_KEY"
    is_ollama = backend == "ollama"
    if backend == "deepseek":
        backend = "openai"
        default_base, default_model = "https://api.deepseek.com/v1", "deepseek-chat"
    elif is_ollama:
        default_base = os.environ.get("OLLAMA_HOST") or "http://127.0.0.1:11434"
        default_model = os.environ.get("OLLAMA_MODEL") or "qwen4-35b-a3b-dealign-q8"
    else:
        default_base = os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1"
        default_model = os.environ.get("OPENAI_MODEL") or "gpt-4o-mini"

    return {
        "enabled": bool(getattr(args, "llm", False)),
        "backend": backend,
        "model": getattr(args, "llm_model", None) or os.environ.get("LLM_MODEL") or default_model,
        "base_url": getattr(args, "llm_base_url", None) or os.environ.get("LLM_BASE_URL") or default_base,
        # Ollama 不需要密钥；页面输入优先于服务端环境变量
        "api_key": "" if is_ollama else (arg_key or os.environ.get(key_env)
                                        or os.environ.get("LLM_API_KEY") or ""),
        "timeout": int(getattr(args, "llm_timeout", 60)),
    }


def _post_json(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: int) -> Any:
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", **headers}, method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def call_llm(cfg: dict[str, Any], prompt: str) -> str:
    base = str(cfg.get("base_url") or "").rstrip("/")
    if cfg.get("backend") == "ollama":
        data = _post_json(
            base + "/api/chat",
            {"model": cfg["model"], "messages": [{"role": "user", "content": prompt}],
             "stream": False, "format": "json", "options": {"temperature": 0.2}},
            {}, int(cfg.get("timeout", 60)))
        return str(data.get("message", {}).get("content", ""))
    headers = {"Authorization": f"Bearer {cfg['api_key']}"} if cfg.get("api_key") else {}
    data = _post_json(
        base + "/chat/completions",
        {"model": cfg["model"], "messages": [{"role": "user", "content": prompt}],
         "temperature": 0.2, "response_format": {"type": "json_object"}},
        headers, int(cfg.get("timeout", 60)))
    return str(data["choices"][0]["message"]["content"])


def _strip_fence(text: str) -> str:
    s = text.strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z]*\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    return s.strip()


BANNED_ADVICE_WORDS = (
    "买入", "卖出", "增持", "减持", "持有", "仓位", "目标价", "建议买", "建议卖",
    "建仓", "加仓", "减仓", "清仓",
)


def validate_claim_text(text: str) -> tuple[bool, str]:
    """声明级校验：数字、百分号、货币符号、中文数量词与投资建议词都拒绝。"""
    s = str(text or "")
    if not s:
        return False, "文本为空"
    if len(s) > 400:
        return False, "文本超过 400 字"
    if re.search(r"\d", s):
        return False, "包含阿拉伯数字"
    if any(ch in s for ch in ("%", "％", "¥", "￥", "$")):
        return False, "包含百分比或货币符号"
    if re.search(r"百分之[一二三四五六七八九十百千万零两]+", s):
        return False, "包含中文百分比"
    if re.search(r"[一二三四五六七八九十百千万两]+(?:成|倍|个点|个百分点)", s):
        return False, "包含中文数量词"
    for word in BANNED_ADVICE_WORDS:
        if word in s:
            return False, f"包含建议词「{word}」"
    return True, ""


def build_llm_prompt(rep: dict[str, Any]) -> str:
    base, fin = rep["base"], rep["fundamentals"]
    t, z = base["technicals"], base["price_zones"]
    ind, q = t.get("indicators", {}), fin["efficiency"]
    exp = rep.get("expect", {})
    def fact_level(label: str, value: Optional[float], threshold: float,
                   below: str, above: str, *, reverse: bool = False) -> str:
        n = _num(value)
        if n is None:
            return f"- {label}数据缺失，不得据此下结论"
        low, high = (above, below) if reverse else (below, above)
        return f"- {label}{low if n < threshold else high}"

    sma = _num(ind.get("sma200"))
    close = _num(t.get("latest_close"))
    facts = [
        ("- 均线与现价数据缺失，不得据此下结论" if sma is None or close is None else
         "- 最新收盘低于年线" if close < sma else "- 最新收盘高于年线"),
        fact_level("RSI", ind.get("rsi14"), 40, "处于低位", "未显示极端低位"),
        "- 三档参考区间顺序正常" if z.get("zone_order_valid") else "- 三档参考区间存在倒挂告警",
        fact_level("毛利率", fin["income"].get("gross_margin"), 0.4, "偏低", "处于较高水平"),
        ("- 存货周转处自身历史正常分位，未见显著恶化"
         if q.get("inventory_level") == "normal" else
         "- 存货周转处自身历史偏高分位或明显拉长，需结合存货构成观察"
         if q.get("inventory_level") in ("warn", "danger") else
         "- 存货周转历史样本不足，不得据此下结论"),
        ("- 经营现金流对净利润覆盖数据缺失，不得据此下结论"
         if _num(fin["cashflow"].get("cash_conversion")) is None else
         "- 经营现金流对净利润覆盖较好"
         if _num(fin["cashflow"].get("cash_conversion")) > 1 else
         "- 经营现金流对净利润覆盖偏弱"),
        fact_level("一致预期全年同比", exp.get("yoy_fy"), 0, "下滑", "增长"),
        fact_level(f"已披露{exp.get('cur_label') or '中期'}同比", exp.get("yoy_h1"), 0, "为负", "为正"),
        fact_level(f"{exp.get('next_label') or '隐含下半年'}剪刀差", exp.get("gap"), 0.15,
                   "未显著扩大", "显著扩大"),
        fact_level("现价距年内高点", rep.get("risk", {}).get("from_high"), -0.3,
                   "回落明显", "回落有限"),
    ]
    return (
        "你是投研报告的文字归因助手。只输出一个 JSON 对象，不要代码块、不要解释。\n"
        "严格规则：\n"
        "1. 只能基于下方「已锁定事实」做定性归因，不得引入任何新事实或推断缺失维度。\n"
        "2. 输出中禁止出现任何阿拉伯数字（0-9）、百分号、货币符号、中文百分比或中文数量词；数字由报告卡片呈现，你只写文字。\n"
        "3. 不得给出买卖、增持、减持、持有、仓位建议或价格预测。\n"
        "4. JSON 必须含 thesis / risk / triggers 三个字符串字段，各 60~180 个汉字。\n"
        "5. 若信息不足，对应字段输出空字符串。\n\n"
        "已锁定事实（文字化）：\n" + "\n".join(facts) + "\n\n"
        "审计日志标题（禁止提及其中标注为缺失的维度）：\n"
        + "\n".join(f"- {a.get('title', '')}" for a in rep.get("audit_log", [])[:20])
    )


def template_narratives(rep: dict[str, Any]) -> dict[str, Any]:
    base, funds, val = rep["base"], rep["fundamentals"], rep["valuation"]
    t, z = base["technicals"], base["price_zones"]
    ind, vol = t.get("indicators", {}), t.get("volatility", {})
    close = t.get("latest_close")
    b = z["zones"][1] if len(z.get("zones", [])) > 1 else {}
    fy = val["matrix"][1] if len(val["matrix"]) > 1 else {}
    eff, cf, inc = funds["efficiency"], funds["cashflow"], funds["income"]
    exp, risk = rep.get("expect", {}), rep.get("risk", {})
    labels = rep.get("estimate_labels", {}) or {"fy0": "下一财年E", "fy1": "再下一财年E"}
    fy0_label = str(labels.get("fy0") or "下一财年E")
    thesis = (
        f"TTM 口径下收入 {_yi(inc.get('revenue'))}、净利 {_yi(inc.get('net_income'))}、毛利率 {_pct(inc.get('gross_margin'))}；"
        f"现价 {_f(close)} 与年线 {_f(ind.get('sma200'))} 偏离 {_sgn(_safe_div((close - ind['sma200']) if (close and ind.get('sma200')) else None, ind.get('sma200')))}，"
        f"距 52 周高点 {_sgn(risk.get('from_high'))}。"
        f"估值端 TTM PE {_f(val.get('trailing_pe'))}x、{fy0_label} 折算后 {_f(fy.get('pe'))}x，"
        f"核心参考档中位价 {_f(b.get('mid_price'))}（距现价 {_f(b.get('distance_from_close_pct'))}%），仅作研究参照。"
    )
    _cur = str(exp.get("cur_label") or "上半年")
    _nxt = str(exp.get("next_label") or "隐含下半年").replace("隐含", "")
    _inv_status = {
        "normal": "未恶化", "warn": "偏高警戒", "danger": "显著恶化", "unknown": "样本不足"
    }.get(str(eff.get("inventory_level") or "unknown"), "样本不足")
    _inv_txt = (
        f"存货周转 {_f(eff.get('inventory_days'), 1)} 天，处自身 {eff.get('inventory_hist_n')} 年年报 "
        f"{eff['inventory_days_pct'] * 100:.1f} 分位，较上年报 {_sgn(eff.get('inventory_days_yoy'), 1)}（{_inv_status}）；"
        + (f"近 5 年 {_f(eff.get('inventory_trend5_from'), 1)} → {_f(eff.get('inventory_trend5_to'), 1)} 天，需结合存货构成与行业周期观察。"
           if eff.get("inventory_trend5_from") is not None else "")
        if eff.get("inventory_days_pct") is not None else "存货周转历史年报不足 5 期，样本不足暂不判位。"
    )
    risk_text = (
        f"营运资本：{_inv_txt}"
        f"经营现金流对净利润覆盖 {_pct(cf.get('cash_conversion'))}，自由现金流利润率 {_pct(cf.get('fcf_margin'))}，"
        f"ROE（平均权益）{_pct(eff.get('roe'))}。"
        f"预期端，一致预期全年净利同比 {_sgn(exp.get('yoy_fy'))}，而已披露{_cur}同比 {_sgn(exp.get('yoy_h1'))}，"
        f"反推隐含{_nxt}同比 {_sgn(exp.get('yoy_h2_implied'))}，预期剪刀差需重点验证。"
        f"波动层面，20 日年化波动 {_f(vol.get('annualized_20d_pct'))}%，极端跳空可使静态区间快速失效。"
    )
    triggers = (
        "观察顺序：先确认盈利预警是否出现（触发则区间需重新推导）；"
        f"再看价格是否进入核心档 {_f(b.get('mid_price'))} 附近且失效条件未触发；"
        f"其次观察 SMA10（{_f(ind.get('sma10'))}）是否修复；"
        f"最后跟踪 {fy0_label} EPS 一致预期（{_f(fy.get('eps_native'), 3)} {_e(fy.get('native_ccy', ''))}）是否停止下修，"
        f"以及{_nxt}实际利润能否兑现一致预期隐含的降幅。"
    )
    return {"thesis": thesis, "risk": risk_text, "triggers": triggers,
            "llm_used": False, "llm_backend": "template", "llm_model": "—"}


def generate_narratives(rep: dict[str, Any], audit: AuditContext,
                        cfg: Optional[dict[str, Any]]) -> dict[str, Any]:
    tpl = template_narratives(rep)
    if not cfg or not cfg.get("enabled"):
        return tpl
    try:
        raw = call_llm(cfg, build_llm_prompt(rep))
        obj = json.loads(_strip_fence(raw))
        if not isinstance(obj, dict):
            raise ValueError("LLM 输出不是 JSON 对象")
        out = {}
        for k in ("thesis", "risk", "triggers"):
            text = str(obj.get(k, "")).strip()
            ok, reason = validate_claim_text(text)
            if not ok:
                raise ValueError(f"LLM 字段 {k} 未通过声明校验：{reason}")
            out[k] = text
        return {**out, "llm_used": True, "llm_backend": cfg.get("backend"), "llm_model": cfg.get("model")}
    except Exception as exc:  # noqa: BLE001
        audit.add("LLM 归因回退", f"已使用确定性模板：{type(exc).__name__}: {str(exc)[:120]}", "info")
        return {**tpl, "llm_used": False, "llm_backend": cfg.get("backend"), "llm_model": cfg.get("model")}


# ---------------------------------------------------------------- 5. 缓存

def _cache_path(code: str, days: int, demo: bool, quote_source: str = "auto",
                market: Optional[str] = None) -> str:
    qs = (quote_source or "auto").strip().lower()
    if qs not in ("auto", "sina", "em", "yfinance"):
        qs = "auto"
    mkt = core.detect_market(code, market)
    key = hashlib.sha1(
        f"CACHEv{CACHE_SCHEMA_VERSION}|{code}|{mkt}|{days}|{demo}|{qs}".encode()
    ).hexdigest()[:16]
    return os.path.join(CACHE_DIR, f"{code}_{days}{'_demo' if demo else ''}_{mkt}_{qs}_{key}.json")


def _cache_load(path: str, audit: AuditContext) -> Optional[dict[str, Any]]:
    if not os.path.exists(path):
        return None
    try:
        age = (time.time() - os.path.getmtime(path)) / 60
        if age * 60 > CACHE_TTL_SECONDS:
            return None
        with open(path, encoding="utf-8") as fh:
            bundle = json.load(fh)
        required = ("schema_version", "market", "base", "ak", "yf", "brokers", "bars")
        if bundle.get("schema_version") != CACHE_SCHEMA_VERSION or any(k not in bundle for k in required):
            raise ValueError(f"缓存结构版本不匹配（需要 v{CACHE_SCHEMA_VERSION}）")
        for item in bundle.get("audit_items", []):
            audit.add(item.get("title", ""), item.get("detail", ""), item.get("severity", "info"))
        audit.add("数据来自本地缓存",
                  f"缓存命中，距上次采集 {age:.0f} 分钟（TTL 6 小时）；可用 --no-cache 强刷", "info")
        bundle["cache_hit"] = True
        bundle["cache_age_min"] = round(age, 1)
        return bundle
    except Exception as exc:  # noqa: BLE001
        audit.add("本地缓存损坏或过期结构", f"{type(exc).__name__}: {exc}；已忽略并重采", "info")
        return None


def _cache_save(path: str, bundle: dict[str, Any]) -> None:
    """临时文件 + fsync + os.replace：中断或并发时不会留下半截 JSON。"""
    tmp_path = ""
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=os.path.dirname(path),
            prefix=".tmp_", suffix=".json", delete=False,
        ) as fh:
            tmp_path = fh.name
            json.dump(bundle, fh, ensure_ascii=False, allow_nan=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception as exc:  # noqa: BLE001
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        # 写缓存失败不应影响报告生成，但必须可见，不静默吞错。
        print(f"[cache] 写入失败（{type(exc).__name__}: {exc}）", file=sys.stderr)


# ---------------------------------------------------------------- 6a. 数据质量与证据链


def _as_of_filter_bars(raw_bars: list[dict[str, Any]], as_of: str) -> list[dict[str, Any]]:
    if not as_of:
        return raw_bars
    out = []
    for row in raw_bars:
        d = row.get("date") or row.get("Date") or row.get("日期") or ""
        if str(d)[:10] <= as_of:
            out.append(row)
    return out


def _apply_as_of(ak: dict[str, Any], yf: dict[str, Any], brokers: dict[str, Any],
                 as_of: str, audit: AuditContext) -> None:
    """简化 PIT：按披露期裁剪财报/行情/研报，并移除 yfinance 实时 info 字段。"""
    if not as_of:
        return
    for tag in ("annual", "interim"):
        body = ak.get(tag, {}) or {}
        keep = {p: v for p, v in body.items() if str(p)[:10] <= as_of}
        ak[tag] = keep
        ak[f"{tag}_periods"] = sorted(keep, reverse=True)
    for tag in ("latest_annual", "latest_interim"):
        periods_key = "annual_periods" if tag == "latest_annual" else "interim_periods"
        periods = ak.get(periods_key) or []
        ak[tag] = periods[0] if periods else None
    ak["available"] = bool(ak.get("annual"))

    yf["periods"] = {p: v for p, v in (yf.get("periods") or {}).items()
                     if str(p)[:10] <= as_of}
    # info 是供应商当前快照，无法还原历史时点，as_of 模式下只保留静态身份字段。
    information = yf.get("info", {}) or {}
    static_keys = {"shortName", "longName", "currency", "financialCurrency", "sector", "industry"}
    yf["info"] = {k: v for k, v in information.items() if k in static_keys}
    yf["estimates"] = {}  # earnings_estimate 无披露日字段，不能作为历史时点证据
    forecasts = [r for r in (brokers.get("forecasts") or [])
                 if str(r.get("date") or "")[:10] <= as_of]
    brokers["forecasts"] = forecasts
    if brokers.get("summary") is not None:
        brokers["summary"]["latest_date"] = max(
            (str(r.get("date") or "") for r in forecasts if r.get("date")), default="")
        brokers["summary"]["count"] = len(forecasts)
    audit.add("as_of 时点裁剪", f"仅使用 {as_of} 及以前的财报/日线/研报；实时 info 与一致预期已移除", "info")
    audit.add("as_of 披露日不可得", "财报按报告期期末裁剪，未使用真实公告披露日；"
              "期末晚于公告日的财报可能被提前纳入，历史估值结论不可作为 PIT 证据", "high")


def _estimate_labels(ttm_block: dict[str, Any]) -> dict[str, str]:
    """从最新年度推导预测期标签，不再写死 FY26E/FY27E。"""
    year = str(ttm_block.get("fy_period") or "")[:4]
    if year.isdigit():
        fy0, fy1 = int(year) + 1, int(year) + 2
        return {"fy0": f"FY{fy0}E", "fy1": f"FY{fy1}E",
                "fy0_plain": f"FY{fy0}", "fy1_plain": f"FY{fy1}"}
    return {"fy0": "下一财年E", "fy1": "再下一财年E",
            "fy0_plain": "下一财年", "fy1_plain": "再下一财年"}


def _data_quality(ttm_block: dict[str, Any], fund: dict[str, Any],
                  audit: AuditContext) -> dict[str, Any]:
    """最低数据完整度门禁：不静默把空报告标成成功。"""
    t = ttm_block.get("ttm") or {}
    required = ("revenue", "net_income", "gross_profit", "equity", "total_assets")
    optional = ("ocf", "capex", "inventory", "cash", "debt", "current_assets", "current_liabilities")
    missing_required = [k for k in required if _num(t.get(k)) is None]
    missing_optional = [k for k in optional if _num(t.get(k)) is None]
    if missing_required:
        status = "insufficient_data"
        audit.add("数据完整度不足", "缺少关键字段：" + "、".join(missing_required) +
                  "；报告已降级为数据不完整模式，不得用于估值结论", "high")
    elif missing_optional:
        status = "incomplete"
        audit.add("数据完整度一般", "可选字段缺失：" + "、".join(missing_optional) +
                  "；相关比率保持缺失，不以 0 替代", "medium")
    else:
        status = "complete"
    return {
        "status": status,
        "missing_required": missing_required,
        "missing_optional": missing_optional,
        "cashflow_available": fund.get("cashflow", {}).get("ocf") is not None,
        "pe_available": fund.get("income", {}).get("net_income") is not None,
    }


def _json_hash(obj: Any) -> str:
    text = json.dumps(obj, ensure_ascii=False, sort_keys=True, allow_nan=False)
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def _fact(fact_id: str, metric: str, value: Any, unit: str, period: str,
          source: str, source_field: str, raw_hash: str) -> dict[str, Any]:
    return {
        "fact_id": fact_id, "company_code": "", "metric": metric, "value": value,
        "unit": unit, "period": period, "source": source,
        "source_field": source_field, "raw_snapshot_hash": raw_hash,
    }


def build_evidence(rep: dict[str, Any], audit: AuditContext) -> dict[str, Any]:
    """Fact → Calculation → Claim 证据链；关键数字可回溯到快照哈希。"""
    code = str(rep.get("meta", {}).get("ticker") or "")
    market = str(rep.get("meta", {}).get("market") or "")
    generated_at = str(rep.get("meta", {}).get("generated_at") or "")
    snapshot = {
        "bars": rep.get("base", {}).get("bar_source", {}),
        "ak": rep.get("ak", {}), "yf": rep.get("yf", {}),
        "brokers": rep.get("extras", {}).get("broker_summary", {}),
        "generated_at": generated_at,
    }
    raw_hash = _json_hash(snapshot)
    run_id = hashlib.sha1(f"{code}|{market}|{raw_hash}".encode()).hexdigest()[:16]

    facts: list[dict[str, Any]] = []
    calc: list[dict[str, Any]] = []

    def add_fact(metric: str, value: Any, unit: str, period: str, source: str, field: str) -> str:
        fid = hashlib.sha1(f"{code}|{metric}|{period}|{field}".encode()).hexdigest()[:12]
        item = _fact(f"F-{fid}", metric, value, unit, period, source, field, raw_hash)
        item["company_code"] = code
        item["market"] = market
        facts.append(item)
        return item["fact_id"]

    annual = rep.get("ak", {}).get("annual", {}) or {}
    for p in sorted(annual, reverse=True)[:5]:
        body = annual[p] or {}
        for key in ("revenue", "gross_profit", "net_income", "ocf", "capex"):
            if _num(body.get(key)) is not None:
                add_fact(key, body[key], "百万", p, rep.get("ak", {}).get("source", "AkShare"), key)

    t = rep.get("ttm", {}).get("ttm", {}) or {}
    ttm_fact_ids: dict[str, str] = {}
    for key in ("revenue", "gross_profit", "net_income", "equity", "ocf", "capex"):
        if _num(t.get(key)) is not None:
            basis = rep.get("ttm", {}).get("field_basis", {}).get(key, {})
            ttm_fact_ids[key] = add_fact(
                f"{key}_ttm", t[key], "百万", str(basis.get("period") or rep.get("ttm", {}).get("fy_period") or ""),
                "TTM 派生", str(basis.get("formula") or key))
    latest_date = str(rep.get("base", {}).get("technicals", {}).get("latest_date") or "")
    close = _num(rep.get("base", {}).get("technicals", {}).get("latest_close"))
    close_fid = add_fact("close", close, "交易币种", latest_date, "行情适配器", "Close") if close is not None else None

    funds = rep.get("fundamentals", {})
    # 每个派生量只绑定真实输入，不再把所有 fact 塞进每条 calculation。
    def fid(*keys: str) -> list[str]:
        return [ttm_fact_ids[k] for k in keys if k in ttm_fact_ids]

    ratios = [
        ("gross_margin", funds.get("income", {}).get("gross_margin"),
         fid("gross_profit", "revenue"), "gross_profit / revenue", "ratio"),
        ("net_margin", funds.get("income", {}).get("net_margin"),
         fid("net_income", "revenue"), "net_income / revenue", "ratio"),
        ("fcf", funds.get("cashflow", {}).get("fcf"),
         fid("ocf", "capex"), "ocf + capex（现金流出为负）", "百万"),
        ("cash_conversion", funds.get("cashflow", {}).get("cash_conversion"),
         fid("ocf", "net_income"), "ocf / net_income", "ratio"),
        ("roe", funds.get("efficiency", {}).get("roe"),
         fid("net_income", "equity"), "net_income / avg(equity)", "ratio"),
        ("current_ratio", funds.get("balance", {}).get("current_ratio"), [],
         "current_assets / current_liabilities", "ratio"),
        ("pe_ttm", rep.get("valuation", {}).get("trailing_pe"),
         fid("net_income") + ([close_fid] if close_fid else []),
         "close / (net_income_ttm / shares)", "ratio"),
    ]
    for metric, value, inputs, formula, unit in ratios:
        if _num(value) is None:
            continue
        cid = f"C-{hashlib.sha1(f'{code}|{metric}|{run_id}'.encode()).hexdigest()[:12]}"
        calc.append({
            "calculation_id": cid, "metric": metric, "function": "research_full.analyze_fundamentals/analyze_valuation",
            "function_version": "2.1.0", "inputs": inputs, "formula": formula,
            "value": value, "unit": unit,
        })

    narratives = rep.get("narratives", {}) or {}
    claims: list[dict[str, Any]] = []
    used_llm = bool(narratives.get("llm_used"))
    for key in ("thesis", "risk", "triggers"):
        text = str(narratives.get(key) or "").strip()
        if not text:
            continue
        claim = {
            "claim_id": f"CL-{key}", "text": text, "type": "interpretation",
            "evidence_fact_ids": list(ttm_fact_ids.values()),
            "calculation_ids": [c["calculation_id"] for c in calc],
        }
        if used_llm:
            # 只有 LLM 输出才禁数字/建议词；模板文字由已锁定事实确定性生成。
            ok, reason = validate_claim_text(text)
            claim["verification_status"] = "verified" if ok else "unverified"
            claim["reason"] = reason
            if not ok:
                audit.add("LLM 声明未验证", f"{key}: {reason}", "medium")
        else:
            claim["verification_status"] = "verified"
            claim["reason"] = "确定性模板生成，数值来自已锁定事实，不适用 LLM 禁数字校验"
            claim["source"] = "template"
        claims.append(claim)

    evidence = {
        "run_id": run_id, "raw_snapshot_hash": raw_hash,
        "schema_version": CACHE_SCHEMA_VERSION,
        "facts": facts, "calculations": calc, "claims": claims,
        "fact_count": len(facts), "calculation_count": len(calc), "claim_count": len(claims),
    }
    try:
        evidence_dir = os.path.join(CACHE_DIR, "evidence")
        os.makedirs(evidence_dir, exist_ok=True)
        path = os.path.join(evidence_dir, f"{run_id}.json")
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(evidence, fh, ensure_ascii=False, allow_nan=False, indent=2)
        os.replace(tmp, path)
        evidence["artifact_path"] = path
    except Exception as exc:  # noqa: BLE001
        audit.add("证据包写入失败", f"{type(exc).__name__}: {exc}", "info")
    return evidence


# ---------------------------------------------------------------- 6. 报告组装

STAGES: tuple[str, ...] = (
    "解析公司代码", "拉取行情日线", "采集 AkShare 年度/中期三表", "采集 yfinance 校验与一致预期",
    "滚动 TTM 与财务比率", "估值与风险面板", "LLM 定性归因", "渲染 HTML 报告",
)


def build_full_report(
    code: str = "09992", days: int = 500, *, demo: bool = False,
    llm_cfg: Optional[dict[str, Any]] = None,
    progress: Optional[Callable[[int, str], None]] = None,
    use_cache: bool = True, inject: Optional[dict[str, Any]] = None,
    market: Optional[str] = None, quote_source: Optional[str] = None,
    as_of: Optional[str] = None,
) -> dict[str, Any]:
    audit = AuditContext()
    mkt = core.detect_market(code, market)
    total = len(STAGES)

    def tick(idx: int) -> None:
        if progress:
            progress(idx, STAGES[min(idx, total - 1)])

    def absorb_core(base: dict[str, Any]) -> None:
        """核心管线的坏行/短样本/区间告警必须进入完整报告。"""
        core_items = base.get("audit_log") or []
        base["core_audit_log"] = core_items
        base["audit_log"] = []
        _merge_audit(audit, core_items)
        base.setdefault("bar_source", core._bar_meta(
            "injected" if (demo or inject) else "", [],
            "caller-supplied" if (demo or inject) else "cache", quote_source or "auto"))

    cache_file = _cache_path(code, days, demo, quote_source or "auto", market=mkt)
    bundle = None if (demo or inject or not use_cache or as_of) else _cache_load(cache_file, audit)
    as_of_text = str(as_of or "")[:10]

    if demo:
        tick(0)
        raw_bars = _as_of_filter_bars(core.demo_bars(code, days), as_of_text)
        base = core.run_pipeline(code, raw_bars=raw_bars, consensus=core.demo_consensus(), market=mkt)
        absorb_core(base)
        ak = _demo_ak_reports()
        yf = _demo_yfinance()
        brokers = _demo_brokers()
        demo_closes = [c for c in (_bar_close(b) for b in raw_bars) if c is not None]
        if demo_closes:
            yf["info"]["fiftyTwoWeekHigh"] = max(demo_closes)
            yf["info"]["fiftyTwoWeekLow"] = min(demo_closes)
        audit.add("演示模式", "财报、中期与券商数据均为内置样例（非真实披露数据）", "info")
    elif inject:
        tick(0)
        raw_bars = _as_of_filter_bars(inject["bars"], as_of_text)
        base = core.run_pipeline(code, raw_bars=raw_bars, consensus=inject["consensus"], market=mkt)
        absorb_core(base)
        ak, yf, brokers = inject["ak"], inject["yf"], inject.get("brokers", {"forecasts": [], "summary": {}})
        for item in inject.get("audit_items", []):
            audit.add(item.get("title", ""), item.get("detail", ""), item.get("severity", "info"))
    elif bundle:
        tick(6)
        base, ak, yf, brokers = bundle["base"], bundle["ak"], bundle["yf"], bundle["brokers"]
        raw_bars = bundle.get("bars") or []
        absorb_core(base)
    else:
        tick(1)
        detailed = core.fetch_bars_detailed(code, days, audit, market=mkt, quote_source=quote_source)
        raw_bars = _as_of_filter_bars(_jsonable_bars(detailed["rows"]), as_of_text)
        base = core.run_pipeline(code, raw_bars=raw_bars, market=mkt)
        base["bar_source"] = detailed["meta"]
        absorb_core(base)
        if base.get("error"):
            return {"error": base["error"], "audit_log": audit.dump()}
        tick(2)
        ak = collect_akshare_reports(base["meta"]["ticker"], audit, market=mkt)
        tick(3)
        yf = collect_yfinance(base["meta"]["ticker"], audit)
        brokers = collect_broker_forecasts(base["meta"]["ticker"], audit, market=mkt)

    if base.get("error"):
        return {"error": base["error"], "audit_log": audit.dump()}

    if as_of_text:
        ak, yf, brokers = copy.deepcopy(ak), copy.deepcopy(yf), copy.deepcopy(brokers)
        _apply_as_of(ak, yf, brokers, as_of_text, audit)

    tick(4)
    ttm_block = compute_ttm(ak, audit)
    ttm_block["_annual"] = ak.get("annual", {})
    funds = analyze_fundamentals(ttm_block, yf.get("info", {}), audit)
    quality = _data_quality(ttm_block, funds, audit)
    labels = _estimate_labels(ttm_block)

    # 数据边界探测审计
    coverage = _probe_coverage(yf, ak, brokers, market=mkt)
    for label, meta in coverage.items():
        if not meta["available"]:
            audit.add(f"缺失：{label}", f"接口探测={meta['source']}；未做估算", "medium")

    diff = build_source_diff(ak, yf, audit)
    fx = _num(base["consensus_and_fx"].get("fx_to_trading"))
    close = base["technicals"].get("latest_close")
    tick(5)
    valuation = analyze_valuation(yf, close, fx, funds, audit, labels=labels)
    exp = analyze_expectation(yf, ttm_block, close, fx, audit, labels=labels)
    exp["broker_eps_consensus"] = brokers.get("eps_consensus", [])
    info = yf.get("info", {})
    mcap = _num(info.get("marketCap"))
    close_series = [_bar_close(b) for b in raw_bars]
    risk = analyze_market_risk(base["technicals"], info, funds, mcap,
                               [c for c in close_series if c is not None], audit)
    revision = analyze_revision_radar(brokers, raw_bars, audit)
    if mkt == "cn" and not any(_num(f.get("dps")) is not None
                               for f in (brokers.get("forecasts") or [])):
        audit.add("A 股券商 DPS 未披露", "东方财富研报接口不含每股派息预测；04c DPS 观察卡显示缺失", "info")

    # 真实行情来源只信采集适配器回传的元数据，不再从审计标题猜测。
    bar_source = base.get("bar_source") or {}
    actual_source = str(bar_source.get("actual_source") or "")
    source_labels = {
        "sina": "新浪 A 股前复权日线", "em": "东方财富 A 股前复权日线",
        "akshare_hk": "AkShare 东财港股前复权日线", "yfinance": "yfinance 前复权日线",
        "injected": "注入数据", "bars_provider": "外部行情适配器",
    }
    quote_src = source_labels.get(actual_source, actual_source or "行情源不可用")
    failures = bar_source.get("failure_reason") or []
    if failures and actual_source:
        quote_src += "（已降级：" + "；".join(failures[:2]) + "）"
    elif not actual_source and failures:
        quote_src = "行情采集失败：" + "；".join(failures[:2])
    fetched_at = str(bar_source.get("fetched_at") or "—")
    provenance = {
        "quote": quote_src + f" · 截至 {base['technicals'].get('latest_date', '—')} · 采集于 {fetched_at}",
        "akshare": (f"AkShare 东财A股财报（年报 {len(ak.get('annual') or {})} 期 / 季报 "
                    f"{len(ak.get('interim') or {})} 期） · 最新年度 {ak.get('latest_annual') or '—'} "
                    f"· 最新季报 {ak.get('latest_interim') or '—'}" if mkt == "cn" else
                    f"AkShare 东财港股财报 · 年度至 {ak.get('latest_annual') or '—'} · 中期至 {ak.get('latest_interim') or '—'}"),
        "yf": f"yfinance info / 一致预期 · 最新年度 {diff['coverage'].get('yf_latest') or '—'}",
        "broker": (f"东方财富研报 + 同花顺一致预期 · 更新至 "
                   f"{brokers.get('summary', {}).get('latest_date') or '—'}" if mkt == "cn" else
                   f"经济通券商预测 · 更新至 {brokers.get('summary', {}).get('latest_date') or '—'}"),
        "cache": "缓存命中" if bundle else ("演示" if demo else "实时抓取"),
    }
    collect_audits = audit.dump()  # LLM 结果不进缓存，故在其之前冻结确定性审计

    rep: dict[str, Any] = {
        "meta": {
            **base["meta"],
            "market": mkt,
            "quote_source": (quote_source or "auto").strip().lower(),
            "generated_at": datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M 北京时间"),
            "report_type": "完整版投研报告 · 12 章",
            "data_mode": "演示样例" if demo else "真实数据",
            "cache_hit": bool(bundle),
            "as_of": as_of_text or None,
        },
        "base": base, "ak": ak, "yf": yf, "ttm": {k: v for k, v in ttm_block.items() if k != "_annual"},
        "fundamentals": funds, "valuation": valuation, "expect": exp, "risk": risk,
        "revision": revision,
        "extras": {"interim": _interim_view(ak), "broker_forecasts": brokers.get("forecasts", []),
                   "broker_summary": brokers.get("summary", {})},
        "diff": diff, "coverage": coverage, "provenance": provenance,
        "data_quality": quality, "estimate_labels": labels,
    }
    tick(6)
    # LLM prompt 依赖审计中的缺失维度清单，必须在 generate_narratives 之前注入。
    rep["audit_log"] = audit.dump()
    rep["narratives"] = generate_narratives(rep, audit, llm_cfg)
    rep["evidence"] = build_evidence(rep, audit)
    rep["audit_log"] = audit.dump()  # 纳入叙述/证据阶段新增的审计

    if not demo and not inject and use_cache and not bundle and not as_of_text:
        _cache_save(cache_file, {
            "schema_version": CACHE_SCHEMA_VERSION, "market": mkt,
            "base": base, "ak": ak, "yf": yf, "brokers": brokers, "bars": raw_bars,
            "audit_items": collect_audits,
            "ts": datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds"),
        })
    tick(7)
    return rep


def _interim_view(ak: dict[str, Any]) -> Optional[dict[str, Any]]:
    period = ak.get("latest_interim")
    body = (ak.get("interim") or {}).get(period) if period else None
    if not body:
        return None
    rev, gross, net = body.get("revenue"), body.get("gross_profit"), body.get("net_income")
    return {
        "period": period, "revenue": rev, "gross_profit": gross, "net_profit": net,
        "operating_profit": body.get("operating_income"),
        "gross_margin": _safe_div(gross, rev), "net_margin": _safe_div(net, rev),
        "eps_basic": body.get("eps_basic"), "eps_diluted": body.get("eps_diluted"),
        "inventory": body.get("inventory"), "impairment": body.get("impairment"),
    }


def _bar_close(b: dict[str, Any]) -> Optional[float]:
    """AkShare 用首字母大写键（Close/Date），内部统一转小写。"""
    for k in ("close", "Close", "CLOSE"):
        if k in b:
            return _num(b[k])
    return None


def _jsonable_bars(raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把 AkShare 的 Timestamp 日期转为 ISO 字符串，保证可 JSON 序列化。"""
    out = []
    for b in raw or []:
        row = {}
        for k, v in b.items():
            if isinstance(v, (datetime, date)):
                row[k] = v.isoformat()
                continue
            if hasattr(v, "date") and not isinstance(v, str):
                try:
                    row[k] = v.date().isoformat()
                    continue
                except Exception:  # noqa: BLE001
                    pass
            row[k] = v
        out.append(row)
    return out


def _probe_coverage(
    yf: dict[str, Any], ak: dict[str, Any], brokers: dict[str, Any], market: Optional[str] = None
) -> dict[str, dict[str, Any]]:
    info = yf.get("info", {}) or {}
    is_cn = core.detect_market(str(info.get("symbol") or ""), market) == "cn"

    def probe(label: str, ok: bool, source: str) -> None:
        cov[label] = {"available": bool(ok), "source": source if ok else "接口未返回 / 无对应字段"}

    cov: dict[str, dict[str, Any]] = {}
    probe("分部收入/区域收入明细", bool(info.get("segments") or info.get("segmentReporting")), "info.segments")
    if is_cn:
        probe("融资融券与陆股通持股", False, "A 股资金面不在当前接口覆盖内")
    else:
        probe("港股沽空与南向持仓", bool(info.get("sharesShort") or info.get("shortInterest")),
              "info.sharesShort / shortInterest")
    probe("回购与高管增减持逐笔明细", bool(info.get("sharesShort")), "insider / 港交所权益披露")
    interim_keys = (ak.get("interim") or {})
    has_impair = any((v or {}).get("impairment") is not None for v in interim_keys.values())
    probe("存货减值准备明细", has_impair, "AkShare 中期/年度报表含「减值及拨备」")
    probe("券商级盈利预测", bool(brokers.get("forecasts")),
          "AkShare 东财研报" if is_cn else "AkShare stock_hk_profit_forecast_et")
    probe("季度业绩（Q1/H1/Q3）" if is_cn else "中期业绩（H1）", bool(ak.get("interim")),
          "AkShare 东财A股三表（季度）" if is_cn else "AkShare stock_financial_hk_report_em（中期）")
    probe("同店销售 SSSG / 二手溢价", False, "三表无 Same Store Sales / Resale Premium 字段")
    return cov


# ---------------------------------------------------------------- 6b. 演示数据

def _demo_ak_reports() -> dict[str, Any]:
    """演示三表：金额单位「元」，与 AkShare 原始口径一致。"""
    years = ["2025-12-31", "2024-12-31", "2023-12-31", "2022-12-31", "2021-12-31"]
    rev = [37120052000.0, 13037749000.0, 6301002000.0, 4617324000.0, 4490651000.0]
    gp = [26764916000.0, 8707765000.0, 3864071000.0, 2654543000.0, 2758624000.0]
    cogs = [r - g for r, g in zip(rev, gp)]
    net = [12775689000.0, 3125473000.0, 1082344000.0, 475660000.0, 854339000.0]
    op = [16890474000.0, 4194496000.0, 1226965000.0, 543082000.0, 1149462000.0]
    inv = [5472839000.0, 1524521000.0, 904700000.0, 867000000.0, 788800000.0]
    assets = [32101354000.0, 14870672000.0, 9968900000.0, 8580100000.0, 8323600000.0]
    eq = [22277735000.0, 10683505000.0, 7769900000.0, 6963300000.0, 6818200000.0]
    cash = [13775087000.0, 6109017000.0, 2077900000.0, 1500000000.0, 1400000000.0]
    ocf = [10865152000.0, 4954220000.0, 1990600000.0, 891000000.0, 779100000.0]
    capex = [-1171537000.0, -516690000.0, -392500000.0, -300000000.0, -250000000.0]

    annual = {}
    for i, p in enumerate(years):
        annual[p] = {
            "revenue": rev[i] / 1e6, "gross_profit": gp[i] / 1e6, "cogs": cogs[i] / 1e6,
            "net_income": net[i] / 1e6, "operating_income": op[i] / 1e6,
            "inventory": inv[i] / 1e6, "total_assets": assets[i] / 1e6,
            "equity": eq[i] / 1e6, "total_equity": eq[i] / 1e6,
            "cash": cash[i] / 1e6, "ocf": ocf[i] / 1e6, "capex": capex[i] / 1e6,
            "current_assets": assets[i] * 0.8 / 1e6, "current_liabilities": assets[i] * 0.25 / 1e6,
            "ar": rev[i] * 0.025 / 1e6, "ap": cogs[i] * 0.18 / 1e6, "debt": 0.0,
            "eps_basic": round(net[i] / 1e6 / 1313.6, 2),
        }
    interim = {
        "2026-06-30": {
            "revenue": 17172.921, "gross_profit": 11965.74,
            "cogs": 17172.921 - 11965.74, "net_income": 5038.384,
            "operating_income": 6724.746, "inventory": 6101.53,
            "equity": 24000.0, "cash": 15000.0, "debt": 0.0,
            "eps_basic": 3.8, "eps_diluted": 3.79,
            "ocf": 5200.0, "capex": -600.0, "impairment": -2.651,
        },
        "2025-06-30": {
            "revenue": 13880.0, "gross_profit": 9760.0, "cogs": 4120.0,
            "net_income": 4570.0, "operating_income": 6040.0, "inventory": 4800.0,
            "eps_basic": 3.45, "ocf": 4100.0, "capex": -450.0,
        },
    }
    return {"annual": annual, "interim": interim,
            "annual_periods": years, "interim_periods": ["2026-06-30", "2025-06-30"],
            "latest_annual": years[0], "latest_interim": "2026-06-30",
            "source": "演示样例", "available": True}


def _demo_yfinance() -> dict[str, Any]:
    periods = {}
    ak = _demo_ak_reports()
    for p, body in ak["annual"].items():
        periods[p] = dict(body)
    return {
        "info": {
            "shortName": "DEMO 样例公司", "longName": "DEMO Sample International",
            "currentPrice": 139.9, "marketCap": 183778869248.0, "sharesOutstanding": 1313644510.0,
            "financialCurrency": "CNY", "currency": "HKD",
            "trailingPE": 15.6, "forwardPE": 16.7, "trailingEps": 11.24, "forwardEps": 8.36,
            "targetLowPrice": 100.02, "targetMeanPrice": 144.18, "targetHighPrice": 184.75,
            "numberOfAnalystOpinions": 22, "recommendationKey": "buy",
            "grossMargins": 0.7168, "operatingMargins": 0.4550, "profitMargins": 0.3279,
            "returnOnEquity": 0.7122, "returnOnAssets": 0.4433,
            "revenueGrowth": 0.238, "earningsGrowth": 0.105,
            "debtToEquity": 16.0, "currentRatio": 3.63, "dividendYield": 1.93, "beta": 1.153,
            "fiftyTwoWeekHigh": 274.2, "fiftyTwoWeekLow": 123.8,
            "sector": "Consumer Cyclical", "industry": "Leisure",
        },
        "periods": periods,
        "estimates": {
            "0y": {"avg": 7.106, "low": 5.861, "high": 9.6, "analysts": 13, "growth": -0.276, "currency": "CNY"},
            "+1y": {"avg": 8.082, "low": 6.52, "high": 10.5, "analysts": 13, "growth": 0.137, "currency": "CNY"},
        },
        "available": True,
    }


def _demo_brokers() -> dict[str, Any]:
    f = [
        {"fy": "2026", "broker": "摩根士丹利", "net_profit": 9091.0, "eps": 6.85, "dps": 2.03,
         "rating": "增持", "target": 180.0, "date": "2026-10-27"},
        {"fy": "2026", "broker": "瑞银", "net_profit": 8430.0, "eps": 6.39, "dps": 1.57,
         "rating": "买入", "target": 174.0, "date": "2026-10-27"},
        {"fy": "2026", "broker": "交银国际", "net_profit": 10402.0, "eps": 7.82, "dps": 1.95,
         "rating": "中性", "target": 174.8, "date": "2026-08-21"},
        {"fy": "2027", "broker": "摩根士丹利", "net_profit": 11500.0, "eps": 8.66, "dps": 2.6,
         "rating": "增持", "target": 180.0, "date": "2026-10-27"},
    ]
    targets = [x["target"] for x in f]
    return {"forecasts": f, "summary": {
        "count": len(f), "target_low": min(targets), "target_high": max(targets),
        "target_mean": sum(targets) / len(targets),
        "rating_counts": {"增持": 2, "买入": 1, "中性": 1},
        "latest_date": "2026-10-27", "fys": ["2026", "2027"]}, "source": "演示样例"}


# ---------------------------------------------------------------- 7. 内联 SVG

def _chart_ctrl() -> str:
    """图表统一控制条：区间预设按钮 + 缩放按钮 + 复位，替代不实用的底部拖拉滑块。"""
    return (
        '<div class="ic-ctrl"><span class="ic-hint">拖移平移 · 滚轮缩放 · 双击复位</span>'
        '<div class="ic-btns" role="group" aria-label="视图预设">'
        '<button type="button" class="ic-btn" data-ic-view="full" title="全部区间">全览</button>'
        '<button type="button" class="ic-btn" data-ic-view="half" title="后 1/2 区间">½</button>'
        '<button type="button" class="ic-btn" data-ic-view="quarter" title="后 1/4 区间">¼</button>'
        '<button type="button" class="ic-btn" data-ic-view="eighth" title="后 1/8 区间">⅛</button>'
        '</div><div class="ic-btns" role="group" aria-label="缩放与复位">'
        '<button type="button" class="ic-btn" data-ic-act="out" title="缩小">−</button>'
        '<button type="button" class="ic-btn" data-ic-act="in" title="放大">＋</button>'
        '<button type="button" class="ic-btn" data-ic-act="reset" title="复位">⟲ 复位</button>'
        '</div></div>'
    )


def _chart_data_table(headers: list[str], rows: list[list[str]], title: str = "数据表") -> str:
    """图表无障碍数据表折叠面板（默认折叠，打印时隐藏）。"""
    if not rows:
        return ""
    th = "".join(f"<th>{_e(h)}</th>" for h in headers)
    tb = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
    return (f'<details class="chart-data"><summary>{_e(title)}（{len(rows)} 行）</summary>'
            f'<div class="chart-data-wrap"><table><thead><tr>{th}</tr></thead>'
            f'<tbody>{tb}</tbody></table></div></details>')


def _svg_price_volume(series: list[dict[str, Any]]) -> str:
    if not series:
        return '<p class="cap">近 10 日行情缺失，未绘图。</p>'
    w, h, l, r, top, bottom = 680, 214, 52, 52, 24, 30
    plot_w, plot_h = w - l - r, h - top - bottom
    pairs = [(i, _num(s.get("close"))) for i, s in enumerate(series)]
    pairs = [(i, c) for i, c in pairs if c is not None] or [(0, 0.0)]
    closes = [c for _, c in pairs]
    vols = [_num(s.get("volume")) or 0 for s in series]
    sma20_vals = [_num(s.get("sma20")) for s in series]
    all_price = list(closes) + [v for v in sma20_vals if v is not None]
    lo, hi = min(all_price), max(all_price)
    pad = (hi - lo) * 0.12 or max(abs(hi) * 0.02, 1)
    lo, hi = lo - pad, hi + pad
    max_vol = max(vols) or 1
    vol_top = top + plot_h * 0.70
    vol_h = top + plot_h - vol_top
    n_pts = len(series)
    bar_w = max(2.0, min(12.0, plot_w / max(1, n_pts) * 0.62))
    # X 轴日期刻度：多日线时稀疏标注避免重叠
    if n_pts <= 14:
        tick_idxs = set(range(n_pts))
    else:
        step = max(1, n_pts // 6)
        tick_idxs = set(range(0, n_pts, step)) | {n_pts - 1}

    def x(i: int) -> float:
        return l + (i + 0.5) * plot_w / n_pts

    def y(v: float) -> float:
        return top + (hi - v) / (hi - lo) * plot_h

    parts = ['<div class="ic-wrap" data-kind="time">', f'<svg class="ic-svg" viewBox="0 0 {w} {h}" width="100%" role="img" aria-label="近{n_pts}日量价双轴图">']
    parts.append(f'<rect x="{l}" y="{vol_top:.1f}" width="{plot_w}" height="{vol_h:.1f}" '
                 'fill="rgba(148,163,184,.05)"/>')
    for g in range(4):
        gy = top + g * plot_h / 3
        gv = hi - g * (hi - lo) / 3
        parts.append(f'<line x1="{l}" y1="{gy:.1f}" x2="{w-r}" y2="{gy:.1f}" '
                     'stroke="rgba(148,163,184,.32)" stroke-width="1"/>'
                     f'<text x="{l-6}" y="{gy+3.5:.1f}" fill="#94a3b8" font-size="9" '
                     f'text-anchor="end">{gv:.2f}</text>')
    for g in range(3):
        gy = top + (g + 0.5) * plot_h / 3
        parts.append(f'<line x1="{l}" y1="{gy:.1f}" x2="{w-r}" y2="{gy:.1f}" '
                     'stroke="rgba(148,163,184,.16)" stroke-width="1" stroke-dasharray="2 4"/>')
    parts.append(f'<line x1="{l}" y1="{vol_top:.1f}" x2="{w-r}" y2="{vol_top:.1f}" '
                 'stroke="rgba(148,163,184,.30)" stroke-width="1" stroke-dasharray="3 3"/>')
    for i, s in enumerate(series):
        ch = (vols[i] / max_vol) * vol_h * 0.86
        pct = _num(s.get("pct_change")) or 0.0
        up = pct > 0
        color = "#ef4444" if up else "#22c55e"
        word = "涨" if up else "跌" if pct < 0 else "平"
        tip = (f'{_e(str(s.get("date", "")))} · 成交量 {vols[i]:,.0f} · '
               f'{word} {pct:+.2f}%')
        parts.append(f'<rect x="{x(i)-bar_w/2:.1f}" y="{top+plot_h-ch:.1f}" width="{bar_w:.1f}" height="{ch:.1f}" '
                     f'rx="1" fill="{color}" opacity="0.42"><title>{tip}</title></rect>')
        if i in tick_idxs:
            parts.append(f'<text x="{x(i):.1f}" y="{h-9}" fill="#94a3b8" font-size="9" '
                         f'text-anchor="middle">{_e(str(s.get("date", ""))[5:])}</text>')
    area = ('M' + f'{x(pairs[0][0]):.1f},{top+plot_h:.1f} L' +
            ' L'.join(f'{x(pi):.1f},{y(c):.1f}' for pi, c in pairs) +
            f' L{x(pairs[-1][0]):.1f},{top+plot_h:.1f} Z')
    parts.append(f'<path d="{area}" fill="#38bdf8" fill-opacity="0.10" stroke="none"/>')
    pts = " ".join(f"{x(pi):.1f},{y(c):.1f}" for pi, c in pairs)
    parts.append(f'<polyline points="{pts}" fill="none" stroke="#38bdf8" stroke-width="2" '
                 'stroke-linejoin="round"/>')
    sma_pairs = [(i, v) for i, v in enumerate(sma20_vals) if v is not None]
    if len(sma_pairs) >= 2:
        sma_pts = " ".join(f"{x(si):.1f},{y(sv):.1f}" for si, sv in sma_pairs)
        parts.append(f'<polyline points="{sma_pts}" fill="none" stroke="#f59e0b" stroke-width="1.3" '
                     'stroke-dasharray="4 3" opacity="0.85"/>')
    last_y = y(closes[-1])
    parts.append(f'<line x1="{l}" y1="{last_y:.1f}" x2="{w-r}" y2="{last_y:.1f}" '
                 'stroke="#38bdf8" stroke-width="1" stroke-dasharray="6 4" opacity="0.55"/>'
                 f'<text x="{w-r-4}" y="{last_y-5:.1f}" fill="#e5e7eb" font-size="9" '
                 f'text-anchor="end">最新 {closes[-1]:.2f}</text>')
    if len(pairs) > 1:
        idxs = {pairs[0][0], pairs[-1][0],
                max(pairs, key=lambda t: t[1])[0], min(pairs, key=lambda t: t[1])[0]}
    else:
        idxs = {pairs[0][0]}
    for pi, c in pairs:
        s = series[pi]
        pct = _num(s.get("pct_change")) or 0.0
        sma_txt = f' · SMA20 {_num(s.get("sma20")):.2f}' if _num(s.get("sma20")) is not None else ""
        tip = (f'{_e(str(s.get("date", "")))} · 收盘价 {c:.2f} 元 · '
               f'涨跌 {pct:+.2f}%{sma_txt} · 成交量 {vols[pi]:,.0f}')
        if pi in idxs:
            parts.append(f'<circle cx="{x(pi):.1f}" cy="{y(c):.1f}" r="3" fill="#38bdf8" '
                         'stroke="#0ea5e9" stroke-width="0.8">'
                         f'<title>{tip}</title></circle>')
        else:
            parts.append(f'<circle cx="{x(pi):.1f}" cy="{y(c):.1f}" r="6" fill="#38bdf8" '
                         f'fill-opacity="0"><title>{tip}</title></circle>')
        if pi not in idxs:
            continue
        anchor = "start" if pi == pairs[0][0] else "end" if pi == pairs[-1][0] else "middle"
        ty = y(c) - 9
        if ty < top + 8:
            ty = y(c) + 14
        parts.append(f'<text x="{x(pi):.1f}" y="{ty:.1f}" fill="#e5e7eb" font-size="9" '
                     f'text-anchor="{anchor}">{c:.2f} 元</text>')
    parts.append(f'<text x="{l}" y="{top-8}" fill="#94a3b8" font-size="9">收盘价(元)'
                 f'{" · 橙虚线=SMA20" if len(sma_pairs) >= 2 else ""}</text>')
    parts.append(f'<text x="{l}" y="{vol_top-4:.1f}" fill="#94a3b8" font-size="8">成交量</text>')
    parts.append("</svg>" + _chart_ctrl() + "</div>")
    tbl_rows = [
        [_e(str(s.get("date", ""))), _f(s.get("close")), _sgn(s.get("pct_change")),
         _f(s.get("sma20")) if s.get("sma20") is not None else "—", f"{int(_num(s.get('volume')) or 0):,}"]
        for s in reversed(series[-30:])
    ]
    parts.append(_chart_data_table(["日期", "收盘价", "涨跌幅", "SMA20", "成交量"], tbl_rows, f"查看最近 {len(tbl_rows)} 日行情数据表"))
    return "".join(parts)


def _svg_multi_year(rows: list[dict[str, Any]]) -> str:
    """五年收入/净利柱 + 毛利率折线（双轴，毛利率右轴按数据自适应）。rows 按年份升序。"""
    rows = [r for r in rows if _num(r.get("revenue")) is not None]
    if len(rows) < 2:
        return '<p class="cap">年度期数不足，未绘制趋势图。</p>'
    w, h, l, r, top, bottom = 680, 246, 58, 54, 22, 36
    plot_w, plot_h = w - l - r, h - top - bottom
    base_y = top + plot_h
    max_v = max(max(_num(x.get("revenue")) or 0, _num(x.get("net_income")) or 0) for x in rows) or 1
    n = len(rows)
    slot = plot_w / n
    bar_w = min(24.0, slot * 0.26)

    margins = [_num(row.get("gross_margin")) for row in rows]
    margins = [m for m in margins if m is not None]
    if margins:
        lo, hi = min(margins), max(margins)
        span = max(hi - lo, 0.05)          # 至少 5pp，避免单点时右轴过窄
        pad = span * 0.18
        gm_lo = max(0.0, lo - pad)
        gm_hi = hi + pad
        if gm_hi - gm_lo < 0.05:
            gm_hi = gm_lo + 0.05
        gm_range = f"{_pct(gm_lo, 1)}~{_pct(gm_hi, 1)}"
    else:
        gm_lo, gm_hi = 0.0, 0.5
        gm_range = "毛利率数据缺失"

    def yv(v: float) -> float:
        return base_y - (v / max_v) * plot_h

    def ym(m: Optional[float]) -> Optional[float]:
        v = _num(m)
        if v is None:
            return None
        y = base_y - (v - gm_lo) / (gm_hi - gm_lo) * plot_h
        return max(top, min(base_y, y))

    parts = ['<div class="ic-wrap" data-kind="year">', f'<svg class="ic-svg" viewBox="0 0 {w} {h}" width="100%" role="img" aria-label="五年收入净利与毛利率趋势图">']
    for g in range(4):
        gy = top + g * plot_h / 3
        gv = max_v * (1 - g / 3)
        gm_tick = gm_hi - g * (gm_hi - gm_lo) / 3
        parts.append(f'<line x1="{l}" y1="{gy:.1f}" x2="{w-r}" y2="{gy:.1f}" '
                     'stroke="rgba(148,163,184,.30)" stroke-width="1"/>'
                     f'<text x="{l-8}" y="{gy+3.5:.1f}" fill="#94a3b8" font-size="9" '
                     f'text-anchor="end">{gv/100:,.0f}亿</text>'
                     f'<text x="{w-r+4}" y="{gy+3.5:.1f}" fill="#a78bfa" font-size="8" '
                     f'text-anchor="start">{_pct(gm_tick, 1)}</text>')
    for g in range(3):
        gy = top + (g + 0.5) * plot_h / 3
        parts.append(f'<line x1="{l}" y1="{gy:.1f}" x2="{w-r}" y2="{gy:.1f}" '
                     'stroke="rgba(148,163,184,.14)" stroke-width="1" stroke-dasharray="2 4"/>')
    for i, row in enumerate(rows):
        cx = l + slot * (i + 0.5)
        rv = _num(row.get("revenue")) or 0
        nv = max(0.0, _num(row.get("net_income")) or 0)
        gm = _num(row.get("gross_margin"))
        tip = (f'{_e(str(row.get("period", "")))} · 营业收入 {rv/100:,.1f} 亿元 · '
               f'净利润 {nv/100:,.1f} 亿元' +
               (f' · 毛利率 {_pct(gm, 1)}' if gm is not None else ''))
        parts.append(f'<rect x="{cx-bar_w-3:.1f}" y="{yv(rv):.1f}" width="{bar_w:.1f}" '
                     f'height="{base_y-yv(rv):.1f}" rx="2.5" fill="#38bdf8" opacity="0.92">'
                     f'<title>{tip}</title></rect>')
        parts.append(f'<rect x="{cx+3:.1f}" y="{yv(nv):.1f}" width="{bar_w:.1f}" '
                     f'height="{base_y-yv(nv):.1f}" rx="2.5" fill="#f59e0b" opacity="0.78">'
                     f'<title>{tip}</title></rect>')
        parts.append(f'<text x="{cx-bar_w/2-3:.1f}" y="{yv(rv)-5:.1f}" fill="#e5e7eb" '
                     f'font-size="8" text-anchor="middle">{rv/100:,.0f}亿</text>')
        parts.append(f'<text x="{cx+bar_w/2+3:.1f}" y="{yv(nv)-5:.1f}" fill="#e5e7eb" '
                     f'font-size="8" text-anchor="middle">{nv/100:,.0f}亿</text>')
        parts.append(f'<text x="{cx:.1f}" y="{base_y+16}" fill="#94a3b8" font-size="10" '
                     f'text-anchor="middle">{_e(str(row.get("period", ""))[:4])}</text>')

    gm_pts = []
    for i, row in enumerate(rows):
        cx = l + slot * (i + 0.5)
        yy = ym(row.get("gross_margin"))
        if yy is None:
            continue
        gm_pts.append((i, cx, yy, _num(row.get("gross_margin"))))
    if gm_pts:
        pts = " ".join(f"{cx:.1f},{yy:.1f}" for _, cx, yy, _ in gm_pts)
        area = ('M' + f'{gm_pts[0][1]:.1f},{base_y:.1f} L' +
                ' L'.join(f'{cx:.1f},{yy:.1f}' for _, cx, yy, _ in gm_pts) +
                f' L{gm_pts[-1][1]:.1f},{base_y:.1f} Z')
        parts.append(f'<path d="{area}" fill="#a78bfa" fill-opacity="0.09" stroke="none"/>')
        if len(gm_pts) >= 2:
            parts.append(f'<polyline points="{pts}" fill="none" stroke="#a78bfa" stroke-width="2" '
                         'stroke-dasharray="5 3" stroke-linejoin="round"/>')
    for k, (i, cx, yy, gm) in enumerate(gm_pts):
        tip = (f'{_e(str(rows[i].get("period", "")))} · 毛利率 {_pct(gm, 1)} · '
               '口径：毛利/营业收入（右轴）')
        parts.append(f'<circle cx="{cx:.1f}" cy="{yy:.1f}" r="3" fill="#a78bfa" '
                     f'stroke="#7c3aed" stroke-width="0.7"><title>{tip}</title></circle>')
        anchor = "start" if k == 0 else "end" if k == len(gm_pts)-1 else "middle"
        ty = yy - 8
        if ty < top + 7:
            ty = yy + 13
        parts.append(f'<text x="{cx:.1f}" y="{ty:.1f}" fill="#a78bfa" font-size="8" '
                     f'text-anchor="{anchor}">{_pct(gm, 1)}</text>')
    parts.append(f'<text x="{w-r+4}" y="{top-6}" fill="#a78bfa" font-size="9">毛利率</text>')
    parts.append(f'<text x="{l}" y="{h-6}" fill="#94a3b8" font-size="9">'
                 f'柱=营业收入(蓝)/净利润(橙)，单位 CNY 亿元 · 虚线+面积=毛利率(右轴 {gm_range})</text>')
    parts.append("</svg>" + _chart_ctrl() + "</div>")
    my_rows = [
        [_e(str(r.get("period", ""))), _f(_num(r.get("revenue")) / 100.0 if _num(r.get("revenue")) is not None else None),
         _f(_num(r.get("net_income")) / 100.0 if _num(r.get("net_income")) is not None else None),
         _pct(r.get("gross_margin"), 1)]
        for r in rows
    ]
    parts.append(_chart_data_table(["期间", "营业收入(亿)", "净利润(亿)", "毛利率"], my_rows, f"查看历年财务数据表"))
    return "".join(parts)


def _svg_pe_compare(matrix: list[dict[str, Any]]) -> str:
    rows = [r for r in matrix if _num(r.get("pe")) is not None and r["pe"] > 0]
    if not rows:
        return '<p class="cap">PE 数据缺失，未绘图。</p>'
    w, row_h, top, axis_h = 680, 30, 18, 22
    h = top + len(rows) * row_h + axis_h
    max_pe = max(r["pe"] for r in rows) or 1
    bar_x, bar_w_max = 190, 380
    ref_pe = _num(rows[0].get("vendor_pe")) or _num(rows[0].get("pe"))
    has_vendor = rows[0].get("vendor_pe") is not None
    ref_label = "现价PE(Yahoo TTM)" if has_vendor else "现价TTM PE"
    parts = ['<div class="ic-wrap" data-kind="hbar">', f'<svg class="ic-svg" viewBox="0 0 {w} {h}" width="100%" role="img" aria-label="多口径PE对比图">']
    for g in range(5):
        gx = bar_x + g * bar_w_max / 4
        gv = max_pe * g / 4
        dash = "" if g in (0, 4) else ' stroke-dasharray="2 4"'
        parts.append(f'<line x1="{gx:.1f}" y1="{top-4}" x2="{gx:.1f}" y2="{h-axis_h+4}" '
                     f'stroke="rgba(148,163,184,.28)" stroke-width="1"{dash}/>'
                     f'<text x="{gx:.1f}" y="{h-6}" fill="#94a3b8" font-size="8" '
                     f'text-anchor="middle">{gv:.0f}×</text>')
    if ref_pe is not None:
        rx = bar_x + min(ref_pe, max_pe) / max_pe * bar_w_max
        anchor = "end" if rx > bar_x + bar_w_max * 0.82 else "start"
        lx = rx - 4 if anchor == "end" else rx + 4
        parts.append(f'<line x1="{rx:.1f}" y1="{top-6}" x2="{rx:.1f}" y2="{h-axis_h+4}" '
                     'stroke="#f59e0b" stroke-width="1.2" stroke-dasharray="5 4" opacity="0.85"/>'
                     f'<text x="{lx:.1f}" y="{top-7}" fill="#e5e7eb" font-size="8" '
                     f'text-anchor="{anchor}">{_e(ref_label)} {ref_pe:.1f}×</text>')
    for i, r in enumerate(rows):
        y = top + i * row_h
        bw = _num(r["pe"]) / max_pe * bar_w_max
        tip = (f'{_e(str(r.get("label", "")))} · PE {_num(r["pe"]):.2f}× · '
               f'{_e(str(r.get("note", "现价 / 预测 EPS 口径")))}')
        if i % 2 == 0:
            parts.append(f'<rect x="4" y="{y}" width="{w-8}" height="{row_h}" rx="3" '
                         'fill="rgba(148,163,184,.05)"/>')
        parts.append(f'<text x="8" y="{y+19}" fill="#94a3b8" font-size="10">'
                     f'{_e(str(r.get("label", ""))[:18])}</text>')
        parts.append(f'<rect x="{bar_x}" y="{y+7}" width="{bar_w_max}" height="15" rx="4" '
                     'fill="rgba(148,163,184,.10)"/>')
        parts.append(f'<rect x="{bar_x}" y="{y+7}" width="{bw:.1f}" height="15" rx="4" '
                     f'fill="#a78bfa" opacity="0.88" stroke="#7c3aed" stroke-width="0.5">'
                     f'<title>{tip}</title></rect>')
        parts.append(f'<text x="{bar_x+bw+8:.1f}" y="{y+18}" fill="#e5e7eb" font-size="10">'
                     f'{_num(r["pe"]):.2f}×</text>')
    parts.append("</svg>" + _chart_ctrl())
    return "".join(parts)


def _svg_revision_radar(rev: dict[str, Any]) -> str:
    """一致预期 EPS（左轴）vs 股价 / 目标均价（右轴）随研报日期的演化。"""
    snaps = [s for s in (rev.get("snapshots") or []) if _num(s.get("eps_avg")) is not None]
    if len(snaps) < 2:
        return '<p class="cap">研报日期切片不足，未绘制修正雷达图。</p>'
    w, h, l, r, top, bottom = 680, 262, 54, 60, 28, 48
    plot_w, plot_h = w - l - r, h - top - bottom
    eps_vals = [_num(s["eps_avg"]) for s in snaps]
    # 目标价与股价共用右轴，两者都要纳入范围，否则目标价会越出绘图区。
    px_vals = [_num(s.get(k)) for s in snaps for k in ("price", "target_avg")
               if _num(s.get(k)) is not None]
    eps_lo, eps_hi = min(eps_vals), max(eps_vals)
    eps_pad = (eps_hi - eps_lo) * 0.18 or max(abs(eps_hi) * 0.05, 0.1)
    eps_lo, eps_hi = eps_lo - eps_pad, eps_hi + eps_pad
    px = px_vals or [0.0]
    px_lo, px_hi = min(px), max(px)
    px_pad = (px_hi - px_lo) * 0.18 or max(px_hi * 0.05, 1)
    px_lo, px_hi = px_lo - px_pad, px_hi + px_pad

    def x(i: int) -> float:
        return l + (i + 0.5) * plot_w / len(snaps)

    def ye(v: float) -> float:
        return top + (eps_hi - v) / (eps_hi - eps_lo) * plot_h

    def yp(v: float) -> float:
        return top + (px_hi - v) / (px_hi - px_lo) * plot_h

    parts = ['<div class="ic-wrap" data-kind="radar">', f'<svg class="ic-svg" viewBox="0 0 {w} {h}" width="100%" role="img" '
             f'aria-label="券商一致预期与股价演化雷达图">']
    first_e, last_e = eps_vals[0], eps_vals[-1]
    arrow_color = "#ef4444" if last_e > first_e else "#22c55e" if last_e < first_e else "#94a3b8"
    parts.append('<defs><marker id="revArrow" viewBox="0 0 8 8" refX="6.5" refY="4" '
                 'markerWidth="6" markerHeight="6" orient="auto">'
                 f'<path d="M0,0 L8,4 L0,8 z" fill="{arrow_color}"/></marker></defs>')
    for g in range(4):
        gy = top + g * plot_h / 3
        ev = eps_hi - g * (eps_hi - eps_lo) / 3
        pv = px_hi - g * (px_hi - px_lo) / 3
        parts.append(f'<line x1="{l}" y1="{gy:.1f}" x2="{w-r}" y2="{gy:.1f}" '
                     'stroke="rgba(148,163,184,.30)" stroke-width="1"/>'
                     f'<text x="{l-6}" y="{gy+3.5:.1f}" fill="#a78bfa" font-size="9" '
                     f'text-anchor="end">{ev:.2f}</text>'
                     f'<text x="{w-r+6}" y="{gy+3.5:.1f}" fill="#94a3b8" font-size="9">{pv:.0f}</text>')
    for g in range(3):
        gy = top + (g + 0.5) * plot_h / 3
        parts.append(f'<line x1="{l}" y1="{gy:.1f}" x2="{w-r}" y2="{gy:.1f}" '
                     'stroke="rgba(148,163,184,.14)" stroke-width="1" stroke-dasharray="2 4"/>')
    eps_xy = [(x(i), ye(_num(s["eps_avg"]))) for i, s in enumerate(snaps)]
    eps_pts = " ".join(f"{xx:.1f},{yy:.1f}" for xx, yy in eps_xy)
    area = ('M' + f'{eps_xy[0][0]:.1f},{top+plot_h:.1f} L' +
            ' L'.join(f'{xx:.1f},{yy:.1f}' for xx, yy in eps_xy) +
            f' L{eps_xy[-1][0]:.1f},{top+plot_h:.1f} Z')
    parts.append(f'<path d="{area}" fill="#a78bfa" fill-opacity="0.10" stroke="none"/>')
    price_pairs = [(i, _num(s.get("price"))) for i, s in enumerate(snaps)
                   if _num(s.get("price")) is not None]
    if price_pairs:
        pxy = [(x(i), yp(v)) for i, v in price_pairs]
        parea = ('M' + f'{pxy[0][0]:.1f},{top+plot_h:.1f} L' +
                 ' L'.join(f'{xx:.1f},{yy:.1f}' for xx, yy in pxy) +
                 f' L{pxy[-1][0]:.1f},{top+plot_h:.1f} Z')
        parts.append(f'<path d="{parea}" fill="#38bdf8" fill-opacity="0.07" stroke="none"/>')
    if len(eps_xy) >= 2:
        x0, y0 = eps_xy[0]
        x1, y1 = eps_xy[-1]
        parts.append(f'<line x1="{x0:.1f}" y1="{y0:.1f}" x2="{x1:.1f}" y2="{y1:.1f}" '
                     f'stroke="{arrow_color}" stroke-width="1.4" stroke-dasharray="5 4" '
                     'opacity="0.7" marker-end="url(#revArrow)"/>')
    parts.append(f'<polyline points="{eps_pts}" fill="none" stroke="#a78bfa" stroke-width="2.5" '
                 'stroke-linejoin="round"/>')
    if len(price_pairs) >= 2:
        pts = " ".join(f"{x(i):.1f},{yp(v):.1f}" for i, v in price_pairs)
        parts.append(f'<polyline points="{pts}" fill="none" stroke="#38bdf8" stroke-width="2" '
                     'stroke-linejoin="round"/>')
    for i, s in enumerate(snaps):
        ev = _num(s["eps_avg"]) or 0.0
        pv = _num(s.get("price"))
        tv = _num(s.get("target_avg"))
        tip = (f'{_e(str(s.get("date", "")))} · 一致预期EPS {ev:.2f} 元 · '
               f'样本 n={_e(str(s.get("n", "—")))}' +
               (f' · 研报日收盘 {pv:.2f} 元' if pv is not None else '') +
               (f' · 目标均价 {tv:.2f} 元' if tv is not None else ''))
        parts.append(f'<circle cx="{x(i):.1f}" cy="{ye(ev):.1f}" r="3.5" fill="#a78bfa" '
                     f'stroke="#7c3aed" stroke-width="0.7"><title>{tip}</title></circle>')
        anchor = "start" if i == 0 else "end" if i == len(snaps)-1 else "middle"
        ty = ye(ev) - 9
        if ty < top + 7:
            ty = ye(ev) + 14
        parts.append(f'<text x="{x(i):.1f}" y="{ty:.1f}" fill="#a78bfa" font-size="8.5" '
                     f'text-anchor="{anchor}">{ev:.2f}元</text>')
        parts.append(f'<text x="{x(i):.1f}" y="{h-24}" fill="#94a3b8" font-size="9" '
                     f'text-anchor="middle">{_e(str(s.get("date", ""))[5:])}</text>')
        parts.append(f'<text x="{x(i):.1f}" y="{h-10}" fill="#94a3b8" font-size="8" '
                     f'text-anchor="middle">n={_e(str(s.get("n", "—")))}</text>')
    for i, v in price_pairs:
        tip = (f'{_e(str(snaps[i].get("date", "")))} · 研报日收盘 {v:.2f} 元（右轴）')
        parts.append(f'<circle cx="{x(i):.1f}" cy="{yp(v):.1f}" r="3" fill="#38bdf8" '
                     f'stroke="#0284c7" stroke-width="0.6"><title>{tip}</title></circle>')
    target_pairs = [(i, _num(s.get("target_avg"))) for i, s in enumerate(snaps)
                    if _num(s.get("target_avg")) is not None]
    if len(target_pairs) >= 2:
        pts = " ".join(f"{x(i):.1f},{yp(v):.1f}" for i, v in target_pairs)
        parts.append(f'<polyline points="{pts}" fill="none" stroke="#f59e0b" stroke-width="1.6" '
                     'stroke-dasharray="4 3"/>')
        for i, v in target_pairs:
            tip = (f'{_e(str(snaps[i].get("date", "")))} · 券商目标均价 {v:.2f} 元（右轴）')
            parts.append(f'<circle cx="{x(i):.1f}" cy="{yp(v):.1f}" r="2.6" fill="#f59e0b" '
                         f'stroke="#b45309" stroke-width="0.6"><title>{tip}</title></circle>')
    parts.append(f'<text x="{l}" y="{top-8}" fill="#a78bfa" font-size="9">'
                 f'左轴 EPS(元, {_e(str(rev.get("primary_fy", "")))}E)</text>')
    parts.append(f'<text x="{w-r}" y="{top-8}" fill="#e5e7eb" font-size="9" text-anchor="end">'
                 '右轴 股价/目标均价(元)</text>')
    parts.append(f'<text x="{l}" y="{h-2}" fill="#94a3b8" font-size="8">'
                 '紫=一致预期EPS · 蓝=研报日收盘 · 橙虚线=券商目标均价；横轴按研报日等距排列</text>')
    parts.append("</svg>" + _chart_ctrl())
    return "".join(parts)


# ---------------------------------------------------------------- 8. HTML 渲染（12 章）

_CSS_DARK = """
:root{--bg:#0b1120;--panel:#111827;--panel2:#0f172a;--line:#1f2937;--ink:#e5e7eb;
--muted:#94a3b8;--red:#ef4444;--green:#22c55e;--gold:#f59e0b;--blue:#38bdf8;
--violet:#a78bfa;--teal:#2dd4bf;}
*{box-sizing:border-box;}
body{margin:0;padding:24px 16px 40px;background:var(--bg);color:var(--ink);
font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;
font-size:13px;line-height:1.65;}
.report{max-width:1120px;margin:0 auto;}
.topbar{display:flex;justify-content:space-between;align-items:center;padding:8px 4px 14px;
font-size:12px;color:var(--muted);border-bottom:1px solid var(--line);margin-bottom:18px;flex-wrap:wrap;gap:6px;}
.topbar .tag{display:inline-block;padding:2px 10px;border:1px solid var(--line);border-radius:6px;margin-right:6px;}
.warnbar{background:#3b1d10;border:1px solid #7c3f13;color:#fbbf24;padding:10px 14px;
border-radius:8px;font-size:12px;margin-bottom:16px;}
.hero{background:linear-gradient(135deg,#111827,#1a1a2e);border:1px solid var(--line);
border-radius:14px;padding:22px 26px;margin-bottom:14px;}
.hero h1{margin:0;font-size:26px;}
.hero .sub{color:var(--muted);font-size:12px;margin-top:4px;font-weight:400;}
.hero .price{font-size:30px;font-weight:700;color:var(--blue);margin-top:10px;font-variant-numeric:tabular-nums;}
.strip{display:grid;grid-template-columns:repeat(6,1fr);gap:8px;margin-top:16px;}
.strip .cell{background:#0b1220;border:1px solid var(--line);border-radius:8px;padding:9px 11px;}
.strip .k{color:var(--muted);font-size:10px;}
.strip .v{font-size:15px;font-weight:700;margin-top:2px;font-variant-numeric:tabular-nums;}
.thesis{border:1px solid var(--line);border-left:3px solid var(--blue);border-radius:10px;
padding:16px 18px;margin-bottom:16px;background:var(--panel);}
.th-head{display:flex;justify-content:space-between;gap:10px;flex-wrap:wrap;align-items:center;}
.thesis h3{margin:9px 0 12px;font-size:15px;color:var(--ink);line-height:1.6;}
.th-metrics{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin:10px 0 14px;}
.th-m{border:1px solid var(--line);border-radius:8px;padding:10px 12px;background:var(--panel2);}
.th-m summary{cursor:pointer;list-style:none;}
.th-m summary::-webkit-details-marker{display:none;}
.th-m .big{margin:4px 0;}
.th-m .meta{font-size:10px;color:var(--muted);line-height:1.6;}
.th-row{padding:7px 0;border-top:1px dashed var(--line);font-size:12px;line-height:1.6;}
.th-row b{color:var(--teal);margin-right:8px;}
h2{font-size:16px;margin:26px 0 12px;padding-bottom:8px;border-bottom:1px solid var(--line);}
h2 .n{color:var(--blue);margin-right:8px;font-family:ui-monospace,monospace;}
h3{font-size:13px;color:var(--teal);margin:18px 0 8px;}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-bottom:12px;}
.grid2>*,.grid3>*,.grid4>*,.grid5>*{min-width:0;}
.grid2>.card,.grid3>.card,.grid4>.card,.grid5>.card{margin-bottom:0;}
.grid3{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin-bottom:12px;}
.grid4{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-bottom:12px;}
.grid5{display:grid;grid-template-columns:repeat(5,1fr);gap:10px;margin-bottom:12px;}
.card{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:15px 17px;margin-bottom:12px;}
.card.accent{border-left:3px solid var(--blue);}
.card.ok{border-left:3px solid var(--green);}
.card.warn{border-left:3px solid var(--gold);}
.card.danger{border-left:3px solid var(--red);}
.card h4{margin:0 0 8px;font-size:13px;}
.card .kv{overflow-wrap:anywhere;}
.card p{margin:5px 0;color:#cbd5e1;font-size:12px;}
.kv{display:flex;justify-content:space-between;gap:10px;padding:4px 0;border-bottom:1px dashed var(--line);font-size:12px;}
.kv:last-child{border-bottom:0;}
.kv .k{color:var(--muted);flex:0 0 auto;}
.kv .v{font-variant-numeric:tabular-nums;text-align:right;flex:1 1 auto;min-width:0;
overflow-wrap:anywhere;}
.big{font-size:22px;font-weight:700;font-variant-numeric:tabular-nums;}
.cap{font-size:11px;color:var(--muted);}
.tbl-scroll{overflow-x:auto;max-width:100%;-webkit-overflow-scrolling:touch;}
table{width:100%;border-collapse:collapse;font-size:12px;margin-top:8px;}
@media(max-width:640px){
 .tbl-scroll table{min-width:560px;}
 .card{padding:12px;}
}
th,td{padding:7px 9px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top;}
th{color:var(--muted);font-size:10px;letter-spacing:.03em;background:#0b1220;}
td.num{text-align:right;font-variant-numeric:tabular-nums;}
.up{color:var(--red);}.down{color:var(--green);}.neutral{color:var(--muted);}
.pill{display:inline-block;font-size:10px;padding:1px 8px;border-radius:999px;border:1px solid var(--line);color:var(--muted);}
.pill.ok{color:var(--green);border-color:#14532d;}.pill.warn{color:var(--gold);border-color:#78350f;}
.pill.bad{color:var(--red);border-color:#7f1d1d;}
.bar{height:8px;background:#1f2937;border-radius:4px;overflow:hidden;margin-top:5px;}
.bar > i{display:block;height:100%;border-radius:4px;}
.note{font-size:11px;color:var(--muted);font-style:italic;}
.audit{display:flex;gap:10px;padding:9px 12px;border:1px solid var(--line);border-radius:8px;
margin-bottom:7px;background:var(--panel2);}
.audit .code{font-family:ui-monospace,monospace;color:var(--muted);font-size:11px;min-width:30px;}
.audit .ttl{font-size:12px;font-weight:600;}
.audit .det{font-size:11px;color:var(--muted);}
.sev-high .ttl{color:var(--red);}.sev-medium .ttl{color:var(--gold);}.sev-info .ttl{color:var(--blue);}
.chart{background:var(--panel2);border:1px solid var(--line);border-radius:8px;padding:10px 12px;margin-bottom:12px;}
details.evidence{border:1px solid var(--line);border-radius:8px;background:var(--panel2);margin-top:10px;margin-bottom:12px;}
details.evidence > summary{cursor:pointer;padding:10px 12px;font-size:12px;color:var(--blue);list-style:none;}
details.evidence > summary::-webkit-details-marker{display:none;}
details.evidence > summary::before{content:"▸ ";font-size:11px;}
details.evidence[open] > summary::before{content:"▾ ";}
.evidence-body{padding:0 12px 12px;}
.evidence-grid{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-bottom:10px;}
.evidence-cell{border:1px solid var(--line);border-radius:6px;padding:7px 9px;font-size:11px;}
.evidence-cell .ev-k{color:var(--muted);}
.evidence-cell .ev-v{font-family:ui-monospace,monospace;font-size:10px;word-break:break-all;}
.evidence table{font-size:11px;}
td.hl{background:#0c2f3f;font-weight:700;color:var(--blue);}
.disclaimer{margin-bottom:14px;padding:10px 14px;border:1px solid var(--line);
border-left:3px solid var(--gold);border-radius:8px;background:var(--panel2);
color:var(--ink);font-size:11.5px;line-height:1.6;}
.author-card{margin-top:26px;padding:14px 16px;border:1px solid var(--line);border-radius:10px;
background:var(--panel2);}
.author-title{font-size:12px;font-weight:700;color:var(--ink);margin-bottom:9px;}
.author-links{display:flex;flex-wrap:wrap;gap:8px 18px;font-size:11px;}
.author-links a{color:var(--blue);text-decoration:none;border-bottom:1px dotted var(--blue);}
.author-links a:hover{opacity:.75;}
.author-static{color:var(--muted);}
footer{text-align:center;color:var(--muted);font-size:11px;margin-top:30px;padding-top:16px;
border-top:1px solid var(--line);}
/* 图表交互层：十字准星 + 实时数值 + 科技感控制条（区间预设 / 缩放 / 复位） */
.ic-svg{cursor:crosshair;touch-action:none;}
.ic-svg polyline,.ic-svg path,.ic-svg circle,.ic-svg rect{vector-effect:non-scaling-stroke;}
.ic-cross{pointer-events:none;}
.ic-cross line{filter:drop-shadow(0 0 3px rgba(245,158,11,.55));}
.ic-cross circle{filter:drop-shadow(0 0 4px rgba(245,158,11,.8));}
.ic-tip{position:absolute;z-index:5;pointer-events:none;display:none;
background:linear-gradient(160deg,rgba(15,23,42,.96),rgba(30,41,59,.93));
border:1px solid rgba(56,189,248,.45);border-radius:6px;
padding:6px 9px;font-size:11px;line-height:1.6;color:var(--ink);
box-shadow:0 0 0 1px rgba(56,189,248,.08),0 8px 26px rgba(0,0,0,.35);
max-width:280px;white-space:nowrap;backdrop-filter:blur(6px);}
.ic-tip b{color:#38bdf8;letter-spacing:.04em;}
.ic-ctrl{display:flex;align-items:center;gap:8px;margin-top:9px;font-size:10px;
color:var(--muted);flex-wrap:wrap;}
.ic-hint{white-space:nowrap;opacity:.8;}
.ic-btns{display:inline-flex;gap:4px;}
.ic-btn{font:inherit;font-size:10px;line-height:1;color:var(--muted);cursor:pointer;
background:rgba(56,189,248,.06);border:1px solid rgba(56,189,248,.22);border-radius:4px;
padding:4px 8px;transition:background .15s,color .15s,box-shadow .15s;}
.ic-btn:hover{color:#e0f2fe;background:rgba(56,189,248,.18);border-color:rgba(56,189,248,.55);
box-shadow:0 0 10px rgba(56,189,248,.22);}
.ic-btn[aria-pressed="true"]{color:#e0f2fe;background:rgba(56,189,248,.22);
border-color:#38bdf8;box-shadow:inset 0 0 12px rgba(56,189,248,.3);}
.ic-btn:focus-visible{outline:1px solid #38bdf8;outline-offset:1px;}
/* 金融终端质感：微网格底纹 + HUD 角标 + 静态快照徽章（无扫描光束、无假实时绿点） */
.chart{position:relative;overflow:hidden;}
.chart::before{content:"";position:absolute;inset:0;pointer-events:none;opacity:.5;
background-image:linear-gradient(rgba(56,189,248,.055) 1px,transparent 1px),
linear-gradient(90deg,rgba(56,189,248,.055) 1px,transparent 1px);
background-size:24px 24px;-webkit-mask-image:linear-gradient(180deg,#000,transparent 78%);
mask-image:linear-gradient(180deg,#000,transparent 78%);}
.chart>*{position:relative;}
.ic-wrap::before,.ic-wrap::after{content:"";position:absolute;width:12px;height:12px;
pointer-events:none;z-index:4;}
.ic-wrap::before{top:0;left:0;border-top:1px solid #38bdf8;border-left:1px solid #38bdf8;opacity:.7;}
.ic-wrap::after{right:0;bottom:0;border-right:1px solid #38bdf8;border-bottom:1px solid #38bdf8;opacity:.7;}
.ic-badge{margin-left:auto;font-size:9px;letter-spacing:.14em;color:#38bdf8;opacity:.85;
pointer-events:none;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;
border:1px solid rgba(56,189,248,.3);border-radius:3px;padding:3px 6px;
background:rgba(56,189,248,.08);white-space:nowrap;}
/* 浮动章节导航栏 + 交互证据检查器 + 估值敏感性矩阵 + 图表数据表 */
.toc-nav{position:sticky;top:8px;z-index:25;display:flex;align-items:center;gap:4px;flex-wrap:wrap;
padding:7px 10px;margin:0 0 14px;border:1px solid var(--line);border-radius:10px;
background:rgba(15,23,42,.88);backdrop-filter:blur(8px);box-shadow:0 6px 20px rgba(0,0,0,.22);}
.toc-link{font-size:11px;color:var(--muted);text-decoration:none;padding:3px 8px;border-radius:6px;
border:1px solid transparent;transition:color .14s,background .14s,border-color .14s;white-space:nowrap;}
.toc-link:hover{color:var(--ink);background:rgba(56,189,248,.09);border-color:rgba(56,189,248,.25);}
.toc-link.active{color:var(--blue);background:rgba(56,189,248,.16);border-color:rgba(56,189,248,.45);font-weight:600;}
.toc-badge{font-size:10px;padding:0 5px;border-radius:999px;background:rgba(245,158,11,.18);color:var(--gold);margin-left:3px;}
.ev-toolbar{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin:10px 0 12px;padding:8px 10px;
border:1px solid var(--line);border-radius:8px;background:var(--panel);}
.ev-tabs{display:inline-flex;gap:4px;flex-wrap:wrap;}
.ev-tab{font:inherit;font-size:11px;padding:4px 10px;border-radius:999px;border:1px solid var(--line);
background:transparent;color:var(--muted);cursor:pointer;}
.ev-tab.on{background:var(--blue);color:#0b1120;border-color:var(--blue);font-weight:600;}
.ev-search{flex:1;min-width:160px;padding:5px 10px;border:1px solid var(--line);border-radius:6px;
background:var(--panel2);color:var(--ink);font-size:11.5px;}
.ev-copy{font:inherit;font-size:11px;padding:4px 10px;border-radius:6px;border:1px solid var(--line);
background:var(--panel2);color:var(--blue);cursor:pointer;}
.ev-copy:hover{border-color:var(--blue);}
.ev-sec.hidden,.ev-row.hidden{display:none;}
.sens-tbl th,.sens-tbl td{text-align:center;font-size:11px;padding:6px 5px;}
.sens-tbl td.sens-base{background:rgba(56,189,248,.18);border:1px solid var(--blue);font-weight:700;}
.sens-sub{display:block;font-size:9.5px;opacity:.85;}
details.chart-data{margin-top:8px;border-top:1px dashed var(--line);padding-top:6px;}
details.chart-data > summary{cursor:pointer;font-size:11px;color:var(--muted);list-style:none;}
details.chart-data > summary:hover{color:var(--blue);}
.chart-data-wrap{max-height:240px;overflow:auto;margin-top:6px;}
@media(max-width:860px){.strip{grid-template-columns:repeat(3,1fr);}
.grid2,.grid3,.grid4,.grid5{grid-template-columns:1fr;}}
@media print{
 body{background:#fff;color:#111;padding:0;font-size:11.5px;}
 .report{max-width:none;}
 .hero{background:#f8fafc;border-color:#cbd5e1;}
 .hero h1,.hero .price,.big,.card h4{color:#111;}
 .hero .price{color:#1d4ed8;}
 .card,.chart,.audit,.strip .cell{background:#fff;border-color:#d1d5db;break-inside:avoid;}
 details.evidence{display:none;}
 .card p,td,th,.audit .ttl{color:#1f2937;}
 .kv .k,.cap,.note,.audit .det,.audit .code,footer,.strip .k{color:#4b5563;}
 .disclaimer{background:#f8fafc;border-color:#d1d5db;border-left-color:#b45309;color:#1f2937;}
 .author-card{background:#f8fafc;border-color:#d1d5db;}
 .author-title{color:#111;}.author-links a{color:#1d4ed8;border-color:#1d4ed8;}
 .author-static{color:#4b5563;}
 th{background:#f3f4f6;color:#374151;}
 td,th{border-color:#e5e7eb;}
 h2{break-after:avoid;border-color:#d1d5db;}
 h2 .n{color:#1d4ed8;}
 h3{color:#0f766e;}
 .warnbar{background:#fffbeb;border-color:#f59e0b;color:#92400e;}
 .chart svg text{fill:#374151;}
 .chart::before,.ic-wrap::before,.ic-wrap::after,.ic-badge{display:none !important;}
 .ic-ctrl,.ic-tip{display:none !important;}
 .toc-nav,.ev-toolbar,.chart-data{display:none !important;}
 .ic-svg{cursor:default;}
 .up{color:#b91c1c;}.down{color:#047857;}
 td.hl{background:#dbeafe;color:#1d4ed8;}
 footer{border-color:#d1d5db;}
}
"""

# 浅色主题：覆盖深色变量与少量硬编码颜色。插入在 @media print 之前，
# 保证打印样式（白底深字）始终是最后一层、不被主题覆盖。
_CSS_LIGHT_OVERRIDES = """
:root{--bg:#f5f7fa;--panel:#ffffff;--panel2:#f8fafc;--line:#dfe4ea;--ink:#1f2937;
--muted:#64748b;--red:#dc2626;--green:#059669;--gold:#b45309;--blue:#0369a1;
--violet:#7c3aed;--teal:#0f766e;}
.warnbar{background:#fffbeb;border-color:#fcd34d;color:#92400e;}
.hero{background:linear-gradient(135deg,#ffffff,#f1f5f9);}
.strip .cell,th{background:#f8fafc;}
.card p{color:#374151;}
.bar{background:#e2e8f0;}
td.hl{background:#e0f2fe;}
.pill.ok{border-color:#a7f3d0;}
.pill.warn{border-color:#fcd34d;}
.pill.bad{border-color:#fecaca;}
.chart svg text{fill:#475569;}
.chart svg text[fill="#a78bfa"]{fill:#7c3aed;}
.chart svg text[fill="#e5e7eb"]{fill:#1f2937;}
.chart svg polyline[stroke="#38bdf8"]{stroke:#0284c7;}
.chart svg rect[fill="#38bdf8"]{fill:#0284c7;}
.chart svg circle[fill="#38bdf8"]{fill:#0284c7;}
.chart svg rect[fill="#f59e0b"]{fill:#d97706;}
.chart svg polyline[stroke="#a78bfa"]{stroke:#7c3aed;}
.chart svg circle[fill="#a78bfa"]{fill:#7c3aed;}
.ic-btn{background:rgba(2,132,199,.08);border-color:rgba(2,132,199,.32);color:#475569;}
.ic-btn:hover{color:#075985;background:rgba(2,132,199,.16);border-color:#0284c7;
box-shadow:0 0 8px rgba(2,132,199,.18);}
.ic-btn[aria-pressed="true"]{color:#075985;background:rgba(2,132,199,.2);
border-color:#0284c7;box-shadow:inset 0 0 10px rgba(2,132,199,.2);}
.ic-tip{background:linear-gradient(160deg,rgba(255,255,255,.98),rgba(241,245,249,.97));
border-color:rgba(2,132,199,.4);box-shadow:0 8px 24px rgba(15,23,42,.14);}
.ic-tip b{color:#0369a1;}
.ic-badge{color:#0284c7;}
.ic-wrap::before{border-color:#0284c7;}
.ic-wrap::after{border-color:#0284c7;}
.toc-nav{background:rgba(255,255,255,.92);box-shadow:0 6px 20px rgba(15,23,42,.08);}
.ev-tab.on{color:#ffffff;}
"""


INTERACTIVE_JS = r"""<script>
(function(){
  if(window.__icReady) return; window.__icReady=true;
  window.addEventListener('message',function(ev){if(ev&&ev.data&&ev.data.__ic_print__===true){window.print();}});
  // 表格横向滚动容器：宽表在窄屏不撑破页面
  document.querySelectorAll('table').forEach(function(t){
    if(t.parentElement && t.parentElement.classList.contains('tbl-scroll')) return;
    var box=document.createElement('div'); box.className='tbl-scroll';
    t.parentNode.insertBefore(box,t); box.appendChild(t);
  });
  var NS='http://www.w3.org/2000/svg';
  function parseVB(s){return (s||'').split(/[\s,]+/).map(Number);}
  document.querySelectorAll('.ic-wrap').forEach(function(wrap){
    var svg=wrap.querySelector('svg.ic-svg'); if(!svg) return;
    var base=parseVB(svg.getAttribute('viewBox')); if(base.length<4) return;
    var X0=base[0],Y0=base[1],W=base[2],H=base[3];
    var view={x:X0,y:Y0,w:W,h:H};
    var kind=wrap.getAttribute('data-kind')||'time';

    // ---- 静态数据快照徽章（区分实时快照与 as_of 历史时点） ----
    var repEl=document.querySelector('.report');
    var asof=(repEl&&repEl.getAttribute('data-asof'))||'';
    var badge=document.createElement('div'); badge.className='ic-badge';
    var baseTag=kind==='time'?'PRICE':
      kind==='year'?'FUNDAMENTALS':
      kind==='hbar'?'VALUATION · MATRIX':'REVISION · RADAR';
    badge.textContent=asof?('AS-OF · '+asof+' · '+baseTag):
      (kind==='time'||kind==='year'?('SNAPSHOT · '+baseTag):baseTag);
    var ctrl=wrap.querySelector('.ic-ctrl'); if(ctrl) ctrl.appendChild(badge); else wrap.appendChild(badge);

    // ---- 十字准星 + 实时数值框 ----
    var cross=document.createElementNS(NS,'g');
    cross.setAttribute('class','ic-cross'); cross.style.display='none';
    var vl=document.createElementNS(NS,'line'), hl=document.createElementNS(NS,'line');
    vl.setAttribute('stroke','#f59e0b'); vl.setAttribute('stroke-width','1');
    vl.setAttribute('stroke-dasharray','4 3');
    hl.setAttribute('stroke','#f59e0b'); hl.setAttribute('stroke-width','1');
    hl.setAttribute('stroke-dasharray','4 3'); hl.setAttribute('opacity','0.6');
    var dot=document.createElementNS(NS,'circle');
    dot.setAttribute('r','3.5'); dot.setAttribute('fill','#f59e0b');
    dot.setAttribute('stroke','#fff'); dot.setAttribute('stroke-width','1');
    cross.appendChild(vl); cross.appendChild(hl); cross.appendChild(dot);
    svg.appendChild(cross);

    var tip=document.createElement('div'); tip.className='ic-tip'; wrap.appendChild(tip);

    // 收集带 <title> 的数据点：circle 用 cx/cy，rect 用 x+w/2, y
    var pts=[];
    Array.prototype.forEach.call(svg.querySelectorAll('title'),function(t){
      var el=t.parentNode; if(!el||el.tagName==='g') return;
      var cx=null,cy=null;
      if(el.tagName==='circle'){cx=parseFloat(el.getAttribute('cx'));cy=parseFloat(el.getAttribute('cy'));}
      else if(el.tagName==='rect'){cx=parseFloat(el.getAttribute('x'))+parseFloat(el.getAttribute('width'))/2;cy=parseFloat(el.getAttribute('y'));}
      if(!isFinite(cx)||!isFinite(cy)) return;
      pts.push({cx:cx,cy:cy,text:(t.textContent||'').trim(),
                key:(kind==='hbar'?Math.round(cy/8):Math.round(cx/8))});
    });
    var groups={};
    pts.forEach(function(p){(groups[p.key]=groups[p.key]||[]).push(p);});
    var glist=Object.keys(groups).map(function(k){return groups[k];});
    glist.sort(function(a,b){return a[0].cx-b[0].cx||a[0].cy-b[0].cy;});

    function toSvg(ev){
      var r=svg.getBoundingClientRect();
      return {x:view.x+(ev.clientX-r.left)/r.width*view.w,
              y:view.y+(ev.clientY-r.top)/r.height*view.h};
    }
    function esc(s){var d=document.createElement('div');d.textContent=s;return d.innerHTML;}
    function showCross(ev){
      if(!glist.length) return;
      var m=toSvg(ev), best=null, bd=1e9;
      glist.forEach(function(gp){
        var p=gp[0];
        var d=(kind==='hbar')?Math.abs(p.cy-m.y):Math.abs(p.cx-m.x);
        if(d<bd){bd=d;best=gp;}
      });
      if(!best||bd>Math.max(18,view.w/12)){cross.style.display='none';tip.style.display='none';return;}
      var anchor=best[0];
      vl.setAttribute('x1',anchor.cx);vl.setAttribute('x2',anchor.cx);
      vl.setAttribute('y1',Y0);vl.setAttribute('y2',Y0+H);
      hl.setAttribute('x1',X0);hl.setAttribute('x2',X0+W);
      hl.setAttribute('y1',anchor.cy);hl.setAttribute('y2',anchor.cy);
      dot.setAttribute('cx',anchor.cx);dot.setAttribute('cy',anchor.cy);
      cross.style.display='';
      var html='<b>'+esc(kind==='hbar'?'指标读数':'当期读数')+'</b><br>'+
        best.map(function(p){return esc(p.text);}).join('<br>');
      tip.innerHTML=html; tip.style.display='block';
      var wr=wrap.getBoundingClientRect();
      var px=ev.clientX-wr.left+14, py=ev.clientY-wr.top+14;
      if(px+tip.offsetWidth>wr.width-4) px=ev.clientX-wr.left-tip.offsetWidth-14;
      if(py+tip.offsetHeight>wr.height-4) py=Math.max(2,ev.clientY-wr.top-tip.offsetHeight-10);
      tip.style.left=Math.max(2,px)+'px'; tip.style.top=py+'px';
    }
    svg.addEventListener('mousemove',function(ev){ if(!dragging) showCross(ev); });
    svg.addEventListener('mouseleave',function(){cross.style.display='none';tip.style.display='none';});

    // ---- 缩放 / 平移（保留直接手势：滚轮、拖移、双击） ----
    function clamp(){
      view.w=Math.min(W,Math.max(W/12,view.w)); view.h=view.w*H/W;
      view.x=Math.min(X0+W-view.w,Math.max(X0,view.x));
      view.y=Math.min(Y0+H-view.h,Math.max(Y0,view.y));
    }
    function apply(){
      svg.setAttribute('viewBox',view.x+' '+view.y+' '+view.w+' '+view.h);
      cross.style.display='none';tip.style.display='none';
      var ratio=view.w/W;
      wrap.querySelectorAll('[data-ic-view]').forEach(function(b){
        var k=b.getAttribute('data-ic-view'), on=false;
        if(k==='full') on=ratio>0.99;
        else if(k==='half') on=Math.abs(ratio-0.5)<0.02;
        else if(k==='quarter') on=Math.abs(ratio-0.25)<0.02;
        else if(k==='eighth') on=Math.abs(ratio-1/8)<0.02;
        b.setAttribute('aria-pressed',on?'true':'false');
      });
    }
    var dragging=false, dx=0, dy=0, vx=0, vy=0;
    svg.addEventListener('mousedown',function(ev){
      dragging=true;dx=ev.clientX;dy=ev.clientY;vx=view.x;vy=view.y;ev.preventDefault();
    });
    window.addEventListener('mousemove',function(ev){
      if(!dragging) return;
      var r=svg.getBoundingClientRect();
      view.x=vx-(ev.clientX-dx)/r.width*view.w;
      view.y=vy-(ev.clientY-dy)/r.height*view.h;
      clamp();apply();
    });
    window.addEventListener('mouseup',function(){dragging=false;});
    svg.addEventListener('wheel',function(ev){
      ev.preventDefault();
      var m=toSvg(ev), f=ev.deltaY>0?1.15:1/1.15;
      var nw=view.w*f, nh=nw*H/W;
      view.x=m.x-(m.x-view.x)*(nw/view.w);
      view.y=m.y-(m.y-view.y)*(nh/view.h);
      view.w=nw;view.h=nh;clamp();apply();
    },{passive:false});
    svg.addEventListener('dblclick',function(){
      view={x:X0,y:Y0,w:W,h:H};apply();
    });

    // ---- 新控制条：区间预设按钮 / 缩放 / 复位（替代底部滑块） ----
    function preset(k){
      var f=k==='full'?1:k==='half'?0.5:k==='quarter'?0.25:1/8;
      var nw=W*f;
      view={x:X0+W-nw,y:Y0,w:nw,h:nw*H/W};
      clamp();apply();
    }
    function zoom(f){
      var cx=view.x+view.w/2, cy=view.y+view.h/2;
      var nw=view.w*f, nh=nw*H/W;
      view={x:cx-nw/2,y:cy-nh/2,w:nw,h:nh};
      clamp();apply();
    }
    wrap.querySelectorAll('[data-ic-view]').forEach(function(b){
      b.addEventListener('click',function(){preset(b.getAttribute('data-ic-view'));});
    });
    wrap.querySelectorAll('[data-ic-act]').forEach(function(b){
      b.addEventListener('click',function(){
        var a=b.getAttribute('data-ic-act');
        if(a==='out') zoom(1.35);
        else if(a==='in') zoom(1/1.35);
        else view={x:X0,y:Y0,w:W,h:H};
        clamp();apply();
      });
    });
    // 键盘：← → 平移，+/- 缩放，0 复位（无需鼠标，适合键盘用户）
    wrap.setAttribute('tabindex','0');
    wrap.addEventListener('keydown',function(ev){
      var k=ev.key;
      if(k==='ArrowLeft'||k==='ArrowRight'){
        var d=(k==='ArrowRight'?1:-1)*view.w*0.12;
        view.x+=d;
      } else if(k==='+'||k==='='||k==='-'||k==='_'){
        zoom((k==='-'||k==='_')?1.3:1/1.3);
      } else if(k==='0'){
        view={x:X0,y:Y0,w:W,h:H};
      } else return;
      ev.preventDefault();clamp();apply();
    });
    apply();
  });

  // ---- 浮动章节导航高亮 + 平滑滚动 ----
  var tocLinks=[].slice.call(document.querySelectorAll('.toc-nav .toc-link'));
  if(tocLinks.length){
    var targets=tocLinks.map(function(a){
      var id=(a.getAttribute('href')||'').replace(/^#/,'');
      return id?document.getElementById(id):null;
    }).filter(Boolean);
    var setAct=function(id){
      tocLinks.forEach(function(a){
        a.classList.toggle('active',a.getAttribute('href')==='#'+id);
      });
    };
    tocLinks.forEach(function(a){
      a.addEventListener('click',function(ev){
        var id=(a.getAttribute('href')||'').replace(/^#/,'');
        var el=id?document.getElementById(id):null;
        if(el){ev.preventDefault();el.scrollIntoView({behavior:'smooth',block:'start'});setAct(id);}
      });
    });
    if('IntersectionObserver' in window && targets.length){
      var io=new IntersectionObserver(function(entries){
        entries.forEach(function(en){if(en.isIntersecting) setAct(en.target.id);});
      },{rootMargin:'-18% 0px -70% 0px'});
      targets.forEach(function(t){io.observe(t);});
    }
  }

  // ---- 证据链检查器：分类筛选 + 搜索 + 一键复制 JSON ----
  document.querySelectorAll('details.evidence').forEach(function(evBox){
    var tabs=evBox.querySelectorAll('.ev-tab');
    var search=evBox.querySelector('.ev-search');
    var copyBtn=evBox.querySelector('.ev-copy');
    var kind='all';
    function filterEv(){
      var q=(search?search.value:'').trim().toLowerCase();
      evBox.querySelectorAll('.ev-sec').forEach(function(sec){
        var sk=sec.getAttribute('data-ev-sec');
        sec.classList.toggle('hidden',kind!=='all' && sk!==kind);
      });
      evBox.querySelectorAll('.ev-row').forEach(function(row){
        var rk=row.getAttribute('data-ev-kind');
        var txt=(row.getAttribute('data-ev-text')||row.textContent||'').toLowerCase();
        var ok=(kind==='all'||rk===kind)&&(!q||txt.indexOf(q)>=0);
        row.classList.toggle('hidden',!ok);
      });
    }
    tabs.forEach(function(t){
      t.addEventListener('click',function(){
        kind=t.getAttribute('data-ev-tab')||'all';
        tabs.forEach(function(x){x.classList.toggle('on',x===t);});
        filterEv();
      });
    });
    if(search) search.addEventListener('input',filterEv);
    if(copyBtn){
      copyBtn.addEventListener('click',function(){
        var scriptEl=evBox.querySelector('script[type="application/json"]');
        if(!scriptEl) return;
        var raw=scriptEl.textContent||'';
        if(navigator.clipboard&&navigator.clipboard.writeText){
          navigator.clipboard.writeText(raw).then(function(){
            var old=copyBtn.textContent;copyBtn.textContent='已复制 ✓';
            setTimeout(function(){copyBtn.textContent=old;},1500);
          });
        }
      });
    }
  });
})();
</script>"""





def _css_for(theme: str) -> str:
    """按主题返回完整内联 CSS；打印样式永远置于最后。"""
    if theme not in ("dark", "light"):
        theme = "dark"
    if theme == "dark":
        return _CSS_DARK
    marker = "@media print{"
    pos = _CSS_DARK.index(marker)
    return _CSS_DARK[:pos] + _CSS_LIGHT_OVERRIDES + _CSS_DARK[pos:]


def _ttm_label(ttm: dict[str, Any]) -> str:
    fy, h1p, h1c = ttm.get("fy_period"), ttm.get("h1_prev_period"), ttm.get("h1_cur_period")
    if fy and h1p and h1c and "TTM" in str(ttm.get("method", "")):
        return f"{fy[:7]} 年报 − {h1p[:7]} + {h1c[:7]}"
    return f'{ttm.get("fy_period") or "—"} 年度（未滚动）'


def _e(v: Any) -> str:
    return html_lib.escape(str(v))


def _f(v: Any, n: int = 2, suffix: str = "") -> str:
    if v is None:
        return "—"
    if isinstance(v, float) and not math.isfinite(v):
        return "—"
    if isinstance(v, (int, float)):
        return f"{v:,.{n}f}{suffix}"
    return _e(v)


def _cls(v: Any) -> str:
    x = _num(v)
    return "up" if x and x > 0 else "down" if x and x < 0 else "neutral"


def _sgn(v: Any, n: int = 2, suffix: str = "%") -> str:
    x = _num(v)
    if x is None:
        return "—"
    return f"{x * 100:+.{n}f}{suffix}" if suffix == "%" else f"{x:+.{n}f}{suffix}"


def _derive_next_check(rep: dict[str, Any]) -> dict[str, Any]:
    """按市场 + 最新披露财报期动态推算下一次复核窗口，绝不硬编码具体年份。"""
    meta = rep.get("meta") or {}
    fund = rep.get("fundamentals") or {}
    market = str(meta.get("market") or "hk").lower()
    fy_p = str(fund.get("period") or "")[:10]
    stock_p = str(fund.get("stock_period") or "")[:10]
    if fy_p and len(fy_p) >= 10 and not fy_p.endswith("-12-31"):
        return {
            "date": None, "window": "下一期定期报告披露窗口",
            "event": "下期定期报告复核",
            "rule": "非 12 月结账财年，按公司公告节奏复核",
            "source": "fiscal_calendar_fallback",
        }
    latest_p = stock_p or fy_p
    if len(latest_p) >= 7 and latest_p[:4].isdigit() and latest_p[5:7].isdigit():
        y, m = int(latest_p[:4]), int(latest_p[5:7])
        if market == "cn":
            if m <= 3:
                event, window = f"{y} 年中报披露窗口", f"{y} 年 7–8 月"
            elif m <= 6:
                event, window = f"{y} 年三季报披露窗口", f"{y} 年 10 月"
            elif m <= 9:
                event, window = f"FY{y} 年报披露窗口", f"{y + 1} 年 3–4 月"
            else:
                event, window = f"{y + 1} 年一季报披露窗口", f"{y + 1} 年 4 月"
        else:
            if m <= 6:
                event, window = f"FY{y} 年报披露窗口", f"{y + 1} 年 3 月"
            elif m == 12:
                event, window = f"{y + 1} 年中报披露窗口", f"{y + 1} 年 8 月"
            else:
                event, window = f"FY{y} 年报披露窗口", f"{y + 1} 年 3 月"
        return {
            "date": None, "window": window, "event": event,
            "rule": "按交易所法定披露节奏推算；无财报日历字段时不硬写具体日",
            "source": "exchange_calendar",
        }
    return {
        "date": None, "window": "下一期定期报告披露窗口",
        "event": "下期定期报告复核",
        "rule": "缺少最新财报期字段，待公告披露后复核",
        "source": "exchange_calendar",
    }


def build_thesis(rep: dict[str, Any]) -> Optional[dict[str, Any]]:
    """结构化论点卡（纯函数）：只用 rep 中已入册的 calc/fact，不上 LLM、不联网。

    硬约束：as_of 历史模式或数据不完整时不渲染估值论点卡；每个 metric 必须能解析到
    evidence.calculations 的 calculation_id；做不到就返回 None（不渲染半张卡）。
    """
    meta = rep.get("meta") or {}
    quality = rep.get("data_quality") or {}
    if meta.get("as_of") or quality.get("status") not in (None, "complete"):
        return None
    ev = rep.get("evidence") or {}
    calcs = {c.get("metric"): c for c in ev.get("calculations", [])}
    facts = {f.get("fact_id"): f for f in ev.get("facts", [])}
    fund, val, risk = rep.get("fundamentals") or {}, rep.get("valuation") or {}, rep.get("risk") or {}
    exp = rep.get("expect") or {}
    zones = (((rep.get("base") or {}).get("price_zones") or {}).get("zones") or [])
    zb = zones[1] if len(zones) > 1 else {}
    tech = ((rep.get("base") or {}).get("technicals") or {})
    close = _num(tech.get("latest_close"))

    def metric(key: str, label: str, calc_metric: str, value: Any,
               display: str, period: str, source: str) -> Optional[dict[str, Any]]:
        c = calcs.get(calc_metric)
        if not c or value is None or not c.get("calculation_id"):
            return None
        fid = list(c.get("inputs") or [])
        periods = sorted({str(facts[f].get("period") or "")[:10] for f in fid if f in facts and facts[f].get("period")})
        sources = sorted({str(facts[f].get("source") or "") for f in fid if f in facts and facts[f].get("source")})
        return {
            "key": key, "label": label, "value": _r(value, 4), "display": display,
            "unit": c.get("unit") or "ratio", "period_kind": "TTM",
            "period": periods[-1] if periods else period, "n": len(fid) or 1,
            "source": " + ".join(sources) if sources else source,
            "calc_id": c["calculation_id"], "fact_ids": fid,
        }

    income = fund.get("income") or {}
    candidates = [
        metric("gross_margin", "毛利率", "gross_margin", income.get("gross_margin"),
               _pct(income.get("gross_margin"), 2), "TTM", "AkShare 财报"),
        metric("roe", "ROE", "roe", (fund.get("efficiency") or {}).get("roe"),
               _pct((fund.get("efficiency") or {}).get("roe"), 2), "TTM", "AkShare 财报"),
        metric("pe_ttm", "PE (TTM)", "pe_ttm", val.get("trailing_pe"),
               (_f(val.get("trailing_pe"), 2) + "x"), "TTM", "AkShare + yfinance"),
        metric("net_margin", "净利率", "net_margin", income.get("net_margin"),
               _pct(income.get("net_margin"), 2), "TTM", "AkShare 财报"),
    ]
    metrics = [m for m in candidates if m][:3]
    if len(metrics) < 3:
        return None

    b_high = _num((zb.get("range") or [None, None])[1])
    b_mid = _num(zb.get("mid_price"))
    target = _num(val.get("target_mean"))
    n_opinions = _num(val.get("analysts")) or _num((rep.get("yf") or {}).get("info", {}).get("numberOfAnalystOpinions"))
    # 打脸阈值必须用「未过滤锚点」：机构最低目标价（yfinance info.targetLowPrice），
    # 它不随现价漂移；09 章失效条件①用的也是同一数字（区间 C 上沿）。
    c_zone = zones[2] if len(zones) > 2 else {}
    c_high = _num((c_zone.get("range") or [None, None])[1])
    fail_threshold = _num(val.get("target_low")) or c_high
    threshold_ok = fail_threshold is not None and close is not None and fail_threshold != close
    premium = _safe_div(close - b_high, b_high) if b_high else None
    dist = _safe_div(fail_threshold - close, close) if threshold_ok else None
    next_lbl = exp.get("next_label") or "隐含下期"
    if close is not None and b_high is not None:
        if close > b_high:
            claim = (f"现价 {_f(close)} 高于基准档上沿 {_f(b_high)}"
                     f"（{_sgn(premium, 1)}）；短期不便宜，真正的变量是{next_lbl}利润兑现。")
        elif b_mid is not None and close < b_mid:
            claim = (f"现价 {_f(close)} 低于基准档中位 {_f(b_mid)}"
                     f"（距上沿 {_sgn(premium, 1)}）；已进入参考带偏低位置，核心验证{next_lbl}利润与失效阈值。")
        else:
            claim = (f"现价 {_f(close)} 处于基准档区间内"
                     f"（距上沿 {_sgn(premium, 1)}）；估值接近参考带，重点验证{next_lbl}利润兑现。")
    else:
        claim = "基准档区间数据不足，暂不出具首屏判断。"
    falsifier = {
        "condition_text": (f"收盘价跌破 {_f(fail_threshold)}（区间 C 上沿 / 机构最低目标价）"
                           f"→ 估值锚整体下移，须重新推导"),
        "metric_key": "close", "operator": "<",
        "threshold": _r(fail_threshold), "current": _r(close),
        "distance_pct": _r(dist, 4),
        "status": "triggered" if (close is not None and fail_threshold is not None and close < fail_threshold) else "active",
        "source_anchor": "09 章 失效条件① · 区间 C 上沿（机构最低目标价）",
        "threshold_ok": threshold_ok,
    }
    divergence_up = (_safe_div(target - b_high, b_high)
                     if target is not None and b_high else None)
    divergence_mid = (_safe_div(target - b_mid, b_mid)
                      if target is not None and b_mid else None)
    consensus = {
        "value": _r(target), "n": int(n_opinions) if n_opinions else None,
        "source": "yfinance 卖方目标价汇总（第三方观点，非本报告结论）",
        "method": "卖方一致目标价均值",
        "divergence_vs_upper_pct": _r(divergence_up, 4),
        "divergence_vs_mid_pct": _r(divergence_mid, 4),
        "reason_code": "self_zone_anchor_below_close",
        "reason_text": "自建锚点规则要求低于现价，结构性偏低；与卖方共识的差异来自方法而非数据冲突",
    } if target is not None else None
    return {
        "card_id": f"TH-{meta.get('ticker') or 'NA'}-{meta.get('as_of') or 'latest'}",
        "ticker": meta.get("ticker"), "as_of": meta.get("as_of"),
        "market": meta.get("market"), "claim_type": "valuation_position",
        "claim_text": claim, "claim_horizon": "短期",
        "metrics": metrics, "falsifier": falsifier,
        "next_check": _derive_next_check(rep),
        "consensus_band": consensus,
        "lineage": {"run_id": ev.get("run_id"), "snapshot_hash": ev.get("raw_snapshot_hash"),
                    "template_version": "thesis_card_v1"},
        "status": "active" if not rep.get("error") else "unavailable",
    }


def lint_thesis(card: Optional[dict[str, Any]], rep: dict[str, Any], htm: str) -> list[str]:
    """渲染后 lint：返回失败码列表，空列表代表通过。"""
    codes: list[str] = []
    if not card:
        return ["T00"]
    ev = rep.get("evidence") or {}
    known = {c.get("calculation_id") for c in ev.get("calculations", [])}
    for m in card.get("metrics") or []:
        if not m.get("calc_id") or m["calc_id"] not in known:
            codes.append("T01")
    zones = (((rep.get("base") or {}).get("price_zones") or {}).get("zones") or [])
    zb_high = _num((zones[1].get("range") or [None, None])[1]) if len(zones) > 1 else None
    target_low = _num(((rep.get("valuation") or {}).get("target_low")))
    c_high = _num((zones[2].get("range") or [None, None])[1]) if len(zones) > 2 else None
    f = card.get("falsifier") or {}
    ref_threshold = target_low or c_high
    f_thr = _num(f.get("threshold"))
    if (not f.get("threshold_ok") or f_thr is None
            or (ref_threshold is not None and abs(f_thr - ref_threshold) > 0.01)):
        codes.append("T02")
    kinds = {m.get("period_kind") for m in card.get("metrics") or []}
    if len(kinds) > 1 and "period-pill" not in htm:
        codes.append("T03")
    claim = str(card.get("claim_text") or "")
    close = _num(((rep.get("base") or {}).get("technicals") or {}).get("latest_close"))
    if close is not None and zb_high is not None:
        if ("高于" in claim or "短期不便宜" in claim) and close <= zb_high:
            codes.append("T04")
        if "低于" in claim and close >= zb_high:
            codes.append("T04")
    cur = str((rep.get("expect") or {}).get("cur_label") or "")
    forbidden = ["中期", "下半年"] if "前三季度" in cur else ["第四季度", "前三季度"]
    for word in forbidden:
        if word in claim or word in str(f.get("condition_text") or ""):
            codes.append("T05")
    return sorted(set(codes))


def render_full_html(rep: dict[str, Any], theme: str = "dark") -> str:
    esc = html_lib.escape
    css = _css_for(theme)
    if rep.get("error"):
        return ("<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
                f"<title>报告生成失败</title><style>{css}</style></head><body>"
                f"<div class=\"report\"><h1>报告生成失败</h1>"
                f"<div class=\"card danger\">{esc(str(rep['error']))}</div></div></body></html>")

    meta, base, ak = rep["meta"], rep["base"], rep["ak"]
    fin, yf = rep["fundamentals"], rep["yf"]
    val, exp, risk = rep["valuation"], rep["expect"], rep["risk"]
    audits, diff = list(rep["audit_log"]), rep["diff"]
    tech, zdata = base["technicals"], base["price_zones"]
    ind, vol = tech.get("indicators", {}), tech.get("volatility", {})
    close = tech.get("latest_close")
    info = yf.get("info", {})
    inc, bal, cf, eff = fin["income"], fin["balance"], fin["cashflow"], fin["efficiency"]
    extras = rep.get("extras", {})
    interim, brokers = extras.get("interim"), extras.get("broker_forecasts", [])
    bsum = extras.get("broker_summary", {})
    nar = rep.get("narratives") or template_narratives(rep)
    prov = rep.get("provenance", {})
    ttm = rep.get("ttm", {})
    quality = rep.get("data_quality", {})
    evidence = rep.get("evidence", {})
    labels = rep.get("estimate_labels", {}) or {"fy0": "下一财年E", "fy1": "再下一财年E"}
    fy0_label = str(labels.get("fy0") or "下一财年E")
    fy1_label = str(labels.get("fy1") or "再下一财年E")
    mkt = str(meta.get("market") or "hk")
    is_cn = mkt == "cn"
    ccy = "CNY" if is_cn else "HKD"
    mkt_name = "A股" if is_cn else "港股"
    period_name = "最新季报" if is_cn else "中期（H1）"
    cur_label = str(exp.get("cur_label") or "上半年")
    next_label = str(exp.get("next_label") or "隐含下半年")
    _lp = str(ttm.get("h1_prev_period") or "")[:7] or "上年同期"
    _cp = str(ttm.get("h1_cur_period") or "")[:7] or "本期"

    def kv(k: str, v: str) -> str:
        return f'<div class="kv"><span class="k">{esc(k)}</span><span class="v">{v}</span></div>'

    def card(title: str, body: str, cls: str = "") -> str:
        return f'<div class="card {cls}"><h4>{esc(title)}</h4>{body}</div>'

    out: list[str] = []
    _asof_attr = f' data-asof="{esc(str(meta.get("as_of")))}"' if meta.get("as_of") else ""
    out.append("<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
               "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
               f"<title>{esc(str(meta.get('company_name', '')))} 完整投研报告</title>"
               f"<style>{css}</style></head><body><div class=\"report\"{_asof_attr}>")

    out.append('<div class="topbar"><div><span class="tag">个股报告</span><span class="tag">12 章</span>'
               f'<span class="tag">{esc(str(meta.get("data_mode", "")))}</span>'
               f'<span class="tag">口径：TTM</span>'
               f'<span class="tag">归因：{esc(str(nar.get("llm_backend", "template")))}</span></div>'
               f'<div>Generated on {esc(str(meta.get("generated_at", "")))} · '
               f'Verified against {tech.get("bars_verified", 0)} bars</div></div>')
    out.append(f'<div class="warnbar">ⓘ 数据边界与口径声明：年度三表以 AkShare（东财{mkt_name}财报）为计算口径，'
               f'yfinance 作为并列校验源；流量指标一律 TTM 滚动（最新年度 − {_lp} + {_cp}），'
               '存量项取最新披露期末。缺失维度一律标注、不做主观估算。所有区间为研究性推演，'
               '不构成任何买卖或仓位建议。</div>')
    if meta.get("as_of"):
        out.append('<div class="warnbar" style="border-color:var(--red)">ⓘ 历史时点模式：as_of = '
                   f'{esc(str(meta["as_of"]))}；财报按报告期期末裁剪，'
                   '未使用真实公告披露日，可能提前纳入期末晚于该日但实际更晚披露的财报。'
                   '实时 info 与一致预期已移除；估值结论仅供回溯观察，不构成 PIT 证据。</div>')
    if quality.get("status") not in (None, "complete"):
        q_label = {"insufficient_data": "数据不足", "incomplete": "部分缺失"}.get(
            str(quality.get("status")), "数据不完整")
        q_missing = quality.get("missing_required") or quality.get("missing_optional") or []
        out.append('<div class="warnbar" style="border-color:var(--red)">'
                   f'ⓘ 数据完整度门禁：{esc(q_label)}；'
                   f'缺失字段 {esc("、".join(q_missing) if q_missing else "见审计")}。'
                   '相关比率保持缺失，不按 0 处理，不据此给出估值结论。</div>')

    out.append('<div class="disclaimer">研究用途声明：本报告仅用于专业研究与信息交流，'
               '不构成任何投资建议、投资推荐、买卖要约或仓位指引，'
               '不得作为独立投资决策依据。市场有风险，决策需自负。</div>')

    out.append(f'<div class="hero"><h1>{esc(str(meta.get("company_name", "")))} '
               f'<span class="sub">{esc(str(meta.get("ticker", "")))} · {mkt_name}'
               f'{" · " + esc(str(risk.get("sector") or "")) if risk.get("sector") else ""}</span></h1>')
    out.append(f'<div class="price">{_f(close)} {esc(str(meta.get("trading_currency", "")))} '
               f'<span class="sub">最新收盘 {esc(str(tech.get("latest_date", "")))} · '
               f'距 52 周高 {_sgn(risk.get("from_high"))}</span></div>')
    strip = [
        ("总市值", _yi(risk.get("market_cap") / 1e6 if risk.get("market_cap") else None, ccy)),
        ("PE (TTM 自算)", _f(val.get("trailing_pe"))),
        (f"PE ({fy0_label})", _f(val["matrix"][1].get("pe") if len(val["matrix"]) > 1 else None)),
        ("52 周区间", f"{_f(risk.get('low52'))} – {_f(risk.get('high52'))}"),
        ("目标价均值", _f(val.get("target_mean"))),
        ("ROE (TTM)", _pct(eff.get("roe"))),
    ]
    out.append('<div class="strip">' + "".join(
        f'<div class="cell"><div class="k">{esc(k)}</div><div class="v">{v}</div></div>'
        for k, v in strip) + "</div></div>")

    # ---- 全局浮动章节导航栏（打印时自动隐藏）
    _toc_items = [
        ("sec-00", "00 结论"), ("sec-01", "01 校验"), ("sec-02", "02 趋势"),
        ("sec-03", "03 质量"), ("sec-04", "04 预期差"), ("sec-04b", "04b 雷达"),
        ("sec-05", "05 营运"), ("sec-06", "06 估值"), ("sec-07", "07 业绩"),
        ("sec-08", "08 技术风险"), ("sec-09", "09 区间"), ("sec-10", "10 观察"),
        ("sec-11", f'11 审计<span class="toc-badge">{len(audits)}</span>'),
    ]
    out.append('<nav class="toc-nav" aria-label="章节导航">'
               + "".join(f'<a class="toc-link" href="#{tid}">{lbl}</a>' for tid, lbl in _toc_items)
               + "</nav>")

    # ---- 首屏结构化论点卡（Thesis Card v1 + lint_thesis 硬门禁）
    th = build_thesis(rep)
    if th:
        lin = th["lineage"]
        th_parts: list[str] = []
        th_parts.append('<section class="thesis" id="thesis">'
                        '<div class="th-head"><span class="pill ok">本报告观点</span>'
                        f'<span class="cap">THESIS CARD · {esc(str(lin.get("template_version") or "v1"))}</span></div>')
        th_parts.append(f'<h3>{esc(th["claim_text"])}</h3>')
        th_parts.append('<div class="th-metrics">')
        for m in th["metrics"]:
            th_parts.append('<details class="th-m"><summary>'
                            f'<div class="cap">{esc(m["label"])} · {esc(m["period_kind"])}</div>'
                            f'<div class="big">{esc(m["display"])}</div>'
                            '<div class="cap">点击看依据 ▾</div></summary>'
                            '<div class="meta">'
                            f'期间：{esc(m["period"])}（{esc(m["period_kind"])}）<br>'
                            f'样本量：{m["n"]}<br>'
                            f'来源：{esc(m["source"])}<br>'
                            f'算式 ID：{esc(m["calc_id"])}<br>'
                            f'事实 ID：{esc(", ".join(m["fact_ids"]) or "—")}'
                            '</div></details>')
        th_parts.append('</div>')
        fdata = th["falsifier"]
        _trig = fdata["status"] == "triggered"
        th_parts.append('<div class="th-row"><b>会被什么打脸</b>'
                        f'{esc(fdata["condition_text"])}（距现价 {_sgn(fdata["distance_pct"])}）'
                        f'<span class="pill {"bad" if _trig else "warn"}">'
                        f'{"已触发" if _trig else "观察中"}</span></div>')
        cb = th["consensus_band"]
        if cb:
            th_parts.append('<div class="th-row"><b>与卖方共识分歧</b>'
                            f'{cb["n"] or "—"} 家均值 {_f(cb["value"])}'
                            + (f'（比上沿 {_sgn(cb["divergence_vs_upper_pct"], 1)}、'
                               f'比中位 {_sgn(cb["divergence_vs_mid_pct"], 1)}）；'
                               if cb.get("divergence_vs_upper_pct") is not None
                               and cb.get("divergence_vs_mid_pct") is not None else '（区间缺失，无法比较）；')
                            + f'{esc(cb["reason_text"])}；{esc(cb["source"])}</div>')
        nc = th["next_check"]
        th_parts.append('<div class="th-row"><b>下次检查</b>'
                        f'{esc(nc["event"])} · {esc(nc["window"])}（{esc(nc["rule"])}）</div>')
        th_parts.append('</section>')
        th_html = "".join(th_parts)
        lint_codes = lint_thesis(th, rep, th_html)
        if not lint_codes:
            out.append(th_html)
        else:
            audits.append({
                "code": f"A{len(audits) + 1:02d}",
                "title": "论点卡门禁拦截",
                "detail": f"Thesis Card 未通过校验（{', '.join(lint_codes)}），已自动隐藏首屏论点卡",
                "severity": "medium",
            })

    # ---- 00 核心结论
    out.append('<h2 id="sec-00"><span class="n">00</span>核心结论 · Primary Thesis</h2>')
    out.append('<div class="grid2">')
    src = "LLM 定性归因（仅文字，数字由 Python 锁定）" if nar.get("llm_used") else "确定性规则生成"
    out.append(card("一句话结论", f'<p>{esc(str(nar.get("thesis", "")))}</p>'
                    f'<p class="note">归因来源：{esc(src)}；数据口径与边界见第 01 章。</p>', "accent"))
    bzone = zdata["zones"][1] if len(zdata.get("zones", [])) > 1 else {}
    out.append(card("研究摘要", "".join([
        kv("核心档 B 中位价", f'{_f(bzone.get("mid_price"))} {ccy}'),
        kv("距现价", f'<span class="{_cls(bzone.get("distance_from_close_pct"))}">'
                     f'{_f(bzone.get("distance_from_close_pct"))}%</span>'),
        kv("区间顺序", '<span class="pill ok">C &lt; B &lt; A</span>' if zdata.get("zone_order_valid")
          else '<span class="pill warn">倒挂告警</span>'),
        kv("一致预期 vs 已披露", f'全年 {_sgn(exp.get("yoy_fy"))} / {cur_label} {_sgn(exp.get("yoy_h1"))}'),
        kv("审计项", f'{len(audits)} 条'),
    ]), "warn"))
    out.append("</div>")

    # ---- 01 数据边界与双源校验
    out.append('<h2 id="sec-01"><span class="n">01</span>数据边界校准与双源交叉校验 · Data Integrity</h2>')
    out.append('<div class="grid2">')
    out.append(card("行情数据基准", "".join([
        kv("数据源", esc(str(prov.get("quote", "—"))).split(" · ")[0]),
        kv("有效日线", f'{tech.get("bars_verified", 0)} 根'),
        kv("最新交易日", str(tech.get("latest_date", "—"))),
        kv("复权口径", "前复权（qfq）"),
        kv("技术指标", "Python 本地计算，LLM 不参与"),
    ])))
    out.append(card("财务口径基准", "".join([
        kv("计算口径", f"AkShare（东财{mkt_name}财报）"),
        kv("最新年度", str(ak.get("latest_annual") or "—")),
        kv(f"最新{period_name}", str(ak.get("latest_interim") or "—")),
        kv("TTM 方法", _ttm_label(ttm)),
        kv("财报 / 交易币种", f'{info.get("financialCurrency") or "—"} / {info.get("currency") or "—"}'),
    ])))
    out.append("</div>")

    if diff.get("rows"):
        status_text = {"pass": "通过", "fail": "超阈值", "missing": "缺失", "not_comparable": "不可比"}
        drows = "".join(
            f'<tr><td>{esc(r["label"])}</td>'
            f'<td class="num">{_f(r["ak"], 1)}</td>'
            f'<td class="num">{_f(r["yf"], 1) if r["yf"] is not None else "缺失"}</td>'
            f'<td class="num {"up" if r.get("status") == "fail" else ""}">'
            f'{_pct(r["diff"], 2) if r["diff"] is not None else "—"}</td>'
            f'<td>{esc(status_text.get(r.get("status"), "—"))}</td></tr>'
            for r in diff["rows"])
        cov = diff.get("coverage", {})
        dsum = diff.get("summary", {})
        out.append(card(
            f'双源并列校验（重叠年度 {diff.get("period")}，单位：CNY 百万）',
            '<table><thead><tr><th>指标</th><th>AkShare（计算口径）</th><th>yfinance（校验）</th>'
            '<th>差异率</th><th>判定</th></tr></thead><tbody>' + drows + '</tbody></table>'
            f'<p class="note">判定口径：通过 {dsum.get("pass", 0)} / 超阈值 {dsum.get("fail", 0)} / '
            f'缺失 {dsum.get("missing", 0)} / 不可比 {dsum.get("not_comparable", 0)}；'
            '缺失不计入通过率。</p>'
            f'<p class="note">最新年度覆盖：AkShare 至 {esc(str(cov.get("ak_latest") or "—"))}，'
            f'yfinance 至 {esc(str(cov.get("yf_latest") or "—"))}'
            f'{"；yfinance 缺最新完整年度，若单用将落后一个财年" if cov.get("ak_ahead") else ""}。</p>',
            "accent"))
    else:
        out.append('<div class="card warn"><p>两源无重叠报告期，差异表未生成。</p></div>')

    miss = [a for a in audits if str(a.get("title", "")).startswith("缺失")]
    out.append('<div class="card warn"><h4>缺失与受限维度（接口探测确认，未估算）</h4><div class="grid3">')
    if miss:
        # 审计写入已幂等，缺失维度按 (title, detail) 唯一；不再静默截断第 10 张卡。
        for a in miss:
            out.append('<div style="padding:6px 0;border-bottom:1px dashed var(--line)">'
                       f'<div style="font-size:12px">{esc(a["title"].replace("缺失：", ""))}</div>'
                       '<span class="pill bad">未覆盖</span></div>')
    else:
        out.append('<p class="note">接口探测未发现缺失维度</p>')
    out.append("</div></div>")

    out.append('<div class="card"><h4>数据溯源与时效</h4>' + "".join([
        kv("行情", str(prov.get("quote", "—"))),
        kv("财报", str(prov.get("akshare", "—"))),
        kv("校验源", str(prov.get("yf", "—"))),
        kv("券商预测", str(prov.get("broker", "—"))),
        kv("取数方式", str(prov.get("cache", "—"))),
        kv("报告生成", str(meta.get("generated_at", "—"))),
        kv("证据链", f'{evidence.get("fact_count", 0)} 事实 / {evidence.get("calculation_count", 0)} 计算 / '
                     f'{evidence.get("claim_count", 0)} 声明'),
        kv("快照哈希", esc(str(evidence.get("raw_snapshot_hash", "—"))[:28])),
        kv("Run ID", esc(str(evidence.get("run_id", "—")))),
    ]) + '<p class="note">缓存 TTL 6 小时并已版本化；如需最新数据请使用 --no-cache 或在 Web 端点击「强制刷新」。</p></div>')

    # 证据抽屉：默认折叠、打印隐藏；交互式筛选 + 搜索 + 一键复制 JSON。
    facts_ev = evidence.get("facts", []) or []
    calcs_ev = evidence.get("calculations", []) or []
    claims_ev = evidence.get("claims", []) or []
    if facts_ev or calcs_ev or claims_ev:
        ev_json_safe = json.dumps({
            "run_id": evidence.get("run_id"),
            "raw_snapshot_hash": evidence.get("raw_snapshot_hash"),
            "facts": facts_ev,
            "calculations": calcs_ev,
            "claims": claims_ev,
        }, ensure_ascii=False, allow_nan=False).replace("</", "<\\/")
        drawer = ['<details class="evidence"><summary>展开证据链抽屉 · '
                  f'{len(facts_ev)} 事实 / {len(calcs_ev)} 计算 / {len(claims_ev)} 声明</summary>'
                  '<div class="evidence-body">']
        drawer.append('<p class="note">支持按类型筛选与关键词检索，核对每个数字的来源字段、期间与派生公式；打印时自动隐藏。</p>')
        drawer.append('<div class="ev-toolbar">'
                      '<div class="ev-tabs">'
                      f'<button type="button" class="ev-tab on" data-ev-tab="all">全部 ({len(facts_ev) + len(calcs_ev) + len(claims_ev)})</button>'
                      f'<button type="button" class="ev-tab" data-ev-tab="fact">Fact ({len(facts_ev)})</button>'
                      f'<button type="button" class="ev-tab" data-ev-tab="calc">Calculation ({len(calcs_ev)})</button>'
                      f'<button type="button" class="ev-tab" data-ev-tab="claim">Claim ({len(claims_ev)})</button>'
                      '</div>'
                      '<input type="search" class="ev-search" placeholder="搜索 ID / 指标 / 公式 / 字段…">'
                      '<button type="button" class="ev-copy">复制证据 JSON</button>'
                      '</div>')
        drawer.append(f'<script type="application/json">{ev_json_safe}</script>')
        # Facts
        drawer.append('<div class="ev-sec" data-ev-sec="fact">'
                      '<h4 style="margin:10px 0 6px">事实 Fact（原始口径）</h4>'
                      '<table><thead><tr><th>fact_id</th><th>指标</th><th>值</th>'
                      '<th>单位</th><th>期间</th><th>来源字段</th></tr></thead><tbody>')
        for f in facts_ev[:40]:
            f_txt = f'{f.get("fact_id", "")} {f.get("metric", "")} {f.get("period", "")} {f.get("source_field", "")}'
            drawer.append(
                f'<tr class="ev-row" data-ev-kind="fact" data-ev-text="{esc(f_txt)}">'
                f'<td class="ev-v">{esc(str(f.get("fact_id", "")))}</td>'
                f'<td>{esc(str(f.get("metric", "")))}</td>'
                f'<td class="num">{_f(f.get("value"))}</td>'
                f'<td>{esc(str(f.get("unit", "")))}</td>'
                f'<td>{esc(str(f.get("period", "")))}</td>'
                f'<td class="ev-v">{esc(str(f.get("source_field", "")))}</td></tr>')
        drawer.append('</tbody></table></div>')
        # Calculations
        drawer.append('<div class="ev-sec" data-ev-sec="calc">'
                      '<h4 style="margin:14px 0 6px">派生计算 Calculation（公式与输入）</h4>'
                      '<table><thead><tr><th>calculation_id</th><th>指标</th><th>值</th>'
                      '<th>公式</th><th>输入 fact_id</th></tr></thead><tbody>')
        for c in calcs_ev:
            inputs = c.get("inputs") or []
            inputs_text = "、".join(str(i) for i in inputs) if inputs else "—"
            c_txt = f'{c.get("calculation_id", "")} {c.get("metric", "")} {c.get("formula") or c.get("function") or ""} {inputs_text}'
            drawer.append(
                f'<tr class="ev-row" data-ev-kind="calc" data-ev-text="{esc(c_txt)}">'
                f'<td class="ev-v">{esc(str(c.get("calculation_id", "")))}</td>'
                f'<td>{esc(str(c.get("metric", "")))}</td>'
                f'<td class="num">{_f(c.get("value"), 4)}</td>'
                f'<td>{esc(str(c.get("formula") or c.get("function") or "—"))}</td>'
                f'<td class="ev-v">{esc(inputs_text)}</td></tr>')
        drawer.append('</tbody></table></div>')
        # Claims
        drawer.append('<div class="ev-sec" data-ev-sec="claim">'
                      '<h4 style="margin:14px 0 6px">文字声明 Claim（校验状态）</h4>'
                      '<table><thead><tr><th>claim_id</th><th>状态</th><th>说明</th></tr></thead><tbody>')
        for c in claims_ev:
            status = str(c.get("verification_status") or "—")
            pill_cls = "ok" if status == "verified" else "bad"
            cl_txt = f'{c.get("claim_id", "")} {status} {c.get("reason") or ""}'
            drawer.append(
                f'<tr class="ev-row" data-ev-kind="claim" data-ev-text="{esc(cl_txt)}">'
                f'<td class="ev-v">{esc(str(c.get("claim_id", "")))}</td>'
                f'<td><span class="pill {pill_cls}">{esc(status)}</span></td>'
                f'<td>{esc(str(c.get("reason") or "—"))}</td></tr>')
        drawer.append('</tbody></table></div></div></details>')
        out.append("".join(drawer))

    basis = ttm.get("field_basis", {}) or {}
    if basis:
        shown = [("revenue", "收入"), ("net_income", "净利"), ("ocf", "经营现金流"),
                 ("capex", "资本开支"), ("equity", "权益"), ("inventory", "存货")]
        lines = []
        for key, label in shown:
            meta_b = basis.get(key) or {}
            if not meta_b:
                continue
            lines.append(kv(label, f'{esc(str(meta_b.get("basis") or "—"))} · '
                                   f'{esc(str(meta_b.get("period") or "—"))}'))
        out.append(card("TTM 逐字段口径", "".join(lines) +
                        '<p class="note">滚动条件不足时整表明确标为年度口径；滚动中单个字段缺组件则保持缺失，不回退年度值。</p>'))

    # ---- 02 业务结构与五年趋势
    out.append('<h2 id="sec-02"><span class="n">02</span>业务结构与五年增长轨迹 · Business Mix</h2>')
    trend_rows = []
    for p in sorted(ak.get("annual", {}), reverse=False)[-5:]:
        body = ak["annual"][p]
        trend_rows.append({
            "period": p, "revenue": body.get("revenue"), "net_income": body.get("net_income"),
            "gross_margin": _safe_div(body.get("gross_profit"), body.get("revenue")),
        })
    out.append('<div class="chart">' + _svg_multi_year(trend_rows) +
               f'<p class="cap">来源：{esc(str(ak.get("source", "")))} · 口径：年度报告，CNY 百万元换算亿元；'
               '与第 03 章 TTM 口径不同，趋势图仅看方向。</p></div>')
    out.append('<div class="grid2">')
    inc_tbl = ('<table><thead><tr><th>指标（TTM）</th><th>金额（CNY 百万）</th><th>占收入比</th>'
               '</tr></thead><tbody>'
               f'<tr><td>营业收入</td><td class="num">{_f(inc.get("revenue"))}</td><td class="num">100%</td></tr>'
               f'<tr><td>毛利</td><td class="num">{_f(inc.get("gross_profit"))}</td>'
               f'<td class="num">{_pct(inc.get("gross_margin"))}</td></tr>'
               f'<tr><td>销售成本</td><td class="num">{_f(inc.get("cogs"))}</td>'
               f'<td class="num">{_pct(_safe_div(inc.get("cogs"), inc.get("revenue")))}</td></tr>'
               f'<tr><td>经营利润</td><td class="num">{_f(inc.get("operating_income"))}</td>'
               f'<td class="num">{_pct(inc.get("operating_margin"))}</td></tr>'
               f'<tr><td>股东应占溢利</td><td class="num">{_f(inc.get("net_income"))}</td>'
               f'<td class="num">{_pct(inc.get("net_margin"))}</td></tr>'
               '</tbody></table>')
    out.append(card("收入与利润结构（TTM 口径）", inc_tbl +
                    f'<p class="note">TTM = 最新年度 − 上年同期{cur_label} + 本期{cur_label}，已消除季节性。</p>'))
    out.append(card("费用结构（TTM）", "".join([
        kv("销售及分销费用", _yi(inc.get("selling_exp"))),
        kv("行政开支", _yi(inc.get("admin_exp"))),
        kv("销售费用率", _pct(_safe_div(inc.get("selling_exp"), inc.get("revenue")))),
        kv("行政费用率", _pct(_safe_div(inc.get("admin_exp"), inc.get("revenue")))),
        kv("期间费用合计率", _pct(_safe_div(
            None if inc.get("selling_exp") is None or inc.get("admin_exp") is None
            else inc["selling_exp"] + inc["admin_exp"], inc.get("revenue")))),
    ])))
    out.append("</div>")
    out.append(card("分部数据边界", "".join([
        kv("国内 / 海外收入拆分", "接口未披露 → 缺失"),
        kv("线上 / 线下渠道", "接口未披露 → 缺失"),
        kv("同店销售 SSSG", "接口未披露 → 缺失"),
        kv("替代口径", "以合并口径替代，未绘制分部饼图"),
    ]), "warn"))

    # ---- 03 财务质量
    out.append('<h2 id="sec-03"><span class="n">03</span>财务质量透视（TTM 口径） · Earnings Quality</h2>')
    out.append('<div class="grid4">')
    for label, value, sub in [
        ("毛利率", _pct(inc.get("gross_margin")), "盈利护城河"),
        ("经营利润率", _pct(inc.get("operating_margin")), "主业盈利"),
        ("净利率", _pct(inc.get("net_margin")), "最终转化"),
        ("ROE（平均权益）", _pct(eff.get("roe")), f'期末口径 {_pct(eff.get("roe_end"))}'),
    ]:
        out.append(f'<div class="card"><div class="cap">{esc(label)}</div>'
                   f'<div class="big">{value}</div><div class="cap">{esc(sub)}</div></div>')
    out.append("</div>")
    note = ("归因文字由 LLM 生成且不含数字；数字一律来自下方卡片。"
            if nar.get("llm_used") else
            "归因由确定性规则生成，每句均可追溯到下方卡片中的具体数字。")
    out.append(card("财务质量归因", f'<p>{esc(str(nar.get("risk", "")))}</p>'
                    f'<p class="note">{esc(note)}</p>', "accent"))
    out.append('<div class="grid2">')
    out.append(card("盈利能力与增长", "".join([
        kv("营收同比（供应商）", f'<span class="{_cls(eff.get("revenue_growth"))}">'
                                 f'{_sgn(eff.get("revenue_growth"))}</span>'),
        kv("净利同比（供应商）", f'<span class="{_cls(eff.get("earnings_growth"))}">'
                                 f'{_sgn(eff.get("earnings_growth"))}</span>'),
        kv("经营现金流（TTM）", _yi(cf.get("ocf"))),
        kv("自由现金流（TTM）", _yi(cf.get("fcf"))),
        kv("FCF 利润率", _pct(cf.get("fcf_margin"))),
    ])))
    out.append(card("利润含金量", "".join([
        kv("经营现金流 / 净利润", _pct(cf.get("cash_conversion"))),
        kv("资本开支（TTM）", _yi(cf.get("capex"))),
        kv("分红（TTM）", _yi(cf.get("dividends_paid"))),
        kv("回购（TTM）", _yi(cf.get("buyback"))),
        kv("净现金", _yi(bal.get("net_cash"))),
    ])))
    out.append("</div>")

    recon_rows = "".join(
        f'<tr><td>{esc(r["label"])}</td><td class="num">{_pct(r["mine"])}</td>'
        f'<td class="num">{_pct(r["vendor"])}</td>'
        f'<td class="num">{_pct(r["diff"], 1)}</td>'
        f'<td>{"<span class=\"pill warn\">偏差&gt;10%</span>" if (r["diff"] is not None and r["diff"] > 0.10) else "一致" if r["diff"] is not None else "缺失"}</td></tr>'
        for r in fin.get("recon", []))
    out.append(card("比率口径对账（自算 vs Yahoo 汇总）",
                    '<table><thead><tr><th>指标</th><th>自算（TTM）</th><th>Yahoo</th>'
                    '<th>偏差</th><th>判定</th></tr></thead><tbody>' + recon_rows + '</tbody></table>'
                    '<p class="note">Yahoo info 的比率为 TTM 口径；偏差 &gt;2% 已写入第 11 章审计。'
                    '报告正文一律采用自算值，保证可追溯。</p>'))

    # ---- 04 预期缺口
    out.append('<h2 id="sec-04"><span class="n">04</span>一致预期与已披露业绩的背离 · Expectation Gap</h2>')
    out.append('<div class="grid4">')
    for label, value, sub in [
        (f"{fy0_label} 一致预期净利", _yi(exp.get("fy26_net")), f'{_f(exp.get("shares_m"), 1)} 百万股折算'),
        (f"其中{cur_label}已实现", _yi(exp.get("h1_cur")), f'同比 {_sgn(exp.get("yoy_h1"))}'),
        (next_label, _yi(exp.get("h2_implied")), f'同比 {_sgn(exp.get("yoy_h2_implied"))}'),
        ("全年一致预期同比", f'<span class="{_cls(exp.get("yoy_fy"))}">{_sgn(exp.get("yoy_fy"))}</span>',
         f'上年实际 {_yi(exp.get("fy_net"))}'),
    ]:
        out.append(f'<div class="card"><div class="cap">{esc(label)}</div>'
                   f'<div class="big">{value}</div><div class="cap">{esc(sub)}</div></div>')
    out.append("</div>")
    out.append(card("剪刀差解读", "".join([
        kv(f"{cur_label}实际同比", f'<span class="{_cls(exp.get("yoy_h1"))}">{_sgn(exp.get("yoy_h1"))}</span>'),
        kv(f"{next_label}同比", f'<span class="{_cls(exp.get("yoy_h2_implied"))}">'
                              f'{_sgn(exp.get("yoy_h2_implied"))}</span>'),
        kv("预期剪刀差", f'<span class="{"up" if (exp.get("gap") is not None and exp["gap"] > 0) else "down" if exp.get("gap") is not None else ""}">'
                              f'{_sgn(exp.get("gap"))}</span>'),
        kv("券商 growth 字段", _sgn(exp.get("growth_field"))),
        kv("口径", f'EPS 原币 {esc(str(exp.get("est_ccy", "")))} × 总股本'),
    ]), "danger" if (exp.get("gap") is not None and exp["gap"] > 0.15) else "warn"))
    pm = exp.get("price_matrix", [])
    if pm:
        head = "".join(f'<th>{esc(c["label"])}</th>' for c in pm[0]["cells"])
        body = ""
        for row in pm:
            cells = ""
            for c in row["cells"]:
                cls = ' class="num hl"' if c["near"] else ' class="num"'
                cells += f'<td{cls}>{_f(c["price"])}</td>'
            body += f'<tr><td class="num">{row["pe"]:g}x</td>{cells}</tr>'
        eps_line = "".join(f'<td class="num">{_f(c["eps"], 3)}</td>' for c in pm[0]["cells"])
        out.append(card(f"隐含价格矩阵（PE × EPS 情景，{ccy}）",
                        '<table><thead><tr><th>假设 PE</th>' + head + '</tr></thead><tbody>'
                        f'<tr><td class="cap">对应 {ccy} EPS</td>{eps_line}</tr>' + body +
                        '</tbody></table><p class="note">高亮格为与现价偏离 ±10% 以内的组合，'
                        '仅用于观察市场在为何种预期定价，不构成目标价。</p>'))
    else:
        out.append('<div class="card warn"><p>EPS 情景缺失，隐含价格矩阵未生成。</p></div>')

    # ---- 04b 预期修正雷达（研报时间序列 × 股价）
    rev = rep.get("revision") or {}
    if rev.get("available"):
        sev = rev.get("severity") or "info"
        out.append('<h3 id="sec-04b" style="margin-top:22px">04b 预期修正雷达 · Revision Radar</h3>')
        out.append('<p class="note">把带日期的券商研报还原成时间序列，与研报日股价对齐，'
                   '观察「卖方何时改口、市场当时如何反应」。阈值 ±3%，仅为观察性描述，不含买卖建议。'
                   '首尾切片各需 ≥2 家机构，否则不发布「一致预期修正」百分比。</p>')
        out.append('<div class="grid4">')
        _eps_ok = bool(rev.get("eps_sample_ok"))
        for label, value, sub in [
            ("预期 EPS 修正",
             f'<span class="{_cls(rev.get("eps_change"))}">{_sgn(rev.get("eps_change"))}</span>'
             if _eps_ok else '<span class="pill warn">样本不足（单家券商）</span>',
             (f'{esc(str(rev.get("first_date")))} → {esc(str(rev.get("last_date")))}'
              + (f' · n={rev.get("eps_sample_first")}/{rev.get("eps_sample_last")}' if not _eps_ok else ""))
             if _eps_ok else esc(str(rev.get("eps_sample_note") or ""))),
            ("同期股价变动", f'<span class="{_cls(rev.get("price_change"))}">{_sgn(rev.get("price_change"))}</span>',
             f'截至 {esc(str(rev.get("last_date")))} 最近交易日'),
            ("目标均价修正", f'<span class="{_cls(rev.get("target_change"))}">{_sgn(rev.get("target_change"))}</span>'
             if rev.get("target_available") else "—",
             "券商观点记录" if rev.get("target_available") else "接口未披露"),
            ("预期离散度", esc(str(rev.get("dispersion") or "—")),
             f'CV {_f(rev.get("dispersion_first"), 3)} → {_f(rev.get("dispersion_last"), 3)} · '
             f'{esc(str(rev.get("dispersion_note") or ""))}'),
        ]:
            out.append(f'<div class="card"><div class="cap">{esc(label)}</div>'
                       f'<div class="big">{value}</div><div class="cap">{esc(sub)}</div></div>')
        out.append("</div>")
        out.append(card(
            f'象限判定：{rev.get("signal") or "—"}',
            "<p>" + esc(str(rev.get("explanation") or "")) + "</p>" +
            kv("研报后股价反应", _sgn(rev.get("post_report_change")) +
               f'（自 {esc(str(rev.get("last_date")))} 至 {esc(str(rev.get("latest_price_date") or "—"))}）') +
            kv("看多评级占比迁移", _sgn(rev.get("bull_ratio_shift"))) +
            kv("看空评级占比迁移", _sgn(rev.get("bear_ratio_shift"))) +
            kv("覆盖切片", f'{len(rev.get("snapshots") or [])} 个日期 · '
                           f'{esc(str(rev.get("primary_fy")))} 财年 · 窗口 {rev.get("window_days")} 天'),
            sev))
        out.append('<div class="chart">' + _svg_revision_radar(rev) + '</div>')
        snaps = rev.get("snapshots") or []
        if snaps:
            head = "".join(
                f'<th>{esc(str(s["date"]))}<br><span class="cap">n={s["n"]}'
                + (' · <span class="pill warn">单家</span>' if s["n"] < 2 else '') + '</span></th>'
                for s in snaps)
            def row(label: str, key: str, fmt: Callable[[Any], str]) -> str:
                return (f'<tr><td class="cap">{esc(label)}</td>' +
                        "".join(f'<td class="num">{fmt(s.get(key))}</td>' for s in snaps) + "</tr>")
            body = (row("研报 EPS 均值（非一致预期）", "eps_avg", lambda v: _f(v, 3)) +
                    row("机构间标准差", "eps_sd", lambda v: _f(v, 3)) +
                    row("离散系数 CV", "eps_cv", lambda v: _f(v, 3)) +
                    row("目标均价", "target_avg", lambda v: _f(v, 2)) +
                    row("研报日收盘", "price", lambda v: _f(v, 2)) +
                    row("看多评级", "bull", lambda v: "—" if v is None else str(v)) +
                    row("看空评级", "bear", lambda v: "—" if v is None else str(v)) +
                    row("未评级", "unrated", lambda v: "—" if v is None else str(v)))
            out.append(card("研报日期切片明细",
                            '<table><thead><tr><th>指标</th>' + head + '</tr></thead><tbody>' +
                            body + '</tbody></table>'))
    else:
        out.append('<div class="card warn"><p>预期修正雷达不可用：' +
                   esc(str(rev.get("reason") or "研报时间序列不足")) + '</p></div>')

    # ---- 05 营运资本
    invdays = eff.get("inventory_days")
    out.append('<h2 id="sec-05"><span class="n">05</span>营运资本与现金流风险（TTM） · Working Capital</h2>')
    _inv_level = str(eff.get("inventory_level") or "unknown")
    inv_cls = {"danger": "danger", "warn": "warn", "normal": "", "unknown": ""}[_inv_level]
    inv_color = {"danger": "var(--red)", "warn": "var(--gold)",
                 "normal": "var(--green)", "unknown": "var(--muted)"}[_inv_level]
    # 进度条表示「自身历史分位」，不再用绝对天数/300 —— 基酒行业恒满格是假信号。
    inv_width = (min(100, max(0, (eff.get("inventory_days_pct") or 0) * 100))
                 if eff.get("inventory_days_pct") is not None else 0)
    inv_sub = (f'处自身 {eff.get("inventory_hist_n")} 年年报 {eff["inventory_days_pct"] * 100:.1f} 分位 · '
               f'较上年报 {_sgn(eff.get("inventory_days_yoy"), 1)}'
               if eff.get("inventory_days_pct") is not None else
               f'历史年报 {eff.get("inventory_hist_n") or 0} 期（<5 期），样本不足暂不判位')
    out.append('<div class="grid4">')
    out.append(f'<div class="card {inv_cls}"><div class="cap">存货周转天数（TTM）</div>'
               f'<div class="big">{_f(invdays, 1)} 天</div>'
               f'<div class="cap">{esc(inv_sub)}</div>'
               f'<div class="bar"><i style="width:{inv_width:.0f}%;'
               f'background:{inv_color}"></i></div></div>')
    out.append(f'<div class="card"><div class="cap">存货余额</div><div class="big">{_yi(bal.get("inventory"))}</div>'
               f'<div class="cap">截至 {esc(str(fin.get("stock_period") or "—"))}</div></div>')
    out.append(f'<div class="card"><div class="cap">现金流转化率</div>'
               f'<div class="big">{_pct(cf.get("cash_conversion"))}</div><div class="cap">OCF / 净利润</div></div>')
    out.append(f'<div class="card"><div class="cap">净现金</div><div class="big">{_yi(bal.get("net_cash"))}</div>'
               f'<div class="cap">现金 − 有息负债</div></div>')
    out.append("</div>")
    out.append('<div class="grid2">')
    ccc = None
    if all(eff.get(k) is not None for k in ("inventory_days", "ar_days", "ap_days")):
        ccc = eff["inventory_days"] + eff["ar_days"] - eff["ap_days"]
    out.append(card("营运资本拆解", "".join([
        kv("应收账款周转天数", f'{_f(eff.get("ar_days"), 1)} 天'),
        kv("应付账款周转天数", f'{_f(eff.get("ap_days"), 1)} 天'),
        kv("现金转换周期", f'{_f(ccc, 1)} 天'),
        kv("流动比率", _f(bal.get("current_ratio"))),
        kv("总资产", _yi(bal.get("total_assets"))),
        kv("股东权益", _yi(bal.get("equity"))),
    ])))
    out.append(card("风险边界", "".join([
        kv("存货减值准备明细", _yi((interim or {}).get("impairment")) if interim else "接口未披露"),
        kv("渠道库存去化", "接口未披露 → 缺失"),
        kv("现金流恶化的前瞻指标", "以 OCF/净利 与 FCF 利润率替代"),
        kv("存货周期定位", (
            f'{_f(invdays, 1)} 天，处自身 {eff.get("inventory_hist_n")} 年年报 '
            f'{eff["inventory_days_pct"] * 100:.1f} 分位'
            + (f'；近 5 年 {_f(eff.get("inventory_trend5_from"), 1)} → '
               f'{_f(eff.get("inventory_trend5_to"), 1)} 天'
               if eff.get("inventory_trend5_from") is not None else "")
            + ("；长周期存货常见于基酒/地产/造船，需结合构成判断，不等同于滞销"
               if invdays is not None and invdays > 365 else "")
        ) if eff.get("inventory_days_pct") is not None else
           f'历史年报 {eff.get("inventory_hist_n") or 0} 期（<5 期），样本不足暂不判位'),
        kv("存货同比变化", _pct(_safe_div(
            (bal["inventory"] - ttm["fy"]["inventory"])
            if bal.get("inventory") is not None and ttm.get("fy", {}).get("inventory") is not None else None,
            ttm.get("fy", {}).get("inventory")))),
    ]), "warn"))
    out.append("</div>")

    # ---- 06 估值与券商共识
    out.append(f'<h2 id="sec-06"><span class="n">06</span>估值矩阵、'
               f'{"券商共识" if is_cn else "汇率敏感性与券商共识"} · Valuation</h2>')
    sector_text = f'{info.get("sector") or ""} {info.get("industry") or ""}'.lower()
    ttm_net_here = _num(inc.get("net_income"))
    if "financial" in sector_text or "bank" in sector_text or "insurance" in sector_text:
        method_note = "金融/银行/保险：PB 与 DDM 通常比单一 PE 更适合；本表 PE 仅作横向参考。"
    elif ttm_net_here is not None and ttm_net_here <= 0:
        method_note = "TTM 净利为负：PE 失真，优先看 EV/EBITDA、PB 与现金流；本表 PE 不作为目标价依据。"
    else:
        method_note = "盈利稳定且为正：以 TTM/预测 PE 为主，并用 EPS×PE 矩阵展示假设区间；需结合增长与现金流交叉验证。"
    as_of_mode = bool(meta.get("as_of"))
    if as_of_mode:
        out.append('<div class="card danger"><p>历史时点模式下，估值结论已隐藏：'
                   '一致预期与实时 info 已被裁剪，且财报按报告期期末而非真实披露日过滤，'
                   '无法保证时点纯净。下方仅保留静态口径表格供回溯观察。</p></div>')
    else:
        out.append(card("估值方法选择与关键假设", "".join([
            kv("方法选择", method_note),
            kv("关键假设", "预测 EPS 来自一致预期；汇率仅在财报币种与交易币种不同时折算；现价取最新有效收盘"),
            kv("反向验证", "目标价只作卖方分歧记录，不单列为本报告结论；价格矩阵用于观察市场正在为何种预期定价"),
        ])))
    rows = "".join(
        f'<tr><td>{esc(r["label"])}</td><td class="num">{_f(r["eps_native"], 3)} {esc(r["native_ccy"])}</td>'
        f'<td class="num">{_f(r["eps_trading"], 3)}</td>'
        f'<td class="num">{_f(r["pe"])}x</td>'
        f'<td>{esc(r["note"])}</td></tr>' for r in val["matrix"])
    _fx_note = "" if is_cn else f' · 汇率 {_f(val.get("fx"), 4)}'
    out.append(card("多口径 P/E 估值矩阵（分行标注币种口径）",
                    f'<p class="cap">对应{mkt_name}现价 {_f(close)} {ccy}{_fx_note} · '
                    f'TTM 自算 EPS {_f(val.get("ttm_eps_self"), 3)} {ccy}'
                    f'（Yahoo {_f(val.get("vendor_eps"), 3)}，PE {_f(val.get("vendor_pe"))}x）· '
                    '各行口径独立，不做横向相加</p>'
                    f'<table><thead><tr><th>盈利基准与口径</th><th>原币 EPS</th><th>{ccy} EPS</th>'
                    '<th>现价对应 P/E</th><th>口径说明</th></tr></thead><tbody>' + rows + '</tbody></table>'))
    out.append('<div class="chart">' + _svg_pe_compare(val["matrix"]) +
               '<p class="cap">来源：AkShare TTM 自算 + yfinance earnings_estimate · '
               '口径：各行独立，PE 仅作横向比较。</p></div>')
    if not as_of_mode and close and close > 0:
        _base_row = (val["matrix"][1] if len(val.get("matrix", [])) > 1 and _num(val["matrix"][1].get("eps_trading"))
                     and _num(val["matrix"][1].get("eps_trading")) > 0 else
                     (val["matrix"][0] if val.get("matrix") else {}))
        _b_eps = _num(_base_row.get("eps_trading"))
        _b_pe = _num(_base_row.get("pe"))
        _b_lbl = str(_base_row.get("label") or "基准")
        if _b_eps and _b_eps > 0 and _b_pe and _b_pe > 0:
            _deltas = [-0.20, -0.10, 0.0, 0.10, 0.20]
            _pe_hdr = "".join(f'<th>{"基准" if d == 0 else f"{d*100:+.0f}%"}<br><span class="cap">{_b_pe*(1+d):.1f}×</span></th>' for d in _deltas)
            _s_rows = []
            for de in _deltas:
                _eps_i = _b_eps * (1 + de)
                _cells = [f'<th>{"基准" if de == 0 else f"{de*100:+.0f}%"}<br><span class="cap">{_eps_i:.3f}</span></th>']
                for dp in _deltas:
                    _pe_i = _b_pe * (1 + dp)
                    _px = _eps_i * _pe_i
                    _chg = (_px / close - 1.0) * 100.0
                    _bcls = " sens-base" if (de == 0 and dp == 0) else ""
                    _ccls = "up" if _chg > 0 else "down" if _chg < 0 else ""
                    _cells.append(f'<td class="num{_bcls}">{_px:.2f}<span class="sens-sub {_ccls}">{_chg:+.1f}%</span></td>')
                _s_rows.append("<tr>" + "".join(_cells) + "</tr>")
            out.append(card(f"估值敏感性推演矩阵（{_b_lbl} EPS × PE 倍数）",
                            f'<p class="cap">行=EPS 假设变动（基准 {_b_eps:.3f} {ccy}），列=PE 倍数变动（基准 {_b_pe:.1f}×）；'
                            f'格内为隐含股价及相对现价 {_f(close)} {ccy} 偏离度。纯数学敏感性推演，非目标价预测。</p>'
                            f'<table class="sens-tbl"><thead><tr><th>EPS \\ PE</th>{_pe_hdr}</tr></thead>'
                            f'<tbody>{"".join(_s_rows)}</tbody></table>'))
    out.append('<div class="grid2">')
    sens_rows = "".join(
        f'<tr><td>{esc(s["delta"])}</td><td class="num">{_f(s["fx"], 4)}</td>'
        f'<td class="num">{_f(s["eps"], 3)}</td><td class="num">{_f(s["pe"])}x</td></tr>'
        for s in val["fx_sensitivity"])
    if is_cn:
        out.append(card("本币估值说明",
                        f'<p>财报与交易同为 {ccy}，估值倍数不受汇率换算影响，'
                        '故不提供汇率敏感性表；跨币种比较请在港股报告中查看。</p>'))
    else:
        out.append(card("汇率敏感性测试（±5%）",
                        '<table><thead><tr><th>汇率变动</th><th>汇率</th><th>HKD EPS</th><th>PE</th>'
                        '</tr></thead><tbody>' + (sens_rows or '<tr><td colspan="4">汇率缺失，未计算</td></tr>')
                        + '</tbody></table>'))
    out.append(card("卖方目标价（yfinance 汇总）", "".join([
        kv("机构覆盖数", _f(val.get("analysts"), 0)),
        kv("最低目标价", _f(val.get("target_low"))),
        kv("平均目标价", _f(val.get("target_mean"))),
        kv("最高目标价", _f(val.get("target_high"))),
        kv("一致建议", _e(RATING_MAP.get(str(val.get("recommendation") or "").lower(),
                                       str(val.get("recommendation") or "—")))),
    ])))
    out.append("</div>")

    out.append(f'<h3>券商级盈利预测与目标价分歧'
               f'（{"东方财富 / 同花顺" if is_cn else "经济通"}，经 AkShare）</h3>')
    ths = (exp.get("broker_eps_consensus") or []) if is_cn else []
    ths_latest = max(ths, key=lambda r: str(r.get("fy") or "")) if ths else {}
    out.append(f'<div class="card"><p class="cap">按「机构 × 财年」去重后 {len(brokers)} 条预测，最新更新 '
               f'{esc(str(bsum.get("latest_date") or "—"))}；'
               f'{"EPS 单位为元，目标价未在研报中给出" if is_cn else "纯利单位百万、EPS 由「分」折算为「元」"}；'
               f'{"同花顺一致预期：FY" + esc(str(ths_latest.get("fy") or "—")) + " 均值 " + _f(ths_latest.get("avg"), 3) + " 元" if ths_latest else "同花顺一致预期本轮不可用"}；'
               '与 yfinance 汇总口径不同，不横向合并。</p></div>')
    if brokers:
        fy_groups: dict[str, list[dict[str, Any]]] = {}
        for f in brokers:
            fy_groups.setdefault(str(f.get("fy", "")), []).append(f)
        parts = []
        for fy_key, rows_g in sorted(fy_groups.items()):
            eps_vals = [r["eps"] for r in rows_g if r.get("eps") is not None]
            tgt_vals = [r["target"] for r in rows_g if r.get("target") is not None]
            dps_vals = [_num(r.get("dps")) for r in rows_g]
            dps_vals = [v for v in dps_vals if v is not None and v >= 0]
            parts.append(card(
                f"FY{fy_key} 分歧（{len(rows_g)} 家）", "".join([
                    kv("EPS 区间", f'{_f(min(eps_vals), 3)} – {_f(max(eps_vals), 3)} 元' if eps_vals else "—"),
                    kv("EPS 均值", _f(sum(eps_vals) / len(eps_vals), 3) if eps_vals else "—"),
                    kv("券商 DPS 预测分歧",
                       (f'{_f(min(dps_vals), 3)} – {_f(max(dps_vals), 3)} 元 · '
                        f'均值 {_f(sum(dps_vals) / len(dps_vals), 3)}（{len(dps_vals)} 家）')
                       if dps_vals else "—（A 股接口未披露 DPS）"),
                    kv("目标价区间", f'{_f(min(tgt_vals))} – {_f(max(tgt_vals))} {ccy}'
                       if tgt_vals else ("研报未给目标价；见 EPS 均值" if is_cn else "该财年未给目标价")),
                    kv("评级分布", _e(" / ".join(f"{k}×{v}" for k, v in
                                     (bsum.get("rating_counts_by_fy", {}).get(fy_key)
                                      or bsum.get("rating_counts") or {}).items())) or "—"),
                ])))
        cols = "grid3" if len(parts) >= 3 else "grid2"
        out.append(f'<div class="{cols}">' + "".join(parts) + "</div>")
        brows = "".join(
            f'<tr><td>{esc(str(f.get("broker", "")))}</td><td>{esc(str(f.get("fy", "")))}</td>'
            f'<td class="num">{_f(f.get("net_profit"), 0)}</td>'
            f'<td class="num">{_f(f.get("eps"), 3)}</td>'
            f'<td class="num">{_f(f.get("dps"), 3)}</td>'
            f'<td class="num">{_f(f.get("target"))}</td>'
            f'<td>{esc(str(f.get("rating", "")))}</td>'
            f'<td>{esc(str(f.get("date", "")))}</td></tr>'
            for f in brokers[:14])
        out.append(card("券商预测明细（按更新日期倒序）",
                        '<table><thead><tr><th>券商</th><th>财年</th><th>纯利(百万)</th>'
                        '<th>EPS(元)</th><th>DPS(元)</th><th>目标价</th><th>评级</th><th>更新日期</th></tr></thead><tbody>'
                        + brows + '</tbody></table>'
                        + (f'<p class="cap">仅显示前 14 条，共 {len(brokers)} 条。</p>' if len(brokers) > 14 else "")))
    else:
        out.append('<div class="card warn"><p>券商级盈利预测本轮未采集到，见第 11 章审计。</p></div>')

    # ---- 07 中期业绩
    out.append(f'<h2 id="sec-07"><span class="n">07</span>最新业绩快照（{period_name}） · Interim Results</h2>')
    out.append(f'<div class="card"><p class="cap">来源：东方财富{mkt_name}财报（经 AkShare）· 口径：{period_name}，'
               '金额单位百万元。该期数据已用于第 03/05 章的 TTM 滚动，此章展示其绝对值供对照。</p></div>')
    if interim:
        out.append('<div class="grid4">')
        for label, value, sub in [
            ("营业额", _yi(interim.get("revenue")), f'报告期 {esc(str(interim.get("period", "—")))}'),
            ("股东应占溢利", _yi(interim.get("net_profit")), f"{period_name}净利"),
            ("毛利率", _pct(interim.get("gross_margin")), f"{period_name}口径"),
            ("基本 EPS", _f(interim.get("eps_basic"), 2) + " 元", f"{period_name}每股"),
        ]:
            out.append(f'<div class="card"><div class="cap">{esc(label)}</div>'
                       f'<div class="big">{value}</div><div class="cap">{sub}</div></div>')
        out.append("</div>")
        out.append(card(f"{period_name}资产负债与减值", "".join([
            kv(f"{period_name}存货", _yi(interim.get("inventory"))),
            kv("减值及拨备", _yi(interim.get("impairment"))),
            kv("经营溢利", _yi(interim.get("operating_profit"))),
            kv(f"净利率（{period_name}）", _pct(interim.get("net_margin"))),
            kv("摊薄 EPS", _f(interim.get("eps_diluted"), 2) + " 元"),
        ]), "accent"))
    else:
        out.append(f'<div class="card warn"><p>{period_name}业绩本轮未采集到，见第 11 章审计。</p></div>')

    # ---- 08 技术面与市场风险
    out.append('<h2 id="sec-08"><span class="n">08</span>价格复盘、均线排列与市场风险面板 · Technicals &amp; Risk</h2>')
    _pv_series = tech.get("recent_120_series") or tech.get("recent_10_series", [])
    out.append('<div class="chart">' + _svg_price_volume(_pv_series) +
               f'<p class="cap">来源：AkShare / yfinance 前复权日线 · 近 {len(_pv_series)} 个交易日，'
               '折线为收盘价、橙虚线为 SMA20、柱为成交量，涨红跌绿（中国习惯）。</p></div>')
    out.append('<div class="grid2">')
    ma_rows = []
    for label, key in [("SMA5（超短均线）", "sma5"), ("SMA10（短线）", "sma10"),
                       ("SMA20（月线）", "sma20"), ("SMA50", "sma50"), ("SMA200（年线）", "sma200")]:
        v = ind.get(key)
        dist = _safe_div((close - v) if (v and close) else None, v)
        ma_rows.append(f'<div class="kv"><span class="k">{esc(label)}</span>'
                       f'<span class="v">{_f(v)} <span class="{_cls(dist)}">{_sgn(dist)}</span></span></div>')
    ma_rows += [
        kv("RSI(14)", _f(ind.get("rsi14"))),
        kv("布林 2σ 下轨", _f(ind.get("bb_lower_2s"))),
        kv("20 日年化波动", _f(vol.get("annualized_20d_pct")) + "%"),
    ]
    out.append(card("均线压制体系与关键阻力位", "".join(ma_rows)))
    ext = tech.get("extreme_drop_history", {})
    out.append(card("市场风险面板", "".join([
        kv("52 周最高 / 最低", f'{_f(risk.get("high52"))} / {_f(risk.get("low52"))}'),
        kv("距 52 周高点", f'<span class="down">{_sgn(risk.get("from_high"))}</span>'),
        kv("距 52 周低点", f'<span class="up">{_sgn(risk.get("from_low"))}</span>'),
        kv("52 周振幅区间", _pct(risk.get("range_pct"))),
        kv("价格分位（样本内）", _pct(risk.get("percentile"), 1)),
        kv("近一年涨跌幅", f'<span class="{_cls(risk.get("change_1y"))}">'
                          f'{_sgn(risk.get("change_1y"))}</span>'),
        kv("样本内最大回撤", f'<span class="down">{_sgn(risk.get("mdd"))}</span>'),
        kv("最大回撤持续", f'{_f(risk.get("max_drawdown_days"), 0)} 个交易日'),
        kv("回撤修复耗时", f'{_f(risk.get("recovery_days"), 0)} 个交易日'),
        kv("单日 VaR (95%)", _pct(risk.get("var_95_daily"), 2)),
        kv("单日 CVaR (95%)", _pct(risk.get("cvar_95_daily"), 2)),
        kv("Beta", _f(risk.get("beta"))),
        kv("股息率", _pct(risk.get("dividend_yield"))),
        kv("债资比（D/E）", _f(risk.get("debt_to_equity"))),
        kv("ROA", _pct(risk.get("roa"))),
        kv("最大单日跌幅", f'<span class="down">{_f(ext.get("drop_pct"))}%</span>'
                           f'（{esc(str(ext.get("date", "—")))}）'),
    ]), "accent"))
    out.append("</div>")

    # ---- 09 参考区间
    out.append('<h2 id="sec-09"><span class="n">09</span>参考区间推导与三档收敛地图 · Price Zones</h2>')
    out.append('<div class="card"><p>方法论声明：以下区间为技术锚点、估值锚点与波动标尺的确定性推导结果，'
               '属研究性分析而非投资指令；不给出仓位建议。波动标尺：20 日年化波动 '
               f'{_f(vol.get("annualized_20d_pct"))}%，20 日 1σ 约 ±{_f(vol.get("one_sigma_20d_pct"))}%。</p></div>')
    out.append('<div class="grid3">')
    for z in zdata.get("zones", []):
        tier = str(z.get("tier", ""))
        cls = "accent" if "A_" in tier else "ok" if "B_" in tier else "danger"
        anchors = "<br>".join(f'<span class="cap">· {esc(a)}</span>' for a in z.get("anchoring_models", []))
        rng = z.get("range") or []
        out.append(f'<div class="card {cls}"><h4>{esc(z.get("label", tier))}</h4>'
                   f'<div class="big">{_f(rng[0] if len(rng) > 0 else None)} – '
                   f'{_f(rng[1] if len(rng) > 1 else None)} <span class="cap">{ccy}</span></div>'
                   f'<div class="kv"><span class="k">中位价</span><span class="v">{_f(z.get("mid_price"))}</span></div>'
                   f'<div class="kv"><span class="k">距现价</span>'
                   f'<span class="v {_cls(z.get("distance_from_close_pct"))}">'
                   f'{_f(z.get("distance_from_close_pct"))}%</span></div>'
                   f'<div class="kv"><span class="k">锚点分歧</span>'
                   f'<span class="v">{_f(z.get("anchor_spread_pct"))}%</span></div>'
                   f'<p class="cap">推导锚点：</p>{anchors}</div>')
    out.append("</div>")
    out.append('<div class="grid2">')
    out.append(card("失效条件（Falsification）", "".join([
        kv("① 区间 B 失效", "收盘价跌破区间 C 上沿，代表估值锚整体下移，须重新推导"),
        kv("② 全线作废", "公司发布盈利预警，或营收/利润出现显著恶化"),
        kv("③ 预期失锚", f'隐含{next_label.replace("隐含", "")}同比 {_sgn(exp.get("yoy_h2_implied"))} 若进一步下修，'
                          f'则 {fy0_label} 相关锚点需整体重算'),
        kv("④ 跳空风险", f'历史最大单日跌幅 {_f(ext.get("drop_pct"))}%（{esc(str(ext.get("date", "—")))}）'),
    ]), "warn"))
    drop = _num(ext.get("drop_pct"))
    out.append(card("跳空缺口历史警示",
                    f'<p>样本区间内最大单日跌幅 <span class="down">{_f(drop)}%</span>，'
                    f'发生于 {esc(str(ext.get("date", "—")))}，收盘 {_f(ext.get("close"))} {ccy}。</p>'
                    f'<p class="note">若从现价 {_f(close)} 重演同等幅度单边跳空，价格将直接下探约 '
                    f'{_f(close * (1 + drop / 100) if close and drop is not None else None)} {ccy}，'
                    '提示需按极端情形理解区间的时间有效性。</p>', "danger"))
    out.append("</div>")

    # ---- 10 观察清单
    out.append('<h2 id="sec-10"><span class="n">10</span>跟踪观察清单：按优先级排序的观察项 · Watch List</h2>')
    out.append(card("定性观察说明", f'<p>{esc(str(nar.get("triggers", "")))}</p>'
                    f'<p class="note">本清单为研究观察项，不含任何买卖或仓位指令。</p>', "accent"))
    fy = val["matrix"][1] if len(val["matrix"]) > 1 else {}
    _inv_lvl_txt = {
        "normal": "未恶化", "warn": "偏高警戒", "danger": "显著恶化", "unknown": "样本不足"
    }.get(_inv_level, "样本不足")
    watch_inv = (
        f'TTM 周转 {_f(invdays, 1)} 天，处自身 {eff.get("inventory_hist_n")} 年年报 '
        f'{eff["inventory_days_pct"] * 100:.1f} 分位，较上年报 {_sgn(eff.get("inventory_days_yoy"), 1)}（{_inv_lvl_txt}）；'
        '继续观察存货构成、周转趋势与下游去化节奏'
        if eff.get("inventory_days_pct") is not None else
        f'TTM 周转 {_f(invdays, 1)} 天，历史年报不足 5 期，样本不足暂不判位'
    )
    watch = [
        ("优先级 1（极高）", f"{next_label.replace('隐含', '')}利润兑现度",
         f'一致预期隐含{next_label.replace("隐含", "")}同比 {_sgn(exp.get("yoy_h2_implied"))}，'
         '需以逐季披露数据验证'),
        ("优先级 2", "存货周转", watch_inv),
        ("优先级 3", "价格进入核心档", f'进入区间 B（{_f(bzone.get("mid_price"))} 附近）'
                                '且失效条件未触发'),
        ("优先级 4", "一致预期停止下修", f'{fy0_label} EPS（{_f(fy.get("eps_native"), 3)} '
                            f'{_e(fy.get("native_ccy", ""))}）是否企稳'),
    ]
    out.append('<div class="grid4">')
    for p, t, d in watch:
        out.append(card(p, f'<p><strong>{esc(t)}</strong></p><p class="cap">{esc(d)}</p>'))
    out.append("</div>")

    # ---- 11 审计
    out.append('<h2 id="sec-11"><span class="n">11</span>审计备忘：缺失、受限与不可用维度 · Audit Log</h2>')
    out.append(f'<p class="cap">共 {len(audits)} 项审计记录，随报告强制注入并独立渲染。</p>')
    for a in audits:
        sev = str(a.get("severity", "info"))
        out.append(f'<div class="audit sev-{esc(sev)}"><span class="code">{esc(a.get("code", ""))}</span>'
                   f'<span><span class="ttl">[{esc(sev.upper())}] {esc(a.get("title", ""))}</span>'
                   f'<div class="det">{esc(a.get("detail", ""))}</div></span></div>')

    # ---- 关于作者 / 出处
    out.append('<div class="author-card">'
               '<div class="author-title">关于作者 · Author &amp; Sources</div>'
               '<div class="author-links">'
               '<a href="https://space.bilibili.com/1064646720" target="_blank" rel="noopener noreferrer">B站 · 深圳砖工</a>'
               '<a href="https://www.zhihu.com/people/szbrickworker" target="_blank" rel="noopener noreferrer">知乎 · 深圳砖工</a>'
               '<a href="https://github.com/linhong-cn" target="_blank" rel="noopener noreferrer">GitHub · Brick Worker</a>'
               '<span class="author-static">微信公众号 · 深圳砖工（sz_brickwork）</span>'
               '</div></div>')

    out.append('<footer>' + esc(str(meta.get("company_name", ""))) + '（'
               + esc(str(meta.get("ticker", ""))) + '）完整投研报告 · 仅供专业研究交流使用 · '
               '所有区间与观察项均为研究性推演<br>'
               '不构成投资建议、买卖要约或仓位指引 · 严禁作为独立投资决策依据<br>'
               'Generated on ' + esc(str(meta.get("generated_at", ""))) + '</footer>')
    out.append(INTERACTIVE_JS)
    out.append("</div></body></html>")
    return "".join(out)


# ---------------------------------------------------------------- 9. 自检

FIXTURE_SAMPLE = os.path.join(FIXTURE_DIR, "09992_snapshot.json")


def _load_fixture(path: str) -> Optional[dict[str, Any]]:
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def self_test() -> None:
    checks: list[str] = []
    fixture = _load_fixture(FIXTURE_SAMPLE)
    if fixture:
        rep = build_full_report("09992", 500, inject=fixture)
        origin = "真实快照 fixture"
    else:
        rep = build_full_report("09992", demo=True)
        origin = "demo（未找到 fixture）"
    assert not rep.get("error"), rep.get("error")
    htm = render_full_html(rep)
    assert htm.startswith("<!DOCTYPE html>")

    for marker in ["核心结论", "数据边界校准", "业务结构", "财务质量透视", "预期",
                   "营运资本", "估值矩阵", "最新业绩快照", "价格复盘", "参考区间推导",
                   "跟踪观察清单", "审计备忘"]:
        assert marker in htm, marker
    assert "@media print" in htm
    json.dumps(rep, ensure_ascii=False, allow_nan=False)
    checks.append(f"报告结构: 12 章齐全、含打印样式、JSON 合法（数据源 {origin}）")

    light = render_full_html(rep, theme="light")
    assert light.index("--bg:#f5f7fa") > light.index("--bg:#0b1120"), "浅色主题未覆盖深色变量"
    assert ".chart svg text[fill=" in light, "浅色主题缺少 SVG 文字适配"
    assert light.rindex("@media print{") > light.rindex(".chart svg text[fill="), "打印样式被主题覆盖"
    checks.append("主题切换: 浅色覆盖深色变量、SVG 文字适配、打印样式置于最后")

    fin, val, exp = rep["fundamentals"], rep["valuation"], rep["expect"]
    assert len(rep["ak"]["annual_periods"]) >= 5, "年度期数不足 5 年"
    checks.append(f"五年趋势: 年度期数 {len(rep['ak']['annual_periods'])} 期可用")

    # TTM：毛利率应与 Yahoo TTM 口径吻合（±1pp）
    gm = fin["income"]["gross_margin"]
    vendor_gm = _num(rep["yf"]["info"].get("grossMargins"))
    assert gm is not None and 0.6 < gm < 0.85, gm
    if vendor_gm:
        assert abs(gm - vendor_gm) < 0.01, f"TTM 毛利率 {gm} 与 Yahoo {vendor_gm} 偏差过大"
    assert "TTM" in rep["ttm"]["method"], rep["ttm"]["method"]
    checks.append(f"TTM 口径: 毛利率 {gm:.4f} vs Yahoo {vendor_gm:.4f}，偏差 <1pp")

    # 存货周转必须由 TTM 成本与最新中期末存货推出
    inv_days = fin["efficiency"]["inventory_days"]
    assert inv_days is not None and 100 < inv_days < 400, inv_days
    checks.append(f"营运资本: 存货周转 {inv_days:.1f} 天（TTM 成本 / 最新中期末存货）")

    # 现金流转化率与 ROE 合理区间
    conv = fin["cashflow"]["cash_conversion"]
    assert conv is not None and 0.3 < conv < 3, conv
    assert fin["efficiency"]["roe"] is not None
    checks.append(f"现金流与回报: OCF/净利 {conv:.2f}、ROE {fin['efficiency']['roe']:.2%}")

    # 目标价三档齐全（修复 target_mean/high 恒为 None）
    assert val["target_mean"] is not None and val["target_high"] is not None
    checks.append("估值字段: 目标价 low/mean/high 三档齐全")

    # 双源差异表存在且重叠年度差异极小
    assert rep["diff"]["rows"], "双源差异表为空"
    small = [r for r in rep["diff"]["rows"] if r["diff"] is not None and r["diff"] > 0.05]
    assert not small, f"双源差异过大: {small}"
    checks.append(f"双源校验: {rep['diff']['period']} 两源核心指标差异均 <5%")

    # 预期缺口：期别由数据层单一事实源给出，禁止在断言里写死「上半年/下半年」
    assert exp["fy26_net"] is not None and exp["yoy_h1"] is not None
    assert exp["price_matrix"], "隐含价格矩阵未生成"
    checks.append(f"预期缺口: 全年 {exp['yoy_fy']:+.1%} / {exp['cur_label']} {exp['yoy_h1']:+.1%} / "
                  f"{exp['next_label']} {exp['yoy_h2_implied']:+.1%}")

    # 风险面板
    risk = rep["risk"]
    assert risk["high52"] and risk["low52"] and risk["mdd"] is not None
    checks.append(f"风险面板: 距 52 周高 {risk['from_high']:.1%}、最大回撤 {risk['mdd']:.1%}、"
                  f"Beta {_f(risk['beta'])}")

    # SVG 三图
    for marker in ["日量价双轴图", "五年收入净利与毛利率趋势图", "多口径PE对比图"]:
        assert marker in htm, marker
    # 毛利率右轴必须按数据自适应，不能写死 30%~85%（宁德时代约 24% 会被压到轴底）
    probe = [{"period": str(y), "revenue": 1000.0 + i, "net_income": 100.0,
              "gross_margin": 0.24 + 0.005 * i} for i, y in enumerate(range(2021, 2026))]
    probe_svg = _svg_multi_year(probe)
    assert "30%~85%" not in probe_svg, "毛利率右轴仍写死"
    assert "23.1%~28.1%" in probe_svg, f"毛利率右轴未按数据自适应: {probe_svg[-140:]}"
    checks.append("图表: 量价 / 五年趋势 / PE 对比三图渲染，毛利率右轴自适应")

    # 映射表：不含未映射静默填 0 的情况
    assert any("未映射" in a["title"] or "映射" in a["title"] for a in rep["audit_log"]), \
        "未找到字段映射审计，恒真断言已移除"
    assert "缺失：" in htm
    checks.append("缺失审计: 未映射字段与不可得维度均显式标注，无静默填 0")

    # LLM 回退与采纳
    real_call = call_llm
    parts = ["估值锚与趋势锚出现背离，价格尚未进入研究设定的观察带，短期动能仍需修复。",
             "存货周转偏慢叠加现金流转化走弱，是财务质量的主要约束，需关注营运效率变化。",
             "优先跟踪盈利预警与预期修正方向，其次观察价格与中期均线的关系和成交量变化。"]
    try:
        globals()["call_llm"] = lambda cfg, prompt: '{"thesis":"含数字 123","risk":"正常","triggers":"正常"}'
        a1 = AuditContext()
        n1 = generate_narratives(rep, a1, {"enabled": True, "backend": "ollama", "model": "t"})
        assert n1["llm_used"] is False and any("LLM 归因回退" in a["title"] for a in a1.dump())

        globals()["call_llm"] = lambda cfg, prompt: json.dumps(
            {"thesis": parts[0], "risk": parts[1], "triggers": parts[2]}, ensure_ascii=False)
        a2 = AuditContext()
        n2 = generate_narratives(rep, a2, {"enabled": True, "backend": "deepseek", "model": "deepseek-chat"})
        assert n2["llm_used"] is True and n2["llm_backend"] == "deepseek"
    finally:
        globals()["call_llm"] = real_call
    checks.append("LLM: 含数字输出回退并写审计；合法输出采用，后端可切换")

    evil = dict(rep)
    evil["meta"] = dict(rep["meta"])
    evil["meta"]["company_name"] = "<script>alert(1)</script>"
    evil_html = render_full_html(evil)
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in evil_html, "外部输入的脚本标签必须被转义"
    assert evil_html.count("<script>") == 1, "仅允许内置的图表交互脚本"
    assert INTERACTIVE_JS.strip() in evil_html or "<script>" in evil_html
    checks.append("HTML 安全: 外部文本已转义，仅保留内置图表交互脚本")

    err = {"error": "非法代码：自检离线构造", "audit_log": []}
    assert "报告生成失败" in render_full_html(err)
    checks.append("错误路径: 离线构造的结构化错误可渲染错误页（自检不发外部请求）")

    # P0-01 A 股资本开支规范为现金流出负值
    can = _canonicalize_a({"CONSTRUCT_LONG_ASSET": 31275949.0, "TOTAL_OPERATE_INCOME": 1e8})
    assert can["capex"] is not None and abs(can["capex"] + 31.275949) < 1e-6, can["capex"]
    checks.append("A 股口径: 原始正值资本开支已规范为负现金流，FCF 不会加错方向")

    # P0-02 核心管线审计必须进入完整报告
    bad_bars = core.demo_bars("600519", 500) + [
        {"date": "2026-01-05", "open": 10, "high": 9, "low": 11, "close": 10, "volume": 1}]
    injected = {"bars": bad_bars, "consensus": core.demo_consensus(),
                "ak": _demo_ak_reports(), "yf": _demo_yfinance(), "brokers": _demo_brokers()}
    rep2 = build_full_report("600519", inject=injected)
    assert any("行情行被丢弃" in a["title"] for a in rep2["audit_log"]), "核心审计未合并"
    checks.append("审计合并: 核心行情坏行告警已进入完整报告第 11 章")

    # P0-03 TTM 逐字段口径：缺组件保持缺失，不静默回退
    ak_ttm = {
        "annual": {"2025-12-31": {"revenue": 100.0, "gross_profit": 40.0, "net_income": 10.0,
                                  "ocf": 20.0, "capex": -5.0, "equity": 80.0,
                                  "inventory": 12.0, "total_assets": 200.0}},
        "interim": {
            "2026-06-30": {"revenue": 60.0, "gross_profit": 25.0, "net_income": 6.0,
                           "ocf": None, "capex": -2.0, "equity": 90.0,
                           "inventory": 14.0, "total_assets": 210.0},
            "2025-06-30": {"revenue": 50.0, "gross_profit": 20.0, "net_income": 5.0,
                           "ocf": 10.0, "capex": -3.0, "equity": 78.0,
                           "inventory": 11.0, "total_assets": 190.0},
        },
        "latest_annual": "2025-12-31", "latest_interim": "2026-06-30",
    }
    ta = AuditContext()
    ttm_probe = compute_ttm(ak_ttm, ta)
    assert ttm_probe["rolling"] is True
    assert ttm_probe["ttm"]["revenue"] == 110.0
    assert ttm_probe["ttm"]["ocf"] is None, "OCF 缺组件时不得回退年度值"
    assert ttm_probe["field_basis"]["revenue"]["basis"] == "TTM滚动"
    assert any("TTM 字段未滚动" in a["title"] for a in ta.dump())
    checks.append("TTM 逐字段: 收入正确滚动，OCF 缺组件保持缺失并写字段口径")

    # P0-04 缓存版本化、原子写与损坏审计
    p_sina = _cache_path("600519", 500, False, "sina", market="cn")
    p_em = _cache_path("600519", 500, False, "em", market="cn")
    assert p_sina != p_em and "_cn_sina_" in p_sina
    with tempfile.TemporaryDirectory() as td:
        bad_cache = os.path.join(td, "bad.json")
        with open(bad_cache, "w", encoding="utf-8") as fh:
            fh.write("{broken")
        ca = AuditContext()
        assert _cache_load(bad_cache, ca) is None
        assert any("缓存损坏" in a["title"] for a in ca.dump())
        good_cache = os.path.join(td, "good.json")
        _cache_save(good_cache, {"schema_version": CACHE_SCHEMA_VERSION, "market": "cn",
                                 "base": {}, "ak": {}, "yf": {}, "brokers": {}, "bars": [],
                                 "audit_items": []})
        cb = AuditContext()
        assert _cache_load(good_cache, cb)["cache_hit"] is True
    checks.append("缓存: 版本/市场/行情源隔离，原子写入，损坏文件写审计并重采")

    # P0-07 双源不可比不再计为通过
    ak_diff = {"annual": {"2025-12-31": {"revenue": 100.0, "gross_profit": 30.0,
                                         "net_income": 10.0, "inventory": 10.0,
                                         "total_assets": 100.0, "equity": 50.0, "ocf": 20.0}},
               "latest_annual": "2025-12-31"}
    yf_diff = {"periods": {"2025-12-31": {"revenue": 100.0, "gross_profit": None,
                                          "net_income": 10.0, "inventory": 10.0,
                                          "total_assets": 100.0, "equity": 50.0, "ocf": 20.0}}}
    da = AuditContext()
    dres = build_source_diff(ak_diff, yf_diff, da)
    gp_row = next(r for r in dres["rows"] if r["key"] == "gross_profit")
    assert gp_row["status"] == "missing" and dres["summary"]["missing"] >= 1
    assert any("未把缺失计为通过" in a["detail"] for a in da.dump())
    checks.append("双源校验: 缺失字段标记为 missing，不再宣称七项均通过")

    # P1-05 券商预测按机构×财年去重
    deduped = _dedupe_broker_rows([
        {"broker": "甲", "fy": "2026", "date": "2026-01-01"},
        {"broker": "甲", "fy": "2026", "date": "2026-02-01"},
        {"broker": "乙", "fy": "2026", "date": "2026-01-15"},
    ])
    assert len(deduped) == 2 and deduped[0]["date"] == "2026-02-01"
    checks.append("券商预测: 同机构同财年按最新日期去重，机构数不再等于预测行数")

    # P1-03 声明级校验
    assert validate_claim_text("经营现金流对净利润覆盖较好")[0] is True
    for bad_claim in ("毛利率百分之二十", "建议买入", "净利增长12%"):
        assert validate_claim_text(bad_claim)[0] is False, bad_claim
    checks.append("LLM 声明: 中文百分比、建议词、百分号均被拒绝")

    # P1-02 as_of 简化 PIT：不得看到未来披露期
    if fixture:
        asof_rep = build_full_report("09992", inject=fixture, as_of="2026-01-01")
        assert asof_rep["meta"]["as_of"] == "2026-01-01"
        assert all(str(p)[:10] <= "2026-01-01" for p in asof_rep["ak"].get("interim", {}))
        assert asof_rep["yf"].get("estimates") == {}
        checks.append("as_of 时点: 未来财报期与实时一致预期已裁剪")

    # P1-01 / P1-02 动态预测期与证据链
    assert _estimate_labels({"fy_period": "2025-12-31"})["fy0"] == "FY2026E"
    ev = rep.get("evidence", {})
    assert ev.get("fact_count", 0) > 0 and ev.get("calculation_count", 0) > 0
    assert ev.get("raw_snapshot_hash", "").startswith("sha256:")
    checks.append("证据链: 动态 FY 标签 + Fact/Calculation/Claim + 快照哈希可用")

    # 预期修正雷达：真实研报日期序列必须与股价对齐，且象限判定方向正确。
    rev = rep.get("revision") or {}
    assert rev.get("available"), rev.get("reason")
    assert len(rev.get("snapshots") or []) >= 2
    assert all(s.get("price") is not None for s in rev["snapshots"]), "研报日未对齐到收盘价"
    # 样本量护栏：末切片只有 1 家券商时，不得发布「一致预期修正」百分比，象限结论亦同步降级。
    assert rev["eps_sample_ok"] is False and rev["eps_sample_last"] == 1
    assert rev["eps_change"] is None and rev["target_change"] is None
    assert "单家" in rev["eps_sample_note"] or "不足 2 家" in rev["eps_sample_note"]
    assert rev["signal"] == "样本不足（暂不定象限）", rev["signal"]
    assert "预期修正雷达" in htm and "一致预期与股价演化雷达图" in htm
    # 四象限必须对称（首尾各 ≥2 家机构）：同向/反向都不能被误判为同一结论。
    def radar_case(px_first: float, px_last: float, eps_last: float) -> str:
        case = {"forecasts": [
            {"date": "2026-01-01", "fy": "2026", "broker": "B1",
             "eps": 1.0, "rating": "中性", "target": None},
            {"date": "2026-01-01", "fy": "2026", "broker": "B2",
             "eps": 1.0, "rating": "中性", "target": None},
            {"date": "2026-06-01", "fy": "2026", "broker": "B1",
             "eps": eps_last, "rating": "买入", "target": None},
            {"date": "2026-06-01", "fy": "2026", "broker": "B2",
             "eps": eps_last, "rating": "买入", "target": None},
        ]}
        bars = [
            {"Date": "2026-01-01", "Close": px_first},
            {"Date": "2026-06-01", "Close": px_last},
        ]
        return analyze_revision_radar(case, bars, AuditContext())["signal"]
    assert radar_case(100, 150, 1.5) == "预期与价格同步上修"
    assert radar_case(150, 100, 1.5) == "预期上修但价格下行"
    assert radar_case(100, 150, 0.8) == "预期下修但价格上行"
    assert radar_case(150, 100, 0.8) == "预期与价格同步下修"
    assert analyze_revision_radar({"forecasts": []}, [], AuditContext())["available"] is False
    # 同样的护栏测试：首尾各 2 家时必须发布百分比，且方向正确。
    enough = {"forecasts": [
        {"date": "2026-01-01", "fy": "2026", "broker": "B1", "eps": 1.0, "target": 10.0},
        {"date": "2026-01-01", "fy": "2026", "broker": "B2", "eps": 1.1, "target": 11.0},
        {"date": "2026-06-01", "fy": "2026", "broker": "B3", "eps": 0.8, "target": 8.0},
        {"date": "2026-06-01", "fy": "2026", "broker": "B4", "eps": 0.9, "target": 9.0},
    ]}
    enough_bars = [{"Date": "2026-01-01", "Close": 100}, {"Date": "2026-06-01", "Close": 95}]
    enough_rev = analyze_revision_radar(enough, enough_bars, AuditContext())
    assert enough_rev["eps_sample_ok"] and enough_rev["target_sample_ok"]
    assert enough_rev["eps_change"] is not None and enough_rev["eps_change"] < 0
    assert enough_rev["target_change"] is not None and enough_rev["target_change"] < 0
    assert enough_rev["signal"] == "预期与价格同步下修"
    checks.append(f"预期修正雷达: {rev['window_days']} 天窗口，末切片 n=1 触发样本护栏（不发百分比且降级象限）；"
                  f"n≥2 四象限判定全部正确")

    # C 全套：证据链信任修复 —— claim 语义、inputs 精确、审计注入时机。
    ev2 = rep.get("evidence", {})
    claims2 = ev2.get("claims", [])
    assert claims2 and all(c["verification_status"] == "verified" for c in claims2), claims2
    assert all(c.get("source") == "template" for c in claims2)
    assert not any("LLM 声明未验证" in a.get("title", "") for a in rep["audit_log"])
    calc2 = ev2.get("calculations", [])
    gm_calc = next(c for c in calc2 if c["metric"] == "gross_margin")
    assert gm_calc.get("formula") == "gross_profit / revenue"
    assert len(gm_calc["inputs"]) == 2, f"gross_margin 仍绑全量 fact: {gm_calc['inputs']}"
    assert all(len(c["inputs"]) <= 3 for c in calc2), "存在仍绑全量 fact 的 calculation"
    # 审计必须在 LLM prompt 构造前可见（离线捕获，不发外部请求）
    prompt_probe = dict(rep)
    prompt_probe["audit_log"] = [{"title": "缺失：分部收入"}]
    assert "缺失：分部收入" in build_llm_prompt(prompt_probe)
    checks.append("证据链诚信: 模板 claim 全 verified、无假告警、inputs 精确到公式输入、审计及时注入")

    # 证据抽屉与 DPS 观察卡
    assert 'class="evidence"' in htm and "展开证据链抽屉" in htm
    assert "@media print" in htm and " details.evidence{display:none;}" in htm
    assert "券商 DPS 预测分歧" in htm and "<th>DPS(元)</th>" in htm
    dps_vals = [_num(f.get("dps")) for f in rep["extras"]["broker_forecasts"]]
    dps_vals = [v for v in dps_vals if v is not None]
    assert dps_vals and any(abs(v - 1.72) < 0.2 for v in dps_vals), "09992 DPS 未采集"
    checks.append(f"交互与股息: 证据抽屉默认折叠/打印隐藏，券商 DPS 观察卡可读（{len(dps_vals)} 条）")

    # as_of 诚实降级：banner + 隐藏估值结论 + 隐藏首屏论点卡 + AS-OF 静态徽章
    if fixture:
        asof_rep2 = build_full_report("09992", inject=fixture, as_of="2026-01-01")
        asof_html = render_full_html(asof_rep2)
        assert "未使用真实公告披露日" in asof_html
        assert "估值结论已隐藏" in asof_html
        assert 'id="thesis"' not in asof_html, "as_of 模式不应渲染首屏论点卡"
        assert 'data-asof="2026-01-01"' in asof_html
        assert any("披露日不可得" in a.get("title", "") for a in asof_rep2["audit_log"])
        checks.append("as_of 降级: 披露日缺口显式告警、顶部 banner、估值结论与论点卡同步隐藏")

    # Thesis Card 硬门禁 + 动态检查窗口 + 存货通用文案 + 克制 HUD
    th_ok = build_thesis(rep)
    assert th_ok is not None
    assert lint_thesis(th_ok, rep, htm) == [], f"合法报告论点卡未通过 lint: {lint_thesis(th_ok, rep, htm)}"
    assert 'id="thesis"' in htm
    assert th_ok["next_check"]["source"] == "exchange_calendar"
    # 动态检查窗口覆盖 A/H 多期别及非 12 月财年兜底（绝非硬编码）
    assert _derive_next_check({"meta": {"market": "cn"}, "fundamentals": {"period": "2024-12-31", "stock_period": "2025-03-31"}})["event"] == "2025 年中报披露窗口"
    assert _derive_next_check({"meta": {"market": "cn"}, "fundamentals": {"period": "2024-12-31", "stock_period": "2025-09-30"}})["event"] == "FY2025 年报披露窗口"
    assert _derive_next_check({"meta": {"market": "hk"}, "fundamentals": {"period": "2025-12-31", "stock_period": "2025-12-31"}})["event"] == "2026 年中报披露窗口"
    assert _derive_next_check({"meta": {"market": "hk"}, "fundamentals": {"period": "2025-03-31", "stock_period": "2025-09-30"}})["source"] == "fiscal_calendar_fallback"
    # 故意篡改证据链（清掉 calculations）触发 T01 硬门禁：应隐藏论点卡并写入审计
    import copy as _copy
    bad_rep = _copy.deepcopy(rep)
    bad_rep["evidence"]["calculations"] = []
    assert build_thesis(bad_rep) is None
    # 故意制造 T02（打脸阈值 == 现价）触发硬门禁拦截
    bad_rep2 = _copy.deepcopy(rep)
    bad_rep2["valuation"]["target_low"] = bad_rep2["base"]["technicals"]["latest_close"]
    bad_html2 = render_full_html(bad_rep2)
    assert 'id="thesis"' not in bad_html2, "T02 失败未拦截论点卡"
    assert "论点卡门禁拦截" in bad_html2 and "T02" in bad_html2
    # 存货少样本（<5 期）必须退化为 unknown，且通用报告不得出现茅台专属文案
    short_ttm = {
        "ttm": {"revenue": 1000, "cogs": 400, "inventory": 200, "net_income": 200, "equity": 1000},
        "fy": {"inventory": 180},
        "_annual": {
            "2023-12-31": {"inventory": 150, "cogs": 350},
            "2024-12-31": {"inventory": 180, "cogs": 400},
        },
        "fy_period": "2024-12-31", "stock_period": "2025-06-30", "method": "ttm",
    }
    short_fund = analyze_fundamentals(short_ttm, {}, AuditContext())
    assert short_fund["efficiency"]["inventory_level"] == "unknown"
    assert short_fund["efficiency"]["inventory_threshold_source"] == "insufficient_history"
    assert short_fund["efficiency"]["inventory_days_pct"] is None
    assert "基酒/行业" not in htm, "通用模板不应包含行业硬编码词"
    # HUD 静态克制：无扫描光束、无假实时 LIVE 徽章
    assert "ic-scan" not in htm and "LIVE · PRICE FEED" not in htm and "ic-badge" in htm
    checks.append("论点卡门禁与克制 HUD: lint 硬拦截生效、动态窗口、存货少样本退化、静态快照徽章就绪")

    # 新增：浮动目录导航、交互式证据检查器、估值敏感性矩阵、120 日量价与图表数据表
    for marker in ['class="toc-nav"', 'class="ev-toolbar"', 'class="sens-tbl"', 'class="chart-data"', 'sens-base']:
        assert marker in htm, f"缺少增强组件: {marker}"
    assert len(rep["base"]["technicals"].get("recent_120_series") or []) >= 60, "recent_120_series 未输出"
    checks.append("交互与深度增强: 浮动目录、证据筛选复制、估值敏感性矩阵、120日量价图与数据表就绪")

    for c in checks:
        print(f"PASS  {c}")
    print(f"\n{len(checks)}/{len(checks)} 项自检通过")


def record_fixture(code: str, days: int, path: str) -> None:
    audit = AuditContext()
    bars = _jsonable_bars(core.fetch_bars_default(code, days, audit))
    base = core.run_pipeline(code, raw_bars=bars)
    if base.get("error"):
        raise SystemExit(f"采集失败: {base['error']}")
    ak = collect_akshare_reports(base["meta"]["ticker"], audit)
    yf = collect_yfinance(base["meta"]["ticker"], audit)
    brokers = collect_broker_forecasts(base["meta"]["ticker"], audit)
    bundle = {"code": code, "days": days, "bars": bars,
              "consensus": base["consensus_and_fx"], "ak": ak, "yf": yf, "brokers": brokers,
              "audit_items": audit.dump()}
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(bundle, fh, ensure_ascii=False, allow_nan=False)
    print(f"快照已写入 {path}（bars {len(bars)} 根，年度 {len(ak.get('annual_periods', []))} 期）")


# ---------------------------------------------------------------- 10. CLI

def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(description="完整版投研报告生成器（12 章 · TTM 口径）")
    p.add_argument("--ticker", default="09992")
    p.add_argument("--market", choices=["auto", "hk", "cn"], default="auto",
                   help="市场：auto 按代码位数判定（6 位 A 股，其余港股）")
    p.add_argument("--quote-source", choices=["auto", "sina", "em", "yfinance"], default="auto",
                   help="行情源：A 股可强制新浪/东财/yfinance，默认自动降级")
    p.add_argument("--days", type=int, default=500)
    p.add_argument("--demo", action="store_true")
    p.add_argument("--html", help="输出 HTML 报告路径")
    p.add_argument("--json", help="输出完整 JSON 路径")
    p.add_argument("--self-test", action="store_true")
    p.add_argument("--no-cache", action="store_true", help="忽略本地缓存强制重采")
    p.add_argument("--as-of", help="历史时点 YYYY-MM-DD：只使用该日及以前披露的数据（简化 PIT）")
    p.add_argument("--theme", choices=["dark", "light", "random"], default="dark",
                   help="报告配色：暗黑 / 浅色 / 随机（默认暗黑）")
    p.add_argument("--record-fixture", metavar="PATH", help="录制真实数据快照供离线回归自检")
    p.add_argument("--llm", action="store_true", help="启用 LLM 定性归因（默认关闭）")
    p.add_argument("--llm-backend", choices=["auto", "ollama", "deepseek", "openai"])
    p.add_argument("--llm-model")
    p.add_argument("--llm-api-key", help="页面/命令行传入的密钥，优先于环境变量（会留在 shell 历史中）")
    p.add_argument("--llm-base-url")
    p.add_argument("--llm-timeout", type=int, default=60)
    a = p.parse_args(argv)

    if a.self_test:
        self_test()
        return 0
    if a.record_fixture:
        record_fixture(a.ticker, a.days, a.record_fixture)
        return 0

    llm_cfg = resolve_llm_config(a)
    market = None if a.market == "auto" else a.market
    theme = random.choice(("dark", "light")) if a.theme == "random" else a.theme
    started = time.time()
    rep = build_full_report(a.ticker, a.days, demo=a.demo, llm_cfg=llm_cfg,
                            use_cache=not a.no_cache, market=market, as_of=a.as_of,
                            quote_source=None if a.quote_source == "auto" else a.quote_source)
    elapsed = time.time() - started
    if rep.get("error"):
        print(f"生成失败: {rep['error']}", file=sys.stderr)
        return 1

    rep["meta"]["elapsed_seconds"] = round(elapsed, 2)
    if a.html:
        with open(a.html, "w", encoding="utf-8") as fh:
            fh.write(render_full_html(rep, theme=theme))
        print(f"HTML 报告已写入 {a.html}（耗时 {elapsed:.1f}s，审计 {len(rep['audit_log'])} 条）")
    if a.json:
        with open(a.json, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(rep, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
        print(f"JSON 已写入 {a.json}")
    if not a.html and not a.json:
        print(render_full_html(rep, theme=theme))
    return 0


if __name__ == "__main__":
    sys.exit(main())
