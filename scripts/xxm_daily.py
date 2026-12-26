#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""徐小明框架 · 日线量化扫描（龙爪实现）

口径来源：2026-11-25 收评视频。当日他给出「钝化消失 3437 / 结构形成 3529」，
本脚本用同一套 EMA 反解得到 3439 / 3521，误差 2–8 点 → 口径校准通过。

核心定义（与他的说法一一对应）
  钝化  = 价格创阶段新低，但 DIF 没有跌破前一轮低点的 DIF（DIF 未创新低）
  结构  = 钝化后 DIF 首次上拐（dif[t] > dif[t-1]）
  消失  = DIF 跌破前一轮 DIF 低点 → 该钝化作废，纠错触发
  序列  = 连续 N 根「收盘 < 4 日前收盘」为低 N；有效区间 9~10（他说「八九十」）
  结构线 = 明日 DIF 拐头所需的收盘价；消失线 = 明日 DIF 跌破前低 DIF 所需的收盘价
  两者都是「明日单日」口径，每天重算。

脚本只输出他的框架信号 + 龙爪的年线过滤建议，不做买卖。
"""
import json, os, sys, csv, datetime, subprocess

OUT_DIR = os.path.expanduser('~/.hermes/output/xxm')
IDX = [('000001.SH', '上证'), ('399001.SZ', '深成'), ('399006.SZ', '创业板'),
       ('000905.SH', '中证500'), ('000300.SH', '沪深300'), ('000016.SH', '上证50')]
LOOKBACK = 120          # 钝化参照的 DIF 低点回看窗
CONFIRM_MIN = 3         # 16日规则：至少 N/6 个指数同向才翻档
A12, A26 = 2 / 13, 2 / 27


def ema(x, n):
    k = 2 / (n + 1)
    r = [x[0]]
    for v in x[1:]:
        r.append(v * k + r[-1] * (1 - k))
    return r


def fetch(codes):
    """取 5 年日线（同花顺指数上限 = 近五个自然年）"""
    today = datetime.date.today()
    start = datetime.date(today.year - 5, today.month, today.day) + datetime.timedelta(days=7)
    start_ms = int(datetime.datetime.combine(start, datetime.time()).timestamp() * 1000)
    end_ms = int(datetime.datetime.combine(today, datetime.time(23, 59)).timestamp() * 1000)
    path = os.path.join(OUT_DIR, f'hist_{today:%Y%m%d}.json')
    os.makedirs(OUT_DIR, exist_ok=True)
    if os.path.isfile(path) and os.path.getsize(path) > 10000:
        return json.load(open(path))
    cmd = ['hithink-finance', 'index', 'history-batch', '--thscodes', ','.join(codes),
           '--start-ms', str(start_ms), '--end-ms', str(end_ms),
           '--output', path, '--file-format', 'json']
    r = subprocess.run(cmd, capture_output=True, text=True)
    if not os.path.isfile(path):
        raise RuntimeError(f'取数失败: {r.stdout[:200]} {r.stderr[:200]}')
    return json.load(open(path))


def analyze(rows):
    c = [x['close_price'] for x in rows]
    low = [x['low_price'] for x in rows]
    d = [datetime.datetime.fromtimestamp(x['date_ms'] / 1000).strftime('%Y-%m-%d') for x in rows]
    i = len(c) - 1
    e12, e26 = ema(c, 12), ema(c, 26)
    dif = [a - b for a, b in zip(e12, e26)]
    dea = ema(dif, 9)

    # 序列
    cnt = 0
    for t in range(i, max(i - 30, 4), -1):
        if c[t] < c[t - 4]:
            cnt += 1
        else:
            break
    cnt_hi = 0
    for t in range(i, max(i - 30, 4), -1):
        if c[t] > c[t - 4]:
            cnt_hi += 1
        else:
            break

    # 钝化：今日 DIF 相对前一轮 DIF 低点是否未创新低
    prev_dif_low = min(dif[i - LOOKBACK:i])
    dunhua = dif[i] > prev_dif_low
    struct = dunhua and dif[i] > dif[i - 1]
    vanish = not dunhua

    # 明日阈值反解：dif' = (e12 + a(P-e12)) - (e26 + b(P-e26))
    def price_for_dif(target):
        return (target - (e12[i] - e26[i]) + A12 * e12[i] - A26 * e26[i]) / (A12 - A26)
    turn_line = price_for_dif(dif[i])          # DIF 不跌即拐头 → 结构线
    vanish_line = price_for_dif(prev_dif_low)  # DIF 跌回前低 → 消失线

    # 结构存活状态（对应他的纠错标准「钝化消失」，不是「今天 DIF 是否继续上拐」）：
    #   底部结构 = 价格创阶段新低形成钝化后，DIF 首次上拐的那一天；
    #   结构一旦形成就持续有效，直到 DIF 跌回该结构的钝化参照低点（= 钝化消失 = 纠错）。
    # 起点锚定在价格低点附近的那次上拐（底部结构），不是最近一次任意上拐。
    struct_alive = False
    struct_from = None
    lo_i = min(range(max(i - LOOKBACK, 0), i + 1), key=lambda t: low[t])
    cand = [t for t in range(lo_i, min(i + 1, lo_i + 15))
            if t >= 1 and dif[t] > dif[t - 1]]
    for j in cand:                      # 从最早的底部上拐开始找
        ref = min(dif[j - LOOKBACK:j]) if j >= LOOKBACK else min(dif[:j])
        if min(dif[j:i + 1]) > ref:
            struct_alive, struct_from = True, d[j]
            break

    ma250 = sum(c[-250:]) / 250 if len(c) >= 250 else None

    # ---- 16 个交易日结构生命周期 + 短期趋势（2026-12-22 徐小明视频规则，龙爪操作化）----
    # 他的口径：日线底部结构最多撑 16 个交易日（形成日=第0天，第16天=形成后16个交易日）；
    # 超过 16 天后收盘再破短期趋势 → 转按趋势操作（减 4 成），收盘站回趋势 → 加回。
    # 我们的操作化：短期趋势用 MA20；站回阈值 = 明日收盘 > 近19日均值（= 明日 MA20 自解析）。
    ma20 = sum(c[-20:]) / 20 if len(c) >= 20 else None
    struct_age = i - d.index(struct_from) if struct_from else None
    reentry_line = sum(c[-19:]) / 19 if len(c) >= 19 else None
    below_trend = bool(ma20) and c[i] < ma20
    if struct_alive and struct_age is not None:
        if struct_age <= 16:
            mode = '结构操作'
        else:
            mode = '趋势操作·减4成' if below_trend else '趋势操作·站回 MA20 上'
    else:
        mode = '无结构'
    return dict(date=d[i], close=c[i], dif=dif[i], dea=dea[i], hist=2 * (dif[i] - dea[i]),
                struct_alive=struct_alive, struct_from=struct_from,
                struct_age=struct_age, ma20=ma20, below_trend=below_trend,
                reentry_line=reentry_line, mode=mode, trend_trigger=(mode == '趋势操作·减4成'),
                dif_prev=dif[i - 1], seq_low=cnt, seq_high=cnt_hi, dunhua=dunhua,
                struct=struct, vanish=vanish, struct_line=turn_line, vanish_line=vanish_line,
                ma250=ma250, above=bool(ma250 and c[i] > ma250),
                pct_year=(c[i] / ma250 - 1) * 100 if ma250 else None,
                prev_dif_low=prev_dif_low, prev_date=d[i - 1],
                low120=min(c[i - LOOKBACK:i + 1]))


def verdict(res):
    """他的仓位口径 + 龙爪的年线过滤"""
    hun = [r for r in res.values() if r['dunhua'] and 9 <= r['seq_low'] <= 10]
    formed = [r for r in res.values() if r['struct']]
    alive = [r for r in res.values() if r['struct_alive']]
    above = [r for r in res.values() if r['above']]
    n = len(res)
    sh = res['000001.SH']
    if alive:
        nf = len(alive)
        raw = (f'底部结构仍存活 {nf}/{n} 个指数（纠错标准=日线钝化消失，未触发）'
               f'；其中今日 DIF 继续上拐 {len(formed)} 个')
        filt = '满仓' if len(above) >= 3 else '最多 6 成（多数指数在年线下）'
    elif formed:
        nf = len(formed)
        if nf >= 3:
            raw = f'{nf}/{n} 个指数结构成立（广度足够） → 他给 8 成~满仓'
            filt = '满仓' if len(above) >= 3 else '最多 6 成（多数指数在年线下）'
        else:
            raw = (f'结构仅 {nf}/{n} 个指数成立（广度不足）→ 不得引用「8成~满仓」'
                   f'；他本人的纠错标准是日线钝化消失，按规则持股')
            filt = '最多 6 成（多数指数在年线下）'
    elif len(hun) >= 3:
        raw = f'{len(hun)} 个指数钝化+低9 → 他给满仓（左侧）'
        filt = '最多 4 成观察仓（年线下方，胜率不支持满仓）' if len(above) < 3 else '可按 6-8 成'
    elif hun:
        raw = f'{len(hun)} 个指数钝化+低9（协调性不足）'
        filt = '观望'
    elif any(r['dunhua'] for r in res.values()):
        raw = '钝化中，等序列到位'
        filt = '观望'
    else:
        raw = '钝化消失 / 无信号'
        filt = '防守，不接'

    # 16 日生命周期规则（只加不减档：触发 → 减 4 成）
    # 判定：上证触发 且 ≥3/6 指数同向（2023-01~2026-12 回放 23.1% 交易日；episode 后20日均值 −0.48% vs 基线 +0.32%）
    trig = [r for r in res.values() if r['trend_trigger']]
    sh_r = res['000001.SH']
    sh_hit = sh_r['trend_trigger']
    confirmed = sh_hit and len(trig) >= CONFIRM_MIN
    if trig:
        sh_age = sh_r['struct_age']
        sh_re = sh_r['reentry_line']
        detail = (f'；**16日规则（龙爪操作化，非他原话）**：{len(trig)}/{n} 个指数「结构第 {sh_age} 日（>16）'
                  f'＋收盘破 MA20」→ 转趋势操作')
        if confirmed:
            raw += detail + '，减 4 成'
            filt = (f'减 4 成（= 减去现有持仓的 40%；结构第 {sh_age} 日破 MA20 → 转趋势操作，'
                    f'{len(trig)}/{n} 指数同向）；上证收盘站回 {sh_re:.0f} 上方再加回')
        elif sh_hit:
            raw += detail + f'（仅 {len(trig)}/{n} 同向，未达 {CONFIRM_MIN}/{n} → 只提示不翻档）'
        else:
            raw += detail + f'（上证未触发 → 只提示不翻档）'
    return raw, filt, hun, formed


def main():
    data = fetch([c for c, _ in IDX])
    blocks = {b['thscode']: b['item'] for b in data['data']['item']}
    res = {code: analyze(blocks[code]) for code, _ in IDX}
    raw, filt, hun, formed = verdict(res)

    L = []
    L.append(f'## 徐小明框架日线扫描（{res["000001.SH"]["date"]}）')
    L.append('')
    L.append('| 指数 | 收盘 | 年线 | DIF | 钝化 | 序列计数 | 结构线(明日) | 消失线(明日) | 今日DIF上拐 | 结构存活 | 年龄 | 20日线 |')
    L.append('|---|---|---|---|---|---|---|---|---|---|---|---|')
    for code, nm in IDX:
        r = res[code]
        L.append(f"| {nm} | {r['close']:.0f} | {r['pct_year']:+.1f}% | {r['dif']:.0f} | "
                 f"{'成立' if r['dunhua'] else '消失'} | {r['seq_low']} | "
                 f"{r['struct_line']:.0f} | {r['vanish_line']:.0f} | {'✅' if r['struct'] else '—'} "
                 f"| {'✅' if r['struct_alive'] else '—'} ({r['struct_from'] or '—'}) "
                 f"| {r['struct_age'] if r['struct_age'] is not None else '—'} "
                 f"| {r['ma20']:.0f}{'⬇破' if r['below_trend'] else '⬆上'} |")
    L.append('> 序列计数 = 连续「收盘 < 4日前收盘」的天数（非「已低9」）；'
             '结构线/消失线均为**明日单日**口径，每天重算，非固定关口；'
             '年龄 = 距结构形成日的交易日（形成日=0），超过 16 日且收盘破 20 日线 → 转趋势操作（减 4 成）。')
    L.append('')
    L.append(f"**他的口径**：{raw}")
    L.append(f"**龙爪过滤**：{filt}")
    _sh = res['000001.SH']
    _trig = [f'{nm}第{res[code]["struct_age"]}日' for code, nm in IDX if res[code]['trend_trigger']]
    L.append(f"**16日规则（龙爪版）**：上证 {_sh['mode']}（结构第 {_sh['struct_age']} 交易日，"
             f"MA20 {_sh['ma20']:.0f}，今收 {_sh['close']:.0f} "
             f"{'破位' if _sh['below_trend'] else '在其上'}）；"
             f"触发 {len(_trig)}/{len(res)}：{'、'.join(_trig) or '无'}；"
             f"加回线（明日上证收盘 > 此值即站回 MA20）**{_sh['reentry_line']:.0f}**")
    L.append('')
    sh = res['000001.SH']
    L.append(f"上证明日两个价位：**收 {sh['struct_line']:.0f} 上方 = 结构成立**；"
             f"**收 {sh['vanish_line']:.0f} 下方 = 钝化消失（纠错）**。今收 {sh['close']:.0f}。")
    L.append(f"年线上方指数 {sum(1 for r in res.values() if r['above'])}/{len(res)}；"
             f"钝化+低9 {len(hun)} 个；今日 DIF 上拐 {len(formed)} 个；"
             f"底部结构存活 {sum(1 for r in res.values() if r['struct_alive'])}/{len(res)} 个。")
    report = '\n'.join(L)
    print(report)

    # 存档（前瞻检验用）
    os.makedirs(OUT_DIR, exist_ok=True)
    day = sh['date']
    open(os.path.join(OUT_DIR, f'{day}.md'), 'w').write(report + '\n')
    csv_path = os.path.join(OUT_DIR, 'forward_test.csv')
    HDR = ['date', 'index', 'close', 'dif', 'dunhua', 'struct', 'seq_low',
           'struct_line', 'vanish_line', 'pct_year', 'struct_alive',
           'struct_age', 'ma20', 'trend_trigger']
    new_rows = []
    for code, nm in IDX:
        r = res[code]
        new_rows.append([day, code, round(r['close'], 2), round(r['dif'], 2), int(r['dunhua']),
                         int(r['struct']), r['seq_low'], round(r['struct_line'], 2),
                         round(r['vanish_line'], 2), round(r['pct_year'], 2),
                         int(r['struct_alive']),
                         r['struct_age'] if r['struct_age'] is not None else '',
                         round(r['ma20'], 2) if r['ma20'] else '', int(r['trend_trigger'])])
    # 重跑同一天不得产生重复行：读回旧表 → 丢掉同 (date,index) → 合并写回
    old_rows = []
    if os.path.isfile(csv_path):
        with open(csv_path, newline='') as f:
            rd = csv.reader(f)
            next(rd, None)          # 跳过表头
            for row in rd:
                if not row or len(row) < 2:
                    continue
                row = row[:len(HDR)]
                while len(row) < len(HDR):
                    row.append('')  # 老行缺列（如新增 struct_alive）→ 补空
                old_rows.append(row)
    keep = [r for r in old_rows if not (r[0] == day and r[1] in {c for c, _ in IDX})]
    merged = keep + new_rows
    # 全表按 (date,index) 去重：同一键多次写入只保留最后一次
    dedup = {}
    for r in merged:
        dedup[(r[0], r[1])] = r
    merged = sorted(dedup.values(), key=lambda r: (r[0], r[1]))
    with open(csv_path, 'w', newline='') as f:
        w = csv.writer(f)
        w.writerow(HDR)
        w.writerows(merged)

    if '--push' in sys.argv:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from stock_monitor import send_feishu
        send_feishu(report.replace('## ', ''), '📐')
        print('[push] 已推送飞书')
    return 0


if __name__ == '__main__':
    sys.exit(main())
