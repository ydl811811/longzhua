#!/usr/bin/env python3
"""
全市场板块强度扫描（手工专项工具，不进 cron）—— 先挑板块，再进个股（2026-11-23 老大定的顺序）

思路：
  1. 取同花顺全部行业/概念指数（index catalog）
  2. 批量拉 120 日日线，算强度指标
  3. 输出「主线候选」：站上 MA20 且 MA20 > MA60（趋势成立）+ 相对全市场有超额
  4. 二级输出「低位反转观察」：跌破 MA20 但 5 日相对强度转正

用法：
  python3 scripts/sector_strength_scan.py                 # 全部 320 个行业指数
  python3 scripts/sector_strength_scan.py --tag industry  # 只用行业（默认）
  python3 scripts/sector_strength_scan.py --top 10
  python3 scripts/sector_strength_scan.py --json out.json
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime

CHUNK = 10  # CLI 单次最多 10 个 thscode
WORKDIR = os.path.expanduser("~/.hermes/cache/scratch/sector")


def run(cmd, timeout=120):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return r.stdout


def load_catalog(tag="industry"):
    out = run(["hithink-finance", "index", "catalog", "--tag", tag, "--format", "json"], 120)
    try:
        d = json.loads(out)
    except json.JSONDecodeError:
        sys.exit(f"catalog 解析失败: {out[:200]}")
    items = d.get("data", {}).get("item") or d.get("data") or []
    return [(i["thscode"], i["name"]) for i in items if i.get("thscode")]


def fetch_batch(codes, start_ms, end_ms):
    """返回 {thscode: [bar,...]}"""
    os.makedirs(WORKDIR, exist_ok=True)
    result = {}
    for i in range(0, len(codes), CHUNK):
        part = codes[i:i + CHUNK]
        cf = os.path.join(WORKDIR, f"codes_{i}.txt")
        with open(cf, "w") as f:
            f.write("\n".join(part))
        out_csv = os.path.join(WORKDIR, f"hist_{i}.csv")
        run(["hithink-finance", "index", "history-batch",
             "--codes-file", cf,
             "--start-ms", str(start_ms), "--end-ms", str(end_ms),
             "--output", out_csv, "--file-format", "csv"], 180)
        if not os.path.exists(out_csv):
            sys.stderr.write(f"[warn] 批次 {i} 无输出\n")
            continue
        with open(out_csv, encoding="utf-8") as f:
            lines = f.read().splitlines()
        # csv: thscode,timestamp,item(JSON blob with escaped quotes)
        for line in lines[1:]:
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
                bars = json.loads(blob)
            except json.JSONDecodeError:
                continue
            result[code] = bars
        time.sleep(0.2)
    return result


def metrics(bars):
    if len(bars) < 65:
        return None
    c = [b["close_price"] for b in bars]
    t = [b.get("turnover") or 0 for b in bars]
    h = [b["high_price"] for b in bars]

    def ret(n):
        return (c[-1] / c[-n - 1] - 1) * 100 if len(c) > n else None

    ma = lambda n: sum(c[-n:]) / n
    ma20, ma60 = ma(20), ma(60)
    turn20 = sum(t[-20:]) / 20
    turn60 = sum(t[-60:]) / 60
    hi60 = max(h[-60:])
    return {
        "close": c[-1],
        "ret5": ret(5), "ret10": ret(10), "ret20": ret(20), "ret60": ret(60),
        "ma20": ma20, "ma60": ma60,
        "above_ma20": c[-1] > ma20,
        "ma20_gt_ma60": ma20 > ma60,
        "drawdown60": (c[-1] / hi60 - 1) * 100,
        "turn_expand": turn20 / turn60 if turn60 else None,
        "turn20_yi": turn20 / 1e8,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", default="industry", choices=["industry", "cn_concept"])
    ap.add_argument("--days", type=int, default=130)
    ap.add_argument("--top", type=int, default=12)
    ap.add_argument("--json", help="结果落盘路径")
    args = ap.parse_args()

    cat = load_catalog(args.tag)
    print(f"[1/3] {args.tag} 指数 {len(cat)} 个")
    names = dict(cat)
    codes = [c for c, _ in cat]

    end_ms = int(datetime.now().timestamp() * 1000)
    start_ms = end_ms - args.days * 86400 * 1000
    print(f"[2/3] 拉取日线（{len(codes)//CHUNK + 1} 批）...")
    hist = fetch_batch(codes, start_ms, end_ms)
    print(f"      拿到 {len(hist)} 个指数")

    rows = []
    for code, bars in hist.items():
        m = metrics(bars)
        if not m:
            continue
        m["code"] = code
        m["name"] = names.get(code, "")
        rows.append(m)
    if not rows:
        sys.exit("无有效数据")

    # 全市场基准（等权）
    def avg(k):
        vals = [r[k] for r in rows if r.get(k) is not None]
        return sum(vals) / len(vals) if vals else 0

    base = {k: avg(k) for k in ("ret5", "ret20", "ret60")}
    for r in rows:
        r["alpha20"] = (r["ret20"] or 0) - base["ret20"]
        r["alpha5"] = (r["ret5"] or 0) - base["ret5"]

    # 主线：站上 MA20 + MA20>MA60 + 20日超额>0
    mainline = [r for r in rows if r["above_ma20"] and r["ma20_gt_ma60"] and r["alpha20"] > 0]
    mainline.sort(key=lambda r: -(r["alpha20"] * 0.6 + (r["ret5"] or 0) * 0.4))

    # 反转观察：跌破 MA20 但 5 日超额 > 0（刚开始转强）
    reversal = [r for r in rows if not r["above_ma20"] and r["alpha5"] > 0]
    reversal.sort(key=lambda r: -r["alpha5"])

    print(f"\n基准（{len(rows)} 个板块等权）：5日 {base['ret5']:+.2f}% / 20日 {base['ret20']:+.2f}% / 60日 {base['ret60']:+.2f}%")

    print(f"\n## 主线板块（站上MA20 + MA20>MA60 + 20日超额>0）{len(mainline)} 个\n")
    print(f"{'代码':12}{'板块':14}{'5日':>7}{'20日':>7}{'60日':>7}{'20日超额':>9}{'量能':>7}{'距60日高':>9}")
    for r in mainline[:args.top]:
        print(f"{r['code']:12}{r['name']:14}{(r['ret5'] or 0):>+7.2f}{(r['ret20'] or 0):>+7.2f}"
              f"{(r['ret60'] or 0):>+7.2f}{r['alpha20']:>+9.2f}"
              f"{(r['turn_expand'] or 0):>7.2f}{r['drawdown60']:>+9.1f}")

    print(f"\n## 低位反转观察（未站上MA20，但5日超额转正）{len(reversal)} 个\n")
    for r in reversal[:args.top]:
        print(f"{r['code']:12}{r['name']:14}{(r['ret5'] or 0):>+7.2f}{(r['ret20'] or 0):>+7.2f}"
              f"{r['alpha5']:>+9.2f}  距MA20 {(r['close']/r['ma20']-1)*100:+.1f}%")

    if args.json:
        os.makedirs(os.path.dirname(os.path.abspath(args.json)), exist_ok=True)
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump({"date": datetime.now().strftime("%Y-%m-%d"), "base": base,
                       "mainline": mainline, "reversal": reversal,
                       "all": rows}, f, ensure_ascii=False, indent=1)
        print(f"\n[3/3] 结果落盘 {args.json}")


if __name__ == "__main__":
    main()
