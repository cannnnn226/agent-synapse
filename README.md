# Agent Synapse (`synapse`)

**在本机 Agent 之间派单、监听结果，完成后回传到发起会话或发出系统通知。**

可通过 CLI / ACP 调用 Agent，也可向可定位的桌面 App 或终端 TUI 发送消息。支持范围和实测情况见下方矩阵。判断原会话是否收到消息，请同时看 `deliveryState=delivered_verified` 和 `receiptVerified=true`。

> Swift 原生桌面引擎与中英双语控制台 + Python 3.9+ 标准库总线。任务监听使用 `kqueue` 和 `launchd`，发送后会短时读取会话记录核对实收。无需 `pip` 依赖。

---

## 界面预览

### 神经突触与路由（自动探测本机已装 Agent，支持节点禁用/恢复与通道一键切换）

<p align="center">
  <a href="docs/images/synapse-routing.png"><img src="docs/images/synapse-routing.png" width="680" alt="神经突触与路由" /></a>
</p>

### 任务监控台（活跃 / 已归档双视图、整会话归档恢复与一键切到会话、实时搜索）

<p align="center">
  <a href="docs/images/synapse-tasks.png"><img src="docs/images/synapse-tasks.png" width="680" alt="任务监控台" /></a>
</p>

### 权限与守护（一键接入全部宿主 MCP，全机共享单次授权）

<p align="center">
  <a href="docs/images/synapse-permissions.png"><img src="docs/images/synapse-permissions.png" width="680" alt="权限与守护" /></a>
</p>

---

## 核心特性

1. **跨 Agent 派单**时，`run` 用 CLI / ACP 执行任务，`prepare` + `confirm` 跟踪已发到原会话的任务，`send` 单向发送，不启动监听。支持向同一 Agent 派单，`prepare` 通过 `depth` 限制嵌套深度。
2. **按用途选通道**时，协议执行用 `--transport`。单向投递用 `--mode`，任务回传用 `--wake-mode`。可选原窗口 `app`、终端 `tui`、原生 `cli` 或系统通知 `notify`。Codex 默认和 `cli` 回传走 `codex_queue`，通过参数或配置选 `app` 才走桌面。`run --background` 默认仅通知。
3. 桌面投递**仅尝试后台安全通道，绝不降级到非原子前台切窗或剪贴板粘贴**。先校验目标窗口、会话归属、空草稿与无附件（仅当目标 App 在前台时叠加键鼠空闲与并发输入监测，其他前台应用操作不误拦后台目标），写中逐块校验前缀与防覆写（内置 ProseMirror / ChatGPT / Antigravity / ZCode 富文本长文读回等价归一化，兼容空段换行折叠、尾 `<br>`、NBSP、零宽锚点与异步回显滞后，避免 128 字边界误报；真实覆盖、改稿、插附件、切会话、真截断或 AX 不可读仍严格中止且零盲删），提交前核对精确正文，提交后返回 `submit_unconfirmed_<transport>_cleared` 交由外层权威会话日志核验唯一实收；前台目标宿主绝不自动切会话，仅在后台目标满足无激活、无剪贴板读写、无草稿与附件且目标与原会话均唯一可识别并可恢复时，才允许后台临时切往目标投递并自动切回原会话核实恢复；失败原因严格区分「未提交残文」「提交未知需复核」「写前不可重试退避」与「写前可重试退避」，未提交残文绝不误标「待重试」；传入 `--strict-atomic` 时则对共享编辑器直接写前安全退避（`preflight_shared_editor_non_atomic_submit`）。`no_composer_found`、`no_ax_windows`、`preflight_react_requires_active_window` 等失败路径一律在写入前退避，零切窗、零写入、零剪贴板读写。`send`、`prepare` 和 `run` 均支持 `--no-flash`（MCP 传 `noFlash: true`）。
4. **监听任务**从 `prepared` 进入 `watching`、`working`，记录 `stop`、`error` 或 `interrupted`。`--stall-timeout` 可触发 `needs_input` 提醒。同一发起会话用 `--group` 和 `--group-size` 将多个任务合成一份完成摘要。
5. **只读验收**时，唤醒用固定模板和任务 ID，回复正文留给发起方通过 `synapse result` 校验后读取。外部返回的文本仍应当作不可信输入。
6. **原生神经突触控制台（`AgentSynapse.app`）**：
   - **神经突触与路由**：实时交互拓扑画布，自动过滤**仅展示本机已安装的 Agent / App / 终端 / CLI**，支持草稿预览与显式保存（`⌘S`）/ 还原；
   - **任务监控台**：`未归档 / 已归档` 双视图按所选分组维度（**按目标会话 / 按源会话 / 按对话**，旧配置 `status`/`flat` 只读回落为按目标会话）独立统计唯一会话数或对话数（不受搜索、筛选、折叠或分页干扰），严格隔离 App 与 CLI、空会话单次目标及同名不同 ID；每组最新在前默认展示最近 3 条并提供「查看更早的 N 条 / 收起较早记录」，配轻量状态筛选（`全部 / 进行中 / 需关注`）与精准关键词搜索（直达早期命中条目不刷屏）；单击任一任务或对话消息在原位展开/收起按需后台加载的只读详情（默认单开，含脱敏指令或安全摘要、执行/投递状态、哈希核验结果或错误原因、时间与可复制任务 ID，绝不自动跳 App、发消息、消费 `inline` 结果或改盘），仅点击「切到会话」才跳转；Antigravity / Codex / ZCode / OpenCode 真实会话名精确同步，支持整会话/单对话分范围归档恢复与防积压自动清理；
   - **权限与守护**：可折叠的宿主桥接平铺面板（仅展示本机实际已安装且 Synapse 支持的宿主，纯本地检测 `.app` 或 CLI 可执行文件、绝不靠残留配置推断已安装也不启动任何外部进程；默认折叠显示精简标题、动态分母 `已接入 x/y` 与右侧「一键接入全部」，展开后按社区热度相对顺序自适应平铺，零宿主时展示清晰空态并禁用批量按钮），**仅以 MCP 作为桥接真源**（单独有效 MCP 即计为已桥接，仅有历史 Skill 视为未桥接），支持逐家独立 **「桥接 / 取消桥接」** 与带精确影响预览的安全撤销（仅撤销 Synapse 确有归属并经确认的 MCP 条目，**不写入、修改或删除任何既有宿主 Skill 副本**，保留用户自建/外部/共享配置、登录态、会话历史与路由设置，严格区分已配置、运行时重载边界与路由禁用，未安装宿主彻底不展示、不占位、零写入），并实时查看辅助功能 / 屏幕录制权限与守护进程状态。

