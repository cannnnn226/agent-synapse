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
    "gemini": "cli",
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

CLI_CAPABLE_AGENTS = {"codex", "agy", "claude", "opencode", "gemini", "cursor"}
TUI_CAPABLE_AGENTS = {"codex", "claude", "opencode", "gemini"}


def home_root() -> Path:
    return Path(os.environ.get("SYNAPSE_HOME") or Path.home() / ".agent-synapse").expanduser().resolve()


def config_path() -> Path:
    return home_root() / "config.json"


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


def load_config() -> dict[str, Any]:
    cfg = default_config()
    path = config_path()
    if not path.is_file():
        return cfg
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return cfg
    except Exception:
        return cfg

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
            if isinstance(k, str) and isinstance(v, list) and v and all(isinstance(x, str) and x for x in v):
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


def save_config(cfg: dict[str, Any]) -> dict[str, Any]:
    path = config_path()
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
                if norm_mode == "cli" and name not in CLI_CAPABLE_AGENTS:
                    cfg["agentWakeModes"][name] = "app"
                elif norm_mode == "tui" and name not in TUI_CAPABLE_AGENTS:
                    cfg["agentWakeModes"][name] = "app"
                else:
                    cfg["agentWakeModes"][name] = norm_mode
    else:
        if target not in BUILTIN_AGENT_WAKE_MODES and norm_mode != "acp":
            raise ValueError("unsupported_agent")
        if norm_mode == "cli" and target not in CLI_CAPABLE_AGENTS:
            raise ValueError("cli_unsupported_for_agent")
        if norm_mode == "tui" and target not in TUI_CAPABLE_AGENTS:
            raise ValueError("tui_unsupported_for_agent")
        cfg["agentWakeModes"][target] = BUILTIN_AGENT_WAKE_MODES.get(target, "app") if norm_mode == "auto" else norm_mode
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
    if not target or not cmd or not all(isinstance(x, str) and x.strip() for x in cmd):
        raise ValueError("invalid_acp_command")
    cfg = load_config()
    cfg.setdefault("acpCommands", {})[target] = list(cmd)
    return save_config(cfg)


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
        if caller_agent in CLI_CAPABLE_AGENTS:
            return "cli"
        # 不支持原生 CLI 的 Agent（如 zcode）安全降级为 app
        return "app"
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
