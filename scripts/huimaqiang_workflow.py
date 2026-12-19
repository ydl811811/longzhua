#!/usr/bin/env python3
"""回马枪每日工作流：扫描 → 打分 → 重建回马枪池 → 替换主候选池 TOP5。

一条命令跑完全程。老大 2026-12-10 定的流程，固化于此。

用法：
    python3 scripts/huimaqiang_workflow.py --date 2026-12-10            # DRY-RUN 全程预览
    python3 scripts/huimaqiang_workflow.py --date 2026-12-10 --apply    # 正式写两个池

流程（顺序不可换）：
  1. 扫描：全市场首板→回落不破起涨点，腾讯行情过滤市值/流通股本
  2. 打分：三因子（锁筹40% + 位置30% + 缩量30%），按 final_score 降序
  3. 重建回马枪池：昨天池 ∩ 今天命中(保留) + 今天新票(纳入) − 不在今天的(剔除)；
     持仓票也从选池删除（台账已有）。按今日分数排名写 huimaqiang_pool.yaml
  4. 替换主候选池 TOP5：删 from_pool=huimaqiang_pool.yaml 的旧票，加入今天 TOP5；
     非回马枪票（含 159928 reentry、600900）一律不动

每步都先备份、DRY-RUN 验证，--apply 才落盘。任何验证不过立即中止。
"""
import argparse, sys, os, json, sqlite3, shutil, datetime, subprocess
sys.path.insert(0, '/home/yu/.hermes/scripts')
import huimaqiang_scan as HS

DB = HS.DB
HP = '/home/yu/.hermes/stock-portfolio/huimaqiang_pool.yaml'
WATCH = '/home/yu/.hermes/stock-portfolio/monitor_watched.yaml'
# 持仓事实源（绝对路径，与 stock_monitor.py 的 POS_FILE 一致）。
# ⚠️ 不能用 os.path.dirname(WATCH) 拼：测试/临时副本会把 WATCH 指到别处，
#    导致读持仓失败 → 已建仓票被重新写回候选池（2026-12-11 实测踩到）。
POSITIONS_FILE = '/home/yu/.hermes/stock-portfolio/stock_shared/monitor_positions.yaml'
OUT = HS.OUT
# ⚠ 总资产不能硬编码（2026-12-14 实测踩坑）：
#   旧值 ASSETS=40271.62 是 12-09 的快照，真实值已漂到 39645.62。
#   硬编码 → 1% 风险上限算成 402.72 而非 396.46，
#   边界票（如 000799 酒鬼酒 风险 402.7 元）会按旧口径过闸、按真实口径超限。
#   口径：单笔风险上限 = 总资产 × 1%，总资产 = portfolio_state.yaml 的 account.total_assets。
#   读不到就退回硬编码兜底并打印告警（不静默用错分母）。
ASSETS_FALLBACK = 40271.62


def total_assets():
    """真实总资产（元）。portfolio_state.yaml 是账户层唯一真源。

    ⚠ 自己 import yaml，不依赖 yaml_load()——本函数在模块级被调用，
      而 yaml_load 定义在文件后部（晚于调用点）。
    """
    import os as _os
    import yaml as _yaml
    for path in ('/home/yu/.hermes/stock-portfolio/portfolio_state.yaml',
                 '/home/yu/.hermes/stock-portfolio/portfolio.yaml'):
        if not _os.path.exists(path):
            continue
        try:
            d = _yaml.safe_load(open(path, encoding='utf-8')) or {}
            acct = d.get('account') or d
            v = acct.get('total_assets')
            if v:
                return float(v), path
        except Exception:  # noqa: BLE001
            continue
    return ASSETS_FALLBACK, None


ASSETS, ASSETS_SRC = total_assets()
RISK_CAP = ASSETS * 0.01
if ASSETS_SRC is None:
    print(f"    ⚠ 读不到 portfolio_state.yaml，回退硬编码总资产 {ASSETS}（分母可能已漂）")
else:
    print(f"    总资产口径: {ASSETS}（源 {ASSETS_SRC}）→ 单笔风险上限 1% = {RISK_CAP:.2f}")
TOPN = 5
# 探测到的真实交易日（date='auto' 时由 step1 写入，供 step2/step3 使用）
RESOLVED_DATE = None

# ── 人工剔除黑名单（2026-12-15 老大定「选弱的剔除」后加）─────────────────
# 背景：step2 是「今天命中 = 全部票」的**每日重建**，源池里没有任何跨天持久
#   的人工剔除位。所以老大说「剔除某只」后，只从 monitor_watched.yaml 删条目
#   是**无效的**——下一个交易日 19:00 的工作流会把它原样写回（实测 12-15：
#   19:01 工作流把当天剔除的 002848/000799 又写回主池，还新增 603402）。
# 修法：黑名单落在**源池文件**里（huimaqiang_pool.yaml 的 pool_excluded 键），
#   step2 重建时排除、step3 写回主池时排除，两步同源、跨天持久。
#   语义：老大亲手点掉、不希望再进候选池的票。放这里 = 永久排除，除非人工删。
EXCLUDE_KEY = 'pool_excluded'


