#!/usr/bin/python3.12
# -*- coding: utf-8 -*-
"""
统一的股票监控脚本 — 替代 market_alert.py / monitor_513120_add.py / duofluo_monitor.py 等

数据源：
- ~/.hermes/stock-portfolio/monitor_positions.yaml （持仓，status=holding 才监控）
- ~/.hermes/stock-portfolio/monitor_watched.yaml  （候选股，entry_max 触发建仓）
- ~/.hermes/stock-portfolio/monitor_buy_signals.yaml （加仓信号，灵活配置 — 可选）

监控逻辑：
1. 持仓：止损 (stop_loss) / 观察线 (watch_line) / TP1/TP2/TP3 / 补仓位 (add_position_1/2_target)
2. 候选股：建仓触发 (entry_max) / 反弹型 (reversal) / 回调型 (pullback) / 观察型 (watch)
3. 条件成立即推送（2026-11-18 起取消「当日重复触发静默」；state file 只留痕、不参与抑制）

交易时段过滤：
- A 股: 9:30-11:30 + 13:00-15:00
- 其他时间静默，不推送不写文件

飞书：触发即推 webhook（带签名）
"""

import os
import re
import subprocess
import sys
import json
import time
import hmac
import hashlib
import base64
import urllib.request
import socket
from datetime import datetime, time as dtime

from feishu_bot import load_feishu_creds

# ─── 强制 IPv4（避免 qt.gtimg.cn 的 IPv6 抖动）────────────────────────────────
_socket_orig = socket.getaddrinfo
socket.getaddrinfo = lambda h, p, f=0, t=0, pr=0, fl=0: _socket_orig(h, p, socket.AF_INET, t, pr, fl)

# ─── 路径常量 ─────────────────────────────────────────────────────────────
HOME = os.path.expanduser('~')
POS_FILE      = os.path.expanduser('~/.hermes/stock-portfolio/monitor_positions.yaml')
WATCH_FILE    = os.path.expanduser('~/.hermes/stock-portfolio/monitor_watched.yaml')
OBSERVED_FILE = os.path.expanduser('~/.hermes/stock-portfolio/monitor_observed.yaml')  # 仅记录不主动预警
HUIMAQIANG_FILE = os.path.expanduser('~/.hermes/stock-portfolio/huimaqiang_pool.yaml')  # 回马枪池（2026-12-09 老大定）
BUY_FILE      = os.path.expanduser('~/.hermes/stock-portfolio/monitor_buy_signals.yaml')  # 可选
STATE_FILE  = os.path.expanduser('~/.hermes/stock-portfolio/.stock_monitor_state.json')
LOG_FILE    = os.path.expanduser('~/.hermes/cron/output/stock_monitor.txt')

# ─── 飞书机器人 ───────────────────────────────────────────────────────────
FEISHU_BOT_URL, FEISHU_BOT_SECRET = load_feishu_creds()


def get_take_profit_list(cfg):
    """v3 schema 优先：读 cfg['take_profit'] list
    老 schema fallback：read take_profit_1/2/3 → 转 list
    返回 [{level, target, shares, status, condition}, ...]"""
    tp = cfg.get('take_profit')
    if isinstance(tp, list):
        return tp
    # 老 schema fallback
    result = []
    for level, key in enumerate(['take_profit_1', 'take_profit_2', 'take_profit_3'], start=1):
        target = cfg.get(key)
        if target:
            result.append({
                'level': level,
                'target': float(target),
                'shares': cfg.get(f'{key}_reduce_shares', 0),
                'status': cfg.get(f'{key}_status', 'pending'),
                'condition': cfg.get(f'{key}_note', ''),
                'old_key': key  # 标记老 key，方便 trace
            })
    return result

def get_effective_stop_loss(cfg, tp_list):
    """生效止损 = max(基础 stop_loss, 已成交 TP 对应的移动止损)

    2026-11-10 新增（515790 SL/TP 重算）：TP 成交后止损上移，不再手改 stop_loss 字段。
    台账写法：
        stop_loss: 0.708            # 基础硬止损（未成交任何 TP 时生效）
        trailing_stop:
          after_tp1: 0.730          # take_profit level 1 的 status 变为 done/cleared 后生效
          after_tp2: 0.750
    生效口径：取所有「已成交档位」对应移动止损与基础止损的最大值（止损只能上移，永不下移）。
    未成交的 TP 不参与计算。
    """
    base = cfg.get('stop_loss')
    vals = []
    if base:
        try:
            vals.append(float(base))
        except (TypeError, ValueError):
            pass
    trail = cfg.get('trailing_stop') or {}
    if isinstance(trail, dict):
        for tp_item in (tp_list or []):
            lvl = tp_item.get('level')
            st = str(tp_item.get('status', 'pending'))
            if st not in ('done', 'cleared'):
                continue
            v = trail.get(f'after_tp{lvl}')
            if v is not None:
                try:
                    vals.append(float(v))
                except (TypeError, ValueError):
                    pass
    return max(vals) if vals else None


# ─── 大盘状态闸门（2026-11-27，回测结论：跌市里回踩 10 日转负）──────────────
_REGIME_CACHE = os.path.expanduser("~/.hermes/cache/regime_cache.json")

# 进攻/防御板块分组（与 sector_daily_watchlist.yaml 保持一致，2026-12-04 老大定调）
_SECTOR_GROUPS = {
    "defense": ["881145.TI", "881155.TI", "881105.TI", "881169.TI"],  # 电力/银行/煤炭/贵金属
    "offense": ["886050.TI", "885887.TI", "885959.TI", "885362.TI"],  # 算力租赁/AIDC/PCB/云计算
}


def _sector_spread():
    """防御组与进攻组的 5 交易日平均涨幅差（百分点）。

    >0 = 防御跑赢 → 风险偏好收缩（risk_off）；<0 = 进攻跑赢 → risk_on。
    走 hithink-finance index history-batch，一次拉 8 个指数近 15 个自然日，
    由 market_regime() 的当日缓存兜住调用频率（每交易日只算一次）。
    """
    import csv, io, tempfile
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - 15 * 86400000
    codes = _SECTOR_GROUPS["defense"] + _SECTOR_GROUPS["offense"]
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as cf:
        cf.write("\n".join(codes))
        codes_file = cf.name
    out_csv = codes_file + ".csv"
    p = subprocess.run(
        ["hithink-finance", "--source", "remote", "index", "history-batch",
         "--codes-file", codes_file, "--start-ms", str(start_ms),
         "--end-ms", str(end_ms), "--output", out_csv, "--file-format", "csv"],
        capture_output=True, text=True, timeout=120)
    if not os.path.exists(out_csv):
        return None
    closes = {}
    with open(out_csv, encoding="utf-8") as f:
        for line in f.read().splitlines()[1:]:
            parts = line.split(",", 2)
            if len(parts) < 3:
                continue
            code, _ts, blob = parts
            blob = blob.strip()
            if blob.startswith('"') and blob.endswith('"'):
                blob = blob[1:-1].replace('""', '"')
            try:
                d = json.loads(blob)
            except json.JSONDecodeError:
                continue
            rows = []
            # history-batch 的 item 列可能是 JSON 数组或 {"item":[...]} 两种形态
            items = d.get("item") if isinstance(d, dict) else d
            if isinstance(items, dict):
                items = [items]
            for it in (items or []):
                sub = it.get("item") if isinstance(it, dict) and "item" in it else [it]
                for x in sub:
                    if isinstance(x, dict) and x.get("close_price"):
                        rows.append((x.get("date_ms") or 0, float(x["close_price"])))
            rows.sort()
            if len(rows) >= 6:
                closes[code] = rows[-1][1] / rows[-6][1] - 1
    os.unlink(codes_file)
    if os.path.exists(out_csv):
        os.unlink(out_csv)
    rets = {}
    for grp, gcodes in _SECTOR_GROUPS.items():
        vals = [closes[c] for c in gcodes if c in closes]
        if len(vals) < 3:
            return None
        rets[grp] = sum(vals) / len(vals)
    return (rets["defense"] - rets["offense"]) * 100  # 百分点


def market_regime():
    """上证 20 日涨幅 → {'pct','state','close','date'}，当日缓存。

    跌市（pct ≤ 0）：建仓信号附「建议半仓」提示。不阻断信号，只提示——
    回测显示跌市 2-5 日仍有微弱正超额，一刀切空仓会错过反弹。
    """
    today = datetime.now().date().isoformat()
    try:
        c = json.load(open(_REGIME_CACHE))
        if c.get("date") == today:
            return c
    except Exception:
        pass
    try:
        now = int(time.time() * 1000)
        start = now - 45 * 86400000
        p = subprocess.run(
            ["hithink-finance", "index", "history", "--thscode", "000001.SH",
             "--start-ms", str(start), "--end-ms", str(now), "--format", "json"],
            capture_output=True, text=True, timeout=25)
        d = json.loads(p.stdout)
        items = d["data"]["item"]
        if isinstance(items, dict):
            items = [items]
        rows = []
        for it in items:
            sub = it.get("item") if "item" in it else [it]
            rows += [(x["date_ms"], x["close_price"]) for x in sub
                     if x.get("date_ms") and x.get("close_price")]
        rows.sort()
        if len(rows) < 21:
            return None
        pct = rows[-1][1] / rows[-21][1] - 1
        spread = _sector_spread()
        if spread is not None and spread > 2:
            mode = "risk_off"
        elif spread is not None and spread < -2:
            mode = "risk_on"
        else:
            mode = "neutral"
        out = {"date": today, "pct": pct, "state": "up" if pct > 0 else "down",
               "close": rows[-1][1], "spread": spread, "mode": mode}
        json.dump(out, open(_REGIME_CACHE, "w"))
        return out
    except Exception:
        return None


def get_add_position_list(cfg):
    """v3 schema：不在主台账（pending_orders.yaml 独立文件）
    老 schema fallback：read add_position_1/2_target"""
    result = []
    for n in range(1, 5):
        target = cfg.get(f'add_position_{n}_target')
        if target:
            result.append({
                'level': n,
                'target': float(target),
                'shares': cfg.get(f'add_position_{n}_shares', 0),
                'status': cfg.get(f'add_position_{n}_status', 'pending'),
                'old_key': f'add_position_{n}_target'
            })
    return result


# ─── 交易时段 ─────────────────────────────────────────────────────────────
A_SH_MORNING_OPEN  = dtime(9, 30)
A_SH_MORNING_CLOSE = dtime(11, 30)
A_SH_AFTER_OPEN    = dtime(13, 0)
A_SH_AFTER_CLOSE   = dtime(15, 0)


def is_trading_hours(now=None):
    """A 股交易时段：9:30-11:30 + 13:00-15:00（工作日）"""
    now = now or datetime.now()
    if now.weekday() >= 5:  # 周六周日
        return False
    t = now.time()
    return (A_SH_MORNING_OPEN <= t <= A_SH_MORNING_CLOSE) or (A_SH_AFTER_OPEN <= t <= A_SH_AFTER_CLOSE)


# ─── 飞书推送 ─────────────────────────────────────────────────────────────
def _feishu_sign():
    ts = str(int(time.time()))
    s = f'{ts}\n{FEISHU_BOT_SECRET}'
    h = hmac.new(s.encode('utf-8'), digestmod=hashlib.sha256).digest()
    return ts, base64.b64encode(h).decode('utf-8')


def send_feishu(text, emoji='🐉'):
    """推送到飞书 home 群

    干跑保护：设置环境变量 STOCK_MONITOR_DRY=1 时**只打印不真推**。
    背景（2026-12-07）：为验证 513180 观察线做 6 情景干跑时，直接调 check_watched()
    → _emit() → send_feishu()，**真的往飞书推了 3 条测试信号**
    （513180 反弹确认 / 513180 V 型反包 / 159766 反弹确认）。
    干跑必须用这个开关，否则「验证逻辑」会变成「骚扰老大 + 污染信号流」。
    """
    if os.environ.get('STOCK_MONITOR_DRY'):
        print(f'[DRY-PUSH] {emoji} {text}')
        return {'code': 0, 'dry': True}
    ts, sign = _feishu_sign()
    payload = {
        'timestamp': ts,
        'sign': sign,
        'msg_type': 'text',
        'content': {'text': f'{emoji} 龙爪信号\n{text}'}
    }
    req = urllib.request.Request(
        FEISHU_BOT_URL,
        data=json.dumps(payload).encode('utf-8'),
        headers={'Content-Type': 'application/json'},
        method='POST'
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.load(resp)
            if data.get('code', 0) != 0:
                print(f'[feishu_err] {data}')
            return data
    except Exception as e:
        print(f'[feishu_err] {e}')
        return None


# ─── 状态管理 ─────────────────────────────────────────────────────────────
def state_load():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE) as f:
                return json.load(f)
        except Exception:
            pass
    return {'date': '', 'triggered': {}}  # triggered: {code: [tier, ...]}


def state_save(s):
    """落盘「当日已触发」小账本。

    干跑保护（2026-12-08）：STOCK_MONITOR_DRY=1 时**只打印不落盘**。
    与 send_feishu 的 DRY 保护成对 —— 只保护推送不保护账本，干跑就会往真账本
    记入「午休静态价跑出的假触发」，下午真实触发被去重吞掉（本次实测踩中）。
    演习必须既不发消息、也不动账本，两者缺一不可。
    """
    if os.environ.get('STOCK_MONITOR_DRY'):
        print(f'[DRY-STATE] 跳过写 {STATE_FILE}（干跑，不落盘）')
        return
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(STATE_FILE, 'w') as f:
        json.dump(s, f, indent=2, ensure_ascii=False)


def state_should_trigger(state, code, tier):
    """放行判定 —— 条件成立即推送（2026-11-18 老大定的语义，2026-11-24 复核保留）。

    这里**不做任何当日去重/屏蔽**。噪音要从「触发条件不准」上治：
    建仓类信号必须在 YAML 里写清确认条件（confirm_bullish / confirm_vol_max /
    confirm_low_floor），由 _confirm_gate() 逐条校验；条件不成立就不出声，
    而不是先出声再把重复的静音。

    ⚠️ 例外（2026-11-25 新增）：**状态型**线（warn_line 跌破预警线、alert_drop_pct
    日内跌幅）不是「条件成立即事件」，而是会持续几小时的状态。这类线走
    state_first_today() 单日首次触发，否则每 5 分钟一条 = 刷屏。
    stop_loss / watch_line / TP / 建仓信号仍走本函数，行为不变。
    """
    return True


def state_first_today(state, code, tier):
    """状态型线专用：当日首次触发返回 True，当日已推过返回 False（不改 state）。

    2026-11-25 起因 159516 低开 -4.5% 全天零推送而加：它只有 stop_loss 0.455
    一条线，没有日内跌幅/破位预警，跌 4 个点也「不算触发」。
    """
    today = datetime.now().strftime('%Y-%m-%d')
    if state.get('date') != today:
        return True
    return tier not in (state.get('triggered', {}).get(code) or [])


def state_mark(state, code, tier):
    today = datetime.now().strftime('%Y-%m-%d')
    if state.get('date') != today:
        state = {'date': today, 'triggered': {}}
    state['triggered'].setdefault(code, [])
    if tier not in state['triggered'][code]:
        state['triggered'][code].append(tier)
    return state


