#!/usr/bin/env python3
"""observe_scan.py 2026-12-22 两处口径修复的回归测试。

修复内容：
  ① 量比盘中折算 —— 原「当日累计量 ÷ 20 日全天均量」盘中必然偏低，
     导致 volume_ratio_min 条件在盘中几乎永远判否。
     新口径：折算全日量 = 累计量 ÷ 已过交易分钟 × 240，再 ÷ 20 日均量。
  ② STALE 取近端 ref —— 原 `min(r for r in refs)` 取数值最小，
     永远选 low_anchor，把「距低点锚的涨幅」误当「距触发位」。
     新口径：取距现价最近的 ref。

用法：python3 ~/.hermes/scripts/test_observe_scan_fixes.py
"""
import importlib.util
import os
import sys
from datetime import datetime, time as dtime

SCRIPTS = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location(
    "obs", os.path.join(SCRIPTS, "observe_scan.py"))
obs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(obs)

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  {'✅' if cond else '❌'} {name}" + (f"  [{detail}]" if detail else ""))


# ─────────────────────────────────────────────────────────────
# ① 交易分钟折算
# ─────────────────────────────────────────────────────────────
print("\n【①】_trading_minutes_elapsed")
cases = [
    (dtime(9, 30), 0, "开盘"),
    (dtime(9, 45), 15, "开盘15分钟"),
    (dtime(10, 30), 60, "整点"),
    (dtime(11, 30), 120, "午休前"),
    (dtime(12, 30), 120, "午休中不累加"),
    (dtime(13, 30), 150, "下午开盘30分钟"),
    (dtime(15, 0), 240, "收盘全天"),
]
for t, expect, label in cases:
    got = obs._trading_minutes_elapsed(datetime(2026, 12, 22, t.hour, t.minute))
    check(f"{label} {t} → {expect}分钟", got == expect, f"got {got}")


# ─────────────────────────────────────────────────────────────
# ② 盘中量比折算（mock 分时接口）
# ─────────────────────────────────────────────────────────────
print("\n【②】盘中量比折算口径")


def make_klines(vols, last_date="2026-12-21", n_hist=20):
    """造 20 根已收盘 + 1 根当日未完成。volume 单位=股。"""
    ks = []
    for i in range(n_hist):
        ks.append({"date": f"2026-11-{i+1:02d}", "open": 10, "close": 10,
                   "high": 10, "low": 10, "volume": vols[i]})
    ks.append({"date": last_date, "open": 10, "close": 10,
               "high": 10, "low": 10, "volume": vols[n_hist]})
    return ks


def fake_minute(cum_hand, sym="sh000001"):
    """伪造腾讯分时接口：返回累计量（手）。"""
    import json as _j

    class FakeResp:
        def read(self):
            payload = {"data": {sym: {"data": {"data": [
                "0930 10.0 1 1000.0", "0931 10.0 %d 2000.0" % cum_hand]}}}}
            return _j.dumps(payload).encode()

    class FakeU:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return FakeResp()

        def __exit__(self, *a):
            return False

    return FakeU


# 场景：20 日均量 = 1000 万股 = 100,000 手；当日累计 50,000 手；已过 60 分钟（10:30）
#   折算全日 = 50,000 × 240/60 = 200,000 手 = 20,000 万股
#   量比 = 20,000,000 / 10,000,000 = 2.0
hist = [10_000_000] * 20          # 股
cum_hand = 50_000                # 手
orig_urlopen = obs.urllib.request.urlopen
obs.urllib.request.urlopen = fake_minute(cum_hand)
obs._trading_minutes_elapsed = lambda now=None: 60
got = obs._intraday_vol_ratio("000001", "sh", hist)
check("60分钟累计5万手 → 折算量比 2.0", got == 2.0, f"got {got}")

# 不折算的话是 5万手/10万手 = 0.5 —— 确认旧口径会判否
old = round(cum_hand * 100 / (sum(hist[-20:]) / 20), 2)
check("旧口径（不折算）= 0.5，会误判否", old == 0.5, f"got {old}")

# 已过 240 分钟（收盘后）→ 折算应等于不折算
obs._trading_minutes_elapsed = lambda now=None: 240
got240 = obs._intraday_vol_ratio("000001", "sh", hist)
check("240分钟（收盘）折算 = 不折算 0.5", got240 == 0.5, f"got {got240}")

# 单位错配检测：如果忘了 ×100（手 vs 股），量比会差 100 倍
obs._trading_minutes_elapsed = lambda now=None: 60
# 忘了 ×100 → 拿「手」去比「股」的分母 → 量比 = 2.0/100 = 0.02
wrong = round((cum_hand * 100 / 60 * 240) / (sum(hist[-20:]) / 20) / 100, 2)
check("单位错配（忘×100）会得 0.02 而非 2.0", wrong == 0.02, f"got {wrong}")

# 取不到分时 → None（不静默当 0）
def boom(*a, **k):
    raise OSError("network down")
obs.urllib.request.urlopen = boom
check("分时取不到 → 返回 None", obs._intraday_vol_ratio("000001", "sh", hist) is None)
obs.urllib.request.urlopen = orig_urlopen


# ─────────────────────────────────────────────────────────────
# ③ STALE 取近端 ref
# ─────────────────────────────────────────────────────────────
print("\n【③】STALE 取近端 ref（不是数值最小）")

