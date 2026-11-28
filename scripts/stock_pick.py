#!/usr/bin/env python3
"""
第二步：在指定板块内挑个股（先板块后个股）

板块由 sector_strength_scan.py 选出（低位反转组），这里做成分股筛选：
  硬门槛：20日均成交额 ≥ 1亿、股价 ≥ 2、剔除 ST/北交所
  策略（用 InStock 回测为正超额的三条）：
    ① 回踩年线   —— 贴近上行 MA250（±5%）
    ② 平台突破   —— 60日箱体高度 ≤25% 且贴近/突破上沿，放量
    ③ 无大幅回撤 —— 60日最大回撤 ≤15%，且站上 MA20、MA20>MA60
  排序：命中策略数 → 5日相对强度 → 距年线偏离

用法：
  python3 scripts/stock_pick.py --sectors 884092.TI,881270.TI,884228.TI
  python3 scripts/stock_pick.py --sectors-file /tmp/sec.txt --top 15 --json out.json
"""
import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime

CHUNK = 10
WORK = os.path.expanduser("~/.hermes/cache/scratch/pick")
MIN_TURNOVER = 1e8      # 20日均成交额 1 亿
MIN_PRICE = 2.0


def run(cmd, timeout=180):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return r.stdout


def constituents(code):
    out = run(["hithink-finance", "index", "constituents", "--thscode", code, "--format", "json"], 120)
    try:
        d = json.loads(out)
        items = d.get("data", {}).get("item") or []
    except json.JSONDecodeError:
        return []
    return [(i["thscode"], i.get("name", "")) for i in items if i.get("thscode")]


def fetch_hist(codes, days=460):
    os.makedirs(WORK, exist_ok=True)
    end_ms = int(datetime.now().timestamp() * 1000)
    start_ms = end_ms - days * 86400 * 1000
    out = {}
    for i in range(0, len(codes), CHUNK):
        part = codes[i:i + CHUNK]
        cf = os.path.join(WORK, f"c{i}.txt")
        open(cf, "w").write("\n".join(part))
        csvp = os.path.join(WORK, f"h{i}.csv")
        run(["hithink-finance", "market", "history-batch", "--codes-file", cf,
             "--start-ms", str(start_ms), "--end-ms", str(end_ms),
             "--adjust", "forward", "--output", csvp, "--file-format", "csv"], 240)
        if not os.path.exists(csvp):
            continue
        with open(csvp, encoding="utf-8") as f:
            for line in f.read().splitlines()[1:]:
                if not line.strip():
                    continue
                parts = line.split(",", 2)
                if len(parts) < 3:
                    continue
                code, _ts, blob = parts
                blob = blob.strip()
                if blob.startswith('"') and blob.endswith('"'):
                    blob = blob[1:-1].replace('""', '"')
                try:
                    out[code] = json.loads(blob)
                except json.JSONDecodeError:
                    pass
        time.sleep(0.15)
    return out


