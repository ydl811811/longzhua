#!/usr/bin/env python3
"""周度板块→个股筛选 L2（龙爪 / 2026-11）

流程：
  1. 板块层：90 个行业(881xxx) + 390 个概念(885xxx) → 5 日/20 日涨幅、MA250 位置、量能比
  2. 选板块（实际阈值，2026-11-27 对齐）：
       - 行业全量；概念先按当日涨幅取前 80 个再算
       - 硬过滤：距年线 ≥ -20%（深跌不碰）、量能比 ≥ 1.0（无增量资金不碰）、
                 20日涨幅/5日涨幅 < 2.5（已延续的不算刚转强）
       - 排序：0.7×5日涨幅 + 0.3×加速度；行业取前 5、概念取前 3
  3. 个股层：成分股 → 排除 688/689 科创、8xx/4xx/920 北证、ST、成交额<2亿、总市值<50亿
  4. 打分：结构25 + 趋势20 + 量能15 + 板块地位20 + 风险位置20
  5. 输出 markdown 表 + JSON，落到 ~/.hermes/output/weekly_screen/

用法：
  python3 sector_weekly_screen.py                # 跑本周
  python3 sector_weekly_screen.py --top 12       # 只留 12 只
"""
import argparse
import datetime
import glob
import json
import hashlib
import os
import re
import subprocess
import sys
import time

CACHE = os.path.expanduser("~/.hermes/cache/scratch/wscreen")
OUT = os.path.expanduser("~/.hermes/output/weekly_screen")
L3_DIR = os.path.expanduser("~/.hermes/reports")
os.makedirs(CACHE, exist_ok=True)
os.makedirs(OUT, exist_ok=True)

NOW = int(time.time() * 1000)
START_SECTOR = NOW - 460 * 86400000     # 板块：约 320 根日线
START_STOCK = NOW - 400 * 86400000

EXCLUDE_PREFIX = ("688", "689", "8", "4", "920")


def sh(cmd, retries=2):
    for i in range(retries + 1):
        p = subprocess.run(cmd, shell=True, capture_output=True, text=True)
        if p.returncode == 0 and p.stdout.strip():
            try:
                return json.loads(p.stdout)
            except json.JSONDecodeError:
                pass
        time.sleep(1.5)
    raise RuntimeError(f"命令失败: {cmd[:160]}\n{p.stderr[:300]}")


def catalog(tag):
    f = os.path.join(CACHE, f"catalog_{tag}.json")
    if os.path.exists(f) and time.time() - os.path.getmtime(f) < 7 * 86400:
        return json.load(open(f))["data"]["item"]
    d = sh(f"hithink-finance index catalog --tag {tag} --format json")
    json.dump(d, open(f, "w"))
    return d["data"]["item"]


def idx_hist(codes, tag):
    """批量板块日线，返回 {code: closes}

    ⚠ 缓存键必须含「取哪些板块」，不能只用 tag+日期（2026-12-15 实测踩坑）：
    同一 tag（con_l3）下先跑 --sectors "机器人概念,人形机器人,..." 写了 7 个板块的缓存，
    再跑 --from-l3（11 个板块、含机器人行业/半导体行业/电池/电机行业）时缓存文件已存在
    → 整体返回旧缓存 → 新板块无日线 → metrics() 返回 None → 这些板块在 pick() 里被
    continue 掉 → 「L3 主线过滤命中 8 个但成分股合计 0」。

    修法：缓存文件名带上板块集合的指纹（排序后取 md5 前 8 位）。板块集合变了就自动
    换缓存键，不会读到旧数据，也不用手动删缓存。
    """
    key = hashlib.md5(",".join(sorted(codes)).encode()).hexdigest()[:8]
    f = os.path.join(CACHE, f"hist_{tag}_{key}_{datetime.date.today()}.json")
    if os.path.exists(f):
        return json.load(open(f))
    out = {}
    for i in range(0, len(codes), 10):
        batch = codes[i:i + 10]
        d = sh("hithink-finance index history-batch --thscodes {} --start-ms {} --end-ms {} --format json"
               .format(",".join(batch), START_SECTOR, NOW))
        for it in (d.get("data") or {}).get("item") or []:
            rows = it.get("item") or []
            out[it["thscode"]] = [[r["close_price"], r.get("volume") or 0] for r in rows if r.get("close_price")]
        print(f"  板块日线 {i + len(batch)}/{len(codes)}", file=sys.stderr)
    json.dump(out, open(f, "w"))
    return out


