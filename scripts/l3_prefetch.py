#!/usr/bin/env python3
"""L3 主线复盘 · 全市场数据预取（2026-12-14 新增）

为什么有这个脚本
--------------
2026-12-11（周五）L3 cron（job ab35f2b2c37e）崩了，没出报告：
  * `hithink-finance index history-batch --thscodes` 单次硬上限 **10 个代码**
    （`thscodes accepts at most 10 raw tokens`；`--codes-file` 也不豁免）
  * 全市场板块 = 320 industry + 390 cn_concept = **710 个** → 必须 71 次调用
  * cron 的 agent 每回合工具调用上限 **90 次**（gateway_agent.py: max_iterations=90）
  → 71 次光板块日线就吃掉大半预算，加上成分股/新闻/落盘必然耗尽，
    agent 吐出 "I ran out of steps for this turn (90 tool calls)"。
  * 而 cron 只认首行 `[CRON_FAILURE]` 才记 failed，所以面板显示 completed = 假成功。

治本思路：把「按 10 个一批的循环」从 agent 回合里挪进**一次脚本调用**。
本脚本内部自己分批（71 次 CLI 调用约 40 秒），一次性把 agent 真正需要判断的东西
算好落盘，agent 只做「定性判断」这一件事，工具调用预算从 90+ 降到 20 以内。

用法
----
  python3 ~/.hermes/scripts/l3_prefetch.py                 # 今天
  python3 ~/.hermes/scripts/l3_prefetch.py --date 2026-12-11   # 指定交易日
  python3 ~/.hermes/scripts/l3_prefetch.py --top 40        # 候选板块数

输出
----
  1) stdout：紧凑表格（板块强度前 N + 最弱 N + 市场宽度），agent 直接读这段
  2) ~/.hermes/cache/scratch/l3/prefetch_YYYYMMDD.json：全量明细
"""
import argparse
import datetime
import json
import os
import subprocess
import sys
import time

CACHE = os.path.expanduser("~/.hermes/cache/scratch/l3")
os.makedirs(CACHE, exist_ok=True)

# 同花顺 CLI 单次 thscodes 硬上限 10（实测 2026-12-13）
HIST_CHUNK = 10
# index snapshot 实测：≤500 正常，710 会被上游拒（UPSTREAM_HTTP_400）→ 300 留余量
SNAP_CHUNK = 300
# 需要 MA250 → 窗口必须 ≥ 250 根日线；460 自然日 ≈ 302 根（实测）
HIST_DAYS = 460
TOP_N = 40

NOTES = []


def note(msg):
    NOTES.append(msg)
    print(f"[note] {msg}", file=sys.stderr)


def cli(*args, timeout=180):
    """调 hithink-finance，返回解析后的 JSON；失败返回 None（不抛，agent 侧标注未取到）。"""
    p = subprocess.run(["hithink-finance", *args], capture_output=True, text=True, timeout=timeout)
    try:
        d = json.loads(p.stdout)
    except json.JSONDecodeError:
        return None
    if not d.get("ok"):
        err = (d.get("error") or {}).get("message", "")
        note(f"{' '.join(args[:2])} 失败: {err[:120]}")
        return None
    return d


def catalog(tag):
    d = cli("index", "catalog", "--tag", tag, "--format", "json")
    if not d:
        return []
    return [(i["thscode"], i["name"]) for i in (d.get("data") or {}).get("item") or [] if i.get("thscode")]


def index_hist(codes, start_ms, end_ms):
    """批量板块日线 → {thscode: [ {date_ms, close, turnover, volume, ...} ]}（内部按 10 个一批）"""
    out = {}
    for i in range(0, len(codes), HIST_CHUNK):
        batch = codes[i:i + HIST_CHUNK]
        d = cli("index", "history-batch", "--thscodes", ",".join(batch),
                "--start-ms", str(start_ms), "--end-ms", str(end_ms),
                "--source", "remote", "--format", "json")
        if not d:
            continue
        for it in (d.get("data") or {}).get("item") or []:
            rows = [r for r in (it.get("item") or []) if r.get("close_price")]
            if rows:
                out[it["thscode"]] = rows
    return out


def index_snap(codes):
    """全市场板块快照 → {thscode: {pct, turnover, ...}}（内部按 300 一批）"""
    out = {}
    for i in range(0, len(codes), SNAP_CHUNK):
        batch = codes[i:i + SNAP_CHUNK]
        d = cli("index", "snapshot", "--thscodes", ",".join(batch), "--format", "json")
        if not d:
            continue
        for it in (d.get("data") or {}).get("item") or []:
            out[it["thscode"]] = it
    return out


