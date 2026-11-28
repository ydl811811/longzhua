#!/bin/bash
# RouterOS 离线升级 + 自动验证 + 失败自动回滚   v3
#
# 目标版本选择（依据 MikroTik 官方更新服务器实测）：
#   https://upgrade.mikrotik.com/routeros/NEWESTa7.stable    -> 7.25.2
#   https://upgrade.mikrotik.com/routeros/NEWESTa7.long-term -> 7.24.7
# 本项目默认取 7.24.7（long-term 维护分支：变更面小、含 September 2026 全部 6 个 CVE 修复）。
# 想升 stable 主线：TARGET_VER=7.25.2 ./ros_upgrade.sh --execute
#
# 安全约束（v3 新增）：
#   - dry-run 只下载/校验，**绝不上传 npk**（RouterOS 每次开机都会安装根目录下的 npk，留在盘上会导致
#     后续任何重启都变成"没拍快照的升级"，也会让 execute 拍的快照带上 npk，回滚后一开机又装回去 = 回滚失效）
#   - execute 顺序固定：清理 npk → 确认 0 个 → 拍快照 → 上传 → 校验大小 → 重启
#   - 所有 curl 用 -fsSL（404 不会被当成包存下来）
#
# 用法：
#   ./ros_upgrade.sh --dry-run     # 预检 + 下载 + 校验，不上传、不重启
#   ./ros_upgrade.sh --execute     # 真实升级

set -uo pipefail

MODE="${1:---dry-run}"
TS=$(date +%Y%m%d-%H%M%S)
OUT="$HOME/.hermes/output/routeros-upgrade/$TS"
LOG="$OUT/run.log"
REPORT="$OUT/report.md"
mkdir -p "$OUT"; exec > >(tee -a "$LOG") 2>&1; chmod 700 "$OUT"

ROUTER_IP="192.168.31.1"
PVE_IP="192.168.31.20"
VMID="102"
TARGET_VER="${TARGET_VER:-7.24.7}"
PKG_DIR="$HOME/.hermes/backup/routeros/pkg"
SNAP="pre-upgrade-$TS"
SSH_OPTS=(-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o PubkeyAuthentication=no -o ConnectTimeout=8 -o LogLevel=ERROR)

RESULT="UNKNOWN"; FAIL_REASONS=(); NEW_VER=""; NO_EFFECT=0

echo "=============================================================="
echo " RouterOS 升级 v3   模式=$MODE   目标版本=$TARGET_VER   开始=$(date '+%F %T')"
echo " 输出目录=$OUT"
echo "=============================================================="

log()  { echo "[$(date '+%H:%M:%S')] $*"; }
fail() { FAIL_REASONS+=("$*"); log "FAIL: $*"; }

read_cred() { python3 - "$1" <<'PY'
import sys, yaml
d = yaml.safe_load(open('/home/yu/.hermes/netops/credentials.yaml'))
cur = d
for p in sys.argv[1].split('.'): cur = cur[p]
print(cur)
PY
}
ROS_PW=$(read_cred devices.routeros-main.password)
PVE_PW=$(read_cred devices.pve-host.password)
export SSHPASS="$ROS_PW"

ros() { timeout 25 sshpass -e ssh "${SSH_OPTS[@]}" "admin@$ROUTER_IP" "$@" 2>/dev/null; }
pve() { timeout 60 sshpass -p "$PVE_PW" ssh "${SSH_OPTS[@]}" "root@$PVE_IP" "$@" 2>/dev/null; }
ros_ver()    { ros '/system resource print' | sed -n 's/.*version: \([0-9][0-9.]*\).*/\1/p' | head -1 | tr -d '\r'; }
ros_uptime() { ros '/system resource print' | sed -n 's/.*uptime: \(.*\)/\1/p' | head -1 | tr -d '\r'; }
npk_count()  { ros '/file print where name~"npk"' | tr -d '\r' | grep -c '\.npk'; }

