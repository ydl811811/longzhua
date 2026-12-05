#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""情绪票（游资票）判据检查器 —— 2026-11-30 定稿

为什么存在：002144 宏达高科两次判错（11/25 三连板、11/30 炸板反包），
根因是用日线结构（MA/ATR/距年线）判游资票，那套框架对「封单+换手+题材接力」没有 edge。
本脚本把 references/sentiment-stock-rules.md 的判据变成可执行输出：
  阶段（连板数）/ 封单比 / 开板情况 / 换手 / 当日振幅 / 次日三情景。

用法：
  python3 sentiment_check.py 002144
  python3 sentiment_check.py 002144 --json

数据源：腾讯 qt.gtimg.cn 快照 + web.ifzq.gtimg.cn 前复权日 K（零 CLI 依赖）。
口径说明：
  - 封单额 = 买一量(手) × 100 × 涨停价（封板时买一即封单；未封板时无意义）
  - 开板：当日最低 < 涨停价 且 现价 = 涨停价 → 当日至少开过一次板
  - 连板数：从最近一根 K 线往前数，收盘涨幅 ≥ 板幅 × 0.98 的连续天数（板幅：主板 10%，创业板/科创板 20%）
"""
import json
import sys
import urllib.request

UA = {'User-Agent': 'Mozilla/5.0'}


def _get(url: str):
    req = urllib.request.Request(url, headers=UA)
    return urllib.request.urlopen(req, timeout=20).read()


def quote(code: str) -> dict:
    prefix = 'sh' if code[0] in '56' else 'sz'
    raw = _get(f'https://qt.gtimg.cn/q={prefix}{code}').decode('gbk', 'ignore')
    f = raw.split('~')
    if len(f) < 50:
        raise RuntimeError(f'行情字段不足: {len(f)}')

    def num(i, default=0.0):
        try:
            return float(f[i])
        except (ValueError, IndexError):
            return default

    return {
        'name': f[1], 'code': f[2], 'price': num(3), 'prev': num(4), 'open': num(5),
        'high': num(33), 'low': num(34), 'chg_pct': num(32),
        'amount_wan': num(37), 'turnover': num(38), 'vol_ratio': num(49),
        'limit_up': num(47), 'buy1_vol': num(10), 'sell1': num(20),
    }


def daily(code: str, n: int = 30) -> list:
    prefix = 'sh' if code[0] in '56' else 'sz'
    d = json.loads(_get(
        f'https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={prefix}{code},day,,,{n},qfq').decode())
    node = d['data'][f'{prefix}{code}']
    return node.get('qfqday') or node.get('day') or []


def board_pct(code: str) -> float:
    return 20.0 if code[:3] in ('300', '301', '688', '689') else 10.0


def limit_streak(rows: list, bpct: float, today: str = '') -> tuple:
    """返回 (连板数, 今日是否涨停)。

    今日未收盘时，最后一根 bar 的涨跌会随盘中价格变化，直接计入会把「3 连板后今天
    +8.5%」算成 0 连板（2026-11-30 002144 实测）。所以：已收盘 bar 单独数，今日单独判。
    """
    closed = rows
    today_bar = None
    if rows and str(rows[-1][0])[:10] == today:
        closed, today_bar = rows[:-1], rows[-1]
    streak = 0
    for i in range(len(closed) - 1, 0, -1):
        try:
            chg = (float(closed[i][2]) / float(closed[i - 1][2]) - 1) * 100
        except (ValueError, ZeroDivisionError):
            break
        if chg >= bpct * 0.98:
            streak += 1
        else:
            break
    today_limit = False
    if today_bar is not None and len(closed) >= 1:
        try:
            chg_t = (float(today_bar[2]) / float(closed[-1][2]) - 1) * 100
            today_limit = chg_t >= bpct * 0.98
        except (ValueError, ZeroDivisionError):
            pass
    return streak + (1 if today_limit else 0), today_limit


def check(code: str) -> dict:
    q = quote(code)
    rows = daily(code)
    bpct = board_pct(code)
    import datetime
    streak, today_limit = limit_streak(rows, bpct, datetime.date.today().isoformat())
    lim = q['limit_up']
    sealed = lim > 0 and abs(q['price'] - lim) < 1e-6
    opened = sealed and q['low'] < lim - 1e-6
    seal_money = q['buy1_vol'] * 100 * lim if sealed else 0.0
    amount = q['amount_wan'] * 10000
    seal_ratio = (seal_money / amount * 100) if (sealed and amount > 0) else None

    # 阶段
    if streak <= 0:
        stage = '未连板'
    elif streak == 1:
        stage = '首板'
    elif streak <= 3:
        stage = f'{streak}连板'
    else:
        stage = f'{streak}连板(≥4板只减不加)'
    if streak > 0 and not today_limit:
        stage += '（今日未涨停）'

    # 封单质量
    if not sealed:
        seal_grade = '未封板/炸板'
    elif seal_ratio is None:
        seal_grade = '未知'
    elif seal_ratio >= 30:
        seal_grade = '强(≥30%)'
    elif seal_ratio >= 10:
        seal_grade = '中(10-30%)'
    else:
        seal_grade = '弱(<10%，次日大概率低开)'

    # 换手（同一数值在封板/未封板下含义相反：封板缩量=惜售，未封板缩量=无承接）
    to = q['turnover']
    if to > 30:
        turn_grade = '派发风险(>30%)'
    elif to >= 15:
        turn_grade = '分歧换手(15-30%，可接受)'
    elif to >= 5:
        turn_grade = '健康(5-15%)'
    else:
        turn_grade = '缩量封板(惜售，强)' if sealed else '缩量(<5%，无承接)'

    # 结论
    if not sealed:
        verdict = '不参与：当前未封板'
        plan = '等重新封板再看；炸板后反包封板属加分项，但要等封板确认'
    elif streak >= 4:
        verdict = '不新开：≥4 板只减不加'
        plan = '持有者按移动止损走；空仓不追'
    elif seal_ratio is not None and seal_ratio < 10:
        verdict = '不参与：封单比 <10%'
        plan = '次日大概率低开，放弃'
    else:
        verdict = '可观察，等次日开盘三情景'
        plan = ('① 高开 0-3% 且回踩不破今日平台/均价 → 接，止损放今日低点下方；'
                '② 一字或高开 >5% → 放弃；③ 低开破今日低点 → 板失败不碰')

    return {
        'code': code, 'name': q['name'], 'price': q['price'], 'chg_pct': q['chg_pct'],
        'limit_up': lim, 'sealed': sealed, 'opened_today': opened,
        'streak': streak, 'stage': stage,
        'seal_money_wan': round(seal_money / 10000, 1), 'seal_ratio_pct': None if seal_ratio is None else round(seal_ratio, 1),
        'seal_grade': seal_grade, 'turnover_pct': to, 'turn_grade': turn_grade,
        'amount_yi': round(amount / 1e8, 2), 'vol_ratio': q['vol_ratio'],
        'high': q['high'], 'low': q['low'], 'verdict': verdict, 'next_day_plan': plan,
        'note': '情绪票判据 v2：不用 MA/ATR/距年线下结论；澄清公告只折价持续性，不否决',
    }


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith('--')]
    if not args:
        print('用法: python3 sentiment_check.py <6位代码> [--json]')
        return 2
    code = args[0].strip()
    try:
        r = check(code)
    except Exception as e:
        print(f'[ERR] {code} 取数失败: {type(e).__name__}: {e}')
        return 1
    if '--json' in sys.argv:
        print(json.dumps(r, ensure_ascii=False, indent=2))
        return 0
    print(f"{r['name']}({r['code']})  {r['price']:.2f} ({r['chg_pct']:+.2f}%)  涨停价 {r['limit_up']:.2f}")
    print(f"  阶段     {r['stage']}")
    print(f"  封板     {'已封' if r['sealed'] else '未封/炸板'}{'（今日开过板）' if r['opened_today'] else ''}  封单 {r['seal_money_wan']} 万"
          f"  封单比 {r['seal_ratio_pct'] if r['seal_ratio_pct'] is not None else '—'}%  → {r['seal_grade']}")
    print(f"  换手     {r['turnover_pct']:.2f}%  → {r['turn_grade']}   成交 {r['amount_yi']} 亿  量比 {r['vol_ratio']:.2f}")
    print(f"  今日     H {r['high']:.2f} / L {r['low']:.2f}")
    print(f"  结论     {r['verdict']}")
    print(f"  次日     {r['next_day_plan']}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
