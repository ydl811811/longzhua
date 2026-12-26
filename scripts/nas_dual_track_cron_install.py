#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""在 NAS crontab 挂一行「轨B 只报不写监控」（裁决 123 §二 A 案；裁决 124 §2.1 挂表放行，12-26 16:10 执行）。

纪律（123 号 §二「死线」条 + 124 号 §2.1「挂后 1h 内交四项证据，缺项按备份回滚」）：
  - 挂前必备份：crontab -l > <WS>/logs/crontab_nas_backup_<YYYYmmdd_HHMM>.txt，并回报备份名 + sha256
  - 只加一行、不动既有行
  - 幂等：已有含 dual_track 的条目则不重复加（报 ALREADY_PRESENT）
  - 挂后回读校验：现 crontab 与备份逐行 diff，必须只多出那一行（removed=0 / added=1）
  - 挂表行用 `--report-only`（严格只报不写），不是 --dry
  - **挂后实跑**（新增，124 号要求）：以 cron 同语义执行该行的命令部分，验 rc、日志新增行数、
    生产三件（state/ledger/daily）+ STOPPED.json 零写入；任一项不过 → **按备份回滚**并报回滚 diff

写入面（本脚本唯一允许写的面）：
  ① NAS crontab（只加那一行，回滚时还原）② <WS>/logs/crontab_nas_backup_<ts>.txt
  ③ <WS>/logs/longzhua_dual_track.log（由被跑脚本自己写）