def state_pending_clear(state, code):
    """条件失效时清掉连续确认计数（否则计数会跨失效段累积，放行过早）。"""
    pend = state.get('pending')
    if isinstance(pend, dict):
        pend.pop(code, None)


def state_pending_gate(state, code, tier, rounds_needed):
    """连续确认闸：条件需连续 N 轮成立才放行（治「单点快照抖动」）。

    背景（2026-12-07 301348 蓝箭电子）：13:00:58 推了建仓信号（当日最低 20.480
    下穿 20.5、五档比 2.64），13:05:57 现价 20.35 跌破「开盘 20.58 × 0.99 =
    20.374」闸门，确认条件失效 —— 信号 5 分钟就自己否定自己，之后最低跌到
    19.85。根因是 _confirm_gate 只做单点快照：价格在 20.374~20.500 这 0.6% 宽的
    窗口里抖一下就能触发，而当时的真实盘口是板块 −2.88%、五档比随后掉到 0.68。

    用法：YAML 写 confirm_rounds: 2 → 条件需连续 2 轮（每轮 = 一个 cron 周期，
    5 分钟）都成立才推。默认 1 = 立即推，行为不变。

    返回 (放行?, 提示文本)。
    """
    try:
        n = int(rounds_needed or 1)
    except (TypeError, ValueError):
        n = 1
    if n <= 1:
        return True, ''
    today = datetime.now().strftime('%Y-%m-%d')
    if state.get('date') != today:
        state['date'] = today
        state['triggered'] = {}
        state['pending'] = {}
    pend = state.setdefault('pending', {})
    cur = pend.get(code) or {}
    # 连续性校验：上一轮必须在 ~7 分钟内（cron 5 分钟周期 + 容差），否则视为
    # 中间断过（价格离开了接货区又回来），重新从 1 开始数。
    now = datetime.now()
    fresh = False
    if cur.get('tier') == tier and cur.get('ts_epoch'):
        try:
            fresh = (now.timestamp() - float(cur['ts_epoch'])) <= 420
        except (TypeError, ValueError):
            fresh = False
    # ── 2026-12-21 修「重放」：放行过就别再放行 ──────────────────────
    # 问题：旧实现在放行时 `pend.pop(code)` 清零计数 → 下一轮 cron 又从 1 数 →
    #   数到 2 又放行 → **同一条件持续成立时每 5 分钟重放一次**。
    #   实例：600900 长江电力 12-21 推了 4 次同款建仓信号
    #   （10:55 / 11:05 / 11:15 / 11:25，全是「当日最低 30.11~30.17 下穿 30.32」）。
    #   影响面：全池 8 只带 confirm_rounds:2 的 pullback 候选。
    # 修法：放行后**保留 pending 条目并标记 fired**，不再清零。
    #   后续轮次条件仍成立 → 看到 fired → 静默（不推）。
    #   条件失效 → state_pending_clear() 清掉条目（含 fired 标记）→ 下次重新计数重新放行。
    #   ⚠ 不能改成「当日去重」：state_should_trigger 的「条件成立即推」
    #     （2026-11-18 老大定，test_repeat_notify.py A2/A4/B2/B4 已锁定）
    #     管的是「事件类」；本闸管的是「连续确认」，语义不同，要分开。
    # ⚠ 跨日由 state_pending_gate 顶部清空 date/pending 处理，跨日仍会重新放行。
    if cur.get('fired') and fresh and cur.get('tier') == tier:
        # 已放行过，且本轮「连续」未中断（7 分钟内）→ 同一条件持续成立，静默
        # ⚠ 保留 fired_at（首次推送时刻）—— 覆盖掉会变成「已推送过（本日）」，
        #   丢掉「几点推的」这个有用信息（cron 日志里对得上）。
        pend[code] = {'tier': tier, 'rounds': int(cur.get('rounds', 0) or 0),
                      'fired': True,
                      'fired_at': cur.get('fired_at') or now.strftime('%H:%M'),
                      'ts': now.strftime('%H:%M'), 'ts_epoch': now.timestamp()}
        return False, (f'已推送过（{cur.get("fired_at") or "本日"}），'
                       f'同一条件持续成立，不重复推送')
    cnt = (int(cur.get('rounds', 0)) + 1) if fresh else 1
    if cnt >= n:
        # 放行：保留条目并标记 fired（不再 pend.pop）→ 下一轮不会重放
        pend[code] = {'tier': tier, 'rounds': cnt, 'fired': True,
                      'fired_at': now.strftime('%H:%M'),
                      'ts': now.strftime('%H:%M'), 'ts_epoch': now.timestamp()}
        return True, ''
    pend[code] = {'tier': tier, 'rounds': cnt,
                  'ts': now.strftime('%H:%M'), 'ts_epoch': now.timestamp()}
    return False, f'连续确认中（{cnt}/{n} 轮，本轮不推，下一轮仍成立才发）'


# ─── 批量取数层（2026-12-08 老大定：方案 D2 = 腾讯批量 + CLI 交叉校验 + 兜底）────
#
# 背景：原实现 fetch_stock() 每只票单独发一次 HTTP 请求，31 只 = 31 次请求 / 2.31s。
# 实测腾讯 qt.gtimg.cn 支持逗号批量（q=sh603386,sz000536,...），一次 31 只
# 响应 15,943 B、耗时 0.106s，**五档比与逐票逐位一致（max Δ = 0.00e+00）**。
#
# 设计约束（不能破坏的地方）：
#   ① fetch_stock(code, market) 签名不变 —— 有外部脚本 import 本模块
#      （skills/trading/position-exit-analysis/scripts/test_monitor_alert.py、
#       skills/.archive/stock-portfolio-management/scripts/check_candidate_signal_gates.py、
#       cache/scratch 下多个 verify_*.py），改了签名它们全挂。
#   ② 主循环判定逻辑一行不改：五档比 / 量比 / 流通市值仍从腾讯 parts 取。
#   ③ CLI 只做两件事：交叉校验（价格对不上就报警）+ 腾讯挂了时兜底。
#
# 取数顺序：腾讯批量 → (缓存未命中才) 单票请求 → CLI 批量 → (未命中才) CLI 单票

# 模块级缓存：一轮监控周期内所有票共用，key = 裸代码
_QUOTE_CACHE = {}      # {code: parts list}  腾讯 parts 数组
_QUOTE_META = {}       # {code: (price, source)}  source: tencent_batch / tencent_single / cli
_CLI_CACHE = {}        # {code: item dict}    CLI 快照 item
_BATCH_STATS = {}      # 本轮批量取数统计（写进日志，便于审计）

# hithink-finance 的绝对路径 —— crontab 的 PATH 只有 /usr/bin:/bin，
# 裸名 'hithink-finance' 在 cron 里 FileNotFoundError（2026-12-08 实测确认）。
_HITHINK_BIN = '/home/yu/.local/bin/hithink-finance'


def _market_of(code):
    """裸代码 → 市场前缀（sh/sz）。

    台账里每个标的都有 market 字段，但 prefetch_quotes 的入参是纯 code 列表，
    所以按代码段位推断兜底：6/5/9 开头或 688 → 沪，其余 → 深。
    **与台账 market 字段可能不一致** —— 所以 prefetch_quotes 优先用传入的
    market 元组，这个函数只是兜底。
    """
    c = str(code)
    if c[:3] in ('600', '601', '603', '605', '688', '900', '605'):
        return 'sh'
    if c[0] in '569':
        return 'sh'
    return 'sz'


