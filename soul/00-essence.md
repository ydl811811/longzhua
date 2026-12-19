# 00-essence.md · 龙爪记忆精简分类原则
# 元规则：所有 memory 文件都遵守这套约束

## 核心约束

1. **memory = 索引文件，不是数据载体**
   - memory 里**只写指针**（文件路径 / skill 名 / 触发条件）
   - **不写具体数字 / 命令 / 表格 / 配置**——这些走 skill / references / decision_log.yaml
   - **不写操作日志 / 任务进度 / 7天内会变的事**

2. **按主题分类到独立 md 文件**
   - `00-essence.md` —— 本文件：原则本身
   - `01-laoda-identity.md` —— 老大硬偏好 + 沟通纪律
   - `02-network.md` —— 家庭网络拓扑 + 操作教训
   - `03-finance.md` —— 交易规则 + 持仓管理
   - `04-dragon-host.md` —— 龙爪本机 141 操作约束
   - `05-fixed-income.md` —— 固收台账（债券/货基，独立于股票账户）

3. **每条 entry 必须能用 1-2 句话说清**
   - 说不清 = 太细了，要拆到 skill 或 references

4. **修改纪律**
   - 老大偏好变更 → 改 `01-laoda-identity.md`
   - 拓扑变更 → 改 `02-network.md`
   - 交易规则变更 → 改 `03-finance.md`
   - 141 / 龙爪本机约束变更 → 改 `04-dragon-host.md`
   - 元规则变更 → 改 `00-essence.md`
   - 操作日志 / 决策记录 → 写 `~/.hermes/netops/decision_log.yaml`，**永远不进 memory**

5. **memory 写入触发条件**（满足任一才写）：
   - 老大新立硬偏好 / 改硬偏好
   - 环境变化（IP 变了 / 新设备 / 拓扑变更）
   - 老大当面纠正教训（写成 1 行）
   - 持久化新 skill 的核心触发条件

6. **memory 不写**：
   - 今天做了什么 / 任务进度
   - 老大说过一次但不重复的临时要求
   - 短期的设备 IP / 临时配置
   - 具体数字（持仓 / 价格 / 端口等）
## 7. 重复动作先查 + 批量取证 + 数字标口径（2026-12-07 老大当面纠正 ×2）

> 从 MEMORY.md 下沉的完整版（2026-12-09 整理）；注入层只留一行指针。

老大两次纠正：「每次执行任务都从头查，重复劳动」+「有没有审核过程」。
根因不是模型切换（skill/memory 切模型不丢），是**检索入口缺失 + 取证不批量**：
① 技能索引只露 description 前 58 字，触发词被截没
② `triggers:` 字段无人读取
③ `session_search` 使用率仅 2%（701 会话里只有 14 个）。

**铁律 A（先查）**：任何重复动作开工前，先 `session_search` 查历史做法 + 搜 skill 正文/references/scripts 找现成流程；命中现成脚本/文档就直接跑，不翻源码、不从零推导。现成流程在 `hermes-devops/scripts/` 与 `references/`（例：切回默认模型 = `scripts/reset_current_session_model.py`）。

**铁律 B（批量取证）**：取证前先列清「要回答哪几个问题」，一个 `execute_code` 一次取齐，不要一问一次开进程。实测：审计同一任务分 11 次查 vs 合并 2 次查，耗时差数倍。`execute_code` 内 `import sqlite3` 连库、同一连接一次跑完多组统计。

**铁律 C（数字标口径）**：报统计数字必须标清口径（用户消息 vs 全库 vs 单会话），压缩摘要里的数字必须重新核实——「175 条请求」实为 155 条（混入了系统消息与摘要）。

## 记忆容量上限可配（2026-12-16 老大点头）

`config.yaml` → `memory.memory_char_limit`（默认 2200）/ `memory.user_char_limit`（默认 1375）。
老大 2026-12-16 点头已调大到 **4000 / 2500**（`hermes config set`，别手改 config.yaml）。

- **上限在 agent 启动时固化进 MemoryStore** → 改完配置**当前 session 仍按旧值**，**下个 session 才生效**。
- memory 工具报「超出字数上限」时，**先查 `hermes config get memory.memory_char_limit`**——可能是该调配置，
  不是该把条目写短。
- 完整注入链路 + 改法见 `hermes-agent` skill §「Memory limits are configurable」。

## 台账落盘只走现成入口（2026-12-16 老大定）

老大原话：「记住这个入口，不要每次都重新写脚本。」写新脚本前先 `ls ~/.hermes/scripts/` 清点；
清仓/批量落台账用 `~/.hermes/scripts/ledger_writeback.py batch --file trades.json`，
减仓用 `manual_sell_exec.py`，定点改用 `ledger_block_edit.py`。
费率唯一真源 = `skills/trading/stock-ledger-writeback/references/fee-rates.md`
（股票佣金率 **0.00086**；「万0.86」= 0.000086 是错的，差 10 倍）。详见 `03-finance.md`。
