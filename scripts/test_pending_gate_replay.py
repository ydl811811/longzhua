#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""test_pending_gate_replay.py —— confirm_rounds 连续确认闸的「重放」回归测试

**问题（2026-12-21 老大发现）**：600900 长江电力今天推了 4 次同款建仓信号
（10:55 / 11:05 / 11:15 / 11:25，全是「当日最低 30.11~30.17 下穿 30.32」）。

**根因**：`state_pending_gate` 在放行时执行 `pend.pop(code)` 把连续确认计数清零，
下一轮 cron 又从 1 重新数 → 数到 2 又放行 → 每 5 分钟重放一次。
与 `state_should_trigger` 的「条件成立即推、不当日去重」（2026-11-18 老大定的语义）
叠加 = 条件持续成立就无限刷屏。

**影响面**：全池 8 只带 `confirm_rounds: 2` 的 pullback 候选
（600900 / 159928 / 002997 / 605068 / 603158 / 603637 / 002979 / 002674）。

**修法**：放行后不清零 pending，改为标记「已放行」；条件仍成立时静默；
条件失效（state_pending_clear）时标记一并清除 → 下次重新计数、重新放行。

**必须保住的旧语义**（2026-11-18 / test_repeat_notify.py 已锁定）：
  - 条件失效后再次成立 → 仍要推（不是永久静默）
  - 跨日 → 仍要推
  - 不带 confirm_rounds（默认 1）→ 行为完全不变，每轮都推