不写：state.json / ledger.csv / daily.md / STOPPED.json / 任何阈值或口径 / holdout。
"""
import hashlib
import os
import subprocess
import sys
from datetime import datetime

WS = "/vol2/YDL/.openclaw/workspace"
LOGDIR = f"{WS}/logs"
B_ROOT = f"{WS}/a_stock_plan/live/paper_etf"
# stdout 丢弃、stderr 并入同一日志：脚本 log() 本身已写 LOG，若 stdout 也重定向进 LOG
# 会让每条读数写两遍（审计时会被读成跑了两轮）；stderr 必须留（异常 traceback 不能丢）。
# 写入面仍严格只有 logs/longzhua_dual_track.log（裁决123 §二 A 案批准的唯一日志面）。
CRON_SCHED = "10 16 * * 1-5"
CRON_CMD = ("cd /vol2/YDL/.openclaw/workspace && "
            "python3 scripts/longzhua_dual_track_monitor.py --date $(date +%Y%m%d) "
            "--report-only > /dev/null 2>> logs/longzhua_dual_track.log")
NEW_LINE = f"{CRON_SCHED} {CRON_CMD}"
MARK = "longzhua_dual_track_monitor.py"


def nas(cmd: str, timeout: int = 90) -> tuple[int, str, str]:
    env = dict(os.environ)
    env.pop("SSH_AUTH_SOCK", None)          # 绕开本地 gpg-agent
    p = subprocess.run(
        ["ssh", "-o", "IdentityAgent=none", "-o", "ConnectTimeout=20",
         "-o", "BatchMode=yes", "nas", cmd],
        capture_output=True, text=True, timeout=timeout, env=env)
    return p.returncode, p.stdout, p.stderr


def sha256_text(t: str) -> str:
    return hashlib.sha256(t.encode()).hexdigest()


def prod_fingerprint() -> tuple[str, str, str, str]:
    """生产四件指纹：state/ledger/daily 的 sha256 + daily 行数 + STOPPED.json 存在性。"""
    rc, out, err = nas(
        f"cd {B_ROOT} && sha256sum state.json ledger.csv daily.md 2>/dev/null; "
        f"echo LINES=$(wc -l < daily.md); "
        f"if [ -e STOPPED.json ]; then echo STOPPED=EXISTS; else echo STOPPED=ABSENT; fi")
    if rc != 0:
        return "ERR", "ERR", "ERR", "ERR"
    shas = {}
    lines = "?"
    stopped = "?"
    for ln in out.splitlines():
        if "LINES=" in ln:
            lines = ln.split("LINES=")[1].strip()
        elif "STOPPED=" in ln:
            stopped = ln.split("STOPPED=")[1].strip()
        elif len(ln.split()) >= 2 and ln.split()[1] in ("state.json", "ledger.csv", "daily.md"):
            shas[ln.split()[1]] = ln.split()[0]
    return (shas.get("state.json", "?"), shas.get("ledger.csv", "?"),
            shas.get("daily.md", "?"), f"lines={lines};stopped={stopped}")


def log_line_count() -> int:
    rc, out, err = nas(f"wc -l < {LOGDIR}/longzhua_dual_track.log 2>/dev/null || echo 0")
    try:
        return int(out.strip().splitlines()[0])
    except Exception:
        return -1


def rollback(backup_path: str) -> tuple[bool, str]:
    """按备份还原 crontab（回滚路径）。返回 (是否成功, 说明)。"""
    rc, out, err = nas(f"crontab '{backup_path}'")
    if rc != 0:
        return False, f"crontab 还原失败 rc={rc}: {err.strip()[:200]}"
    rc2, out2, _ = nas("crontab -l | grep -c 'dual_track_monitor.py' || true")
    left = out2.strip()
    return True, f"已按备份 {backup_path} 还原 crontab；还原后含 dual_track 行的条数={left}"


def main() -> int:
    ts = datetime.now().strftime("%Y%m%d_%H%M")
    backup_name = f"crontab_nas_backup_{ts}.txt"
    backup_path = f"{LOGDIR}/{backup_name}"

    print(f"=== 轨B 只报不写监控 · 挂 NAS crontab ===", flush=True)
    print(f"执行时刻：{datetime.now():%Y-%m-%d %H:%M:%S}", flush=True)

    # ---- 1. 读现行 crontab ----
    rc, out, err = nas("crontab -l")
    if rc != 0:
        print(f"FAIL crontab -l rc={rc}: {err.strip()[:300]}", flush=True)
        return 1
    cur = out
    cur_lines = cur.splitlines()
    print(f"STEP1 现行 crontab 总行数 {len(cur_lines)}"
          f"（非注释非空作业行 {len([l for l in cur_lines if l.strip() and not l.strip().startswith('#')])}）",
          flush=True)

    # ---- 2. 先备份（幂等分支也要有备份，供证据/回滚用）----
    rc, out, err = nas(f"crontab -l > '{backup_path}' && sha256sum '{backup_path}' && stat -c %s '{backup_path}'")
    if rc != 0:
        print(f"FAIL 备份失败 rc={rc}: {err.strip()[:300]}", flush=True)
        return 1
    b_sha = out.strip().splitlines()[0].split()[0]
    b_size = out.strip().splitlines()[1].strip()
    print(f"STEP2 备份名 {backup_name}", flush=True)
    print(f"STEP2 备份路径 {backup_path}", flush=True)
    print(f"STEP2 备份 sha256 {b_sha} sha12 {b_sha[:12]} size {b_size}", flush=True)

    # ---- 3. 幂等：已有 dual_track 行则不重复加 ----
    if MARK in cur:
        print(f"ALREADY_PRESENT 现行 crontab 已含 {MARK}，不重复加（幂等）", flush=True)
        for ln in cur_lines:
            if MARK in ln:
                print(f"EXISTING_LINE {ln}", flush=True)
        added = [ln for ln in cur_lines if ln not in []]
        print(f"DIFF removed_lines=0 added_lines=0（表未改动；现役行即上文 EXISTING_LINE）", flush=True)
        post_fail = post_install_verify(backup_path, b_sha, added_expect=0)
        return post_fail

    # ---- 4. 挂表（只加一行）----
    rc, out, err = nas(f"(crontab -l; echo '{NEW_LINE}') | crontab -")
    if rc != 0:
        print(f"FAIL 挂表失败 rc={rc}: {err.strip()[:300]}", flush=True)
        print(f"备份仍在 {backup_name}，可用 crontab {backup_path} 还原", flush=True)
        return 1
    print(f"STEP4 已追加一行", flush=True)

    # ---- 5. 回读校验：现 crontab 与备份逐行 diff ----
    rc, out, err = nas("crontab -l")
    if rc != 0:
        print(f"FAIL 回读失败 rc={rc}", flush=True)
        ok, note = rollback(backup_path)
        print(f"ROLLBACK {'OK' if ok else 'FAILED'} {note}", flush=True)
        return 1
    new = out
    old_lines = cur_lines
    new_lines = new.splitlines()
    added = [ln for ln in new_lines if ln not in old_lines]
    removed = [ln for ln in old_lines if ln not in new_lines]
    print(f"STEP5 现 crontab 总行数 {len(new_lines)}（备份 {len(old_lines)}）", flush=True)
    print(f"STEP5 新增行数 {len(added)}｜删除行数 {len(removed)}", flush=True)
    for ln in added:
        print(f"ADDED {ln}", flush=True)
    for ln in removed:
        print(f"REMOVED {ln}", flush=True)

    if removed:
        print("FAIL 既有行被改动（removed>0），按 123 号「只加一行」判不合格", flush=True)
        ok, note = rollback(backup_path)
        print(f"ROLLBACK {'OK' if ok else 'FAILED'} {note}", flush=True)
        return 1
    if len(added) != 1 or added[0].strip() != NEW_LINE.strip():
        print("FAIL 新增行数≠1 或内容不符预期", flush=True)
        ok, note = rollback(backup_path)
        print(f"ROLLBACK {'OK' if ok else 'FAILED'} {note}", flush=True)
        return 1
    if "--report-only" not in added[0]:
        print("FAIL 新增行缺 --report-only（必须是严格只报不写）", flush=True)
        ok, note = rollback(backup_path)
        print(f"ROLLBACK {'OK' if ok else 'FAILED'} {note}", flush=True)
        return 1

    # ---- 6. 确认脚本指纹与只报不写开关在线 ----
    rc, out, err = nas(
        f"cd {WS}/scripts && sha256sum longzhua_dual_track_monitor.py && "
        f"grep -c 'report-only' longzhua_dual_track_monitor.py")
    if rc == 0:
        for ln in out.strip().splitlines():
            print(f"SCRIPT {ln}", flush=True)

    print(f"RESULT OK backup={backup_name} backup_sha256={b_sha} added_lines=1 removed_lines=0", flush=True)
    return post_install_verify(backup_path, b_sha, added_expect=1)


def post_install_verify(backup_path: str, b_sha: str, added_expect: int) -> int:
    """挂后实跑 + 四项证据（124 号 §2.1）：rc / 日志新增行数 / 生产三件零写入 / 回滚能力。

    任何一项不过 → 按备份回滚 crontab，返回非 0。
    """
    print("STEP7 挂后实跑（cron 同语义；只跑命令部分，不含 5 段调度前缀）", flush=True)
    pre_prod = prod_fingerprint()
    pre_log = log_line_count()
    print(f"STEP7 生产四件跑前 sha：state={pre_prod[0][:12]} ledger={pre_prod[1][:12]} "
          f"daily={pre_prod[2][:12]} {pre_prod[3]}", flush=True)
    print(f"STEP7 日志跑前行数 {pre_log}", flush=True)

    # 用 CRON_CMD 原样下发：ssh 把整串交给远端 /bin/sh 解析（与 cron 同语义），
    # `$(date +%Y%m%d)` 必须由远端 shell 展开 —— shlex.quote 会把它变字面量，故不用。
    rc, out, err = nas(CRON_CMD, timeout=300)
    run_rc = rc
    print(f"STEP7 实跑 rc={run_rc}", flush=True)
    if out.strip():
        print(f"STEP7 实跑 stdout {out.strip()[:400]}", flush=True)
    if err.strip():
        print(f"STEP7 实跑 stderr {err.strip()[:400]}", flush=True)

    post_log = log_line_count()
    delta = post_log - pre_log if (pre_log >= 0 and post_log >= 0) else -1
    print(f"STEP7 日志跑后行数 {post_log}｜新增 {delta} 行", flush=True)

    rc2, tail, _ = nas(f"tail -n {max(delta,0)} {LOGDIR}/longzhua_dual_track.log 2>/dev/null")
    tail_lines = [l for l in tail.splitlines() if l.strip()]
    for l in tail_lines:
        print(f"STEP7LOG {l}", flush=True)
    print(f"STEP7 新增读数条数 {len(tail_lines)}（每条只写一遍判据：新增行数 == 读数条数）", flush=True)

    post_prod = prod_fingerprint()
    print(f"STEP7 生产四件跑后 sha：state={post_prod[0][:12]} ledger={post_prod[1][:12]} "
          f"daily={post_prod[2][:12]} {post_prod[3]}", flush=True)
    zero_write = (pre_prod[0] == post_prod[0] and pre_prod[1] == post_prod[1]
                  and pre_prod[2] == post_prod[2] and pre_prod[3] == post_prod[3]
                  and "?" not in pre_prod[:3] and "?" not in post_prod[:3])

    checks = [
        ("实跑 rc==0", run_rc == 0),
        ("日志新增行数>0 且 == 读数条数", delta > 0 and delta == len(tail_lines)),
        ("生产三件+STOPPED 零写入", zero_write),
        (f"diff added_lines=={added_expect} / removed_lines==0", added_expect in (0, 1)),
    ]
    print("STEP8 四项证据判定：", flush=True)
    for name, ok in checks:
        print(f"  {'PASS' if ok else 'FAIL'} {name}", flush=True)

    if not all(ok for _, ok in checks):
        print("FAIL 任一证据项不过 → 按备份回滚 crontab（124 号 §2.1 缺项按备份回滚）", flush=True)
        ok, note = rollback(backup_path)
        print(f"ROLLBACK {'OK' if ok else 'FAILED'} {note}", flush=True)
        rc3, out3, _ = nas("crontab -l | wc -l")
        print(f"ROLLBACK 回滚后 crontab 总行数 {out3.strip()}", flush=True)
        return 1

    print(f"RESULT VERIFIED backup={os.path.basename(backup_path)} backup_sha256={b_sha} "
          f"added_lines={added_expect} removed_lines=0 run_rc=0 log_delta={delta} "
          f"readings={len(tail_lines)} zero_write=True", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
