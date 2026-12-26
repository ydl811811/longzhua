#!/usr/bin/env python3
"""
观察池重入条件扫描 — 每交易日收盘后跑一次（15:10）

设计（2026-11-23 老大拍板）：
  1. 复用 reversal_scan.py 的取数与均线工具，不再重写行情层
  2. 读 monitor_observed.yaml 中 status=watch_only 的条
  3. 按每条自己的 reactivate_rule 判定，而不是通用"触底反转"口径
     reactivate_rule 支持字段：
       above_ma:            需收盘站上的均线（5/10/20/30/60）
       no_new_low_days:     连续 N 个交易日不跌破 low_anchor
       low_anchor:          低点锚（一般是加入观察时的前低）
       volume_ratio_min:    当日成交量 / 20 日均量 的下限（1.0 = 不缩量）
       volume_ratio_max:    同上，上限（0.9 = 要求缩量回踩，用于 pullback 型观察票）
  4. 无 reactivate_rule 的历史观察票 → 默认规则（未创 20 日新低 + 站上 MA5 或 MA10）
  5. 全部规则满足 → READY，推飞书；部分满足 → NEAR，仅存档；都不满足 → NO，静默
  6. 结果写回 monitor_observed.yaml 的 last_scan 字段

用法：
  python3 scripts/observe_scan.py            # 正常跑（cron 用）
  python3 scripts/observe_scan.py --dry      # 只打印，不写回 yaml
  python3 scripts/observe_scan.py --code 159530   # 只扫指定标的
"""
import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, time as dtime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# ---------- 行情层（自包含，2026-11-23） ----------
# 原 reversal_scan.py 依赖 ~/.hermes/skills/a-stock-data/astock-common/scripts/common.py，
# 该 skill 已归档，import 会直接 ModuleNotFoundError。这里改为直接走腾讯接口。


def _mkt(code: str) -> str:
    code = str(code)
    if code.startswith(("5", "6", "9", "11", "13")):
        return "sh"
    if code.startswith(("4", "8")):
        return "bj"
    return "sz"


def _ths(code):
    """600519 -> 600519.SH / 000001 -> 000001.SZ / 8xx -> .BJ"""
    mk = _mkt(code)
    return f"{code}.{'SH' if mk == 'sh' else ('BJ' if mk == 'bj' else 'SZ')}"


def hithink_quote(codes):
    """同花顺批量快照（主源）。返回与 codes 同序的 dict 列表。"""
    by = {}
    ths = [_ths(c) for c in codes]
    for i in range(0, len(ths), 100):
        try:
            p = subprocess.run(["hithink-finance", "market", "snapshot",
                                "--thscodes", ",".join(ths[i:i + 100]), "--format", "json"],
                               capture_output=True, text=True, timeout=30)
            d = json.loads(p.stdout)
            for it in d.get("data", {}).get("item", []):
                if not it.get("last_price"):
                    continue
                by[it["ticker"]] = {
                    "code": it["ticker"],
                    "price": it["last_price"],
                    "prev_close": it.get("prev_price"),
                    "open": it.get("open_price"),
                    "high": it.get("high_price"),
                    "low": it.get("low_price"),
                    "change_pct": it.get("price_change_ratio_pct"),
                    "volume_shou": (it.get("volume") or 0) / 100,
                    "amount_wan": (it.get("turnover") or 0) / 1e4,
                    "src": "ths",
                }
        except Exception as e:
            print(f"[warn] 同花顺快照失败: {e}", file=sys.stderr)
    return [by.get(str(c)) or {"code": str(c), "error": "no_quote"} for c in codes]


def hithink_kline(code, days=90):
    """同花顺日线（前复权）。返回升序 [{date, open, close, high, low, volume(股)}]"""
    now = int(time.time() * 1000)
    start = now - int(days * 1.6) * 86400000
    try:
        p = subprocess.run(["hithink-finance", "--source", "remote", "market", "history",
                            "--thscode", _ths(code), "--start-ms", str(start), "--end-ms", str(now),
                            "--adjust", "forward", "--format", "json"],
                           capture_output=True, text=True, timeout=30)
        items = json.loads(p.stdout).get("data", {}).get("item", [])
    except Exception:
        return []
    out = []
    for r in items:
        if not r.get("close_price"):
            continue
        out.append({
            "date": datetime.fromtimestamp(r["date_ms"] / 1000).strftime("%Y-%m-%d"),
            "open": r["open_price"], "close": r["close_price"],
            "high": r["high_price"], "low": r["low_price"],
            "volume": r.get("volume") or 0,
        })
    return out