def analyze(bars):
    if len(bars) < 250:
        return None
    c = [b["close_price"] for b in bars]
    h = [b["high_price"] for b in bars]
    lo = [b["low_price"] for b in bars]
    t = [b.get("turnover") or 0 for b in bars]

    ma = lambda n: sum(c[-n:]) / n
    ma20, ma60, ma250 = ma(20), ma(60), ma(250)
    prev_slice = c[-270:-20] if len(c) >= 270 else c[:-20][-250:]
    ma250_prev = sum(prev_slice) / len(prev_slice) if prev_slice else ma250
    turn20 = sum(t[-20:]) / 20
    price = c[-1]

    # ATR14
    trs = [max(h[i] - lo[i], abs(h[i] - c[i - 1]), abs(lo[i] - c[i - 1])) for i in range(-14, 0)]
    atr = sum(trs) / 14

    # 60 日箱体（不含最后一日）
    box_h = max(h[-61:-1]); box_l = min(lo[-61:-1])
    box_pct = (box_h - box_l) / box_l * 100

    # 60 日最大回撤
    peak = c[-60]; mdd = 0.0
    for x in c[-60:]:
        peak = max(peak, x)
        mdd = min(mdd, (x / peak - 1) * 100)

    ret5 = (price / c[-6] - 1) * 100
    ret20 = (price / c[-21] - 1) * 100

    # 成交量：当日 vs 5日均（剔除当日）
    vol_ma5 = sum(t[-6:-1]) / 5 if len(t) >= 6 else 0
    vol_ratio = (t[-1] / vol_ma5) if vol_ma5 else 0

    hits = []
    if abs(price / ma250 - 1) <= 0.05 and ma250 > ma250_prev and price > ma60 * 0.95:
        hits.append("回踩年线")
    if box_pct <= 25 and price >= box_h * 0.99 and vol_ratio >= 1.1:
        hits.append("平台突破")
    if mdd >= -15 and price > ma20 and ma20 > ma60:
        hits.append("无大幅回撤")

    return {
        "price": price, "atr": atr, "atr_pct": atr / price * 100,
        "ma20": ma20, "ma60": ma60, "ma250": ma250,
        "dist_ma20": (price / ma20 - 1) * 100,
        "dist_ma250": (price / ma250 - 1) * 100,
        "ret5": ret5, "ret20": ret20,
        "turn20_yi": turn20 / 1e8, "vol_ratio": vol_ratio,
        "box_pct": box_pct, "mdd60": mdd,
        "hits": hits,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sectors", help="逗号分隔板块代码")
    ap.add_argument("--sectors-file")
    ap.add_argument("--top", type=int, default=15)
    ap.add_argument("--json")
    a = ap.parse_args()

    codes = []
    if a.sectors:
        codes = [x.strip() for x in a.sectors.split(",") if x.strip()]
    elif a.sectors_file:
        codes = [x.strip() for x in open(a.sectors_file) if x.strip()]
    if not codes:
        sys.exit("需要 --sectors 或 --sectors-file")

    pool = {}
    for sc in codes:
        for thscode, name in constituents(sc):
            if thscode.endswith(".BJ"):     # 北交所流动性差，剔除
                continue
            pool.setdefault(thscode, name)
    print(f"[1/3] {len(codes)} 个板块，成分股去重后 {len(pool)} 只")

    hist = fetch_hist(list(pool))
    print(f"[2/3] 行情落地 {len(hist)} 只")

    rows = []
    for code, bars in hist.items():
        m = analyze(bars)
        if not m:
            continue
        name = pool.get(code, "")
        if "ST" in name.upper() or "退" in name:
            continue
        if m["turn20_yi"] < MIN_TURNOVER / 1e8:
            continue
        if m["price"] < MIN_PRICE:
            continue
        m.update(code=code, name=name)
        rows.append(m)

    print(f"[3/3] 过硬门槛（20日均成交额≥1亿/价≥2/非ST非北交所）{len(rows)} 只")
    picked = [r for r in rows if r["hits"]]
    picked.sort(key=lambda r: (-len(r["hits"]), -r["ret5"], abs(r["dist_ma250"])))

    print(f"\n## 命中策略的个股 {len(picked)} 只\n")
    hdr = f"{'代码':11}{'名称':10}{'现价':>7}{'5日':>7}{'20日':>7}{'成交额':>7}{'距MA20':>8}{'距年线':>8}{'ATR%':>6}  策略"
    print(hdr)
    for r in picked[:a.top]:
        print(f"{r['code']:11}{r['name'][:9]:10}{r['price']:>7.2f}{r['ret5']:>+7.2f}{r['ret20']:>+7.2f}"
              f"{r['turn20_yi']:>7.2f}{r['dist_ma20']:>+8.1f}{r['dist_ma250']:>+8.1f}{r['atr_pct']:>6.1f}  {'+'.join(r['hits'])}")

    if a.json:
        os.makedirs(os.path.dirname(os.path.abspath(a.json)), exist_ok=True)
        json.dump({"date": datetime.now().strftime("%Y-%m-%d"), "picked": picked, "all": rows},
                  open(a.json, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        print(f"\n落盘 {a.json}")


if __name__ == "__main__":
    main()
