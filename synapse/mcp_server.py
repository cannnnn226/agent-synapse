"""零依赖标准 MCP Server（JSON-RPC 2.0 over stdio，支持 newline 与 Content-Length 双帧格式）。

任何支持 MCP 的宿主（Antigravity、Codex、Claude Code、Cursor、ZCode 等）配置一行：
  {"command": "synapse", "args": ["mcp"]}
即可直接调用全部跨 Agent 编排工具——纯协议场景（ACP / CLI）完全无需安装或授权任何 macOS App。
"""
from __future__ import annotations

import json
import sys
from typing import Any, BinaryIO, Optional

from . import __version__, acp_client, adapters, bus, config as cfg_mod

SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")


def tool_definitions() -> list[dict[str, Any]]:
    return [
        {
            "name": "synapse_agents",
            "description": "列出所有已注册 Agent、当前唤醒通道配置及本机零权限 ACP/CLI 运行时探测结果（无需桌面权限）。",
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        },
        {
            "name": "synapse_config",
            "description": "查看或更新 ~/.agent-synapse/config.json（支持 show / set-wake / set-app / set-lang / set-acp / reset）。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["show", "set", "set-wake", "set-app", "set-lang", "set-acp", "reset"]},
                    "agent": {"type": "string", "description": "agy | codex | zcode | claude | all 或自定义 Agent 名"},
                    "mode": {"type": "string", "enum": ["auto", "acp", "app", "cli", "notify"]},
                    "app": {"type": "string", "description": "桌面 App 名称"},
                    "language": {"type": "string", "enum": ["auto", "zh", "en"]},
                    "acpCommand": {"type": "array", "items": {"type": "string"}, "description": "ACP Server 启动命令数组"},
                },
                "required": ["action"],
            },
        },
        {
            "name": "synapse_run",
            "description": "零权限协议优先派单（ACP JSON-RPC / acpx / 原生 CLI）：无需 macOS App 或辅助功能权限，直接调用目标 Agent 并追踪任务状态与结果；支持异步后台执行与 Barrier 并行汇聚。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "to": {"type": "string", "description": "目标 Agent 名（如 codex / claude / opencode / gemini）或 <agent>:<session>"},
                    "prompt": {"type": "string", "description": "要派发的任务指令正文"},
                    "from": {"type": "string", "description": "可选发起方 <agent>:<session> 或 auto"},
                    "transport": {"type": "string", "enum": ["auto", "acp", "cli", "acpx"], "default": "auto"},
                    "acpCommand": {"type": "array", "items": {"type": "string"}, "description": "可选：一次性自定义 ACP Server 命令"},
                    "cwd": {"type": "string", "description": "可选工作目录"},
                    "timeout": {"type": "number", "default": 180},
                    "wakeMode": {"type": "string", "enum": ["auto", "app", "cli", "notify"], "default": "notify"},
                    "group": {"type": "string", "description": "可选：并行汇聚 Barrier 任务组 ID"},
                    "groupSize": {"type": "integer", "description": "可选：Barrier 组总任务数"},
                    "background": {"type": "boolean", "default": False, "description": "是否后台异步运行并在完成后唤醒发起方"},
                },
                "required": ["to", "prompt"],
            },
        },
        {
            "name": "synapse_send",
            "description": "向指定可见 Agent 会话单向发送消息或通知（不启动后台监听闭环；Codex 走原生队列，桌面 App 自动按会话标题强校验并在空闲时温和微闪发送且立刻还原原窗口）。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "to": {"type": "string", "description": "目标会话 <agent>:<session>（如 agy:<convId> / zcode:<sessId> / codex:<threadId>）"},
                    "text": {"type": "string", "description": "要发送的消息或通知正文"},
                    "mode": {"type": "string", "enum": ["auto", "app", "tui", "cli", "notify"], "default": "auto"},
                    "app": {"type": "string", "description": "可选：显式指定目标桌面 App 或终端名称"},
                    "window": {"type": "string", "description": "可选：显式指定目标窗口标题过滤"},
                    "minIdleSeconds": {"type": "number", "description": "可选：键鼠空闲避让阈值（秒）"},
                    "noFlash": {"type": "boolean", "default": False, "description": "严格禁止短暂切窗：若 Electron 拒绝后台输入则直接退避通知"},
                },
                "required": ["to", "text"],
            },
        },
        {
            "name": "synapse_prepare",
            "description": "为封闭可见桌面窗口（如 ZCode / Antigravity 可见会话）登记派单任务并生成防注入追踪标记。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "from": {"type": "string", "default": "auto"},
                    "to": {"type": "string", "description": "目标 <agent>:<session>"},
                    "prompt": {"type": "string", "description": "要发送的任务正文"},
                    "wakeMode": {"type": "string", "enum": ["auto", "app", "cli", "notify"], "default": "auto"},
                    "callerApp": {"type": "string"},
                    "group": {"type": "string"},
                    "groupSize": {"type": "integer"},
                    "stallTimeout": {"type": "number"},
                },
                "required": ["to", "prompt"],
            },
        },
        {
            "name": "synapse_confirm",
            "description": "核验已发送到可见目标会话的消息并启动后台 kqueue/launchd 零轮询监听。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "task": {"type": "string"},
                    "from": {"type": "string"},
                    "noLaunch": {"type": "boolean", "default": False},
                },
                "required": ["task"],
            },
        },
        {
            "name": "synapse_status",
            "description": "查询单个任务状态（传入 task）或 Barrier 并行组状态（传入 group）。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "task": {"type": "string"},
                    "group": {"type": "string"},
                },
            },
        },
        {
            "name": "synapse_result",
            "description": "防 Prompt Injection 二次只读校验并读取任务最终回复正文。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "task": {"type": "string"},
                    "from": {"type": "string"},
                },
                "required": ["task"],
            },
        },
        {
            "name": "synapse_list",
            "description": "列出近期跨 Agent 派单任务。",
            "inputSchema": {
                "type": "object",
                "properties": {"limit": {"type": "integer", "default": 20}},
            },
        },
        {
            "name": "synapse_cancel",
            "description": "取消指定任务的后台监听。",
            "inputSchema": {
                "type": "object",
                "properties": {"task": {"type": "string"}},
                "required": ["task"],
            },
        },
        {
            "name": "synapse_wake_retry",
            "description": "对因用户打字忙碌或保留草稿退避的任务重新触发温和唤醒。",
            "inputSchema": {
                "type": "object",
                "properties": {"task": {"type": "string"}},
                "required": ["task"],
            },
        },
    ]


