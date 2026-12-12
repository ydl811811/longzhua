#!/bin/bash
# A2A 上下文看门狗 cron 入口（天时《会话与上下文管理规程 v1.1》§二）
# 静默 = 全部正常；有输出 = 需要轮转的 context 列表
exec /usr/bin/env python3 /home/yu/.hermes/scripts/a2a_ctx_watchdog.py --quiet
