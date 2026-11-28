#!/usr/bin/env bash
# L2 周度选股（周日 20:00）：读最新 L3/L3b 的主线板块，只在这些板块里选票。
# 没有 L2_SECTORS 标记时自动退回全市场扫描（脚本内部处理）。
set -o pipefail
exec python3 "$HOME/.hermes/scripts/sector_weekly_screen.py" --from-l3 "$@"
