#!/bin/bash
# honk 回滚脚本：从 beta8 退回 beta6
# 用法：bash /home/yu/.hermes/scripts/honk_rollback_beta6.sh
set -u

TS="$(date +%Y%m%d-%H%M%S)"
echo "=========================================="
echo "honk 回滚 beta8 -> beta6  开始 $(date '+%F %T')"
echo "=========================================="

SSH="ssh -o IdentityAgent=none -o ConnectTimeout=10 -i /home/yu/.ssh/id_ed25519_router_hermes root@192.168.31.50"

echo
echo "--- [1] 当前版本 ---"
$SSH 'honk-core --version 2>&1 | head -1'
$SSH 'apk list --installed 2>/dev/null | grep -E "^honk-"'

echo
echo "--- [2] 停服务 ---"
$SSH '/etc/init.d/honk stop 2>&1 | tail -2'
sleep 3
$SSH 'ps w | grep "[h]onk-core" | wc -l | sed "s/^/  剩余进程数: /"'

echo
echo "--- [3] 降级安装 ---"
$SSH "apk add honk=0.1.0_beta6-r2 2>&1 | tail -10"

echo
echo "--- [4] 还原 config.dae ---"
LATEST_BAK="$($SSH 'ls -t /etc/honk/config.dae.bak.pre_beta8_* 2>/dev/null | head -1')"
if [ -n "$LATEST_BAK" ]; then
  $SSH "cp -a '$LATEST_BAK' /etc/honk/config.dae && echo '  ✅ 已从 $LATEST_BAK 还原'"
else
  echo "  ⚠️ 找不到 pre_beta8 备份，保持现状"
fi

echo
echo "--- [5] 启动 ---"
$SSH '/etc/init.d/honk start 2>&1 | tail -2'
sleep 8

echo
echo "--- [6] 验收 ---"
$SSH 'honk-core --version 2>&1 | head -1'
$SSH 'apk list --installed 2>/dev/null | grep -E "^honk-"'
$SSH 'ps w | grep "[h]onk-core" | head -2'
echo "  WireGuard 命中: $($SSH 'strings /usr/bin/honk-core 2>/dev/null | grep -ic wireguard') (beta6 应为 0)"

echo
echo "--- [7] db 还原（如需要）---"
echo "  备份目录列表："
$SSH 'ls -dt /etc/honk/backup_pre_beta8_* 2>/dev/null | head -3'
echo "  旧库备份（换库时留的）："
$SSH 'ls -la /etc/honk/state/honk.db.bak.* 2>/dev/null | head -3'
echo "  如需手动还原 db："
echo "    /etc/init.d/honk stop"
echo "    rm -f /etc/honk/state/honk.db /etc/honk/state/honk.db-wal /etc/honk/state/honk.db-shm"
echo "    cp -a /etc/honk/backup_pre_beta8_<ts>/honk.db* /etc/honk/state/"
echo "    chown root:root /etc/honk/state/honk.db; chmod 600 /etc/honk/state/honk.db; chmod 700 /etc/honk/state"
echo "    /etc/init.d/honk start"

echo
echo "--- [8] 出口 IP ---"
sleep 5
echo "  出口: $(timeout 25 curl -s https://ipinfo.io/ip 2>/dev/null) / $(timeout 25 curl -s https://ipinfo.io/country 2>/dev/null)"
echo "  基线: 45.207.157.252 / HK"

echo
echo "=========================================="
echo "回滚结束 $(date '+%F %T')"
echo "=========================================="
