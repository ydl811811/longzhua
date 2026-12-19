#!/usr/bin/env python3
"""构建 行业/概念 → ETF 自动映射表（辅助表，不替换手维护的 etf_map.yaml）。

数据来源（全部同花顺）：
  - index catalog --tag industry / cn_concept  : 320 行业 + 390 概念
  - symbol list --asset-type fund-etf          : 全部场内 ETF
  - fund snapshot                              : 当日成交额 / 价格 / 涨跌
  - fund profile                               : 基金规模

匹配规则：
  1. 用行业/概念名（含去掉「其他」前缀、按 及/与/和/、 切分的子串、少量同义词）与 ETF 名称去掉
     管理人后的「主题部分」求最长公共子串。
  2. 公共子串长度 >= 3，或完全相等（主题==关键词，如 通信/软件/医疗）才接受；
     其余视为噪声（如「设备」匹配到「电网设备」）。
  3. 只保留当日成交额 >= 0.5 亿的 ETF（避免映射到没流动性的产品），按 主题去重，每行业最多 3 只。
  4. match: exact=主题即关键词或包含完整行业名；approx=关键词片段匹配（报告里须标「近似」）。

用法：python3 ~/.hermes/scripts/build_etf_map_auto.py
产出：~/.hermes/stock-portfolio/etf_map_auto.yaml
"""
import json
import os
import re
import subprocess
import sys
import time

OUT = os.path.expanduser("~/.hermes/stock-portfolio/etf_map_auto.yaml")
MIN_TURNOVER_YI = 0.5
TOP_N = 3

SYNONYMS = {
    "贵金属": ["黄金"],
    "券商": ["证券"],
    "白酒": ["食品饮料", "消费"],
    "养猪": ["畜牧养殖", "养殖"],
    "医疗器械": ["医疗"],
    "医疗设备": ["医疗"],
}


def run_json(args, timeout=120):
    p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    try:
        d = json.loads(p.stdout)
    except Exception:
        return None
    if not d.get("ok"):
        return None
    return d


def lcs(a, b):
    if not a or not b:
        return ""
    prev = [0] * (len(b) + 1)
    best = 0
    end = 0
    for i in range(1, len(a) + 1):
        cur = [0] * (len(b) + 1)
        ai = a[i - 1]
        for j in range(1, len(b) + 1):
            if ai == b[j - 1]:
                v = prev[j - 1] + 1
                cur[j] = v
                if v > best:
                    best = v
                    end = i
        prev = cur
    return a[end - best:end]


def keywords(name):
    n = name.replace("概念", "").replace("主题", "")
    cand = {n}
    if n.startswith("其他") and len(n) > 2:
        cand.add(n[2:])
    for p in re.split(r"及|与|和|、|/", n):
        p = p.strip()
        if len(p) >= 2:
            cand.add(p)
            if p.startswith("其他") and len(p) > 2:
                cand.add(p[2:])
    for s in SYNONYMS.get(name, []):
        cand.add(s)
    return [k for k in cand if len(k) >= 2]


def match_sector(name, etfs):
    by_theme = {}
    for e in etfs:
        th = e["theme"]
        if len(th) < 2:
            continue
        best = ""
        for k in keywords(name):
            c = lcs(k, th)
            if len(c) > len(best):
                best = c
        if len(best) < 2:
            continue
        # exact: 主题/命中的片段就是行业全名本身（或去掉「其他」前缀后），否则一律算近似
        bare = name[2:] if name.startswith("其他") and len(name) > 2 else name
        exact = th == name or th == bare or best == name or best == bare
        if not (len(best) >= 3 or th == best or exact):
            continue
        rec = (len(best), exact, e["turnover_yi"])
        cur = by_theme.get(th)
        if cur is None or rec > cur["rec"]:
            by_theme[th] = {"rec": rec, "e": e, "best": best, "exact": exact}
    ranked = sorted(by_theme.values(), key=lambda x: (-x["rec"][0], not x["exact"], -x["e"]["turnover_yi"]))
    return ranked[:TOP_N]


def yaml_scalar(v):
    if isinstance(v, str):
        return "'" + v.replace("'", "''") + "'"
    return str(v)


