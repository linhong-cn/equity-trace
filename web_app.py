#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地 Web 应用：输入公司名/代码 → 生成完整投研 HTML 报告

零额外依赖（复用 research_full.py + phase1_quant_pipeline_v2.py + yfinance / akshare）。
生成过程在后台线程执行，通过 /api/job/<id> 回传**真实阶段进度**，不再是预估动画。

启动：python3 web_app.py [--port 8765]
访问：http://127.0.0.1:8765
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Optional
from urllib.parse import urlparse

import research_full as rf

# 常见港股中文别名（yfinance 搜索不支持中文，故内置）
ALIASES: dict[str, str] = {
    "泡泡玛特": "09992", "泡泡玛特国际": "09992", "pop mart": "09992", "popmart": "09992",
    "腾讯": "00700", "腾讯控股": "00700", "tencent": "00700",
    "小米": "01810", "小米集团": "01810", "小米集团-w": "01810", "xiaomi": "01810",
    "阿里巴巴": "09988", "阿里": "09988", "阿里巴巴-w": "09988", "alibaba": "09988",
    "美团": "03690", "美团-w": "03690", "meituan": "03690",
    "京东": "09618", "京东集团": "09618", "jd": "09618",
    "网易": "09999", "网易-s": "09999", "netease": "09999",
    "快手": "01024", "快手-w": "01024", "kuaishou": "01024",
    "中芯国际": "00981", "smic": "00981",
    "比亚迪": "01211", "比亚迪股份": "01211", "byd": "01211",
    "中国移动": "00941", "china mobile": "00941",
    "汇丰": "00005", "汇丰控股": "00005", "hsbc": "00005",
    "友邦": "01299", "友邦保险": "01299", "aia": "01299",
    "港交所": "00388", "香港交易所": "00388", "hkex": "00388",
    "安踏": "02020", "安踏体育": "02020", "anta": "02020",
    "李宁": "02331", "lining": "02331",
    "农夫山泉": "09633", "nongfu": "09633",
    "携程": "09961", "trip.com": "09961",
    "百度": "09888", "百度集团": "09888", "baidu": "09888",
    "蔚来": "09866", "nio": "09866",
    "理想汽车": "02015", "理想": "02015", "li auto": "02015",
    "小鹏": "09868", "小鹏汽车": "09868", "xpeng": "09868",
    "中国平安": "02318", "平安": "02318", "ping an": "02318",
    "招商银行": "03968", "cmb": "03968",
    "建设银行": "00939", "工商银行": "01398", "中国银行": "03988",
    "中海油": "00883", "中国海洋石油": "00883", "中石油": "00857", "中石化": "00386",
    "药明生物": "02269", "药明康德": "02359",
    "百济神州": "06160", "信达生物": "01801",
    "蒙牛": "02319", "蒙牛乳业": "02319",
    "华润啤酒": "00291", "青岛啤酒": "00168",
    "长和": "00001", "长江实业": "01113", "新鸿基地产": "00016", "港铁": "00066",
}

# A 股别名（沪深京）。两地上市默认返回 A 股；加「港股」后缀可强制切回港股表。
A_ALIASES: dict[str, str] = {
    "贵州茅台": "600519", "茅台": "600519", "kweichow moutai": "600519", "moutai": "600519",
    "五粮液": "000858", "泸州老窖": "000568", "山西汾酒": "600809", "洋河股份": "002304",
    "宁德时代": "300750", "catl": "300750", "隆基绿能": "601012", "阳光电源": "300274",
    "比亚迪": "002594", "byd": "002594", "长城汽车": "601633", "上汽集团": "600104",
    "招商银行": "600036", "中国平安": "601318", "工商银行": "601398", "建设银行": "601939",
    "中国银行": "601988", "农业银行": "601288", "兴业银行": "601166", "中信银行": "601998",
    "中芯国际": "688981", "北方华创": "002371", "中微公司": "688012", "寒武纪": "688256",
    "海光信息": "688041", "韦尔股份": "603501", "立讯精密": "002475", "海康威视": "002415",
    "美的集团": "000333", "格力电器": "000651", "海尔智家": "600690",
    "恒瑞医药": "600276", "药明康德": "603259", "迈瑞医疗": "300760", "百济神州": "688235",
    "片仔癀": "600436", "云南白药": "000538", "同仁堂": "600085",
    "长江电力": "600900", "中国神华": "601088", "中国石油": "601857", "中国石化": "600028",
    "中国移动": "600941", "中国电信": "601728", "中国联通": "600050",
    "中国人寿": "601628", "中国太保": "601601", "新华保险": "601336",
    "京东方": "000725", "京东方a": "000725", "TCL科技": "000100", "三一重工": "600031",
    "东方财富": "300059", "中信证券": "600030", "贵州银行": "601916",
    "中兴通讯": "000063", "zte": "000063", "紫光股份": "000938",
    "科大讯飞": "002230", "京东方a": "000725", "顺丰控股": "002352",
    "万科a": "000002", "五粮液": "000858", "平安银行": "000001",
}


LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


def _is_local_origin(origin):
    if not origin: return True
    if origin == "null": return False
    try:
        return (urlparse(origin).hostname or "").lower() in LOCAL_HOSTS
    except Exception:
        return False


def _cand(code: str, name: str, mkt: str) -> dict[str, str]:
    return {"code": code, "name": name, "market": mkt}


