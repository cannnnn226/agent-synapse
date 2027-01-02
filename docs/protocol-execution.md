# 无界面派单的执行与验收

用 `synapse run` 发起一次任务。调用方用返回的 `task` 读取正文，即使目标没有可复用的会话 ID，成功任务也能通过 `synapse result <task>` 验收。

## 选择执行通道

| `--transport` | 选择方式 |
| --- | --- |
| `auto` | 先取单次指定、已配置或内置的 ACP 命令。新任务依次尝试选择可用的 acpx 和原生 CLI。选中后执行失败就返回错误。 |
| `acp` | 只启动解析出的 ACP 命令。缺少命令时报 `missing_acp_command`。 |
| `cli` | 直接运行原生 CLI，即使本机已装 acpx。 |
| `acpx` | 只用 acpx。缺少程序或目标不支持时分别报 `missing_acpx` 和 `unsupported_acpx_agent`。 |

自定义服务可以用独立名称注册，保留已有目标的默认配置。命令会在本机执行，只配置可信的程序。

```sh
synapse config set-acp --agent example --cmd "$HOME/bin/example-acp"
printf '%s\n' '请概括给定文本。' | synapse run --to example --transport acp
```

## 会话归属与失败处理

- 给 `--to <agent>:<session>` 指定会话后，ACP 把 ID 交给服务端核对。原生 CLI 的续跑目前只接入 Claude 与 AGY。其他原生命令和 `acpx exec` 会返回 `session_resume_unsupported`，避免另开任务冒充续跑。
- 新任务优先采用 Codex 标准错误流中的唯一会话回执。缺少回执时，只有前后快照能推断出唯一新增会话才填入 ID。快照是启发式判断，不能证明会话所有权。并发时请按任务 ID 取结果。
- ACP 忽略标有其他会话 ID 的消息片段。`session/prompt` 终态必须显式携带 `stopReason` 或 `stop_reason` 字符串字段且值为 `end_turn`（两字段并存时须同为 `end_turn`）；字段缺失（`acp_missing_stop_reason`）、非字符串或纯空白（`acp_invalid_stop_reason`）、两字段取值矛盾（`acp_conflicting_stop_reason`）、非 `end_turn` 取消/截断（`acp_incomplete:<reason>`），以及终态会话不匹配、异常中断和空结果一律判失败且清空正文，不交付已收到的半截流式片段。自定义服务应返回明确的 `stopReason=end_turn`（或等价 `stop_reason=end_turn`）和有效文本。

## 超时与进程回收

POSIX 上，ACP 的初始化、发请求和读响应共用本次任务的超时，等待期间同时读取诊断流。超时或 Python 中断时，Synapse 先向本次启动的进程组发送 TERM，再向残留进程发送 KILL。清理可能使实际返回时间略长于设定的超时。主动脱离进程组的引擎需要由启动它的适配器负责回收。强制杀死调度进程时无法保证清理完成。

## 离线复验

在仓库根目录执行 `python3 -B -W error -m unittest discover -s tests -v`。通道与会话用例见 [路由测试](../tests/test_protocol_routing.py)，进程组用例见 [清理测试](../tests/test_cli_cleanup.py)。两组夹具都不调用真实 Agent。
