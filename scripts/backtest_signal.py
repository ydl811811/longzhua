#!/usr/bin/env python3
"""回测：回踩买入 vs 突破买入（过去 90 个交易日，全市场抽样）。

信号日 t 收盘确认，t+1 开盘买入，t+5 收盘卖出。无未来函数：
20 日高点用 t-1 及之前；均线用 t 日收盘。

输出：触发次数、胜率、平均/中位 5 日收益、盈亏比、最大单笔亏损，以及基准（全样本随机 5 日收益）。
"""
import json
import os
import random
import statistics
import subprocess
import sys
import time

CACHE = os.path.expanduser("~/.hermes/cache/scratch/backtest")
os.makedirs(CACHE, exist_ok=True)
SAMPLE = 300
BARS = 100
HOLD = 5


def sh(cmd):
    p = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=300)
    return json.loads(p.stdout)


def sample_codes():
    f = os.path.join(CACHE, "sample.json")
    if os.path.exists(f):
        return json.load(open(f))
    d = sh("hithink-finance market snapshot --limit 6000 --format json")
    items = d["data"]["item"]
    ok = []
    for it in items:
        c = it["ticker"]
        if not c or len(c) != 6:
            continue
        if c.startswith(("688", "689", "8", "4", "9")):
            continue
        amt = (it.get("turnover") or 0)
        if amt < 30_000_000:      # 成交额 ≥ 3000 万
            continue
        if "ST" in (it.get("name") or "").upper():
            continue
        ok.append(it)
    random.seed(20261127)
    picked = random.sample(ok, min(SAMPLE, len(ok)))
    codes = [f"{x['ticker']}.{'SH' if x['ticker'][0] in '56' else 'SZ'}" for x in picked]
    json.dump(codes, open(f, "w"))
    print(f"样本 {len(codes)} 只（池 {len(ok)}）", file=sys.stderr)
    return codes


def load_bars(codes):
    f = os.path.join(CACHE, "bars.json")
    if os.path.exists(f):
        return json.load(open(f))
    now = int(time.time() * 1000)
    start = now - BARS * 2 * 86400000
    out = {}
    for i in range(0, len(codes), 10):
        batch = codes[i:i + 10]
        try:
            d = sh("hithink-finance market history-batch --thscodes {} --start-ms {} "
                   "--end-ms {} --adjust forward --format json".format(",".join(batch), start, now))
        except Exception as e:
            print(f"  批次失败 {i}: {e}", file=sys.stderr)
            continue
        for it in d.get("data", {}).get("item", []):
            rows = []
            for r in (it.get("item") or []):
                try:
                    rows.append([r["date_ms"], r["open_price"], r["high_price"], r["low_price"],
                                 r["close_price"], r.get("volume") or 0])
                except Exception:
                    continue
            if len(rows) >= 60:
                out[it["thscode"]] = rows
        print(f"  日线 {i + len(batch)}/{len(codes)}", file=sys.stderr)
    json.dump(out, open(f, "w"))
    return out


def stats(rets, label):
    if not rets:
        return f"{label:<8} 0 次"
    win = sum(1 for r in rets if r > 0)
    avg = sum(rets) / len(rets)
    med = statistics.median(rets)
    wins = [r for r in rets if r > 0]
    loses = [r for r in rets if r <= 0]
    pl = (sum(wins) / len(wins)) / abs(sum(loses) / len(loses)) if wins and loses else 0
    return (f"{label:<8} {len(rets):>5} 次 | 胜率 {win / len(rets) * 100:>5.1f}% | "
            f"均 {avg * 100:>+6.2f}% | 中位 {med * 100:>+6.2f}% | "
            f"盈亏比 {pl:>4.2f} | 最好 {max(rets) * 100:>+6.1f}% | 最差 {min(rets) * 100:>+6.1f}%")


def dkey(ms):
    return time.strftime("%Y-%m-%d", time.localtime(ms / 1000))


