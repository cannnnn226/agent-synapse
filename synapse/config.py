"""用户可自选的默认回传唤醒配置（~/.agent-synapse/config.json，CLI 与菜单栏实时共享）。"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any, Optional

CANONICAL_MODES = ("auto", "acp", "app", "tui", "cli", "notify")
CANONICAL_LANGS = ("auto", "zh", "en")
MODE_ALIASES = {
    "auto": "auto",
    "acp": "acp",
    "app": "app",
    "desktop": "app",
    "tui": "tui",
    "terminal": "tui",
    "cli": "cli",
    "codex_queue": "cli",
    "notify": "notify",
}

BUILTIN_AGENT_WAKE_MODES = {
    "codex": "cli",
    "agy": "app",
    "zcode": "app",
    "claude": "cli",
    "opencode": "acp",
    "gemini": "notify",
    "cursor": "app",
    "windsurf": "app",
}

BUILTIN_AGENT_APPS = {
    "zcode": "ZCode",
    "agy": "Antigravity",
    "codex": "ChatGPT",
    "claude": "Claude",
    "cursor": "Grok Build",
    "windsurf": "Devin",
}

BUILTIN_AGENT_TERMINALS = {
    "codex": "Terminal",
    "claude": "Terminal",
    "opencode": "Terminal",
    "gemini": "Terminal",
}

# 原会话唤醒需要可靠的会话绑定。Gemini 和 OpenCode 的原生 CLI 只用于新协议任务。
CLI_CAPABLE_AGENTS = {"codex", "agy", "claude"}
CLI_CONFIGURABLE_AGENTS = CLI_CAPABLE_AGENTS | {"gemini", "opencode"}
TUI_CAPABLE_AGENTS = {"codex", "claude", "opencode", "gemini"}


def home_root() -> Path:
    return Path(os.environ.get("SYNAPSE_HOME") or Path.home() / ".agent-synapse").expanduser().resolve()


def home_root_for_user_home(home: Optional[Path] = None) -> Path:
    if home is None:
        return home_root()
    resolved_home = home.expanduser().resolve()
    env_syn = os.environ.get("SYNAPSE_HOME")
    if env_syn:
        resolved_syn = Path(env_syn).expanduser().resolve()
        try:
            resolved_syn.relative_to(resolved_home)
            return resolved_syn
        except ValueError:
            pass
    return resolved_home / ".agent-synapse"


def config_path(home: Optional[Path] = None) -> Path:
    return home_root_for_user_home(home) / "config.json"


def normalize_mode(mode: str) -> str:
    key = (mode or "").strip().lower()
    if key not in MODE_ALIASES:
        raise ValueError("invalid_wake_mode")
    return MODE_ALIASES[key]


def default_config() -> dict[str, Any]:
    return {
        "language": "auto",
        "defaultWakeMode": "auto",
        "agentWakeModes": dict(BUILTIN_AGENT_WAKE_MODES),
        "agentApps": dict(BUILTIN_AGENT_APPS),
        "agentTerminals": dict(BUILTIN_AGENT_TERMINALS),
        "acpCommands": {},
        "disabledAgents": [],
        "minIdleSeconds": 2.0,
        "idleTimeoutSeconds": 12.0,
        "retentionDays": 14,
        "maxDispatches": 200,
    }


def load_config(home: Optional[Path] = None) -> dict[str, Any]:
    path = config_path(home)
    if not path.is_file():
        return default_config()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return default_config()
    except Exception:
        return default_config()
    return normalize_config(raw)


def _valid_acp_command(cmd: Any) -> bool:
    return isinstance(cmd, list) and bool(cmd) and all(isinstance(x, str) and x.strip() for x in cmd)


def normalize_config(raw: dict[str, Any]) -> dict[str, Any]:
    """将已读取的单份配置转换为统一路由策略所需的格式。"""
    cfg = default_config()

    if isinstance(raw.get("language"), str):
        lang = raw["language"].strip().lower()
        if lang in CANONICAL_LANGS:
            cfg["language"] = lang
    if isinstance(raw.get("defaultWakeMode"), str):
        try:
            cfg["defaultWakeMode"] = normalize_mode(raw["defaultWakeMode"])
        except ValueError:
            pass
    if isinstance(raw.get("agentWakeModes"), dict):
        for k, v in raw["agentWakeModes"].items():
            if isinstance(k, str) and isinstance(v, str):
                try:
                    cfg["agentWakeModes"][k.lower()] = normalize_mode(v)
                except ValueError:
                    pass
    if isinstance(raw.get("agentApps"), dict):
        for k, v in raw["agentApps"].items():
            if isinstance(k, str) and isinstance(v, str) and v.strip():
                cfg["agentApps"][k.lower()] = v.strip()
    if isinstance(raw.get("agentTerminals"), dict):
        for k, v in raw["agentTerminals"].items():
            if isinstance(k, str) and isinstance(v, str) and v.strip():
                cfg["agentTerminals"][k.lower()] = v.strip()
    if isinstance(raw.get("acpCommands"), dict):
        for k, v in raw["acpCommands"].items():
            if isinstance(k, str) and k.strip() and _valid_acp_command(v):
                cfg["acpCommands"][k.lower()] = list(v)
    if isinstance(raw.get("disabledAgents"), list):
        cfg["disabledAgents"] = sorted({str(x).strip().lower() for x in raw["disabledAgents"] if isinstance(x, str) and x.strip()})
    for num_key in ("minIdleSeconds", "idleTimeoutSeconds"):
        if isinstance(raw.get(num_key), (int, float)) and raw[num_key] >= 0:
            cfg[num_key] = float(raw[num_key])
    if isinstance(raw.get("retentionDays"), (int, float)) and raw["retentionDays"] >= 1:
        cfg["retentionDays"] = int(raw["retentionDays"])
    if isinstance(raw.get("maxDispatches"), (int, float)) and raw["maxDispatches"] >= 10:
        cfg["maxDispatches"] = int(raw["maxDispatches"])
    return cfg


def save_config(cfg: dict[str, Any], home: Optional[Path] = None) -> dict[str, Any]:
    path = config_path(home)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    data = (json.dumps(cfg, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
        try:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
    return cfg


def set_wake_mode(agent: str, mode: str) -> dict[str, Any]:
    norm_mode = normalize_mode(mode)
    target = agent.strip().lower()
    cfg = load_config()
    if target == "all":
        cfg["defaultWakeMode"] = norm_mode
        if norm_mode == "auto":
            cfg["agentWakeModes"] = dict(BUILTIN_AGENT_WAKE_MODES)
        else:
            for name in list(cfg["agentWakeModes"].keys()):
                if norm_mode == "cli" and name not in CLI_CONFIGURABLE_AGENTS:
                    cfg["agentWakeModes"][name] = "app"
                elif norm_mode == "tui" and name not in TUI_CAPABLE_AGENTS:
                    cfg["agentWakeModes"][name] = "app"
                else:
                    cfg["agentWakeModes"][name] = norm_mode
    elif target not in BUILTIN_AGENT_WAKE_MODES:
        if norm_mode != "acp" and not (target in cfg["acpCommands"] and norm_mode in ("auto", "notify")):
            raise ValueError("unsupported_agent")
        if norm_mode == "auto":
            cfg["agentWakeModes"].pop(target, None)
        else:
            cfg["agentWakeModes"][target] = norm_mode
    else:
        if norm_mode == "cli" and target not in CLI_CONFIGURABLE_AGENTS:
            raise ValueError("cli_unsupported_for_agent")
        if norm_mode == "tui" and target not in TUI_CAPABLE_AGENTS:
            raise ValueError("tui_unsupported_for_agent")
        cfg["agentWakeModes"][target] = BUILTIN_AGENT_WAKE_MODES[target] if norm_mode == "auto" else norm_mode
    return save_config(cfg)


def set_agent_profile(
    agent: str,
    mode: Optional[str] = None,
    app_name: Optional[str] = None,
    terminal_name: Optional[str] = None,
    acp_cmd: Optional[list[str]] = None,
) -> dict[str, Any]:
    """统一配置单个 Agent 在本机的使用方式（发/收统一，无界面场景一条命令搞定）。"""
    cfg = load_config()
    if mode is not None:
        cfg = set_wake_mode(agent, mode)
    if app_name is not None and agent.strip().lower() != "all":
        cfg = set_agent_app(agent, app_name)
    if terminal_name is not None and agent.strip().lower() != "all":
        cfg = set_agent_terminal(agent, terminal_name)
    if acp_cmd is not None and agent.strip().lower() != "all":
        cfg = set_acp_command(agent, acp_cmd)
    return cfg


def set_agent_app(agent: str, app_name: str) -> dict[str, Any]:
    target = agent.strip().lower()
    clean = app_name.strip()
    if target not in BUILTIN_AGENT_APPS or not clean:
        raise ValueError("invalid_agent_app")
    cfg = load_config()
    cfg["agentApps"][target] = clean
    return save_config(cfg)


def set_agent_terminal(agent: str, terminal_name: str) -> dict[str, Any]:
    target = agent.strip().lower()
    clean = terminal_name.strip()
    if target not in TUI_CAPABLE_AGENTS or not clean:
        raise ValueError("invalid_agent_terminal")
    cfg = load_config()
    cfg.setdefault("agentTerminals", {})[target] = clean
    return save_config(cfg)


def set_language(lang: str) -> dict[str, Any]:
    norm = (lang or "").strip().lower()
    if norm not in CANONICAL_LANGS:
        raise ValueError("invalid_language")
    cfg = load_config()
    cfg["language"] = norm
    return save_config(cfg)


def set_acp_command(agent: str, cmd: list[str]) -> dict[str, Any]:
    target = agent.strip().lower()
    if not target or not _valid_acp_command(cmd):
        raise ValueError("invalid_acp_command")
    cfg = load_config()
    cfg.setdefault("acpCommands", {})[target] = list(cmd)
    return save_config(cfg)


def set_agent_disabled(agent: str, disabled: bool, home: Optional[Path] = None) -> dict[str, Any]:
    target = (agent or "").strip().lower()
    if target == "all":
        raise ValueError("cannot_disable_all_agents")
    if target not in BUILTIN_AGENT_WAKE_MODES:
        raise ValueError("unsupported_agent")
    cfg = load_config(home=home)
    cur = {str(x).strip().lower() for x in (cfg.get("disabledAgents") or []) if isinstance(x, str) and x.strip()}
    if disabled:
        remaining = set(BUILTIN_AGENT_WAKE_MODES.keys()) - (cur | {target})
        if not remaining:
            raise ValueError("cannot_disable_all_agents")
        cur.add(target)
    else:
        cur.discard(target)
    cfg["disabledAgents"] = sorted(cur)
    return save_config(cfg, home=home)


def reset_config() -> dict[str, Any]:
    return save_config(default_config())


def effective_wake_mode(caller_agent: str, requested_mode: str = "auto",
                        caller_app: Optional[str] = None,
                        cfg: Optional[dict[str, Any]] = None) -> str:
    """按优先级解析实际执行渠道：单次显式参数 > per-agent 配置 > 全局配置 > 内置默认。

    返回值：'app' | 'codex_queue' | 'cli' | 'notify'
    """
    norm_req = normalize_mode(requested_mode)
    config = cfg if cfg is not None else load_config()

    if norm_req != "auto":
        chosen = norm_req
    else:
        per_agent = config.get("agentWakeModes", {}).get(caller_agent)
        if per_agent and per_agent != "auto":
            chosen = normalize_mode(per_agent)
        elif config.get("defaultWakeMode", "auto") != "auto":
            chosen = normalize_mode(config["defaultWakeMode"])
        else:
            chosen = BUILTIN_AGENT_WAKE_MODES.get(caller_agent, "notify")
        # 若显式传了 caller_app 且未单独覆盖过 claude，优先尊重可见终端窗口
        if caller_agent == "claude" and caller_app and chosen == "cli" and per_agent == BUILTIN_AGENT_WAKE_MODES["claude"]:
            chosen = "app"

    if chosen == "acp":
        return "acp"
    if chosen == "tui":
        return "tui" if caller_agent in TUI_CAPABLE_AGENTS else "app"
    if chosen == "cli":
        if caller_agent == "codex":
            return "codex_queue"
        if caller_agent in CLI_CONFIGURABLE_AGENTS:
            return "cli"
        # 显式指定 --mode cli 时保留 cli 以便适配层明确拒绝（绝不静默降级到桌面或新开会话）；仅 auto 继承全局默认时安全回退
        if norm_req == "cli":
            return "cli"
        return "app" if caller_agent in BUILTIN_AGENT_APPS else "notify"
    return chosen


def effective_app_name(caller_agent: str, explicit_app: Optional[str] = None,
                       cfg: Optional[dict[str, Any]] = None) -> str:
    if explicit_app and explicit_app.strip():
        return explicit_app.strip()
    config = cfg if cfg is not None else load_config()
    return config.get("agentApps", {}).get(caller_agent) or BUILTIN_AGENT_APPS.get(caller_agent, "")


def effective_terminal_name(caller_agent: str, explicit_terminal: Optional[str] = None,
                            cfg: Optional[dict[str, Any]] = None) -> str:
    if explicit_terminal and explicit_terminal.strip():
        return explicit_terminal.strip()
    config = cfg if cfg is not None else load_config()
    return config.get("agentTerminals", {}).get(caller_agent) or BUILTIN_AGENT_TERMINALS.get(caller_agent, "Terminal")


def is_explicit_config_present() -> bool:
    """用户是否已显式持久化 config.json（或环境显式要求强制策略）。"""
    if os.environ.get("SYNAPSE_ENFORCE_ROUTE_POLICY") == "1":
        return True
    try:
        return bool(config_path().read_text(encoding="utf-8").strip())
    except OSError:
        return False


def user_configured_mode(agent: str, cfg: Optional[dict[str, Any]] = None) -> str:
    """返回用户在 config.json 中为该 Agent 指定的规范模式（app|tui|cli|acp|notify）。"""
    ag = (agent or "").strip().lower()
    config = cfg if cfg is not None else load_config()
    per_agent = config.get("agentWakeModes", {}).get(ag)
    if per_agent and per_agent != "auto":
        return normalize_mode(per_agent)
    default_mode = config.get("defaultWakeMode", "auto")
    if default_mode and default_mode != "auto":
        return normalize_mode(default_mode)
    # 独立命名的服务没有内置方式。只在未指定单项或全局策略时从有效命令推断 ACP。
    commands = config.get("acpCommands")
    if ag not in BUILTIN_AGENT_WAKE_MODES and isinstance(commands, dict) and _valid_acp_command(commands.get(ag)):
        return "acp"
    return BUILTIN_AGENT_WAKE_MODES.get(ag, "notify")


def evaluate_route_policy(
    agent: str,
    *,
    requested_mode: str = "auto",
    requested_app: Optional[str] = None,
    requested_transport: Optional[str] = None,
    entry_kind: str = "send",
    cfg: Optional[dict[str, Any]] = None,
    enforce: Optional[bool] = None,
) -> dict[str, Any]:
    """统一全局路由约束门禁：所有 CLI/MCP/App/worker/组/重试/恢复入口在任何副作用前共用此检查。

    - 发起 Agent 传入的参数不能覆盖用户在 config.json 中的显式配置。
    - 禁用 Agent（disabledAgents）在任何情况下均直接拒绝。
    - 当 config.json 存在（或 enforce=True）时，严格校验模式、协议传输、绑定 App/终端与协议专属入口；
      发生冲突一律返回 allowed=False 与明确阻断原因，绝不静默改道、降级或启动进程。
    """
    ag = (agent or "").strip().lower()
    config = cfg if cfg is not None else load_config()
    enforced = is_explicit_config_present() if enforce is None else bool(enforce)
    if config.get("_enforcePolicy") is True:
        enforced = True

    synthetic_caller = ag in ("cli", "mcp")
    disabled = set(config.get("disabledAgents") or [])
    configured_mode = "notify" if synthetic_caller else user_configured_mode(ag, config)
    configured_app = "" if synthetic_caller else (config.get("agentApps", {}).get(ag) or BUILTIN_AGENT_APPS.get(ag, ""))
    configured_term = "" if synthetic_caller else (config.get("agentTerminals", {}).get(ag) or BUILTIN_AGENT_TERMINALS.get(ag, ""))

    norm_req_mode = normalize_mode(requested_mode or "auto")
    req_app = (requested_app or "").strip()
    req_trans = (requested_transport or "").strip().lower()

    def _result(allowed: bool, eff_mode: str, eff_app: str, reason: str = "") -> dict[str, Any]:
        return {
            "allowed": allowed,
            "enforced": enforced,
            "entryKind": entry_kind,
            "agent": ag,
            "configuredMode": configured_mode,
            "requestedMode": norm_req_mode,
            "requestedTransport": req_trans,
            "effectiveMode": eff_mode,
            "configuredApp": configured_term if eff_mode == "tui" else configured_app,
            "requestedApp": req_app,
            "effectiveApp": eff_app,
            "blockedReason": reason,
        }

    if ag in disabled:
        return _result(False, configured_mode, "", "route_policy_blocked:agent_disabled")

    if synthetic_caller:
        eff_m = effective_wake_mode(ag, norm_req_mode, req_app or None, cfg=config)
        return _result(True, eff_m, req_app)

    # 协议专属入口（synapse run / synapse_run / run_protocol_worker）校验目标 Agent 配置
    if entry_kind == "protocol_run":
        if enforced:
            if configured_mode not in ("cli", "acp"):
                return _result(
                    False,
                    configured_mode,
                    configured_app,
                    f"route_policy_blocked:protocol_run_disallowed_for_mode:{configured_mode}",
                )
            if req_trans and req_trans != "auto":
                norm_t = "acp" if req_trans in ("acp", "acpx") else req_trans
                if norm_t != configured_mode:
                    return _result(
                        False,
                        configured_mode,
                        "",
                        f"route_policy_blocked:transport_conflict:configured={configured_mode},requested={req_trans}",
                    )
        eff_t = configured_mode if (enforced and (not req_trans or req_trans == "auto")) else (req_trans or configured_mode)
        return _result(True, eff_t, "")

    # 常规派单 / 回传 / 唤醒 / 重试 / 恢复入口
    if enforced:
        if norm_req_mode != "auto" and norm_req_mode != configured_mode:
            return _result(
                False,
                configured_mode,
                configured_term if configured_mode == "tui" else configured_app,
                f"route_policy_blocked:mode_conflict:configured={configured_mode},requested={norm_req_mode}",
            )
        eff_mode = effective_wake_mode(ag, configured_mode, None, cfg=config)
        if eff_mode == "app":
            if req_app and configured_app and req_app.lower() != configured_app.lower():
                return _result(
                    False,
                    eff_mode,
                    configured_app,
                    f"route_policy_blocked:app_conflict:configured={configured_app},requested={req_app}",
                )
            return _result(True, eff_mode, configured_app or req_app)
        if eff_mode == "tui":
            if req_app and configured_term and req_app.lower() != configured_term.lower():
                return _result(
                    False,
                    eff_mode,
                    configured_term,
                    f"route_policy_blocked:terminal_conflict:configured={configured_term},requested={req_app}",
                )
            return _result(True, eff_mode, configured_term or req_app)
        return _result(True, eff_mode, "")

    # 未落盘 config.json 时保留测试灵活性，但仍不允许 auto 静默改道
    eff_mode = effective_wake_mode(ag, norm_req_mode, req_app or None, cfg=config)
    eff_app = (
        effective_terminal_name(ag, req_app or None, cfg=config)
        if eff_mode == "tui"
        else effective_app_name(ag, req_app or None, cfg=config)
    )
    return _result(True, eff_mode, eff_app)