def hithink_fund_quote(codes):
    """同花顺 ETF/LOF 场内快照（market snapshot 不含基金）。返回与 codes 同序。"""
    by = {}
    ths = [_ths(c) for c in codes]
    for i in range(0, len(ths), 100):
        try:
            p = subprocess.run(["hithink-finance", "fund", "snapshot",
                                "--thscode", ",".join(ths[i:i + 100]), "--format", "json"],
                               capture_output=True, text=True, timeout=30)
            for it in json.loads(p.stdout).get("data", {}).get("item", []):
                if not it.get("last_price"):
                    continue
                by[it["ticker"]] = {
                    "code": it["ticker"],
                    "price": it["last_price"],
                    "prev_close": it.get("prev_price"),
                    "open": it.get("open_price"),
                    "high": it.get("high_price"),
                    "low": it.get("low_price"),
                    "change_pct": it.get("price_change_ratio_pct"),
                    "volume_shou": (it.get("volume") or 0) / 100,
                    "amount_wan": (it.get("turnover") or 0) / 1e4,
                    "src": "ths_fund",
                }
        except Exception as e:
            print(f"[warn] 同花顺基金快照失败: {e}", file=sys.stderr)
    return [by.get(str(c)) or {"code": str(c), "error": "no_quote"} for c in codes]


def tencent_quote(codes):
    """批量实时快照。返回与 codes 同序的 dict 列表。"""
    params = ",".join(_mkt(c) + str(c) for c in codes)
    url = f"https://qt.gtimg.cn/q={params}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    raw = urllib.request.urlopen(req, timeout=20).read().decode("gbk", errors="ignore")
    by_code = {}
    for line in raw.strip().split("\n"):
        if '="' not in line:
            continue
        f = line.split('="')[1].rstrip('";').split("~")
        if len(f) < 38:
            continue
        try:
            by_code[f[2]] = {
                "code": f[2],
                "name": f[1],
                "price": float(f[3]),
                "prev_close": float(f[4]),
                "open": float(f[5]),
                "high": float(f[33]),
                "low": float(f[34]),
                "change_pct": float(f[32]),
                "volume_shou": float(f[36] or 0),
                "amount_wan": float(f[37] or 0),
            }
        except (ValueError, IndexError):
            by_code[f[2]] = {"code": f[2], "error": "parse_error"}
    out = []
    for c in codes:
        out.append(by_code.get(str(c)) or {"code": str(c), "error": "no_quote"})
    return out


def fallback_kline(code, days=90):
    """日 K（前复权）。返回 [{date, open, close, high, low, volume(股)}]，升序。"""
    sym = _mkt(code) + str(code)
    url = (f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
           f"?param={sym},day,,,{int(days)},qfq")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    d = json.loads(urllib.request.urlopen(req, timeout=20).read().decode())
    k = (d.get("data") or {}).get(sym) or {}
    bars = k.get("qfqday") or k.get("day") or []
    out = []
    for b in bars:
        try:
            out.append({
                "date": b[0],
                "open": float(b[1]),
                "close": float(b[2]),
                "high": float(b[3]),
                "low": float(b[4]),
                "volume": float(b[5]) * 100,  # 手 → 股
            })
        except (ValueError, IndexError):
            continue
    return out


OBSERVED_FILE = os.path.expanduser("~/.hermes/stock-portfolio/monitor_observed.yaml")
ARCHIVE_DIR = os.path.expanduser("~/公共/观察池扫描")
ACTIVE_STATUS = "watch_only"


def load_observed(only_code=None):
    import yaml
    with open(OBSERVED_FILE) as f:
        d = yaml.safe_load(f) or {}
    out = []
    for p in d.get("observed", []) or []:
        if str(p.get("status", "")) != ACTIVE_STATUS:
            continue
        code = str(p.get("code", "")).strip()
        if not code:
            continue
        if only_code and code != str(only_code):
            continue
        out.append(p)
    return out


