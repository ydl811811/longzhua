#!/usr/bin/env python3
"""数据完整性闸（天时 2026-12-20 URGENT 令，三条断言；后增 D/E/F）。

**口径（2026-12-21 天时定，写进闸件头）**：`真实价 = amount/volume（元/股）`；
前复权 close 只用于收益与信号，**不许用来推均价/换手**。`amount/volume/100`（按手）作废。

每日跑：
  A) 最新交易日 symbol 数 vs 前一日，波动 >5% → ALARM
  B) max(trade_date) 与交易日历（优先本地库 kline + index_kline，腾讯仅兜底）差 >1 个交易日 → ALARM
     （交易日 16:00 后要求 gap=0；2026-12-26 天时令：腾讯 WAF 501 拦截不可作闸硬依赖，
      只换日历来源，B 项判定与阈值一个字不改）
  C) 最新交易日成交额中位数 vs 前 20 个交易日均值，偏离 >50% → ALARM
  D) 最新交易日抽 20 只验 volume 单位（股≈1.00 / 手≈0.01，混用或未知 → ALARM）
  E) kline 中 close<=0 或 volume<=0 或 amount<=0 的行数 >0 → ALARM
     （2026-12-21 天时令：历史 6,326 行 close<=0 已移入 kline_quarantine_close_nonpos 表，
      清单 sharebox/longzhua_exclusion_close_nonpos_20261221.csv；kline 现应恒为 0 行）
  F) 最新交易日抽 20 只，把 `amount/volume` 与**同期不复权参考价**（hithink-finance
     market history-batch --adjust none 的 close_price）比：只在拿到参考价的票上判定，
     无参考价（CLI 不可用/停牌/失败）直接跳过、不 ALARM；比值出 0.5–2.0 → ALARM。
     （2026-12-21 天时令：不加「ratio≠1 即 ALARM」——前复权因子小 F 的票 ratio 天然 ≫1，
      34 只失真票已整只进黑名单 sharebox/longzhua_黑名单_前复权失真_20261221.csv。）

退出码：0 = PASS；2 = ALARM（不许静默继续选股；调用方须写 daily.md 并上报）。
--notify：ALARM 时写 sharebox 告警件 + 追加 paper_etf/daily.md「数据完整性闸」段（best-effort ssh nas）。
"""
import argparse, json, os, sqlite3, subprocess, sys, urllib.request
from datetime import datetime, timezone, timedelta, time as dtime

DB = "/home/yu/.hermes/stock-portfolio/backtest_data/astock_10y.db"
CST = timezone(timedelta(hours=8))
INDEX_URL = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=sh000300,day,,,60,qfq"
SHAREBOX = "/vol2/YDL/.openclaw/workspace/sharebox"


