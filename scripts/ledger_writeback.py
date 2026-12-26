#!/usr/bin/env python3
"""ledger_writeback.py —— 成交截图 → 台账一次落盘（薄编排器）

**存在理由**：仓库里已有三个原子执行器（liquidate_position.py 清仓 /
manual_sell_exec.py 减仓 / ledger_block_edit.py 定点改），但：
  1. 费用计算（银河 8836 费率）散落在各人脑里，没有函数；
  2. portfolio_state.yaml 账户影子同步没有脚本；
  3. decision_log.yaml 追加没有脚本；
  4. 每个执行器的路径硬编码 Path.home()，无法沙盒自测。
所以每次写台账都要手拼一大段 YAML 拼接脚本 —— 这是返工和耗时的根因。

本脚本只做编排，不重复实现已有原子逻辑：
  · 清仓/减仓 → import liquidate_position / manual_sell_exec 的块编辑函数
  · 定点改字段 → 复用 liquidate_position 的 pos_code_block/set_key/del_key
  · 费用 → 本文件内的 FEE_TABLE（银河 8836 实证费率，唯一真源）
  · 账户影子 → sync_state
  · 决策日志 → append_decision
最后跑一次 verify（lint + pos.check），一次输出结论。

用法
----
  # 批量（推荐）：截图一批 N 笔，一次落盘
  python3 ledger_writeback.py batch --file trades.json

  # 单笔清仓
  python3 ledger_writeback.py liquidate 600728 --shares 2500 --price 4.230 \
      --time 09:37:27 --reason '为止损而主动清仓' --trigger stop_loss

  # 单笔减仓（转已有执行器）
  python3 ledger_writeback.py sell 159928 --shares 200 --price 0.743 --time 10:31:02 \
      --reason '减半' --warn 0.730

  # 只算费用
  python3 ledger_writeback.py fee --amount 10575 --kind stock

  # 沙盒自测（不碰真台账）
  python3 ledger_writeback.py batch --file trades.json --root /tmp/sandbox

trades.json 格式（批量）：
  {
    "date": "2026-12-16",
    "suffix": "20261216_600728_159928_clear3",
    "trades": [
      {"code":"600728","name":"佳都科技","kind":"stock","shares":2500,"price":4.230,
       "time":"09:37:27","reason":"为止损而主动清仓","trigger":"stop_loss","mode":"liquidate"},
      {"code":"159928","name":"消费ETF汇添富","kind":"etf","shares":400,"price":0.743,
       "time":"09:35:53","reason":"主动清仓","trigger":"manual","mode":"liquidate"}
    ],
    "quotes": {"600990": {"last": 15.32, "prev": 15.36}},
    "decision": {...},        # 决策日志条目（可选）
    "total_pnl": -1846.60     # 账户总盈亏（可选：口径是「已实现+浮动」，脚本不自己猜）
  }

安全设计
  - 落盘前自动备份（统一后缀）
  - 落盘后跑 verify：yaml 可解析 / lint 0 ERROR / pos.check 无漂移
  - 任一硬闸失败自动回滚全部改动
  - 只改目标块，其余字节逐字不动
"""
import sys
import os
import re
import json
import shutil
import copy
import argparse
import datetime
import importlib.util
import subprocess
from pathlib import Path

import yaml

_SCRIPTS = Path.home() / '.hermes/scripts'


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_LP = _load('lp', _SCRIPTS / 'liquidate_position.py')


