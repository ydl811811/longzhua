#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""固收台账监控 —— 独立于股票监控的第二个 cron 入口。

盯三件事：
  1. 付息日临近（默认提前 N 天提醒，带上这笔利息有多少）
  2. 久期敞口告警（30Y 曲线较上次估值移动超过阈值 → 账面收益受威胁）
  3. 货基赎回限制（redeemable_now=false 时持续提醒，避免把这笔钱当现金）

用法:
  python3 fi_monitor.py            # 检查并推送
  python3 fi_monitor.py --dry-run # 只打印，不推送
  python3 fi_monitor.py --self-test
"""

import argparse
import json
import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, '/home/yu/.hermes/skills/trading/personal-asset-reconciliation/scripts')
import bond_price as bp  # noqa: E402

import yaml  # noqa: E402

FIXED_DIR = Path('/home/yu/.hermes/fixed-income')
STATE = FIXED_DIR / 'fixed_income_state.yaml'
CURVE = FIXED_DIR / 'curve.json'
STATE_FILE = FIXED_DIR / 'fi_monitor_state.json'

COUPON_WARN_DAYS = 7        # 付息日前 N 天开始提醒
CURVE_MOVE_WARN_BP = 15.0   # 30Y 曲线较上次估值移动超过多少 bp 就提醒


def load():
    with open(STATE, encoding='utf-8') as f:
        st = yaml.safe_load(f)
    curve = {}
    if CURVE.exists():
        curve = {float(k): float(v) for k, v in json.load(open(CURVE, encoding='utf-8')).items()}
    return st, curve


def load_state_file():
    if STATE_FILE.exists():
        return json.load(open(STATE_FILE, encoding='utf-8'))
    return {}


def save_state_file(s):
    STATE_FILE.write_text(json.dumps(s, ensure_ascii=False, indent=1), encoding='utf-8')


def d(s):
    y, m, dd = (int(x) for x in s.split('-'))
    return date(y, m, dd)


def build_alerts(st, curve, prev):
    """返回 (alerts, new_state)。一条 alert = (key, level, text)。"""
    alerts = []
    today = date.today()
    ns = {'last_run': str(today), 'fired': {}}
    fired = prev.get('fired', {})

    # ── 1. 付息日临近 ──
    for b in st.get('bonds') or []:
        code = b['code']
        for c in b.get('coupon_schedule') or []:
            if c.get('status') != 'pending':
                continue
            cd = d(c['date'])
            days = (cd - today).days
            if 0 <= days <= COUPON_WARN_DAYS:
                key = f"coupon_{code}_{c['date']}"
                if key in fired:
                    continue
                alerts.append((
                    key, 'info',
                    f"【付息临近】{b['name']}({code}) {cd} 到期付息 {c['amount']:,.2f} 元"
                    f"（还有 {days} 天）\n"
                    f"  票息 {b['terms']['coupon_rate']}% · 面值 {b['terms']['face_value']:,.0f} · "
                    f"剩余 {b['valuation']['remaining_years']:.1f} 年\n"
                    f"  这笔是已实现收益（现金到账），与账面浮盈分开算"
                ))
                ns['fired'][key] = str(today)

    # ── 2. 久期敞口告警：曲线移动 ──
    port = st.get('portfolio') or {}
    be = port.get('yield_to_zero_return') or {}
    base_now = be.get('curve_30y_now')
    if base_now is not None:
        curve30 = curve.get(30.0)
        if curve30 is not None:
            move_bp = (curve30 - base_now) * 100
            if abs(move_bp) >= CURVE_MOVE_WARN_BP:
                key = f"curve_move_{int(move_bp)}"
                if key not in fired:
                    direction = '上行' if move_bp > 0 else '下行'
                    # 重算组合市值
                    tot_mv = 0.0
                    settle = date.today()
                    for b in st.get('bonds') or []:
                        t = b['terms']
                        r, _ = bp.price_from_curve(
                            t['face_value'], t['coupon_rate'], d(t['last_coupon_date']),
                            d(t['next_coupon_date']), d(t['maturity']), settle, curve)
                        tot_mv += r['dirty']
                    cost = port.get('cost_total', 0)
                    intr = port.get('coupons_received_total', 0)
                    ret = tot_mv - cost + intr
                    alerts.append((
                        key, 'warn' if move_bp > 0 else 'info',
                        f"【久期告警】30Y 国债收益率 {direction} {abs(move_bp):.1f}bp"
                        f"（{base_now}% → {curve30}%）\n"
                        f"  债券组合市值 {tot_mv:,.2f}，持有收益 {ret:+,.2f}\n"
                        f"  组合修正久期 {port.get('modified_duration_weighted', 0):.1f} 年；"
                        f"收益率再上行 {max(0, be.get('breakeven_gap_bp', 0) - move_bp):.1f}bp 则账面收益归零"
                    ))
                    ns['fired'][key] = str(today)

    # ── 3. 货基赎回限制 ──
    acc = st.get('accounts') or {}
    wf = acc.get('wealth_fund') or {}
    liq = wf.get('liquidity') or {}
    if liq.get('redeemable_now') is False:
        key = 'fund_locked'
        if key not in fired:
            alerts.append((
                key, 'warn',
                f"【流动性受限】{wf.get('product_name')} 市值 {wf.get('market_value', 0):,.2f} 元"
                f"当前不可赎回\n"
                f"  {liq.get('restriction_note', '')}\n"
                f"  这笔钱不能算进「现金充裕度」，规划用钱前先查可赎份额"
            ))
            ns['fired'][key] = str(today)

    return alerts, ns


def send(text):
    """推送。复用股票监控 relay 的飞书投递（send_dm），双会话落地与股票信号一致。"""
    try:
        sys.path.insert(0, '/home/yu/.hermes/scripts')
        from stock_monitor_relay import send_dm, get_home_chat_id, dm_enabled, EXTRA_TARGETS
        targets = []
        dm_cid = get_home_chat_id()
        if dm_cid and dm_enabled():
            targets.append(('DM', dm_cid))
        for cid in EXTRA_TARGETS:
            targets.append(('群', cid))
        if not targets:
            targets = [('DM', dm_cid)] if dm_cid else []
        if not targets:
            raise RuntimeError('无可用推送目标')
        any_ok = False
        for label, cid in targets:
            ok = send_dm(text, chat_id=cid)
            print(f'[fi_relay] {label} 投递 {"成功" if ok else "失败"}')
            any_ok = any_ok or ok
        return any_ok
    except Exception as e:
        out = FIXED_DIR / 'alerts_outbox.txt'
        with open(out, 'a', encoding='utf-8') as f:
            f.write(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} =====\n{text}\n")
        print(f'[relay不可用，落盘] {type(e).__name__}: {e} → {out}')
        return False


def self_test():
    st, curve = load()
    print('=' * 70)
    print('自检：造四种场景确认告警逻辑')
    print('=' * 70)
    import copy
    ok = True

    # 场景1：付息日临近
    s = copy.deepcopy(st)
    soon = (date.today() + timedelta(days=3)).isoformat()
    s['bonds'][0]['coupon_schedule'] = [{'date': soon, 'amount': 544.50, 'status': 'pending'}]
    a, _ = build_alerts(s, curve, {})
    hit = any('付息临近' in t for _, _, t in a)
    print(f"  [{'PASS' if hit else 'FAIL'}] 场景1 付息日 3 天内 → 触发告警")
    ok = ok and hit

    # 场景2：已 fire 过不重复
    a2, _ = build_alerts(s, curve, {'fired': {f'coupon_{s["bonds"][0]["code"]}_{soon}': 'x'}})
    hit2 = not any('付息临近' in t for _, _, t in a2)
    print(f"  [{'PASS' if hit2 else 'FAIL'}] 场景2 同日重跑不重复告警")
    ok = ok and hit2

    # 场景3：曲线不动不告警
    a3, _ = build_alerts(st, curve, {})
    hit3 = not any('久期告警' in t for _, _, t in a3)
    print(f"  [{'PASS' if hit3 else 'FAIL'}] 场景3 曲线未动 → 不报久期告警")
    ok = ok and hit3

    # 场景4：曲线大幅上行 → 告警
    c2 = dict(curve); c2[30.0] = curve.get(30.0, 1.95) + 0.25
    a4, _ = build_alerts(st, c2, {})
    hit4 = any('久期告警' in t for _, _, t in a4)
    print(f"  [{'PASS' if hit4 else 'FAIL'}] 场景4 30Y 上行 25bp → 触发久期告警")
    ok = ok and hit4

    # 场景5：货基受限 → 告警
    hit5 = any('流动性受限' in t for _, _, t in a3)
    print(f"  [{'PASS' if hit5 else 'FAIL'}] 场景5 货基赎回受限 → 触发提醒")
    ok = ok and hit5

    print()
    print('✅ 自检全部通过' if ok else '❌ 自检未通过')
    return 0 if ok else 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--self-test', action='store_true')
    args = ap.parse_args()

    if args.self_test:
        return self_test()

    st, curve = load()
    prev = load_state_file()
    alerts, ns = build_alerts(st, curve, prev)

    if not alerts:
        print(f"[{date.today()}] 无新告警")
        ns['fired'] = {**prev.get('fired', {}), **ns.get('fired', {})}
        save_state_file(ns)
        return 0

    for key, level, text in alerts:
        print(f'--- [{level}] {key} ---')
        print(text)
        if not args.dry_run:
            send(text)
    if not args.dry_run:
        ns['fired'] = {**prev.get('fired', {}), **ns.get('fired', {})}
        save_state_file(ns)
    print(f'\n共 {len(alerts)} 条告警{"（dry-run，未推送）" if args.dry_run else "（已推送）"}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
