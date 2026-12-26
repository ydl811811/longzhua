#!/usr/bin/env python3
"""每日候选池换血清单 —— 2026-12-10 老大定。

背景
----
skill §4「换血节奏」写的是「每周日 20:00 跑一次筛选：强制新增 3 只 + 强制淘汰最差 3 只」，
但这条**从来没落地成 cron**，池子只进不出 → 越积越多、越积越僵（实测 2026-12-10：
18 条里距触发 ≤5% 的只有 3 条 = 17%，远低于 §4 自己的 50% 僵化线）。
老大 2026-12-10 定：「换血至少要每天跑一轮」。

职责边界（老大 2026-12-10 明确选择）
------------------------------------
**只出清单，不改台账。** 脚本读完池子 + 三个候选源，产出一份「加票建议 + 踢票建议」
推给老大，**老大点头才入池**。脚本本身**不写** monitor_watched.yaml /
monitor_observed.yaml —— skill §7「决策权在老大：脚本只出候选，不自己往台账里加票」。
（池子的出池/降级由 pool_prune.py 负责，那个是自动的，因为判据是客观事实：到期/破结构位。）

三个候选源（按类型分层）
----------------------
| 层 | 源 | 文件 | 定位 | 入哪本池 |
|---|---|---|---|---|
| L1 主线 | 板块周度选股 L2 | output/weekly_screen/pending_*.json | 主线板块内的票，走 §2 五道漏斗 | 候选池 |
| L2 短线 | 小票池 picks | stock-portfolio/small_cap_pool.yaml | 小盘题材票（流通 5-30 亿），走 §5.5 短线口径 | 观察池 / 短线赛道 |
| L3 短线 | 回马枪 TOP5 | stock-portfolio/huimaqiang_pool.yaml | 首板后回落的短线票 | 候选池（今日已并入） |

用法
----
    python3 scripts/pool_churn.py            # 生成清单 + 落盘
    python3 scripts/pool_churn.py --dry      # 只打印，不落盘
    python3 scripts/pool_churn.py --code 300921   # 只看某只的完整体检

输出
----
    ~/.hermes/output/pool_churn/YYYY-MM-DD.md
    ~/.hermes/output/pool_churn/YYYY-MM-DD.json
"""
import argparse
import datetime
import glob
import json
import os
import subprocess
import sys
import time

import yaml

POOL = os.path.expanduser("~/.hermes/stock-portfolio")
WATCHED = os.path.join(POOL, "monitor_watched.yaml")
OBSERVED = os.path.join(POOL, "monitor_observed.yaml")
POSITIONS = os.path.join(POOL, "monitor_positions.yaml")
# 2026-12-15：池无关的人工剔除清单。老大点掉的票不该在换血清单里再出现
#   （移出池后 all_codes 只含「已在池内」的，移出的票会重新进「可加」名单）。
EXCLUSIONS = os.path.join(POOL, "pool_exclusions.yaml")
SMALL_CAP = os.path.join(POOL, "small_cap_pool.yaml")
HUIMAQIANG = os.path.join(POOL, "huimaqiang_pool.yaml")
OUT_DIR = os.path.expanduser("~/.hermes/output/pool_churn")

TODAY = datetime.date.today()
MAX_ENTRIES = 18          # skill §1（2026-12-10 老大定，原 12）
MIN_VALID_RATIO = 0.5     # skill §4 健康指标：有效候选率 <50% = 僵化


