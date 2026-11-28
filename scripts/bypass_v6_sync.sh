#!/bin/bash
# 旁路由设备 IPv6 策略：cn6 放行 + 其余 reject（清单驱动，幂等）
#
# 用法：
#   ./bypass_v6_sync.sh --dry-run    只生成并展示，不改任何东西（默认）
#   ./bypass_v6_sync.sh --apply      真正下发到 RouterOS
#   ./bypass_v6_sync.sh --cn6-only   只刷新 cn6 列表（每周定时用），规则不动
#   ./bypass_v6_sync.sh --rollback   只删"放行"规则，保留 reject（最差=用不了 v6，不泄露）
#   ./bypass_v6_sync.sh --purge      彻底删除所有 bypass 规则 + cn6 列表
#
# 设计：
#   - 设备清单来自 ~/.hermes/netops/bypass_devices.yaml（唯一真源）
#   - cn6 = gaoyifan/china-operator-ip 的 china6.txt，下载后严格校验，异常不导入
#   - 规则：每台设备两条（accept dst∈cn6 / reject 其余），插在 fwd6-icmpv6 之前
#   - 幂等：每次先删 comment~"bypass-" 的旧规则再重建，可反复跑

set -uo pipefail
MODE="${1:---dry-run}"
TS=$(date +%Y%m%d-%H%M%S)
OUT="$HOME/.hermes/output/bypass_v6/$TS"
INV="$HOME/.hermes/netops/bypass_devices.yaml"
LIST_URL="https://raw.githubusercontent.com/gaoyifan/china-operator-ip/ip-lists/china6.txt"
ROUTER_IP="192.168.31.1"
SSH_OPTS=(-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o PubkeyAuthentication=no -o ConnectTimeout=8 -o LogLevel=ERROR)
mkdir -p "$OUT"; exec > >(tee -a "$OUT/run.log") 2>&1

log() { echo "[$(date '+%H:%M:%S')] $*"; }

ROS_PW=$(python3 - <<'PY'
import yaml; print(yaml.safe_load(open('/home/yu/.hermes/netops/credentials.yaml'))['devices']['routeros-main']['password'])
PY
)
export SSHPASS="$ROS_PW"
ros() { timeout 30 sshpass -e ssh "${SSH_OPTS[@]}" "admin@$ROUTER_IP" "$@" 2>/dev/null; }

echo "=============================================================="
echo " 旁路由 IPv6 策略同步   模式=$MODE   $(date '+%F %T')"
echo " 输出=$OUT"
echo "=============================================================="

# ---------- 0. 锚点检查 ----------
if [ "$MODE" != "--dry-run" ]; then
  anchor=$(ros '/ipv6 firewall filter print where comment="fwd6-icmpv6"' | grep -c "fwd6-icmpv6")
  [ "${anchor:-0}" -ge 1 ] || { log "FAIL: 找不到锚点规则 comment=fwd6-icmpv6，拒绝继续"; exit 1; }
  log "  ✓ 锚点 fwd6-icmpv6 存在"
fi

if [ "$MODE" = "--rollback" ]; then
  # 只删"放行"规则，保留 reject：回滚后最差是这些设备用不了 IPv6，但不会泄露真实地址
  ros '/ipv6 firewall filter remove [find comment~"^bypass-v6: "]'
  acc=$(ros '/ipv6 firewall filter print terse' | grep -c 'bypass-v6:')
  rej=$(ros '/ipv6 firewall filter print terse' | grep -c 'bypass-nov6:')
  log "已删除放行规则（剩余 accept=${acc:-0} reject=${rej:-0}）"
  log "如需彻底删除全部规则+cn6 列表，用 --purge"
  exit 0
fi

if [ "$MODE" = "--purge" ]; then
  ros '/ipv6 firewall filter remove [find comment~"^bypass-"]'
  ros '/ipv6 firewall address-list remove [find list=cn6]'
  log "已彻底删除 bypass 规则与 cn6 列表；当前 v6 filter 规则数=$(ros '/ipv6 firewall filter print count-only' | tr -d ' \r\n')"
  log "注意：此时 7 台设备将重新获得完整 IPv6 访问能力"
  exit 0
fi