def _tencent_batch(codes):
    """腾讯逗号批量取数。返回 {code: parts}，只解析成功的才进字典。

    注意腾讯响应格式：v_sh603386="1~名称~603386~现价~..."，parts[2] 是裸代码。
    """
    if not codes:
        return {}
    q = ','.join(codes)
    try:
        req = urllib.request.Request('http://qt.gtimg.cn/q=' + q,
                                     headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode('gbk', 'ignore')
    except Exception as e:
        _BATCH_STATS['tencent_batch_err'] = f'{type(e).__name__}: {e}'
        return {}
    out = {}
    for seg in raw.split(';'):
        if '="' not in seg:
            continue
        body = seg.split('="', 1)[1].rstrip('"')
        parts = body.split('~')
        # len(parts) > 49 是关键门槛：五档在 10-28，量比在 49，parts[50] 起还有
        # 近 40 个未用字段（52 周高低等）。不足 49 视为残缺，丢弃走单票重取。
        if len(parts) > 49:
            out[parts[2]] = parts
    return out


def _cli_batch(codes, mk=None):
    """CLI 批量取数（market / fund / index 三域）。返回 {code: item}。

    三个坑（2026-12-08 实测）：
      ① 必须带 .SH/.SZ 后缀，裸代码报 FUYAO_1002 Invalid parameter format。
      ② market 域不含基金 → ETF 必须走 fund snapshot（参数是 --thscode 单数但可逗号分隔）。
      ③ fund snapshot 的 data.total 返回 None —— 批量校验不能看 total，
         只能数 len(item)。这跟「静默丢标的」是同一类坑，必须防。
    """
    if not codes:
        return {}
    mk = mk or {}
    out = {}
    stock_codes, fund_codes = [], []
    for c in codes:
        suf = 'SH' if mk.get(c, 'sz') == 'sh' else 'SZ'
        ths = c if '.' in c else f'{c}.{suf}'
        if c[0] in '015' or ths[:3] in ('159', '510', '511', '512', '513',
                                        '515', '516', '517', '518', '560',
                                        '561', '562', '563', '588'):
            fund_codes.append(ths)
        else:
            stock_codes.append(ths)

    def _run(args):
        try:
            p = subprocess.run([_HITHINK_BIN] + args + ['--format', 'json'],
                               capture_output=True, text=True, timeout=30)
            if p.returncode != 0:
                return None
            return json.loads(p.stdout)
        except Exception as e:
            _BATCH_STATS['cli_err'] = f'{type(e).__name__}: {e}'
            return None

    # market 域分批 10 只（服务端分页上限未知，10 已验证 total=items）
    for i in range(0, len(stock_codes), 10):
        d = _run(['market', 'snapshot', '--thscodes', ','.join(stock_codes[i:i + 10])])
        if not d or not d.get('ok'):
            continue
        data = d.get('data') or {}
        for it in data.get('item') or []:
            c = (it.get('thscode') or '').split('.')[0]
            if c:
                out[c] = it
    if fund_codes:
        d = _run(['fund', 'snapshot', '--thscode', ','.join(fund_codes)])
        if d and d.get('ok'):
            for it in (d.get('data') or {}).get('item') or []:
                c = (it.get('thscode') or '').split('.')[0]
                if c:
                    out[c] = it
    return out


def _parts_to_dict(parts):
    """腾讯 parts → 标准 dict（字段名与原 fetch_stock 保持一致）。"""
    try:
        price = float(parts[3])
        prev = float(parts[4])
        op = float(parts[5])
        high = float(parts[33])
        low = float(parts[34])
        chg_pct = (price / prev - 1) * 100 if prev else 0

        buy_vols = [int(parts[i]) for i in [10, 12, 14, 16, 18]]
        sell_vols = [int(parts[i]) for i in [20, 22, 24, 26, 28]]
        total_buy = sum(buy_vols)
        total_sell = sum(sell_vols)
        ratio = total_buy / total_sell if total_sell > 0 else (10.0 if total_buy > 0 else 0)
        if ratio > 100:
            ratio = 0  # 视为废数据

        return {
            'price': price, 'prev': prev, 'open': op,
            'high': high, 'low': low, 'chg_pct': chg_pct,
            'volume': int(parts[6]) if len(parts) > 6 else 0,
            'ratio': ratio,
            'vol_ratio': float(parts[49]) if len(parts) > 49 and parts[49] else None,
            # 流通市值（元）—— 腾讯 parts[44] 单位是「亿元」。资金闸用它做归一化，
            # 否则小票 1761 万和大票 3.5 亿没法比（2026-12-07 脑机四票实测差 20 倍）。
            'float_mcap': (float(parts[44]) * 1e8
                           if len(parts) > 44 and parts[44] not in ('', None) else None),
            'buy_vols': buy_vols, 'sell_vols': sell_vols,
            # 行情快照时间戳 YYYYMMDDHHMMSS（parts[30]）——用于判定 high/low
            # 属于哪一天，避免盘前拿到上一交易日残留极值。
            'quote_ts': parts[30] if len(parts) > 30 else '',
        }
    except (ValueError, IndexError) as e:
        return {'err': f'parse: {e}'}


def prefetch_quotes(codes):
    """预取一轮所有票的行情：腾讯批量为主，CLI 批量做交叉校验 + 兜底。

    调用时机：主循环开始时一次，跑完所有 code。之后 fetch_stock 直接查缓存。

    入参可以是纯 code 列表，或 (code, market) 元组列表 —— **优先用元组里的
    market**，因为代码段位推断对 688/900 等特殊段位不可靠，而台账里 market
    字段是权威的。
    """
    pairs = []
    for x in codes:
        if isinstance(x, (tuple, list)) and len(x) >= 2:
            pairs.append((str(x[0]), str(x[1] or 'sz')))
        else:
            pairs.append((str(x), _market_of(x)))
    pairs = [(c, m) for c, m in pairs if c]
    codes = [c for c, _ in pairs]
    mk = dict(pairs)
    if not codes:
        return
    t0 = time.time()
    _QUOTE_CACHE.clear()
    _CLI_CACHE.clear()
    _BATCH_STATS.clear()

    # 腾讯批量 —— 必须带 sh/sz 前缀，_tencent_batch 只做拼接不负责加前缀。
    # 裸代码（如 '603386'）拼出来腾讯不认，响应里那一只直接消失（静默少一只）。
    tx_q = [('sh' if mk.get(c, 'sz') == 'sh' else 'sz') + c for c in codes]
    tx = _tencent_batch(tx_q)
    t_tx = time.time() - t0
    _QUOTE_CACHE.update(tx)
    _BATCH_STATS['tencent_batch'] = f'{len(tx)}/{len(codes)} {t_tx:.2f}s'

    # CLI 批量（交叉校验 + 兜底）
    t1 = time.time()
    cli = _cli_batch(codes, mk)
    _CLI_CACHE.update(cli)
    _BATCH_STATS['cli_batch'] = f'{len(cli)}/{len(codes)} {time.time() - t1:.2f}s'

    # 交叉校验：两源价格不一致要记下来（不静默用错数据）
    diffs = []
    for c in codes:
        p_tx = tx.get(c)
        p_cli = cli.get(c)
        if not p_tx or not p_cli:
            continue
        try:
            a = float(p_tx[3]); b = float(p_cli.get('last_price') or 0)
        except (ValueError, IndexError):
            continue
        if a and b and abs(a - b) / max(a, b) > 0.005:   # 0.5% 阈值
            diffs.append(f'{c}: 腾讯{a} vs CLI{b}')
    _BATCH_STATS['cross_check_diff'] = diffs or '无'

    # CLI 兜底：腾讯没取到的，用 CLI 的价格字段顶上（无五档 → ratio=0）
    for c in codes:
        if c in _QUOTE_CACHE or c not in _CLI_CACHE:
            continue
        it = _CLI_CACHE[c]
        try:
            price = float(it.get('last_price'))
        except (TypeError, ValueError):
            continue
        prev = it.get('prev_price') or price
        _QUOTE_CACHE[c] = ['0', 'cli', c, str(price), str(prev),
                           str(it.get('open_price') or price),
                           str(it.get('volume') or 0)]
        # CLI 没有五档/量比/流通市值 → 显式标记，走 _parts_to_dict 的缺省路径
        _QUOTE_CACHE[c] = _cli_item_to_parts(it)
        _BATCH_STATS.setdefault('cli_fallback', []).append(c)


def _cli_item_to_parts(it):
    """CLI item → 伪 parts（只填能拿到的字段，五档/量比/流通市值留空）。

    ratio 走 parts_to_dict 时会是 0 —— 与 hithink_fallback 的既有降级语义一致：
    「五档比缺失 → ratio=0。建仓信号（需要 ratio_min 确认）不会触发，
    止损/止盈/预警照常按价格判定。」宁可漏一次建仓提示，也不误发。
    """
    def g(k, d=''):
        v = it.get(k)
        return str(v) if v is not None else d
    parts = ['0', 'cli', g('thscode'), g('last_price'), g('prev_price'),
             g('open_price'), g('volume')]
    parts += [''] * 3            # 7,8,9
    parts += ['0'] * 19          # 10-28 五档
    parts += [g('quote_ts'), ''] # 29,30
    parts += [''] * 2            # 31,32
    parts += [g('high_price'), g('low_price')]   # 33,34
    parts += [''] * 9            # 35-43
    parts += [g('float_mcap_yi')] # 44
    parts += [''] * 4            # 45-48
    parts += [g('vol_ratio')]    # 49
    parts += [''] * 40           # 50-89 补齐长度
    return parts


# ─── 数据抓取（腾讯 qt.gtimg.cn，失败时同花顺兜底）────────────────────────
def hithink_fallback(code, market='sz'):
    """腾讯不可用时的价格兜底（同花顺快照）。

    股票走 market snapshot，ETF/LOF 走 fund snapshot（market 域不含基金）。
    只有价格类字段；五档比缺失 → ratio=0。
    后果：建仓信号（需要 ratio_min 确认）不会触发，止损/止盈/预警照常按价格判定。
    这是刻意的保守降级：宁可漏一次建仓提示，也不误发。
    """
    suf = 'SH' if market == 'sh' else 'SZ'
    ths = f'{code}.{suf}'
    it = None
    for args in (['market', 'snapshot', '--thscodes', ths],
                 ['fund', 'snapshot', '--thscode', ths]):
        try:
            p = subprocess.run([_HITHINK_BIN] + args + ['--format', 'json'],
                               capture_output=True, text=True, timeout=15)
            item = (json.loads(p.stdout).get('data') or {}).get('item') or []
            if item and item[0].get('last_price'):
                it = item[0]
                break
        except Exception:
            continue
    if not it:
        return None
    price = it['last_price']
    prev = it.get('prev_price') or price
    return {
        'price': price, 'prev': prev,
        'open': it.get('open_price') or price,
        'high': it.get('high_price') or price,
        'low': it.get('low_price') or price,
        'chg_pct': (price / prev - 1) * 100 if prev else 0,
        'volume': int(it.get('volume') or 0),
        'ratio': 0, 'vol_ratio': None,
        'buy_vols': [0] * 5, 'sell_vols': [0] * 5,
        'quote_ts': datetime.now().strftime('%Y%m%d%H%M%S'),
        'src': 'ths_fallback',
    }


def fetch_stock(code, market='sz'):
    """返回 dict: price, prev_close, open, high, low, change_pct, volume, ratio(五档比)

    2026-12-08 改造（方案 D2）：先查 prefetch_quotes() 填好的模块级缓存，
    命中直接返回；未命中才发单票请求（保持原行为，签名也不变 —— 有外部脚本
    import 本模块）。腾讯整体挂了才走 hithink_fallback。
    """
    code = str(code)
    # ① 批量缓存命中 → 直接用
    cached = _QUOTE_CACHE.get(code)
    if cached:
        d = _parts_to_dict(cached)
        if 'err' not in d:
            _QUOTE_META[code] = ('cli' if len(cached) > 1 and cached[1] == 'cli'
                                  else 'tencent_batch', d['price'])
            return d
    # ② 缓存未命中 → 单票请求（成功后写回缓存）
    prefix = 'sh' if market == 'sh' else 'sz'
    try:
        url = f'https://qt.gtimg.cn/q={prefix}{code}'
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode('gbk')
    except Exception as e:
        fb = hithink_fallback(code, market)
        return fb if fb else {'err': f'fetch: {e}'}

    m = re.search(r'v_' + prefix + str(code) + r'="([^"]+)"', raw)
    if not m:
        fb = hithink_fallback(code, market)
        return fb if fb else {'err': 'no_match'}
    parts = m.group(1).split('~')
    if len(parts) < 35:
        fb = hithink_fallback(code, market)
        return fb if fb else {'err': 'short_data'}

    try:
        price     = float(parts[3])
        prev      = float(parts[4])
        op        = float(parts[5])
        high      = float(parts[33])
        low       = float(parts[34])
        chg_pct   = (price / prev - 1) * 100 if prev else 0

        # 五档买盘（10, 12, 14, 16, 18）/ 卖盘（20, 22, 24, 26, 28）
        buy_vols = [int(parts[i]) for i in [10, 12, 14, 16, 18]]
        sell_vols = [int(parts[i]) for i in [20, 22, 24, 26, 28]]
        total_buy = sum(buy_vols)
        total_sell = sum(sell_vols)
        ratio = total_buy / total_sell if total_sell > 0 else (10.0 if total_buy > 0 else 0)
        # 异常过滤（防止昨收数据触发）
        if ratio > 100:
            ratio = 0  # 视为废数据

        _QUOTE_CACHE[code] = parts
        _QUOTE_META[code] = ('tencent_single', price)
        return {
            'price': price, 'prev': prev, 'open': op,
            'high': high, 'low': low, 'chg_pct': chg_pct,
            'volume': int(parts[6]) if len(parts) > 6 else 0,
            'ratio': ratio,
            'vol_ratio': float(parts[49]) if len(parts) > 49 and parts[49] else None,
            # 流通市值（元）—— 腾讯 parts[44] 单位是「亿元」。资金闸用它做归一化，
            # 否则小票 1761 万和大票 3.5 亿没法比（2026-12-07 脑机四票实测差 20 倍）。
            'float_mcap': (float(parts[44]) * 1e8
                           if len(parts) > 44 and parts[44] not in ('', None) else None),
            'buy_vols': buy_vols, 'sell_vols': sell_vols,
            # 行情快照时间戳 YYYYMMDDHHMMSS（parts[30]）——用于判定 high/low
            # 属于哪一天，避免盘前拿到上一交易日残留极值。
            'quote_ts': parts[30] if len(parts) > 30 else '',
        }
    except (ValueError, IndexError) as e:
        fb = hithink_fallback(code, market)
        return fb if fb else {'err': f'parse: {e}'}


# ─── 持仓监控 ─────────────────────────────────────────────────────────────
def resolve_extremes(data):
    """从行情快照解析出上/下行触发源。

    返回 (up_price, down_price, day_high, day_low)：
      up_price   = max(现价, 当日最高)  → 用于 TP / 涨到触发位（reversal）
      down_price = min(现价, 当日最低)  → 用于 止损 / 预警 / 跌到触发位（pullback）

    两个护栏（缺一不可）：
    1. 防御性校验：极值必须落在 0 < low <= 现价 <= high，否则退回纯现价口径。
       否则腾讯偶发返回 0 时 min(price, 0)=0 → 全量持仓止损立即误触发。
    2. 跨日守卫：腾讯在盘前/非交易时段返回的是「上一交易日」的完整快照
       （parts[30] 时间戳形如 20261111161445），直接采信其 high/low 会让
       次日开盘第一轮读到昨日极值 → 推一条完全错误的预警/止损。
       故要求 quote_ts 前 8 位 == 今天的 YYYYMMDD。
    """
    price = float(data['price'])
    try:
        day_high = float(data.get('high') or 0)
        day_low = float(data.get('low') or 0)
    except (TypeError, ValueError):
        day_high = day_low = 0.0
    if not (0 < day_high and day_high >= price):
        day_high = 0.0
    if not (0 < day_low <= price):
        day_low = 0.0
    quote_ts = str(data.get('quote_ts') or '')
    if quote_ts[:8] != datetime.now().strftime('%Y%m%d'):
        day_high = 0.0
        day_low = 0.0
    up_price = max(price, day_high) if day_high else price
    down_price = min(price, day_low) if day_low else price
    return up_price, down_price, day_high, day_low


# ─── ATR14（止损缓冲带用）────────────────────────────────────────────────
_ATR_CACHE_FILE = os.path.expanduser('~/.hermes/cache/atr14_cache.json')

# ─── 板块排名闸（2026-12-07 老大定：东信和平 002017 建仓需板块同步转强）────────
#
# 背景：buy_timing_check.py 的「闸 2 · 板块强度」用 hithink-finance 拉全市场 480 个板块，
# 但那个脚本是 no_agent cron 且板块缓存 sectors_{date}.json 在拉取失败时会写成空 dict，
# 导致闸 2 静默失效（2026-12-07 实测：缓存 0 个板块 → 报告全「❓ 无匹配」）。
# 本函数把「板块排名」做成监控脚本的通用闸，避免依赖那个易失的 cron 缓存。
#
# 数据源：hithink-finance index snapshot（批量 100 可用；实测 history-batch 批量 >2 静默返回空，
#         所以只走 snapshot 实时口径）。当日缓存 JSON，跨日自动重取。
#
# 口径说明：snapshot 返回的是**实时**涨幅（盘中 = 当日实时，昨晚 = 上一交易日收盘）。
#         「昨日排名」需用 index history-batch，但批量上限 2，全市场 480 只不现实；
#         故本闸统一用**实时排名**，与盘中决策一致，YAML 字段名 sector_rank_max 即此口径。
_SECTOR_RANK_CACHE = os.path.expanduser('~/.hermes/cache/sector_rank_cache.json')
# 板块排名缓存有效期（分钟）。**不能按日缓存**：2026-12-07 实测 10:15 快照里半导体
# +0.02%/243，到 14:13 实际已 −2.88%/444 —— 盘中板块排名会翻天覆地，用早盘数据
# 做闸门判断等于没设闸。10 分钟 = cron 两个周期刷新一次，兼顾准确与调用开销。
_SECTOR_RANK_TTL_MIN = 10


def _sector_rank_snapshot():
    """全市场板块实时涨幅排名 → {板块名: (涨幅%, 排名, 总数)}。当日缓存。

    返回 None 表示取不到（调用方按「无法校验」处理，不静默放行也不误杀）。
    """
    today = datetime.now().strftime('%Y%m%d')
    try:
        with open(_SECTOR_RANK_CACHE) as f:
            c = json.load(f)
        fresh = False
        if c.get('date') == today and c.get('ranked') and c.get('ts_epoch'):
            try:
                age_min = (time.time() - float(c['ts_epoch'])) / 60.0
                fresh = age_min < _SECTOR_RANK_TTL_MIN
            except (TypeError, ValueError):
                fresh = False
        if fresh:
            return c['ranked']
    except Exception:
        pass

    def _sh(cmd, timeout=90):
        try:
            p = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)
            return json.loads(p.stdout)
        except Exception:
            return None

    items = []
    for tag in ('industry', 'cn_concept'):
        d = _sh(f'hithink-finance index catalog --tag {tag} --format json')
        if not d:
            continue
        got = d.get('data', {}).get('item') or []
        if tag == 'industry':
            got = [x for x in got if x.get('thscode', '').startswith('881')]
        items += got
    if not items:
        return None

    codes = [x['thscode'] for x in items]
    name_of = {x['thscode']: x.get('name', x['thscode']) for x in items}
    chg = {}
    for i in range(0, len(codes), 100):
        batch = codes[i:i + 100]
        d = _sh(f"hithink-finance index snapshot --thscodes {','.join(batch)} --format json")
        for it in (d or {}).get('data', {}).get('item', []) or []:
            chg[it.get('thscode')] = it.get('price_change_ratio_pct') or 0
    if not chg:
        return None

    ranked_list = sorted(((name_of.get(c, c), v) for c, v in chg.items()), key=lambda x: -x[1])
    total = len(ranked_list)
    out = {n: {'chg': round(v, 2), 'rank': i + 1, 'total': total}
           for i, (n, v) in enumerate(ranked_list)}
    try:
        os.makedirs(os.path.dirname(_SECTOR_RANK_CACHE), exist_ok=True)
        with open(_SECTOR_RANK_CACHE, 'w') as f:
            json.dump({'date': today, 'ts_epoch': time.time(), 'ranked': out}, f)
    except Exception:
        pass
    return out


def sector_rank_gate(cfg, sectors):
    """板块排名闸：候选票所属板块必须在全市场排名前 N%（默认 20%）。

    YAML 声明方式（缺省不校验，与其他 confirm_* 字段一致）：
        sectors: [量子科技, 信创]      # 已有字段，复用
        sector_rank_max: 0.20          # 前 20% 达标；也接受整数 96 表示「前 96 名」
        sector_rank_scope: any|all     # 任一板块达标（默认 any）还是全部达标

    返回 (ok, missing, detail)：
        ok=False → 不建仓；missing 列出未达标板块；detail 是给老大的可读说明。
    """
    max_pct = cfg.get('sector_rank_max')
    if max_pct is None or not sectors:
        return True, [], ''
    scope = str(cfg.get('sector_rank_scope', 'any')).lower()

    ranked = _sector_rank_snapshot()
    if not ranked:
        # 取不到板块数据 → 不放行也不误杀：按「无法校验」拦下并明说，避免静默放行
        return False, ['板块排名数据取不到（hithink-finance 异常），本轮不校验板块闸'], ''

    # 目标百分比 → 名次数。整数视为「前 N 名」，小数视为「前 N%」
    try:
        mv = float(max_pct)
    except (TypeError, ValueError):
        return True, [], ''
    limit = int(mv) if mv >= 1 else max(1, int(round(ranked[list(ranked)[0]]['total'] * mv)))

    checks = []
    for s in sectors:
        # 匹配优先级：**精确同名 > 前缀/包含**，且多个候选里取**排名最靠前**的。
        #
        # ⚠️ 2026-12-07 修：原逻辑取「名称最短」的匹配。旅游 ETF 的 sectors 写 ['旅游','消费']，
        # 而全市场有「旅游及酒店」(+2.21%, 4/480, 过闸) 和「旅游概念」(+0.12%, 137/480, 不过闸) 两个板块，
        # 「旅游概念」4 字比「旅游及酒店」5 字短 → 旧逻辑选到不过闸的那个，闸门判否但理由是错的。
        # 现在：精确同名优先；同名多个时取排名最好的（与 scope=any 的语义一致 —— 只要有一个强板块就不该否掉）。
        exact = [(n, v) for n, v in ranked.items() if n == s]
        if exact:
            hits = exact
        else:
            hits = [(n, v) for n, v in ranked.items() if s in n or n in s]
        if hits:
            n, v = min(hits, key=lambda kv: kv[1]['rank'])
            checks.append({'want': s, 'name': n, 'chg': v['chg'],
                           'rank': v['rank'], 'total': v['total'], 'ok': v['rank'] <= limit})
        else:
            checks.append({'want': s, 'name': None, 'chg': None, 'rank': None,
                           'total': None, 'ok': False})

    passed = [c for c in checks if c['ok']]
    ok = (len(passed) > 0) if scope == 'any' else (len(passed) == len(checks))
    detail = '；'.join(
        (f"{c['name'] or c['want']} {c['chg']:+.2f}% 排名 {c['rank']}/{c['total']}"
         if c['rank'] else f"{c['want']} 未匹配到板块")
        for c in checks)
    missing = []
    if not ok:
        for c in checks:
            if not c['ok']:
                if c['rank']:
                    over = c['rank'] - limit
                    need = f"，还需超过 {over} 个板块" if over > 0 else ''
                    missing.append(f"板块 {c['name']} {c['chg']:+.2f}% 排名 {c['rank']}/{c['total']}，"
                                   f"未进前 {limit} 名{need}")
                else:
                    missing.append(f"板块 {c['want']} 未匹配到")
    return ok, missing, detail


