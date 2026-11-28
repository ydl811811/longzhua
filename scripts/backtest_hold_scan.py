#!/usr/bin/env python3
"""持有周期扫描：回踩 A / 突破 B / 随机基准，在 HOLD = 1..20 个交易日下的期望与胜率。

复用 backtest_buy.py 的个股日线缓存。信号日 t 收盘确认，t+1 开盘买，t+HOLD 收盘卖。
"""
import json
import os
import statistics

C = os.path.expanduser("~/.hermes/cache/scratch/backtest")
bars = json.load(open(os.path.join(C, "bars.json")))
HOLDS = [1, 2, 3, 5, 7, 10, 15, 20]
MAXH = max(HOLDS)


def signals(rows):
    """返回 [(i, kind)]，kind ∈ {'A','B'}，不含未来数据。"""
    out = []
    for i in range(21, len(rows) - 1):
        d, o, h, l, c, v = rows[i]
        window = rows[i - 20:i]
        cl = [x[4] for x in window]
        vs = [x[5] for x in window]
        ma10 = sum(cl[-10:]) / 10
        ma20 = sum(cl) / 20
        hhv20 = max(x[2] for x in window)
        vol_ma5 = sum(vs[-5:]) / 5 if sum(vs[-5:]) else 0
        if c > ma20 and l <= ma10 * 1.01 and c >= ma10 and vol_ma5 and v < vol_ma5 * 0.9:
            out.append((i, "A"))
        if c > hhv20 and cl[-1] < hhv20 and vol_ma5 and v >= vol_ma5 * 1.5:
            out.append((i, "B"))
    return out


# 预计算信号
SIG = {code: signals(rows) for code, rows in bars.items()}
print(f"样本 {len(bars)} 只，信号 A {sum(1 for s in SIG.values() for x in s if x[1]=='A')} 个，"
      f"B {sum(1 for s in SIG.values() for x in s if x[1]=='B')} 个\n")

hdr = f"{'持有':<6}{'基准均值':>10}{'A 均值':>10}{'A 超额':>10}{'A 胜率':>9}{'B 均值':>10}{'B 超额':>10}{'B 胜率':>9}{'A 样本':>8}"
print(hdr)
print("-" * len(hdr))

rows_out = []
for H in HOLDS:
    base, A, B = [], [], []
    for code, rows in bars.items():
        for i, kind in SIG[code]:
            if i + H > len(rows) - 1:
                continue
            o1 = rows[i + 1][1]
            cH = rows[i + H][4]
            if not o1 or not cH:
                continue
            r = cH / o1 - 1
            base.append(r)
            (A if kind == "A" else B).append(r)
    bm = sum(base) / len(base) if base else 0
    am = sum(A) / len(A) if A else 0
    bmm = sum(B) / len(B) if B else 0
    aw = sum(1 for x in A if x > 0) / len(A) * 100 if A else 0
    bw = sum(1 for x in B if x > 0) / len(B) * 100 if B else 0
    print(f"{H:<6}{bm*100:>+9.2f}%{am*100:>+9.2f}%{(am-bm)*100:>+9.2f}%{aw:>8.1f}%"
          f"{bmm*100:>+9.2f}%{(bmm-bm)*100:>+9.2f}%{bw:>8.1f}%{len(A):>8}")
    rows_out.append((H, bm, am, bmm, aw, bw, len(A)))

best = max(rows_out, key=lambda x: x[2] - x[1])
print(f"\nA 超额最高：持有 {best[0]} 日，超额 {(best[2]-best[1])*100:+.2f}%")
bestA = max(rows_out, key=lambda x: x[2])
print(f"A 绝对均值最高：持有 {bestA[0]} 日，均值 {bestA[2]*100:+.2f}%")
