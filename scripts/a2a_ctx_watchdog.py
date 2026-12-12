#!/usr/bin/env python3
"""A2A 上下文看门狗 —— 按天时《会话与上下文管理规程 v1.1》+《补充裁定第 1 号》实现。

判定口径：
  - 「当前上下文」= gateway_routing.entry_json.last_prompt_tokens
  - token 按 context_id 聚合（固定 context_id 可能对应多个 session 行）
  - 「轮转」在 context 层：换 context_id，不是换 session 行

  v1.1 §二/§三 + 补充裁定第 1 号 §二/§三（2026-12-09 02:20 生效）：
  - 20 轮红线只对【串行（固定/命名 context）】生效；
  - 【一次性 context】（ctx-<16位hex>，系统随机生成）不设轮次阈值、不告警：
      token 超 100K 也只标「任务结束即删」，不提示轮转（补充裁定 §二存量处置）。
  - 告警只针对串行 context：token > 100,000 或 对话 > 20 轮 → ROTATE。

分类口径（龙爪实现口径，非裁定原话——裁定未给技术判据，据此请主控复核）：
  - context_id 匹配 ^ctx-[0-9a-f]{16}$ → 一次性（one_shot）；
  - 其余（人为语义命名，如 ctx-tianshi-longzhua-main）→ 串行（serial）。

输出：
  - 终端表格
  - ~/.hermes/state/a2a_ctx_status.json（供交付取数）
退出码：
  0 = 无【串行】context 需轮转；1 = 有串行 context 需轮转（cron 据此决定是否告警）

不自动切换 context —— 规程明确要求「主动提示轮转（不自动切换）」。
"""

import json
import os
import re
import sqlite3
import sys
import time
from collections import defaultdict

DB = os.path.expanduser('~/.hermes/state.db')
OUT = os.path.expanduser('~/.hermes/state/a2a_ctx_status.json')
THRESHOLD = 100_000       # v1.1 §二：当前上下文超 10 万 token
MAX_TURNS = 20            # v1.1 §二：串行 context 同一 context 连续超 20 轮
PREFIX = 'agent:main:a2a:%'
ONE_SHOT_RE = re.compile(r'^ctx-[0-9a-f]{16}$')  # 补充裁定：一次性 context ID 形态


def ctx_kind(context_id):
    """补充裁定 §二：返回 'one_shot'（一次性/随机）或 'serial'（串行/命名固定）。"""
    return 'one_shot' if ONE_SHOT_RE.match(context_id) else 'serial'