---

## 如何控制一个 Agent 的收件

在「神经突触与路由」选中 Agent，点「禁用路由」→「保存配置」→「仅禁用路由（保留宿主 MCP）」。此后 Synapse 会拦截发给它的派单和回传。要恢复，点「已禁用」区域的对应名称，再保存。路由状态保存在 `~/.agent-synapse/config.json` 的 `disabledAgents` 中。

「权限与守护」中的 **MCP 已配置** 只表示宿主配置里有工具入口。取消桥接会检查这条配置的归属，保留路由设置。旧版安装需要额外核对时，确认框会列出实际影响。已打开的宿主可能需要重新加载才能更新工具列表。

**Antigravity 可一键开启后台投递**。保存 Antigravity 的 App 路由后，在「目标 App」旁点「后台投递…」→「开启后台投递」。默认关闭。开启后，Synapse 可通过已运行的 Antigravity 以你的身份发消息，可能消耗额度。授权覆盖当前和今后可核验的主会话，设置时无需选择会话。每次只投给指定的一个会话，无法核实目标时暂停。派单完成后，可在反重力原会话中查看回复，也可在 Synapse 的「任务监控台」点开对应任务查看「已核验结果」。详见[适用范围、撤销与验证](docs/antigravity-sidecar.md)。

## 如何判断是否送达

**先看实收字段，再决定下一步。** `status` 可能保留执行终态或发送动作。即使显示 `woken`、输入框已清空或终端已收到字节，也可能仍待确认。

| `deliveryState` | 含义与处理 |
| --- | --- |
| `delivered_verified` | 同时有 `receiptVerified=true` 才表示原会话已收录这条消息。任务是否完成、结果是否正确要另查 `status` 和 `result`。 |
| `waiting_target` | 桌面 App 写前零输入安全等待（如前台目标窗口正显示其他会话，或后台原会话不可安全切回，或存在草稿/附件/忙状态）：不切窗、不碰当前会话草稿与剪贴板、不新建重复任务；由独立锁保护的后台渐进退避循环（`0.35s→0.5s→1.0s→2.0s`）持续检查，目标会话自然就绪且预检全部通过后由 Synapse 自身单次交付、权威实收并自动 `confirm`，支持超时与两阶段写边界取消（写前取消零发送，跨写边界在途取消或崩溃重启仅只读复核、绝不重复投递）；写后未知或丢回执绝不进入等待。 |
| `queued` / `submitted_unconfirmed` | 已排队或可能已写入。保留返回的标识，只复核原会话，禁止自动补发或换通道再发。 |
| `deferred` | 查看 `receiptDetail`。确凿写入前退避的任务不会残留阻碍后续同文原生实收的在途记录，也不得通过 `wake-retry` 或重启复核认领外部同文消息；未提交残文（写中中止，输入框可能遗留文本但未触发提交）会单独归类，严禁误判为「待重试」或自动重发；仅允许重试（`autoResendAllowed=true`）的写前退避任务，解除草稿或定位问题后才可重新尝试。 |
| `notified` | 已发系统提醒，不代表 Agent 收到。回退通知也不能替代原会话回执。 |

桌面后台投递会核对窗口、原会话、空草稿和附件，逐块检查正文，提交前再次核对选区与内容。只有目标 App 在前台时才避让键鼠操作，在其他 App 打字不会阻止后台投递。共享输入框的最后一次读取与提交无法原子完成。要求严格原子性时，传 `--strict-atomic` 可在写入前拒绝这类操作（`preflight_shared_editor_non_atomic_submit`）。

写前无法确认目标时返回 `deferred`。写入后遇到内容变化、超时或提交结果不明时，不删除残文，不盲目重发，也不切到前台补发。提交后需连续两次读到空输入框，才会生成本次提交证明。后台提交后若编辑器失焦，Synapse 会在原窗口、原会话里只读复核。ChatGPT 若替换输入框，还必须核对新出现的用户消息。遇到残文或提交结果不明时，普通 `send`（无会话字段）、`newConversation=true` 与已有对话重复使用同一幂等键均按发起方隔离并稳定复用原请求标识（不二次投递、不重复建会话），保留明确可重试的写前退避与无键行为。另须核实原会话中唯一匹配的用户消息，才能确认实收。详见 [ChatGPT 长文与同轮插话回执](docs/r18-receipt.md)。`synapse gui bg-send --dry-run` 只读预检，`--no-submit` 用于试写核验和受保护的清理。

对 AGY、Codex、ZCode 和 Claude，`send` 和任务回传会在发送前尝试记录会话位置。遇到原生提交未确认或 `rpc_response_lost` 时，总线只读检查原会话中从该位置起新增的用户消息。归属明确、正文 SHA-256 相符且可以唯一认领才确认。`send` 发送前会去掉正文首尾空白，核验时按实际发出的正文比较，保留实收消息的空白差异。缺少基线、存储被替换、重复或归属不清均不能确认。复核发现迟到的重复消息时，会返回 `late_duplicate_detected`，该次复核不再确认实收。

分组时，`synapse group-status` 中的 `wakeTask` 是负责汇总的任务，`wakeDelivered=true` 表示原会话实收。排队、动作成功或回退提醒都不会结束其他成员的等待。显式 `notify` 成功可结束等待，此时 `woken=true`、`wakeDelivered=false`。首次汇总和重试都核对来源、人数和成员记录，任一成员要求 `noFlash` 就整组沿用。记录缺失、混组或人数矛盾时停止，保留各成员的执行结果。

## 重启后自动恢复监听与回传

电脑重启后，只要 AgentSynapse 或接入了 `synapse mcp` 的宿主再次启动，Synapse 就会检查中断的监听和待确认的回传。已经确认且绑定原会话的任务无需再次执行 `confirm`。

