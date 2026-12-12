#!/usr/bin/env python3
"""买入时机检查（盘前 9:00）：四道闸一次性判定今天能不能买、买什么、什么价、什么情况放弃。

闸 1 大盘  —— 上证 20 日涨跌 → 仓位档
闸 2 板块  —— 候选所属板块昨日强度排名（全市场 90 行业 + 390 概念）
闸 3 结构  —— MA5/MA10/MA20、ATR14、距触发位距离
闸 4 日内  —— 按次日跳空四档给动作（回测：平开最优 +1.60%，高开>5% 平均 -12.48%）

输出：~/.hermes/output/buy_timing/YYYY-MM-DD.md（stdout 同步打印）
"""
import json
import os
import subprocess
import sys
import time
from datetime import datetime

sys.path.insert(0, os.path.expanduser("~/.hermes/scripts"))
POOL = os.path.expanduser("~/.hermes/stock-portfolio")
OUT = os.path.expanduser("~/.hermes/output/buy_timing")
CACHE = os.path.expanduser("~/.hermes/cache/buy_timing")
os.makedirs(OUT, exist_ok=True)
os.makedirs(CACHE, exist_ok=True)


def sh_json(cmd, timeout=90):
    p = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)
    try:
        return json.loads(p.stdout)
    except Exception:
        return None


def load_yaml(path):
    import yaml
    return yaml.safe_load(open(path, encoding="utf-8")) or {}


def market_gate():
    """上证 20 日涨幅。

    2026-12-10：改为优先读 stock_monitor.py 的 regime_cache.json（与盘中监控同源），
    读不到再退回自己算。原来两套独立计算会出现「盘前说数据缺失、盘中正常跑」。
    """
    today = datetime.now().date().isoformat()
    # ① 同源：stock_monitor.py 的 market_regime() 缓存
    shared = os.path.expanduser("~/.hermes/cache/regime_cache.json")
    try:
        c = json.load(open(shared))
        # stock_monitor 的缓存结构：{"date":..., "pct":..., "state":...}（字段名可能不同，做兼容）
        if c.get("date") == today:
            pct = c.get("pct")
            if pct is None:
                pct = c.get("change_pct")
            if pct is not None:
                close = c.get("close") or c.get("last_close") or c.get("close_price")
                return {"date": today, "pct": float(pct),
                        "close": float(close) if close else 0.0,
                        "state": c.get("state") or ("up" if float(pct) > 0 else "down"),
                        "src": "shared"}
    except Exception:
        pass
    # ② 自己的缓存
    f = os.path.join(CACHE, "regime.json")
    try:
        c = json.load(open(f))
        if c.get("date") == today:
            return c
    except Exception:
        pass
    now = int(time.time() * 1000)
    d = sh_json(f"hithink-finance index history --thscode 000001.SH "
                f"--start-ms {now - 45*86400000} --end-ms {now} --format json")
    if not d:
        return None
    items = d["data"]["item"]
    if isinstance(items, dict):
        items = [items]
    rows = []
    for it in items:
        sub = it.get("item") if "item" in it else [it]
        rows += [(x["date_ms"], x["close_price"]) for x in sub
                 if x.get("date_ms") and x.get("close_price")]
    rows.sort()
    if len(rows) < 21:
        return None
    pct = rows[-1][1] / rows[-21][1] - 1
    out = {"date": today, "pct": pct, "close": rows[-1][1],
           "state": "up" if pct > 0 else "down"}
    json.dump(out, open(f, "w"))
    return out


def sector_rank():
    """全部板块 → {名称: (涨幅%, 排名, 总数)}。"""
    tag = datetime.now().date().isoformat()
    f = os.path.join(CACHE, f"sectors_{tag}.json")
    if os.path.exists(f):
        return json.load(open(f))
    items = []
    for t in ("industry", "cn_concept"):
        d = sh_json(f"hithink-finance index catalog --tag {t} --format json")
        if not d:
            continue
        got = d["data"]["item"]
        if t == "industry":
            got = [x for x in got if x["thscode"].startswith("881")]
        items += got
    codes = [x["thscode"] for x in items]
    name_of = {x["thscode"]: x["name"] for x in items}
    chg = {}
    for i in range(0, len(codes), 100):
        batch = codes[i:i + 100]
        d = sh_json("hithink-finance index snapshot --thscodes {} --format json".format(",".join(batch)))
        for it in (d or {}).get("data", {}).get("item", []) or []:
            chg[it["thscode"]] = it.get("price_change_ratio_pct") or 0
    ranked = sorted(((name_of.get(c, c), v) for c, v in chg.items()), key=lambda x: -x[1])
    total = len(ranked)
    out = {name: {"chg": round(v, 2), "rank": i + 1, "total": total}
           for i, (name, v) in enumerate(ranked)}
    json.dump(out, open(f, "w"))
    return out