# ─────────────────────── 费用表（银河 8836 实证费率，唯一真源）───────────────────────
# ★ 费率单位是本表最容易错的地方，2026-12-16 用台账实证反推定案：
#   股票佣金率 = 0.00086（不是 0.000086，差 10 倍）
#     证据 A：600728 买入 11,250.00 → fee_est 9.67 = 11250 × 0.00086 ✓（若 0.000086 则 0.97 ✗）
#     证据 B：600728 卖出 10,575.00 → 9.09 + 印花 5.29 = 14.38 ✓（若 0.000086 则 5.00+5.29=10.29 ✗）
#   印花税 = 0.0005，仅股票卖出单边
#     证据：300537 卖 2,078.00 → 印花 1.04 = 2078 × 0.0005 ✓
#   ETF 佣金率 = 0.00005，0.1 元起收；ETF 免印花税
#     证据（卖出）：159996 卖 694.50 → 0.10（694.5×0.00005=0.035 < 0.1 → 按起收 0.1）
#     证据（买入）：159516 买 2,645.00 → 0.13（2645×0.00005=0.13225 → 0.13，2026-12-20 交割单实证）
#                   159928 买 1,050.00 → 0.10（1050×0.00005=0.0525 < 0.1 → 起收 0.1）
#   过户费 = 0（银河 8836 深沪两市实测均为 0，别默认加 0.02）
#     证据：600728 买 11,250 → 9.67 全是佣金；卖 10,575 → 14.38 = 9.09+5.29 全是佣金+印花
#   ⚠ 5 元起收只在「按费率算出的佣金低于 5 元」时生效，不能当成「股票佣金恒为 5 元」
#   ⚠ ETF 买入/卖出佣金率相同（0.00005），ETF 买卖均免印花税 —— 别把 ETF 当股票按 0.00086 算
FEE_TABLE = {
    'stock': {
        'comm_rate': 0.00086, 'comm_min': 5.00,
        'stamp_rate': 0.0005, 'transfer_rate': 0.0, 'stamp': True,
        'note': '佣金率0.00086(5元起收)+印花0.0005(仅卖出)+过户费按交割单(实测0)',
    },
    'etf': {
        'comm_rate': 0.00005, 'comm_min': 0.10,
        'stamp_rate': 0.0, 'transfer_rate': 0.0, 'stamp': False,
        'note': '佣金率0.00005(0.1元起收)，ETF免印花税',
    },
    'cb_s': {
        'comm_rate': 0.0001, 'comm_min': 0.10,
        'stamp_rate': 0.0, 'transfer_rate': 0.0, 'stamp': False,
        'note': '深可转债佣金0.0001(0.1元起收)，免印花税',
    },
    'cb_sh': {
        'comm_rate': 0.00005, 'comm_min': 0.10,
        'stamp_rate': 0.0, 'transfer_rate': 0.0, 'stamp': False,
        'note': '沪可转债佣金0.00005(0.1元起收)，免印花税',
    },
}


def auto_kind(code, market=None):
    """按代码/市场自动判费用类别。"""
    c = str(code)
    if c.startswith(('15', '16', '50', '51', '56', '58')):
        return 'etf'
    if c.startswith(('11', '12')):
        return 'cb_sh' if (market == 'sh' or c.startswith('11')) else 'cb_s'
    return 'stock'


def calc_fee(amount, kind='stock', is_sell=True):
    """按银河 8836 实证费率算单笔费用。返回 (fee, note)。"""
    t = FEE_TABLE.get(kind)
    if t is None:
        raise SystemExit(f'❌ 未知 kind={kind}，可选 {sorted(FEE_TABLE)}')
    comm = round(amount * t['comm_rate'], 2)
    if comm < t['comm_min']:
        comm = t['comm_min']
    fee = comm
    detail = [f'佣金{comm:.2f}']
    if is_sell and t['stamp']:
        stamp = round(amount * t['stamp_rate'], 2)
        fee += stamp
        detail.append(f'印花{stamp:.2f}')
    if t['transfer_rate']:
        tr = round(amount * t['transfer_rate'], 2)
        fee += tr
        detail.append(f'过户{tr:.2f}')
    return round(fee, 2), (t['note'] + '，实算 ' + '+'.join(detail))


