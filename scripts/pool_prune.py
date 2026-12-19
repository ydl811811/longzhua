#!/usr/bin/env python3
"""候选池移出机制（出池治理）—— 2026-12-10 老大定。

对 `monitor_watched.yaml`（候选池）执行移出，规则按 watchlist-curation §3 分三类：

  A. 硬移出（归档，留痕）——「资格失效」，必须移：
     A1. expires_at 已到期
     A2. status == done（已建仓 → 立刻移出候选池）
     A3. 跌破入池依据的结构位（跌破 confirm_low_floor / stop_loss 持续 N 日）
  B. 降级观察（不删，写 parked_params + reactivate_rule）——「参数失效」：
     B1. 距触发位上沿 >15% → 参数失效，重算接货区
  C. 不动（只报告）：
     C1. 距触发位 <−15% → 需上涨 X% 才触发（报告，不自动出池）
     C2. 池容量超上限 → 报告最弱候选，交老大定夺（不自动踢）

出池不删除：移出的条目写入 `monitor_watched_archive.yaml`（含 reason + expired_at），
避免「踢了又拉回来」的循环（§3）。

用法：
  python3 pool_prune.py            # 干跑，只报告不动文件
  python3 pool_prune.py --apply    # 真正执行
  python3 pool_prune.py --apply --archive-only   # 只归档已到期/已建仓，不做降级

只动候选池，不动持仓（monitor_positions.yaml）、不动物理池（huimaqiang_pool.yaml）。
"""
import argparse
import datetime
import json
import os
import shutil
import subprocess
import sys

import yaml

POOL = os.path.expanduser("~/.hermes/stock-portfolio")
WATCHED = os.path.join(POOL, "monitor_watched.yaml")
ARCHIVE = os.path.join(POOL, "monitor_watched_archive.yaml")
POSITIONS = os.path.join(POOL, "monitor_positions.yaml")
# 2026-12-15：池无关的人工剔除清单 —— 老大点掉的票，治理脚本不得把它
#   从观察池降级/搬回候选池。清单本体在 stock-portfolio/pool_exclusions.yaml。
EXCLUSIONS = os.path.join(POOL, "pool_exclusions.yaml")

MAX_ENTRIES = 18          # skill §1：候选池硬上限 18（2026-12-10 老大定，原 12）
B1_ABOVE_PCT = 15.0       # 距触发位上沿 >15% → 参数失效（§3）
C1_BELOW_PCT = -15.0      # 距触发位 <−15% → 需上涨 X% 才触发（§3）

TODAY = datetime.date.today()


def sh_json(cmd, timeout=90):
    p = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)
    try:
        return json.loads(p.stdout)
    except Exception:
        return None


def load_yaml(path):
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_exclusions():
    """读池无关的人工剔除清单（pool_exclusions.yaml）。返回 code 集合。

    背景（2026-12-15）：老大把票移出候选池后，治理脚本若仍按「观察池里
    有 → 搬回候选池」的逻辑走，等于把老大点掉的票又请回来。
    """
    if not os.path.exists(EXCLUSIONS):
        return set()
    try:
        doc = load_yaml(EXCLUSIONS) or {}
    except Exception:
        return set()
    out = set()
    for x in doc.get("exclusions") or []:
        c = x.get("code") if isinstance(x, dict) else x
        if c:
            out.add(str(c).strip())
    return out


def _history(code, market):
    """拉日线。返回 [(date_ms, close, low, high)]。

    注意：hithink 的 history 时间窗**不能超过 10 年**，--start-ms 0 会被拒
    （CLI_BAD_ARGUMENT: history window must not exceed 10 calendar years）。
    """
    code = str(code)
    is_etf = code[:3] in ("159", "510", "512", "513", "515", "516", "518",
                          "562", "588", "589", "560")
    suf = code + (".SH" if market == "sh" else ".SZ")
    now = int(datetime.datetime.now().timestamp() * 1000)
    start = now - 3 * 365 * 86400000
    if is_etf:
        d = sh_json(f"hithink-finance fund history --thscode {suf} "
                    f"--start-ms {start} --end-ms {now} --format json")
    else:
        d = sh_json(f"hithink-finance market history-batch --thscodes {suf} "
                    f"--start-ms {start} --end-ms {now} --format json")
    items = (d or {}).get("data", {}).get("item") or []
    if isinstance(items, dict):
        items = [items]
    rows = []
    for it in items:
        sub = it.get("item") if "item" in it else [it]
        rows += [(x["date_ms"], x["close_price"], x.get("low_price"),
                  x.get("high_price")) for x in sub if x.get("close_price")]
    rows.sort()
    return rows


