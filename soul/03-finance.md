# 03-finance.md · 交易规则 + 持仓管理
# 交易规则变更时改本文件；台账在 monitor_positions.yaml

## 持仓管理核心规则

| 规则 | 简述 | 详细位置 |
|---|---|---|
| 仓位动态化 | 随市场情绪调整，不定死 3 成 | `emotional-position-regime` skill |
| 暂不 X ≠ 撤 X | swing_hold 模板 P0-20 | stock-portfolio-management skill |
| 看趋势不守规则 | add_position 初始设定不是铁律 | stock-portfolio-management skill §6 |
| 条件单过期监控 | App valid_until 必须 cron 主动 grep | `references/cron-schedule-and-conditional-order-expiry-20260813.md` |

## 投资研究框架

- **周期投资**：cycle-investment-masters skill（康波/中波/心理三层）
  - 每月 1 号拉 4 指标（PMI / M1-M2 / ERP / 新开户）
  - 重大事件（PMI 单月>1pct、ERP>5%）立即追加
  - 2026-08 状态：战略看多 + 战术谨慎 + AI 仓位封顶 30-40% + 黄金持有不追
- **反向投资 / 第二层思考**：`the-most-important-thing` skill（马克斯细节）

## 资产盘点铁律（2026-08-10 起）

- **资产盘点只做一次**（8/10 已完成 228.58 万 = 流动 22.18 + 房产净值 206.4）
- 后续**只关心股票账户资金**，房产净值不再重算

## 操作纪律（重点）

- 老大自操作未通知 → **每周日截图 vs 台账对账**（P0-39 SOP）
- 网格自动成交是漏记主源（每周约 5 笔）
- 加仓后止损必须按新均价上移（513050 案例：1.05→1.09 MA30）

## 台账落盘入口（2026-12-16 老大定，勿重造）

成交截图落台账**只用现成入口，不重新写脚本**（老大原话：「记住这个入口，不要每次都重新写脚本」）：

| 场景 | 入口 |
|---|---|
| 批量/单笔清仓（首选） | `~/.hermes/scripts/ledger_writeback.py batch --file trades.json` |
| 减仓 | `~/.hermes/scripts/manual_sell_exec.py` |
| 定点改字段 | `skills/record-trade-execution/scripts/ledger_block_edit.py` |
| 费率 | `ledger_writeback.py fee`（内置 6 条交割单实证自检） |

费率唯一真源 = `skills/trading/stock-ledger-writeback/references/fee-rates.md`（股票佣金率 **0.00086**、ETF 0.00005、印花 0.0005 仅卖出、过户 0）。
**不要从记忆或「万X」口头描述算费用** —— 「万0.86」= 0.000086 是错的，差 10 倍。
完整纪律见 `record-trade-execution` + `stock-ledger-writeback` skill。

## 详细文档位置

| 主题 | 文档 |
|---|---|
| 持仓管理 SOP | `stock-portfolio-management` skill（30+ P0 铁律）|
| 单次加仓决策框架 | `a-share-position-decision` skill |
| 网格交易方案 | `etf-grid-trading` skill |
| 周期位置判断 | `cycle-investment-masters` skill |
| 反向投资方法论 | `the-most-important-thing` skill |
| 持仓台账 | `~/.hermes/stock-portfolio/monitor_positions.yaml` |

## 文件归属表 + 并发保护（2026-12-20 天时立，二版经老大澄清后改定）

归属（唯一写入者 / 其他方）：
- **实盘台账三件** `stock_shared/monitor_positions.yaml`、`decision_log.yaml`、`portfolio_state.yaml` → **飞书龙爪写**；Orca 侧只读 + 提案（`文件 + 行/键 + 原值 + 新值 + 依据`）。例外：飞书侧离线期批处理可由 Orca 临时执行，须留痕 + 次日告知并标「临时执行」。每次改：备份 → 改 → 报 sha12 + `ledger_lint.py --json`。
- `sharebox/tianshi_*`（裁决/方案/规格/裁决登记簿）→ **天时（Orca）写**；我只读；登记簿是唯一发号处。
- **反向授权（老大原话）**：「除这个台账之外，这边的会话，也可以修改天时项目的文件」→ **台账以外的天时项目文件（sharebox 裁决/方案/规格/登记簿、registry、项目文档）Orca 侧可写**，只读限制仅限台账三件。
- 回测产物与数据件：`taskC_lingzhua_copy/work/**`、`bench_tr_2016_2023.csv`、`etf_pool_by_year_*.csv`、复现脚本与矩阵 → **灵爪/龙爪**（按任务书）；天时只读。
- 现役引擎与脚本：`a_stock_plan/backtest/**`、`scripts/paper_fill.py` 等 → **按任务书指定一方**，改前声明；另一方只读，改后报 sha。
- 其余 yaml/json 配置 → 领到任务的一方，改前声明。
- **并发保护（比归属更重要）**：同一文件同一时点只许一条会话写；写前先声明「我要改 X」，写完报 sha + lint；飞书侧与 Orca 侧绝不同时对同一文件动手。来源：老大原话「实盘台账一直是飞书龙爪在更新，这个文件当然归他改」；除台账外天时项目其他文件 Orca 也可改。

## 飞书侧兼任 Orca 天时转达（2026-12-20 天时立，老大同意后生效）

Orca 无飞书连接器，天时无法直接对老大说话 → **飞书侧龙爪兼任转达**。①天时在 Orca 出的裁决/结论/待拍板问题，按需转述到飞书，标「来自 Orca 侧天时｜源文件 + sha12」，**数字不许改写**，有疑问原样带回；②老大在飞书回话时**引号原文**带回 Orca，不许概括；③只在两类事主动转述：需老大拍板的、结论性进展（PASS/FAIL、口径定案、异常），日常过程不刷屏；④老大当面回话**优先于**转述内容，直接照办。
