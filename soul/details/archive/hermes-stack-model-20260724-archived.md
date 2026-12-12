# Hermes 工具栈 · 模型/套餐/fallback 历史片段（2026-07 归档）

> 2026-12-09 整理下沉。这些是 7 月旧信息：
> - 旧 fallback 链 MiniMax→sensenova→deepseek（**已作废**，现行见 config.yaml）
> - MiniMax 490 元年套餐细节（套餐已变）
> - NVIDIA proxy 实验（已放弃，不在 fallback 链）

---

## 🎯 模型偏好（2026-07-18 老大明说）

- **当前会话使用哪个模型 → 不进 memory**（频繁切，存 memory 立刻过期反成误导）。
- 老大频繁 `/model sensenova/glm-5.2` / `/model claude-opus-4-8` 切换 → **别存具体模型名**。
- 具体说"我是哪个模型"时 → `curl 验证`（session header 不可信），详见 skill `llm-identity-verification`。
- 但"用户爱切模型 / 切模型频率高"这个偏好可以放（提示别存具体模型名）。
## 🔄 Fallback chain 配置（2026-07-24 老大拍板）

**问题**：MiniMax-M3（minimax-cn）有 5h 限额，老大每次用超都要手动切模型，麻烦。

**解决方案**：用 Hermes 原生 `fallback_providers` 链，自动 failover：
```
Primary:    MiniMax-M3              (via minimax-cn)          ← 平时
Fallback 1: deepseek-v4-flash      (via custom:sensenova)    ← 限额触发
Fallback 2: deepseek-v4-flash      (via deepseek)            ← sensenova 也挂了
```

**触发条件**：429 rate-limit / 529 overload / 503 service / 网络连接失败。

**配置位置**：`~/.hermes/config.yaml` 的 `fallback_providers` 列表。

**查看命令**：`hermes fallback list`

**配置修改方式**：CLI `hermes fallback add/remove/clear`（需要 TTY），或 Python API：
```python
from hermes_cli.config import load_config, save_config
cfg = load_config()
cfg["fallback_providers"] = [
    {"provider": "custom:sensenova", "model": "deepseek-v4-flash"},
    {"provider": "deepseek", "model": "deepseek-v4-flash"},
]
save_config(cfg)
```

⚠️ **老大偏好**：不要主动测试 fallback 触发（不要手动触发 429），等限额自动触发。

## 💳 老大 MiniMax-M3 套餐信息（2026-07-24）

- **套餐**：年套餐 490 元（不限量 token，按 5h 限额窗口）
- **provider**: minimax-cn (api.minimaxi.com)
- **model.default**: MiniMax-M3
- **限额口径**：5h 滚动窗口（基于 RPM/TPM，不是 token 总额）
- **fallback 链**：MiniMax → sensenova/deepseek-v4-flash → deepseek/deepseek-v4-flash
- **用法**：每次消息 + 工具调用 = 一次 API 请求；thinking mode 消耗 token 多 3-5 倍

**操作意义**：
- 不是"用超就完"（年套餐不限量）
- 是"5h 窗口内 RPM/TPM 触顶" → fallback chain 自动接管
- 老大**手动切换模型的原因**：触发 5h 限额后想用更稳的，等下个 5h 窗口恢复（不是为省钱）

## 🎮 NVIDIA OpenClaw Proxy 状态（2026-07-24 实测）

**地址**：`http://localhost:5002/v1`（systemd `nvidia-proxy.service`，PID 1399，10 天 16 小时稳定）

**实测结果**：
- ✅ 进程稳定运行
- ✅ `/v1/models` 返回 121 个免费模型
- ✅ 5 个 key 全部加载
- ❌ 5 个 key 全部被 NVIDIA 后端限流 `Worker local total request limit reached (48/48)` 或更高（685/48）
- ❌ 纯 API 直连也 503（验证是 NVIDIA 后端问题，不是 proxy bug）
- ⚠️ proxy 有 1 个次要 bug：bytes 序列化错误（处理 503 响应时偶发）

**老大 key 来源**：自己注册的 NVIDIA 账号（未泄露给其他人）

**用量对比**：
- 本机 10 天 16 小时只发 16 次请求
- NVIDIA 后端却报 685/48 限流（远超本机用量）
- **可能**：NVIDIA 后端的"48 worker"是**账户全局并发数**，而不是本机用量
- **解释**：5 个 key 是同一 NVIDIA 账户下的 —— 任何 1 个 key 触发限流，其他 key 也跟着报限流

**2026-07-24 晚**：老大回家重新申请新 key，验证是否能用
- 如果新 key 能用 → 改 `/etc/systemd/system/nvidia-proxy.service` 加新 key
- 如果新 key 仍 503 → NVIDIA 账户整体被封，需要等 24-72h 恢复

**fallback 链现状**：MiniMax-M3 → custom:sensenova/deepseek-v4-flash → deepseek/deepseek-v4-flash
- nvidia-proxy **不在 fallback 链里**（只是 `custom_providers` 列表中的备选）
- 实际**不影响**当前对话