def load_excluded():
    """读源池的人工剔除黑名单。返回 set（读不到返回空集）。"""
    try:
        hp = yaml_load(HP)
    except Exception:
        return set()
    raw = hp.get(EXCLUDE_KEY) or []
    out = set()
    for c in raw:
        if isinstance(c, dict):
            c = c.get('code')
        if c:
            out.add(str(c).strip())
    return out


def save_excluded(hp, codes, reasons=None):
    """把黑名单写回源池（保留已有条目的 reason/时间）。"""
    hp = hp if isinstance(hp, dict) else {}
    old = {}
    for c in (hp.get(EXCLUDE_KEY) or []):
        if isinstance(c, dict) and c.get('code'):
            old[str(c['code']).strip()] = c
    for c in codes:
        cs = str(c).strip()
        if cs not in old:
            old[cs] = {'code': cs, 'reason': (reasons or {}).get(cs, '老大人工剔除'),
                       'excluded_at': datetime.datetime.now().strftime('%Y-%m-%d')}
    hp[EXCLUDE_KEY] = [old[k] for k in sorted(old)]
    return hp


def step1_scan(date, source='db'):
    """扫描 + 行情过滤 + 三因子打分，落盘 <date>_scored.json。返回打分后列表。

    source='db'  读本地库（依赖日更已下载）
    source='api' 直接拉 THS 接口全市场前复权日线（预筛剔科创/北证），不依赖日更

    ⚠ date='auto' 时本函数会把探测到的真实交易日写进全局 RESOLVED_DATE。
      原实现只改了局部变量 → 返回给调用方的仍是 'auto'，
      step2 的 note 里写成「回马枪池重建auto」、step3 的 expires_at 用 'auto' 算日期直接崩
      （2026-12-14 实测：ValueError: Invalid isoformat string: 'auto'）。
    """
    global RESOLVED_DATE
    os.makedirs(OUT, exist_ok=True)
    if source == 'api':
        codes, meta, last = HS.api_universe()
        keep = [s for s in codes if not HS.preset_filter(s)]
        # 自动探测接口最新交易日（收盘后到数据发布有延迟，19:00 跑时当日数据可能未出）
        if date == 'auto':
            probe = HS.api_latest_trade_date()
            if not probe:
                print("    ❌ 无法探测接口最新交易日 → 终止（不写池）"); sys.exit(2)
            date = probe
            RESOLVED_DATE = probe
            print(f"[1] 接口最新交易日探测: {date}")
        print(f"[1] API 直扫: 全市场{len(codes)}只 → 预筛(剔科创/北证){len(keep)}只, 扫描日={date}")
        start = (datetime.date.fromisoformat(date) - datetime.timedelta(days=80)).isoformat()
        bars, el = HS.api_fetch_all(keep, start, date)
        dates = sorted({b[0] for bs in bars.values() for b in bs})
        print(f"    拉取完成 {len(bars)} 只, 耗时 {el:.0f}s")
        # ⚠ 数据到位保护：接口返回的最大日期必须 == 扫描日，
        #   否则说明当日数据尚未发布，用旧数据重建池子会覆盖掉正确结果。
        if dates and dates[-1] != date:
            print(f"    ❌ 接口最新数据为 {dates[-1]}，与扫描日 {date} 不符 → 当日数据未发布，终止")
            sys.exit(2)
    else:
        bars, meta, dates = HS.load_bars(date)
        if date == 'auto' and dates:
            date = max(dates)
            RESOLVED_DATE = date
            print(f"[1] 本地库最新交易日: {date}")
        print(f"[1] 扫描 {date}: 本地库 {len(bars)} 只")
    hits = HS.scan(bars, meta, dates, date)
    HS.enrich_quote(hits)
    # 硬过滤：市值≤200亿、流通股本≤5亿股
    hits = [x for x in hits if not x.get('quote_ok') or
            (x.get('mktcap_yi', 0) <= 200 and (x.get('float_shares_yi') or 0) <= 5)]

    # 打分数据源：bars 已在内存（db 与 api 两种模式统一用它，不再回查库）
    # ⚠ 换手率统一用「当前流通股本」反算：amount/(流通股本×收盘)×100。
    #   不用库里 kline.turnover 列——那列来源不一致（实测 301518 库里隐含 0.59亿股，
    #   腾讯实时 1.45亿股，差 2.5 倍），会让 db/api 两种模式给出不同 TOP5。
    bysym = {sym: bs for sym, bs in bars.items()}
    scored = []
    for x in hits:
        code, t = x['code'], x['t']
        bs = bysym.get(code, [])
        # 启动前5日（首板日之前）的换手率
        pre = [b for b in bs if b[0] < t][-5:]
        turns = []
        for b in pre:
            dt, o, cl, hi, lo, amt = b
            if x.get('float_shares_yi') and cl and amt:
                fsh = x['float_shares_yi']*1e8
                turns.append(amt/(fsh*cl)*100 if fsh*cl > 0 else None)
        turns = [v for v in turns if v is not None and v > 0]
        avg_turn = sum(turns)/len(turns) if turns else None
        cv = (sum((v-avg_turn)**2 for v in turns)/len(turns))**0.5/avg_turn \
             if len(turns) > 1 and avg_turn else None
        # 缩量分：回落段均额 / 首板额（用 amount，不用 volume）
        pull = [b[5] for b in bs if b[0] > t and b[5]]
        pull_amt = sum(pull)/len(pull) if pull else None
        shrink = pull_amt/(x['t_amt']*1e8) if pull_amt and x['t_amt'] else 99
        scored.append(dict(x, n_turn=len(turns), avg_turn=avg_turn, cv_turn=cv,
                           shrink=round(shrink, 3)))

    def pct_high(vals):
        sv = sorted(v for v in vals if v is not None)
        n = len(sv) or 1
        return lambda v: 0.0 if v is None else sum(1 for s in sv if s < v)/n*100
    avg_p = pct_high([-(s['avg_turn'] or 1e9) for s in scored])
    cv_p = pct_high([-(s['cv_turn'] or 1e9) for s in scored])
    pos_p = pct_high([-abs(s['dist_L0']) for s in scored])
    shr_p = pct_high([-s['shrink'] for s in scored])
    for s in scored:
        lock = avg_p(-(s['avg_turn'] or 1e9))*0.6 + cv_p(-(s['cv_turn'] or 1e9))*0.4
        ps, ss = pos_p(-abs(s['dist_L0'])), shr_p(-s['shrink'])
        s.update(lock_score=round(lock), pos_score=round(ps), shrink_score=round(ss),
                 final_score=round(lock*0.4 + ps*0.3 + ss*0.3))
    scored.sort(key=lambda x: -x['final_score'])
    if RESOLVED_DATE is None:
        RESOLVED_DATE = date
    json.dump(scored, open(f'{OUT}/{date}_scored.json', 'w'), ensure_ascii=False, indent=1)
    print(f"[1] 扫描 {date}: {len(bars)}只 → 命中{len(hits)} → 打分{len(scored)}只")
    print(f"    TOP{TOPN}: {[(x['code'], x['final_score']) for x in scored[:TOPN]]}")
    return scored