- **自动启动**　要在登录后立即恢复，可将 `/Applications/AgentSynapse.app` 加入 macOS 登录项，或由用户级 LaunchAgent 以 `--background` 启动。App 有待处理记录时会定期复查，MCP 服务启动时也会扫描一次。
- **继续监听**　Synapse 检查工作进程锁。旧版本没有锁时，在 macOS 上还会核对进程身份和任务参数。日志缺失、暂时为空或数据库繁忙时，任务进入 `waiting_target`。目标就绪后从原会话的记录位置继续读取。
- **避免重复执行**　已经归档、取消、被用户打断或尚未确认的任务不会重新执行。若协议进程失联且无法核实结果，任务会标为 `manual_required`，保留已有证据。已持久化且校验通过的结果可以用 `synapse result <任务 ID>` 读取。
- **避免重复投递**　原回传尚未尝试时可接续发送。明确发生在发送前的临时失败最多自动重试 3 次。已排队、提交后回执不明或发送中断时，只核对原会话。`prepare` 派单实收后会与清理 `inFlightAttempt` 在同一原子写盘中落盘投递凭据（`dispatchDelivery`），即使紧随其后退出，重启后仍可只读校验、`confirm` 并提取原回复且绝不二次投递或误认外部同文。组内末位成员取消后仍可核实先前发出的组通知，成员本身继续保持取消状态。
- **查看进度**　任务监控台、`synapse status <任务 ID>`、`synapse list` 和 `synapse setup --doctor` 会显示恢复状态、原因与建议操作。MCP 对应入口为 `synapse_status`、`synapse_list` 和 `synapse_agents`。这些诊断不会触发重发。
- **权限**　恢复监听需要会话存储可读。桌面操作和系统通知仍受 macOS 授权及 `--no-flash` 限制。没有原会话基线，或存在重复、归属不明的记录时，系统保留待核实状态。

## 支持矩阵

### Agent 与实收依据

| Agent | 可用路径 | 实测范围与实收依据 |
| --- | --- | --- |
| **Antigravity (`agy`)** | `app`（可选托管后台投递）、`agy --print` | 开启托管通道后，App 逐次核验主会话并定向投递，无需操作输入框。未登记时沿用原窗口路径。两者都在原会话 `transcript_full.jsonl` 中核实新增用户请求。 |
| **Codex (`codex`)** | `codex exec`、`codex_queue`、`app`、`tui`、`acpx` | 队列号只说明已排队。实收核对原线程 rollout 的用户消息，线程元数据冲突时拒签。ChatGPT 桌面长文同轮插话已有现场样本，缺本次提交证明时仍保持未确认。 |
| **ZCode (`zcode`)** | `app`，SQLite WAL 监听 | 隔离数据库验证，原窗口实收未测。要求 `dispatch.state=drained`、无附件，且输入意图与可见正文一致。 |
| **Claude Code (`claude`)** | `claude -p`、`tui`、`app`、`acpx` | `Claude.app` 原窗口实收未测。读取 `projects/*/<session>.jsonl`，排除 `sessionId` 冲突的消息。 |
| **OpenCode (`opencode`)** | `opencode run`、`opencode acp`、原会话绑定 | 独立实测在隔离的 OpenCode 2.5.1 服务中核对了原会话实收。仓内自动化使用模拟服务。 |
| **Gemini CLI (`gemini`)** | `gemini -p`、`gemini --acp` | 协议执行，未验证图形宿主原会话实收。 |
| **Cursor / Windsurf** | 可通过 MCP 发起调度 | 未验证图形宿主原会话实收。 |

### 终端后台投递

**按会话 ID 续聊，优先让已打开的终端进程处理。** 例如 Claude Code 已在 Wave 中运行，且配置为终端模式时，可直接投递到指定会话。

```bash
synapse send --to "claude:$SESSION_ID" --mode tui --no-flash --text "$MESSAGE"
```

- Claude Code 在本机登记了可核验的交互进程时，通过该进程的同伴通道投递。Codex 有可核验的原交互进程时，向该进程排队。两者都不另起一个进程恢复历史，也不向输入框打字。一次 `send` 只投递消息，要取回答请用下文的 `prepare`、`send`、`confirm` 和 `result`。
- 不指定窗格时，Synapse 会核对目标 ID、配置的宿主及进程归属。显式指定的窗格、标签、TTY 和窗口条件必须同时满足。普通窗格发送还要唯一定位，核对前台进程、内核 `argv` 中的会话参数和可见草稿。归属冲突或证据不足时停止。
- 排队、原会话收到请求、原终端输出答案是三件事。日常回执不读取终端画面，`terminalVisibilityVerified=false` 表示没有证明屏幕已显示。按 ID 独立恢复磁盘历史也不能证明原终端收到了回答。

| 宿主 | 行为与验证范围 |
| --- | --- |
| **WezTerm** | 隔离双窗格实测 Codex 队列与 Claude 同伴通道均在原窗格输出新答。普通窗格写入另用字节记录器验证。正文与回车分开发送，回车前复核窗格、进程与完整回显。为兼容无回显模式，也允许整屏与写前空提示符画面完全相同，此时无法辨别刷新延迟或输入被清空。 |
| **iTerm2** | JXA 分两次写正文和回车，要求完整回显，并在每次写入前复核窗格与输入。仅模拟验证，图形宿主未测。 |
| **Terminal.app** | 写入前二次枚举，按 TTY 定向执行 `do script`，没有正文与回车之间的独立复核。仅模拟验证，图形宿主未测。 |
| **Wave** | 用 Wave 后端、Claude Code 和本地模拟模型验证了非活动标签中原终端的新答、另一终端零输入、原草稿保留。未验证图形前端绘制。普通窗格按键仍返回 `terminal_bg_unsupported_host`。 |
| **Ghostty / Warp** | 普通窗格缺少草稿或归属证明，分别返回 `terminal_state_unverifiable` 和 `terminal_bg_unsupported_host`。图形宿主未实测。 |

OpenCode 的原会话需绑定其本机服务。Gemini CLI 仅在确认没有同项目活动终端时允许按 ID 恢复历史。详细条件见[协议执行说明](docs/protocol-execution.md)。

**仍有并发风险。** 宿主读取和写入无法原子完成。最后一次核验与发键之间，用户仍可能切换会话、改动草稿或添加附件。错文可能已经提交，事后复核只能拒绝确认，无法撤回。写入后读不到正文或只读到一部分时，输入框也可能留下文本，请先检查原会话和草稿。