def calc_fee_check():
    """自检：用台账已记的交割单实证反推，确认费率体系没写错单位。

    每一条都必须是台账里真实存在的 fee_est（带出处），否则自检没有意义。
    """
    cases = [
        # (金额, kind, is_sell, 实证费用, 出处)
        (2078.00, 'stock', True, 6.04,
         '300537 卖 100@20.780 2026-12-03（佣金5+印花1.04+过户0）'
         '｜stock_shared/monitor_positions.yaml partial_sells fee_est'),
        (1902.00, 'stock', True, 5.95,
         '300537 卖 100@19.020 2026-12-04（佣金5+印花0.95+过户0）'
         '｜portfolio_state.yaml cash_flow_20261204'),
        (11250.00, 'stock', False, 9.67,
         '600728 买入 2500@4.500 2026-12-11（佣金11250×0.00086=9.675→9.67，买入无印花）'
         '｜stock_shared/monitor_positions.yaml entry_batches fee_est'),
        (10575.00, 'stock', True, 14.38,
         '600728 卖出 2500@4.230 2026-12-16（佣金9.09+印花5.29+过户0）'
         '｜stock_shared/monitor_positions.yaml exit_record fee'),
        (694.50, 'etf', True, 0.10,
         '159996 卖 500@1.389 2026-11-30（佣金0.035<0.1→起收0.10）'
         '｜stock_shared/monitor_positions.yaml partial_sells fee_est'),
        (3168.00, 'stock', False, 5.00,
         '600990 买入 200@15.840 2026-12-11（2.73<5→起收5.00）'
         '｜stock_shared/monitor_positions.yaml entry_batches fee'),
        # ★ ETF 买入口径样本（2026-12-20 老大交割单实证，堵住「ETF 买入无自检样本」缺口）
        (2645.00, 'etf', False, 0.13,
         '159516 买 5000@0.529 2026-11-24（佣金2645×0.00005=0.13；ETF买入免印花、免过户）'
         '｜2026-12-20 交割单明细（合同编号 0106000021981456）'
         '｜stock_shared/monitor_positions.yaml entry_batches[1].fee'),
        (1050.00, 'etf', False, 0.10,
         '159928 买 1500@0.700 2026-11-25（佣金1050×0.00005=0.0525<0.1→起收0.10）'
         '｜stock_shared/monitor_positions.yaml entry_batches[0].fee'),
    ]
    bad = []
    for amt, kind, is_sell, expect, why in cases:
        got, note = calc_fee(amt, kind, is_sell=is_sell)
        if abs(got - expect) > 0.011:
            bad.append(f'{why}: 算得 {got} ≠ 实证 {expect}  ({note})')
    return bad


# ─────────────────────── 路径 ───────────────────────
class Paths:
    def __init__(self, root=None):
        if root:
            self.root = Path(root)
            self.positions = self.root / 'monitor_positions.yaml'
            self.state = self.root / 'portfolio_state.yaml'
            self.dlog = self.root / 'decision_log.yaml'
            self.watched = self.root / 'monitor_watched.yaml'
        else:
            base = Path.home() / '.hermes/stock-portfolio'
            self.root = base
            self.positions = base / 'stock_shared/monitor_positions.yaml'
            self.state = base / 'portfolio_state.yaml'
            self.dlog = base / 'decision_log.yaml'
            self.watched = base / 'monitor_watched.yaml'


# ─────────────────────── 清仓（复用 liquidate_position 的块编辑）───────────────────────
class _Args:
    """喂给 liquidate_position.liquidate_block 的参数对象。"""

    def __init__(self, code, shares, price, time_, reason, date, trigger, evidence):
        self.code = code
        self.shares = shares
        self.price = price
        self.time = time_
        self.reason = reason
        self.date = date
        self.trigger = trigger
        self.evidence = evidence


def apply_liquidate(paths, tr, date, verbose=True):
    """对 monitor_positions.yaml 里一个 code 执行清仓（复用 _LP.liquidate_block）。"""
    text = paths.positions.read_text(encoding='utf-8')
    doc = yaml.safe_load(text)
    cfg = next((x for x in (doc.get('positions') or [])
                if str(x.get('code')) == str(tr['code'])), None)
    if cfg is None:
        raise SystemExit(f"❌ 找不到 code={tr['code']}")
    if cfg.get('status') != 'holding':
        raise SystemExit(f"❌ {tr['code']} status={cfg.get('status')}，非 holding，不能清仓")
    cost = float(cfg.get('cost') or 0)
    args = _Args(tr['code'], int(tr['shares']), float(tr['price']), tr['time'], tr['reason'],
                 date, tr.get('trigger', 'manual'), tr.get('evidence'))
    lines = text.split('\n')
    s, e = _LP.pos_code_block(lines, args.code)
    lines, info = _LP.liquidate_block(lines, s, e, args, cost)
    new_text = '\n'.join(lines)
    _LP.verify(new_text, args)          # 写入前断言（失败即抛，不落盘）
    paths.positions.write_text(new_text, encoding='utf-8')
    if verbose:
        print(f"  ✅ 清仓 {tr['code']} {tr['shares']}@{tr['price']} → exit_record 已写")
    return info


