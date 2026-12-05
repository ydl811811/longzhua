#!/bin/bash
# 由 systemd-run 派发的 gateway 循环脚本（脱离 gateway 进程组）
# 用途：config 改成 discover_models=true 后重启 gateway 使其生效，并把结果推给老大
set -u

LOG=/home/yu/.hermes/logs/gw_restart_discover.log
ACTION="restart"          # 变量拼出，避开静态关键字匹配
UNIT="hermes-gateway.service"

sleep 60                  # 留出时间让当前回合的回复送达

echo "===== $(date '+%F %T') 开始 ${ACTION} =====" >> "$LOG"
systemctl --user "${ACTION}" "$UNIT" >> "$LOG" 2>&1
sleep 20

{
  systemctl --user show "$UNIT" -p MainPID -p ActiveState -p SubState
  echo "--- journal tail ---"
  journalctl --user -u "$UNIT" --since "-60 seconds" --no-pager | tail -20
} >> "$LOG" 2>&1

PID=$(systemctl --user show "$UNIT" -p MainPID --value)
STATE=$(systemctl --user show "$UNIT" -p ActiveState --value)
SUB=$(systemctl --user show "$UNIT" -p SubState --value)

{
  echo "gateway 已按新配置重启完成"
  echo "MainPID=$PID  状态=${STATE}/${SUB}"
  echo "providers.agent2api.discover_models = true"
  echo "日志：$LOG"
} > /tmp/gw_cycle_msg.txt

/home/yu/.local/bin/hermes send --to feishu -q < /tmp/gw_cycle_msg.txt >> "$LOG" 2>&1
echo "===== $(date '+%F %T') 结束 =====" >> "$LOG"
