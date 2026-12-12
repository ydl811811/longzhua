#!/usr/bin/env python3
"""盘中板块进攻方向监控（2026-12-09 老大要的：市场没方向，谁先动报谁）

判定「资金切换/进攻方向启动」三条件：
  1. 成片上涨：≥3 只行业 ETF 涨幅 ≥ 1.5%
  2. 量能配合：其中 ≥2 只 量比 ≥ 1.5
  3. 比盘面强：个股涨跌中位数 ≤ +0.2%（盘面不强时的板块走强才算信号）

事件线：条件成立即推飞书；同一板块当日只推一次（防每 5 分钟重复刷屏），
次日自动复位。条件消失不推「消失」消息（进攻方向持续与否看下一轮触发）。

用法：
  python3 sector_momentum_watch.py            # 正常跑（cron 每 5 分钟）
  STOCK_MONITOR_DRY=1 python3 sector_momentum_watch.py   # 干跑只打印
"""
import json
import os
import sys
import urllib.request
from datetime import datetime, time as dtime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from feishu_bot import FEISHU_BOT_URL, FEISHU_BOT_SECRET

import hmac, hashlib, base64, time

STATE_FILE = os.path.expanduser("~/.hermes/cache/sector_momentum_state.json")

# 行业代表 ETF（前缀按交易所：5/6→sh，1/3→sz）
ETF_POOL = [
    ("sh512480", "半导体"), ("sz159995", "芯片"), ("sh512660", "军工"),
    ("sh512400", "有色金属"), ("sz159825", "农业"), ("sh512170", "医疗"),
    ("sh512800", "银行"), ("sh512880", "证券"), ("sh515790", "光伏"),
    ("sh516160", "新能源"), ("sh510880", "红利"), ("sz159928", "消费"),
    ("sh512690", "白酒"), ("sh512010", "医药"), ("sh512000", "券商"),
    ("sh515880", "通信"), ("sh515030", "新能源车"), ("sh512710", "军工龙头"),
    ("sh515170", "食品饮料"), ("sh512200", "房地产"), ("sh512720", "计算机"),
    ("sh515070", "人工智能"), ("sh516010", "游戏动漫"), ("sz159870", "化工"),
    ("sh515210", "钢铁"), ("sh515220", "煤炭"), ("sh518880", "黄金"),
    ("sz159611", "电力"), ("sh512660", "军工"), ("sz159992", "创新药"),
    ("sh513050", "中概互联"), ("sh515880", "通信"),
]
# 去重（上面清单有重复项保险，这里统一）
ETF_POOL = list(dict.fromkeys(ETF_POOL))

PCT_TH = 1.5      # 板块 ETF 涨幅阈值 %
VRATIO_TH = 1.5   # 量比阈值
MIN_BOARD = 3     # 成片上涨最少只数
MIN_VOL = 2       # 其中量比达标最少只数
BREADTH_CAP = 0.2  # 个股涨跌中位数上限 %：超过则视为普涨，板块强不算独立信号


def log(msg):
    """诊断信息走 stderr：stdout 必须保持干净，cron no_agent 模式下
    空 stdout = 不投递，只有真触发才推送。"""
    print(msg, file=sys.stderr)


def is_trading_hours():
    now = datetime.now().time()
    if dtime(9, 35) <= now <= dtime(11, 30):
        return True
    if dtime(13, 0) <= now <= dtime(15, 0):
        return True
    return False


def fetch_tencent(codes):
    url = "https://qt.gtimg.cn/q=" + ",".join(codes)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    raw = urllib.request.urlopen(req, timeout=15).read().decode("gbk", "ignore")
    out = {}
    for line in raw.strip().split(";"):
        line = line.strip()
        if "=" not in line:
            continue
        var, val = line.split("=", 1)
        code = var.split("_")[-1]
        f = val.strip('"').split("~")
        if len(f) < 50 or not f[3]:
            continue
        out[code] = {
            "name": f[1], "price": float(f[3] or 0),
            "pct": float(f[32] or 0), "turnover": float(f[37] or 0),
            "vratio": float(f[49] or 0),
        }
    return out


