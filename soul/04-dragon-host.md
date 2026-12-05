# 04-dragon-host.md · 龙爪本机 141 操作约束
# 141 / 龙爪本机变更时改本文件

## 本机配置

- 主机名：`yu-K46CM`
- IP：192.168.31.141（USB 千兆网卡 `enx000ec67f1214`）
- OS：Linux（7.0.0-28-generic, Ubuntu 24.04 内核）
- 硬件：i5-3317U 2C/4T + 7GB RAM + USB 千兆（**PPS 上限 ~110-130Kpps**，141→任何 server 都有这瓶颈）
- Tailscale：100.74.59.8 已接入（UseExitNode=False，**不接管出网**）

## 关键约束

| 约束 | 原因 |
|---|---|
| **不许 SSH 连自己** | 老大问"在 X 上吗"先 `hostname && ip addr show` 验证 |
| **灵爪 SSH 链路 ≠ 龙爪 a-stock-data** | 灵爪走 SSH 进 NAS / PVE；龙爪走本地 a-stock-data 服务 |
| **SSH alias 在 home 受保护路径** | AI 写不动，需老大手动维护 `~/.ssh/config` |
| **141 sudo 密码不进 memory** | 走 `~/.hermes/netops/credentials.yaml`（chmod 600）|

## 操作陷阱

| 陷阱 | 后果 | 正确做法 |
|---|---|---|
| 老大说"我在 XX 跑" | 别远程 SSH 替他跑 | 只给脚本，让他自己执行 |
| 老大说"我自己装/配" | 别列步骤剧透 | 立刻停手只回风险 |
| 老大说"你帮我跑" | 可远程但要排查 | 全局副作用必须排查风险链 |
| 老大说"全部回滚" | 不要默认把文档修改也算 | 先列回滚清单确认边界 |

## 关键事实

- 任何"网络慢"结论前**先确认是不是卡在 141 USB 网卡**
- 默认网关通常走 50（透明代理），改网关到 31.1 = 走小来硬路由（绕过代理）

## 内存天花板（2026-11-11 OOM 事故后固化）

- **141 物理内存只有 ~5.95GB + 4GB swap**（`free -m` 实测 5806MB total），swap 打满就等于没有内存。
  任何"跑脚本/批处理/大 JSON"的请求前，先看 `free -m` 的 available 和 swap 剩余。
- **`execute_code` 无内存/时间护栏**（源码无 `RLIMIT_AS` / `max_memory` 可配）——单个 cell 曾把 anon-RSS 吃到 4.75GB
  直接触发全局 OOM打死 gateway。跑重活优先用 `terminal` + `timeout` + `ulimit -v`，不要塞进 execute_code。
- **已落地护栏**（2026-11-11）：gateway cgroup `MemoryHigh=3000M`/`MemoryMax=3800M`/`MemorySwapMax=1G`
  （`~/.config/systemd/user/hermes-gateway.service.d/memory.conf`）；全部 cron 已错峰；
  `scripts/swap_watchdog.sh` 每 10 分钟告警（swap ≥80% 或 MemAvailable <500MB）。
- **state.db 历史有独立副本**：库损坏时先查 `~/.hermes/sessions/`（`session_*.json` + `*.jsonl`），
  不要死磕 `sqlite3 .recover`（本机实测必失败）。恢复流程见 `hermes-devops/references/state-db-recovery-20261111.md`。
- **2026-11-11 OOM 事故复盘**：`hermes-devops/references/oom-incident-141-20261111.md`

## 141 独立代理通道（2026-09-19 老大指示部署）

**目的**：软路由 50 nikki 挂时 141 仍能出国（老大原话："我就怕软路由挂了，你就不能出国访问了"）。

### 架构

```
[龙爪 hermes 命令] → ~/.hermes/hermes-proxy.sh (http_proxy=127.0.0.1:7893)
                            ↓
[141 本地 mihomo v1.19.31 v2 兼容] → systemd user unit (开机自启)
                            ↓
   proxy-providers → 192.168.31.10:3001 sub-store (机场+USVPS+JPVPS+SGVPS)
                            ↓
                       机场节点出口
```

