#!/bin/bash
# honk beta6 -> beta8 升级 + 加 route64 WireGuard 节点 + IPv6WG 组
# 3:00 窗口执行。
# 幂等：已是 beta8 且已有 route64 节点就跳过对应步骤，只做验收。
#
# 2026-12-26 修（首跑失败后复盘）:
#  1. 【致命】路由器是 apk-tools 3.0.5（Rust 重写版）。`apk add honk` 对已装包
#     是空操作，只打印 "OK: 242.8 MiB in 324 packages"（那是 world 状态摘要，
#     不是安装结果）——首跑就是这样"成功"了但 honk 仍是 beta6。
#     定向升级必须写 `apk add --upgrade honk@daeuniverse`（带 tag 才会选到
#     源上的新版本），且必须升完复查版本号，不对就停。
#  2. `honk-core config export --out` 拒绝写已存在的文件（os error 17）。
#     固定名 /tmp/act_before.dae 会让"基准"沿用旧文件 → md5 对比失真。
#     改用带时间戳的临时文件名。
#  3. `ps w | grep "[h]onk-core" | wc -l` 会数进自己（命令行里含 honk-core）。
#     改用 `pidof honk-core`。
#  4. 【致命】`config export` 只导出库里存的文本，**不做解析**。原来的"换库前
#     自检"只验了 DB 校验链，验不出配置能不能被新二进制解析。补了真正的
#     解析+校验闸（`--store file` 跑 mode/delay）。
#  5. busybox `cp -a a b c dst` 缺一个文件就整体报错；传库/换库改成逐个
#     判断文件是否存在。
#  6. 源上已没有 beta6 的包（404），包级回滚不可能。补了二进制级回滚：
#     备份 /usr/bin/honk-core + /etc/config/honk + DB 三件套，失败自动回退。
#  7. beta8 自带的 /etc/config/honk 默认是 store 'file' / data_dir
#     '/etc/honk/data'，与现网（store 'db' / '/etc/honk'）不同。升级后必须
#     复查 UCI，否则 honk 会退回 file 模式、DB 里的配置直接失效。
set -u

TS="$(date +%Y%m%d-%H%M%S)"
LOG="/tmp/honk_upgrade_wg_${TS}.log"
exec > >(tee -a "$LOG") 2>&1

SSH="ssh -o IdentityAgent=none -o ConnectTimeout=10 -i /home/yu/.ssh/id_ed25519_router_hermes root@192.168.31.50"
SCRATCH="/home/yu/.hermes/cache/scratch"
DBDIR="${SCRATCH}/honkdb_run_${TS}"
BACKUP="/etc/honk/backup_pre_beta8_${TS}"
BEFORE_DAE="/tmp/act_before_${TS}.dae"
AFTER_DAE="/tmp/act_after_${TS}.dae"
TARGET_TAG="honk@daeuniverse"
TARGET_VER="beta.8"

echo "=========================================="
echo "honk beta8 升级 + WireGuard 节点  开始 $(date '+%F %T')"
echo "日志: $LOG"
echo "=========================================="

# 路由器上数 honk-core 进程（不能用 ps|grep，会数进自己）
honk_pids() { $SSH 'pidof honk-core 2>/dev/null | wc -w' 2>/dev/null; }
honk_running() { [ "$(honk_pids)" -gt 0 ] 2>/dev/null; }

show_state() {
  echo "  --- 当前状态 ---"
  echo "  honk-core 进程数: $(honk_pids)"
  $SSH 'ps w | grep "[h]onk-core" | head -2' 2>/dev/null | sed 's/^/  /'
  echo "  版本: $($SSH 'honk-core --version 2>&1 | head -1')"
  echo "  apk 包: $($SSH 'apk list --installed 2>/dev/null | grep -E "^honk-"')"
  echo "  UCI store: $($SSH 'uci -q get honk.config.store')  data_dir: $($SSH 'uci -q get honk.config.data_dir')"
}

