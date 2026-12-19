#!/usr/bin/env python3
"""L3 主线复盘产出校验（2026-12-15 新增）

为什么需要这个脚本
------------------
2026-12-11（周五）L3 cron（job ab35f2b2c37e）跑崩了 —— agent 的 90 次工具调用
预算耗尽。但它**返回了一段正常文字**（"I ran out of steps for this turn…"），
调度器据此记为 status='completed'、error=None、delivery_outcome='delivered'，
飞书还收到了这条消息。executions.db 和 `hermes cron incidents` 都识别不出来
（那类"agent 自认失败但输出是正常文本"的失败，系统层面不可见）。

后果：整整丢了三天的主线定性，且**面板上完全看不出失败**。

本脚本做最小、最无依赖的三件事（不调 LLM，纯文件检查）：
  1. 检查本周五的 L3 报告是否落盘（mainline_L3_YYYYMMDD.md）
  2. 检查报告最后一行是否为机器标记 <!-- L2_SECTORS: ... -->
     （这一行是周日 L2 选股的唯一输入，缺了 L2 会退回全市场扫描）
  3. 检查本周五那次 execution 的 status 与 error

输出（stdout）：
  - 全绿：打印一行 OK，exit 0
  - 有问题：打印告警明细 + 建议动作，exit 1（cron 会把非零退出视为失败并告警）

用法：
  /usr/bin/python3 l3_report_check.py            # 检查最近一次周五的 L3
  /usr/bin/python3 l3_report_check.py --weeks 2  # 检查最近 2 个周五
"""
import argparse
import datetime
import glob
import os
import re
import sqlite3
import sys

REPORTS = os.path.expanduser("~/.hermes/reports")
DB = os.path.expanduser("~/.hermes/cron/executions.db")
JOB_ID = "ab35f2b2c37e"
L2_MARK = re.compile(r"<!--\s*L2_SECTORS:\s*(.*?)\s*-->", re.S)


def last_friday(today=None):
    """返回 today 之前（含）的最近一个周五日期。"""
    today = today or datetime.date.today()
    # weekday(): 周一=0 … 周五=4 … 周日=6
    delta = (today.weekday() - 4) % 7
    if delta == 0 and today.weekday() != 4:
        # 今天不是周五，取上一个周五
        delta = 7
    return today - datetime.timedelta(days=delta) if today.weekday() != 4 else today


def fridays_back(n):
    """返回最近 n 个周五的日期列表（从早到晚）。

    注意：当「今天就是周五」时，最近的周五是**今天**而不是下周五 ——
    cron 在周五 18:00 跑校验时，要检查的就是当天那次 L3 的产出。
    """
    d = datetime.date.today()
    if d.weekday() == 4:
        first = d
    else:
        # 本周（含）的周五
        days_ahead = (4 - d.weekday()) % 7
        first = d + datetime.timedelta(days=days_ahead)
    out = []
    f = first
    for _ in range(n):
        out.append(f)
        f -= datetime.timedelta(days=7)
    return sorted(out)


def check_report(day):
    """检查某一天的 L3 报告。返回 (ok, msg, detail)。"""
    path = os.path.join(REPORTS, f"mainline_L3_{day:%Y%m%d}.md")
    if not os.path.exists(path):
        return False, f"{day} 的 L3 报告未落盘", f"期望文件: {path}"
    size = os.path.getsize(path)
    if size == 0:
        return False, f"{day} 的 L3 报告是空文件", path
    with open(path, encoding="utf-8", errors="ignore") as f:
        content = f.read()
    m = L2_MARK.findall(content)
    if not m:
        return False, f"{day} 的 L3 报告缺少 L2_SECTORS 标记行", (
            "周日 L3b 会因此判「无 L3 报告」，L2 退回全市场扫描"
        )
    last_line = content.strip().split("\n")[-1]
    if not L2_MARK.search(last_line):
        return False, f"{day} 的 L2_SECTORS 不在最后一行", f"实际最后一行: {last_line[:80]}"
    return True, f"{day} L3 报告正常（{size}B）", f"L2_SECTORS: {m[-1]}"


