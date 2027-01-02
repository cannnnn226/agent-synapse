# 反重力未开窗时的后台投递

反重力建窗时可能自行激活。严格后台模式下，Synapse 不会替用户启动或重开反重力。首次发送确认进程未运行、没有可访问窗口或窗口已隐藏时，Synapse 可以保留原单，在用户自然打开目标会话后自动续送一次。**收到 `waiting_target` 时消息还没有送达，请勿另建任务或手动补发。**

## 适用范围

- `synapse_send` 和 `synapse_reply` 解析为内置 `agy` 的 `app` 路由，使用 `noFlash=true`、`launchIfClosed=true`（默认）和正数 `waitTimeoutSeconds`。需要本机可执行的 Synapse 桌面引擎，以及可定位的原窗口或会话。
- 等待默认 600 秒，最大 3600 秒。设为 0 可立即退避。明确禁止冷启或指定独立启动路径、参数时不进入这条等窗流程。已打开并就绪的窗口按原流程直接投递。
- 已经收到的冷启风险拒绝、启动结果不明和旧任务记录继续按原规则处理。不会追溯重发，也不会改走其他通道。直接操作原生 `launch-app` 仍在启动前拒绝严格模式下的反重力建窗请求。

## 查看、取消和取回结果

用原任务 ID 查询 `synapse_status`。初始状态为 `deliveryState=waiting_target`、`recoveryState=waiting_app_window`，`waitDeadlineAt` 标识截止时间。等待期间可用 `synapse_cancel` 取消原单。

| `waitReason` | 当前阻碍 |
| --- | --- |
| `preflight_agy_not_running` | 反重力未运行 |
| `preflight_agy_no_window` | 无可访问的窗口 |
| `preflight_agy_window_hidden` | 应用已隐藏或窗口最小化 |
| `preflight_agy_composer_loading` | 开窗后仍未找到输入框 |
| `preflight_session_not_matched` | 未取得原会话标题或正在显示其他会话 |

等待进程按原退避间隔执行无正文的 `bg-send --dry-run`。在等待中遇到草稿、附件、错会话等情况，保留同一截止时间和只读预检。仅有窗口筛选条件不足以续送，必须能够反查原会话标题。探测通过后，Synapse 再次核对标题，刷新实收基线，锁定探测到的进程，重新检查当前路由、取消、截止时间和原生写入条件。

- 取消或超时发生在写前时，后续开窗也不会补发。等待进程重启时沿用原单的锁和截止时间。
- 单向消息同时出现 `deliveryState=delivered_verified` 和 `receiptVerified=true` 才表示实收。对于已关联的派单，实收后自动确认，发起方用原任务 ID 调用 `synapse_result` 取回终答。
- 预检和实际写入之间仍有时间窗口。跨过写入边界后如回执不明，沿用只读复核机制。取消不能撤回已发消息，不能依赖重试消除不确定性。

## 隔离回归

可执行 `python3 -B -m unittest tests.test_r18_cold_window tests.test_r13_coldstart_receipt tests.test_r15_wrong_session_wait tests.test_r16live_deadline_cancel_bridge`。新增用例复用 R15 隔离桌面和会话存储，覆盖原请求取回终答、写前取消、超时、重复调用、路由变化、重启恢复、进程在预检后退出及回执异常。该验证不涉及真实桌面，无法据此宣称反重力支持无激活冷启动。
