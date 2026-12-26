#!/usr/bin/env python3
"""净值恒等式机器闸（nav identity gate）—— 检查回测引擎的日度账本与成交明细是否自洽。

为什么要有：滑点「只在成本报表、未从净值扣」这类实现缺陷，靠人看数看不出来，
但净值恒等式一秒就炸。用法两选一：
  CLI : nav_identity_check.py --daily daily.csv --trades trades.csv [--comm X --slip Y] [--json]
  API : from nav_identity_check import check; r = check(daily, trades, reported={...})

daily 列：date, cash, pos, close, eq（引擎日度输出；close=估值用收盘价，收益口径自定）
trades 列：date, side(buy|sell), qty, price(实际成交价), fee, slip(可选；单独列出的滑点元)

三条恒等式（容差默认 0.01 元；日终市值四舍五入误差按 0.015 放行）：
  A 存量:  eq_t == cash_t + pos_t * close_t
  B 流量:  eq_t - eq_{t-1} == pos_{t-1} * (close_t - close_{t-1})
                              + Σ 当日成交 signed_qty * (close_t - eff_px) - Σ fee
           signed_qty: 买 +qty、卖 -qty；eff_px: 买 price+slip/qty、卖 price-slip/qty
           （滑点若已打进 price，则 slip 列填 0；若 slip 列有数却没体现在 price 里，
             这里会自动把它折进 eff_px，于是「只在报表不在净值」会在 B 上炸出残差 = Σslip）
  C 对账:  报告里 comm/slip 合计 == 成交明细 Σfee / Σslip

退出码：0 通过；1 有违例（--json 时同时打印 JSON）。
自测：python3 nav_identity_check.py --selftest  （合成买/卖 + 真实缺陷复现）
"""
import argparse, csv, json, sys

TOL = 0.015


def _f(x, d=0.0):
    if x is None or x == "":
        return d
    return float(x)


def _norm_daily(rows):
    out = {}
    for r in rows:
        d = str(r["date"])
        out[d] = dict(cash=_f(r.get("cash")), pos=_f(r.get("pos")), close=_f(r.get("close")), eq=_f(r.get("eq")))
    return out


def _norm_trades(rows):
    out = {}
    for r in rows:
        d = str(r["date"])
        out.setdefault(d, []).append(dict(
            side=str(r.get("side", "")).lower(), qty=_f(r.get("qty")), price=_f(r.get("price")),
            fee=_f(r.get("fee")), slip=_f(r.get("slip"))))
    return out


def check(daily_rows, trade_rows, reported=None, tol=TOL):
    daily = _norm_daily(daily_rows)
    trades = _norm_trades(trade_rows)
    dates = sorted(daily)
    viol = []
    days_checked = 0
    for d in dates:
        row = daily[d]
        # A 存量
        a_res = row["eq"] - (row["cash"] + row["pos"] * row["close"])
        if abs(a_res) > tol:
            viol.append(dict(rule="A_stock", date=d, residual=round(a_res, 4),
                             detail=f"eq={row['eq']:.2f} cash+pos*close={row['cash'] + row['pos'] * row['close']:.2f}"))
        # 成交日不在账本里
        for td in trades:
            if td not in daily:
                viol.append(dict(rule="trade_date_missing", date=td, residual=None,
                                 detail=f"{len(trades[td])} trades on date not in daily ledger"))
        # B 流量
        i = dates.index(d)
        if i == 0:
            continue
        days_checked += 1
        p = daily[dates[i - 1]]
        exp = p["pos"] * (row["close"] - p["close"])
        for t in trades.get(d, []):
            if t["side"] not in ("buy", "sell") or t["qty"] <= 0:
                viol.append(dict(rule="trade_bad_side", date=d, residual=None,
                                 detail=f"side={t['side']} qty={t['qty']}"))
                continue
            sgn = 1.0 if t["side"] == "buy" else -1.0
            eff = t["price"] + sgn * (t["slip"] / t["qty"] if t["qty"] else 0.0)
            exp += sgn * t["qty"] * (row["close"] - eff) - t["fee"]
        got = row["eq"] - p["eq"]
        b_res = got - exp
        if abs(b_res) > tol:
            slp = sum(t["slip"] for t in trades.get(d, []))
            viol.append(dict(rule="B_flow", date=d, residual=round(b_res, 4),
                             detail=f"eq delta={got:.2f} expected={exp:.2f} (day slip reported={slp:.2f})"))
    # C 对账
    if reported:
        sum_fee = sum(t["fee"] for v in trades.values() for t in v)
        sum_slip = sum(t["slip"] for v in trades.values() for t in v)
        if reported.get("comm") is not None and abs(sum_fee - reported["comm"]) > tol:
            viol.append(dict(rule="C_comm", date="*", residual=round(sum_fee - reported["comm"], 4),
                             detail=f"sum fee={sum_fee:.2f} reported comm={reported['comm']:.2f}"))
        if reported.get("slip") is not None and abs(sum_slip - reported["slip"]) > tol:
            viol.append(dict(rule="C_slip", date="*", residual=round(sum_slip - reported["slip"], 4),
                             detail=f"sum slip={sum_slip:.2f} reported slip={reported['slip']:.2f}"))
    return dict(ok=not viol, days=len(dates), flow_days_checked=days_checked,
                trades=sum(len(v) for v in trades.values()), violations=viol)


