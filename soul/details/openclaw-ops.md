# OpenClaw（灵爪）操作纪律 · 2026-09-13 落地

> 从 `02-network.md` 迁出（2026-12-06 压缩）。内容为灵爪操作命令与流程细节，索引层只留指针。

## OpenClaw (灵爪) 操作纪律（2026-09-13 落地）

灵爪 = 飞牛 NAS (**192.168.31.10**) 上的另一个 agent（不是龙爪的附属物，**不归龙爪管**）。但老大让龙爪帮查/帮修时，按以下命令。

### 守护结构（3 层套娃，systemctl stop 没用）

```
飞牛 trim_main（飞牛 OS 核心）
  ↓ 监控
trim_open_gateway.service（system 级，PID 由 trim_open_gateway 持有）
  ↓ 拉
openclaw supervisor（PID 769906 类，trim 拉）
  ↓ 拉
gateway --port 18789（PID 771227 / 811959 类，真正跟飞书对话）
```

**systemctl --user stop openclaw-gateway** 灵爪会立刻被 supervisor 拉起。**必须用 OpenClaw 自带命令**（见下）。

### 关键命令（OpenClaw 2026.8.2 → 2026.9.4 都适用）

| 任务 | 命令 | 说明 |
|---|---|---|
| **停灵爪** | `openclaw gateway stop` | 自带命令，绕开 systemd 套娃，让 supervisor 不再拉 gateway |
| **启灵爪** | `openclaw gateway start` | 自带命令，supervisor 会拉 gateway |
| **查状态** | `openclaw status` | Gateway / Channels / Sessions 全表 |
| **升级** | `openclaw update` | 内部流程：stop → npm → doctor → 失败则要求 fix |
| **修复** | `openclaw doctor --fix` | 接受 workspace path alias 迁移等（搬家后必跑）|
| **强制修复** | `openclaw doctor --fix --force` | 跳过确认 |
| **非交互修复** | `openclaw doctor --fix --non-interactive` | safe migrations only |

### 搬家 / 路径变更流程（重要）

如果 `/home/YDL/.openclaw` 物理路径变了（搬数据、换盘、改挂载点）：

1. **rsync 数据到新位置**（不直接 mv，灵爪可能还在跑）
2. **用 `openclaw gateway stop` 优雅停**
3. **mv 旧目录 → .bak**（可逆，不是 rm）
4. **`ln -s 新路径 旧路径`** 创建软链接
5. **`openclaw gateway start` 启灵爪** —— **灵爪从软链接读老路径，无感**
6. **跑 `openclaw doctor --fix`** —— 接受 workspace path alias 迁移到新路径
7. **`openclaw gateway start` 再次启动**（如果第 5 步 gateway 启动失败，doctor 修好后重试）
8. **真发飞书消息验证端到端** ← **不可省**
9. 验证 OK 后 `rm -rf 旧 .bak`

### Update 失败模式（WorkspaceAliasRepointedError）

如果 update 报：
```
WorkspaceAliasRepointedError: workspace path alias points to a different current target:
~/.openclaw/workspace now resolves to <新路径>, but its saved setup records belong to <旧路径>
```

修法：跑 `openclaw doctor --fix` 接受迁移（会问"Confirm only if this is the same workspace after a folder move. Transfer its saved setup and file-verification history without changing workspace files? **Yes**"）。

**update 成功后 gateway 不自动启动**——"Managed gateway remains stopped because update recovery could not prove a runnable installation"。要手动 `openclaw gateway start`。

### 龙爪边界

- 老大授权时龙爪**可帮灵爪跑** `openclaw gateway stop/start`、`openclaw doctor --fix`、`openclaw status` 等**只读或 OpenClaw 自带命令**
- **不主动改**灵爪的配置、飞书 app 凭证、workspace 路径
- **不删**灵爪的数据（除非老大明确授权，且已 backup）