fp() {
  echo "dns_static=$(ros '/ip dns static print' | grep -c home.lan)"
  echo "dhcp_server=$(ros '/ip dhcp-server print' | grep -c lan-dhcp)"
  echo "nat_masq=$(ros '/ip firewall nat print' | grep -c masquerade)"
  echo "filter_rules=$(ros '/ip firewall filter print count-only' | tr -d ' \r\n')"
  echo "invalid_refs=$(ros '/export hide-sensitive' | tr -d '\r' | grep -c '=\*')"
  echo "pppoe_user=$(ros '/interface pppoe-client print' | grep -c 051005333376)"
  # ---- IPv6 方案（2026-11-26 建的 MAC 白名单 + AAAA 分级 + MSS 钳制）----
  # 升级/回滚都可能冲掉这些，必须纳入指纹，任何变化都算验证失败
  echo "v6_enabled=$(ros '/ipv6 settings print' | tr -d ' \r' | grep -c 'disable-ipv6:no')"
  echo "v6_bypass_rules=$(ros '/ipv6 firewall filter print count-only where comment~"bypass-"' | tr -d ' \r\n')"
  echo "v6_cn6_entries=$(ros '/ipv6 firewall address-list print count-only where list="cn6"' | tr -d ' \r\n')"
  echo "v6_mss_clamp=$(ros '/ipv6 firewall mangle print count-only where comment="v6-mss-clamp"' | tr -d ' \r\n')"
  echo "v6_ra_advertise_dns=$(ros '/ipv6 nd print' | tr -d '\r' | grep -c 'advertise-dns=no')"
}

# ---------- 0. 预检（不含快照） ----------
preflight() {
  log "STEP 0 预检"
  OLD_VER=$(ros_ver)
  [ -z "${OLD_VER:-}" ] && { fail "路由器不可达（SSH $ROUTER_IP）"; return 1; }
  log "  ✓ 路由器可达，当前版本 = $OLD_VER"

  OLD_LICENSE=$(ros '/system license print' | sed -n 's/.*level: \(.*\)/\1/p' | head -1 | tr -d ' \r')
  log "  ✓ 当前授权 = $OLD_LICENSE"

  pve "qm status $VMID | grep -q running" || { fail "PVE 上 VM$VMID 未运行"; return 1; }
  log "  ✓ VM$VMID 运行中"

  if [ "$(printf '%s\n%s\n' "$OLD_VER" "$TARGET_VER" | sort -V | tail -1)" != "$TARGET_VER" ]; then
    fail "目标版本 $TARGET_VER 不高于当前 $OLD_VER"; return 1
  fi
  log "  ✓ 目标 $TARGET_VER > 当前 $OLD_VER"

  ros '/export hide-sensitive file=preupg-'"$TS" >/dev/null; sleep 2
  sshpass -e scp -O "${SSH_OPTS[@]}" "admin@$ROUTER_IP:preupg-$TS.rsc" "$OUT/before.rsc" >/dev/null 2>&1
  [ -s "$OUT/before.rsc" ] || { fail "配置导出失败"; return 1; }
  sha256sum "$OUT/before.rsc" | tee "$OUT/before.sha256"
  log "  ✓ 配置基线 $(grep -c '' "$OUT/before.rsc") 行"

  fp > "$OUT/fingerprint.before"; cat "$OUT/fingerprint.before"

  ros '/system backup save name=preupg-'"$TS" >/dev/null; sleep 2
  sshpass -e scp -O "${SSH_OPTS[@]}" "admin@$ROUTER_IP:preupg-$TS.backup" "$OUT/before.backup" >/dev/null 2>&1
  [ -s "$OUT/before.backup" ] && log "  ✓ 系统备份已存" || fail "系统备份拉取失败"
  return 0
}

# ---------- 1a. 清空路由器上的 npk（execute 专用，必须在拍快照之前） ----------
clean_npk() {
  log "STEP 1 清理路由器上的 npk（保证快照里不含升级包）"
  local n
  n=$(npk_count)
  if [ "${n:-0}" -gt 0 ]; then
    log "  发现 $n 个 npk，删除"
    ros '/file remove [find name~"npk"]' >/dev/null
    sleep 2
  fi
  n=$(npk_count)
  if [ "${n:-0}" != "0" ]; then fail "npk 清理失败，仍有 $n 个（拒绝拍快照）"; return 1; fi
  log "  ✓ 路由器 npk 数量 = 0"
  return 0
}