def metrics(rows):
    if len(rows) < 70:
        return None
    cl = [r[0] for r in rows]
    vol = [r[1] or 0 for r in rows]
    ret5 = cl[-1] / cl[-6] - 1
    ret20 = cl[-1] / cl[-21] - 1
    ma250 = sum(cl[-250:]) / 250 if len(cl) >= 250 else None
    vr = (sum(vol[-5:]) / 5) / (sum(vol[-20:]) / 20) if sum(vol[-20:]) else None
    return {"ret5": ret5, "ret20": ret20, "accel": ret5 - ret20,
            "dist250": (cl[-1] / ma250 - 1) if ma250 else None,
            "vr": vr, "close": cl[-1]}


def limit_up_tickers():
    """今日涨停池代码集合（深跌反转豁免用）。"""
    try:
        d = sh("hithink-finance special limit-up-pool --format json")
        return {x["ticker"] for x in d["data"]["item"]}
    except Exception:
        return set()


def deep_reversal_ok(code, chg, lu_set):
    """深跌板块豁免：当日涨幅 ≥3% 且板块内涨停 ≥3 只，说明是资金新进的反转，不是阴跌。"""
    if chg < 3.0 or not lu_set:
        return False
    try:
        d = sh(f"hithink-finance index constituents --thscode {code} --format json")
        mem = {x["ticker"] for x in d["data"]["item"]}
        return len(mem & lu_set) >= 3
    except Exception:
        return False


def _tx(code):
    """600519.SH -> sh600519 ；000001.SZ -> sz000001"""
    t, mk = code.split(".")
    return ("sh" if mk == "SH" else "sz") + t


def tencent_quotes(codes):
    """腾讯批量行情：现价/涨跌幅/成交额(万)/换手/流通市值/总市值/量比"""
    out = {}
    back = {c.split(".")[0]: c for c in codes}
    for i in range(0, len(codes), 50):
        batch = [_tx(c) for c in codes[i:i + 50]]
        q = ",".join(batch)
        p = subprocess.run(f'curl -s -m 25 "https://qt.gtimg.cn/q={q}" | iconv -f gbk -t utf-8',
                           shell=True, capture_output=True, text=True)
        for line in p.stdout.split(";"):
            if "~" not in line:
                continue
            f = line.split('"')[1].split("~") if '"' in line else []
            if len(f) < 50:
                continue
            code = back.get(f[2], f[2])
            try:
                out[code] = {"name": f[1], "price": float(f[3]), "pct": float(f[32]),
                             "amount_wan": float(f[37]), "turnover": float(f[38]),
                             "float_cap": float(f[43]), "total_cap": float(f[44]),
                             "vr": float(f[48]) if f[48] else 0}
            except (ValueError, IndexError):
                continue
    return out


def stock_hist(codes):
    f = os.path.join(CACHE, f"stk_{datetime.date.today()}.json")
    cache = json.load(open(f)) if os.path.exists(f) else {}
    todo = [c for c in codes if c not in cache]
    for i in range(0, len(todo), 10):
        batch = todo[i:i + 10]
        d = sh("hithink-finance market history-batch --thscodes {} --start-ms {} --end-ms {} --adjust forward --source remote --format json"
               .format(",".join(batch), START_STOCK, NOW))
        for it in d["data"]["item"]:
            rows = it.get("item") or []
            cache[it["thscode"]] = [[r["close_price"], r["high_price"], r["low_price"], r["volume"]]
                                    for r in rows if r.get("close_price")]
        print(f"  个股日线 {i + len(batch)}/{len(todo)}", file=sys.stderr)
    json.dump(cache, open(f, "w"))
    return cache


