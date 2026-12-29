"""Agent Synapse 零门槛宿主一键接入器（MCP + 独立 Skill，免外部桥接、开箱即用）。

支持自动探测本机已安装的宿主（Antigravity / Codex / Claude Code / ZCode），
非破坏性合并写入 MCP 配置（保留原有字段与注释，改前自动 .synapse-bak 备份）并安装独立 Skill。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any, Optional

from . import acp_client

TOML_BEGIN = "# --- agent-synapse (managed by synapse integrate) ---"
TOML_END = "# --- end agent-synapse ---"
SKILL_DIR_NAME = "agent-synapse"
LEGACY_BRIDGE_SKILL = "agent-orchestrator"


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _bundled_skill_path() -> Path:
    return _repo_root() / "skill" / "SKILL.md"


def _synapse_command() -> str:
    home_bin = Path.home() / ".local/bin/synapse"
    if home_bin.exists():
        return str(home_bin)
    found = shutil.which("synapse")
    if found:
        return found
    return str(_repo_root() / "bin/synapse")


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        bak = path.with_name(path.name + ".synapse-bak")
        if not bak.exists():
            try:
                shutil.copy2(path, bak)
            except OSError:
                pass
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as tmp:
        tmp_path = Path(tmp.name)
        try:
            tmp.write(text)
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(tmp_path, path)
        finally:
            tmp_path.unlink(missing_ok=True)


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"invalid_json_object:{path}")
    return raw


def _host_specs(home: Optional[Path] = None) -> list[dict[str, Any]]:
    h = (home or Path.home()).expanduser().resolve()
    return [
        {
            "id": "agy",
            "title": "Antigravity",
            "detectPaths": [h / ".gemini/config", Path("/Applications/Antigravity.app")],
            "mcpType": "json_mcpServers",
            "mcpFile": h / ".gemini/config/mcp_config.json",
            "skillsDir": h / ".gemini/config/skills",
        },
        {
            "id": "codex",
            "title": "Codex",
            "detectPaths": [h / ".codex", Path("/Applications/ChatGPT.app")],
            "mcpType": "codex_toml",
            "mcpFile": h / ".codex/config.toml",
            "skillsDir": h / ".codex/skills",
        },
        {
            "id": "claude",
            "title": "Claude Code",
            "detectPaths": [h / ".claude", h / ".claude.json", Path("/Applications/Claude.app")],
            "mcpType": "json_mcpServers",
            "mcpFile": h / ".claude.json",
            "skillsDir": h / ".claude/skills",
        },
        {
            "id": "zcode",
            "title": "ZCode",
            "detectPaths": [h / ".zcode", Path("/Applications/ZCode.app")],
            "mcpType": "zcode_json",
            "mcpFile": h / ".zcode/cli/config.json",
            "skillsDir": h / ".zcode/skills",
        },
        {
            "id": "opencode",
            "title": "OpenCode",
            "detectPaths": [h / ".config/opencode"],
            "cliBinary": "opencode",
            "mcpType": "opencode_json",
            "mcpFile": h / ".config/opencode/opencode.json",
            "skillsDir": h / ".config/opencode/skills",
        },
        {
            "id": "gemini",
            "title": "Gemini CLI",
            "detectPaths": [h / ".gemini/settings.json"],
            "cliBinary": "gemini",
            "mcpType": "json_mcpServers",
            "mcpFile": h / ".gemini/settings.json",
            "skillsDir": h / ".gemini/skills",
        },
        {
            "id": "cursor",
            "title": "Cursor",
            "detectPaths": [h / ".cursor", Path("/Applications/Cursor.app"), Path("/Applications/Grok Build.app")],
            "mcpType": "json_mcpServers",
            "mcpFile": h / ".cursor/mcp.json",
            "skillsDir": h / ".cursor/skills",
        },
        {
            "id": "windsurf",
            "title": "Windsurf",
            "detectPaths": [h / ".codeium/windsurf", Path("/Applications/Windsurf.app"), Path("/Applications/Devin.app")],
            "mcpType": "json_mcpServers",
            "mcpFile": h / ".codeium/windsurf/mcp_config.json",
            "skillsDir": h / ".codeium/windsurf/skills",
        },
    ]


def _is_host_installed(spec: dict[str, Any], home: Optional[Path] = None) -> bool:
    # 单元测试传入自定义 home 时，不误判宿主 /Applications 或全局 PATH
    only_home = home is not None
    for p in spec["detectPaths"]:
        if only_home and str(p).startswith("/Applications/"):
            continue
        if p.exists():
            return True
    if not only_home and spec.get("cliBinary"):
        if acp_client.which_agent(str(spec["cliBinary"])):
            return True
    return False


def _has_mcp(spec: dict[str, Any]) -> bool:
    mcp_file: Path = spec["mcpFile"]
    if not mcp_file.is_file():
        return False
    mtype = spec["mcpType"]
    try:
        if mtype == "json_mcpServers":
            data = _read_json_dict(mcp_file)
            servers = data.get("mcpServers")
            return isinstance(servers, dict) and "agent-synapse" in servers
        if mtype == "zcode_json":
            data = _read_json_dict(mcp_file)
            servers = (data.get("mcp") or {}).get("servers")
            return isinstance(servers, dict) and "agent-synapse" in servers
        if mtype == "opencode_json":
            data = _read_json_dict(mcp_file)
            servers = data.get("mcp")
            return isinstance(servers, dict) and "agent-synapse" in servers
        if mtype == "codex_toml":
            text = mcp_file.read_text(encoding="utf-8")
            return bool(re.search(r"(?m)^\s*\[mcp_servers\.(?:\"agent-synapse\"|agent-synapse)\]\s*$", text))
    except Exception:
        return False
    return False


def _skill_status(spec: dict[str, Any]) -> tuple[bool, Optional[str]]:
    sdir: Path = spec["skillsDir"]
    own = sdir / SKILL_DIR_NAME / "SKILL.md"
    if own.is_file():
        return True, "agent-synapse"
    legacy = sdir / LEGACY_BRIDGE_SKILL / "SKILL.md"
    if legacy.is_file():
        try:
            content = legacy.read_text(encoding="utf-8")
            if "Agent Synapse" in content or "agent-synapse" in content:
                return True, LEGACY_BRIDGE_SKILL
        except OSError:
            pass
    return False, None


def status(home: Optional[Path] = None, host: str = "all") -> dict[str, Any]:
    target = (host or "all").strip().lower()
    hosts: list[dict[str, Any]] = []
    for spec in _host_specs(home):
        if target != "all" and spec["id"] != target:
            continue
        installed = _is_host_installed(spec, home=home)
        mcp_ok = _has_mcp(spec) if installed else False
        skill_ok, skill_name = _skill_status(spec) if installed else (False, None)
        hosts.append({
            "id": spec["id"],
            "title": spec["title"],
            "installed": installed,
            "mcpConfigured": mcp_ok,
            "skillConfigured": skill_ok,
            "skillName": skill_name,
            "mcpFile": str(spec["mcpFile"]),
            "skillsDir": str(spec["skillsDir"]),
            "ready": bool(installed and mcp_ok and skill_ok),
        })
    installed_hosts = [h for h in hosts if h["installed"]]
    return {
        "synapseCommand": _synapse_command(),
        "bundledSkill": str(_bundled_skill_path()),
        "hostFilter": target,
        "installedCount": len(installed_hosts),
        "readyCount": sum(1 for h in installed_hosts if h["ready"]),
        "hosts": hosts,
    }


def _mcp_server_entry(command: str) -> dict[str, Any]:
    return {
        "command": command,
        "args": ["mcp"],
        "env": {
            "PATH": acp_client._expanded_path(),
        },
    }


def _install_mcp(spec: dict[str, Any], command: str) -> str:
    mcp_file: Path = spec["mcpFile"]
    mtype = spec["mcpType"]
    entry = _mcp_server_entry(command)

    if mtype == "json_mcpServers":
        data = _read_json_dict(mcp_file) if mcp_file.is_file() else {}
        servers = data.setdefault("mcpServers", {})
        if not isinstance(servers, dict):
            raise ValueError(f"invalid_mcpServers:{mcp_file}")
        servers["agent-synapse"] = entry
        _atomic_write_text(mcp_file, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        return "updated"

    if mtype == "zcode_json":
        data = _read_json_dict(mcp_file) if mcp_file.is_file() else {}
        mcp_obj = data.setdefault("mcp", {})
        if not isinstance(mcp_obj, dict):
            raise ValueError(f"invalid_zcode_mcp:{mcp_file}")
        servers = mcp_obj.setdefault("servers", {})
        if not isinstance(servers, dict):
            raise ValueError(f"invalid_zcode_servers:{mcp_file}")
        servers["agent-synapse"] = entry
        _atomic_write_text(mcp_file, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        return "updated"

    if mtype == "opencode_json":
        data = _read_json_dict(mcp_file) if mcp_file.is_file() else {}
        mcp_obj = data.setdefault("mcp", {})
        if not isinstance(mcp_obj, dict):
            raise ValueError(f"invalid_opencode_mcp:{mcp_file}")
        mcp_obj["agent-synapse"] = {
            "type": "local",
            "command": [command, "mcp"],
            "enabled": True,
            "environment": {
                "PATH": acp_client._expanded_path(),
            },
        }
        _atomic_write_text(mcp_file, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        return "updated"

    if mtype == "codex_toml":
        existing = mcp_file.read_text(encoding="utf-8") if mcp_file.is_file() else ""
        # 先清掉旧的托管块（保持幂等）
        block_re = re.compile(
            re.escape(TOML_BEGIN) + r".*?" + re.escape(TOML_END) + r"\n?",
            re.S,
        )
        cleaned = block_re.sub("", existing).rstrip()
        # 如果用户自己手写过 [mcp_servers.agent-synapse] 且不在托管块内，避免重复节名
        if re.search(r"(?m)^\s*\[mcp_servers\.(?:\"agent-synapse\"|agent-synapse)\]\s*$", cleaned):
            return "already_present"
        escaped_cmd = command.replace("\\", "\\\\").replace('"', '\\"')
        escaped_path = acp_client._expanded_path().replace("\\", "\\\\").replace('"', '\\"')
        block = (
            f"{TOML_BEGIN}\n"
            f"[mcp_servers.agent-synapse]\n"
            f'command = "{escaped_cmd}"\n'
            f'args = ["mcp"]\n'
            f"\n"
            f"[mcp_servers.agent-synapse.env]\n"
            f'PATH = "{escaped_path}"\n'
            f"{TOML_END}\n"
        )
        new_text = (cleaned + "\n\n" + block) if cleaned else block
        _atomic_write_text(mcp_file, new_text)
        return "updated"

    raise ValueError(f"unsupported_mcp_type:{mtype}")


def _remove_mcp(spec: dict[str, Any]) -> str:
    mcp_file: Path = spec["mcpFile"]
    if not mcp_file.is_file():
        return "absent"
    mtype = spec["mcpType"]

    if mtype == "json_mcpServers":
        data = _read_json_dict(mcp_file)
        servers = data.get("mcpServers")
        if isinstance(servers, dict) and "agent-synapse" in servers:
            servers.pop("agent-synapse", None)
            _atomic_write_text(mcp_file, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
            return "removed"
        return "absent"

    if mtype == "zcode_json":
        data = _read_json_dict(mcp_file)
        servers = (data.get("mcp") or {}).get("servers")
        if isinstance(servers, dict) and "agent-synapse" in servers:
            servers.pop("agent-synapse", None)
            _atomic_write_text(mcp_file, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
            return "removed"
        return "absent"

    if mtype == "opencode_json":
        data = _read_json_dict(mcp_file)
        servers = data.get("mcp")
        if isinstance(servers, dict) and "agent-synapse" in servers:
            servers.pop("agent-synapse", None)
            _atomic_write_text(mcp_file, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
            return "removed"
        return "absent"

    if mtype == "codex_toml":
        existing = mcp_file.read_text(encoding="utf-8")
        block_re = re.compile(
            r"\n?" + re.escape(TOML_BEGIN) + r".*?" + re.escape(TOML_END) + r"\n?",
            re.S,
        )
        new_text, count = block_re.subn("\n", existing)
        if count > 0:
            _atomic_write_text(mcp_file, new_text.strip() + "\n")
            return "removed"
        return "absent"

    return "absent"


def _install_skill(spec: dict[str, Any], force_skill: bool = False) -> str:
    src = _bundled_skill_path()
    if not src.is_file():
        return "missing_source_skill"
    already_ok, existing_name = _skill_status(spec)
    if already_ok and existing_name == LEGACY_BRIDGE_SKILL and not force_skill:
        return f"kept_{LEGACY_BRIDGE_SKILL}"
    dst = spec["skillsDir"] / SKILL_DIR_NAME / "SKILL.md"
    dst.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(dst, src.read_text(encoding="utf-8"))
    return "installed"


def _remove_skill(spec: dict[str, Any]) -> str:
    dst_dir = spec["skillsDir"] / SKILL_DIR_NAME
    if dst_dir.is_dir():
        shutil.rmtree(dst_dir)
        return "removed"
    return "absent"


def apply(
    host: str = "all",
    mcp_only: bool = False,
    force_skill: bool = False,
    home: Optional[Path] = None,
    command: Optional[str] = None,
) -> dict[str, Any]:
    target = (host or "all").strip().lower()
    cmd = command or _synapse_command()
    results: list[dict[str, Any]] = []
    for spec in _host_specs(home):
        if target != "all" and spec["id"] != target:
            continue
        if not _is_host_installed(spec, home=home):
            results.append({"id": spec["id"], "skipped": "not_installed"})
            continue
        mcp_res = _install_mcp(spec, cmd)
        skill_res = "skipped_mcp_only" if mcp_only else _install_skill(spec, force_skill=force_skill)
        results.append({
            "id": spec["id"],
            "title": spec["title"],
            "mcp": mcp_res,
            "skill": skill_res,
        })
    return {"action": "apply", "results": results, "status": status(home=home)}


def remove(host: str = "all", home: Optional[Path] = None) -> dict[str, Any]:
    target = (host or "all").strip().lower()
    results: list[dict[str, Any]] = []
    for spec in _host_specs(home):
        if target != "all" and spec["id"] != target:
            continue
        mcp_res = _remove_mcp(spec)
        skill_res = _remove_skill(spec)
        results.append({
            "id": spec["id"],
            "title": spec["title"],
            "mcp": mcp_res,
            "skill": skill_res,
        })
    return {"action": "remove", "results": results, "status": status(home=home)}
