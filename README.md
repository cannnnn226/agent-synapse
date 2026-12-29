# Agent Synapse (`synapse`)

**把本机所有孤立 AI Coding Agent 连成一张全可见、零轮询、可互相唤醒的神经总线。**

支持 **Antigravity、Codex、Claude Code、OpenCode、Cursor**（以及 Gemini CLI、Windsurf、ZCode 等任意可插拔 Agent / ACP 服务）的 **N×N 自由互控（含自己操控自己）**——既支持零权限的原生 CLI / ACP 协议直连，也支持在用户肉眼可见的原桌面 App / 终端 TUI 中温和派单、自动监听并回传唤醒。

> 纯 Swift 原生桌面操控引擎与神经突触控制台（`~1 MB`，零第三方依赖，中英双语）+ 纯 Python 3.9+ 标准库神经总线（`kqueue` + `launchd` 零轮询，无任何 `pip` 依赖）。

---

## 界面预览

### 神经突触与路由（自动探测本机已装 Agent，支持节点禁用/恢复与通道一键切换）

![神经突触与路由](docs/images/synapse-routing.png)

### 任务监控台（活跃 / 已归档双视图、整会话归档恢复与一键切到会话、实时搜索）

![任务监控台](docs/images/synapse-tasks.png)

### 权限与守护（一键接入全部宿主 MCP + Skill，全机共享单次授权）

![权限与守护](docs/images/synapse-permissions.png)

---

## 核心特性

1. **N×N 全互联 & 自己唤醒自己**：不再受限于厂商私有 Computer Use，任意 Agent 都可向其他 Agent（或同家另一个会话）派单并在完成后自动唤醒原发起方，内置 `depth` 递归防死循环护栏。
2. **五大可选通道，按 Agent 独立配置**：
   - **`app`（原窗口 App）**：在原桌面窗口中可见运行、温和回传与一键切到会话；
   - **`tui`（终端 TUI）**：与桌面 App 解耦，绑定本机终端（Wave / Terminal / iTerm2 / Ghostty / WezTerm / Warp），一键自动新开标签页续聊；
   - **`cli`（原生 CLI）**：纯协议层直连，零系统权限、零焦点打扰；
   - **`acp`（ACP 协议）**：标准 Agent Client Protocol JSON-RPC 2.0 零权限直连（内置自动探测 OpenCode / Gemini CLI，也支持自定义 ACP Server）；
   - **`notify`（仅提醒我）**：只弹 macOS 系统横幅提醒你，不自动唤醒 Agent，也不操作任何窗口。
3. **温和桌面接管 & 硬安全护栏**：
   - 回传前通过 macOS 原生 `CGEventSourceSecondsSinceLastEventType` 检测键鼠空闲（默认 ≥ 2 秒），并经原生 AX 辅助功能树核查输入框草稿（`draft-check`）；**用户正在打字或输入框有草稿时绝不抢焦点、绝不覆盖草稿**，柔和退避为系统通知并支持 `synapse wake-retry`。
   - **方向边界透明**：发往 Codex 走原生队列（全程零切窗）；发往 Electron 桌面 App（如 Antigravity）在窗口非激活时受 Chromium 限制会先等空闲再微闪 ~0.25 秒发送并立刻还原原前台窗口；如需严格禁止切窗，可传 `--no-flash` / `noFlash: true` 直接退避为系统通知。
   - 终端新标签跳转内置 **AX 实证安全闸**：未确认真正打开新标签或新窗口时立刻中止，绝不向用户当前正在跑任务的终端窗格误输入命令。
4. **6 态生命周期感知 + 卡住求救 + Barrier 并行汇聚**：
   - 实时追踪 `prepared → watching → working → stop / error / interrupted`，支持 `--stall-timeout` 检测对方卡在权限审批时主动触发 `needs_input` 求救。
   - 主 Agent 可同时扇出多个子任务（`--group` + `--group-size`），总线等全部子任务到终态后**只汇总唤醒主 Agent 一次**。