def holding_codes():
    """已在持仓的 code 集合（事实源 = stock_shared/monitor_positions.yaml）。

    2026-12-11：老大建仓 600990 四创电子（同时在回马枪池 TOP5）→
    已建仓的票不该再当候选（会每天重复推建仓信号，pos.py check 报漂移），
    它走 check_position 的持仓监控线即可。
    """
    out = set()
    try:
        d = yaml_load(POSITIONS_FILE)
        for s in (d.get('positions') or []):
            if s.get('status') == 'holding' and (s.get('shares') or 0) > 0:
                out.add(str(s.get('code', '')))
    except Exception as e:
        print(f"    WARN 读持仓失败（已建仓票可能被重复写回候选池）: {e}")
    return out


def step2_rebuild_pool(scored, date, apply):
    global RESOLVED_DATE
    date = RESOLVED_DATE or date          # 'auto' → 真实交易日
    """重建回马枪池 = 今天命中全部票。持仓票也从选池删。"""
    today = {x['code']: x for x in scored}
    hp = yaml_load(HP)
    # 2026-12-15：人工剔除黑名单 —— 老大点掉的票不再进池（跨天持久）。
    #   必须在「今天命中」之前过滤，否则明天它又会被算成 added 写回来。
    _excluded = load_excluded()
    if _excluded:
        _drop = [c for c in today if str(c).strip() in _excluded]
        if _drop:
            for c in _drop:
                today.pop(c, None)
            print(f"    ⛔ 人工剔除黑名单排除 {len(_drop)} 只: {_drop}")
    old = {p['code']: p for p in hp['watched']}
    removed = [c for c in old if c not in today]
    added = [c for c in today if c not in old]
    # 板块反查（闸 2 的输入，2026-12-14 加）：一次扫完今天命中的所有票
    _sectors = resolve_sectors(sorted(today.keys()))
    _no_sec = [c for c in today if not _sectors.get(str(c))]
    if _no_sec:
        print(f"    ⚠ {len(_no_sec)} 只票反查不到板块（闸2 会判不通过）: {_no_sec}")
    else:
        print(f"    板块反查完成: {len(today)} 只全部命中")
    new_watched = []
    for code in sorted(today, key=lambda c: -float(today[c]['final_score'])):
        x = today[code]
        p = dict(old[code]) if code in old else {
            'code': code, 'name': x['name'], 'market': ('sh' if code[0]=='6' else 'sz')}
        p.update(name=x['name'], signal_type='pullback', status='waiting_pullback', mute=1,
                 final_score=float(x['final_score']), lock_score=float(x['lock_score']),
                 pos_score=float(x['pos_score']), shrink_score=float(x.get('shrink_score', 0)))
        p['sectors'] = _sectors.get(str(code), [])
        L0, seg_low = x['L0'], x['seg_low']
        # ── 单笔风险自洽（1% 总资产预算）────────────────────────────────
        # 口径来自 skill first-board-pullback-scan §入池自洽校验 与
        # references/pool-rebuild-and-drift.md 的 pool_add_v2.py 原实现：
        #   risk = (entry_max − stop_loss) × 100 ≤ 总资产 × 1%
        #   超了 → 先压 entry_max（上限 = stop_loss + 预算/100）；
        #          压后必须仍 ≥ 回落低点（低于回落低点就永远触发不到）；
        #          压不动 → status=unexecutable，留池报老大，**不整轮中止**。
        # 2026-12-11 实测踩坑：旧代码把这条写成 step3 的 sys.exit(1) 一票否决，
        #   603418 友升股份（sl=36.346, 回落低点=40.41）压到上限需 entry_max≤40.373
        #   < 回落低点 → 应判 unexecutable 留池，但脚本整轮中止，
        #   结果 step2 已写池、step3 没写主池 → 两池漂移、周一推送用旧参数。
        _sl = round(L0*0.97, 3)
        _emin = round(max(L0*1.01, seg_low*0.95), 3)
        _emax = round(seg_low*1.04, 3)
        _risk = (_emax - _sl) * 100
        _status = 'waiting_pullback'
        if _risk > RISK_CAP:
            # ⚠ 必须 floor 不能 round（2026-12-14 实测踩坑）：
            #   round(3.964562 + 30.749, 3) = 34.714 → 压后风险 396.50 > 上限 396.4562，
            #   差 4 分钱被判不合规、step3 防御性剔除，TOP5 白掉一位（000799 酒鬼酒）。
            #   floor 保证压完一定 ≤ 上限。
            import math as _math
            _cand = _math.floor((RISK_CAP/100.0 + _sl) * 1000) / 1000.0
            if _cand >= seg_low:
                _emax = _cand
                _risk = (_emax - _sl) * 100
                print(f"    ⚠ {code} {x['name']} 一手风险超1%上限 → 压 entry_max 至 {_emax}"
                      f"（回落低点{seg_low}，压后风险{_risk:.0f}元）")
            else:
                _status = 'unexecutable'
                print(f"    ⚠ {code} {x['name']} 一手风险{_risk:.0f}元 超1%上限{RISK_CAP:.0f}元："
                      f"压到上限需 entry_max≤{_cand} < 回落低点{seg_low} → 压不动，判 unexecutable 留池")
        # ── 2026-12-11 老大定「TP档应该重新给逻辑计算」────────────────────
        # 原公式：TP1 = 首板高×1.0，TP2/3 = 首板高×1.06/1.12。
        # 缺陷：entry_max = 回落低点×1.04。回落幅度浅的票（回落% < 4%），
        #   entry_max 会顶穿首板高 → TP1 倒挂在接货区上沿之下 = 建仓即触 TP1。
        #   实测池内 23 只里 8 只倒挂（001282 TP1 15.93 < entry_max 16.245）。
        # 新口径：TP1 = max(首板高, 接货区上沿×1.02)
        #   ① 接货后至少 2% 空间（TP1 > entry_max 恒成立，不再倒挂）
        #   ② 不低于首板高点（二波目标=前高的语义保留）
        #   ③ TP2/TP3 从 TP1 等比派生（1.06/1.12），比例与原口径一致；
        #      回落充分的票 TP1 仍 = 首板高 → 三档完全不变（零回归）。
        # ⚠ entry_max 可能刚被风险闸压低 → TP 必须用**压后**的 _emax 重算，
        #   否则压 entry_max 会反过来造成 TP1 倒挂（等于把一个坑换成另一个坑）。
        _tp1 = round(max(x['t_high'], _emax*1.02), 3)
        p.update(status=_status, entry_max=_emax,
                 entry_min=_emin,
                 stop_loss=_sl, confirm_low_floor=round(L0, 3),
                 confirm_vol_max=1.1, confirm_rounds=2,
                 take_profit_1=_tp1,
                 take_profit_2=round(_tp1*1.06, 3),
                 take_profit_3=round(_tp1*1.12, 3),
                 tp_basis='TP1=max(首板高, 接货区上沿×1.02)；TP2/3=TP1×1.06/1.12',
                 order_shares=100, order_action='buy_on_pullback',
                 condition=f"回踩至回落低点{seg_low}上方4%内且缩量(量比≤1.1)接货；当日最低破起涨点{L0}当日作废",
                 note=f"回马枪池重建{date}：首板({x['t']})收{x['t_close']}/高{x['t_high']}，"
                      f"回落{x['seg_days']}日最低{seg_low}，起涨点{L0}，综合{x['final_score']}。"
                      + ('【一手风险超1%预算，压不动→unexecutable，留池不推送】' if _status=='unexecutable' else ''))
        new_watched.append(p)
    print(f"[2] 回马枪池: {len(old)} → {len(new_watched)} 只; 剔除{len(removed)} 新增{len(added)}")
    if not apply:
        print("    DRY-RUN（未写）")
        return hp, new_watched
    stamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
    shutil.copy2(HP, HP+'.bak.'+stamp+'_pre_workflow')
    hp['watched'] = new_watched
    # 保留人工剔除黑名单（hp 是从磁盘读的，本就含该键；这里显式兜底，
    #   防止将来有人改成新建 dict 时把黑名单冲掉）。
    if _excluded:
        hp = save_excluded(hp, sorted(_excluded))
    yaml_dump(hp, HP)
    print("    已写盘")
    return hp, new_watched


