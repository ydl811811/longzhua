#!/usr/bin/env bash
# L2 选股 · 日更版（交易日 15:30）：板块按当日涨幅自选 + 个股按当日结构选。
# 与周日的 sector_weekly_l3.sh（L3 主线板块口径）**并存不覆盖** ——
# 2026-12-10 起两版落盘文件名带 _auto / _l3 后缀，各自独立。
# 换血清单（pool_churn.py，15:40）优先读 _auto 版。
set -o pipefail
# ⚠ 解释器必须显式解析（2026-12-10 修）：cron 跑 .sh 时 PATH 上第一个 python3 是
# hermes 自带 tools python（无 PyYAML），且 cron 会剥离 PYTHONPATH →
# sector_weekly_screen.py 里的 import yaml 全部在 try/except 内，**不报错但静默降级**：
# load_etf_map() 返回空 → 「可交易标的」表整列无 ETF；读候选池的 existing 集合失败 →
# pending 不去重。_pyyaml_bin 运行时探测可用解释器。
PY="$("$HOME/.hermes/scripts/_pyyaml_bin")" || exit 1
exec "$PY" "$HOME/.hermes/scripts/sector_weekly_screen.py" "$@"