def main():
    t0 = time.time()
    # 1. 板块目录
    catalogs = {}
    for tag in ("industry", "cn_concept"):
        d = run_json(["hithink-finance", "index", "catalog", "--tag", tag])
        if not d:
            sys.exit(f"catalog {tag} 失败")
        catalogs[tag] = d["data"]["item"]

    # 2. ETF 目录 + 行情
    d = run_json(["hithink-finance", "symbol", "list", "--asset-type", "fund-etf", "--limit", "5000"])
    if not d:
        sys.exit("symbol list fund-etf 失败")
    syms = d["data"]["item"]
    snap = {}
    for i in range(0, len(syms), 100):
        part = [s["thscode"] for s in syms[i:i + 100]]
        d = run_json(["hithink-finance", "fund", "snapshot", "--thscode", ",".join(part)])
        if not d:
            continue
        for it in d.get("data", {}).get("item", []) or []:
            snap[it["thscode"]] = it

    etfs = []
    for s in syms:
        sn = snap.get(s["thscode"])
        if not sn:
            continue
        to_yi = (sn.get("turnover") or 0) / 1e8
        if to_yi < MIN_TURNOVER_YI:
            continue
        name = s["name"]
        theme = name.split("ETF")[0].split("etf")[0].strip()
        etfs.append({
            "code": s["thscode"], "name": name, "theme": theme,
            "turnover_yi": round(to_yi, 2),
            "price": sn.get("last_price"),
            "chg_pct": round(sn.get("price_change_ratio_pct") or 0, 2),
        })

    # 3. 匹配
    sections = []
    for tag, label in (("industry", "industries"), ("cn_concept", "concepts")):
        rows = []
        unmatched = []
        for item in catalogs[tag]:
            name = item["name"]
            m = match_sector(name, etfs)
            if not m:
                unmatched.append(name)
                continue
            rows.append({"name": name, "thscode": item["thscode"], "matches": m})
        sections.append((label, rows, unmatched, len(catalogs[tag])))

    # 4. 规模（只查最终入选的 ETF，去重）
    used = {}
    for _, rows, _, _ in sections:
        for r in rows:
            for m in r["matches"]:
                used[m["e"]["code"]] = m["e"]["name"]
    scales = {}
    for i, code in enumerate(used):
        d = run_json(["hithink-finance", "fund", "profile", "--thscode", code], timeout=40)
        if d:
            it = d["data"]["item"]
            it = it[0] if isinstance(it, list) else it
            scales[code] = round((it.get("fund_scale") or 0) / 1e8, 2)
    for _, rows, _, _ in sections:
        for r in rows:
            for m in r["matches"]:
                m["e"]["scale_yi"] = scales.get(m["e"]["code"])

    # 5. 写 YAML
    today = time.strftime("%Y-%m-%d")
    lines = [
        "# 行业/概念 → ETF 自动映射表（自动生成，勿手改；手维护表仍是 etf_map.yaml）",
        "# 刷新：python3 ~/.hermes/scripts/build_etf_map_auto.py",
        f"# 口径：同花顺行业/概念名 vs ETF 名称最长公共子串；成交额>={MIN_TURNOVER_YI}亿(盘中快照)；每板块最多{TOP_N}只，按主题去重",
        f"updated: '{today}'",
        "method: 'name-lcs; 非跟踪指数确认，approx 须标「近似」'",
        "coverage_industry: {matched: %d, total: %d}" % (len(sections[0][1]), sections[0][3]),
        "coverage_concept: {matched: %d, total: %d}" % (len(sections[1][1]), sections[1][3]),
    ]
    for label, rows, unmatched, total in sections:
        lines.append(f"{label}:")
        for r in rows:
            lines.append(f"- name: {yaml_scalar(r['name'])}")
            lines.append(f"  thscode: {yaml_scalar(r['thscode'])}")
            lines.append("  etfs:")
            for m in r["matches"]:
                e = m["e"]
                tier = "core" if e["turnover_yi"] >= 2 else "mid"
                mt = "exact" if m["exact"] else "approx"
                lines.append(f"  - code: {yaml_scalar(e['code'])}")
                lines.append(f"    name: {yaml_scalar(e['name'])}")
                lines.append(f"    matched: {yaml_scalar(m['best'])}")
                lines.append(f"    match: {mt}")
                lines.append(f"    scale_yi: {e['scale_yi']}")
                lines.append(f"    turnover_yi: {e['turnover_yi']}")
                lines.append(f"    price: {e['price']}")
                lines.append(f"    chg_pct: {e['chg_pct']}")
                lines.append(f"    tier: {tier}")
        lines.append("unmatched:")
        for n in unmatched:
            lines.append(f"- {yaml_scalar(n)}")
    with open(OUT, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print(f"写入 {OUT}")
    for label, rows, unmatched, total in sections:
        print(f"  {label}: 匹配 {len(rows)}/{total}，未匹配 {len(unmatched)}")
    print(f"  入选 ETF {len(used)} 只，耗时 {round(time.time()-t0,1)}s")


if __name__ == "__main__":
    main()