5. **防 Prompt Injection 只读验收**：唤醒仅投递固定短模板与任务 ID，绝不把外部正文直接塞进唤醒指令；发起方醒来后通过 `synapse result <task>` 在只读通道校验 SHA-256 与锚点后提取正文。
6. **原生神经突触控制台（`AgentSynapse.app`）**：
   - **神经突触与路由**：实时交互拓扑画布，自动过滤**仅展示本机已安装的 Agent / App / 终端 / CLI**，支持草稿预览与显式保存（`⌘S`）/ 还原；
   - **任务监控台**：`活跃 / 已归档` 双视图，支持 **按目标会话 / 按源会话 / 按状态 / 时间流** 4 种分组、整会话一键归档/恢复/切到会话、双页签实时搜索、AGY/ZCode 会话标题自动同步、展开/收起状态持久化、窗口尺寸固定与防积压自动清理；
   - **权限与守护**：一键把 MCP + Skill 接入本机所有已装宿主，实时查看辅助功能 / 屏幕录制权限与守护进程状态。

---

## 支持矩阵（全量实机验证）

> 以下全部 Agent 与终端均已在 macOS 实机逐一安装并端到端实测验证。

### Agent 支持列表

| Agent | 原窗口 App (`app`) | 终端 TUI (`tui`) | 原生 CLI (`cli`) | 原生 ACP（零权限） | 说明 |
| --- | --- | --- | --- | --- | --- |
| **Antigravity (`agy`)** | ✅ 派单 / 监听 / 草稿检测 / 侧栏切会话 / 标题同步 | — | ✅ `agy --print` 零权限直连 | — | 自动读取 `conversation_summaries.db` 同步改名后的会话标题 |
| **Codex (`codex`)** | ✅ `ChatGPT.app` 原生队列回传 / 草稿检测 / 侧栏切会话 | ✅ 6 大终端新标签续聊 | ✅ `codex exec` + 会话 ID 捕获 | ✅ 支持 `acpx` | 自动跳过小浮窗优先抬起主窗口 |
| **ZCode (`zcode`)** | ✅ 6 态 SQLite WAL 监听 / 草稿检测 / 温和发送 / 聚焦与归档识别 | — | — | — | 封闭桌面 App 标杆适配，支持已归档会话状态识别 |
| **Claude Code (`claude`)** | 🧪 `Claude.app` 仅基础聚焦（推荐走 TUI / CLI） | ✅ 6 大终端新标签 `claude --resume` | ✅ `claude -p` + 会话 ID 捕获 | ✅ 支持 `acpx` | 推荐默认 `tui` 或 `cli` 通道 |
| **OpenCode (`opencode`)** | — | ✅ 终端直接运行 | ✅ `opencode run` | ✅ **自动识别 `opencode acp`**（实测零配置直连 + 会话 ID 捕获） | 安装即自动优先走标准 ACP JSON-RPC 2.0，零权限 |
| **Gemini CLI (`gemini`)** | — | ✅ 终端直接运行 | ✅ `gemini -p`（需先完成登录） | ✅ **自动识别 `gemini --acp`**（需先完成登录） | 安装即自动探测 CLI 与 `--acp` 通道 |
| **Cursor (`Grok Build`) / Windsurf (`Devin`)** | ✅ 窗口拉起 / 聚焦 / MCP 发起调度 | — | — | — | 可直接通过 MCP 作为发起方调起其他 Agent，深度监听可按 `TargetAdapter` 扩展 |

### 终端支持列表（用于 `tui` 通道自动新标签进入会话）

| 终端 | 状态 | 实现方式（全部实机验证） |
| --- | --- | --- |
| **Wave Terminal (`Wave.app`)** | ✅ 已实测 | 单次 macOS `Cmd+T` + AX 实证确认新标签（杜绝多开与误写旧窗格）+ 实机 shell 执行通过 |
| **macOS 终端 (`Terminal.app`)** | ✅ 已实测 | 原生 AppleScript 新标签执行（兼容中英文 `Terminal` / `终端`）+ 实机 shell 执行通过 |
| **iTerm2 (`iTerm.app`)** | ✅ 已实测 | 原生 AppleScript 新标签执行 + 实机 shell 执行通过 |
| **Ghostty (`Ghostty.app`)** | ✅ 已实测 | 原生菜单栏 `New Tab` + 实机 shell 执行通过 |
| **WezTerm (`WezTerm.app`)** | ✅ 已实测 | 原生菜单栏 `New Tab` + 实机 shell 执行通过 |
| **Warp (`Warp.app`)** | ✅ 已实测 | 自动拉起、聚焦与快捷键开标签（首次使用需先完成 Warp 登录） |

