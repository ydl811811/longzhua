#!/usr/bin/env python3
"""reversal 分支「现价必须在触发位上方」闸的验证（2026-12-18）。

背景：603305 旭升集团 2026-12-18 09:56 被推「当日最高 12.970 上穿 12.89，
请确认建仓」，但 10:05 实测现价 12.84（在触发位 12.89 下方）、
收盘位置 50%（闸门需 ≥55%）—— 靠当日最高放行、确认闸却按现价算，口径不一致。
pullback 分支早有「现价必须仍在接货区」的闸，reversal 缺 → 本次补上。

用法：
    python3 test_reversal_price_gate.py

原则（skill「验新闸：伪造上游条件，让流程走到目标闸」）：
  - 用例成对：放行用例（新闸不拦）+ 拦截用例（新闸拦，断言拦截文案）。
  - 只测放行不测拦截 = 没验。
  - 断言一律用 str(result)，别用 result[0]（早退分支返回纯字符串，不是元组）。
  - 用内存 state，不复用真 state；跑完恢复被 monkeypatch 的函数。
  - 全程 STOCK_MONITOR_DRY=1（先设再 import，顺序反了失效），
    并且不调 state_save —— 干跑绝不写盘。
"""
import os
import sys
import datetime

os.environ['STOCK_MONITOR_DRY'] = '1'
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import stock_monitor as sm  # noqa: E402

# ── 台账里 603305 的真实条目（触发位 12.89 / SL 11.2）──────────────────
CFG_603305 = {
    'code': '603305', 'name': '旭升集团', 'market': 'sh',
    'signal_type': 'reversal', 'status': 'waiting_reversal',
    'entry_max': 12.89, 'entry_min': 12.33, 'ratio_min': 1.0,
    'confirm_bullish': False, 'confirm_vol_min': 1.2,
    'confirm_close_pos_min': 55, 'confirm_low_floor': 11.233,
    'stop_loss': 11.2, 'take_profit_1': 13.8,
    'order_price': 12.89, 'order_shares': 100,
}

FAKE_DATA = {
    # 09:56 那一轮的真实快照：当日最高 12.97（早盘冲高），现价已回落
    'price': 12.84, 'prev': 12.84, 'open': 12.84,
    'high': 12.97, 'low': 12.71,
    'chg_pct': 0.0, 'vol_ratio': 1.9, 'ratio': 0.0,
    'float_mcap': 148.39e8,
    # 跨日守卫要求 quote_ts 是今日（YYYYMMDD 前 8 位）。
    # 固定写一个今日日期串 —— 测试跑在同一天，时间戳当天有效。
    'quote_ts': datetime.datetime.now().strftime('%Y%m%d') + '095651',
}


def make_state():
    return {'date': '2026-12-18', 'triggered': {}, 'pending': {}}


def run_case(label, data_over, expect_build, expect_substr=None,
             expect_any_push=None):
    """跑一轮 check_watched，返回 (是否符合预期, 说明)。

    expect_build：是否应推**建仓信号**（文案含「请确认建仓」）。
                  注意与「推了别的线」区分 —— 破止损后现价收回会走 V 型反包
                  事件线（设计好的提醒：原参数当日作废，明日重估），
                  那不是建仓指令，不该算成误报。
    expect_any_push：是否应有任何推送（None = 不约束；只用于确认事件线）。
    expect_substr：返回文本里应含的片段。
    """
    pushed = []
    orig_push = sm.send_feishu
    orig_fetch = sm.fetch_stock
    sm.send_feishu = lambda text, emoji='🐉', *a, **k: pushed.append(text)

    def fake_fetch(code, market='sz'):
        d = dict(FAKE_DATA)
        d.update(data_over)
        return d

    sm.fetch_stock = fake_fetch
    try:
        state = make_state()
        res = sm.check_watched('603305', '旭升集团', 'sh', CFG_603305, state)
        text = str(res)
    finally:
        sm.send_feishu = orig_push
        sm.fetch_stock = orig_fetch

    build_hits = [p for p in pushed if '请确认建仓' in p]
    ok = (len(build_hits) > 0) == expect_build
    sub_ok = (expect_substr in text) if expect_substr else True
    any_ok = True
    if expect_any_push is not None:
        any_ok = (len(pushed) > 0) == expect_any_push
    status = 'PASS' if (ok and sub_ok and any_ok) else 'FAIL'
    exp_build_txt = '有' if expect_build else '无'
    any_txt = ''
    if expect_any_push is not None:
        any_txt = '、任意推送期望' + ('有' if expect_any_push else '无')
    print(f"[{status}] {label}")
    print(f"        推送 {len(pushed)} 条（建仓指令 {len(build_hits)} 条，"
          f"期望建仓{exp_build_txt}{any_txt}）")
    print(f"        文本: {text[:150]}")
    if not ok:
        print(f"        ✗ 建仓指令数不符")
    if not sub_ok:
        print(f"        ✗ 文案不含期望片段: {expect_substr}")
    if not any_ok:
        print(f"        ✗ 任意推送数不符")
    return ok and sub_ok and any_ok


