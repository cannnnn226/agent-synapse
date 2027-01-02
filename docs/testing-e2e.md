# Agent Synapse 投递与实收测试指南

## 独立验证 Wave 原终端续聊

Apple 芯片的 macOS 上，需安装带签名的 Wave 后端和 npm 版 Claude Code。已验证 Wave 0.14.5、Claude Code 2.1.326。此项单独执行，默认回归不启动这两个程序。准备 Node.js 与隔离的 xterm 测试依赖。依赖仅用于终端可见区复核，安装后可离线运行。

```bash
deps=$(mktemp -d)
npm install --prefix "$deps" --ignore-scripts --no-audit --no-fund @xterm/xterm@6.0.0
for entry in cli mcp; do
  SYNAPSE_TEST_NODE_MODULES="$deps/node_modules" /usr/bin/python3 -IB tests/run_wave_claude_offline.py "$(command -v claude)" "$entry" || exit 1
done
```

脚本新建临时 HOME、独立 Wave 后端和两个终端块。隔离环境只允许回环网络，模型由本机模拟。先让原 Claude 交互进程产生首答，留下未提交的草稿，再让另一标签处于活动状态。分别通过独立的 CLI 进程和常驻 MCP 标准输入输出接口，以会话 ID 走 `prepare → send → confirm → result`，要求以下各项同时成立。

1. 原终端的进程和会话未变，原始输出的新增部分出现了模型只对续聊请求返回的答案。公开取回的结果与该答案相同。
2. 模型仅收到一次续聊请求，原会话的入队、同伴来源和终答顺序正确。会话中的发送进程必须与实际执行发送的 CLI 进程或 MCP 工作进程一致。
3. 另一终端无输入，活动标签不变。测量结束后在测试终端只发一次回车，核对原草稿被完整提交。

`verify_wave_screen.cjs` 以 Wave 测试终端的 145 列、48 行将输出回放到 xterm。要求增量加载、等待两秒后、重新加载三种状态的可见区内都有唯一的新答和原稿。另一终端两者都不能有。负对照在内存副本中清屏，检验历史字节仍在时窗口内的答案确已消失。此项未启动 Electron 前端，不证明窗口已绘制或真实模型可用。结束时检查测试进程已退出、临时 HOME 已删除。

## 运行仓内回归

在 macOS 上准备 Python 3.9+ 和包含 `swiftc` 的 Xcode Command Line Tools，从仓库根目录运行。

```bash
bash build.sh
bash scripts/run_e2e.sh
```

1. Python 阶段以临时 `HOME`、`SYNAPSE_HOME`、`SYNAPSE_DISABLE_LAUNCHCTL=1` 和隔离通知接收文件 `SYNAPSE_NOTIFICATION_SINK` 运行 `unittest discover -s tests`（所有测试通知与 `osascript` 兜底均被重定向至临时 JSONL，绝不向真实 macOS 通知中心发横幅）。多数测试使用临时会话文件、模拟进程或本地协议子进程。装有 WezTerm 时还会启动私有 mux，缺少相应二进制时该项标为 `skipped`。
2. `tests/run_native_decision_tests.py` 用 `swiftc` 编译生产决策、分块与发键逻辑，以内存编辑器替代 AX、SkyLight、桌面和剪贴板。可单独运行 `python3 -B tests/run_native_decision_tests.py`。
3. 原生自测运行 `dist/synapse-gui --selftest`（同样注入 `SYNAPSE_NOTIFICATION_SINK`），也可用 `SYNAPSE_GUI_BIN` 指向本次构建的可执行文件。该阶段使用独立命名剪贴板和临时配置，并只读探测本机权限、空闲时间和窗口。

错会话等待和原会话热态的三条 MCP 响应时限用例，先用 `--fixture-ready` 单独检查临时生成的模拟程序。它必须在 8 秒内正常启动，不能写事件或改变宿主状态。然后才从真实 `synapse_send` 请求发出开始计时，仍要求 2 秒内返回。预检、投递、等待任务持久化和后台进程启动都算在响应耗时里。这项指标不覆盖首次启动真实桌面 App。

### 监控台提醒

原生自测 `task_monitor_mark_read_scope_persistence_and_new_alert` 在临时目录加载真实格式的任务和对话，通过 AppKit 控件验证单条已读、重新关注、批量已读和撤销。它同时检查折叠记录、搜索与状态筛选、归档隔离、跨分组同步、无关联任务的消息、重载后保留已读，以及同一时间戳下错误或投递尝试变化时重新提醒。布局自测覆盖中英文和 680、820、920 三种窗口宽度。

已读状态单独保存在 `$SYNAPSE_HOME/monitor-read.json`，默认位于 `~/.agent-synapse/`。按任务或独立消息身份匹配本次异常，仅保存标识和状态指纹。测试逐字节核对操作前后的任务与对话文件，确保没有改写执行结果或回执。模拟用户目录与真实数据隔离。

### 反重力托管通道

常规回归包含以下隔离测试。单独复跑可执行 `python3 -B -m unittest -v tests.test_agy_sidecar_config tests.test_agy_sidecar tests.test_agy_sidecar_delivery`。测试在临时用户目录中启动本地进程，使用模拟的 `agentapi` 和会话记录，无须真机登记或账号。

| 范围 | 验收条件 |
| --- | --- |
| 登记与撤销 | 必须明确同意全会话范围及代用户身份。仅开本项，保留其他条目和 Hook。旧单会话不自动扩权，过期确认无法撤销新登记。 |
| 写入前 | 无目标探测不发信，逐条校验主会话。一个宿主分别向两个会话发送相同正文，核实回复各自归属且另一个会话不变。宿主身份、路由、时限、正文摘要和在途记录须一致。路由禁用、配置截断或重复键、预检中插话、旧桌面等待单均须零发送。 |
| 写入后 | 去重跨进程重启有效。回包丢失或缺本次提交证明时，不能凭外部同文确认，也不能重发。迟到实收和重复收件分别核对。 |
| 双向任务 | 真实 MCP 进程完成长文派单、确认和原答复读。反向用隔离 Codex 会话触发结果回传，核对一次写入、丢回执、重复复核和原结果可读。 |
| 控制台 | 原生自测核验一次授权、默认取消、路由关闭、等待连接、旧登记与撤销。详情核对请求与回复摘要、回调证明和脱敏。取消、插话、重复步、工具调用和错误会话均拒显，展开不消费结果。 |