Antigravity 候投任务若停在 `unsubmitted_residue`，请勿直接重发。经用户明确授权，`retract-residue` 可用原任务的 32 位 ID 和带标记的原始载荷核验残文。先用 `--dry-run` 做只读检查。只有原会话未产生新记录、派单与在途证据一致、后台唯一输入框和实际选区逐字匹配时，才允许单次撤回。该动作不触发重发，不改写原单的失败记录。若上次已确认因失焦在删除前中止、未核实全选，且原任务仍未提交，只有用户再次明确授权后，才能用原中止记录的摘要再尝试一次。原记录保留，结果另存。未知状态、已删除、选区或内容变化一律停手。再次授权时可明确允许后台临时访问目标会话。仅限原会话可安全恢复且无草稿，操作后复核切回结果。只读检查不切会话。若临时访问时目标页将空光标重置到开头，即便正文一致也会停止撤回。两次快照一致后尝试恢复访问前的会话。只有用户另外确认当前页的开头空光标，才可在该页按原凭据核验这个位置。此时禁止自动切页，仍共用同一次撤回机会。

---

## 支持的操作系统与环境要求（按需满足）

面向 **macOS 12+**。下表列出所需环境，实测范围以支持矩阵为准。

| 使用场景 | 必需环境 | 说明 |
| --- | --- | --- |
| **只用协议执行或 OpenCode 绑定服务** | **macOS 12+** + **Python 3.9+** + 相应 CLI 或服务 | 无需编译桌面 App 或授予辅助功能、屏幕录制权限 |
| **终端后台窗格投递** | Python 和相应终端宿主 | WezTerm 需要可访问的 mux，iTerm2 和 Terminal.app 可能需要 macOS 自动化授权 |
| **桌面 App 控制或图形控制台** | **macOS 12+** + **Python 3.9+** + **Xcode Command Line Tools (`swiftc`)** | 从源码构建 `AgentSynapse.app`，按功能授予辅助功能与屏幕录制权限 |

---

## 快速安装与零手工接入

### 1. 一键构建、安装并自动接入本机 Agent（推荐）

```bash
git clone https://github.com/cannnnn226/agent-synapse.git
cd agent-synapse

# 一步完成：编译原生引擎 + 安装 /Applications/AgentSynapse.app + 注册 CLI + 自动接入已装宿主（仅 MCP）
bash install.sh --integrate
```

> 如果你**只用零权限 CLI / ACP 模式**（不需要桌面控制台 `.app`），只需把 `bin/synapse` 加入 `PATH`，然后执行 `synapse integrate apply` 即可。

`synapse integrate` 会自动探测本机已安装的 **Antigravity / Codex / Claude Code / ZCode / OpenCode / Gemini CLI / Cursor / Windsurf**，以非破坏方式合并写入 MCP 配置（修改前自动生成 `.synapse-bak` 备份；**仅桥接 MCP，不分发、写入、补齐或删除任何宿主 Skill**，既有历史或自建 Skill 副本 100% 原样保留）：

```bash
synapse integrate status                                       # 查看各宿主 MCP 桥接、禁用与归属保护状态（区分已配置与运行态重载）
synapse integrate apply                                        # 一键接入全部已装且启用宿主的 MCP（幂等，自动跳过已禁用的 Agent；兼容 --mcp-only）
synapse integrate preview-remove --host zcode                  # 预览单宿主撤销受管 MCP 的精确影响（保留其他配置与既有 Skill）
synapse integrate remove --host zcode                          # 仅安全移除由 Synapse 托管且未改动的 MCP（兼容 --mcp-only）
synapse integrate preview-legacy --host zcode                  # 预览账本前单一可信旧安装格式的 MCP 移除详情（不泄露环境变量值）
synapse integrate remove --host zcode --confirm-legacy "$T"    # 经二次确认绑定令牌移除单一可信历史 MCP（重新校验版本与共享状态）
synapse integrate restore --host zcode                         # 从 .synapse-bak 安全合并恢复宿主配置（保留备份后新增设置与归属）
synapse config disable --agent zcode --remove-mcp              # 禁用指定 Agent 路由并同时安全移除其托管 MCP
synapse config enable --agent zcode --apply-mcp                # 重新启用指定 Agent 并恢复接入其 MCP
```

> **历史独立 Skill 归档说明**：仓库原 `skill/SKILL.md` 已逐字节原样归档至 [`docs/archive/agent-synapse-skill.md`](docs/archive/agent-synapse-skill.md)（索引、过时示例警示与恢复步骤见 [`docs/archive/README.md`](docs/archive/README.md)），不再作为活跃 Skill 分发或扫描，请勿执行归档中的旧示例。本机任何宿主目录中既有的历史 Skill 副本不会被修改或删除。

### 2. 授予桌面控制权限（按需）

打开 `/Applications/AgentSynapse.app`，在左侧 **「权限与守护」** 授予 **辅助功能** 与 **屏幕录制** 权限（全机所有 Agent 通过本机 Unix Socket 共享这份唯一授权）：

```bash
open /Applications/AgentSynapse.app
synapse gui check-permissions
```

### 3. 本机代码签名（推荐，重编译保留系统权限）

macOS 会按二进制代码签名记录辅助功能与屏幕录制权限：

- **默认构建（ad-hoc 签名）**：重新编译后签名哈希会变化；若系统设置里仍勾着旧条目，在 App「权限与守护」页点 **「清理旧授权记录」→ 重新授权 →「重启生效」** 即可。
- **固定本机签名（推荐源码编译用户）**：执行一次本机自签名证书脚本（按一次 Touch ID 确认信任）：
  ```bash
  bash scripts/setup-local-cert.sh && bash install.sh
  ```
  之后 `build.sh` / `install.sh` 会**自动识别「Local Code Signing」证书并固定签名**，后续拉新代码重编译将自动保留 macOS 系统授权，无需反复重新勾选。
- **下载预编译包首次打开**：若 macOS Gatekeeper 拦截，执行 `xattr -dr com.apple.quarantine /Applications/AgentSynapse.app` 放行即可。

---

## 日常怎么用（4 步上手）