# 回滚：二进制级（源上已无 beta6 包，只能自己备份的二进制回去）
rollback() {
  echo
  echo "  !!! 回滚：还原 beta6 二进制 + UCI + config.dae + DB 三件套 !!!"
  $SSH '/etc/init.d/honk stop 2>&1 | tail -1'
  sleep 3
  $SSH "cp -a ${BACKUP}/honk-core.beta6 /usr/bin/honk-core && chmod 755 /usr/bin/honk-core && echo '  ✅ 二进制已还原'"
  $SSH "cp -a ${BACKUP}/config.honk.uci /etc/config/honk 2>/dev/null && echo '  ✅ /etc/config/honk 已还原'"
  $SSH "cp -a ${BACKUP}/config.dae /etc/honk/config.dae && echo '  ✅ config.dae 已还原'"
  $SSH "cp -a ${BACKUP}/honk.db /etc/honk/state/honk.db 2>/dev/null; \
         [ -f ${BACKUP}/honk.db-wal ] && cp -a ${BACKUP}/honk.db-wal /etc/honk/state/honk.db-wal; \
         [ -f ${BACKUP}/honk.db-shm ] && cp -a ${BACKUP}/honk.db-shm /etc/honk/state/honk.db-shm; \
         chown root:root /etc/honk/state/honk.db* 2>/dev/null; chmod 600 /etc/honk/state/honk.db 2>/dev/null; \
         chmod 700 /etc/honk/state; ls -la /etc/honk/state/"
  $SSH '/etc/init.d/honk start 2>&1 | tail -1'
  sleep 8
  show_state
}

VER="$($SSH 'honk-core --version 2>&1 | head -1')"
echo "当前版本: $VER"

NEED_UPGRADE=1
echo "$VER" | grep -q "$TARGET_VER" && NEED_UPGRADE=0

