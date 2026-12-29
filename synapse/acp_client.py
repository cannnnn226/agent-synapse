"""零依赖 ACP（Agent Client Protocol, JSON-RPC 2.0 over stdio）与原生 CLI 免权限执行通道。

无需 macOS 辅助功能、无需屏幕录制、无需安装 .app，跨平台直接通过协议与支持 ACP / CLI 的 Agent 双向通信。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from . import config as cfg_mod

UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
CODEX_SESSION_RE = re.compile(r"session id:\s*([0-9a-f-]{36})", re.I)

ACP_PROTOCOL_VERSION = 1

BUILTIN_CLI_BINARIES = {
    "codex": "codex",
    "claude": "claude",
    "agy": "agy",
    "opencode": "opencode",
    "gemini": "gemini",
}

BUILTIN_ACP_SUBCOMMANDS: dict[str, list[str]] = {
    "opencode": ["acp"],
    "gemini": ["--acp"],
}

ACPX_SUPPORTED = {"codex", "claude", "opencode", "gemini"}


@dataclass
class ProtocolRunResult:
    ok: bool
    transport: str
    text: str
    session_id: str = ""
    stop_reason: str = "end_turn"
    returncode: int = 0
    error: str = ""


def _expanded_path() -> str:
    extra = [
        "/opt/homebrew/bin",
        "/usr/local/bin",
        str(Path.home() / ".local/bin"),
        str(Path.home() / ".npm-global/bin"),
    ]
    cur = os.environ.get("PATH", "")
    parts = [p for p in extra if Path(p).is_dir()] + ([cur] if cur else [])
    return os.pathsep.join(parts)


def which_agent(binary: str) -> Optional[str]:
    return shutil.which(binary, path=_expanded_path())


def detect_protocol_runtimes(cfg: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """探测本机可用的免权限协议/CLI 运行时（完全不触碰桌面权限）。"""
    config = cfg if cfg is not None else cfg_mod.load_config()
    acp_cmds = config.get("acpCommands") if isinstance(config.get("acpCommands"), dict) else {}
    acpx_bin = which_agent("acpx")
    runtimes: dict[str, Any] = {}
    all_names = sorted(set(BUILTIN_CLI_BINARIES.keys()) | set(acp_cmds.keys()) | {"zcode"})
    for name in all_names:
        bin_name = BUILTIN_CLI_BINARIES.get(name)
        cli_path = which_agent(bin_name) if bin_name else None
        custom_acp = acp_cmds.get(name)
        builtin_acp = [cli_path, *BUILTIN_ACP_SUBCOMMANDS[name]] if (cli_path and name in BUILTIN_ACP_SUBCOMMANDS) else None
        effective_acp = custom_acp or builtin_acp
        can_acpx = bool(acpx_bin and name in ACPX_SUPPORTED)
        if effective_acp:
            rec = "acp"
        elif can_acpx:
            rec = "acpx"
        elif cli_path:
            rec = "cli"
        else:
            rec = "desktop_app"
        runtimes[name] = {
            "cliBinary": cli_path,
            "acpCommand": effective_acp,
            "acpxAvailable": can_acpx,
            "zeroPermissionCapable": bool(effective_acp or can_acpx or cli_path),
            "recommendedTransport": rec,
        }
    return {
        "acpx": acpx_bin,
        "agents": runtimes,
    }


def _extract_acp_update_text(update: dict[str, Any]) -> str:
    """兼容 ACP 规范多种 session/update 增量格式提取助手文本。"""
    kind = update.get("sessionUpdate") or update.get("type") or ""
    if kind in {"agent_message_chunk", "agent_message", "message"}:
        content = update.get("content")
        if isinstance(content, dict):
            if content.get("type") == "text" and isinstance(content.get("text"), str):
                return content["text"]
        elif isinstance(content, list):
            parts = [
                c.get("text", "")
                for c in content
                if isinstance(c, dict) and c.get("type") == "text" and isinstance(c.get("text"), str)
            ]
            return "".join(parts)
        elif isinstance(content, str):
            return content
        if isinstance(update.get("text"), str):
            return update["text"]
    return ""


def _extract_acp_prompt_result_text(result: dict[str, Any]) -> str:
    if isinstance(result.get("text"), str) and result["text"].strip():
        return result["text"].strip()
    content = result.get("content")
    if isinstance(content, list):
        parts = [
            c.get("text", "")
            for c in content
            if isinstance(c, dict) and c.get("type") == "text" and isinstance(c.get("text"), str)
        ]
        joined = "".join(parts).strip()
        if joined:
            return joined
    return ""


def run_acp_stdio(
    cmd: list[str],
    prompt: str,
    cwd: Optional[str] = None,
    session_id: Optional[str] = None,
    timeout: float = 180.0,
    on_working: Optional[Callable[[], None]] = None,
) -> ProtocolRunResult:
    """标准 ACP（Agent Client Protocol）JSON-RPC 2.0 over stdio 客户端。

    完整走 initialize → session/new（或复用 sessionId）→ session/prompt，
    流式汇聚 session/update 文本并返回最终结果。
    """
    if not cmd:
        return ProtocolRunResult(ok=False, transport="acp", text="", error="empty_acp_command")

    work_dir = str(Path(cwd or os.getcwd()).expanduser().resolve())
    env = os.environ.copy()
    env["PATH"] = _expanded_path()

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=work_dir,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
    except Exception as exc:
        return ProtocolRunResult(ok=False, transport="acp", text="", error=f"spawn_failed:{type(exc).__name__}")

    assert proc.stdin is not None and proc.stdout is not None
    req_id = 0
    chunks: list[str] = []
    working_notified = False
    deadline = time.monotonic() + max(5.0, timeout)

    def send_rpc(method: str, params: dict[str, Any]) -> int:
        nonlocal req_id
        req_id += 1
        msg = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
        proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
        proc.stdin.flush()
        return req_id

    def wait_response(expected_id: int) -> dict[str, Any]:
        nonlocal working_notified
        while True:
            if time.monotonic() > deadline:
                raise TimeoutError("acp_timeout")
            line = proc.stdout.readline()
            if not line:
                rc = proc.poll()
                stderr_tail = ""
                try:
                    if proc.stderr is not None:
                        stderr_tail = proc.stderr.read().strip()[:240]
                except Exception:
                    pass
                raise RuntimeError(f"acp_eof:rc={rc}:{stderr_tail}")
            s = line.strip()
            if not s or not s.startswith("{"):
                continue
            try:
                obj = json.loads(s)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue

            # 处理服务端流式通知（session/update）
            if "method" in obj and "id" not in obj:
                if obj.get("method") == "session/update":
                    params = obj.get("params") or {}
                    update = params.get("update") if isinstance(params.get("update"), dict) else params
                    if not working_notified:
                        working_notified = True
                        if on_working:
                            on_working()
                    piece = _extract_acp_update_text(update) if isinstance(update, dict) else ""
                    if piece:
                        chunks.append(piece)
                continue

            # 若服务端请求客户端能力（如权限确认），默认返回拒绝/取消以保证安全边界
            if "method" in obj and "id" in obj:
                reply = {
                    "jsonrpc": "2.0",
                    "id": obj["id"],
                    "error": {"code": -32601, "message": "client_method_not_supported_in_headless_acp"},
                }
                proc.stdin.write(json.dumps(reply) + "\n")
                proc.stdin.flush()
                continue

            if obj.get("id") == expected_id:
                if "error" in obj and obj["error"] is not None:
                    err_obj = obj["error"]
                    msg = err_obj.get("message", str(err_obj)) if isinstance(err_obj, dict) else str(err_obj)
                    raise RuntimeError(f"acp_rpc_error:{msg}")
                res = obj.get("result")
                return res if isinstance(res, dict) else {}

    try:
        # 1. initialize
        init_id = send_rpc(
            "initialize",
            {
                "protocolVersion": ACP_PROTOCOL_VERSION,
                "clientInfo": {"name": "agent-synapse", "version": "0.1.0"},
                "clientCapabilities": {},
            },
        )
        wait_response(init_id)

        # 2. session/new（除非显式复用 session_id）
        active_session = session_id or ""
        if not active_session:
            new_id = send_rpc("session/new", {"cwd": work_dir, "mcpServers": []})
            new_res = wait_response(new_id)
            active_session = str(new_res.get("sessionId") or new_res.get("session_id") or "")
            if not active_session:
                raise RuntimeError("acp_missing_session_id")

        # 3. session/prompt
        prompt_id = send_rpc(
            "session/prompt",
            {
                "sessionId": active_session,
                "prompt": [{"type": "text", "text": prompt}],
            },
        )
        prompt_res = wait_response(prompt_id)

        final_text = "".join(chunks).strip() or _extract_acp_prompt_result_text(prompt_res)
        stop_reason = str(prompt_res.get("stopReason") or prompt_res.get("stop_reason") or "end_turn")
        return ProtocolRunResult(
            ok=bool(final_text),
            transport="acp",
            text=final_text,
            session_id=active_session,
            stop_reason=stop_reason,
            returncode=0,
            error="" if final_text else "empty_acp_response",
        )
    except Exception as exc:
        return ProtocolRunResult(ok=False, transport="acp", text="".join(chunks).strip(), error=str(exc))
    finally:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            try:
                if stream is not None:
                    stream.close()
            except Exception:
                pass
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


def _snapshot_latest_session(agent: str) -> set[str]:
    try:
        if agent == "codex":
            db = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser() / "state_5.sqlite"
            if db.is_file():
                with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=2)) as conn:
                    return {r[0] for r in conn.execute("select id from threads order by rowid desc limit 20").fetchall()}
        elif agent == "agy":
            brain = Path(os.environ.get("AGY_BRAIN_DIR") or Path.home() / ".gemini/antigravity/brain").expanduser()
            if brain.is_dir():
                return {p.name for p in brain.iterdir() if p.is_dir()}
        elif agent == "claude":
            proj = Path(os.environ.get("CLAUDE_PROJECTS_DIR") or Path.home() / ".claude/projects").expanduser()
            if proj.is_dir():
                return {p.stem for p in proj.glob("*/*.jsonl")}
    except Exception:
        pass
    return set()


def _detect_created_session(agent: str, before: set[str], stdout: str, stderr: str) -> str:
    if agent == "codex":
        m = CODEX_SESSION_RE.search(stderr + "\n" + stdout)
        if m:
            return m.group(1)
    after = _snapshot_latest_session(agent)
    diff = after - before
    if len(diff) == 1:
        return next(iter(diff))
    if diff:
        return sorted(diff)[-1]
    return ""


def run_cli_prompt(
    agent: str,
    prompt: str,
    cwd: Optional[str] = None,
    session_id: Optional[str] = None,
    timeout: float = 180.0,
    on_working: Optional[Callable[[], None]] = None,
) -> ProtocolRunResult:
    """免桌面权限的原生 CLI / acpx 直接调用（支持 codex / claude / agy / opencode / gemini），自动捕获真实 session_id 以便一键跳转续跑。"""
    work_dir = str(Path(cwd or os.getcwd()).expanduser().resolve())
    env = os.environ.copy()
    env["PATH"] = _expanded_path()
    target = agent.strip().lower()
    before_sessions = set() if session_id else _snapshot_latest_session(target)

    # 若安装了 acpx 且目标支持 acpx，优先用统一 acpx 接口
    acpx_bin = which_agent("acpx")
    if acpx_bin and target in ACPX_SUPPORTED:
        cmd = [acpx_bin, target, "exec", prompt]
        if on_working:
            on_working()
        res = subprocess.run(cmd, cwd=work_dir, env=env, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
        out = (res.stdout or "").strip()
        detected_sid = session_id or _detect_created_session(target, before_sessions, out, res.stderr or "")
        return ProtocolRunResult(
            ok=res.returncode == 0 and bool(out),
            transport="acpx",
            text=out,
            session_id=detected_sid,
            returncode=res.returncode,
            error="" if res.returncode == 0 else (res.stderr.strip()[:240] or "acpx_failed"),
        )

    if target == "codex":
        exe = which_agent("codex")
        if not exe:
            return ProtocolRunResult(ok=False, transport="cli", text="", error="missing_codex")
        cmd = [exe, "exec", "--skip-git-repo-check", "-C", work_dir, prompt]
    elif target == "claude":
        exe = which_agent("claude")
        if not exe:
            return ProtocolRunResult(ok=False, transport="cli", text="", error="missing_claude")
        cmd = [exe]
        if session_id:
            cmd += ["--resume", session_id]
        cmd += ["-p", prompt]
    elif target == "agy":
        exe = which_agent("agy")
        if not exe:
            return ProtocolRunResult(ok=False, transport="cli", text="", error="missing_agy")
        cmd = [exe]
        if session_id:
            cmd += ["--conversation", session_id]
        cmd += ["--print", prompt]
    elif target == "opencode":
        exe = which_agent("opencode")
        if not exe:
            return ProtocolRunResult(ok=False, transport="cli", text="", error="missing_opencode")
        cmd = [exe, "run", prompt]
    elif target == "gemini":
        exe = which_agent("gemini")
        if not exe:
            return ProtocolRunResult(ok=False, transport="cli", text="", error="missing_gemini")
        cmd = [exe, "-p", prompt]
    else:
        return ProtocolRunResult(ok=False, transport="cli", text="", error="unsupported_cli_agent")

    if on_working:
        on_working()
    try:
        res = subprocess.run(cmd, cwd=work_dir, env=env, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return ProtocolRunResult(ok=False, transport="cli", text="", error="cli_timeout")
    except Exception as exc:
        return ProtocolRunResult(ok=False, transport="cli", text="", error=f"cli_error:{type(exc).__name__}")

    out = (res.stdout or "").strip()
    detected_sid = session_id or _detect_created_session(target, before_sessions, out, res.stderr or "")
    return ProtocolRunResult(
        ok=res.returncode == 0 and bool(out),
        transport="cli",
        text=out,
        session_id=detected_sid,
        returncode=res.returncode,
        error="" if (res.returncode == 0 and out) else (res.stderr.strip()[:240] or "cli_failed"),
    )


def execute_protocol_prompt(
    agent: str,
    prompt: str,
    transport: str = "auto",
    acp_cmd: Optional[list[str]] = None,
    cwd: Optional[str] = None,
    session_id: Optional[str] = None,
    timeout: float = 180.0,
    on_working: Optional[Callable[[], None]] = None,
) -> ProtocolRunResult:
    """统一零权限协议执行入口：auto 自动按 显式 acp_cmd > 配置 acpCommands > acpx > 原生 CLI 选择。"""
    target = agent.strip().lower()
    cfg = cfg_mod.load_config()
    acp_map = cfg.get("acpCommands") if isinstance(cfg.get("acpCommands"), dict) else {}
    builtin_acp = None
    if target in BUILTIN_ACP_SUBCOMMANDS:
        exe = which_agent(BUILTIN_CLI_BINARIES.get(target, target))
        if exe:
            builtin_acp = [exe, *BUILTIN_ACP_SUBCOMMANDS[target]]
    resolved_acp = acp_cmd or (acp_map.get(target) if isinstance(acp_map.get(target), list) else None) or builtin_acp

    if transport == "acp" or (transport == "auto" and resolved_acp):
        if not resolved_acp:
            return ProtocolRunResult(ok=False, transport="acp", text="", error="missing_acp_command")
        return run_acp_stdio(
            resolved_acp,
            prompt=prompt,
            cwd=cwd,
            session_id=session_id,
            timeout=timeout,
            on_working=on_working,
        )

    if transport in {"auto", "cli", "acpx"}:
        return run_cli_prompt(
            target,
            prompt=prompt,
            cwd=cwd,
            session_id=session_id,
            timeout=timeout,
            on_working=on_working,
        )

    return ProtocolRunResult(ok=False, transport=transport, text="", error="invalid_protocol_transport")
