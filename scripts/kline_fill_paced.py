#!/usr/bin/env python3
"""161 日更缺口补数（主控自建，2026-12-23 事故专用）
- 只补指定日期的缺失行；INSERT OR IGNORE，幂等可重入
- 串行 + 节流 + 连续失败自动冷却，规避 hithink 后端空响应
- 不改生产脚本 daily_kline_update_hithink.py，不改闸阈值
"""
import argparse, json, sqlite3, subprocess, sys, time
from datetime import datetime, timezone, timedelta

CST = timezone(timedelta(hours=8))
DB = "/home/yu/.hermes/stock-portfolio/backtest_data/astock_10y.db"

def suffix(s):
    return {"6": "SH", "0": "SZ", "3": "SZ", "9": "BJ", "8": "BJ"}[s[0]]

def d2ms(d):
    return int(datetime.strptime(d, "%Y-%m-%d").replace(tzinfo=CST).timestamp() * 1000)

def ms2d(x):
    return datetime.fromtimestamp(x / 1000, CST).strftime("%Y-%m-%d")

def fetch(codes, s_ms, e_ms):
    cmd = ["hithink-finance", "--source", "remote", "market", "history-batch",
           "--thscodes", ",".join(c + "." + suffix(c) for c in codes),
           "--start-ms", str(s_ms), "--end-ms", str(e_ms), "--adjust", "forward"]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if not r.stdout.strip():
        raise RuntimeError(f"empty_stdout rc={r.returncode} stderr={r.stderr[:200]!r} cmd={cmd[0]}")
    d = json.loads(r.stdout)
    if not d.get("ok"):
        raise RuntimeError(str(d)[:160])
    out = {}
    for it in d["data"]["item"]:
        sym = it["thscode"].split(".")[0]
        for row in it.get("item", []):
            out.setdefault((sym, ms2d(row["date_ms"])), row)
    return out

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", required=True)
    ap.add_argument("--anchor", required=True)
    ap.add_argument("--batch", type=int, default=10)
    ap.add_argument("--sleep", type=float, default=0.6)
    ap.add_argument("--maxfail", type=int, default=5)
    ap.add_argument("--cool", type=int, default=90)
    a = ap.parse_args()

    con = sqlite3.connect(a.db if hasattr(a, "db") else DB)
    have = {r[0] for r in con.execute("select distinct symbol from kline where trade_date=?", (a.date,))}
    anchor = [r[0] for r in con.execute("select distinct symbol from kline where trade_date=? order by symbol", (a.anchor,))]
    todo = [s for s in anchor if s not in have]
    print(f"[fill] date={a.date} anchor_rows={len(anchor)} already={len(have)} todo={len(todo)}", flush=True)
    if not todo:
        return
    prev_close = dict(con.execute("select symbol, close from kline where trade_date=?", (a.anchor,)))
    s_ms, e_ms = d2ms(a.date), d2ms(a.date) + 86400000
    batches = [todo[i:i + a.batch] for i in range(0, len(todo), a.batch)]
    ok_sym, fail_b, streak, t0 = 0, 0, 0, time.time()
    for bi, b in enumerate(batches, 1):
        got = None
        for attempt in range(3):
            try:
                got = fetch(b, s_ms, e_ms)
                break
            except Exception as e:
                last = e
                time.sleep(2 * (attempt + 1))
        if not got:
            streak += 1; fail_b += 1
            print(f"[fill] err: {type(last).__name__}: {str(last)[:140]}", flush=True)
            if streak >= a.maxfail:
                print(f"[fill] cool {a.cool}s after {streak} consecutive fails", flush=True)
                time.sleep(a.cool); streak = 0
            continue
        streak = 0
        rows = []
        for s in b:
            r = got.get((s, a.date))
            if not r:
                continue
            pc = prev_close.get(s)
            o, h, l, c = r["open_price"], r["high_price"], r["low_price"], r["close_price"]
            chg = None if pc is None else round(c - pc, 2)
            pct = None if not pc else round((c / pc - 1) * 100, 2)
            amp = None if not pc else round((h - l) / pc * 100, 2)
            rows.append((s, a.date, o, c, h, l, round(r["volume"], 2), round(r["turnover"], 2), amp, pct, chg, None))
        if rows:
            con.executemany("insert or ignore into kline(symbol,trade_date,open,close,high,low,volume,amount,amplitude,pct_chg,change,turnover) values (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
            con.commit()
            ok_sym += len(rows)
        if bi % 25 == 0:
            print(f"[fill] {bi}/{len(batches)} batches ok_sym={ok_sym} fail_b={fail_b} elapsed={time.time()-t0:.0f}s", flush=True)
        time.sleep(a.sleep)
    n = con.execute("select count(*) from kline where trade_date=?", (a.date,)).fetchone()[0]
    print(f"[fill] DONE date={a.date} rows={n} ok_sym={ok_sym} fail_batches={fail_b} elapsed={time.time()-t0:.0f}s", flush=True)

if __name__ == "__main__":
    main()