### 第 1 步：把 Agent Synapse 接入你的 Agent（必做，一键完成）

只有先接入 MCP，各个 Agent 才会认识 `synapse_*` 工具并知道如何跨 Agent 派单：
- **图形界面**：打开 `AgentSynapse.app` → 左侧 **「权限与守护」** → 点击 **「一键接入全部」**，或点击「3. 宿主一键接入 (MCP)」折叠行展开已装宿主热度网格，逐家查看 MCP 桥接状态并按需单独 **「桥接 / 取消桥接」**（取消前展示精确影响确认，说明会移除哪个宿主的 Synapse MCP、保留哪些配置及需否重载，仅撤销 Synapse 受管 MCP 并保留用户自定义配置、既有 Skill、路由设置与会话历史）；
- **或终端命令**：运行 `synapse integrate apply`（全量）、`synapse integrate apply --host <id>`（单宿主）、`synapse integrate preview-remove --host <id>`（只读影响预览）或 `synapse integrate remove --host <id>`（安全撤销单宿主受管 MCP）。
- 首次接入、取消桥接或更改 MCP 配置后，请在宿主内重载 MCP。旧连接首次升级也需在空闲时重连一次。此后兼容的 Python 工具更新会在空闲时自动生效，保留原连接。在途任务、候选加载失败或协议不兼容时保留现有进程。详见 [常驻 MCP 升级与版本核验](docs/r18-runtime.md)。

### 第 2 步：在控制台里选好每个 Agent 的通道

打开 `AgentSynapse.app` → **「神经突触与路由」**：
- 画布会自动扫描并展示你本机已安装的 Agent（未装的不显示）；
- 点击任意节点，选择它在本机的默认交互/回传方式（`原窗口 App`、`终端 TUI`、`原生 CLI`、`ACP 协议` 或 `仅提醒我`），TUI 模式可直接选择你常用的终端（Wave / Terminal / iTerm2 / Ghostty / WezTerm / Warp）；
- 平时不用的 Agent 可在右侧卡片点 **「禁用」**（也可对启用中或已禁用的 Agent 单独点 **「移除 MCP」**，不影响其他配置或既有文件）：点击右下角 **「保存配置（⌘S）」** 时，会明确询问 **「禁用并移除托管 MCP」** 或 **「仅禁用路由」**（点取消或「还原」绝不触碰磁盘）；若检测到早于归属账本创建的单一可信 Synapse 旧安装条目，控制台会展示不含环境变量值的移除预览（列出宿主、文件、命令、影响与需重载提醒）并要求第二次明确确认（默认按钮为「取消」），确认时重新校验语法、归属、共享状态与文件版本后仅移除该 MCP；对已被用户修改（含 Codex TOML 结束注释后紧跟自定义键或删块会导致重归属、重复键的情形，均按完整 TOML 结构校验并仅在后续为合法独立表时允许正常撤销）、未知程序、带自定义参数/额外字段、与其他启用宿主共享或已损坏的配置一律只读保护拒绝删除，且 CLI/MCP 接口在任何写入前严格拒绝字符串或非布尔参数（如 `removeMcp="false"`）。全量 `synapse integrate apply` 不会静默复活已禁用的 Agent；重新启用并保存时同样按用户选择决定是否恢复写入 MCP。

### 第 3 步：在任意 Agent 对话框里用自然语言直接派单（无需背命令）

因为第 1 步已经把 17 个 `synapse_*` MCP 工具接入各个已装 Agent（工具描述已内置单向消息、桌面 App 派单等待、同会话回复与协议派单的路由边界与安全提示，无需额外安装独立 Skill），你平时只需直接跟当前正在聊的 Agent 说：

- **派单 + 结果回传**：*「把这个前端样式修复派给 ZCode 的 xxx 会话去做，做完自动通知我验收」*
- **并行扇出 + 一次汇总（Barrier）**：*「同时派 Codex 跑后端单测、派 Claude Code 审这份 diff 的安全风险，两个都完成后再汇总告诉我」*
- **免权限 ACP / CLI 委派**：*「用 OpenCode 帮我给这个模块补充边界单元测试」*

主 Agent 可以调用 `synapse_*` 工具派单和监听。需要回传到原会话时，请明确指定回传通道。只需提醒自己时选 `notify`。

### 第 4 步：在「任务监控台」随时查看、跳转与归档

常驻主应用保留一个 Dock 图标。投递、权限检查和自测等短命令共用应用包，启动时不再向 Dock 注册第二个图标。

点击顶部菜单栏图标或 Dock 中的 `AgentSynapse.app` → **「任务监控台」**：
- **清除黄色提醒**　在任务或消息右侧点「标为已读」，也可以在搜索框旁点「全部已读」。按钮上的数字是本次会清除的提醒数，包含当前页折叠的历史记录。搜索或筛选时，「匹配项已读」只处理命中的提醒。未归档和已归档分别操作。
- **恢复提醒**　批量操作后可点「撤销已读」。也可以在「全部」里找到原记录，点「重新关注」。同一任务在目标会话、源会话和关联对话中共用已读状态。打开详情不会自动标记，标为已读也不会归档、重试、停止监听或更改任务结果。出现不同的错误或新投递尝试时会再次提醒。
- **切到会话**：点会话头上的 **「切到会话」**，主动切到对应桌面 App 会话窗口（桌面端仅切到会话窗口，不冒称精确定位单条任务）；如果是终端 TUI（如 Claude Code / Codex），会自动在你绑定的终端里新开一个干净标签页执行续聊命令；
- **分组、最近 3 条、状态筛选与精准搜索**：支持 **按目标会话 / 按源会话 / 按对话** 3 种分组，顶部「未归档 / 已归档」各自统计该维度下的唯一会话数或对话数；每组默认展示最近 3 条并可展开「查看更早的 N 条」，右上角提供轻量状态筛选（`全部 / 进行中 / 需关注`），关键词搜索直接定位早期命中任务不刷屏；
- **原位只读详情与安全归档**：单击任一任务或对话消息在原位展开只读详情（默认单开，按需加载、带哈希核验与可复制任务 ID，零自动跳转或写盘副作用；按对话视图保留「回复」入口）；点组头 **「归档 / 恢复」** 或顶部 **「归档已完成」** 按规范会话/对话身份与当前归档范围安全收纳恢复，超期/超量历史记录也会在后台自动滚动清理。