跑法：python3 ~/.hermes/scripts/test_pending_gate_replay.py
"""
import sys
import os
import hashlib
import tempfile
import json
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import stock_monitor as sm

# 正式候选池指纹基线：跑完全部用例再比对（防测试误改正式池）
_WATCHED = os.path.expanduser('~/.hermes/stock-portfolio/monitor_watched.yaml')
_WATCH_SHA0 = hashlib.sha256(open(_WATCHED, 'rb').read()).hexdigest()

SENT = []
sm.send_feishu = lambda msg, emoji='🐉': SENT.append((emoji, msg))


def _mk(price, prev, high, low, ratio=1.5):
    # 2026-12-22 修：quote_ts 原来硬编码 '20261221100000'，跨日后被 stock_monitor
    # 的「行情快照非今日」守卫拦掉 → C2/C7/C8 三例假失败。
    # 改成动态取当天，保证用例在任何一天跑都有效。
    _today = datetime.now().strftime('%Y%m%d')
    return {'price': price, 'prev': prev, 'open': price, 'high': high, 'low': low,
            'chg_pct': (price / prev - 1) * 100 if prev else 0.0, 'volume': 1000,
            'ratio': ratio, 'buy_vols': [1] * 5, 'sell_vols': [1] * 5,
            'quote_ts': _today + '100000'}


FAILS = []


def check(name, cond, detail=''):
    print(('PASS  ' if cond else 'FAIL  ') + name + (('  | ' + str(detail)) if detail and not cond else ''))
    if not cond:
        FAILS.append(name)


# ── A. state_pending_gate 的直接单测（不依赖行情） ────────────────────
print('=== A. state_pending_gate 行为 ===')


def fresh_state():
    import datetime
    return {'date': datetime.datetime.now().strftime('%Y-%m-%d'), 'triggered': {}}


st = fresh_state()
ok1, msg1 = sm.state_pending_gate(st, '600900', 'pullback', 2)
check('A1 第1轮 → 不放行', ok1 is False, msg1)
ok2, msg2 = sm.state_pending_gate(st, '600900', 'pullback', 2)
check('A2 第2轮 → 放行', ok2 is True, msg2)
# ★ 关键：放行后 pending 不能被清零，否则下一轮又从 1 数 → 重放
pend = st.get('pending') or {}
check('A3 放行后 pending 保留标记（不清零）',
      '600900' in pend and (pend['600900'].get('fired') or pend['600900'].get('rounds')) is not None,
      pend)
ok3, msg3 = sm.state_pending_gate(st, '600900', 'pullback', 2)
check('A4 放行后再调用 → 不再放行（防重放）', ok3 is False, msg3)
check('A5 放行后再调用 → 提示是「已推送过」而不是「1/2 轮」',
      '已推' in str(msg3) or '不重复' in str(msg3), msg3)

# 条件失效后清标记 → 能重新计数
sm.state_pending_clear(st, '600900')
ok4, msg4 = sm.state_pending_gate(st, '600900', 'pullback', 2)
check('A6 条件失效清标记后再调用 → 重新从 1/2 轮开始（不是直接放行）',
      ok4 is False and '1/2' in str(msg4), msg4)
ok5, _ = sm.state_pending_gate(st, '600900', 'pullback', 2)
check('A7 重新计数第2轮 → 放行', ok5 is True)

# ── B. 不带 confirm_rounds 的行为不变 ────────────────────────────────
print()
print('=== B. 默认 rounds=1 行为不变 ===')
st2 = fresh_state()
r1 = sm.state_pending_gate(st2, 'X', 'pullback', None)
r2 = sm.state_pending_gate(st2, 'X', 'pullback', None)
r3 = sm.state_pending_gate(st2, 'X', 'pullback', 1)
# 返回值是 tuple (放行?, 提示) —— 不能用 `is True` 判断
check('B1 rounds=None → 恒放行', r1[0] is True and r2[0] is True and r3[0] is True,
      (r1, r2, r3))

# ── C. 端到端：check_watched 连跑多轮，只推一次 ───────────────────────
print()
print('=== C. 端到端 check_watched ===')
WATCH = {'code': '999003', 'name': '测试候选', 'entry_max': 1.0, 'entry_min': 0.98,
         'ratio_min': 0, 'stop_loss': 0.90, 'signal_type': 'pullback',
         'status': 'waiting_pullback', 'confirm_rounds': 2}
QUAL = _mk(0.99, 1.05, 1.05, 0.98)   # 下穿成立 + 现价在接货区内
NOQ = _mk(1.02, 1.05, 1.05, 1.01)    # 未下穿

sm.fetch_stock = lambda code, market='sz': dict(QUAL)


def run(cfg, data, state):
    sm.fetch_stock = lambda code, market='sz': dict(data)
    before = len(SENT)
    r = sm.check_watched(cfg['code'], cfg['name'], 'sz', cfg, state)
    msg = r[0] if isinstance(r, tuple) else r
    new_state = r[1] if isinstance(r, tuple) else state
    return len(SENT) > before, msg, new_state


st3 = fresh_state()
f1, m1, st3 = run(WATCH, QUAL, st3)
check('C1 第1轮 → 不推（连续确认中）', not f1, m1)
f2, m2, st3 = run(WATCH, QUAL, st3)
check('C2 第2轮 → 推', f2, m2)
f3, m3, st3 = run(WATCH, QUAL, st3)
check('C3 第3轮 → 不再推（同一条件持续成立）', not f3, m3)
f4, m4, st3 = run(WATCH, QUAL, st3)
check('C4 第4轮 → 仍不推', not f4, m4)

# 条件失效（未下穿）后再成立 → 应重新推（保住 A4 旧语义）
f5, m5, st3 = run(WATCH, NOQ, st3)
check('C5 条件失效轮 → 不推', not f5, m5)
f6, m6, st3 = run(WATCH, QUAL, st3)
check('C6 条件失效后再成立 → 重新计数（不立即推）', not f6, m6)
f7, m7, st3 = run(WATCH, QUAL, st3)
check('C7 重新成立第2轮 → 推', f7, m7)

# 不带 confirm_rounds 的候选 → 每轮都推（2026-11-18 语义不变）
WATCH_R1 = {**WATCH, 'code': '999004', 'name': '测试候选1轮', 'confirm_rounds': 1}
st4 = fresh_state()
g1, _, st4 = run(WATCH_R1, QUAL, st4)
g2, _, st4 = run(WATCH_R1, QUAL, st4)
g3, _, st4 = run(WATCH_R1, QUAL, st4)
check('C8 rounds=1 → 每轮都推（2026-11-18 语义不变）', g1 and g2 and g3)

# ── D. 正式池未被改动 ────────────────────────────────────────────────
print()
print('=== D. 正式候选池未被改动 ===')
import yaml
sha_now = hashlib.sha256(open(_WATCHED, 'rb').read()).hexdigest()
check('D1 正式池文件跑测试后未变（sha256）', sha_now == _WATCH_SHA0,
      (_WATCH_SHA0[:8], sha_now[:8]))
W = yaml.safe_load(open(_WATCHED, encoding='utf-8'))
codes = [str(x.get('code')) for x in (W.get('watched') or [])]
check('D2 池内无测试假码泄漏', '999003' not in codes and '999004' not in codes)

print()
print(f'总计 {len(FAILS)} 失败' if FAILS else 'ALL PASS')
sys.exit(1 if FAILS else 0)
