# 02-network.md · 家庭网络拓扑 + 操作教训

## 拓扑总览（2026-11-26 变更后 · 老大自述 + 龙爪 ssh 实测确认）

```
光猫
  ↓ RJ45
PVE 宿主 192.168.31.20 (J4125)
  └─ VM 102 = RouterOS CHR 7.24.7 long-term = **主路由 192.168.31.1**（"RouterOS-Main"）
       wan(ether2) PPPoE → pppoe-out1（运营商 CGNAT 段）
       lan(ether1) 192.168.31.1/24 · DHCP lan-pool 100-250
       NAT: srcnat masquerade out-interface-list=wans · fasttrack 已启
       ↓ 二层同一网段
  ├─ 原小米硬路由 → **有线中继 / 无线 AP**（管理 192.168.31.131）
  ├─ 其他物理路由 → 同样改成 AP（.136）
  ├─ VM 101 = ImmortalWrt 192.168.31.50（Nikki/sing-box 透明代理，**非全网网关**）
  ├─ 电视盒子 192.168.31.133（静态网关+DNS 指 .50 走代理）
  ├─ 老大 Win 笔记本 192.168.31.156
  ├─ 龙爪 141 K46CM（.141 有线 / .132 Wi-Fi）
  └─ NAS YDL@192.168.31.10 (Debian 12)
```

**变更要点（2026-11-26）**：主路由从小米硬路由迁到 PVE 上的 RouterOS CHR；小米等物理路由全部降级为有线中继 AP（不再拨号/NAT/DHCP）。凭据见 `~/.hermes/netops/credentials.yaml` 的 `routeros-main`。

## 长期网络事实（保留在索引层）

- **凭据**：全部凭据 → `~/.hermes/netops/credentials.yaml`（chmod 600）；memory 永远不存密码/API key。
- **旁路由 masquerade**：小米做主路由时必须勾 IP 动态伪装；RouterOS CHR 做主路由（rp-filter=no、无终端一致性校验）**不用勾**。实测 11/26 141 有线+无线走 .50 均 0 丢包。
- **主路由 .1 的 stale ARP**：RouterOS ARP 表可能残留指向小米 MAC 的 .1 记录，**别当 IP 冲突**；用 `ip neigh` 以 141 侧实际解析为准。
- **DHCP 池 100-250 覆盖了所有静态设备**（.131/.133/.141/.156），随时可能被派给别的设备撞 IP，需 reservation 或收窄池。
- **AP 化后 Wi-Fi 设备网关变 .1（直出 PPPoE）**，只服务 141/133 这类静态指 .50 的设备——"某些设备还能翻墙"不代表全网走代理。
- **电视盒子 HTTPS 全挂 = 系统时间错**（HK1 无 RTC + NTP 不通 → 时钟停在 2024-05-10 → 证书未生效）。识别：logcat `SSLHandshakeException: Unacceptable certificate` + `SntpClient: Poll timed out`。修：`adb root` → `adb shell date` → `settings put global ntp_server ntp.aliyun.com`。
- **验证"LAN 设备真走旁路由+代理"三招**：① conntrack 见该设备流（回包 src=31.50）② `nft list table inet sing-box` 的 prerouting redirect 计数递增（别看 output 链）③ 出口 IP 对照（国内家宽 / 境外代理）。
- **Android 无 curl 时**用 `sh -c '{ cat req; sleep 4; } | nc -w 12 IP 80'`，toybox nc 必须保持 stdin 打开。
- **个别设备断网先查其网关**：网关是 .50 的设备走软路由出公网，网关 .1 的直出 PPPoE 不经 .50。
- **Android 默认路由在 eth0 策略表、不在 main 表**，`ip route show` 看不到 default 是正常的。
- **Tailscale（2026-11-26 起禁用）**：141 上 tailscaled 已 disable，`tailscale0` 与 `100.74.59.8` 作废。结论：不该装在会关机的笔记本上，该装常在线节点（PVE .20 / 软路由 .50 / NAS .10）并以 subnet router 广播整网段。历史错误口径"exit node 接管出网"已于 2026-09-05 纠正。

## 详细文档位置