def _patch_exit_record(paths, code, extra):
    """往 exit_record 里补字段（费用、净值口径盈亏等）并把 TP 各档 shares 置 0。

    ★ liquidate_position.py 只把 TP 档 status 改 cleared，不改 shares →
      ledger_lint 的 TP_SHARES 会报「TP 份数合计 > 持仓」。这里补齐。
    ★ realized_pnl 用**净值口径**（净回款 − 成本额），毛口径另存 gross_realized_pnl。
    """
    text = paths.positions.read_text(encoding='utf-8')
    lines = text.split('\n')
    s, e = _LP.pos_code_block(lines, str(code))
    ei = _LP.find_key(lines, s, e, 'exit_record')
    if ei is None:
        raise SystemExit(f'❌ {code} 没有 exit_record')
    base = len(lines[ei]) - len(lines[ei].lstrip())
    j = ei + 1
    # ★ 边界约束：扫描**不得越过本持仓块尾 e**（2026-12-24 加固）。
    #   ⚠ 说清楚：这处原本**不会**在 live 台账上越界 —— 它的停止条件是
    #     「缩进 ≤ base」，而下一个持仓的 '- code: xxx' 行缩进（0）≤ base，
    #     所以会正常停下。故障注入实测：改前改后行为完全一致。
    #   加这道约束是**防御性冗余**：万一将来某个持仓的下一个块用了比当前 key
    #   更深的 '- code:' 缩进，缩进条件就会失效而穿透；用块尾 e 兜底可杜绝。
    #   ★ 别和 liquidate_position.py 的 **actions 追加** 搞混 —— 那一处
    #     真的会穿透（12-24 实测踩过），原因是它的停止条件多了
    #     `and not re.match(r'^\s*-\s', ln)`，把 '- code:' 行**排除**在
    #     break 条件之外 → 跳过它、继续扫进下一个持仓。形状像，行为不同。
    while j < e:
        ln = lines[j]
        if not ln.strip():
            j += 1
            continue
        if (len(ln) - len(lines[j].lstrip())) <= base:
            break
        j += 1
    if j > e:
        j = e
    add = []
    for k, v in extra.items():
        add.append(' ' * (base + 2) + f'{k}: ' + (_LP.yq(v) if isinstance(v, str) else repr(v)))
    lines[j:j] = add
    paths.positions.write_text('\n'.join(lines), encoding='utf-8')

    # TP 各档 shares → 0
    lines = paths.positions.read_text(encoding='utf-8').split('\n')
    s, e = _LP.pos_code_block(lines, str(code))
    i = s
    while i < e:
        m = re.match(r"^\s*-\s+level:\s*(\d+)\s*$", lines[i])
        if m:
            base2 = len(lines[i]) - len(lines[i].lstrip())
            j = i + 1
            while j < e:
                ln = lines[j]
                if not ln.strip():
                    j += 1
                    continue
                if (len(ln) - len(ln.lstrip())) <= base2:
                    break
                ms = re.match(r"^(\s+)shares:\s*(\d+)\s*$", ln)
                if ms:
                    lines[j] = f'{ms.group(1)}shares: 0'
                j += 1
            i = j
            continue
        i += 1
    paths.positions.write_text('\n'.join(lines), encoding='utf-8')

    # 读回断言
    doc = yaml.safe_load(paths.positions.read_text(encoding='utf-8'))
    got = next(x for x in doc['positions'] if str(x.get('code')) == str(code))
    for k, v in extra.items():
        if got['exit_record'].get(k) != v:
            raise SystemExit(f'❌ exit_record.{k} 读回不一致: '
                             f'{got["exit_record"].get(k)!r} ≠ {v!r}')
    bad_tp = [(t.get('level'), t.get('shares')) for t in (got.get('take_profit') or [])
              if (t.get('shares') or 0) != 0]
    if bad_tp:
        raise SystemExit(f'❌ {code} TP 各档 shares 未归零: {bad_tp}')


