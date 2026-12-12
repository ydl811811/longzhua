#!/usr/bin/env bash
# 候选池移出治理 cron 包装脚本。
# cronjob_manage 的 script 字段不接受参数，所以用包装脚本传 --apply。
# 实际逻辑在 ~/.hermes/scripts/pool_prune.py。
#
# ⚠ 解释器必须显式解析（2026-12-10 修）：cron 跑 .sh 时 PATH 上第一个 python3 是
# hermes 自带 tools python（无 PyYAML），且 cron 会剥离 PYTHONPATH →
# 模块级 `import yaml` 直接炸 ModuleNotFoundError。_pyyaml_bin 运行时探测可用解释器。
set -o pipefail
PY="$("$HOME/.hermes/scripts/_pyyaml_bin")" || exit 1
exec "$PY" "$HOME/.hermes/scripts/pool_prune.py" --apply "$@"
