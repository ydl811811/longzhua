#!/usr/bin/env python3
"""查候选池里有没有指定板块的成分股（成分股反查，不用我们自己填的 sectors 标签）

用法：/usr/bin/python3 /home/yu/.hermes/scripts/check_pool_sector.py --sectors 机器人概念,人形机器人,减速器,机器视觉
"""
import argparse, json, subprocess, sys, glob, os, yaml

SP = os.path.expanduser('~/.hermes/stock-portfolio')
OUT = os.path.expanduser('~/.hermes/output/weekly_screen')


def cli(*args, timeout=180):
    p = subprocess.run(['hithink-finance', *args], capture_output=True, text=True, timeout=timeout)
    try:
        d = json.loads(p.stdout)
    except json.JSONDecodeError:
        return None
    return d if d.get('ok') else None


def constituents(code):
    d = cli('index', 'constituents', '--thscode', code, '--format', 'json')
    if not d:
        return {}, []
    items = (d.get('data') or {}).get('item') or []
    out = {}
    for x in items:
        t = x.get('ticker')
        if t:
            out[str(t)] = x.get('name', '')
    return out, list(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--sectors', required=True)
    args = ap.parse_args()

    # 1) 板块 -> 成分股
    cat = cli('index', 'catalog', '--tag', 'cn_concept')
    cat_i = cli('index', 'catalog', '--tag', 'industry')
    allcat = []
    for c in (cat, cat_i):
        allcat += ((c.get('data') or {}).get('item') or []) if c else []
    want = [w.strip() for w in args.sectors.split(',') if w.strip()]

    sec_members = {}   # code -> set(tickers)
    sec_name = {}
    for w in want:
        hits = [x for x in allcat if x.get('name') == w or w in (x.get('name') or '')]
        for h in hits:
            mem, _ = constituents(h['thscode'])
            if not mem:
                continue
            sec_members[h['thscode']] = set(mem)
            sec_name[h['thscode']] = h['name']
            print(f"# {h['thscode']} {h['name']}  成分股 {len(mem)} 只")

    # 2) 收集所有候选
    cands = {}   # code -> (name, 来源列表)

    def add(code, name, src):
        code = str(code)
        if not code or len(code) != 6:
            return
        cands.setdefault(code, {'name': name or '', 'src': []})
        if name and not cands[code]['name']:
            cands[code]['name'] = name
        if src not in cands[code]['src']:
            cands[code]['src'].append(src)

    try:
        w = yaml.safe_load(open(f'{SP}/monitor_watched.yaml')) or {}
        for x in (w.get('watched') or []):
            add(x.get('code'), x.get('name'), '主候选池')
    except Exception as e:
        print(f'[warn] 主池读取失败: {e}', file=sys.stderr)
    try:
        o = yaml.safe_load(open(f'{SP}/monitor_observed.yaml')) or {}
        for x in (o.get('observed') or []):
            add(x.get('code'), x.get('name'), '观察池')
    except Exception as e:
        print(f'[warn] 观察池读取失败: {e}', file=sys.stderr)

    fs = sorted(glob.glob(f'{OUT}/pending_*.json'))
    for f in fs[-6:]:
        try:
            d = json.load(open(f))
            pend = d.get('pending') or (d if isinstance(d, list) else [])
            src = f"pending:{os.path.basename(f)[8:18]}"
            for x in pend:
                add(x.get('code'), x.get('name'), src)
        except Exception as e:
            print(f'[warn] {f}: {e}', file=sys.stderr)

    print(f'\n# 候选合计 {len(cands)} 只（主池+观察池+近6份pending）')

    # 3) 命中判定
    hits = []
    for code, info in cands.items():
        matched = []
        for sc, mem in sec_members.items():
            if code in mem:
                matched.append(f'{sec_name[sc]}')
        if matched:
            hits.append((code, info['name'], matched, info['src']))

    if not hits:
        print('\n结论：候选池中【没有】任何一只属于指定板块。')
        return 0

    print(f'\n结论：{len(hits)} 只候选命中\n')
    print(f"{'代码':8}{'名称':16}{'命中板块':30}{'来源'}")
    for code, name, matched, src in sorted(hits):
        print(f"{code:8}{name[:14]:16}{'/'.join(matched)[:28]:30}{','.join(src)}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
