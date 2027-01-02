# OpenCode 的原会话投递

OpenCode 默认配置为 `acp`。使用 CLI 的 `send`、`reply` 或后台任务回传时，保留默认的 `auto` 即可。Synapse 只通过已登记的本机服务向指定原会话投递。协议任务的执行方式见[无界面派单](protocol-execution.md)。

## 绑定与核验

从可信启动器取得原会话 ID、回环服务地址（含端口）、项目 ID 和目录。先核对会话归属，再登记。发出一条新消息后，用返回的 `requestId` 与实际送出的正文做只读复核。

```sh
synapse bind-session --to "opencode:$SESSION_ID" --server-url "$SERVER_URL" \
  --project "$PROJECT_ID" --directory "$PROJECT_DIR"
synapse send --to "opencode:$SESSION_ID" --text "$MESSAGE"
synapse bound-recheck --to "opencode:$SESSION_ID" --request "$REQUEST_ID" --text "$MESSAGE"
```

MCP 对应 `synapse_bind_session`、`synapse_send` 和 `synapse_bound_recheck`。同一对话的回复用 `synapse_reply`，回传从 `synapse_status` 查看。任务的执行结果可用 `synapse result "$TASK"` 或 `synapse_result` 读取。

只有 `wakeChannel=bound_original_session`、`deliveryState=delivered_verified` 和 `receiptVerified=true` 同时成立，才能确认目标原会话唯一实收。核验会检查项目与目录、消息 ID、正文、消息列表、单条消息和收件箱。排队、请求返回成功或系统通知都不能证明实收。

## 按 ID 在原服务执行一轮任务

已经打开 OpenCode 终端时，用该终端连接的同一台服务登记绑定。两个客户端即使标题、项目和目录相同，也必须分别登记各自的会话 ID。若要在视图进程退出后停止投递，登记时传入可信启动器提供的 `--owner-pid`。

```sh
synapse run --to "opencode:$SESSION_ID" --prompt "$MESSAGE" --timeout 120
```

- CLI 的默认 `--transport auto` 和 MCP 的 `synapse_run` 在默认 ACP 配置下优先核对原服务。显式 `--cwd` 必须与登记目录一致。省略时沿用登记目录。缺少绑定、已撤销、服务不可用或原会话非空闲时拒绝执行。不会从标题推断目标、加载独立进程里的历史或创建新会话。
- 强制 `cli`、`acp`、`acpx` 或指定自定义 ACP 命令时，不能代用 HTTP，也不会启动独立执行器对指定 ID 写入。仅需执行新任务时省去会话 ID。配置为 TUI 时沿用 `send` 或下方的监听流程，并核实宿主、窗口、窗格、标签和 TTY 等显式约束。未登记的定位字段不能匹配显式参数。
- 任务正文前附有唯一的 `[synapse:<task>]` 标记。写前固定绑定版本、空闲边界和请求号。排队、响应丢失或进程中断时，仅凭原请求号和账本只读复核。超时或无法确认时不重发。取消本地任务只停止等待，原服务已经接收的请求可能继续执行。
- `transport=opencode_http` 表示选用了原服务。`targetReceiptVerified=true` 表示已核验用户消息，`status=done` 的前台任务另外核验了本轮终答。后台回传的 `receiptVerified` 属于发起方。服务端没有逐个终端的绘制回执，因此 `targetTerminalOutputVerified=false`。单独一个 ID 不能证明某个终端仍连接着原服务。
- 通过 `run` 取得的终答按协议任务保存，`result` 校验本地结果摘要。需要每次领取都重查实时服务时，使用下面的 `prepare`、`send`、`confirm` 和 `result` 流程。

## 未送达时怎么处理