def load_index():
    """上证日线 → {'YYYY-MM-DD': close}。"""
    f = os.path.join(CACHE, "index.json")
    if os.path.exists(f):
        return json.load(open(f))
    now = int(time.time() * 1000)
    start = now - BARS * 2 * 86400000
    d = sh("hithink-finance index history --thscode 000001.SH --start-ms {} --end-ms {} --format json"
           .format(start, now))
    items = d["data"]["item"]
    if isinstance(items, dict):
        items = [items]
    out = {}
    for r in items:
        if "date_ms" in r:                                  # 指数：扁平结构
            out[dkey(r["date_ms"])] = r["close_price"]
        else:                                               # 兼容嵌套结构
            for rr in (r.get("item") or []):
                out[dkey(rr["date_ms"])] = rr["close_price"]
    json.dump(out, open(f, "w"))
    print(f"指数 {len(out)} 个交易日", file=sys.stderr)
    return out


def main():
    codes = sample_codes()
    bars = load_bars(codes)
    idx = load_index()
    idx_dates = sorted(idx)
    idx_pos = {d: i for i, d in enumerate(idx_dates)}

    def regime(date_ms):
        """信号日的市况：上证过去 5 个交易日的涨跌幅。"""
        i = idx_pos.get(dkey(date_ms))
        if i is None or i < 5:
            return None
        return idx[idx_dates[i]] / idx[idx_dates[i - 5]] - 1

    print(f"有效样本 {len(bars)} 只", file=sys.stderr)

    A, B, BASE = [], [], []
    A_strong, A_weak, B_strong, B_weak = [], [], [], []
    BASE_strong, BASE_weak = [], []
    a_days, b_days = [], []
    for code, rows in bars.items():
        n = len(rows)
        for i in range(21, n - HOLD - 1):
            d, o, h, l, c, v = rows[i]
            o1 = rows[i + 1][1]                    # 次日开盘
            c5 = rows[i + HOLD][4]                 # 第 5 日收盘
            if not o1 or not c5:
                continue
            ret = c5 / o1 - 1
            BASE.append(ret)
            rg = regime(d)
            if rg is not None:
                (BASE_strong if rg > 0 else BASE_weak).append(ret)
            window = rows[i - 20:i]                # 不含当日
            closes = [x[4] for x in window]
            vols = [x[5] for x in window]
            ma5 = sum(closes[-5:]) / 5
            ma10 = sum(closes[-10:]) / 10
            ma20 = sum(closes) / 20
            hhv20 = max(x[2] for x in window)       # 前 20 日最高
            vol_ma5 = sum(vols[-5:]) / 5 if sum(vols[-5:]) else 0

            # ── A 回踩买入：站上 MA20、当日触及 MA10 收回、缩量
            if c > ma20 and l <= ma10 * 1.01 and c >= ma10 and vol_ma5 and v < vol_ma5 * 0.9:
                A.append(ret)
                a_days.append(d)
                if rg is not None:
                    (A_strong if rg > 0 else A_weak).append(ret)

            # ── B 突破买入：昨收在前 20 日高点下、今收站上、放量 ≥1.5 倍
            if c > hhv20 and closes[-1] < hhv20 and vol_ma5 and v >= vol_ma5 * 1.5:
                B.append(ret)
                b_days.append(d)
                if rg is not None:
                    (B_strong if rg > 0 else B_weak).append(ret)

    print()
    print(stats(BASE, "基准"))
    print(stats(A, "回踩A"))
    print(stats(B, "突破B"))
    print("\n── 按信号日市况切分（上证前 5 日涨跌）──")
    print(stats(BASE_strong, "基准·强"))
    print(stats(A_strong, "回踩·强"))
    print(stats(B_strong, "突破·强"))
    print(stats(BASE_weak, "基准·弱"))
    print(stats(A_weak, "回踩·弱"))
    print(stats(B_weak, "突破·弱"))
    print(f"\n触发分布：A 覆盖 {len(set(a_days))} 个交易日，B 覆盖 {len(set(b_days))} 个交易日")
    print(f"基准样本 {len(BASE)} 个（{len(bars)} 只 × 约 {BARS - HOLD - 21} 日）")


if __name__ == "__main__":
    main()