# ─── 主力资金流闸（2026-12-07 新增）────────────────────────────────────────
# 老大定的判据优先级：**资金第一，板块第二**。
#
# 依据（2026-12-07 收盘实测，四只脑机接口票同日涨停）：
#   名称        代码      涨幅    主力净流入   占流通   20日主力累计
#   岩山科技  002195  +10.04%    3.54 亿   1.11%      +5070 万
#   澳洋健康  002172  +10.07%    1.66 亿   4.50%       +982 万
#   麒盛科技  603610   +9.99%   1761 万   0.50%      -1067 万   ← 假涨停
#   创新医疗  002173  +10.01%    4.08 亿   5.62%     +4.76 亿
# 它们全在「脑机接口 −0.64% 146/480」这一个板块里 —— 板块排名零区分度，
# 而资金强度差 20 倍。603610 封单衰减 59%、炸板 3 次、20 日主力净流出，
# 是散户抬起来的假板；回落即情绪撤离，下面没有承接盘。
#
# 数据源：东财 push2his 日线资金流（klines 字段：日期, 主力净, 小单, 中单, 大单, 超大单）。
# 该接口会限流 —— 连续请求约 4 次后断连，故必须「缓存 + 请求间隔 + 重试」。
_FLOW_CACHE = os.path.expanduser('~/.hermes/cache/flow_cache.json')
# 盘中主力净流入是实时变化的，不能按日缓存。10 分钟 = cron 两个周期刷新一次。
_FLOW_TTL_MIN = 10
# 两次请求之间的间隔（秒）。实测 1.5s 可稳定，1s 以下会触发限流。
_FLOW_API_DELAY = 0.5      # 同花顺无限流，只做礼貌间隔（东财时代是 1.5s）


def _secid(code, market):
    """东财 secid：沪市前缀 1，深市前缀 0。"""
    return f"{'1' if str(market).lower() == 'sh' else '0'}.{code}"


# ── 同花顺个股资金流（网页版后端，裸请求可用，无需 cookie / 登录）──────────
# 实测 2026-12-07 15:5x：候选池 6/6 短线票全部取到；与东财口径同向，
# 603610 +1696.8 万 vs 东财 +1761.0 万（-3.6%）、000536 +11001.6 万 vs +9405.2 万（+17%）。
# 东财 push2his 是 IP 级限流且至今（15:53）仍全挂，故**当日主力改走同花顺**。
_THS_FUNDS_URL = 'https://stockpage.10jqka.com.cn/stock_page/api/v1/stockpage/funds/'
_THS_MARKET_ID = {'sh': '17', 'sz': '33'}
# 同花顺只给当日、无历史日线（funds/history、funds/trend、?period=20 全部 404 / 被忽略）。
# 20 日累计：东财可用就优先用东财，东财挂了用本地逐日累积（每天成功取数即落一行，
# 攒够 20 个交易日自动启用 20 日判据；不足则只校验当日并在文案里标注进度）。
_FLOW_HIST = os.path.expanduser('~/.hermes/cache/flow_history.json')
_EM_DEAD = False   # 东财本轮已确认不可用 → 不再逐只重试（否则 6 只白等 6s×6）


def _ths_flow_day(code, market):
    """同花顺当日主力净流入（元）= 大单净 + 超大单净；取不到返回 None。"""
    mk = _THS_MARKET_ID.get(str(market).lower(), '33')
    url = f'{_THS_FUNDS_URL}?code={code}&marketId={mk}'
    req = urllib.request.Request(url, headers={
        'User-Agent': ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                       'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36'),
        'Referer': f'https://stockpage.10jqka.com.cn/{code}/',
    })
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=12) as r:
                d = json.loads(r.read().decode('utf-8', 'ignore'))
            lof = ((d.get('data') or {}).get('fundsData') or {}).get('largeOrderFlow') or {}
            big, mass = lof.get('big_capital_net_inflow'), lof.get('mass_capital_net_inflow')
            if big is None or mass is None:
                return None
            return float(big) + float(mass)
        except Exception:
            time.sleep(1.5 * (attempt + 1))
    return None


def _em_flow_kline(code, market):
    """东财日线资金流 → (今日主力净流入, 近20日累计)；取不到返回 None。

    主力 = 大单 + 超大单（东财口径）。当前 IP 被限流，保留作 20 日累计的首选源。
    """
    url = (f'https://push2his.eastmoney.com/api/qt/stock/fflow/kline/get'
           f'?lmt=0&klt=101&secid={_secid(code, market)}'
           f'&fields1=f1,f2,f3,f7&fields2=f51,f52,f53,f54,f55,f56')
    req = urllib.request.Request(url, headers={
        'User-Agent': ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                       'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36'),
        'Referer': 'https://quote.eastmoney.com/',
    })
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=12) as r:
                d = json.loads(r.read().decode('utf-8', 'ignore'))
            kl = (d.get('data') or {}).get('klines') or []
            if not kl:
                return None
            today_main = float(kl[-1].split(',')[1])
            d20 = sum(float(x.split(',')[1]) for x in kl[-20:])
            return today_main, d20
        except Exception:
            time.sleep(2 * (attempt + 1))
    return None


def _hist_load():
    try:
        with open(_FLOW_HIST) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _hist_record(code, day, today):
    """把当日主力净流入落进本地历史（同一天重复写覆盖），只留最近 40 天。"""
    h = _hist_load()
    ent = h.get(str(code))
    if not isinstance(ent, dict):
        ent = {}
    ent[today] = day
    if len(ent) > 40:
        for k in sorted(ent)[:-40]:
            ent.pop(k, None)
    h[str(code)] = ent
    try:
        os.makedirs(os.path.dirname(_FLOW_HIST), exist_ok=True)
        with open(_FLOW_HIST, 'w') as f:
            json.dump(h, f)
    except Exception:
        pass


def _hist_20d(code):
    """本地历史近 20 个交易日累计 → (累计值, 实际天数)；不足 20 天累计值返回 None。"""
    ent = _hist_load().get(str(code))
    if not isinstance(ent, dict) or not ent:
        return None, 0
    days = sorted(ent)[-20:]
    try:
        s = sum(float(ent[k]) for k in days)
    except (TypeError, ValueError):
        return None, 0
    return (s if len(days) >= 20 else None), len(days)


def _flow_one(code, market):
    """单只票资金流 → dict(day, d20, d20_n, day_src, d20_src)；全取不到返回 None。

    day  : 当日主力净流入（元）—— 同花顺优先（东财限流期仍可交叉兜底）
    d20  : 近 20 日累计（元）—— 东财优先，东财挂了用本地历史
    d20_n: 本地历史已攒天数（<20 表示 20 日判据暂不可用）
    """
    global _EM_DEAD
    day = _ths_flow_day(code, market)
    day_src = 'ths' if day is not None else None

    em_d20 = None
    if not _EM_DEAD:
        em = _em_flow_kline(code, market)
        if em:
            em_d20 = em[1]
            if day is None:
                day, day_src = em[0], 'em'
        else:
            # 东财整条路径已挂，本轮不再逐只重试
            _EM_DEAD = True

    if day is None:
        return None

    today = datetime.now().strftime('%Y%m%d')
    _hist_record(code, day, today)

    d20, d20_src, d20_n = None, None, 0
    if em_d20 is not None:
        d20, d20_src, d20_n = em_d20, 'em', 20
    else:
        h20, n = _hist_20d(code)
        d20_n = n
        if h20 is not None:
            d20, d20_src = h20, 'hist'
    return {'day': day, 'd20': d20, 'd20_n': d20_n,
            'day_src': day_src, 'd20_src': d20_src}


def _flow_snapshot(codes):
    """批量取资金流（带 10 分钟缓存）→ {code: {'day': 元, 'd20': 元, 'ts_epoch': float}}。

    取不到的 code 不出现在返回字典里（调用方按「无法校验」处理）。
    """
    today = datetime.now().strftime('%Y%m%d')
    try:
        with open(_FLOW_CACHE) as f:
            cache = json.load(f)
    except Exception:
        cache = {}
    if not isinstance(cache, dict):
        cache = {}
    items = cache.get('items')
    if not isinstance(items, dict):
        items = {}
    # 注意：**不再按 date 清空缓存**。东财 push2his 会 IP 级限流（实测连续请求
    # 十几次后 RemoteDisconnected，几十分钟才恢复）。若按日清空，限流期间所有票
    # 都取不到 → 全线拦下 → cron 刷「数据取不到」。保留旧条目做兜底，
    # 用 stale 标记 + 文案注明快照日期，让「宁缺勿滥」不至于变成「全线瘫痪」。
    cache = {'items': items}

    now = time.time()
    out, need = {}, []
    for code, market in codes:
        c = items.get(str(code))
        try:
            same_day = isinstance(c, dict) and c.get('date') == today
            fresh = same_day and (now - float(c['ts_epoch'])) / 60.0 < _FLOW_TTL_MIN
        except (TypeError, ValueError, KeyError):
            fresh = False
        if fresh:
            out[str(code)] = c
        else:
            need.append((code, market))

    dead = False
    fails = 0
    global _EM_DEAD
    _EM_DEAD = False          # 每轮重置东财断路器
    for code, market in need:
        r = None if dead else _flow_one(code, market)
        if r:
            fails = 0
            c = {'day': r['day'], 'd20': r['d20'], 'd20_n': r['d20_n'],
                 'day_src': r['day_src'], 'd20_src': r['d20_src'],
                 'ts_epoch': now, 'date': today, 'stale': False}
            items[str(code)] = c
            out[str(code)] = c
        else:
            fails += 1
            # 连续 2 只失败 = 数据源整体不可用，不是单只票的问题。
            # 剩下的一次请求都不发，直接用旧缓存，否则 6 只票会白等。
            if fails >= 2:
                dead = True
            old = items.get(str(code))
            if isinstance(old, dict) and old.get('day') is not None:
                old = dict(old)
                old['stale'] = True
                out[str(code)] = old
        if not dead:
            time.sleep(_FLOW_API_DELAY)

    try:
        os.makedirs(os.path.dirname(_FLOW_CACHE), exist_ok=True)
        with open(_FLOW_CACHE, 'w') as f:
            json.dump(cache, f)
    except Exception:
        pass
    return out


def flow_gate(cfg, code, market, float_mcap=None):
    """主力资金闸：情绪票/短线票建仓前必须过。

    YAML 声明（缺省不校验，与其他 confirm_* 一致）：
        flow_gate: true
        flow_day_min: -0.5    # 当日主力净流入 / 流通市值 的百分比下限
                              #   默认 -0.5 = 允许小幅流出（回踩日正常），
                              #   但拒绝「大幅出货」。设 0 则要求当日必须净流入。
        flow_20d_min: 0       # 近 20 日主力累计净流入下限（万元）
                              #   默认 0 = 必须是净流入，拒绝「主力边拉边撤」

    为什么两条都要：当日净流入是「今天有没有人接」，20 日累计是「这波是谁抬的」。
    603610 当日 +1761 万但 20 日 -1067 万 —— 单看当日会误判为「资金进场」。

    返回 (ok, missing, detail)：
        ok=False → 不建仓；missing 是可读的不达标原因；detail 是达标时的数据摘要。
    """
    if not cfg.get('flow_gate'):
        return True, [], ''

    snap = _flow_snapshot([(code, market)])
    c = snap.get(str(code))
    if not c:
        # 取不到 → 拦下并明说，不静默放行（与板块闸同策略：宁可少建一次仓，不可无闸建仓）
        return False, ['主力资金数据取不到（同花顺/东财均异常），本轮不建仓'], ''

    day = c['day']
    d20 = c.get('d20')
    d20_n = int(c.get('d20_n') or 0)
    try:
        day_min_pct = float(cfg.get('flow_day_min', -0.5))
    except (TypeError, ValueError):
        day_min_pct = -0.5
    try:
        d20_min = float(cfg.get('flow_20d_min', 0)) * 1e4
    except (TypeError, ValueError):
        d20_min = 0.0

    missing = []
    day_pct = None
    if float_mcap:
        day_pct = day / float_mcap * 100
        if day_pct < day_min_pct:
            missing.append(f'当日主力净流出 {day / 1e4:.0f} 万（占流通 {day_pct:.2f}%，'
                           f'需 ≥ {day_min_pct:.2f}%）')
    elif day < 0 and day_min_pct >= 0:
        missing.append(f'当日主力净流出 {abs(day) / 1e4:.0f} 万')
    # 20 日累计拿不到时（本地历史还没攒够 20 个交易日）只校验当日，
    # 并在文案里标出进度 —— 不静默跳过，也不因此把票全线拦死。
    if d20 is not None and d20 < d20_min:
        missing.append(f'20 日主力累计 {d20 / 1e4:+.0f} 万（需 ≥ {d20_min / 1e4:+.0f} 万，'
                       f'说明这波是散户抬的）')

    src_name = '同花顺' if c.get('day_src') == 'ths' else '东财'
    detail = f'主力当日 {day / 1e4:+.0f} 万（{src_name}口径）'
    if day_pct is not None:
        detail += f'（占流通 {day_pct:+.2f}%）'
    if d20 is not None:
        detail += f'，20 日累计 {d20 / 1e4:+.0f} 万'
    else:
        detail += f'，20 日累计积累中 {d20_n}/20 天（本轮只校验当日）'
    if c.get('stale'):
        # 接口限流时用的是旧快照，必须在推送文案里说清，避免当成实时数据决策
        detail += f"（数据源限流，用 {c.get('date', '?')} 快照）"
    return (not missing), missing, detail