def calendar_dates(con=None, since="2017-01-01"):
    """返回 (dates, cal_src)：优先自己的库（kline 主、index_kline 第二顺位合并），腾讯只兜底。"""
    local, srcs = set(), []
    if con is not None:
        for tbl in ("kline", "index_kline"):
            try:
                ds = [r[0] for r in con.execute(f"select distinct trade_date from {tbl} where trade_date>=?", (since,))]
            except sqlite3.Error:
                continue
            if ds:
                local.update(ds)
                srcs.append(tbl)
    if local:
        return sorted(local), "db:" + "+".join(srcs)
    try:
        req = urllib.request.Request(INDEX_URL, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        node = data["data"]["sh000300"]
        rows = node.get("day") or node.get("qfqday") or []
        return [x[0] for x in rows if len(x) >= 3], "tencent"
    except Exception:
        return [], "none"


def medians(con, dates):
    out = {}
    for d in dates:
        v = [r[0] for r in con.execute("select amount from kline where trade_date=? and amount is not null", (d,))]
        if not v:
            continue
        v.sort()
        out[d] = v[len(v) // 2] if len(v) % 2 else (v[len(v) // 2 - 1] + v[len(v) // 2]) / 2
    return out


def check_unit(con, d1):
    """D) 抽 20 只验 volume 单位：volume*close/amount ≈ 1.00（股）或 ≈ 0.01（手）；混用或认不出 → ALARM。"""
    syms = [r[0] for r in con.execute("select symbol from kline where trade_date=? and amount>0 and close>0 and volume>0 order by symbol", (d1,))]
    if len(syms) < 20:
        return {"samples": len(syms), "units": {}, "mixed": True, "detail": []}
    step = len(syms) / 20.0
    picks = [syms[int(i * step)] for i in range(20)]
    units, detail, bad = {}, [], []
    for s in picks:
        a, v, c = con.execute("select amount, volume, close from kline where symbol=? and trade_date=?", (s, d1)).fetchone()
        r = v * c / a  # volume*close/amount：股≈1.00，手≈0.01
        if 0.80 <= r <= 1.20:
            u = "股"
        elif 0.008 <= r <= 0.012:
            u = "手"
        else:
            u = "未知"
            bad.append(s)
        units[u] = units.get(u, 0) + 1
        detail.append({"symbol": s, "volume*close/amount": round(r, 4), "unit": u})
    return {"samples": len(picks), "units": units, "mixed": (len([k for k in units if k != "未知"]) > 1) or bool(bad),
            "unknown": bad, "detail": detail}


def check_bad_rows(con):
    """E) close<=0 或 volume<=0 或 amount<=0 的行数 >0 即 ALARM。"""
    r = con.execute(
        "select coalesce(sum(close<=0),0), coalesce(sum(volume<=0),0), "
        "coalesce(sum(amount<=0),0), coalesce(sum(close<=0 or volume<=0 or amount<=0),0) from kline"
    ).fetchone()
    return {"close_le0": r[0], "volume_le0": r[1], "amount_le0": r[2], "any": r[3]}


def _thscode(s):
    if s.startswith(("6", "9")):
        return s + ".SH"
    if s.startswith(("0", "2", "3")):
        return s + ".SZ"
    return s + ".BJ"


def check_refprice(con, d1):
    """F) 抽 20 只：amount/volume（真实价）vs 同期不复权参考价（hithink --adjust none close）。
    只在拿到参考价的票上判定；拿不到就跳过（skip），绝不因缺参考价 ALARM。"""
    syms = [r[0] for r in con.execute("select symbol from kline where trade_date=? order by symbol", (d1,))]
    if len(syms) < 20:
        return {"samples": 0, "judged": 0, "skipped": len(syms), "status": "skip(样本不足20)", "detail": []}
    step = len(syms) / 20.0
    picks = [syms[int(i * step)] for i in range(20)]
    cli = "/home/yu/.local/bin/hithink-finance"
    if not os.path.exists(cli):
        cli = "hithink-finance"
    try:
        dt = datetime.strptime(d1, "%Y-%m-%d").replace(tzinfo=CST)
    except Exception:
        return {"samples": len(picks), "judged": 0, "skipped": len(picks), "status": "skip(日期非法)", "detail": []}
    end_ms = int(dt.timestamp() * 1000) + 86400000
    start_ms = end_ms - 5 * 86400000
    refs = {}
    for i in range(0, len(picks), 10):
        codes = ",".join(_thscode(s) for s in picks[i:i + 10])
        cmd = [cli, "--source", "remote", "market", "history-batch", "--thscodes", codes,
               "--start-ms", str(start_ms), "--end-ms", str(end_ms), "--adjust", "none", "--format", "json"]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
        except Exception as e:
            return {"samples": len(picks), "judged": 0, "skipped": len(picks), "status": f"skip(CLI异常:{type(e).__name__})", "detail": []}
        if r.returncode != 0:
            return {"samples": len(picks), "judged": 0, "skipped": len(picks), "status": f"skip(CLI rc={r.returncode})", "detail": []}
        try:
            data = json.loads(r.stdout)
        except Exception:
            return {"samples": len(picks), "judged": 0, "skipped": len(picks), "status": "skip(CLI输出非JSON)", "detail": []}
        for it in (data.get("data") or {}).get("item") or []:
            code = (it.get("thscode") or "").split(".")[0]
            for row in it.get("item") or []:
                ms = row.get("date_ms")
                if ms is None:
                    continue
                dd = datetime.fromtimestamp(ms / 1000, CST).strftime("%Y-%m-%d")
                if dd == d1 and row.get("close_price"):
                    refs[code] = float(row["close_price"])
    if not refs:
        return {"samples": len(picks), "judged": 0, "skipped": len(picks), "status": "skip(无参考价)", "detail": []}
    detail, bad, judged = [], [], 0
    for s in picks:
        ref = refs.get(s)
        if not ref:
            detail.append({"symbol": s, "status": "skip(无参考价)"})
            continue
        row = con.execute("select amount, volume from kline where symbol=? and trade_date=?", (s, d1)).fetchone()
        if not row or not row[1] or not row[0]:
            detail.append({"symbol": s, "status": "skip(库内无有效量额)"})
            continue
        avg = row[0] / row[1]
        ratio = avg / ref
        judged += 1
        ok = 0.5 <= ratio <= 2.0
        if not ok:
            bad.append(s)
        detail.append({"symbol": s, "amount/volume": round(avg, 4), "ref_close_raw": round(ref, 4),
                       "ratio": round(ratio, 4), "ok": ok})
    return {"samples": len(picks), "judged": judged, "skipped": len(picks) - judged,
            "status": "ok" if not bad else "mismatch", "bad": bad, "detail": detail}


def check(db):
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    dates = [r[0] for r in con.execute("select distinct trade_date from kline order by trade_date")]
    if len(dates) < 22:
        return {"pass": False, "alarms": ["DB 交易日不足 22 天"], "checks": {}, "asof": dates[-1] if dates else None}
    d1, d0 = dates[-1], dates[-2]
    n1 = con.execute("select count(*) from kline where trade_date=?", (d1,)).fetchone()[0]
    n0 = con.execute("select count(*) from kline where trade_date=?", (d0,)).fetchone()[0]
    dev_cnt = (n1 - n0) / n0
    # B（交易日 16:00 后跑闸必须 gap=0；16:00 前允许落后 1 个交易日；判定与阈值原样保留）
    cal, cal_src = calendar_dates(con, dates[0])
    gap_days = len([d for d in cal if d > d1]) if cal else None
    now_cst = datetime.now(CST)
    today_cst = now_cst.date().isoformat()
    strict_gap = (now_cst.time() >= dtime(16, 0)) and (today_cst in cal)
    gap_limit = 0 if strict_gap else 1
    # C
    win = dates[-21:-1]
    med = medians(con, win + [d1])
    avg20 = sum(med[d] for d in win) / len(win)
    dev_amt = (med[d1] - avg20) / avg20 if avg20 else None
    alarms = []
    if abs(dev_cnt) > 0.05:
        alarms.append(f"A: {d1} symbol 数 {n1} vs 前一日 {n0}（{dev_cnt:+.1%} > 5%）")
    if gap_days is None:
        alarms.append(f"B: 交易日历不可得（本地库与腾讯兜底均失败；cal_src={cal_src}）")
    elif gap_days > gap_limit:
        alarms.append(f"B: max(trade_date)={d1} 落后交易日历最新 {cal[-1]} 共 {gap_days} 个交易日（>{gap_limit}；交易日16:00后要求 gap=0）")
    if dev_amt is None or abs(dev_amt) > 0.50:
        alarms.append(f"C: {d1} 成交额中位 {med[d1]/1e8:.2f}亿 vs 前20日均值 {avg20/1e8:.2f}亿（{dev_amt:+.1%} > 50%）")
    # D
    du = check_unit(con, d1)
    if du["mixed"]:
        alarms.append(f"D: volume 单位混用/异常（20 只抽样：{du['units']}；异常 {du.get('unknown')}）")
    # E
    bad = check_bad_rows(con)
    if bad["any"] > 0:
        alarms.append(f"E: kline 非正行 close/volume/amount<=0 共 {bad['any']} 行（close {bad['close_le0']} / volume {bad['volume_le0']} / amount {bad['amount_le0']}）")
    # F（只判有参考价的票；缺参考价跳过，不报警）
    fr = check_refprice(con, d1)
    if fr.get("bad"):
        alarms.append(f"F: amount/volume 与不复权参考价比值异常（判定 {fr['judged']} 只，异常 {fr['bad']}，允 0.5–2.0）")
    return {
        "pass": not alarms,
        "alarms": alarms,
        "asof": d1,
        "checks": {
            "A_symbols": {d0: n0, d1: n1, "dev": round(dev_cnt, 4), "limit": 0.05},
            "B_calendar": {"db_max": d1, "cal_last": cal[-1] if cal else None, "gap_trading_days": gap_days,
                           "limit": gap_limit, "strict_after_1600": strict_gap, "cal_src": cal_src},
            "C_amount_median": {d1: round(med[d1], 0), "avg20": round(avg20, 0), "dev": round(dev_amt, 4), "limit": 0.5},
            "D_volume_unit": {"samples": du["samples"], "units": du["units"], "mixed": du["mixed"], "detail": du["detail"]},
            "E_nonpos_rows": bad,
            "F_refprice": {"samples": fr["samples"], "judged": fr["judged"], "skipped": fr["skipped"],
                           "status": fr["status"], "bad": fr.get("bad", []), "detail": fr["detail"]},
            "window_start": dates[0],
        },
        "generated_at": datetime.now(CST).isoformat(timespec="seconds"),
    }


def notify(res, db):
    body = ["# 数据完整性闸 ALARM", f"生成时间: {res['generated_at']}", f"DB: {db}", ""]
    for a in res["alarms"]:
        body.append(f"- {a}")
    body += ["", "```json", json.dumps(res["checks"], ensure_ascii=False, indent=1), "```"]
    text = "\n".join(body)
    fn = f"/home/yu/.hermes/cache/scratch/gate_alarm_{res['asof'].replace('-', '')}.md"
    open(fn, "w").write(text)
    # 追加 paper_etf/daily.md + 落 sharebox 告警件（best-effort 到 NAS）
    remote = (
        "cd /vol2/YDL/.openclaw/workspace && "
        f"cp /tmp/gate_alarm.md sharebox/tianshi_数据完整性闸_ALARM_{res['asof'].replace('-', '')}.md && "
        "cat /tmp/gate_alarm.md >> a_stock_plan/live/paper_etf/daily.md && "
        "echo appended"
    )
    r = subprocess.run(["scp", "-o", "BatchMode=yes", "-o", "IdentityAgent=none", fn, "nas:/tmp/gate_alarm.md"],
                       capture_output=True, text=True)
    if r.returncode == 0:
        r2 = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "IdentityAgent=none", "nas", remote],
                            capture_output=True, text=True)
        print("notify_nas:", r2.returncode, r2.stdout.strip(), r2.stderr.strip()[:200], file=sys.stderr)
    else:
        print("notify_nas scp failed:", r.stderr[:200], file=sys.stderr)
    return fn


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DB)
    ap.add_argument("--json-out", default="/home/yu/.hermes/cache/scratch/data_integrity_gate_latest.json")
    ap.add_argument("--notify", action="store_true")
    a = ap.parse_args()
    res = check(a.db)
    open(a.json_out, "w").write(json.dumps(res, ensure_ascii=False, indent=1))
    print(json.dumps(res, ensure_ascii=False, indent=1))
    if not res["pass"] and a.notify:
        notify(res, a.db)
    sys.exit(0 if res["pass"] else 2)


if __name__ == "__main__":
    main()
