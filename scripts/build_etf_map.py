#!/usr/bin/env python3
"""构建/刷新 主线 → ETF 映射表。

数据全部来自同花顺：fund profile（名称、规模）+ fund snapshot（价格、成交额）。
不做主观估值，只按「规模 + 成交额」分级：
  core  = 成交额 ≥ 2 亿（能承接 4 万本金，冲击成本可忽略）
  mid   = 0.5–2 亿（可用，注意滑点）
  drop  = < 0.5 亿（不写入映射表）

用法：python3 build_etf_map.py
产出：~/.hermes/stock-portfolio/etf_map.yaml
"""
import json
import os
import subprocess
import sys
import time

OUT = os.path.expanduser("~/.hermes/stock-portfolio/etf_map.yaml")

# theme -> (aliases, [codes])；aliases 用于匹配 L3/L2 的板块名
THEMES = {
    "半导体": (["芯片", "集成电路", "半导体设备", "国产替代"], ["512480", "159995", "512760", "588200", "159516"]),
    "人工智能": (["AI", "算力", "大模型"], ["159819", "515070"]),
    "云计算": (["算力租赁", "东数西算", "IDC", "数据中心", "云服务"], ["516510", "159890"]),
    "通信": (["5G", "光模块", "CPO", "光通信", "通信设备"], ["515880", "515050"]),
    "游戏传媒": (["游戏", "传媒", "影视", "短剧"], ["516010", "159869", "512980"]),
    "机器人": (["人形机器人", "减速器", "自动化"], ["159530", "562500"]),
    "军工": (["国防", "航空", "航天"], ["512660", "512710"]),
    "稀土": (["稀土永磁", "小金属"], ["516150"]),
    "证券": (["券商", "非银金融"], ["512880", "512000"]),
    "医药": (["创新药", "生物医药", "医疗器械"], ["159992", "512010"]),
    "黄金": (["贵金属", "避险"], ["518880"]),
    "红利": (["高股息", "价值"], ["510880"]),
    "新能源车": (["锂电", "电池", "汽车"], ["515030", "159755"]),
    "光伏": (["太阳能", "新能源"], ["515790"]),
    "煤炭": (["能源", "动力煤"], ["515220"]),
    "有色": (["铜", "铝", "工业金属"], ["512400"]),
    "银行": (["大金融"], ["512800"]),
    "消费": (["食品饮料", "白酒", "大消费"], ["159928", "512690"]),
    "农业": (["养殖", "猪", "种业"], ["159865"]),
    "港股科技": (["恒生科技", "中概互联", "港股"], ["513580", "513050"]),
    "纳指": (["美股", "纳斯达克"], ["513100"]),
    "宽基": (["创业板", "沪深300", "大盘"], ["159915", "510300"]),
}

# 近似映射：板块没有精确 ETF 时，用最接近的宽口径 ETF 作「参考暴露」，报告里必须标「近似」
FALLBACKS = {
    "元件": ("半导体", "PCB/覆铜板无纯 ETF，半导体是最接近的电子链暴露，非跟踪关系"),
    "PCB": ("半导体", "同上"),
    "覆铜板": ("半导体", "同上"),
    "消费电子": ("半导体", "消费电子 ETF 多已并入半导体口径"),
    "华为昇腾": ("人工智能", "昇腾无纯 ETF，AI ETF 含部分算力硬件权重"),
    "华为欧拉": ("人工智能", "欧拉/信创无纯 ETF，AI ETF 近似"),
    "信创": ("人工智能", "信创 ETF 规模小且多已更名，用 AI 近似"),
    "IT服务": ("人工智能", "IT 服务无纯 ETF，AI 近似"),
    "算力租赁": ("云计算", "算力租赁无纯 ETF，云计算 ETF 含 IDC 权重"),
    "CPO": ("通信", "CPO/光模块无纯 ETF，通信 ETF 含光模块权重"),
    "光模块": ("通信", "同上"),
}


def suf(c):
    return c + (".SH" if c[0] in "56" else ".SZ")


def run(cmd):
    p = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=60)
    try:
        return json.loads(p.stdout)
    except Exception:
        return None


def main():
    rows = {}
    for theme, (aliases, codes) in THEMES.items():
        for c in codes:
            ths = suf(c)
            if ths in rows:
                rows[ths]["themes"].append(theme)
                continue
            prof = run(f"hithink-finance fund profile --thscode {ths} --format json")
            if not prof or not prof.get("ok"):
                print(f"  {ths} profile 失败，跳过", file=sys.stderr)
                continue
            it = prof["data"]["item"]
            it = it[0] if isinstance(it, list) else it
            rows[ths] = {
                "code": ths, "ticker": c,
                "name": it.get("fund_name") or "",
                "scale_yi": round((it.get("fund_scale") or 0) / 1e8, 2),
                "themes": [theme], "aliases": list(aliases),
            }
            time.sleep(0.1)

    # 行情：成交额决定 tier
    codes = list(rows)
    snap = {}
    for i in range(0, len(codes), 50):
        d = run("hithink-finance fund snapshot --thscode {} --format json".format(",".join(codes[i:i + 50])))
        for it in (d or {}).get("data", {}).get("item", []) or []:
            snap[it["thscode"]] = it

    lines = ["# 主线 → ETF 映射表（自动生成，勿手改）",
             "# 刷新：python3 ~/.hermes/scripts/build_etf_map.py",
             "# tier: core=成交额≥2亿 / mid=0.5-2亿；<0.5亿已剔除",
             f"updated: '{time.strftime('%Y-%m-%d')}'",
             "themes:"]
    kept = 0
    for theme, (aliases, _) in THEMES.items():
        items = [r for r in rows.values() if theme in r["themes"]]
        if not items:
            continue
        lines.append(f"- theme: {theme}")
        lines.append(f"  aliases: [{', '.join(aliases)}]")
        lines.append("  etfs:")
        for r in sorted(items, key=lambda x: -(snap.get(x["code"], {}).get("turnover") or 0)):
            s = snap.get(r["code"], {})
            to_yi = round((s.get("turnover") or 0) / 1e8, 2)
            if to_yi < 0.5:
                continue
            tier = "core" if to_yi >= 2 else "mid"
            kept += 1
            lines.append(f"  - code: '{r['code']}'")
            lines.append(f"    name: {r['name']}")
            lines.append(f"    scale_yi: {r['scale_yi']}")
            lines.append(f"    turnover_yi: {to_yi}")
            lines.append(f"    price: {s.get('last_price')}")
            lines.append(f"    chg_pct: {round(s.get('price_change_ratio_pct') or 0, 2)}")
            lines.append(f"    tier: {tier}")
    lines.append("")
    lines.append("# 近似映射：板块无精确 ETF 时用宽口径 ETF 参考（报告里标「近似」）")
    lines.append("fallbacks:")
    for kw, (theme, note) in FALLBACKS.items():
        lines.append(f"- keyword: {kw}")
        lines.append(f"  theme: {theme}")
        lines.append(f"  note: {note}")
    open(OUT, "w").write("\n".join(lines) + "\n")
    print(f"写入 {OUT}：{len(THEMES)} 个主题 / {kept} 只 ETF")
    dropped = len(rows) - kept
    if dropped:
        print(f"因成交额 <0.5 亿剔除 {dropped} 只", file=sys.stderr)


if __name__ == "__main__":
    main()
