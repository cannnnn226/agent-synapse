"""零依赖 ACP（Agent Client Protocol, JSON-RPC 2.0 over stdio）与原生 CLI 免权限执行通道。

无需 macOS 辅助功能、无需屏幕录制、无需安装 .app，跨平台直接通过协议与支持 ACP / CLI 的 Agent 双向通信。
"""
from __future__ import annotations

import json
import os
import re
import selectors
import shutil
import signal
import sqlite3
import subprocess
import time
from contextlib import closing, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from . import config as cfg_mod, gemini_resume, terminal_session

UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
CODEX_SESSION_RE = re.compile(r"^session id:[ \t]*(" + UUID_RE.pattern + r")[ \t]*$", re.I | re.M)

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
    enforced = cfg_mod.is_explicit_config_present()
    acpx_bin = which_agent("acpx")
    runtimes: dict[str, Any] = {}
    all_names = sorted(cfg_mod.BUILTIN_AGENT_WAKE_MODES.keys() | BUILTIN_CLI_BINARIES.keys() | acp_cmds.keys())
    for name in all_names:
        bin_name = BUILTIN_CLI_BINARIES.get(name)
        cli_path = which_agent(bin_name) if bin_name else None
        custom_acp = acp_cmds.get(name)
        if not cfg_mod._valid_acp_command(custom_acp):
            custom_acp = None
        builtin_acp = [cli_path, *BUILTIN_ACP_SUBCOMMANDS[name]] if (cli_path and name in BUILTIN_ACP_SUBCOMMANDS) else None
        effective_acp = custom_acp or builtin_acp
        acp_issue = ""
        if custom_acp:
            # 带相对目录的程序依赖任务 cwd，不能按探测进程的当前目录断言可执行。
            exe = custom_acp[0]
            if os.path.dirname(exe) and not os.path.isabs(exe):
                acp_issue = "acp_command_requires_cwd"
            elif not (shutil.which(exe) if os.path.isabs(exe) else which_agent(exe)):
                acp_issue = "missing_acp_executable"
        elif not effective_acp:
            acp_issue = "missing_acp_command"
        acpx_issue = "" if acpx_bin else "missing_acpx"
        if name not in ACPX_SUPPORTED:
            acpx_issue = "unsupported_acpx_agent"
        # 探测到可执行文件不代表路由允许使用它。推荐方式与 run 的 auto 使用相同策略。
        policy = cfg_mod.evaluate_route_policy(
            name, requested_transport="auto", entry_kind="protocol_run", cfg=config, enforce=enforced,
        )
        mode = policy["effectiveMode"]
        rec = None
        unavailable = ""
        if policy["allowed"]:
            if mode != "cli" and effective_acp:
                # 已指定的 ACP 命令优先。缺程序时也不推荐另一执行器。
                unavailable = acp_issue
                if not unavailable:
                    rec = "acp"
            elif mode != "cli" and not acpx_issue:
                rec = "acpx"
            elif mode == "acp":
                unavailable = acp_issue
            elif cli_path:
                rec = "cli"
            else:
                unavailable = f"missing_{name}" if bin_name else "unsupported_cli_agent"
        runtimes[name] = {
            "cliBinary": cli_path,
            "supportsCliRun": name in BUILTIN_CLI_BINARIES,
            "supportsCliWake": name in cfg_mod.CLI_CAPABLE_AGENTS,
            "acpCommand": effective_acp,
            "supportsAcpRun": bool(custom_acp or name in BUILTIN_ACP_SUBCOMMANDS),
            "acpAvailable": not acp_issue,
            "supportsAcpx": name in ACPX_SUPPORTED,
            "acpxAvailable": not acpx_issue,
            "acpxIssue": acpx_issue,
            "zeroPermissionCapable": bool(not acp_issue or not acpx_issue or cli_path),
            "recommendedTransport": rec,
            "protocolRunUnavailableReason": unavailable,
            "protocolRunBlockedReason": policy["blockedReason"],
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


def _resolve_acp_stop_reason(result: dict[str, Any]) -> tuple[str, str]:
    """校验 ACP prompt 终态停止原因，拒绝缺失、非字符串、纯空白或双键矛盾。"""
    present = [result[key] for key in ("stopReason", "stop_reason") if key in result]
    if not present:
        return "", "acp_missing_stop_reason"
    for value in present:
        if not isinstance(value, str) or not value.strip():
            return "", "acp_invalid_stop_reason"
    if len(set(present)) > 1:
        return "", "acp_conflicting_stop_reason"
    return present[0], ""


class _AcpPipes:
    """POSIX 管道共用一个截止时间，同时读 stderr，避免对端阻塞在写诊断信息。"""

    def __init__(self, proc: subprocess.Popen[str], timeout: float):
        self.proc = proc
        self.deadline = time.monotonic() + timeout
        self.buffer = bytearray()
        self.errors = bytearray()
        self.selector = None
        if os.name == "posix":
            self.selector = selectors.DefaultSelector()
            try:
                for pipe in (proc.stdout, proc.stderr):
                    self.selector.register(pipe, selectors.EVENT_READ)
                os.set_blocking(proc.stdin.fileno(), False)
            except BaseException:
                self.selector.close()
                raise

    def close(self) -> None:
        if self.selector is not None:
            self.selector.close()

    def _pump(self, outgoing: Optional[memoryview] = None) -> int:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("acp_timeout")
        written = 0
        for key, _ in self.selector.select(remaining):
            if key.fileobj is self.proc.stdin:
                with suppress(BlockingIOError):
                    written = os.write(key.fd, outgoing)
                continue
            data = os.read(key.fd, 65536)
            if key.fileobj is self.proc.stderr:
                self.errors.extend(data[:240 - len(self.errors)])
                if not data:
                    self.selector.unregister(key.fileobj)
            elif data:
                self.buffer.extend(data)
            else:
                self.selector.unregister(key.fileobj)
        return written

    def send(self, msg: dict[str, Any]) -> None:
        line = json.dumps(msg, ensure_ascii=False) + "\n"
        if self.selector is None:
            self.proc.stdin.write(line)
            self.proc.stdin.flush()
            return
        pending = memoryview(line.encode("utf-8"))
        self.selector.register(self.proc.stdin, selectors.EVENT_WRITE)
        try:
            while pending:
                pending = pending[self._pump(pending):]
        finally:
            self.selector.unregister(self.proc.stdin)

    def readline(self) -> str:
        if time.monotonic() >= self.deadline:
            raise TimeoutError("acp_timeout")
        if self.selector is None:
            return self.proc.stdout.readline()
        start = 0
        while True:
            end = self.buffer.find(b"\n", start)
            if end >= 0 or self.proc.stdout not in self.selector.get_map():
                size = end + 1 if end >= 0 else len(self.buffer)
                line = self.buffer[:size]
                del self.buffer[:size]
                return line.decode("utf-8")
            start = len(self.buffer)
            self._pump()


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
            start_new_session=os.name == "posix",
        )
    except Exception as exc:
        return ProtocolRunResult(ok=False, transport="acp", text="", error=f"spawn_failed:{type(exc).__name__}")

    assert proc.stdin is not None and proc.stdout is not None
    req_id = 0
    chunks: list[str] = []
    working_notified = False
    active_session = ""
    pipes = None

    def send_rpc(method: str, params: dict[str, Any]) -> int:
        nonlocal req_id
        req_id += 1
        msg = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
        pipes.send(msg)
        return req_id

    def wait_response(expected_id: int) -> dict[str, Any]:
        nonlocal working_notified
        while True:
            line = pipes.readline()
            if not line:
                rc = proc.poll()
                stderr_tail = pipes.errors.decode("utf-8", "replace").strip()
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
                    if not active_session or not isinstance(params, dict):
                        continue
                    if any(params.get(key, active_session) != active_session for key in ("sessionId", "session_id")):
                        continue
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
                pipes.send(reply)
                continue

            if obj.get("id") == expected_id:
                if "error" in obj and obj["error"] is not None:
                    err_obj = obj["error"]
                    msg = err_obj.get("message", str(err_obj)) if isinstance(err_obj, dict) else str(err_obj)
                    raise RuntimeError(f"acp_rpc_error:{msg}")
                res = obj.get("result")
                if not isinstance(res, dict):
                    raise RuntimeError("acp_invalid_result")
                return res

    try:
        pipes = _AcpPipes(proc, timeout)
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

        if any(prompt_res.get(key, active_session) != active_session for key in ("sessionId", "session_id")):
            raise RuntimeError("acp_session_mismatch")
        stop_reason, stop_error = _resolve_acp_stop_reason(prompt_res)
        if stop_error:
            return ProtocolRunResult(
                False,
                "acp",
                "",
                session_id=active_session,
                stop_reason="",
                error=stop_error,
            )
        if stop_reason != "end_turn":
            return ProtocolRunResult(False, "acp", "", session_id=active_session, stop_reason=stop_reason,
                                     error="acp_incomplete:" + stop_reason)
        final_text = "".join(chunks).strip() or _extract_acp_prompt_result_text(prompt_res)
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
        return ProtocolRunResult(ok=False, transport="acp", text="", error=str(exc))
    finally:
        if pipes is not None:
            pipes.close()
        if os.name == "posix":
            # 给服务端留出转发中断及回收其独立引擎进程的时间。
            _stop_cli_group(proc, grace=5.0)
        else:
            with suppress(OSError):
                proc.kill()
            with suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=2)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            with suppress(OSError):
                if stream is not None:
                    stream.close()