def metrics(rows):
    """强度指标。MA250 需 ≥250 根，否则 dist250=None。"""
    if not rows or len(rows) < 25:
        return None
    cl = [r["close_price"] for r in rows]
    vol = [r.get("volume") or 0 for r in rows]
    turn = [r.get("turnover") or 0 for r in rows]

    def ret(n):
        return (cl[-1] / cl[-n - 1] - 1) * 100 if len(cl) > n else None

    ma = lambda n: (sum(cl[-n:]) / n) if len(cl) >= n else None
    ma20, ma60 = ma(20), ma(60)
    ma250 = ma(250)
    vr = None
    if sum(vol[-20:]):
        vr = (sum(vol[-5:]) / 5) / (sum(vol[-20:]) / 20)
    tr = None
    if sum(turn[-20:]):
        tr = (sum(turn[-5:]) / 5) / (sum(turn[-20:]) / 20)
    return {
        "close": cl[-1],
        "ret5": ret(5), "ret10": ret(10), "ret20": ret(20), "ret60": ret(60),
        "ma20": ma20, "ma60": ma60, "ma250": ma250,
        "above_ma20": bool(ma20 and cl[-1] > ma20),
        "above_ma60": bool(ma60 and cl[-1] > ma60),
        "ma20_gt_ma60": bool(ma20 and ma60 and ma20 > ma60),
        "dist_ma20_pct": ((cl[-1] / ma20 - 1) * 100) if ma20 else None,
        "dist_ma250_pct": ((cl[-1] / ma250 - 1) * 100) if ma250 else None,
        "vol_ratio": vr, "turn_ratio": tr,
        "bars": len(cl),
    }


def limit_up_pool(date_ms):
    d = cli("special", "limit-up-pool", "--date-ms", str(date_ms), "--size", "200", "--format", "json")
    if not d:
        return []
    return (d.get("data") or {}).get("item") or []


def limit_break_pool(date_ms):
    d = cli("special", "limit-break-pool", "--date-ms", str(date_ms), "--size", "200", "--format", "json")
    if not d:
        return []
    return (d.get("data") or {}).get("item") or []


def limit_up_stats(date_str):
    d = cli("special", "limit-up-statistics", "--date", date_str, "--format", "json")
    if not d:
        return {}
    return d.get("data") or {}


def constituents(code):
    d = cli("index", "constituents", "--thscode", code, "--format", "json", timeout=120)
    if not d:
        return set()
    return {x.get("ticker") for x in (d.get("data") or {}).get("item") or [] if x.get("ticker")}