def dispatch_tool(name: str, arguments: dict[str, Any]) -> Any:
    args = arguments or {}
    if name == "synapse_agents":
        return {
            "adapters": adapters.REGISTRY.describe(),
            "protocolRuntimes": acp_client.detect_protocol_runtimes(),
        }
    if name == "synapse_config":
        act = args.get("action")
        if act == "show":
            return cfg_mod.load_config()
        if act == "set":
            return cfg_mod.set_agent_profile(
                str(args["agent"]),
                mode=args.get("mode"),
                app_name=args.get("app"),
                acp_cmd=args.get("acpCommand"),
            )
        if act == "set-wake":
            return cfg_mod.set_wake_mode(str(args["agent"]), str(args["mode"]))
        if act == "set-app":
            return cfg_mod.set_agent_app(str(args["agent"]), str(args["app"]))
        if act == "set-lang":
            return cfg_mod.set_language(str(args["language"]))
        if act == "set-acp":
            return cfg_mod.set_acp_command(str(args["agent"]), list(args["acpCommand"]))
        if act == "reset":
            return cfg_mod.reset_config()
        raise ValueError("invalid_config_action")
    if name == "synapse_run":
        return bus.run_protocol_dispatch(
            target_spec=str(args["to"]),
            prompt=str(args["prompt"]),
            caller_spec=args.get("from"),
            transport=str(args.get("transport") or "auto"),
            acp_cmd=args.get("acpCommand"),
            cwd=args.get("cwd"),
            timeout=float(args.get("timeout", 180.0)),
            wake_mode=str(args.get("wakeMode") or "notify"),
            group_id=args.get("group"),
            group_size=args.get("groupSize"),
            background=bool(args.get("background", False)),
        )
    if name == "synapse_prepare":
        return bus.prepare(
            caller_spec=args.get("from") or "auto",
            target_spec=str(args["to"]),
            body=str(args["prompt"]),
            wake_mode=str(args.get("wakeMode") or "auto"),
            caller_app=args.get("callerApp"),
            stall_timeout=args.get("stallTimeout"),
            group_id=args.get("group"),
            group_size=args.get("groupSize"),
        )
    if name == "synapse_confirm":
        return bus.confirm(
            str(args["task"]),
            caller_spec=args.get("from"),
            no_launch=bool(args.get("noLaunch", False)),
        )
    if name == "synapse_status":
        if args.get("group"):
            return bus.group_status(str(args["group"]))
        if args.get("task"):
            return bus.status_of(str(args["task"]))
        raise ValueError("missing_task_or_group")
    if name == "synapse_result":
        return bus.result_of(str(args["task"]), caller_spec=args.get("from"))
    if name == "synapse_list":
        return bus.list_tasks(limit=int(args.get("limit", 20)))
    if name == "synapse_send":
        return bus.send_message(
            target_spec=str(args["to"]),
            text=str(args["text"]),
            mode=str(args.get("mode") or "auto"),
            app_name=args.get("app"),
            window_title=args.get("window"),
            min_idle_seconds=args.get("minIdleSeconds"),
            no_flash=bool(args.get("noFlash", False)),
        )
    if name == "synapse_cancel":
        return bus.cancel_task(str(args["task"]))
    if name == "synapse_wake_retry":
        return bus.wake_retry(str(args["task"]))
    raise ValueError(f"unknown_tool:{name}")


