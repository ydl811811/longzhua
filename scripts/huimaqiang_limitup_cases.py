#!/usr/bin/env python3
"""回马枪池收盘涨停案例收集（每个交易日 15:10 由 cron 调用）。

做法：
  · 读 huimaqiang_pool.yaml 全部池票（含 mute/unexecutable）+ monitor_watched.yaml 的 TOP5 标记
  · 腾讯实时快照（收盘后取值）
  · 涨停价：创业板/科创板 20%，其余 10%（ROUND_HALF_UP 到分）
  · 记录当日池内每只票的收盘快照（分母）+ 收盘涨停票（案例，分子）
  · 写入 huimaqiang_limitup_cases.yaml（按日期幂等：重跑覆盖当天块）

输出：
  · stdout 有涨停案例才输出汇总（cron no_agent 空 stdout = 不推送）
  · 进度/跳过写 stderr

用法：
  python3 huimaqiang_limitup_cases.py            # 正常：非收盘后/非交易日直接跳过
  python3 huimaqiang_limitup_cases.py --force-close --out /tmp/x.yaml   # 自测
"""
import argparse
import datetime as dt
import os
import re
import sys
import urllib.request
from decimal import Decimal, ROUND_HALF_UP

import yaml

BASE = os.path.expanduser("~/.hermes/stock-portfolio")
POOL = os.path.join(BASE, "huimaqiang_pool.yaml")
WATCHED = os.path.join(BASE, "monitor_watched.yaml")
OUT = os.path.join(BASE, "huimaqiang_limitup_cases.yaml")


def quote(codes):
    syms = [("sh" if c[0] == "6" else "sz") + c for c in codes]
    raw = urllib.request.urlopen("https://qt.gtimg.cn/q=" + ",".join(syms), timeout=15).read().decode("gbk")
    out = {}
    for line in raw.strip().split(";"):
        if '="' not in line:
            continue
        f = line.split('="', 1)[1].strip('"').split("~")
        if len(f) < 50:
            continue
        out[f[2]] = f
    return out


def limit_price(prev, code):
    rate = Decimal("0.20") if code[:2] in ("30", "68") else Decimal("0.10")
    return float((Decimal(str(prev)) * (1 + rate)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=OUT)
    ap.add_argument("--force-close", action="store_true", help="跳过交易日期/时间闸（自测用）")
    args = ap.parse_args()

    now = dt.datetime.now()
    today = now.strftime("%Y-%m-%d")
    pool = yaml.safe_load(open(POOL, encoding="utf-8"))["watched"]

    wdoc = yaml.safe_load(open(WATCHED, encoding="utf-8"))
    top5 = set()
    for x in wdoc.get("watched", []):
        if x.get("from_pool") == "huimaqiang_pool.yaml":
            top5.add(str(x["code"]))
    try:
        for x in (wdoc.get("huimaqiang_top5") or []):
            if isinstance(x, dict) and x.get("code"):
                top5.add(str(x["code"]))
    except Exception:
        pass

    q = quote([x["code"] for x in pool])

    # 时间闸：必须拿到今天 15:00 之后（收盘）的快照
    ts = None
    for f in q.values():
        if f[30] and len(f[30]) >= 12:
            ts = f[30]
            break
    if not args.force_close:
        if not ts or ts[:8] != now.strftime("%Y%m%d") or ts[8:12] < "1500":
            print(f"[skip] 非收盘后数据 ts={ts} now={now:%Y-%m-%d %H:%M}", file=sys.stderr)
            return 0

    snapshot, cases = [], []
    for x in pool:
        code, name = str(x["code"]), x["name"]
        f = q.get(code)
        if not f:
            print(f"[warn] {code} 无行情", file=sys.stderr)
            continue
        prev = float(f[4])
        close = float(f[3])
        high, low = float(f[33]), float(f[34])
        lp = limit_price(prev, code)
        pct = round((close / prev - 1) * 100, 2)
        touched = high >= lp - 0.005
        limit_up = close >= lp - 0.005
        note = x.get("note", "") or ""
        m1 = re.search(r"首板\((\d{4}-\d{2}-\d{2})\)", note)
        m2 = re.search(r"回落.*?最低\s*([0-9.]+)", note)
        e_min, e_max = x.get("entry_min"), x.get("entry_max")
        touched_entry = bool(e_min is not None and e_max is not None and low <= e_max and high >= e_min)
        rec = {
            "code": code, "name": name,
            "close": close, "pct": pct, "prev_close": prev,
            "high": high, "low": low, "limit_price": lp,
            "limit_up": limit_up, "touched_limit": touched,
            "amount_yi": round(float(f[37]) / 1e4, 2),
            "turnover_pct": float(f[38]) if f[38] else None,
            "volume_ratio": float(f[49]) if f[49] else None,
        }
        snapshot.append(rec)
        if limit_up:
            case = dict(rec)
            case.update({
                "first_board_date": m1.group(1) if m1 else None,
                "pullback_low": float(m2.group(1)) if m2 else None,
                "confirm_low_floor": x.get("confirm_low_floor"),
                "final_score": x.get("final_score"),
                "status": x.get("status"),
                "executable": x.get("status") != "unexecutable",
                "in_top5": code in top5,
                "entry_min": e_min, "entry_max": e_max,
                "stop_loss": x.get("stop_loss"),
                "touched_entry_zone": touched_entry,
                "note": note,
            })
            cases.append(case)

    doc = {"meta": {}, "days": []}
    if os.path.exists(args.out):
        old = yaml.safe_load(open(args.out, encoding="utf-8")) or {}
        doc["days"] = [d for d in (old.get("days") or []) if d.get("date") != today]
    doc["days"].append({
        "date": today,
        "pool_size": len(snapshot),
        "limit_up_count": len(cases),
        "cases": cases,
        "pool_snapshot": snapshot,
    })
    doc["days"].sort(key=lambda d: d["date"])
    all_cases = sum(len(d.get("cases") or []) for d in doc["days"])
    doc["meta"] = {
        "updated": now.strftime("%Y-%m-%d %H:%M"),
        "desc": "回马枪池每日收盘涨停案例（交易日15:10自动收集）；cases=收盘涨停，pool_snapshot=当日池内全部票（分母）",
        "days_count": len(doc["days"]),
        "cases_total": all_cases,
    }
    tmp = args.out + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        yaml.safe_dump(doc, f, allow_unicode=True, sort_keys=False, width=120)
    os.replace(tmp, args.out)

    print(f"[saved] {args.out} date={today} pool={len(snapshot)} limit_up={len(cases)}", file=sys.stderr)
    if cases:
        lines = [f"📈 回马枪池收盘涨停收集 {today}（{len(cases)}/{len(snapshot)} 只）"]
        for c in cases:
            tag = "TOP5" if c["in_top5"] else "池内"
            if not c["executable"]:
                tag += "/unexecutable"
            zone = "触买入区" if c["touched_entry_zone"] else "未触买入区"
            lines.append(f"· {c['name']}({c['code']}) 收 {c['close']:.2f} 涨停 {c['pct']:+.2f}% | {tag} | 分 {c['final_score']} | 首板 {c['first_board_date']} | {zone}")
        lines.append(f"已归档 {os.path.basename(args.out)}：累计 {len(doc['days'])} 天 / {all_cases} 例")
        print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
