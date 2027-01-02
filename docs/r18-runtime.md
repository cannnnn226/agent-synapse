# 常驻 MCP 如何应用 Python 更新

## 生效边界

首次启用需要由宿主正常建立一次新版 `synapse mcp` 连接。早于该机制的常驻进程没有换代逻辑，升级磁盘文件不能替它们加载新版。等任务空闲后，在相应宿主里重连 MCP 即可。Synapse 不改宿主配置，不重启宿主，也不接管其他连接。

之后，同一源码目录内兼容的 Python 工具实现会自动更新。原进程继续持有宿主 stdio、握手信息、换行帧与 `Content-Length` 帧解析器。每个连接独占一个处理 `tools/call` 的 Python 子进程。空闲时约每两秒检查一次文件元数据，处理下一帧前也会检查。机器睡眠后，恢复运行即可继续检查。仅修改时间、重复安装相同源码均不触发换代。

原连接继续使用初始化时公布的协议版本、能力和工具清单。工具描述变化会标记 `catalogRefreshPending`，下次正常重连后刷新描述。工具名、参数结构、协议版本或能力发生不兼容变更时，保留旧进程处理请求。重连后才能采用新协议。宿主 MCP 配置、连接层本身、原生 App 二进制和已启动的独立任务进程各有自己的生命周期。

## 切换与失败处理

1. 检测到源码变化后，只在上一条请求已完整写回、启动恢复线程已结束且任务记录可确认空闲时准备候选。监听、执行、发送、等待目标、等待组员及尚未收敛的投递尝试都会阻止切换。延迟期间旧进程仍可处理工具请求。任务结束后只加载当时的最新候选。
2. 通过 Python 标准库创建私有 socket 对。候选进程在隔离解释器中读取并编译 `synapse/*.py` 的同一份字节快照，后续导入也使用该快照，避免命中旧的时间戳字节码。要求源码目录和模块归当前用户或系统所有，不可被组或其他用户写入，拒绝符号链接模块。仅对可信本地安装启用，此检查不提供发布者签名认证。
3. 通过内部 `initialize`、`ping` 和 `tools/list` 探测核对协议和调用契约，复核执行进程 PID、源码指纹、磁盘稳定性及空闲条件。候选不会接收历史工具调用，不重复启动任务恢复，不接触宿主 stdin 或 stdout。
4. 候选就绪后才切换请求接收方并关闭旧进程的私有通道。升级锁覆盖单条请求的处理和完整回包。新到帧按原顺序留在连接缓冲区。三秒超时仅适用于候选握手，进行中的工具调用没有这个时限。
5. 缺文件、编译或导入错误、候选启动超时、校验失败都保留当前可用进程。修复源码后重新检测。若处理进程在接收请求后异常退出，原请求 ID 收到 `-32603 / worker_result_unknown_do_not_retry`。此时可能已产生副作用，须先只读核实原记录。系统不重放该请求，也不自动补发。

## 核验实际加载版本

通过同一连接调用 `synapse_agents`，查看 `runtime.currentProcess`。命令行可用 `synapse agents` 或 `synapse setup --doctor` 查看 `runtime.residentMcpProcesses`。命令行的 `currentProcess` 只代表该次命令自身。

| 字段 | 如何判断 |
| --- | --- |
| `currentProcess.transportPid`、常驻行 `pid` | 宿主连接的进程标识，换代前后保持不变 |
| `currentProcess.pid`、常驻行 `workerPid` | 实际执行工具的子进程标识，换代后变化 |
| `loadedVersionVerified`、`loadedFingerprint`、`diskFingerprint`、`stale` | 在当前连接上应核实已验证、执行指纹与磁盘一致且未过期。Git 提交号仅作辅助，同一提交可以含本地修改 |
| `autoRefresh.generation`、`state`、`pendingFingerprint` | 从 1 开始计数，成功切换才递增。挂起、拒绝、失败期间保留原加载指纹及待处理指纹 |
| `autoRefresh.transportFingerprint`、`transportModulesChanged` | 连接层启动时的源码包指纹及其相关模块与执行快照之间的差异。若更新涉及连接层逻辑，需在空闲时重连以更新该部分 |
| `workerRotationSupported`、`hotReloadSupported` | 前者表示当前 MCP 已启用进程切换。后者保持 `false`，Python 模块、线程和锁始终不作原地替换 |

每个连接在 `SYNAPSE_HOME/runtime/mcp-<pid>.json` 原子更新一份权限为 `0600` 的登记，正常退出即清理。缺少登记的旧进程显示 `legacy_uninstrumented`，无法核实身份或权限的登记显示 `registration_unverified`。两者的 `loadedVersionVerified` 均为 `false`，`stale` 为 `null`。不能凭 PID、运行时间或新启动的命令行版本推断旧连接已更新。

| `autoRefresh.state` | 处理方式 |
| --- | --- |
| `current` | 执行快照已加载，另查工具描述和连接层是否有待刷新的差异 |
| `deferred_busy`、`deferred_task_state_unknown` | 等待任务或启动恢复完成，或先检查不可读的记录。切勿强制终止任务 |
| `source_changed` | 候选准备期间磁盘再次变化，下一轮重新检查 |
| `unsafe_package`、`incomplete_package`、`candidate_failed` | 检查本地包权限、完整性和可导入性，旧进程仍可处理请求 |
| `incompatible_contract` | 在宿主空闲时正常重连，重新协商工具清单 |
| `worker_lost` | 原调用结果未知，先核对记录。新请求可在空闲后使用新进程 |

如要保留旧的单进程模式，启动该连接时设置 `SYNAPSE_DISABLE_MCP_AUTO_REFRESH=1`。该选项不影响启动恢复开关。以下命令只运行隔离的换代、协议兼容与旧版检测用例，复用现有 stdio 客户端和临时 HOME，不需要桌面权限。

```sh
python3 -B -m unittest -v \
  tests.test_r18_runtime_rotation \
  tests.test_r17_host_verifier_and_runtime.TestR17RuntimeIntrospectionAndStaleDetection \
  tests.test_r16_mcp_guidance_and_no_skill_e2e.TestR16McpGuidanceAndNoSkillE2E.test_01_tools_list_17_schema_guidance_and_no_skill_invariants \
  tests.test_r16_mcp_guidance_and_no_skill_e2e.TestR16McpGuidanceAndNoSkillE2E.test_05_long_lived_mcp_process_reload_boundary \
  tests.test_last_mile_closing.TestLastMileClosing.test_item3_mcp_startup_recover_cooldown_deduplicates_concurrent_boots
```
