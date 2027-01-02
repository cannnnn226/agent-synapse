"""零依赖标准 MCP Server（JSON-RPC 2.0 over stdio，支持 newline 与 Content-Length 双帧格式）。

任何支持 MCP 的宿主（Antigravity、Codex、Claude Code、Cursor、ZCode 等）配置一行：
  {"command": "synapse", "args": ["mcp"]}
即可直接调用全部跨 Agent 编排工具——纯协议场景（ACP / CLI）完全无需安装或授权任何 macOS App。
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
from typing import Any, BinaryIO, Optional

from . import __version__, acp_client, adapters, bound_session, bus, config as cfg_mod, conversations as conv_mod, integrate, protocol

SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")


def tool_definitions() -> list[dict[str, Any]]:
    return [
        {
            "name": "synapse_agents",
            "description": "【仅限跨 Agent 协同】当用户明确要求列出或诊断跨 Agent 协同通道与运行时探测状态时调用；查找浏览器标签页、文档工具或普通 MCP 时请勿调用。",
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
                    "wakeMode": {"type": "string", "enum": ["auto", "app", "tui", "cli", "notify"], "default": "auto"},
                    "callerApp": {"type": "string"},
                    "callerWindow": {"type": "string"},
                    "callerPane": {"type": "string"},
                    "callerTab": {"type": "string"},
                    "callerTty": {"type": "string"},
                    "group": {"type": "string", "description": "可选：并行汇聚 Barrier 任务组 ID"},
                    "groupSize": {"type": "integer", "description": "可选：Barrier 组总任务数"},
                    "background": {"type": "boolean", "default": False, "description": "是否后台异步运行并在完成后唤醒发起方"},
                    "noFlash": {"type": "boolean", "default": False, "description": "严格禁止短暂切窗：无法后台完成时直接退避通知"},
                    "title": {"type": "string", "description": "可选：任务监控台展示的简短工作摘要"},
                    "conversationId": {"type": "string", "description": "可选：在已有对话内发起任务或新一轮复验"},
                    "replyTo": {"type": "string", "description": "可选：回复的具体消息 ID（msg-*）"},
                    "newConversation": {"type": "boolean", "default": False},
                    "topic": {"type": "string"},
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
                    "from": {"type": "string", "description": "可选：发起方会话 <agent>:<session>（用于任务监控台归属统计）"},
                    "to": {"type": "string", "description": "目标会话 <agent>:<session>（如 agy:<convId> / zcode:<sessId> / codex:<threadId>）"},
                    "text": {"type": "string", "description": "要发送的消息或通知正文"},
                    "mode": {"type": "string", "enum": ["auto", "app", "tui", "cli", "notify"], "default": "auto"},
                    "app": {"type": "string", "description": "可选：显式指定目标桌面 App 或终端名称"},
                    "window": {"type": "string", "description": "可选：显式指定目标窗口标题过滤"},
                    "pane": {"type": "string", "description": "可选：目标终端窗格/会话 ID"},
                    "tab": {"type": "string", "description": "可选：目标终端标签 ID"},
                    "tty": {"type": "string", "description": "可选：目标终端 TTY 路径"},
                    "minIdleSeconds": {"type": "number", "description": "可选：键鼠空闲避让阈值（秒）"},
                    "noFlash": {"type": "boolean", "default": False, "description": "严格禁止短暂切窗：若 Electron 拒绝后台输入则直接退避通知"},
                    "title": {"type": "string", "description": "可选：任务监控台展示的简短工作摘要"},
                    "conversationId": {"type": "string", "description": "可选：续接已有对话 ID（conv-*）"},
                    "replyTo": {"type": "string", "description": "可选：回复具体消息 ID（msg-*）"},
                    "newConversation": {"type": "boolean", "default": False, "description": "明确开启新对话"},
                    "topic": {"type": "string", "description": "可选：新对话主题"},
                    "idempotencyKey": {"type": "string", "description": "可选：重试幂等去重键"},
                    "launchIfClosed": {"type": "boolean", "default": True, "description": "目标 App 关闭时是否按用户配置冷启动"},
                    "strictAtomic": {"type": "boolean", "default": False, "description": "仅允许原子通道，共享编辑器直接写前退避"},
                },
                "required": ["to", "text"],
            },
        },
        {
            "name": "synapse_reply",
            "description": "在同一 Synapse 对话内回复指定消息（自动按本轮发送者翻转方向，不另建孤立任务，服从用户路由配置）。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "messageId": {"type": "string", "description": "要回复的消息 ID（msg-*）"},
                    "from": {"type": "string", "description": "实际发送方 <agent>:<session> 或 auto"},
                    "text": {"type": "string", "description": "回复正文"},
                    "mode": {"type": "string", "enum": ["auto", "app", "tui", "cli", "notify"], "default": "auto"},
                    "app": {"type": "string"},
                    "window": {"type": "string"},
                    "pane": {"type": "string"},
                    "tab": {"type": "string"},
                    "tty": {"type": "string"},
                    "minIdleSeconds": {"type": "number"},
                    "noFlash": {"type": "boolean", "default": False},
                    "title": {"type": "string"},
                    "idempotencyKey": {"type": "string"},
                },
                "required": ["messageId", "text"],
            },
        },
        {
            "name": "synapse_conversations",
            "description": "查询多轮对话列表或单条对话完整时间线（支持参与方鉴权，非参与方拒读）。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list", "show"], "default": "list"},
                    "conversationId": {"type": "string"},
                    "participant": {"type": "string", "description": "参与方 <agent>:<session>（用于过滤与鉴权）"},
                    "limit": {"type": "integer", "default": 30},
                },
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
                    "wakeMode": {"type": "string", "enum": ["auto", "app", "tui", "cli", "notify"], "default": "auto"},
                    "callerApp": {"type": "string"},
                    "callerWindow": {"type": "string"},
                    "callerPane": {"type": "string"},
                    "callerTab": {"type": "string"},
                    "callerTty": {"type": "string"},
                    "group": {"type": "string"},
                    "groupSize": {"type": "integer"},
                    "stallTimeout": {"type": "number"},
                    "noFlash": {"type": "boolean", "default": False, "description": "严格禁止短暂切窗：无法后台完成时直接退避通知"},
                    "title": {"type": "string", "description": "可选：任务监控台展示的简短工作摘要"},
                    "conversationId": {"type": "string", "description": "可选：在已有对话内发起任务或新一轮复验"},
                    "replyTo": {"type": "string", "description": "可选：回复的具体消息 ID（msg-*）"},
                    "newConversation": {"type": "boolean", "default": False},
                    "topic": {"type": "string"},
                    "returnVia": {
                        "type": "string",
                        "enum": ["auto", "wake", "inline"],
                        "default": "auto",
                        "description": "结果返回方式：auto（默认无残文路径：对仍在等待的原 App 单任务支持 synapse_result(waitSeconds) 直接取终答；未等待异步完成时优先走无侵入原会话通道，共享非原子输入框安全退避提醒且不写残文）| inline（显式要求仅原请求直返，不启常驻监听）| wake（显式要求完成后向原窗口自动回传）",
                    },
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
            "description": "防 Prompt Injection 二次只读校验并读取任务最终回复正文；对 returnVia=inline 的原 App 单任务支持有限 waitSeconds 直接等待并返回终答。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "task": {"type": "string"},
                    "from": {"type": "string"},
                    "waitSeconds": {
                        "type": "number",
                        "default": 0,
                        "description": "仅对 returnVia=inline 单任务有效：有限等待秒数（0 表示立即检查，最大 600 秒；超时返回 waiting=true 可续等）",
                    },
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
        {
            "name": "synapse_bind_session",
            "description": "登记可信的原 Agent 会话纯后台通道（独立于 Ghostty/Wave/Warp 等外层终端）。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "to": {"type": "string", "description": "目标会话，如 opencode:<ses_id>"},
                    "serverUrl": {"type": "string", "description": "本机回环服务地址 http://127.0.0.1:<port>"},
                    "projectId": {"type": "string", "description": "原会话所属 projectID"},
                    "directory": {"type": "string", "description": "原会话工作区目录"},
                    "serverInstanceId": {"type": "string"},
                    "workspace": {"type": "string"},
                    "host": {"type": "string"},
                    "tty": {"type": "string"},
                    "pane": {"type": "string"},
                    "window": {"type": "string"},
                    "ownerPid": {"type": "integer"},
                    "verifyLive": {"type": "boolean", "default": True},
                },
                "required": ["to", "serverUrl", "projectId", "directory"],
            },
        },
        {
            "name": "synapse_unbind_session",
            "description": "撤销已登记的原 Agent 会话纯后台绑定。",
            "inputSchema": {
                "type": "object",
                "properties": {"to": {"type": "string"}},
                "required": ["to"],
            },
        },
        {
            "name": "synapse_bound_sessions",
            "description": "【仅限跨 Agent 协同】仅用于查询或管理已登记的 OpenCode 原会话纯后台绑定；查找浏览器标签页、普通会话或文档工具时请勿调用。",
            "inputSchema": {
                "type": "object",
                "properties": {"includeRevoked": {"type": "boolean", "default": False}},
            },
        },
        {
            "name": "synapse_bound_recheck",
            "description": "严格只读复查原会话通道历史请求的实收状态（不建库、不发 POST）。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "to": {"type": "string"},
                    "requestId": {"type": "string"},
                    "text": {"type": "string"},
                },
                "required": ["to", "requestId", "text"],
            },
        },
    ]


def dispatch_tool(name: str, arguments: dict[str, Any]) -> Any:
    args = arguments or {}
    if name == "synapse_agents":
        return {
            "adapters": adapters.REGISTRY.describe(),
            "protocolRuntimes": acp_client.detect_protocol_runtimes(),
            "recovery": bus.diagnose_recovery(),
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
        if "returnVia" in args:
            bus._parse_return_via(args["returnVia"], allow_inline=False)
        return bus.run_protocol_dispatch(
            target_spec=str(args["to"]),
            prompt=str(args["prompt"]),
            caller_spec=args.get("from"),
            transport=str(args.get("transport") or "auto"),
            acp_cmd=args.get("acpCommand"),
            cwd=args.get("cwd"),
            timeout=float(args.get("timeout", 180.0)),
            wake_mode=str(args.get("wakeMode") or "auto"),
            caller_app=args.get("callerApp"),
            caller_window=args.get("callerWindow"),
            caller_pane=args.get("callerPane"),
            caller_tab=args.get("callerTab"),
            caller_tty=args.get("callerTty"),
            group_id=args.get("group"),
            group_size=args.get("groupSize"),
            background=bool(args.get("background", False)),
            no_flash=bool(args.get("noFlash", False)),
            title=args.get("title"),
            **({"return_via": args["returnVia"]} if "returnVia" in args else {}),
        )
    if name == "synapse_prepare":
        return bus.prepare(
            caller_spec=args.get("from") or "auto",
            target_spec=str(args["to"]),
            body=str(args["prompt"]),
            wake_mode=str(args.get("wakeMode") or "auto"),
            caller_app=args.get("callerApp"),
            caller_window=args.get("callerWindow"),
            caller_pane=args.get("callerPane"),
            caller_tab=args.get("callerTab"),
            caller_tty=args.get("callerTty"),
            stall_timeout=args.get("stallTimeout"),
            group_id=args.get("group"),
            group_size=args.get("groupSize"),
            no_flash=bool(args.get("noFlash", False)),
            title=args.get("title"),
            conversation_id=args.get("conversationId"),
            reply_to=args.get("replyTo"),
            new_conversation=bool(args.get("newConversation", False)),
            topic=args.get("topic"),
            **({"return_via": args["returnVia"]} if "returnVia" in args else {}),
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
        return bus.result_of(
            str(args["task"]),
            caller_spec=args.get("from"),
            wait_seconds=args.get("waitSeconds", 0.0),
        )
    if name == "synapse_list":
        return bus.list_tasks(limit=int(args.get("limit", 20)))
    if name == "synapse_send":
        return bus.send_message(
            target_spec=str(args["to"]),
            text=str(args["text"]),
            caller_spec=args.get("from"),
            mode=str(args.get("mode") or "auto"),
            app_name=args.get("app"),
            window_title=args.get("window"),
            pane_id=args.get("pane"),
            tab_id=args.get("tab"),
            tty_name=args.get("tty"),
            min_idle_seconds=args.get("minIdleSeconds"),
            no_flash=bool(args.get("noFlash", False)),
            title=args.get("title"),
            conversation_id=args.get("conversationId"),
            reply_to=args.get("replyTo"),
            new_conversation=bool(args.get("newConversation", False)),
            topic=args.get("topic"),
            idempotency_key=args.get("idempotencyKey"),
            launch_if_closed=bool(args.get("launchIfClosed", True)),
            launch_app_path=args.get("launchAppPath"),
            launch_args=args.get("launchArgs"),
            strict_atomic=bool(args.get("strictAtomic", False)),
        )
    if name == "synapse_reply":
        return bus.reply_message(
            message_id=str(args["messageId"]),
            text=str(args["text"]),
            caller_spec=args.get("from"),
            mode=str(args.get("mode") or "auto"),
            app_name=args.get("app"),
            window_title=args.get("window"),
            pane_id=args.get("pane"),
            tab_id=args.get("tab"),
            tty_name=args.get("tty"),
            min_idle_seconds=args.get("minIdleSeconds"),
            no_flash=bool(args.get("noFlash", False)),
            title=args.get("title"),
            idempotency_key=args.get("idempotencyKey"),
        )
    if name == "synapse_conversations":
        act = str(args.get("action") or "list")
        v_agent = None
        v_sess = None
        if args.get("participant"):
            v_agent, v_sess = protocol.parse_endpoint(str(args["participant"]), bus._all_known_agents() | {"cli", "mcp"})
        if act == "show":
            return conv_mod.get_conversation(str(args["conversationId"]), viewer_agent=v_agent, viewer_session=v_sess)
        return {"conversations": conv_mod.list_conversations(viewer_agent=v_agent, viewer_session=v_sess, limit=int(args.get("limit", 30)))}
    if name == "synapse_cancel":
        return bus.cancel_task(str(args["task"]))
    if name == "synapse_wake_retry":
        return bus.wake_retry(str(args["task"]))
    if name == "synapse_bind_session":
        ag, sess = protocol.parse_endpoint(str(args["to"]), {"opencode"})
        return bound_session.bind_session(
            agent=ag,
            session=sess,
            server_url=str(args["serverUrl"]),
            project_id=str(args["projectId"]),
            directory=str(args["directory"]),
            server_instance_id=str(args.get("serverInstanceId") or ""),
            workspace=str(args.get("workspace") or ""),
            host=str(args.get("host") or ""),
            tty=str(args.get("tty") or ""),
            pane=str(args.get("pane") or ""),
            window=str(args.get("window") or ""),
            owner_pid=args.get("ownerPid"),
            verify_live=bool(args.get("verifyLive", True)),
        )
    if name == "synapse_unbind_session":
        ag, sess = protocol.parse_endpoint(str(args["to"]), {"opencode"})
        return bound_session.unbind_session(ag, sess)
    if name == "synapse_bound_sessions":
        return {"bindings": bound_session.list_bindings(include_revoked=bool(args.get("includeRevoked", False)))}
    if name == "synapse_bound_recheck":
        ag, sess = protocol.parse_endpoint(str(args["to"]), {"opencode"})
        return bound_session.recheck_bound_delivery(
            agent=ag,
            session=sess,
            request_id=str(args["requestId"]),
            message=str(args["text"]).strip(),
        )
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
            reason = str(exc) if isinstance(exc, (ValueError, RuntimeError, PermissionError)) else ""
            safe_err = reason if re.fullmatch("[a-z0-9_:.-]+", reason) else type(exc).__name__
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"error": safe_err}, ensure_ascii=False)}],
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
    if not os.environ.get("SYNAPSE_DISABLE_AUTO_RECOVERY"):
        def _startup_recover() -> None:
            try:
                import time as _time
                stamp = bus.home_root() / ".last_mcp_startup_recover"
                now_ts = _time.time()
                if stamp.is_file():
                    try:
                        last_ts = float(stamp.read_text(encoding="utf-8").strip() or "0")
                        if 0 <= (now_ts - last_ts) < 5.0:
                            return
                    except Exception:
                        pass
                stamp.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                stamp.write_text(str(now_ts), encoding="utf-8")
                bus.recover_tasks(source="mcp_startup")
            except Exception:
                pass

        threading.Thread(target=_startup_recover, name="synapse-mcp-recover", daemon=True).start()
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