| `receiptDetail` | 处理方式 |
| --- | --- |
| `binding_not_found` | 核对目标 ID 和登记目录，再用可信的原会话信息绑定。其他会话的绑定不能代用。 |
| `binding_revoked` | 授权已撤销或被替换。先确认当前授权，旧请求不能沿用新绑定。 |
| `bound_locator_mismatch` | 核对显式指定的宿主、窗口、窗格、标签或 TTY 与登记信息。 |
| `unavailable` | 核对服务是否就绪、原会话是否仍属于同一项目和目录。 |
| `conflict` | 请求或消息标识冲突，先查原请求与原会话。 |
| `unknown`、`queued`、`identity_mismatch` | 可能已投递，只读核对原会话与已有请求。 |
| `cli_session_binding_unsupported` | OpenCode 原生 CLI 只执行新任务。即使已有 HTTP 绑定，选择 CLI 也不会改走原会话服务。 |
| `acp_session_binding_unsupported` | 该宿主没有可核验的 ACP 原会话通道。请从任务记录中取结果。 |

上述情况均禁止自动重发。绑定恢复后，旧请求仍不会触发补投。需要发送新消息时先确认之前的请求状态。原会话投递不会自动创建新会话、启动另一种执行器或改发通知。

## 在绑定的原会话监听终答

使用上面的绑定，等待原会话空闲。以下命令从能原请求直返的 App 会话发起，显式要求结果只交给该发起方。首次发送前保留任务 ID 和完整的带标记正文。

```sh
PREP=$(synapse prepare --from "$SOURCE" --to "opencode:$SESSION_ID" --return-via inline < prompt.txt)
TASK=$(printf '%s' "$PREP" | python3 -c 'import json,sys; print(json.load(sys.stdin)["task"])')
python3 -c 'import json,sys; print(json.loads(sys.argv[1])["marker"] + sys.stdin.read().strip(), end="")' \
  "$PREP" < prompt.txt | synapse send --from "$SOURCE" --to "opencode:$SESSION_ID"
synapse confirm "$TASK" --from "$SOURCE"
synapse result "$TASK" --from "$SOURCE" --wait 120
```

MCP 用 `synapse_prepare`、`synapse_send`、`synapse_confirm` 和 `synapse_result`，保持相同的 `from`，把 `marker` 原样拼在去除首尾空白的正文前。返回 `timedOut=true` 时继续等同一任务。未显式要求直返时沿用现有的自动回传与后台监听。服务需要认证时，请让读取结果的进程能使用现有授权。后台服务不会把密码写入启动文件。

### 投递和结果的判定依据

- `prepare` 核对活绑定、项目、目录、会话、服务及队列，保存空闲边界。投递前再次核对。撤销、同址重绑、排队中或其他请求已改变边界时停止。
- 同一派单的请求号由任务、双方会话、正文摘要和绑定基线确定。SQLite 账本为它只保留一次 POST 机会。收到 `queued` 或回包丢失的 `unknown` 时，只在原任务上再次 `confirm`。服务尚未收录时保留待确认。不能根据相同正文或对话层的 `messageId` 认领。
- `confirm` 和后续读取要求账本中的原消息 ID、唯一用户标记、原文摘要、消息列表、单条详情和收件箱一致。工具过程、推理、流式片段、失败和取消都不能提供成功终答。
- 按 OpenCode 2.5.1 的倒序消息列表从该用户消息向后读取。有父消息 ID 时必须指向该请求。样本中未提供父消息 ID，因此也校验上轮空闲边界、连续步骤与时间顺序。只返回完整的 `assistant.finish=stop` 可见文字，要求单条详情一致且紧随 `idle.outcome=succeeded`。本轮完成前的插话、无法归属的消息、缺页或重复锚点使归属失效。下一轮不会替换已经完成的答复。
- 每次 `result` 都重读原会话，核对绑定、原请求、答复与结束事件标识、时间及正文摘要。服务不可用时不能用缓存签收。解绑后仍可用 `bound-recheck` 只读复核历史投递，原任务不能继续领取结果。

隔离验证用 `python3 -B -m unittest tests.test_opencode_watch`，包括 CLI、MCP、模拟回环服务、原请求直返、后台监听、迟到重复、外部插入和崩溃后去重。覆盖范围限于上述消息格式，其他版本或不完整的历史不会推断成功。
