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

MCP 调用 `synapse_config` 时可传 `{"action":"set","agent":"gemini","mode":"cli"}`。此时新任务只用 `gemini -p`。切到 `acp` 后，`auto` 按 ACP 策略执行。

给 `run` 或 `synapse_run` 指定 `gemini:<完整 UUID>` 时，CLI 只允许在原项目中恢复唯一的历史会话。若检测到同项目的活动终端，返回 `gemini_terminal_required`，无法核实则停止。成功时核对终答中的会话 ID，标记 `targetSessionRoute=cli_history`，不声称已有终端显示了回答。内置 `gemini --acp` 启动独立服务，不能访问另一连接的活动会话。

- 路由策略允许后，显式 `acp` 和选中内置 ACP 的 `auto` 在建单前返回 `status=error`、`deliveryState=rejected`、`autoResendAllowed=false`。前台和后台都不分配任务 ID、不启动进程、不改走其他通道或新会话。
- 若可信的自定义 ACP 服务能绑定原会话，仍可通过单次命令或配置指定它。服务负责核对传入的会话 ID。若后台执行前配置被移除，执行器会再次检查并拒绝使用内置 ACP 续跑。
- `send`、`reply` 和回传使用独立的投递策略。Gemini 缺少原会话绑定时，CLI 和 ACP 分别报告 `cli_session_binding_unsupported` 和 `acp_session_binding_unsupported`。

### 已打开的终端如何收到续聊

- 终端模式使用 `send`，需要答案时用 `prepare → send → confirm → result`。协议任务的 `run` 不代替终端投递。没有显式窗格条件时，Claude Code 可通过已登记的本机同伴通道向原交互进程发送，保留宿主对同伴消息的权限限制。Codex 可向原交互进程的队列发送。只要不能确认原进程归属，就不能将另一次 CLI 执行当作原终端收件。
- Claude Code 的实收依据是新入队的完整正文及带有发送进程证明的同伴事件。只认沿对应父消息链到达的终答。断线后只读复核，缺失或重复的证据不会触发补发。
- OpenCode 配为 ACP，指定目标 ID 并且 `transport=auto` 时，优先使用已核验的[原服务绑定](acp-session-delivery.md)。只有绑定的服务能让原客户端收到同一轮消息。独立协议执行没有原终端输出证明。显式 CLI、自定义协议或不匹配的路由不会借用其他绑定。

### 为 OpenCode 显式选择 CLI

OpenCode 默认使用 ACP。仅在明确选择 `synapse config set --agent opencode --mode cli` 或批量设置 `--agent all --mode cli` 后，受配置约束的 `auto` 才用 `opencode run` 执行新任务。CLI 模式下指定原会话会得到 `session_resume_unsupported`，向原会话投递会得到 `cli_session_binding_unsupported`，已有 HTTP 绑定也不会代发。用 `--agent opencode --mode auto` 恢复默认设置。

## 用能力清单选择入口

命令行运行 `synapse agents` 或调用 MCP 的 `synapse_agents`。按目标名称查看以下字段。清单只检查注册表、配置和程序路径，不探测登录、服务、窗口或会话是否就绪。