---

## 支持的操作系统与环境要求（按需满足）

当前仅在 **macOS 12+（Apple Silicon & Intel）** 完成全量实机验证，按你实际使用的 Agent 通道准备环境即可：

| 使用场景 | 必需环境 | 说明 |
| --- | --- | --- |
| **只用原生 CLI / ACP 互控**（如 `codex` / `claude` / `agy` / `opencode` / `gemini`） | **macOS 12+** + **Python 3.9+** | **零权限、零编译、零第三方依赖**，无需安装 `.app`，无需授予辅助功能或屏幕录制权限 |
| **需要控桌面 App（ZCode / Antigravity / ChatGPT）或终端 TUI / 图形控制台** | **macOS 12+** + **Python 3.9+** + **Xcode Command Line Tools (`swiftc`)** | 需要构建并授权 `AgentSynapse.app` 一次 **辅助功能** 与 **屏幕录制** 权限 |

---

## 快速安装与零手工接入

### 1. 一键构建、安装并自动接入本机 Agent（推荐）

```bash
git clone https://github.com/cannnnn226/agent-synapse.git
cd agent-synapse

# 一步完成：编译原生引擎 + 安装 /Applications/AgentSynapse.app + 注册 CLI + 自动接入已装宿主（MCP + Skill）
bash install.sh --integrate
```

> 如果你**只用零权限 CLI / ACP 模式**（不需要桌面控制台 `.app`），只需把 `bin/synapse` 加入 `PATH`，然后执行 `synapse integrate apply` 即可。

`synapse integrate` 会自动探测本机已安装的 **Antigravity / Codex / Claude Code / ZCode / OpenCode / Gemini CLI / Cursor / Windsurf**，以非破坏方式合并写入 MCP 配置并安装独立 Skill（修改前自动生成 `.synapse-bak` 备份）：

```bash
synapse integrate status   # 查看各宿主接入状态
synapse integrate apply    # 一键接入（幂等，也可在 App「权限与守护」页点按钮执行）
synapse integrate remove   # 一键干净移除
```

### 2. 授予桌面权限（仅桌面 App / TUI 模式需要）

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

只有先接入，各个 Agent 才会认识 `synapse_*` 工具并知道如何跨 Agent 派单：
- **图形界面**：打开 `AgentSynapse.app` → 左侧 **「权限与守护」** → 点击 **「一键接入全部」**；
- **或终端命令**：运行 `synapse integrate apply`（安装时如果跑的是 `bash install.sh --integrate` 则已自动完成）。
- 接入完成后，**重启一次你正在使用的 Agent** 让 MCP 配置与 Skill 生效（需要控桌面 App / 终端 TUI 的话，顺手在同一页授予辅助功能与屏幕录制权限）。

### 第 2 步：在控制台里选好每个 Agent 的通道

打开 `AgentSynapse.app` → **「神经突触与路由」**：
- 画布会自动扫描并展示你本机已安装的 Agent（未装的不显示）；
- 点击任意节点，选择它在本机的默认交互/回传方式（`原窗口 App`、`终端 TUI`、`原生 CLI`、`ACP 协议` 或 `仅提醒我`），TUI 模式可直接选择你常用的终端（Wave / Terminal / iTerm2 / Ghostty / WezTerm / Warp）；
- 平时不用的 Agent 可在右侧卡片点 **「禁用」** 隐藏，保持画布清爽（随时在画布下方一键恢复）；
- 调完点右下角 **「保存配置（⌘S）」** 立即生效。

### 第 3 步：在任意 Agent 对话框里用自然语言直接派单（无需背命令）

因为第 1 步已经把 MCP 工具和协作规范装进了各个已装 Agent，你平时只需直接跟当前正在聊的 Agent 说：