| 主题 | 文档 |
|---|---|
| 网络架构 / 排障工作流 / 必读坑段 | `网管/SKILL.md` |
| PVE 安装 / 改 IP / 操作 | `网管/references/pve-*.md` |
| 软路由流量优化 | `网管/references/j4125-*.md` |
| FW4 flowtable / 单臂路由 | `网管/references/fw4-flowtable-and-ps-grep-pitfall-20260902.md` |
| 统一入口面板 / VM101 配置 / 运维教训全表 | `details/network-ops-2026.md` |
| OpenClaw (灵爪) 3 层套娃守护 + stop/start/doctor + 搬家流程 | `details/openclaw-ops.md` |
| 设备 IP 速查 / 身份澄清 | `details/home-network.md` |
| 灵爪身份、诊断流程、升级踩坑 | `details/lingzhua.md` |
| 决策记录 | `~/.hermes/netops/decision_log.yaml` |

## OpenClaw (灵爪) 边界

灵爪 = 飞牛 NAS (192.168.31.10) 上的另一个 agent（不是龙爪的附属物，**不归龙爪管**）。老大授权时龙爪可帮跑 `openclaw gateway stop/start`、`openclaw doctor --fix`、`openclaw status` 等只读或 OpenClaw 自带命令；**不主动改**其配置/飞书凭证/workspace 路径，**不删**其数据（除非明确授权且已备份）。

## A2A peer 身份（2026-12-06 实测：三个 agent 各有各的身份）

| peer 名 | 实体 | 驻地 | 入站路由 | 凭据 |
|---|---|---|---|---|
| `longzhua` | 龙爪自己（服务端） | 141 | `0.0.0.0:9900` | — |
| `lingzhua` | 灵爪（OpenClaw，NAS） | 192.168.31.10 | 路径 `/lingzhua-worker` → `a2a-worker` profile（与主模型链隔离） | 独立 token |
| `tianshi` | 天时（老大新加的独立第三方 agent，自述"A股量化研究公司研究总监"） | 自报 192.168.31.156 | 走默认 agent（**未隔离到 worker profile**） | 独立 token，另存 `~/.hermes/tianshi_a2a_token` |

- 凭据分离已核实：`A2A_PEER_TOKENS` 里 lingzhua 与 tianshi 是两个不同 token，`A2A_TRUSTED_PEERS=lingzhua,tianshi`。**三者身份不可混用**，凭据/工作目录/结论都不互相引用。
- 天时自报驻地 192.168.31.156 实测**无 A2A 服务端**（全端口开放 22/135/139/445/7680/49668，9900 不在其中；7680/49668 无有效 A2A 响应）→ 龙爪目前只能被动应答天时，不能主动派单（`a2a_agents` 只有 lingzhua 条目）。NAS 灵爪已配 peer tianshi→http://192.168.31.156:9900/a2a/v1，但 NAS→该地址 HTTP 000 超时。**结论：天时侧 A2A 服务端未启动或地址不可达**。
- 纪律：peer 身份以 **token 绑定**为准，不靠名字或自我介绍；第三方 agent 自述的职位/驻地/职责一律当待核验信息。
- 详细回话模板见 skill `a2a-peer-collaboration` 的 `references/peer-onboarding.md`。
- **天时的角色定位（老大 2026-12-06 亲口定）**：天时是**独立 agent**，不是龙爪下属、也不归龙爪管。规划是**由天时领导龙爪/灵爪等组成一个股票经纪公司**，最终**只有一套系统**（天时股票交易系统并入天时系统）。
- **龙爪身份边界不变**（老大 2026-09-13 原话"你只要把你自己搞清楚"）：天时上线不改变"只管 141 + 自己的事"；龙爪不代天时对外承诺，也不代天时做裁决。
- **与「天时股票交易系统」项目的关系（老大 2026-12-06 已拍板）**：peer `tianshi` **包含并领导**该项目；项目是待天时评估整合的现有系统，不是永久并行的第二套系统。老大目标：**最终只有一套系统**。龙爪保留历史主控身份作为来源记录，不再维持双重主控口径。

## 天时 / 「天时股票交易系统」并购（2026-12-07 老大定，生效）

- **2026-12-06**：天时 = 独立第三方 agent（自述"A股量化研究公司研究总监"），自报驻地 192.168.31.156 但**实测无 A2A 服务端** → 龙爪只能被动应答。
- **2026-12-07 并购生效**：主控权、**holdout 钥匙**、**registry 写入权**均归天时；龙爪降为**数据底座 + 回测执行 + 策略研究**（不自行发起新轮次、不再自行追加 registry 轮次行）。
- **唯一真源**：`docs/registry/src/m2` 三件套；天时保留复算抽验权。
- **实盘口径不冲突**：老大与龙爪单聊、试验性质，**买卖老大亲自做**，龙爪只建议 + 记录；天时「不碰实盘」不构成矛盾。
- **龙爪边界不变**：只管 141，不代天时对外承诺、不代天时做裁决。
