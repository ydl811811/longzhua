#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""军工五方向「到位就进」每日判定与触发记录（写死判据，不调参，不下单）

判据（董事长定，禁止修改）：
  ① 跌够：距当年（2026 为当年）年内最高价回撤 >=25%
  ② 转过来：收盘 >= MA20，且 MA20 的 5 日斜率 >0（MA20今/MA20五天前 - 1）
  ③ 有钱进：当日成交额 >= 前 20 日均成交额 ×1.3
三条同时成立 = 到位；次日开盘价 = 纸面买入价（只记录，不真下单）。

主序列：astock_10y.db / sector_kline（东财板块指数，BK 代码）。
主序列某方向缺当日数据时，当日标 UNVERIFIED（BK 缺 N 个方向），ready 结论写“不可用”；ETF 对照只并列展示、不顶替结论。

**铁律：数据缺日时判定结果不可信、须作废重跑**——主序列/ETF 任一方向当日数据不齐，当日结论不得视为有效；补数后必须重跑并留痕（`_rerun`），不得用缺数据结论发通知或入台账。
对照序列：五个 ETF（优先 `etf_10y.db` 当日行；库无当日行时兜底腾讯 qfq，且必须按 trade_date 精确匹配，不许取最后一条）。

输出铁律：判定件只新增不覆盖，文件名带日期+时分；重跑写新文件（可带 `_rerun`）。

用法：
  python3 mil_ready_track.py [--date YYYYMMDD] [--out DIR]
  python3 mil_ready_track.py [--date YYYYMMDD] --history [--out DIR]
只读 `sector_kline`（每日 16:45 判定前仅把当日 5 个 BK 快照 upsert 进 `sector_kline`，不写其他表）；不写两本台账、不碰 holdout、不下单。

