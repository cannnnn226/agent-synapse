# 无界面派单的执行与验收

用 `synapse run` 发起一次任务。调用方用返回的 `task` 读取正文，即使目标没有可复用的会话 ID，成功任务也能通过 `synapse result <task>` 验收。

## 选择执行通道

命令行的 `synapse run` 和 MCP 的 `synapse_run` 共用同一条路由。用户配置生效时，建单和执行前各检查一次。`auto` 使用执行前核准的目标方式，显式参数与当前配置冲突则拒绝启动。任务中的 `requestedTransport` 保存原始请求，`transport` 记录实际选择的通道。

| `--transport` | 选择方式 |
| --- | --- |
| `auto` | 配置为 `cli` 时只运行原生 CLI。配置为 `acp` 时按单次指定、配置、内置命令的顺序选择 ACP。缺少命令的**新任务**可以用受支持且已安装的 acpx。两种配置之间不自动切换。 |
| `acp` | 只启动解析出的 ACP 命令。缺少命令时报 `missing_acp_command`。 |
| `cli` | 直接运行原生 CLI，即使本机已装 acpx。 |
| `acpx` | 只用 acpx。缺少程序或目标不支持时分别报 `missing_acpx` 和 `unsupported_acpx_agent`。 |

没有启用路由约束时，`auto` 保留原有探测顺序，优先选择 ACP 命令，再为新任务选择可用的 acpx 或原生 CLI。选中的程序执行失败就返回错误，不尝试第二个程序。

### 注册独立的 ACP 服务

给自定义服务起一个独立名称。命令会在本机执行，只配置可信的程序。

```sh
synapse config set-acp --agent example --cmd "$HOME/bin/example-acp"
printf '%s\n' '请概括给定文本。' | synapse run --to example --transport acp
```

注册后，`--transport auto` 和 `--transport acp` 都能使用这条命令。MCP 对应 `synapse_config` 的 `set-acp` 操作和 `synapse_run`。策略按以下顺序生效。

1. `disabledAgents` 中的目标一律拒绝执行。
2. 独立名称先遵守 `agentWakeModes` 中的单项设置，再遵守 `defaultWakeMode`。两项均未指定或为 `auto` 时，才从有效的 `acpCommands` 推断 `acp`。注册命令不会覆盖内置 Agent 的默认方式。
3. 用 `synapse config set --agent example --mode notify` 阻止协议执行。重新注册命令仍保留限制。用 `--mode auto` 解除该单项设置，恢复按全局策略和命令选择。

### 为 Gemini 选择新任务的执行方式

```sh
synapse config set --agent gemini --mode cli
synapse run --to gemini --transport auto --prompt "概括项目结构"
```

MCP 调用 `synapse_config` 时可传 `{"action":"set","agent":"gemini","mode":"cli"}`。此时新任务只用 `gemini -p`。切到 `acp` 后，`auto` 按 ACP 策略执行。指定 `gemini:<session>` 在 CLI 模式下会返回 `session_resume_unsupported`。向 Gemini 原会话 `send`、`reply` 或回传时，缺少可靠绑定会返回 `cli_session_binding_unsupported`，不会新建会话、改走 ACP 或发送通知。

在 `synapse agents` 和 `synapse_agents` 的 `protocolRuntimes.agents` 中，`supportsCliRun` 表示支持用 CLI 发起新任务，`supportsCliWake` 表示支持 CLI 原会话回传。分别查看 `cliBinary` 和 `recommendedTransport` 以确认本机程序和当前策略建议。路由禁止协议执行或选定协议缺少可用程序时，推荐值为 `null`。策略拒绝原因见 `protocolRunBlockedReason`。自定义 ACP 命令的可执行性由启动结果确认。

## 会话归属与失败处理

- 给 `--to <agent>:<session>` 指定会话后，ACP 把 ID 交给服务端核对。原生 CLI 的续跑目前只接入 Claude 与 AGY。其他原生命令和 `acpx exec` 会返回 `session_resume_unsupported`，避免另开任务冒充续跑。
- 新任务优先采用 Codex 标准错误流中的唯一会话回执。缺少回执时，只有前后快照能推断出唯一新增会话才填入 ID。快照是启发式判断，不能证明会话所有权。并发时请按任务 ID 取结果。
- ACP 忽略标有其他会话 ID 的消息片段。`session/prompt` 终态必须显式携带 `stopReason` 或 `stop_reason` 字符串字段且值为 `end_turn`（两字段并存时须同为 `end_turn`）；字段缺失（`acp_missing_stop_reason`）、非字符串或纯空白（`acp_invalid_stop_reason`）、两字段取值矛盾（`acp_conflicting_stop_reason`）、非 `end_turn` 取消/截断（`acp_incomplete:<reason>`），以及终态会话不匹配、异常中断和空结果一律判失败且清空正文，不交付已收到的半截流式片段。自定义服务应返回明确的 `stopReason=end_turn`（或等价 `stop_reason=end_turn`）和有效文本。

## 超时与进程回收

POSIX 上，ACP 的初始化、发请求和读响应共用本次任务的超时，等待期间同时读取诊断流。超时或 Python 中断时，Synapse 先向本次启动的进程组发送 TERM，再向残留进程发送 KILL。清理可能使实际返回时间略长于设定的超时。主动脱离进程组的引擎需要由启动它的适配器负责回收。强制杀死调度进程时无法保证清理完成。

## 离线复验

在仓库根目录执行 `python3 -B -W error -m unittest discover -s tests -v`。通道与会话用例见 [路由测试](../tests/test_protocol_routing.py)，进程组用例见 [清理测试](../tests/test_cli_cleanup.py)。两组夹具都不调用真实 Agent。