| 需求 | 判断依据 |
| --- | --- |
| 发起登记 | 查看 `hostCapabilities.<name>.supportsPrepareCaller` 和 `enabled`。八家内置宿主均能作为发起方，禁用时拒绝。 |
| 监听原会话 | `adapters` 只列出已注册监听器。目标须有 `supportsPrepareWatch=true`，且 `prepareBlockedReason` 为空。已知目标缺监听器时，`prepare` 返回 `prepare_watch_unsupported`。未知宿主或端点格式错误仍返回 `invalid_endpoint`。 |
| 确认原会话收件 | 查看 `receiptBackend` 和 `verifiedDeliveryBlockedReason`。Gemini、Cursor、Windsurf 缺少内置实收依据，桌面或终端操作成功也无法签收。`notify` 仅提醒。以本次实际投递的 `receiptVerified` 为准。 |
| 绑定 OpenCode 原会话 | `requiresBinding=true` 时，先用 `bind-session` 登记可信回环服务，再用 `send` 投递和 `bound-recheck` 复核。绑定通道独立于外层终端。缺绑定或绑定撤销时分别为 `binding_not_found` 或 `binding_revoked`。 |
| 新任务 | 查看 `protocolRuntimes.agents.<name>.recommendedTransport`。为 `null` 时，分别查看策略限制 `protocolRunBlockedReason` 和程序缺失等 `protocolRunUnavailableReason`。自定义 ACP 只检查首个程序，脚本、参数和协议仍需启动后验证。 |
| 区分程序与通道 | `supportsCliRun`、`supportsAcpRun`、`supportsAcpx` 是执行器能力。`cliBinary`、`acpAvailable`、`acpxAvailable` 是本机探测结果。`acpxIssue` 区分 `missing_acpx` 与 `unsupported_acpx_agent`。原会话 CLI 回传另看 `supportsCliWake`。 |
| 向终端窗格发送 | 查看 `terminalSessionRoute` 判断有无可选的原进程通道，`terminalSessionRequiresVerification` 指实际投递时仍需核验。普通按键能力另看 `supportsTerminalPane`、`terminalPaneBlockedReason` 和 `terminalDrivers`。WezTerm、iTerm2 和 Terminal 须通过程序、窗格归属与草稿核验。Ghostty 缺少输入态证明，Wave 和 Warp 缺少后台窗格驱动。 |

例如，从 Cursor 发起新任务时，若 Gemini 的 `recommendedTransport` 为 `cli`，可用 `synapse run --from "cursor:$SESSION_ID" --to gemini --prompt "概括项目结构"`。若目标是已有 Gemini 会话，则无法用这个新任务证明原会话收件。

## 会话归属与失败处理

- 给 `--to <agent>:<session>` 指定会话后，允许续跑的 ACP 通道把 ID 交给服务端核对。原生 CLI 的续跑支持 Claude、AGY 和满足上述历史条件的 Gemini。Claude 检出活动原会话或不能排除冲突时停止。其他原生命令和 `acpx exec` 会返回 `session_resume_unsupported`，避免另开任务冒充续跑。
- 新任务优先采用 Codex 标准错误流中的唯一会话回执。缺少回执时，只有前后快照能推断出唯一新增会话才填入 ID。快照是启发式判断，不能证明会话所有权。并发时请按任务 ID 取结果。
- ACP 忽略标有其他会话 ID 的消息片段。`session/prompt` 终态必须显式携带 `stopReason` 或 `stop_reason` 字符串字段且值为 `end_turn`（两字段并存时须同为 `end_turn`）；字段缺失（`acp_missing_stop_reason`）、非字符串或纯空白（`acp_invalid_stop_reason`）、两字段取值矛盾（`acp_conflicting_stop_reason`）、非 `end_turn` 取消/截断（`acp_incomplete:<reason>`），以及终态会话不匹配、异常中断和空结果一律判失败且清空正文，不交付已收到的半截流式片段。自定义服务应返回明确的 `stopReason=end_turn`（或等价 `stop_reason=end_turn`）和有效文本。

## 超时与进程回收

POSIX 上，ACP 的初始化、发请求和读响应共用本次任务的超时，等待期间同时读取诊断流。超时或 Python 中断时，Synapse 先向本次启动的进程组发送 TERM，再向残留进程发送 KILL。清理可能使实际返回时间略长于设定的超时。主动脱离进程组的引擎需要由启动它的适配器负责回收。强制杀死调度进程时无法保证清理完成。

## 离线复验

在仓库根目录执行 `python3 -B -W error -m unittest discover -s tests -v`。参见[方向与宿主矩阵](../tests/test_full_matrix_coverage.py)、[配置与执行一致性测试](../tests/test_protocol_config_consistency.py)、[通道与会话测试](../tests/test_protocol_routing.py)和[进程组清理测试](../tests/test_cli_cleanup.py)。这些夹具都不调用真实 Agent。