def _selftest():
    # 合成：4 天，D2 买 100@2.00 fee 0.10 slip 0.10（eff=2.001）；D4 卖 100@2.10 fee 0.10 slip 0.10
    close = [1.98, 2.00, 2.05, 2.10]
    dates = ["D1", "D2", "D3", "D4"]
    good, bad = [], []
    cash = 500.0; pos = 0.0
    for i, d in enumerate(dates):
        if d == "D2":
            q = 100; px = 2.00; fee = 0.10; sl = q * 0.001
            cash -= q * px + fee + sl; pos += q
            t = [dict(date=d, side="buy", qty=q, price=px, fee=fee, slip=sl)]
        elif d == "D4":
            q = 100; px = 2.10; fee = 0.10; sl = q * 0.001
            cash += q * px - fee - sl; pos -= q
            t = [dict(date=d, side="sell", qty=q, price=px, fee=fee, slip=sl)]
        else:
            t = []
        good.append(dict(date=d, cash=cash, pos=pos, close=close[i], eq=cash + pos * close[i], _t=t))
        # 缺陷引擎：滑点未进净值（cash 不扣 sl）
        cb = cash + (q * 0.001 if d in ("D2", "D4") else 0.0)
        bad.append(dict(date=d, cash=cb, pos=pos, close=close[i], eq=cb + pos * close[i], _t=t))
    tg, tb = [], []
    for r in good:
        tg += r.pop("_t")
    tr_b = []
    for r in bad:
        tr_b += r.pop("_t")
    rg = check(good, tg)
    rb = check(bad, tr_b)
    print("selftest good:", "PASS" if rg["ok"] else "FAIL", json.dumps(rg["violations"], ensure_ascii=False)[:200])
    print("selftest bad :", "FLAGGED" if (not rb["ok"]) else "MISSED", json.dumps(rb["violations"], ensure_ascii=False)[:300])
    return 0 if (rg["ok"] and not rb["ok"]) else 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--daily"); ap.add_argument("--trades")
    ap.add_argument("--comm", type=float); ap.add_argument("--slip", type=float)
    ap.add_argument("--tol", type=float, default=TOL)
    ap.add_argument("--json", action="store_true"); ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        sys.exit(_selftest())
    if not (a.daily and a.trades):
        ap.error("需要 --daily 与 --trades（或 --selftest）")
    daily = list(csv.DictReader(open(a.daily, encoding="utf-8")))
    trades = list(csv.DictReader(open(a.trades, encoding="utf-8")))
    rep = {}
    if a.comm is not None: rep["comm"] = a.comm
    if a.slip is not None: rep["slip"] = a.slip
    r = check(daily, trades, reported=rep, tol=a.tol)
    if a.json:
        print(json.dumps(r, ensure_ascii=False))
    else:
        print("OK" if r["ok"] else "ERROR", f"days={r['days']} flow_checked={r['flow_days_checked']} trades={r['trades']}")
        for v in r["violations"][:20]:
            print("  ", v["rule"], v["date"], v["residual"], v["detail"])
    sys.exit(0 if r["ok"] else 1)


if __name__ == "__main__":
    main()
