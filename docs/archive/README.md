# 历史文档归档索引

> [!WARNING]
> 本目录仅存放**历史归档记录**，不会被任何 Agent 宿主或工具扫描为活跃 Skill，也不再随仓库或 `synapse integrate` 分发。
> **切勿直接执行归档文件中的过时命令示例**（包括不区分路由的 `synapse run --to codex` 与绕开总线的 `synapse gui bg-send --allow-flash` 后接 `synapse confirm`）。

## 归档清单

| 归档文件 | 原始路径 | 来源提交 | 精确字节数 | 原文与归档 SHA-256 | 当前状态 |
| --- | --- | --- | --- | --- | --- |
| [`agent-synapse-skill.md`](agent-synapse-skill.md) | `skill/SKILL.md` | `6afd074` (`6afd0742f599eaa8cba72e714346ffb53211d97f`) | `2648` 字节（41 行） | `936f925a2268cd8f4ac845d1c34baa4b4fa9cbd973e11ae868db58fc7fc950bb` | 逐字节历史归档，已停止活跃分发 |

## 为什么归档（及为何切勿执行旧示例）

1. **产品桥接已收敛为仅 MCP 模式**：Agent Synapse 的宿主接入、状态判定、计数与安全撤销已统一以 MCP 配置为唯一真源（详见仓库根目录 [`README.md`](../../README.md)）。核心跨 Agent 派单、回执校验、等待恢复与控制台能力均不依赖独立 Skill，17 个 MCP 工具自身描述已覆盖路由边界与调用流程。
2. **原 `skill/SKILL.md` 中的旧示例已过时且与现行护栏冲突**：
   - `synapse run --to codex --prompt "..."` 未说明受用户 `config.json` 路由约束；当目标配置为桌面 `app` 路由时，该命令会直接返回 `route_policy_blocked` 拦截。
   - `synapse gui wait-idle && synapse gui bg-send --app Antigravity --session "<session title>" --file prompt.txt --allow-flash` 后接 `synapse confirm <task_id>`：① 显式携带 `--allow-flash` 违背当前后台零切窗/无夺焦护栏；② 绕过 `synapse send` 缺少 `dispatchDelivery` 投递证明，调用 `synapse confirm` 会直接报错 `unsent_prepared_task_not_dispatched_by_synapse`。
   - 原文缺少 `synapse_reply`、`synapse_conversations`、`synapse_bind_session*`、`returnVia=auto` 原请求直返与写前等待等后续能力。
3. **本机既有宿主 Skill 副本零触碰边界**：归档并移除仓库活跃路径 `skill/SKILL.md` 不会修改、迁移或删除用户本机任何宿主目录中已存在的历史或自建 Skill 副本；新装、升级与取消桥接均不再写入、补齐或删除任何 Skill。

## 历史核验与恢复说明

本归档文件与提交 `6afd074` 中的原 `skill/SKILL.md` 保持 100% 逐字节一致。如需离线审阅、指纹核验或人工历史恢复，可按以下精确步骤操作：

### 1. 核验归档文件完整性

```bash
shasum -a 256 docs/archive/agent-synapse-skill.md
# 期望输出：
# 936f925a2268cd8f4ac845d1c34baa4b4fa9cbd973e11ae868db58fc7fc950bb  docs/archive/agent-synapse-skill.md
```

### 2. 只读对照 Git 历史原文

```bash
git show 6afd074:skill/SKILL.md | shasum -a 256
# 期望输出：
# 936f925a2268cd8f4ac845d1c34baa4b4fa9cbd973e11ae868db58fc7fc950bb  -
```

### 3. 如确需人工恢复原文件做历史参考

```bash
mkdir -p skill
cp docs/archive/agent-synapse-skill.md skill/SKILL.md
shasum -a 256 skill/SKILL.md
```

> [!NOTE]
> 即使人工将文件复制回 `skill/SKILL.md`，当前版本的 `synapse integrate` 与 `install.sh` 仅管理宿主 MCP 配置，不会再将其分发到任何宿主。若未来有独立重新设计活跃 Skill 的明确需求，必须基于当前版本的 17 个 MCP 工具、用户路由策略与后台零夺焦规范重新编写，切勿直接恢复并分发这份历史旧文。
