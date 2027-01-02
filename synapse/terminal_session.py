"""只读核对当前用户的原进程。活动、未知和确实未打开必须分开处理。"""
from __future__ import annotations

import ctypes
import json
import os
import re
import stat
import subprocess
import sys
import uuid
from pathlib import Path
from typing import NamedTuple, Optional


class _Process(NamedTuple):
    parent: int
    state: str
    tty: str
    started: str
    name: str


class CodexWriter(NamedTuple):
    pid: int
    started: str
    tty: str
    driver: str


def _processes() -> dict[int, _Process]:
    """限定当前用户，既不读 ps 展平的提示词，也不依赖标题和焦点。"""
    res = subprocess.run(
        ["/bin/ps", "-ww", "-U", str(os.getuid()), "-o", "pid=,ppid=,stat=,tty=,lstart=,ucomm="],
        capture_output=True, timeout=3, check=True, env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"},
    )
    rows = {}
    for line in res.stdout.decode().splitlines():
        fields = line.strip().split(None, 9)
        if len(fields) != 10:
            raise ValueError("process_snapshot_invalid")
        pid, ppid, state, tty = fields[:4]
        rows[int(pid)] = _Process(int(ppid), state, tty, " ".join(fields[4:9]), fields[9])
    if not rows:
        raise ValueError("process_snapshot_empty")
    return rows


def _executable(pid: int) -> str:
    if sys.platform == "darwin":
        buf = ctypes.create_string_buffer(4096)
        if ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidpath(pid, buf, len(buf)) > 0:
            return os.fsdecode(buf.value)
        return ""
    try:
        return os.readlink(f"/proc/{pid}/exe")
    except OSError:
        return ""


def _claude_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()


def claude_registration(pid: int) -> tuple[str, str]:
    """活动登记和进程 PID 必须一致。只读会话 ID 与运行类型，退出残留不能单独证明活动。"""
    record = _claude_dir() / "sessions" / f"{pid}.json"
    try:
        info = record.lstat()
    except FileNotFoundError:
        return "", ""
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > 131072:
        raise ValueError("claude_registration_invalid")
    data = json.loads(record.read_text(encoding="utf-8"))
    if (not isinstance(data, dict) or data.get("pid") != pid or not isinstance(data.get("sessionId"), str)
            or not data["sessionId"].strip()):
        raise ValueError("claude_registration_invalid")
    return data["sessionId"], str(data.get("kind") or "")


def claude_resume_guard(session_id: str) -> str:
    """仅空串允许恢复。避免在旧版上试运行可能被当成提示词的 agents 子命令。"""
    from .terminal_bg import _extract_session_ids_from_argv, _read_proc_argv_macos

    unknown = "claude_session_activity_unknown"
    if not session_id or session_id != session_id.strip() or session_id.startswith("-"):
        return unknown
    try:
        rows = _processes()
        try:
            registered = {int(f.stem) for f in (_claude_dir() / "sessions").iterdir()
                          if f.suffix == ".json" and f.stem.isdecimal()}
        except FileNotFoundError:
            registered = set()
        for pid, proc in rows.items():
            if proc.state.startswith("Z"):
                continue
            name = proc.name.lower()
            is_native = name in {"claude", "claude.exe", "claude-code"}
            if re.fullmatch(r"\d+\.\d+\.\d+.*", name):
                is_native = "/claude/versions/" in _executable(pid)
            if pid in registered:
                sid, _ = claude_registration(pid)
                if sid == session_id:
                    return "claude_session_active"
                if sid and (is_native or name in {"node", "bun"}):
                    continue
            if not is_native and name not in {"node", "bun"}:
                continue
            if sys.platform == "darwin":
                argv = _read_proc_argv_macos(pid)
            else:
                argv = Path(f"/proc/{pid}/cmdline").read_bytes().rstrip(b"\0").decode().split("\0")
            if not argv:
                return unknown
            if not is_native and not any(
                "/@anthropic-ai/claude-code/" in arg or Path(arg).name in {"claude", "claude-code"}
                for arg in argv[:3]
            ):
                continue
            ids, conflict = _extract_session_ids_from_argv(argv)
            if session_id in ids:
                return "claude_session_active"
            if conflict or not ids:
                return unknown
    except (OSError, ValueError, subprocess.SubprocessError):
        return unknown
    return ""


# 父链只接受已知终端的实际执行文件。进程名、标题、环境变量和同名目录都不足以授权。
_HOSTS = {
    "WezTerm.app/Contents/MacOS/wezterm-gui": "wezterm",
    "WezTerm.app/Contents/MacOS/wezterm-mux-server": "wezterm",
    "iTerm.app/Contents/MacOS/iTerm2": "iterm2",
    "Utilities/Terminal.app/Contents/MacOS/Terminal": "terminal",
    "Ghostty.app/Contents/MacOS/ghostty": "ghostty",
    "Wave.app/Contents/MacOS/Wave": "wave",
    "Wave.app/Contents/Resources/app.asar.unpacked/dist/bin/wavesrv.arm64": "wave",
    "Wave.app/Contents/Resources/app.asar.unpacked/dist/bin/wavesrv.x64": "wave",
    "Warp.app/Contents/MacOS/stable": "warp",
}