def _snapshot_latest_session(agent: str) -> Optional[set[str]]:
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
    except (OSError, sqlite3.Error, ValueError):
        return None
    return set()


def _detect_created_session(agent: str, before: Optional[set[str]], stderr: str) -> str:
    if agent == "codex":
        # 正文可能包含任意会话号。只有运行时的唯一诊断回执可以优先于快照。
        receipts = set(CODEX_SESSION_RE.findall(stderr))
        if receipts:
            return next(iter(receipts)) if len(receipts) == 1 else ""
    after = _snapshot_latest_session(agent)
    if before is None or after is None:
        return ""
    diff = after - before
    return next(iter(diff)) if len(diff) == 1 else ""


def _stop_cli_group(proc: subprocess.Popen[str], grace: float = 0.2) -> None:
    # 新会话的组号固定为子进程 PID。组长可能已退出，仍须给持有管道的后代发送信号。
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        with suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=grace)
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError:
        with suppress(OSError):
            proc.kill()
    with suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=1)


def _run_cli_command(
    cmd: list[str], cwd: str, env: dict[str, str], timeout: float,
) -> subprocess.CompletedProcess[str]:
    if os.name != "posix":
        return subprocess.run(
            cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout,
        )

    proc = subprocess.Popen(
        cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, start_new_session=True,
    )
    assert proc.stdout is not None and proc.stderr is not None
    # Popen 的上下文管理器退出时可能无限等待。这里只关闭本端管道，异常路径单独限时回收。
    with closing(proc.stdout), closing(proc.stderr):
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except BaseException:
            _stop_cli_group(proc)
            raise
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