- **单向派单 + 自动唤醒**：*「把这个前端样式修复派给 ZCode 的 xxx 会话去做，做完自动通知我验收」*
- **并行扇出 + 一次汇总（Barrier）**：*「同时派 Codex 跑后端单测、派 Claude Code 审这份 diff 的安全风险，两个都完成后再汇总告诉我」*
- **免权限 ACP / CLI 委派**：*「用 OpenCode 帮我给这个模块补齐边界单元测试」*

主 Agent 会自动调用 `synapse_*` 工具完成派单与后台零轮询监听；对方做完后，Synapse 会等你键鼠停顿且输入框无草稿时温和唤醒原会话，不会在你打字时抢焦点或覆盖草稿。

### 第 4 步：在「任务监控台」随时查看、跳转与归档

点击顶部菜单栏图标或 Dock 中的 `AgentSynapse.app` → **「任务监控台」**：
- **切到会话**：点会话头上的 **「切到会话」**，一键跳回对应桌面 App 会话；如果是终端 TUI（如 Claude Code / Codex），会自动在你绑定的终端里新开一个干净标签页执行续聊命令；
- **多维度查看与搜索**：支持按 **目标会话 / 源会话 / 状态 / 时间流** 切换分组，并在 **活跃 / 已归档** 双页签中实时搜索会话名、派单号或 Agent；
- **整会话归档与防积压**：点会话头 **「归档」** 或顶部 **「归档已完成」** 即可整会话收纳，随时可在「已归档」里恢复；超期/超量历史记录也会在后台自动滚动清理。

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

# 后台异步 + Barrier 并行扇出（全部完成后仅汇总唤醒发起方一次）
synapse run --to codex --group g1 --group-size 2 --background --prompt "跑后端单测"
synapse run --to claude --group g1 --group-size 2 --background --prompt "查安全边界"
```

### 路由与终端配置（也可在控制台 App 中可视化配置）

```bash
synapse config show
synapse config set-wake --agent all --mode app             # 全部统一走原窗口 App
synapse config set-wake --agent claude --mode tui          # Claude Code 走终端 TUI
synapse config set-terminal --agent claude --terminal Wave # 绑定 Claude TUI 到 Wave 终端
synapse config set-app --agent codex --app ChatGPT         # 绑定 Codex 到 ChatGPT App
synapse config reset                                       # 恢复智能默认
```

### 可见桌面 App 派单闭环（如 ZCode / Antigravity）

```bash
# 1. 登记派单（--from auto 自动识别当前宿主）
synapse prepare --from auto --to zcode:<sessionId> < prompt.txt

# 2. 核对窗口与草稿 → 温和聚焦/后台发送 → 确认进入零轮询监听
synapse gui draft-check --app ZCode
synapse gui bg-send --app ZCode --file stamped_prompt.txt
synapse confirm <task>

# 3. 查询状态 / 收到唤醒后只读验收 / 取消
synapse status <task>
synapse result <task>
synapse cancel <task>
```

### 过程文件防积压清理

Synapse 默认在后台自动滚动清理超过 **14 天** 或超出 **200 条** 的已结束派单及其过程日志（始终保护运行中/待重试任务），也可手动预览与清理：

```bash
synapse prune --dry-run                    # 预览可清理项
synapse prune --days 7 --max-count 100     # 按自定义策略清理
```

---

## 本地测试与验证

```bash
# 1. 原生 Swift 桌面引擎离线自测（8 项）
synapse gui --selftest

# 2. Python 全矩阵离线单元测试（22 项，覆盖跨 Agent 互控、自调、温和避让、错窗/禁切窗硬闸门、Barrier 汇聚与异常收口、MCP/ACP、一键接入与自动清理）
python3 -B -W default -m unittest discover -s tests -v
```

---

## 安全与隐私

- **100% 本地运行，零遥测**：不连接任何云端中继，不上传任何聊天内容、截图或配置。
- **最小权限与文件保护**：所有派单记录、本地 Unix Socket 均以 `0600` 权限保存在 `~/.agent-synapse/` 与 `~/Library/Caches/local.agent-synapse/`；`synapse result` 内置记录权限与 SHA-256 防篡改校验。
- **非破坏式宿主接入**：`synapse integrate apply` 修改宿主配置文件前自动备份 `.synapse-bak`，保留用户原有全部 MCP 与 Skill 配置。

## License

[MIT](LICENSE)
