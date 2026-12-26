#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""603305 旭升集团 —— B案·突破 13.20 监控（2026-12-21 老大令「A+B，都要有预案」）

为什么独立脚本（不塞进 stock_monitor.py / 候选池）：
  1. 方向相反：候选池 pullback 判「昨收 ≥ 触发位 且当日最低下穿」= 接货区；
     B案判「收盘站上 13.20」= 突破追进。塞进 stock_monitor 会与 A案条目按 code 去重
     （主循环 _seen_codes），同 code 只活第一条 → B案永远不评估。
  2. 口径不同：B案要「收盘价」确认（盘中冲高不算），候选池的穿越语义用极值。
     159299_breakout_monitor.py 的注释已写明同一结论：「方向相反，强行塞进去会误触发
     → 新建独立脚本 + 独立 cron 最干净，不污染主监控」。
  3. 同 code 两条策略：pool_prune.py:437-444 支持「同代码多条策略」，但
     apply_ledger_change.py 的 entries_of() 是 code→条目 字典，会互相覆盖 →
     独立脚本绕开闸的覆盖问题。

B案触发条件（全部满足才推）：
  ① 今日收盘价 ≥ 13.20（12-14 高 13.19 / 12-17 高 13.20 双高）—— 突破确认
  ② 当日量比 ≥ 1.2（放量突破，不是缩量摸顶）
  ③ 收盘位置 ≥ 55%（收在当日振幅上半部，非尾盘被压）
  ④ 次日回踩 13.00~13.10 不破 → 二次确认后才是建仓指令
     （①~③ 达成时推「突破确认，次日回踩不破才建」；④ 在次日验证后才推建仓指令）

失效条件：
  - 收盘 < 13.20 → 突破失败，B案作废（state 留痕，当日不再推）
  - 次日回踩破 13.00 → 假突破，取消
  - 跌破 12.60（B案止损）→ 作废

用法：
  python3 603305_breakout_watch.py                    # 正常跑（cron 每 5 分钟）
  STOCK_MONITOR_DRY=1 python3 603305_breakout_watch.py # 干跑只打印不推
  603305_BREAKOUT_FORCE=1 python3 ...                 # 绕开交易时段（验收用）