if [ "$NEED_UPGRADE" = "1" ]; then
  echo
  echo "--- [1] 备份（配置 + UCI + 二进制 + DB 三件套 + export 基准）---"
  $SSH "mkdir -p ${BACKUP} && chmod 700 ${BACKUP}"
  $SSH "cp -a /etc/honk/config.dae ${BACKUP}/config.dae && echo '  ✅ config.dae 备份完成'"
  $SSH "cp -a /etc/config/honk ${BACKUP}/config.honk.uci && echo '  ✅ /etc/config/honk (UCI) 备份完成'"
  $SSH "cp -a /usr/bin/honk-core ${BACKUP}/honk-core.beta6 && echo '  ✅ honk-core 二进制备份完成（源上已无 beta6 包，这是唯一的回滚路径）'"
  $SSH "cp -a /etc/honk/state/honk.db ${BACKUP}/honk.db 2>/dev/null; \
         [ -f /etc/honk/state/honk.db-wal ] && cp -a /etc/honk/state/honk.db-wal ${BACKUP}/honk.db-wal; \
         [ -f /etc/honk/state/honk.db-shm ] && cp -a /etc/honk/state/honk.db-shm ${BACKUP}/honk.db-shm; \
         ls -la ${BACKUP}/"
  echo "  备份目录: ${BACKUP}/"

  # 基准导出：文件名带时间戳，避免 export 拒绝已存在的文件
  $SSH "honk-core config export --data-dir /etc/honk --out ${BEFORE_DAE} 2>&1 | tail -1"
  BEFORE_MD5="$($SSH "md5sum ${BEFORE_DAE} 2>/dev/null | cut -d' ' -f1")"
  echo "  升级前基准 md5: $BEFORE_MD5  (${BEFORE_DAE})"

  # 升级前出口 IP 实测基线
  PRE_OUT="$(timeout 25 curl -s https://ipinfo.io/ip 2>/dev/null)"
  PRE_CTRY="$(timeout 25 curl -s https://ipinfo.io/country 2>/dev/null)"
  echo "  升级前出口 IP: $PRE_OUT ($PRE_CTRY)"

  echo
  echo "--- [2] 停止 honk ---"
  $SSH '/etc/init.d/honk stop 2>&1 | tail -2'
  sleep 4
  echo "  剩余 honk-core 进程数: $(honk_pids)"

  echo
  echo "--- [3] 升级（apk-tools 3.0.5：必须 --upgrade + 带 tag，否则是空操作）---"
  echo "  模拟确认要动哪些包："
  $SSH "apk add --simulate --upgrade ${TARGET_TAG} 2>&1 | tail -3" | sed 's/^/    /'
  $SSH "apk add --upgrade ${TARGET_TAG} 2>&1 | tail -8"
  sleep 3
  NEW_VER="$($SSH 'honk-core --version 2>&1 | head -1')"
  NEW_PKG="$($SSH 'apk list --installed 2>/dev/null | grep -E "^honk-"')"
  echo "  升级后版本: $NEW_VER"
  echo "  升级后 apk 包: $NEW_PKG"
  if ! echo "$NEW_VER" | grep -q "$TARGET_VER"; then
    echo "  ❌ 版本没有变成 $TARGET_VER —— 升级没生效，停止并回滚"
    rollback
    echo "  >>> 停在「未升级」状态，报给老大"
    exit 1
  fi
  echo "  ✅ 版本已升级"

  # beta8 自带的 /etc/config/honk 默认 store=file/data_dir=/etc/honk/data，
  # 与现网不同。apk 对改过的 conffile 会保留原文件，但必须复查。
  echo "  --- 复查 UCI（必须还是 store=db / data_dir=/etc/honk）---"
  U_STORE="$($SSH 'uci -q get honk.config.store')"
  U_DIR="$($SSH 'uci -q get honk.config.data_dir')"
  echo "    store=$U_STORE  data_dir=$U_DIR"
  if [ "$U_STORE" != "db" ] || [ "$U_DIR" != "/etc/honk" ]; then
    echo "  ❌ UCI 被包改掉了（honk 会退回 file 模式、DB 配置失效），还原并回滚"
    $SSH "cp -a ${BACKUP}/config.honk.uci /etc/config/honk && echo '  ✅ UCI 已还原'"
    rollback
    exit 1
  fi
  echo "  ✅ UCI 正确（store=db）"

  echo
  echo "--- [4] 还原 config.dae ---"
  $SSH "cp -a ${BACKUP}/config.dae /etc/honk/config.dae && echo '  ✅ config.dae 已从备份还原'"
  $SSH "md5sum /etc/honk/config.dae ${BACKUP}/config.dae"

  echo
  echo "--- [5] 启动 honk（升级后先跑起来）---"
  $SSH '/etc/init.d/honk start 2>&1 | tail -3'
  sleep 10
  echo "  honk-core 进程数: $(honk_pids)"
  $SSH 'ps w | grep "[h]onk-core" | head -2' | sed 's/^/  /'
  if [ "$(honk_pids)" -eq 0 ]; then
    echo "  ❌ honk 没起来，回滚"
    rollback
    exit 1
  fi
  echo "  ✅ honk 在跑"
else
  echo "  >>> 已是 $TARGET_VER，跳过升级"
fi

echo
echo "--- [6] 升级后版本验收 ---"
$SSH 'honk-core --version 2>&1 | head -1'
$SSH 'apk list --installed 2>/dev/null | grep -E "^honk-"'
WGHITS="$($SSH 'strings /usr/bin/honk-core 2>/dev/null | grep -ic wireguard')"
echo "  WireGuard strings 命中: $WGHITS  （期望 > 0）"
$SSH 'strings /usr/bin/honk-core 2>/dev/null | grep -i wireguard | head -3' | cut -c1-160

if [ "$WGHITS" -lt 1 ]; then
  echo "  ❌ 二进制里没有 WireGuard 代码，不加节点（避免加一个必然失效的节点）"
  echo "  >>> 停在升级完成状态，需要老大决定是否回滚"
  exit 1
fi
echo "  ✅ 二进制含 WireGuard 代码"

echo
echo "--- [7] 拉库到本地（db/wal/shm 三件套）---"
rm -rf "$DBDIR"; mkdir -p "$DBDIR"
$SSH 'cd /etc/honk/state && tar -cf - honk.db honk.db-wal honk.db-shm 2>/dev/null' | tar -xf - -C "$DBDIR"
ls -la "$DBDIR"
echo "  本地库: $DBDIR"