**独立性**：141 自己有完整代理通道，**不依赖软路由 50**。即使 50 nikki 全挂，141 仍能上 YouTube/Google/HuggingFace 等。

### 关键文件/端口

| 项 | 值 |
|---|---|
| mihomo 二进制 | `~/.hermes/mihomo/mihomo` (v1.19.31 linux-amd64-v2-v1.19.31.gz) |
| config.yaml | `~/.hermes/mihomo/config.yaml` (从 50 scp Seven1_fallback_Geo融合.yaml, 转 LF) |
| systemd unit | `~/.config/systemd/user/mihomo.service` |
| 混合代理端口 | `127.0.0.1:7893` (mixed port, 走 HTTP/SOCKS) |
| 内置 DNS | `127.0.0.1:7874` (fake-ip) |
| 控制 API | `127.0.0.1:9090` |
| enable-linger | ✅ `State=lingering`（systemd user unit 能跨 session 跨开机） |
| hermes-proxy.sh | `~/.hermes/hermes-proxy.sh`（export http_proxy=127.0.0.1:7893） |

### 维护命令

```bash
# 状态/重启/日志
systemctl --user status mihomo
systemctl --user restart mihomo
tail -f ~/.hermes/mihomo/logs/mihomo.log

# 出口 IP 实测
curl -x http://127.0.0.1:7893 https://ifconfig.me   # 应返回代理 IP，不是 153.35.112.63

# 临时换节点（不动 yaml）
curl -X PUT http://127.0.0.1:9090/proxies/一键代理 -d '{"name":"香港故转"}'
```

### 已知坑

- **141 CPU 是 i5-3317U（Ivy Bridge 2013）**，同 J4125 一样只支持 x86-64-v2，**必须用 `mihomo-linux-amd64-v2-*` 二进制**，amd64 通用版 = v3 会秒退（跟 50 nikki 9/19 那次事故同根因）
- **TUN 模式不可用**（141 普通用户无 NET_ADMIN 权限），但**纯 HTTP 代理够用**——curl/wget/python 走 7893 完全 OK
- **yaml 默认 CRLF**（memory 9/18 那条）：scp 过来要 `sed -i 's/\r//g'`，否则 sed/awk 改字段静默不生效
- **proxy-providers 占位符 "机场名"** 报 `unsupported protocol scheme ""`，是 Seven1 yaml 模板里的占位 URL（不影响真订阅 机场/USVPS/JPVPS/SGVPS）
- **CPU 占用 ~3% / 内存 ~47MB**，轻量
- a-stock-data 部署在本机，CLI 走 `~/.hermes/skills/a-stock-data/scripts/fetch_data.py`

## 141 网络：双归属 + 网关统一（2026-11-26 老大定，已改并实测）

| 接口 | 硬件 | IP | 默认路由 |
|---|---|---|---|
| `enx000ec67f1214` | USB ASIX AX88179（千兆，主用） | 192.168.31.141 静态 | via **.50** metric 50 |
| `wlp3s0` | Atheros **AR9485**（11n 1×1，**只支持 2.4G**） | DHCP .132 | via **.50** metric 600（原经 .1，已改） |
| `enp4s0f2` | 板载 RTL8111（千兆） | — | 上不了链（详见下） |

**无线连接的三项设置（缺一项就白改）**：`ipv4.never-default=yes` + 手写 `ipv4.routes "0.0.0.0/0 192.168.31.50 600"` + `ipv4.ignore-auto-dns=yes` + `ipv4.dns 192.168.31.50`。
目的：有线断、切无线时**DNS 不跳到 .1**——`dig @192.168.31.1 www.google.com` 返回 `185.45.5.35`（污染），`@.50` 返回真实 `142.251.x`。切换被污染 DNS 接管 = "国内通、国外挂"，最容易被误判成代理故障。

**配置落盘位置**：`/etc/netplan/90-NM-<uuid>.yaml`（NM 自动回写，重启保留）。`/etc/NetworkManager/system-connections/` 是**空的**，别去那里找。改 netplan 字段受保护要 sudo。

**实测（2026-11-26）**：`nmcli con down 有线连接2` → 选路自动 `via .50 dev wlp3s0`，ping 1.1.1.1 零丢包、`curl baidu 200`；恢复有线后回到 0.5–0.7ms。无线到 .50 是 3.8–10.4ms（2.4G ch6 挤 11 个邻居），**只能兜底，不能跑带宽**。