def ema(a, n):
    k = 2 / (n + 1)
    e = a[0]
    out = [e]
    for x in a[1:]:
        e = x * k + e * (1 - k)
        out.append(e)
    return out


def structure(cl, dif, L=60):
    """返回 (状态, 距今根数)；状态 ∈ 底部结构/底部钝化中/无"""
    n = len(cl) - 1
    for i in range(max(L, n - 30), n):
        if cl[i] <= min(cl[i - L:i]):
            j = min(range(i - L, i), key=lambda x: cl[x])
            if dif[i] > dif[j]:
                k = i + 1
                while k <= n and dif[k] <= dif[k - 1]:
                    k += 1
                if k <= n:
                    return "底部结构", n - k
                if n - i < 15:
                    return "底部钝化中", n - i
    return "无", 99


def atr(rows, n=14):
    tr = []
    for i in range(1, len(rows)):
        h, l, pc = rows[i][1], rows[i][2], rows[i - 1][0]
        tr.append(max(h - l, abs(h - pc), abs(l - pc)))
    return sum(tr[-n:]) / n if len(tr) >= n else 0


def sectors_from_l3():
    """从最新 L3 报告里读机器可读的主线板块清单。

    L3 报告需在末尾输出一行：<!-- L2_SECTORS: 华为昇腾,算力租赁,东数西算 -->
    没有这行就返回空（调用方退回全市场）。
    """
    files = sorted(glob.glob(os.path.join(L3_DIR, "mainline_L3*.md")),
                   key=os.path.getmtime)   # 按修改时间：周日的 L3b 复检优先于周五的 L3
    if not files:
        return [], None
    latest = files[-1]
    try:
        txt = open(latest, encoding="utf-8").read()
    except Exception:
        return [], latest
    m = re.search(r"<!--\s*L2_SECTORS:\s*([^>]*?)\s*-->", txt)
    if not m:
        return [], latest
    raw = m.group(1).strip()
    if not raw or raw.upper() == "NONE":   # 周日复检判定主线推翻
        return [], latest
    return [s.strip() for s in re.split(r"[,，、]", raw) if s.strip()], latest


def filter_sectors(inds, cons, want):
    """按名称过滤板块池（双向包含匹配，兼容「算力租赁」vs「算力租赁概念」）。"""
    def hit(name, kw):
        return kw in name or name in kw
    wi = [x for x in inds if any(hit(x["name"], w) for w in want)]
    wc = [x for x in cons if any(hit(x["name"], w) for w in want)]
    return wi, wc


def load_etf_map():
    """主线 → ETF 映射表（build_etf_map.py 生成）。"""
    f = os.path.expanduser("~/.hermes/stock-portfolio/etf_map.yaml")
    if not os.path.exists(f):
        return {"themes": [], "fallbacks": []}
    try:
        import yaml
        d = yaml.safe_load(open(f, encoding="utf-8")) or {}
        return {"themes": d.get("themes") or [], "fallbacks": d.get("fallbacks") or []}
    except Exception as e:
        print(f"[warn] etf_map.yaml 读取失败: {e}", file=sys.stderr)
        return {"themes": [], "fallbacks": []}


def etfs_for(sector_name, emap):
    """板块名 → [{'theme','etfs','approx','note'}]。精确匹配优先，否则查近似映射。"""
    themes = emap.get("themes") or []
    hits = []
    for t in themes:
        keys = [t.get("theme", "")] + (t.get("aliases") or [])
        if not any(k and (k in sector_name or sector_name in k) for k in keys):
            continue
        core = [e for e in (t.get("etfs") or []) if e.get("tier") == "core"]
        mid = [e for e in (t.get("etfs") or []) if e.get("tier") == "mid"]
        pick = (core or mid)[:2]
        if pick:
            hits.append({"theme": t["theme"], "etfs": pick, "approx": False, "note": ""})
    if hits:
        return hits
    for fb in (emap.get("fallbacks") or []):
        kw = fb.get("keyword", "")
        if not kw or not (kw in sector_name or sector_name in kw):
            continue
        tgt = next((t for t in themes if t["theme"] == fb.get("theme")), None)
        if tgt:
            core = [e for e in tgt["etfs"] if e.get("tier") == "core"]
            pick = (core or tgt["etfs"])[:1]
            if pick:
                hits.append({"theme": tgt["theme"], "etfs": pick,
                             "approx": True, "note": fb.get("note", "")})
        break
    return hits