def ma(closes, n):
    return sum(closes[-n:]) / n if len(closes) >= n else sum(closes) / len(closes)


def atr14(klines):
    trs = []
    for i in range(1, len(klines)):
        h, l, pc = klines[i]["high"], klines[i]["low"], klines[i - 1]["close"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return sum(trs[-14:]) / 14 if trs else 0.0


STALE_DIST_MAX = 0.08   # 现价距最近触发位超过 8% → 条件过期，判 STALE


def _trading_minutes_elapsed(now=None):
    """已过交易分钟数（9:30-11:30 + 13:00-15:00 = 240 分钟/日），午休不计入。

    与 stock_monitor.py 的 trading_minutes_elapsed 同口径（不复用 import：
    本脚本刻意保持自包含，不 import stock_monitor —— 后者 import 时会 monkeypatch
    socket.getaddrinfo，在 kernel 里 import 两次就 RecursionError）。
    """
    now = now or datetime.now()
    t = now.time()
    mins = 0
    if t >= dtime(9, 30):
        end = min(t, dtime(11, 30))
        mins += (end.hour * 60 + end.minute) - (9 * 60 + 30)
    if t >= dtime(13, 0):
        end = min(t, dtime(15, 0))
        mins += (end.hour * 60 + end.minute) - (13 * 60)
    return max(0, mins)


def _intraday_vol_ratio(code, market, vols_hist):
    """盘中量比：当日累计量按已过交易分钟折算，再对标 20 日均量。

    ⚠️ 2026-12-22 修（口径 bug）：原实现用「当日累计量 ÷ 20 日全天均量」，
    盘中必然偏低 —— 10:00 只过了 1/4 的交易时间，累计量天然只有全天的 1/4。
    结果：量比条件（volume_ratio_min≥1.0）在盘中几乎永远判不通过，
    观察池里靠量比确认的票整天判 NEAR。实测 603876 10:41 累计 120,288 手 /
    20 日均量 182,807 手 = 0.66（判否），按分钟折算全日 ≈ 400,960 手 = 2.19 倍
    —— 实际是明显放量，判定完全反了。

    口径（与 stock_monitor.py 的 reduce_vol_min 闸一致）：
        折算全日量 = 当日累计量 ÷ 已过分钟 × 240
        量比 = 折算全日量 ÷ 20 日均量
    收盘后（已过分钟 = 240 或 0）折算自然等于累计量，与旧口径一致。

    单位核对（**错一个量级结论就反**）：
      - klines 的 volume = **股**（hithink market history 原生是股；
        fallback_kline 已把腾讯日 K 的手 ×100 转成股 —— 两个源同口径）
      - 腾讯分时的累计量 = **手**
      → 折算前必须把分时累计量 ×100 换成股再比。
        （口径依据：stock_monitor.py 同款闸已实测过 600728
         「20 日均量 552,939 手，两源一致」。）

    取不到分时数据 → 返回 None（判定层按「量比未知」处理，不静默当 0）。
    """
    if not vols_hist:
        return None
    vol20 = sum(vols_hist[-20:]) / 20          # 股
    if not vol20:
        return None
    elapsed = _trading_minutes_elapsed()
    if elapsed <= 0:
        # 开盘前 / 非交易时段：用最近一根（已收盘）的量，无折算意义
        return None
    prefix = "sh" if str(market) == "sh" else "sz"
    url = f"https://web.ifzq.gtimg.cn/appstock/app/minute/query?code={prefix}{code}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=12) as resp:
            d = json.loads(resp.read().decode("utf-8", "ignore"))
        rows = (((d.get("data") or {}).get(f"{prefix}{code}") or {})
                .get("data", {}).get("data") or [])
        if not rows:
            return None
        last = rows[-1].split()
        if len(last) < 3:
            return None
        cum_vol = float(last[2]) * 100        # 手 → 股
        projected = cum_vol / elapsed * 240
        return round(projected / vol20, 2)
    except Exception:
        return None


def evaluate(entry, quote, klines):
    """按 reactivate_rule 判定，返回 (verdict, checks, metrics, mode)"""
    price = quote["price"]
    closes = [k["close"] for k in klines]
    lows = [k["low"] for k in klines]
    vols = [k["volume"] for k in klines]
    rule = entry.get("reactivate_rule") or {}
    checks = []

    # 2026-12-22：量比分「盘中折算」与「收盘口径」两套。
    #   盘中（含未走完的当日 bar）→ 用折算量比；收盘后 → 用当日量 ÷ 20 日均量。
    #   vol_ratio_20d 保留旧字段名与旧口径（收盘口径），保持存档可回溯。
    vol_ratio_intraday = None
    today_str = datetime.now().strftime("%Y-%m-%d")
    is_today_bar = str(klines[-1].get("date", ""))[:10] == today_str
    # 分母只取**已收盘**的交易日：盘中当日 bar 是未走完的，混进 20 日均量会拉低分母、
    # 抬高量比，虚增放量程度。
    completed_vols = vols[:-1] if is_today_bar else vols
    elapsed = _trading_minutes_elapsed()
    if is_today_bar and elapsed > 0:
        vol_ratio_intraday = _intraday_vol_ratio(
            entry.get("code"), entry.get("market") or _mkt(entry.get("code")), completed_vols)
    # 收盘口径（旧字段名，保持存档可回溯）：当日量 ÷ 含当日的 20 日均量
    vol_ratio_close = (round(vols[-1] / (sum(vols[-20:]) / 20), 2)
                       if len(vols) >= 20 else None)
    # 判定用值：
    #   盘中 → 用折算量比；分时取不到则**判否并明说「量比取不到」**，
    #          绝不退回收盘口径（盘中用「部分日量 ÷ 全天均量」正是被修掉的那个 bug，
    #          退化路径不能把它请回来）。
    #   收盘后 → 用收盘口径（此时当日 bar 已完整，折算与收盘口径等价）。
    after_close = datetime.now().time() >= dtime(15, 0)
    if vol_ratio_intraday is not None:
        vol_ratio_effective = vol_ratio_intraday
    elif after_close:
        vol_ratio_effective = vol_ratio_close
    else:
        vol_ratio_effective = None

    metrics = {
        "price": price,
        "change_pct": quote.get("change_pct"),
        "ma5": round(ma(closes, 5), 4),
        "ma10": round(ma(closes, 10), 4),
        "ma20": round(ma(closes, 20), 4),
        "ma30": round(ma(closes, 30), 4),
        "ma60": round(ma(closes, 60), 4),
        "atr14": round(atr14(klines), 4),
        "low_20d": min(lows[-20:]),
        "vol_ratio_20d": vol_ratio_close,
        "vol_ratio_intraday": vol_ratio_intraday,
        "vol_ratio_effective": vol_ratio_effective,
    }

    if rule:
        # 条件①：站上均线
        if rule.get("above_ma"):
            n = int(rule["above_ma"])
            ref = ma(closes, n)
            ok = price > ref
            checks.append({"name": f"站上MA{n}", "ok": ok, "value": f"{price} vs {ref:.4f}"})
        # 条件②：连续 N 日不破低点锚
        if rule.get("no_new_low_days") and rule.get("low_anchor"):
            n = int(rule["no_new_low_days"])
            anchor = float(rule["low_anchor"])
            anchor_date = str(rule.get("since") or entry.get("added_at") or "")[:10]
            dated = [k for k in klines if str(k.get("date", ""))[:10] > anchor_date]
            if len(dated) < n:
                checks.append({
                    "name": f"连续{n}日不破{anchor}",
                    "ok": False,
                    "value": f"观察期 {len(dated)}/{n} 个交易日（锚点日 {anchor_date}）",
                })
            else:
                window = [k["low"] for k in dated[-n:]]
                ok = bool(window) and min(window) >= anchor
                checks.append({
                    "name": f"连续{n}日不破{anchor}",
                    "ok": ok,
                    "value": f"近{n}日最低 {min(window)}",
                })
        # 条件③：量能（下限=放量启动；上限=缩量回踩，2026-11-30 加）
        # ⚠️ 2026-12-22：用 vol_ratio_effective（盘中=按分钟折算），不是收盘口径。
        #   取不到（分时接口失败 / 非交易时段）→ None → 该条件判否并明说「量比取不到」，
        #   不把 None 当 0 静默判否。
        if rule.get("volume_ratio_min"):
            need = float(rule["volume_ratio_min"])
            vr = metrics["vol_ratio_effective"]
            if vr is None:
                checks.append({
                    "name": f"量比≥{need}",
                    "ok": False,
                    "value": "量比取不到（分时数据缺失）",
                })
            else:
                checks.append({
                    "name": f"量比≥{need}",
                    "ok": vr >= need,
                    "value": f"{vr}" + ("（盘中折算）" if metrics.get("vol_ratio_intraday") else ""),
                })
        if rule.get("volume_ratio_max"):
            cap = float(rule["volume_ratio_max"])
            vr = metrics["vol_ratio_effective"]
            if vr is None:
                checks.append({
                    "name": f"量比≤{cap}",
                    "ok": False,
                    "value": "量比取不到（分时数据缺失）",
                })
            else:
                checks.append({
                    "name": f"量比≤{cap}",
                    "ok": 0 < vr <= cap,
                    "value": f"{vr}" + ("（盘中折算）" if metrics.get("vol_ratio_intraday") else ""),
                })
        mode = "custom"
    else:
        # 默认规则：未创 20 日新低 + 站上 MA5 或 MA10
        no_new_low = lows[-1] >= metrics["low_20d"]
        above5 = price > metrics["ma5"]
        above10 = price > metrics["ma10"]
        checks.append({"name": "未创20日新低", "ok": no_new_low, "value": f"低{lows[-1]} vs {metrics['low_20d']}"})
        checks.append({"name": "站上MA5或MA10", "ok": above5 or above10, "value": f"MA5 {metrics['ma5']} / MA10 {metrics['ma10']}"})
        mode = "default"

    passed = sum(1 for c in checks if c["ok"])
    if checks and passed == len(checks):
        # 历史观察票没有显式 reactivate_rule，默认判据太宽，不作自动升级
        verdict = "READY" if mode == "custom" else "DEFAULT_OK"
    elif passed > 0:
        verdict = "NEAR"
    else:
        verdict = "NO"

    # ── 2026-11-27 加：条件过期检查 ────────────────────────────────
    # 触发参照位（MA20 / low_anchor）被现价远远甩开时，"条件满足"≠"重入机会"。
    # 例：603175 条件是不破 78.89，现价 101（+28%）——进去就是追高，不是重入。
    refs = []
    if rule.get("above_ma"):
        refs.append(("MA%s" % rule["above_ma"], ma(closes, int(rule["above_ma"]))))
    if rule.get("low_anchor"):
        refs.append(("低点锚", float(rule["low_anchor"])))
    if refs and verdict in ("READY", "DEFAULT_OK"):
        # ⚠️ 2026-12-22 修（口径 bug）：原代码 `nearest = min(r for r in refs if r)`
        #   取的是**数值最小**的那个 ref，与文档口径「MA20 与 low_anchor 取近端」
        #   不一致 —— low_anchor 通常比 MA20 低很多，于是永远选 low_anchor，
        #   现价距 low_anchor 的涨幅被误当成「距触发位」。
        #   实测观察池 13 条里有 5 条因此判错（002452 / 159299 / 603876 /
        #   301660 / 300302）：明明站在 MA20 上方只高 4~5%，却被判 STALE「追高」。
        #   正确口径：**取距现价最近的 ref**（哪个 ref 才是真正的重入触发位）。
        nearest_name, nearest = min(refs, key=lambda kv: abs(price / kv[1] - 1))
        dist = price / nearest - 1
        metrics["dist_to_trigger_pct"] = round(dist * 100, 1)
        metrics["trigger_ref"] = nearest_name
        metrics["trigger_ref_price"] = round(nearest, 4)
        if dist > STALE_DIST_MAX:
            verdict = "STALE"
            checks.append({
                "name": "条件过期",
                "ok": False,
                "value": (f"现价距最近触发位 {nearest_name} {nearest:.3f} 已 +{dist * 100:.1f}%"
                          f"（阈值 {STALE_DIST_MAX * 100:.0f}%），属追高不重入"),
            })
    return verdict, checks, metrics, mode


def scan(entries):
    if not entries:
        return []
    codes = [str(e["code"]) for e in entries]
    quotes = hithink_quote(codes)                      # 主源：同花顺股票
    missing = [i for i, q in enumerate(quotes) if q.get("error")]
    if missing:                                        # 缺口多为 ETF/LOF → 同花顺基金域
        fq = hithink_fund_quote([codes[i] for i in missing])
        for idx, q in zip(missing, fq):
            if not q.get("error"):
                quotes[idx] = q
        missing = [i for i, q in enumerate(quotes) if q.get("error")]
    if missing:                                        # 仍未取到 → 腾讯兜底
        tc = tencent_quote([codes[i] for i in missing])
        for idx, q in zip(missing, tc):
            quotes[idx] = q
        print(f"[info] 同花顺缺口 {len(missing)} 只，已用腾讯补", file=sys.stderr)
    results = []
    for entry, q in zip(entries, quotes):
        code = str(entry["code"])
        if not isinstance(q, dict) or q.get("error"):
            results.append({"code": code, "name": entry.get("name"), "verdict": "ERROR",
                            "error": (q or {}).get("error", "quote_error")})
            continue
        klines = hithink_kline(code, days=90) or fallback_kline(code, days=90)
        if not klines or len(klines) < 20:
            results.append({"code": code, "name": entry.get("name"), "verdict": "ERROR",
                            "error": "K线不足"})
            continue
        verdict, checks, metrics, mode = evaluate(entry, q, klines)
        results.append({
            "code": code,
            "name": entry.get("name"),
            "market": entry.get("market"),
            "verdict": verdict,
            "rule_mode": mode,
            "checks": checks,
            "metrics": metrics,
        })
    return results


def save_archive(results):
    os.makedirs(ARCHIVE_DIR, exist_ok=True)
    today = datetime.now().strftime("%Y-%m-%d")
    path = os.path.join(ARCHIVE_DIR, f"{today}_观察池扫描.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"date": today, "results": results}, f, ensure_ascii=False, indent=1)
    return path


def write_back(results):
    import yaml
    with open(OBSERVED_FILE) as f:
        d = yaml.safe_load(f) or {}
    today = datetime.now().strftime("%Y-%m-%d")
    n = 0
    for r in results:
        if r["verdict"] == "ERROR":
            continue
        for p in d.get("observed", []) or []:
            if str(p.get("code")) == str(r["code"]):
                p["last_scan"] = {
                    "date": today,
                    "price": r["metrics"]["price"],
                    "change_pct": r["metrics"]["change_pct"],
                    "verdict": r["verdict"],
                    "checks": r["checks"],
                    "ma20": r["metrics"]["ma20"],
                    "vol_ratio_20d": r["metrics"]["vol_ratio_20d"],
                }
                n += 1
                break
    if n:
        tmp = OBSERVED_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            yaml.safe_dump(d, f, allow_unicode=True, sort_keys=False, default_flow_style=False)
        os.replace(tmp, OBSERVED_FILE)
    return n


def already_in_watched(code):
    """该代码是否已在候选池（monitor_watched.yaml）。

    2026-12-10 加：同一代码可能因「多策略」跨两池并存 —— 例如 002017 东信和平
    右侧 reversal 策略在候选池（活锚，entry_max 跟随 MA60）、左侧 pullback 策略
    降级进了观察池（静态死锚）。这时观察池这条判 READY 若照常提示「改 waiting_* 入候选」，
    会与候选池已有的 reversal 条目重复，误导老大再升一次。
    返回 True → 该条只作存档，不再提示升级。
    """
    try:
        import yaml as _yaml
        p = os.path.expanduser(
            "~/.hermes/stock-portfolio/monitor_watched.yaml")
        if not os.path.exists(p):
            return False
        d = _yaml.safe_load(open(p, encoding="utf-8")) or {}
        for s in (d.get("watched") or []):
            if str(s.get("code")) == str(code):
                return True
    except Exception:
        return False
    return False


def print_report(results, mode="push"):
    ready = [r for r in results if r["verdict"] == "READY"]
    stale = [r for r in results if r["verdict"] == "STALE"]
    near = [r for r in results if r["verdict"] == "NEAR"]
    default_ok = [r for r in results if r["verdict"] == "DEFAULT_OK"]
    err = [r for r in results if r["verdict"] == "ERROR"]

    # 已在候选池的代码不再提示升级（多策略跨池场景）
    dup = [r for r in ready if already_in_watched(r["code"])]
    if dup:
        for r in dup:
            r["verdict"] = "IN_WATCHED"
            r["checks"].append({"name": "已在候选池",
                                "value": "同代码另有策略在候选池，不重复提示升级",
                                "ok": True})
    ready = [r for r in ready if r["verdict"] == "READY"]

    if mode == "push" and not ready:
        return ""  # 无 READY 静默

    lines = [f"# 观察池重入条件扫描 {datetime.now().strftime('%Y-%m-%d %H:%M')}", ""]
    if ready:
        lines.append(f"## ✅ 满足全部重入条件（{len(ready)} 只）")
        for r in ready:
            m = r["metrics"]
            lines.append(f"**{r['code']} {r['name']}** {m['price']} ({m['change_pct']:+.2f}%)")
            lines.append(f"- MA20 {m['ma20']} / MA60 {m['ma60']} / ATR14 {m['atr14']}")
            for c in r["checks"]:
                lines.append(f"- {'✅' if c['ok'] else '❌'} {c['name']}：{c['value']}")
            lines.append("- → 可按 ATR+结构位重算参数后改 waiting_* 入候选")
            lines.append("")
    if stale:
        lines.append(f"## ⛔ 条件过期（{len(stale)} 只，条件虽满足但现价已远离触发位，不进候选）")
        for r in stale:
            m = r["metrics"]
            why = next((c["value"] for c in r["checks"] if c["name"] == "条件过期"), "")
            lines.append(f"- {r['code']} {r['name']} {m['price']} ({m['change_pct']:+.2f}%)：{why}")
        lines.append("")
    if near:
        lines.append(f"## ⏳ 部分满足（{len(near)} 只，不推送时仅存档）")
        for r in near:
            m = r["metrics"]
            ok = [c["name"] for c in r["checks"] if c["ok"]]
            no = [c["name"] for c in r["checks"] if not c["ok"]]
            lines.append(f"- {r['code']} {r['name']} {m['price']}：已满足 {'/'.join(ok) or '无'}；缺 {'/'.join(no)}")
        lines.append("")
    if default_ok and mode == "verbose":
        lines.append(f"## 📎 默认判据达标（{len(default_ok)} 只，无显式规则，不作自动升级）")
        for r in default_ok:
            m = r["metrics"]
            lines.append(f"- {r['code']} {r['name']} {m['price']} ({m['change_pct']:+.2f}%)：未创20日新低 + 站上MA5/MA10")
        lines.append("")
    if err:
        lines.append(f"## ⚠️ 取数失败（{len(err)} 只）")
        for r in err:
            lines.append(f"- {r['code']} {r.get('name')}：{r.get('error')}")
        lines.append("")
    lines.append("---")
    lines.append("数据：同花顺行情（缺口回退腾讯）+ 同花顺日K（回退新浪）| 规则：monitor_observed.yaml#reactivate_rule")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true", help="不写回 yaml")
    ap.add_argument("--code", help="只扫某只")
    ap.add_argument("--verbose", action="store_true", help="无 READY 也打印全部结果")
    args = ap.parse_args()

    entries = load_observed(args.code)
    if not entries:
        print("[warn] 观察池无可扫描条目")
        return 0

    results = scan(entries)
    path = save_archive(results)
    if not args.dry:
        n = write_back(results)
        sys.stderr.write(f"[写回] {n}/{len(results)} → {OBSERVED_FILE}\n")
    sys.stderr.write(f"[存档] {path}\n")

    report = print_report(results, mode="verbose" if args.verbose else "push")
    if report:
        print(report)
        print(f"(存档: {path})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