def main():
    print("=" * 70)
    print("reversal「现价必须在触发位上方」闸 —— 验证")
    print("=" * 70)

    results = []

    # ── 用例 1（拦截）：复刻 603305 今天 09:56 的场景 ────────────────────
    # 当日最高 12.97 ≥ 12.89（cross_up 成立），但现价 12.84 < 12.89。
    # 改动前会放行推「反弹确认」；改动后必须拦。
    results.append(run_case(
        "用例1 拦截：当日最高上穿但现价回落到触发位下方（603305 今日真实场景）",
        {}, expect_build=False,
        expect_substr='现价已回落至触发位下方'))

    # ── 用例 2（放行）：现价真的站在触发位上方 ─────────────────────────
    # 现价 12.95 ≥ 12.89，且收盘位置 (12.95-12.71)/(12.97-12.71)=92% ≥55%、
    # 量比 1.9 ≥1.2 → 确认闸全过 → 应推送。
    results.append(run_case(
        "用例2 放行：现价 12.95 站在触发位上方且确认闸全过",
        {'price': 12.95, 'chg_pct': 0.86},
        expect_build=True,
        expect_substr='反弹确认'))

    # ── 用例 3（拦截）：现价在触发位上方但确认闸不过（收盘位置低）──────
    # 现价 12.90 ≥ 12.89，但收盘位置 (12.90-12.71)/(12.97-12.71)=73%… 用更高低
    # 来把收盘位置压到 55% 以下：low=12.95 时 (12.90-12.95) 负 → 用 low=12.88,
    # high=12.97 → (12.90-12.88)/(12.97-12.88)=22% < 55% → 应被确认闸拦。
    results.append(run_case(
        "用例3 拦截：现价在触发位上方但收盘位置不足（确认闸生效，非新闸）",
        {'price': 12.90, 'low': 12.88, 'chg_pct': 0.16},
        expect_build=False,
        expect_substr='收盘位置偏低'))

    # ── 用例 4（拦截）：现价远在触发位下方，且未上穿 ───────────────────
    # prev 12.84 < 12.89，high 12.70 < 12.89 → cross_up 不成立 → 应报「等反弹上穿」
    results.append(run_case(
        "用例4 拦截：完全未上穿（走等反弹上穿分支）",
        {'price': 12.70, 'high': 12.70, 'low': 12.60, 'chg_pct': -1.09},
        expect_build=False,
        expect_substr='等反弹上穿'))

    # ── 用例 5（拦截）：量比不足 → 确认闸拦 ────────────────────────────
    # 现价 12.95 在上方、收盘位置 92% 过，但量比 1.0 < 1.2 → 放量闸拦。
    results.append(run_case(
        "用例5 拦截：现价在触发位上方但量比不足 1.2（放量闸生效）",
        {'price': 12.95, 'vol_ratio': 1.0, 'chg_pct': 0.86},
        expect_build=False,
        expect_substr='放量'))

    # ── 用例 6（拦截）：跌破止损 → 不推建仓指令 ───────────────────────
    # 当日最低 11.10 < SL 11.2 且现价 12.84 收回下沿 → 走 V 型反包**事件线**
    # （设计好的提醒：原参数当日作废，明日重估），不是建仓指令。
    # 所以这里断言「不推建仓信号」，而不是「0 条推送」。
    results.append(run_case(
        "用例6 拦截：当日最低跌破止损 11.2（不推建仓指令；走 V 型反包提醒线）",
        {'price': 12.84, 'low': 11.10, 'chg_pct': 0.0},
        expect_build=False,
        expect_any_push=True,
        expect_substr='V 型反包'))

    print("\n" + "=" * 70)
    passed = sum(1 for r in results if r)
    print(f"结果：{passed}/{len(results)} PASS")
    print("=" * 70)
    return 0 if passed == len(results) else 1


if __name__ == '__main__':
    sys.exit(main())