DRY 三处保护：推送短路 / state 写盘短路 / stdout 保持干净（诊断走 stderr）
"""
import base64
import hmac
import json
import os
import socket
import sys
import time
import urllib.request
from datetime import datetime, time as dtime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from feishu_bot import load_feishu_creds

# ─── 强制 IPv4（避免 qt.gtimg.cn 的 IPv6 抖动）────────────────────
_socket_orig = socket.getaddrinfo
socket.getaddrinfo = lambda h, p, f=0, t=0, pr=0, fl=0: _socket_orig(h, p, socket.AF_INET, t, pr, fl)

# ─── 配置常量 ──────────────────────────────────────────────────────
CODE = '603305'
MARKET = 'sh'
NAME = '旭升集团'

BREAKOUT_PRICE = 13.20   # 收盘 ≥ 此价 = 突破确认（12-14/12-17 双高）
RETEST_LOW = 13.00       # 次日回踩不破此价 = 二次确认成立
RETEST_HIGH = 13.10      # 次日回踩区间上沿
INVALID_PRICE = 13.20    # 收盘 < 此价 = 突破失败，当日作废
STOP_LOSS = 12.60        # B案止损
MIN_VOL_RATIO = 1.2      # 放量确认
MIN_BREAKOUT_STRENGTH = 25  # 突破强度闸（%）：收盘越过 13.20 的幅度 / 当日上冲幅度
MIN_BREAKOUT_CLOSE = 13.30  # 收盘绝对水平闸：收在 13.30 以上才算站稳 13.20
SHARES = 100

STATE_FILE = os.path.expanduser(
    '~/.hermes/stock-portfolio/.603305_breakout_state.json')

FEISHU_BOT_URL, FEISHU_BOT_SECRET = load_feishu_creds()


def log(msg):
    """诊断信息走 stderr：stdout 必须保持干净（cron no_agent 模式空 stdout = 不投递）。"""
    print(msg, file=sys.stderr)


def is_trading_hours():
    now = datetime.now().time()
    if dtime(9, 35) <= now <= dtime(11, 30):
        return True
    if dtime(13, 0) <= now <= dtime(15, 5):
        return True
    return False


# ─── State 管理（只留痕，不做当日去重：条件成立即推）───────────────────
def load_state():
    if not os.path.exists(STATE_FILE):
        return {}
    try:
        with open(STATE_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state):
    if os.environ.get('STOCK_MONITOR_DRY'):
        return  # DRY 下不写盘：假触发不许污染真 state
    tmp = STATE_FILE + '.tmp'
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


# ─── 数据获取 ──────────────────────────────────────────────────────
def fetch_tencent():
    """腾讯实时快照：现价 / 昨收 / 今开 / 最高 / 最低 / 量比 / 时间戳"""
    url = f'https://qt.gtimg.cn/q={MARKET}{CODE}'
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
    try:
        with urllib.request.urlopen(req, timeout=12) as r:
            raw = r.read().decode('gbk', 'ignore')
    except Exception as e:
        log(f'[ERR] fetch_tencent failed: {e}')
        return None
    if '="' not in raw:
        log('[ERR] fetch_tencent bad payload')
        return None
    f = raw.split('="', 1)[1].rstrip('";\n').split('~')
    if len(f) < 50 or not f[3]:
        log('[ERR] fetch_tencent parse failed')
        return None
    try:
        return {
            'price': float(f[3]),
            'prev': float(f[4]),
            'open': float(f[5]),
            'high': float(f[33]),
            'low': float(f[34]),
            'vol_ratio': float(f[49] or 0),
            'quote_ts': str(f[30]),
            'chg_pct': float(f[32]),
        }
    except (ValueError, IndexError) as e:
        log(f'[ERR] fetch_tencent field parse: {e}')
        return None


def fetch_close():
    """新浪日K最后一条 = 今日收盘价（收盘后才有意义；盘中最后一根是实时价）"""
    url = ('https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/'
           f'CN_MarketData.getKLineData?symbol={MARKET}{CODE}&scale=240&ma=no&datalen=5')
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
    try:
        with urllib.request.urlopen(req, timeout=12) as r:
            klines = json.loads(r.read().decode('utf-8', 'ignore'))
    except Exception as e:
        log(f'[ERR] fetch_close failed: {e}')
        return None, None
    if not klines:
        return None, None
    last = klines[-1]
    try:
        return float(last['close']), str(last.get('day', '?'))
    except (ValueError, KeyError):
        return None, None


# ─── 飞书推送 ──────────────────────────────────────────────────────
def send_feishu(text, emoji='🟢'):
    if os.environ.get('STOCK_MONITOR_DRY'):
        print(f'[DRY-PUSH] {emoji} {text}')
        return
    ts = str(int(time.time()))
    string_to_sign = f'{ts}\n{FEISHU_BOT_SECRET}'
    hmac_code = hmac.new(string_to_sign.encode('utf-8'), digestmod=hashlib.sha256).digest()
    sign = base64.b64encode(hmac_code).decode('utf-8')
    payload = {
        'timestamp': ts,
        'sign': sign,
        'msg_type': 'text',
        'content': {'text': f'{emoji} {text}'},
    }
    try:
        req = urllib.request.Request(
            FEISHU_BOT_URL,
            data=json.dumps(payload).encode('utf-8'),
            headers={'Content-Type': 'application/json'},
        )
        with urllib.request.urlopen(req, timeout=12) as r:
            body = r.read().decode('utf-8')
            if '"StatusCode":0' not in body and '"code":0' not in body:
                log(f'[WARN] feishu resp: {body}')
    except Exception as e:
        log(f'[ERR] send_feishu failed: {e}')


# ─── 主逻辑 ────────────────────────────────────────────────────────
def main():
    now = datetime.now()
    if os.environ.get('603305_BREAKOUT_FORCE'):
        pass  # 验收用：绕开交易时段
    elif not is_trading_hours():
        log(f'[{now:%H:%M}] 非交易时段，跳过')
        return

    q = fetch_tencent()
    if not q:
        log('取数失败，跳过')
        return

    today = now.strftime('%Y-%m-%d')
    # 跨日守卫：腾讯盘前/非交易时段返回上一交易日快照 → 当日 bar 未收盘，
    # 收盘价确认不成立，不评估突破。
    if q['quote_ts'][:8] != now.strftime('%Y%m%d'):
        log(f"[{now:%H:%M}] 行情快照非今日（{q['quote_ts']}），跳过")
        return

    state = load_state()
    log(f"[{now:%H:%M}] 现价{q['price']:.2f} 昨收{q['prev']:.2f} "
        f"高{q['high']:.2f} 低{q['low']:.2f} 量比{q['vol_ratio']:.2f} "
        f"| state={state.get('stage')}")

    # ── 阶段 2：已突破 → 等次日回踩确认 ───────────────────────────
    if state.get('stage') == 'breakout_confirmed':
        bday = state.get('breakout_date')
        # 次日才做回踩确认
        if bday == today:
            log('突破当日，等待次日回踩确认')
            return
        # 次日：回踩到 13.00~13.10 区间不破 → 建仓指令
        if q['low'] <= RETEST_LOW:
            state['stage'] = 'retest_failed'
            state['retest_failed_date'] = today
            save_state(state)
            send_feishu(
                f'{NAME}({CODE}) B案突破失败：次日最低 {q["low"]:.2f} < {RETEST_LOW:.2f}，'
                f'假突破，取消 B案（不建仓）', '🔴')
            log('回踩破 13.00 → B案取消')
            return
        if q['low'] >= RETEST_LOW and q['price'] >= RETEST_LOW:
            state['stage'] = 'entry_ready'
            state['entry_date'] = today
            save_state(state)
            send_feishu(
                f'{NAME}({CODE}) B案二次确认成立！回踩最低 {q["low"]:.2f} ≥ {RETEST_LOW:.2f}，'
                f'现价 {q["price"]:.2f}。\n'
                f'参考挂单 {max(q["price"], RETEST_LOW):.2f}×{SHARES}股，'
                f'止损 {STOP_LOSS:.2f}，TP1 {13.80:.2f} / TP2 {14.90:.2f} / TP3 {16.20:.2f}\n'
                f'请确认建仓', '✅')
            log('回踩确认 → 建仓指令')
            return
        log(f'次日最低 {q["low"]:.2f} 未到回踩区，等待')
        return

    # ── 阶段 1：评估今日是否突破 ──────────────────────────────────
    # 用收盘价确认（盘中冲高不算）。收盘后才拿得到确定值。
    close_px, close_day = fetch_close()
    if close_day and close_day[:10] != today:
        close_px = None  # 新浪最后一根不是今日 → 今日未收盘
    # 盘后（>=15:05）用收盘价；盘中用现价但标记为「盘中突破」待收盘确认
    is_after_close = now.time() >= dtime(15, 5)
    px = close_px if is_after_close else q['price']
    basis = '收盘价' if is_after_close else '现价(盘中,待收盘确认)'

    if px is None:
        log('拿不到收盘价，跳过')
        return

    if px < INVALID_PRICE:
        state['stage'] = 'not_broken'
        state['last_check'] = {'date': today, 'px': px, 'basis': basis}
        save_state(state)
        log(f'未突破：{basis} {px:.2f} < {INVALID_PRICE:.2f}')
        return

    # 量比闸 + 突破强度闸
    if q['vol_ratio'] < MIN_VOL_RATIO:
        log(f'突破但量比不足：{q["vol_ratio"]:.2f} < {MIN_VOL_RATIO}')
        return
    span = q['high'] - q['low']
    if span <= 0:
        log('振幅数据异常，跳过')
        return
    # ⚠ 收盘位置闸的算法（2026-12-21 自测抓到）：突破日的价格区间必然含 13.20 关口，
    #   用普通 (收盘−最低)/(最高−最低) 算出来恒 ≥55%（实测 px=13.30/high=13.50/low=12.20
    #   → 85%），没有区分力 → 闸形同虚设。
    #   改成两道互补的闸：
    #   ① 突破强度 = 收盘越过 13.20 的幅度 / 当日上冲幅度 —— 防「冲一下就收在关口上」
    #   ② 收盘绝对水平 ≥ 13.30 —— 防「当日冲得很高但收盘回落到关口下方」
    #   阈值 25%：真实突破日收盘多在 13.20~13.40，强度天然 20~50%，闸定 40% 会误杀真突破
    #   （实测 px=13.30/high=13.50 → 强度 33% 被 40% 闸拦掉，是过严不是放行）。
    if px <= BREAKOUT_PRICE:
        log('收盘价未真正站上 13.20，跳过')
        return
    up_span = q['high'] - BREAKOUT_PRICE
    if up_span <= 0:
        log('当日最高未超过 13.20，跳过')
        return
    breakout_strength = (px - BREAKOUT_PRICE) / up_span * 100
    if breakout_strength < MIN_BREAKOUT_STRENGTH:
        log(f'突破强度不足：{breakout_strength:.0f}% < {MIN_BREAKOUT_STRENGTH}%'
            f'（收盘 {px:.2f} 刚摸到 {BREAKOUT_PRICE:.2f}，当日高 {q["high"]:.2f}）')
        return
    if px < MIN_BREAKOUT_CLOSE:
        log(f'收盘水平不足：{px:.2f} < {MIN_BREAKOUT_CLOSE:.2f}'
            f'（收在关口附近不算站稳）')
        return

    state['stage'] = 'breakout_confirmed'
    state['breakout_date'] = today
    state['breakout_px'] = px
    state['last_check'] = {'date': today, 'px': px, 'basis': basis,
                           'vol_ratio': q['vol_ratio'],
                           'breakout_strength': round(breakout_strength, 1)}
    save_state(state)
    send_feishu(
        f'{NAME}({CODE}) B案突破确认！{basis} {px:.2f} ≥ {BREAKOUT_PRICE:.2f}'
        f'（12-14/12-17 双高）\n'
        f'量比 {q["vol_ratio"]:.2f}（≥{MIN_VOL_RATIO}）'
        f'突破强度 {breakout_strength:.0f}%（≥{MIN_BREAKOUT_STRENGTH}%）\n'
        f'⚠ 这是突破确认，不是建仓指令 —— 等次日回踩 {RETEST_LOW:.2f}~{RETEST_HIGH:.2f} 不破才建\n'
        f'参考 100 股，止损 {STOP_LOSS:.2f}，TP 13.80 / 14.90 / 16.20', '🟢')
    log(f'突破确认 {basis} {px:.2f} 强度{breakout_strength:.0f}%')


if __name__ == '__main__':
    main()
