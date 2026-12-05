#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""情绪周期温度计 —— 把「冰点/发酵/高潮/分歧/退潮」变成可算的数

数据源：hithink-finance CLI（special limit-up-statistics / limit-up-pool / limit-down-pool）
       + 腾讯快照（算昨日涨停股今日溢价）
零手工：一条命令出当日情绪状态 + 五项领先指标。

用法：
  python3 sentiment_cycle.py                # 今天
  python3 sentiment_cycle.py --date 2026-11-27
  python3 sentiment_cycle.py --json

指标口径（与 references/sentiment-stock-rules.md §二·六 对应）：
  ① 涨停家数 / 跌停家数 / 封板率（=1−炸板率）
  ② 最高连板高度（空间板）
  ③ 2进3 晋级率（梯队接力强度）
  ④ 昨日涨停股今日红盘率 & 平均溢价  ← 最直接的赚钱效应
  ⑤ 全市场成交额（存量/增量）
"""
import argparse
import datetime as dt
import json
import subprocess
import sys
import time
import urllib.request

TZ = dt.timezone(dt.timedelta(hours=8))


def cli(args, timeout=90):
    p = subprocess.run(['hithink-finance'] + args, capture_output=True, text=True, timeout=timeout)
    return p.stdout


def jload(path):
    return json.loads(open(path, encoding='utf-8').read(), strict=False)


def day_ms(d: dt.date) -> int:
    return int(dt.datetime(d.year, d.month, d.day, tzinfo=TZ).timestamp() * 1000)


def stats(date_str=None):
    args = ['special', 'limit-up-statistics', '--output', '/tmp/_sc_stats.json']
    if date_str:
        args += ['--date', date_str]
    cli(args)
    d = jload('/tmp/_sc_stats.json')
    return d['data']


def limit_down_count():
    cli(['special', 'limit-down-pool', '--size', '200', '--output', '/tmp/_sc_ld.json'])
    return jload('/tmp/_sc_ld.json')['meta'].get('count', 0)


def pool(d: dt.date, size=200, max_pages=6):
    """取当日全部涨停股（分页拉完）。单页只有 200 条且默认按价格排序，
    只取一页会得到「高价股」偏样本——2026-11-27 实测全量 423 只、单页 200 只。"""
    out, seen = [], set()
    for pg in range(1, max_pages + 1):
        cli(['special', 'limit-up-pool', '--date-ms', str(day_ms(d)), '--size', str(size),
             '--page', str(pg), '--output', '/tmp/_sc_pool.json'])
        items = jload('/tmp/_sc_pool.json')['data']['item']
        for x in items:
            if x['ticker'] not in seen:
                seen.add(x['ticker'])
                out.append(x)
        if len(items) < size:
            break
    return out


def quotes(codes):
    out = {}
    for i in range(0, len(codes), 50):
        batch = codes[i:i + 50]
        q = ','.join(('sh' if c.startswith(('6', '5', '9')) else 'sz') + c for c in batch)
        try:
            raw = urllib.request.urlopen(
                urllib.request.Request(f'https://qt.gtimg.cn/q={q}',
                                       headers={'User-Agent': 'Mozilla/5.0'}), timeout=20
            ).read().decode('gbk', 'ignore')
        except Exception:
            continue
        for line in raw.split(';'):
            f = line.split('~')
            if len(f) < 40:
                continue
            try:
                out[f[2]] = float(f[32])
            except ValueError:
                pass
        time.sleep(1.2)
    return out


def prev_trade_day(d: dt.date) -> dt.date:
    x = d - dt.timedelta(days=1)
    while x.weekday() >= 5:
        x -= dt.timedelta(days=1)
    return x


def classify(m):
    up, prem, seal, promo, height = m['limit_up'], m['premium'], m['seal_rate'], m['promo2_3'], m['height']
    if up < 40 and prem < 0:
        return '冰点', '空仓或只做首板试错，单笔 ≤0.3%'
    if prem < -1 or (seal < 0.5 and up < 60):
        return '退潮', '不开新仓；持仓遇高开即走'
    if up > 120 and height >= 5 and prem > 2:
        return '高潮', '不新开；持仓分批止盈，次日开盘处理'
    if seal < 0.65 or (promo is not None and promo < 0.25 and up > 60):
        return '分歧', '只做龙头首板，回避中位股；仓位减半' 
    if up >= 60 and prem > 0.5:
        return '发酵/主升', '可做首板与 2 板，次日开盘处理'
    return '中性', '只做首板，仓位 ≤0.5%'


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--date')
    ap.add_argument('--json', action='store_true')
    a = ap.parse_args()
    d = dt.date.fromisoformat(a.date) if a.date else dt.datetime.now(TZ).date()

    s = stats(a.date)
    trade_date = s.get('trade_date') or str(d)
    boards = {b['board_level']: b for b in s.get('page_boards', [])}
    exact = s.get('exact_boards') or []
    height = max([b['board_num'] for b in exact], default=0)
    m = {
        'date': trade_date,
        'limit_up': s.get('limit_up_stock_count', 0),
        'touched': s.get('touched_limit_up_stock_count', 0),
        'open_count': s.get('open_stock_count', 0),
        'seal_rate': round(float(s.get('seal_rate') or 0), 4),
        'height': height,
        'promo2_3': (boards.get('two') or {}).get('promotion_rate'),
        'promo3_4': (boards.get('three') or {}).get('promotion_rate'),
        'limit_down': limit_down_count() if not a.date else None,
    }
    # 昨日涨停今日溢价
    p = pool(prev_trade_day(dt.date.fromisoformat(trade_date)))
    codes = [x['ticker'] for x in p]
    qs = quotes(codes)
    vals = [v for v in qs.values() if v is not None]
    m['yday_pool'] = len(codes)
    m['yday_quoted'] = len(vals)
    m['red_rate'] = round(sum(1 for v in vals if v > 0) / len(vals), 4) if vals else None
    m['premium'] = round(sum(vals) / len(vals), 2) if vals else None
    m['premium_median'] = round(sorted(vals)[len(vals) // 2], 2) if vals else None

    state, advice = classify({**m, 'premium': m['premium'] if m['premium'] is not None else 0})
    m['state'] = state
    m['advice'] = advice

    if a.json:
        print(json.dumps(m, ensure_ascii=False, indent=2))
        return 0

    print(f"情绪周期温度计  {m['date']}  →  【{state}】")
    print(f"  涨停 {m['limit_up']} 家（触板 {m['touched']}，开板 {m['open_count']}）  跌停 {m['limit_down'] if m['limit_down'] is not None else '—'}")
    print(f"  封板率 {m['seal_rate']*100:.1f}%  →  炸板率 {(1-m['seal_rate'])*100:.1f}%")
    print(f"  最高连板 {m['height']} 板   2进3 {('%.0f%%' % (m['promo2_3']*100)) if m['promo2_3'] is not None else '—'}"
          f"   3进4 {('%.0f%%' % (m['promo3_4']*100)) if m['promo3_4'] is not None else '—'}")
    print(f"  昨日涨停 {m['yday_pool']} 只 → 今日红盘率 {('%.0f%%' % (m['red_rate']*100)) if m['red_rate'] is not None else '—'}"
          f"  平均溢价 {m['premium'] if m['premium'] is not None else '—'}%  中位 {m['premium_median'] if m['premium_median'] is not None else '—'}%")
    print(f"  动作：{advice}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