def get_atr14(code, market='sz'):
    """14 日 ATR（绝对价）。股票 market history / ETF fund history，当日缓存。

    取不到返回 None —— 调用方此时退回原始止损口径（不引入新风险）。
    """
    code = str(code)
    today = datetime.now().strftime('%Y%m%d')
    cache = {}
    try:
        with open(_ATR_CACHE_FILE) as f:
            cache = json.load(f)
    except Exception:
        cache = {}
    hit = cache.get(code) or {}
    if hit.get('date') == today:
        return hit.get('atr')

    suf = 'SH' if market == 'sh' else 'SZ'
    ths = f'{code}.{suf}'
    now_ms = int(time.time() * 1000)
    start_ms = now_ms - 40 * 86400000
    rows = []
    for cmd in (['market', 'history'], ['fund', 'history']):
        try:
            p = subprocess.run([_HITHINK_BIN, '--source', 'remote'] + cmd +
                               ['--thscode', ths, '--start-ms', str(start_ms),
                                '--end-ms', str(now_ms), '--format', 'json'],
                               capture_output=True, text=True, timeout=25)
            items = (json.loads(p.stdout).get('data') or {}).get('item') or []
            if len(items) >= 15:
                rows = items
                break
        except Exception:
            continue

    atr = None
    if len(rows) >= 15:
        # ── 2026-12-22 修：剔除「当日未完成 bar」再算 ATR ────────────────
        # 背景：hithink history 的最后一根通常是**当日正在形成的 bar**，
        # 盘中它的高/低/量都还没定稿，混进 ATR14 会让 ATR 系统性偏大，
        # 连带把所有「(entry_max−SL)/ATR ≥ 1.5」这类倍数闸判红。
        # 实测 2026-12-22：603305 含当日 ATR 0.6157 → C4 1.48 报红（假失败）；
        # 剔除当日后 ATR 0.6007 → C4 1.51 过闸，且当日那根没参与 = 状态翻转。
        # 全池 22 只实测 Δ −12.3% ~ +12.0%，是闸值不稳定的真根因。
        # 口径与 skill 一致（position-exit-analysis §方法-1：「算日线指标前必须
        # 剔除当日未完成 bar」），此处只是把文档口径落到代码里。
        today_d = datetime.now().date()
        closed = []
        for r in rows:
            try:
                d = datetime.fromtimestamp(r['date_ms'] / 1000).date()
            except Exception:
                closed.append(r)          # 日期解析不了就保留，不因解析失败丢数据
                continue
            if d < today_d:
                closed.append(r)
        # 剔除当日后仍优先用 closed（哪怕不足 15 根）：ATR14 需要 15 根才凑得
        # 14 个 TR，少几根时用 13 个 TR 也远好过把**未定稿**的当日 bar 混进去。
        # 只有 closed 少到连 5 根都没有时，ATR 才完全不可信，才退回原始 rows。
        if len(closed) >= 5:
            rows = closed
        trs, prev = [], None
        for r in rows[-15:]:
            h, low_, c = r['high_price'], r['low_price'], r['close_price']
            if prev is not None:
                trs.append(max(h - low_, abs(h - prev), abs(low_ - prev)))
            prev = c
        if trs:
            atr = round(sum(trs) / len(trs), 4)

    cache[code] = {'date': today, 'atr': atr}
    try:
        os.makedirs(os.path.dirname(_ATR_CACHE_FILE), exist_ok=True)
        with open(_ATR_CACHE_FILE, 'w') as f:
            json.dump(cache, f)
    except Exception:
        pass
    return atr


TAIL_CONFIRM_FROM = dtime(14, 50)


def in_tail_window(now=None):
    """尾盘确认窗口：14:50 之后（现价 ≈ 收盘价）"""
    return (now or datetime.now()).time() >= TAIL_CONFIRM_FROM


# ─── 量能归一（减仓档放量闸用，2026-12-15）───────────────────────────────
# 量能归一 = 今日累计手数 ÷ 已过交易分钟 ÷ (20 日均量手数 ÷ 240)
# 单位：腾讯分时与日 K 的 volume 都是「手」；hithink 的 volume 是「股」（÷100 才是手）。
# 盘中拿「累计量 ÷ 已过分钟」比全天量，会把上午半天当成全天 → 必然低估，故按分钟归一。
_CUMVOL_CACHE_FILE = os.path.expanduser('~/.hermes/cache/cumvol_cache.json')
_VOL20_CACHE_FILE = os.path.expanduser('~/.hermes/cache/vol20_cache.json')


def trading_minutes_elapsed(now=None):
    """已过交易分钟数（9:30-11:30 + 13:00-15:00 = 240 分钟/日）。

    午休不计入。用于把「今日累计量」折算成「每分钟量」再对标日均量。
    """
    now = now or datetime.now()
    t = now.time()
    mins = 0
    if t >= A_SH_MORNING_OPEN:
        end = min(t, A_SH_MORNING_CLOSE)
        mins += (end.hour * 60 + end.minute) - (A_SH_MORNING_OPEN.hour * 60 + A_SH_MORNING_OPEN.minute)
    if t >= A_SH_AFTER_OPEN:
        end = min(t, A_SH_AFTER_CLOSE)
        mins += (end.hour * 60 + end.minute) - (A_SH_AFTER_OPEN.hour * 60 + A_SH_AFTER_OPEN.minute)
    return max(0, mins)


def get_cum_volume(code, market='sz'):
    """今日累计量(手) / 累计额(元)，取自腾讯分时接口。取不到返回 (None, None)。

    分时第 3、4 列是**累计**值（HHMM price cum_vol cum_amt），量单位手、额单位元。
    """
    code = str(code)
    prefix = 'sh' if market == 'sh' else 'sz'
    url = f'https://web.ifzq.gtimg.cn/appstock/app/minute/query?code={prefix}{code}'
    try:
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=12) as resp:
            d = json.loads(resp.read().decode('utf-8', 'ignore'))
        rows = ((d.get('data') or {}).get(f'{prefix}{code}') or {}).get('data', {}).get('data') or []
        if not rows:
            return None, None
        last = rows[-1].split()
        return float(last[2]), float(last[3])
    except Exception:
        return None, None


def get_vol20(code, market='sz'):
    """近 20 个已完成交易日的日均量（手），当日缓存。

    取数用腾讯前复权日 K（ETF/个股/指数通吃，不依赖 CLI 认证）。
    单位核对：腾讯日 K volume = 手；已与 hithink market history（股）÷100 对过，
    两者一致（实测 600728 20 日均量 552,939 手）。
    """
    code = str(code)
    today = datetime.now().strftime('%Y%m%d')
    cache = {}
    try:
        with open(_VOL20_CACHE_FILE) as f:
            cache = json.load(f)
    except Exception:
        cache = {}
    hit = cache.get(code) or {}
    if hit.get('date') == today:
        return hit.get('vol20')

    prefix = 'sh' if market == 'sh' else 'sz'
    url = (f'https://web.ifzq.gtimg.cn/appstock/app/fqkline/get'
           f'?param={prefix}{code},day,,,40,qfq')
    try:
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=15) as resp:
            d = json.loads(resp.read().decode('utf-8', 'ignore'))
        node = (d.get('data') or {}).get(f'{prefix}{code}') or {}
        arr = node.get('qfqday') or node.get('day') or []
        # 剔除今日未完成 bar（日期格式 YYYY-MM-DD）
        rows = [r for r in arr if str(r[0]) < datetime.now().strftime('%Y-%m-%d')]
        vols = [float(r[5]) for r in rows[-20:]]
        vol20 = round(sum(vols) / len(vols)) if vols else None
    except Exception:
        vol20 = None

    cache[code] = {'date': today, 'vol20': vol20}
    try:
        os.makedirs(os.path.dirname(_VOL20_CACHE_FILE), exist_ok=True)
        with open(_VOL20_CACHE_FILE, 'w') as f:
            json.dump(cache, f, indent=2)
    except Exception:
        pass
    return vol20