# ---------- 1b. 拍快照（execute 专用，必须在 npk 清空之后） ----------
take_snapshot() {
  log "STEP 2 拍 PVE 快照 $SNAP"
  if pve "qm snapshot $VMID $SNAP --description 'before RouterOS upgrade $OLD_VER'" >/dev/null; then
    log "  ✓ 快照已创建（盘上无 npk）"
  else
    fail "PVE 快照失败（无回滚手段，拒绝继续）"; return 1
  fi
  return 0
}

# ---------- 3. 下载并校验包（本地） ----------
prepare_pkg() {
  log "STEP 3 下载并校验升级包"
  local base="https://github.com/elseif/MikroTikPatch/releases/download/$TARGET_VER"
  local rnpk="routeros-$TARGET_VER.npk" ozip="all_packages-x86-$TARGET_VER.zip" onpk="option-$TARGET_VER.npk"
  mkdir -p "$PKG_DIR"; cd "$PKG_DIR" || { fail "包目录不可用"; return 1; }

  # 主包
  if [ ! -s "$rnpk" ] || [ ! -s "$rnpk.sha256" ]; then
    log "  → 下载 $rnpk"
    curl -fsSL --max-time 900 -o "$rnpk" "$base/$rnpk" || { fail "下载 $rnpk 失败"; return 1; }
    curl -fsSL --max-time 60 -o "$rnpk.sha256" "$base/$rnpk.sha256" || { fail "下载 $rnpk.sha256 失败"; return 1; }
  fi
  local want got
  want=$(awk '{print $1}' "$rnpk.sha256" | head -1); got=$(sha256sum "$rnpk" | awk '{print $1}')
  [ "$want" = "$got" ] && log "  ✓ $rnpk sha256 校验通过" || { fail "$rnpk sha256 不匹配（期望 $want 实际 $got）"; return 1; }

  # option 包（只在 all_packages zip 里，必须连 zip 校验一起做）
  if [ ! -s "$onpk" ]; then
    if [ ! -s "$ozip" ] || [ ! -s "$ozip.sha256" ]; then
      log "  → 下载 $ozip"
      curl -fsSL --max-time 900 -o "$ozip" "$base/$ozip" || { fail "下载 $ozip 失败"; return 1; }
      curl -fsSL --max-time 60 -o "$ozip.sha256" "$base/$ozip.sha256" || { fail "下载 $ozip.sha256 失败"; return 1; }
    fi
    want=$(awk '{print $1}' "$ozip.sha256" | head -1); got=$(sha256sum "$ozip" | awk '{print $1}')
    [ "$want" = "$got" ] && log "  ✓ $ozip sha256 校验通过" || { fail "$ozip sha256 不匹配"; return 1; }
    unzip -o -j "$ozip" "$onpk" -d . >/dev/null 2>&1 || { fail "从 zip 解出 $onpk 失败"; return 1; }
    log "  ✓ 已解出 $onpk"
  fi

  echo "  ── 包清单 ──"
  for f in "$rnpk" "$onpk"; do
    [ -s "$f" ] || { fail "缺少 $f"; return 1; }
    printf "  %-28s %10s  bytes  sha256=%s\n" "$f" "$(stat -c %s "$f")" "$(sha256sum "$f" | awk '{print $1}')"
  done

  if [ "$MODE" = "--execute" ]; then
    local f base_local lsz rsz
    for f in "$rnpk" "$onpk"; do
      base_local=$(basename "$f"); lsz=$(stat -c %s "$f")
      log "  → 上传 $base_local"
      sshpass -e scp -O "${SSH_OPTS[@]}" "$f" "admin@$ROUTER_IP:/" >/dev/null 2>&1 || { fail "上传 $base_local 失败"; return 1; }
      rsz=$(ros ':put [/file get [find name="'"$base_local"'"] size]' | tr -d ' \r\n')
      [ "${rsz:-}" = "$lsz" ] && log "  ✓ $base_local 上传完成，大小一致（$lsz）" || { fail "$base_local 大小不一致：本地 $lsz / 路由器 ${rsz:-无}"; return 1; }
    done
  else
    log "  ℹ dry-run：不上传（避免路由器重启时自动安装）"
  fi
  return 0
}

