#!/usr/bin/env python3
"""Agent Synapse 统一 CLI 入口（神经总线命令 + 桌面手脚透传）。"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from . import __version__, acp_client, adapters, bound_session, bus, capabilities, config as cfg_mod, conversations as conv_mod, integrate, mcp_server, protocol, receipt_audit, runtime_info

_CONFIG_TARGETS = (*cfg_mod.BUILTIN_AGENT_WAKE_MODES, "all", "custom")


def _pass_to_gui(gui_args: list[str]) -> int:
    gui_bin = adapters.find_gui_bin()
    if not gui_bin:
        print(json.dumps({"error": "missing_synapse_gui"}), file=sys.stderr)
        return 1
    proc = subprocess.run([gui_bin, *gui_args])
    return proc.returncode


def _normalize_cmd_tokens(tokens: list[str] | None) -> list[str] | None:
    if not tokens:
        return None
    if len(tokens) == 1 and any(ch.isspace() for ch in tokens[0]):
        parsed = shlex.split(tokens[0])
        return parsed or tokens
    return tokens


def _manage_agy_sidecar(args: argparse.Namespace) -> dict[str, Any]:
    from . import agy_sidecar, agy_sidecar_config

    action = args.operation
    if ((args.if_id is not None and action not in ("enable", "unregister"))
            or (args.session is not None and action not in ("register", "status"))
            or (args.all_sessions and action != "enable")
            or (args.as_user and action not in ("enable", "register"))):
        raise ValueError("unexpected_sidecar_options")
    if action in ("register", "enable"):
        # 旧版单会话命令和缺参数的请求都不能升级为所有会话授权。
        if not args.as_user or not (args.all_sessions if action == "enable" else args.session):
            raise ValueError("sidecar_explicit_as_user_consent_required")
        if not agy_sidecar.route_allowed():
            raise ValueError("sidecar_app_route_required")
        if action == "enable":
            state = agy_sidecar_config.enable_all(expected_id=args.if_id)
        else:
            if not agy_sidecar.existing_session(args.session):
                raise ValueError("sidecar_session_unavailable")
            state = agy_sidecar_config.register(args.session)
    elif action == "unregister":
        state = agy_sidecar_config.unregister(expected_id=args.if_id)
    else:
        state = agy_sidecar_config.status()

    def describe(current: dict[str, Any]) -> dict[str, Any]:
        return dict(current, ready=False, targetVerified=False, appRoute=agy_sidecar.route_allowed(),
                    asUser=bool(current.get("scope") == "all" or current.get("sessionId")))

    # 宿主异步加载新清单。只等待本次启用，不重写配置、不启动宿主或发送消息。
    deadline = time.monotonic() + (3.0 if action == "enable" else 0)
    while True:
        out = describe(state)
        if not state["ok"] or not state["enabled"]:
            return out
        if not out["appRoute"]:
            return dict(out, reason="route_disabled")
        sid = args.session if args.session is not None else state["sessionId"]
        if state.get("scope") != "all" and sid != state["sessionId"]:
            return dict(out, reason="sidecar_session_mismatch")
        if (sid or args.session is not None) and not agy_sidecar.existing_session(sid):
            return dict(out, reason="session_unavailable")
        probe = agy_sidecar.status(sid)
        if agy_sidecar_config.status() != state:
            return dict(out, ok=False, reason="registration_changed")
        if not agy_sidecar.route_allowed():
            return dict(out, appRoute=False, reason="route_disabled")
        if probe["ready"] or probe["reason"] != "unavailable" or time.monotonic() >= deadline:
            return dict(out, **probe, targetVerified=bool(sid and probe["ready"]))
        time.sleep(0.15)


def main(argv: list[str] | None = None) -> Any:
    raw = list(sys.argv[1:] if argv is None else argv)

    if len(raw) == 2 and raw[0] == "_watch":
        bus.watch(raw[1])
        return None

    if len(raw) == 2 and raw[0] == "_deliver_wait":
        bus.deliver_wait(raw[1])
        return None

    if len(raw) == 2 and raw[0] == "_run_protocol":
        bus.run_protocol_worker(raw[1])
        return None

    if raw and raw[0] == "_recover":
        dry_run = "--dry-run" in raw[1:]
        source = "cli_recover"
        if "--source" in raw[1:]:
            idx = raw.index("--source")
            if idx + 1 < len(raw):
                source = raw[idx + 1]
        return bus.recover_tasks(source=source, dry_run=dry_run)

    if raw and raw[0] == "mcp":
        sys.exit(mcp_server.serve_stdio())

    if raw and raw[0] == "gui":
        sys.exit(_pass_to_gui(raw[1:]))

    parser = argparse.ArgumentParser(
        prog="synapse",
        description="Agent Synapse — 跨所有本机 AI Agent 的全可见神经总线与温和桌面操控引擎",
    )
    parser.add_argument("--version", action="version", version=f"agent-synapse {__version__}")
    sub = parser.add_subparsers(dest="action", required=True)

    p_run = sub.add_parser("run", help="零权限协议优先派单（ACP JSON-RPC / acpx / 原生 CLI，无需 App 或系统权限）")
    p_run.add_argument("--to", dest="target", required=True, help="目标 Agent（如 codex / claude / opencode / gemini / <agent>:<session>）")
    p_run.add_argument("--from", dest="caller", default="auto", help="发起方 <agent>:<session> 或 auto")
    p_run.add_argument("--prompt", default=None, help="任务正文（省略时从 stdin 读取）")
    p_run.add_argument("--transport", default="auto", choices=("auto", "acp", "cli", "acpx"), help="协议传输通道")
    p_run.add_argument("--acp-cmd", nargs="+", default=None, help="自定义 ACP Server 命令（如 python3 my_acp.py）")
    p_run.add_argument("--cwd", default=None, help="工作目录")
    p_run.add_argument("--timeout", type=float, default=180.0, help="超时秒数")
    p_run.add_argument("--wake-mode", default="auto", choices=bus.WAKE_MODES, help="后台异步模式完成后的唤醒方式（默认 auto 遵循 config.json）")
    p_run.add_argument("--caller-app", default=None, help="可选：后台回传的发起方桌面 App 或终端名称")
    p_run.add_argument("--caller-window", default=None, help="可选：后台回传的发起方窗口标题过滤")
    p_run.add_argument("--caller-pane", default=None, help="可选：后台回传的发起方终端窗格/会话 ID")
    p_run.add_argument("--caller-tab", default=None, help="可选：后台回传的发起方终端标签 ID")
    p_run.add_argument("--caller-tty", default=None, help="可选：后台回传的发起方终端 TTY 路径")
    p_run.add_argument("--group", default=None, help="可选：并行汇聚 Barrier 任务组 ID")
    p_run.add_argument("--group-size", type=int, default=None, help="Barrier 组总数")
    p_run.add_argument("--background", action="store_true", help="后台异步执行并在完成后唤醒")
    p_run.add_argument("--no-flash", action="store_true", help="严格禁止短暂切窗：无法后台完成时直接退避通知")
    p_run.add_argument("--title", default=None, help="可选：任务监控台展示的简短工作摘要")

    p_send = sub.add_parser("send", help="向指定 Agent 会话单向发送消息/通知（不启动监听，复用防误投与草稿护栏）")
    p_send.add_argument("--from", dest="caller", default=None, help="可选：发起方 <agent>:<session>（用于任务监控台按源会话归属）")
    p_send.add_argument("--to", dest="target", required=True, help="目标 <agent>:<session>")
    p_send.add_argument("--text", default=None, help="消息正文（省略时从 stdin 读取）")
    p_send.add_argument("--mode", default="auto", choices=bus.WAKE_MODES, help="投递方式：auto/app/tui/cli/notify")
    p_send.add_argument("--app", default=None, help="可选：目标桌面 App 或终端名称")
    p_send.add_argument("--window", default=None, help="可选：目标窗口标题过滤")
    p_send.add_argument("--pane", default=None, help="可选：目标终端窗格/会话 ID（WezTerm pane_id / iTerm2 session_id / Ghostty terminal_id）")
    p_send.add_argument("--tab", default=None, help="可选：目标终端标签 ID")
    p_send.add_argument("--tty", default=None, help="可选：目标终端 TTY 路径（如 /dev/ttys003）")
    p_send.add_argument("--min-idle", type=float, default=None, help="可选：键鼠空闲避让阈值（秒）")
    p_send.add_argument("--no-flash", action="store_true", help="严格禁止短暂切窗：若 Electron 拒绝后台输入则直接退避通知")
    p_send.add_argument("--title", default=None, help="可选：任务监控台展示的简短工作摘要")
    p_send.add_argument("--conversation", default=None, help="可选：续接已有对话 ID（conv-*）")
    p_send.add_argument("--reply-to", default=None, help="可选：回复某条具体消息 ID（msg-*）")
    p_send.add_argument("--new-conversation", action="store_true", help="明确发起一条新的多轮对话")
    p_send.add_argument("--topic", default=None, help="可选：新对话主题（隐式开启新对话）")
    p_send.add_argument("--idempotency-key", default=None, help="可选：重试幂等去重键")
    p_send.add_argument("--no-launch", dest="no_launch_app", action="store_true", help="目标 App 关闭时不自动冷启动")
    p_send.add_argument("--launch-app-path", default=None, help="可选：冷启动隔离 App 实例路径")
    p_send.add_argument("--launch-arg", action="append", default=None, help="可选：冷启动隔离实例参数（可重复）")
    p_send.add_argument("--strict-atomic", action="store_true", help="仅允许原子通道，共享编辑器直接写前退避")
    p_send.add_argument("--task", default=None, help="可选：显式关联的 prepared 任务 ID（核验实收后自动 confirm 绑定）")
    p_send.add_argument("--wait-timeout", type=float, default=None, help="可选：写前预检阻塞自动等待超时秒数（默认 600，0 表示立即退避不等待）")

    p_reply = sub.add_parser("reply", help="在同一对话内回复指定消息（自动翻转方向，不另建孤立任务）")
    p_reply.add_argument("--to-message", required=True, help="被回复的消息 ID（msg-*）")
    p_reply.add_argument("--from", dest="caller", default="auto", help="实际发送方 <agent>:<session> 或 auto")
    p_reply.add_argument("--text", default=None, help="回复正文（省略时从 stdin 读取）")
    p_reply.add_argument("--mode", default="auto", choices=bus.WAKE_MODES, help="投递方式（默认 auto 遵循 config.json）")
    p_reply.add_argument("--app", default=None, help="可选：目标桌面 App 或终端名称")
    p_reply.add_argument("--window", default=None, help="可选：目标窗口标题过滤")
    p_reply.add_argument("--pane", default=None, help="可选：目标终端窗格 ID")
    p_reply.add_argument("--tab", default=None, help="可选：目标终端标签 ID")
    p_reply.add_argument("--tty", default=None, help="可选：目标终端 TTY 路径")
    p_reply.add_argument("--min-idle", type=float, default=None, help="可选：键鼠空闲避让阈值（秒）")
    p_reply.add_argument("--no-flash", action="store_true", help="严格禁止短暂切窗")
    p_reply.add_argument("--title", default=None, help="可选：脱敏工作摘要")
    p_reply.add_argument("--idempotency-key", default=None, help="可选：重试幂等去重键")
    p_reply.add_argument("--wait-timeout", type=float, default=None, help="可选：写前预检阻塞自动等待超时秒数（默认 600，0 表示立即退避不等待）")

    p_convs = sub.add_parser("conversations", help="查看同一对话多轮双向通信列表与时间线")
    conv_sub = p_convs.add_subparsers(dest="conv_action", required=True)
    p_clist = conv_sub.add_parser("list", help="列出多轮对话")
    p_clist.add_argument("--participant", default=None, help="可选：按参与方 <agent>:<session> 过滤并鉴权")
    p_clist.add_argument("--limit", type=int, default=30)
    p_cshow = conv_sub.add_parser("show", help="查看指定对话完整时间线")
    p_cshow.add_argument("conversation_id")
    p_cshow.add_argument("--participant", default=None, help="可选：校验查看者是否为该对话参与方")

    p_prep = sub.add_parser("prepare", help="登记一条跨 Agent（含自调）派单任务")
    p_prep.add_argument("--from", dest="caller", default="auto", help="发起方 <agent>:<session> 或 auto")
    p_prep.add_argument("--to", dest="target", required=True, help="目标方 <agent>:<session>，见 synapse agents 的 supportsPrepareWatch 和 requiresBinding")
    p_prep.add_argument("--wake-mode", default="auto", choices=bus.WAKE_MODES, help="回传唤醒方式：auto(读配置)/app/cli/notify")
    p_prep.add_argument("--caller-app", default=None, help="发起方可见窗口 App 名（如 Antigravity/ZCode/Terminal）")
    p_prep.add_argument("--caller-window", default=None, help="发起方窗口标题子串")
    p_prep.add_argument("--caller-pane", default=None, help="可选：发起方终端窗格/会话 ID")
    p_prep.add_argument("--caller-tab", default=None, help="可选：发起方终端标签 ID")
    p_prep.add_argument("--caller-tty", default=None, help="可选：发起方终端 TTY 路径")
    p_prep.add_argument("--caller-input-xy", default=None, help="可选：桌面回传唤醒前点击的输入框坐标 x,y")
    p_prep.add_argument("--caller-send-key", default="return", help="桌面回传发送快捷键（默认 return）")
    p_prep.add_argument("--min-idle", type=float, default=None, help="桌面回传前要求的键鼠最小空闲秒数（默认读配置 2.0）")
    p_prep.add_argument("--idle-timeout", type=float, default=None, help="等待键鼠空闲的最长秒数（默认读配置 12.0）")
    p_prep.add_argument("--stall-timeout", type=float, default=None, help="可选：目标长时间无活动告警秒数（触发 needs_input）")
    p_prep.add_argument("--group", default=None, help="可选：并行汇聚 Barrier 任务组 ID")
    p_prep.add_argument("--group-size", type=int, default=None, help="并行汇聚任务组总数（需与 --group 同用）")
    p_prep.add_argument("--depth", type=int, default=0, help="当前派单深度（防死循环，最大 2）")
    p_prep.add_argument("--no-flash", action="store_true", help="严格禁止短暂切窗：无法后台完成时直接退避通知")
    p_prep.add_argument("--title", default=None, help="可选：任务监控台展示的简短工作摘要")
    p_prep.add_argument("--conversation", default=None, help="可选：在指定已有对话内发起任务或复验")
    p_prep.add_argument("--reply-to", default=None, help="可选：关联回复的对话消息 ID（msg-*）")
    p_prep.add_argument("--new-conversation", action="store_true", help="明确为本任务创建新对话")
    p_prep.add_argument("--topic", default=None, help="可选：新对话主题")
    p_prep.add_argument("--return-via", default="auto", choices=bus.RETURN_VIAS, help="结果返回方式：auto(默认无残文路径) | inline(仅原请求直返) | wake(显式向原窗口自动回传)")

    p_conf = sub.add_parser("confirm", help="核验已发送消息并启动后台 kqueue 零轮询监听")
    p_conf.add_argument("task")
    p_conf.add_argument("--from", dest="caller", default=None)
    p_conf.add_argument("--no-launch", action="store_true")

    p_stat = sub.add_parser("status", help="查看任务状态与 6 态进展")
    p_stat.add_argument("task")

    p_gstat = sub.add_parser("group-status", help="查看并行汇聚 Barrier 组状态")
    p_gstat.add_argument("group")

    p_res = sub.add_parser("result", help="按回执只读二次校验并提取目标最终回复正文")
    p_res.add_argument("task")
    p_res.add_argument("--from", dest="caller", default=None)
    p_res.add_argument("--wait", dest="wait_seconds", type=float, default=0.0, help="仅对 returnVia=inline 的原 App 单任务有限等待秒数（0 表示立即检查，最大 600 秒）")

    p_retry = sub.add_parser("wake-retry", help="对因忙碌或草稿退避的任务重新尝试唤醒")
    p_retry.add_argument("task")
    p_retry.add_argument("--from", dest="caller", default=None)

    p_can = sub.add_parser("cancel", help="取消任务监听并卸载一次性 launchd 服务")
    p_can.add_argument("task")
    p_can.add_argument("--from", dest="caller", default=None)

    p_arch = sub.add_parser("archive", help="将已结束派单软归档（可随时恢复）")
    p_arch.add_argument("task")

    p_unarch = sub.add_parser("unarchive", help="将已归档派单恢复回活跃列表")
    p_unarch.add_argument("task")

    p_list = sub.add_parser("list", help="列出近期任务")
    p_list.add_argument("--limit", type=int, default=20)

    sub.add_parser("agents", help="区分发起、监听、原会话实收、新任务执行及终端后台能力")

    p_cfg = sub.add_parser("config", help="查看或自定义各 Agent 的本机交互/回传方式（app/cli/acp/notify）与目标窗口 App")
    cfg_sub = p_cfg.add_subparsers(dest="cfg_action", required=True)
    cfg_sub.add_parser("show", help="查看当前配置")
    p_sidecar = cfg_sub.add_parser("agy-sidecar", allow_abbrev=False, help="管理 Antigravity App 托管的后台投递（默认关闭）")
    p_sidecar.add_argument("operation", choices=("status", "enable", "register", "unregister"))
    p_sidecar.add_argument("--session", help="查询指定会话就绪状态，或登记旧版单会话授权")
    p_sidecar.add_argument("--all-sessions", action="store_true", help="允许向当前和今后可核验的主会话逐条定向投递")
    p_sidecar.add_argument("--as-user", action="store_true", help="确认以你的身份投递，可能消耗账号额度")
    p_sidecar.add_argument("--if-id", help="仅在登记标识与预览一致时重新启用或撤销")
    p_set = cfg_sub.add_parser("set", help="一站式配置单个或全部 Agent 的本机使用方式（无界面首选）")
    p_set.add_argument("--agent", required=True, help=" | ".join(_CONFIG_TARGETS))
    p_set.add_argument("--mode", default=None, choices=cfg_mod.CANONICAL_MODES, help="app | tui | cli | acp | notify | auto")
    p_set.add_argument("--app", default=None, help="可选：绑定专属桌面 App 名称（如 Antigravity / ZCode / ChatGPT / Claude）")
    p_set.add_argument("--terminal", default=None, help="可选：绑定终端 TUI 宿主名称（如 Terminal / Wave / iTerm）")
    p_set.add_argument("--acp-cmd", nargs="+", default=None, help="可选：绑定 ACP Server 命令")
    p_set_wake = cfg_sub.add_parser("set-wake", help="设置单个或全部 Agent 的默认唤醒方式")
    p_set_wake.add_argument("--agent", required=True, help=" | ".join(_CONFIG_TARGETS))
    p_set_wake.add_argument("--mode", required=True, choices=bus.WAKE_MODES + ("acp",), help="app | tui | cli | acp | notify | auto")
    p_set_app = cfg_sub.add_parser("set-app", help="设置 Agent 对应的专属桌面 App 名称")
    p_set_app.add_argument("--agent", required=True, help="agy | codex | zcode | claude")
    p_set_app.add_argument("--app", required=True, help="如 Antigravity / ZCode / ChatGPT / Claude")
    p_set_term = cfg_sub.add_parser("set-terminal", help="设置 Agent 在终端 TUI 模式下绑定的终端窗口 App")
    p_set_term.add_argument("--agent", required=True, help=" | ".join(sorted(cfg_mod.TUI_CAPABLE_AGENTS)))
    p_set_term.add_argument("--terminal", required=True, help="后台窗格支持 WezTerm / iTerm2 / Terminal。限制见 synapse agents 的 terminalDrivers")
    p_set_lang = cfg_sub.add_parser("set-lang", help="设置控制台语言（zh | en | auto）")
    p_set_lang.add_argument("language", choices=cfg_mod.CANONICAL_LANGS, help="zh | en | auto")
    p_set_acp = cfg_sub.add_parser("set-acp", help="为指定 Agent 绑定 ACP Server 启动命令（免 App、免桌面权限）")
    p_set_acp.add_argument("--agent", required=True, help="Agent 名称（如 claude / codex / opencode / custom）")
    p_set_acp.add_argument("--cmd", nargs="+", required=True, help="ACP Server 命令及参数")
    p_disable = cfg_sub.add_parser("disable", help="禁用指定 Agent 路由，并可选同时安全移除该宿主中由 Synapse 安装且未修改的 MCP")
    p_disable.add_argument("--agent", required=True, choices=tuple(cfg_mod.BUILTIN_AGENT_WAKE_MODES.keys()), help="要禁用的 Agent 标识")
    p_disable.add_argument("--remove-mcp", action="store_true", help="同时安全移除该宿主中由 Synapse 托管且未修改的 agent-synapse MCP")
    p_disable.add_argument("--confirm-legacy", default=None, help="核对历史可信格式预览后显式传入的精确二次确认令牌（legacy-rm-*）")
    p_enable = cfg_sub.add_parser("enable", help="重新启用指定 Agent 路由，并可选恢复接入该宿主 MCP")
    p_enable.add_argument("--agent", required=True, choices=tuple(cfg_mod.BUILTIN_AGENT_WAKE_MODES.keys()), help="要启用的 Agent 标识")
    p_enable.add_argument("--apply-mcp", action="store_true", help="同时向该宿主接入 agent-synapse MCP（保护用户已有自定义项）")
    cfg_sub.add_parser("reset", help="恢复内置默认配置")

    p_setup = sub.add_parser("setup", help="无界面终端配置向导 / 体检（--doctor） / 输出 MCP 配置片段（--mcp-snippet）")
    p_setup.add_argument("--doctor", action="store_true", help="非交互体检：输出各 Agent 通道、零权限能力与桌面权限状态")
    p_setup.add_argument("--mcp-snippet", action="store_true", help="输出可直接粘贴进任意宿主 mcp_config.json 的配置片段")

    p_int = sub.add_parser("integrate", help="一键自动接入或移除本机已装 Agent 宿主的 MCP 配置（仅 MCP，支持归属校验与注释保留）")
    p_int.add_argument(
        "int_action",
        nargs="?",
        default="status",
        choices=("status", "apply", "remove", "restore", "preview-legacy", "preview-remove"),
        help="status(查看) | apply(一键接入 MCP) | remove(安全移除 MCP) | restore(从备份恢复) | preview-legacy(预览历史 MCP 确认信息) | preview-remove(预览单宿主取消 MCP 桥接精确影响)",
    )
    p_int.add_argument(
        "--host",
        default="all",
        choices=("all", "agy", "codex", "claude", "zcode", "opencode", "gemini", "cursor", "windsurf"),
        help="目标宿主（默认全部已装且启用中的宿主）",
    )
    p_int.add_argument("--mcp-only", action="store_true", help="兼容参数：现已默认仅操作 MCP 配置，不触碰任何宿主 Skill")
    p_int.add_argument("--force-skill", action="store_true", help="[已弃用] 独立 Skill 桥接已移除；传入将明确报错且不写任何文件")
    p_int.add_argument("--skill-only", action="store_true", help="[已弃用] 独立 Skill 桥接已移除；传入将明确报错且不写任何文件")
    p_int.add_argument("--with-skill", action="store_true", help="[已弃用] 独立 Skill 桥接已移除；传入将明确报错且不写任何文件")
    p_int.add_argument("--include-skill", action="store_true", help="[已弃用] 独立 Skill 桥接已移除；传入将明确报错且不写任何文件")
    p_int.add_argument("--force-mcp", action="store_true", help="apply 时强制覆盖同名自定义 MCP 配置")
    p_int.add_argument("--force-uninstalled", action="store_true", help="单宿主 apply 时允许为未检测到安装目录的宿主预建标准 MCP 配置路径")
    p_int.add_argument("--reenable", action="store_true", help="对单个已禁用宿主执行 apply 时显式确认重新启用并恢复接入")
    p_int.add_argument("--confirm-legacy", default=None, help="单宿主移除历史可信 MCP 时传入经预览核对的精确二次确认令牌（legacy-rm-* / legacy-rm-bridge-*）")

    p_prune = sub.add_parser("prune", help="清理过期/超量历史派单与临时日志（自动保护运行中与待重试任务）")
    p_prune.add_argument("--days", type=int, default=None, help="保留天数（默认读 config.json 的 retentionDays=14）")
    p_prune.add_argument("--max-count", "--keep", dest="max_count", type=int, default=None, help="最多保留历史条数（默认 maxDispatches=200）")
    p_prune.add_argument("--all-completed", action="store_true", help="清空全部已结束的历史派单（保留运行中/待重试）")
    p_prune.add_argument("--archived-only", action="store_true", help="仅清空已归档的历史派单")
    p_prune.add_argument("--dry-run", action="store_true", help="仅预览可清理数量，不实际删除")

    p_bind = sub.add_parser("bind-session", help="登记可信的原 Agent 会话纯后台通道（独立于 Ghostty/Wave/Warp 等外层终端）")
    p_bind.add_argument("--target", "--to", dest="target", required=True, help="目标会话，如 opencode:<ses_id>")
    p_bind.add_argument("--server-url", required=True, help="本机回环服务地址，如 http://127.0.0.1:<port>")
    p_bind.add_argument("--project", required=True, help="原会话所属 projectID")
    p_bind.add_argument("--directory", required=True, help="原会话所属工作区目录")
    p_bind.add_argument("--instance", default="", help="可选：服务实例标识")
    p_bind.add_argument("--workspace", default="", help="可选：工作区名称")
    p_bind.add_argument("--host", default="", help="可选：外层终端宿主标识（仅审计与归属校验，如 ghostty/wave/warp）")
    p_bind.add_argument("--tty", default="", help="可选：绑定 TTY")
    p_bind.add_argument("--pane", default="", help="可选：绑定窗格 ID")
    p_bind.add_argument("--window", default="", help="可选：绑定窗口标题")
    p_bind.add_argument("--owner-pid", type=int, default=None, help="可选：会话视图/启动器进程 PID")
    p_bind.add_argument("--no-verify-live", action="store_true", help="跳过登记时的实时 GET 核验（仅测试用）")

    p_unbind = sub.add_parser("unbind-session", help="撤销已登记的原 Agent 会话纯后台绑定")
    p_unbind.add_argument("--target", "--to", dest="target", required=True, help="目标会话，如 opencode:<ses_id>")

    p_blist = sub.add_parser("bound-sessions", help="查看已登记的原 Agent 会话绑定列表")
    p_blist.add_argument("--all", dest="include_revoked", action="store_true", help="包含已撤销的绑定")

    p_brecheck = sub.add_parser("bound-recheck", help="严格只读复查原会话通道历史请求的实收状态（不建库、不发 POST）")
    p_brecheck.add_argument("--target", "--to", dest="target", required=True, help="目标会话，如 opencode:<ses_id>")
    p_brecheck.add_argument("--request", required=True, help="原始请求 ID（如 send-...）")
    p_brecheck.add_argument("--text", default=None, help="原始正文（不传则从 stdin 读取）")

    p_retract = sub.add_parser("retract-residue", help="受保护精确残文撤回（仅在历史失败单、原会话零提交、原始载荷逐字节/哈希/结构全匹配且后台安全时执行一次）")
    p_retract.add_argument("--receipt", required=True, help="失败残文原单 ID（如 send-...）")
    p_retract.add_argument("--conversation", required=True, help="绑定对话 ID（conv-...）")
    p_retract.add_argument("--message-id", required=True, help="绑定消息 ID（msg-*）")
    p_retract.add_argument("--target", "--to", dest="target", required=True, help="目标会话 <agent>:<session>")
    p_retract.add_argument("--payload-json", required=True, help="原始载荷 JSON 文件路径（逐字节校验完整 SHA 与精确前缀）")
    p_retract.add_argument("--full-sha256", required=True, help="原单完整正文逐字节 SHA-256")
    p_retract.add_argument("--residue-sha256", required=True, help="待撤回精确残文逐字节 SHA-256")
    p_retract.add_argument("--residue-len", type=int, required=True, help="待撤回精确残文字符数")
    p_retract.add_argument("--top-sha256", required=True, help="顶层 AXValue 逐字节精确 SHA-256")
    p_retract.add_argument("--paragraph-lengths", required=True, help="段落树逐段长度逗号列表（如 94,0,16）")
    p_retract.add_argument("--max-age", type=float, required=True, help="回执最大允许秒龄（正数，过期拒删）")
    p_retract.add_argument("--claim-token", required=True, help="单次授权唯一凭据（内部固定绑定失败单，不可换文件名重放）")
    p_retract.add_argument("--app", default=None, help="可选：用于核对目标桌面 App 名称（必须与保存路由完全一致，绝不允许切换 App）")
    p_retract.add_argument("--window", default=None, help="可选：目标窗口标题过滤")
    p_retract.add_argument("--dry-run", action="store_true", help="仅做只读预检，不创建租约、不执行删除")

    p_audit = sub.add_parser("audit-receipts", help="纯只读归因审计历史派单与单向消息实收（严禁补签、重发、改记录或接管外部消息）")
    p_audit.add_argument("--conversation", default=None, help="可选：按对话 ID（conv-*）审计全部关联记录")
    p_audit.add_argument("--id", dest="record_ids", action="append", default=None, help="可选：指定单条或多条 taskId/sendId（可重复）")
    p_audit.add_argument("--only-unconfirmed", action="store_true", help="仅输出未确认或需核对的历史记录")

    args = parser.parse_args(raw)
    if args.action == "run":
        prompt_text = args.prompt if args.prompt is not None else sys.stdin.read()
        return bus.run_protocol_dispatch(
            target_spec=args.target,
            prompt=prompt_text,
            caller_spec=args.caller,
            transport=args.transport,
            acp_cmd=_normalize_cmd_tokens(args.acp_cmd),
            cwd=args.cwd,
            timeout=args.timeout,
            wake_mode=args.wake_mode,
            caller_app=args.caller_app,
            caller_window=args.caller_window,
            caller_pane=args.caller_pane,
            caller_tab=args.caller_tab,
            caller_tty=args.caller_tty,
            group_id=args.group,
            group_size=args.group_size,
            background=args.background,
            no_flash=args.no_flash,
            title=args.title,
        )
    if args.action == "send":
        msg_text = args.text if args.text is not None else sys.stdin.read()
        return bus.send_message(
            target_spec=args.target,
            text=msg_text,
            caller_spec=args.caller,
            mode=args.mode,
            app_name=args.app,
            window_title=args.window,
            pane_id=args.pane,
            tab_id=args.tab,
            tty_name=args.tty,
            min_idle_seconds=args.min_idle,
            no_flash=args.no_flash,
            title=args.title,
            conversation_id=args.conversation,
            reply_to=args.reply_to,
            new_conversation=args.new_conversation,
            topic=args.topic,
            idempotency_key=args.idempotency_key,
            launch_if_closed=not args.no_launch_app,
            launch_app_path=args.launch_app_path,
            launch_args=args.launch_arg,
            strict_atomic=args.strict_atomic,
            task_id=args.task,
            wait_timeout=args.wait_timeout,
        )
    if args.action == "reply":
        msg_text = args.text if args.text is not None else sys.stdin.read()
        return bus.reply_message(
            message_id=args.to_message,
            text=msg_text,
            caller_spec=args.caller,
            mode=args.mode,
            app_name=args.app,
            window_title=args.window,
            pane_id=args.pane,
            tab_id=args.tab,
            tty_name=args.tty,
            min_idle_seconds=args.min_idle,
            no_flash=args.no_flash,
            title=args.title,
            idempotency_key=args.idempotency_key,
            wait_timeout=args.wait_timeout,
        )
    if args.action == "conversations":
        v_agent = None
        v_sess = None
        if args.participant:
            v_agent, v_sess = protocol.parse_endpoint(args.participant, bus._all_known_agents() | {"cli", "mcp"})
        if args.conv_action == "list":
            return {"conversations": conv_mod.list_conversations(viewer_agent=v_agent, viewer_session=v_sess, limit=args.limit)}
        if args.conv_action == "show":
            return conv_mod.get_conversation(args.conversation_id, viewer_agent=v_agent, viewer_session=v_sess)
    if args.action == "prepare":
        return bus.prepare(
            caller_spec=args.caller,
            target_spec=args.target,
            body=sys.stdin.read(),
            wake_mode=args.wake_mode,
            caller_app=args.caller_app,
            caller_window=args.caller_window,
            caller_pane=args.caller_pane,
            caller_tab=args.caller_tab,
            caller_tty=args.caller_tty,
            caller_input_xy=args.caller_input_xy,
            caller_send_key=args.caller_send_key,
            min_idle_seconds=args.min_idle,
            idle_timeout_seconds=args.idle_timeout,
            stall_timeout=args.stall_timeout,
            group_id=args.group,
            group_size=args.group_size,
            depth=args.depth,
            no_flash=args.no_flash,
            title=args.title,
            conversation_id=args.conversation,
            reply_to=args.reply_to,
            new_conversation=args.new_conversation,
            topic=args.topic,
            return_via=args.return_via,
        )
    if args.action == "confirm":
        return bus.confirm(args.task, caller_spec=args.caller, no_launch=args.no_launch)
    if args.action == "status":
        return bus.status_of(args.task)
    if args.action == "group-status":
        return bus.group_status(args.group)
    if args.action == "result":
        return bus.result_of(args.task, caller_spec=args.caller, wait_seconds=args.wait_seconds)
    if args.action == "wake-retry":
        return bus.wake_retry(args.task, caller_spec=args.caller)
    if args.action == "cancel":
        return bus.cancel_task(args.task, caller_spec=args.caller)
    if args.action == "archive":
        return bus.archive_task(args.task)
    if args.action == "unarchive":
        return bus.unarchive_task(args.task)
    if args.action == "list":
        return bus.list_tasks(limit=args.limit)
    if args.action == "agents":
        return {
            **capabilities.inventory(),
            "runtime": runtime_info.inspect_runtime_health(include_gui=True),
        }
    if args.action == "config":
        if args.cfg_action == "agy-sidecar":
            return _manage_agy_sidecar(args)
        if args.cfg_action == "show":
            return cfg_mod.load_config()
        if args.cfg_action == "set":
            return cfg_mod.set_agent_profile(args.agent, mode=args.mode, app_name=args.app, terminal_name=args.terminal, acp_cmd=_normalize_cmd_tokens(args.acp_cmd))
        if args.cfg_action == "set-wake":
            return cfg_mod.set_wake_mode(args.agent, args.mode)
        if args.cfg_action == "set-app":
            return cfg_mod.set_agent_app(args.agent, args.app)
        if args.cfg_action == "set-terminal":
            return cfg_mod.set_agent_terminal(args.agent, args.terminal)
        if args.cfg_action == "set-lang":
            return cfg_mod.set_language(args.language)
        if args.cfg_action == "set-acp":
            return cfg_mod.set_acp_command(args.agent, _normalize_cmd_tokens(args.cmd) or [])
        if args.cfg_action == "disable":
            if args.confirm_legacy is not None:
                if not args.remove_mcp:
                    raise ValueError("confirm_legacy_requires_remove_mcp")
                if not integrate.LEGACY_CONFIRM_TOKEN_RE.fullmatch(args.confirm_legacy.strip()):
                    raise ValueError("invalid_legacy_confirm_token")
            cfg_out = cfg_mod.set_agent_disabled(args.agent, True)
            out_d: dict[str, Any] = {"config": cfg_out, "agent": args.agent, "disabled": True, "mcpAction": "kept_routing_only"}
            if args.remove_mcp:
                rem_out = integrate.remove(
                    host=args.agent,
                    mcp_only=True,
                    confirm_legacy_token=(args.confirm_legacy.strip() if args.confirm_legacy else None),
                )
                out_d["mcpAction"] = "remove_mcp_only"
                out_d["integration"] = rem_out
            return out_d
        if args.cfg_action == "enable":
            cfg_out = cfg_mod.set_agent_disabled(args.agent, False)
            out_e: dict[str, Any] = {"config": cfg_out, "agent": args.agent, "disabled": False, "mcpAction": "routing_only"}
            if args.apply_mcp:
                app_out = integrate.apply(host=args.agent, mcp_only=True)
                out_e["mcpAction"] = "apply_mcp_only"
                out_e["integration"] = app_out
            return out_e
        if args.cfg_action == "reset":
            return cfg_mod.reset_config()
    if args.action == "setup":
        return _handle_setup(doctor=args.doctor, mcp_snippet=args.mcp_snippet)
    if args.action == "integrate":
        if args.force_skill or args.skill_only or args.with_skill or args.include_skill:
            raise ValueError("deprecated_skill_option_unsupported")
        if args.int_action == "apply":
            return integrate.apply(
                host=args.host,
                mcp_only=args.mcp_only,
                force_skill=False,
                force_mcp=args.force_mcp,
                reenable=args.reenable,
                force_uninstalled=args.force_uninstalled,
            )
        if args.int_action == "remove":
            return integrate.remove(
                host=args.host,
                mcp_only=args.mcp_only,
                confirm_legacy_token=args.confirm_legacy,
            )
        if args.int_action == "preview-legacy":
            return integrate.preview_legacy_mcp_removal(host=args.host)
        if args.int_action == "preview-remove":
            return integrate.preview_remove(host=args.host)
        if args.int_action == "restore":
            return integrate.restore_backup(host=args.host)
        return integrate.status(host=args.host)
    if args.action == "prune":
        return bus.prune_old_records(
            retention_days=args.days,
            max_dispatches=args.max_count,
            dry_run=args.dry_run,
            all_completed=args.all_completed,
            archived_only=args.archived_only,
        )
    if args.action == "bind-session":
        ag, sess = protocol.parse_endpoint(args.target, set(bound_session.BOUND_PROTOCOLS))
        return bound_session.bind_session(
            agent=ag,
            session=sess,
            server_url=args.server_url,
            project_id=args.project,
            directory=args.directory,
            server_instance_id=args.instance,
            workspace=args.workspace,
            host=args.host,
            tty=args.tty,
            pane=args.pane,
            window=args.window,
            owner_pid=args.owner_pid,
            verify_live=not args.no_verify_live,
        )
    if args.action == "unbind-session":
        ag, sess = protocol.parse_endpoint(args.target, set(bound_session.BOUND_PROTOCOLS))
        return bound_session.unbind_session(ag, sess)
    if args.action == "bound-sessions":
        return {"bindings": bound_session.list_bindings(include_revoked=args.include_revoked)}
    if args.action == "bound-recheck":
        ag, sess = protocol.parse_endpoint(args.target, set(bound_session.BOUND_PROTOCOLS))
        body_text = args.text if args.text is not None else sys.stdin.read()
        return bound_session.recheck_bound_delivery(
            agent=ag,
            session=sess,
            request_id=args.request,
            message=body_text.strip(),
        )
    if args.action == "retract-residue":
        para_lens = [int(x.strip()) for x in args.paragraph_lengths.split(",") if x.strip() != ""]
        pobj = json.loads(Path(args.payload_json).read_text(encoding="utf-8"))
        if not isinstance(pobj, dict) or not isinstance(pobj.get("text"), str):
            raise ValueError("invalid_payload_json")
        return bus.retract_verified_residue(
            args.receipt,
            conversation_id=args.conversation,
            expected_message_id=args.message_id,
            target_spec=args.target,
            payload_text=pobj["text"],
            expected_full_sha256=args.full_sha256,
            expected_residue_sha256=args.residue_sha256,
            expected_residue_len=args.residue_len,
            expected_top_sha256=args.top_sha256,
            expected_paragraph_lengths=para_lens,
            max_receipt_age_seconds=args.max_age,
            claim_token=args.claim_token,
            app_name=args.app,
            window_title=args.window,
            dry_run=args.dry_run,
        )
    if args.action == "audit-receipts":
        return receipt_audit.audit_records(
            conversation_id=args.conversation,
            record_ids=args.record_ids,
            only_unconfirmed=args.only_unconfirmed,
        )
    raise ValueError("unknown_action")


def _handle_setup(doctor: bool = False, mcp_snippet: bool = False) -> Any:
    if mcp_snippet:
        return {
            "mcpServers": {
                "agent-synapse": {
                    "command": "synapse",
                    "args": ["mcp"],
                }
            }
        }
    cfg = cfg_mod.load_config()
    runtimes = acp_client.detect_protocol_runtimes(cfg)
    gui_bin = adapters.find_gui_bin()
    gui_perms: dict[str, Any] = {"installed": bool(gui_bin), "ready": False}
    if gui_bin:
        try:
            r = subprocess.run([gui_bin, "check-permissions"], capture_output=True, text=True, timeout=5)
            if r.stdout.strip().startswith("{"):
                parsed = json.loads(r.stdout)
                gui_perms.update(parsed)
        except Exception:
            pass
    report = {
        "configPath": str(cfg_mod.config_path()),
        "config": cfg,
        "protocolRuntimes": runtimes,
        "desktopBridge": gui_perms,
        "recovery": bus.diagnose_recovery(),
        "runtime": runtime_info.inspect_runtime_health(include_gui=True),
        "headlessManagement": {
            "cli": f"synapse config set --agent <{'|'.join(_CONFIG_TARGETS)}> --mode <cli|app|tui|acp|notify> [--app <AppName>]",
            "mcp": "Call MCP tool `synapse_config` (action='set-wake' / 'set-app' / 'set-acp')",
            "interactive": "synapse setup",
        },
    }
    if doctor or not sys.stdin.isatty():
        return report

    print("=== Agent Synapse 无界面终端配置向导 ===")
    print(f"配置文件：{cfg_mod.config_path()}（与菜单栏/控制台 App 与 MCP 实时共享）\n")
    for agent in cfg_mod.BUILTIN_AGENT_WAKE_MODES.keys():
        cur_mode = cfg["agentWakeModes"].get(agent, "app")
        cur_app = cfg["agentApps"].get(agent, "")
        modes = ["app"]
        if agent in cfg_mod.TUI_CAPABLE_AGENTS:
            modes.append("tui")
        if agent in cfg_mod.CLI_CONFIGURABLE_AGENTS:
            modes.append("cli")
        choices = " / ".join([*modes, "acp", "notify"])
        raw = input(f"[{agent}] 当前={cur_mode} (App={cur_app}) | 输入新模式 ({choices})，回车保持不变: ").strip().lower()
        if raw:
            cfg = cfg_mod.set_agent_profile(agent, mode=raw)
        if cfg["agentWakeModes"].get(agent) == "app":
            app_in = input(f"  [{agent}] 目标桌面 App 名称 (当前={cur_app}，回车保持不变): ").strip()
            if app_in:
                cfg = cfg_mod.set_agent_app(agent, app_in)
    print("\n✓ 已保存配置：")
    return cfg


if __name__ == "__main__":
    os.umask(0o077)
    try:
        out = main()
        if out is not None:
            print(json.dumps(out, ensure_ascii=False, indent=2))
    except Exception as error:
        reason = str(error) if isinstance(error, (ValueError, RuntimeError, PermissionError)) else ""
        err_code = reason if re.fullmatch("[a-z0-9_]+", reason) else type(error).__name__
        if reason.startswith("route_policy_blocked:"):
            err_code = mcp_server._safe_tool_error(error)
        err_payload: dict[str, Any] = {"error": err_code}
        if err_code == "deprecated_skill_option_unsupported":
            err_payload["deprecated"] = True
            err_payload["message"] = (
                "Skill bridging options (--force-skill / --skill-only / --with-skill / --include-skill) "
                "are deprecated and unsupported; Agent Synapse bridges MCP only without touching Skill files."
            )
        print(json.dumps(err_payload, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)
