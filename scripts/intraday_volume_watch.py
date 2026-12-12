#!/usr/bin/env python3
"""日内缩量回踩买点监控（30分钟级）—— 盯池子TOP5。

判据（去掉冲高回落必要项，2026-12-09 老大定）：
  核心两条：① 缩量：连续N根30min bar量能萎缩到基准的X%以下
            ② 不破位：日内低点 >= 起涨点L0
  价格形态不限（低开横盘/平开下探/冲高回落均可）。

数据源：新浪 getKLineData scale=30。
DRY：只输出诊断到 stderr，不推飞书、不写 state。
"""
import urllib.request, json, sys, time, datetime

SINA='https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_=/CN_MarketDataService.getKLineData?symbol={sym}&scale=30&ma=no&datalen=48'
# TOP5（三因子综合分），从池子读
POOL='/home/yu/.hermes/stock-portfolio/huimaqiang_pool.yaml'

VOL_SHRINK=0.35   # 连续bar量能 < 基准的35%算缩量（2026-12-09 实测：45%×2根 TOP5全触发无区分度；35%×3根 只2/5，东信和平仍11:30触发）
NEED_BARS=3        # 连续几根缩量bar
BASE='first'       # 基准：当日首bar
SIGNAL_LOG='/home/yu/.hermes/cache/scratch/intraday_signals.jsonl'  # 观察模式记录（不推飞书）

def fetch_30m(code, market):
    sym=('sh' if market=='sh' else 'sz')+code
    req=urllib.request.Request(SINA.format(sym=sym),headers={
        'User-Agent':'Mozilla/5.0','Referer':'https://finance.sina.com.cn'})
    raw=urllib.request.urlopen(req,timeout=20).read().decode('utf-8','ignore')
    s=raw.find('['); e=raw.rfind(']')
    return json.loads(raw[s:e+1])

def to_prefix(code):
    return 'sh' if code.startswith(('6','5','11')) else 'sz'

def eval_bars(bars, L0, date):
    """返回 (是否触发, 详情dict)。判据：连续缩量 + 不破位。"""
    today=[b for b in bars if b['day'].startswith(date)]
    if not today: return False,{'err':'无当日bar'}
    vols=[float(b['volume']) for b in today]
    lows=[float(b['low']) for b in today]
    base=vols[0] if BASE=='first' else max(vols)
    if base<=0: return False,{'err':'基准量为0'}
    ratios=[v/base for v in vols]
    day_low=min(lows)
    # 找最长连续缩量段（末段）
    consec=0; best=0; best_end=-1
    for i,r in enumerate(ratios):
        if r<VOL_SHRINK:
            consec+=1
            if consec>best: best=consec; best_end=i
        else:
            consec=0
    not_broken = day_low>=L0
    triggered = best>=NEED_BARS and not_broken
    detail={'bars':len(today),'ratios':[round(r,2) for r in ratios],
            'consec_shrink':best,'day_low':round(day_low,2),
            'L0':L0,'not_broken':not_broken,'last_price':float(today[-1]['close'])}
    return triggered, detail

def in_trading_hours(now=None):
    """9:35-11:30 / 13:00-15:00；留 _FORCE=1 绕过供盘后验收"""
    import os
    if os.environ.get('INTRADAY_WATCH_FORCE'): return True
    now=now or datetime.datetime.now()
    t=now.hour*60+now.minute
    return (9*60+35)<=t<=(11*60+30) or (13*60)<=t<=(15*60)

def already_logged(code,date):
    """当日同票只记一次"""
    import os
    if not os.path.exists(SIGNAL_LOG): return False
    for line in open(SIGNAL_LOG,encoding='utf-8'):
        try:
            r=json.loads(line)
            if r.get('code')==code and r.get('date')==date: return True
        except: pass
    return False

def log_signal(code,name,date,det,score):
    rec={'date':date,'code':code,'name':name,'score':score,
         'time':datetime.datetime.now().strftime('%H:%M:%S'),
         'last_price':det['last_price'],'day_low':det['day_low'],'L0':det['L0'],
         'consec_shrink':det['consec_shrink'],'ratios':det['ratios']}
    with open(SIGNAL_LOG,'a',encoding='utf-8') as f:
        f.write(json.dumps(rec,ensure_ascii=False)+'\n')

def main():
    import yaml
    pool=yaml.safe_load(open(POOL))['watched']
    top5=sorted([x for x in pool if 'final_score' in x],key=lambda z:-z['final_score'])[:5]
    date=sys.argv[1] if len(sys.argv)>1 else datetime.date.today().isoformat()
    if date==datetime.date.today().isoformat() and not in_trading_hours():
        print(f'[{datetime.datetime.now():%H:%M:%S}] 非交易时段，跳过监控',file=sys.stderr); return
    if date!=datetime.date.today().isoformat():
        print(f'[回测模式] 日期={date}（非今日，跳过交易时段守卫）',file=sys.stderr)
    # 测试模式：可注入东信和平
    test=sys.argv[2] if len(sys.argv)>2 else None
    if test=='dxhp':
        top5=[{'code':'002017','name':'东信和平','market':'sz','confirm_low_floor':11.68,'final_score':999}]

    print(f'=== 日内缩量回踩买点 DRY | 日期 {date} | 盯 {len(top5)} 只 ===',file=sys.stderr)
    print(f'判据: 连续{NEED_BARS}根30min量<基准{VOL_SHRINK:.0%} + 日内低点>=起涨点L0（无冲高回落要求）',file=sys.stderr)
    targets=[]
    for x in top5:
        code=x['code']
        try:
            bars=fetch_30m(code,x.get('market',to_prefix(code)))
        except Exception as e:
            print(f'  {code} {x.get("name")}: 拉取失败 {e}',file=sys.stderr); continue
        L0=x.get('confirm_low_floor',0)
        if not L0:
            print(f'  {code} {x.get("name")}: 无起涨点L0，跳过',file=sys.stderr); continue
        trig,det=eval_bars(bars,L0,date)
        status='✅触发' if trig else '—未触发'
        print(f'  {code} {x.get("name"):<8} {status} | 连续缩量{det.get("consec_shrink")}根 量比序列{det.get("ratios")} | 日低{det.get("day_low")} vs L0{det.get("L0")} 守={det.get("not_broken")}',file=sys.stderr)
        targets.append((x,trig,det))
        # 观察模式：触发即记录（同日同票去重），不推飞书
        if trig and not already_logged(code,date):
            log_signal(code,x.get('name',''),date,det,x.get('final_score'))
            print(f'    ↳ 已记录信号到 {SIGNAL_LOG}',file=sys.stderr)
    print('\n[观察模式] 只记录不推飞书、不写state',file=sys.stderr)

if __name__=='__main__': main()
