#!/usr/bin/env python3
"""L3 主线命中率追踪。

回看每份 mainline_L3*.md 判出的主线板块，在 L3 日期之后 5 个交易日的实际表现，
对比同期全市场板块涨幅中位数。累积成表，回答「L3 的主线判断到底值不值钱」。

只做统计，不做判断：命中 = 主线板块 5 日涨幅均值 > 全市场板块中位数。

用法：
  python3 l3_hitrate.py            # 增量更新 l3_hitrate.md
  python3 l3_hitrate.py --dry      # 只打印，不落盘
"""
import argparse
import glob
import json
import os
import re
import subprocess
import sys
import time

REPORTS = os.path.expanduser("~/.hermes/reports")
OUT_MD = os.path.join(REPORTS, "l3_hitrate.md")
CACHE_DIR = os.path.expanduser("~/.hermes/cache/l3_hitrate")
os.makedirs(CACHE_DIR, exist_ok=True)

HOLD_DAYS = 5          # 回看窗口：L3 日之后 5 个交易日
STRONG_PCT = 3.0       # 超额 >3% 算「强命中」


def sh(cmd):
    p = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=120)
    try:
        return json.loads(p.stdout)
    except Exception:
        raise RuntimeError(f"命令失败: {cmd[:80]} → {p.stdout[:200]} / {p.stderr[:200]}")


def catalog(tag):
    f = os.path.join(CACHE_DIR, f"catalog_{tag}.json")
    if os.path.exists(f) and time.time() - os.path.getmtime(f) < 7 * 86400:
        return json.load(open(f))
    d = sh(f"hithink-finance index catalog --tag {tag} --format json")
    items = d["data"]["item"]
    json.dump(items, open(f, "w"))
    return items


def load_l3_reports():
    """[(date 'YYYY-MM-DD', [板块名])]，只取带 L2_SECTORS 标记的。"""
    out = []
    for f in sorted(glob.glob(os.path.join(REPORTS, "mainline_L3*.md"))):
        txt = open(f, encoding="utf-8").read()
        m = re.search(r"<!--\s*L2_SECTORS:\s*([^>]*?)\s*-->", txt)
        if not m:
            continue
        raw = m.group(1).strip()
        if not raw or raw.upper() == "NONE":
            continue
        dm = re.search(r"(\d{8})", os.path.basename(f))
        if not dm:
            continue
        d = dm.group(1)
        out.append((f"{d[:4]}-{d[4:6]}-{d[6:]}",
                    [s.strip() for s in re.split(r"[,，、]", raw) if s.strip()], f))
    return out


def hist_all(codes, tag):
    """批量拉板块日线 → {code: [(date, close), ...]}，按天缓存。"""
    today = time.strftime("%Y%m%d")
    f = os.path.join(CACHE_DIR, f"hist_{tag}_{today}.json")
    if os.path.exists(f):
        return json.load(open(f))
    now = int(time.time() * 1000)
    start = now - 120 * 86400000
    out = {}
    for i in range(0, len(codes), 10):
        batch = codes[i:i + 10]
        try:
            d = sh("hithink-finance index history-batch --thscodes {} "
                   "--start-ms {} --end-ms {} --format json".format(",".join(batch), start, now))
        except RuntimeError:
            continue
        for it in d.get("data", {}).get("item", []):
            rows = [(r.get("date_ms"), r.get("close_price")) for r in (it.get("item") or [])]
            out[it["thscode"]] = [[x[0], x[1]] for x in rows if x[0] and x[1]]
        print(f"  日线 {i + len(batch)}/{len(codes)}", file=sys.stderr)
    json.dump(out, open(f, "w"))
    return out


def dates_of(series):
    return [r[0] for r in series]


