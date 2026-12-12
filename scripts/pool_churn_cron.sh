#!/bin/bash
# 候选池每日换血清单 —— cron 包装脚本
# cronjob_manage 的 script 字段不接受参数，所以用包装脚本带 --apply 之外的默认行为。
# pool_churn.py 只出清单、不改台账（skill §7 决策权在老大），所以这里直接跑默认模式。
set -e
# ⚠ 解释器必须显式解析（2026-12-10 修）：cron 跑 .sh 时 PATH 上第一个 python3 是
# hermes 自带 tools python（无 PyYAML），且 cron 会剥离 PYTHONPATH →
# 模块级 `import yaml` 直接炸 ModuleNotFoundError。_pyyaml_bin 运行时探测可用解释器。
PY="$("$HOME/.hermes/scripts/_pyyaml_bin")" || exit 1
exec "$PY" "$HOME/.hermes/scripts/pool_churn.py" "$@"