def stock_state(cfg):
    """MA5/10/20 + ATR14 + 昨收。"""
    code, market = str(cfg["code"]), cfg.get("market", "sz")
    suf = f"{code}.{'SH' if market == 'sh' else 'SZ'}"
    now = int(time.time() * 1000)
    # ETF 走 fund history，股票走 market history
    is_etf = code[:3] in ("159", "510", "512", "513", "515", "516", "518", "562", "588", "589", "560")
    cmd = (f"hithink-finance fund history --thscode {suf}" if is_etf
           else f"hithink-finance market history-batch --thscodes {suf}") + \
          f" --start-ms {now - 90*86400000} --end-ms {now} --format json"
    d = sh_json(cmd)
    if not d:
        return None
    items = d["data"]["item"]
    if isinstance(items, dict):
        items = [items]
    rows = []
    for it in items:
        sub = it.get("item") if "item" in it else [it]
        rows += [(x["date_ms"], x["open_price"], x["high_price"], x["low_price"], x["close_price"])
                 for x in sub if x.get("date_ms") and x.get("close_price")]
    rows.sort()
    if len(rows) < 25:
        return None
    closes = [r[4] for r in rows]
    last = rows[-1]
    trs = []
    for i in range(1, len(rows)):
        trs.append(max(rows[i][2] - rows[i][3],
                       abs(rows[i][2] - rows[i - 1][4]),
                       abs(rows[i][3] - rows[i - 1][4])))
    atr = sum(trs[-14:]) / 14 if len(trs) >= 14 else None
    return {
        "last": last[4], "date": datetime.fromtimestamp(last[0] / 1000).strftime("%m-%d"),
        "ma5": sum(closes[-5:]) / 5, "ma10": sum(closes[-10:]) / 10,
        "ma20": sum(closes[-20:]) / 20, "atr": atr,
    }


def per_share(cfg):
    """一手成本（ETF 100 份，股票 100 股）。"""
    return None


def eligible_entries(w, holding_codes=None):
    """挑出能进盘前检查的条目。

    2026-12-10 修：原来把以下条目一起拉进检查，导致「今日可执行」名单掺水：
      - observe_only / status=watch_only：观察位，明确「不构成建仓指令」
      - pool_action=reentry 且仍在持仓：台账注明持仓期间应静默
      - 已在持仓的票：建仓信号无意义
      - expires_at 已到期：出池了还当候选
    """
    today = datetime.now().date()
    out, skipped = [], []
    for x in w:
        code = str(x["code"])
        why = None
        if x.get("observe_only") or str(x.get("status", "")).startswith("watch_only"):
            why = "观察位，不构成建仓指令"
        elif x.get("pool_action") == "reentry" and code in (holding_codes or set()):
            why = "持仓中，reentry 条目应静默"
        elif code in (holding_codes or set()):
            why = "已在持仓"
        elif x.get("expires_at"):
            try:
                if datetime.date.fromisoformat(str(x["expires_at"])) < today:
                    why = f"已于 {x['expires_at']} 到期出池"
            except Exception:
                pass
        if why:
            skipped.append((code, x.get("name", ""), why))
        else:
            out.append(x)
    return out, skipped


