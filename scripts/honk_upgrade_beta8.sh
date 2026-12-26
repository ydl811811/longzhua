#!/bin/bash
# honk beta6 -> beta8 升级脚本（3:00 窗口执行）
# 只升 honk 一个包，不跑 apk upgrade。
# 幂等：已升级则跳过。
set -u

TS="$(date +%Y%m%d-%H%M%S)"
LOG="/tmp/honk_upgrade_${TS}.log"
exec > >(tee -a "$LOG") 2>&1

echo "=========================================="
echo "honk 升级脚本  开始 $(date '+%F %T')"
echo "日志: $LOG"
echo "=========================================="

SSH="ssh -o IdentityAgent=none -o ConnectTimeout=10 -i /home/yu/.ssh/id_ed25519_router_hermes root@192.168.31.50"

echo
echo "--- [0] 当前状态 ---"
$SSH 'honk-core --version 2>&1 | head -1'
$SSH 'apk list --installed 2>/dev/null | grep -E "^honk-"'

VER="$($SSH 'honk-core --version 2>&1 | head -1')"
if echo "$VER" | grep -q "beta.8"; then
  echo ">>> 已经是 beta.8，跳过升级，只做验收"
  UPGRADED=0
else
  UPGRADED=1
fi

if [ "$UPGRADED" = "1" ]; then
  echo
  echo "--- [1] 备份 ---"
  $SSH "cp -a /etc/honk/config.dae /etc/honk/config.dae.bak.pre_beta8_${TS} && echo '  ✅ config.dae 备份完成'"
  $SSH "mkdir -p /etc/honk/backup_pre_beta8_${TS} && cp -a /etc/honk/state/honk.db /etc/honk/state/honk.db-wal /etc/honk/state/honk.db-shm /etc/honk/backup_pre_beta8_${TS}/ 2>/dev/null; ls -la /etc/honk/backup_pre_beta8_${TS}/"
  $SSH "honk-core config export --data-dir /etc/honk --out /tmp/act_before.dae 2>&1 | tail -1; md5sum /tmp/act_before.dae"
  echo "  备份目录: /etc/honk/backup_pre_beta8_${TS}/"

  echo
  echo "--- [2] 停止 honk ---"
  $SSH '/etc/init.d/honk stop 2>&1 | tail -2'
  sleep 3
  $SSH 'ps w | grep "[h]onk-core" | wc -l | sed "s/^/  剩余 honk-core 进程数: /"'

  echo
  echo "--- [3] 升级（只升 honk）---"
  $SSH "apk add honk 2>&1 | tail -12"

  echo
  echo "--- [4] 恢复 config.dae（apk 可能用空白模板覆盖）---"
  $SSH "if [ -f /etc/honk/config.dae.apk-new ]; then cp -a /etc/honk/config.dae /etc/honk/config.dae.bak.apk_overwritten_${TS}; echo '  ⚠️ 发现 apk-new 模板，已备份 apk 覆盖前的版本'; else echo '  config.dae 未被覆盖（无 apk-new）'; fi"
  $SSH "cp -a /etc/honk/config.dae.bak.pre_beta8_${TS} /etc/honk/config.dae && echo '  ✅ config.dae 已从备份还原'"
  $SSH "ls -la /etc/honk/config.dae /etc/honk/config.dae.bak.pre_beta8_${TS}"

  echo
  echo "--- [5] 启动 honk ---"
  $SSH '/etc/init.d/honk start 2>&1 | tail -3'
  sleep 8
  $SSH 'ps w | grep "[h]onk-core" | head -2'
fi

echo
echo "--- [6] 验收 ---"
echo "版本:"
$SSH 'honk-core --version 2>&1 | head -1'
echo "包版本:"
$SSH 'apk list --installed 2>/dev/null | grep -E "^honk-"'
echo "WireGuard 字符串命中（期望 > 0）:"
$SSH 'strings /usr/bin/honk-core 2>/dev/null | grep -ic wireguard'
echo "WireGuard 样本:"
$SSH 'strings /usr/bin/honk-core 2>/dev/null | grep -i wireguard | head -5'
echo "进程:"
$SSH 'ps w | grep "[h]onk-core" | head -2'

echo
echo "--- [7] 生效配置 md5 对比 ---"
$SSH 'honk-core config export --data-dir /etc/honk --out /tmp/act_after.dae 2>&1 | tail -1'
BEFORE="$($SSH 'md5sum /tmp/act_before.dae 2>/dev/null | cut -d" " -f1')"
AFTER="$($SSH 'md5sum /tmp/act_after.dae 2>/dev/null | cut -d" " -f1')"
echo "  升级前 md5: $BEFORE"
echo "  升级后 md5: $AFTER"
if [ -z "$BEFORE" ]; then
  echo "  ⚠️ 无升级前基准（可能本次是首次升级且未备份）"
elif [ "$BEFORE" = "$AFTER" ]; then
  echo "  ✅ 一致 —— 库里的生效配置未被改动"
else
  echo "  ❌ 不一致 —— 生效配置被改动了！"
  echo "  差异:"
  $SSH 'diff /tmp/act_before.dae /tmp/act_after.dae | head -40'
  echo "  >>> 需要还原 db"
fi

echo
echo "--- [8] 出口 IP 实测 ---"
sleep 5
OUT=$(timeout 25 curl -s https://ipinfo.io/ip 2>/dev/null)
CTRY=$(timeout 25 curl -s https://ipinfo.io/country 2>/dev/null)
echo "  出口 IP: $OUT"
echo "  国家: $CTRY"
echo "  升级前基线: 45.207.157.252 (HK)"
if [ "$OUT" = "45.207.157.252" ]; then
  echo "  ✅ 与升级前一致，代理链路正常"
else
  echo "  ⚠️ 与基线不同（可能是正常的节点漂移，需人工确认）"
fi

echo
echo "--- [9] 面板可达性 + WireGuard 录入界面 ---"
timeout 20 curl -s -o /dev/null -w "  9090/ui/  HTTP %{http_code}\n" http://192.168.31.50:9090/ui/ 2>/dev/null || echo "  9090/ui/ 不可达"
timeout 20 curl -s -o /dev/null -w "  9090/api HTTP %{http_code}\n" http://192.168.31.50:9090/api/status 2>/dev/null || echo "  9090/api 不可达"
BUILD=$(timeout 20 curl -s http://192.168.31.50:9090/ui/ 2>/dev/null | grep -o 'doona-build" content="[^"]*"' | head -1)
echo "  面板 doona build: $BUILD"
WG_UI=$(timeout 25 curl -s http://192.168.31.50:9090/ui/ 2>/dev/null | grep -ci "wireguard")
echo "  面板 HTML 中 wireguard 字样: $WG_UI (期望 > 0 = 有 WireGuard 录入界面)"
$SSH 'strings /usr/bin/honk-core 2>/dev/null | grep -c "WireGuard share links describe exactly one peer" | sed "s/^/  honk-core 内 single-peer 限制字符串: /"'

echo
echo "--- [10] 国内直连校验 ---"
timeout 15 curl -s -o /dev/null -w "  baidu HTTP %{http_code}\n" http://www.baidu.com 2>/dev/null
timeout 15 curl -s https://myip.ipip.net 2>/dev/null | head -1

echo
echo "=========================================="
echo "升级脚本结束 $(date '+%F %T')"
echo "=========================================="