def build():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", help="交易日 YYYY-MM-DD（默认今天；非交易日自动回退到上一交易日）")
    ap.add_argument("--top", type=int, default=TOP_N, help="候选板块数（默认 40）")
    args = ap.parse_args()

    if args.date:
        day = datetime.datetime.strptime(args.date, "%Y-%m-%d")
    else:
        day = datetime.datetime.now()
    day_ms = int(day.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)

    t0 = time.time()
    ind = catalog("industry")
    con = catalog("cn_concept")
    names = dict(ind + con)
    tag_of = {c: "industry" for c, _ in ind}
    tag_of.update({c: "concept" for c, _ in con})
    all_codes = [c for c, _ in ind] + [c for c, _ in con]
    print(f"[1/5] catalog: industry {len(ind)} / concept {len(con)} / 合计 {len(all_codes)}", file=sys.stderr)

    now_ms = int(time.time() * 1000)
    start_ms = now_ms - HIST_DAYS * 86400000
    hist = index_hist(all_codes, start_ms, now_ms)
    print(f"[2/5] 板块日线: {len(hist)}/{len(all_codes)} 个（{len(all_codes)//HIST_CHUNK + 1} 批）", file=sys.stderr)

    snap = index_snap(all_codes)
    print(f"[3/5] 板块快照: {len(snap)}/{len(all_codes)}", file=sys.stderr)

    # 市场宽度：涨停池 / 炸板池 / 涨停统计（近 3 个交易日）
    lu = limit_up_pool(day_ms)
    lb = limit_break_pool(day_ms)
    stats = limit_up_stats(day.strftime("%Y-%m-%d"))
    lu_by_day = {}
    for back in range(0, 4):
        d2 = day - datetime.timedelta(days=back)
        ms2 = int(d2.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)
        pool = lu if back == 0 else limit_up_pool(ms2)
        lu_by_day[d2.strftime("%Y-%m-%d")] = len(pool)
    print(f"[4/5] 涨停池 {len(lu)} / 炸板 {len(lb)}", file=sys.stderr)

    lu_tickers = {x.get("ticker") for x in lu if x.get("ticker")}
    lu_detail = [{
        "ticker": x.get("ticker"), "name": x.get("name"),
        "pct": x.get("price_change_ratio_pct"),
        "continue_day_cnt": x.get("continue_day_cnt"),
        "continue_day_text": x.get("continue_day_text"),
        "reason": x.get("limit_up_reason"),
        "seal_money": x.get("seal_money"),
        "open_times": x.get("open_times"),
    } for x in lu]
    lu_reason_by_ticker = {x["ticker"]: (x.get("reason") or "") for x in lu_detail}

    # 逐板块算指标
    rows = []
    for code in all_codes:
        m = metrics(hist.get(code) or [])
        if not m:
            continue
        m["code"] = code
        m["name"] = names.get(code, "")
        m["tag"] = tag_of.get(code, "")
        s = snap.get(code) or {}
        m["pct_today"] = s.get("price_change_ratio_pct")
        m["turnover_today"] = s.get("turnover")
        rows.append(m)
    if not rows:
        sys.exit("无有效板块数据")

    def avg(k):
        vals = [r[k] for r in rows if r.get(k) is not None]
        return sum(vals) / len(vals) if vals else 0.0

    base = {k: avg(k) for k in ("ret5", "ret10", "ret20", "ret60")}
    for r in rows:
        r["alpha5"] = (r["ret5"] or 0) - base["ret5"]
        r["alpha20"] = (r["ret20"] or 0) - base["ret20"]

    # ── 候选池重建（2026-12-13 修）────────────────────────────────────
    # L3 prompt 自己的判据①就是「5 日涨幅 ≥5%」，实测全市场 90 个板块满足。
    # 之前的过滤（ma20>ma60 + 20日超额>0）把 L3b 当天实际认定的
    # 旅游及酒店/乳业/零售/食品加工制造/饮料制造/免税店/冰雪产业 全部漏掉 ——
    # 因为 60 日等权基准是 -13.59% 的下跌环境，ma20>ma60 在这种盘里几乎没有板块满足。
    # 结论：**候选池 = L3 判据口径**（5日≥5%），不再自己发明门槛。
    L3_RET5_THRESHOLD = 5.0
    strong = [r for r in rows if (r.get("ret5") or 0) >= L3_RET5_THRESHOLD]
    strong.sort(key=lambda r: -(r.get("ret5") or 0))

    # 涨停池里出现的板块：理由串用口语标签（「水产加工」「复合调味品」），
    # 与同花顺规范名对不上 → 关键词反查只能当辅助信号，不能当主判据。
    lu_sector_rows = []
    for code, name in names.items():
        if len(name) < 2:
            continue
        hit = [t for t, rs in lu_reason_by_ticker.items()
               if name in rs or name.replace("及", "") in rs.replace("及", "")]
        if hit:
            lu_sector_rows.append((code, hit))
    lu_sector_rows.sort(key=lambda t: -len(t[1]))
    lu_boost = {code: len(hit) for code, hit in lu_sector_rows}
    for r in rows:
        r["lu_reason_hits"] = lu_boost.get(r["code"], 0)

    seen = set()
    cands = []
    weak = sorted([r for r in rows if r["ret5"] is not None], key=lambda r: r["ret5"])[:5]
    # ── 候选表排序（2026-12-15 改）────────────────────────────────────
    # 旧序：5日≥5% 的强势池排前面，涨停命中的板块排在后面。
    # 问题（实测 2026-12-15）：强势池 11 个里涨停命中最多 4 家，且**全是
    #   已涨完的板块**（餐饮 +10.93% / 自然景点 +8.51% / 旅游及酒店 +6.19% /
    #   酒店 +5.59%…，lu_hits 全为 0）；而当日真正在启动的方向 5 日涨幅还没
    #   走出来 —— 机器人 ret5 仅 +4.03% 但涨停 14 家、人形机器人 +2.63% 涨停
    #   8 家、半导体 -0.06% 涨停 5 家，全被排在强势池之后。
    #   agent 顺着 stdout 表格往下读 = 只看到涨完的、没资金的板块。
    #   实测当天旅游系就因此被 12-13 的 L3b 选成主线，12-15 就退潮。
    # 新序：**涨停命中优先（资金当下进场）> 5日涨幅（趋势强度）> 两者都无但≥3%**。
    #   agent 读前排就能看到有资金进场的方向；判据①的口径本身不变（仍在表里）。
    # 粗选：先用「涨停理由串命中」+ 5日涨幅圈出一大批候选（宽于最终 top，
    #   因为真正的「板块内涨停只数」要等 constituents 算完才知道，见下面重排）。
    _pool = sorted(rows, key=lambda r: (-(r.get("lu_reason_hits") or 0),
                                        -(r.get("ret5") or 0)))
    _pool = _pool[:max(args.top * 3, 60)]
    _pool += [r for r in rows if (r.get("ret5") or 0) >= 3.0
              and r["code"] not in {x["code"] for x in _pool}]
    for r in _pool:
        if r["code"] in seen:
            continue
        seen.add(r["code"])
        cands.append(r)
        if len(cands) >= max(args.top * 2, 60):
            break

    # 成分股 → 板块内涨停数（每个候选 1 次 CLI，40 次 ≈ 8 秒）
    for i, r in enumerate(cands, 1):
        mem = constituents(r["code"])
        r["constituent_count"] = len(mem)
        r["limit_up_count"] = len(mem & lu_tickers) if mem else None
        r["limit_up_members"] = sorted(
            ({"ticker": x["ticker"], "name": x.get("name"), "reason": x.get("limit_up_reason")}
             for x in lu_detail if x["ticker"] in mem),
            key=lambda z: -(z.get("ticker") and 0))[:8]
        if i % 10 == 0:
            print(f"      成分股 {i}/{len(cands)}", file=sys.stderr)

    # ── 重排 + 截断（2026-12-15 改）──────────────────────────────────
    # 排序键统一用 **limit_up_count（成分股口径）**，不用 lu_reason_hits。
    # 原因：L3 判据②是「当日板块内涨停 ≥3 只」，指的就是成分股口径；
    #   而 lu_reason_hits 是「涨停理由串里提到板块名」，口径不同 ——
    #   实测 12-15：机器人行业(884218.TI) 理由命中 14 但成分股涨停 0
    #   （那些涨停股属「机器人概念」概念板块，不属机器人行业），
    #   排序用错口径会让 agent 看到「排第一但涨停 0」的矛盾行。
    # 成分股取不到（constituents 失败）时 limit_up_count=None → 排最后但保留。
    cands.sort(key=lambda r: (-(r.get("limit_up_count") if r.get("limit_up_count") is not None else -1),
                              -(r.get("ret5") or 0)))
    cands = cands[:args.top]
    print(f"[5/5] 候选 {len(cands)} 个，成分股已核对", file=sys.stderr)

    payload = {
        "trade_date": day.strftime("%Y-%m-%d"),
        "generated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "elapsed_sec": round(time.time() - t0, 1),
        "universe": {"industry": len(ind), "concept": len(con), "total": len(all_codes),
                     "with_history": len(hist), "with_snapshot": len(snap)},
        "market": {
            "base_equal_weight": base,
            "limit_up_count": len(lu),
            "limit_break_count": len(lb),
            "seal_rate": stats.get("seal_rate"),
            "touched_limit_up_count": stats.get("touched_limit_up_stock_count"),
            "open_stock_count": stats.get("open_stock_count"),
            "page_boards": stats.get("page_boards"),
            "exact_boards": stats.get("exact_boards"),
            "limit_up_by_day": lu_by_day,
            "limit_up_detail": lu_detail,
            "limit_break_detail": [{"ticker": x.get("ticker"), "name": x.get("name"),
                                    "pct": x.get("price_change_ratio_pct"),
                                    "open_times": x.get("open_times")} for x in lb],
        },
        "candidates": cands,
        "strong_pool_size": len(strong),
        "strong_threshold_ret5": 5.0,
        "lu_sector_hits": {c: len(h) for c, h in lu_sector_rows[:30]},
        "weakest": weak,
        "all_sector_count": len(rows),
        "notes": NOTES,
    }

    out = os.path.join(CACHE, f"prefetch_{day.strftime('%Y%m%d')}.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)

    # ---- stdout 紧凑摘要（agent 读这段）----
    p = payload
    print(f"\n# L3 预取结果  交易日 {p['trade_date']}  用时 {p['elapsed_sec']}s")
    print(f"# 板块池 {p['universe']['total']}（industry {p['universe']['industry']} / concept "
          f"{p['universe']['concept']}）· 有日线 {p['universe']['with_history']}")
    m = p["market"]
    print(f"# 市场宽度：涨停 {m['limit_up_count']} 家｜炸板 {m['limit_break_count']} 家｜"
          f"封板率 {(m['seal_rate'] or 0)*100:.1f}%｜最高连板 "
          f"{max([b.get('board_num', 0) for b in (m.get('exact_boards') or [])] or [0])} 板")
    print(f"# 涨停家数近几日：{m['limit_up_by_day']}")
    print(f"# 等权基准：5日 {base['ret5']:+.2f}% / 20日 {base['ret20']:+.2f}% / 60日 {base['ret60']:+.2f}%")
    print(f"# 强势池 {p['strong_pool_size']} 个（5日涨幅 ≥5%，即 L3 判据①口径；"
          f"数量随行情变，弱市可能只有几个甚至 0 个，**这是正常的，不是数据缺失**）")
    print(f"# 涨停理由命中板块 {len(p.get('lu_sector_hits') or {})} 个（辅助信号，口语标签对不上规范名）")

    print(f"\n## 候选板块（按 **当日涨停命中数** 降序，同命中再按 5日涨幅，前 {len(cands)}）")
    print("# ⚠ 排序说明：**前排是当下有资金进场的方向**（涨停命中多），后段才是 5日涨幅高的强势池。")
    print("#   5日涨幅高的板块往往是**已经涨完**的（实测 12-15：强势池 11 个里涨停命中最多 4 家，")
    print("#   而机器人 ret5 仅 +4.03% 却涨停 14 家）。判据①「5日≥5%」仍要逐条核对，")
    print("#   但**不要只看表的前几行** —— 请同时扫完整张表的「涨停」列。")
    print(f"{'代码':12}{'板块':<16}{'类':<9}{'5日':>8}{'20日':>8}{'今日':>8}{'20日超额':>9}"
          f"{'距MA20':>8}{'距年线':>9}{'量能':>7}{'成分':>6}{'涨停':>6}")
    for r in cands:
        d20 = f"{r['dist_ma20_pct']:+.1f}%" if r.get("dist_ma20_pct") is not None else "未取到"
        d250 = f"{r['dist_ma250_pct']:+.1f}%" if r.get("dist_ma250_pct") is not None else "未取到"
        print(f"{r['code']:12}{r['name']:<16}{r['tag']:<9}"
              f"{(r['ret5'] or 0):>+8.2f}{(r['ret20'] or 0):>+8.2f}"
              f"{(r['pct_today'] or 0):>+8.2f}{(r['alpha20'] or 0):>+9.2f}"
              f"{d20:>8}{d250:>9}{(r['vol_ratio'] or 0):>7.2f}"
              f"{(r.get('constituent_count') or 0):>6}{(r.get('limit_up_count') if r.get('limit_up_count') is not None else -1):>6}")

    print(f"\n## 最弱 5 个板块（5日涨幅）")
    for r in p["weakest"]:
        print(f"{r['code']:12}{r['name']:<16}{r['tag']:<9}{(r['ret5'] or 0):>+8.2f}"
              f"{(r['pct_today'] or 0):>+8.2f}")

    print(f"\n## 涨停池明细（{len(lu_detail)} 家，按连板高度排序）")
    lu_sorted = sorted(lu_detail, key=lambda z: -(z.get("continue_day_cnt") or 0))
    for z in lu_sorted[:25]:
        print(f"  {z['ticker']:<10}{z['name'][:10]:<12}{(z.get('pct') or 0):>7.2f}%"
              f"  {str(z.get('continue_day_text') or ''):<8}{str(z.get('reason') or '')[:44]}")
    if len(lu_sorted) > 25:
        print(f"  …（其余 {len(lu_sorted) - 25} 家见 JSON）")

    if NOTES:
        print(f"\n# 未取到/降级项：{len(NOTES)} 条 → {'; '.join(NOTES[:5])}")
    print(f"\n# 全量明细 JSON：{out}")
    return 0


if __name__ == "__main__":
    sys.exit(build())
