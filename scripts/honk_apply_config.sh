#!/bin/bash
# 把配置文件应用到 honk —— 自动区分 store 模式
#
# 背景（2026-11-26 踩过的坑）：
#   honk 有两种配置来源
#     store=file → 直接读 /etc/honk/config.dae，改文件 + 重启即生效
#     store=db   → 配置存在 /etc/honk/state/honk.db，config.dae 只在"数据库为空时"导入一次
#   在 db 模式下改 config.dae 完全无效（重启、honk-core reload 都不行），
#   必须停服务 → 备份并移走 db → 启动（触发导入）→ 校验 db 与文件一致。
#
# 用法：
#   ./honk_apply_config.sh <new_config.dae> [--dry-run]
#
# 校验：db 导出的 md5 == 输入文件 md5；失败自动恢复旧 db

set -uo pipefail
NEW_CFG="${1:?用法: $0 <new_config.dae> [--dry-run]}"
MODE="${2:-}"
WRT_IP="192.168.31.50"
CFG="/etc/honk/config.dae"
TS=$(date +%Y%m%d-%H%M%S)
SSH_OPTS=(-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o PubkeyAuthentication=no -o PreferredAuthentications=password -o ConnectTimeout=8 -o LogLevel=ERROR)
[ -s "$NEW_CFG" ] || { echo "输入文件不存在或为空"; exit 1; }

WRT_PW=$(python3 -c "import yaml;print(yaml.safe_load(open('/home/yu/.hermes/netops/credentials.yaml'))['devices']['router-50']['password'])")
export SSHPASS="$WRT_PW"
wrt() { timeout 60 sshpass -e ssh "${SSH_OPTS[@]}" "root@$WRT_IP" "$@" 2>/dev/null; }
log() { echo "[$(date '+%H:%M:%S')] $*"; }

STORE=$(wrt "uci get honk.config.store")
log "当前 store 模式 = ${STORE:-未知}"

if [ "$MODE" = "--dry-run" ]; then
  log "DRY-RUN：未做任何修改。模式=${STORE:-?}，待应用文件=$NEW_CFG"
  exit 0
fi

sscp() { sshpass -e scp -O "${SSH_OPTS[@]}" "$1" "root@$WRT_IP:$2" >/dev/null 2>&1; }

if [ "${STORE:-}" = "file" ]; then
  log "file 模式：写入 + 重启"
  sscp "$NEW_CFG" "$CFG" || { log "FAIL: 写入失败"; exit 1; }
  wrt "/etc/init.d/honk restart" >/dev/null; sleep 12
  log "完成"
  exit 0
fi

# ---------- db 模式：必须重新导入 ----------
log "db 模式：停服务 → 备份并移走 db → 启动导入"
sscp "$NEW_CFG" "/tmp/new_config.dae" || { log "FAIL: 上传失败"; exit 1; }
wrt "cp /etc/honk/config.dae /etc/honk/config.dae.bak.$TS" || { log "FAIL: 备份文件失败"; exit 1; }
wrt "cp /tmp/new_config.dae /etc/honk/config.dae" || { log "FAIL: 覆盖配置失败"; exit 1; }
wrt "/etc/init.d/honk stop" >/dev/null; sleep 4
if wrt "pgrep -f honk-core >/dev/null"; then log "⚠ 进程仍在，强制结束"; wrt "kill \$(pgrep -f honk-core)"; sleep 3; fi
wrt "mkdir -p /etc/honk/state-old-$TS && mv /etc/honk/state/honk.db* /etc/honk/state-old-$TS/" || { log "FAIL: 移走 db 失败"; exit 1; }
wrt "/etc/init.d/honk start" >/dev/null; sleep 20

if ! wrt "pgrep -f honk-core >/dev/null"; then
  log "FAIL: 启动失败，恢复旧 db"
  wrt "rm -f /etc/honk/state/honk.db*; cp -a /etc/honk/state-old-$TS/. /etc/honk/state/; /etc/init.d/honk start" >/dev/null
  exit 1
fi

# ---------- 校验：db 导出 == 输入文件 ----------
wrt "rm -f /tmp/chk.dae; /usr/bin/honk-core config export --data-dir /etc/honk --out /tmp/chk.dae" >/dev/null 2>&1
sum_remote=$(wrt "md5sum /tmp/chk.dae 2>/dev/null | awk '{print \$1}'")
sum_local=$(md5sum "$NEW_CFG" | awk '{print $1}')
log "db md5   = ${sum_remote:-空}"
log "file md5 = $sum_local"
if [ "${sum_remote:-}" != "$sum_local" ]; then
  log "FAIL: 导入后的 db 与目标文件不一致，恢复旧 db"
  wrt "/etc/init.d/honk stop; rm -f /etc/honk/state/honk.db*; cp -a /etc/honk/state-old-$TS/. /etc/honk/state/; /etc/init.d/honk start" >/dev/null
  exit 1
fi
log "✓ 数据库与目标文件一致（/etc/honk/state-old-$TS 为旧库备份）"