def fetch_breadth_median():
    """全市场个股涨跌中位数，走 hithink-finance CLI。失败返回 None（不阻断）。"""
    import subprocess
    path = os.path.expanduser("~/.hermes/cache/scratch/sector_mom_snap.json")
    try:
        r = subprocess.run(
            ["hithink-finance", "market", "snapshot", "--limit", "6000",
             "--output", path, "--format", "json"],
            capture_output=True, text=True, timeout=90)
        if r.returncode != 0:
            return None
        d = json.load(open(path))["data"]["item"]
        chgs = []
        for x in d:
            c = x.get("price_change_ratio_pct")
            if c is None:
                p, prev = x.get("last_price"), x.get("prev_price")
                if p and prev:
                    c = (p / prev - 1) * 100
                else:
                    continue
            chgs.append(c)
        if not chgs:
            return None
        chgs.sort()
        return chgs[len(chgs) // 2]
    except Exception as e:
        sys.stderr.write(f"[warn] breadth failed: {e}\n")
        return None


def load_state():
    today = datetime.now().strftime("%Y%m%d")
    try:
        st = json.load(open(STATE_FILE))
        if st.get("date") == today:
            return st
    except Exception:
        pass
    return {"date": today, "fired": {}}


def save_state(st):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    json.dump(st, open(STATE_FILE, "w"), ensure_ascii=False)


def send_feishu(text, emoji="🐉"):
    if os.environ.get("STOCK_MONITOR_DRY"):
        print(f"[DRY-PUSH] {emoji} {text}")
        return
    ts = str(int(time.time()))
    h = hmac.new(f"{ts}\n{FEISHU_BOT_SECRET}".encode(), digestmod=hashlib.sha256).digest()
    payload = {
        "timestamp": ts, "sign": base64.b64encode(h).decode(),
        "msg_type": "text", "content": {"text": f"{emoji} 板块进攻信号\n{text}"},
    }
    urllib.request.urlopen(urllib.request.Request(
        FEISHU_BOT_URL, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"}, method="POST"), timeout=15)


def main():
    now = datetime.now()
    if os.environ.get("SECTOR_MOM_FORCE"):
        pass  # 测试用：绕开交易时段判断
    elif not is_trading_hours():
        log(f"[{now:%H:%M}] 非交易时段，跳过")
        return

    quotes = fetch_tencent([c for c, _ in ETF_POOL])
    breadth = fetch_breadth_median()

    strong = [(n, q) for c, n in ETF_POOL if (q := quotes.get(c)) and q["pct"] >= PCT_TH]
    vol_ok = [x for x in strong if x[1]["vratio"] >= VRATIO_TH]

    log(f"[{now:%H:%M}] breadth_median={breadth} strong={len(strong)} vol_ok={len(vol_ok)}")
    for n, q in sorted(strong, key=lambda x: -x[1]["pct"]):
        log(f"   {n}: {q['pct']:+.2f}% 量比{q['vratio']:.2f} 额{q['turnover']/1e8:.1f}亿")

    fired = False
    if len(strong) >= MIN_BOARD and len(vol_ok) >= MIN_VOL and breadth is not None \
            and breadth <= BREADTH_CAP:
        state = load_state()
        new_ones = [x for x in strong if x[0] not in state["fired"]]
        if new_ones:
            tag = "独立走强（盘面弱）" if breadth <= 0 else "盘面微涨中领涨"
            lines = [f"截至 {now:%H:%M}，{tag}，中位数 {breadth:+.2f}%", ""]
            lines.append("板块      涨幅    量比   成交额")
            lines.append("-" * 34)
            for n, q in sorted(strong, key=lambda x: -x[1]["pct"]):
                fresh = "★" if n in [x[0] for x in new_ones] else " "
                lines.append(f"{fresh}{n:<6}{q['pct']:+6.2f}%  {q['vratio']:4.2f}  {q['turnover']/1e8:6.1f}亿")
            lines.append("-" * 34)
            lines.append(f"≥1.5% 共{len(strong)}只，量比≥{VRATIO_TH} 共{len(vol_ok)}只 → 进攻方向可能启动")
            for n, _ in new_ones:
                state["fired"][n] = now.strftime("%H:%M")
            save_state(state)
            send_feishu("\n".join(lines))
            fired = True
    if not fired:
        log("未达触发条件或当日已推")


if __name__ == "__main__":
    main()
