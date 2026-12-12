#!/usr/bin/env bash
# L2 周度选股（周日 20:00）：读最新 L3/L3b 的主线板块，只在这些板块里选票。
# 没有 L2_SECTORS 标记时自动退回全市场扫描（脚本内部处理）。
set -o pipefail
# ⚠ 解释器必须显式解析（2026-12-10 修）：cron 跑 .sh 时 PATH 上第一个 python3 是
# hermes 自带 tools python（无 PyYAML），且 cron 会剥离 PYTHONPATH →
# sector_weekly_screen.py 里的 import yaml 全部在 try/except 内，**不报错但静默降级**：
# load_etf_map() 返回空 → 「可交易标的」表整列无 ETF；读候选池的 existing 集合失败 →
# pending 不去重。_pyyaml_bin 运行时探测可用解释器。
PY="$("$HOME/.hermes/scripts/_pyyaml_bin")" || exit 1
exec "$PY" "$HOME/.hermes/scripts/sector_weekly_screen.py" --from-l3 "$@"
