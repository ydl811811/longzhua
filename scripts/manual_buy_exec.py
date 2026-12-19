#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
manual_buy_exec.py — 买入/建仓一键落盘执行器（schema v1）

背景（2026-12-16 老大点头建）：ledger_writeback.py 覆盖 batch/liquidate/sell/fee，
减仓有 manual_sell_exec.py，唯独买入建仓每次手写一次性脚本。本脚本补这个缺口。

设计：薄封装，复用 ledger_writeback 的现成原子操作（费率自检/calc_fee/账户影子/
决策日志/验收闸/备份回滚），只新增「买入建仓块重建」这一段真正缺的逻辑。
不重复实现已有工具。

覆盖三种买入场景：
  mode=new    新建仓（code 不在 positions 或非 holding）
  mode=reopen 清仓后重新建仓（code 在 positions 且 status=sold，就地改写、保留历史链）
  mode=add    持仓加仓（code 在 positions 且 status=holding，均价重算、base_shares 保留首笔）

费用强制买入方向 calc_fee(..., is_sell=False)（股票买入免印花，../../references/fee-rates.md）。
现金按毛口径（佣金不扣现金，待 T+1 交割单校准），与清仓路径一致。

用法：
  python3 manual_buy_exec.py --file buys.json
  python3 manual_buy_exec.py --file buys.json --root /tmp/sandbox --suffix selftest
  python3 manual_buy_exec.py --file buys.json --dry-run