# ---------- MAC 漂移检测 ----------
check_mac_drift() {
  local out drift=0 line ip mac want name
  out=$(ros '/ip arp print terse')
  while IFS='|' read -r name ip want; do
    mac=$(echo "$out" | grep -o "address=$ip [^ ]*" | grep -o 'mac-address=[^ ]*' | cut -d= -f2 | head -1)
    if [ -z "$mac" ]; then
      log "  ⚠ $name ($ip) 当前不在 ARP 表（离线？）"; continue
    fi
    if [ "${mac^^}" != "${want^^}" ]; then
      log "  ⚠ $name ($ip) MAC 漂移：清单 $want / 实际 $mac"
      drift=$((drift+1))
    fi
  done < <(python3 -c "
import yaml
for d in yaml.safe_load(open('$INV'))['devices']:
    if d.get('optional'): continue
    print(d['name']+'|'+d['ip']+'|'+d['mac'])
")
  [ $drift -eq 0 ] && log "  ✓ 7 台设备 MAC 与清单一致" || log "  ⚠ 共 $drift 台 MAC 漂移，规则对它们失效（需更新清单）"
  return $drift
}


# ---------- 1. 下载 + 校验 cn6 ----------
log "STEP 1 下载 cn6 列表"
curl -fsSL --max-time 120 -o "$OUT/china6.txt" "$LIST_URL" || { log "FAIL: 下载失败"; exit 1; }
total=$(grep -c '' "$OUT/china6.txt")
valid=$(grep -cE '^[0-9a-fA-F:]+/[0-9]+$' "$OUT/china6.txt")
log "  下载 $total 行，合法 CIDR $valid 行"
[ "$valid" -ge 1000 ] || { log "FAIL: 合法条目 $valid < 1000，判定异常，不导入"; exit 1; }
[ "$valid" -eq "$total" ] || { log "FAIL: 有 $((total-valid)) 行格式非法，不导入"; exit 1; }
sha256sum "$OUT/china6.txt" | tee "$OUT/china6.sha256"

# ---------- 2. 生成 cn6.rsc ----------
log "STEP 2 生成 cn6.rsc"
{
  echo "/ipv6 firewall address-list remove [find list=cn6]"
  while read -r cidr; do
    printf ':do { /ipv6 firewall address-list add list=cn6 address=%s } on-error={}\n' "$cidr"
  done < "$OUT/china6.txt"
} > "$OUT/cn6.rsc"
log "  cn6.rsc = $(grep -c '' "$OUT/cn6.rsc") 行"

# ---------- 2b. 只刷新 cn6（每周定时用） ----------
if [ "$MODE" = "--cn6-only" ]; then
  log "STEP 2b 仅刷新 cn6 列表（规则不动）"
  sshpass -e scp -O "${SSH_OPTS[@]}" "$OUT/cn6.rsc" "admin@$ROUTER_IP:/" >/dev/null 2>&1 || { log "FAIL: 上传失败"; exit 1; }
  ros '/import file-name=cn6.rsc' | tail -2
  sleep 3
  cnt=$(ros '/ipv6 firewall address-list print count-only where list=cn6' | tr -d ' \r\n')
  ros '/file remove [find name~"cn6.rsc"]' >/dev/null
  log "  路由器上 cn6 条目 = ${cnt:-空}（本地 $valid）"
  if [ "${cnt:-0}" -lt $((valid*95/100)) ]; then
    log "FAIL: cn6 条目数异常，列表可能导入失败（旧列表已被清空，需立即重跑）"
    printf 'cn6 更新异常：本地 %s / 路由器 %s\n' "$valid" "${cnt:-0}" | timeout 20 hermes send --to feishu -q 2>/dev/null
    exit 1
  fi
  log "STEP 2c MAC 漂移检测"
  check_mac_drift || true
  log "cn6 刷新完成"
  exit 0
fi


# ---------- 3. 生成 rules.rsc ----------
log "STEP 3 生成 rules.rsc（清单驱动）"
{
  echo '/ipv6 firewall filter remove [find comment~"^bypass-"]'
  python3 - "$INV" <<'PY'
import sys, yaml
d = yaml.safe_load(open(sys.argv[1]))
for dev in d['devices']:
    mac = dev['mac'].upper(); name = dev['name']
    print('/ipv6 firewall filter add chain=forward action=accept in-interface=lan \\')
    print(f'  src-mac-address={mac} dst-address-list=cn6 comment="bypass-v6: {name}" \\')
    print('  place-before=[find comment="fwd6-icmpv6"]')
    print('/ipv6 firewall filter add chain=forward action=reject reject-with=icmp-admin-prohibited \\')
    print(f'  in-interface=lan src-mac-address={mac} comment="bypass-nov6: {name}" \\')
    print('  place-before=[find comment="fwd6-icmpv6"]')
PY
} > "$OUT/rules.rsc"
n_dev=$(python3 -c "import yaml;print(len(yaml.safe_load(open('$INV'))['devices']))")
log "  设备 $n_dev 台 → 规则 $((n_dev*2)) 条"
grep -c 'filter add' "$OUT/rules.rsc" | xargs echo "  rules.rsc 中 add 行数:"

if [ "$MODE" = "--dry-run" ]; then
  echo
  echo "──── 生成的 rules.rsc ────"
  cat "$OUT/rules.rsc"
  echo
  echo "──── 当前 RouterOS v6 filter 顺序 ────"
  ros '/ipv6 firewall filter print terse' | sed 's/^ *//'
  echo
  echo "──── MAC 漂移检测 ────"
  check_mac_drift || true
  echo
  log "DRY-RUN：未做任何修改。cn6 条目=$valid，设备=$n_dev，规则=$((n_dev*2))"
  exit 0
fi

# ---------- 4. 上传 + 导入 ----------
log "STEP 4 上传并导入"
for f in cn6.rsc rules.rsc; do
  sshpass -e scp -O "${SSH_OPTS[@]}" "$OUT/$f" "admin@$ROUTER_IP:/" >/dev/null 2>&1 || { log "FAIL: 上传 $f 失败"; exit 1; }
  log "  ✓ 上传 $f"
done

log "  导入 cn6.rsc（$valid 条，可能需 30-120 秒）"
ros '/import file-name=cn6.rsc' | tail -3
sleep 3
cnt=$(ros '/ipv6 firewall address-list print count-only where list=cn6' | tr -d ' \r\n')
log "  路由器上 cn6 条目 = ${cnt:-空}"
[ "${cnt:-0}" -ge $((valid*95/100)) ] || { log "FAIL: cn6 条目数异常（$cnt vs 本地 $valid），停止，不加规则"; exit 1; }

log "  导入 rules.rsc"
ros '/import file-name=rules.rsc' | tail -3
sleep 2

# ---------- 5. 验证 ----------
log "STEP 5 验证"
rules=$(ros '/ipv6 firewall filter print terse' | grep -c 'bypass-')
log "  规则条数 = $rules（期望 $((n_dev*2))）"
[ "${rules:-0}" -eq $((n_dev*2)) ] || { log "FAIL: 规则条数不符，请检查：/ipv6 firewall filter print"; exit 1; }

order=$(ros '/ipv6 firewall filter print terse' | grep -oE 'comment=(bypass-[a-z0-9: -]+|fwd6-[a-z0-9-]+)' | sed 's/comment=//' | head -40)
echo "$order" | sed 's/^/    /' > "$OUT/order.txt"
cat "$OUT/order.txt"

ros '/file remove [find name~"cn6.rsc"]' >/dev/null
ros '/file remove [find name~"rules.rsc"]' >/dev/null

{
  echo "# 旁路由 IPv6 策略下发报告 $TS"
  echo
  echo "- cn6 条目：$valid（本地校验通过，路由器 $cnt）"
  echo "- 设备：$n_dev 台，规则：$rules 条"
  echo
  echo "## 规则顺序"; echo '```'; cat "$OUT/order.txt"; echo '```'
  echo
  echo "## 下一步验证（在每台设备上）"
  echo '```'
  echo "ping -6 -c2 2400:3200::1      # 应通（cn6 内）"
  echo "ping -6 -c2 2606:4700::1111   # 应报 Administratively prohibited"
  echo '```'
  echo
  echo "## 回退"
  echo '```'
  echo "$HOME/.hermes/scripts/bypass_v6_sync.sh --rollback"
  echo '```'
} > "$OUT/report.md"
cp -f "$OUT/report.md" "$HOME/.hermes/output/bypass_v6/latest.md"
log "报告：$OUT/report.md"
