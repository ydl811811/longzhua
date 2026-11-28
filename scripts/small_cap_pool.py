#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""小票池（small cap pool）—— 5–30 亿流通市值专池

【老大口径 2026-11-25】"建立一个股票池，专门收集小票。5–30亿的票，排除科创和北证"

三层输出（每次刷新全量重算，不做增量）：
  L0 宇宙   : 流通市值 5–30 亿、非科创/北证、非 ST/退、价格 3–60、有成交
  L1 精选   : 成交额 ≥1 亿 + PE>0（盈利）+ 量能启动（5日均量/20日均量 ≥1.2）
  L2 推荐   : L1 里按 位置/量能/趋势/活跃 打分的前 15 只，带 ATR 与结构位

落盘：
  ~/.hermes/stock-portfolio/small_cap_pool.yaml      （L2 + L1 摘要，机器读）
  ~/.hermes/output/small_cap_pool/YYYY-MM-DD.md      （人读报告）
  ~/.hermes/output/small_cap_pool/universe_latest.csv（L0 全量）

用法：
  python3 small_cap_pool.py            # 正常刷新
  python3 small_cap_pool.py --dry      # 只统计不落盘
  python3 small_cap_pool.py --top 20   # 改推荐条数
"""
import argparse
import csv
import json
import os
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, date

HERMES = os.path.expanduser('~/.hermes')
POOL_FILE = os.path.join(HERMES, 'stock-portfolio', 'small_cap_pool.yaml')
OUT_DIR = os.path.join(HERMES, 'output', 'small_cap_pool')
SNAP_TMP = os.path.join(HERMES, 'output', 'market', f'_smallcap_snap_{date.today():%Y%m%d}.json')

F_MIN, F_MAX = 5.0, 30.0          # 流通市值区间（亿）
AMT_MIN_L1 = 0.8                  # 精选：成交额下限（亿，收盘后口径）
VOL_X_MIN = 1.2                   # 精选：量能启动倍数
EXCLUDE_PREFIX = ('688', '689', '920', '4', '8')


# ─── 行情 ────────────────────────────────────────────────────────────────
def snap_codes():
    """全市场代码：优先用当天已落盘的快照，否则现取。"""
    os.makedirs(os.path.dirname(SNAP_TMP), exist_ok=True)
    if not os.path.isfile(SNAP_TMP) or os.path.getmtime(SNAP_TMP) < _today_0900():
        os.system(f'hithink-finance market snapshot --limit 6000 --output {SNAP_TMP} --format json >/dev/null 2>&1')
    d = json.load(open(SNAP_TMP))
    return [r['thscode'] for r in d['data']['item'] if r.get('last_price')]


def _today_0900():
    t = datetime.now().replace(hour=9, minute=0, second=0, microsecond=0)
    return t.timestamp()


def _sym(thscode):
    code, mkt = thscode.split('.')
    return ('sh' if mkt == 'SH' else 'sz') + code


def batch_quotes(codes, size=60):
    def one(chunk):
        url = 'https://qt.gtimg.cn/q=' + ','.join(_sym(c) for c in chunk)
        try:
            raw = urllib.request.urlopen(url, timeout=20).read().decode('gbk', 'ignore')
        except Exception:
            return []
        out = []
        for line in raw.strip().split(';'):
            if '="' not in line:
                continue
            p = line.split('="')[1].rstrip('"').split('~')
            if len(p) < 50:
                continue
            try:
                out.append(dict(code=p[2], name=p[1], price=float(p[3]), prev=float(p[4]),
                                chg=float(p[32] or 0), amt=float(p[37] or 0) / 1e4,   # 亿
                                turn=float(p[38] or 0), pe=float(p[39] or 0),
                                fcap=float(p[44] or 0), tcap=float(p[45] or 0),
                                pb=float(p[46] or 0), vr=float(p[49] or 0),
                                low=float(p[34] or 0), high=float(p[33] or 0)))
            except Exception:
                continue
        return out

    chunks = [codes[i:i + size] for i in range(0, len(codes), size)]
    rows = []
    with ThreadPoolExecutor(8) as ex:
        for part in ex.map(one, chunks):
            rows.extend(part)
    return rows


HIST_CACHE = os.path.join(OUT_DIR, f'_hist_{date.today():%Y%m%d}.json')
HIST_DAYS = 140


def _tcode(code):
    return f"{code}.{'SH' if code[0] == '6' else 'SZ'}"


def load_hist(codes):
    """日线历史：优先 hithink-finance history-batch（无 WAF 风险），失败回落腾讯。

    2026-11-25 教训：腾讯 fqkline 在短时间多次刷新后会返回 waf.tencent.com 501 页，
    表现为全部 kline=None → 池子静默变成 0 只。批量接口 + 当日缓存是治本方案。
    """
    cache = {}
    if os.path.isfile(HIST_CACHE):
        try:
            cache = {k: v for k, v in json.load(open(HIST_CACHE)).items()}
        except Exception:
            cache = {}
    need = [c for c in codes if not cache.get(c) or len(cache[c]) < 70]
    if need:
        start_ms = int((datetime.now() - __import__('datetime').timedelta(days=HIST_DAYS * 2)).timestamp() * 1000)
        end_ms = int(datetime.now().timestamp() * 1000)
        tmp = os.path.join(OUT_DIR, '_codes.txt')
        for i in range(0, len(need), 10):
            chunk = need[i:i + 10]
            open(tmp, 'w').write('\n'.join(_tcode(c) for c in chunk))
            cmd = (f'hithink-finance market history-batch --codes-file {tmp} '
                   f'--start-ms {start_ms} --end-ms {end_ms} --adjust forward --format json')
            try:
                raw = os.popen(cmd).read()
                d = json.loads(raw)
                for blk in d['data']['item']:
                    code = blk['thscode'].split('.')[0]
                    rows = []
                    for b in blk.get('item') or []:
                        ts = datetime.fromtimestamp(b['date_ms'] / 1000).strftime('%Y-%m-%d')
                        rows.append((ts, b['open_price'], b['close_price'], b['high_price'],
                                     b['low_price'], b['volume']))
                    if rows:
                        cache[code] = rows
            except Exception as e:
                print(f'  [warn] history-batch 失败 {type(e).__name__}，回落腾讯')
                for c in chunk:
                    cache[c] = _kline_tencent(c)
        try:
            json.dump(cache, open(HIST_CACHE, 'w'))
        except Exception:
            pass
    return cache


def _kline_tencent(code, n=140):
    sym = ('sh' if code[0] == '6' else 'sz') + code
    url = f'https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={sym},day,,,{n},qfq'
    try:
        d = json.loads(urllib.request.urlopen(url, timeout=15).read().decode('utf-8', 'ignore'))['data'][sym]
        kk = d.get('qfqday') or d.get('day')
        return [(x[0], float(x[1]), float(x[2]), float(x[3]), float(x[4]), float(x[5])) for x in kk]
    except Exception:
        return None


def kline(code, n=140):
    return _kline_tencent(code)





def atr(rows, n=14):
    trs = []
    for i in range(1, len(rows)):
        h, l, pc = rows[i][3], rows[i][4], rows[i - 1][2]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return sum(trs[-n:]) / n if trs else 0.0


# ─── 过滤 ────────────────────────────────────────────────────────────────
def is_excluded(r):
    n = r['name']
    if any(x in n for x in ('ST', '退', 'PT')):
        return True
    c = r['code']
    if c.startswith(EXCLUDE_PREFIX):
        return True
    if not (F_MIN <= (r['fcap'] or 0) <= F_MAX):
        return True
    if not (3 <= r['price'] <= 60):
        return True
    if r['amt'] < 0.05:            # 基本没成交的僵尸票
        return True
    return False


def score(r, k, last):
    """100 分：位置 30 + 量能 25 + 趋势 25 + 活跃 10 + 资金 10，减去过热/业绩扣分。"""
    closes = [x[2] for x in k]
    vols = [x[5] for x in k]
    hi120 = max(x[3] for x in k[-120:])
    lo120 = min(x[4] for x in k[-120:])
    from_hi = (last / hi120 - 1) * 100
    rng = (last - lo120) / (hi120 - lo120) * 100 if hi120 > lo120 else 50
    volx = (sum(vols[-5:]) / 5) / (sum(vols[-20:]) / 20) if len(vols) >= 20 else 1
    ma20 = sum(closes[-20:]) / 20 if len(closes) >= 20 else last
    ma60 = sum(closes[-60:]) / 60 if len(closes) >= 60 else last
    chg60 = (last / closes[-61] - 1) * 100 if len(closes) > 60 else 0
    a = atr(k)

    s_pos = 30 if -60 <= from_hi <= -25 else (22 if -25 < from_hi <= -15 else (12 if from_hi < -60 else 0))
    if rng < 40:
        s_pos += 0
    elif rng < 70:
        s_pos = max(0, s_pos - 8)
    else:
        s_pos = max(0, s_pos - 18)

    # 2026-11-25 修 bug：原版只看 volx（5日均量/20日均量），把「放量下跌」也算满 25 分 ——
    # 300537 当日 -10.5%、成交 4.04 亿（前日 2.37 亿）在小票池拿了 100 分第一名。
    # 量能分必须带方向：价涨才算启动，价跌只能算「出货」。
    if r['chg'] > 0:
        s_vol = 25 if volx >= 1.8 else (20 if volx >= 1.4 else (14 if volx >= 1.2 else 4))
    else:
        s_vol = 6 if volx >= 1.4 else 0
    s_trd = 25 if (last > ma20 and last >= ma60 * 0.95) else (16 if last > ma20 else (8 if last > ma60 * 0.9 else 0))
    s_act = 10 if 3 <= r['turn'] <= 15 else (5 if r['turn'] < 20 else 0)
    s_amt = 10 if r['amt'] >= 2 else (6 if r['amt'] >= 1 else 2)

    pen = 0
    if r['pe'] > 150:
        pen += 10
    if r['chg'] <= -5:              # 放量/缩量杀跌：当天跌 5% 以上的不进推荐
        pen += 20
    if r['chg'] <= -8:
        pen += 10
    if chg60 > 40:                  # 已经炒过一大段
        pen += 15

    return dict(score=round(s_pos + s_vol + s_trd + s_act + s_amt - pen, 1),
                from_hi=round(from_hi, 1), rng=round(rng, 1), volx=round(volx, 2),
                vs_ma20=round((last / ma20 - 1) * 100, 1), vs_ma60=round((last / ma60 - 1) * 100, 1),
                chg60=round(chg60, 1), atr=round(a, 3), atr_pct=round(a / last * 100, 1),
                ma20=round(ma20, 2), ma60=round(ma60, 2),
                stop_hint=round(min(lo120 if False else min(x[4] for x in k[-20:]) - 0.25 * a, last - 1.6 * a), 2))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dry', action='store_true')
    ap.add_argument('--top', type=int, default=15)
    args = ap.parse_args()

    codes = snap_codes()
    print(f'[1/4] 全市场 {len(codes)} 只')
    rows = batch_quotes(codes)
    print(f'[2/4] 行情补齐 {len(rows)} 只')

    universe = [r for r in rows if not is_excluded(r)]
    universe.sort(key=lambda r: -r['amt'])
    print(f'[3/4] 小票宇宙 {len(universe)} 只（流通 {F_MIN:g}-{F_MAX:g} 亿，已排除科创/北证/ST）')

    l1 = [r for r in universe if r['amt'] >= AMT_MIN_L1 and r['pe'] > 0]
    print(f'        进入 K 线评估 {len(l1)} 只（成交额≥{AMT_MIN_L1}亿 / 盈利）')

    hist = load_hist([r['code'] for r in l1])
    print(f'        日线历史取到 {sum(1 for v in hist.values() if v)} 只')
    scored = []
    for r in l1:
        k = hist.get(r['code'])
        if not k or len(k) < 70:
            continue
        last = k[-1][2]
        if abs(last - r['price']) / max(last, 1e-9) > 0.02:   # 复权价与实时价错位
            last = r['price']
        s = score(r, k, last)
        if s['volx'] < VOL_X_MIN or r['chg'] < 0:   # 只收「量增价涨」，量增价跌是出货
            continue
        scored.append({**r, **s})
    scored.sort(key=lambda x: -x['score'])
    print(f'[4/4] 量能达标 {len(scored)} 只，推荐取前 {args.top}')

    os.makedirs(OUT_DIR, exist_ok=True)
    today = date.today().isoformat()
    top = scored[:args.top]

    if args.dry:
        for x in top:
            print(f"  {x['code']} {x['name'][:6]:<7} {x['price']:7.2f} 分{x['score']:5.1f} 距高{x['from_hi']:6.1f}% 量{x['volx']:.2f}x 流值{x['fcap']:.1f}亿")
        return 0

    # L0 全量 CSV
    with open(os.path.join(OUT_DIR, 'universe_latest.csv'), 'w', newline='', encoding='utf-8-sig') as f:
        w = csv.writer(f)
        w.writerow(['code', 'name', 'price', 'chg%', 'amt亿', 'turn%', 'PE', '流通亿', '总市值亿', '量比'])
        for r in universe:
            w.writerow([r['code'], r['name'], r['price'], r['chg'], round(r['amt'], 2),
                        r['turn'], r['pe'], r['fcap'], r['tcap'], r['vr']])

    # YAML
    lines = [
        '# 小票池 —— 5–30 亿流通市值专池（排除科创 688/689、北证 4xx/8xx/920、ST/退）',
        '# 由 ~/.hermes/scripts/small_cap_pool.py 自动生成，勿手改。三层：universe → picks(L1) → top(L2)',
        'schema: small_cap_pool_v1',
        f'updated_at: {datetime.now():%Y-%m-%d %H:%M}',
        f'universe_count: {len(universe)}',
        f'l1_count: {len(l1)}',
        f'scored_count: {len(scored)}',
        'filters:',
        f'  fcap_range: [{F_MIN:g}, {F_MAX:g}]',
        '  exclude_prefix: [688, 689, 920, 4, 8]',
        '  exclude_name: [ST, 退, PT]',
        f'  amt_min_l1: {AMT_MIN_L1}',
        f'  volume_x_min: {VOL_X_MIN}',
        'top:',
    ]
    for x in top:
        lines += [
            f"- code: '{x['code']}'",
            f"  name: {x['name']}",
            f"  price: {x['price']}",
            f"  score: {x['score']}",
            f"  fcap: {x['fcap']}",
            f"  tcap: {x['tcap']}",
            f"  pe: {x['pe']}",
            f"  turnover: {x['turn']}",
            f"  amount_yi: {round(x['amt'], 2)}",
            f"  from_hi120: {x['from_hi']}",
            f"  range_pos120: {x['rng']}",
            f"  vol_x: {x['volx']}",
            f"  vs_ma20: {x['vs_ma20']}",
            f"  vs_ma60: {x['vs_ma60']}",
            f"  chg60: {x['chg60']}",
            f"  atr: {x['atr']}",
            f"  ma20: {x['ma20']}",
            f"  ma60: {x['ma60']}",
            f"  stop_hint: {x['stop_hint']}",
        ]
    lines += ['picks:']
    for x in scored[:60]:
        lines += [
            f"- code: '{x['code']}'",
            f"  name: {x['name']}",
            f"  price: {x['price']}",
            f"  score: {x['score']}",
            f"  fcap: {x['fcap']}",
            f"  amount_yi: {round(x['amt'], 2)}",
            f"  from_hi120: {x['from_hi']}",
            f"  vol_x: {x['volx']}",
        ]
    open(POOL_FILE, 'w', encoding='utf-8').write('\n'.join(lines) + '\n')

    # 人读报告
    md = [f'# 小票池 {today}', '',
          f'- 宇宙（5–30 亿流通，排除科创/北证/ST）：**{len(universe)} 只**',
          f'- 进入评分：{len(l1)} 只 → 量能达标 {len(scored)} 只',
          f'- 刷新时间：{datetime.now():%Y-%m-%d %H:%M}', '',
          '## 推荐（按分数）', '',
          '| 代码 | 名称 | 现价 | 分 | 距120日高 | 区间位 | 量能 | 流值 | 成交额 | PE | 60日 |',
          '|---|---|---|---|---|---|---|---|---|---|---|']
    for x in top:
        md.append(f"| {x['code']} | {x['name']} | {x['price']:.2f} | {x['score']:.1f} | "
                  f"{x['from_hi']:.1f}% | {x['rng']:.0f}% | {x['volx']:.2f}x | {x['fcap']:.1f}亿 | "
                  f"{x['amt']:.2f}亿 | {x['pe']:.0f} | {x['chg60']:+.1f}% |")
    md += ['', '## 用法', '',
           '- 这层是**选股宇宙**，不是下单清单；进候选池还要过 watchlist-curation §2 五道漏斗。',
           '- 短线博弈看 `vol_x ≥1.4` + `from_hi120 ≤ -25%` + `range_pos120 < 40`。',
           '- 别在 `chg60 > 30%` 的票上追（已炒过一大段，扣 15 分）。']
    open(os.path.join(OUT_DIR, f'{today}.md'), 'w', encoding='utf-8').write('\n'.join(md) + '\n')

    print(f'✅ 写入 {POOL_FILE}')
    print(f'✅ 报告 {os.path.join(OUT_DIR, today + ".md")}')
    for x in top:
        print(f"  {x['code']} {x['name'][:6]:<7} {x['price']:7.2f} 分{x['score']:5.1f} 距高{x['from_hi']:6.1f}% 量{x['volx']:.2f}x 流值{x['fcap']:.1f}亿")
    return 0


if __name__ == '__main__':
    sys.exit(main())