---

## 常用命令速查（终端 / 自动化进阶）

### 零权限协议层（CLI / ACP 直连）

```bash
# 查看已注册 Agent、本机已装 CLI 与通道配置
synapse agents

# 零权限直接派单（无需辅助功能/屏幕录制权限）
synapse run --to codex --prompt "检查当前仓测试并总结"
synapse run --to claude --prompt "审查最新 diff 风险"
synapse run --to agy --prompt "梳理模块依赖关系"

# 绑定自定义 ACP 代理（如 OpenCode / 任意标准 ACP Server）
synapse config set-acp --agent opencode --cmd opencode acp
synapse run --to opencode --transport acp --prompt "重构 utils 模块"

# 同一发起会话并行派单，全部结束后默认发一条汇总通知
synapse run --to codex --group g1 --group-size 2 --background --prompt "跑后端单测"
synapse run --to claude --group g1 --group-size 2 --background --prompt "查安全边界"
synapse group-status g1
```

### 路由策略硬边界、外部消息零接管与受控冷启动

- **用户配置为唯一权威**：在 `~/.agent-synapse/config.json`（或桌面控制台）中为各 Agent 配置的方式（`app` / `tui` / `cli` / `acp` / `notify`）、目标 App、终端与禁用状态，在 `CLI`、`MCP`、`App`、后台 worker、重试和恢复所有入口强制生效。发起方传入冲突参数（如对配置为 `app` 的目标调用 `run --transport cli` 或 `send --mode cli`）、或历史遗留任务与现行配置冲突时，直接返回 `route_blocked`（`route_policy_blocked:*`），零进程启动、零静默降级；任务结果仍可通过 `synapse result` 与监控台只读获取。
- **外部消息隔离边界**：Synapse 仅对由 Synapse 实际投递并记录提交证明的任务和消息执行确认与实收核验——未由 Synapse 投递的 `prepared` 准备单在显式路由配置下禁止被外部同文 `confirm`，无驱动提交证据的超时/写中止禁止认领外部同文事件；外部工具或人工操作本身不受 Synapse 管控。
- **受控冷启动**。内置宿主按实际 `CFBundleIdentifier` 核验身份。支持隐藏启动的宿主可用 `launch-app --no-activate --wait-composer`。如果目标在后台，侧栏能唯一定位原会话且草稿与附件检查通过，可切入原会话，核验输入框并在安全时切回。目标在前台时不自动切换会话。严格模式发现激活、焦点变化、焦点证据缺失或启动回执不明时，在写前停止。传 `--no-launch` 可禁止启动。
- **反重力未开窗**。打包版建窗时可能调用 `app.dock.show()` 并自行激活。`--no-flash` 下不会启动或重开它。原生启动预检会返回 `preflight_cold_start_focus_risk_no_flash` 或 `preflight_windowless_reopen_focus_risk_no_flash`。允许启动、等待时间为正且能定位原会话时，`send` 和 `reply` 能保留原单，只读等待用户自然开窗。看到 `waiting_target` 表示尚未发送，切勿另发一单。就绪后会刷新实收基线并核验进程、原会话、权限和截止时间。详见 [等待、取消与恢复](docs/r18-cold.md)。

### 同一对话多轮双向通信

支持在同一对 Agent 会话之间维护独立的对话（`conversationId`），允许同一对会话并行开启多个互不串线的话题，按条记录方向、状态、`replyToMessageId` 与实收锚点，并严格校验参与方访问权限（非参与方拒读、拒发、拒回复）：

```bash
# 发起一条新对话
synapse send --from "agy:$AGY_SID" --to "codex:$CODEX_SID" \
  --new-conversation --topic "路由与冷启动验收" --text "首轮询问内容"

# 在同一对话内直接回复某条消息（自动翻转方向，不另建孤立任务）
synapse reply --to-message "$MSG_ID" --from "codex:$CODEX_SID" --text "次轮回复内容"

# 在同一对话内发起任务或复验（自动回传挂回原任务，复验另开独立任务 ID）
synapse prepare --from "codex:$CODEX_SID" --to "agy:$AGY_SID" \
  --conversation "$CONV_ID" --reply-to "$MSG_ID" < prompt.txt

# 查看对话列表与完整时间线（支持 --participant 鉴权）
synapse conversations list --participant "agy:$AGY_SID"
synapse conversations show "$CONV_ID" --participant "agy:$AGY_SID"
```

MCP 同步提供 `synapse_reply` 与 `synapse_conversations`，桌面任务监控台提供「按对话 / By Conversation」视图与逐条「回复」入口。

### 原 App 默认无残文直返终答与兼容边界（`returnVia=auto / inline / wake`）

普通用户在原 App 对话中调用 `prepare` / `synapse_prepare` **未显式传 `returnVia` 与 `wakeMode` 时，默认采用 `returnVia="auto"` 无残文路径**（不新增常驻 MCP 工具，不改用户 App 路由，保留显式 `returnVia="wake"` / `--wake-mode app` 与旧任务约定）：

1. **仍在等待的原 App 单任务（默认零残文直返）**：原消息由 Synapse 实际投递并实收绑定到目标原会话后，同一发起会话调用 `result --wait` / `synapse_result(waitSeconds)` 即可直接取回经过归属、终答和内容 SHA-256 校验的回复正文——全程对发起端 **0 输入框写入、0 残文、0 通知、0 CLI/队列降级**，并发等待严格单次认领返回（`firstInlineReturn=true` 仅出现一次，绝不重复追加或双通道回传），超时返回 `waiting: true, timedOut: true` 可续等，取消立即唤醒（`task_cancelled`）。
2. **未等待的默认异步任务（无侵入优先 + 非原子共享输入框可见退避）**：若调用方未调用 `result(waitSeconds)` 等待而任务在后台完成，优先使用已登记的无侵入原会话原子通道（如 `bound_session` 本地 HTTP 回环）；若发起端仅为不具备原子提交能力的共享 GUI 编辑器（如 ChatGPT / Antigravity / ZCode），则自动在写入前安全退避（`preflight_shared_editor_non_atomic_submit`，0 字符写入、0 残文），发出可见的系统完成提醒并完整保留可经 `synapse result` 领取的结果，绝不悄悄禁用提醒或将无人等待的任务伪标为 `returned_inline` / `woken`。
3. **离线恢复、显式 `wake` 与不支持边界**：调用方离线期间完成的已认领直返单在重启恢复时仅标记 `deliveryState="inline_ready"`、`inlineReturned=false`，仅在原发起会话通过归属与内容校验实际读取后才推进为 `returned_inline`（`receiptVerified=false`）；用户显式指定 `returnVia="wake"` 或显式 `--wake-mode app`（以及历史旧 `task.json`）保持原有窗口唤醒约定；显式 `returnVia="inline"` 仍严格拒绝组任务、自调用、非 `app` 发起方及 `synapse_run` 协议直连：