def resolve_company_ex(name: str, market: str = "auto") -> dict[str, Any]:
    """消歧版解析器：返回 {code, display, error, candidates, ambiguous}。

    精确别名 > 唯一别名 > 候选列表。绝不在一个宽泛子串（如「中国」「银行」）
    命中后静默返回第一只股票——那会生成一份完全自洽但看错公司的报告。
    """
    q = (name or "").strip()
    empty = {"code": None, "display": None, "error": None, "candidates": [], "ambiguous": False}
    if not q:
        empty["error"] = "请输入公司名或代码（A 股 6 位 / 港股 5 位）"
        return empty

    market = (market or "auto").strip().lower()
    if market not in ("auto", "hk", "cn"):
        market = "auto"
    key = q.lower().strip()
    suffix_hk = "港股" in key or key.endswith(".hk")
    suffix_cn = "a股" in key or "沪深" in key
    if suffix_hk:
        force_hk, force_cn = True, False
    elif suffix_cn:
        force_hk, force_cn = False, True
    else:
        force_hk, force_cn = market == "hk", market == "cn"
    clean = q
    for token in ("港股", "A股", "a股", "沪深", ".HK", ".hk"):
        clean = clean.replace(token, "")
    clean = clean.strip()
    ckey = clean.lower().strip()

    def exact(table: dict[str, str], mkt: str) -> Optional[dict[str, str]]:
        if ckey in table:
            return _cand(table[ckey], clean, mkt)
        return None

    def substr(table: dict[str, str], mkt: str) -> list[dict[str, str]]:
        hits = []
        for alias, code in table.items():
            if len(alias) >= 3 and (alias in ckey or ckey in alias):
                hits.append(_cand(code, alias, mkt))
        return hits

    def unique_or_ambiguous(hits: list[dict[str, str]], label: str) -> Optional[dict[str, Any]]:
        distinct: dict[str, dict[str, str]] = {}
        for h in hits:
            distinct.setdefault(h["code"], h)
        if len(distinct) == 1:
            return {"code": next(iter(distinct.values()))["code"],
                    "display": clean, "error": None,
                    "candidates": [], "ambiguous": False}
        if len(distinct) > 1:
            out = dict(empty)
            out["error"] = f"「{q}」{label}匹配 {len(distinct)} 个标的，请点选后再生成："
            out["candidates"] = list(distinct.values())[:10]
            out["ambiguous"] = True
            return out
        return None

    # 1) 精确别名（最高优先级）
    exact_hits = [h for h in (exact(A_ALIASES, "cn"), exact(ALIASES, "hk")) if h]
    if force_cn:
        exact_hits = [h for h in exact_hits if h["market"] == "cn"] or exact_hits
    if force_hk:
        exact_hits = [h for h in exact_hits if h["market"] == "hk"] or exact_hits
    got = unique_or_ambiguous(exact_hits, "")
    if got:
        return got

    # 2) 唯一子串别名
    if force_cn:
        sub_hits = substr(A_ALIASES, "cn")
    elif force_hk:
        sub_hits = substr(ALIASES, "hk")
    else:
        sub_hits = substr(A_ALIASES, "cn") + substr(ALIASES, "hk")
    got = unique_or_ambiguous(sub_hits, "名称")
    if got:
        return got

    # 3) 纯数字代码：短码必须消歧，6 位 A / 5 位港股才是唯一
    digits = "".join(ch for ch in clean if ch.isdigit())
    if digits and not any(ch.isalpha() for ch in clean):
        if force_hk and len(digits) <= 5:
            return {"code": digits.zfill(5), "display": clean, "error": None,
                    "candidates": [], "ambiguous": False}
        if force_cn and len(digits) == 6:
            return {"code": digits, "display": clean, "error": None,
                    "candidates": [], "ambiguous": False}
        if len(digits) == 6:
            return {"code": digits, "display": clean, "error": None,
                    "candidates": [], "ambiguous": False}
        if len(digits) in (4, 5):  # 港股 4/5 位简写唯一（A 股恒为 6 位）
            return {"code": digits.zfill(5), "display": clean, "error": None,
                    "candidates": [], "ambiguous": False}
        if len(digits) <= 3:
            out = dict(empty)
            out["error"] = f"代码「{q}」位数不足，可能是港股或 A 股，请点选："
            out["candidates"] = [_cand(digits.zfill(5), f"港股 {digits.zfill(5)}", "hk"),
                                 _cand(digits.zfill(6), f"A 股 {digits.zfill(6)}", "cn")]
            out["ambiguous"] = True
            return out

    # 4) 在线搜索：多个结果一律返回候选，不替用户猜
    try:
        import yfinance as yf
        quotes = (yf.Search(clean, max_results=10).quotes or [])
        want_order = (False,) if force_hk else (True,) if force_cn else (True, False)
        hits: list[dict[str, str]] = []
        for want_cn in want_order:
            for item in quotes:
                sym = str(item.get("symbol") or "").upper()
                if want_cn and sym.endswith((".SS", ".SZ", ".BJ")):
                    d = "".join(c for c in sym[:-3] if c.isdigit())
                    if len(d) == 6:
                        hits.append(_cand(d, str(item.get("shortname") or clean), "cn"))
                if not want_cn and sym.endswith(".HK"):
                    d = "".join(c for c in sym[:-3] if c.isdigit())
                    if d:
                        hits.append(_cand(d.zfill(5), str(item.get("shortname") or clean), "hk"))
        got = unique_or_ambiguous(hits, "搜索")
        if got:
            return got
    except Exception:  # noqa: BLE001
        pass
    out = dict(empty)
    out["error"] = f"未识别「{q}」；请输入公司名、A 股 6 位代码或港股 5 位代码"
    return out


class _Args:  # 给 resolve_llm_config 用的轻量参数对象
    llm = True
    llm_timeout = 120
    llm_backend: Optional[str] = None
    llm_model: Optional[str] = None
    llm_api_key: Optional[str] = None
    llm_base_url: Optional[str] = None


def _validate_llm_base_url(value: Any) -> Optional[str]:
    """避免页面传入的 LLM 端点把本地服务变成任意内网 POST 跳板。"""
    text = str(value or "").strip()
    if not text:
        return None
    parsed = urlparse(text)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or not host:
        raise ValueError("LLM 端点必须是合法 http/https URL")
    loopback = host in ("localhost", "127.0.0.1", "::1")
    if parsed.scheme == "http" and not loopback:
        raise ValueError("非本机 LLM 端点必须使用 https")
    return text


def generate_report(payload: dict[str, Any],
                    progress: Optional[Callable[[int, str], None]] = None) -> dict[str, Any]:
    market = str(payload.get("market") or "auto").strip().lower()
    if market not in ("auto", "hk", "cn"):
        market = "auto"
    quote_source = str(payload.get("quote_source") or "auto").strip().lower()
    if quote_source not in ("auto", "sina", "em", "yfinance"):
        quote_source = "auto"
    resolved = resolve_company_ex(str(payload.get("company") or ""), market=market)
    code, display, err = resolved["code"], resolved["display"], resolved["error"]
    if err:
        return {"ok": False, "error": err,
                "candidates": resolved["candidates"], "ambiguous": resolved["ambiguous"]}

    days = int(payload.get("days") or 500)
    days = max(30, min(days, 2000))
    demo = bool(payload.get("demo"))
    as_of = str(payload.get("as_of") or "").strip()[:10] or None
    if as_of:
        try:
            datetime.strptime(as_of, "%Y-%m-%d")
        except ValueError:
            return {"ok": False, "error": "as_of 必须为 YYYY-MM-DD"}

    llm_cfg = None
    if payload.get("llm"):
        args = _Args()
        args.llm_backend = payload.get("llm_backend") or None
        args.llm_model = payload.get("llm_model") or None
        # 仅随本次请求进入本地服务内存，不落盘、不回显、不写 localStorage
        args.llm_api_key = str(payload.get("llm_api_key") or "").strip() or None
        args.llm_base_url = _validate_llm_base_url(payload.get("llm_base_url"))
        llm_cfg = rf.resolve_llm_config(args)

    started = time.time()
    rep = rf.build_full_report(code, days, demo=demo, llm_cfg=llm_cfg,
                               progress=progress, use_cache=not bool(payload.get("no_cache")),
                               market=None if market == "auto" else market,
                               quote_source=None if quote_source == "auto" else quote_source,
                               as_of=as_of)
    if rep.get("error"):
        return {"ok": False, "error": str(rep["error"])}

    report_html = rf.render_full_html(rep, theme=str(payload.get("theme") or "dark"))
    fin = rep.get("fundamentals", {})
    inc, eff = fin.get("income", {}), fin.get("efficiency", {})
    val, exp, risk = rep.get("valuation", {}), rep.get("expect", {}), rep.get("risk", {})
    z_list = rep.get("base", {}).get("price_zones", {}).get("zones", [])
    b_mid = z_list[1].get("mid_price") if len(z_list) > 1 else None
    fwd_pe = val["matrix"][1].get("pe") if len(val.get("matrix", [])) > 1 else None
    return {
        "ok": True,
        "html": report_html,
        "code": code,
        "market": market,
        "actual_market": rep["meta"].get("market"),
        "quote_source": quote_source,
        "display": display,
        "company": rep["meta"].get("company_name"),
        "close": rep["base"]["technicals"].get("latest_close"),
        "bars": rep["base"]["technicals"].get("bars_verified"),
        "data_mode": rep["meta"].get("data_mode"),
        "llm_backend": rep["narratives"].get("llm_backend"),
        "llm_used": rep["narratives"].get("llm_used"),
        "audit_count": len(rep.get("audit_log", [])),
        "generated_at": rep["meta"].get("generated_at"),
        "cache_hit": bool(rep["meta"].get("cache_hit")),
        "elapsed": round(time.time() - started, 1),
        "basis": fin.get("basis"),
        "actual_quote_source": str(rep["base"].get("bar_source", {}).get("actual_source") or "—"),
        "data_quality": str(rep.get("data_quality", {}).get("status") or "—"),
        "run_id": str(rep.get("evidence", {}).get("run_id") or ""),
        "evidence_hash": str(rep.get("evidence", {}).get("raw_snapshot_hash") or "—"),
        "estimate_labels": rep.get("estimate_labels", {}),
        "as_of": rep["meta"].get("as_of"),
        "metrics": {
            "currency": rep["meta"].get("trading_currency"),
            "close": rep["base"]["technicals"].get("latest_close"),
            "market_cap": risk.get("market_cap"),
            "revenue_ttm": inc.get("revenue"),
            "net_income_ttm": inc.get("net_income"),
            "gross_margin": inc.get("gross_margin"),
            "net_margin": inc.get("net_margin"),
            "roe": eff.get("roe"),
            "ocf_to_ni": eff.get("ocf_to_ni"),
            "trailing_pe": val.get("trailing_pe"),
            "forward_pe": fwd_pe,
            "target_mean": val.get("target_mean"),
            "expect_yoy_fy": exp.get("yoy_fy"),
            "expect_yoy_h1": exp.get("yoy_h1"),
            "mdd": risk.get("mdd"),
            "var_95": risk.get("var_95_daily"),
            "beta": risk.get("beta"),
            "zone_b_mid": b_mid,
        },
    }