def last_close(code, market):
    """最新收盘价。"""
    rows = _history(code, market)
    return rows[-1][1] if rows else None


def days_since_below(code, market, floor):
    """连续多少个交易日收盘跌破 floor（用于 A3 硬移出判定）。"""
    rows = _history(code, market)
    if not rows:
        return None
    n = 0
    for _, c, _low, _high in reversed(rows):
        if c < floor:
            n += 1
        else:
            break
    return n


def _parse_l0(x):
    """从 note / condition 里解析「起涨点 L0」。

    台账里 L0 的写法不统一（回马枪票：「起涨点25.37」；情绪票：「首板实体下沿 22.36」），
    正则容易把「距起涨点+4.3%」里的百分比误当价位，所以：
      1) 优先显式字段 structure_low / l0（推荐台账直接写字段）
      2) 从 note 里取「起涨点<数字>」且后面不跟 % 的第一个
      3) 取不到返回 None —— 宁漏不误杀，不拿 confirm_low_floor 顶替
    """
    import re
    for key in ("structure_low", "l0"):
        if x.get(key):
            return x.get(key)
    txt = " ".join(str(x.get(k, "")) for k in ("note", "condition", "pool_reason"))
    # 起涨点后面直接跟数字，且该数字后面不是 %（避免抓到 "距起涨点+4.3%"）
    for m in re.finditer(r"起涨点\s*([0-9]+\.?[0-9]*)(?!\s*%)", txt):
        return m.group(1)
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真正执行（默认干跑）")
    ap.add_argument("--archive-only", action="store_true",
                    help="只做 A 类硬移出，不做 B 类降级")
    args = ap.parse_args()

    cfg = load_yaml(WATCHED)
    w = cfg.get("watched") or []
    if not w:
        print("候选池为空，退出")
        return

    holding = set()
    try:
        pos = load_yaml(POSITIONS)
        for s in (pos.get("positions") or []):
            if str(s.get("status")) == "holding":
                holding.add(str(s.get("code")))
    except Exception:
        pass

    hard, downgrade, report = [], [], []

    # ── 按 pool_class 分流的判据（2026-12-10 老大定「候选池里的票要有分类」）
    #
    # 分类决定**走哪套判据**，不是装饰：
    #   长线底仓 → 无 expires_at 概念（到期不踢，只在基本面/结构位破坏时走 B 类），
    #              结构位破了是「该止损」不是「该移出」
    #   防御ETF/周期主题/波段 → 中间口径（到期可降级，不直接硬踢）
    #   短线情绪 → 严口径（到期/破位直接硬移出，正是「短线票可以移除」的落地）
    #   观察位 → 最宽口径（只报告）
    #
    # ⚠ 没有 pool_class 的旧条目按「波段」处理（中间口径），宁保守不误杀。
    CLASS_RULES = {
        "长线底仓":   {"expire_hard": False, "expire_downgrade": True,  "break_hard": False, "break_downgrade": True},
        "防御ETF":    {"expire_hard": False, "expire_downgrade": True,  "break_hard": False, "break_downgrade": True},
        "周期主题":   {"expire_hard": False, "expire_downgrade": True,  "break_hard": False, "break_downgrade": True},
        "波段":       {"expire_hard": False, "expire_downgrade": True,  "break_hard": False, "break_downgrade": True},
        "短线情绪":   {"expire_hard": True,  "expire_downgrade": False, "break_hard": True,  "break_downgrade": False},
        "观察位":     {"expire_hard": False, "expire_downgrade": False, "break_hard": False, "break_downgrade": False},
    }
    DEFAULT_RULES = {"expire_hard": False, "expire_downgrade": True,
                     "break_hard": False, "break_downgrade": True}

    # 2026-12-15：跳过人工剔除清单里的票。
    #   老大点掉的票已由人工流程归档，不该再被治理脚本二次处理
    #   （尤其不能被 B 类降级写进观察池 —— 那等于把老大点掉的票请回来）。
    _excluded = load_exclusions()
    if _excluded:
        _skip = [x for x in w if str(x.get("code")).strip() in _excluded]
        if _skip:
            print(f"⛔ 跳过人工剔除清单 {len(_skip)} 只: "
                  f"{[str(x.get('code')) for x in _skip]}")
        w = [x for x in w if str(x.get("code")).strip() not in _excluded]

    for x in w:
        code = str(x["code"])
        name = x.get("name", "")
        cls = str(x.get("pool_class") or "").strip()
        rules = CLASS_RULES.get(cls, DEFAULT_RULES)
        # ── A1 expires_at 到期
        exp = x.get("expires_at")
        if exp:
            try:
                if datetime.date.fromisoformat(str(exp)) < TODAY:
                    if rules["expire_hard"]:
                        hard.append((x, f"A1 expires_at {exp} 已到期（{cls}：到期即移出）"))
                        continue
                    if rules["expire_downgrade"]:
                        downgrade.append((x, None, None, None,
                                          f"A1' expires_at {exp} 已到期（{cls}：到期降级观察，不硬踢）"))
                        continue
                    report.append((x, None, None, None,
                                   f"expires_at {exp} 已到期（{cls}：只报告，不自动处理）"))
                    continue
            except Exception:
                pass
        # ── A2 已建仓
        if str(x.get("status")) == "done":
            hard.append((x, "A2 status=done（已建仓）"))
            continue
        # pool_action=reentry 是显式设计：持仓期间留在候选池，靠 holding_codes 去重实现
        # 「持仓时静默、清仓后启用」（台账原文：禁止在没有老大新指令的情况下删除本条目）。
        # 所以持仓中的 reentry 条目不能移出——它是「等接回」的挂单，不是「已建仓」。
        if x.get("pool_action") == "reentry":
            if code in holding:
                report.append((x, None, None, None,
                               "reentry 条目，持仓中按设计静默，不移出"))
                continue
        elif code in holding:
            hard.append((x, "A2 已在持仓，建仓信号无意义"))
            continue
        # ── A3 跌破入池依据的结构位
        #
        # 口径说明（2026-12-10 修正）：**不能用 confirm_low_floor 当结构位**。
        # 台账里 confirm_low_floor 是「接货区下沿 / 当日作废线」，绝大多数条目
        # floor > SL（见 002407 floor 23.3 > SL 22.3），语义是「跌破就不接这一单」，
        # 不是「入池依据被破坏」。用它做硬移出会误杀长期底仓（600900 长江电力
        # floor 30.38 只是接货带下沿）。
        # 真正的「入池依据结构位」= pool_reason/note 里写明的**起涨点 L0**
        # （回马枪票：首板后回落的最低点；情绪票：首板实体下沿）。
        # 优先用显式字段，其次从 note 解析，都取不到就不判 A3（宁漏不误杀）。
        struct = x.get("structure_low") or x.get("l0")
        if not struct:
            struct = _parse_l0(x)
        if struct:
            try:
                n = days_since_below(code, x.get("market", "sz"), float(struct))
                if n is not None and n >= 3:
                    if rules["break_hard"]:
                        hard.append((x, f"A3 连续 {n} 个交易日收盘跌破入池结构位 {struct}（{cls}：破位即移出）"))
                        continue
                    if rules["break_downgrade"]:
                        downgrade.append((x, None, None, None,
                                          f"A3' 连续 {n} 个交易日收盘跌破入池结构位 {struct}（{cls}：降级观察）"))
                        continue
                    report.append((x, None, None, None,
                                   f"连续 {n} 个交易日收盘跌破入池结构位 {struct}（{cls}：只报告）"))
                    continue
            except Exception:
                pass

        if args.archive_only:
            continue

        # ── B1 距触发位上沿 >15% → 参数失效，降级观察
        #
        # ⚠ 口径修正（2026-12-10 二次修正）：**动态锚（entry_max_from=true）不适用本判据**。
        # skill §3「触发位是死锚还是活锚」：entry_max 跟随均线的条目（reversal 型
        # 「站上 MAxx 接回」），现价高于它不是「锚失效」，而是「还没跌回去」——
        # 均线锚每天自动跟随，锚永远不会失效。002017(reversal, MA60) 与
        # 513180(MA10) 属于这一类，误降级会把活锚打死。
        # 只有**静态绝对价格带**的条目，价走远后才是真死锚，才适用降级。
        mg = x.get("ma_gate") or {}
        dynamic_anchor = bool(mg.get("entry_max_from"))
        if dynamic_anchor:
            # 活锚：不降级，只报告「等均线/回踩锚点」
            emax_dyn = x.get("entry_max")
            try:
                px_dyn = last_close(code, x.get("market", "sz"))
                if px_dyn and emax_dyn:
                    dist_dyn = (float(px_dyn) / float(emax_dyn) - 1) * 100
                    if dist_dyn > B1_ABOVE_PCT:
                        report.append((x, None, None, None,
                                       f"活锚（entry_max 跟随 MA{mg.get('ma')}），"
                                       f"现价高于锚 {dist_dyn:+.1f}%，等回踩锚点，不降级"))
            except Exception:
                pass
            continue

        emax = x.get("entry_max")
        if emax:
            try:
                px = last_close(code, x.get("market", "sz"))
                if px:
                    dist = (float(px) / float(emax) - 1) * 100
                    if dist > B1_ABOVE_PCT:
                        downgrade.append((x, px, dist))
                        continue
                    # ── C1 距触发位 <−15%：只报告
                    emin = x.get("entry_min")
                    if emin:
                        d2 = (float(px) / float(emin) - 1) * 100
                        if d2 < C1_BELOW_PCT:
                            need = (float(emin) / float(px) - 1) * 100
                            report.append((x, px, d2, need, "距触发位过远，需上涨才触发"))

                    # ── C2 锚点可满足性自检（2026-12-17 新增，源自 600900 两度复发）
                    # pullback 的 cross_down 要求「昨收 ≥ entry_max 且今日跌破」：
                    #   ① entry_max 贴昨收（±0.3%）→ 靠等号成立，脆弱边界，价一动就死锚
                    #   ② entry_max 高于昨收 >1% → 现价已在触发位下方（非今日下穿），
                    #      不反弹回上沿永不触发 → 死锚
                    #   ③ 止损贴接货带下沿 / 在 20 日最低之上 → 先被扫（假止损）
                    if str(x.get("signal_type") or "pullback") == "pullback":
                        up = (float(emax) / float(px) - 1) * 100
                        if -0.3 <= up <= 0.3:
                            report.append((x, None, None, None,
                                           f"C2 上沿 {emax} 贴昨收 {float(px):.2f}（{up:+.2f}%）→ "
                                           f"触发靠等号，脆弱边界"))
                        elif up > 1.0:
                            report.append((x, None, None, None,
                                           f"C2 上沿 {emax} 高于昨收 {float(px):.2f} {up:+.1f}% → "
                                           f"现价已在触发位下方，非今日下穿，不反弹回上沿不触发"))
                        sl = x.get("stop_loss")
                        if sl and emin:
                            gap = (float(emin) - float(sl)) / float(emin) * 100
                            if gap < 0.3:
                                report.append((x, None, None, None,
                                               f"C2 止损 {sl} 距接货带下沿 {emin} 仅 {gap:.2f}% → 假止损"))
                            try:
                                rows = _history(code, x.get("market", "sz"))
                                lows = [float(r[2]) for r in rows[-20:] if r[2]]
                                if lows:
                                    lw = min(lows)
                                    # 止损与 20 日最低的距离 <1% → 贴得太近，一碰就扫
                                    if abs(float(sl) / lw - 1) < 0.01:
                                        report.append((x, None, None, None,
                                                       f"C2 止损 {sl} 距 20 日最低 {lw:.2f} 仅 "
                                                       f"{abs(float(sl) / lw - 1) * 100:.2f}% → 容易被扫（假止损）"))
                            except Exception:
                                pass
            except Exception:
                pass

    # ── 输出报告
    print("=" * 70)
    print(f"候选池移出检查 {TODAY}（共 {len(w)} 条，硬上限 {MAX_ENTRIES}）")
    print("=" * 70)

    print(f"\n【A 硬移出】{len(hard)} 条")
    for x, why in hard:
        print(f"  {x['code']} {x.get('name','')}  ← {why}")

    print(f"\n【B 降级观察（参数失效，不删）】{len(downgrade)} 条")
    for x, px, dist in downgrade:
        print(f"  {x['code']} {x.get('name','')}  现价 {px:.3f} 高于触发上沿 "
              f"{x.get('entry_max')} {dist:+.1f}%")

    print(f"\n【C 仅报告（不自动处理）】{len(report)} 条")
    for r in report:
        x, px, d2, need, why = r
        if px is None:
            print(f"  {x['code']} {x.get('name','')}  ← {why}")
        else:
            print(f"  {x['code']} {x.get('name','')}  现价 {px:.3f} 低于触发下沿 "
                  f"{x.get('entry_min')} {d2:.1f}%，需上涨 {need:.1f}% 才触发")

    over = len(w) - MAX_ENTRIES
    if over > 0:
        print(f"\n【C 容量超限】当前 {len(w)} 条，超上限 {over} 条")
        print("  池子已满时按 skill §7「目标池满员时不自动替换」——只报不踢，")
        print("  请老大指定踢哪几只，或授权按评分淘汰。")

    if not args.apply:
        print("\n" + "-" * 70)
        print("干跑模式，未改动任何文件。加 --apply 执行。")
        return

    if not hard and not downgrade:
        print("\n无需处理。")
        return

    # ── 备份
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    shutil.copy2(WATCHED, f"{WATCHED}.bak.{ts}_pre_prune")
    print(f"\n已备份：{WATCHED}.bak.{ts}_pre_prune")

    # ── 归档（A 类）
    archive = load_yaml(ARCHIVE) if os.path.exists(ARCHIVE) else {}
    arc_items = archive.get("archived") or []
    keep = []
    hard_codes = {str(x["code"]) for x, _ in hard}
    for x in w:
        code = str(x["code"])
        if code in hard_codes:
            why = dict((str(y["code"]), r) for y, r in hard).get(code, "")
            rec = dict(x)
            rec["archived_at"] = TODAY.isoformat()
            rec["expired_at"] = str(x.get("expires_at") or "")
            rec["archive_reason"] = why
            arc_items.append(rec)
        else:
            keep.append(x)

    with open(ARCHIVE, "w", encoding="utf-8") as f:
        yaml.safe_dump({"archived": arc_items}, f, allow_unicode=True,
                       sort_keys=False, default_flow_style=False)
    print(f"已归档 {len(hard)} 条 → {ARCHIVE}（累计 {len(arc_items)} 条）")

    # ── B 类降级：迁到观察池（monitor_observed.yaml）
    #
    # 2026-12-10 老大定：「将不符合候选的降级」。
    # 降级 = 从候选池移出、进入观察池 —— 候选池只留「有触发价、可下单」的票，
    # 降级票进观察池由 observe_scan.py 按 reactivate_rule 判 READY/NEAR，
    # 条件成熟再由老大点头升回候选池。
    # 注意：迁到观察池**不是取消监控**——观察池有独立的扫描器在跑（skill §3c
    # 「降级降授权，不降监控」）。
    if downgrade:
        obs_path = os.path.join(POOL, "monitor_observed.yaml")
        obs_doc = load_yaml(obs_path) if os.path.exists(obs_path) else {}
        obs_items = obs_doc.get("observed") or []
        obs_codes = {str(o.get("code")) for o in obs_items}
        # ⚠ keep 过滤必须**按条目粒度**，不能按 code。
        # 同一代码可能有多条策略（002017 右侧 reversal=活锚 / 左侧 pullback=静态死锚），
        # 只有静态锚那条该降级，活锚那条要留在候选池。
        # 按 code 过滤会把同代码的所有策略一起移走（实测把 002017 两条全降了）。
        dg_ids = {id(y) for y, _, _ in downgrade}
        keep = [x for x in keep if id(x) not in dg_ids]
        moved = []
        # 同代码可能有多条策略（如 002017 右侧/左侧），降级时必须**合并成一条**
        # 观察条目——否则观察池会出现同代码两条，observe_scan 会重复扫、重复推。
        # 合并规则：保留第一条作骨架，把其余策略的触发区/止损并进 note 备查。
        grouped = {}
        for y, p, d in downgrade:
            grouped.setdefault(str(y["code"]), []).append((y, p, d))

        for code, items in grouped.items():
            src_x = items[0][0]
            px, dist = items[0][1], items[0][2]
            rec = dict(src_x)
            rec["status"] = "watch_only"
            rec["observe_only"] = True
            rec["watch_reason"] = (
                f"参数失效：现价 {px:.3f} 高于触发上沿 {src_x.get('entry_max')} {dist:+.1f}%，"
                f"接货区已成死锚，降级观察")
            rec["parked_params"] = {
                "entry_min": src_x.get("entry_min"),
                "entry_max": src_x.get("entry_max"),
                "stop_loss": src_x.get("stop_loss"),
            }
            rec["reactivate_rule"] = {
                "above_ma": 20,
                "no_new_low_days": 2,
                "low_anchor": src_x.get("entry_min"),
                "volume_ratio_min": 1.0,
                "since": TODAY.isoformat(),
            }
            rec["reactivate_condition"] = (
                "① 收盘站上 MA20；② 连续 2 日不破 "
                f"{src_x.get('entry_min')}；③ 量比≥1.0")
            rec["downgraded_at"] = TODAY.isoformat()
            rec["downgraded_from"] = "monitor_watched.yaml"
            if len(items) > 1:
                others = "；".join(
                    f"{it[0].get('signal_type')} 策略触发区 "
                    f"{it[0].get('entry_min')}-{it[0].get('entry_max')} "
                    f"SL {it[0].get('stop_loss')}" for it in items[1:])
                rec["note"] = (str(src_x.get("note", "")) +
                               f" ｜ {TODAY.isoformat()} 由候选池降级（{len(items)} 条策略合并）："
                               f"{rec['watch_reason']}。原策略：{others}")
            # 同代码已存在观察条目 → 合并（不产生重复条目）
            if code in obs_codes:
                for o in obs_items:
                    if str(o.get("code")) == code:
                        o["note"] = (str(o.get("note", "")) +
                                     f" ｜ {TODAY.isoformat()} 由候选池降级并入：{rec['watch_reason']}")
                        o["reactivate_rule"] = rec["reactivate_rule"]
                        o["reactivate_condition"] = rec["reactivate_condition"]
                        o["parked_params"] = rec["parked_params"]
                        o["watch_reason"] = rec["watch_reason"]
                        moved.append((code, o.get("name"), "合并进已有观察条目"))
                        break
            else:
                obs_items.append(rec)
                obs_codes.add(code)
                moved.append((code, src_x.get("name"),
                              f"新建观察条目（{len(items)} 条策略合并）"))

        with open(obs_path, "w", encoding="utf-8") as f:
            yaml.safe_dump({"observed": obs_items}, f, allow_unicode=True,
                           sort_keys=False, default_flow_style=False)
        print(f"已降级 {len(downgrade)} 条 → {obs_path}")
        for code, name, how in moved:
            print(f"    {code} {name}：{how}")

    # ── 写回（只改这两处，不全量重写 note 折行）
    with open(WATCHED, "w", encoding="utf-8") as f:
        yaml.safe_dump({"watched": keep}, f, allow_unicode=True,
                       sort_keys=False, default_flow_style=False)

    # ── 校验
    back = load_yaml(WATCHED)
    kb = back.get("watched") or []
    print(f"\n校验：候选池 {len(w)} → {len(kb)} 条，"
          f"yaml.safe_load 通过，唯一代码 {len({str(x['code']) for x in kb})} 个")

    # ── pos.py check
    r = subprocess.run([sys.executable,
                        os.path.expanduser("~/.hermes/scripts/pos.py"), "check"],
                       capture_output=True, text=True, timeout=120)
    print("\npos.py check:")
    print(r.stdout.strip()[-500:] or r.stderr.strip()[-500:])

    # ── 决策日志
    log_path = os.path.join(POOL, "decision_log.yaml")
    try:
        log = load_yaml(log_path)
        log.setdefault("decisions", []).append({
            "date": TODAY.isoformat(),
            "time": datetime.datetime.now().strftime("%H:%M:%S"),
            "topic": "__POOL__",
            "code": "__POOL__",
            "decision": (
                f"**候选池移出机制执行（pool_prune.py --apply）**："
                f"硬移出 {len(hard)} 条（{'; '.join(f'{x[chr(99)+chr(111)+chr(100)+chr(101)]} {x.get(chr(110)+chr(97)+chr(109)+chr(101))}' for x, _ in hard) or '无'}），"
                f"降级 {len(downgrade)} 条，"
                f"候选池 {len(w)} → {len(kb)} 条（硬上限 {MAX_ENTRIES}）。"
                f"出池条目写入 monitor_watched_archive.yaml（不删除，留 reason + expired_at）。"
                f"规则：§3 三分类——A 硬移出（到期/已建仓/连续破结构位）、"
                f"B 降级（距上沿>15% 参数失效）、C 只报告（容量超限不自动踢）。"),
            "verification": f"yaml.safe_load 通过；pos.py check 输出：{r.stdout.strip()[-120:]}",
        })
        with open(log_path, "w", encoding="utf-8") as f:
            yaml.safe_dump(log, f, allow_unicode=True, sort_keys=False,
                           default_flow_style=False)
        print(f"\n已写入决策日志：{log_path}")
    except Exception as e:
        print(f"\n⚠️ 决策日志写入失败：{e}")


if __name__ == "__main__":
    main()