模拟宿主只能验证 Synapse 的决定与调用次数。真机验收要单独保存投递阶段的 `dispatchDelivery` 与返回阶段的 `deliveryState`。原请求直返完成后，顶层 `receiptVerified=false` 表示没有再次向发起方 App 发送唤醒消息。目标实收看 `dispatchDelivery.receiptVerified`，回复取回看 `returned_inline` 和复读一致性。还要在目标会话正文区分别确认用户消息与独立回复，并核对安装版任务详情里的「已核验结果」。正式包的宿主识别、并发打字、原会话唯一实收和空闲发起方的主动唤醒须分别记录。详见[真机验证条件](antigravity-sidecar.md#真机验证条件)。

可选附加入口（默认全关，绝不隐式触碰用户桌面或真实发信）：

- `bash scripts/run_e2e.sh --live`：在默认隔离回归后运行本机只读探测（`synapse gui check-permissions`、`synapse gui runtime-info`、`synapse setup --doctor`），不发消息，也不能替代原窗口实收。
- `bash scripts/run_e2e.sh --electron-offline <Electron.app> [--report <report.json>]`：单独运行隔离真实 Electron 离线收件与重挂回归并产出结构化报告（可加 `--with-default` 串联默认全量）。
- `bash scripts/run_e2e.sh --real-host-verify <bundle.json> [--report <report.json>] [--verify-live-store]`：单独运行真实宿主生产投递证据只读验证器（对应 `scripts/verify_real_host.py`，区分 `passed` / `failed` / `blocked` / `not_run`，退出码分别为 `0 / 1 / 2 / 3`），用于复用核验生产实测证据包。

> **双 `TMPDIR` 跑法注意**：请错开顺序执行仓内与仓外 `TMPDIR` 回归，不要并发启动两套含临时 `SKILL.md` 夹具的测试，以免 `test_r16_skill_archive.py` 扫描仓内路径时撞到另一进程尚未清理的仓内临时夹具。

报告结果时注明所用二进制与 SHA-256、通过、失败、阻塞和未执行项。

## 隔离 Electron 编辑器实测

默认回归把桌面边界放在内存中。修改富文本回读、后台按键或应用启动策略时，再运行独立实测。需要已构建的签名应用、本机辅助功能权限和专用的 macOS Electron 测试运行时。在 Electron 44.7.0 上验证过以下步骤。

```bash
# ELECTRON_ZIP 指向本机已有的官方开发运行时压缩包。只在临时副本内设置后台启动。
fixture_dir="$(mktemp -d)"
ditto -x -k "$ELECTRON_ZIP" "$fixture_dir"
plutil -replace LSUIElement -bool true "$fixture_dir/Electron.app/Contents/Info.plist"
bash scripts/run_e2e.sh --electron-offline "$fixture_dir/Electron.app" --report "$fixture_dir/electron-report.json"
```

脚本只向自己启动的透明离线窗口发送合成文本。窗口忽略鼠标，禁止激活，编辑器通过真实键盘事件和段落 DOM 形成正文。脚本将 PID、随机窗口标题与本次测试绑定，调用签名包中的 `bg-send --direct --no-flash`。可用 `SYNAPSE_GUI_BIN` 指向另一个已签名的应用包内可执行文件。每例按实际按下回车时编辑器收到的 UTF-8 正文计算 SHA-256，核验累计提交顺序和次数，同时采样命令进程是否进入 Dock。这能验证 macOS 按键、回读和编辑器收件，真实 Agent 的原会话实收仍须另外核验。

要核对已安装守护进程，在上面的测试命令前设置 `SYNAPSE_ELECTRON_REQUIRE_DAEMON=1` 和 `SYNAPSE_GUI_BIN=/Applications/AgentSynapse.app/Contents/MacOS/synapse-gui`。测试先核对运行版本和权限，再逐次核对套接字对端 PID。连接失败时直接报告失败。报告中的 `transportMode` 可区分直连和守护进程。单独编译的重挂撤回测试仍需当前终端具备辅助功能权限。

离线套件包含 24 项。提交后失焦的 7 项对照逐项核对回车次数、编辑器实际收件和提交证明。47 字短文与 1007 字连续重绘 26 次段落子树后应有证明，失焦改稿、另一编辑器接手、标题变化、整节点重挂和未指定会话均须拒签。即使离线编辑器收到了正文，也不能省略证明断言。

其余 17 项覆盖8 字短文、70 字短文、最小缩进 `A\n   - B`、1007 字单行、等长无缩进列表、两份 1007 字缩进列表（第 139 / 152 UTF-16 单元进入首段缩进）、长会话 45ms DOM 异步回读滞后、已有草稿拦截、含附件拦截、写中篡改截断拦截、双页面隐藏离屏节点不阻断活动页 + 真无输入框严格报 `no_composer_found`、真实重挂残文 `[42,0,16]` 检出与阻断新发送，1007 字提交后延迟 1.6 秒清空且只提交一次、回车后内容被替换再清空时拒绝生成证明，以及在具备直接辅助功能权限的终端下执行的 `remount_case`（单 `AXGroup` 两 `AXStaticText` + 顶层 `\n\n` + 焦点短跳回 `AXWebArea` + `0,0` 起始光标 + `AXSelectedText=noValue`/`AXStringForRange` 交叉验证 + 一次性撤回与防重放；调用终端无直接辅助功能权限时如实记为 `blocked`，绝不伪报通过）。当调用壳无直接辅助功能权限时，脚本会通过 `runtime-info` 核验常驻 `AgentSynapse.app` 的 `loadedBinarySha256` 与待测二进制一致且 `stale=false` 后才经守护 RPC 运行。macOS 的 Chromium 顶层 AXValue 可能把 `A\n   - B` 显示成 `A   \n- B`。只有自动提交时、段落树逐字节等于本次已写内容、且能从该树逐字节重建顶层字符串，才接受这种差异。提交前再次比对顶层和完整正文。草稿检查、试写清理和精确撤回不适用这条规则。

透明窗口首次挂载时，测试先用带 PID 和随机标题的 `bg-send --dry-run` 等待编辑器就绪。等待期间不写正文，不重试提交。离线 Electron 用例与真实 Agent 原会话回执分别统计。

## 桌面投递与回传回归

| 验证范围 | 运行入口与判定 |
| --- | --- |
| 提交后读取 | `tests/native_delivery_cases.swift` 的 `r18_submit_` 用例覆盖延迟清空、接管、读失败、取消和超时。清空要连续确认两次。失败时不生成证明、不二次提交，保留用户新草稿。 |
| 提交后失焦 | `tests/native_delivery_cases.swift` 的 `r19_blur_` 用例核对原控件身份、文档焦点、重挂、附件、改稿和用户接手。 |
| ChatGPT 提交后替换输入框 | `r19_blur_turn_*` 核对新增用户消息和替换后的空输入框。反例包含历史同文、正文变化、重复追加、草稿、再次重挂、列表重建、其他控件接手、旧节点不可读和用户切入前台。 |
| 诊断与重复投递 | `tests/test_r19_readback.py` 覆盖 MCP 直接发送、回复、候投、派单和只读审计，核对写前退避可重试，残文和未知态同键零重发。 |
| [长文与同轮插话](r18-receipt.md) | `tests/test_r18_receipt.py` 与 `tests/test_r18_app_roundtrip.py` 核对长文转义、重复、证明归属与完整投递流程。历史消息只读重放，匹配候选不计入已验证实收。 |
| [反重力未开窗](r18-cold.md) | `tests/test_r18_cold_window.py` 验证原单等待、自然开窗、取消、超时、进程更换与恢复。使用隔离宿主，不验证真机静默启动。 |
| 跨宿主回传 | `tests/test_r18_host_routes.py` 让 Claude、ZCode、OpenCode、Gemini、Cursor 和 Windsurf 六种身份，经真实 MCP 标准输入输出向隔离的 Claude 和 ZCode 存储发起任务。排除同宿主后共十条路线，核对长文单次写入、拒绝错误发起方、直返、绑定回传与通知后取回。 |
| 实收报告 | `tests/test_r17_host_verifier_and_runtime.py` 校验实收匹配方式来自本次唯一锚点，兼容实时整数键与归档字符串键。未取得本方提交证明时，报告仍须拒绝通过。 |
| [常驻 MCP 升级](r18-runtime.md) | `tests/test_r18_runtime_rotation.py` 通过真实 stdio 验证连接不变、空闲切换、失败保留旧进程及未知结果不重放。旧版连接首次升级仍需重连。 |

以上回归均由 `bash scripts/run_e2e.sh` 运行。真实 Electron 需另跑上方的离线套件。验证多宿主时要分开报告发起方、目标方和实收证据。模拟存储和模拟编辑器通过不能算作目标 App 真机通过。

## 运行态版本自省与历史实收只读审计

- **运行态版本与过期检测**：`synapse gui runtime-info` 返回常驻 `AgentSynapse.app` 加载到内存时的二进制 SHA-256 与磁盘实时哈希对比（`stale` 布尔值，走独立 `readOnlyQueue`）；`synapse agents`、`synapse setup --doctor` 与 MCP `synapse_agents` 的 `runtime` 字段会汇总当前进程内存源码指纹、磁盘实时指纹、全机常驻 `synapse.cli mcp` 进程注册状态（`0600` 写入 `~/.agent-synapse/runtime/mcp-<pid>.json`）、未接入自省的旧版常驻进程（如实标 `legacy_uninstrumented` 与 `loadedVersionVerified=false`，绝不凭 PID 或 mtime 冒充已加载新版）、版本混用（`mixedVersionDetected`）与当前进行中任务数（`activeInFlightTasks > 0` 时明确提示 `busy_do_not_interrupt`，忙时推迟执行进程换代，空闲后仅对兼容版本自动切换）。
- **历史实收只读归因**：`synapse audit-receipts [--conversation <conv-*>] [--id <tid>] [--only-unconfirmed]` 对历史派单与单向记录执行 100% 零写盘归因，严格区分任务执行态（`executionState`）与消息投递实收（`deliveryAttribution`：`confirmed_delivered` / `verifiable_delivered_readonly` / `confirmed_unsubmitted` / `insufficient_evidence_unverifiable` / `returned_inline_no_desktop_wake` / `cancelled_no_delivery` / `interrupted_no_wake_delivery`），要求具备本方 `0600` 提交证明 + 可信存储基线 + 唯一新增精确匹配才可证实，严禁补签、重发、改记录或按同文认领外部消息。

### Antigravity 候投中断

`native_delivery_cases.swift` 用一组内两个 `AXStaticText` 复现标记和正文之间的双换行只出现在顶层的情况。仅当两个叶子与对应行逐字节一致，且顶层等于已写前缀，或与待撤回任务的标记、前缀哈希和段落长度全部一致时，才承认这两处换行。普通草稿检查不采用这种解释。覆盖叶子偏移、修改、错任务、普通通知、只读预检、撤回后重复调用和单次提交。

人工再授权仅适用于候投派单的 `retract_aborted_focus_changed`。调用 `retract_verified_residue` 时显式提供 `reauthorized_focus_abort_sha256`，原生端复核原记录、正文与末尾空选区。只有重新取得输入框焦点并逐字验证全选后才允许删除。原记录不动，唯一的追加记录固定为 `<任务 ID>.focus-retry.json`。`prepared_focus_retry_*` 覆盖焦点返回同一文档、跳至其他控件、用户切入、部分选中、旧记录不符及重复授权。显式启用后台临时访问时，须额外核实原会话可恢复、唯一目标、空草稿和后台状态，并在目标连续预检两次。`retract_background_visit_*` 验证原页恢复、已空零删除、只读不切换、前台拦截、原草稿保护和第三会话接管。目标重新挂载时若光标回到开头，连续两次只读快照完全相同仅允许切回原页，不核准删除。两次之间正文发生变化则不再切页。

若用户另行授权当前页的开头空光标，使用 `reauthorized_start_caret=True` 并提供同一份失焦记录摘要。原生层在主动聚焦前只接受 `0,0`。`prepared_focus_retry_start_*` 对照无授权、位置移至末尾或中间、已有选区和请求切页均须拦截且不消耗追加记录。宿主在开头空光标可能返回 `AXError.noValue`。此时必须从 `AXStringForRange` 读出空范围和逐字匹配的完整正文，再次验证范围仍为 `0,0`。其他错误、范围读取失败、选区变化和正文差异均停止。实际删除前必须取得焦点、完整的选中文字、选区与字符数，且逐字对上。

`test_r16live_followup_retract.py` 在独立目录中检查候投任务的实际派单路由、未变化的转录、在途记录、消息正文哈希、一次性租约和原生入口。派单缺少独立的 `receipt.json` 时，不能将回传 App 当成投递 App。单向消息仍必须保留独立回执。原生校验通过后测试只查找一个不存在的应用，避免操作真实输入框。

## 仓内自动化覆盖

下表文件路径相对于 `tests/`。除单列的私有 mux 与原生自测外，宿主交互使用夹具。

| 场景 | 测试文件 | 检查内容 |
| --- | --- | --- |
| 派单、监听和验收 | `test_synapse.py` | AGY、Codex、ZCode、Claude 的 `prepare` / `confirm` / `watch` / `result`，结果篡改、递归深度、卡住提醒、MCP 双帧与 ACP 子进程 |
| 重启时的并发与旧版本兼容 | `test_receipt_recovery.py`、`../native/Sources/main.swift` | 活进程身份、进程锁争用、启动中断、日志暂空、固定回传路径、组通知断点、取消后迟到实收、单条待确认消息的定时复查，以及单条、整批与按会话归档共用目录锁 |
| 共享输入框与实收归属 | `test_r9_desktop_safe_backoff.py`、`run_native_decision_tests.py` | 无输入框与窗口歧义时禁止前台粘贴，写前退避的请求不能认领同文消息，预检不能误按名称相似的按钮 |
| 公开入口与历史任务 | `test_e2e_regressions.py` | CLI / MCP 单向发送、短 ID 歧义、窗口和会话定位、嵌套草稿、`noFlash`、矛盾回执、重复确认、临时工作区与清理；R8 全量负例（含未确认/无绑定/已归档/取消/历史 `interrupted` 单零复活）、取消与归档竞态、CLI/MCP 零副作用只读诊断，以及模拟登录自启 `LaunchAgent` 拉起真实 `dist/synapse-gui --background` 自动恢复端到端验证 |
| 取消和汇总 | `test_e2e_regressions.py`、`test_synapse.py` | 迟到的 worker 成功或失败均保留取消态，末位中断或执行失败、未齐组保护、长摘要、显式通知与重试 |
| 协议选路和进程回收 | `test_protocol_routing.py`、`test_cli_cleanup.py` | CLI / MCP 的 `auto` 服从当前配置，后台任务执行前复核改动，检查实际选择的命令和参数。覆盖无配置探测、显式通道冲突、缺少 ACP 时禁止回退到 CLI、异会话过滤、超时与中断后回收 POSIX 进程组 |
| 分组归属与回传 | `test_r4_full_bg.py`、`test_receipt_recovery.py` | 超额登记、旧组恢复 `noFlash`、缺成员、混组和人数冲突，重试前再查来源。保留 `executionIssue` 与 `returncode`，检查 `group-status` 和磁盘记录一致 |
| 原会话实收与重启恢复 | `test_receipt_recovery.py`、`test_r4_full_bg.py` | 提交未确认、回执丢失、旧错误码、空白差异、迟到重复、并发同文、硬链接、存储替换和账本损坏；R8 已持久化未发出（并发幂等补发 1 次）、发送中断禁盲发、排队未消费与回执丢失迟到实收自动只读收敛、真实协议子进程 `SIGKILL` 零重放 prompt、混合 Barrier 组与组级收口断点 |
| 按 ID 续聊 | `test_terminal_session.py`、`test_claude_peer.py` | 交互进程、宿主与会话归属，错进程和多候选拦截，独占认领、相同正文、迟到实收只读复核、父链终答 |
| 协议与原终端 | `test_opencode_session_run.py`、`test_gemini_resume.py` | 原绑定单次发送，绑定撤销与超时，历史恢复的项目、UUID、活动终端和终答核验 |
| 终端身份和回车 | `test_terminal_delivery.py`、`test_r4_full_bg.py` | 前台进程参数来自 `KERN_PROCARGS2`，拦截备注伪造的会话标志、不可读参数、草稿和错窗。模拟 WezTerm、iTerm2 的部分回显和写后变化，检查 Terminal.app 写前校验及 Ghostty / Wave / Warp 拒绝路径 |
| 真实 WezTerm 私有 mux | `test_r4_full_bg.py` | CLI 短文、MCP 多行中文与表情发往非活动窗格，核对字节、回车、另一窗格和活动状态。错窗、错会话、未知会话应收 0 字节。接收器只记录字节，不消费 Agent 请求 |
| OpenCode 绑定 | `test_bound_lifecycle.py`、`test_r4_full_bg.py` | 模拟回环 API，使用真实临时登记表和 SQLite 账本。检查定位冲突、撤销、同地址重绑、同会话 POST 顺序、其他会话独立撤销、回包丢失后的只读复查 |
| AGY 后台任务与重启恢复 | `test_agy_lifecycle.py` | AGY 长任务 `GENERIC(RUNNING)`、条件计时器 `TimerCondition`、非 `invoke_subagent` 输出防误认、后台未结束时瞬时 `ERROR` 不提前终止与 `reply_changed` 完整性门禁；R8 真实 watcher 子进程 `SIGKILL` + 服务替身注册丢失 + PID 复用陷阱 + `synapse mcp` 启动入口自动恢复离线完成、正常活任务零打断对照、开机顺序目标存储暂未就绪不误判 `interrupted` |
| AGY 跨请求回复归属 | `test_inband_return.py`、`test_agy_lifecycle.py` | 用独立系统消息分别在终答前、终答后首次领取前、首次领取后插入另一条回复。依次断言中断且不写结果、领取原答、复查原答且只记一次。覆盖普通监听、错误复核、未识别来源、正文提及兄弟任务、状态查询与终止后的迟到回调。使用隔离转录与模拟传输，不向真实会话发送。 |
| AGY 瞬时错误容错与稳态复核 | `test_r15_agy_transient_error.py` | 真实反例 1（TLS 超时 4 秒续跑）与真实反例 2（13 分 17 秒连续 4 次网络重试后恢复）脱敏增量回放、双有界时间窗防无限等、首读已有后续进展、重启后旧误判单归属隔离复核恢复、无后续真实硬终态保留、取消/新 `USER_INPUT` 边界零跨轮泄漏、子 Agent 运行中/进度非终答与 Barrier 组防误唤醒、只读复核零落盘与防篡改校验 |
| 预检与等待共用截止时间 | `test_r15_wrong_session_wait.py` | 对派单和单向消息分别模拟预检在截止前 25 毫秒、恰好到期和逾期 80 毫秒返回。核对原始期限不变、超时零写入、无待投文件。另用真实 MCP 子进程核对各次预检的截止时间和切回后零迟发。 |
| 桌面错会话写前等待与单次恢复 | `test_r15_wrong_session_wait.py` | 真实生产 MCP stdio 驱动隔离多 App 宿主（Antigravity / ZCode / ChatGPT / Claude）：A 零写/草稿与剪贴板完好/零切窗/无全局键鼠空闲门槛、`waiting_target` 自动单次交付+自动 `confirm`+原请求零重发 `inline` 取终答、同会话热态零延迟、草稿/附件/忙多阶段恢复、等待中取消/超时/重启并发锁防双投、路由禁用或变更实时拦截、冷启拒发、写后未知/丢回执只读复核、并发去重、外部同文防劫持、不可等待预检与 `waitTimeoutSeconds=0`，以及默认 `returnVia=auto` 与 `synapse_reply` 错会话等待（MCP 工具清单与参数契约已统一归并至 `test_r16_mcp_guidance_and_no_skill_e2e.py::test_01`） |
| 富文本长文投递与未提交残文分类 | `test_r15fix_richtext_residue.py` | 1007 字脱敏同构夹具（76 步分块、128 字空段边界）在 ProseMirror / ChatGPT / AGY / ZCode AX 读回归一化（`\n\n→\n` 空段折叠、尾 `<br>`、NBSP、零宽锚点、异步回显滞后、段落子节点树）下的修复对照，127/128/129 边界与代理对/ZWJ 跨块边界，真实覆盖/用户改稿/切窗/插附件/切会话/真截断/AX 不可读全量反例（零提交/零盲删/零碰剪贴板），可控隔离 AppKit `NSTextView` + `CGEvent` 管道验证，以及编译真实 `I18n.swift` + `SynapseStore.swift` 核验未提交残文绝不误标「待重试」 |
| 后台可恢复会话切换与前台绝不代切 | `test_r15fix_bg_session_switch.py` | 直接编译生产 `AXTree.swift` + `SkyLightDriver.swift` + `DesktopActor.swift` 与真实生产 MCP stdio 组合回归：前台目标宿主绝不代切转入 `waiting_target` 安全等待，后台目标仅在无激活/无剪贴板/无草稿与附件/目标与原会话唯一可识别且可恢复全部满足时临时切往目标投递并自动切回原会话且核实恢复，原会话不可识别/歧义/含草稿附件拒绝切走，显式窗口严格区分可等待与无效歧义，切中用户接手或选第三会话不抢回，以及失败恢复、取消、冷启动不代切、主动跳转保留与并发多单防切串 |
| 两阶段写边界取消与崩溃防重发 | `test_r15fix_cancel_crash_idempotency.py` | 写前取消零发送与跨写边界在途取消防覆写实收审计、截止时间严守、真实独立子进程跨写边界 `SIGKILL` 崩溃后重启仅只读复核零二次投递、并发竞态、归属鉴权与外部同文零接管 |
| 仓库 Skill 归档、零分发与安装脚本幂等 | `test_r16_skill_archive.py` | 断言活跃分发路径 `skill/SKILL.md` 及 `skill/` 已移除、`docs/archive/agent-synapse-skill.md` 存在且与历史 SHA-256 逐字节一致、`docs/archive/README.md` 含过时旧示例警示/来源提交/SHA-256 与恢复说明、安装脚本/源码不再指向活跃 `skill/SKILL.md` 或宣传 `MCP + Skill`（剔除排版与文档措辞类伪回归），以及在隔离临时 `HOME` 中实跑 `install.sh`（默认安装、`--integrate` 仅 MCP 接入、升级重跑与二次运行幂等），验证零写入 Skill 且既有用户配置与模拟旧 Skill 副本（含 OpenCode/Gemini/Windsurf 风格、软链与自建 Skill）100% 逐字节原样保留 |
| 仅 MCP 桥接接入层与无 Skill 生产闭环 | `test_r16_mcp_only_bridge.py`、`test_r16_mcp_guidance_and_no_skill_e2e.py` | 覆盖全部 8 家支持宿主配置格式与仅 MCP/仅 Skill/两者/均无 4 组合、旧 Skill 不可读/断链/损坏零影响、旧版 Skill 参数弃用零写盘、配置态与运行时加载区分、旧账本与外部/共享/篡改/历史旧 MCP 二次确认保护；以及作为唯一 MCP stdio `tools/list` 契约校验入口（精确 17 工具名集合、唯一性、必要参数/默认值与防误调/防盲重发边界，替换分散的固定总数重复断言），并在零 Skill 干净 HOME 中驱动隔离 App 夹具验证错会话等待→自动单次交付与 confirm→原请求直取终答、同对话回复、路由拦截、未提交残文禁重发、在途取消不假报与新旧 MCP 重载边界 |
| R16-live 富文本三层授权、跨进程截止取消锁、并发唯一归属与 P0/重启生产事故闭环 | `test_r16live_native_queue_cancel_lock.py`、`test_r16live_deadline_cancel_bridge.py`、`test_r16live_concurrent_and_e2e.py`、`test_r16live_incident_p0.py`、`test_r16live_followup_retract.py`、`native_delivery_cases.swift`、`../native/Sources/main.swift` | 三层富文本读回与授权隔离（`.midWritePrefix` / `.submitAuthorization` / `.strictCleanup`，严拦多添空行、行内 `U+200B`/`U+FEFF`/`U+2060`、预期尾换行丢失与先展开后缩减，保 1007 字正常空段投递，原生决策覆盖缩进、部分空格移位、过期段落和提交前投影变化：含真实 `ChatGPT.app` 111/112 `AXEmptyGroup` 段落树逐分隔位置校验与跨段矛盾 `"A\n\nB\nC"` vs `"A\nB\n\n\nC"` / 前后空段 / 空白行 / 异步过期子树 / 同级多段拒提交与拒清理，以及受保护精确残文撤回 `retract-residue` 全量正反例：原单绑定规范租约防换文件名/token 重放、原生入口无捷径校验、双可用正文框/焦点查询失败/选区丢失或仅选末段/用户改选/CR-LF 零归一化原始字节比对/点击前切前台零点击零选择零删除/禁改保存 App 路由/超时未知态只读复核）；跨进程 `--deadline-epoch`/`--cancel-file`/`--caller-pid` 穿透至原生 `GUIServer` 队列与 `flock` 严格锁失败拒发（Swift 自测另含短命令不注册 Dock 的检查）；`receipt.py` 多尝试 `attemptTokens` 防误擦、4 进程真实并发锁 0 双签（及异常路径零孤儿进程），以及基于持久化卷 UUID (`vol:<uuid>:<ino>`) + 单 fd 连续性指纹 (`birthtimeNs`/文件长度/首尾窗 SHA-256) 的重启重挂载 `st_dev` 漂移容错（严防换卷同 inode、同路径换文件、原地截断重建、串会话、同挂载新旧账本/在途双签、历史缺指纹旧记录如实拒认与外部同文零接管）；以及 P0 生产事故全链条回归：可候投预检从首跳静默零通知、废除全局通知抑制防并发吞通知、严格区分写后「投递待确认」/写入中断「待核查」/写前「未送达或已就绪」文案、组回传 `missing_gui_bin_or_app`/`missing_session_locator`/`bg_send_timeout` 系统兜底通知只展示真实完成/异常/取消数与查看入口且不泄组名/短 ID/CLI 命令（同时原会话结构化回传仍保留全部 7 项短 ID）、关闭候投/成功/迟到实收精确撤回归属通知、原生真实 Unix Socket 对端断连零 `SIGPIPE` 存活与 `readOnlyQueue`/`actionQueue` 分离、AX 热路径几何剪枝与单次 IPC 超时、以及答复丢失时仅凭本方 0600 原子落盘提交归属证明（`--submit-proof-file`）+ 目标权威唯一实收收敛恢复监听（无本方证明严禁劫持外部同文） |
| 任务摘要与安全退避 | `test_task_summary.py` | 显式 `--title`/`title` 优先、53 字长显式标题完整保留悬停/搜索、邮箱紧接中文/北美电话/相对路径脱敏、共享输入框 `preflight_shared_editor_non_atomic_submit` 写前退避、OpenCode 真实本地回环原子投递对照，以及 AGY/Codex(`session_index.jsonl`)/OpenCode 真实会话名与重命名解析（不退回原始长提问） |
| 全量矩阵与动态门禁 | `test_full_matrix_coverage.py` | 8 家内置 Agent 显式 caller 全链路与同主 MCP `confirm`、Gemini/Cursor/OpenCode 显式 `cli` 一致性、6×4 终端真实驱动行为、32 CLI + 17 MCP 实际执行覆盖 |
| R17 真实层验证器、运行态过期检测、历史实收审计与双页面/重挂差异回归 | `test_r17_host_verifier_and_runtime.py`、`native_delivery_cases.swift`、`../native/Sources/main.swift`、`electron_readback/` | 真实宿主只读验证器（`synapse/host_verifier.py` + `scripts/verify_real_host.py`）四态判定与全量严格证据负例（缺证据、缺锚点/锚点与计数矛盾、负计数、缺正文哈希、0 次提交、缺基线位置、缺附件状态、缺前台/串窗/残文显式布尔、串会话、重复、残文、旧数据、仅返回码/仅清空、版本过期、抢前台、8 宿主覆盖诚实清单）；原生 `runtime-info` 二进制哈希过期检测与独立只读队列；真实隔离 MCP 子进程 `0600` 指纹注册、磁盘源码改动过期检测、混用与进行中禁打断及旧版未自省进程诚实标注；历史实收零写盘只读归因与 `manual_required` `recoveryCount` 幂等防刷盘；以及双页面隐藏/离屏 `AXWebArea` 裁剪防 `no_composer_found`、重挂 `dryRun` 在 `AXWebArea` 焦点 + `0,0` 光标 `AXSelectedText=noValue`/`AXStringForRange` 与长会话异步滞后回读对照（`electron_readback/run.swift` 始终校验 `remount_case` 独立编译） |
| 路由硬边界、冷启动、外部隔离与多轮对话 | `test_r10_routing_conversations.py` | 用户配置强制生效（零越权进程/零降级、阻塞时结果仍可读）、`app_not_running` 受控冷启动等待输入框就绪与 `--no-launch` 退避、冷启错宿主/缺证明零写入、未投递 `prepared` 拒 `confirm`、无提交证明超时/写中止拒认外部同文（含 `startup` 恢复与时间线同步）、单向复核 `task.json` 与对话同步、同键前置占位去重与冲突拦截、Codex `composer` 轮次逆转义范围限定、精简自动回传（`<=80` UTF-16 单元，保留来源/任务号/只读提取与权限校验）与写前冲突/写中中断保护、单向通知箭头方向修正（发送方 → 收件人）、`SYNAPSE_NOTIFICATION_SINK` 测试通知隔离（含 `osascript` 兜底）、同次投递临时兜底唯一 ID 去重、迟到权威实收定向撤回与撤回失败在单向/任务/恢复三处按同 ID 重试，以及同一对话三轮往返、并行双话题隔离、任务回传归属、复验与非参与方拒读 |
| 原生投递决策 | `run_native_decision_tests.py`、`native_delivery_cases.swift` | AX、定向 PID、SkyLight 和微闪。覆盖 R10 跨应用输入零误拦（其他前台应用忙/点击/按键时后台目标正常投递；目标在前台忙或并发输入必停；目标改稿必停）、精简自动回传单次 `AXSetValue` 写入与 SkyLight 4 块后台提交、写前切入目标零残文退避（`deferred_busy`）、写中切入与混入用户草稿严禁盲删与继续提交、隐藏窗口保护、非当前侧栏无抬窗 SkyLight 切换提交，以及 `--strict-atomic` 写前退避、`--dry-run` 只读预检与 `--no-submit` 分块/清理核验 |
| 原生引擎、监控台与宿主桥接交互 | `../native/Sources/main.swift`、`../native/Sources/MenuBarApp.swift`、`../native/Sources/SynapseStore.swift`、`test_r14_host_bridge.py` | 按键、窗口过滤、剪贴板快照、空闲等待、配置、参数解析、Unix Socket 换行帧、菜单栏正三角图标像素校验、菜单栏与侧栏「任务监控台」永久无活跃数字角标与占位、原生通知按唯一 ID 去重与 `dismiss-notify` 定向撤回及 `SYNAPSE_NOTIFICATION_SINK` 隔离、跨适配器 SHA-256 锚点摘要恢复、53 字长标题、AGY/Codex/OpenCode 真实会话名与重命名同步、R8 只读恢复诊断、任务监控台双阶段首屏快读/增量富化/并发过期回调丢弃、R13 真实 AppKit 交互回归（3 项分组/旧配置只读回退/39+9 唯一会话计数/App 与 CLI 及同名混合归档隔离/点击组头与 Space/最近 3 条与查看更早/轻量状态筛选/精准搜索不刷屏/原位单开只读详情/按对话单侧归档与回复/680-820-920 零重叠几何校验），以及仅 MCP 宿主桥接单一真源（纯本地 `.app`/CLI 检测绝不靠残留配置推断且零启动外部进程、0/1/部分/8 家全安装对照、动态分母、零宿主清晰空态与禁用批量、未安装零占位零写入、刷新动态增删、社区热度相对顺序平铺网格、单宿主「桥接 / 取消桥接」与精确影响预览、仅有旧 Skill 判未桥接、旧 Skill 损坏/软链不阻断 MCP 接入，保留历史/自建/共享/损坏配置保护与历史旧 MCP 二次确认）和 205 任务/105 对话无上限快读搜索验证 |
| 原 App 请求内直返终答 | `test_inband_return.py` | 现有 17 个 MCP 工具零新增、仅 `synapse_prepare` 声明 `returnVia`（默认 `auto`，兼容显式 `inline` / `wake`；`synapse_run` 不声明且显式传 `inline`/非法值在协议调用前拒绝，`prepare` 显式 `false`/空串/`null` 拒绝不静默退回 `wake`）、`result(waitSeconds)` CLI/MCP 一致性、真实公共入口下正常/切入/原有草稿/附件/延迟结束/AGY 进度标 `DONE` 但后台仍在跑全场景发起端 0 输入框动作/0 残文/0 通知/0 CLI 或队列降级、离线恢复区分已就绪待取（`inline_ready`, `inlineReturned=false`）与经归属+内容校验后已返回（`returned_inline`, `inlineReturned=true`，未读/非本人/`reply_changed` 绝不标已返且不写输入框，合法读取后对话同步且重复读取不追加）、超时返回 `waiting=true` 续等、取消不持锁阻塞、出错/插入消息/并发多读者/未投递拒绝，以及不支持组合拒绝与显式 `wake` 通道兼容性 |
| 默认无残文、冷启动定位与 8 宿主禁用/MCP 安全接入收口 | `test_last_mile_closing.py`、`test_r13_coldstart_receipt.py`、`native_delivery_cases.swift`、`../native/Sources/main.swift` | 普通用户未传 `returnVia`/`wakeMode` 时默认 `auto` 原请求直返（并发多读者+watcher 竞态严格单次 `firstInlineReturn`）及未等待异步完成优先 `bound_session` 原子回环、共享 GUI 编辑器写前安全退避提醒并保留可领结果；生产冷启动决策引擎 `DesktopActor.evaluateAndExecuteLaunch` 全反例回归（打包版 `Antigravity` 未运行与无窗常驻在严格禁切窗下拉起前风险拦截 `0` 启动/`0` 夺焦、热态唯一实收、检查中途进程消失回退、同名假宿主 `CFBundleIdentifier` 拉起前拒绝、非严格模式保留冷启、非目标宿主严格冷启正常、隐藏态激活与就绪后延迟激活立即中止、超时/丢回执 `autoResendAllowed=false`、严格冷启双布尔 `focusStolen=false && activationObserved=false` 硬门槛及缺失/非布尔/前后前台或启动元数据矛盾全部拦截并区分「未能核实 `focus_evidence_unverified`」与「确实抢焦 `cold_start_focus_stolen_no_flash`」，以及旧长驻 MCP 误写 `autoResendAllowed=true` 防重复投递兼容）、25 字符截断窗口标题经 `AXWebArea` 消重、冷启首页无抬窗后台切侧栏与独立编译真实 AppKit 宿主零夺焦冷启动；全量 8 宿主真实格式新装与无账本历史旧格式（零环境变量值预览 + 默认取消二次确认 + 精确版本绑定令牌）、非布尔参数写前硬拒绝、单快照防并发丢写、破损账本拒覆写、账本落盘失败事务回滚、`.synapse-bak` 保新增设置与保归属安全合并恢复、`zcode-plan` 工具描述收敛与 MCP 启动恢复防抖 |

## 如何判读投递结果

- 原生 `bg-send` **写入后**无法核实内容时，检查 `write_unverified_*` 或正文不匹配错误。尝试提交后即使输入框清空，仍是 `ok=false`、退出码 `1`，`detail` 为 `submit_unconfirmed` 或 `submit_unconfirmed_*_cleared`。验证写后不换通道追写、不重复回车，保留输入框残留证据。
- 核对**原会话实收**时，先记录发送前的目标和会话位置，再比对新增用户事件、正文 SHA-256 和唯一归属。只有 `deliveryState=delivered_verified` 且 `receiptVerified=true` 计为实收。另查执行终态和结果，不能凭 `status=woken`、`queued`、`notified` 或退出码推断实收。
- **复核单向消息**时，用 `wake-retry` 或 `synapse_wake_retry` 传单向 `receiptId` 或唯一 `queueId`，只读原会话，本地可更新认领账本。传任务 ID 时，明确写入前退避的任务可重新投递。写后未知、旧版含混错误或 `autoResendAllowed=false` 时，复核前后写入次数必须相同。
- **分组回传**按 `wakeTask` 复核汇总，只有原会话实收才记 `wakeDelivered=true`。排队或回退通知不解除其他成员的等待。显式 `notify` 成功可记 `woken=true`，实收仍为假。补入同文重复事件后再查，确认组视图撤销原实收标记。
- 若**绑定撤销或重绑**先完成，旧绑定的请求不得 POST。若 POST 先获得授权，同会话的撤销或重绑等待该调用结束，其他会话可独立撤销。超时或断连后服务端仍可能继续处理，禁止自动重发。用 `bound-recheck` 传原 `requestId` 与正文，检查没有新增 POST，账本未创建或内容不变。

## 独立实测与剩余风险

- 独立测试使用 **OpenCode 2.5.1**、两个同名隔离 TUI 与本机模拟模型，验证了短文、多行中文与表情的原会话实收、用户草稿保留、同名会话隔离、跨进程撤销和重绑的先后顺序及只读复查。它不在 `run_e2e.sh` 中，未验证 Ghostty、Wave 或 Warp 图形窗口的输入效果。
- **图形宿主**方面，当前桌面发送逻辑和 iTerm2、Terminal.app 路由有模拟覆盖。WezTerm 私有 mux 的收字节记录不能证明 Agent 读到正文。历史构建的原窗口记录也不能替代当前构建的真机测试。
- 原生 `bg-send` 默认以目标窗口/会话/空草稿/无附件/逐块防覆写与提交前精确比对保护自动提交（仅在目标 App 自身处于前台时触发全局 HID 空闲避让与输入中断，其他前台应用的键入与点击不误拦后台目标）；若写前准备期间用户切入目标 App，在第 1 块之前即退避 `deferred_busy`（零残文）。原生可 `AXSetValue` 输入框单次写入；Electron/Chromium 富文本输入框（ChatGPT / Antigravity / ZCode）无公开非输入框已有会话原子提交 API，且 macOS CoreGraphics 限制单次 `CGEventKeyboardSetUnicodeString` 至多 20 UTF-16 单元（安全分块 16 单元），写入与回车提交本身亦为非原子双步操作，故在无独占输入框所有权前提下无法以盲删/回删消除写中残文（自动回传已精简至约 64 单元 / 4 块以压缩窗口）。窗口内如发生用户切入、草稿混入、附件或会话变更，严格中止（`write_unverified_user_input_detected` / `chunk_overwrite_detected` / `text_truncated_or_mismatch` / `write_unverified_attachments_changed` / `write_unverified_session_changed`），零提交、零盲删、零改写用户草稿且 `submitObserved=false`、`autoResendAllowed=false`；需零输入框残文时，须在支持的宿主显式选用原生非输入框通道（如 Codex `cli` 队列或 OpenCode 绑定 HTTP 会话），不静默切换用户配置。
- 迟到权威实收后的临时兜底通知撤回仅在原生 `dismiss-notify` 返回成功受理时标记完成；若撤回失败或回执未知，保留同一 `synapse-fallback-*` ID 供后续正常复核或恢复重试，绝不降级实收、重发正文或影响显式 `notify` 与其他任务提醒。

- **重启恢复验证边界**：仓内 R8 回归使用隔离 `HOME`、`SYNAPSE_HOME`、`SYNAPSE_DISABLE_LAUNCHCTL=1`、隔离服务替身、真实子进程 `SIGKILL` 与模拟登录自启 `LaunchAgent` 触发 `dist/synapse-gui --background` 和 `synapse mcp`，覆盖服务消失、启动顺序、离线完成、回传断点、混合组、协议进程丢失与全量负例；该验证不等同于物理真机重启，真机登录后自动恢复以用户自行将 `AgentSynapse.app` 加入登录项或配置用户级 `LaunchAgent`（或重启接入了 `synapse mcp` 的宿主）为前提。

验证真实图形宿主时只用获准的隔离测试会话，先核对应用、版本、权限和会话标识。`--dry-run` 只做预检，`--no-submit` 会写入并尝试清理，仍需检查残留。投递前后记录目标与对照会话的新增消息、写入次数和正文摘要。投递期间持续核对前台应用、窗口、鼠标和剪贴板变化，不保存个人剪贴板内容。


## 旧版数据目录

后台启动用例覆盖由旧版 App 创建的 `0755` 外层目录。复验时检查目录模式保持不变、恢复锁仅本人可读写、任务子目录仍为私有。其他用户可写的外层目录或非私有锁文件须拒绝恢复。

## 离线验收文档配图

使用独立的 `HOME`、`CFFIXED_USER_HOME`、`SYNAPSE_HOME` 和 `SYNAPSE_GUI_SOCKET`，运行 `dist/synapse-gui --render-console <输出目录> --expanded`。默认使用演示任务。中文路由、监控台和权限页按高分直接绘制，同时导出 680 / 820 / 920 中英文监控台的默认最近 3 条、历史展开（`-expanded.png`）、原位只读详情（`-detail.png`）以及权限页仅 MCP 宿主桥接的本机部分子集（`bridge-*-local-subset-*.png`）、0 宿主空态（`bridge-zh-820-empty-zero.png`）、单宿主态（`bridge-zh-820-single-host.png`）和 8 家全安装对照（`bridge-<lang>-<w>-*.png`）。README 中三张图都居中显示为 680 像素宽，点击可查看完整 PNG。检查清晰度、标题、计数、分母一致性、图标、详情文本折行、桥接网格顺序和「桥接 / 取消桥接」按钮（不含缺 Skill、补齐、清理已托管术语），再核对中英文三档宽度下全部视图零重叠。