def handle_rpc_message(msg: dict[str, Any]) -> Optional[dict[str, Any]]:
    """处理单条 MCP JSON-RPC 2.0 消息；通知类消息返回 None。"""
    method = msg.get("method")
    msg_id = msg.get("id")
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

    # 通知（无 id）无需回包
    if msg_id is None:
        return None

    if method == "initialize":
        req_ver = params.get("protocolVersion")
        chosen = req_ver if req_ver in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[0]
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": chosen,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "agent-synapse", "version": __version__},
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": tool_definitions()}}

    if method == "tools/call":
        tname = str(params.get("name") or "")
        targs = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        try:
            data = dispatch_tool(tname, targs)
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}],
                    "isError": False,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"error": str(exc) or type(exc).__name__}, ensure_ascii=False)}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def _read_framed_message(stream: BinaryIO) -> tuple[Optional[dict[str, Any]], str]:
    """同时支持标准 MCP 换行 JSON 帧与 LSP Content-Length 帧，自动按客户端帧格式回包。"""
    while True:
        line = stream.readline()
        if not line:
            return None, "newline"
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith(b"{"):
            return json.loads(stripped.decode("utf-8")), "newline"
        if stripped.lower().startswith(b"content-length:"):
            length = int(stripped.split(b":", 1)[1].strip())
            while True:
                hdr = stream.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            body = stream.read(length)
            if not body:
                return None, "content-length"
            return json.loads(body.decode("utf-8")), "content-length"


def _write_framed_message(stream: BinaryIO, payload: dict[str, Any], framing: str) -> None:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if framing == "content-length":
        header = f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii")
        stream.write(header + raw)
    else:
        stream.write(raw + b"\n")
    stream.flush()


def serve_stdio(stdin: Optional[BinaryIO] = None, stdout: Optional[BinaryIO] = None) -> int:
    in_stream = stdin or sys.stdin.buffer
    out_stream = stdout or sys.stdout.buffer
    while True:
        try:
            msg, framing = _read_framed_message(in_stream)
        except Exception as exc:
            _write_framed_message(
                out_stream,
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}},
                "newline",
            )
            continue
        if msg is None:
            return 0
        resp = handle_rpc_message(msg)
        if resp is not None:
            _write_framed_message(out_stream, resp, framing)