def check_position(code, name, market, cfg, state):
    """持仓：止损 / 观察线 / TP1-3 / 补仓位"""
    name = f'{name}({code})'   # 老大要求：预警信息一律带代码
    if cfg.get('status') != 'holding':
        return None  # 只监控 holding 状态的持仓

    data = fetch_stock(code, market)
    if 'err' in data:
        return f'{name} 数据获取失败: {data["err"]}'

    price = data['price']
    ratio = data['ratio']
    msgs = []

    # ── 2026-11-11 修复：触发源取「现价 + 当日极值」中更激进的一侧 ────────
    # 背景：cron 每 5 分钟采样「现价」，盘中瞬间冲高/跳水若在两个采样点之间发生，
    # 就会被判成「没触达」。2026-11-11 实测：159583 旧 TP2 = 1.154，腾讯行情
    # parts[33]（当日最高）= 1.154 已触达，但分时逐笔最高仅 1.152、采样现价更低
    # → TP2 从未触发 = 漏提醒。
    # 口径：TP/上行线用 max(现价, 当日最高)；止损/下行线用 min(现价, 当日最低)。
    # 解析与两个护栏统一走 resolve_extremes()（候选股同一套口径）。
    up_price, down_price, day_high, day_low = resolve_extremes(data)

    # 1. 止损
    sl = cfg.get('stop_loss')
    # ── 2026-10-26 修复（观察期口径，与集合竞价日报 10/26 同口径）────────
    # observation_mode_*.enabled 的持仓，红线是 exit_line 不是台账 stop_loss：
    #   513050 SL 1.06 vs 现价 0.946 (-10.8%)、159326 SL 1.50 vs 1.433 (-4.5%)
    #   两条 stop_loss 早已失效，继续按它推送 = 每日假止损噪音。
    # exit_line（离场线）+ 减亏线由 remaining3_watchdog.py 独占推送
    #   （cron 2683e138ccda 15:35 收盘 + 2ecb3813de71 */15 盘中），本脚本不重复推。
    obs = cfg.get('observation_mode_20261023') or {}
    obs_on = bool(obs.get('enabled')) and obs.get('exit_line') is not None
    if obs_on:
        sl = float(obs['exit_line'])   # 显示用红线改成离场线
    tp_list = get_take_profit_list(cfg)
    # ── 2026-11-27 止损口径改 A+B（老大定，159516 插针教训）──────────────
    # A 收盘确认：14:50 后 现价 ≤ 生效止损 才判止损（现价≈收盘价），插针不误杀
    # B 缓冲带：盘中最低价 跌破 (生效止损 − 0.5×ATR14) 立即判止损，防崩盘/跳空
    #   中间态（插针到止损位附近但未穿缓冲带）不推消息，只算没触发
    # 历史：2026-11-10 曾否决「纯收盘确认」（515790 300日样本尾部 -208→-519），
    #      所以保留缓冲带做盘中第一道防线，两者并用。
    # ATR 取不到时（get_atr14=None）退回原始口径：盘中最低价 ≤ 止损即推。
    eff_sl = get_effective_stop_loss(cfg, tp_list)
    if not obs_on and eff_sl is not None:
        eff_sl = float(eff_sl)
        atr = get_atr14(code, market)
        buf = round(0.5 * atr, 4) if atr else 0.0
        hard = round(eff_sl - buf, 4)
        hit = None
        if buf > 0:
            if in_tail_window() and price <= eff_sl:
                hit = 'close'
            elif down_price <= hard:
                hit = 'buffer'
        elif down_price <= eff_sl:
            hit = 'legacy'

        tier = 'stop_loss'
        if hit and state_should_trigger(state, code, tier):
            base_sl = cfg.get('stop_loss')
            moved = ''
            if base_sl is not None and eff_sl != float(base_sl):
                moved = f'（已移动止损，基础 {base_sl} → {eff_sl}）'
            extra = f'（当日最低 {day_low:.3f}）' if day_low and day_low < price else ''
            if hit == 'close':
                msg = f'🔴 {name} 收盘确认跌破止损！现价{price:.3f}{extra} ≤ 止损{eff_sl}{moved}，请确认卖出'
            elif hit == 'buffer':
                msg = (f'🔴 {name} 击穿止损缓冲带！现价{price:.3f}{extra} ≤ {hard}'
                       f'（止损{eff_sl} − 0.5ATR={buf}）{moved}，请确认卖出')
            else:
                msg = f'🔴 {name} 触发止损！现价{price:.3f}{extra} ≤ 止损{eff_sl}{moved}，请确认卖出'
            send_feishu(msg, '🔴')
            state = state_mark(state, code, tier)
            return msg, state

    # 2. 观察线
    wl = cfg.get('watch_line')
    if wl and down_price <= float(wl):
        tier = 'watch_line'
        if state_should_trigger(state, code, tier):
            extra = f'（当日最低 {day_low:.3f}）' if day_low and day_low < price else ''
            msg = f'🚨 {name} 跌破观察线！现价{price:.3f}{extra} ≤ {wl}，必须出局！'
            send_feishu(msg, '🚨')
            state = state_mark(state, code, tier)
            return msg, state

    # ── 2c. 收盘减仓线（2026-12-15 移到 2a/2b 之前 + 加放量闸）────────────
    # ① 位置前移的原因：减仓档是「动仓」tier，优先级高于 2a/2b 的「只提醒」。
    #    原来排在它们后面时，价格一旦跌破减仓线会先被 alert_drop_pct 吃掉并
    #    return（顺序 return 语义），减仓档永远轮不到 —— 规则写在台账里也不生效。
    #    600728 实测：warn_line 4.37 / alert_drop_pct −3.9%（对应 4.334）都高于
    #    减仓线 4.34 → 不前移则 4.34 以下必被 2a 拦截。
    # ② reduce_after：判减仓的时间窗起点，默认 '1450'（收盘确认口径）。
    #    600728 老大指定 '1430'（14:30 看一次）。
    # ③ reduce_vol_min：放量闸（量能归一倍数下限）。规则必须可执行 ——
    #    「破位且放量才减仓」只写进 YAML 而代码不校验 = 空转。
    #    量能归一 = 今日累计手数 ÷ 已过交易分钟 ÷ (20 日均量手数 ÷ 240)。
    red = cfg.get('reduce_below')
    if red is not None:
        win = str(cfg.get('reduce_after') or '1450')
        if datetime.now().strftime('%H%M') >= win:
            warn_l = cfg.get('warn_line')
            wl_txt = ''
            if warn_l:
                wl_txt = (f' | 预警线 {warn_l}'
                          + ('已破' if down_price <= float(warn_l) else '未破'))
            vol_ok = True
            vol_txt = ''
            vol_min = cfg.get('reduce_vol_min')
            if vol_min is not None:
                cum_vol, cum_amt = get_cum_volume(code, market)
                vol20 = get_vol20(code, market)
                elapsed = trading_minutes_elapsed()
                if cum_vol and vol20 and vol20 > 0 and elapsed > 0:
                    ratio_now = (cum_vol / elapsed) / (vol20 / 240.0)
                    vol_ok = ratio_now >= float(vol_min)
                    vol_txt = (f' | 量能归一 {ratio_now:.2f}'
                               f'（{cum_vol:.0f}手/{elapsed}分钟 ÷ 20日均量{vol20:.0f}手/240分钟，'
                               f'闸 ≥{float(vol_min):g}）')
                else:
                    vol_ok = False
                    vol_txt = ' | 量能数据缺失，无法校验放量闸 → 本次不触发减仓'
            if price <= float(red):
                if not vol_ok:
                    # 量能闸没过：单独 tier（不占用 reduce_close），量能后补上来仍能触发
                    tier = 'reduce_vol_miss'
                    if state_should_trigger(state, code, tier) and state_first_today(state, code, tier):
                        msg = (f'🔻 {name} 跌破减仓线 {float(red):g}，但放量闸未满足{vol_txt}'
                               f'{wl_txt} → 本次不减仓，继续守硬止损 {eff_sl}。')
                        send_feishu(msg, '🔻')
                        state = state_mark(state, code, tier)
                        return msg, state
                else:
                    tier = 'reduce_close'
                    if state_should_trigger(state, code, tier) and state_first_today(state, code, tier):
                        half = int(cfg.get('reduce_shares') or (int(cfg.get('shares') or 0) // 2))
                        msg = (f'🔻 {name} 尾盘跌破减仓线！现价{price:.3f} ≤ {float(red):g}'
                               f'（{win} 起判，现价≈收盘价）{vol_txt}{wl_txt}，'
                               f'建议减仓 {half} 份；剩余继续守硬止损 {eff_sl}。')
                        send_feishu(msg, '🔻')
                        state = state_mark(state, code, tier)
                        return msg, state

    # 2a. 日内跌幅预警（2026-11-25 新增，事件型：当日首次触发推一次）
    # 背景：159516 11/25 低开一路杀到 -4.47%，台账只有 stop_loss 0.455 一条线，
    #       跌幅再大也「不构成触发」→ 老大全天收不到任何提醒，以为没监控。
    # 语义 = 只提醒，不动仓位；阈值按持仓的波动率给（成长/半导体 -4%，宽基 -2.5%）。
    drop_l = cfg.get('alert_drop_pct')
    if drop_l is not None and data['chg_pct'] <= float(drop_l):
        tier = 'intraday_drop'
        if state_should_trigger(state, code, tier) and state_first_today(state, code, tier):
            extra = f'（当日最低 {day_low:.3f}）' if day_low and day_low < price else ''
            msg = (f'📉 {name} 日内跌幅预警！现价{price:.3f}（{data["chg_pct"]:+.2f}%）{extra} '
                   f'≤ 阈值{drop_l:g}%（仅预警，不动仓位）。硬止损 {eff_sl}。')
            send_feishu(msg, '📉')
            state = state_mark(state, code, tier)
            return msg, state

    # 2b. 预警线（2026-11-10 新增，515790 0.722）
    # 语义 = 只提醒，不减仓不清仓；与 stop_loss 分属不同字段 + 不同去重档位（tier=warn_line）。
    # 排序在止损之后：价格同时跌破 0.708 与 0.722 时，止损优先（硬风控 > 提示）。
    # 2026-11-25：改为当日首次触发（状态型线，否则每 5 分钟一条）。
    warn_l = cfg.get('warn_line')
    if warn_l and down_price <= float(warn_l):
        tier = 'warn_line'
        if state_should_trigger(state, code, tier) and state_first_today(state, code, tier):
            extra = f'（当日最低 {day_low:.3f}）' if day_low and day_low < price else ''
            msg = (f'⚠️ {name} 跌破预警线！现价{price:.3f}{extra} ≤ {warn_l}（仅预警，不减仓不清仓）。'
                   f'硬止损 {eff_sl}，跌破才清仓。')
            send_feishu(msg, '⚠️')
            state = state_mark(state, code, tier)
            return msg, state

    # 3. TP 触达（v3 schema 优先，老 schema fallback）
    # ── 2026-11-04 新增：T+1 可卖性校验（老大纠正「今天刚买，应该无法卖出」）──
    # A 股 ETF 买入当日不可卖。若全部筹码都是今日买入 → 今日 TP 不可执行，
    # 只提示「T+1 锁定，明日执行」，不推「请确认卖出」误导动作。
    today_str = datetime.now().strftime('%Y-%m-%d')
    batches = cfg.get('entry_batches') or []
    locked_shares = sum(int(b.get('shares') or 0) for b in batches
                        if str(b.get('date')) == today_str)
    total_shares = int(cfg.get('shares') or 0)
    sellable_shares = max(0, total_shares - locked_shares)
    for tp_item in tp_list:
        target = tp_item.get('target')
        status = tp_item.get('status', 'pending')
        # 跳过已 cleared / done 的 TP（实物化后不再触发）
        # 2026-10-26: suspended 也跳过（159326 8/17 B 方案老大手动挂起 TP1-3，
        #   挂起状态不应由脚本自动恢复推送）
        # 2026-11-05: not_executed_by_owner 也跳过（159516 老大明确「已经封板，我不想卖」
        #   → TP1/TP2/TP3 三档全部作废；若不跳过，明天会再次推「请确认卖出」）
        if status in ('cleared', 'done', 'suspended', 'not_executed_by_owner'):
            continue
        # ── 2026-12-17 老大定：TP 判据为「检查时现价触达」，去掉当日最高口径 ──────
        # 旧口径 up_price = max(现价, 当日最高)：当日最高一摸到档位，之后每轮
        # （cron 5 分钟）都成立 → 600990 TP1 16.09 / 当日最高 16.34 全天反复推
        # 「请确认卖出 100 份」，即使现价已回落。
        # 老大要求：只要当前价格符合条件（检查时现价 ≥ 档位）就触发预警；现价在
        # 档位上方时每轮都推（不加当日一次限制），现价回落到档位下方即停。
        # 代价：盘中瞬间冲高若未被采样会漏报 —— 老大明确接受。
        if target and price >= float(target):
            tier = f"tp{tp_item['level']}"
            if state_should_trigger(state, code, tier):
                reduce_shares = tp_item.get('shares', 0)
                if not reduce_shares:
                    reduce_shares = round(cfg.get('shares', 0) / 3)
                # v3 schema 走 reduction_shares（clear shared state）
                emoji = '🟢' if tp_item.get('level', 1) <= 2 else '⭐'
                # 触发价标注：判据是现价，当日最高只作参考附注（避免误读为「现价已达标」）
                px_txt = f'现价 {price:.3f}'
                if day_high and day_high > price:
                    px_txt += f'（当日最高 {day_high:.3f}）'
                # ── T+1 校验：可卖份数不足 → 不推「请确认卖出」，改推明日执行 ──
                if reduce_shares and reduce_shares > sellable_shares:
                    msg = (f'{emoji} {name} 触及TP{tp_item["level"]}！{px_txt} ≥ {target}，'
                           f'但今日买入 {locked_shares} 份 T+1 锁定（可卖 {sellable_shares} 份）'
                           f'→ 明日(T+1)开盘执行卖出 {reduce_shares} 份')
                    msg += f' | 五档比{ratio:.2f}'
                    send_feishu(msg, emoji)
                    state = state_mark(state, code, tier)
                    return msg, state
                if reduce_shares and reduce_shares > 0:
                    msg = f'{emoji} {name} 触及TP{tp_item["level"]}！{px_txt} ≥ {target}，请确认卖出 {reduce_shares} 份'
                else:
                    msg = f'{emoji} {name} 触及TP{tp_item["level"]}！{px_txt} ≥ {target}，请确认卖出'
                # ── 2026-11-10 成交登记指引 ──
                # 卖出在券商 App 由老大执行；执行后必须登记台账 status → done，
                # 否则移动止损不会生效（生效止损仍停在基础 SL），且持仓份额口径错。
                msg += (f' | 成交后请回复龙爪登记（自动改 status=done + 扣减份额 + 上移止损）：'
                        f'「{code} TP{tp_item["level"]} 已卖 {reduce_shares} 份 @ 实际成交价」'
                        f'（或手动跑 tp_exec.py {code} {tp_item["level"]} --price <成交价>）')
                msg += f' | 五档比{ratio:.2f}'
                send_feishu(msg, emoji)
                state = state_mark(state, code, tier)
                return msg, state

    # 4. 补仓位（v3 schema 已在 pending_orders.yaml；fallback 老字段）
    add_list = get_add_position_list(cfg)
    for add_item in add_list:
        target = add_item.get('target')
        status = add_item.get('status', 'pending')
        # 已 cancelled / filled / expired 不再触发
        if status in ('cancelled', 'filled', 'expired'):
            continue
        if target and down_price <= float(target):
            tier = f"add_pos_{add_item['level']}"
            if state_should_trigger(state, code, tier):
                add_shares = add_item.get('shares', 0)
                extra = f'（当日最低 {day_low:.3f}）' if day_low and day_low < price else ''
                if add_shares:
                    msg = f'📥 {name} 加仓{add_item["level"]}信号！现价{price:.3f}{extra} ≤ 目标{target}，请确认加仓 {add_shares} 份'
                else:
                    msg = f'📥 {name} 加仓{add_item["level"]}信号！现价{price:.3f}{extra} ≤ 目标{target}，请确认加仓'
                msg += f' | 五档比{ratio:.2f}'
                send_feishu(msg, '📥')
                state = state_mark(state, code, tier)
                return msg, state

    # 不触发 → 仅返回状态文本
    # 2026-10-26: 返回纯字符串（不是 tuple）→ 调用方不会把它塞进 triggered_msgs
    if obs_on:
        sl_str = f'离场线{sl}'
        mode_tag = '[观察期]'
    else:
        sl_str = f'止损{sl}' if sl else ''
        if eff_sl is not None and sl is not None and eff_sl != float(sl):
            sl_str = f'止损{sl}→生效{eff_sl}'
        mode_tag = ''
    warn_l = cfg.get('warn_line')
    if warn_l:
        sl_str += f' 预警{warn_l}'
    # v3 schema tp list 转 str
    tp_str = ' '.join([f"TP{i['level']}={i['target']}({i.get('status','?')[:3]})" for i in tp_list])
    # LONGZHUA FIXED 2026-08-04: 之前用 TP 循环的 target 变量显示，导致 add_str 始终 None；
    # 现改为直接读 cfg.get('add_position_1_target') / add_position_2_target
    add_str_parts = []
    for a in add_list:
        add_str_parts.append(f"加仓{a['level']}={a['target']}")
    add_str = ' '.join(add_str_parts)
    head = f'{name} {price:.3f}({data["chg_pct"]:+.2f}%) 五档比{ratio:.2f}'
    if mode_tag:
        head += f' {mode_tag}'
    info = f'{head} | {sl_str} | {tp_str} {add_str}'.strip()
    return info


# ─── 候选股监控 ───────────────────────────────────────────────────────────
def check_watched(code, name, market, cfg, state):
    # 2026-12-09 老大指示：回马枪池其余票暂时静音（cfg['mute']=1）——跟踪照旧
    # （评估、state 去重、cron 日志留痕全部不变），只是不推飞书。涨停/V反包
    # 事件线同静音。解除：把池条目 mute 字段删掉或设 0。
    _muted = bool(cfg.get('mute'))
    def _push(text, emoji='🐉'):
        if _muted:
            import sys as _sys
            print(f'[MUTED-{code}] {emoji} {str(text)[:100]}', file=_sys.stderr)
            return
        send_feishu(text, emoji)

    """候选股：建仓触发 (entry_max) / reversal / pullback

    ── 2026-11-11 改造：状态语义 → 穿越语义 ──────────────────────────────
    旧逻辑：reversal 型判「现价 >= entry_max」= 状态判断。后果有两类，都实测到：
      (a) 长期站在触发位之上的票（300629/159869/159928/512480）每天重推一遍
          「反弹确认」—— 状态重置（state 按交易日重置）后就再推一次，纯噪音；
      (b) 已经在接货区上方的票还会推「请确认建仓」—— 300629 台账明写
          「等回踩 17.3-17.5 接货，不追高」，但现价 18.43 仍被判为「站回17.5」，
          等于推了一条追高信号。
    新逻辑：判「穿越」—— 触发价是盘中被穿越的那一侧，且必须是从触发位另一侧
      走过来的。entry_max 上方 = 上穿触发（reversal/new_theme）；
      entry_max 下方 = 下穿触发（pullback）。
      穿越方向由 prev（昨收）与触发位的关系决定：
        prev < 触发位 且 现价/极值 >= 触发位  → 上穿 → 成立
        prev >= 触发位 且 现价/极值 < 触发位  → 下穿 → 成立（pullback 回调）
      「长期站在上方」= prev >= 触发位 且 现价仍 >= 触发位 → 无穿越 → 不推。
    极值口径与持仓统一走 resolve_extremes()（含防御校验 + 跨日守卫）。
    """
    name = f'{name}({code})'   # 老大要求：预警信息一律带代码
    # 2026-11-25：短线游资票标记，推送里一眼能认出不是主池标的
    if cfg.get('pool_tag') == 'short_term':
        name = f'[短线]{name}'
    trigger_price = cfg.get('entry_max')
    ideal_price  = cfg.get('entry_min')
    rmn          = cfg.get('ratio_min', 0)
    # 2026-12-09 老大点头：个股五档比闸失效（挂单是冰山一角，瞬时比值是噪音）。
    # 实测候选池 14 只 13:26 同刻比值 0.21~19.39，盘口挂单仅占当日成交量 0.00~0.01%，
    # 东信和平 13:21 比值 0.20 被拦、13:23 涨停；蓝箭电子 2.64→0.68 仅隔 13 分钟。
    # ETF 有做市商双边挂单（盘口厚），保留该闸；个股统一失效，确认交给
    # 量比（confirm_vol_min/max）+ 收盘位置 + confirm_rounds + 板块/资金闸。
    # 台账 ratio_min 字段保留原值备查，脚本层覆盖，不改 14 个条目。
    ETF_PREFIXES = ('15', '16', '51', '52', '56', '58', '59')
    if rmn and not code.startswith(ETF_PREFIXES):
        rmn = 0
    sl           = cfg.get('stop_loss')
    sig_type     = cfg.get('signal_type', 'pullback')
    # 观察型：只提示触达评估位，不推建仓指令（老大明确「观察不改档」的票）
    observe_only = bool(cfg.get('observe_only')) or str(cfg.get('status', '')).startswith('cleared_')

    if trigger_price is None:
        return f'{name} 无 entry_max 跳过'

    data = fetch_stock(code, market)
    if 'err' in data:
        return f'{name} 数据获取失败: {data["err"]}'

    price = data['price']
    ratio = data['ratio']
    prev  = data.get('prev') or price
    up_price, down_price, day_high, day_low = resolve_extremes(data)
    trigger_price = float(trigger_price)
    prev_f = float(prev)

    # ── 跨日守卫（候选股专属，比持仓更严）────────────────────────────────
    # 穿越判定需要「昨收 prev」和「今日现价/极值」属于同一个交易日链条。
    # 腾讯在盘前/非交易时段返回的是上一交易日的完整快照（quote_ts 形如
    # 20261111161445），此时 price = 上一交易日收盘、prev = 上上一交易日收盘。
    # 若拿它算穿越：明日开盘前会推出「昨天发生的上穿」= 过期信号。
    # 故非今日快照一律不评估穿越。
    quote_ts = str(data.get('quote_ts') or '')
    if quote_ts[:8] != datetime.now().strftime('%Y%m%d'):
        return (f'{name} {price:.2f}({data["chg_pct"]:+.2f}%) 行情快照非今日'
                f'（{quote_ts or "无时间戳"}），暂不评估穿越')

    # ── 2026-12-04 新增：候选池「涨停 / V 型反包」事件线 ────────────────────
    # 背景：000536 12-04 早盘破 3.52（作废）后 V 反涨停 3.97，全天零推送——
    # 旧逻辑只有「回踩建仓」一条单向判定，作废后状态机闭嘴、TP 只对持仓生效、
    # 涨停事件在情绪脚本里与监控主循环不通信。补两条事件线补上盲区。
    # 事件型走「当日一次」去重（状态型语义，防 5 分钟轮询刷屏）；state 是
    # main() 传进来的同一 dict，原地改保证末尾 state_save 落盘。
    _today = datetime.now().strftime('%Y-%m-%d')
    if state.get('date') != _today:
        state['date'] = _today
        state['triggered'] = {}
    _fired = state['triggered'].get(code) or []

    # 涨停线：主板/中小板 10%，创业板 30/科创板 68 20%（ST 票候选池不收，不设 5% 档）
    _cap = 0.20 if code[:2] in ('30', '68') else 0.10
    _limit_up = round(float(prev_f) * (1 + _cap), 2)
    if price >= _limit_up - 1e-9 and 'limit_up' not in _fired:
        state['triggered'].setdefault(code, []).append('limit_up')
        _push(f'🔴 {name} 涨停 {price:.2f}！候选池情绪激活——原参数若已作废，今日收盘后需重估入池', '🔴')
        return f'{name} {price:.2f}({data["chg_pct"]:+.2f}%) 涨停预警已推（limit_up）'

    # ── 2026-12-09 新增：涨停台静默（老大点头）────────────────────────────
    # 背景：002017 13:23 封板后，13:31/13:35/13:41 建仓分支连推「请确认建仓」
    # —— 封板买不到，追板是情绪票玩法不属于波段体系；卖五档为 0 时腾讯五档比
    # 被脚本置 10，旧闸也拦不住。现价 ≥ 涨停价 95%（10% 板 ≈ +9.5%、20% 板
    # ≈ +19%）即视为涨停台，建仓分支（reversal/pullback/new_theme）全部静默，
    # 只保留上面的涨停预警事件线。炸板回落后自动恢复评估。
    if price >= float(prev_f) * (1 + _cap * 0.95):
        return (f'{name} {price:.2f}({data["chg_pct"]:+.2f}%) 已在涨停台'
                f'（涨停 {_limit_up:g} 的 95% 以上），建仓分支静默，只留涨停预警')

    # V 型反包线：当日最低曾破止损或 confirm_low_floor（= 原参数作废），
    # 但现价已收回下沿/触发位上方 → 提醒「此票没死，明日重估」，不构成当日建仓指令。
    _floor = cfg.get('confirm_low_floor')
    _broke_sl = sl is not None and down_price <= float(sl)
    _broke_floor = _floor is not None and day_low is not None and day_low < float(_floor)
    _recover_ref = float(_floor) if _floor is not None else trigger_price
    if (_broke_sl or _broke_floor) and price >= _recover_ref - 1e-9 and 'v_reversal' not in _fired:
        state['triggered'].setdefault(code, []).append('v_reversal')
        _what = '止损' if _broke_sl else f'下沿 {_floor:g}'
        _push(f'🔄 {name} V 型反包：当日最低 {down_price:.2f} 曾破{_what}，'
                    f'现价 {price:.2f} 已收回（涨 {data["chg_pct"]:+.2f}%）——原参数当日作废，明日重估', '🔄')
        return f'{name} {price:.2f}({data["chg_pct"]:+.2f}%) V 型反包预警已推（v_reversal）'

    # watch 型：只观察不触发
    if sig_type == 'watch':
        return f'{name} {price:.2f}({data["chg_pct"]:+.2f}%) 观察中'

    # ── 2026-10-23 修复 2 坑（备份 stock_monitor.py.bak.20261023_0950_pre_new_theme_fix）──
    #
    # 坑 1：已跌破自身止损位的候选，一律不推建仓信号。
    #       P0-15 四件套里 remove_triggers 定义了"收盘价 < stop_loss → 移出候选"，
    #       在止损位下方再喊"请确认建仓"是自相矛盾的信号（2026-10-23 09:30 英维克
    #       42.80 < SL 43.0、09:35 禾望电气 21.89 < SL 25.0 被推建仓信号）。
    # 2026-11-11：改用 down_price（当日最低）判定 —— 盘中破位后收回也要拦住，
    #       否则「当日最低已破 SL」仍会被推建仓信号。
    if sl and down_price <= float(sl):
        return f'{name} {price:.2f}({data["chg_pct"]:+.2f}%) 已破止损{sl}，不触发建仓'

    # ── 穿越判定（状态语义 → 穿越语义）────────────────────────────────────
    # 上穿：昨收在触发位下方，今日盘中/收盘已上到触发位或之上
    cross_up   = (prev_f < trigger_price) and (up_price >= trigger_price)
    # 下穿：昨收在触发位上方，今日盘中/收盘已下到触发位或之下
    cross_down = (prev_f >= trigger_price) and (down_price < trigger_price)

    def _price_label(direction):
        """触发价展示：来自极值时写「当日最高/最低」，否则写「现价」

        direction: 'up' 用当日最高，'down' 用当日最低 —— 必须与触发方向一致，
        否则会出现「当日最高 1.240 下穿 1.22」这种方向自相矛盾的文案。
        """
        if direction == 'up' and up_price > price and abs(up_price - price) > 1e-9:
            return f'当日最高 {up_price:.3f}'
        if direction == 'down' and down_price < price and abs(down_price - price) > 1e-9:
            return f'当日最低 {down_price:.3f}'
        return f'现价 {price:.3f}'

    _lbl_up = _price_label('up')
    _lbl_down = _price_label('down')

    # ── 2026-12-21 修「pending 泄漏」：穿越条件不成立就统一清计数 ──────────
    # 为什么放在这里：连续确认闸的计数（state_pending_gate）一旦放行过，会在
    #   pending 里留一个 fired 标记（防同一条件重放）。但**条件失效时必须清掉**，
    #   否则 fired 标记永久挂着 → 条件恢复后再也不推送（比刷屏更糟：静默漏信号）。
    # 旧代码只在「_confirm_gate 失败」这一个 return 点清 pending
    #   （第 2118 行附近），而 pullback 分支有 6+ 个 return 点
    #   （未下穿 / 现价超触发位 / 跌破接货区下沿 / 开盘即越过 / 今日已下穿…），
    #   走那些路径时 pending 不清 → fired 标记泄漏。
    # 治本：把清理提到**穿越判定之后、所有分支之前** —— 条件不成立就清，
    #   一次覆盖全部 return 路径，不需要逐个加。
    # ⚠ 只清本票的 pending，不动其它票。
    # ⚠ 「已破止损」在穿越判定之前就 return 了 → 那条路径的 pending 不清，
    #   但止损出局后条目应被移出池，pending 残留无害（下次条件成立时会因
    #   7 分钟连续性校验失败而重新计数）。
    _cross_ok = cross_up or cross_down
    if not _cross_ok:
        state_pending_clear(state, code)

    def _confirm_gate(cfg, data, price, day_low):
        """YAML 声明的「确认条件」逐条硬校验（缺省不校验）。

        背景：510880 的 condition 写的是「回踩 3.372-3.380 缩量企稳（当日不创新低且收阳）」，
        但旧代码只校验 cross_down + 五档比，于是 11-24 一根放量阴线（最低 3.367 破区间、
        量比 1.20、收 3.376 < 开盘 3.380）照样每 5 分钟推「建仓信号」。
        治本是让代码真的去校验 condition 里写的每一项，而不是事后屏蔽重复。
        """
        missing = []
        # 2026-12-08 B 方案：防飞刀闸从布尔开关升级为「当日跌幅上限」。
        # confirm_bullish: true ≡ confirm_max_drop_pct: 1.0（旧语义 price < open×0.99 向后兼容）；
        # confirm_max_drop_pct: X = 现价比当日开盘跌超 X% 即拦截（单边阴跌不接飞刀）。
        # 两者同配取更严（更小值）；confirm_bullish: false 且未配 max_drop_pct = 不启用这道闸。
        # 实例：2026-12-08 600900 开 31.15 现价 30.53 = -1.99%，confirm_bullish 布尔版
        # 只会一刀切（要么 1% 全拦要么全放），升级后 2.0 可放行正常回踩、拦住深跌。
        _drop_pct = cfg.get('confirm_max_drop_pct')
        if cfg.get('confirm_bullish'):
            _drop_pct = 1.0 if _drop_pct is None else min(float(_drop_pct), 1.0)
        if _drop_pct is not None:
            op = data.get('open')
            if op is not None and price < float(op) * (1 - float(_drop_pct) / 100):
                missing.append(
                    f'当日跌幅过深（现价 {price:.3f} 比开盘 {float(op):g} 跌超 '
                    f'{float(_drop_pct):g}%，单边阴跌不接飞刀）')
        vmax = cfg.get('confirm_vol_max')
        if vmax is not None:
            v = data.get('vol_ratio')
            if v is None:
                missing.append('量比数据缺失')
            elif v > float(vmax):
                missing.append(f'缩量（量比 {v:.2f} 需 ≤ {vmax}）')
        floor = cfg.get('confirm_low_floor')
        if floor is not None and day_low is not None and day_low < float(floor):
            missing.append(f'不破区间下沿 {floor:g}（当日最低 {day_low:.3f}）')
        above = cfg.get('confirm_above')
        if above is not None and price < float(above):
            missing.append(f'站上 {float(above):g}（现价 {price:.3f}）')
        vmin = cfg.get('confirm_vol_min')
        if vmin is not None:
            v = data.get('vol_ratio')
            if v is None:
                missing.append('量比数据缺失')
            elif v < float(vmin):
                missing.append(f'放量（量比 {v:.2f} 需 ≥ {vmin}）')
        # 收盘位置闸（2026-12-07 新增）：收盘价在当日振幅区间的相对位置（0~100%）。
        # 用途：在「没有板块闸可用的赛道」（如港股科技，hithink 板块库里没有对应板块，
        # 且东财主力资金流接口会被拒）做资金流向的代理判断。
        # 原理：主力净流出期间的特征是「缩量 + 收盘位置低（尾盘被压）」；净流入时相反。
        # 2026-12-07 实测 513180：11-30~12-04 连续主力净流出期间收盘位置 83%→14%→38%→44%→6%，
        # 而 11-27 那根 +5.58% 的真反弹收盘位置 96.3%。故用「收盘位置 ≥ 阈值」作为资金转正的代理。
        cpos_min = cfg.get('confirm_close_pos_min')
        if cpos_min is not None:
            hi = data.get('high')
            lo = data.get('low')
            if hi is None or lo is None or float(hi) <= float(lo):
                missing.append('收盘位置数据缺失（无高低价）')
            else:
                cpos = (price - float(lo)) / (float(hi) - float(lo)) * 100
                if cpos < float(cpos_min):
                    missing.append(
                        f'收盘位置偏低（{cpos:.0f}% 需 ≥ {float(cpos_min):.0f}%，'
                        f'现价 {price:.3f} 收在当日 {lo:.3f}~{hi:.3f} 区间的下沿）')
        # 板块排名闸（2026-12-07 新增）：板块不转强就不建仓。
        # 002017 东信和平实例：12-07 量子科技 470/480（97.9%）、信创 334/480，
        # 板块闸否 → 即使价格回到接货区也不发建仓信号，等板块同步转强再动。
        #
        # ⚠️ 达标时的排名说明走**返回值**而非塞进 missing —— missing 语义是「未满足的条件」，
        # 混入说明会让日志出现「条件未满足：量子科技排名 12/480」这种自相矛盾的话。
        _sr_ok = True
        _sr_detail = ''
        _sr_max = cfg.get('sector_rank_max')
        if _sr_max is not None:
            _secs = cfg.get('sectors') or []
            _sr_ok, _sr_miss, _sr_detail = sector_rank_gate(cfg, _secs)
            if not _sr_ok:
                missing.extend(_sr_miss)

        # 主力资金闸（2026-12-07 新增）：**资金第一，板块第二**。
        # 与板块闸的关键差别：板块闸是「加分项」，资金闸对情绪票是「否决项」——
        # 因为情绪票没有估值底，回落时唯一能判「有没有人接」的就是主力资金。
        # 603610 实例：当日 +1761 万看着还行，但 20 日累计 −1067 万，是散户抬的假板。
        _detail_parts = []
        if _sr_detail:
            _detail_parts.append(f'板块 {_sr_detail}')
        if cfg.get('flow_gate'):
            _fl_ok, _fl_miss, _fl_detail = flow_gate(cfg, code, market,
                                                     data.get('float_mcap'))
            if not _fl_ok:
                missing.extend(_fl_miss)
            elif _fl_detail:
                _detail_parts.append(f'资金 {_fl_detail}')
        return (not missing), missing, '；'.join(_detail_parts)

    def _emit(tier, msg):
        rg = market_regime()
        if rg and rg.get('state') == 'down':
            msg += f"　⚠ 大盘20日 {rg['pct'] * 100:+.1f}%（跌市），建议半仓、缩短持有"
            if rg.get('mode') == 'risk_off':
                msg += (f"；⚠ 避险模式：防御组5日超额 {rg['spread']:+.1f} 个点，"
                        f"题材/动量票不追，只做防御线回踩")
        _push(msg, '✅')
        st = state_mark(state, code, tier)
        return msg, st

    # 坑 2：new_theme 型（status=waiting_observe）的触发方向是"涨到 entry_max"
    #       （距 60 日高点收窄至 -25% 内），不是"跌到 entry_max 以下"。
    #       旧代码让 new_theme 落到默认 pullback 分支 → 现价远低于 entry_max 时恒成立
    #       → 9/30 英维克 / 9/35 禾望电气 假建仓信号（两者都远在 entry_max 之下，
    #       涨到 82.86 / 50.25 才够到建仓评估位）。
    if sig_type == 'new_theme':
        if cross_up and ratio >= rmn:
            tier = 'new_theme'
            okp, pmsg = state_pending_gate(state, code, tier, cfg.get('confirm_rounds'))
            if not okp:
                return (f'{name} {price:.2f}({data["chg_pct"]:+.2f}%) 已达评估位，{pmsg}')
            if state_should_trigger(state, code, tier):
                msg = f'✅ {name} 达到建仓评估位！{_lbl_up} ≥ {trigger_price:g}'
                if rmn:
                    msg += f'，五档比{ratio:.2f}'
                if sl: msg += f'，止损{sl}'
                msg += '，请确认建仓' if not observe_only else '，（观察位触达，不构成下单指令）'
                return _emit(tier, msg)
        return f'{name} {price:.2f}({data["chg_pct"]:+.2f}%) 等待涨至{trigger_price:g}'

    # reversal 型：反弹站回 entry_max（穿越语义：昨收在下方 → 今日上穿）
    if sig_type == 'reversal':
        if cross_up and ratio >= rmn:
            # ── 2026-12-18 新增「现价必须在触发位上方」闸（老大点头）────────────
            # 问题：reversal 用 up_price（= max(现价, 当日最高)）判穿越，
            #   但确认闸全部按**现价**算（收盘位置/量比/站上 MA 等）。
            #   于是「09:30 冲过 12.89 一次、之后回落到 12.82」这种日内假上穿，
            #   靠当日最高仍能放行 → 09:56 推出一条现价根本不在触发位上方的建仓指令。
            #   实例：603305 旭升集团 2026-12-18，09:56 推「当日最高 12.970 上穿 12.89」，
            #   而 10:05 实测现价 12.84（在触发位下方）、收盘位置 50%（闸门需 ≥55%）。
            #   pullback 分支早就有这道闸（「现价必须仍在接货区」），reversal 缺，
            #   两边口径不一致 —— 同一份台账两套语义，属系统性缺陷。
            # 修法：reversal 放行前要求 **现价 ≥ 触发位**（用现价，不用极值）。
            #   与 pullback 的接货区闸对称：pullback 要求现价在接货区内，
            #   reversal 要求现价在触发位上方。
            # 影响面：所有 reversal 型候选（159865/002270/603305/159766/513180 等）。
            if price < trigger_price - 1e-9:
                state_pending_clear(state, code)
                return (f'{name} {price:.2f}({data["chg_pct"]:+.2f}%) 已上穿{trigger_price:g}，'
                        f'但现价已回落至触发位下方（现价 {price:.3f} < {trigger_price:g}），'
                        f'不构成建仓触发（当日最高 {up_price:.3f} 仅留痕）')
            ok, missing, sr_detail = _confirm_gate(cfg, data, price, day_low)
            if not ok:
                state_pending_clear(state, code)
                return (f'{name} {price:.2f}({data["chg_pct"]:+.2f}%) 已上穿{trigger_price:g}，'
                        f'确认条件未满足：' + '、'.join(missing))
            tier = 'reversal'
            okp, pmsg = state_pending_gate(state, code, tier, cfg.get('confirm_rounds'))
            if not okp:
                return (f'{name} {price:.2f}({data["chg_pct"]:+.2f}%) 条件已满足，{pmsg}')
            if state_should_trigger(state, code, tier):
                msg = f'✅ {name} 反弹确认！{_lbl_up}上穿{trigger_price:g}'
                if rmn:
                    msg += f'，五档比{ratio:.2f}'
                if sl: msg += f'，止损{sl}'
                if sr_detail: msg += f'，{sr_detail}'
                msg += '，请确认建仓' if not observe_only else '，（观察位触达，不构成下单指令）'
                return _emit(tier, msg)
        if cross_up:
            # 2026-12-07 修：cross_up 成立但被五档比卡住时，**不能**落进下面的
            # 「已在触发位上方（非今日上穿）」分支 —— 那个说法把原因说反了：
            # 实际是「今日已上穿，但五档比不足」，不是「非今日上穿」。
            # 影响面：所有 reversal 型候选（159766 / 002017 / 513180 等），
            # 老大会误以为「昨天就上穿了，不用管」，实际只差一个确认条件。
            return (f'{name} {price:.2f}({data["chg_pct"]:+.2f}%) 已上穿{trigger_price:g}，'
                    f'但五档比{ratio:.2f} 不足 {rmn:g}，不触发建仓')
        if up_price >= trigger_price:
            # 已在上方 —— 若不是今日上穿，就是「长期站上方」，不再重复推
            return (f'{name} {price:.2f}({data["chg_pct"]:+.2f}%) 已在{trigger_price:g}上方'
                    f'（非今日上穿，不构成触发）')
        return f'{name} {price:.2f}({data["chg_pct"]:+.2f}%) 等反弹上穿{trigger_price:g}'

    # pullback 型（默认）：回调到 entry_max 以下（穿越语义：昨收在上方 → 今日下穿）
    #
    # 2026-11-19：加「接货价闸门」——当日最低曾下穿触发位，但现价已回到触发位
    #   上方时，不出建仓指令。否则推的就是一条追高信号：11-19 001358 当日最低
    #   24.29 < 触发位 25.00（穿越成立），而现价已回到 27.51，此时按当日最低
    #   判定会反复推「建仓信号！当日最低 24.290 下穿 25.000」＝让老大在 27.5
    #   追高，实际接货区是 24.50-25.00。
    #   判据：现价必须仍在触发位之下（= 现价真在接货区里），才允许出建仓指令。
    if cross_down and price <= trigger_price and ratio >= rmn:
        # 接货区下沿：跌破 entry_min 说明「回踩」变成了「跌穿」，不是接货位
        if ideal_price is not None and price < float(ideal_price):
            return (f'{name} {price:.2f}({data["chg_pct"]:+.2f}%) 已跌破接货区下沿 '
                    f'{float(ideal_price):g}，不触发建仓（等下一档或重新评估）')
        ok, missing, sr_detail = _confirm_gate(cfg, data, price, day_low)
        if not ok:
            state_pending_clear(state, code)
            return (f'{name} {price:.2f}({data["chg_pct"]:+.2f}%) 已进入接货区，'
                    f'确认条件未满足：' + '、'.join(missing))
        tier = 'pullback'
        okp, pmsg = state_pending_gate(state, code, tier, cfg.get('confirm_rounds'))
        if not okp:
            return (f'{name} {price:.2f}({data["chg_pct"]:+.2f}%) 条件已满足，{pmsg}')
        if state_should_trigger(state, code, tier):
            # 2026-12-17 修：个股五档比闸已失效（rmn=0），文案不再印「五档比 0.99」
            # —— 600900 信号里出现 0.99 < ratio_min 1.0 仍触发，看着像闸坏了。
            msg = f'✅ {name} 建仓信号！{_lbl_down}下穿{trigger_price:g}'
            if rmn:
                msg += f'，五档比{ratio:.2f}'
            if sl: msg += f'，止损{sl}'
            if sr_detail: msg += f'，{sr_detail}'
            _op, _osh = cfg.get('order_price'), cfg.get('order_shares')
            if _op and _osh:
                msg += f'，参考挂单 {float(_op):g}×{int(_osh)}股'
            msg += '，请确认建仓' if not observe_only else '，（观察位触达，不构成下单指令）'
            return _emit(tier, msg)
    if cross_down and price > trigger_price:
        return (f'{name} {price:.2f}({data["chg_pct"]:+.2f}%) 当日最低 {down_price:.3f} 曾下穿'
                f'{trigger_price:g}，但现价已回到触发位上方（非有效接货位，不构成建仓触发）')
    if down_price < trigger_price:
        if price > trigger_price:
            return (f'{name} {price:.2f}({data["chg_pct"]:+.2f}%) 开盘即越过{trigger_price:g}'
                    f'（今日最低 {down_price:.3f} 曾在其下方，现价已冲高）→ 未给接货机会')
        # 2026-12-07 修：cross_down 成立但被五档比卡住时，**不能**说成「非今日下穿」——
        # 那是把原因说反了（与 1183 行 reversal 分支同型）。301348 14:19 实测：
        # 昨收 20.78 已下穿 20.5、现价 20.25 仍在下方，真实原因是五档比 0.68 < 1.0。
        if cross_down:
            return (f'{name} {price:.2f}({data["chg_pct"]:+.2f}%) 今日已下穿{trigger_price:g}，'
                    f'但五档比{ratio:.2f} 不足 {rmn:g}，不触发建仓')
        return (f'{name} {price:.2f}({data["chg_pct"]:+.2f}%) 现价仍在{trigger_price:g}下方'
                f'（此前已跌破，非今日下穿，不构成触发）')
    return f'{name} {price:.2f}({data["chg_pct"]:+.2f}%) 等待回调下穿{trigger_price:g}'


# ─── YAML 解析（最简版，避免依赖 PyYAML）──────────────────────────────────
def parse_simple_yaml(text):
    """极简 YAML 解析：只支持 list of dict / list of list + 单字段"""
    lines = []
    for line in text.split('\n'):
        # 去除注释
        if line.strip().startswith('#') or not line.strip():
            continue
        # 提取缩进和内容
        m = re.match(r'^(\s*)(.+?):\s*(.*)$', line)
        if m:
            indent = len(m.group(1))
            key = m.group(2).strip()
            val = m.group(3).strip().strip('"').strip("'")
            lines.append((indent, key, val))
        elif line.strip().startswith('- '):
            # 列表项（暂简化）
            lines.append((0, '_list_item', line.strip()[2:].strip()))

    # 简化方案：用 PyYAML（如果装了）
    try:
        import yaml
        return yaml.safe_load(text) or {}
    except ImportError:
        # fallback: 让 caller 用 try/except
        raise RuntimeError("需要 PyYAML")


def load_yaml(path):
    if not os.path.exists(path):
        return {}
    with open(path) as f:
        return parse_simple_yaml(f.read())


# ─── 主入口 ───────────────────────────────────────────────────────────────
def main():
    # 1. 交易时段过滤（非交易时段直接返回，不推不写）
    if not is_trading_hours():
        now = datetime.now().strftime('%H:%M:%S')
        print(f'[{now}] 非交易时段，跳过监控')
        return 0

    state = state_load()

    triggered_msgs = []
    log_lines = []

    # 1.5 批量预取（2026-12-08 方案 D2）：一次腾讯批量 + 一次 CLI 批量，
    #     把本轮要看的所有票一次取回来。fetch_stock 随后直接查缓存。
    #     实测 31 只：腾讯批量 0.106s（原本逐票 2.31s），五档比与逐票逐位一致。
    try:
        _all_codes = []
        _all_pairs = []
        for _f in (POS_FILE, WATCH_FILE, HUIMAQIANG_FILE, BUY_FILE):
            if not os.path.exists(_f):
                continue
            _cfg = load_yaml(_f)
            for _key in ('positions', 'watched', 'signals'):
                for _s in (_cfg.get(_key) or []):
                    _c = str(_s.get('code', ''))
                    _m = str(_s.get('market', 'sz') or 'sz')
                    if _c and _c not in _all_codes:
                        _all_codes.append(_c)
                        _all_pairs.append((_c, _m))
        _t0 = time.time()
        prefetch_quotes(_all_pairs)
        _BATCH_STATS['total'] = f'{len(_all_codes)} 只 {time.time() - _t0:.2f}s'
        log_lines.append(
            f'[取数] 腾讯批量 {_BATCH_STATS.get("tencent_batch")} | '
            f'CLI批量 {_BATCH_STATS.get("cli_batch")} | '
            f'总计 {_BATCH_STATS.get("total")} | '
            f'交叉校验差异 {_BATCH_STATS.get("cross_check_diff")}'
            + (f' | CLI兜底 {_BATCH_STATS.get("cli_fallback")}'
               if _BATCH_STATS.get('cli_fallback') else ''))
    except Exception as e:
        log_lines.append(f'[取数] 批量预取失败（回退逐票模式）: {type(e).__name__}: {e}')

    # 2. 持仓监控
    try:
        pos_cfg = load_yaml(POS_FILE)
        for s in (pos_cfg.get('positions') or []):
            code = str(s.get('code', ''))
            name = s.get('name', '')
            market = s.get('market', 'sz')
            result = check_position(code, name, market, s, state)
            if result:
                if isinstance(result, tuple):
                    msg, state = result
                    triggered_msgs.append(msg)
                else:
                    msg = result
                log_lines.append(f'{code} {name}: {msg}')
    except Exception as e:
        log_lines.append(f'持仓监控异常: {e}')

    # 3. 候选股监控
    holding_codes = set()
    try:
        pos_cfg = load_yaml(POS_FILE)
        for s in (pos_cfg.get('positions') or []):
            if s.get('status') == 'holding':
                holding_codes.add(str(s.get('code', '')))
    except Exception:
        pass

    try:
        # 回马枪池（2026-12-09）：与主候选池同流程评估，跨文件按 code 去重
        _watched_all = []
        _seen_codes = set()
        for _wf in (WATCH_FILE, HUIMAQIANG_FILE):
            _cfg_w = load_yaml(_wf)
            for _s in (_cfg_w.get('watched') or []):
                _c = str(_s.get('code', ''))
                if _c and _c not in _seen_codes:
                    _seen_codes.add(_c)
                    _watched_all.append(_s)
        for s in _watched_all:
            code = str(s.get('code', ''))
            # 去重：已经在持仓的票不再触发候选股建仓信号
            if code in holding_codes:
                continue
            # 去重：候选股自己标记 status=done（已建仓）的也跳过
            if s.get('status') == 'done':
                continue
            # 2026-12-11：status=unexecutable（一手风险超1%预算、压不动）的票
            #   连一手都超预算，不能买 → 不评估、不产生任何建仓信号。
            #   它仍留在回马枪池里做形态跟踪（留痕），只是不进主池、不推送。
            if s.get('status') == 'unexecutable':
                continue
            name = s.get('name', '')
            market = s.get('market', 'sz')
            # 2026-12-11 老大定：mute 票不产生任何对外消息。
            #   _push() 只拦 webhook（飞书「股票提醒」群），但 stdout 的「⚠️ 触发:」段
            #   是 stock_monitor_relay.py 转发到「闲聊免费」群的数据源 —— 绕过 _push
            #   就把静音票推出去了（2026-12-11 实测：001282 回马枪池非 TOP5，
            #   一天从该段漏推 4 次建仓信号）。
            #   所以 mute 必须在**触发段**再拦一道，不是只拦 webhook。
            _muted = bool(s.get('mute'))
            result = check_watched(code, name, market, s, state)
            if result:
                if isinstance(result, tuple):
                    msg, state = result
                    if _muted:
                        # 静音票：只在 cron 日志留痕，不进触发段（relay 无从转发）
                        log_lines.append(f'[候选] {code} {name}: [MUTED] {msg}')
                    else:
                        triggered_msgs.append(msg)
                        log_lines.append(f'[候选] {code} {name}: {msg}')
                else:
                    msg = result
                    log_lines.append(f'[候选] {code} {name}: {msg}')
    except Exception as e:
        log_lines.append(f'候选监控异常: {e}')

    # 4. 加仓信号监控（可选）
    if os.path.exists(BUY_FILE):
        try:
            buy_cfg = load_yaml(BUY_FILE)
            # buy_signals 字段灵活自定义
            for s in (buy_cfg.get('signals') or []):
                code = str(s.get('code', ''))
                name = s.get('name', '')
                market = s.get('market', 'sz')
                # 自定义条件：price_low / price_high / volume_ratio
                data = fetch_stock(code, market)
                if 'err' in data:
                    continue
                price = data['price']
                ratio = data['ratio']
                cond = s.get('condition', '')
                tier = f"buy_{s.get('label', 'custom')}"
                triggered = False
                if s.get('price_low') and price <= float(s['price_low']):
                    triggered = True
                elif s.get('price_high') and price >= float(s['price_high']):
                    triggered = True
                if s.get('volume_ratio_min') and ratio < float(s['volume_ratio_min']):
                    triggered = False

                if triggered and state_should_trigger(state, code, tier):
                    msg = f'🚀 {name} 加仓信号！{price:.3f}({data["chg_pct"]:+.2f}%) 五档比{ratio:.2f}，条件：{cond}'
                    send_feishu(msg, '🚀')
                    state = state_mark(state, code, tier)
                    triggered_msgs.append(msg)
                    log_lines.append(f'[加仓] {code} {name}: {msg}')
        except Exception as e:
            log_lines.append(f'加仓监控异常: {e}')

    # 5. 写状态 + 日志
    state_save(state)
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    out = f'=== 股票监控 {now} ===\n' + '\n'.join(log_lines)
    if triggered_msgs:
        out += '\n\n⚠️ 触发:\n' + '\n'.join(triggered_msgs)

    # 日志也走 DRY 保护：演习写到 _dry 副本，绝不覆盖真运行日志。
    # 否则干跑后 cron/output/stock_monitor.txt 只剩演习那一次的内容，
    # 把盘中真实运行历史冲掉（2026-12-08 踩中）。
    dry = bool(os.environ.get('STOCK_MONITOR_DRY'))
    log_path = LOG_FILE.replace('.txt', '_dry.txt') if dry else LOG_FILE
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    with open(log_path, 'w') as f:
        f.write(out)
    if dry:
        print(f'[DRY-LOG] 干跑日志写入 {log_path}（真日志 {LOG_FILE} 未动）')
    print(out)
    return 0


if __name__ == '__main__':
    sys.exit(main())
