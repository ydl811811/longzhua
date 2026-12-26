#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ETF/指数新鲜度检查（独立脚本，不改 data_integrity_gate.py）。

交易日 16:40 后检查 etf_kline / index_kline 的 max(trade_date) 是否等于当日；
不等则打 ALARM 并非零退出，写日志。日更失败时不再静默停在旧交易日。
用法: python3 etf_index_freshness.py [--date YYYY-MM-DD] [--force] [--log PATH]
"""
import argparse, datetime, os, sqlite3, sys

BASE = "/home/yu/.hermes/stock-portfolio/backtest_data"
EDB = f"{BASE}/etf_10y.db"
ADB = f"{BASE}/astock_10y.db"
LOG = "/home/yu/.hermes/logs/etf_index_freshness.log"

def info(db, table):
    c = sqlite3.connect("file:" + db + "?mode=ro", uri=True, timeout=15)
    try:
        mx, = c.execute(f"SELECT max(trade_date) FROM {table}").fetchone()
        cnt = c.execute(f"SELECT count(*) FROM {table} WHERE trade_date=?", (mx,)).fetchone()[0] if mx else 0
        return mx, cnt
    finally:
        c.close()

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=datetime.date.today().isoformat(), help="期望交易日 YYYY-MM-DD")
    ap.add_argument("--force", action="store_true", help="跳过 16:40 时点闸（用于补数后首跑/测试）")
    ap.add_argument("--log", default=LOG)
    a = ap.parse_args()
    now = datetime.datetime.now()
    today = datetime.date.today()
    expected = a.date
    ts = now.strftime("%Y-%m-%d %H:%M:%S")
    lines = []
    if not a.force:
        if today.weekday() >= 5:
            lines.append(f"[{ts}] SKIP 非交易日（周末）"); print(lines[-1]); return 0
        if now.hour * 60 + now.minute < 16 * 60 + 40:
            lines.append(f"[{ts}] SKIP 未到 16:40 检查时点"); print(lines[-1]); return 0
    em, ec = info(EDB, "etf_kline")
    im, ic = info(ADB, "index_kline")
    ok = (em == expected) and (im == expected)
    tag = "PASS" if ok else "ALARM"
    lines.append(f"[{ts}] {tag} expected={expected} etf_kline max={em} rows={ec} index_kline max={im} rows={ic}")
    lines.append(f"etf_kline: max(trade_date)={em} rows={ec} {'OK' if em == expected else 'STALE'}")
    lines.append(f"index_kline: max(trade_date)={im} rows={ic} {'OK' if im == expected else 'STALE'}")
    if not ok:
        lines.append("ALARM：ETF/指数库未更新到当日，禁止报「日更结束」")
    print("\n".join(lines[1:]), flush=True)
    os.makedirs(os.path.dirname(a.log), exist_ok=True)
    with open(a.log, "a", encoding="utf-8") as f:
        f.write(lines[0] + "\n")
    return 0 if ok else 1

if __name__ == "__main__":
    sys.exit(main())
