#!/usr/bin/env python3
"""回马枪扫描器：首板涨停 → 回落不破起涨点 → 等二波。

形态定义（first-board-pullback-scan skill，2026-12-09 老大定）：
1. 首板 T：涨幅≥9.5%（创业板/科创 300/301/688 ≥19.5%），前10日无涨停
2. 回落段 T+1~T+5（2~5日），段内无二板
3. 回落段每日最低 ≥ 首板日最低 L0（起涨点）
4. 真回落：回落段最低 ≤ 首板收盘×0.985
5. 首板日成交额≥1亿；剔 ST/退/北交所(4/8/9)/科创688/689
6. 现价不破起涨点：现价 < L0 作废
7. 市值≤200亿、流通股本≤5亿股（腾讯行情）

用法：python3 scripts/huimaqiang_scan.py [--date 2026-12-10] [--no-quote] [--source db|api]
  --source api  直接从 THS 接口拉全市场日线（预筛剔科创/北证），不依赖本地库已下载
"""
import argparse, sqlite3, sys, json, time, subprocess, random, os
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

DB = '/home/yu/.hermes/stock-portfolio/backtest_data/astock_10y.db'
OUT = '/home/yu/.hermes/output/huimaqiang'
import datetime as _dt
CST = _dt.timezone(_dt.timedelta(hours=8))


def _d2ms(s):
    return int(_dt.datetime.strptime(s, '%Y-%m-%d').replace(tzinfo=CST).timestamp()*1000)

def _ms2d(ms):
    return _dt.datetime.fromtimestamp(ms/1000, CST).strftime('%Y-%m-%d')

def thscode(sym):
    if sym.startswith(('920','83','87','88')): return sym+'.BJ'
    return sym+('.SH' if sym[0]=='6' else '.SZ')

def _ths_cli():
    """解析 hithink-finance CLI 的可执行路径。

    ⚠ cron 跑 .sh 时 PATH 被剥离/重排，hithink-finance 在 /home/yu/.local/bin
    可能不在 PATH 上 → subprocess FileNotFoundError（2026-12-11 实测）。
    这里先试绝对路径，再退回 PATH 上的同名命令。
    """
    import os, shutil
    for p in ('/home/yu/.local/bin/hithink-finance',
              os.path.expanduser('~/.local/bin/hithink-finance')):
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return shutil.which('hithink-finance') or 'hithink-finance'

def preset_filter(code):
    """预筛：科创板(688/689)、北交所(4/8/9开头) 不扫。"""
    if code[0] in ('4','8','9'): return True
    if code[:3] in ('688','689'): return True
    return False

def api_fetch_all(codes, start, end, workers=6, batch=10, verbose=True):
    """直接调 THS history-batch 拉全市场前复权日线。严格：每批必须完整返回，否则重试。"""
    allc = [thscode(s) for s in codes]
    random.seed(7); random.shuffle(allc)
    chunks = [allc[i:i+batch] for i in range(0, len(allc), batch)]
    sm, em = _d2ms(start), _d2ms(end)

    def fetch(chunk):
        for att in range(3):
            r = subprocess.run([_ths_cli(),'--source','remote','market','history-batch',
                '--thscodes', ','.join(chunk), '--start-ms', str(sm), '--end-ms', str(em),
                '--adjust','forward','--interval','1d','--format','json'],
                capture_output=True, text=True, timeout=120)
            out = {}
            try:
                j = json.loads(r.stdout)
                for x in (j.get('data') or {}).get('item') or []:
                    sym = x['thscode'].split('.')[0]
                    bs = []
                    for b in x['item']:
                        d = _ms2d(b['date_ms'])
                        if d > end: continue
                        bs.append((d, b['open_price'], b['close_price'], b['high_price'],
                                   b['low_price'], b.get('turnover') or 0))
                    if bs: out[sym] = bs
            except Exception:
                pass
            if len(out) == len(chunk):
                return out
            time.sleep(1.0*(att+1))
        return out

    bars = defaultdict(list)
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for i, got in enumerate(ex.map(fetch, chunks)):
            for sym, bs in got.items(): bars[sym] = bs
            if verbose and (i % 50 == 0 or i+1 == len(chunks)):
                print(f"    API {i+1}/{len(chunks)} 批, {len(bars)} 只, 耗时{time.time()-t0:.0f}s", flush=True)
    return dict(bars), time.time()-t0