**板载网口诊断结论**（2026-11-26）：驱动/PCIe/PHY 全正常（MDIO 读到 `0x001cc915` RTL8211E rev5、能力集完整、autocompare 正常），但 **carrier 恒 0、任何速率强制都协商不上、两次启动 0 次 link up、rx/tx 计数全 0** → 链路侧无信号。优先查网线/对端口，别急着换主板。

**Tailscale（2026-11-26 起禁用）**：`systemctl disable --now tailscaled`，`tailscale0` 已消失。原因：登录凭证丢失（NeedsLogin）+ 141 是笔记本不适合当入口节点。旧 CLI `/usr/local/bin/tailscale`（1.96.4）遮住了 apt 的 1.104.7，已移走。

**遗留脏配置**：`ip rule 100 from 192.168.31.102 lookup 2022`，表 2022 不存在（mihomo 时代残留，10/30 已删 mihomo），空跑无害。

## 详细文档位置

| 主题 | 文档 |
|---|---|
| 操作自主权铁律 | `网管/SKILL.md` 必读坑段 |
| PVE 操作前的网关检查 | `网管/SKILL.md` §0.5 |
| 凭据存放 | `~/.hermes/netops/credentials.yaml` |
| a-stock-data 使用 | `a-stock-data` skill |

## IPv6 出网不通 / gai.conf IPv4 优先（2026-11-29 实测）

- 本机(141) **IPv6 到公网不通**（`curl -6` 超时，`-4` 秒通）。Python `urllib` 默认先连 IPv6 → **挂死**，表现成"接口/API 不可用"。
- 典型误判：iFinD(同花顺 `fuyao.aicubes.cn`) 被当成"凭据吊销"，实为 IPv6 卡死，凭据一直有效。iFinD 入口脚本 `/home/yu/.hermes/scripts/ths_quote.py`（灵爪经 SSH 调 141）。
- **治本**：`/etc/gai.conf` 末尾加 `precedence ::ffff:0:0/96 100` → 全机 IPv4 优先（glibc getaddrinfo 生效，curl/urllib 全受益）。验证：`python3 -c "import socket;print([r[4][0] for r in socket.getaddrinfo('fuyao.aicubes.cn',443,proto=socket.IPPROTO_TCP)][:2])"` 应返回 IPv4。
- sudo 密码：`~/.hermes/netops/credentials.yaml` → `devices.dragon-141.sudo_password`（**不是** `_verified` 那个，后者无效）。

### 真因与修复（2026-11-29 深挖，补充上面）

- **真因不是防火墙/honk/openclaw**：是运营商前缀轮换（`2408:823c`→`2408:823d`），141 上残留旧前缀 823c 的 deprecated/临时地址仍被当可用，内核默认选源选到 823c 死地址 → 包出去回不来 → 100% 丢包。铁证：显式用当前 823d 地址 ping 阿里DNS → 10ms 正常。
- **修复**：① `ip -6 addr flush` 清旧地址 ② 重连 NM（`nmcli con down/up "有线连接 2"`）拿回 823d ③ `nmcli con mod "有线连接 2" ipv6.addr-gen-mode stable-privacy`（固定地址用稳定 IID）。**保留 `ipv6.ip6-privacy 2`（临时地址做默认出站源，护隐私，勿关）**——故障真因是旧前缀地址残留，不是临时地址本身。已持久化到 NM profile。
- **IPv6 分流设计**（RouterOS 192.168.31.1 的 `/ipv6 firewall filter` forward 链）：按设备 MAC 白名单，每台只放行到 **cn6（国内v6段）**，境外 v6 一律 `reject icmp-admin-prohibited`（防泄露，境外走 IPv4 代理）。141 在名单内(dragon-141-usb/wifi) → **141 国内 v6 通、境外 v6 不通（设计如此）**。
- 接口 `enx000ec67f1214`（USB网卡，MAC 00:0E:C6:7F:12:14），NM 连接名「有线连接 2」，IPv4 静态(192.168.31.141)，IPv4 网关=192.168.31.50(honk旁路由)。