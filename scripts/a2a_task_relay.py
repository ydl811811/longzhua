#!/usr/bin/env python3
"""A2A 任务巡检 relay：把对端（天时/灵爪）派来的任务捞出来，投递到主会话。

背景（2026-12-16）：
  A2A 入站走 gateway RPC session:create/session:submit，落到独立的 source=a2a 会话
  （session_key=agent:main:a2a:dm:<ctx>），与主会话（agent:main:feishu:dm:<chat>）
  在 gateway 层完全隔离 —— 所以天时/灵爪派的任务，老大在飞书看不见，龙爪主会话也感知不到。

本脚本只做一件事：把「已投递过」之外的新 inbound 任务，格式化成可读文本输出到 stdout，
由 cron (no_agent + deliver:origin) 原样投递到飞书主会话。
stdout 为空 = 没有新任务 = 静默（预期行为，不是故障）。

口径：
  - inbound 任务以 audit 的 task_id 为准，ctx-*.jsonl 里 role=user 行取完整正文。
  - 已投递记录落在 state 文件 ~/.hermes/state/a2a_relay_state.json（按 task_id 去重）。
  - 只投递 inbound；outbound 是我方回执，不重复推给老大。
  - 正文截断到 --max-chars（默认 600），保留头尾，避免刷屏。

用法：
  a2a_task_relay.py            # 输出新任务（stdout）
  a2a_task_relay.py --status   # 只打印状态统计，不输出任务
  a2a_task_relay.py --ack <task_id>   # 手动标记已投递
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import sys

HOME = os.path.expanduser("~")
HERMES = os.path.join(HOME, ".hermes")
AUDIT = os.path.join(HERMES, "a2a_audit.jsonl")
CTX_DIR = os.path.join(HERMES, "a2a_conversations")
STATE = os.path.join(HERMES, "state", "a2a_relay_state.json")
INBOX = os.path.join(HERMES, "inbox", "a2a_tasks.jsonl")

MAX_BODY = 600


def load_state() -> dict:
    try:
        with open(STATE) as f:
            d = json.load(f)
        if isinstance(d, dict):
            d.setdefault("delivered", {})
            return d
    except Exception:
        pass
    return {"delivered": {}}


def save_state(st: dict) -> None:
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    tmp = STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE)


def read_audit() -> list[dict]:
    rows = []
    try:
        with open(AUDIT) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except Exception:
                    continue
    except FileNotFoundError:
        pass
    return rows


def ctx_reply_after(ctx_id: str, after_ts: float) -> bool:
    """该 ctx 里是否已有 ts > after_ts 的 role=agent 回复。

    回执的 outbound 任务号由平台另行生成，未必等于 inbound 的 task_id
    （实测 a2a_call 回复落新 task 号），所以「已回执」不能只看审计的
    outbound task_id 集合——否则明明回了也显示未回执。ctx 文件是权威回程记录。
    """
    if not ctx_id:
        return False
    path = os.path.join(CTX_DIR, ctx_id + ".jsonl")
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                if d.get("role") != "agent":
                    continue
                if float(d.get("ts") or 0) > float(after_ts or 0):
                    return True
    except Exception:
        return False
    return False


def ctx_body_for_task(task_id: str, peer: str) -> tuple[str, str]:
    """在 ctx-*.jsonl 里找 role=user 且 task_id 匹配的行，返回 (正文, ctx_id)。

    context_id 不在 role=user 行上（那是审计头字段），所以先扫文件首行取，
    再按 task_id 找正文。
    """
    try:
        names = sorted(os.listdir(CTX_DIR))
    except FileNotFoundError:
        return ("", "")
    for name in names:
        if not name.endswith(".jsonl"):
            continue
        path = os.path.join(CTX_DIR, name)
        ctx = name[:-6]
        found = ""
        try:
            with open(path) as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        d = json.loads(line)
                    except Exception:
                        continue
                    if not ctx and d.get("context_id"):
                        ctx = str(d["context_id"])
                    if d.get("role") != "user":
                        continue
                    if str(d.get("task_id") or "") != task_id:
                        continue
                    found = str(d.get("text") or "")
            if found:
                return found, ctx
        except Exception:
            continue
    return ("", "")


def truncate(text: str, limit: int = MAX_BODY) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    head = text[: limit - 120]
    tail = text[-100:]
    return f"{head}\n…（中间省略 {len(text) - limit + 20} 字）…\n{tail}"


def append_inbox(rec: dict) -> None:
    os.makedirs(os.path.dirname(INBOX), exist_ok=True)
    with open(INBOX, "a") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--ack", default="")
    ap.add_argument("--max-chars", type=int, default=MAX_BODY)
    args = ap.parse_args()

    st = load_state()
    if args.ack:
        st["delivered"][args.ack] = datetime.datetime.now().isoformat()
        save_state(st)
        print(f"ACKED {args.ack}")
        return 0

    rows = read_audit()
    inbound = [r for r in rows if r.get("direction") == "inbound" and r.get("task_id")]
    outbound = {r.get("task_id") for r in rows if r.get("direction") == "outbound"}

    if args.status:
        print(f"审计总行 {len(rows)}｜inbound {len(inbound)}｜已投递 {len(st['delivered'])}")
        peers = {}
        for r in inbound:
            peers[r.get("peer", "?")] = peers.get(r.get("peer", "?"), 0) + 1
        print(f"按 peer: {peers}")
        pend = [r for r in inbound if r.get("task_id") not in st["delivered"]]
        print(f"待投递 {len(pend)}")
        for r in pend[-10:]:
            print(f"  {datetime.datetime.fromtimestamp(r['ts']).strftime('%m-%d %H:%M:%S')} "
                  f"{r.get('peer')} {r.get('task_id')}")
        return 0

    pending = [r for r in inbound if r.get("task_id") not in st["delivered"]]
    pending.sort(key=lambda r: r.get("ts", 0))

    if not pending:
        return 0  # 静默：无新任务

    # 首日基线：state 里没有 baseline 标记时，只记录不推送。
    # 否则历史积压（首次接入可能有几百条）会一次性刷屏。
    if not st.get("baseline_done"):
        for r in pending:
            st["delivered"][str(r["task_id"])] = datetime.datetime.fromtimestamp(
                r.get("ts", 0)).strftime("%Y-%m-%d %H:%M:%S")
        st["baseline_done"] = datetime.datetime.now().isoformat()
        st["baseline_count"] = len(pending)
        save_state(st)
        if os.environ.get("A2A_RELAY_VERBOSE"):
            print(f"[baseline] 已建立基线，记录 {len(pending)} 条历史任务，不推送。"
                  f"下次起只推新任务。", file=sys.stderr)
        return 0

    out_lines = []
    for r in pending:
        tid = str(r["task_id"])
        peer = r.get("peer", "?")
        ts = r.get("ts", 0)
        when = datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
        body, ctx = ctx_body_for_task(tid, peer)
        if not body:
            body = str(r.get("summary") or "")
        replied = (tid in outbound) or ctx_reply_after(ctx, r.get("ts", 0))
        out_lines.append(
            f"📨 A2A 新任务（{peer}）｜{when}\n"
            f"task_id: {tid}\n"
            f"context: {ctx}\n"
            f"状态: {'已回执' if replied else '⚠️未回执'}\n"
            f"{truncate(body, args.max_chars)}"
        )
        st["delivered"][tid] = when
        append_inbox({
            "ts": ts,
            "delivered_at": datetime.datetime.now().isoformat(),
            "peer": peer,
            "task_id": tid,
            "context_id": ctx,
            "replied": replied,
            "body": body,
        })

    save_state(st)
    print("\n\n---\n\n".join(out_lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
