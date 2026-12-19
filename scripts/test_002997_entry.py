#!/usr/bin/env python3
"""002997 自主观察条目的接入验证（2026-12-18，老大定 C）。

验的是「条目进了 monitor_watched.yaml 之后，监控脚本按预期评估它」：
  ① 台账条目字段自洽（价格链、风险额度）
  ② 不触发时静默（现价在接货区上方 → 只报「等待回调下穿」）
  ③ 触发时放行（当日最低下穿 entry_max + 缩量 + 不破下沿 + 连续 2 轮）
  ④ 缩量闸生效（放量回踩不接）
  ⑤ 下沿作废闸生效（当日最低破 23.30 → 不接）
  ⑥ 追高不触发（现价已回到触发位上方 → 不出建仓指令）
  ⑦ relay 通道检查：触发段文本里确实含 002997（relay 靠 stdout 触发段转发）

原则（skill「验新闸：伪造上游条件」+「验收要覆盖 relay 通道」）：
  - 用例成对，放行+拦截都要测
  - STOCK_MONITOR_DRY=1 先设再 import；不调 state_save，不污染磁盘 state
  - 断言用 str(result)，不用 result[0]
"""
import os
import sys
import datetime

os.environ['STOCK_MONITOR_DRY'] = '1'
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import yaml  # noqa: E402
import stock_monitor as sm  # noqa: E402

WATCH = os.path.expanduser('~/.hermes/stock-portfolio/monitor_watched.yaml')


def load_cfg():
    d = yaml.safe_load(open(WATCH, encoding='utf-8'))
    for x in d['watched']:
        if str(x.get('code')) == '002997':
            return x
    raise SystemExit('002997 不在 monitor_watched.yaml')


def make_state():
    return {'date': datetime.datetime.now().strftime('%Y-%m-%d'),
            'triggered': {}, 'pending': {}}


BASE = {
    'price': 23.5, 'prev': 24.0, 'open': 23.9,
    'high': 24.0, 'low': 23.5,
    'chg_pct': -2.08, 'vol_ratio': 0.8, 'ratio': 0.0,
    'float_mcap': 50.63e8,
    'quote_ts': datetime.datetime.now().strftime('%Y%m%d') + '104300',
}


def run(cfg, data_over, label, expect_build, expect_substr=None, state=None):
    pushed = []
    orig_push, orig_fetch = sm.send_feishu, sm.fetch_stock
    sm.send_feishu = lambda text, emoji='🐉', *a, **k: pushed.append(text)

    def fake_fetch(code, market='sz'):
        d = dict(BASE)
        d.update(data_over)
        return d

    sm.fetch_stock = fake_fetch
    try:
        st = state if state is not None else make_state()
        res = sm.check_watched('002997', cfg.get('name', '瑞鹄模具'), 'sz', cfg, st)
        text = str(res)
    finally:
        sm.send_feishu, sm.fetch_stock = orig_push, orig_fetch

    builds = [p for p in pushed if '请确认建仓' in p]
    ok = (len(builds) > 0) == expect_build
    sub_ok = (expect_substr in text) if expect_substr else True
    print(f"[{'PASS' if (ok and sub_ok) else 'FAIL'}] {label}")
    print(f"        建仓指令 {len(builds)} 条（期望{'有' if expect_build else '无'}）"
          f"{'  文本: ' + text[:130] if expect_substr else ''}")
    if not ok:
        print("        ✗ 建仓指令数不符")
    if not sub_ok:
        print(f"        ✗ 文案不含: {expect_substr}")
    return ok and sub_ok, text, pushed