def _host(pid: int, rows: dict[int, _Process]) -> str:
    tty = rows[pid].tty
    for _ in range(24):
        pid = rows[pid].parent
        if pid not in rows:
            break
        path = Path(_executable(pid))
        for root in (Path("/Applications"), Path("/System/Applications"), Path.home() / "Applications"):
            if path.is_relative_to(root):
                driver = _HOSTS.get(str(path.relative_to(root)))
                if driver:
                    return driver
        if rows[pid].tty not in {tty, "??", "?"}:
            break
    return ""


def _file_writers(lock: Path, rollout: Path) -> dict[Path, set[int]]:
    """lsof 一次快照核对两个文件。退出后锁文件仍可能保留。"""
    res = subprocess.run(
        ["/usr/sbin/lsof", "-nP", "-Fpfan", "--", str(lock), str(rollout)], capture_output=True, timeout=4,
    )
    owners: dict[Path, set[int]] = {lock: set(), rollout: set()}
    if res.returncode == 1 and not res.stdout and not res.stderr:
        return owners
    if res.returncode or res.stderr or not res.stdout:
        raise ValueError("codex_writer_unknown")
    pid = 0
    access = ""
    for line in res.stdout.decode().splitlines():
        if line.startswith("p"):
            pid = int(line[1:])
        elif line.startswith("f"):
            access = ""
        elif line.startswith("a"):
            access = line[1:]
        elif line.startswith("n"):
            path = Path(line[1:])
            if path not in owners or not pid or access not in ("r", "w", "u"):
                raise ValueError("codex_writer_unknown")
            if access in ("w", "u"):
                owners[path].add(pid)
    return owners


def codex_writer(home: Path, session_id: str, rollout_path: str) -> tuple[str, Optional[CodexWriter]]:
    """只把同一前台 TUI 对指定锁和权威 rollout 的唯一可写占用视为原终端。"""
    try:
        if str(uuid.UUID(session_id)) != session_id:
            return "unknown", None
        lock = home / "thread-writer-locks" / (session_id + ".lock")
        try:
            info = lock.lstat()
        except FileNotFoundError:
            return "inactive", None
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or not rollout_path:
            return "unknown", None
        rollout = Path(rollout_path).resolve(strict=True)
        if not rollout.is_relative_to(home / "sessions") or not rollout.name.endswith(f"-{session_id}.jsonl"):
            return "unknown", None
        owners = _file_writers(lock, rollout)
        if not any(owners.values()):
            return "inactive", None
        if len(owners[lock]) != 1 or owners[lock] != owners[rollout]:
            return "unknown", None
        pid = next(iter(owners[lock]))
        rows = _processes()
        proc = rows.get(pid)
        if not proc or proc.name != "codex" or Path(_executable(pid)).name != "codex":
            return "unknown", None
        if "+" not in proc.state or proc.state.startswith(("T", "Z")) or proc.tty in {"?", "??"}:
            return "active", None
        from .terminal_bg import _read_proc_argv_macos

        argv = _read_proc_argv_macos(pid)
        if not argv or Path(argv[0]).name != "codex" or not codex_tui_args(argv)[0]:
            return "active", None
        return "active", CodexWriter(pid, proc.started, proc.tty, _host(pid, rows))
    except (OSError, ValueError, subprocess.SubprocessError):
        return "unknown", None


def codex_tui_args(argv: list[str]) -> tuple[bool, str]:
    """仅首个子命令 resume 后的首个位置参数能绑定会话。参数值和非交互子命令不能。"""
    switches = {
        "--no-daemon", "--no-alt-screen", "--strict-config", "--oss", "--search", "--worktree",
        "--approve-for-me", "--dangerously-bypass-approvals-and-sandbox", "--dangerously-bypass-hook-trust",
    }
    options = {
        "--config", "-c", "--model", "-m", "--cd", "-C", "--ask-for-approval", "-a", "--enable", "--disable",
        "--local-provider", "--sandbox", "-s", "--profile", "-p", "--add-dir",
    }
    subcommands = {
        "agents", "exec", "e", "review", "login", "logout", "mcp", "plugin", "app-server", "remote-control",
        "app", "completion", "update", "doctor", "sandbox", "debug", "apply", "a", "queue", "archive", "delete",
        "migrate-rollouts", "migrate-nfs-db", "unarchive", "fork", "cloud", "exec-server", "features", "help",
    }
    positionals = []
    i = 1
    while i < len(argv):
        token = argv[i]
        i += 1
        flag, eq, value = token.partition("=")
        if token == "--":
            break
        if token in switches:
            continue
        if flag in options:
            if not eq:
                if i >= len(argv):
                    return False, ""
                value = argv[i]
                i += 1
            if not value or value.startswith("-"):
                return False, ""
        elif token.startswith("-"):
            return False, ""
        else:
            positionals.append(token)
    if not positionals:
        return True, ""
    if positionals[0] == "resume":
        if not 2 <= len(positionals) <= 3 or positionals[1].strip() != positionals[1]:
            return False, ""
        return True, positionals[1]
    return len(positionals) == 1 and positionals[0] not in subcommands, ""