def api_symbol_catalog():
    """从接口取全市场 A 股清单（代码+名称）。

    2026-12-11 起日更下载任务已取消，本地库不再更新 → symbol 清单不能只靠本地库，
    否则新股永远进不了扫描范围。接口 `symbol list` 一次拉全市场（实测 5587 只 / 1.5 秒），
    且自带名称、list_date、last_trade_date（可据此剔除已退市）。
    """
    out = '/tmp/hq_symlist.ndjson'
    try:
        r = subprocess.run([_ths_cli(),'--source','remote','symbol','list',
            '--exchange','SH,SZ,BJ','--asset-type','a-share','--limit','10000',
            '--file-format','ndjson','--output',out],
            capture_output=True, text=True, timeout=180)
        if r.returncode == 0 and os.path.exists(out):
            rows = [json.loads(l) for l in open(out) if l.strip()]
            cat = {}
            for x in rows:
                tk = (x.get('ticker') or '').strip()
                if len(tk) != 6: continue
                # end_date 非空 = 已退市，剔除
                if x.get('end_date'): continue
                cat[tk] = (x.get('name') or '').strip()
            if len(cat) > 3000:
                return cat
    except Exception:
        pass
    return None

def api_universe():
    """代码清单：优先接口全市场目录，失败则退回本地库（只取清单，不取数据）。"""
    cat = api_symbol_catalog()
    if cat:
        return sorted(cat.keys()), dict(cat), 'api-catalog'
    c = sqlite3.connect('file:'+DB+'?mode=ro', uri=True)
    last = c.execute("select max(trade_date) from kline").fetchone()[0]
    codes = [r[0] for r in c.execute("select distinct symbol from kline where trade_date=?", (last,))]
    meta = {r[0]: r[1] for r in c.execute("select symbol,name from stock_meta")}
    c.close()
    return codes, meta, last

def api_latest_trade_date(probe='600502.SH'):
    """探测接口里最新的交易日。

    背景：接口 end_ms 是**闭区间**（含等值 bar），所以传当日零点若当日数据已发布就能拿到。
    但收盘后到数据发布之间有延迟（19:30 日更的注释写"当日数据均已发布"，说明 19:00 前后
    可能还没出）。因此不硬编码"今天"，而是探测接口实际的最新交易日。
    """
    today = _dt.date.today()
    # 往前找最近 7 个自然日里接口已发布数据的最大日期
    best = None
    for back in range(0, 8):
        d = today - _dt.timedelta(days=back)
        if d.weekday() >= 5:      # 周末跳过（但仍需探测，以覆盖调休）
            pass
        r = subprocess.run([_ths_cli(),'--source','remote','market','history-batch',
            '--thscodes', probe, '--start-ms', str(_d2ms(d.isoformat())),
            '--end-ms', str(_d2ms(d.isoformat())), '--adjust','forward','--interval','1d','--format','json'],
            capture_output=True, text=True, timeout=30)
        try:
            j = json.loads(r.stdout)
            for x in (j.get('data') or {}).get('item') or []:
                for b in x['item']:
                    ds = _ms2d(b['date_ms'])
                    if best is None or ds > best:
                        best = ds
        except Exception:
            pass
        if best:
            return best
    return best


def pct_cap(code):
    return 19.5 if code[:3] in ('300','301','688','689') else 9.5

