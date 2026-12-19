#!/usr/bin/env bash
# L3 主线产出校验的 cron 入口（2026-12-15）
#
# 为什么包一层：cron 的 no_agent 模式是「空 stdout = 静默不推送」，
# 而 l3_report_check.py 默认会把「校验通过」也打出来 → 每次都推一条噪音给老大。
# 这里加 --quiet，让它只在**真有问题**时才有输出（且退出码非 0 → cron 额外告警）。
#
# 同时用绝对解释器路径 /usr/bin/python3 —— cron worker 的 PATH 上第一个 python3
# 可能是 hermes 自带的（缺 yaml 模块），这坑踩过。
set -uo pipefail
# --weeks 1 = 只查最近一个周五（cron 在周五 18:00 跑时就是**当天**那次 L3）。
#   历史遗留问题（更早的周五）不要在每周例行里反复推 —— 那是旧账，
#   需要时手动跑 `l3_report_check.py --weeks 4` 复盘。
exec /usr/bin/python3 /home/yu/.hermes/scripts/l3_report_check.py --quiet --weeks 1
