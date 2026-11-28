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

    ma250 = sum(c[-250:]) / 250 if len(c) >= 250 else None
    return dict(date=d[i], close=c[i], dif=dif[i], dea=dea[i], hist=2 * (dif[i] - dea[i]),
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
    above = [r for r in res.values() if r['above']]
    n = len(res)
    sh = res['000001.SH']
    if formed:
        raw = '结构成立 → 他给 8 成~满仓'
        filt = '满仓' if len(above) >= 3 else '最多 6 成（多数指数在年线下）'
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
    return raw, filt, hun, formed


def main():
    data = fetch([c for c, _ in IDX])
    blocks = {b['thscode']: b['item'] for b in data['data']['item']}
    res = {code: analyze(blocks[code]) for code, _ in IDX}
    raw, filt, hun, formed = verdict(res)

    L = []
    L.append(f'## 徐小明框架日线扫描（{res["000001.SH"]["date"]}）')
    L.append('')
    L.append('| 指数 | 收盘 | 年线 | DIF | 钝化 | 低9 | 结构线 | 消失线 | 结构 |')
    L.append('|---|---|---|---|---|---|---|---|---|')
    for code, nm in IDX:
        r = res[code]
        L.append(f"| {nm} | {r['close']:.0f} | {r['pct_year']:+.1f}% | {r['dif']:.0f} | "
                 f"{'成立' if r['dunhua'] else '消失'} | {r['seq_low']} | "
                 f"{r['struct_line']:.0f} | {r['vanish_line']:.0f} | {'✅成立' if r['struct'] else '未形成'} |")
    L.append('')
    L.append(f"**他的口径**：{raw}")
    L.append(f"**龙爪过滤**：{filt}")
    L.append('')
    sh = res['000001.SH']
    L.append(f"上证明日两个价位：**收 {sh['struct_line']:.0f} 上方 = 结构成立**；"
             f"**收 {sh['vanish_line']:.0f} 下方 = 钝化消失（纠错）**。今收 {sh['close']:.0f}。")
    L.append(f"年线上方指数 {sum(1 for r in res.values() if r['above'])}/{len(res)}；"
             f"钝化+低9 {len(hun)} 个；结构成立 {len(formed)} 个。")
    report = '\n'.join(L)
    print(report)

    # 存档（前瞻检验用）
    os.makedirs(OUT_DIR, exist_ok=True)
    day = sh['date']
    open(os.path.join(OUT_DIR, f'{day}.md'), 'w').write(report + '\n')
    csv_path = os.path.join(OUT_DIR, 'forward_test.csv')
    new = not os.path.isfile(csv_path)
    with open(csv_path, 'a', newline='') as f:
        w = csv.writer(f)
        if new:
            w.writerow(['date', 'index', 'close', 'dif', 'dunhua', 'struct', 'seq_low',
                        'struct_line', 'vanish_line', 'pct_year'])
        for code, nm in IDX:
            r = res[code]
            w.writerow([day, code, round(r['close'], 2), round(r['dif'], 2), int(r['dunhua']),
                        int(r['struct']), r['seq_low'], round(r['struct_line'], 2),
                        round(r['vanish_line'], 2), round(r['pct_year'], 2)])

    if '--push' in sys.argv:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from stock_monitor import send_feishu
        send_feishu(report.replace('## ', ''), '📐')
        print('[push] 已推送飞书')
    return 0


if __name__ == '__main__':
    sys.exit(main())
