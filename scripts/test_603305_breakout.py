#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""603305 B案（突破 13.20）监控脚本故障注入测试 —— 放行/拦截 成对。

用法：/usr/bin/python3 /home/yu/.hermes/scripts/test_603305_breakout.py
"""
import datetime as dtmod
import importlib.util
import os
import sys

os.environ['STOCK_MONITOR_DRY'] = '1'
os.environ['603305_BREAKOUT_FORCE'] = '1'
sys.path.insert(0, '/home/yu/.hermes/scripts')

spec = importlib.util.spec_from_file_location(
    'bw', '/home/yu/.hermes/scripts/603305_breakout_watch.py')
bw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bw)

TODAY = dtmod.datetime.now().strftime('%Y-%m-%d')
sent = []
bw.send_feishu = lambda t, e='x': sent.append((e, t))
bw.save_state = lambda s: None


def fake_q(price, prev, high, low, vr):
    return {'price': price, 'prev': prev, 'open': prev, 'high': high, 'low': low,
            'vol_ratio': vr, 'quote_ts': dtmod.datetime.now().strftime('%Y%m%d') + '130000',
            'chg_pct': 0.0}


def run_after_close(q, state=None):
    """跑收盘后分支（15:30）"""
    sent.clear()
    bw.fetch_tencent = lambda c=None, q=q: q
    bw.fetch_close = lambda: (q['price'], TODAY)
    bw.load_state = lambda s=None: dict(state or {})

    class FakeDT(dtmod.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 21, 15, 30)
    bw.datetime = FakeDT
    bw.main()
    return len(sent)


def run_intraday(q, state=None):
    """跑盘中分支（13:30）"""
    sent.clear()
    bw.fetch_tencent = lambda c=None, q=q: q
    bw.fetch_close = lambda: (None, None)
    bw.load_state = lambda s=None: dict(state or {})

    class FakeDT(dtmod.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 21, 13, 30)
    bw.datetime = FakeDT
    bw.main()
    return len(sent)


CASES_CLOSE = [
    ('未突破 13.00 < 13.20',      fake_q(13.00, 12.56, 13.13, 12.54, 1.5), 0),
    ('突破但量比 0.9 < 1.2',      fake_q(13.30, 12.56, 13.50, 12.20, 0.9), 0),
    # 强度闸：收盘 13.21 刚摸到 13.20，当日高 13.50 → 强度 4% < 25% → 拦
    ('突破强度不足（13.21/高13.50）', fake_q(13.21, 12.56, 13.50, 12.20, 1.8), 0),
    # 收盘水平闸：13.25 ≥ 13.20 但 < 13.30 → 拦（收在关口附近不算站稳）
    ('收盘水平不足（13.25）',       fake_q(13.25, 12.56, 13.40, 12.50, 1.8), 0),
    ('临界 13.19 < 13.20',        fake_q(13.19, 12.56, 13.50, 12.20, 1.8), 0),
    ('全通过 13.30/1.8/强度33%',   fake_q(13.30, 12.56, 13.50, 12.50, 1.8), 1),
    ('全通过 13.42/1.8/强度100%',  fake_q(13.42, 12.56, 13.42, 12.50, 1.8), 1),
]

CASES_RETEST = [
    ('回踩破 13.00 → 假突破取消', 12.95, 13.05, 1),
    ('回踩 13.02 不破 → 建仓指令', 13.02, 13.08, 1),
]

ok = True
print('=== 阶段1：突破判定（收盘后分支）===')
for name, q, expect in CASES_CLOSE:
    got = run_after_close(q)
    flag = '✅' if got == expect else '❌'
    if got != expect:
        ok = False
    print(f'  {flag} {name}: 推送 {got} 条 (期望 {expect})')
    if sent:
        print(f'       → {sent[0][1][:78]}')

print()
print('=== 阶段2：次日回踩确认 ===')
for name, low, price, expect in CASES_RETEST:
    q = fake_q(price, 13.30, 13.35, low, 1.8)
    got = run_intraday(q, state={'stage': 'breakout_confirmed',
                                 'breakout_date': '2026-12-20'})
    flag = '✅' if got == expect else '❌'
    if got != expect:
        ok = False
    print(f'  {flag} {name}: 推送 {got} 条 (期望 {expect})')
    if sent:
        print(f'       → {sent[0][1][:78]}')

print()
print('=== 阶段3：突破当日不应推建仓指令 ===')
q = fake_q(13.30, 12.56, 13.50, 12.50, 1.8)
got = run_intraday(q, state={'stage': 'breakout_confirmed', 'breakout_date': TODAY})
flag = '✅' if got == 0 else '❌'
if got != 0:
    ok = False
print(f'  {flag} 突破当日盘中: 推送 {got} 条 (期望 0)')

print()
print('全部用例通过 ✅' if ok else '有用例失败 ❌')
sys.exit(0 if ok else 1)