def load():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    try:
        # 每个 context 的会话代数与轮次（按 context_id 聚合）
        gens = defaultdict(list)
        for r in conn.execute(
            "select session_key, id, message_count, api_call_count, last_activity_at "
            "from sessions where session_key like ?", (PREFIX,)
        ):
            gens[r['session_key']].append(dict(r))

        # 当前上下文尺寸 —— 取自路由条目
        routing = {}
        for r in conn.execute(
            "select session_key, entry_json from gateway_routing where session_key like ?",
            (PREFIX,)
        ):
            try:
                d = json.loads(r['entry_json'])
            except Exception:
                continue
            routing[r['session_key']] = {
                'session_id': d.get('session_id'),
                'last_prompt_tokens': int(d.get('last_prompt_tokens') or 0),
                'updated_at': d.get('updated_at'),
            }
    finally:
        conn.close()

    ctxs = []
    for key in sorted(set(gens) | set(routing)):
        rows = sorted(gens.get(key, []), key=lambda x: x['last_activity_at'] or 0)
        latest = rows[-1] if rows else {}
        rt = routing.get(key, {})
        tokens = rt.get('last_prompt_tokens', 0)
        calls = latest.get('api_call_count') or 0
        msgs = latest.get('message_count') or 0
        # v1.1 的「轮」= 对话轮次（一问一答），不是 LLM 调用次数：
        # api_call_count 含工具循环，一轮对话常触发 2~5 次调用，直接比会全员误报。
        turns = max(1, msgs // 2) if msgs else 0

        cid = key.split(':', 4)[-1]
        kind = ctx_kind(cid)
        reasons = []      # 告警原因：只对串行 context 填充
        disposition = ''  # 非告警处置提示（一次性 context 用）

        if kind == 'serial':
            # 补充裁定 §三：串行 token>100K 或 轮次>20 → 告警、提示轮转
            if tokens > THRESHOLD:
                reasons.append(f'上下文 {tokens:,} > {THRESHOLD:,}')
            if turns > MAX_TURNS:
                reasons.append(f'对话 {turns} 轮 > {MAX_TURNS}')
        else:
            # 补充裁定 §二存量处置：一次性超 100K → 任务结束后删除，不告警、不提示轮转
            if tokens > THRESHOLD:
                disposition = f'一次性超 {THRESHOLD:,}，任务结束即删（不告警）'

        ctxs.append({
            'context_id': cid,
            'kind': kind,
            'session_key': key,
            'session_id': rt.get('session_id') or latest.get('id'),
            'generations': len(rows),
            'generation_ids': [r['id'] for r in rows],
            'last_prompt_tokens': tokens,
            'turns': turns,
            'api_calls': calls,
            'messages': msgs,
            'last_activity': latest.get('last_activity_at'),
            'status': 'ROTATE' if reasons else 'OK',
            'reasons': reasons,
            'disposition': disposition,
            'has_routing': bool(rt),
        })
    ctxs.sort(key=lambda c: c['last_prompt_tokens'], reverse=True)
    return ctxs


def main():
    quiet = '--quiet' in sys.argv[1:]
    ctxs = load()
    over = [c for c in ctxs if c['status'] == 'ROTATE']  # 只含串行
    serials = [c for c in ctxs if c['kind'] == 'serial']
    oneshots = [c for c in ctxs if c['kind'] == 'one_shot']
    oneshot_over = [c for c in oneshots if c['last_prompt_tokens'] > THRESHOLD]
    payload = {
        'generated_at': time.strftime('%Y-%m-%dT%H:%M:%S%z'),
        'threshold': THRESHOLD,
        'max_turns': MAX_TURNS,
        'context_count': len(ctxs),
        'serial_count': len(serials),
        'oneshot_count': len(oneshots),
        'rotate_count': len(over),
        'oneshot_over_threshold': len(oneshot_over),
        'contexts': ctxs,
    }
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, 'w', encoding='utf-8') as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    # --quiet：只在有【串行】context 超阈值时输出（供 cron no_agent 用，静默即正常）
    # 一次性 context 一律不告警（补充裁定 §二/§三），即使 token/轮次超阈值。
    # 注意：quiet 模式始终退出 0 —— cron 用 stdout 是否为空判断告警，非零退出会被当成任务失败
    if quiet:
        if not over:
            return 0
        print(f'A2A 串行 context 需轮转 {len(over)} 个（阈值 {THRESHOLD:,} tokens / {MAX_TURNS} 轮）：')
        for c in over:
            print(f'  {c["context_id"]}  上下文 {c["last_prompt_tokens"]:,}  对话 {c["turns"]} 轮  代数 {c["generations"]}')
            for r in c['reasons']:
                print(f'    - {r}')
        return 0

    print(f'A2A 上下文看门狗  {payload["generated_at"]}  （v1.1+补充裁定第1号）')
    print(f'context {len(ctxs)}：串行 {len(serials)} / 一次性 {len(oneshots)}   '
          f'串行需轮转 {len(over)}   一次性超100K(不告警) {len(oneshot_over)}')
    print(f'告警阈值：串行 {THRESHOLD:,} tokens / {MAX_TURNS} 轮；一次性不告警')
    print()
    if not ctxs:
        print('  无 A2A context')
        return 0

    print(f'{"context_id":<40} {"类型":<9} {"代数":>4} {"消息":>5} {"对话轮":>6} {"当前上下文":>12}  状态')
    print('-' * 100)
    for c in ctxs[:18]:
        cid = c['context_id']
        if len(cid) > 40:
            cid = cid[:37] + '...'
        print(f'{cid:<40} {c["kind"]:<9} {c["generations"]:>4} {c["messages"]:>5} {c["turns"]:>6} '
              f'{c["last_prompt_tokens"]:>12,}  {c["status"]}')
    if len(ctxs) > 18:
        print(f'  ... 其余 {len(ctxs)-18} 个见 {OUT}')

    if over:
        print()
        print('需要轮转（仅串行）：')
        for c in over:
            print(f'  {c["context_id"]}')
            for r in c['reasons']:
                print(f'    - {r}')
        print()
        print('→ 本轮交付回执必须写 ROTATE: yes（附原因与切换前后 ID），并在新 context 继续。')

    if oneshot_over:
        print()
        print(f'一次性 context 超 {THRESHOLD:,}（不告警、不提示轮转；任务结束即删）共 {len(oneshot_over)} 个：')
        for c in oneshot_over:
            print(f'  {c["context_id"]}  上下文 {c["last_prompt_tokens"]:,}  对话 {c["turns"]} 轮')

    if not over:
        print('\n串行 context 全部在阈值内。')
    return 1 if over else 0


if __name__ == '__main__':
    sys.exit(main())
