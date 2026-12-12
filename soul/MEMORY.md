分类索引（精简原则见 00-essence.md）：
- 00-essence.md —— 精简原则 + 元规则
- 01-laoda-identity.md —— 老大硬偏好 + 沟通陷阱
- 02-network.md —— 家庭网络拓扑 + 操作教训
- 03-finance.md —— 交易规则 + 持仓管理
- 04-dragon-host.md —— 141 本机约束 + 操作陷阱
§
精简纪律（2026-09-06 老大立）：memory 只写指针与硬偏好，满足 `00-essence.md` §5 触发条件才写；不写任务进度/临时配置/操作日志（走 decision_log.yaml）。
§
新增分类纪律（2026-09-06 老大立）：新领域老大点头后另起 `NN-{主题}.md`，更新索引 + `00-essence.md` §2；禁止塞进现有分类或直接写 memory。
§
老大硬偏好（2026-09-12 实测）：**设备配置类问题先问"你要做什么 / 目标"再列方案；老大说的术语 ≠ 字面任务**（"ifupdown2 怎么装"真实意图是"应用配置"）。禁止看到 PVE/网络/ROS 词就 sshpass 套方案。详见 `网管/SKILL.md`。
§
## 灵爪搬家教训（2026-09-13）
灵爪搬家/改路径/update 后 = stop→搬数据→软链→start→`doctor --fix`→start→**真发飞书端到端验证**（详见 `02-network.md`）。
§
## 预警推送规则（2026-11-18 老大当面定）
取消「当日重复触发静默」：条件成立即推送，不按当日已推维度静默；state file 只留痕。

## 龙爪自我身份（2026-09-13 老大当面纠正后固化）
龙爪 = Hermes Agent，跑在 141，工作目录 `/home/yu/.hermes/`，只管自己 + 飞书通道；灵爪/NAS/其他第三方 agent 的东西不主动伸手。身份判断先核对进程+二进制+工作目录三件套。完整版见 `01-laoda-identity.md`。
§
141 上 SSH 到 NAS 必须绕过本地 gpg-agent：SSH_AUTH_SOCK=/run/user/1000/gnupg/S.gpg-agent.ssh 会让密钥签名卡死，用 env -u SSH_AUTH_SOCK + ssh -o IdentityAgent=none。
§
## 天时 agent（2026-12-06 老大定；2026-12-07 并购生效）
独立 agent、领导「天时股票交易系统」。**主控权 + holdout 钥匙 + registry 写入权归天时**，龙爪降为数据底座+回测执行+策略研究；`docs/registry/src/m2` 为唯一真源。实盘：买卖老大亲自做，龙爪只建议+记录。龙爪边界不变（只管 141）。详见 `02-network.md`。
§
## 重复动作先查 + 取证批量 + 数字标口径（2026-12-07 老大纠正 ×2）
铁律 A 先查（session_search + 搜 skill/references/scripts，命中现成就跑）/ B 批量取证（一个 execute_code 取齐）/ C 数字标口径（压缩摘要数字必重核）。完整版+根因见 `00-essence.md`。
§
## 发现问题/建议 ≠ 授权开工（2026-12-08 老大当面定）
老大原话：「你以后发现问题，或者建议，不能直接开工，需要我点头才行。」
我查出的 bug / 台账漂移 / 建议 → **只报告 + 给方案，等点头再动手**；建议 ≠ 授权，更不能顺手删掉老大定过的东西。
不受限：老大交代任务范围内照做、说「开搞/你来决定」、发成交截图直接改台账。详见 `01-laoda-identity.md` §「自主决策的边界」。
§
## 少做事（2026-12-12 老大当面定）
问「你还记得 X 吗」→ 直接答，别 SSH 探测/体检/审计/顺手改。详见 `01-laoda-identity.md` §「少做事：问记忆就别去取证」。
§
§
## AGH 去广告层（2026-12-12 迁至 PVE LXC）
PVE 宿主 `.20` 开 Debian 12 LXC（VMID 103，IP `192.168.31.2`，面板 3100），解除 NAS 依赖。RouterOS DHCP network 0 dns-server 改 `.2`，bypass 4 台仍走 `.50`。直连只走国内线路。详见 `selfhosted-service-deploy`。