buys.json 结构见文件末尾 EXAMPLE。
"""
import sys
import os
import json
import copy
import shutil
import argparse
import datetime
from pathlib import Path

import yaml

_SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(_SCRIPTS))
import ledger_writeback as lw  # noqa: E402  复用现成原子操作，不重写

BASE = Path.home() / '.hermes/stock-portfolio'


def now_str():
    return datetime.datetime.now().strftime('%Y-%m-%d %H:%M')


# ─────────────────────── 买入方向费用自检 ───────────────────────
def buy_fee_check():
    """买入实证：股票买入免印花、5 元起收；ETF 买入 0.1 起收免印花。"""
    bad = []
    cases = [
        (11250.0, 'stock', 9.67, '600728 买 11250 → 佣金 9.67（0.00086）'),
        (5745.0, 'stock', 5.00, '605128 买 5745 → 4.94<5 起收=5.00，无印花'),
        (6745.0, 'etf', 0.34, '159530 买 6745 → 0.34（0.00005）'),
        (694.5, 'etf', 0.10, '159996 → 0.035<0.1 起收=0.10'),
    ]
    for amt, kind, expect, why in cases:
        got, note = lw.calc_fee(amt, kind, is_sell=False)
        if abs(got - expect) > 0.011:
            bad.append(f'{why}: 算得 {got} ≠ 实证 {expect}  ({note})')
    return bad


# ─────────────────────── 买入建仓块重建（本脚本唯一新增逻辑）───────────────────────
def apply_buy_to_positions(paths, b, date, verbose=True):
    """在 monitor_positions.yaml 里对一笔买入做块重建。返回该条目最终 dict。"""
    doc = yaml.safe_load(paths.positions.read_text(encoding='utf-8'))
    positions = doc.get('positions') or []
    code = str(b['code'])
    shares = int(b['shares'])
    price = float(b['price'])
    amount = round(shares * price, 2)
    kind = b.get('kind') or lw.auto_kind(code, b.get('market'))
    fee, fee_note = lw.calc_fee(amount, kind, is_sell=False)
    at_time = b['time']
    source = b.get('source', '券商 App「当日成交」页截图')

    buy_batch = {
        'date': date, 'time': at_time, 'price': price, 'shares': shares,
        'amount': amount, 'fee_est': fee, 'type': 'buy',
        'trigger': b.get('trigger', 'manual'), 'broker_confirmed': True,
        'source': source,
    }
    buy_action = {
        'date': date, 'time': at_time, 'type': 'buy',
        'trigger': b.get('trigger', 'manual'), 'shares': shares, 'price': price,
        'amount': amount, 'fee': fee,
        'reason': b.get('reason', '成交截图确认的自主建仓'),
        'broker_confirmed': True,
        'source': b.get('action_source', source),
    }

    existing = next((p for p in positions if str(p.get('code')) == code), None)
    mode = b.get('mode')

    if mode == 'new':
        if existing and existing.get('status') == 'holding':
            raise SystemExit(f'❌ {code} 已是 holding，mode=new 冲突（改用 add）')
        entry = {
            'code': code, 'name': b['name'], 'market': b.get('market'),
            'status': 'holding', 'shares': shares, 'cost': price,
            'base_shares': shares,
            'entry_batches': [buy_batch],
            'stop_loss': b.get('stop_loss'),
            'take_profit_1': b.get('take_profit_1'),
            'take_profit_2': b.get('take_profit_2'),
            'take_profit_3': b.get('take_profit_3'),
        }
        if b.get('stop_loss_note'):
            entry['stop_loss_note'] = b['stop_loss_note']
        if b.get('strategy'):
            entry['strategy'] = b['strategy']
        if b.get('trailing_stop') is not None:
            entry['trailing_stop'] = b['trailing_stop']
        tps = b.get('take_profit')
        if tps:
            entry['take_profit'] = tps
        entry['actions'] = [buy_action]
        entry['note'] = b.get('note', '')
        positions.append(entry)
        result = entry

    elif mode in ('reopen', 'add'):
        if existing is None:
            raise SystemExit(f'❌ {code} 不在 positions，mode={mode} 需要已有条目')
        if mode == 'reopen':
            if existing.get('status') != 'sold':
                raise SystemExit(f'❌ {code} status={existing.get("status")}，reopen 要求 sold')
            old_note = (existing.get('note') or '').rstrip()
            existing['status'] = 'holding'
            existing['shares'] = shares
            existing['cost'] = price
            existing['base_shares'] = shares  # 重新建仓：首笔=本次
            if b.get('strategy'):
                existing['strategy'] = b['strategy']
            existing.pop('exit_record', None)
            existing['trailing_stop'] = b.get('trailing_stop')
            for k in ('stop_loss', 'take_profit_1', 'take_profit_2', 'take_profit_3'):
                if k in b:
                    existing[k] = b[k]
            if b.get('stop_loss_note'):
                existing['stop_loss_note'] = b['stop_loss_note']
            if b.get('take_profit'):
                existing['take_profit'] = b['take_profit']
            old_actions = existing.get('actions') or []
            # 保留历史链：若调用方给了 append_actions 则先并入，再追加本次 buy
            old_actions = list(b.get('keep_actions') or old_actions)
            old_actions.append(buy_action)
            existing['actions'] = old_actions
            existing.setdefault('entry_batches', []).append(buy_batch)
            append_note = b.get('append_note') or b.get('note', '')
            existing['note'] = (old_note + ' ' + append_note).strip() if append_note else old_note
        else:  # add
            if existing.get('status') != 'holding':
                raise SystemExit(f'❌ {code} status={existing.get("status")}，add 要求 holding')
            old_shares = int(existing.get('shares') or 0)
            old_cost = float(existing.get('cost') or 0)
            if old_shares <= 0:
                raise SystemExit(f'❌ {code} 加仓前 shares<=0，改用 reopen')
            new_shares = old_shares + shares
            new_cost = round((old_shares * old_cost + amount) / new_shares, 6)
            existing['shares'] = new_shares
            existing['cost'] = new_cost
            # base_shares 保留首笔，不动
            existing.setdefault('entry_batches', []).append(buy_batch)
            existing.setdefault('actions', []).append(buy_action)
            if b.get('append_note'):
                existing['note'] = ((existing.get('note') or '').rstrip()
                                    + ' ' + b['append_note']).strip()
        result = existing
    else:
        raise SystemExit(f'❌ 未知 mode={mode}（new/reopen/add）')

    # 写回（台账纯数据无注释，dict 往返无损；显式 sort_keys=False 保字段序）
    paths.positions.write_text(
        yaml.safe_dump(doc, allow_unicode=True, sort_keys=False, width=100000),
        encoding='utf-8')

    # 读回断言
    chk = yaml.safe_load(paths.positions.read_text(encoding='utf-8'))
    got = next(p for p in chk['positions'] if str(p.get('code')) == code)
    if got.get('status') != 'holding' or int(got.get('shares') or 0) <= 0:
        raise SystemExit(f'❌ {code} 写回读回状态异常: {got.get("status")}/{got.get("shares")}')
    if not got.get('entry_batches') or not got.get('actions'):
        raise SystemExit(f'❌ {code} 缺 entry_batches/actions，下轮会重复确认')
    if verbose:
        print(f'  ✅ 买入块重建 {code} [{mode}] {shares}@{price} 费{fee:.2f} '
              f'→ holding {got.get("shares")}股 cost {got.get("cost")}')
    return {'code': code, 'mode': mode, 'shares': shares, 'price': price,
            'amount': amount, 'fee': fee, 'fee_note': fee_note, 'result': result}


def upsert_state_position(paths, buy_result, quotes):
    """把买入持仓并入 portfolio_state.yaml 的影子清单（供 sync_state 重算市值）。"""
    st = yaml.safe_load(paths.state.read_text(encoding='utf-8'))
    pos = st.get('positions') or []
    r = buy_result['result']
    code = str(r['code'])
    q = (quotes or {}).get(code, {})
    item = {
        'code': r['code'], 'name': r.get('name') or buy_result.get('name'),
        'shares': r['shares'], 'cost': r['cost'],
        'stop_loss': r.get('stop_loss'),
        'take_profit_1': r.get('take_profit_1'),
        'take_profit_2': r.get('take_profit_2'),
        'take_profit_3': r.get('take_profit_3'),
        'last_price': q.get('last', r['cost']),
        'unrealized_pnl': round(r['shares'] * (float(q.get('last', r['cost'])) - float(r['cost'])), 2),
    }
    # 名字从 buys spec 补（result 里 new 有 name、reopen/add 用原条目 name）
    if not item['name']:
        item['name'] = buy_result.get('name', '')
    idx = next((i for i, p in enumerate(pos) if str(p.get('code')) == code), None)
    if idx is None:
        pos.append(item)
    else:
        pos[idx] = item
    st['positions'] = pos
    paths.state.write_text(
        yaml.safe_dump(st, allow_unicode=True, sort_keys=False, width=100000),
        encoding='utf-8')


def remove_from_watched(paths, codes, date, verbose=True):
    """建仓后把 code 在 monitor_watched.yaml 标记移出，防重复推建仓信号。"""
    if not codes or not paths.watched.exists():
        return
    doc = yaml.safe_load(paths.watched.read_text(encoding='utf-8'))
    changed = 0
    for w in doc.get('watched') or []:
        if str(w.get('code')) in {str(c) for c in codes}:
            w['status'] = f'holding_removed_{date.replace("-", "")}'
            w['remove_reason'] = f'{date} 已建仓，移出观察池防重复推建仓信号'
            w['remove_date'] = date
            changed += 1
    if changed:
        paths.watched.write_text(
            yaml.safe_dump(doc, allow_unicode=True, sort_keys=False, width=100000),
            encoding='utf-8')
    if verbose:
        print(f'  ✅ 候选池移出 {changed} 只: {codes}')


# ─────────────────────── 编排 ───────────────────────
def run(spec, root=None, suffix=None, verbose=True):
    paths = lw.Paths(root)
    date = spec.get('date') or datetime.date.today().isoformat()
    suffix = suffix or spec.get('suffix') or (
        datetime.datetime.now().strftime('%Y%m%d_%H%M') + '_buy')
    buys = spec.get('buys') or []
    if not buys:
        raise SystemExit('❌ buys 为空')

    bad = buy_fee_check() + lw.calc_fee_check()
    if bad:
        raise SystemExit('❌ 费率自检失败:\n  ' + '\n  '.join(bad))
    if verbose:
        print('  ✅ 费率自检通过（买入方向 + 6 条交割单实证）')

    # 备份所有会写到的文件（本次只碰这四个；dlog 由 append_decision 追加）
    targets = [paths.positions, paths.state, paths.dlog]
    if paths.watched.exists():
        targets.append(paths.watched)
    baks = []
    for f in targets:
        if f.exists():
            bak = Path(str(f) + f'.bak.{suffix}')
            shutil.copy2(f, bak)
            baks.append((bak, f))
    if verbose:
        print(f'  ✅ 备份 {len(baks)} 个文件（后缀 {suffix}）')

    try:
        total_gross = 0.0
        total_fee = 0.0
        results = []
        to_remove = []
        for b in buys:
            r = apply_buy_to_positions(paths, b, date, verbose)
            r['name'] = b.get('name') or r['result'].get('name')
            upsert_state_position(paths, r, spec.get('quotes'))
            total_gross += r['amount']
            total_fee += r['fee']
            results.append(r)
            if b.get('remove_from_watched'):
                to_remove.append(str(b['code']))

        remove_from_watched(paths, to_remove, date, verbose)

        quotes = copy.deepcopy(spec.get('quotes') or {})
        for q in quotes.values():
            q.setdefault('as_of', spec.get('as_of') or now_str())
        res = lw.sync_state(paths, cash_delta=-total_gross, quotes=quotes,
                            total_pnl=spec.get('total_pnl'), verbose=verbose)

        for dec in (spec.get('decisions') or []):
            lw.append_decision(paths, dec, verbose)

        ok, lines = lw.verify(paths, root)
        if verbose:
            for ln in lines:
                print(ln)
        if not ok:
            raise RuntimeError('验收闸未通过')

    except Exception as ex:
        print(f'  ❌ 执行失败：{ex}；回滚全部改动')
        for bak, orig in baks:
            shutil.copy2(bak, orig)
        raise SystemExit('❌ 已回滚')

    print(f'\n✅ 完成: {len(buys)} 笔买入落盘 | 毛支出 {total_gross:.2f} | 买入费估 '
          f'{total_fee:.2f} | cash {res["cash"]:.2f} | ta {res["total_assets"]:.2f} '
          f'| 持仓 {res["positions"]} 只')
    return {'buys': len(buys), 'gross': total_gross, 'fee': total_fee, **res}


def main():
    ap = argparse.ArgumentParser(description='买入/建仓 → 台账一次落盘')
    ap.add_argument('--file', required=True, help='buys.json 规格文件')
    ap.add_argument('--root', help='沙盒根目录（不碰真台账）')
    ap.add_argument('--suffix', help='备份后缀')
    ap.add_argument('--dry-run', action='store_true', help='只校验规格与费率，不写盘')
    args = ap.parse_args()

    spec = json.loads(Path(args.file).read_text(encoding='utf-8'))
    if args.dry_run:
        bad = buy_fee_check()
        print('DRY-RUN 规格校验:', 'OK' if not bad else bad)
        for b in spec.get('buys', []):
            amt = round(int(b['shares']) * float(b['price']), 2)
            kind = b.get('kind') or lw.auto_kind(b['code'], b.get('market'))
            fee, _ = lw.calc_fee(amt, kind, is_sell=False)
            print(f"  {b['code']} [{b.get('mode')}] {b['shares']}@{b['price']} "
                  f"毛{amt:.2f} 买入费{fee:.2f}")
        return
    run(spec, root=args.root, suffix=args.suffix)


# EXAMPLE（buys.json）：
# {
#   "date": "2026-12-16", "as_of": "2026-12-16 12:06",
#   "total_pnl": -1702.6,
#   "quotes": {"600990":{"last":15.71,"prev":15.36},
#              "159530":{"last":1.363,"prev":1.327},
#              "605128":{"last":19.13,"prev":19.11}},
#   "buys": [
#     {"code":"159530","name":"机器人ETF易方达","market":"sz","mode":"new",
#      "shares":5000,"price":1.349,"time":"10:01:03","kind":"etf",
#      "reason":"方案一右侧方案一ETF载体","stop_loss":1.241,
#      "take_profit_1":1.45,"take_profit_2":1.55,"take_profit_3":1.65,
#      "take_profit":[{"level":1,"target":1.45,"shares":2000,"status":"pending","action":"reduce_partial"},...],
#      "strategy":"right_side_breakout","remove_from_watched":true,"note":"..."},
#     {"code":"605128","name":"上海沿浦","mode":"reopen","shares":300,
#      "price":19.15,"time":"09:59:02","reason":"重新建仓","stop_loss":17.70,
#      "append_note":"...","keep_actions":[...]}
#   ],
#   "decisions": [{...}]
# }

if __name__ == '__main__':
    main()