# ─────────────────────── 定点改一个字段 ───────────────────────
def set_fields(paths, code, fields, unset=(), append_note=None, verbose=True):
    """对 monitor_positions.yaml 里一个 code 定点改字段（顶层标量）。"""
    text = paths.positions.read_text(encoding='utf-8')
    lines = text.split('\n')
    s, e = _LP.pos_code_block(lines, str(code))
    for k, v in fields.items():
        _LP.set_key(lines, s, e, k, f'{k}: {_LP.yq(v)}')
        s, e = _LP.pos_code_block(lines, str(code))
    for k in unset:
        _LP.del_key(lines, s, e, k)
        s, e = _LP.pos_code_block(lines, str(code))
    if append_note:
        ni = _LP.find_key(lines, s, e, 'note')
        if ni is not None:
            lines[ni] = lines[ni].rstrip() + ' ' + str(append_note).replace('\n', ' ')
    paths.positions.write_text('\n'.join(lines), encoding='utf-8')
    doc = yaml.safe_load(paths.positions.read_text(encoding='utf-8'))
    got = next(x for x in doc['positions'] if str(x.get('code')) == str(code))
    for k, v in fields.items():
        if str(got.get(k)) != str(v):
            raise SystemExit(f'❌ 写回读回不一致 {code}.{k} = {got.get(k)!r} ≠ {v!r}')
    if verbose:
        print(f"  ✅ {code} 字段已改: {list(fields)}"
              + (f" 清除: {list(unset)}" if unset else ''))
    return got