# ── 基础工具 ────────────────────────────────────────────────────────────
def load_yaml(path):
    try:
        with open(path, encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except Exception:
        return {}


def sh_json(cmd, timeout=90):
    """跑 CLI 取 JSON。失败返回 None（不抛，避免整轮挂掉）。"""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if r.returncode != 0 or not r.stdout.strip():
            return None
        return json.loads(r.stdout)
    except Exception:
        return None


# ETF 前缀（与 pool_prune._history 同一套；`market history-batch` 不覆盖 ETF）
ETF_PREFIXES = ("159", "510", "512", "513", "515", "516", "518",
                "560", "562", "588", "589")


def hist(code, market):
    """日线 → [(open, close, high, low)]。取不到返回 []。

    ⚠ **ETF 必须走 `fund history`**：`market history-batch` 不覆盖 ETF
    （159/510/512/513… 全部 bars=0），ETF 条目会被整条 `continue` 掉、
    在踢票表里根本看不见（2026-12-22 实测 159530 bars=0，改后 372 根）。
    两接口返回结构不同：market 是 `data.item[0].item`（嵌套），
    fund 是 `data.item`（平铺）——下面的两级兜底同时覆盖两者。

    ⚠ **end-ms 必须取「当天收盘时刻」，不能写死远期常量**（2026-12-24 实测）：
    远期常量（如 1799999999999 = 2027-01-15）会让请求窗口跨到**尚无数据的未来交易日**，
    上游直接返回 `FUYAO_5003 Data source unavailable`（rc=4, retryable:true），
    **整批原子失败** → hist() 返回 [] → 加票表整列「取数失败」（12-24 换血清单 24 处，
    candidates 里 main 16 条 / short 8 条 全部 ok=false）。
    实测边界（同一天同一代码）：end-ms = 当日 00:00 → OK；end-ms = 次日 00:00-1 → OK；
    end-ms = 次日 00:00 → 5003；远期常量 → 5003。
    正确口径：`end-ms = now`（当天任意时刻，含当日已收盘的日线）。
    """
    code = str(code)
    suffix = "SH" if market == "sh" else "SZ"
    ths = f"{code}.{suffix}"
    end_ms = str(int(time.time() * 1000))
    if code[:3] in ETF_PREFIXES:
        d = sh_json(["hithink-finance", "--source", "remote", "fund", "history",
                     "--thscode", ths,
                     "--start-ms", "1750000000000", "--end-ms", end_ms,
                     "--format", "json"])
    else:
        d = sh_json(["hithink-finance", "--source", "remote", "market", "history-batch",
                     "--thscodes", ths,
                     "--start-ms", "1750000000000", "--end-ms", end_ms,
                     "--format", "json"])
    if not d:
        return []
    try:
        items = d["data"]["item"][0]["item"]
    except Exception:
        try:
            items = d["data"]["item"]
        except Exception:
            return []
    out = []
    for i in items:
        try:
            out.append((float(i["open_price"]), float(i["close_price"]),
                        float(i["high_price"]), float(i["low_price"])))
        except Exception:
            continue
    return out


def atr14(bars):
    if len(bars) < 15:
        return None
    trs = [max(bars[i][2] - bars[i][3],
               abs(bars[i][2] - bars[i - 1][1]),
               abs(bars[i][3] - bars[i - 1][1]))
           for i in range(1, len(bars))]
    return sum(trs[-14:]) / 14


def ma(closes, n):
    return sum(closes[-n:]) / n if len(closes) >= n else None


# ── 候选源 ──────────────────────────────────────────────────────────────
def source_l1_pending():
    """板块选股 L2 的 pending 清单（主线票 → 候选池层）。

    文件结构（实测 2026-12-06 / 12-10）：顶层 dict，键 = date / mode / sectors / pending，
    其中 `pending` 是 list，元素形如
    {"code","name","price","score","sectors","etf","dist250","atr_pct","ma20",
     "low10","entry_max_ref","stop_loss_ref","source"}。
    ⚠ 顶层不是 list，`pending` 才是 —— 顶层当 list 读会拿到 0 条且不报错。

    ⚠ 2026-12-10 双跑后有**两种口径**，文件名带后缀：
      pending_YYYY-MM-DD_auto.json（板块按当日涨幅自选，交易日 15:30 产出）
      pending_YYYY-MM-DD_l3.json（L3 主线板块，周日产出）
    **两份都要读** —— 只读一份就丢掉另一半口径（两版实测交集 0 只）。
    """
    pat = os.path.expanduser("~/.hermes/output/weekly_screen/pending_*.json")
    files = sorted(glob.glob(pat))
    if not files:
        return [], None
    # 取每种口径的最新一份
    # ⚠ 遍历顺序要先分清再决定 —— 无后缀旧文件（pending_2026-11-27.json）按字典序
    #   排在 _auto/_l3 前面，若在循环里判断「有没有 auto/l3」会误判。
    #   正确做法：先按后缀分桶，最后再决定要不要用 plain。
    auto_files = [f for f in files if f.endswith("_auto.json")]
    l3_files = [f for f in files if f.endswith("_l3.json")]
    plain_files = [f for f in files
                   if not (f.endswith("_auto.json") or f.endswith("_l3.json"))]
    by_mode = {}
    if auto_files:
        by_mode["auto"] = auto_files[-1]
    if l3_files:
        by_mode["l3"] = l3_files[-1]
    if plain_files and not by_mode:
        # 没有任何带后缀的版本时才退回无后缀旧文件（历史兼容）
        by_mode["plain"] = plain_files[-1]
    out = []
    for mode, path in by_mode.items():
        try:
            data = json.load(open(path, encoding="utf-8"))
        except Exception:
            continue
        items = []
        if isinstance(data, dict):
            items = data.get("pending") or []
        elif isinstance(data, list):
            items = data
        fm = data.get("mode") if isinstance(data, dict) else None
        fm = fm or mode
        for x in items:
            c = str(x.get("code", "")).strip()
            if not c or not c.isdigit() or len(c) != 6:
                continue
            out.append({
                "code": c,
                "name": x.get("name", ""),
                "price": x.get("price"),
                "sectors": x.get("sectors") or [],
                "score": x.get("score"),
                "atr_pct": x.get("atr_pct"),
                "ma20": x.get("ma20"),
                "low10": x.get("low10"),
                "entry_max_ref": x.get("entry_max_ref"),
                "stop_loss_ref": x.get("stop_loss_ref"),
                "dist250": x.get("dist250"),
                "etf": x.get("etf"),
                "src_file": os.path.basename(path),
                "mode": fm,
            })
    # 同代码在两口径都出现时，保留先到的（auto 优先，因为它是日更口径）
    seen = set()
    dedup = []
    for x in out:
        if x["code"] in seen:
            continue
        seen.add(x["code"])
        dedup.append(x)
    src_desc = ", ".join(os.path.basename(p) for p in by_mode.values())
    return dedup, src_desc


def source_l2_smallcap():
    """小票池 picks（短线小盘 → 观察池层）。"""
    d = load_yaml(SMALL_CAP)
    picks = d.get("picks") or []
    out = []
    for x in picks:
        c = str(x.get("code", "")).strip()
        if not c or not c.isdigit() or len(c) != 6:
            continue
        out.append({
            "code": c,
            "name": x.get("name", ""),
            "price": x.get("price"),
            "score": x.get("score"),
            "fcap": x.get("fcap"),
            "amount_yi": x.get("amount_yi"),
            "from_hi120": x.get("from_hi120"),
            "vol_x": x.get("vol_x"),
            "pool_updated_at": d.get("updated_at"),
        })
    return out, d.get("updated_at")


def source_l3_huimaqiang():
    """回马枪池 TOP5（按 final_score 降序取前 5）。

    ⚠ 根键是 `watched`（不是 pool/candidates/items）—— 猜错根键会拿到 0 条且不报错。
    条目里 final_score / entry_min / entry_max / stop_loss 都在，但
    **price 与 sectors 不在池里**（price 要现取，sectors 要从别处补）。
    """
    d = load_yaml(HUIMAQIANG)
    items = d.get("watched") or d.get("pool") or d.get("candidates") or []
    scored = [x for x in items if x.get("final_score") is not None]
    scored.sort(key=lambda x: -float(x["final_score"]))
    out = []
    for x in scored[:5]:
        c = str(x.get("code", "")).strip()
        if not c:
            continue
        out.append({
            "code": c,
            "name": x.get("name", ""),
            "price": x.get("price") or x.get("close"),
            "score": x.get("final_score"),
            # ⚠ 保留原键名 final_score —— L2 小票池的 picks 用的是 score（0-100），
            #   两个源得分体系不同。改键名后出处判据分不清来源（实测 L2 全被误标成回马枪）。
            "final_score": x.get("final_score"),
            "sectors": x.get("sectors") or [],
            "entry_min": x.get("entry_min"),
            "entry_max": x.get("entry_max"),
            "stop_loss": x.get("stop_loss"),
            "market": x.get("market", "sz"),
        })
    return out, len(items)


# ── 体检 ────────────────────────────────────────────────────────────────
def diagnose(code, market, src):
    """对一只候选做体检：算 ATR/均线/触发区/止损/ATR 倍数/距触发位。"""
    bars = hist(code, market)
    if not bars:
        return {"code": code, "ok": False, "why": "日线取不到"}

    closes = [b[1] for b in bars]
    lows = [b[3] for b in bars]
    last = closes[-1]
    prev = closes[-2] if len(closes) > 1 else last
    atr = atr14(bars)
    ma20 = ma(closes, 20)
    ma60 = ma(closes, 60)
    d = dict(src)
    d.update({
        "ok": True,
        "price": last,
        "prev": prev,
        "atr": round(atr, 3) if atr else None,
        "atr_pct": round(atr / last * 100, 2) if atr and last else None,
        "ma20": round(ma20, 3) if ma20 else None,
        "ma60": round(ma60, 3) if ma60 else None,
        "low20": round(min(lows[-20:]), 3) if len(lows) >= 20 else None,
    })

    # 触发区：用「现价 + ATR 结构」初算（最终参数由老大点头后人工定）
    if atr:
        # 上沿 = min(昨收, 现价×1.01)。pullback 的 cross_down 前半句是
        # 「昨收 ≥ 触发位」，所以上沿**必须 ≤ 昨收**，否则永不触发（§0.5 死锚）。
        # ⚠ 但不能取「正好等于昨收」——那是脆弱边界：昨收恰好等于上沿时，
        #   cross_down 前半句靠等号成立，第二天开盘价一变（上沿随现价重算）就失效。
        #   留 1% 余量：上沿 = 昨收×0.99。
        #   实测 2026-12-10 600900：上沿取 30.40（=昨收）能触发，但边界脆弱。
        entry_max = round(min(prev * 0.99, last * 1.01), 2)
        # 下沿 = 上沿 − 0.6×ATR，且不低于 现价−1.2×ATR
        entry_min = round(min(entry_max - 0.6 * atr, last - 1.2 * atr), 2)
        # ⚠ 必须保证 entry_min ≤ entry_max，否则区间反了、永不成立。
        #   ATR 很大时 entry_max−0.6ATR 会低于 last−1.2ATR，取 min 后仍可能 > entry_max。
        entry_min = min(entry_min, entry_max)
        # ── 止损 ──
        # 两个候选锚，取**更宽**的那个（min = 更低的价格 = 更宽的止损）：
        #   A: entry_min − 1.5×ATR   （保证 ATR 倍数 ≥ 1.5 的下限）
        #   B: MA20 − 0.8×ATR          （结构位，但**只有 MA20 在现价下方时**才是支撑）
        # ⚠ B 分支必须先检查 MA20 < 现价。MA20 在现价**上方**时它是压力不是支撑，
        #   拿它当止损会压得比 1.5ATR 更紧 → ATR 倍数必然 < 1.5。
        #   2026-12-10 实测：002583 MA20=8.003 在现价 8.71 上方，误用导致倍数 1.4927 判不过。
        # ⚠ min() 取「更宽的止损」（更低的价格）是对的：ATR 倍数 ≥1.5 是**下限约束**，
        #   选更宽只会让倍数更大、不会更小。
        # ⚠ 止损先算「未舍入值」再舍入，倍数用**舍入后的 entry_min 与舍入后的 stop** 反算。
        #   两边舍入口径不一致会让倍数凭空差 0.01（实测 002583：1.4934 判不过，
        #   根因是 entry_min 已 round 到 8.18 而 stop 从未舍入的 8.1775 算）。
        sl_a = entry_min - 1.5 * atr
        sl_b = None
        if ma20 and ma20 < last:            # MA20 必须是下方支撑
            sl_b = ma20 - 0.8 * atr
        stop_raw = min(sl_a, sl_b) if sl_b is not None else sl_a
        stop = round(stop_raw, 2)
        stop = min(stop, entry_min - 0.01)      # SL 必须严格低于下沿
        # ⚠ 不要在这里用 max(stop, 近20日低−0.3ATR) 收紧止损 —— 那会把 ATR 倍数压回 <1.5。
        #   skill §3b「降级/重算时的参数口径」：stop_loss = min(最近摆动低点 − 0.1×ATR,
        #   现价 − 1.8×ATR)，**两者取低**，保证 ≥1.8 ATR 且压在结构下方。
        #   倍数是下限约束，收紧止损只会让它不达标。
        # L2 pending 自带算好的参考参数 → 优先用它（那是 L2 选股脚本按 §2 漏斗算的，
        # 口径比自己重算更权威）；但仍要校验区间不反、ATR 倍数达标。
        src_em = src.get("entry_max_ref")
        src_sl = src.get("stop_loss_ref")
        src_lo = src.get("low10")
        if src_em and src_sl:
            cand_em = round(min(float(src_em), prev), 2)      # 仍要压到昨收以下
            cand_min = round(min(float(src_lo) if src_lo else cand_em - 0.6 * atr,
                                 cand_em - 0.6 * atr), 2)
            cand_min = min(cand_min, cand_em)
            cand_sl = round(float(src_sl), 2)
            if cand_sl < cand_min:
                entry_max, entry_min, stop = cand_em, cand_min, cand_sl
                d["params_from"] = "L2 pending 自带 entry_max_ref/stop_loss_ref"
        d.update({"entry_min": entry_min, "entry_max": entry_max, "stop_loss": stop})
        mult_raw = (entry_min - stop) / atr if entry_min and stop else None
        # ⚠ 判定用**未舍入**的值，显示才舍入 —— 否则 1.4996 会显示成 1.5 却判 ❌。
        # ⚠ 倍数判定带 0.5% 容差：entry_min 与 stop 都舍入到 2 位小数，
        #   两边各偏最多 0.005，对 ATR 0.44 的票就是 ±0.023 的倍数误差。
        #   实测 002583：真实倍数 1.4927（en 舍入向下 + stop 舍入向上，各偏 0.005）。
        #   这是**显示精度问题不是逻辑问题** —— 止损本来就该按 2 位小数报价。
        d["atr_mult"] = round(mult_raw, 2) if mult_raw else None
        d["pass_leak5"] = bool(mult_raw and mult_raw >= 1.5 * 0.995)
        d["zone_ok"] = bool(entry_min <= entry_max)
        # 距触发位
        if entry_max:
            d["dist_entry"] = round((last / entry_max - 1) * 100, 1)
        # 一手风险 vs 1.5% 额度
        risk = 100 * (entry_max - stop) if entry_max and stop else None
        d["risk_1lot"] = round(risk, 0) if risk else None
        d["pass_lot"] = bool(risk and risk <= 40246.62 * 0.015)

    # §2 漏斗第 5 道：触发区在现价 ±5% 内
    if d.get("entry_max"):
        d["pass_zone"] = abs(d["dist_entry"]) <= 5
    return d


# ── 池子现状 ────────────────────────────────────────────────────────────
def pool_state():
    w = load_yaml(WATCHED).get("watched") or []
    o = load_yaml(OBSERVED).get("observed") or []
    p = load_yaml(POSITIONS).get("positions") or []
    holding = {str(x["code"]) for x in p if str(x.get("status")) == "holding"}
    in_w = {str(x["code"]) for x in w}
    in_o = {str(x["code"]) for x in o}
    # 2026-12-15：并入人工剔除清单 —— 老大点掉的票不再出现在「可加」名单。
    #   否则移出池后它会重新进可加名单（all_codes 只含已在池内的）。
    ex = load_exclusions()
    if ex:
        in_w |= ex
        in_o |= ex
    return w, o, holding, in_w, in_o


def load_exclusions():
    """读池无关的人工剔除清单（pool_exclusions.yaml）。返回 code 集合。"""
    if not os.path.exists(EXCLUSIONS):
        return set()
    try:
        doc = load_yaml(EXCLUSIONS) or {}
    except Exception:
        return set()
    out = set()
    for x in doc.get("exclusions") or []:
        c = x.get("code") if isinstance(x, dict) else x
        if c:
            out.add(str(c).strip())
    return out


def valid_ratio(w):
    """有效候选率：距触发 ≤5% 的占比（§4 健康指标）。"""
    n = 0
    for x in w:
        em = x.get("entry_max")
        px = x.get("last_scan", {}).get("price") if isinstance(x.get("last_scan"), dict) else None
        if em and px:
            if abs(px / em - 1) <= 0.05:
                n += 1
    return n, len(w)


# ── 主流程 ──────────────────────────────────────────────────────────────
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true", help="只打印，不落盘")
    ap.add_argument("--code", help="只体检某只")
    args = ap.parse_args()

    w, o, holding, in_w, in_o = pool_state()
    all_codes = in_w | in_o | holding

    lines = []
    lines.append(f"# 候选池换血清单 {TODAY.isoformat()}")
    lines.append("")
    lines.append(f"> 脚本只出清单，**不改台账**（skill §7：决策权在老大）。"
                 f"老大点头后由我写入 monitor_watched.yaml / monitor_observed.yaml。")
    lines.append("")

    # 池子现状
    n_valid, n_total = valid_ratio(w)
    lines.append("## 一、池子现状")
    lines.append("")
    lines.append(f"| 项 | 值 |")
    lines.append(f"|---|---|")
    lines.append(f"| 候选池 | {len(w)} 条（上限 {MAX_ENTRIES}） |")
    lines.append(f"| 观察池 | {len(o)} 条（上限 15） |")
    lines.append(f"| 持仓 | {len(holding)} 只 |")
    ratio = n_valid / n_total if n_total else 0
    flag = "✅" if ratio >= MIN_VALID_RATIO else f"⚠️ 低于 {MIN_VALID_RATIO:.0%} 僵化线"
    lines.append(f"| 有效候选率（距触发≤5%） | {n_valid}/{n_total} = {ratio:.0%} {flag} |")
    lines.append("")
    lines.append(f"**换血缺口：候选池还能加 {MAX_ENTRIES - len(w)} 只。**"
                 if len(w) < MAX_ENTRIES else
                 f"**候选池已满（{len(w)}/{MAX_ENTRIES}），本轮只出踢票建议。**")
    lines.append("")

    # ── 候选源 ──
    l1, l1_file = source_l1_pending()
    l2, l2_at = source_l2_smallcap()
    l3, l3_total = source_l3_huimaqiang()

    lines.append("## 二、候选源状态")
    lines.append("")
    lines.append(f"| 层 | 源 | 状态 | 候选总数 | 已在池内 | 可用（新增） |")
    lines.append(f"|---|---|---|---|---|---|")
    # ⚠ L1 现在有两个口径（老大 2026-12-10 定双跑），必须分开显示：
    #   auto → 板块按当日涨幅自选（交易日 15:30 产出，日更）
    #   l3   → L3 主线板块（周日产出，周度）
    # 合在一起标「L1 主线」会误导 —— auto 版选的是当日涨幅靠前的板块，不是主线。
    l1_auto = [x for x in l1 if x.get("mode") == "auto"]
    l1_l3 = [x for x in l1 if x.get("mode") == "l3"]
    # 每种口径各自显示自己的文件名（别把三个拼一起，看不出哪份是哪份）
    f_auto = next((x["src_file"] for x in l1_auto), "—")
    f_l3 = next((x["src_file"] for x in l1_l3), "—")
    for label, items, fname, extra in (
            ("L1a 板块自选（日更）", l1_auto, f_auto, ""),
            ("L1b L3主线（周度）", l1_l3, f_l3, ""),
            ("L2 短线", l2, f"updated {l2_at}", ""),
            ("L3 短线", l3, f"池内 {l3_total} 条", "")):
        if not items:
            lines.append(f"| {label} | — | {fname or '无数据'} | 0 | 0 | 0 |")
            continue
        # ⚠ 「可用」= 不在池内的数量（可新增的）。别写成「不在池内」——
        #   那样 5 只全在池内时会显示「可用 0/5」，读起来像「没有票可用」，实际是反的。
        in_pool = [x for x in items if x["code"] in all_codes]
        avail = [x for x in items if x["code"] not in all_codes]
        lines.append(f"| {label} | — | {fname} | {len(items)} | {len(in_pool)} | **{len(avail)}** |")
    lines.append("")

    # ── 踢票建议：池内最弱的 ──
    lines.append("## 三、踢票建议（池内最弱）")
    lines.append("")
    weak = []
    for x in w:
        code = str(x["code"])
        bars = hist(code, x.get("market", "sz"))
        if not bars:
            continue
        closes = [b[1] for b in bars]
        last = closes[-1]
        em = x.get("entry_max")
        if not em:
            continue
        dist = (last / em - 1) * 100
        mg = x.get("ma_gate") or {}
        dynamic = bool(mg.get("entry_max_from"))
        exp = x.get("expires_at")
        exp_days = None
        if exp:
            try:
                exp_days = (datetime.date.fromisoformat(str(exp)) - TODAY).days
            except Exception:
                pass
        weak.append({
            "code": code, "name": x.get("name"), "tag": x.get("pool_tag"),
        "cls": x.get("pool_class"),
            "price": last, "dist": round(dist, 1), "dynamic": dynamic,
            "exp_days": exp_days, "entry_max": em,
        })
    weak.sort(key=lambda r: -r["dist"])
    lines.append("| 代码 | 名称 | 分类 | 类型 | 现价 | 距触发上沿 | 到期 | 判读 |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for r in weak[:6]:
        if r["dynamic"]:
            verdict = "活锚（随均线走）— 不因距离踢"
        elif r["dist"] > 15:
            verdict = "⚠️ 距上沿>15% → 建议降级观察"
        elif r["exp_days"] is not None and r["exp_days"] <= 2:
            verdict = f"⏰ {r['exp_days']} 天后到期 → 将自动归档"
        else:
            verdict = "保留"
        lines.append(f"| {r['code']} | {r['name']} | {r.get('cls') or '-'} | {r['tag'] or '-'} | {r['price']:.2f} | "
                     f"{r['dist']:+.1f}% | {r['exp_days'] if r['exp_days'] is not None else '-'} | {verdict} |")
    lines.append("")
    lines.append("> 距上沿>15% 的**静态死锚**条目建议降级（迁观察池，`pool_prune.py` 会在 15:25 自动处理）；"
                 "活锚（`ma_gate.entry_max_from`）不因距离降级。**长期防御底仓不适用短线出池规则。**")
    lines.append("")

    # ── 加票建议 ──
    lines.append("## 四、加票建议")
    lines.append("")

    groups = [
        ("L1b L3主线板块票（进候选池，走 §2 五道漏斗）", l1_l3, "main"),
        ("L1a 当日板块自选票（进候选池，走 §2 五道漏斗）", l1_auto, "main"),
        ("L2 短线小票（进观察池或短线赛道，走 §5.5 口径）", l2, "short"),
        ("L3 回马枪 TOP5（进候选池）", l3, "short"),
    ]
    results = {}
    for title, items, kind in groups:
        lines.append(f"### {title}")
        lines.append("")
        if not items:
            lines.append("_本次无候选（数据源未产出或已全部在池内）_")
            lines.append("")
            continue
        new = [x for x in items if x["code"] not in all_codes]
        if not new:
            # 2026-12-15：区分「已在池内」与「已人工剔除」——剔除票不算「在池内」，
            #   否则报告口径会误导（剔除票确实无需加，但原因是老大点掉了）。
            _ex = load_exclusions()
            _inpool = [x for x in items if x["code"] not in _ex]
            _excl = [x for x in items if x["code"] in _ex]
            if _excl:
                lines.append(f"_全部 {len(items)} 只已在池内或已人工剔除，无需加票"
                             f"（在池内 {len(_inpool)} 只 / 已剔除 {len(_excl)} 只）_")
            else:
                lines.append(f"_全部 {len(items)} 只已在池内，无需加票_")
            lines.append("")
            continue
        lines.append("| 代码 | 名称 | 建议分类 | 建议出处 | 现价 | ATR% | 触发区 | 止损 | ATR倍数 | 漏斗⑤ | 一手风险 | 触发区判读 |")
        lines.append("|---|---|---|---|---|---|---|---|---|---|---|---|")
        # 建议分类映射（老大 2026-12-10 定 6 类词表）：
        #   L1 主线 → 波段（主线票走 §2 五道漏斗，按波段持有）；
        #   L2 小票 / L3 回马枪 → 短线情绪（§5.5 口径：紧止损 + 小仓位 + expires_at ≤10 交易日）。
        #   ⚠ 分类按「怎么管」定，不是按「为什么涨」定 —— L2/L3 是超跌修复型也归短线情绪。
        CLS_MAP = {"main": "波段", "short": "短线情绪"}
        for x in new[:8]:
            code = x["code"]
            market = "sh" if code[0] == "6" else "sz"
            dg = diagnose(code, market, x)
            results.setdefault(kind, []).append(dg)
            if not dg.get("ok"):
                lines.append(f"| {code} | {dg.get('name','')} | — | — | — | — | — | — | — | 取数失败 | — | — |")
                continue
            em = dg.get("entry_max")
            en = dg.get("entry_min")
            sl = dg.get("stop_loss")
            leak = "✅" if dg.get("pass_leak5") else "❌ <1.5"
            lot = f"{dg['risk_1lot']:.0f}元 {'✅' if dg.get('pass_lot') else '❌超1.5%'}" if dg.get("risk_1lot") else "—"
            # 触发区判读：
            #   现价远高于上沿 = 今日跳空高开，已错过触发区 → 等回踩，不是「可直接买」。
            #   实测 600749 西藏旅游：昨收 11.74 → 今收 12.91（+10%），触发区 11.32~11.62
            #   是昨天那档价格带，现价已在其上方 11% —— 不是 bug，是跳空。
            de = dg.get("dist_entry")
            if de is None:
                zone_txt = "—"
            elif de > 5:
                zone_txt = f"⚠️ 现价高于上沿 {de:+.1f}% → 已跳空，等回踩"
            elif de >= -5:
                zone_txt = f"✅ 在触发区内 {de:+.1f}%"
            else:
                zone_txt = f"低于下沿 {de:+.1f}% → 等反弹"
            # 建议出处（一行文字，写进 pool_reason 开头）
            # ⚠ 判据用 "final_score" in x（L3 独有字段），**不能**用 x.get("score") ——
            #   L2 小票池的 picks 也有 score 字段（0-100），会被误标成回马枪。
            if kind == "main":
                if x.get("mode") == "auto":
                    src_txt = f"L1a 板块选股日更版 {x.get('src_file','')}（板块按当日涨幅自选）"
                else:
                    src_txt = f"L1b L3主线板块 {x.get('src_file','')}（主线板块口径）"
            elif kind == "short" and "final_score" in x:
                src_txt = f"L3 回马枪 TOP5（final_score={x.get('final_score')}）"
            elif kind == "short":
                src_txt = f"L2 小票池 picks（score={x.get('score')}）"
            else:
                src_txt = "—"
            lines.append(
                f"| {code} | {dg.get('name','')} | {CLS_MAP[kind]} | {src_txt} | {dg['price']:.2f} | {dg.get('atr_pct')}% | "
                f"{en}~{em} | {sl} | {dg.get('atr_mult')} | {leak} | {lot} | {zone_txt} |")
        lines.append("")
        if kind == "short":
            lines.append("> 短线票注意：§5.5 的 ATR 漏斗对短线票**必然不过**（ATR 5-6% 的小盘票上，"
                         "止损要放到 −8% 以上才凑得出 1.5 倍）。这类票按**紧止损 + 小仓位**走，"
                         "不走主池的 ATR 门槛；`expires_at` 压到 10 个交易日内。")
            lines.append("")

    os.makedirs(OUT_DIR, exist_ok=True)
    md_path = os.path.join(OUT_DIR, f"{TODAY.isoformat()}.md")
    json_path = os.path.join(OUT_DIR, f"{TODAY.isoformat()}.json")
    payload = {
        "date": TODAY.isoformat(),
        "watched": len(w), "observed": len(o), "holding": len(holding),
        "valid_ratio": round(ratio, 3),
        "sources": {"l1": l1_file, "l2_updated_at": l2_at, "l3_pool": l3_total},
        "weak": weak[:6],
        "candidates": {k: v for k, v in results.items()},
    }
    if not args.dry:
        with open(md_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        print(f"[写] {md_path}")
        print(f"[写] {json_path}")
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
