#!/usr/bin/env python3
"""每日板块盯盘 L1（2026-11-27 老大要的：把算力租赁 / AIDC 纳入每日扫描）

数据全部走 hithink-finance CLI（remote 优先），不编造。
输出：Markdown 到 stdout + 落盘 ~/.hermes/reports/sector_daily_YYYYMMDD.md

用法：
  python3 ~/.hermes/scripts/sector_daily_watch.py
  python3 ~/.hermes/scripts/sector_daily_watch.py --date 20261127 --quiet
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime

WATCHLIST = os.path.expanduser("~/.hermes/stock-portfolio/sector_daily_watchlist.yaml")
REPORT_DIR = os.path.expanduser("~/.hermes/reports")
SCRATCH = os.path.expanduser("~/.hermes/cache/scratch/sector_watch")
CHUNK = 10


def run(args, timeout=180):
    r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    return r.stdout, r.stderr, r.returncode


def cli_json(args, timeout=180):
    out, err, rc = run(["hithink-finance", "--source", "remote"] + args + ["--format", "json"], timeout)
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        sys.stderr.write(f"[warn] JSON 解析失败 rc={rc}: {(out or err)[:300]}\n")
        return None


def load_watchlist():
    """极简 YAML 解析（只支持本文件的扁平结构），避免依赖 pyyaml。"""
    items, cur = [], {}
    with open(WATCHLIST, encoding="utf-8") as f:
        for line in f:
            s = line.strip()
            if s.startswith("- code:"):
                if cur:
                    items.append(cur)
                cur = {"code": s.split(":", 1)[1].strip()}
            elif cur and s.startswith("name:"):
                cur["name"] = s.split(":", 1)[1].strip()
            elif cur and s.startswith("note:"):
                cur["note"] = s.split(":", 1)[1].strip()
    if cur:
        items.append(cur)
    return items


def fetch_history(codes, days=140):
    os.makedirs(SCRATCH, exist_ok=True)
    end_ms = int(datetime.now().timestamp() * 1000)
    start_ms = end_ms - days * 86400 * 1000
    result = {}
    for i in range(0, len(codes), CHUNK):
        part = codes[i:i + CHUNK]
        cf = os.path.join(SCRATCH, f"codes_{i}.txt")
        with open(cf, "w") as f:
            f.write("\n".join(part))
        out_csv = os.path.join(SCRATCH, f"hist_{i}.csv")
        run(["hithink-finance", "--source", "remote", "index", "history-batch",
             "--codes-file", cf, "--start-ms", str(start_ms), "--end-ms", str(end_ms),
             "--output", out_csv, "--file-format", "csv"])
        if not os.path.exists(out_csv):
            continue
        with open(out_csv, encoding="utf-8") as f:
            lines = f.read().splitlines()
        for line in lines[1:]:
            parts = line.split(",", 2)
            if len(parts) < 3:
                continue
            code, _ts, blob = parts
            blob = blob.strip()
            if blob.startswith('"') and blob.endswith('"'):
                blob = blob[1:-1].replace('""', '"')
            try:
                result[code] = json.loads(blob)
            except json.JSONDecodeError:
                pass
    return result


def pct(a, b):
    return (a / b - 1) * 100 if b else None


def elapsed_session_fraction():
    """当前时刻已完成的交易时间占比（用于盘中量能折算）。"""
    now = datetime.now()
    if now.weekday() >= 5:
        return 1.0
    t = now.hour * 60 + now.minute
    if t < 570:      # 盘前：无当日成交
        return 1.0
    if t <= 690:     # 上午
        return max((t - 570) / 240, 0.02)
    if t < 780:      # 午休
        return 0.5
    if t <= 900:     # 下午
        return (120 + (t - 780)) / 240
    return 1.0


def fmt(v, suffix="%", sign=True):
    if v is None:
        return "—"
    return f"{v:+.2f}{suffix}" if sign else f"{v:.2f}{suffix}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=datetime.now().strftime("%Y%m%d"))
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    watch = load_watchlist()
    codes = [w["code"] for w in watch]
    name_of = {w["code"]: w.get("name", w["code"]) for w in watch}

    # 1. 实时快照
    snap = cli_json(["index", "snapshot", "--thscodes", ",".join(codes)])
    live = {}
    if snap and snap.get("ok"):
        for i in snap["data"]["item"]:
            live[i["thscode"]] = i
    # 2. 日线
    hist = fetch_history(codes)
    # 3. 成分股
    members = {}
    for c in codes:
        d = cli_json(["index", "constituents", "--thscode", c], timeout=120)
        if d and d.get("ok"):
            members[c] = {x["ticker"] for x in d["data"]["item"]}
    # 4. 涨停池
    lup = cli_json(["special", "limit-up-pool"], timeout=120)
    limit_up = []
    if lup and lup.get("ok"):
        limit_up = lup["data"]["item"]

    rows = []
    for c in codes:
        bars = hist.get(c) or []
        s = live.get(c, {})
        close = s.get("last_price")
        prev = s.get("prev_price")
        bars_closes = [b["close_price"] for b in bars]
        if close is None and bars_closes:
            close = bars_closes[-1]
        # 用实时价替换最后一根（盘中）
        series = bars_closes[:-1] + [close] if bars_closes else []
        m = {"code": c, "name": name_of.get(c, c), "close": close}
        if len(series) >= 21:
            ma = lambda n: sum(series[-n:]) / n
            m["chg"] = pct(close, prev) if prev else pct(close, series[-2])
            m["ret5"] = pct(close, series[-6])
            m["ret20"] = pct(close, series[-21])
            m["ma5"], m["ma20"], m["ma60"] = ma(5), ma(20), ma(60) if len(series) >= 60 else None
            m["vs_ma20"] = pct(close, m["ma20"])
            m["vs_ma60"] = pct(close, m["ma60"]) if m["ma60"] else None
            hi = max(b["high_price"] for b in bars[-60:])
            m["dd60"] = pct(close, hi)
            turns = [(b.get("turnover") or 0) for b in bars]
            if len(turns) >= 25 and (s.get("turnover") or 0) > 0:
                avg = sum(turns[-25:-5]) / 20
                frac = elapsed_session_fraction()
                tx = (s["turnover"]) / avg if avg else None
                if tx is not None and frac < 1.0:
                    tx = tx / frac   # 盘中折算成全天预估
                    m["tx_est"] = True
                m["turn_x"] = tx
            else:
                m["turn_x"] = None
            m["trend"] = "多头" if (m["ma20"] and m["ma60"] and m["ma20"] > m["ma60"]) else "空头"
            m["pos"] = "站上MA20" if close > m["ma20"] else "MA20下方"
        else:
            for k in ("chg", "ret5", "ret20", "ma20", "ma60", "vs_ma20", "vs_ma60", "dd60", "turn_x"):
                m[k] = None
            m["trend"], m["pos"] = "—", "—"
        # 板块内涨停
        mem = members.get(c)
        if mem is not None:
            ups = [x for x in limit_up if x.get("ticker") in mem]
            m["lu_count"] = len(ups)
            ups.sort(key=lambda x: -(x.get("seal_money") or 0))
            m["lu_names"] = [f"{x['name']}({x.get('continue_day_text') or '首板'})" for x in ups[:5]]
        else:
            m["lu_count"], m["lu_names"] = None, []
        rows.append(m)

    rows.sort(key=lambda r: -(r.get("chg") or -99))

    lines = [f"# 板块日频盯盘 {args.date[:4]}-{args.date[4:6]}-{args.date[6:]}", ""]
    lines.append("| 板块 | 今日 | 5日 | 20日 | vs MA20 | 趋势 | 量能 | 距60日高 | 涨停数 |")
    lines.append("|---|---|---|---|---|---|---|---|---|")
    for r in rows:
        lines.append("| {name} | {chg} | {r5} | {r20} | {ma20} | {trend} | {tx} | {dd} | {lu} |".format(
            name=r["name"], chg=fmt(r["chg"]), r5=fmt(r.get("ret5")), r20=fmt(r.get("ret20")),
            ma20=fmt(r.get("vs_ma20")), trend=r["trend"],
            tx=(f"{r['turn_x']:.2f}x{'*' if r.get('tx_est') else ''}" if r.get("turn_x") else "—"),
            dd=fmt(r.get("dd60")), lu=(r["lu_count"] if r["lu_count"] is not None else "—")))
    lines.append("")
    for r in rows:
        if r.get("lu_names"):
            lines.append(f"- **{r['name']}** 涨停 {r['lu_count']} 只：{'、'.join(r['lu_names'])}")
    # 一句结论
    if rows:
        top = rows[0]
        lines.append("")
        lines.append(f"**最强：{top['name']} {fmt(top.get('chg'))}；位置 {top['pos']}，趋势 {top['trend']}。**")
    md = "\n".join(lines) + "\n"

    os.makedirs(REPORT_DIR, exist_ok=True)
    path = os.path.join(REPORT_DIR, f"sector_daily_{args.date}.md")
    with open(path, "w", encoding="utf-8") as f:
        f.write(md)

    if not args.quiet:
        print(md)
    print(f"[saved] {path}", file=sys.stderr)


if __name__ == "__main__":
    main()
