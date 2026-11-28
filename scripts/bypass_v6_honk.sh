#!/bin/bash
# honk DNS 策略：AAAA 拦截从"最前"移到"国内规则之后"
#   效果：国内域名返回 AAAA（可走 IPv6 直连），国外域名仍不返回 AAAA（只走 IPv4 代理）
#
# 用法：./bypass_v6_honk.sh --dry-run | --apply | --rollback
# 前提：RouterOS 侧 bypass_v6_sync.sh --apply 已生效（否则国外 v6 会泄露）

set -uo pipefail
MODE="${1:---dry-run}"
WRT_IP="192.168.31.50"
CFG="/etc/honk/config.dae"
TS=$(date +%Y%m%d-%H%M%S)
SSH_OPTS=(-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o PubkeyAuthentication=no -o PreferredAuthentications=password -o ConnectTimeout=8 -o LogLevel=ERROR)

WRT_PW=$(python3 -c "import yaml;print(yaml.safe_load(open('/home/yu/.hermes/netops/credentials.yaml'))['devices']['router-50']['password'])")
export SSHPASS="$WRT_PW"
wrt() { timeout 40 sshpass -e ssh "${SSH_OPTS[@]}" "root@$WRT_IP" "$@" 2>/dev/null; }
log() { echo "[$(date '+%H:%M:%S')] $*"; }

case "$MODE" in --dry-run|--apply|--rollback) ;; *) echo "用法: $0 --dry-run|--apply|--rollback"; exit 2;; esac

if [ "$MODE" = "--rollback" ]; then
  bak=$(wrt "ls -1t ${CFG}.bak.* 2>/dev/null | head -1")
  [ -n "$bak" ] || { log "FAIL: 找不到备份"; exit 1; }
  wrt "cp '$bak' $CFG && /etc/init.d/honk restart >/dev/null 2>&1" || { log "FAIL: 回滚失败"; exit 1; }
  log "已回滚到 $bak 并重启 honk"
  exit 0
fi

log "读取当前配置"
cur=$(wrt "cat $CFG") || { log "FAIL: 读不到 $CFG"; exit 1; }

new=$(printf '%s\n' "$cur" | python3 -c '
import sys
lines = sys.stdin.read().split("\n")
i_aaaa = next((i for i,l in enumerate(lines) if "qtype(aaaa)" in l and "reject" in l), None)
i_cn   = next((i for i,l in enumerate(lines) if "geosite: cn" in l and "-> local" in l), None)
if i_aaaa is None or i_cn is None:
    print("ERR:MARKER", file=sys.stderr); sys.exit(1)
if i_aaaa > i_cn:
    sys.stderr.write("ALREADY\n"); sys.exit(0)
line = lines.pop(i_aaaa)
i_cn -= 1
lines.insert(i_cn + 1, line)
print("\n".join(lines), end="")
')
if [ $? -ne 0 ]; then log "FAIL: 配置里找不到标记行，未修改"; exit 1; fi
if [ -z "$new" ]; then log "已经是目标状态（AAAA 在国内规则之后），无需修改"; exit 0; fi

echo "──── 修改后的 dns.routing.request 段 ────"
printf '%s\n' "$new" | sed -n '/routing {/,/^    }/p' | head -20

if [ "$MODE" = "--dry-run" ]; then
  log "DRY-RUN：未做任何修改"
  exit 0
fi

log "备份并写入"
wrt "cp $CFG ${CFG}.bak.${TS}_pre_aaaa_cn" || { log "FAIL: 备份失败"; exit 1; }
printf '%s\n' "$new" > /tmp/honk_new.dae
sshpass -e scp -O "${SSH_OPTS[@]}" /tmp/honk_new.dae "root@$WRT_IP:$CFG" >/dev/null 2>&1 || { log "FAIL: 写入失败"; exit 1; }
rm -f /tmp/honk_new.dae

log "重启 honk"
wrt "/etc/init.d/honk restart" >/dev/null 2>&1; sleep 8
# dnsmasq 缓存里可能存着旧的"无 AAAA"负缓存，必须一起重启，否则验证结果永远是空
wrt "/etc/init.d/dnsmasq restart" >/dev/null 2>&1; sleep 6
status=$(wrt "/etc/init.d/honk status 2>&1 | head -2")
log "  status: ${status:-无输出}"

log "验证 DNS 行为（最多重试 4 次，等 eBPF 规则生效）"
cn=""; fn=""
for i in 1 2 3 4; do
  cn=$(dig @$WRT_IP AAAA www.taobao.com +short +time=4 | grep ':' | head -2 | tr '\n' ' ')
  fn=$(dig @$WRT_IP AAAA www.google.com +short +time=4 | grep ':' | head -2 | tr '\n' ' ')
  [ -n "$cn" ] && break
  log "  第 $i 次：国内仍无 AAAA，等 5 秒重试"
  sleep 5
done
echo "  国内 taobao AAAA: ${cn:-空}"
echo "  国外 google AAAA: ${fn:-空}"

if [ -z "$cn" ]; then
  log "FAIL: 国内域名没拿到 AAAA，回滚"
  wrt "cp ${CFG}.bak.${TS}_pre_aaaa_cn $CFG && /etc/init.d/honk restart" >/dev/null 2>&1
  exit 1
fi
if [ -n "$fn" ]; then
  log "WARN: 国外域名也拿到了 AAAA（$fn）——若 RouterOS 规则已生效则不会泄露，但不符合设计，建议检查 geosite"
fi
log "完成。备份=${CFG}.bak.${TS}_pre_aaaa_cn"
