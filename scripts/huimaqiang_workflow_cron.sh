#!/usr/bin/env bash
# 回马枪每日工作流 cron 包装：交易日 19:00 跑，API 直扫 + 重建池 + 替换主候选池 TOP5。
#
# 关键设计：
# - --source api：不依赖 19:30 的日更下载，扫完即用
# - --date auto：自动探测接口最新交易日（收盘后到数据发布有延迟，19:00 当日数据可能未出）
# - 数据未发布时脚本 exit 2，本 wrapper 不写池、不推送
# - 每次运行留日志，便于事后审计
set -uo pipefail
cd /home/yu/.hermes || exit 1

LOG_DIR="/home/yu/.hermes/logs"
STAMP=$(date +%Y%m%d_%H%M%S)
LOG="$LOG_DIR/huimaqiang_workflow_${STAMP}.log"

echo "=== 回马枪工作流 cron 开始 $(date '+%F %T') ===" | tee "$LOG"

# ⚠ 解释器必须显式探测（2026-12-10 实测）：cron 跑 .sh 时 PATH 上第一个 python3 命中
# hermes 自带 tools python（无 PyYAML），且 cron 会剥离 PYTHONPATH → import yaml 必炸。
PY="$("$HOME/.hermes/scripts/_pyyaml_bin")" || { echo "找不到带 PyYAML 的 python3" | tee -a "$LOG"; exit 1; }
echo "解释器: $PY" | tee -a "$LOG"

"$PY" scripts/huimaqiang_workflow.py --date auto --source api --apply 2>&1 | tee -a "$LOG"
RC=${PIPESTATUS[0]}

if [ "$RC" -eq 2 ]; then
    echo "=== 当日数据未发布，本轮不写池、不推送 ===" | tee -a "$LOG"
    exit 0
elif [ "$RC" -ne 0 ]; then
    echo "=== 失败 rc=$RC，见 $LOG ===" | tee -a "$LOG"
    exit "$RC"
fi

echo "=== 完成 $(date '+%F %T') 日志 $LOG ===" | tee -a "$LOG"