def check_execution(day):
    """检查那一天的 execution 状态。返回 (ok, msg, detail)。"""
    if not os.path.exists(DB):
        return True, "executions.db 不存在，跳过", ""
    con = sqlite3.connect(DB)
    cur = con.cursor()
    # ±1 天容错：周五 17:00 的跑，跨零点的补跑会落到次日（实测 12-11 的跑补到 12-14）
    rows = []
    for off in (-1, 0, 1):
        d2 = day + datetime.timedelta(days=off)
        rows = list(cur.execute(
            "SELECT status, error, delivery_outcome, finished_at, started_at FROM executions "
            "WHERE job_id=? AND started_at LIKE ? ORDER BY rowid DESC",
            (JOB_ID, f"{d2:%Y-%m-%d}%"),
        ))
        if rows:
            break
    con.close()
    if not rows:
        # executions.db 只保留最近 1000 条（滚动清理），久远的周五记录可能已被清掉。
        # 这不等于「没跑」—— 若报告已落盘，说明跑过。降级为提示。
        return True, f"{day} 无 execution 记录（可能已被滚动清理，非故障）", ""
    bad = [r for r in rows if r[0] not in ("completed",)]
    if bad:
        r = bad[0]
        return False, f"{day} execution 状态={r[0]}", (r[1] or "")[:120]
    # completed 但 error 非空 —— 也算异常
    witherr = [r for r in rows if r[0] == "completed" and r[1]]
    if witherr:
        r = witherr[0]
        return False, f"{day} execution 记为 completed 但带 error", (r[1] or "")[:120]
    r = rows[0]
    return True, f"{day} execution={r[0]} delivery={r[2]}", ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--weeks", type=int, default=1, help="检查最近几个周五（默认 1）")
    ap.add_argument("--strict", action="store_true",
                    help="未落盘也返回 1（默认只对硬错误返回 1）")
    ap.add_argument("--quiet", action="store_true",
                    help="全部通过时不输出任何内容（cron no_agent 模式用："
                         "空 stdout = 静默不推送；有问题才推）")
    args = ap.parse_args()

    today = datetime.date.today()
    days = fridays_back(args.weeks)
    # 未来的周五还没到点跑，不该报「未落盘」——只检查已过去的周五
    past_days = [d for d in days if d <= today]
    future_days = [d for d in days if d > today]
    problems = []
    notes = []
    detail_lines = []

    if future_days and not args.quiet:
        print(f"# 以下周五尚未到点运行，不参与校验："
              f"{', '.join(str(d) for d in future_days)}\n")

    for day in past_days:
        ok_r, msg_r, det_r = check_report(day)
        ok_e, msg_e, det_e = check_execution(day)
        status = "OK" if (ok_r and ok_e) else "❌"
        line = (f"[{status}] {day}（周{day.weekday()+1}）\n"
                f"    报告: {msg_r}\n"
                + (f"          {det_r}\n" if det_r else "")
                + f"    执行: {msg_e}\n"
                + (f"          {det_e}\n" if det_e else ""))
        detail_lines.append(line)
        if not ok_r or not ok_e:
            problems.append((day, msg_r if not ok_r else msg_e,
                             det_r if not ok_r else det_e))

    if not problems:
        if args.quiet:
            return 0          # 全绿 → 空 stdout → cron 静默，不打扰老大
        print(f"\n✅ L3 产出校验通过（检查了 {len(past_days)} 个已过去的周五）")
        return 0

    print(f"\n⚠️ L3 产出校验发现 {len(problems)} 处问题：")
    print("".join(detail_lines))
    for day, msg, det in problems:
        print(f"  · {day}: {msg}")
        if det:
            print(f"      {det}")
    print("\n建议动作：")
    print("  1. 手动补跑：`hermes cron run ab35f2b2c37e`（会立即触发 L3）")
    print("  2. 若仍失败，先跑 `/usr/bin/python3 ~/.hermes/scripts/l3_prefetch.py` 确认数据源可用")
    print("  3. 补跑后重新执行本脚本确认；仍不通过则查 `hermes cron incidents`")
    return 1


if __name__ == "__main__":
    sys.exit(main())
