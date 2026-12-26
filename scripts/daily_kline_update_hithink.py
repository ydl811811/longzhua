#!/usr/bin/env python3
"""回填/日更 141 astock_10y.db：hithink history-batch --adjust forward（全宇宙，前复权）。

用法:
  python3 daily_kline_update_hithink.py --start 2026-12-11 --end 2026-12-18   # 补
  python3 daily_kline_update_hithink.py --days 10                             # 日更（近10交易日）
  python3 daily_kline_update_hithink.py ... --dry

口径:
  - 宇宙 = 库内 max(trade_date) 当日的全部 symbol（与现有日更一致）
  - 价格 = hithink history-batch --adjust forward（前复权，与库内 fqt=1 一致；实测 12-11..12-16 现存行逐字相等）
  - volume: API 股 → 库 股（不换算、不推断）；amount = API turnover（元）
  - amplitude/pct_chg/change 由前收盘链算；turnover 留 NULL（batch 不提供）
  - INSERT OR IGNORE：已有行不动
"""
import argparse, concurrent.futures as cf, json, sqlite3, subprocess, sys, time
from datetime import datetime, timezone, timedelta

CST = timezone(timedelta(hours=8))
DB = "/home/yu/.hermes/stock-portfolio/backtest_data/astock_10y.db"


def suffix(s):
    return {"6": "SH", "0": "SZ", "3": "SZ", "9": "BJ", "8": "BJ"}[s[0]]


def d2ms(d):
    return int(datetime.strptime(d, "%Y-%m-%d").replace(tzinfo=CST).timestamp() * 1000)


def ms2d(x):
    return datetime.fromtimestamp(x / 1000, CST).strftime("%Y-%m-%d")


def fetch_batch(codes, s_ms, e_ms, retries=3):
    cmd = ["hithink-finance", "--source", "remote", "market", "history-batch",
           "--thscodes", ",".join(c + "." + suffix(c) for c in codes),
           "--start-ms", str(s_ms), "--end-ms", str(e_ms), "--adjust", "forward"]
    last = None
    for i in range(retries):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
            if r.returncode != 0 or not (r.stdout or "").strip():
                err = (r.stderr or "").replace("\n", " ")[:200]
                raise RuntimeError(f"CLI rc={r.returncode} stdout_len={len(r.stdout or '')} stderr={err}")
            try:
                d = json.loads(r.stdout)
            except Exception as je:
                err = (r.stderr or "").replace("\n", " ")[:200]
                raise RuntimeError(f"JSON decode fail: {je}; CLI rc={r.returncode} stderr={err}")
            if not d.get("ok"):
                raise RuntimeError("CLI ok=false: " + str(d)[:200])
            out = {}
            for it in d["data"]["item"]:
                sym = it["thscode"].split(".")[0]
                for row in it.get("item", []):
                    out.setdefault((sym, ms2d(row["date_ms"])), row)
            return out
        except Exception as e:
            last = e
            time.sleep(2 * (i + 1))
    print(f"[WARN] batch fail: {codes[0]}..{codes[-1]}: {last}", file=sys.stderr)
    return {}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DB)
    ap.add_argument("--start"); ap.add_argument("--end")
    ap.add_argument("--days", type=int)
    ap.add_argument("--anchor", help="宇宙取该日 symbol + 前收（默认 max trade_date）")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--batch", type=int, default=10)
    ap.add_argument("--dry", action="store_true")
    a = ap.parse_args()
    if a.batch > 10:
        ap.error("--batch 最大 10（hithink history-batch 单次最多 10 个 thscodes）")

    con = sqlite3.connect(a.db)
    anchor = a.anchor or con.execute("select max(trade_date) from kline").fetchone()[0]
    syms = [r[0] for r in con.execute("select distinct symbol from kline where trade_date=? order by symbol", (anchor,))]
    if not a.start:  # 日更：从库内最后交易日往后到今天
        from datetime import date
        today = datetime.now(CST).date()
        a.start = (datetime.strptime(anchor, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
        a.end = today.strftime("%Y-%m-%d")
    print(f"universe={len(syms)} anchor={anchor} range={a.start}..{a.end}")
    if a.start > a.end:
        # range 反转 = 库已追平当日（anchor 已是最新交易日，start=anchor+1 > today）。
        # 旧版继续算 end-ms=d2ms(end)+86400000-1 < start-ms → 上游 CLI_BAD_ARGUMENT
        # "end-ms must be >= start-ms"，558 批全失败 → 假 missing_syms（实际 inserted 0、数据无损）。
        print(f"already up-to-date: start={a.start} > end={a.end}（库已追平当日，跳过取数）", flush=True)
        return

    prev_close = {}
    for s, d, c in con.execute("select symbol, trade_date, close from kline where trade_date=?", (anchor,)):
        prev_close[s] = c

    s_ms, e_ms = d2ms(a.start), d2ms(a.end) + 86400000 - 1
    batches = [syms[i:i + a.batch] for i in range(0, len(syms), a.batch)]
    got, failed = {}, 0
    with cf.ThreadPoolExecutor(a.workers) as ex:
        futs = {ex.submit(fetch_batch, b, s_ms, e_ms): b for b in batches}
        for f in cf.as_completed(futs):
            r = f.result()
            if not r:
                failed += 1
            got.update(r)

    # 全量重试失败批次
    done_syms = {k[0] for k in got}
    missing = [s for s in syms if s not in done_syms]
    print(f"fetched rows={len(got)} symbols={len(done_syms)} missing_syms={len(missing)} failed_batches={failed}")
    if missing and not a.dry:
        for b in [missing[i:i + a.batch] for i in range(0, len(missing), a.batch)]:
            got.update(fetch_batch(b, s_ms, e_ms, retries=5))
        missing = [s for s in syms if s not in {k[0] for k in got}]
        print(f"after retry missing_syms={len(missing)} {missing[:5]}")

    dates = sorted({k[1] for k in got})
    rows = []
    for s in syms:
        pc = prev_close.get(s)
        for d in dates:
            r = got.get((s, d))
            if not r:
                continue
            o, h, l, c = r["open_price"], r["high_price"], r["low_price"], r["close_price"]
            chg = None if pc is None else round(c - pc, 2)
            pct = None if not pc else round((c / pc - 1) * 100, 2)
            amp = None if not pc else round((h - l) / pc * 100, 2)
            rows.append((s, d, o, c, h, l, round(r["volume"], 2), round(r["turnover"], 2),
                         amp, pct, chg, None))
            pc = c
    print("rows to insert:", len(rows), "per-day:", {d: sum(1 for x in rows if x[1] == d) for d in dates})
    if a.dry:
        return
    cur = con.executemany(
        "insert or ignore into kline(symbol,trade_date,open,close,high,low,volume,amount,amplitude,pct_chg,change,turnover) "
        "values (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    con.commit()
    print("inserted:", cur.rowcount)
    print("max(trade_date):", con.execute("select max(trade_date) from kline").fetchone()[0])
    for d in dates:
        print(d, con.execute("select count(*) from kline where trade_date=?", (d,)).fetchone()[0])


if __name__ == "__main__":
    main()
