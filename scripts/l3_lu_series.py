#!/usr/bin/env python3
"""L3 板块内涨停数时间序列（2026-12-15 新增，固化版）

为什么需要这个脚本
------------------
L3 的判据③「区分资金持续流入 vs 一日游」需要**时间序列**，不是单日快照：
- 单日涨停 ≥3 只（判据②）只能说明「今天有资金进来」
- 但「连续 10 日都有量」才说明「资金持续流入」；「前几日有、今天归零」= 一日游

`l3_prefetch.py` 只给单日数据（每个板块今天的涨停命中数）。本脚本补上序列。

实测价值（2026-12-15）：机器人概念 10 日涨停数 15/30/17/6/30/19/12/13/13/**14**
——连续有量，是持续流入；而自然景点 0/0/0/0/0/2/5/2/1/**0**、旅游及酒店 0/1/0/0/1/4/7/4/2/**0**
——今天归零，正是「一日游/退潮」。L3 靠这条序列才把旅游系排除掉。

与 agent 当场写的 scratch 版（l3_series.py）的区别
------------------------------------------------
scratch 版把板块列表和日期**硬编码**（针对当次任务写死），24h 后被清理、不可复跑。
本版是通用的：板块从 prefetch 候选表自动取前 N 个，交易日从实际涨停池数据反推。

用法：
  /usr/bin/python3 l3_lu_series.py              # 默认前 12 个板块，最近 10 个交易日
  /usr/bin/python3 l3_lu_series.py --top 20 --days 12
  /usr/bin/python3 l3_lu_series.py --sectors 881160.TI,885517.TI

输出：
  stdout 表格（人读）+ ~/.hermes/cache/scratch/l3/sector_lu_series_<date>.json
"""
import argparse
import glob
import json
import os
import subprocess
import sys
from datetime import date, datetime, timedelta

CACHE = os.path.expanduser("~/.hermes/cache/scratch/l3")
PREFETCH_GLOB = os.path.join(CACHE, "prefetch_*.json")


def cli(*args, timeout=180):
    """调 hithink-finance，返回解析后的 JSON；失败返回 None（调用方标注「未取到」）。"""
    p = subprocess.run(["hithink-finance", *args], capture_output=True,
                       text=True, timeout=timeout)
    try:
        d = json.loads(p.stdout)
    except json.JSONDecodeError:
        return None
    return d if d.get("ok") else None


def constituents(code):
    """板块成分股 ticker 集合。取不到返回空集。"""
    d = cli("index", "constituents", "--thscode", code, "--format", "json", timeout=120)
    if not d:
        return set()
    return {x.get("ticker") for x in (d.get("data") or {}).get("item") or [] if x.get("ticker")}


def limit_up_pool(day_ms):
    """某交易日涨停池 → {ticker: {name, reason, continue_day}}"""
    # ⚠ --size 上限 200（CLI 校验：expected number to be <=200），写 300 会直接报错
    d = cli("special", "limit-up-pool", "--date-ms", str(day_ms), "--size", "200",
            "--format", "json", timeout=180)
    if not d:
        return {}
    out = {}
    for x in (d.get("data") or {}).get("item") or []:
        t = x.get("ticker")
        if t:
            out[t] = {"name": x.get("name"), "reason": x.get("limit_up_reason"),
                      "continue_day": x.get("continue_day_cnt")}
    return out


def recent_trade_days(n):
    """最近 n 个「有涨停池数据」的交易日（回溯 calendar 天，取到数据的那些）。

    不能只按工作日推 —— 节假日/停市日没有涨停池数据。做法：从今天回溯，
    逐日调 limit-up-pool，第一次拿到数据的即为最近交易日。
    """
    days = []
    d = date.today()
    # 收盘前（<15:00）当日涨停池还没成型 → 从昨天开始找
    if datetime.now().hour < 15:
        d = d - timedelta(days=1)
    # 最多回溯 n*4 天，保证能覆盖节假日/停市日
    for _ in range(n * 4):
        if len(days) >= n:
            break
        if d.weekday() < 5:            # 只考虑工作日（周末必然没数据）
            days.append(d)
        d = d - timedelta(days=1)
    return sorted(days)


def load_candidates(top):
    """从最新 prefetch JSON 取候选板块（已按 limit_up_count 降序）。"""
    fs = sorted(glob.glob(PREFETCH_GLOB), key=os.path.getmtime)
    if not fs:
        return [], None
    d = json.load(open(fs[-1], encoding="utf-8"))
    cands = d.get("candidates") or []
    return cands[:top], os.path.basename(fs[-1])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--top", type=int, default=12, help="取候选表前 N 个板块（默认 12）")
    ap.add_argument("--days", type=int, default=10, help="近 N 个交易日（默认 10）")
    ap.add_argument("--sectors", help="指定板块代码，逗号分隔（覆盖 --top）")
    args = ap.parse_args()

    os.makedirs(CACHE, exist_ok=True)

    # 板块清单
    if args.sectors:
        codes = [c.strip() for c in args.sectors.split(",") if c.strip()]
        cands = None
        prefetch_file = "(手动指定)"
    else:
        cands, prefetch_file = load_candidates(args.top)
        codes = [c["code"] for c in cands]
    if not codes:
        print("[ERR] 没有可用的板块清单：先跑 l3_prefetch.py，或用 --sectors 指定",
              file=sys.stderr)
        return 1

    # 交易日 + 涨停池
    days = recent_trade_days(args.days)
    pools = {}
    for d in days:
        ms = int(datetime(d.year, d.month, d.day).timestamp() * 1000)
        pools[d.isoformat()] = limit_up_pool(ms)
    got = [d for d in days if pools.get(d.isoformat())]
    if not got:
        print("[ERR] 所有交易日的涨停池都取不到，无法算序列", file=sys.stderr)
        return 1
    dates = [d.isoformat() for d in days]

    names = {}
    if cands:
        names = {c["code"]: c.get("name", "") for c in cands}

    print(f"=== 板块内涨停数（成分股口径）近 {len(dates)} 个交易日 ===")
    print(f"# 板块来源: {prefetch_file}"
          f"{'（已按当日涨停命中数降序，前 %d 个）' % args.top if cands and not args.sectors else ''}")
    print(f"# 取到涨停池的交易日: {len(got)}/{len(dates)}")
    hdr = "".join(f"{d[5:]:>7}" for d in dates)
    print(f"{'code':11}{'name':16}{hdr}")
    series = {}
    for code in codes:
        mem = constituents(code)
        nm = names.get(code, "")
        row = []
        for d in dates:
            lu_t = set(pools.get(d, {}))
            row.append(len(mem & lu_t) if mem else -1)
        series[code] = {"name": nm, "n_const": len(mem), "row": row,
                        "by_date": dict(zip(dates, row))}
        print(f"{code:11}{nm[:14]:16}" + "".join(f"{v:>7}" for v in row))

    out = os.path.join(CACHE, f"sector_lu_series_{date.today():%Y%m%d}.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump({"trade_date": date.today().isoformat(), "dates": dates,
                   "sectors": series}, f, ensure_ascii=False, indent=1)
    print(f"\n# 明细 JSON: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