def main():
    cfg = load_cfg()
    results = []

    print("=" * 70)
    print("002997 自主观察条目 —— 接入验证")
    print("=" * 70)

    # ── ① 台账字段自洽 ───────────────────────────────────────────────
    print("\n[台账自洽]")
    chain = (cfg['stop_loss'] < cfg['confirm_low_floor'] <= cfg['entry_min']
             <= cfg['entry_max'] < cfg['take_profit_1']
             < cfg['take_profit_2'] < cfg['take_profit_3'])
    risk = (cfg['entry_max'] - cfg['stop_loss']) * 100
    risk_ok = risk <= 393
    pos_ok = cfg['order_shares'] * cfg['order_price'] / 39304.52 * 100 <= 10
    print(f"[{'PASS' if chain else 'FAIL'}] 价格链 SL < floor ≤ entry_min ≤ entry_max < TP1 < TP2 < TP3")
    print(f"[{'PASS' if risk_ok else 'FAIL'}] 一手风险 {risk:.0f} 元 ≤ 1% 上限 393 元")
    print(f"[{'PASS' if pos_ok else 'FAIL'}] 仓位 {cfg['order_shares']} 股 = "
          f"{cfg['order_shares'] * cfg['order_price'] / 39304.52 * 100:.1f}% 总资产 ≤ 10%")
    results += [chain, risk_ok, pos_ok]

    # ── ② 不触发：现价在接货区上方（今日实况 24.19）──────────────────
    print()
    ok, _, _ = run(cfg, {'price': 24.19, 'prev': 23.88, 'open': 24.10,
                          'high': 24.66, 'low': 23.91, 'chg_pct': 1.30,
                          'vol_ratio': 2.29},
                   "② 不触发：现价 24.19 在接货区上方（今日实况）",
                   expect_build=False)
    results.append(ok)

    # ── ③ 拦截：跌破接货区下沿 23.30 ─────────────────────────────────
    # ⚠ prev 必须 ≥ entry_max 23.9，cross_down（昨收在上方 → 今日下穿）才成立。
    #   prev=23.88 < 23.9 时 cross_down 不成立 → 走「此前已跌破，非今日下穿」分支，
    #   测不到接货区下沿闸（2026-12-18 实测踩到）。
    print()
    ok, _, _ = run(cfg, {'price': 23.10, 'prev': 24.0, 'open': 23.90,
                          'high': 24.0, 'low': 23.10, 'chg_pct': -3.75,
                          'vol_ratio': 0.8},
                   "③ 拦截：跌破接货区下沿 23.30（不接）",
                   expect_build=False, expect_substr='跌破接货区下沿')
    results.append(ok)

    # ── ③b 拦截：当日最低破 23.30 但现价回到接货区内 ────────────────
    # 当日最低破下沿 → 走 V 型反包**事件线**（设计好的提醒：原参数当日作废，
    # 明日重估），发生在穿越判定之前 → 不会走到 confirm_gate 的下沿闸。
    # 所以断言是「不推建仓指令 + 推 V 型反包提醒」，不是「文案含不破区间下沿」。
    print()
    ok, text, pushed = run(cfg, {'price': 23.50, 'prev': 24.0, 'open': 23.90,
                                  'high': 24.0, 'low': 23.20, 'chg_pct': -2.08,
                                  'vol_ratio': 0.8},
                           "③b 拦截：当日最低破 23.30（下沿作废 → V 型反包提醒，不推建仓）",
                           expect_build=False, expect_substr='V 型反包')
    results.append(ok)

    # ── ④ 拦截：放量回踩（量比 1.5 > 1.1）────────────────────────────
    print()
    ok, _, _ = run(cfg, {'price': 23.60, 'prev': 24.0, 'open': 23.9,
                          'high': 24.0, 'low': 23.55, 'chg_pct': -1.67,
                          'vol_ratio': 1.5},
                   "④ 拦截：缩量闸 —— 量比 1.5 > 1.1（放量回踩不接）",
                   expect_build=False, expect_substr='缩量')
    results.append(ok)

    # ── ⑤ 放行（第一轮）：下穿 23.90 + 缩量 0.8 + 不破 23.30 ─────────
    # 连续确认闸 confirm_rounds=2 → 第一轮应报「条件已满足，连续确认中」
    print()
    st = make_state()
    ok, text, _ = run(cfg, {'price': 23.60, 'prev': 24.0, 'open': 23.9,
                             'high': 24.0, 'low': 23.55, 'chg_pct': -1.67,
                             'vol_ratio': 0.8},
                      "⑤ 放行准备：第 1 轮（连续确认闸应挡住）",
                      expect_build=False, expect_substr='连续确认中', state=st)
    results.append(ok)

    # ── ⑥ 放行（第二轮）：把第 1 轮的 state 传进来 → 应推建仓 ────────
    # ⚠ 必须传更新后的 state（res[1]），用旧 state → 去重检查读不到 → 误判首次
    print()
    ok, text, pushed = run(cfg, {'price': 23.60, 'prev': 24.0, 'open': 23.9,
                                  'high': 24.0, 'low': 23.55, 'chg_pct': -1.67,
                                  'vol_ratio': 0.8},
                           "⑥ 放行：第 2 轮（连续确认成立 → 推建仓信号）",
                           expect_build=True, expect_substr='建仓信号',
                           state=st)
    results.append(ok)

    # ── ⑦ relay 通道：触发段文本必须含 002997 ────────────────────────
    print()
    relay_ok = any('002997' in p for p in pushed)
    print(f"[{'PASS' if relay_ok else 'FAIL'}] ⑦ relay 通道：触发段含 002997"
          f"（relay 靠 stdout 触发段转发，只验 webhook 不算完）")
    results.append(relay_ok)

    # ── ⑧ 追高拦截：现价回到触发位上方（cross_down 但现价 > trigger）──
    print()
    ok, _, _ = run(cfg, {'price': 23.95, 'prev': 24.0, 'open': 23.9,
                          'high': 24.0, 'low': 23.60, 'chg_pct': -0.21,
                          'vol_ratio': 0.8},
                   "⑧ 拦截：现价已回到触发位上方（不追高）",
                   expect_build=False)
    results.append(ok)

    print("\n" + "=" * 70)
    passed = sum(1 for r in results if r)
    print(f"结果：{passed}/{len(results)} PASS")
    print("=" * 70)
    return 0 if passed == len(results) else 1


if __name__ == '__main__':
    sys.exit(main())