```bash
# 默认无残文用法（原 App 单任务无需显式传 --return-via，直接 --wait 取回终答；显式要求仅直返也可传 --return-via inline）
PREP=$(synapse prepare --from "codex:$CODEX_SID" --to "agy:$AGY_SID" < prompt.txt)
TASK_ID=$(printf '%s' "$PREP" | python3 -c 'import json,sys; print(json.load(sys.stdin)["task"])')
MARKER=$(printf '%s' "$PREP" | python3 -c 'import json,sys; print(json.load(sys.stdin)["marker"])')
synapse send --from "codex:$CODEX_SID" --to "agy:$AGY_SID" --text "${MARKER}$(cat prompt.txt)"
synapse confirm "$TASK_ID" --from "codex:$CODEX_SID"

# 有限等待终答（超时返回 waiting=true 可继续调用；重复读取仍走完整一致性校验）
synapse result "$TASK_ID" --from "codex:$CODEX_SID" --wait 120
```

MCP 同构用法（复用现有 17 个工具）：`synapse_prepare(...)`（默认 `returnVia="auto"`，或显式 `returnVia="inline"`）→ `synapse_send(...)` → `synapse_confirm(task=..., from=...)` → `synapse_result(task=..., from=..., waitSeconds=120)`。

- **等待目标会话就绪**。桌面派单、单向消息和回复共用同一套等待规则。默认最多等待 600 秒。设置 `waitTimeoutSeconds=0` 时只立即尝试一次。
  - 正数期限从发送开始计算，首次预检也计时。已知还没写入时，过期即停止等待并记录 `wait_timeout`。这时切回原会话不会触发迟发。写入结果未知时只做只读复核，不自动重发。
  - **前台绝不代切，后台可恢复切换**：当目标桌面 App（Antigravity / ZCode / ChatGPT / Claude）处于前台并停留在其他会话 A、或存在写前零输入阻塞（草稿/附件/忙）、或原会话不可识别/歧义时，Synapse 零切窗、零修改 A 草稿与剪贴板、不引入全局键鼠空闲门槛，在同一任务上落盘 `waiting_target` 并在 B 自然切回且全部预检通过后自动单次交付、权威实收、自动 `confirm`，客户端无需重发即可通过 `result(waitSeconds)` 直接取回终答；仅当目标 App 在后台且无激活、无剪贴板读写、无草稿与附件、目标唯一可信且原会话唯一可识别并可恢复全部满足时，才可后台临时切往 B 投递并自动切回原会话 A 且核实恢复（一旦切中用户接手转前台、主动选第三会话或出现草稿/附件则立即止步、绝不抢回）。
  - **富文本长文等价读回与未提交残文分类**：长文逐块写入内置 ProseMirror / ChatGPT / Antigravity / ZCode 富文本 AX 读回等价归一化（兼容 `\n\n→\n` 空段折叠、尾 `<br>`、NBSP、零宽锚点与异步回显滞后，消除 128 字边界误报），同时严守真实覆盖/用户改稿/插附件/切会话/真截断/AX 不可读即刻中止、零提交、零盲删；监控台与返回状态精确区分「未提交残文」「提交未知复核」「写前不可重试退避」与「写前可重试退避」，未提交残文绝不误标「待重试」。
  - **两阶段写边界取消与跨边界崩溃防重发**：等待中取消区分写前取消（零发送）与跨过写边界后的在途取消（保留投递审计、严禁二次重发），严守截止时间；若等待进程在跨写边界后发生异常退出或 `SIGKILL` 崩溃，重启恢复与并发锁严格禁止盲目重发，仅做只读权威实收复核，并实时响应禁用/路由变更与冷启拒发。

### 反重力如何区分同一会话中的多个请求

Synapse 从本次派单匹配到的用户消息开始监听。遇到新的用户输入，或无法归到本轮的系统消息，就停止向后读取。

- 本轮已有终答时，首次领取和重复读取都核对原步号和正文摘要。原答被改动仍会报 `reply_changed`。
- 本轮还没答完时，无关系统请求会中断等待。直返调用返回 `task_interrupted`，任务详情中的 `unrelated_system_message` 表示无法确认系统消息属于本轮。检查原会话后再决定是否重新派单。
- 后台工具、定时器和子任务按本轮记录的任务 ID 区分。工具输出中引用其他任务的完成通知不会让那些任务提前结束。已确认结束的任务迟到回调不会清掉原答。

网络、TLS、5xx 等瞬时错误有默认 15 分钟的单次等待窗口，连续错误最多等待 30 分钟。本轮有新进展时继续监听。对已经记录为 `error` 的任务，`result`、`status` 和重启恢复仅在同一次请求内复核，不使用后续请求的回复覆盖失败记录。

### 路由与终端配置（也可在控制台 App 中可视化配置）

```bash
synapse config show
synapse config set-wake --agent all --mode app             # 全部统一走原窗口 App
synapse config set-wake --agent claude --mode tui          # Claude Code 走终端 TUI
synapse config set-terminal --agent claude --terminal WezTerm # 选择 WezTerm，投递时核对宿主与会话
synapse config set-app --agent codex --app ChatGPT         # 绑定 Codex 到 ChatGPT App
synapse config reset                                       # 恢复智能默认
```

### 向原会话发消息与复核

`send` 只发一条消息，不等待结果。

```bash
# 单向发送，SESSION_ID 为目标会话 ID；可选 --title 指定任务监控台显示的简短中文工作摘要（MCP 参数为 title）
synapse send --to "codex:$SESSION_ID" --mode cli --title "核对当前测试结果" --text "请核对当前测试结果"

# 只读复核单向消息，将返回的 receiptId 传入
synapse wake-retry "$RECEIPT_ID"
```