数据源说明：首选东财 push2delay（备 push2），从 141 直连可能空响应；备源 hithink 只对两日 turnover 误差≤0.01% 配齐的 3 个方向（BK1230↔884183、BK1231↔884181、BK1229↔884182）按固定常数换回 BK 量纲，审计记常数与锚定日；BK1232/BK1233 无匹配，缺行即标 UNVERIFIED（不拿 ETF 顶替）。
"""
import argparse
import csv
import hashlib
import json
import os
import socket
import sqlite3
import statistics as st
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime

DB = "/home/yu/.hermes/stock-portfolio/backtest_data/astock_10y.db"
EDB = "/home/yu/.hermes/stock-portfolio/backtest_data/etf_10y.db"
# hithink 备源：仅 3 个方向经 12-22/12-23 两日 turnover 误差≤0.01% 配齐；
# 常数 = 2026-12-23 BK close / hithink close，用于把 hithink 点位换回 BK 量纲（口径不变）。
# BK1232/BK1233 在 hithink 目录无匹配（884180/881276 两日 turnover 均差>0.01%），配不齐 → 缺行标 UNVERIFIED。
HITHINK_FALLBACK = {
    "BK1230": ("884183.TI", 1.4911425),
    "BK1231": ("884181.TI", 2.0513579),
    "BK1229": ("884182.TI", 1.6835320),
}
HITHINK_CLI = "/home/yu/.local/bin/hithink-finance"
REFRESH_STATUS = {"push2delay": None, "hithink": False}
OUT_DEFAULT = "/home/yu/.hermes/stock-portfolio/military"
DRAWDOWN_MIN = -25.0
VOL_RATIO_MIN = 1.3
STOP_PCT = -8.0
FIRST_POSITION = 7500
ADD_POSITION = 7500
ADD_AFTER_DAYS = 10
FEISHU_CHAT_ID = "oc_ca1a8378751f1d71ba8e370d8808b699"
ENV_FILE = "/home/yu/.hermes/.env"
STATE_FILE = "/home/yu/.hermes/stock-portfolio/military/mil_ready_notify_state.json"
ORCA_CLI = "/home/yu/.orca/cli/bin/orca"
TIANSHI_ON_CLIENT = "8094f76d-6265-4e1a-8f6c-bdddc4b3a535"
TIANSHI_BOT = "bot:55c2f86e-c716-4118-968d-7a9bde92834a"

SECTORS = [
    {"dir": "航海装备", "bk": "BK1230", "etf": "560710", "tencent": "sh560710", "etf_name": "船舶ETF"},
    {"dir": "军工电子", "bk": "BK1233", "etf": "512710", "tencent": "sh512710", "etf_name": "军工龙头ETF"},
    {"dir": "航天装备", "bk": "BK1232", "etf": "159267", "tencent": "sz159267", "etf_name": "航天ETF"},
    {"dir": "航空装备", "bk": "BK1231", "etf": "159392", "tencent": "sz159392", "etf_name": "航空ETF"},
    {"dir": "地面兵装", "bk": "BK1229", "etf": "512670", "tencent": "sh512670", "etf_name": "国防ETF"},
]

LEDGER_HEADER = "触发日,方向,ETF,触发日收盘,纸面买入价(次日开盘),止损规则,20日后价格,20日后结果,60日后价格,60日后结果,状态,备注\n"


def _disable_ipv6():
    _orig = socket.getaddrinfo
    socket.getaddrinfo = lambda *a, **k: [x for x in _orig(*a, **k) if x[0] == socket.AF_INET]


def http_json(url, tries=3, timeout=15):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8", "ignore"))
        except Exception:
            if i == tries - 1:
                raise
            time.sleep(0.8 * (i + 1))


def fetch_etf(tencent_code):
    _disable_ipv6()
    url = ("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=%s,day,2024-01-01,%s,800,qfq"
           % (tencent_code, date.today().isoformat()))
    j = http_json(url)
    d = j["data"][tencent_code]
    k = d.get("qfqday") or d.get("day") or []
    out = []
    for x in k:
        # date, open, close, high, low, volume(手)
        d0, op, cl, hi, lo, vol = x[0], float(x[1]), float(x[2]), float(x[3]), float(x[4]), float(x[5])
        # 与任务书对照口径一致：成交额估算 = 量(手)*100*收盘价
        out.append((d0, op, cl, hi, lo, vol, vol * 100.0 * cl, None))
    return [r for r in out if r[0] <= date.today().isoformat()]



def load_etf_db(symbol, target):
    """读 etf_10y.db 的 ETF 日线（截断到 target）；返回 (rows, has_target)。"""
    try:
        c = sqlite3.connect("file:%s?mode=ro" % EDB, uri=True)
        rows = c.execute(
            "SELECT trade_date,open,close,high,low,volume,amount,pct_chg FROM etf_kline "
            "WHERE symbol=? AND trade_date<=? ORDER BY trade_date", (symbol, target)).fetchall()
        c.close()
    except Exception as e:
        print("[warn] 读 etf_10y.db 失败 %s: %r" % (symbol, e), flush=True)
        return [], False
    has = bool(rows) and rows[-1][0] == target
    return rows, has


def load_etf_series(symbol, tencent_code, target):
    """优先本地库当日行；库无当日行才兜底腾讯，且必须精确匹配 target。"""
    rows, has = load_etf_db(symbol, target)
    if has:
        return rows, "db"
    trows = fetch_etf(tencent_code)
    if trows and trows[-1][0] == target:
        return trows, "tencent"
    return (rows or trows), "missing"

def load_sector(conn, bk):
    return conn.execute(
        "SELECT trade_date,open,close,high,low,volume,amount,pct_chg FROM sector_kline "
        "WHERE sector=? ORDER BY trade_date", (bk,)).fetchall()


def compute(rows, year):
    """返回用于判定与排版的统计；rows: date,open,close,high,low,volume,amount,pct_chg"""
    if len(rows) < 25:
        return None
    closes = [r[2] for r in rows]
    highs = [r[3] for r in rows]
    amounts = [r[6] for r in rows]
    last = rows[-1]
    day = last[0]
    ytd = [(r[3], r[0]) for r in rows if r[0][:4] == str(year)]
    hi_val, hi_date = max(ytd) if ytd else (highs[-1], day)
    close = closes[-1]
    drawdown = (close / hi_val - 1) * 100.0
    ma20 = st.mean(closes[-20:])
    ma20_5 = st.mean(closes[-25:-5])
    slope = (ma20 / ma20_5 - 1) * 100.0
    vs_ma20 = (close / ma20 - 1) * 100.0
    amt_prev20 = st.mean(amounts[-21:-1])
    volratio = amounts[-1] / amt_prev20 if amt_prev20 else 0.0
    c1 = drawdown <= DRAWDOWN_MIN
    c2 = close >= ma20 and slope > 0
    c3 = volratio >= VOL_RATIO_MIN
    return {
        "day": day, "close": close, "hi": hi_val, "hi_date": hi_date, "drawdown": drawdown,
        "ma20": ma20, "ma20_5": ma20_5, "slope": slope, "vs_ma20": vs_ma20,
        "amount": amounts[-1], "amt_prev20": amt_prev20, "volratio": volratio,
        "pct_chg": (last[7] if len(last) > 7 and last[7] is not None else ((close / closes[-2] - 1) * 100.0 if len(closes) >= 2 else 0.0)),
        "c1": c1, "c2": c2, "c3": c3, "ready": c1 and c2 and c3,
    }


def tick(b):
    return "✓" if b else "✗"


def gap_sentence(s):
    # ① 回撤
    dd = s["drawdown"]
    if s["c1"]:
        g1 = "①过线 %.2fpp" % (abs(dd) - 25.0)
    else:
        g1 = "①距-25%%还差 %.2fpp（需再跌 %.2f%%）" % (
            25.0 - abs(dd), (s["hi"] * 0.75 / s["close"] - 1) * 100.0)
    # ② MA20
    g2 = "收在MA20%s%.2f%%（MA20 %.2f，斜率 %+.2f%%）" % (
        "上方+" if s["vs_ma20"] >= 0 else "下方", abs(s["vs_ma20"]), s["ma20"], s["slope"])
    # ③ 量能
    gap_ratio = max(0.0, VOL_RATIO_MIN - s["volratio"])
    need_pct = (VOL_RATIO_MIN / s["volratio"] - 1) * 100.0 if s["volratio"] else float("nan")
    g3 = "③量比 %.2fx（门槛 %.1fx，差 %.2fx；需较今日再放量 %.1f%%）" % (
        s["volratio"], VOL_RATIO_MIN, gap_ratio, need_pct)
    return "；".join([g1, g2, g3])




def _ms_cst(d):
    from datetime import datetime as _dt, timezone as _tz, timedelta as _td
    cst = _tz(_td(hours=8))
    return int(_dt.strptime(d, "%Y-%m-%d").replace(tzinfo=cst).timestamp() * 1000)


def hithink_index_rows(code, start_date, target):
    cmd = [HITHINK_CLI, "--source", "remote", "index", "history", "--thscode", code,
           "--start-ms", str(_ms_cst(start_date)), "--end-ms", str(_ms_cst(target) + 86400000 - 1)]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if r.returncode != 0 or not (r.stdout or "").strip():
        raise RuntimeError("hithink rc=%s stderr=%s" % (r.returncode, (r.stderr or "")[:200]))
    d = json.loads(r.stdout)
    if not d.get("ok"):
        raise RuntimeError("hithink ok=false: %s" % str(d)[:200])
    out = {}
    from datetime import datetime as _dt, timezone as _tz, timedelta as _td
    for it in d["data"]["item"]:
        dt = _dt.fromtimestamp(it["date_ms"] / 1000.0 + 8 * 3600, _tz.utc).strftime("%Y-%m-%d")
        out[dt] = (float(it["open_price"]), float(it["close_price"]), float(it["high_price"]),
                   float(it["low_price"]), float(it["volume"]), float(it["turnover"]))
    return out

def refresh_sector_snapshot(target):
    """15:35 判定前：用东财 push2 快照补当日 5 个 BK；仅当目标日=今天且工作日。
    快照值若与库内上一交易日完全相同，视为非交易日/未更新，跳过。"""
    if target != date.today().isoformat() or date.today().weekday() >= 5:
        return
    REFRESH_STATUS["push2delay"] = False
    REFRESH_STATUS["hithink"] = False
    _disable_ipv6()
    try:
        conn = sqlite3.connect(DB)
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("CREATE TABLE IF NOT EXISTS sector_kline_audit("
                     "trade_date TEXT, bk TEXT, old_close REAL, new_close REAL, source TEXT, ts TEXT)")
        conn.commit()
        for s in SECTORS:
            bk = s["bk"]
            try:
                src = "eastmoney_push2delay_snapshot"
                last_err = None
                for host in ("push2delay.eastmoney.com", "push2.eastmoney.com"):
                    try:
                        url = ("https://%s/api/qt/stock/get?secid=90.%s"
                               "&fields=f43,f44,f45,f46,f47,f48,f57,f58,f60,f170" % (host, bk))
                        j = http_json(url, tries=2, timeout=10)
                        d = j.get("data") or {}
                        if not d or str(d.get("f57")) != bk:
                            raise RuntimeError("无 data/f57 不匹配")
                        vals = (float(d["f46"]) / 100.0, float(d["f43"]) / 100.0, float(d["f44"]) / 100.0,
                                float(d["f45"]) / 100.0, float(d["f47"]), float(d["f48"]), float(d["f170"]) / 100.0)
                        src = "eastmoney_%s_snapshot" % host.split(".")[0]
                        REFRESH_STATUS["push2delay"] = True
                        break
                    except Exception as e:
                        last_err = e
                        continue
                else:
                    fb = HITHINK_FALLBACK.get(bk)
                    if not fb:
                        raise RuntimeError("push2delay/push2 均失败且无 hithink 备源: %r" % last_err)
                    code, const = fb
                    prev_row = conn.execute("SELECT trade_date,close FROM sector_kline WHERE sector=? AND trade_date<? "
                                            "ORDER BY trade_date DESC LIMIT 1", (bk, target)).fetchone()
                    if not prev_row:
                        raise RuntimeError("无上一交易日 BK 行，不能换算")
                    hr = hithink_index_rows(code, prev_row[0], target)
                    if target not in hr or prev_row[0] not in hr:
                        raise RuntimeError("hithink %s 缺 %s/%s" % (code, prev_row[0], target))
                    o, cl, h, l, v, a = hr[target]
                    pct = (cl / hr[prev_row[0]][1] - 1) * 100.0
                    vals = (o * const, cl * const, h * const, l * const, v, a, pct)
                    src = "hithink_%s_const=%.7f_anchor=%s" % (code, const, prev_row[0])
                    REFRESH_STATUS["hithink"] = True
                    print("[refresh] %s 东财失败(%r)，改用 %s 常数 %.7f 换算" % (bk, last_err, code, const), flush=True)
                prev = conn.execute("SELECT trade_date,open,close,high,low,volume,amount FROM sector_kline "
                                    "WHERE sector=? AND trade_date<? ORDER BY trade_date DESC LIMIT 1",
                                    (bk, target)).fetchone()
                if prev and tuple(prev[1:]) == vals[:6]:
                    print("[refresh] %s 快照与上一交易日相同，视为未更新，跳过" % bk, flush=True)
                    continue
                cur = conn.execute("SELECT open,close,high,low,volume,amount FROM sector_kline "
                                   "WHERE sector=? AND trade_date=?", (bk, target)).fetchone()
                if cur and tuple(cur) == vals[:6]:
                    print("[refresh] %s %s 库内已是同一快照，跳过" % (bk, target), flush=True)
                    continue
                old_close = cur[1] if cur else None
                conn.execute("INSERT OR REPLACE INTO sector_kline VALUES (?,?,?,?,?,?,?,?,?)",
                             (bk, target) + vals)
                conn.execute("INSERT INTO sector_kline_audit(trade_date,bk,old_close,new_close,source,ts) "
                             "VALUES (?,?,?,?,?,?)",
                             (target, bk, old_close, vals[1], src,
                              datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
                conn.commit()
                print("[refresh] %s %s 已补快照 close=%.2f old_close=%s" % (bk, target, vals[1], old_close), flush=True)
            except Exception as e:
                print("[warn] 东财板块快照不可达（push2delay/push2 均失败）；%s 未补，当日将标 UNVERIFIED（%r）" % (bk, e), flush=True)
        conn.close()
    except Exception as e:
        print("[warn] 快照刷新连接失败：%r" % e, flush=True)


def build_daily(conn, target, outdir):
    # 先读板块主序列
    sector_series = {s["bk"]: load_sector(conn, s["bk"]) for s in SECTORS}
    etf_series = {}
    etf_source = {}
    for s in SECTORS:
        rows, src = load_etf_series(s["etf"], s["tencent"], target)
        etf_series[s["etf"]] = rows
        etf_source[s["etf"]] = src
    # 每个方向定位目标日；BK 不足 5/5 时只标 UNVERIFIED，不用 ETF 顶替结论
    sector_ok = {s["bk"]: bool(sector_series[s["bk"]]) and sector_series[s["bk"]][-1][0] == target
                 for s in SECTORS}
    sector_missing = [s["dir"] for s in SECTORS if not sector_ok[s["bk"]]]
    unverified = len(sector_missing) > 0
    notices = []
    if unverified:
        notices.append("UNVERIFIED（BK 缺 %d 个方向：%s）：当日主序列数据不齐，ready 结论不可用；ETF 对照仅并列展示，不顶替主序列。" % (
            len(sector_missing), "、".join(sector_missing)))
    # 截断到 target
    sector_cut = {k: [r for r in v if r[0] <= target] for k, v in sector_series.items()}
    etf_cut = {k: [r for r in v if r[0] <= target] for k, v in etf_series.items()}
    # 如果 ETF 也没有 target（非交易日/未出数），记录提示
    etf_missing = [s["dir"] for s in SECTORS
                   if not etf_cut[s["etf"]] or etf_cut[s["etf"]][-1][0] != target]
    if etf_missing:
        notices.append("ETF 序列以下方向最新日期 < %s：%s。" % (target, "、".join(etf_missing)))

    year = int(target[:4])
    main_stats = {}
    for s in SECTORS:
        rows = sector_cut[s["bk"]]
        main_stats[s["dir"]] = compute(rows, year) if sector_ok[s["bk"]] and rows else None
    etf_stats = {s["dir"]: (compute(etf_cut[s["etf"]], year)
                            if s["dir"] not in etf_missing and etf_cut[s["etf"]] else None)
                 for s in SECTORS}

    lines = []
    lines.append("# 军工五方向「到位就进」每日判定 %s" % target)
    lines.append("")
    lines.append("生成时间：{} CST｜判据：年内最高回撤≥25% + 收盘≥MA20 且 MA20 5日斜率>0 + 当日成交额≥前20日均额×1.3".format(datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
    lines.append("")
    if unverified:
        lines.append("> **UNVERIFIED（BK 缺 %d 个方向）**：当日 ready 结论不可用。" % len(sector_missing))
        lines.append("")
    lines.append("主序列：`sector_kline 板块指数（BK 代码）`")
    lines.append("")
    for n in notices:
        lines.append("> %s" % n)
        lines.append("")
    main_col = "BK"
    main_key = "bk"
    lines.append("## 一、五方向判定（主序列 sector_kline）")
    lines.append("")
    lines.append("| 方向 | %s | 收盘 | 年内最高(日期) | 回撤 | ① | MA20 | 距MA20 | MA20斜率5d | ② | 当日成交额(亿) | 前20日均额(亿) | 量比 | ③ | 结论 |" % main_col)
    lines.append("|---|---|---:|---:|---:|:---:|---:|---:|---:|:---:|---:|---:|---:|:---:|---|")
    for s in SECTORS:
        z = main_stats.get(s["dir"])
        if not z:
            lines.append("| %s | %s | 无数据 | | | | | | | | | | | | 无数据 |" % (s["dir"], s[main_key]))
            continue
        lines.append("| %s | %s | %.2f | %.2f (%s) | %.2f%% | %s | %.2f | %+.2f%% | %+.2f%% | %s | %.2f | %.2f | %.2fx | %s | **%s** |" % (
            s["dir"], s[main_key], z["close"], z["hi"], z["hi_date"], z["drawdown"], tick(z["c1"]),
            z["ma20"], z["vs_ma20"], z["slope"], tick(z["c2"]), z["amount"] / 1e8,
            z["amt_prev20"] / 1e8, z["volratio"], tick(z["c3"]), "到位" if z["ready"] else "未到位"))
    lines.append("")
    lines.append("### 差多少（主序列）")
    lines.append("")
    for s in SECTORS:
        z = main_stats.get(s["dir"])
        if z:
            lines.append("- **%s**：%s。" % (s["dir"], gap_sentence(z)))
    lines.append("")
    lines.append("## 二、五方向判定（ETF 对照序列）")
    lines.append("")
    lines.append("| 方向 | ETF | 名称 | 上市日/样本 | 收盘 | 年内最高 | 回撤 | ① | 距MA20 | 斜率5d | ② | 量比 | ③ | 结论 |")
    lines.append("|---|---|---|---|---:|---:|---:|:---:|---:|---:|:---:|---:|:---:|---|")
    for s in SECTORS:
        rows = etf_series[s["etf"]]
        z = etf_stats.get(s["dir"])
        if not z:
            lines.append("| %s | %s | %s | 无数据 | | | | | | | | | | 无数据 |" % (
                s["dir"], s["etf"], s["etf_name"]))
            continue
        lines.append("| %s | %s | %s | %s / %d根 | %.3f | %.3f | %.2f%% | %s | %+.2f%% | %+.2f%% | %s | %.2fx | %s | **%s** |" % (
            s["dir"], s["etf"], s["etf_name"], rows[0][0], len(rows), z["close"], z["hi"],
            z["drawdown"], tick(z["c1"]), z["vs_ma20"], z["slope"], tick(z["c2"]),
            z["volratio"], tick(z["c3"]), "到位" if z["ready"] else "未到位"))
    lines.append("")
    ready_main = [s for s in SECTORS if (not unverified) and main_stats.get(s["dir"]) and main_stats[s["dir"]]["ready"]]
    ready_etf = [s for s in SECTORS if etf_stats.get(s["dir"]) and etf_stats[s["dir"]]["ready"]]
    lines.append("## 三、今日结论")
    lines.append("")
    if unverified:
        lines.append("- **UNVERIFIED（BK 缺 %d 个方向）：当日 ready 结论不可用**；ETF 对照仅并列展示，不顶替主序列。" % len(sector_missing))
    elif ready_main:
        lines.append("- 到位方向：" + "、".join("%s（%s）" % (s["dir"], s["bk"]) for s in ready_main))
    else:
        lines.append("- 按主序列 sector_kline，五个方向均未同时满足①②③，今日无到位、无触发。")
    if (not unverified) and ready_etf and not ready_main:
        lines.append("- ETF 对照序列有到位：%s（仅对照，不改变主序列判定）。" % "、".join(
            "%s（%s）" % (s["dir"], s["etf"]) for s in ready_etf))
    # 判定差异
    diffs = []
    for s in SECTORS:
        z1, z2 = main_stats.get(s["dir"]), etf_stats.get(s["dir"])
        if z1 and z2 and (z1["c1"], z1["c2"], z1["c3"]) != (z2["c1"], z2["c2"], z2["c3"]):
            diffs.append("%s：主序列 %s%s%s vs ETF %s%s%s" % (
                s["dir"], tick(z1["c1"]), tick(z1["c2"]), tick(z1["c3"]),
                tick(z2["c1"]), tick(z2["c2"]), tick(z2["c3"])))
    if diffs:
        lines.append("- 判定差异（主序列 vs ETF 对照）：" + "；".join(diffs) + "。")
    lines.append("")
    # 主序列数据状态
    lines.append("## 四、数据状态")
    lines.append("")
    for s in SECTORS:
        rows = sector_series[s["bk"]]
        if rows:
            lines.append("- %s `%s`：%d 行，%s..%s。" % (
                s["dir"], s["bk"], len(rows), rows[0][0], rows[-1][0]))
    lines.append("")
    lines.append("口径：①回撤=收盘/年内最高价(high)-1；②MA20=近20日均值，MA20五天前=20日均值窗口整体前移5个交易日，斜率为二者之比-1；③量比=当日成交额/前20日平均成交额。ETF 成交额为 量(手)×100×收盘价 的估算，仅作对照；ETF 对照映射按任务书列举顺序（船舶→航海装备，军工龙头→军工电子，航天→航天装备，航空→航空装备，国防→地面兵装）。")
    lines.append("")
    stamp = datetime.now().strftime("%H%M")
    fn = os.path.join(outdir, "longzhua_军工五方向到位_%s_%s.md" % (target.replace("-", ""), stamp))
    k = 2
    while os.path.exists(fn):
        fn = os.path.join(outdir, "longzhua_军工五方向到位_%s_%s_r%d.md" % (target.replace("-", ""), stamp, k))
        k += 1
    with open(fn, "x", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

    return fn, None, unverified, notices, main_stats, etf_stats


def append_ledger(path, target, ready_rows):
    if not os.path.exists(path):
        with open(path, "w", encoding="utf-8") as f:
            f.write(LEDGER_HEADER)
    if not ready_rows:
        return
    existing = set()
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            for row in csv.reader(f):
                if len(row) >= 3:
                    existing.add((row[0], row[1], row[2]))
    with open(path, "a", encoding="utf-8") as f:
        for s, z in ready_rows:
            key = (target, s["dir"], s["etf"])
            if key in existing:
                continue
            f.write("%s,%s,%s,%.3f,,收盘跌破MA20次日开盘出/或-8%%先到先出,,,,,待回填,首笔7500元;站稳10个交易日加7500元\n" % (
                target, s["dir"], s["etf"], z["close"]))
            existing.add(key)


def _read_env(path=ENV_FILE):
    env = {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip("\"'")
    except OSError as e:
        raise RuntimeError("无法读取 env: %s" % e)
    return env


def _feishu_api(method, url, payload=None, token=None, timeout=25):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "ignore")
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "ignore")
        raise RuntimeError("飞书 HTTP %s: %s" % (e.code, raw[:500]))
    j = json.loads(raw)
    if j.get("code") not in (None, 0):
        raise RuntimeError("飞书 API code=%s msg=%s" % (j.get("code"), j.get("msg")))
    return j


def feishu_token():
    env = _read_env()
    j = _feishu_api("POST", "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
                    {"app_id": env["FEISHU_APP_ID"], "app_secret": env["FEISHU_APP_SECRET"]})
    return j["tenant_access_token"]


def feishu_send_text(text):
    token = feishu_token()
    body = {"receive_id": FEISHU_CHAT_ID, "msg_type": "text",
            "content": json.dumps({"text": text}, ensure_ascii=False)}
    j = _feishu_api("POST", "https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=chat_id",
                    body, token)
    return j["data"]["message_id"]


def feishu_edit_text(message_id, text):
    token = feishu_token()
    body = {"content": json.dumps({"text": text}, ensure_ascii=False)}
    _feishu_api("PATCH", "https://open.feishu.cn/open-apis/im/v1/messages/%s" % message_id,
                body, token)
    return message_id


def _load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"days": {}}


def _save_state(state):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2, sort_keys=True)
    os.replace(tmp, STATE_FILE)


def format_trigger_message(target, pick, others):
    s = pick["sector"]
    z = pick["stats"]
    lines = [
        "【军工到位·可进场观察】%s" % target,
        "方向：%s" % s["dir"],
        "标的：%s %s  收盘 %.3f（当日 %+.2f%%）" % (s["etf"], s["etf_name"], z["close"], z.get("pct_chg", 0.0)),
        "数据时点：%s 收盘（sector_kline，16:45 刷写）" % target,
        "三条判据：回撤 −%.2f%% ✓｜站上MA20 %+.2f%%，斜率 %+.2f%% ✓｜量比 %.2f倍 ✓" % (
            abs(z["drawdown"]), z["vs_ma20"], z["slope"], z["volratio"]),
        "建议动作：次日开盘纸面买入 7,500 元（半仓），站稳10个交易日再加 7,500 元",
        "止损：收盘跌破MA20 次日开盘出；或 −8% 先到先出",
        "（只记录不真下单；判据写死，未调参）",
    ]
    if others:
        lines.append("另有 %d 个方向同日满足，未报" % others)
    return "\n".join(lines)


def write_trigger_file(path, target, pick, ready, others, message_id, action, actual_text, orig_message_id=None):
    s = pick["sector"]
    z = pick["stats"]
    t = []
    t.append("# 军工五方向到位触发 %s" % target)
    t.append("")
    t.append("- 触发日：%s；数据时点：%s 收盘（`sector_kline`，16:45 刷写）" % (target, target))
    t.append("- 生成时间：%s CST" % datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    t.append("- 通知：飞书群「闲聊免费」`%s`；message_id `%s`；动作：%s%s" % (
        FEISHU_CHAT_ID, message_id, action,
        "（原消息 `%s`，同一条上更正）" % orig_message_id if orig_message_id else ""))
    t.append("- **历史统计为负期望（日级 20 日 −3.47%、连段 −2.93%；2016–2026 样本，仅描述）；首笔仅 7,500 元半仓是刻意压低的，不代表强信号。**")
    t.append("")
    t.append("## 报告方向（量比最大）")
    t.append("")
    t.append("| 方向 | BK | ETF | 触发日收盘 | 次日开盘纸面买入价 | 首笔仓位 | 站稳10个交易日后 | 止损规则 |")
    t.append("|---|---|---|---:|---|---:|---:|---|")
    t.append("| %s | %s | %s | %.2f | 待下一交易日开盘回填 | %d 元 | +%d 元 | 收盘跌破MA20次日开盘出；或 -%.0f%% 先到先出 |" % (
        s["dir"], s["bk"], s["etf"], z["close"], FIRST_POSITION, ADD_POSITION, abs(STOP_PCT)))
    t.append("")
    if others:
        skipped = [x["sector"]["dir"] for x in ready if x["sector"]["dir"] != s["dir"]]
        t.append("另有 %d 个方向同日满足，未报：%s。" % (others, "、".join(skipped)))
        t.append("")
    t.append("## 飞书消息原文")
    t.append("")
    t.append("```text")
    t.append(actual_text)
    t.append("```")
    t.append("")
    t.append("触发台账见 `longzhua_军工到位台账.csv`；次日开盘后回填买入价与止损位。")
    t.append("")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(t) + "\n")


def copy_to_tianshi(target, message_id, actual_text, action):
    body = ("军工到位触发 %s｜飞书群「闲聊免费」message_id `%s`（%s）\n\n%s\n" %
            (target, message_id, action, actual_text))
    tmp = "/home/yu/.hermes/cache/scratch/mil_ready_copy_%s.txt" % target.replace("-", "")
    os.makedirs(os.path.dirname(tmp), exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(body)
    cmd = [ORCA_CLI, "orchestration", "send", "--on-client", TIANSHI_ON_CLIENT,
           "--to", TIANSHI_BOT, "--from", "bot:龙爪", "--type", "status",
           "--subject", "军工到位触发抄送 %s" % target, "--body-file", tmp]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        ok = (r.returncode == 0)
        detail = ((r.stdout or "") + (r.stderr or "")).strip()[:300]
    except Exception as e:
        ok = False
        detail = repr(e)
    print("[copy] %s %s" % ("ok" if ok else "FAILED", detail), flush=True)
    return ok


def history_report(conn, target, outdir):
    year_end = target
    lines = ["# 军工五方向「到位就进」历史触发统计（2016–2026）", "",
             "生成时间：%s CST｜数据：`astock_10y.db / sector_kline`（区间 %s..%s）｜仅描述，不调参、不下判词。" % (
                 datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "2016-11-21", year_end), "",
             "历史口径：判据与任务书一致；①的回撤基准为**各自然年 1/1 至该日的年内最高价**（2026 即 2026 年内高点），不使用未来数据。②MA20 5日斜率>0；③当日成交额≥前20日均额×1.3。",
             "“命中日数”= 三条同时成立的交易日数；“连续段”= 相邻命中日合并为一段的首次日数。",
             "“20/60日结果”= 触发次日开盘买入，触发后第20/60个交易日收盘/买入价-1；中位数为该组里有足够后续交易日样本的中位数（不含止损）。", "",
             "| 方向 | BK | 命中日数 | 连续段数 | 20日中位(日级/段首) | 60日中位(日级/段首) | 段首日期 |",
             "|---|---|---:|---:|---:|---:|---|"]
    all_days = []
    all_eps = []
    for s in SECTORS:
        rows = [r for r in load_sector(conn, s["bk"]) if r[0] <= target]
        n = len(rows)
        trig = []
        for i in range(25, n):
            ytd_hi = max(r[3] for r in rows[i - 260 if i >= 260 else 0:i + 1] if r[0][:4] == rows[i][0][:4])
            closes = [r[2] for r in rows]
            amounts = [r[6] for r in rows]
            ma20 = st.mean(closes[i - 19:i + 1])
            ma20_5 = st.mean(closes[i - 24:i - 4])
            slope = (ma20 / ma20_5 - 1) * 100.0
            volratio = amounts[i] / st.mean(amounts[i - 20:i])
            if (rows[i][2] / ytd_hi - 1) * 100.0 <= DRAWDOWN_MIN and rows[i][2] >= ma20 and slope > 0 and volratio >= VOL_RATIO_MIN:
                trig.append(i)
        eps = []
        last = -2
        for i in trig:
            if i > last + 1:
                eps.append(i)
            last = i

        def rets(idx):
            out = []
            for i in idx:
                if i + 1 < n:
                    bp = rows[i + 1][1]
                    r20 = (rows[i + 20][2] / bp - 1) * 100.0 if i + 20 < n else None
                    r60 = (rows[i + 60][2] / bp - 1) * 100.0 if i + 60 < n else None
                    out.append((rows[i][0], r20, r60))
            return out

        tr = rets(trig)
        er = rets(eps)
        all_days.extend([(s["dir"],) + x for x in tr])
        all_eps.extend([(s["dir"],) + x for x in er])

        def med(pairs, k):
            v = [p[k] for p in pairs if p[k] is not None]
            return "%.2f%% (n=%d)" % (st.median(v), len(v)) if v else "无足够样本"

        ep_dates = "、".join(r[0] for r in er) if er else "无"
        lines.append("| %s | %s | %d | %d | %s / %s | %s / %s | %s |" % (
            s["dir"], s["bk"], len(tr), len(er), med(tr, 1), med(er, 1), med(tr, 2), med(er, 2), ep_dates))

    def med_all(rows, k):
        v = [r[k] for r in rows if r[k] is not None]
        return "%.2f%% (n=%d)" % (st.median(v), len(v)) if v else "无足够样本"

    lines += ["", "## 汇总", "",
              "- 日级命中合计：%d 日；有20/60日后续样本的：%s / %s。" % (
                  len(all_days), med_all(all_days, 2), med_all(all_days, 3)),
              "- 连续段首合计：%d 段；有20/60日后续样本的：%s / %s。" % (
                  len(all_eps), med_all(all_eps, 2), med_all(all_eps, 3)),
              "", "> 只描述历史统计，不构成参数调整或买卖建议。样本内连段内命中日高度重叠，日级与段首口径并列供看。", ""]
    fn = os.path.join(outdir, "longzhua_军工五方向历史触发_%s.md" % target.replace("-", ""))
    with open(fn, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return fn


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=date.today().strftime("%Y%m%d"))
    ap.add_argument("--out", default=OUT_DEFAULT)
    ap.add_argument("--history", action="store_true")
    ap.add_argument("--no-refresh", action="store_true")
    args = ap.parse_args()
    target = args.date
    if len(target) == 8:
        target_dash = "%s-%s-%s" % (target[:4], target[4:6], target[6:])
    else:
        target_dash = target
    os.makedirs(args.out, exist_ok=True)
    if not args.history and not args.no_refresh:
        refresh_sector_snapshot(target_dash)
    conn = sqlite3.connect("file:%s?mode=ro" % DB, uri=True)
    if args.history:
        fn = history_report(conn, target_dash, args.out)
        print("[history] " + fn)
    else:
        fn, tfn, use_etf, notices, main_stats, etf_stats = build_daily(conn, target_dash, args.out)
        ledger = os.path.join(args.out, "longzhua_军工到位台账.csv")
        ready = [(s, main_stats[s["dir"]]) for s in SECTORS if main_stats.get(s["dir"]) and main_stats[s["dir"]]["ready"]]
        ready_sorted = sorted(ready, key=lambda x: x[1]["volratio"], reverse=True)
        tfn = None
        if use_etf:
            for n in notices:
                print("[warn] " + n)
            print("[warn] 主序列 BK 缺当日数据，判定 UNVERIFIED，当日结论不可用；ETF 对照仅并列展示；不发送飞书、不落触发件、不写台账。", flush=True)
            append_ledger(ledger, target, [])
        elif ready_sorted:
            pick = {"sector": ready_sorted[0][0], "stats": ready_sorted[0][1]}
            others = len(ready_sorted) - 1
            msg = format_trigger_message(target_dash, pick, others)
            msg_sha = hashlib.sha256(msg.encode("utf-8")).hexdigest()
            state = _load_state()
            day = state["days"].get(target_dash)
            mid = None
            action = None
            actual_text = msg
            orig_mid = None
            try:
                if day and day.get("message_id"):
                    mid = day["message_id"]
                    if day.get("base_sha256") == msg_sha:
                        action = "unchanged"
                        actual_text = day.get("actual_text") or msg
                    else:
                        orig_mid = mid
                        actual_text = "更正（原消息 %s）：\n%s" % (orig_mid, msg)
                        mid = feishu_edit_text(orig_mid, actual_text)
                        action = "corrected"
                        day.update({"base_sha256": msg_sha, "actual_text": actual_text,
                                    "corrected_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                    "copy_ok": False})
                        _save_state(state)
                else:
                    mid = feishu_send_text(msg)
                    action = "sent"
                    state["days"][target_dash] = {
                        "message_id": mid, "base_sha256": msg_sha, "actual_text": actual_text,
                        "sent_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        "copy_ok": False, "direction": pick["sector"]["dir"],
                    }
                    _save_state(state)
            except Exception as e:
                print("[ERROR] 飞书发送/更正失败：%r" % e, flush=True)
                sys.exit(1)
            tfn = os.path.join(args.out, "longzhua_到位触发_%s.md" % target)
            write_trigger_file(tfn, target_dash, pick, ready_sorted, others, mid, action, actual_text, orig_mid)
            append_ledger(ledger, target, ready_sorted)
            day = state["days"][target_dash]
            if action == "unchanged" and day.get("copy_ok"):
                print("[copy] 已抄送过天时，跳过", flush=True)
            else:
                ok = copy_to_tianshi(target_dash, mid, actual_text, action)
                day["copy_ok"] = ok
                day["copied_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S") if ok else day.get("copied_at")
                _save_state(state)
            print("[notify] message_id=%s action=%s" % (mid, action), flush=True)
        else:
            for n in notices:
                print("[warn] " + n)
            append_ledger(ledger, target, [])
        for n in notices:
            if not (use_etf or not ready_sorted):
                print("[warn] " + n)
        print("[daily] %s%s%s" % (fn, " | " + tfn if tfn else "", " | UNVERIFIED" if use_etf else " | ready=%d" % len(ready_sorted)))
        if use_etf:
            import re as _re
            _m = _re.search(r"BK 缺 (\d+) 个方向", notices[0] if notices else "")
            print("军工判定：UNVERIFIED（BK 缺%s）" % (_m.group(1) if _m else "?"), flush=True)
        else:
            print("军工判定：ready=%d" % len(ready_sorted), flush=True)
        _pd = REFRESH_STATUS.get("push2delay")
        _pdtxt = "未探测（--no-refresh）" if _pd is None else ("可达" if _pd else "不可达")
        print("BK 补数：push2delay %s / hithink 备源 %s" % (_pdtxt, "已启用" if REFRESH_STATUS.get("hithink") else "未启用"), flush=True)
    conn.close()


if __name__ == "__main__":
    main()