def resolve_sectors(codes, cache_dir='/home/yu/.hermes/cache/scratch/cons'):
    """反查股票所属板块（index constituents 逐板块扫）。

    2026-12-14 实测踩坑：回马枪池 27 条 + 主池 TOP5 的 sectors 全是 []。
      sectors 是买入时机四道闸的**闸 2 板块**的输入（buy_timing_check.py），
      空 = 闸 2 恒不过 = 这些票永远被判「板块不支持」。
      旧流程靠手工反查，现固化进 workflow，每天自动补。
      坑：catalog 返回的 thscode 自带 .TI 后缀，拼接会变成 .TI.TI → 报错静默跳过。
    """
    import subprocess as _sp
    import concurrent.futures as _cf
    import glob as _glob
    CLI = '/home/yu/.local/bin/hithink-finance'
    cat_path = '/home/yu/.hermes/cache/scratch/ind_catalog.json'
    if not os.path.exists(cat_path):
        _sp.run([CLI, 'index', 'catalog', '--tag', 'industry',
                 '--output', cat_path, '--format', 'json'],
                capture_output=True, text=True, timeout=180)
    try:
        cat = yaml_load(cat_path)['data']['item']
    except Exception:                                             # noqa: BLE001
        cat = []
    if not cat:
        return {}
    os.makedirs(cache_dir, exist_ok=True)

    want = {str(c) for c in codes}
    res = {c: [] for c in want}

    def fetch(item):
        """返回 (板块名, 成分代码列表)。"""
        ths, nm = item['thscode'], item['name']
        out = os.path.join(cache_dir, f'{ths}.json')
        if not os.path.exists(out):
            _sp.run([CLI, 'index', 'constituents', '--thscode', ths,
                     '--output', out, '--format', 'json'],
                    capture_output=True, text=True, timeout=90)
        try:
            its = (yaml_load(out).get('data') or {}).get('item') or []
        except Exception:                                         # noqa: BLE001
            return nm, []
        codes_out = []
        for x in its:
            if isinstance(x, dict):
                c = x.get('ticker') or x.get('code') or x.get('thscode')
                if c:
                    codes_out.append(str(c).split('.')[0])
        return nm, codes_out

    with _cf.ThreadPoolExecutor(max_workers=8) as ex:
        for nm, codelist in ex.map(fetch, cat):
            for c in want.intersection(codelist):
                res[c].append(nm)
    return res