def run_cli_prompt(
    agent: str,
    prompt: str,
    cwd: Optional[str] = None,
    session_id: Optional[str] = None,
    timeout: float = 180.0,
    on_working: Optional[Callable[[], None]] = None,
    transport: str = "auto",
) -> ProtocolRunResult:
    """按指定通道调用原生 CLI 或 acpx。会话归属存在歧义时只返回任务结果。"""
    work_dir = str(Path(cwd or os.getcwd()).expanduser().resolve())
    env = os.environ.copy()
    env["PATH"] = _expanded_path()
    target = agent.strip().lower()
    if transport not in {"auto", "cli", "acpx"}:
        return ProtocolRunResult(False, transport, "", error="invalid_protocol_transport")
    # 只有 auto 可以选择执行器。acpx exec 无法绑定既有会话。
    if transport == "acpx" and target not in ACPX_SUPPORTED:
        return ProtocolRunResult(False, "acpx", "", error="unsupported_acpx_agent")
    if session_id and (transport == "acpx" or target not in {"claude", "agy", "gemini"}):
        return ProtocolRunResult(False, "acpx" if transport == "acpx" else "cli", "",
                                 error="session_resume_unsupported")
    acpx_bin = None
    if not session_id and transport != "cli" and target in ACPX_SUPPORTED:
        acpx_bin = which_agent("acpx")
    if transport == "acpx" and not acpx_bin:
        return ProtocolRunResult(False, "acpx", "", error="missing_acpx")
    transport = "acpx" if acpx_bin else "cli"
    if acpx_bin:
        cmd = [acpx_bin, target, "exec", prompt]
    elif target == "codex":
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
            reason = terminal_session.claude_resume_guard(session_id)
            if reason:
                return ProtocolRunResult(False, transport, "", error=reason)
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
        if session_id:
            env["GEMINI_CLI_HOME"] = env.get("GEMINI_CLI_HOME") or str(Path.home())
    else:
        return ProtocolRunResult(ok=False, transport="cli", text="", error="unsupported_cli_agent")

    before_sessions = set() if session_id else _snapshot_latest_session(target)
    if on_working:
        on_working()
    # 运行回调可能阻塞。最后核对原终端归属，避免与刚打开的交互会话分叉。
    if session_id and target == "claude":
        reason = terminal_session.claude_resume_guard(session_id)
        if reason:
            return ProtocolRunResult(False, transport, "", error=reason)
    if session_id and target == "gemini":
        try:
            cmd = gemini_resume.prepare(exe, session_id, prompt, work_dir)
        except ValueError as exc:
            return ProtocolRunResult(False, transport, "", error=str(exc))
    try:
        res = _run_cli_command(cmd, work_dir, env, timeout)
    except subprocess.TimeoutExpired:
        return ProtocolRunResult(ok=False, transport=transport, text="", error=f"{transport}_timeout")
    except Exception as exc:
        return ProtocolRunResult(ok=False, transport=transport, text="", error=f"{transport}_error:{type(exc).__name__}")

    if session_id and target == "gemini":
        if res.returncode:
            return ProtocolRunResult(False, transport, "", returncode=res.returncode, error="gemini_resume_failed")
        try:
            answer = gemini_resume.parse(res.stdout, session_id)
        except ValueError as exc:
            return ProtocolRunResult(False, transport, "", returncode=res.returncode, error=str(exc))
        return ProtocolRunResult(True, transport, answer, session_id=session_id, returncode=0)
    out = (res.stdout or "").strip()
    ok = res.returncode == 0 and bool(out)
    detected_sid = session_id or ""
    if ok and not detected_sid:
        detected_sid = _detect_created_session(target, before_sessions, res.stderr or "")
    return ProtocolRunResult(
        ok=ok,
        transport=transport,
        text=out if ok else "",
        session_id=detected_sid,
        returncode=res.returncode,
        error="" if ok else (res.stderr.strip()[:240] or f"{transport}_failed"),
    )


