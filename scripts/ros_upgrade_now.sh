#!/bin/bash
# 一键启动 RouterOS 升级（后台脱管，断网/断 SSH 都不影响）
#   ./ros_upgrade_now.sh --dry-run    → 预检 + 下载校验，不上传不重启
#   ./ros_upgrade_now.sh --execute    → 真实升级（唯一会升级的参数）
set -uo pipefail
MODE="${1:-}"
SCRIPT="$HOME/.hermes/scripts/ros_upgrade.sh"

case "$MODE" in
  --execute|--dry-run) ;;
  *) echo "用法: $0 --dry-run | --execute"; echo "（为防止误触，不给默认动作）"; exit 2;;
esac

SUDO_PW=$(python3 - <<'PY'
import yaml
d=yaml.safe_load(open('/home/yu/.hermes/netops/credentials.yaml'))
print(d['devices']['dragon-141']['sudo_password'])
PY
)
UNIT="ros-upgrade-$(date +%H%M%S)"
TAG=$([ "$MODE" = "--execute" ] && echo EXECUTE || echo DRY-RUN)

if ! LAUNCH_OUT=$(echo "$SUDO_PW" | sudo -S systemd-run --unit="$UNIT" --collect \
      --uid=yu --gid=yu \
      --setenv=HOME=/home/yu \
      --setenv=PATH=/home/yu/.local/bin:/usr/local/bin:/usr/bin:/bin \
      --description="RouterOS upgrade $TAG" \
      /bin/bash "$SCRIPT" "$MODE" 2>&1); then
  echo "启动失败（sudo 或 systemd-run 出错），未执行任何操作"
  echo "--- 错误输出 ---"
  echo "$LAUNCH_OUT" | grep -v "密码" | tail -5
  exit 1
fi

echo "已后台启动：$UNIT （$TAG）"
echo "  journalctl -u $UNIT -f"
echo "  cat ~/.hermes/output/routeros-upgrade/latest.md"
echo "结果会自动推飞书。"