# 现价 12.20，MA20 = 11.68（近端，+4.5%），low_anchor = 10.76（远端，+13.4%）
# 正确口径：距 MA20 +4.5% ≤ 8% → 不判 STALE
# 旧口径：min(refs) = 10.76 → +13.4% > 8% → 误判 STALE
entry = {
    "code": "603876", "name": "测试", "market": "sh",
    "reactivate_rule": {"above_ma": 20, "no_new_low_days": 2,
                        "low_anchor": 10.76, "volume_ratio_min": 1.0, "since": "2026-11-30"},
}
# 日期必须**晚于** anchor_date（2026-11-30），否则「连续N日不破低点锚」这条判否，
# verdict 停在 NEAR，根本走不到 STALE 分支（测不到要修的逻辑）。
klines = []
for i in range(60):
    klines.append({"date": f"2026-12-{i%28+1:02d}", "open": 11.0, "close": 11.68,
                   "high": 12.0, "low": 10.80, "volume": 1_000_000})
quote = {"price": 12.20, "change_pct": 1.0}

# 把「现在」固定在 15:30（收盘后）——否则盘中分时取不到 → 量比判否 → verdict 停在
# NEAR，同样走不到 STALE 分支。收盘后量比走收盘口径（vol_ratio_close = 1.0 ≥ 1.0）。
import datetime as _dt


class FakeDT(_dt.datetime):
    @classmethod
    def now(cls, tz=None):
        return _dt.datetime(2026, 12, 22, 15, 30)


obs.datetime = FakeDT
obs._trading_minutes_elapsed = lambda now=None: 240
verdict, checks, metrics, mode = obs.evaluate(entry, quote, klines)
check("全部条件满足 → READY（先确认能走到 STALE 分支）", verdict in ("READY", "STALE"),
      f"verdict={verdict}")
check("近端 ref（MA20 +4.5%）不判 STALE", verdict != "STALE", f"verdict={verdict}")
check("trigger_ref 记为 MA20", metrics.get("trigger_ref") == "MA20",
      f"got {metrics.get('trigger_ref')}")
check("dist_to_trigger ≈ +4.5%", abs(metrics.get("dist_to_trigger_pct", 0) - 4.5) < 0.3,
      f"got {metrics.get('dist_to_trigger_pct')}")

# 现价远离 → 仍应判 STALE（不能把闸门放水）
quote_far = {"price": 13.60, "change_pct": 1.0}
v2, c2, m2, _ = obs.evaluate(entry, quote_far, klines)
check("现价 13.60（距 MA20 +16%）仍判 STALE", v2 == "STALE", f"verdict={v2}")

# 只剩 low_anchor 的条目（无 above_ma）→ 取该锚
entry2 = dict(entry)
entry2["reactivate_rule"] = {"low_anchor": 10.76, "volume_ratio_min": 1.0, "since": "2026-11-30"}
v3, c3, m3, _ = obs.evaluate(entry2, quote, klines)
check("无 above_ma 时 ref = 低点锚", m3.get("trigger_ref") == "低点锚",
      f"got {m3.get('trigger_ref')}")


# ─────────────────────────────────────────────────────────────
# ④ 量比条件用 effective 值（None 不静默当 0）
# ─────────────────────────────────────────────────────────────
print("\n【④】量比条件取 effective 值")
klines_today = make_klines([10_000_000] * 21, last_date="2026-12-22")
entry3 = {
    "code": "000001", "name": "测试", "market": "sz",
    "reactivate_rule": {"above_ma": 20, "volume_ratio_min": 1.0, "since": "2026-11-30"},
}


class FakeDTIntraday(_dt.datetime):
    """把「现在」固定在盘中 10:30（已过 60 分钟）。"""

    @classmethod
    def now(cls, tz=None):
        return _dt.datetime(2026, 12, 22, 10, 30)


obs.datetime = FakeDTIntraday
obs._trading_minutes_elapsed = lambda now=None: 60
obs.urllib.request.urlopen = fake_minute(50_000, sym="sz000001")
v4, c4, m4, _ = obs.evaluate(entry3, {"price": 12.0, "change_pct": 1.0}, klines_today)
vol_check = [c for c in c4 if c["name"].startswith("量比")]
check("盘中用折算量比 2.0 ≥ 1.0 → 通过",
      vol_check and vol_check[0]["ok"] is True, str(vol_check))
check("文案标注「盘中折算」", vol_check and "盘中折算" in vol_check[0]["value"])
check("metrics 保留两套值",
      m4.get("vol_ratio_intraday") == 2.0 and m4.get("vol_ratio_20d") is not None,
      f"intraday={m4.get('vol_ratio_intraday')} close={m4.get('vol_ratio_20d')}")

# 分时缺失 → 量比条件判否但明说「量比取不到」（不退回收盘口径）
obs.urllib.request.urlopen = boom
v5, c5, m5, _ = obs.evaluate(entry3, {"price": 12.0, "change_pct": 1.0}, klines_today)
vc5 = [c for c in c5 if c["name"].startswith("量比")]
check("量比取不到 → 判否并明说", vc5 and vc5[0]["ok"] is False and "取不到" in vc5[0]["value"],
      str(vc5))
check("盘中取不到时 effective 为 None（不退回收盘口径）",
      m5.get("vol_ratio_effective") is None, f"got {m5.get('vol_ratio_effective')}")
obs.urllib.request.urlopen = orig_urlopen


print(f"\n{'='*54}")
print(f"通过 {len(PASS)} / {len(PASS)+len(FAIL)}")
if FAIL:
    print("失败用例：")
    for f in FAIL:
        print("  ❌", f)
    sys.exit(1)
print("全部通过")