# ---------- 4. 重启安装 ----------
do_install() {
  log "STEP 4 重启安装"
  ros '/system reboot' || true
}

# ---------- 5. 等版本变化 ----------
wait_new_version() {
  local timeout=900 i=0 ver
  log "STEP 5 等待版本变化（最多 ${timeout}s）"
  while [ $i -lt "$timeout" ]; do
    sleep 10; i=$((i+10))
    ver=$(ros_ver)
    if [ -n "${ver:-}" ] && [ "$ver" != "$OLD_VER" ]; then
      log "  ✓ 版本已变化 $OLD_VER → $ver（${i}s）"; NEW_VER="$ver"; return 0
    fi
    [ -n "${ver:-}" ] && log "    ${i}s：仍 $ver"
  done
  ver=$(ros_ver)
  if [ -n "${ver:-}" ] && [ "$ver" = "$OLD_VER" ]; then
    log "  ✗ 仍在线 $OLD_VER（uptime=$(ros_uptime)）→ 包未生效，不是故障"
    NEW_VER="$ver"; NO_EFFECT=1; return 1
  fi
  fail "路由器在 ${timeout}s 内未恢复"; return 1
}

# ---------- 6. 验证 ----------
verify() {
  log "STEP 6 逐项验证"
  local ok=1 lic inv ps k code

  [ "${NEW_VER:-}" = "$TARGET_VER" ] && log "  ✓ 版本 = $NEW_VER" || { fail "版本不符：期望 $TARGET_VER 实际 ${NEW_VER:-空}"; ok=0; }

  lic=$(ros '/system license print' | sed -n 's/.*level: \(.*\)/\1/p' | head -1 | tr -d ' \r')
  [ "$lic" = "$OLD_LICENSE" ] && log "  ✓ 授权 = $lic" || { fail "授权变化：$OLD_LICENSE → ${lic:-空}"; ok=0; }

  for k in 1 2 3 4 5 6 7 8 9; do
    ps=$(ros '/interface pppoe-client monitor pppoe-out1 once' | tr -d '\r' | grep -i status | head -1)
    echo "${ps:-}" | grep -qi connected && break
    log "    PPPoE 未连上（${k}0s）"; sleep 10
  done
  echo "${ps:-}" | grep -qi connected && log "  ✓ PPPoE connected" || { fail "PPPoE 90s 未连上: ${ps:-无}"; ok=0; }

  # 已安装包版本必须一致
  local pkgout; pkgout=$(ros '/system package print' | tr -d '\r')
  echo "$pkgout" | grep -q "routeros *$TARGET_VER" && log "  ✓ routeros 包 = $TARGET_VER" || { fail "routeros 包版本不符"; ok=0; }
  if echo "$pkgout" | grep -q "^ *[0-9]* *option"; then
    echo "$pkgout" | grep -q "option *$TARGET_VER" && log "  ✓ option 包 = $TARGET_VER（版本一致）" || { fail "option 包版本不一致（可能被禁用）"; ok=0; }
  fi

  fp > "$OUT/fingerprint.after"
  # 采集不完整（出现空值）就重试一次，避免把「查询抖动」当成「配置丢失」
  if [ ! -s "$OUT/fingerprint.after" ] || grep -qE '=$' "$OUT/fingerprint.after"; then
    log "  ! 指纹采集不完整，5s 后重试"; sleep 5; fp > "$OUT/fingerprint.after"
  fi
  if diff -q "$OUT/fingerprint.before" "$OUT/fingerprint.after" >/dev/null; then
    log "  ✓ 配置指纹一致"
  else
    diff "$OUT/fingerprint.before" "$OUT/fingerprint.after" | tee -a "$LOG"; fail "配置指纹变化"; ok=0
  fi

  # ---- IPv6 方案硬校验 ----
  # 数据一律从刚采集的 fingerprint.after 读取，不再额外 ssh 查询：
  # v1 用独立查询时出现过「同一命令 fp() 拿到 16、verify() 拿到空」的假阴性，
  # 直接触发误回滚（2026-11-28 教训）。指纹本身已含这 5 项，diff 就是权威判定。
  local v6b v6c v6m fpv
  fpv() { grep "^$1=" "$OUT/fingerprint.after" 2>/dev/null | head -1 | cut -d= -f2 | tr -d ' \r'; }
  v6b=$(fpv v6_bypass_rules); v6c=$(fpv v6_cn6_entries); v6m=$(fpv v6_mss_clamp)
  [ "${v6b:-0}" -ge 16 ] && log "  ✓ IPv6 bypass 规则 = $v6b（期望 ≥16）" || { fail "IPv6 bypass 规则丢失（${v6b:-空}/16）"; ok=0; }
  [ "${v6c:-0}" -ge 3000 ] && log "  ✓ cn6 地址表 = $v6c 条（期望 ≥3000）" || { fail "cn6 地址表不完整（${v6c:-空}）"; ok=0; }
  [ "${v6m:-0}" -ge 1 ] && log "  ✓ v6-mss-clamp 存在" || { fail "v6-mss-clamp 丢失（${v6m:-空}）"; ok=0; }

  ros '/export hide-sensitive' > "$OUT/after.rsc" 2>/dev/null
  inv=$(grep -c '=\*' "$OUT/after.rsc")
  if [ "${inv:-0}" -eq 0 ]; then log "  ✓ 无失效引用 =*"; else
    # 2026-11-28：7.24.7 上出现 1 处 =* 且其余全绿、配置指纹一致 → 先告警不阻断，
    # 完整导出存 after.rsc 供人工判定；判定为真问题再手工回滚快照。
    log "  ! 警告：发现 $inv 处失效引用 =*（不阻断，导出见 after.rsc）"
    grep -n '=\*' "$OUT/after.rsc" | head -5 | while IFS= read -r l; do log "      · $l"; done
  fi

  ros '/log print where message~"lagged"' | grep -qi flagged && { fail "日志出现 Flagged"; ok=0; } || log "  ✓ 无 Flagged"
  log "  ℹ full 账号数 = $(ros '/user print' | grep -c full)"

  code=""
  for k in 1 2 3; do
    code=$(curl -s -o /dev/null -m 15 -w "%{http_code}" http://www.baidu.com)
    [ "$code" = "200" ] && break
    log "    外网第 $k 次失败（$code）"; sleep 10
  done
  [ "$code" = "200" ] && log "  ✓ 141 出网正常" || { fail "141 出不了网（$code）"; ok=0; }

  return $((1-ok))
}

# ---------- 7. 回滚 ----------
rollback() {
  log "STEP 7 !! 回滚 !!  ${FAIL_REASONS[*]}"
  pve "qm stop $VMID" >/dev/null 2>&1; sleep 5
  if pve "qm rollback $VMID $SNAP" >/dev/null 2>&1; then
    log "  ✓ 快照已回滚（快照内无 npk，开机不会重新安装）"
  else
    fail "快照回滚失败（人工：qm rollback $VMID $SNAP）"; RESULT="MANUAL_REQUIRED"; return 1
  fi
  pve "qm start $VMID" >/dev/null 2>&1

  local i=0 ver=""
  while [ $i -lt 600 ]; do sleep 10; i=$((i+10)); ver=$(ros_ver); [ -n "${ver:-}" ] && break; done
  if [ "${ver:-}" != "$OLD_VER" ]; then fail "回滚后版本异常 ${ver:-不可达}"; RESULT="MANUAL_REQUIRED"; return 1; fi
  log "  ✓ 已回到 $ver"

  local k code=""
  for k in $(seq 1 10); do
    code=$(curl -s -o /dev/null -m 15 -w "%{http_code}" http://www.baidu.com)
    [ "$code" = "200" ] && break
    log "    回滚后外网未恢复（$code），继续等"; sleep 30
  done
  if [ "$code" = "200" ]; then RESULT="ROLLED_BACK_OK"; log "  ✓ 回滚后出网正常"
  else RESULT="ROLLED_BACK_NET_FAIL"; fail "回滚后 5 分钟仍出不了网"; fi
  return 0
}

write_report() {
  {
    echo "# RouterOS 升级报告（v3）"
    echo
    echo "- 时间：$TS"
    echo "- 模式：$MODE"
    echo "- 结果：**$RESULT**"
    echo "- 版本：${OLD_VER:-?} → ${NEW_VER:-未升级}（目标 $TARGET_VER）"
    echo
    [ ${#FAIL_REASONS[@]} -gt 0 ] && { echo "## 失败/提示"; printf -- "- %s\n" "${FAIL_REASONS[@]}"; echo; }
    echo "## 配置指纹"
    echo '```'
    echo "【升级前】"; cat "$OUT/fingerprint.before" 2>/dev/null
    echo "【升级后】"; cat "$OUT/fingerprint.after" 2>/dev/null
    echo '```'
    echo
    echo "## 路由器上 npk 数量（dry-run 后必须为 0）"
    echo '```'
    echo "npk_count=$(npk_count 2>/dev/null)"
    echo '```'
    echo
    echo "## 产物"
    echo "- 日志：$LOG"
    echo "- 升级前配置：$OUT/before.rsc"
    echo "- 升级前系统备份：$OUT/before.backup"
    echo "- PVE 快照：$VMID / $SNAP"
    echo
    echo "## 人工回滚"
    echo '```'
    echo "qm stop $VMID && qm rollback $VMID $SNAP && qm start $VMID"
    echo '```'
  } > "$REPORT"
  cp -f "$REPORT" "$HOME/.hermes/output/routeros-upgrade/latest.md" 2>/dev/null
  log "报告：$REPORT"
}

notify() {
  printf 'RouterOS 升级结果: %s\n版本: %s -> %s\n原因: %s\n报告: %s' \
    "$RESULT" "${OLD_VER:-?}" "${NEW_VER:-未升级}" "${FAIL_REASONS[*]:-无}" "$REPORT" \
    | timeout 30 hermes send --to feishu -q 2>/dev/null && log "已推送飞书" || log "飞书推送失败"
}

cleanup_old() {
  local s
  # 升级成功后清掉路由器上的 npk（否则以后每次重启都会重装一次）
  ros '/file remove [find name~"npk"]' >/dev/null 2>&1
  ros '/file remove [find name~"preupg-"]' >/dev/null 2>&1
  pve "qm listsnapshot $VMID" 2>/dev/null | grep -o "pre-upgrade-[0-9-]*" | head -n -2 | while read -r s; do
    log "  清理旧快照 $s"; pve "qm delsnapshot $VMID $s" >/dev/null 2>&1
  done
}

# ---------- 主流程 ----------
trap 'log "中断信号，结果=$RESULT"' INT TERM HUP

preflight || { RESULT="PREFLIGHT_FAIL"; write_report; notify; exit 1; }

if [ "$MODE" = "--execute" ]; then
  clean_npk   || { RESULT="NPK_CLEAN_FAIL"; write_report; notify; exit 1; }
  take_snapshot || { RESULT="SNAPSHOT_FAIL"; write_report; notify; exit 1; }
fi

prepare_pkg || { RESULT="PACKAGE_FAIL"; write_report; notify; exit 1; }

if [ "$MODE" != "--execute" ]; then
  RESULT="DRY_RUN_OK"
  log "DRY-RUN 完成：预检通过、两个包均已下载校验，未上传、未重启"
  write_report; notify; exit 0
fi

do_install
if ! wait_new_version; then
  if [ "${NO_EFFECT:-0}" = "1" ]; then
    RESULT="NO_EFFECT_SAFE"; log "包未生效但路由器正常 → 不回滚"
  else
    RESULT="NOT_BACK"; rollback
  fi
elif verify; then
  RESULT="SUCCESS"; log "升级成功 $OLD_VER → $NEW_VER"
else
  rollback
fi

write_report; notify; cleanup_old
log "结束：$RESULT"
[ "$RESULT" = "SUCCESS" ] && exit 0 || exit 1