def close_on(series, target_date):
    """target_date 是 'YYYY-MM-DD'；返回该日或之前最近一个交易日的收盘。"""
    t = int(time.mktime(time.strptime(target_date, "%Y-%m-%d")) * 1000)
    best = None
    for ms, c in series:
        if ms <= t + 86400000 * 0.5:   # 当日收盘也算
            best = (ms, c)
        else:
            break
    return best


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true")
    args = ap.parse_args()

    reports = load_l3_reports()
    if not reports:
        print("没有带 L2_SECTORS 标记的 L3 报告，暂无数据。")
        return

    inds = [x for x in catalog("industry") if x["thscode"].startswith("881")]
    cons = catalog("cn_concept")
    pool = inds + cons
    name2code = {}
    for x in pool:
        name2code.setdefault(x["name"], x["thscode"])
    # 双向包含匹配：L3 写的名字可能比 catalog 短/长
    def find_code(name):
        if name in name2code:
            return name2code[name]
        for k, v in name2code.items():
            if name in k or k in name:
                return v
        return None

    series = hist_all([x["thscode"] for x in pool], "all")
    if not series:
        print("板块日线拉取失败")
        return
    any_code = next(iter(series))
    cal = [ms for ms, _ in series[any_code]]

    rows = []
    for date_s, names, f in reports:
        t = int(time.mktime(time.strptime(date_s, "%Y-%m-%d")) * 1000)
        idx0 = None
        for i, ms in enumerate(cal):
            if ms >= t:
                idx0 = i
                break
        if idx0 is None:
            rows.append((date_s, names, None, None, None, "无行情"))
            continue
        if idx0 + HOLD_DAYS >= len(cal):
            rows.append((date_s, names, None, None, None, f"待满 {HOLD_DAYS} 日"))
            continue
        t_end = cal[idx0 + HOLD_DAYS]

        def ret(code):
            s = series.get(code) or []
            a = None
            b = None
            for ms, c in s:
                if ms <= cal[idx0]:
                    a = c
                if ms <= t_end:
                    b = c
            return (b / a - 1) * 100 if a and b else None

        sec_rets = [r for r in (ret(find_code(n)) for n in names) if r is not None]
        base = [r for r in (ret(x["thscode"]) for x in pool) if r is not None]
        if not sec_rets or not base:
            rows.append((date_s, names, None, None, None, "数据缺失"))
            continue
        base.sort()
        med = base[len(base) // 2]
        avg = sum(sec_rets) / len(sec_rets)
        excess = avg - med
        verdict = "强命中" if excess > STRONG_PCT else ("命中" if excess > 0 else "未命中")
        rows.append((date_s, names, avg, med, excess, verdict))

    done = [r for r in rows if r[4] is not None]
    lines = ["# L3 主线命中率追踪", "",
             f"> 口径：L3 日期起 {HOLD_DAYS} 个交易日的板块涨幅均值，对比同期全市场板块（行业+概念）涨幅中位数。",
             f"> 命中 = 超额 > 0；强命中 = 超额 > {STRONG_PCT}%。只统计已满 {HOLD_DAYS} 个交易日的记录。", ""]
    if done:
        hit = sum(1 for r in done if r[4] > 0)
        avg_ex = sum(r[4] for r in done) / len(done)
        lines += [f"**累计**：{len(done)} 次判断，命中 {hit} 次"
                  f"（{hit / len(done) * 100:.0f}%），平均超额 {avg_ex:+.2f}%", ""]
    lines += ["| L3 日期 | 主线板块 | 5日均涨 | 全市场中位 | 超额 | 判定 |",
              "|---|---|---|---|---|---|"]
    for date_s, names, avg, med, excess, verdict in rows:
        if avg is None:
            lines.append(f"| {date_s} | {'/'.join(names)[:40]} | — | — | — | {verdict} |")
        else:
            lines.append(f"| {date_s} | {'/'.join(names)[:40]} | {avg:+.2f}% | {med:+.2f}% | "
                         f"{excess:+.2f}% | {verdict} |")
    lines += ["", "---", "生成：`~/.hermes/scripts/l3_hitrate.py`（每周一 09:00 自动跑）"]
    md = "\n".join(lines)
    print(md)
    if not args.dry:
        open(OUT_MD, "w").write(md + "\n")
        print(f"\n落盘: {OUT_MD}", file=sys.stderr)


if __name__ == "__main__":
    main()