def excluded(code, name):
    if code[0] in ('4','8','9'): return True          # 北交所
    if code[:3] in ('688','689'): return True         # 科创板
    if 'ST' in name.upper() or '退' in name: return True
    return False

def load_bars(end_date, lookback=40):
    c = sqlite3.connect('file:'+DB+'?mode=ro', uri=True)
    # 取 end_date 之前 lookback 个交易日
    dates = [r[0] for r in c.execute(
        "select distinct trade_date from kline where trade_date<=? order by trade_date desc limit ?",
        (end_date, lookback))]
    d0 = min(dates)
    bars = defaultdict(list)
    for sym, dt, o, cl, hi, lo, amt in c.execute(
        "select symbol,trade_date,open,close,high,low,amount from kline "
        "where trade_date>=? and trade_date<=? order by trade_date", (d0, end_date)):
        bars[sym].append((dt, o, cl, hi, lo, amt or 0))
    meta = {r[0]: r[1] for r in c.execute("select symbol,name from stock_meta")}
    c.close()
    return bars, meta, dates

def scan(bars, meta, dates, end_date):
    out = []
    for sym, bs in bars.items():
        if excluded(sym, meta.get(sym,'')) or sym not in dates and len(bs) < 7:
            continue
        cap = pct_cap(sym)
        idx = {b[0]: i for i,b in enumerate(bs)}
        # 首板 T：在 [end-5, end] 的交易日里找（回落段要 2~5 日）
        for ti in range(max(0, len(bs)-7), len(bs)-1):
            dt, o, cl, hi, lo, amt = bs[ti]
            prev_cl = bs[ti-1][2] if ti>0 else None
            if prev_cl is None or prev_cl<=0: continue
            chg = (cl/prev_cl-1)*100
            if chg < cap: continue                      # 非涨停
            if amt < 1e8: continue                       # 首板成交额<1亿
            # 前10日无涨停（索引必须与切片起点一致，不能错位）
            p0 = max(0, ti-10)
            prior = bs[p0:ti]
            has_limit = False
            for j, b in enumerate(prior):
                pi = p0 + j
                if pi > 0 and bs[pi-1][2] > 0 and (b[2]/bs[pi-1][2]-1)*100 >= cap:
                    has_limit = True
                    break
            if has_limit:
                continue
            L0 = lo                                       # 起涨点=首板最低
            pull = bs[ti+1:]
            if not (2 <= len(pull) <= 5): continue        # 回落段长度
            # 段内无二板 + 不破起涨点 + 真回落
            ok = True
            for j, b in enumerate(pull):
                base = bs[ti+j][2] if ti+j < len(bs) else prev_cl   # 各自前一日收盘
                if base > 0 and (b[2]/base-1)*100 >= cap: ok=False; break   # 二板
                if b[4] < L0: ok=False; break                               # 破起涨点
            if not ok: continue
            seg_low = min(b[4] for b in pull)
            if seg_low > cl*0.985: continue              # 没真回落
            cur = pull[-1]
            if cur[2] < L0: continue                      # 现价破起涨点作废
            out.append(dict(code=sym, name=meta.get(sym,''), t=dt, t_close=round(cl,3),
                t_high=round(hi,3), L0=round(L0,3), seg_days=len(pull),
                seg_low=round(seg_low,3), cur=round(cur[2],3), cur_date=cur[0],
                dist_L0=round((cur[2]/L0-1)*100,2), t_amt=round(amt/1e8,2)))
            break
    return out

