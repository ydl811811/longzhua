#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""16 日结构生命周期规则 · 历史回放（龙爪版，2026-12-22 立）

规则（xxm_daily.analyze 的 mode / trend_trigger）：
  底部结构存活 & 结构年龄(距结构形成日的交易日, 形成日=0) <= 16  → 结构操作
  结构存活 & 年龄 > 16 & 收盘 < MA20                               → 趋势操作·减4成 (trend_trigger)
  结构存活 & 年龄 > 16 & 收盘 >= MA20                              → 趋势操作·站回可加回

翻档条件（verdict 的口径）：上证 trend_trigger 且 ≥3/6 指数同向。
回放直接调 analyze()（不复写逻辑），逐日取前缀拼接，保证与当日线上口径一致。
输出：触发 episode 首日的 20 日后续收益 vs 全样本基线；以及各变体对比。
"""
import glob, importlib.util, json, os, statistics, sys

HERE = os.path.dirname(os.path.abspath(__file__))
_XXM = os.path.join(HERE, 'xxm_daily.py')
if not os.path.isfile(_XXM):
    _XXM = os.path.expanduser('~/.hermes/scripts/xxm_daily.py')
spec = importlib.util.spec_from_file_location('xxm_daily', _XXM)
xxm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(xxm)

OUT_DIR = os.path.expanduser('~/.hermes/output/xxm')
HORIZON = 20


def stats(xs):
    if not xs:
        return 'n=0'
    return (f'n={len(xs)} mean={statistics.mean(xs) * 100:+.2f}% '
            f'median={statistics.median(xs) * 100:+.2f}% '
            f'win={sum(1 for x in xs if x > 0) / len(xs) * 100:.0f}%')


def main():
    files = sorted(glob.glob(os.path.join(OUT_DIR, 'hist_*.json')))
    if not files:
        raise SystemExit('no hist json')
    data = json.load(open(files[-1]))
    blocks = {b['thscode']: b['item'] for b in data['data']['item']}
    print('hist:', os.path.basename(files[-1]))

    flags, fwd = {}, {}
    for code, nm in xxm.IDX:
        rows = blocks[code]
        c = [r['close_price'] for r in rows]
        n = len(c)
        for t in range(250, n):
            r = xxm.analyze(rows[:t + 1])
            d = r['date']
            flags.setdefault(d, {})[code] = r['trend_trigger']
            if code == '000001.SH' and t + HORIZON < n:
                fwd[d] = c[t + HORIZON] / c[t] - 1

    ds = sorted(flags)
    variants = {
        'any': lambda m: any(m.values()),
        'sh_only': lambda m: m['000001.SH'],
        'sh+3of6': lambda m: m['000001.SH'] and sum(m.values()) >= xxm.CONFIRM_MIN,
        '3of6': lambda m: sum(m.values()) >= xxm.CONFIRM_MIN,
    }
    for name, f in variants.items():
        trig = [f(flags[d]) for d in ds]
        eps, prev = [], False
        for d, t in zip(ds, trig):
            if t and not prev and d in fwd:
                eps.append(fwd[d])
            prev = t
        share = sum(trig) / len(ds) * 100
        print(f'{name:9s} 占交易日 {share:4.1f}%  episode 后20日 {stats(eps)}')

    base = [fwd[d] for d in ds if d in fwd]
    print(f'{"基线":9s} 每日后20日 {stats(base)}')

    # 最近的翻档日（规则口径）
    trig = [variants['sh+3of6'](flags[d]) for d in ds]
    prev = False
    last = []
    for d, t in zip(ds, trig):
        if t and not prev:
            last.append(d)
        prev = t
    print('规则口径最近翻档日:', ', '.join(last[-8:]))
    return 0


if __name__ == '__main__':
    sys.exit(main())