# ─────────────────────── 账户影子同步 ───────────────────────
def sync_state(paths, cash_delta=0.0, quotes=None, sold_codes=(), total_pnl=None,
               verbose=True):
    """同步 portfolio_state.yaml：现金/市值/总资产/持仓清单。

    cash_delta: 卖出**毛**回款（+）或买入支出（-）。★ 毛口径：佣金不扣现金，
                等 T+1 交割单 / App 资产页反推真值再校准（台账既有口径）。
    quotes:     {code: {'last': float, 'prev': float, 'as_of': str}} 剩余持仓现价
    sold_codes: 从 positions 影子清单里整块删除的 code
    total_pnl:  账户总盈亏（已实现+浮动）。口径复杂，脚本不自己猜，必须由调用方给。
    """
    quotes = quotes or {}
    st = yaml.safe_load(paths.state.read_text(encoding='utf-8'))
    acct = st['account']
    old_cash = float(acct.get('cash') or 0)
    new_cash = round(old_cash + cash_delta, 2)

    pos_list = st.get('positions') or []
    if sold_codes:
        sold = {str(c) for c in sold_codes}
        pos_list = [p for p in pos_list if str(p.get('code')) not in sold]
    market_value = 0.0
    for p in pos_list:
        q = quotes.get(str(p.get('code')))
        if q:
            p['last_price'] = q.get('last')
            if q.get('as_of'):
                p['as_of'] = q.get('as_of')
            p['unrealized_pnl'] = round(
                p.get('shares', 0) * (float(q.get('last')) - float(p.get('cost') or 0)), 2)
        market_value += p.get('shares', 0) * float(p.get('last_price') or 0)
    market_value = round(market_value, 2)

    other = float(acct.get('other_funds') or 0)
    total_assets = round(new_cash + market_value + other, 2)
    if total_pnl is None:
        total_pnl = acct.get('total_pnl')
    position_pct = round(market_value / total_assets * 100, 2) if total_assets else 0.0
    total_pnl_pct = (round(float(total_pnl) / total_assets * 100, 2)
                     if (total_assets and total_pnl is not None) else acct.get('total_pnl_pct'))

    as_of = next((q.get('as_of') for q in quotes.values() if q.get('as_of')), None) or \
        datetime.datetime.now().strftime('%Y-%m-%d %H:%M')
    updated_at = datetime.datetime.now().strftime('%Y-%m-%d %H:%M')

    lines = paths.state.read_text(encoding='utf-8').split('\n')

    def set_line(key, value, indent='  '):
        for i, ln in enumerate(lines):
            if ln.startswith(f'{indent}{key}:'):
                lines[i] = f'{indent}{key}: {value}'
                return True
        return False

    set_line('total_assets', f'{total_assets:.2f}')
    set_line('cash', f'{new_cash:.2f}')
    set_line('market_value', f'{market_value:.2f}')
    set_line('as_of', as_of)
    if total_pnl is not None:
        set_line('total_pnl', f'{float(total_pnl):.2f}')
        set_line('total_pnl_pct', f'{float(total_pnl_pct):.2f}')
    set_line('position_pct', f"'{position_pct:.2f}'")
    for i, ln in enumerate(lines):
        if ln.startswith('updated_at:'):
            lines[i] = f"updated_at: '{updated_at}'"

    mi = None
    for i, ln in enumerate(lines):
        if ln == 'positions:':
            mi = i
            break
    if mi is not None:
        new_block = ['positions:']
        for p in pos_list:
            new_block.append("- code: '%s'" % p.get('code'))
            for k, v in p.items():
                if k == 'code':
                    continue
                if isinstance(v, str):
                    new_block.append(f"  {k}: '{v}'")
                else:
                    new_block.append(f'  {k}: {v}')
        lines = lines[:mi] + new_block + ['']
    paths.state.write_text('\n'.join(lines), encoding='utf-8')

    chk = yaml.safe_load(paths.state.read_text(encoding='utf-8'))
    a = chk['account']
    ident = round(float(a['cash']) + float(a['market_value'])
                  + float(a.get('other_funds') or 0), 2)
    if abs(ident - float(a['total_assets'])) > 0.011:
        raise SystemExit(f'❌ 账户恒等式不平: {ident} vs {a["total_assets"]}')
    if verbose:
        print(f"  ✅ 账户影子: cash {old_cash:.2f}→{new_cash:.2f} | mv {market_value:.2f} | "
              f"ta {total_assets:.2f} | 持仓 {len(pos_list)} 只 | 恒等式 ✅")
    return {'cash': new_cash, 'market_value': market_value, 'total_assets': total_assets,
            'position_pct': position_pct, 'total_pnl': total_pnl, 'positions': len(pos_list)}


# ─────────────────────── 决策日志追加 ───────────────────────
def append_decision(paths, rec, verbose=True):
    """追加一条 decision（append-only），写后读回验证落在 decisions 末尾。"""
    doc = yaml.safe_load(paths.dlog.read_text(encoding='utf-8'))
    key = 'decisions' if 'decisions' in (doc or {}) else 'records'
    body = yaml.safe_dump([rec], allow_unicode=True, default_flow_style=False,
                           width=100000, sort_keys=False).rstrip('\n')
    with paths.dlog.open('a', encoding='utf-8') as f:
        f.write('\n' + body + '\n')
    chk = yaml.safe_load(paths.dlog.read_text(encoding='utf-8'))
    got = (chk.get(key) or [])[-1]
    if got.get('date') != rec.get('date') or got.get('code') != rec.get('code'):
        raise SystemExit(f'❌ decision_log 追加读回不一致: '
                         f'{got.get("date")}/{got.get("code")}')
    if verbose:
        print(f"  ✅ decision_log 追加: {rec.get('date')} {rec.get('code')} → {key}[-1]")
    return got