def short_expiry(date, n_days=10):
    """短线票 expires_at = 扫描日往后 n 个交易日（跳过周末）。

    2026-12-14 修正：原来硬编码 '2026-12-29'。12-14 → 12-29 是 11 个交易日，
    超了 §5.5 短线口径的 10 交易日内；且换个扫描日这个值完全不变。
    改为按扫描日动态算，weekday<5 才计数。
    """
    d = datetime.date.fromisoformat(str(date)[:10])
    n = 0
    while n < n_days:
        d += datetime.timedelta(days=1)
        if d.weekday() < 5:
            n += 1
    return d.isoformat()


def step3_replace_watchlist(scored, date, apply, new_pool=None):
    global RESOLVED_DATE
    date = RESOLVED_DATE or date          # 'auto' → 真实交易日
    """主候选池：删旧回马枪票，加入今天TOP5。非回马枪票一律不动。

    2026-12-11 修正：unexecutable（一手风险超1%预算、压不动）的票**不进主池**。
      它连一手都超预算，不该有建仓推送资格；进主池等于给一只不能买的票发信号。
      跳过它后按 final_score 往下顺延，直到取满 TOPN 只可执行票。
      权威口径仍是 final_score 降序（skill 三个硬口径之一），只是加了「可执行」过滤。

    2026-12-14 修正（DRY-RUN 与 APPLY 结果不一致）：本函数原来自己从磁盘重读
      回马枪池（hp_by = yaml_load(HP)['watched']）。DRY-RUN 时 step2 没写盘，
      磁盘上还是**旧池** → 今天新命中的票（不在旧池里）被当「不在回马枪池，跳过」，
      TOP5 算错；APPLY 时 step2 已写盘，读到**新池** → TOP5 又不一样。
      实测 12-14：DRY-RUN 说 TOP5 含 603897，apply 实际是 000799。
      修法：优先用 step2 传进来的 new_pool（本次算出的新池），保证两步同源。
    """
    if new_pool is None:
        new_pool = yaml_load(HP)['watched']      # 兜底：单独调用 step3 时才走磁盘
    hp_by = {p['code']: p for p in new_pool}
    # 先按 final_score 降序排，再跳过不可执行的，顺延取满 TOPN
    ranked = sorted(scored, key=lambda x: -float(x['final_score']))
    # 2026-12-15：人工剔除黑名单 —— 老大点掉的票不进主池（跨天持久）。
    #   与 step2 同源，避免「源池已排除但主池又写回来」。
    _excluded = load_excluded()
    if _excluded:
        _before = len(ranked)
        ranked = [x for x in ranked if str(x['code']).strip() not in _excluded]
        if len(ranked) != _before:
            print(f"    ⛔ 人工剔除黑名单排除 {_before - len(ranked)} 只（不进主池）")
    top5 = {}
    skipped_unexec = []
    # 已在持仓的票也不进主池候选（与下面的 _holding 同一口径，见下方说明）
    _holding_codes = holding_codes()
    for s in ranked:
        if len(top5) >= TOPN:
            break
        h = hp_by.get(s['code'])
        if not h:
            print(f"    ⚠ {s['code']} 不在回马枪池，跳过"); continue
        if h.get('status') == 'unexecutable':
            skipped_unexec.append(s['code'])
            print(f"    ⚠ {s['code']} {h['name']} status=unexecutable（一手风险超1%预算）"
                  f"→ 不进主池、不推送，顺延取下一只")
            continue
        if str(s['code']) in _holding_codes:
            print(f"    ⚠ {s['code']} {h['name']} 已在持仓 → 不进主池候选，顺延取下一只")
            continue
        top5[s['code']] = s
    if skipped_unexec:
        print(f"    ⚠ 跳过不可执行票 {len(skipped_unexec)} 只: {skipped_unexec}（留池跟踪，见报告）")
    d = yaml_load(WATCH)
    keep = [p for p in d['watched'] if p.get('from_pool') != 'huimaqiang_pool.yaml']
    old_hq = [p['code'] for p in d['watched'] if p.get('from_pool') == 'huimaqiang_pool.yaml']
    new_entries = []
    for code, s in top5.items():
        h = hp_by.get(code)
        if not h:
            print(f"    ⚠ {code} 不在回马枪池，跳过"); continue
        e = {
            'code': code, 'name': h['name'], 'market': ('sh' if code[0]=='6' else 'sz'),
            'signal_type': 'pullback', 'status': 'waiting_pullback', 'pool_tag': 'short_term',
            'entry_max': h.get('entry_max'), 'entry_min': h.get('entry_min'), 'ratio_min': 0,
            'confirm_vol_max': 1.1, 'confirm_low_floor': h.get('confirm_low_floor'), 'confirm_rounds': 2,
            'stop_loss': h.get('stop_loss'),
            'stop_loss_note': f"起涨点{h.get('confirm_low_floor')}下方3%；跌破=首板启动逻辑失效",
            'take_profit_1': h.get('take_profit_1'), 'take_profit_2': h.get('take_profit_2'),
            'take_profit_3': h.get('take_profit_3'), 'order_price': h.get('entry_max'),
            'order_shares': 100, 'order_action': 'buy_on_pullback', 'expires_at': short_expiry(date),
            # 2026-12-11 老大定「没入选 TOP5 就不该发消息出来」→ 口径反转为：
            #   主池 TOP5（入选候选池）= 有推送资格，不静音；
            #   回马枪池其余票（非 TOP5）= 静默跟踪，不进任何通知通道。
            #   之前这里硬编码 'mute': 1，把 TOP5 也静音了 —— 那是 12-11 00:14
            #   「yaml 往返丢 mute 字段」的顺手修复，口径搞反了：
            #   12-09 老大原话是「回马枪池的**其它票**，暂时不要发预警消息」，
            #   「其它票」正是相对 TOP5 而言；12-10 决策是「TOP5 进候选池」。
            #   注意：不写 mute 字段而不是写 0 —— check_watched 读 cfg.get('mute')，
            #   写 0 与不写等价，但 yaml.safe_dump 会保留 0，容易被误读成「显式静音」。
            'pool_notify': 'top5',
            'condition': h.get('condition', ''), 'lock_score': h.get('lock_score'),
            'pos_score': h.get('pos_score'), 'final_score': h.get('final_score'),
            'shrink_score': h.get('shrink_score'), 'sectors': h.get('sectors', []),
            'observe_only': False, 'note': h.get('note', ''),
            'pool_reason': f"出处：{date} 回马枪池 TOP{TOPN}（final_score={h.get('final_score')}）入选候选池（老大定）。 "
                           f"入池依据：首板({s['t']})后回落不破起涨点，回踩接货",
            'from_pool': 'huimaqiang_pool.yaml', 'pool_class': '短线情绪',
            'pool_class_basis': '回马枪短线票（首板后回落不破起涨点，回踩接货）；短线口径+紧止损小仓位',
        }
        new_entries.append(e)
    print(f"[3] 主候选池: 删旧回马枪{len(old_hq)}只 → 加今天TOP{TOPN}{len(new_entries)}只; "
          f"非回马枪{len(keep)}只保留")
    # ⚠ 一致性守卫（写盘前）：主池条目与回马枪池的关键字段必须逐字一致。
    #   防的不是「有人手改」——那是人为的、看得见的；防的是**代码路径本身出错**：
    #   字段名改掉、某次 h.get() 返回 None、yaml 往返丢字段。
    #   为什么必须一致：同一只票在两个文件里各有一份记录，stock_monitor.py 合并时主池优先；
    #   两边漂移 → 用错止损/触发价，且没有任何报警会响。
    drift = []
    for e in new_entries:
        h = hp_by.get(e['code']) or {}
        for fld in ('entry_max', 'entry_min', 'stop_loss',
                    'take_profit_1', 'take_profit_2', 'take_profit_3'):
            a, b = e.get(fld), h.get(fld)
            if a is None or b is None:
                drift.append(f"{e['code']}.{fld} 缺失(主池={a} 池={b})")
            elif abs(float(a) - float(b)) > 1e-6:
                drift.append(f"{e['code']}.{fld} 主池={a} 池={b}")
    if drift:
        print("    ❌ 主候选池与回马枪池字段漂移，中止写盘:")
        for d in drift:
            print(f"       {d}")
        sys.exit(1)
    print("    ✅ 主池/回马枪池关键字段一致（entry_max/entry_min/stop_loss/TP1-3）")
    # 单笔风险自洽校验（2026-12-11 修正：不再整轮中止）
    #   口径已在 step2 生成参数时执行（压 entry_max / 判 unexecutable），
    #   这里只是**复核**：主池拿到的必须是已合规的参数。
    #   旧代码在这里 sys.exit(1) 一票否决 → 603418 触发后整轮中止，
    #   step2 已写池/step3 没写主池 → 两池漂移、周一推送仍用旧参数。
    #   现在：逐条跳过不合规的（同时从主池条目里剔除），其余照常写盘，最后报告。
    risk_bad = []
    for e in list(new_entries):
        em, sl = e.get('entry_max'), e.get('stop_loss')
        risk = (em-sl)*100 if em and sl else 0
        if risk > RISK_CAP:
            risk_bad.append(f"{e['code']} {e['name']} 一手风险{risk:.0f}元 > 上限{RISK_CAP:.0f}元")
            new_entries.remove(e)
    if risk_bad:
        print(f"    ⚠ 主池剔除非合规条目 {len(risk_bad)} 只（step2 未压下，防御性跳过）:")
        for d in risk_bad:
            print(f"       {d}")
    else:
        print(f"    ✅ 主池 {len(new_entries)} 只单笔风险均 ≤ 1%上限{RISK_CAP:.0f}元")
    if not apply:
        print("    DRY-RUN（未写）")
        return
    stamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
    shutil.copy2(WATCH, WATCH+'.bak.'+stamp+'_pre_workflow')
    d['watched'] = keep + new_entries
    yaml_dump(d, WATCH)
    print("    已写盘")