- **单向消息**在保存了发送前的会话位置和正文摘要后返回 `receiptId`（`send-…`）。也可传唯一对应一条本地单向记录的 Codex `queueId`。存在多个匹配时返回 `ambiguous_queue_id`。两种标识均只查原会话，不补发。本地可能更新认领记录，复核结果看实收字段，`status` 仍可能保留首次发送时的值。MCP 用 `synapse_wake_retry` 的 `task` 参数传同一标识。
- **任务回传**用 `synapse status "$TASK"` 查看，组回传用 `wakeTask` 对应的任务 ID。`synapse wake-retry "$TASK"` 遇到已尝试写入的任务只复核，有确切写前退避记录（如 `preflight_draft_not_empty`）时可能重新投递。`autoResendAllowed=false` 时禁止重发，旧版含混的草稿错误或缺少回执也不能作为重发依据。取结果用 `synapse result "$TASK"`，取消监听用 `synapse cancel "$TASK"`。
- **没有可用标识**时，直接查看原会话。再次调用 `send` 会创建新请求，可能重复投递。

桌面投递能直接发送多段正文和带空格缩进的列表。选择把长内容放进共享文件、只发送简短提示时，收件人需要有权读取该文件，实收凭证只覆盖提示本身。Synapse 不会自动把正文改写成文件链接。

遇到写入后无法核验的情况，查看回执中的 `readbackFailure`（若有）。它记录失败阶段、已写 UTF-16 长度、顶层读数、段落数和原因码，不记录输入框正文。未提交时不会自动删除残文或重新投递。

### 在桌面或终端会话派单并跟踪结果

先用 `prepare` 登记，再将返回的 `marker`（含两个换行）和去除首尾空白的原正文拼接后发送。`prepare --no-flash` 限制完成后的回传，首次发送也要单独指定 `--no-flash`。

```bash
# 在可识别发起会话的环境中登记，可选 --title 指定监控台工作摘要（不传时本地自动脱敏提取，绝不落完整对话或密钥）
synapse prepare --from auto --to "zcode:$SESSION_ID" --title "修复前端滚动定位" --no-flash < prompt.txt

# stamped_prompt.txt 内容为 marker 紧接原正文
synapse send --to "zcode:$SESSION_ID" --mode app --no-flash < stamped_prompt.txt

# 用登记时的 task 核对原会话中的派单并启动监听
synapse confirm "$TASK"
synapse status "$TASK"
```

### 绑定已有的 OpenCode 会话

由可信启动器提供原会话 ID、含端口的回环服务地址、项目 ID 和目录。绑定后通过服务向原会话投递，按消息 ID 和正文核对消息列表、单条消息及收件箱，无需向终端输入。`notify` 仍只发提醒。示例中的变量应替换为实际值，使用发送返回的 `requestId` 复核。

```bash
synapse bind-session --to "opencode:$SESSION_ID" --server-url "$SERVER_URL" \
  --project "$PROJECT_ID" --directory "$PROJECT_DIR"
synapse send --to "opencode:$SESSION_ID" --mode tui --text "$MESSAGE"

# 仅用该次发送返回的 requestId 和原文复查，不发 POST
synapse bound-recheck --to "opencode:$SESSION_ID" --request "$REQUEST_ID" --text "$MESSAGE"

# 不再需要该绑定时撤销
synapse unbind-session --to "opencode:$SESSION_ID"
synapse bound-sessions --all
```

绑定通道使用 `requestId` 和 `bound-recheck`（MCP 为 `synapse_bound_recheck`）。共用同一 `SYNAPSE_HOME` 的当前版本进程按会话协调登记、撤销和 POST。若撤销或重绑先完成，即使地址相同，旧绑定的待发请求也会返回 `binding_revoked`。若 POST 先获得授权，同会话的变更会等该调用结束，其他会话可独立撤销。超时或断连时可能返回 `unknown`，服务端仍可能处理已收到的请求。撤销不会收回已发消息，仍可只读复查历史请求。

### 过程文件防积压清理

Synapse 默认在后台滚动清理超过 **14 天** 或超出 **200 条** 的已结束派单及其过程日志，也可手动预览与清理。

```bash
synapse prune --dry-run                    # 预览可清理项
synapse prune --days 7 --max-count 100     # 按自定义策略清理
```

---

## 本地测试与验证

从仓库根目录运行。默认命令全量运行隔离 Python 套件、内存 AX 决策回归和原生自测（零焦点打扰、绝不操作用户桌面或真实发信）；独立 Electron 离线收件、真实宿主只读证据验收、运行态过期检测与历史实收只读审计见[测试指南](docs/testing-e2e.md)。

```bash
bash build.sh
bash scripts/run_e2e.sh

# 可选只读/离线显式入口（默认关闭）：
bash scripts/run_e2e.sh --electron-offline /path/to/Electron.app --report electron-report.json
bash scripts/run_e2e.sh --real-host-verify /path/to/evidence-bundle.json --report host-report.json
synapse gui runtime-info                                   # 核对常驻守护加载的二进制哈希是否过期
synapse setup --doctor                                     # 汇总常驻 MCP 进程指纹、版本混用与进行中任务防打断状态
synapse audit-receipts --conversation conv-...             # 纯只读归因历史派单/单向实收（零补签、零重发、零写盘）
```

---

## 安全与隐私

- Synapse 在**本机**管理投递和回执。消息会交给所选 Agent 或服务，系统通知和监控台预览也可能显示部分正文。
- **最小权限与文件保护**：所有派单记录、本地 Unix Socket 均以 `0600` 权限保存在 `~/.agent-synapse/` 与 `~/Library/Caches/local.agent-synapse/`；`synapse result` 内置记录权限与 SHA-256 防篡改校验。
- **非破坏式仅 MCP 宿主接入**：`synapse integrate apply` 仅管理目标宿主的 `agent-synapse` MCP 条目，修改宿主配置文件前自动备份 `.synapse-bak`，保留用户原有全部其他 MCP 与设置，绝不写入、修改或删除任何既有宿主 Skill。

## License

[MIT](LICENSE)