def enrich_quote(items):
    """腾讯批量行情补现价/市值/流通股本。失败不阻断，标 quote_fail。"""
    if not items: return
    codes = [x['code'] for x in items]
    qmap = {}
    for i in range(0,len(codes),8):
        chunk = codes[i:i+8]
        qs = ','.join(('sh' if c[0]=='6' else 'sz')+c for c in chunk)
        for attempt in range(3):
            try:
                r = subprocess.run(['curl','-s','--max-time','10',f'https://qt.gtimg.cn/q={qs}'],
                                   capture_output=True, timeout=15)
                txt = r.stdout.decode('gbk', errors='replace')
                for line in txt.strip().split('\n'):
                    if '="' not in line: continue
                    key = line.split('=')[0].split('_')[-1][2:]   # 去 sh/sz 前缀
                    f = line.split('"')[1].split('~')
                    if len(f) > 45:
                        qmap[key] = dict(price=float(f[3]) if f[3] else 0,
                                         mktcap=float(f[44]) if f[44] else 0,
                                         float_mv=float(f[45]) if f[45] else 0)
                break
            except Exception:
                time.sleep(0.5)
    for x in items:
        q = qmap.get(x['code'])
        if q and q['price']>0:
            x['quote'] = round(q['price'],3)
            x['mktcap_yi'] = round(q['mktcap'],1)
            x['float_shares_yi'] = round(q['float_mv']/q['price'],2) if q['price'] else None
            x['quote_ok'] = True
        else:
            x['quote_ok'] = False

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--date', default='2026-12-10')
    ap.add_argument('--no-quote', action='store_true')
    ap.add_argument('--source', default='db', choices=['db','api'],
                    help='db=读本地库；api=直接拉THS接口(预筛剔科创/北证)，不依赖日更下载')
    args = ap.parse_args()
    import os
    os.makedirs(OUT, exist_ok=True)
    if args.source == 'api':
        codes, meta, last = api_universe()
        keep = [s for s in codes if not preset_filter(s)]
        print(f"API 直扫: 全市场 {len(codes)} 只 → 预筛(剔科创/北证)后 {len(keep)} 只", flush=True)
        # 起始日往前取足够窗口（形态需要 T+5 回落 + 前10日无涨停）
        start = (_dt.date.fromisoformat(args.date) - _dt.timedelta(days=80)).isoformat()
        bars, el = api_fetch_all(keep, start, args.date)
        dates = sorted({b[0] for bs in bars.values() for b in bs})
        print(f"  API 拉取完成: {len(bars)} 只, 耗时 {el:.0f}s", flush=True)
    else:
        bars, meta, dates = load_bars(args.date)
    hits = scan(bars, meta, dates, args.date)
    if not args.no_quote:
        enrich_quote(hits)
    # 硬过滤：市值/流通股本
    filt = [x for x in hits if not x.get('quote_ok') or
            (x.get('mktcap_yi',0)<=200 and (x.get('float_shares_yi') or 0)<=5)]
    # 打分（简化：距起涨点越低越好）
    for x in filt:
        x['score'] = 100 - min(100, abs(x['dist_L0'])*3)
    filt.sort(key=lambda x:-x['score'])
    print(f"扫描 {args.date}: {len(bars)} 只 → 命中 {len(hits)} → 过滤后 {len(filt)} 只\n")
    print(f"{'代码':8s} {'名称':10s} {'首板日':11s} {'起涨点':>7s} {'现价':>7s} {'距起涨':>7s} {'回落天':>5s} {'市值亿':>7s} {'流通亿股':>8s} {'分':>5s}")
    for x in filt[:60]:
        print(f"{x['code']:8s} {x['name'][:10]:10s} {x['t']:11s} {x['L0']:>7.2f} "
              f"{x.get('quote',x['cur']):>7.2f} {x['dist_L0']:>+7.1f}% {x['seg_days']:>5d} "
              f"{x.get('mktcap_yi',0):>7.1f} {x.get('float_shares_yi',0) or 0:>8.2f} {x['score']:>5.0f}")
    path = f'{OUT}/{args.date}.json'
    json.dump(dict(date=args.date, total=len(bars), hits=len(hits), result=filt),
              open(path,'w'), ensure_ascii=False, indent=1)
    print(f"\n落盘: {path}")

if __name__ == '__main__':
    main()
