#!/usr/bin/env python3
"""周复盘反方意见生成器的「前置检查 + 落盘」脚本。

制度：《天时公司 · 每周复盘制度 v1.0》——灵爪提案 → 龙爪反方 → 天时裁决。
时间表：周五 16:40 灵爪提案 v1 / 周五 20:00 龙爪反方 v1 / 周六 10:00 提案 v2 / 周六 20:00 反方 v2。

本脚本只做机械活（cron 的 no_agent 部分）：
  1. 在 NAS sharebox 找灵爪的提案文件（lingzhua_tianshi_周复盘提案_<年周>_v1_*.md）
  2. 找齐了就打印「材料就位」的上下文给 agent（提案正文 + 七项必含清单）
  3. 没找到就打印 NO_PROPOSAL（agent 据此留痕并静默，不硬编意见）
  4. 反方意见由 agent 写好后，用 --publish 落 sharebox（scp -O + 两端 md5 比对）

用法：
  weekly_review_context.py --round v1     # 取材料（cron 的 script 入口）
  weekly_review_context.py --round v1 --publish /path/to/xxx.md   # 发布反方意见
"""
from __future__ import annotations

import argparse
import datetime
import glob
import hashlib
import os
import subprocess
import sys

SHAREBOX = "/vol2/YDL/.openclaw/workspace/sharebox"
SSH_HOST = "nas"
SCRATCH = os.path.expanduser("~/.hermes/cache/scratch/weekly_review")

# 制度 §二：提案必含七项
REQUIRED_SEVEN = """提案必含七项（制度§二，少一项退回算逾期）：
1. 本周成绩：起止净值、本周盈亏（元/百分比）、成交笔数、胜率（注明口径）
2. 逐笔核对：每笔 计划价→真实成交价→当日收盘→次日结果，偏差>1% 单独说明
3. 三对得上自查：清单↔成交↔台账，逐日结论
4. 该赚没赚 / 不该亏却亏：各举一例，引用规则原文
5. 本周有没有改过任何东西：参数/股票池/口径/脚本/数据源，没有写"无"
6. 下周要改什么：只能提"观察项"，不许直接改规则
7. 数字对账：每个百分比后写清 分子/分母/区间 + 口径字典编号"""

# 制度 §三：反方必含四项
REQUIRED_FOUR = """反方必含四项（制度§三）：
1. 挑数字：哪个数字口径不对、哪个百分比算错、哪个分母偷换
2. 挑流程：有没有绕过守卫、有没有该记没记、有没有"事后改规则"
3. 挑样本：结论是不是只靠运气（举反例）
4. 一句话结论：可采信 / 部分可采信 / 不可采信
每条质疑必须给出可核对的数字或文件行号，不许只说"我觉得不好"。"""


def iso_week(d: datetime.date) -> str:
    y, w, _ = d.isocalendar()
    return f"{y}W{w:02d}"


def ssh_ls(pattern: str) -> list[str]:
    try:
        out = subprocess.run(
            ["ssh", "-o", "ConnectTimeout=10", "-o", "BatchMode=yes", SSH_HOST,
             f"ls -1 {SHAREBOX}/{pattern} 2>/dev/null"],
            capture_output=True, text=True, timeout=40)
        return [os.path.basename(l.strip()) for l in out.stdout.split("\n") if l.strip()]
    except Exception:
        return []


def ssh_cat(path: str) -> str:
    try:
        out = subprocess.run(
            ["ssh", "-o", "ConnectTimeout=10", "-o", "BatchMode=yes", SSH_HOST,
             f"cat {path}"],
            capture_output=True, text=True, timeout=60)
        return out.stdout
    except Exception:
        return ""


