#!/usr/bin/env python3
"""每日刷新候选池的均线门槛（MA gate）。

为什么不在 5 分钟监控里算 MA：
  日线均线盘中不变，每 5 分钟拉一次 K 线纯浪费，还会被盘中插针带偏。
  正确做法：收盘后算一次，把 MA 值写成价格阈值 confirm_above，
  盘中监控只做「现价 vs 阈值」比较，零额外请求。

用法：
  python3 refresh_ma_levels.py            # 刷新所有带 ma_gate 的候选
  python3 refresh_ma_levels.py --dry      # 只打印不写
  python3 refresh_ma_levels.py --code 159865
"""
import argparse
import datetime
import json
import os
import sys
import urllib.request

import yaml

WATCHED = os.path.expanduser('~/.hermes/stock-portfolio/monitor_watched.yaml')


def fetch_daily(code, market, n=320):
    prefix = 'sh' if market == 'sh' else 'sz'
    url = (f'https://web.ifzq.gtimg.cn/appstock/app/fqkline/get'
           f'?param={prefix}{code},day,,,{n},qfq')
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
    with urllib.request.urlopen(req, timeout=15) as r:
        d = json.loads(r.read().decode('utf-8'))
    node = d['data'][f'{prefix}{code}']
    rows = node.get('qfqday') or node.get('day') or []
    # 腾讯 day bar: [date, open, close, high, low, volume]
    return [(r[0], float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])) for r in rows]


def ma(closes, n):
    if len(closes) < n:
        return None
    return sum(closes[-n:]) / n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dry', action='store_true')
    ap.add_argument('--code')
    args = ap.parse_args()

    with open(WATCHED) as f:
        doc = yaml.safe_load(f)
    items = doc.get('watched') or []
    today = datetime.date.today().isoformat()
    changed = 0

    for it in items:
        code = str(it.get('code'))
        if args.code and code != args.code:
            continue
        # 2026-12-10：降级观察的条目（watch_only）不再刷新均线锚。
        # 降级时 park_params 是「降级那一刻」的接货区快照，若均线继续改写
        # entry_max，快照会与实际接货区脱节，降级记录失去意义。
        # 例：002017 东信和平降级时 entry_max=13.084（MA60 快照），
        # 若继续跟随 MA60 每日变动，parked_params 就对不上真实锚点。
        if str(it.get('status', '')).startswith('watch_only') and not args.code:
            print(f"[SKIP] {code} {it.get('name')} 降级观察，不刷新均线锚")
            continue
        gate = it.get('ma_gate')
        if not gate:
            continue
        market = it.get('market', 'sh')
        try:
            rows = fetch_daily(code, market)
        except Exception as e:
            print(f'[ERR] {code} 拉取失败: {e}')
            continue
        # 当日 bar 只用于展示；均线一律用「已收盘」的日线（今日若未收盘则剔除）
        rows = [r for r in rows if r[0] < today] or rows
        closes = [r[2] for r in rows]
        snap = {}
        for n in (5, 10, 20, 30, 60):
            v = ma(closes, n)
            if v is not None:
                snap[f'ma{n}'] = round(v, 4)
        if not snap:
            print(f'[ERR] {code} 日线不足')
            continue
        ref = gate.get('ma', 60)
        ref_val = snap.get(f'ma{ref}')
        if ref_val is None:
            print(f'[ERR] {code} 缺 MA{ref}')
            continue
        mode = gate.get('mode', 'above')
        if gate.get('entry_max_from'):
            # B 方案：entry_max 直接跟随均线（reversal 型「站上 MAxx 接回」），
            # 每日收盘后把触发位挪到均线上，不用手工改数。
            it['entry_max'] = round(ref_val, 3)
        else:
            it['confirm_above'] = ref_val if mode == 'above' else gate.get('level')
        # 拐头判断：MA5>MA10>MA20 且 MA20 较 5 日前抬升
        ma5, ma10, ma20 = snap.get('ma5'), snap.get('ma10'), snap.get('ma20')
        ma20_prev = sum(closes[-25:-5]) / 20 if len(closes) >= 25 else None
        turning = bool(ma5 and ma10 and ma20 and ma20_prev and ma5 > ma10 > ma20 and ma20 > ma20_prev)
        it['ma_snapshot'] = dict(date=rows[-1][0], close=closes[-1], **snap,
                                 turning_up=turning, ref=f'ma{ref}')
        print(f"[{'DRY' if args.dry else 'OK '}] {code} {it.get('name')} 收盘{closes[-1]:g} "
              f"MA5 {ma5} MA10 {ma10} MA20 {ma20} MA60 {snap.get('ma60')} "
              f"| 门槛 MA{ref}={ref_val} 拐头={turning}")
        changed += 1

    if args.dry:
        print(f'（dry-run，未写入；命中 {changed} 只）')
        return 0
    if changed:
        with open(WATCHED, 'w') as f:
            yaml.safe_dump(doc, f, allow_unicode=True, sort_keys=False, width=200)
        print(f'✅ 已写回 {WATCHED}（{changed} 只）')
    else:
        print('无需刷新')
    return 0


if __name__ == '__main__':
    sys.exit(main())