def verify(scored, date):
    """写后验证：池子一致性、保护项、TOP5、风险、TP 不变量。"""
    hp = yaml_load(HP)['watched']
    w = yaml_load(WATCH)['watched']
    today_codes = {x['code'] for x in scored}
    print("\n=== 验证 ===")
    ok = True
    same = {p['code'] for p in hp} == today_codes
    print(f"  回马枪池 == 今天命中: {same}"); ok &= same
    watch_codes = {x['code'] for x in w}
    protect = ('159928' in watch_codes) and ('600900' in watch_codes)
    print(f"  保护项159928/600900在池: {protect}"); ok &= protect
    old_gone = all(c not in watch_codes for c in ['603072','300901','603097'])
    print(f"  旧回马枪票已删: {old_gone}"); ok &= old_gone
    # TOP5 推送资格：主池回马枪票不能被静音；回马枪池非 TOP5 必须静音
    hq_in_watch = [x for x in w if x.get('from_pool') == 'huimaqiang_pool.yaml']
    muted_top5 = [x['code'] for x in hq_in_watch if x.get('mute') == 1]
    print(f"  主池TOP5不静音(有推送资格): {not muted_top5}"); ok &= not muted_top5
    if muted_top5:
        print(f"     ⚠ 被静音的TOP5: {muted_top5}")
    muted_pool = all(x.get('mute') == 1 for x in hp)
    print(f"  回马枪池全票mute=1(非TOP5静默): {muted_pool}"); ok &= muted_pool
    # TP 不变量：不倒挂 + 三档严格递增（TP1 > entry_max）
    tp_bad = []
    for x in hp:
        e1, e2, e3 = x.get('take_profit_1'), x.get('take_profit_2'), x.get('take_profit_3')
        em = x.get('entry_max')
        if None in (e1, e2, e3, em):
            tp_bad.append(f"{x['code']} TP/entry 字段缺失")
            continue
        if not (e1 > em):
            tp_bad.append(f"{x['code']} TP1={e1} <= entry_max={em} (倒挂)")
        if not (e1 < e2 < e3):
            tp_bad.append(f"{x['code']} 三档非递增: {e1}/{e2}/{e3}")
    print(f"  回马枪池 TP 无倒挂且三档递增: {not tp_bad}"); ok &= not tp_bad
    if tp_bad:
        for d in tp_bad: print(f"     ⚠ {d}")
    # 单笔风险不变量（2026-12-11 新增）：
    #   非 unexecutable 的池票必须满足 (entry_max−stop_loss)×100 ≤ RISK_CAP；
    #   unexecutable 的票允许超限（压不动才判的），但必须在池里且带 status 标记。
    risk_bad = []
    unexec = []
    for x in hp:
        em, sl = x.get('entry_max'), x.get('stop_loss')
        risk = (em-sl)*100 if em and sl else 0
        if x.get('status') == 'unexecutable':
            unexec.append(x['code'])
            if risk <= RISK_CAP:
                risk_bad.append(f"{x['code']} 标了 unexecutable 但风险其实合规({risk:.0f}元)")
            continue
        if risk > RISK_CAP:
            risk_bad.append(f"{x['code']} 一手风险{risk:.0f}元 > 上限{RISK_CAP:.0f}元 且未判 unexecutable")
    print(f"  池内单笔风险合规(超限须判unexecutable): {not risk_bad}"); ok &= not risk_bad
    if risk_bad:
        for d in risk_bad: print(f"     ⚠ {d}")
    if unexec:
        print(f"  unexecutable 留池 {len(unexec)} 只(不推送): {unexec}")
    # 主池不得含 unexecutable 票（不能买的票不该有推送资格）
    main_unexec = [x['code'] for x in hq_in_watch if x.get('status') == 'unexecutable']
    print(f"  主池不含 unexecutable: {not main_unexec}"); ok &= not main_unexec
    if main_unexec:
        print(f"     ⚠ 主池含不可执行票: {main_unexec}")
    top5 = [x['code'] for x in scored[:TOPN]]
    # 2026-12-11：TOP5 口径加「可执行」过滤——unexecutable 票顺延取下一只，
    #   所以主池那 5 只 = 今天 final_score 降序里**前 TOPN 只可执行**票，
    #   而不是 scored[:TOPN] 的字面前 5 只。
    hp_by0 = {p['code']: p for p in hp}
    # 已持仓的票不进主池候选（与 step3 同一口径）
    _hold = holding_codes()
    exec_ranked = [x['code'] for x in sorted(scored, key=lambda y: -float(y['final_score']))
                   if hp_by0.get(x['code'], {}).get('status') != 'unexecutable'
                   and str(x['code']) not in _hold][:TOPN]
    in_watch = [x['code'] for x in hq_in_watch]
    top5_match = set(in_watch) == set(exec_ranked)
    print(f"  主池回马枪票 == 今天TOP5(可执行口径): {top5_match}"); ok &= top5_match
    if not top5_match:
        print(f"     主池={sorted(in_watch)} 应为={sorted(exec_ranked)}")
    # 旧口径（字面前5）只在没有 unexecutable 时成立，作为交叉印证
    if not unexec:
        print(f"  [交叉印证] 主池 == scored[:{TOPN}] 字面: {set(in_watch)==set(top5)}")
    # 写盘后再查一次：验「落盘结果 == 意图」（yaml 往返丢字段、序列化异常），
    #   不是防外部手改——没人会手改这两个文件。
    hp_by = {x['code']: x for x in hp}
    drift = []
    for x in w:
        if x.get('from_pool') != 'huimaqiang_pool.yaml':
            continue
        h = hp_by.get(x['code'])
        if not h:
            drift.append(f"{x['code']} 不在回马枪池"); continue
        for fld in ('entry_max', 'entry_min', 'stop_loss',
                    'take_profit_1', 'take_profit_2', 'take_profit_3'):
            a, b = x.get(fld), h.get(fld)
            if a is None or b is None or abs(float(a)-float(b)) > 1e-6:
                drift.append(f"{x['code']}.{fld} 主池={a} 池={b}")
    print(f"  主池/回马枪池字段一致: {not drift}")
    if drift:
        for d in drift: print(f"     ⚠ {d}")
    ok &= not drift
    print(f"  {'✅ 全部通过' if ok else '❌ 有失败项，检查备份'}")
    return ok


def yaml_load(path):
    import yaml
    return yaml.safe_load(open(path))


def yaml_dump(d, path):
    import yaml
    with open(path, 'w') as f:
        yaml.safe_dump(d, f, allow_unicode=True, sort_keys=False)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--date', default='auto',
                    help='YYYY-MM-DD 或 auto（api模式自动探测接口最新交易日）')
    ap.add_argument('--source', default='db', choices=['db','api'],
                    help='db=读本地库；api=直接拉THS接口全市场(预筛剔科创/北证)，不依赖日更下载')
    ap.add_argument('--apply', action='store_true')
    args = ap.parse_args()
    print(f"===== 回马枪工作流 {args.date} [{'APPLY' if args.apply else 'DRY-RUN'}] source={args.source} =====\n")
    scored = step1_scan(args.date, args.source)
    hp, new_pool = step2_rebuild_pool(scored, args.date, args.apply)
    step3_replace_watchlist(scored, args.date, args.apply, new_pool=new_pool)
    if args.apply:
        verify(scored, args.date)
    else:
        print("\nDRY-RUN 完成。加 --apply 正式写两个池。")


if __name__ == '__main__':
    main()