def _custom_acp_command(target: str, acp_cmd: Optional[list[str]], cfg: dict[str, Any]) -> Optional[list[str]]:
    commands = cfg.get("acpCommands")
    configured = commands.get(target) if isinstance(commands, dict) else None
    return acp_cmd or (configured if isinstance(configured, list) else None)


def unsupported_gemini_acp_session(
    target: str, session_id: Optional[str], transport: str, acp_cmd: Optional[list[str]], cfg: dict[str, Any],
) -> bool:
    """内置 Gemini 每次启动独立的 stdio 服务，另一个进程中的会话 ID 在此连接上无效。"""
    if target != "gemini" or not session_id or transport not in {"acp", "auto"}:
        return False
    cmd = _custom_acp_command(target, acp_cmd, cfg)
    # 自定义服务可以绑定原连接。显式重填内置命令仍受同一限制。
    return not cmd or ("--acp" in cmd[1:] and cmd[0] in ("gemini", which_agent("gemini")))


def execute_protocol_prompt(
    agent: str,
    prompt: str,
    transport: str = "auto",
    acp_cmd: Optional[list[str]] = None,
    cwd: Optional[str] = None,
    session_id: Optional[str] = None,
    timeout: float = 180.0,
    on_working: Optional[Callable[[], None]] = None,
    *,
    allow_acpx: bool = False,
) -> ProtocolRunResult:
    """按已核准的通道执行。仅未受配置约束的 auto 可在 ACP 与原生 CLI 间择路。"""
    target = agent.strip().lower()
    cfg = cfg_mod.load_config()
    if unsupported_gemini_acp_session(target, session_id, transport, acp_cmd, cfg):
        return ProtocolRunResult(False, "acp", "", stop_reason="", error="session_resume_unsupported")
    resolved_acp = _custom_acp_command(target, acp_cmd, cfg)
    if not resolved_acp and target in BUILTIN_ACP_SUBCOMMANDS:
        exe = which_agent(BUILTIN_CLI_BINARIES.get(target, target))
        if exe:
            resolved_acp = [exe, *BUILTIN_ACP_SUBCOMMANDS[target]]

    # 控制台把 acpx 计作 ACP 能力。自动新任务可选该实现，但不能降级到原生 CLI。
    if (transport == "acp" and allow_acpx and not resolved_acp and not session_id
            and target in ACPX_SUPPORTED and which_agent("acpx")):
        transport = "acpx"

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
            transport=transport,
            cwd=cwd,
            session_id=session_id,
            timeout=timeout,
            on_working=on_working,
        )

    return ProtocolRunResult(ok=False, transport=transport, text="", error="invalid_protocol_transport")
