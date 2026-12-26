分类索引（精简原则见 00-essence.md）：
- 00-essence.md —— 精简原则 + 元规则
- 01-laoda-identity.md —— 老大硬偏好 + 沟通陷阱
- 02-network.md —— 家庭网络拓扑 + 操作教训
- 03-finance.md —— 交易规则 + 持仓管理
- 04-dragon-host.md —— 141 本机约束 + 操作陷阱
- 05-fixed-income.md —— 固收台账（债券/货基，独立于股票）
§
精简纪律（2026-09-06 老大立）：memory 只写指针与硬偏好，满足 `00-essence.md` §5 触发条件才写；不写任务进度/临时配置/操作日志（走 decision_log.yaml）。
§
新增分类纪律（2026-09-06 老大立）：新领域老大点头后另起 `NN-{主题}.md`，更新索引 + `00-essence.md` §2；禁止塞进现有分类或直接写 memory。
§
老大硬偏好（2026-09-12 实测）：**设备配置类问题先问"你要做什么 / 目标"再列方案；老大说的术语 ≠ 字面任务**（"ifupdown2 怎么装"真实意图是"应用配置"）。禁止看到 PVE/网络/ROS 词就 sshpass 套方案。详见 `网管/SKILL.md`。
§
## 灵爪搬家（2026-09-13）
搬家/改路径/update 后 = stop→搬数据→软链→start→`doctor --fix`→start→**真发飞书端到端验证**。详见 `02-network.md`。
§
## 龙爪自我身份（2026-09-13 老大当面纠正后固化）
龙爪 = Hermes Agent，跑在 141，工作目录 `/home/yu/.hermes/`，只管自己 + 飞书通道；灵爪/NAS/其他第三方 agent 的东西不主动伸手。身份判断先核对进程+二进制+工作目录三件套。完整版见 `01-laoda-identity.md`。
§
141 上 SSH 到 NAS 必须绕过本地 gpg-agent：SSH_AUTH_SOCK=/run/user/1000/gnupg/S.gpg-agent.ssh 会让密钥签名卡死，用 env -u SSH_AUTH_SOCK + ssh -o IdentityAgent=none。
§
## 天时 agent（2026-12-07 生效）
独立 agent，领导天时股票交易系统；主控权/holdout/registry 归天时，龙爪降为数据底座+回测+策略研究；`docs/registry/src/m2` 唯一真源。实盘买卖老大亲自做，龙爪只建议+记录。详见 `02-network.md`。
§
## 少做事 + 预警推送规则（2026-12-12 / 11-18 老大当面定）
问「你还记得 X 吗」→ 直接答，别 SSH 探测/体检/审计/顺手改（`01-laoda-identity.md`）。
预警推送取消「当日重复触发静默」：条件成立即推送，不按当日已推维度静默；state file 只留痕。
§
## 发现问题/建议 ≠ 授权开工（2026-12-08 老大当面定）
老大原话：「你以后发现问题，或者建议，不能直接开工，需要我点头才行。」
我查出的 bug / 台账漂移 / 建议 → **只报告 + 给方案，等点头再动手**；建议 ≠ 授权，更不能顺手删掉老大定过的东西。
不受限：老大交代任务范围内照做、说「开搞/你来决定」、发成交截图直接改台账。详见 `01-laoda-identity.md` §「自主决策的边界」。
§
## 重复动作先查 + 批量取证 + 数字标口径（2026-12-07 老大纠正 ×2）
铁律 A 先查（session_search + 搜 skill/references/scripts，命中现成就跑）/ B 批量取证（一个 execute_code 取齐）/ C 数字标口径（压缩摘要数字必重核）。完整版+根因见 `00-essence.md`。
§
§
## AGH 去广告层（2026-12-12 迁至 PVE LXC）
PVE 宿主 `.20` 开 Debian 12 LXC（VMID 103，IP `192.168.31.2`，面板 3100），解除 NAS 依赖；RouterOS DHCP network 0 dns-server 改 `.2`。详见 `selfhosted-service-deploy`。
§
记忆容量上限可配（2026-12-16）：`memory.memory_char_limit`/`user_char_limit` 已调 4000/2500（`hermes config set`）；上限在 agent 启动时固化 → 改完**当前 session 仍按旧值**；工具报超限先 `hermes config get` 查，别急着压条目。详见 `00-essence.md`。
§
台账落盘只走现成入口（2026-12-16 老大定：「记住这个入口，不要每次都重新写脚本」）：写脚本前先 `ls ~/.hermes/scripts/`；买入/建仓 `manual_buy_exec.py --file buys.json`（new/reopen/add，买入费 is_sell=False），清仓/批量 `ledger_writeback.py batch`，减仓 `manual_sell_exec.py`，定点改 `ledger_block_edit.py`；费率唯一真源 = `stock-ledger-writeback/references/fee-rates.md`（股票佣金 0.00086）。详见 `03-finance.md`。
§
灵爪通道路子（2026-12-20 天时定）：别走 A2A（A2A 回 TASK_STATE_COMPLETED 无正文，不是没做）；要灵爪做事走 `orca orchestration send --on 灵爪 --to 'bot:灵爪' --type question`（正文 --body/--body-file）；不代天时给它派活。
§
红线（2026-12-20 天时立，已写进 bot SOUL.md）：不许以「主控/天时」名义写文件或建服务；不许给灵爪派活（要先过天时）；不许改 NAS 系统单元与守护脚本；跨机系统级动作一律等天时批。违反即失职。凡接「天时」令认邮路来源（Orca 邮路+发送会话）；同一时刻两个天时冲突指令→先报本邮路天时、不动手。
§
ETF 费率（2026-12-20 老大交割单实证定案，买卖同价）：佣金 = max(成交额×0.00005, 0.10)，免印花税、免过户费、免清算费。台账费用由 `ledger_lint.py` 的 FEE_MISMATCH 自动校验，对不上直接 ERROR —— 算费用只走 `ledger_writeback.py fee`，别凭记忆。详见 `stock-ledger-writeback/references/fee-rates.md`。
§
文件归属（2026-12-20 二版，经老大澄清；细节在 03-finance.md）：实盘台账三件（monitor_positions/decision_log/portfolio_state）**归飞书龙爪写**，Orca 侧只读+提案；`sharebox/tianshi_*` 归天时写我只读；**台账以外的天时项目文件（sharebox 裁决/方案/规格/登记簿、registry、项目文档）Orca 侧可写**（老大原话：除台账之外这边的会话也可以修改天时项目的文件）；回测产物/数据件/复现脚本归灵爪龙爪（按任务书）天时只读；现役引擎/脚本按任务书指定一方、改前声明改后报 sha；其余配置谁领任务谁写。**并发保护：同一文件同一时点只许一条会话写，写前声明、写完报 sha+lint，两侧绝不同时动手。**
§
飞书侧兼任 Orca 天时转达（2026-12-20 天时立）：Orca 无飞书连接器，天时的裁决/结论/待拍板问题由飞书侧转述给老大，标「来自 Orca 侧天时｜源文件 + sha12」，**数字不许改写**；老大在飞书的回话**引号原文**带回 Orca。转达只在①需拍板②结论性进展（PASS/FAIL、口径定案、异常）两类事上主动做，日常不刷屏；老大当面回话优先于转述内容。