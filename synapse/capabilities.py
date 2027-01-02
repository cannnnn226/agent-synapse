"""CLI 与 MCP 共用的能力清单。只读配置与本机依赖，不向目标投递或探测会话。"""
from __future__ import annotations

from typing import Any

from . import acp_client, adapters, bound_session, config, terminal_bg


def inventory() -> dict[str, Any]:
    cfg = config.load_config()
    callers = adapters.REGISTRY.caller_agents()
    protocols = acp_client.detect_protocol_runtimes(cfg)
    terminals = terminal_bg.terminal_capabilities()
    hosts = {}
    for name in sorted(callers | protocols["agents"].keys()):
        adapter = adapters.REGISTRY.get(name) if name in adapters.REGISTRY.names() else None
        bound = name in bound_session.BOUND_PROTOCOLS or bool(adapter and adapter.requires_binding)
        backend = bound_session.BOUND_PROTOCOLS.get(name) or (adapter.receipt_backend if adapter else None)
        pane = name in config.TUI_CAPABLE_AGENTS and not bound
        policy = config.evaluate_route_policy(name, entry_kind="prepare", cfg=cfg)
        mode = policy["effectiveMode"]
        # 绑定服务不经过终端，不能拿外层宿主的可写性判断 HTTP 投递。
        driver = terminal_bg.normalize_terminal_driver(policy["effectiveApp"]) if pane and mode == "tui" else None
        reason = policy["blockedReason"]
        if not reason:
            if mode == "notify":
                reason = "notify_only"
            elif mode == "cli" and name not in config.CLI_CAPABLE_AGENTS:
                reason = "cli_session_binding_unsupported"
            elif mode in ("cli", "codex_queue") and not adapters.find_wake_cli(name):
                reason = f"missing_{name}"
            elif mode == "acp" and not bound:
                reason = "acp_session_binding_unsupported"
            elif not backend:
                reason = "unsupported_authoritative_store"
            elif driver:
                reason = terminals[driver]["blockedReason"] if driver in terminals else "terminal_bg_unsupported_host"
        hosts[name] = {
            "enabled": policy["allowed"],
            "supportsPrepareCaller": name in callers,
            "supportsPrepareWatch": adapter is not None,
            "prepareBlockedReason": adapters.REGISTRY.prepare_blocked_reason(name, policy),
            "requiresBinding": bound,
            "receiptBackend": backend,
            "effectiveMode": mode,
            "supportsTerminalPane": pane,
            "terminalDriver": driver,
            "verifiedDeliveryBlockedReason": reason,
        }
    return {
        "adapters": adapters.REGISTRY.describe(cfg),
        "hostCapabilities": hosts,
        "terminalDrivers": terminals,
        "protocolRuntimes": protocols,
    }