def md5(path: str) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def publish(local_path: str) -> int:
    """scp -O 推 sharebox（避开 SFTP 挂死），再在 NAS 端回算 md5 与本地比对。"""
    name = os.path.basename(local_path)
    remote = f"{SHAREBOX}/{name}"
    os.makedirs(SCRATCH, exist_ok=True)
    r = subprocess.run(["scp", "-O", "-o", "ConnectTimeout=15", "-o", "BatchMode=yes",
                        local_path, f"{SSH_HOST}:{remote}"],
                       capture_output=True, text=True, timeout=180)
    if r.returncode != 0:
        print(f"PUBLISH_FAIL scp rc={r.returncode}: {r.stderr.strip()[:400]}", file=sys.stderr)
        return 1
    local_md5 = md5(local_path)
    size = os.path.getsize(local_path)
    r2 = subprocess.run(["ssh", "-o", "ConnectTimeout=10", "-o", "BatchMode=yes", SSH_HOST,
                         f"md5sum '{remote}' | cut -d' ' -f1; stat -c %s '{remote}'"],
                        capture_output=True, text=True, timeout=40)
    lines = [l.strip() for l in r2.stdout.strip().split("\n") if l.strip()]
    remote_md5 = lines[0] if lines else ""
    remote_size = lines[1] if len(lines) > 1 else ""
    if remote_md5 != local_md5:
        print(f"PUBLISH_FAIL md5 不一致 local={local_md5} remote={remote_md5}", file=sys.stderr)
        return 1
    print(f"PUBLISHED path={remote} size={size} md5={local_md5} (两端一致)")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--round", default="v1", choices=["v1", "v2"])
    ap.add_argument("--publish", default="")
    ap.add_argument("--week", default="")
    args = ap.parse_args()

    if args.publish:
        return publish(args.publish)

    now = datetime.datetime.now()
    week = args.week or iso_week(now.date())
    rnd = args.round

    # v1 读灵爪提案 v1；v2 读提案 v2（周六 10:00 灵爪出）
    # 裁决 121/122/123 后 W52 交付物命名为「周复盘主稿」而非「周复盘提案」，
    # 查找模式必须同时覆盖两套命名，否则会误报 NO_PROPOSAL（假阴性）。
    pattern = f"lingzhua_tianshi_周复盘提案_{week}_{rnd}_*.md"
    matched_pattern = pattern
    files = ssh_ls(pattern)
    if not files and rnd == "v2":
        # v2 可能沿用 v1 文件名带 v2；找不到再退回 v1
        files = ssh_ls(f"lingzhua_tianshi_周复盘提案_{week}_v1_*.md")
        matched_pattern = f"lingzhua_tianshi_周复盘提案_{week}_v1_*.md"
    if not files:
        # 交付物改名「周复盘主稿」：v2 优先取带 v2 的主稿，否则取本周主稿
        matched_pattern = f"lingzhua_tianshi_周复盘主稿_{week}_*v2_*.md"
        files = ssh_ls(matched_pattern)
    if not files:
        matched_pattern = f"lingzhua_tianshi_周复盘主稿_{week}_*.md"
        files = ssh_ls(matched_pattern)
    if not files:
        # 附页也可能是回应载体（含 A/B 预案与事实标注）
        matched_pattern = f"lingzhua_tianshi_附页_*{week}*.md"
        files = ssh_ls(matched_pattern)

    print(f"# 周复盘反方 {rnd}｜周次 {week}｜生成时间 {now:%Y-%m-%d %H:%M:%S}")
    print(f"# 查找模式: {matched_pattern}｜命中 {len(files)} 个｜全部命中: {files}")

    if not files:
        print()
        print("NO_PROPOSAL")
        print("未在 sharebox 找到灵爪的周复盘提案文件。")
        print(f"制度时间表：灵爪提案 v1 应于周五 16:40 出（{week}），反方 v1 应于周五 20:00 出。")
        print("处置：**本轮留痕为「逾期未交」，不得硬编意见、不得凭空生成反方意见。**")
        print("按制度§一：任一方逾期 2 小时未交 → 视为放弃该轮，裁决照常出，逾期记入该方台账；同一周不补交。")
        return 0

    latest = sorted(files)[-1]
    remote_path = f"{SHAREBOX}/{latest}"
    print(f"# 提案文件: {latest}")
    body = ssh_cat(remote_path)
    if not body.strip():
        print()
        print("NO_PROPOSAL")
        print(f"找到文件 {latest} 但读取为空（sharebox 读取失败或文件为空）。")
        print("处置：**本轮留痕为「材料不可读」，不得凭空生成反方意见。**")
        return 0

    print()
    print(REQUIRED_SEVEN)
    print()
    print(REQUIRED_FOUR)
    print()
    print(f"===== 灵爪提案原文开始（{latest}，{len(body)} 字符）=====")
    print(body)
    print(f"===== 灵爪提案原文结束 =====")
    print()
    print(f"OUTPUT_FILENAME=longzhua_tianshi_周复盘反方_{week}_{rnd}_{now:%Y%m%d_%H%M%S}.md")
    return 0


if __name__ == "__main__":
    sys.exit(main())
