#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""同花顺 Financial-API 盘中取数探针
每次调用采集：本地时刻 / API timestamp / last / volume / turnover
对照源：腾讯 qt.gtimg.cn（独立第三方，用来判断"是真实时还是冻结快照"）

用法: python3 ths_intraday_probe.py [标签]
输出: 追加到 ths_intraday_probe.csv，同时打印一行摘要
"""
import csv
import json
import os
import subprocess
import sys
import time
import urllib.request
from datetime import datetime

OUT = os.path.expanduser('~/.hermes/cache/scratch/ths_intraday_probe.csv')
FIELDS = ['ts', 'label', 'kind', 'code', 'api_ts', 'api_ts_dt', 'lag_s',
          'last', 'prev', 'chg_pct', 'vol', 'turnover', 'tx_price', 'tx_diff']

A_CODES = ['603386.SH', '301348.SZ', '300852.SZ', '002407.SZ', '000536.SZ', '001358.SZ']
ETF_CODES = ['159928.SZ']
IDX_CODES = ['000001.SH']

# crontab 的 PATH 只有 /usr/bin:/bin，裸名找不到 CLI，必须绝对路径
CLI = '/home/yu/.local/bin/hithink-finance'


def run_cli(args, timeout=30):
    t0 = time.time()
    try:
        p = subprocess.run([CLI] + args + ['--format', 'json'],
                           capture_output=True, text=True, timeout=timeout)
        dt = time.time() - t0
        if p.returncode != 0:
            return None, dt, (p.stderr or '')[:200]
        return json.loads(p.stdout), dt, None
    except Exception as e:
        return None, time.time() - t0, f'{type(e).__name__}: {e}'


def tencent(codes):
    """codes: ['603386.SH'] -> {'603386': price}"""
    q = ','.join(('sh' if c.endswith('.SH') else 'sz') + c.split('.')[0] for c in codes)
    try:
        req = urllib.request.Request('http://qt.gtimg.cn/q=' + q,
                                     headers={'User-Agent': 'Mozilla/5.0'})
        raw = urllib.request.urlopen(req, timeout=8).read().decode('gbk', 'ignore')
        out = {}
        for seg in raw.split(';'):
            if '="' not in seg:
                continue
            body = seg.split('="', 1)[1].rstrip('"')
            p = body.split('~')
            if len(p) > 3:
                out[p[2]] = p[3]
        return out
    except Exception:
        return {}


def main():
    label = sys.argv[1] if len(sys.argv) > 1 else ''
    now = datetime.now()
    ts = now.strftime('%Y-%m-%d %H:%M:%S')
    rows = []

    tx = tencent(A_CODES)

    groups = [
        ('stock', A_CODES, ['market', 'snapshot', '--thscodes', ','.join(A_CODES)]),
        ('etf', ETF_CODES, ['fund', 'snapshot', '--thscode', ','.join(ETF_CODES)]),
        ('index', IDX_CODES, ['index', 'snapshot', '--thscodes', ','.join(IDX_CODES)]),
    ]

    for kind, codes, args in groups:
        d, dt, err = run_cli(args)
        if err:
            print(f'[ERR] {kind}: {err}')
            continue
        data = d.get('data') or {}
        api_ts = data.get('timestamp')
        api_dt = (datetime.fromtimestamp(api_ts / 1000).strftime('%H:%M:%S')
                  if api_ts else '')
        lag = round((now - datetime.fromtimestamp(api_ts / 1000)).total_seconds(), 1) if api_ts else ''
        for it in data.get('item') or []:
            code = it.get('thscode') or ''
            last = it.get('last_price')
            t = tx.get(code.split('.')[0], '')
            diff = ''
            if t and last is not None:
                try:
                    diff = round(float(t) - float(last), 4)
                except Exception:
                    diff = ''
            rows.append({
                'ts': ts, 'label': label, 'kind': kind, 'code': code,
                'api_ts': api_ts, 'api_ts_dt': api_dt, 'lag_s': lag,
                'last': last, 'prev': it.get('prev_price'),
                'chg_pct': it.get('price_change_ratio_pct'),
                'vol': it.get('volume'), 'turnover': it.get('turnover'),
                'tx_price': t, 'tx_diff': diff,
            })
        print(f'  {kind:<6} {dt:5.2f}s  n={len(data.get("item") or [])}  api_ts={api_dt} lag={lag}s')

    if not rows:
        print('无数据')
        return 1

    new = not os.path.exists(OUT)
    with open(OUT, 'a', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        if new:
            w.writeheader()
        w.writerows(rows)

    print(f'\n{ts} [{label}]  已写入 {len(rows)} 行 -> {OUT}')
    print(f"{'code':<12}{'last':>9}{'prev':>9}{'chg%':>8}{'vol':>14}{'腾讯':>9}{'差':>8}")
    for r in rows:
        print(f"{r['code']:<12}{str(r['last']):>9}{str(r['prev']):>9}"
              f"{str(r['chg_pct'])[:7]:>8}{str(r['vol']):>14}"
              f"{str(r['tx_price']):>9}{str(r['tx_diff']):>8}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