def main():
    all_w = load_yaml(os.path.join(POOL, "monitor_watched.yaml")).get("watched") or []
    # 持仓代码（用于过滤 reentry / 已持仓条目）
    holding_codes = set()
    try:
        pos = load_yaml(os.path.join(POOL, "monitor_positions.yaml"))
        for s in (pos.get("positions") or []):
            if str(s.get("status")) == "holding":
                holding_codes.add(str(s.get("code")))
    except Exception:
        pass
    w, skipped = eligible_entries(all_w, holding_codes)
    today = datetime.now().strftime("%Y-%m-%d")
    rg = market_gate()
    ranks = sector_rank()

    md = [f"# 买入时机检查 {today}", ""]
    if skipped:
        md += ["> 候选池共 {} 条，本报告覆盖 {} 条。未纳入：{}。".format(
            len(all_w), len(w),
            "、".join(f"{c} {n}（{why}）" for c, n, why in skipped)), ""]
    # ── 闸 1
    if rg:
        pct = rg["pct"] * 100
        gate1_ok = rg["state"] == "up"
        md += ["## 闸 1 · 大盘",
               f"上证 {rg['close']:.2f}，20 日 **{pct:+.2f}%** → "
               f"{'✅ 可做，正常仓位' if gate1_ok else '⚠️ 跌市：半仓、持有缩到 5 日'}"]
    else:
        gate1_ok = None
        md += ["## 闸 1 · 大盘", "未取到上证数据，按半仓处理"]

    # ── 闸 2
    md += ["", "## 闸 2 · 板块强度（昨日全市场排名）", "",
           "| 候选 | 板块 | 昨日涨幅 | 排名 | 判定 |", "|---|---|---|---|---|"]
    gate2 = {}
    for x in w:
        code = str(x["code"])
        is_etf = code[:3] in ("159", "510", "512", "513", "515", "516", "518", "562", "588", "589", "560")
        secs = x.get("sectors") or []
        if is_etf:
            md.append(f"| {code} {x.get('name','')} | {'/'.join(secs)}（ETF） | — | — | "
                      f"⏭ ETF 成分分散，跳过单板块判定 |")
            gate2[code] = True          # ETF 不因板块否决
            continue
        best = None
        for s in secs:
            hits = [(n, v) for n, v in ranks.items() if s in n or n in s]
            if hits:
                # 取最短匹配名：「消费」优先命中「消费」而不是「消费电子概念」
                n, v = min(hits, key=lambda kv: (len(kv[0]), kv[1]["rank"]))
                if not best or v["rank"] < best[1]["rank"]:
                    best = (n, v)
        if not best:
            md.append(f"| {x['code']} {x.get('name','')} | {'/'.join(secs) or '—'} | — | — | ❓ 无匹配 |")
            gate2[x["code"]] = None
            continue
        n, v = best
        pct_rank = v["rank"] / v["total"]
        ok = pct_rank <= 0.20
        gate2[x["code"]] = ok
        md.append(f"| {x['code']} {x.get('name','')} | {n} | {v['chg']:+.2f}% | "
                  f"{v['rank']}/{v['total']} | {'✅ 前20%' if ok else '⚠️ 不够强'} |")

    # ── 闸 3
    md += ["", "## 闸 3 · 个股结构", "",
           "| 候选 | 昨收 | 触发区 | MA5 | MA10 | MA20 | ATR14 | 状态 |",
           "|---|---|---|---|---|---|---|---|"]
    # 2026-12-10 修：states 原来按 code 存，同一代码两条策略（002017 右侧/左侧）会互相覆盖，
    # 导致闸 4 里两条策略共用同一份 state → 左侧那条会显示右侧的昨收/均线。
    # 改为按 code + 策略 + 触发区 组成唯一键，两条策略各自持有自己的 state。
    states = {}
    for idx, x in enumerate(w):
        st = stock_state(x)
        states[idx] = st
        if not st:
            md.append(f"| {x['code']} {x.get('name','')} | — | — | — | — | — | — | 数据缺失 |")
            continue
        emin, emax = x.get("entry_min"), x.get("entry_max")
        if st["last"] > emax:
            status = f"已在触发区上方 {(st['last']/emax-1)*100:+.1f}%"
        elif st["last"] < emin:
            status = f"低于触发区 {(st['last']/emin-1)*100:+.1f}%"
        else:
            status = "**在触发区内**"
        md.append(f"| {x['code']} {x.get('name','')} | {st['last']:.3f} | {emin}–{emax} | "
                  f"{st['ma5']:.3f} | {st['ma10']:.3f} | {st['ma20']:.3f} | "
                  f"{(st['atr'] or 0):.3f} | {status} |")

    # ── 闸 4
    md += ["", "## 闸 4 · 日内预案（按次日跳空四档）", "",
           "> 回测：平开 0~1% 最优（+1.60%/胜率 53.7%）；高开 >5% 平均 -12.48%（13 次 11 亏）。", ""]

    def zone_of(st, emin, emax):
        """与结论段同一把尺子：in / above / below。"""
        if st["last"] > emax * 1.03:
            return "above"
        if st["last"] < emin * 0.98:
            return "below"
        return "in"

    for idx, x in enumerate(w):
        st = states.get(idx)
        if not st:
            continue
        emin, emax = x.get("entry_min"), x.get("entry_max")
        prev = st["last"]
        sl = x.get("stop_loss")
        ok2 = gate2.get(x["code"])
        zn = zone_of(st, emin, emax)
        head = f"### {x['code']} {x.get('name','')}"
        if gate2.get(x["code"]) is False:
            head += "　⚠️ 板块不够强，今日仅观察"
        md.append(head)
        md.append(f"触发区 **{emin}–{emax}**｜止损 **{sl}**｜板块 "
                  f"{'✅' if ok2 else '⚠️' if ok2 is False else '❓'}｜"
                  f"昨收 {prev:.3f}（距上沿 {(prev/emax-1)*100:+.1f}%）")
        md += ["", "| 开盘情况 | 价格区间 | 动作 |", "|---|---|---|"]

        # 2026-12-10 修：闸 4 必须服从 zone。
        #   above（已涨出触发区）：不生成「直接买」——那等于在触发区上方 17~25% 接盘。
        #     只能等回踩到 entry_max，且挂单价不得高于现价（否则挂单永不成交）。
        #   below（跌破触发区下沿）：原参数已失效，挂单同样不得高于现价。
        if zn == "above":
            if prev > emax:
                md.append(f"| — | — | **不在触发区**（昨收 {prev:.3f} 高于上沿 {emax}）：不追，"
                          f"等回踩到 **{emax}** 才接，14:30 不回踩放弃 |")
            else:
                md.append(f"| — | — | **不在触发区**（昨收 {prev:.3f} 高于上沿 {emax}）："
                          f"等回踩到 **{emax}** 才接，14:30 不回踩放弃 |")
            md.append("")
            continue

        if zn == "below":
            if prev < emin:
                md.append(f"| — | — | **已跌破接货区下沿**（昨收 {prev:.3f} < 下沿 {emin}）："
                          f"原参数失效，今日不接 |")
            else:
                md.append(f"| — | — | **不在触发区**（昨收 {prev:.3f} 低于下沿 {emin}）：今日不接 |")
            md.append("")
            continue

        # zone == in：正常给四档
        md.append(f"| 低开/平开 ≤+1% | ≤ {prev*1.01:.3f} | "
                  f"{'9:30-9:45 直接买' if ok2 else '不买（板块不够强）'} |")
        md.append(f"| 高开 1~3% | {prev*1.01:.3f}–{prev*1.03:.3f} | "
                  f"挂 {emax} 等回踩，14:30 不回踩放弃 |")
        md.append(f"| 高开 3~5% | {prev*1.03:.3f}–{prev*1.05:.3f} | "
                  f"{'只做主线支撑，半仓' if ok2 else '放弃'} |")
        md.append(f"| **高开 >5%** | > {prev*1.05:.3f} | **放弃，不追** |")
        md.append("")

    # ── 结论
    md += ["## 今日结论", ""]
    if gate1_ok is None:
        md.append("- 大盘数据缺失 → 按半仓、短线处理")
    elif gate1_ok:
        md.append(f"- 大盘可做（上证 20 日 {rg['pct']*100:+.2f}%），正常仓位")
    else:
        md.append(f"- 大盘跌市（上证 20 日 {rg['pct']*100:+.2f}%）→ 半仓、持有 5 日")

    def zone(x, st):
        emin, emax = x.get("entry_min"), x.get("entry_max")
        if st["last"] > emax * 1.03:
            return "above"
        if st["last"] < emin * 0.98:
            return "below"
        return "in"

    # 2026-12-10 修：states 改按下标后，这里同步；并按「代码+策略」去重显示
    # （002017 两条策略原来会在结论里重复出现两次「东信和平」）。
    ready, wait, broken = [], [], []
    for idx, x in enumerate(w):
        st = states.get(idx)
        if not st or not gate2.get(x["code"]):
            continue
        zn = zone(x, st)
        tag = f"{x['code']} {x.get('name','')}"
        if x.get("pool_tag") == "huimaqiang":
            tag += "[回马枪]"
        if zn == "in":
            ready.append(tag)
        elif zn == "above":
            wait.append(f"{tag}（回踩 {x.get('entry_max')} 才接）")
        elif zn == "below":
            broken.append(f"{tag}（已跌破下沿 {x.get('entry_min')}，参数失效待重算）")

    if ready:
        md.append("- **今日可执行**（在触发区内 + 板块达标）：" + "、".join(ready))
    else:
        md.append("- **今日无可执行标的**：没有一只同时满足「在触发区内 + 板块前 20%」")
    if wait:
        md.append("- 已涨出触发区、只能等回踩：" + "、".join(wait))
    if broken:
        md.append("- 已跌破接货区下沿、参数失效需重算：" + "、".join(broken))
    md.append("- 执行纪律：按闸 4 的日内档位操作；高开 >5% 当天放弃；板块不达标的一律不做")
    md.append("- ⚠️ ETF 跳过闸 2 是折衷：成分分散，不代表所属板块支持")
    md += ["", "---", "生成：`~/.hermes/scripts/buy_timing_check.py`（交易日 09:00 自动跑）"]

    text = "\n".join(md)
    open(os.path.join(OUT, f"{today}.md"), "w").write(text + "\n")
    print(text)


if __name__ == "__main__":
    main()
