# Antigravity 原会话投递的证明与审计

[后台投递](antigravity-sidecar.md)使用宿主的原生用户消息接口。通道固定为 `antigravity_sidecar`，`composerChannel=false`。宿主接受消息、目标会话出现新消息、任务完成和发起方收到结果分别核验。

## 按方向读记录

| 投递方向 | 看哪份记录 | 认领锚点的标识 |
| --- | --- | --- |
| 单向消息或回复 | `send-*` 目录的 `task.json` 与 `receipt.json` 必须一致 | 同一个 `send-*` |
| 派单给目标 | 任务的 `dispatchDelivery` 保存提交时的证明路径、尝试标识、实收基线和锚点 | 该段的 `receiptId`，即本次派单的 `send-*` |
| 主动回传给发起方 | 任务顶层的回传通道、`lastWakeMessage` 和回传证明 | 32 位任务 ID |
| 原请求直返 | `deliveryState=returned_inline` 表示结果已直返，没有额外唤醒 | 不产生回传锚点 |

`synapse audit-receipts --id "$TASK"` 只读检查。等待直返时，审计显示前向派单的实收归属。直返完成后，顶层显示 `returned_inline_no_desktop_wake`，`dispatchAudit` 单独显示前向派单的证据。主动回传时，顶层核验回传，前向 Sidecar 派单仍在 `dispatchAudit`。前向证据不足的直返任务仍会出现在 `--only-unconfirmed` 中。

## 什么可以作为证明

1. 托管进程在实际调用前独占保存消费摘要。它只用于防止重发和核对请求。连接超时、回包丢失或仅找到这一份文件时，不能据此认领消息。
2. 发送端只在原连接内验证了有效期、同用户对端、本次随机数、请求摘要和精确的 `accepted` 应答后，复查当前在途记录与消费摘要，在任务目录排他发布 `0600` 的 `submit-proof-att-*.json`。文件绑定任务、尝试、方向、认领标识、主会话、登记、正文摘要与写前基线，保留随机数的摘要。正文和随机数原文不写入证明。既有 IPC 帧保持原样，单会话和全会话登记均可继续使用原托管进程。
3. 复核只取记录绑定的那次尝试。证明与消费摘要均需为当前用户所有的私有普通文件，拒绝链接、权限异常、跨单借用和内容矛盾。缺失的历史证据不会补写。上述归属基于本机用户及私有目录的信任边界，不能抵御拥有该用户全部写权限的进程联合篡改。
4. 原会话转录必须与写前存储指纹连续，基线后恰有一条同文、显式且成功的用户输入。已确认锚点还须与本次认领账本一致。迟到的唯一实收若没有其他归属或在途冲突，审计可显示 `verifiable_delivered_readonly`，不会写回任务。证明写盘失败、回包不确定和重复实收均禁止自动重发。

## 核验已有的真实宿主证据

按[测试指南](testing-e2e.md)保存实测运行态、发前和发后观察。前台、窗口、草稿、附件等观察仍需真实提供，不可根据通道名称填充。另按下表准备目标和投递记录。

| 证据位置 | 内容 |
| --- | --- |
| `target` | `agent=agy`、`app=Antigravity`、接收主会话的 `session`，以及原任务或单向消息的 `recordId` |
| `preflight.baseline` | 该方向提交时保留的完整 `receiptBaseline` |
| `deliveryReceipt` | 对应方向的 `agent`、`session`、`via` 或 `wakeChannel`、`composerChannel=false`、`receiptId`、`lastInFlightAttemptId`、`submitProofFile`、`expectedSha256`、`submitObserved`、`deliveryState`、`receiptVerified`、`receiptAnchor`，以及独立记录的 `sendAttemptCount` |

在持有原始记录、消费摘要、认领账本和转录的实例中运行。验证器从规范目录读取证明，证据包中内嵌的同文摘要不能代替原件。

```bash
python3 scripts/verify_real_host.py --bundle "$BUNDLE" --verify-live-store
```

[隔离回归](../tests/test_sidecar_audit.py)复用独立托管进程和宿主替身运行上述验证器。通过仅说明证明链和校验逻辑在隔离环境成立。真实宿主验收还需提供对应版本当次实测的证据包。