# ---------------------------------------------------------------- 任务队列（真实进度）

JOBS: dict[str, dict[str, Any]] = {}
JOBS_LOCK = threading.Lock()
JOB_TTL = 1800.0
MAX_BODY_BYTES = 64 * 1024
MAX_CONCURRENT_JOBS = 2
ACTIVE_JOBS = 0
ACTIVE_JOBS_LOCK = threading.Lock()
JOB_SEMAPHORE = threading.BoundedSemaphore(MAX_CONCURRENT_JOBS)


def _job_pct(step: int) -> int:
    total = max(1, len(rf.STAGES))
    return min(96, int((step + 1) / total * 96))


def _run_job(job_id: str, payload: dict[str, Any]) -> None:
    def progress(step: int, label: str) -> None:
        with JOBS_LOCK:
            job = JOBS.get(job_id)
            if job is not None:
                job.update({"stage": label, "step": step, "pct": _job_pct(step)})

    global ACTIVE_JOBS
    with JOBS_LOCK:
        if job_id in JOBS:
            JOBS[job_id].update({"stage": "排队等待空闲槽位…", "pct": 2})
    if not JOB_SEMAPHORE.acquire(timeout=30):
        with JOBS_LOCK:
            JOBS[job_id].update({"status": "error", "pct": 100, "stage": "排队超时",
                                 "error": "当前生成任务繁忙，请稍后再试",
                                 "finished": time.time()})
        return
    with ACTIVE_JOBS_LOCK:
        ACTIVE_JOBS += 1
    try:
        result = generate_report(payload, progress)
        with JOBS_LOCK:
            JOBS[job_id].update({"status": "done", "pct": 100, "stage": "生成完成",
                                 "result": result, "finished": time.time()})
    except Exception as exc:  # noqa: BLE001
        with JOBS_LOCK:
            JOBS[job_id].update({"status": "error", "pct": 100, "stage": "生成失败",
                                 "error": f"{type(exc).__name__}: {exc}",
                                 "finished": time.time()})
    finally:
        with ACTIVE_JOBS_LOCK:
            ACTIVE_JOBS -= 1
        JOB_SEMAPHORE.release()


def _gc_jobs() -> None:
    now = time.time()
    with JOBS_LOCK:
        for jid in [k for k, v in JOBS.items()
                    if v.get("finished") and now - v["finished"] > JOB_TTL]:
            JOBS.pop(jid, None)


PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>个股投研报告生成器</title>
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='7' fill='%232563eb'/%3E%3Cpath d='M8 22V10h4l4 7 4-7h4v12' stroke='%23fff' stroke-width='2.4' fill='none' stroke-linejoin='round'/%3E%3C/svg%3E">
<style>
:root{--bg:#f5f7fa;--panel:#ffffff;--line:#dfe4ea;--ink:#1f2937;--muted:#6b7280;--blue:#2563eb;--red:#dc2626;--green:#059669;}
*{box-sizing:border-box;}
body{margin:0;padding:28px 20px 60px;background:var(--bg);color:var(--ink);
font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;font-size:14px;}
.wrap{max-width:1080px;margin:0 auto;}
header{display:flex;align-items:baseline;justify-content:space-between;margin-bottom:18px;gap:12px;flex-wrap:wrap;}
h1{font-size:22px;margin:0;}
header .sub{color:var(--muted);font-size:12px;}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:20px 22px;margin-bottom:16px;}
label{display:block;font-size:12px;color:var(--muted);margin:0 0 5px;}
.row{display:grid;grid-template-columns:1.5fr .7fr .9fr 1fr;gap:12px;align-items:end;}
@media(max-width:780px){.row{grid-template-columns:1fr 1fr;}}
input,select{width:100%;padding:10px 12px;border:1px solid var(--line);border-radius:8px;font-size:14px;background:#fff;color:var(--ink);}
input:focus,select:focus{outline:none;border-color:var(--blue);box-shadow:0 0 0 3px rgba(37,99,235,.12);}
.chips{margin-top:12px;display:flex;gap:8px;flex-wrap:wrap;}
.chip{border:1px solid var(--line);background:#f8fafc;color:#374151;border-radius:999px;padding:4px 12px;font-size:12px;cursor:pointer;transition:border-color .16s ease,color .16s ease,background .16s ease;}
.chip:hover{border-color:var(--blue);color:var(--blue);}
.market-line{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:14px;}
.market-label{font-size:12px;color:var(--muted);}
.segment{display:inline-flex;border:1px solid var(--line);border-radius:999px;padding:3px;background:#f8fafc;gap:2px;}
.segment button{border:0;background:transparent;color:var(--muted);padding:5px 14px;border-radius:999px;font-size:12px;cursor:pointer;line-height:1;display:inline-flex;align-items:center;gap:6px;transition:color .16s ease,background .16s ease;}
.segment button.on{background:var(--blue);color:#fff;font-weight:600;}
.segment button:hover:not(.on){color:var(--blue);}
.market-hint{font-size:11px;color:var(--muted);}
.opts{display:flex;gap:22px;align-items:center;margin-top:16px;flex-wrap:wrap;}
.check{display:flex;align-items:center;gap:6px;font-size:13px;color:#374151;cursor:pointer;}
.check input{width:auto;accent-color:var(--blue);cursor:pointer;}
.check .ic{width:16px;height:16px;color:var(--muted);}
.check:hover .ic{color:var(--blue);}
.llm-box{display:none;grid-template-columns:1fr 1fr 1.3fr;gap:12px;margin-top:12px;}
.llm-box.on{display:grid;}
.llm-box.key-on{grid-template-columns:1fr 1fr 1.15fr 1.35fr;}
button.primary{background:var(--blue);color:#fff;border:0;border-radius:8px;padding:11px 26px;font-size:14px;font-weight:600;cursor:pointer;margin-top:16px;display:inline-flex;align-items:center;justify-content:center;gap:9px;transition:filter .16s ease,box-shadow .16s ease;}
button.primary:hover:not(:disabled){filter:brightness(1.07);box-shadow:0 4px 12px rgba(37,99,235,.22);}
button.primary:disabled{background:#93c5fd;cursor:not-allowed;}
button.ghost{background:#fff;color:#374151;border:1px solid var(--line);border-radius:8px;padding:7px 14px;font-size:12px;cursor:pointer;display:inline-flex;align-items:center;gap:7px;transition:border-color .16s ease,color .16s ease,background .16s ease;}
button.ghost:hover{border-color:var(--blue);color:var(--blue);}
.status{margin-top:10px;font-size:12px;color:var(--muted);min-height:18px;white-space:pre-line;}
.status.err{color:var(--red);}
.candidates{margin-top:12px;padding:12px 14px;border:1px solid var(--line);border-radius:10px;background:#fff;}
body.dark .candidates{background:#0f172a;}
.candidates .ct{font-size:12px;color:var(--muted);margin-bottom:8px;}
.candidates .cl{display:flex;gap:8px;flex-wrap:wrap;}
.cand{border:1px solid var(--line);background:#f8fafc;color:#374151;border-radius:8px;padding:7px 12px;font-size:12px;cursor:pointer;display:inline-flex;align-items:center;gap:6px;transition:border-color .16s ease,color .16s ease;}
.cand:hover{border-color:var(--blue);color:var(--blue);}
.cand .mkt{font-size:10px;opacity:.65;border:1px solid currentColor;border-radius:4px;padding:0 4px;}
body.dark .cand{background:#1e293b;color:#cbd5e1;}
.progress{margin-top:14px;display:none;}
.progress.on{display:block;}
.progress-track{height:8px;background:#e5e7eb;border-radius:999px;overflow:hidden;}
.progress-fill{height:100%;width:0;background:linear-gradient(90deg,#2563eb,#38bdf8);border-radius:999px;transition:width .35s ease;}
.progress-stage{margin-top:7px;font-size:12px;color:var(--muted);font-variant-numeric:tabular-nums;display:flex;justify-content:space-between;gap:10px;}
.progress-stage b{color:var(--blue);font-weight:700;}
.steps{margin-top:6px;display:flex;gap:6px;flex-wrap:wrap;}
.steps i{font-style:normal;font-size:10px;padding:2px 7px;border-radius:999px;background:#eef2f7;color:#94a3b8;display:inline-flex;align-items:center;}
.steps i.done{background:#dcfce7;color:#15803d;}
.steps i.now{background:#dbeafe;color:#1d4ed8;font-weight:700;}
.steps i.now::before{content:"";width:6px;height:6px;border-radius:50%;background:currentColor;margin-right:6px;animation:dotPulse 1.1s ease-in-out infinite;}
@keyframes dotPulse{0%,100%{opacity:1;transform:scale(1);}50%{opacity:.35;transform:scale(.65);}}
.meta{display:flex;gap:14px;flex-wrap:wrap;align-items:center;margin:14px 0 10px;font-size:12px;color:var(--muted);}
.meta b{color:#111827;}
iframe{width:100%;height:900px;border:1px solid var(--line);border-radius:10px;background:#0b1120;}
.actions{display:flex;gap:10px;margin-bottom:12px;flex-wrap:wrap;align-items:center;}
.history-bar{display:flex;align-items:center;gap:8px;flex-wrap:wrap;padding:10px 14px;margin-bottom:12px;
border:1px solid var(--line);border-radius:10px;background:var(--panel);}
.history-bar .hl{font-size:12px;color:var(--muted);margin-right:4px;}
.hist-item{border:1px solid var(--line);background:#f8fafc;color:var(--ink);border-radius:8px;padding:5px 10px;
font-size:12px;cursor:pointer;display:inline-flex;align-items:center;gap:6px;transition:border-color .15s,background .15s;}
.hist-item:hover{border-color:var(--blue);color:var(--blue);}
.hist-item.on{background:var(--blue);color:#fff;border-color:var(--blue);font-weight:600;}
.hist-item .sub{font-size:10px;opacity:.78;}
.cmp-bar{margin-left:auto;display:inline-flex;align-items:center;gap:6px;flex-wrap:wrap;}
.cmp-bar select{width:auto;padding:5px 8px;font-size:12px;}
.cmp-panel{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:16px 18px;margin-bottom:14px;}
.cmp-head{display:flex;align-items:center;justify-content:space-between;margin-bottom:10px;gap:10px;}
.cmp-head h3{margin:0;font-size:15px;}
.cmp-tbl{width:100%;border-collapse:collapse;font-size:12.5px;}
.cmp-tbl th,.cmp-tbl td{padding:7px 9px;border-bottom:1px solid var(--line);text-align:left;}
.cmp-tbl th{font-size:11px;color:var(--muted);font-weight:600;}
.cmp-tbl td.num{text-align:right;font-variant-numeric:tabular-nums;}
.cmp-up{color:var(--red);font-weight:600;}.cmp-down{color:var(--green);font-weight:600;}
body.dark .hist-item{background:#0f172a;color:#cbd5e1;}
body.dark .hist-item.on{background:var(--blue);color:#0b1120;}
.hidden{display:none;}
.tip{font-size:11px;color:var(--muted);margin-top:8px;line-height:1.6;}
.tips{margin-top:8px;display:grid;gap:2px;}
.tips div{font-size:11px;color:var(--muted);line-height:1.55;}
.head-right{display:flex;align-items:center;gap:16px;flex-wrap:wrap;}
/* 统一内联图标：stroke 风格 + currentColor 自动适配浅/深主题 */
.ic{width:15px;height:15px;stroke:currentColor;fill:none;stroke-width:1.85;stroke-linecap:round;stroke-linejoin:round;flex:none;}
button.primary .ic{width:17px;height:17px;}
button:disabled .ic{opacity:.55;}
.theme-btn{display:inline-flex;align-items:center;gap:7px;padding:5px 10px;border:1px solid var(--line);
  border-radius:999px;background:var(--panel);color:var(--ink);font-size:12px;line-height:1;cursor:pointer;transition:border-color .16s ease,color .16s ease,background .16s ease;}
.theme-btn:hover{border-color:var(--blue);color:var(--blue);}
.theme-btn .ico{width:15px;height:15px;display:inline-flex;align-items:center;justify-content:center;}
.theme-btn svg{width:15px;height:15px;stroke:currentColor;fill:none;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round;}
.theme-btn .txt{font-size:11px;color:var(--muted);}
.theme-btn:hover .txt{color:var(--blue);}
body.dark .theme-btn{background:#111827;color:#cbd5e1;}
body.dark{--bg:#0b1120;--panel:#111827;--line:#1f2937;--ink:#e5e7eb;--muted:#94a3b8;
--blue:#38bdf8;--red:#ef4444;--green:#22c55e;}
body.dark input,body.dark select{background:#0f172a;color:#e5e7eb;}
body.dark .chip{background:#0f172a;color:#cbd5e1;}
body.dark .segment{background:#0f172a;}
body.dark .segment button{color:#94a3b8;}
body.dark .segment button.on{background:var(--blue);color:#fff;}
body.dark .check{color:#cbd5e1;}
body.dark button.ghost{background:#111827;color:#cbd5e1;}
body.dark .progress-track{background:#1f2937;}
body.dark .steps i{background:#1f2937;color:#64748b;}
body.dark .steps i.done{background:#14532d;color:#86efac;}
body.dark .steps i.now{background:#1e3a8a;color:#93c5fd;}
body.dark .meta b{color:#e5e7eb;}
</style>
</head>
<body>
<div class="wrap">
<header><h1>个股投研报告生成器</h1><div class="head-right">
<span class="sub">公司名 → 12 章完整报告 · TTM 口径 · 双源校验<br>
<b style="color:var(--gold,#f59e0b)">仅供研究，不构成投资建议或推荐</b></span>
<button id="theme" class="theme-btn" type="button" title="点击切换页面颜色">
<span class="ico" id="themeIcon"></span><span class="txt" id="themeText">暗黑</span>
</button></div></header>

<div class="panel">
  <div class="market-line">
    <span class="market-label">市场</span>
    <div class="segment" id="market" role="group" aria-label="市场选择">
      <button type="button" data-market="auto" class="on"><svg class="ic" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M3 12h18"/><ellipse cx="12" cy="12" rx="4" ry="9"/></svg>自动识别</button>
      <button type="button" data-market="hk"><svg class="ic" viewBox="0 0 24 24"><path d="M3 21h18M6 21V4h8v17M14 10h4v11M9 8h2M9 12h2M9 16h2"/></svg>港股</button>
      <button type="button" data-market="cn"><svg class="ic" viewBox="0 0 24 24"><path d="M4 20V4M4 20h16M8 17v-5M12 17V7M16 17v-8"/></svg>A股</button>
    </div>
    <span class="market-hint" id="marketHint">按代码/别名自动判断；两地上市默认 A 股</span>
  </div>
  <div class="market-line" id="sourceLine">
    <span class="market-label">行情源</span>
    <div class="segment" id="quoteSource" role="group" aria-label="行情源选择">
      <button type="button" data-source="auto" class="on"><svg class="ic" viewBox="0 0 24 24"><circle cx="12" cy="12" r="2"/><path d="M7.8 7.8a6 6 0 0 0 0 8.4M16.2 16.2a6 6 0 0 0 0-8.4M4.9 4.9a10 10 0 0 0 0 14.2M19.1 19.1a10 10 0 0 0 0-14.2"/></svg>自动</button>
      <button type="button" data-source="sina"><svg class="ic" viewBox="0 0 24 24"><path d="M13 2 4 14h6l-1 8 9-12h-6l1-8Z"/></svg>新浪</button>
      <button type="button" data-source="em"><svg class="ic" viewBox="0 0 24 24"><path d="M3 12h4l3-7 4 14 3-7h4"/></svg>东财</button>
      <button type="button" data-source="yfinance"><svg class="ic" viewBox="0 0 24 24"><path d="M3 17l6-6 4 4 8-8"/><path d="M15 7h6v6"/></svg>yfinance</button>
    </div>
    <span class="market-hint" id="sourceHint">A 股默认先新浪、失败退东财，再 yfinance 兜底</span>
  </div>
  <div class="row">
    <div><label>公司名 / 股票代码</label><input id="company" placeholder="例如：贵州茅台、泡泡玛特、600519、09992、比亚迪港股" autofocus></div>
    <div><label>行情天数</label><input id="days" type="number" value="500" min="30" max="2000"></div>
    <div><label>数据模式</label><select id="mode"><option value="real">真实数据（联网）</option><option value="demo">演示样例（离线）</option></select></div>
    <div><label>历史时点 as_of（可选）</label><input id="asof" type="date" title="留空取最新；填 YYYY-MM-DD 裁剪该日之后数据"></div>
  </div>
  <div class="chips">
    <span class="chip" data-name="泡泡玛特" data-market="hk">泡泡玛特</span>
    <span class="chip" data-name="腾讯" data-market="hk">腾讯</span>
    <span class="chip" data-name="小米" data-market="hk">小米</span>
    <span class="chip" data-name="阿里巴巴" data-market="hk">阿里巴巴</span>
    <span class="chip" data-name="美团" data-market="hk">美团</span>
    <span class="chip" data-name="中芯国际" data-market="cn">中芯国际(A)</span>
    <span class="chip" data-name="比亚迪" data-market="cn">比亚迪(A)</span>
    <span class="chip" data-name="比亚迪港股" data-market="hk">比亚迪港股</span>
    <span class="chip" data-name="贵州茅台" data-market="cn">贵州茅台</span>
    <span class="chip" data-name="宁德时代" data-market="cn">宁德时代</span>
    <span class="chip" data-name="600519" data-market="cn">600519</span>
  </div>
  <div class="opts">
    <label class="check"><input type="checkbox" id="llm"><svg class="ic" viewBox="0 0 24 24"><rect x="6" y="6" width="12" height="12" rx="2"/><rect x="9" y="9" width="6" height="6" rx="1"/><path d="M9 2v4M15 2v4M9 18v4M15 18v4M2 9h4M2 15h4M18 9h4M18 15h4"/></svg>启用 LLM 定性归因（可选，默认模板）</label>
    <label class="check"><input type="checkbox" id="nocache"><svg class="ic" viewBox="0 0 24 24"><path d="M21 12a9 9 0 0 0-9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/><path d="M3 12a9 9 0 0 0 9 9 9.75 9.75 0 0 0 6.74-2.74L21 16"/><path d="M16 16h5v5"/></svg>强制刷新（忽略 6 小时缓存）</label>
  </div>
  <div class="llm-box" id="llmBox">
    <div><label>后端</label><select id="backend"><option value="ollama">Ollama（本地）</option><option value="deepseek">DeepSeek（API）</option><option value="openai">OpenAI 兼容</option><option value="auto">自动</option></select></div>
    <div><label>模型</label><input id="model" placeholder="qwen4-35b-a3b-dealign-q8（Ollama 默认）"></div>
    <div><label>自定义端点（可选）</label><input id="baseurl" placeholder="http://127.0.0.1:11434"></div>
    <div id="apiKeyWrap" class="hidden"><label>API Key（仅本地使用）</label><input id="apikey" type="password" autocomplete="off" spellcheck="false" placeholder="sk-... 或留空用服务端环境变量"></div>
  </div>
  <button class="primary" id="go"><svg class="ic" viewBox="0 0 24 24"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8Z"/><path d="M14 2v6h6"/><path d="M8 17v-3M12 17v-6M16 17v-4"/></svg>生成报告</button>
  <div class="progress" id="progress">
    <div class="progress-track"><div class="progress-fill" id="progressFill"></div></div>
    <div class="progress-stage"><span id="progressStage">准备中…</span><span id="progressTime"></span></div>
    <div class="steps" id="steps"></div>
  </div>
  <div class="status" id="status"></div>
  <div class="candidates hidden" id="candidates"></div>
  <div class="tips">
    <div>支持港股与 A 股：顶部「市场」按钮可选自动识别 / 港股 / A 股。</div>
    <div>选港股时按 5 位代码与港股别名表解析（HKD），选 A 股时按 6 位代码与沪深京别名表解析（CNY）。</div>
    <div>自动识别下两地上市默认 A 股，输入「比亚迪港股」等后缀可强制港股（输入后缀优先于按钮）。</div>
    <div>A 股/自动模式下可选「行情源」：自动（新浪→东财→yfinance）、新浪、东财、yfinance；强制源失败会在审计中标注，不静默换源。</div>
    <div>财报仍以 AkShare 东财三表为准，不随行情源切换。</div>
    <div>真实模式首次生成约 10–30 秒（命中缓存约 1 秒），进度条由服务端阶段回调驱动。</div>
    <div>LLM 归因仅写文字、不产出数字；Ollama 默认模型 qwen4-35b-a3b-dealign-q8（可用环境变量 OLLAMA_MODEL 覆盖）。</div>
    <div>DeepSeek/OpenAI 兼容后端可直接在页面填 API Key，仅随本次请求发往本地服务内存，不写入报告/缓存/浏览器存储；DeepSeek 服务端已配置默认 Key，页面可留空，鉴权失败请检查本地 .env。OpenAI 留空时用环境变量 OPENAI_API_KEY。</div>
  </div>
</div>

<div id="historyBar" class="history-bar hidden"></div>
<div id="comparePanel" class="cmp-panel hidden"></div>
<div id="result" class="hidden">
  <div class="meta" id="meta"></div>
  <div class="actions">
    <button class="ghost" id="download"><svg class="ic" viewBox="0 0 24 24"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><path d="M7 10l5 5 5-5"/><path d="M12 15V3"/></svg>下载 HTML</button>
    <button class="ghost" id="downloadEv" disabled><svg class="ic" viewBox="0 0 24 24"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8Z"/><path d="M14 2v6h6"/><path d="M9 15h6M9 11h3"/></svg>导出证据 JSON</button>
    <button class="ghost" id="copyMetrics"><svg class="ic" viewBox="0 0 24 24"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>复制指标摘要</button>
    <button class="ghost" id="newtab"><svg class="ic" viewBox="0 0 24 24"><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/><path d="M15 3h6v6"/><path d="M10 14 21 3"/></svg>新标签打开</button>
    <button class="ghost" id="print"><svg class="ic" viewBox="0 0 24 24"><path d="M6 9V2h12v7"/><path d="M6 18H4a2 2 0 0 1-2-2v-5a2 2 0 0 1 2-2h16a2 2 0 0 1 2 2v5a2 2 0 0 1-2 2h-2"/><path d="M6 14h12v8H6z"/></svg>导出 PDF（打印）</button>
  </div>
  <iframe id="frame" title="投研报告预览" sandbox="allow-scripts allow-modals"></iframe>
</div>
</div>

<script>
const $ = id => document.getElementById(id);
const esc = s => String(s==null?'':s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const sleep = ms => new Promise(r => setTimeout(r, ms));
const asLines = s => String(s == null ? '' : s)
  .replace(/\s*([。！？；])\s*/g, '$1\n')
  .replace(/\n{2,}/g, '\n')
  .trim();
function setStatus(msg, err = false) {
  $('status').textContent = asLines(msg);
  $('status').className = err ? 'status err' : 'status';
}
function clearCandidates() {
  $('candidates').classList.add('hidden');
  $('candidates').innerHTML = '';
}
function showCandidates(msg, list) {
  clearCandidates();
  setStatus(msg, true);
  if (!Array.isArray(list) || !list.length) return;
  const box = $('candidates');
  box.innerHTML = '<div class="ct">请点选一个标的后重新生成：</div><div class="cl">' +
    list.map((c, i) => '<button type="button" class="cand" data-i="' + i + '">' +
      '<b>' + esc(c.name || c.code) + '</b><span>' + esc(c.code) + '</span>' +
      '<span class="mkt">' + (c.market === 'hk' ? '港股' : 'A股') + '</span></button>').join('') + '</div>';
  box.classList.remove('hidden');
  box.querySelectorAll('.cand').forEach(b => b.onclick = () => {
    const c = list[Number(b.dataset.i)];
    $('company').value = c.code;
    setMarket(c.market === 'hk' ? 'hk' : 'cn');
    clearCandidates();
    generate(false);
  });
}
let lastHtml = '';
let activeItem = null;
const historyList = [];
let stages = [];
const THEME_ORDER = ['dark', 'light', 'random'];
const THEME_ICON = {
  dark: '<svg viewBox="0 0 24 24"><path d="M20.5 14.2A8.5 8.5 0 0 1 9.8 3.5a8.5 8.5 0 1 0 10.7 10.7Z"/></svg>',
  light: '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>',
  random: '<svg viewBox="0 0 24 24"><rect x="3" y="3" width="18" height="18" rx="3"/><circle cx="8.5" cy="8.5" r="1" style="fill:currentColor;stroke:none"/><circle cx="15.5" cy="8.5" r="1" style="fill:currentColor;stroke:none"/><circle cx="12" cy="12" r="1" style="fill:currentColor;stroke:none"/><circle cx="8.5" cy="15.5" r="1" style="fill:currentColor;stroke:none"/><circle cx="15.5" cy="15.5" r="1" style="fill:currentColor;stroke:none"/></svg>'
};
const THEME_LABEL = { dark: '暗黑', light: '浅色', random: '随机' };
let themePref = localStorage.getItem('report_theme') || 'dark';
if (!THEME_ORDER.includes(themePref)) themePref = 'dark';
let activeTheme = 'dark';
const resolveTheme = p => p === 'random' ? (Math.random() < 0.5 ? 'dark' : 'light') : p;
function applyShell(t) {
  document.body.classList.toggle('dark', t === 'dark');
  $('frame').style.background = t === 'dark' ? '#0b1120' : '#f5f7fa';
}
function renderThemeBtn() {
  const next = THEME_ORDER[(THEME_ORDER.indexOf(themePref) + 1) % THEME_ORDER.length];
  $('themeIcon').innerHTML = THEME_ICON[themePref];
  $('themeText').textContent = THEME_LABEL[themePref];
  $('theme').title = `页面颜色：${THEME_LABEL[themePref]}（点击切换到${THEME_LABEL[next]}）`;
}
function setTheme(p) {
  themePref = p;
  localStorage.setItem('report_theme', p);
  activeTheme = resolveTheme(p);
  renderThemeBtn();
  applyShell(activeTheme);
}
renderThemeBtn();
activeTheme = resolveTheme(themePref);
applyShell(activeTheme);
$('theme').onclick = async () => {
  setTheme(THEME_ORDER[(THEME_ORDER.indexOf(themePref) + 1) % THEME_ORDER.length]);
  if (lastHtml) await generate(true);
};

const MARKET_HINT = {
  auto: '按代码/别名自动判断；两地上市默认 A 股',
  hk: '强制港股：5 位代码，港股别名表解析（HKD）',
  cn: '强制 A 股：6 位代码，沪深京别名表解析（CNY）'
};
const MARKET_LABEL = { auto: '自动识别', hk: '港股', cn: 'A股' };
const MARKET_PLACEHOLDER = {
  auto: '例如：贵州茅台、泡泡玛特、600519、09992、比亚迪港股',
  hk: '例如：泡泡玛特、腾讯、09992',
  cn: '例如：贵州茅台、宁德时代、600519'
};
const SOURCE_HINT = {
  auto: 'A 股默认先新浪、失败退东财，再 yfinance 兜底',
  sina: '强制新浪（AkShare 前复权）；失败会在审计中报错，不静默换源',
  em: '强制东财（AkShare 前复权）；失败会在审计中报错，不静默换源',
  yfinance: '跳过 AkShare 行情，直接用 yfinance 前复权日线'
};
const SOURCE_LABEL = { auto: '自动', sina: '新浪', em: '东财', yfinance: 'yfinance' };
let marketPref = localStorage.getItem('report_market') || 'auto';
if (!MARKET_LABEL[marketPref]) marketPref = 'auto';
let sourcePref = localStorage.getItem('report_quote_source') || 'auto';
if (!SOURCE_LABEL[sourcePref]) sourcePref = 'auto';
function syncSourceVisibility() {
  $('sourceLine').classList.toggle('hidden', marketPref === 'hk');
}
function setQuoteSource(s, save = true) {
  if (!SOURCE_LABEL[s]) s = 'auto';
  sourcePref = s;
  if (save) localStorage.setItem('report_quote_source', s);
  document.querySelectorAll('#quoteSource button').forEach(b => b.classList.toggle('on', b.dataset.source === s));
  $('sourceHint').textContent = SOURCE_HINT[s];
}
function setMarket(m, save = true) {
  if (!MARKET_LABEL[m]) m = 'auto';
  marketPref = m;
  if (save) localStorage.setItem('report_market', m);
  document.querySelectorAll('#market button').forEach(b => b.classList.toggle('on', b.dataset.market === m));
  $('marketHint').textContent = MARKET_HINT[m];
  $('company').placeholder = MARKET_PLACEHOLDER[m];
  syncSourceVisibility();
}
setQuoteSource(sourcePref, false);
setMarket(marketPref, false);
document.querySelectorAll('#market button').forEach(b => b.onclick = () => setMarket(b.dataset.market));
document.querySelectorAll('#quoteSource button').forEach(b => b.onclick = () => setQuoteSource(b.dataset.source));
document.querySelectorAll('.chip').forEach(c => c.onclick = () => {
  $('company').value = c.dataset.name;
  setMarket(c.dataset.market || 'auto');
  $('company').focus();
});
const BACKEND_HINT = {
  ollama: { model: 'qwen4-35b-a3b-dealign-q8（Ollama 默认）', base: 'http://127.0.0.1:11434', key: false, keyHolder: '无需填写' },
  deepseek: { model: 'deepseek-chat（默认）', base: 'https://api.deepseek.com/v1', key: true, keyHolder: '留空用服务端默认 Key（失败请检查 .env）' },
  openai: { model: 'gpt-4o-mini（默认）', base: 'https://api.openai.com/v1', key: true, keyHolder: 'sk-...（或留空用环境变量）' },
  auto: { model: '留空按后端默认', base: '留空按后端默认', key: true, keyHolder: '留空用服务端默认 Key' }
};
function syncBackendUI() {
  const hint = BACKEND_HINT[$('backend').value] || BACKEND_HINT.auto;
  $('apiKeyWrap').classList.toggle('hidden', !hint.key);
  $('llmBox').classList.toggle('key-on', hint.key);
  $('model').placeholder = hint.model;
  $('baseurl').placeholder = hint.base;
  $('apikey').placeholder = hint.keyHolder;
}
$('backend').onchange = syncBackendUI;
syncBackendUI();
$('llm').onchange = () => $('llmBox').classList.toggle('on', $('llm').checked);

const API_ROOT = location.protocol === 'file:' ? 'http://127.0.0.1:8765' : '';
async function api(path, body) {
  const res = await fetch(API_ROOT + path, body ? {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
  } : undefined);
  if (!res.ok) {
    if (res.status === 404 && path.startsWith('/api/job/')) throw new Error('任务不存在或已过期');
    throw new Error('服务返回 ' + res.status + '（请确认 Web 服务已启动）');
  }
  const text = await res.text();
  try { return JSON.parse(text); }
  catch (e) { throw new Error('服务返回了非 JSON 响应：' + text.slice(0, 80)); }
}

function renderSteps(active) {
  $('steps').innerHTML = stages.map((s, i) =>
    '<i class="' + (i < active ? 'done' : i === active ? 'now' : '') + '">' + esc(s) + '</i>').join('');
}

function setProgress(pct, label) {
  $('progressFill').style.width = pct + '%';
  $('progressStage').innerHTML = '<b>' + pct + '%</b> · ' + esc(label);
}

async function generate(silent = false) {
  const company = $('company').value.trim();
  if (!company) { if (!silent) setStatus('请输入公司名或代码。', true); return; }
  const btn = $('go'); if (!silent) btn.disabled = true;
  if (!silent) {
    setStatus('');
    clearCandidates();
    $('result').classList.add('hidden');
    $('progress').classList.add('on');
    $('progressFill').style.background = '';
    $('progressFill').style.width = '0%';
    $('progressStage').textContent = '正在创建任务…';
    $('steps').innerHTML = '';
  }
  const t0 = Date.now();
  const timer = silent ? null : setInterval(() => {
    $('progressTime').textContent = ((Date.now() - t0) / 1000).toFixed(1) + 's';
  }, 100);

  try {
    const start = await api('/api/report', {
      company, market: marketPref,
      quote_source: marketPref === 'hk' ? 'auto' : sourcePref,
      days: Number($('days').value) || 500,
      as_of: $('asof').value.trim() || '',
      demo: $('mode').value === 'demo',
      no_cache: $('nocache').checked,
      llm: $('llm').checked,
      llm_backend: $('backend').value,
      llm_model: $('model').value.trim(),
      llm_api_key: $('apikey').value.trim(),
      llm_base_url: $('baseurl').value.trim(),
      theme: activeTheme
    });
    if (Array.isArray(start.candidates) && start.candidates.length) {
      if (!silent) showCandidates(start.error || '请点选标的', start.candidates);
      return;
    }
    if (!start.job_id) throw new Error(start.error || '任务创建失败');

    let data = null;
    for (;;) {
      await sleep(300);
      const st = await api('/api/job/' + start.job_id);
      if (!silent && st.stages) { stages = st.stages; renderSteps(st.step || 0); }
      if (st.status === 'running') { if (!silent) setProgress(st.pct || 0, st.stage || '处理中…'); continue; }
      if (st.status === 'error') throw new Error(st.error || '生成失败');
      data = st.result;
      break;
    }
    if (data && Array.isArray(data.candidates) && data.candidates.length) {
      if (!silent) showCandidates(data.error || '请点选标的', data.candidates);
      return;
    }
    if (!data || !data.ok) throw new Error((data && data.error) || '生成失败');

    const item = Object.assign({id: Date.now() + '_' + Math.random().toString(36).slice(2, 6)}, data);
    if (!silent) {
      historyList.unshift(item);
      if (historyList.length > 10) historyList.pop();
    } else if (historyList.length) {
      historyList[0] = item;
    }
    showReport(item, silent);
    if (!silent) {
      $('progressFill').style.width = '100%';
      $('progressFill').style.background = 'var(--green)';
      $('progressStage').innerHTML = '<b>100%</b> · 生成完成';
      setStatus('生成完成，耗时 ' + data.elapsed + ' 秒。');
    }
  } catch (e) {
    if (silent) setStatus('主题切换失败：' + e.message, true);
    else {
      $('progressFill').style.background = 'var(--red)';
      $('progressStage').innerHTML = '<b>—</b> · 已中止';
      setStatus('生成失败：' + e.message, true);
    }
  } finally {
    if (timer) clearInterval(timer);
    if (!silent) btn.disabled = false;
  }
}
$('go').onclick = () => generate(false);

function showReport(data, silent = false) {
  activeItem = data;
  lastHtml = data.html;
  $('frame').srcdoc = data.html;
  $('downloadEv').disabled = !data.run_id;
  if (!silent) $('meta').innerHTML =
    '<span>公司 <b>' + esc(data.company || data.display) + '</b></span>' +
    '<span>代码 <b>' + esc(data.code) + '</b></span>' +
    '<span>市场 <b>' + esc(MARKET_LABEL[data.market] || '自动识别') + '</b></span>' +
    '<span>行情源 <b>' + esc(SOURCE_LABEL[data.quote_source] || '自动') + '</b></span>' +
    (data.as_of ? '<span>时点 <b>' + esc(data.as_of) + '</b></span>' : '') +
    '<span>收盘 <b>' + (data.close == null ? '—' : data.close) + '</b></span>' +
    '<span>日线 <b>' + data.bars + '</b> 根</span>' +
    '<span>口径 <b>TTM</b></span>' +
    '<span>取数 <b>' + (data.cache_hit ? '缓存' : '实时') + '</b></span>' +
    '<span>耗时 <b>' + data.elapsed + 's</b></span>' +
    '<span>归因 <b>' + esc(data.llm_used ? data.llm_backend : '模板') + '</b></span>' +
    '<span>审计 <b>' + data.audit_count + '</b> 项</span>' +
    '<span>完整度 <b>' + esc(data.data_quality || '—') + '</b></span>' +
    '<span>实际行情源 <b>' + esc(data.actual_quote_source || '—') + '</b></span>' +
    '<span>证据哈希 <b>' + esc(String(data.evidence_hash || '—').slice(0, 20)) + '</b></span>';
  $('result').classList.remove('hidden');
  renderHistory();
}

function histLabel(it) {
  const tag = it.as_of ? '@' + it.as_of : (it.data_mode === 'demo' ? '演示' : '最新');
  return (it.company || it.code) + '(' + it.code + ' · ' + tag + ')';
}

function renderHistory() {
  const bar = $('historyBar');
  if (!historyList.length) { bar.classList.add('hidden'); return; }
  bar.classList.remove('hidden');
  const btns = historyList.map((it, idx) =>
    '<button type="button" class="hist-item' + (activeItem && activeItem.id === it.id ? ' on' : '') +
    '" data-hidx="' + idx + '"><span>' + esc(it.company || it.code) + '</span>' +
    '<span class="sub">' + esc(it.code) + (it.as_of ? ' · ' + esc(it.as_of) : '') + '</span></button>'
  ).join('');
  let cmpHtml = '';
  if (historyList.length >= 2) {
    const opts = historyList.map((it, i) => '<option value="' + i + '">' + esc(histLabel(it)) + '</option>').join('');
    cmpHtml = '<div class="cmp-bar"><select id="cmpA">' + opts + '</select>' +
      '<span style="font-size:11px;color:var(--muted)">vs</span><select id="cmpB">' + opts + '</select>' +
      '<button type="button" class="ghost" id="cmpBtn">并排对比</button></div>';
  }
  bar.innerHTML = '<span class="hl">本次会话记录</span>' + btns + cmpHtml;
  bar.querySelectorAll('.hist-item').forEach(b => b.onclick = () => {
    const it = historyList[Number(b.dataset.hidx)];
    if (it) showReport(it, false);
  });
  if ($('cmpB')) $('cmpB').value = '1';
  if ($('cmpBtn')) $('cmpBtn').onclick = () => renderCompare(Number($('cmpA').value), Number($('cmpB').value));
}

function fmtNum(v, kind) {
  if (v == null || Number.isNaN(Number(v))) return '—';
  const n = Number(v);
  if (kind === 'pct') return (n * 100).toFixed(2) + '%';
  if (kind === 'yi') return (n / 100).toFixed(2) + ' 亿';
  if (kind === 'cap') return (n / 1e8).toFixed(2) + ' 亿';
  if (kind === 'x') return n.toFixed(2) + 'x';
  return n.toFixed(2);
}

function renderCompare(ia, ib) {
  const a = historyList[ia], b = historyList[ib];
  const panel = $('comparePanel');
  if (!a || !b) return;
  const ma = a.metrics || {}, mb = b.metrics || {};
  const specs = [
    ['最新收盘价', 'close', 'num'],
    ['总市值', 'market_cap', 'cap'],
    ['TTM 营业收入', 'revenue_ttm', 'yi'],
    ['TTM 净利润', 'net_income_ttm', 'yi'],
    ['毛利率 (TTM)', 'gross_margin', 'pct'],
    ['净利率 (TTM)', 'net_margin', 'pct'],
    ['ROE (TTM)', 'roe', 'pct'],
    ['OCF / 净利', 'ocf_to_ni', 'x'],
    ['PE (TTM 自算)', 'trailing_pe', 'x'],
    ['PE (Forward)', 'forward_pe', 'x'],
    ['卖方目标均价', 'target_mean', 'num'],
    ['核心档 B 中位价', 'zone_b_mid', 'num'],
    ['最大回撤', 'mdd', 'pct'],
    ['单日 VaR (95%)', 'var_95', 'pct'],
    ['Beta', 'beta', 'num'],
  ];
  const rows = specs.map(([label, key, kind]) => {
    const va = ma[key], vb = mb[key];
    let diff = '—', cls = '';
    if (va != null && vb != null && !Number.isNaN(Number(va)) && !Number.isNaN(Number(vb))) {
      const d = Number(va) - Number(vb);
      if (kind === 'pct') diff = (d >= 0 ? '+' : '') + (d * 100).toFixed(2) + 'pp';
      else if (kind === 'yi') diff = (d >= 0 ? '+' : '') + (d / 100).toFixed(2) + ' 亿';
      else if (kind === 'cap') diff = (d >= 0 ? '+' : '') + (d / 1e8).toFixed(2) + ' 亿';
      else diff = (d >= 0 ? '+' : '') + d.toFixed(2);
      cls = d > 0 ? 'cmp-up' : d < 0 ? 'cmp-down' : '';
    }
    return '<tr><td>' + esc(label) + '</td><td class="num">' + esc(fmtNum(va, kind)) +
      '</td><td class="num">' + esc(fmtNum(vb, kind)) + '</td><td class="num ' + cls + '">' + esc(diff) + '</td></tr>';
  }).join('');
  panel.innerHTML = '<div class="cmp-head"><h3>报告对比：' + esc(histLabel(a)) + ' vs ' + esc(histLabel(b)) +
    '</h3><button type="button" class="ghost" id="cmpClose">关闭对比</button></div>' +
    '<table class="cmp-tbl"><thead><tr><th>指标</th><th style="text-align:right">A：' + esc(histLabel(a)) +
    '</th><th style="text-align:right">B：' + esc(histLabel(b)) +
    '</th><th style="text-align:right">差值 (A − B)</th></tr></thead><tbody>' + rows + '</tbody></table>';
  panel.classList.remove('hidden');
  $('cmpClose').onclick = () => panel.classList.add('hidden');
}

$('download').onclick = () => {
  if (!lastHtml) return;
  const blob = new Blob([lastHtml], {type:'text/html;charset=utf-8'});
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a'); a.href = url;
  a.download = 'report_' + ($('company').value.trim().replace(/[^A-Za-z0-9\u4e00-\u9fa5]/g,'_') || 'stock') + '.html';
  a.click(); URL.revokeObjectURL(url);
};
$('downloadEv').onclick = () => {
  if (!activeItem || !activeItem.run_id) return;
  window.open(API_ROOT + '/api/evidence/' + encodeURIComponent(activeItem.run_id), '_blank');
};
$('copyMetrics').onclick = async () => {
  if (!activeItem) return;
  const payload = {
    company: activeItem.company, code: activeItem.code, as_of: activeItem.as_of,
    data_quality: activeItem.data_quality, audit_count: activeItem.audit_count,
    run_id: activeItem.run_id, evidence_hash: activeItem.evidence_hash,
    metrics: activeItem.metrics,
  };
  try {
    await navigator.clipboard.writeText(JSON.stringify(payload, null, 2));
    setStatus('已复制结构化指标摘要 JSON 到剪贴板。');
  } catch (e) {
    setStatus('复制失败：浏览器未授予剪贴板权限。', true);
  }
};
$('newtab').onclick = () => {
  if (!lastHtml) return;
  const w = window.open('', '_blank');
  if (w) w.document.write(lastHtml);
};
$('print').onclick = () => {
  const f = $('frame');
  if (f && f.contentWindow) { f.contentWindow.focus(); f.contentWindow.postMessage({__ic_print__:true}, '*'); }
};
$('company').addEventListener('keydown', e => { if (e.key === 'Enter') $('go').click(); });
</script>
</body>
</html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"[web] {fmt % args}", file=sys.stderr)

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        # 本地工具：允许 file:// 预览页与 WorkBuddy 内置浏览器（跨源）调用本机 API。
        # 仅回显请求的 Origin，不使用 '*'，避免凭据场景下浏览器拒绝。
        origin = self.headers.get("Origin")
        if origin and _is_local_origin(origin):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self) -> None:
        """跨源预检：file:// 或 WorkBuddy 预览代理发起 POST 前必然先走这里。"""
        self.send_response(204)
        origin = self.headers.get("Origin")
        if origin and _is_local_origin(origin):
            self.send_header("Access-Control-Allow-Origin", origin)
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _json(self, obj: dict[str, Any]) -> None:
        self._send(200, json.dumps(obj, ensure_ascii=False, allow_nan=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
        elif path == "/health":
            with ACTIVE_JOBS_LOCK:
                act = ACTIVE_JOBS
            self._json({"ok": True, "active_jobs": act, "max_concurrent_jobs": MAX_CONCURRENT_JOBS})
        elif path.startswith("/api/evidence/"):
            import os, re
            run_id = path.rsplit("/", 1)[-1]
            if not re.fullmatch(r"[A-Za-z0-9_-]{4,64}", run_id):
                self._send(400, b"Invalid run_id", "text/plain; charset=utf-8")
                return
            ev_path = os.path.join(rf.CACHE_DIR, "evidence", f"{run_id}.json")
            if not os.path.isfile(ev_path):
                self._send(404, b"Evidence not found", "text/plain; charset=utf-8")
                return
            with open(ev_path, "rb") as fh:
                data = fh.read()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Disposition", f'attachment; filename="evidence_{run_id}.json"')
            self.send_header("Cache-Control", "no-store")
            origin = self.headers.get("Origin")
            if origin and _is_local_origin(origin):
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
            self.end_headers()
            self.wfile.write(data)
        elif path.startswith("/api/job/"):
            job_id = path.rsplit("/", 1)[-1]
            with JOBS_LOCK:
                job = JOBS.get(job_id)
                snapshot = None if job is None else {
                    k: v for k, v in job.items() if k in
                    ("status", "pct", "stage", "step", "error", "result")
                }
            if snapshot is None:
                self._send(404,
                           json.dumps({"status": "error", "error": "任务不存在或已过期"},
                                      ensure_ascii=False, allow_nan=False).encode("utf-8"),
                           "application/json; charset=utf-8")
            else:
                snapshot["stages"] = list(rf.STAGES)
                self._json(snapshot)
        else:
            self._send(404, b"Not Found", "text/plain; charset=utf-8")

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if path != "/api/report":
            self._send(404, b"Not Found", "text/plain; charset=utf-8")
            return
        try:
            origin = self.headers.get("Origin")
            # 本地单人工具：拒绝 null（file://）与所有外部跨站来源；
            # 放行无 Origin（curl / 同源）以及 localhost / 127.0.0.1 / ::1 的任意端口。
            if origin and not _is_local_origin(origin):
                self._send(403, b"Forbidden", "text/plain; charset=utf-8")
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > MAX_BODY_BYTES:
                msg = f"请求体大小须在 1~{MAX_BODY_BYTES} 字节内".encode("utf-8")
                self._send(413, msg, "text/plain; charset=utf-8")
                return
            try:
                payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except (json.JSONDecodeError, UnicodeDecodeError):
                self._send(400, "请求体不是合法 JSON".encode("utf-8"), "text/plain; charset=utf-8")
                return
            if not str(payload.get("company") or "").strip():
                self._send(400, "请输入公司名或代码".encode("utf-8"), "text/plain; charset=utf-8")
                return
            if payload.get("days") is not None:
                try:
                    int(payload["days"])
                except (TypeError, ValueError):
                    self._send(400, "days 必须为整数".encode("utf-8"), "text/plain; charset=utf-8")
                    return
            _gc_jobs()
            job_id = uuid.uuid4().hex[:12]
            with JOBS_LOCK:
                JOBS[job_id] = {"status": "running", "pct": 0, "stage": "准备中", "step": 0}
            threading.Thread(target=_run_job, args=(job_id, payload), daemon=True).start()
            self._json({"job_id": job_id})
        except Exception as exc:  # noqa: BLE001
            self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}"})


def main() -> int:
    p = argparse.ArgumentParser(description="本地个股投研报告 Web 应用")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--host", default="127.0.0.1")
    a = p.parse_args()
    server = ThreadingHTTPServer((a.host, a.port), Handler)
    print(f"本地应用已启动：http://{a.host}:{a.port}", flush=True)
    print("按 Ctrl+C 停止", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止", flush=True)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
