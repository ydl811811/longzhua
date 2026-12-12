#!/bin/bash
# 每日台账规范 lint（schema v1 + 受控词表）—— 08:40 触发
# 退出码语义：ERROR 才失败；历史存量 WARN 属已知数据缺口，只提示不阻断（不套 --strict）
cd /home/yu/.hermes/scripts || exit 1
echo "=== 台账规范 lint $(date '+%F %T') ==="
# ⚠ 解释器必须显式解析（2026-12-10 修）：cron 跑 .sh 时 PATH 上第一个 python3 是
# hermes 自带 tools python（无 PyYAML），且 cron 会剥离 PYTHONPATH →
# 模块级 `import yaml` 直接炸 ModuleNotFoundError。_pyyaml_bin 运行时探测可用解释器。
PY="$("$HOME/.hermes/scripts/_pyyaml_bin")" || exit 1
"$PY" ledger_lint.py
rc=$?
echo "lint exit=$rc（0 = 无 ERROR；存量 WARN 为历史数据缺口，需人工补数据，不自动阻断）"
exit $rc