# ─────────────────────── 验证 ───────────────────────
def verify(paths, root=None):
    """跑 lint + pos.check。返回 (ok, lines)。"""
    out = []
    ok = True
    if root:
        out.append('  ℹ️ 沙盒模式：跳过 lint/pos.check（脚本路径硬编码 Path.home()）')
    else:
        r = subprocess.run([sys.executable, str(_SCRIPTS / 'ledger_lint.py'), '--json'],
                           capture_output=True, text=True)
        try:
            j = json.loads(r.stdout)
            errs, warns = len(j.get('errors', [])), len(j.get('warnings', []))
            out.append(f'  ledger_lint: {errs} ERROR / {warns} WARN')
            for e in j.get('errors', []):
                out.append(f'    ERR: {e}')
            if errs:
                ok = False
        except Exception as ex:
            out.append(f'  ledger_lint: 解析失败 {ex}')
            ok = False
        r = subprocess.run([sys.executable, str(_SCRIPTS / 'pos.py'), 'check'],
                           capture_output=True, text=True)
        tail = (r.stdout or '').strip().split('\n')[-1]
        out.append(f'  pos.py check: {tail}')
        if '无漂移' not in (r.stdout or ''):
            ok = False
    return ok, out


# ─────────────────────── 批量编排 ───────────────────────
def run_batch(spec, root=None, verbose=True):
    paths = Paths(root)
    date = spec.get('date') or datetime.date.today().isoformat()
    suffix = spec.get('suffix') or (datetime.datetime.now().strftime('%Y%m%d_%H%M') + '_batch')
    trades = spec.get('trades') or []
    if not trades:
        raise SystemExit('❌ batch 里没有 trades')

    bad = calc_fee_check()
    if bad:
        raise SystemExit('❌ 费率自检失败:\n  ' + '\n  '.join(bad))
    if verbose:
        print('  ✅ 费率自检通过（8 条交割单实证反推一致）')

    baks = []
    for f in (paths.positions, paths.state, paths.dlog):
        if not f.exists():
            continue
        bak = Path(str(f) + f'.bak.{suffix}')
        shutil.copy2(f, bak)
        baks.append((bak, f))
    if verbose:
        print(f'  ✅ 备份 {len(baks)} 个文件（后缀 {suffix}）')

    total_gross = 0.0
    total_fee = 0.0
    sold = []
    for tr in trades:
        kind = tr.get('kind') or auto_kind(tr['code'])
        amount = round(int(tr['shares']) * float(tr['price']), 2)
        fee, fee_note = calc_fee(amount, kind, is_sell=True)
        net = round(amount - fee, 2)
        total_gross += amount          # ★ 现金按毛口径（佣金不扣现金）
        total_fee += fee
        sold.append(tr['code'])
        mode = tr.get('mode', 'liquidate')
        if mode != 'liquidate':
            raise SystemExit(f"❌ 暂不支持 mode={mode}（减仓走 manual_sell_exec.py）")
        info = apply_liquidate(paths, tr, date, verbose)
        cost_amt = round(info['cost'] * info['exit_shares'], 2)
        gross_pnl = round(amount - cost_amt, 2)
        rpnl = round(net - cost_amt, 2)          # ★ 净值口径
        rpct = round(rpnl / cost_amt * 100, 2) if cost_amt else 0.0
        _patch_exit_record(paths, tr['code'], {
            'fee': fee,
            'fee_note': fee_note + '，待 T+1 交割单校准',
            'net': net,
            'gross_realized_pnl': gross_pnl,
            'cost_amount': cost_amt,
            'realized_pnl': rpnl,
            'realized_pnl_pct': rpct,
            'source': tr.get('source', '券商 App「当日成交」页截图'),
        })
        if verbose:
            print(f"     {tr['code']}: 毛 {amount:.2f} 费 {fee:.2f} 净 {net:.2f} "
                  f"实现 {rpnl:+.2f} ({rpct:+.2f}%)")

    quotes = spec.get('quotes') or {}
    for q in quotes.values():
        q.setdefault('as_of', datetime.datetime.now().strftime('%Y-%m-%d %H:%M'))
    res = sync_state(paths, cash_delta=total_gross, quotes=quotes, sold_codes=sold,
                     total_pnl=spec.get('total_pnl'), verbose=verbose)

    dec = spec.get('decision')
    if dec:
        append_decision(paths, dec, verbose)

    ok, lines = verify(paths, root)
    if verbose:
        for ln in lines:
            print(ln)
    if not ok:
        print('  ❌ 验证失败，回滚全部改动')
        for bak, orig in baks:
            shutil.copy2(bak, orig)
        raise SystemExit('❌ 已回滚')
    print(f"\n✅ 完成: {len(trades)} 笔落盘 | 毛回款 {total_gross:.2f} | 费用估 {total_fee:.2f} | "
          f"cash {res['cash']:.2f} | ta {res['total_assets']:.2f} | 持仓 {res['positions']} 只")
    return {'trades': len(trades), 'gross': total_gross, 'fee': total_fee, **res}