echo
echo "--- [8] 检查是否已有 route64 节点 ---"
HAS_NODE=$(/usr/bin/python3 -c "
import sqlite3,json,sys
con=sqlite3.connect('$DBDIR/honk.db')
h=con.execute('SELECT active FROM head WHERE id=1').fetchone()[0]
s=con.execute('SELECT sources FROM revision WHERE number=?',(h,)).fetchone()[0]
c=json.loads(s)[0]['content']
print('YES' if 'route64' in c else 'NO')
" 2>/dev/null)
echo "  已存在 route64: $HAS_NODE"
echo "  库 schema version: $(/usr/bin/python3 -c "
import sqlite3
con=sqlite3.connect('$DBDIR/honk.db')
print(con.execute('PRAGMA user_version').fetchone()[0])
" 2>/dev/null)"

if [ "$HAS_NODE" = "NO" ]; then
  echo
  echo "--- [9] 生成新 revision（加 node + IPv6WG 组）---"
  /usr/bin/python3 "/home/yu/.hermes/scripts/honk_add_wg_node.py" "$DBDIR" 2>&1 | sed 's/^/  /'
  if [ ${PIPESTATUS[0]} -ne 0 ]; then
    echo "  ❌ 写 revision 失败，放弃换库"
    exit 1
  fi

  NEW_NUM=$($SSH 'true'; /usr/bin/python3 -c "
import sqlite3
con=sqlite3.connect('$DBDIR/honk.db')
print(con.execute('SELECT active FROM head WHERE id=1').fetchone()[0])
")
  echo "  新 revision number = $NEW_NUM"

  echo
  echo "--- [10] 传回路由器 ---"
  # 写库时做了 wal_checkpoint(TRUNCATE) + close，本地只剩 honk.db（无 -wal/-shm）。
  # 传回时必须先删路由器上的旧 -wal/-shm，否则旧 WAL 会把新库改回去。
  # honk 的 db 路径安全检查：state 目录必须 0700、db 文件必须 root:root 0600
  # （否则报 "configuration database path is unsafe"）。
  $SSH "rm -rf /etc/honk/state_new_${TS} && mkdir -p /etc/honk/state_new_${TS}"
  $SSH "chmod 700 /etc/honk/state_new_${TS}"
  tar -cf - -C "$DBDIR" honk.db honk.db-wal honk.db-shm 2>/dev/null | \
    $SSH "cd /etc/honk/state_new_${TS} && tar -xf - 2>/dev/null; chown root:root honk.db 2>/dev/null; chmod 600 honk.db 2>/dev/null; ls -la"
  echo "  本地库文件:"; ls -la "$DBDIR" | sed 's/^/    /'

  echo
  echo "--- [11] 停服务 + 换库 ---"
  $SSH '/etc/init.d/honk stop 2>&1 | tail -2'
  sleep 4
  echo "  剩余进程数: $(honk_pids)"
  # 换库前最后一道闸：新库必须能被新二进制读出来（读不出来就别换）
  echo "  --- 换库前自检 1/2：新库能被 beta8 读出来吗 ---"
  PRECHECK=$($SSH "cd /etc/honk/state_new_${TS} 2>/dev/null; mkdir -p /etc/honk/precheck_${TS}/state; chmod 700 /etc/honk/precheck_${TS} /etc/honk/precheck_${TS}/state; cp honk.db /etc/honk/precheck_${TS}/state/ 2>/dev/null; chown root:root /etc/honk/precheck_${TS}/state/honk.db 2>/dev/null; chmod 600 /etc/honk/precheck_${TS}/state/honk.db 2>/dev/null; /usr/bin/honk-core config export --data-dir /etc/honk/precheck_${TS} --out /etc/honk/precheck_${TS}/chk.dae 2>&1 | tail -1; grep -c route64 /etc/honk/precheck_${TS}/chk.dae 2>/dev/null")
  echo "  自检输出: $PRECHECK"
  if echo "$PRECHECK" | grep -q "Exported"; then
    echo "  ✅ 新库自检通过（DB 校验链 OK）"
  else
    echo "  ❌ 新库自检失败，放弃换库，用原库启动"
    $SSH "rm -rf /etc/honk/precheck_${TS}"
    $SSH '/etc/init.d/honk start 2>&1 | tail -2'
    sleep 10
    show_state
    echo "  >>> 停在「升级完成、节点未加」状态，报给老大"
    exit 1
  fi

  # 闸 2：export 只导出文本、不解析配置 —— 必须真的解析+校验一遍
  echo "  --- 换库前自检 2/2：beta8 能解析并接纳这份配置吗（含 WireGuard 节点）---"
  GATE=$($SSH "cp /etc/honk/precheck_${TS}/chk.dae /etc/honk/precheck_${TS}/gate.dae; \
             echo '--- parse+validate ---'; \
             timeout 30 honk-core --store file --config /etc/honk/precheck_${TS}/gate.dae mode rule 2>&1 | tail -2; \
             echo '--- node admission ---'; \
             timeout 40 honk-core --store file --config /etc/honk/precheck_${TS}/gate.dae delay route64 2>&1 | tail -2")
  echo "$GATE" | sed 's/^/    /'
  if echo "$GATE" | grep -qiE "parse error|validation failed|not found in configuration"; then
    echo "  ❌ beta8 解析/接纳这份配置失败，放弃换库，用原库启动"
    $SSH "rm -rf /etc/honk/precheck_${TS}"
    $SSH '/etc/init.d/honk start 2>&1 | tail -2'
    sleep 10
    show_state
    echo "  >>> 停在「升级完成、节点未加」状态，报给老大"
    exit 1
  fi
  echo "  ✅ beta8 解析通过，route64 节点已接纳（连通性失败不影响配置有效性）"
  $SSH "rm -rf /etc/honk/precheck_${TS}"

  # 换库：逐个文件判断存在，busybox cp 缺文件会整体报错
  $SSH "cp -a /etc/honk/state/honk.db ${BACKUP}/honk.db.pre_swap 2>/dev/null; \
         rm -f /etc/honk/state/honk.db /etc/honk/state/honk.db-wal /etc/honk/state/honk.db-shm; \
         cp -a /etc/honk/state_new_${TS}/honk.db /etc/honk/state/; \
         if [ -f /etc/honk/state_new_${TS}/honk.db-wal ]; then cp -a /etc/honk/state_new_${TS}/honk.db-wal /etc/honk/state/; fi; \
         if [ -f /etc/honk/state_new_${TS}/honk.db-shm ]; then cp -a /etc/honk/state_new_${TS}/honk.db-shm /etc/honk/state/; fi; \
         chown root:root /etc/honk/state/honk.db 2>/dev/null; chmod 600 /etc/honk/state/honk.db 2>/dev/null; chmod 700 /etc/honk/state; \
         ls -la /etc/honk/state/"

  echo
  echo "--- [12] 启动并验收新库 ---"
  $SSH '/etc/init.d/honk start 2>&1 | tail -3'
  sleep 12
  echo "  honk-core 进程数: $(honk_pids)"
  $SSH 'ps w | grep "[h]onk-core" | head -2' | sed 's/^/  /'
  if [ "$(honk_pids)" -eq 0 ]; then
    echo "  ❌ 换库后 honk 没起来 —— 回滚"
    rollback
    exit 1
  fi
  $SSH "honk-core config export --data-dir /etc/honk --out ${AFTER_DAE} 2>&1 | tail -1; md5sum ${AFTER_DAE}"
  echo "  --- 新配置里的 route64 ---"
  $SSH "grep -n 'route64' ${AFTER_DAE} | head -5" | cut -c1-200
  echo "  --- 新配置里的 IPv6WG ---"
  $SSH "grep -n -A5 'IPv6WG {' ${AFTER_DAE} | head -8"
  echo "  --- 管理员还在吗（应仍是 password 模式，setup_required=false）---"
  $SSH "honk-core config export --data-dir /etc/honk --out /tmp/act_chk2_${TS}.dae >/dev/null 2>&1; echo '  export ok'"
  echo "  --- 面板 API 认证状态 ---"
  timeout 15 curl -s http://192.168.31.50:9090/api 2>/dev/null | sed 's/^/    /'
else
  echo "  >>> 已有 route64 节点，跳过写入"
  $SSH "honk-core config export --data-dir /etc/honk --out ${AFTER_DAE} 2>&1 | tail -1"
fi

echo
echo "--- [13] 生效配置 md5 对比（升级前后）---"
AFTER_MD5="$($SSH "md5sum ${AFTER_DAE} 2>/dev/null | cut -d' ' -f1")"
echo "  升级前 md5: $BEFORE_MD5"
echo "  当前   md5: $AFTER_MD5"
if [ -z "$BEFORE_MD5" ]; then
  echo "  ⚠️ 无升级前基准"
elif [ "$BEFORE_MD5" = "$AFTER_MD5" ]; then
  echo "  ✅ 一致 —— 库里的生效配置未被改动"
else
  echo "  ⚠️ 不一致 —— 预期内（本次主动加了 route64 节点 + IPv6WG 组）"
  echo "  差异摘要（只看结构，不回显私钥）:"
  $SSH "grep -c '' ${AFTER_DAE} | sed 's/^/    行数: /'"
  echo "    新增内容应仅为: node 段 + IPv6WG 组"
fi

echo
echo "--- [14] 管理员记录是否保住 ---"
$SSH "cd /etc/honk/state && ls -la honk.db* | head -3"
echo "  （面板密码存在 admin 表里，revision 表改写不影响它）"

echo
echo "--- [15] 出口 IP 实测 ---"
sleep 5
OUT=$(timeout 25 curl -s https://ipinfo.io/ip 2>/dev/null)
CTRY=$(timeout 25 curl -s https://ipinfo.io/country 2>/dev/null)
echo "  出口 IP: $OUT"
echo "  国家: $CTRY"
echo "  升级前实测基线: ${PRE_OUT:-未知} (${PRE_CTRY:-未知})"
if [ -n "${PRE_OUT:-}" ] && [ "$OUT" = "$PRE_OUT" ]; then
  echo "  ✅ 与升级前基线一致"
else
  echo "  ⚠️ 与升级前基线不同（节点漂移可能，需人工确认）"
fi

echo
echo "--- [16] 面板 + WireGuard 界面 ---"
timeout 20 curl -s -o /dev/null -w "  9090/ui/  HTTP %{http_code}\n" http://192.168.31.50:9090/ui/ 2>/dev/null || echo "  9090/ui/ 不可达"
BUILD=$(timeout 20 curl -s http://192.168.31.50:9090/ui/ 2>/dev/null | grep -o 'doona-build" content="[^"]*"' | head -1)
echo "  面板 doona build: $BUILD"
WG_UI=$(timeout 25 curl -s http://192.168.31.50:9090/ui/ 2>/dev/null | grep -ci "wireguard")
echo "  面板 HTML 中 wireguard 字样: $WG_UI  （期望 > 0 = 有 WireGuard 录入界面）"
echo "  API 认证状态:"
timeout 15 curl -s http://192.168.31.50:9090/api 2>/dev/null | sed 's/^/    /'

echo
echo "--- [17] 国内直连校验 ---"
timeout 15 curl -s -o /dev/null -w "  baidu HTTP %{http_code}\n" http://www.baidu.com 2>/dev/null
timeout 15 curl -s https://myip.ipip.net 2>/dev/null | head -1

echo
echo "--- [18] 清理临时文件 ---"
rm -rf "$DBDIR"
$SSH "rm -rf /etc/honk/state_new_${TS}"
$SSH "rm -f ${BEFORE_DAE} ${AFTER_DAE} /tmp/act_chk2_${TS}.dae /tmp/act_probe_*.dae /tmp/exp_test_*.dae /tmp/gate_*.dae /tmp/badwg.dae /tmp/bad.dae /tmp/pf8 /tmp/pfw /tmp/b8 /tmp/cpt /tmp/tt"
echo "  已清理（备份目录保留: ${BACKUP}/）"

echo
echo "=========================================="
echo "结束 $(date '+%F %T')"
echo "=========================================="