def emit_pending(top, sectors, day, mode="l3"):
    """L2 → 观察池的待入池清单（2026-11-27 补的断点）。

    只生成清单，不写台账：入池必须老大点头。
    已在观察池/候选池的代码自动跳过。

    ⚠ mode 决定文件名后缀（2026-12-10 加）：老大定「双跑」——
      日更跑全市场自选板块（mode=auto）、周日再跑一次 L3 主线版（mode=l3）。
      两种口径若落同一个 pending_YYYY-MM-DD.json，**后跑的会覆盖先跑的**，
      日更清单读到的就可能是周度旧版（或反之）。必须靠后缀分开。
        mode=auto → pending_YYYY-MM-DD_auto.json（板块自选，日更用）
        mode=l3   → pending_YYYY-MM-DD_l3.json（主线板块，周度用）
      无后缀的旧文件名保留兼容（pool_churn 读取时按 mtime 回退）。
    """
    pool_dir = os.path.expanduser("~/.hermes/stock-portfolio")
    existing = set()
    try:
        import yaml
        for fn, key in (("monitor_observed.yaml", "observed"),
                        ("monitor_watched.yaml", "watched")):
            with open(os.path.join(pool_dir, fn)) as f:
                d = yaml.safe_load(f) or {}
            existing |= {str(x.get("code")) for x in (d.get(key) or [])}
    except Exception as e:
        print(f"[warn] 读池子失败，pending 未去重: {e}", file=sys.stderr)

    rows = []
    etf_map = load_etf_map()
    for r in top:
        code = str(r["code"]).split(".")[0]
        if code in existing:
            continue
        etf_hint = []
        for sn in r["sectors"][:2]:
            for h in etfs_for(sn, etf_map):
                etf_hint += [{"code": e["code"], "name": e["name"], "tier": e.get("tier"),
                              "price": e.get("price"), "chg_pct": e.get("chg_pct"),
                              "approx": h["approx"]} for e in h["etfs"]]
        rows.append({
            "code": code, "name": r["name"], "price": r["price"],
            "score": r["score"], "sectors": r["sectors"][:2],
            "etf": etf_hint[:3],
            "dist250": r["dist250"], "atr_pct": r["atr_pct"],
            "ma20": r["ma20"], "low10": r["low10"],
            "entry_max_ref": r["entry_max"], "stop_loss_ref": r["stop_loss"],
            "source": f"sector_weekly_screen {day}",
        })
    # 两种口径一律带后缀，绝不共用文件名（否则互相覆盖）。
    #   auto → pending_YYYY-MM-DD_auto.json（日更：板块自选）
    #   l3   → pending_YYYY-MM-DD_l3.json（周度：L3 主线板块）
    path = os.path.join(OUT, f"pending_{day}_{mode}.json")
    with open(path, "w") as f:
        json.dump({"date": day, "mode": mode,
                   "sectors": [s["name"] for s in sectors], "pending": rows},
                  f, ensure_ascii=False, indent=1)
    return path, rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--top", type=int, default=15)
    ap.add_argument("--industries", type=int, default=5)
    ap.add_argument("--concepts", type=int, default=3)
    ap.add_argument("--sectors", help="只在这些板块里选，逗号分隔（名称含匹配）")
    ap.add_argument("--from-l3", action="store_true",
                    help="读最新 L3 报告末尾的 <!-- L2_SECTORS: ... --> 过滤板块")
    args = ap.parse_args()

    try:
        h = sh("hithink-finance index history --thscode 000001.SH --start-ms {} --end-ms {} --format json".format(START_STOCK, NOW))
        rc = [r["close_price"] for r in h["data"]["item"]]
        regime = rc[-1] / rc[-6] - 1
    except Exception:
        regime = 0.0

    inds = [x for x in catalog("industry") if x["thscode"].startswith("881")]
    cons = catalog("cn_concept")
    print(f"板块池：行业 {len(inds)} / 概念 {len(cons)}", file=sys.stderr)

    # ── L3 → L2 主线过滤（2026-11-27 接通）────────────────────────────
    # L3 定性判出的主线板块，L2 只在这些板块里选股；没有则全市场扫描。
    # mode 口径标记（2026-12-10 双跑加）：
    #   l3  → --from-l3 / --sectors，板块池来自 L3 主线（周度口径）
    #   auto → 板块按当日涨幅自选（日更口径）
    # ⚠ 必须在此处（want 算完之后）定义 —— 后面落盘和 emit_pending 都要用。
    want, scope_note = [], "全市场扫描"
    if args.sectors:
        want = [s.strip() for s in re.split(r"[,，、]", args.sectors) if s.strip()]
        scope_note = "手动指定 " + "/".join(want)
    elif args.from_l3:
        want, l3_file = sectors_from_l3()
        if want:
            scope_note = f"L3 主线 {os.path.basename(l3_file or '')}：" + "/".join(want)
        else:
            print(f"[warn] {l3_file or L3_DIR} 里没有 L2_SECTORS 标记，退回全市场", file=sys.stderr)
    mode = "l3" if want else "auto"
    if want:
        inds, cons = filter_sectors(inds, cons, want)
        print(f"L3 主线过滤 → 行业 {len(inds)} / 概念 {len(cons)}：{want}", file=sys.stderr)
        if not inds and not cons:
            sys.exit("过滤后板块为空：检查板块名是否与同花顺 catalog 一致（index catalog --type ...）")

    # 概念先按当日涨幅粗筛，控制请求量
    con_snap = {}
    for i in range(0, len(cons), 100):
        batch = [c["thscode"] for c in cons[i:i + 100]]
        d = sh("hithink-finance index snapshot --thscodes {} --format json".format(",".join(batch)))
        for it in d["data"]["item"]:
            con_snap[it["thscode"]] = it.get("price_change_ratio_pct", 0)
    cons_sorted = sorted(cons, key=lambda c: con_snap.get(c["thscode"], -99), reverse=True)[:80]

    def pick(cands, k, tag, lu_set, dist_floor=-0.20, vr_floor=1.0):
        hist = idx_hist([c["thscode"] for c in cands], tag)
        # 板块当日涨幅（批量），用于深跌反转豁免
        today = {}
        all_codes = [c["thscode"] for c in cands]
        for i in range(0, len(all_codes), 100):
            d = sh("hithink-finance index snapshot --thscodes {} --format json".format(",".join(all_codes[i:i + 100])))
            for it in d["data"]["item"]:
                today[it["thscode"]] = it.get("price_change_ratio_pct") or 0
        rows = []
        for c in cands:
            m = metrics(hist.get(c["thscode"], []))
            if not m:
                continue
            if m["dist250"] is not None and m["dist250"] < dist_floor:   # 深跌板块
                # 例外：当日强反弹 + 涨停集群 = 资金新进的反转，不按「阴跌」处理
                if not deep_reversal_ok(c["thscode"], today.get(c["thscode"], 0), lu_set):
                    continue
                m["deep_reversal"] = True
            if m["dist250"] is not None and m["dist250"] > 0.60:    # 距年线 >60%，高位不追
                continue
            if m["vr"] is not None and m["vr"] < vr_floor:           # 无增量资金
                # 2026-12-15 老大定（L3 模式豁免）：L3 已做过定性，量能比不再当硬否决。
                # 原因：资金「锁筹启动期」是涨停锁筹不放量 —— 机器人概念涨停 14 家但
                # vr=0.96（5日均量<20日均量）。L3 判主线的口径是「当日涨停命中数 +
                # 10 日涨停序列持续有量」，L2 判增量的口径是「5日均量>20日均量」，
                # 两种量能读法在锁筹期给出相反结论 → 机械卡 vr 等于把 L3 的主线全砍掉。
                # 全市场盲扫模式仍用 vr_floor=1.0，口径不变。
                if m["vr"] < vr_floor:
                    continue
            if m["ret5"] > 0 and m["ret20"] / m["ret5"] >= 2.5:     # 已延续，不是刚转强
                continue
            rows.append({**c, **m})
        # 相对强度排序：本周涨幅 70% + 加速度(本周-20日) 30%
        rows.sort(key=lambda r: 0.7 * r["ret5"] + 0.3 * r["accel"], reverse=True)
        return rows[:k]

    lu_set = limit_up_tickers()
    print(f"涨停池 {len(lu_set)} 只（深跌反转豁免用）", file=sys.stderr)
    # L3 模式下位置下限放宽到 -30%：位置判断已由 L3 做过（它会明说「逻辑硬但位置矮」），
    # L2 再用机械的 -20% 把主线全砍掉，等于白接。+60% 上限照旧。
    dist_floor = -0.30 if want else -0.20
    # vr_floor：L3 定向模式放宽到 0.85（老大 2026-12-15 定「L3 模式下豁免 vr 门槛」）。
    # 0.85 而不是完全取消：明显缩量到只剩 20 日均量 85% 以下的板块仍要挡掉，
    # 防止 L3 名单里混进彻底没量的冷板块。0.85 覆盖了全部 11 个命中板块
    # （实测最低 0.76 先进封装 —— 仍被挡，说明该门槛不是形同虚设）。
    vr_floor = 0.85 if want else 1.0
    tag_sfx = "_l3" if want else ""
    if want:
        print(f"L3 模式：量能比门槛放宽至 {vr_floor}（原 1.0）", file=sys.stderr)
    top_ind = pick(inds, args.industries + 4, "ind" + tag_sfx, lu_set, dist_floor, vr_floor)
    top_con = pick(cons_sorted, args.concepts + 2, "con" + tag_sfx, lu_set, dist_floor, vr_floor)

    sectors = top_ind[:args.industries] + top_con[:args.concepts]
    print("选中板块：" + " / ".join(f"{s['name']}({s['ret5'] * 100:+.1f}%)" for s in sectors), file=sys.stderr)

    # 成分股
    members = {}
    for s in sectors:
        d = sh(f"hithink-finance index constituents --thscode {s['thscode']} --format json")
        codes = [x["thscode"] for x in d["data"]["item"]]
        for c in codes:
            members.setdefault(c, []).append(s["name"])
    print(f"成分股合计 {len(members)}", file=sys.stderr)

    # 市场/权限过滤
    cand = {}
    for code, secs in members.items():
        t = code.split(".")[0]
        if t.startswith(EXCLUDE_PREFIX):
            continue
        cand[code] = secs
    quotes = tencent_quotes(list(cand))

    # 板块广度（成分股上涨占比）
    breadth = {}
    for code, secs in cand.items():
        q = quotes.get(code)
        if not q:
            continue
        for sn in secs:
            breadth.setdefault(sn, [0, 0])
            breadth[sn][1] += 1
            if q["pct"] > 0:
                breadth[sn][0] += 1

    pool = {}
    for code, secs in cand.items():
        q = quotes.get(code)
        if not q:
            continue
        if "ST" in q["name"] or "退" in q["name"]:
            continue
        if q["amount_wan"] < 20000 or q["total_cap"] < 50:
            continue
        if q["pct"] > 9.5:                      # 已涨停不追
            continue
        pool[code] = {**q, "sectors": secs}
    print(f"流动/市值/权限过滤后 {len(pool)}", file=sys.stderr)

    # 个股技术面
    hist = stock_hist(list(pool))

    # 板块内 5 日涨幅排名（分位数）
    sector_rank = {}
    by_sec = {}
    for code, q in pool.items():
        rows = hist.get(code, [])
        if len(rows) < 6:
            continue
        r5 = rows[-1][0] / rows[-6][0] - 1
        for sn in q["sectors"]:
            by_sec.setdefault(sn, []).append((code, r5))
    for sn, lst in by_sec.items():
        lst.sort(key=lambda x: -x[1])
        n = len(lst)
        for i, (code, _) in enumerate(lst):
            sector_rank[code] = min(sector_rank.get(code, 1.0), (i + 1) / max(n, 1))
    # 深跌反转板块名单（个股深跌豁免只对这些板块生效）
    deep_names = {s["name"] for s in sectors if s.get("deep_reversal")}

    scored = []
    for code, q in pool.items():
        rows = hist.get(code, [])
        if len(rows) < 80:                       # 次新/数据不足
            continue
        cl = [r[0] for r in rows]
        dif = [a - b for a, b in zip(ema(cl, 12), ema(cl, 26))]
        st, age = structure(cl, dif)
        ma20 = sum(cl[-20:]) / 20
        ma60 = sum(cl[-60:]) / 60
        ma250 = sum(cl[-250:]) / 250 if len(cl) >= 250 else ma20
        vol = [r[3] for r in rows]
        vr = (sum(vol[-5:]) / 5) / (sum(vol[-60:]) / 60) if len(vol) >= 60 else 1
        a14 = atr(rows)
        ret5 = cl[-1] / cl[-6] - 1
        if ret5 > 0.30:                          # 周涨幅过大不追
            continue
        # 结构 25（越新越值钱）
        score = 0
        if st == "底部结构":
            score += 25 if age <= 5 else (15 if age <= 10 else 0)
        elif st == "底部钝化中":
            score += 10
        # 趋势 20
        score += 10 if cl[-1] > ma20 else 0
        score += 10 if cl[-1] > ma60 else 0
        # 量能 15
        score += 15 if 1.2 <= vr <= 2.5 else (5 if vr < 1.2 else 0)
        # 板块地位 20：本周涨幅在所属板块内前 30% / 50%
        rank_pct = sector_rank.get(code, 1.0)
        score += 20 if rank_pct <= 0.3 else (10 if rank_pct <= 0.5 else 0)
        # 风险位置 20
        dist250 = cl[-1] / ma250 - 1
        if dist250 > 0.60:                       # 距年线 >60%，高位追涨，不进池
            continue
        if dist250 < -0.20 and not any(sn in deep_names for sn in q["sectors"]):
            continue                             # 深跌票只在「深跌反转」板块内保留
        if dist250 > 0.40:
            score += 4                           # 偏高，降档
        elif dist250 > -0.1:
            score += 12
        elif dist250 > -0.2:
            score += 8
        else:
            score += 3
        score += 8 if q["turnover"] < 15 else 0
        # 动量扣分：本周下跌的票不给高分
        if ret5 < 0:
            score -= 10
        scored.append({
            "code": code, "name": q["name"], "price": q["price"], "pct": q["pct"],
            "score": score,
            "structure": ("结构·%d日前" % age) if st == "底部结构" else ("钝化中·%d日" % age if st == "底部钝化中" else "无"),
            "dist250": round(dist250 * 100, 1), "vr": round(vr, 2), "vr_flag": vr > 4, "atr_pct": round(a14 / cl[-1] * 100, 1),
            "ret5": round(ret5 * 100, 1), "amount_yi": round(q["amount_wan"] / 1e4, 2),
            "cap_yi": round(q["total_cap"], 0), "sectors": q["sectors"],
            "ma20": round(ma20, 2), "low10": round(min(r[2] for r in rows[-10:]), 2),
        })

    scored.sort(key=lambda r: r["score"], reverse=True)
    top = scored[:args.top]

    for r in top:
        r["entry_max"] = round(r["price"] * 1.02, 2)
        r["stop_loss"] = round(min(r["low10"], r["price"] - 1.8 * r["price"] * r["atr_pct"] / 100), 2)

    day = datetime.date.today().isoformat()
    def _b(n):
        v = breadth.get(n)
        return f" 广度{v[0]}/{v[1]}={v[0] / v[1] * 100:.0f}%" if v and v[1] else ""

    md = [f"# 周度板块→个股筛选 {day}", "",
          f"**板块范围**：{scope_note}", "",
          "**板块（本周/20日）**：" + "、".join(
              f"{s['name']} {s['ret5'] * 100:+.1f}%/{s['ret20'] * 100:+.1f}%{_b(s['name'])}"
              + ("〔深跌反转〕" if s.get("deep_reversal") else "") for s in sectors), "",
          f"> 市场环境：上证 5 日 {regime * 100:+.1f}%" + ("　⚠️ 弱势周，仓位减半、只做逆势板块" if regime < -0.02 else ""), "",
          "| # | 代码 | 名称 | 分 | 结构 | 5日% | 距年线% | 量比 | ATR% | 成交额亿 | 市值亿 | 触发≤ | 止损 | 板块 |",
          "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for i, r in enumerate(top, 1):
        nm = r["name"] + (" ⚠" if r.get("vr_flag") else "")
        md.append(f"| {i} | {r['code']} | {nm} | {r['score']} | {r['structure']} | {r['ret5']:+.1f} | "
                  f"{r['dist250']:+.1f} | {r['vr']:.2f} | {r['atr_pct']} | {r['amount_yi']} | {r['cap_yi']:.0f} | "
                  f"{r['entry_max']} | {r['stop_loss']} | {'/'.join(r['sectors'][:2])} |")
    # ── 板块 → ETF：资金规模约束下的可执行标的 ──────────────────────
    etf_lines = []
    emap = load_etf_map()
    if emap:
        etf_lines = ["", "## 可交易标的（ETF 优先）", "",
                     "| 板块 | ETF | 规模亿 | 成交额亿 | 现价 | 一手成本 | 分级 |",
                     "|---|---|---|---|---|---|---|"]
        for s in sectors:
            hits = etfs_for(s["name"], emap)
            if not hits:
                etf_lines.append(f"| {s['name']} | — 无对应 ETF | | | | | |")
                continue
            for h in hits:
                for e in h["etfs"]:
                    amt = (e.get("price") or 0) * 100
                    tag = " ⚠近似" if h["approx"] else ""
                    etf_lines.append(f"| {s['name']} | {e['name']} {e['code']}{tag} | {e.get('scale_yi')} | "
                                     f"{e.get('turnover_yi')} | {e.get('price')} | {amt:.0f}元 | {e.get('tier')} |")
                    if h["approx"] and h["note"]:
                        etf_lines.append(f"| | ↳ {h['note']} | | | | | |")
        etf_lines += ["", "> 一手成本 = 现价 × 100 份。个股一手 2,000–10,000 元（占 4 万本金 5–25%），ETF 一笔可精确到 0.1%。",
                      "> 「无对应 ETF」的板块只能买个股，单笔仓位受一手成本硬约束。"]
    md += etf_lines
    md += ["", "> 触发位/止损为初算（entry_max=现价×1.02，SL=近10日低点与1.8×ATR 取低），下单前用 position-exit-analysis 复核。",
           "> ⚠ = 量比 >4，大概率有停牌复牌/事件驱动，接之前必须查公告。",
           "> 〔深跌反转〕= 距年线 <-20% 但当日涨幅≥3% 且板块内涨停≥3 只，按「资金新进反转」处理，不是阴跌。",
           "> 个股位置：>+60% 高位不追；<-20% 只在〔深跌反转〕板块内保留，其余深跌票剔除。",
           "> 解禁/减持、股东户数需人工核（脚本取不到）。"]
    # ⚠ 同样要带 mode 后缀 —— 主报告同样会被双跑互相覆盖（2026-12-10 加）
    open(os.path.join(OUT, f"{day}_{mode}.md"), "w").write("\n".join(md))
    json.dump({"date": day, "sectors": sectors, "picks": top},
              open(os.path.join(OUT, f"{day}_{mode}.json"), "w"), ensure_ascii=False, indent=1)
    print("\n".join(md))
    print(f"\n落盘: {OUT}/{day}_{mode}.md", file=sys.stderr)
    path, rows = emit_pending(top, sectors, day, mode=mode)
    print(f"待入池清单 {len(rows)} 只（须老大点头才写观察池）: {path}", file=sys.stderr)


if __name__ == "__main__":
    main()
