#!/usr/bin/env python3
"""买入条件网格回测：核心指标改为 P(触发) × E(收益|成交)。

背景（老大 2026-11-27 纠正）：
  「看对了没买到，验证方向应该是买入条件，不是买入通道。只要想买，肯定能买到，
    就是价格和仓位的问题。」
所以不再比"执行速度"，只比" entry 条件定在哪、能买到多少、买到的赚多少"。

信号前提（买什么）：收盘站上 MA20 + 缩量 <0.9（回测中唯一单独为正的条件）。
entry 六档（买在哪）：
  A 无区间：次日开盘直接买（触发率 100%）
  B 固定回撤 3%：触发价 = 收盘 × 0.97
  C 回踩 MA5
  D 回踩 MA10
  E 回踩 MA20
  F +1×ATR 宽容带：触发价 = 收盘 + ATR（允许追一点）

成交规则：次日最低价 ≤ 触发价 → 成交价 = min(次日开盘, 触发价)（限价单语义）
高开过滤：次日开盘 > 收盘 × 1.05 → 放弃（数据支撑：高开 >5% 的 20 日平均 -12.48%）
持有 20 个交易日，扣 0.2% 双边成本。
"""
import json
import os
import time

C = os.path.expanduser("~/.hermes/cache/scratch/backtest")
bars = json.load(open(os.path.join(C, "bars2y.json")))
HOLD = 20
COST = 0.002
GAP_SKIP = 0.05

rows_out = []
n_sig_total = 0

for code, rows in bars.items():
    for i in range(21, len(rows) - HOLD - 2):
        d, o, h, l, c, v = rows[i]
        w = rows[i - 20:i]
        cl = [x[4] for x in w]
        vol = [x[5] for x in w]
        ma20 = sum(cl) / 20
        ma5 = sum(cl[-5:]) / 5
        ma10 = sum(cl[-10:]) / 10
        vm5 = sum(vol[-5:]) / 5 if sum(vol[-5:]) else 0
        if not (c > ma20 and vm5 and v < vm5 * 0.9):
            continue

        # ATR14
        trs = []
        for k in range(i - 13, i + 1):
            trs.append(max(rows[k][2] - rows[k][3],
                           abs(rows[k][2] - rows[k - 1][4]),
                           abs(rows[k][3] - rows[k - 1][4])))
        atr = sum(trs) / len(trs)

        o1, l1 = rows[i + 1][1], rows[i + 1][3]
        sell = rows[i + 1 + HOLD][4]
        if not (o1 and l1 and sell):
            continue

        n_sig_total += 1
        gap = o1 / c - 1
        skip_gap = gap > GAP_SKIP

        entries = {
            "A 无区间(开盘买)": (o1, True),
            "B 固定回撤3%": (c * 0.97, l1 <= c * 0.97),
            "C 回踩MA5": (ma5, l1 <= ma5),
            "D 回踩MA10": (ma10, l1 <= ma10),
            "E 回踩MA20": (ma20, l1 <= ma20),
            "F +1ATR宽容": (c + atr, l1 <= c + atr),
        }
        for name, (trig, filled) in entries.items():
            if name.startswith("A"):
                px = o1
            else:
                px = min(o1, trig) if filled else None
            rows_out.append({
                "code": code, "kind": name, "gap_skip": skip_gap,
                "filled": filled, "px": px, "sell": sell,
                "ret": (sell / px - 1 - COST) if filled and px else None,
                "trig_vs_close": (trig / c - 1) if not name.startswith("A") else 0.0,
                "close_above_trig": (rows[i + 1][4] > trig) if not name.startswith("A") else True,
            })

print(f"信号总数 {n_sig_total}（站上MA20 + 缩量<0.9）\n")

kinds = ["A 无区间(开盘买)", "B 固定回撤3%", "C 回踩MA5", "D 回踩MA10", "E 回踩MA20", "F +1ATR宽容"]


def report(filt_gap, title):
    print(f"── {title} ──")
    hdr = f"{'entry 档':<16}{'触发率':>8}{'成交数':>8}{'E(收益|成交)':>14}{'胜率':>8}{'乘积':>10}"
    print(hdr)
    print("-" * len(hdr))
    best = None
    for k in kinds:
        arr = [r for r in rows_out if r["kind"] == k and (not r["gap_skip"] or not filt_gap)]
        n_all = len([r for r in rows_out if r["kind"] == k])
        filled = [r for r in arr if r["filled"]]
        p = len(filled) / n_all if n_all else 0
        e = sum(r["ret"] for r in filled) / len(filled) if filled else 0
        win = sum(1 for r in filled if r["ret"] > 0) / len(filled) * 100 if filled else 0
        prod = p * e
        print(f"{k:<16}{p*100:>7.1f}%{len(filled):>8}{e*100:>+13.2f}%{win:>7.1f}%{prod*100:>+9.3f}%")
        if best is None or prod > best[1]:
            best = (k, prod)
    print(f"→ 乘积最优：{best[0]}（{best[1]*100:+.3f}% / 每次信号）\n")


report(False, "不过滤高开")
report(True, "剔除次日高开 >5%")

# 价格质量：成交当日收盘是否仍在触发价上方
print("── 成交质量（触发后当日收盘是否守住触发价）──")
for k in kinds[1:]:
    arr = [r for r in rows_out if r["kind"] == k and r["filled"] and not r["gap_skip"]]
    if not arr:
        continue
    keep = [r for r in arr if r["close_above_trig"]]
    lose = [r for r in arr if not r["close_above_trig"]]
    e1 = sum(r["ret"] for r in keep) / len(keep) if keep else 0
    e2 = sum(r["ret"] for r in lose) / len(lose) if lose else 0
    print(f"{k:<16} 守住 {len(keep):>5} 次 {e1*100:>+7.2f}% | 失守 {len(lose):>5} 次 {e2*100:>+7.2f}%")

# 触发深度 vs 收益
print("\n── 触发价相对收盘的位置 vs 收益（各档平均）──")
for k in kinds[1:]:
    arr = [r for r in rows_out if r["kind"] == k and r["filled"] and not r["gap_skip"]]
    if arr:
        depth = sum(r["trig_vs_close"] for r in arr) / len(arr)
        e = sum(r["ret"] for r in arr) / len(arr)
        print(f"{k:<16} 触发位相对收盘 {depth*100:>+6.2f}% | 收益 {e*100:>+6.2f}%")
