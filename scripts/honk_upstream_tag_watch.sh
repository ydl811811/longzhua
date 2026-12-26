#!/usr/bin/env bash
# honk 上游新 tag 提醒（Route64 WireGuard / IPv6WG 方案等 beta.8 用）。
# 静默=无新 tag；有新 tag 时输出一次提醒，并记录已提醒的 tag 防重复。
set -uo pipefail

REPO="https://github.com/daeuniverse/honk.git"
STATE_DIR="$HOME/.hermes/state"
STATE_FILE="${STATE_FILE:-$STATE_DIR/honk_upstream_tag.txt}"
BASELINE="v0.1.0-beta.7"
mkdir -p "$STATE_DIR"
[ -s "$STATE_FILE" ] || printf '%s\n' "$BASELINE" > "$STATE_FILE"
LAST=$(cat "$STATE_FILE")

TAGS=$(timeout 25 git ls-remote --tags "$REPO" 2>/dev/null | awk '{print $2}' | sed 's#^refs/tags/##; s#\^{}$##' | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+(-[A-Za-z0-9.]+)?$' | sort -u)
[ -n "$TAGS" ] || exit 0
LATEST=$(printf '%s\n' "$TAGS" | sort -V | tail -1)

# 只在 LATEST 比 LAST 新时提醒；出现过的一律静默
[ "$LATEST" != "$LAST" ] || exit 0
NEWER=$(printf '%s\n%s\n' "$LAST" "$LATEST" | sort -V | tail -1)
[ "$NEWER" = "$LATEST" ] || exit 0

printf '%s\n' "$LATEST" > "$STATE_FILE"
echo "[honk 上游新 tag] $LATEST 已发布（基线 $LAST）。"
echo "按约定走 beta.8 升级路径：先确认该 tag 含 WireGuard 支持（node/wireguard.rs，来自 ea7a33b #483）；"
echo "路由器 192.168.31.50 为 store=db：升级后写 revision 表（node route64 + IPv6WG 组），不要直接改 /etc/honk/config.dae；"
echo "重启会短暂断代理，挑方便时间。"