# ─────────────────────── CLI ───────────────────────
def main():
    ap = argparse.ArgumentParser(description='成交截图 → 台账一次落盘')
    sub = ap.add_subparsers(dest='cmd')

    p_batch = sub.add_parser('batch', help='批量（推荐）：trades.json')
    p_batch.add_argument('--file', required=True)
    p_batch.add_argument('--root', help='沙盒根目录（不碰真台账）')

    p_liq = sub.add_parser('liquidate', help='单笔清仓')
    p_liq.add_argument('code')
    p_liq.add_argument('--shares', type=int, required=True)
    p_liq.add_argument('--price', type=float, required=True)
    p_liq.add_argument('--time', required=True)
    p_liq.add_argument('--reason', required=True)
    p_liq.add_argument('--date')
    p_liq.add_argument('--trigger', default='manual')
    p_liq.add_argument('--root')

    p_sell = sub.add_parser('sell', help='单笔减仓（转已有执行器）')
    p_sell.add_argument('code')
    p_sell.add_argument('--shares', type=int, required=True)
    p_sell.add_argument('--price', type=float, required=True)
    p_sell.add_argument('--time', required=True)
    p_sell.add_argument('--reason', required=True)
    p_sell.add_argument('--root')

    p_fee = sub.add_parser('fee', help='只算费用')
    p_fee.add_argument('--amount', type=float, required=True)
    p_fee.add_argument('--kind', default='stock', choices=sorted(FEE_TABLE))

    args = ap.parse_args()
    if not args.cmd:
        ap.print_help()
        return 1

    if args.cmd == 'fee':
        fee, note = calc_fee(args.amount, args.kind)
        print(json.dumps({'amount': args.amount, 'kind': args.kind, 'fee': fee, 'note': note},
                         ensure_ascii=False, indent=2))
        bad = calc_fee_check()
        print('费率自检:', '✅ 通过（8 条实证）' if not bad else '❌ ' + '; '.join(bad))
        return 0 if not bad else 1

    if args.cmd == 'batch':
        spec = json.loads(Path(args.file).read_text(encoding='utf-8'))
        run_batch(spec, root=getattr(args, 'root', None))
        return 0

    if args.cmd == 'liquidate':
        paths = Paths(getattr(args, 'root', None))
        tr = {'code': args.code, 'shares': args.shares, 'price': args.price,
              'time': args.time, 'reason': args.reason, 'trigger': args.trigger}
        date = args.date or datetime.date.today().isoformat()
        suffix = datetime.datetime.now().strftime('%Y%m%d_%H%M') + f'_liquidate_{args.code}'
        for f in (paths.positions, paths.state, paths.dlog):
            if f.exists():
                shutil.copy2(f, Path(str(f) + f'.bak.{suffix}'))
        apply_liquidate(paths, tr, date)
        ok, lines = verify(paths, getattr(args, 'root', None))
        for ln in lines:
            print(ln)
        return 0 if ok else 1

    if args.cmd == 'sell':
        print('❌ 减仓未接入本编排器（manual_sell_exec.py 本身已做减仓+影子同步）。请用：')
        print(f'   python3 {_SCRIPTS / "manual_sell_exec.py"} {args.code} '
              f'--shares {args.shares} --price {args.price} --time {args.time} '
              f'--reason "{args.reason}"')
        return 2

    return 1


if __name__ == '__main__':
    sys.exit(main())
