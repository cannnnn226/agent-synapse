"""Agent Synapse 核心神经总线：任务登记、绑定、6 态监听、Barrier 并行汇聚与防注入验收。"""
from __future__ import annotations

import ctypes
import fcntl
import json
import math
import os
import plistlib
import re
import shlex
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Optional

from . import acp_client, adapters, bound_session, config as cfg_mod, conversations as conv_mod, protocol, receipt as receipt_mod, summary as summary_mod

FINAL_STATUSES = {
    "sending", "unknown", "queued", "woken", "notified", "not_queued", "done", "error", "route_blocked",
    "deferred_draft", "deferred_busy", "deferred_window_mismatch", "deferred_no_flash", "barrier_waiting",
    "cancelled", "interrupted",
}
PROTECTED_PRUNE_STATUSES = {
    "prepared", "starting", "watching", "working", "sending", "not_queued", "route_blocked",
    "barrier_waiting", "deferred_busy", "deferred_draft", "deferred_window_mismatch", "deferred_no_flash",
    "watch_failed", "launch_failed",
}
READABLE_RESULT_STATUSES = {
    "done", "queued", "woken", "notified", "not_queued", "route_blocked",
    "deferred_draft", "deferred_busy", "deferred_window_mismatch", "deferred_no_flash", "barrier_waiting",
}
WAKE_MODES = ("auto", "app", "desktop", "tui", "cli", "codex_queue", "notify")
RETURN_VIAS = ("auto", "wake", "inline")
MAX_INLINE_WAIT_SECONDS = 600.0
MAX_DEPTH = 2
_UNSET: Any = object()


def _parse_return_via(raw: Any, *, allow_inline: bool, default_when_unset: str = "auto") -> str:
    """严格校验 returnVia：
    - prepare 省略时默认取 auto（对原 App 单任务默认提供无残文等待直返，未等待异步完成时默认不写非原子共享输入框）；
    - run 省略时取 wake，显式传 inline 拒绝 inline_return_unsupported_for_protocol_run；
    - 任何入口显式传入空串、布尔、null 或非法值一律拒绝 invalid_return_via，绝不静默退回 wake。
    """
    if raw is _UNSET:
        return default_when_unset
    if isinstance(raw, bool) or not isinstance(raw, str):
        raise ValueError("invalid_return_via")
    norm = raw.strip().lower()
    if not norm or norm not in RETURN_VIAS:
        raise ValueError("invalid_return_via")
    if not allow_inline:
        if norm == "inline":
            raise ValueError("inline_return_unsupported_for_protocol_run")
        if norm != "wake":
            raise ValueError("invalid_return_via")
    return norm


def _is_inline_claimed_task(task: dict[str, Any]) -> bool:
    """任务是否已锁定为原请求内直返（显式 returnVia=inline，或默认 returnVia=auto 已被发起方等待请求认领）。"""
    return task.get("returnVia") == "inline" or bool(task.get("inlineWaitClaimed"))


def _task_supports_inline_wait(task: dict[str, Any]) -> bool:
    """判断任务是否具备原 App 单任务等待直返资格（显式 inline 或默认 auto 的原 App 单任务）。"""
    if task.get("mode") == "protocol":
        return False
    if task.get("groupId") is not None or task.get("selfDispatch"):
        return False
    if task.get("callerAgent") in {"cli", "mcp"}:
        return False
    if task.get("resolvedWakeMode") != "app":
        return False
    return task.get("returnVia") in {"inline", "auto"} or bool(task.get("inlineWaitClaimed"))


def home_root() -> Path:
    return Path(os.environ.get("SYNAPSE_HOME") or Path.home() / ".agent-synapse").expanduser().resolve()


def dispatches_root() -> Path:
    return home_root() / "dispatches"


def groups_root() -> Path:
    return home_root() / "groups"


def workspaces_root() -> Path:
    return home_root() / "workspace"


def _is_in_git_repo(path: Path) -> bool:
    cur = path.expanduser().resolve()
    for candidate in (cur, *cur.parents):
        if (candidate / ".git").exists():
            return True
    return False


def _resolve_protocol_cwd(cwd: Optional[str], task_key: str) -> tuple[str, bool]:
    """解析协议任务工作目录：显式 --cwd 优先；未传且当前目录在 Git 仓内则继承当前目录；
    否则自动落到受控临时区 ~/.agent-synapse/workspace/<task_id>/（纳入 prune 定期清理），避免在非工作区堆垃圾文件。"""
    if cwd is not None and str(cwd).strip():
        return str(Path(cwd).expanduser().resolve()), False
    cur = Path(os.getcwd()).expanduser().resolve()
    if _is_in_git_repo(cur):
        return str(cur), False
    w_root = workspaces_root()
    w_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    _private_dir(w_root)
    w_dir = w_root / task_key
    w_dir.mkdir(mode=0o700, exist_ok=True)
    _private_dir(w_dir)
    return str(w_dir), True


def _private_dir(path: Path) -> None:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError("unsafe_directory")


def resolve_task_id(key: str) -> str:
    """支持完整 32 位 task ID 或 ≥6 位唯一 hex 前缀（兼容 Barrier 组通知里的 8 位短 ID）。"""
    clean = (key or "").strip().lower()
    if re.fullmatch("[a-f0-9]{32}", clean):
        return clean
    if not re.fullmatch("[a-f0-9]{6,31}", clean):
        raise ValueError("invalid_task")
    root = dispatches_root()
    if not root.is_dir():
        raise ValueError("invalid_task")
    _private_dir(root)
    matches = [
        p.name for p in root.iterdir()
        if p.is_dir() and re.fullmatch("[a-f0-9]{32}", p.name) and p.name.startswith(clean)
    ]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise ValueError("ambiguous_task_prefix")
    raise ValueError("invalid_task")


def task_folder(key: str) -> Path:
    full_key = resolve_task_id(key)
    root = dispatches_root()
    _private_dir(root)
    _private_dir(root / full_key)
    return root / full_key


def group_folder(group_id: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", group_id):
        raise ValueError("invalid_group")
    root = groups_root()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    _private_dir(root)
    gdir = root / group_id
    gdir.mkdir(mode=0o700, exist_ok=True)
    _private_dir(gdir)
    return gdir


@contextmanager
def locked(path: Path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


_HELD_WORKER_LOCKS: set[str] = set()
_HELD_WORKER_LOCKS_GUARD = threading.Lock()
_DARWIN_FLOCK_FMT = "qqihh"


def _posix_getlk_busy(fd: int) -> bool:
    """macOS XNU 上 flock 与 fcntl 共用内核锁表；F_GETLK 为纯只读查询，零加锁、零阻塞，可精准探测任意进程持有的 flock/F_SETLK。"""
    if sys.platform != "darwin":
        return False
    try:
        raw = fcntl.fcntl(fd, fcntl.F_GETLK, struct.pack(_DARWIN_FLOCK_FMT, 0, 0, 0, fcntl.F_WRLCK, os.SEEK_SET))
        _, _, _, l_type, _ = struct.unpack(_DARWIN_FLOCK_FMT, raw)
        return l_type != fcntl.F_UNLCK
    except OSError:
        return False


@contextmanager
def worker_lock(path: Path):
    lock_file = path / "worker.lock"
    lock_key = str(lock_file.resolve())
    with _HELD_WORKER_LOCKS_GUARD:
        if lock_key in _HELD_WORKER_LOCKS:
            already_held = True
        else:
            _HELD_WORKER_LOCKS.add(lock_key)
            already_held = False
    if already_held:
        yield False
        return
    fd: Optional[int] = None
    acquired = False
    try:
        fd = os.open(lock_file, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except BlockingIOError:
            acquired = False
        if not acquired:
            with _HELD_WORKER_LOCKS_GUARD:
                _HELD_WORKER_LOCKS.discard(lock_key)
            os.close(fd)
            fd = None
        yield acquired
    finally:
        if fd is not None:
            os.close(fd)
        with _HELD_WORKER_LOCKS_GUARD:
            _HELD_WORKER_LOCKS.discard(lock_key)


def worker_lock_active(path: Path) -> bool:
    """纯只读检查内核文件锁是否被活进程持有（绝不创建 worker.lock、macOS 使用零加锁 F_GETLK 绝不撞飞启动中的 worker、也绝不按 PID 单独认活）。"""
    lock_file = path / "worker.lock"
    if not lock_file.is_file():
        return False
    lock_key = str(lock_file.resolve())
    with _HELD_WORKER_LOCKS_GUARD:
        if lock_key in _HELD_WORKER_LOCKS:
            return True
    try:
        fd = os.open(lock_file, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return False
    try:
        if sys.platform == "darwin":
            return _posix_getlk_busy(fd)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        except BlockingIOError:
            return True
    finally:
        os.close(fd)


# MARK: - Darwin 原生可信进程身份探测（零外部 setuid 依赖、兼容沙箱、严防 PID 复用）

class _DarwinProcBsdInfo(ctypes.Structure):
    _fields_ = [
        ("pbi_flags", ctypes.c_uint32),
        ("pbi_status", ctypes.c_uint32),
        ("pbi_xstatus", ctypes.c_uint32),
        ("pbi_pid", ctypes.c_uint32),
        ("pbi_ppid", ctypes.c_uint32),
        ("pbi_uid", ctypes.c_uint32),
        ("pbi_gid", ctypes.c_uint32),
        ("pbi_ruid", ctypes.c_uint32),
        ("pbi_rgid", ctypes.c_uint32),
        ("pbi_svuid", ctypes.c_uint32),
        ("pbi_svgid", ctypes.c_uint32),
        ("rfu_1", ctypes.c_uint32),
        ("pbi_comm", ctypes.c_char * 16),
        ("pbi_name", ctypes.c_char * 32),
        ("pbi_nfiles", ctypes.c_uint32),
        ("pbi_pgid", ctypes.c_uint32),
        ("pbi_pjobc", ctypes.c_uint32),
        ("e_tdev", ctypes.c_uint32),
        ("e_tpgid", ctypes.c_uint32),
        ("pbi_nice", ctypes.c_int32),
        ("pbi_start_tvsec", ctypes.c_uint64),
        ("pbi_start_tvusec", ctypes.c_uint64),
    ]


_LIBSYSTEM: Any = None


def _get_libsystem() -> Any:
    global _LIBSYSTEM
    if sys.platform != "darwin":
        return None
    if _LIBSYSTEM is None:
        try:
            _LIBSYSTEM = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        except OSError:
            _LIBSYSTEM = False
    return _LIBSYSTEM or None


def _darwin_proc_bsd_info(pid: int) -> Optional[tuple[int, int, int]]:
    """返回 (uid, pbi_status, start_tvsec)；进程不存在或不可读返回 None。"""
    if not isinstance(pid, int) or pid <= 0:
        return None
    libc = _get_libsystem()
    if libc is None:
        return None
    info = _DarwinProcBsdInfo()
    try:
        n = libc.proc_pidinfo(ctypes.c_int(pid), ctypes.c_int(3), ctypes.c_uint64(0), ctypes.byref(info), ctypes.sizeof(info))
        if n != ctypes.sizeof(info):
            return None
        return int(info.pbi_uid), int(info.pbi_status), int(info.pbi_start_tvsec)
    except Exception:
        return None


def _darwin_proc_args_and_env(pid: int) -> Optional[tuple[str, list[str], dict[str, str]]]:
    """通过 sysctl(CTL_KERN, KERN_PROCARGS2, pid) 无特权读取同 UID 进程的精确 exec_path、argv 与关键环境变量。"""
    if not isinstance(pid, int) or pid <= 0:
        return None
    libc = _get_libsystem()
    if libc is None:
        return None
    try:
        mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN=1, KERN_PROCARGS2=49
        size = ctypes.c_size_t(0)
        if libc.sysctl(mib, 3, None, ctypes.byref(size), None, 0) != 0 or size.value < 8:
            return None
        buf = ctypes.create_string_buffer(size.value)
        if libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) != 0 or size.value < 8:
            return None
        raw = buf.raw[: size.value]
        argc = struct.unpack_from("<i", raw, 0)[0]
        if argc <= 0 or argc > 4096:
            return None
        pos = 4
        end_exec = raw.find(b"\x00", pos)
        if end_exec == -1:
            return None
        exec_path = raw[pos:end_exec].decode("utf-8", "replace")
        pos = end_exec
        while pos < len(raw) and raw[pos] == 0:
            pos += 1
        argv: list[str] = []
        for _ in range(argc):
            end = raw.find(b"\x00", pos)
            if end == -1:
                return None
            argv.append(raw[pos:end].decode("utf-8", "replace"))
            pos = end + 1
        envs: dict[str, str] = {}
        while pos < len(raw):
            end = raw.find(b"\x00", pos)
            if end == -1 or end == pos:
                break
            item = raw[pos:end].decode("utf-8", "replace")
            if "=" in item:
                k, v = item.split("=", 1)
                if k in ("SYNAPSE_HOME", "HOME"):
                    envs[k] = v
            pos = end + 1
        return exec_path, argv, envs
    except Exception:
        return None


def _darwin_list_all_pids() -> list[int]:
    libc = _get_libsystem()
    if libc is None:
        return []
    try:
        nbytes = int(libc.proc_listpids(ctypes.c_uint32(1), ctypes.c_uint32(0), None, ctypes.c_int(0)))
        if nbytes <= 0:
            return []
        cap = (nbytes // 4) + 64
        arr = (ctypes.c_int * cap)()
        got = int(libc.proc_listpids(ctypes.c_uint32(1), ctypes.c_uint32(0), arr, ctypes.c_int(cap * 4)))
        if got <= 0:
            return []
        count = got // 4
        return [int(arr[i]) for i in range(count) if arr[i] > 0]
    except Exception:
        return []


def _env_matches_home_root(envs: dict[str, str]) -> bool:
    syn_home = (envs.get("SYNAPSE_HOME") or "").strip()
    if syn_home:
        try:
            return Path(syn_home).expanduser().resolve() == home_root()
        except OSError:
            return False
    home_val = (envs.get("HOME") or "").strip()
    if home_val:
        try:
            return (Path(home_val).expanduser() / ".agent-synapse").resolve() == home_root()
        except OSError:
            return False
    return False


def _argv_synapse_subcommand(argv: list[str]) -> tuple[bool, int]:
    """识别是否为 Synapse CLI 进程（`python -m synapse.cli <subcmd>` 或 `synapse <subcmd>`），返回 (命中, 子命令下标)。"""
    if not argv:
        return False, -1
    for i in range(len(argv) - 1):
        if argv[i] == "-m" and argv[i + 1] == "synapse.cli":
            return True, i + 2
        if argv[i].endswith("/synapse/cli.py") or argv[i] == "synapse/cli.py":
            return True, i + 1
    base0 = os.path.basename(argv[0])
    if base0 == "synapse":
        return True, 1
    if len(argv) >= 2 and os.path.basename(argv[1]) == "synapse":
        return True, 2
    return False, -1


def _proc_matches_bg_protocol_worker(pid: int, task: dict[str, Any]) -> bool:
    """强核验后台协议 worker（含 R8 启动窗口与 R7 后台）：同 UID、非僵尸、同 SYNAPSE_HOME、命令行精确命中 `_run_protocol <task_id>` 且启动时间一致。"""
    bsd = _darwin_proc_bsd_info(pid)
    if bsd is None:
        return False
    uid, status, start_sec = bsd
    if uid != os.getuid() or status == 5:  # SZOMB == 5
        return False
    rec_start = task.get("workerProcStart")
    if isinstance(rec_start, int) and task.get("pid") == pid and abs(start_sec - rec_start) > 1:
        return False
    created_at = int(task.get("createdAt") or 0)
    if created_at and start_sec < created_at - 10:
        return False
    proc_args = _darwin_proc_args_and_env(pid)
    if proc_args is None:
        return False
    _, argv, envs = proc_args
    if not _env_matches_home_root(envs):
        return False
    is_cli, sub_idx = _argv_synapse_subcommand(argv)
    if not is_cli or sub_idx + 1 >= len(argv):
        return False
    return argv[sub_idx] == "_run_protocol" and argv[sub_idx + 1] == task.get("task")


def _parse_run_cli_flags(tokens: list[str]) -> dict[str, Any]:
    """轻量只读解析 `synapse run` 命令行选项，用于交叉验证 R7 旧前台协议 worker 身份。"""
    single_opts = {
        "--to", "--from", "--prompt", "--transport", "--cwd", "--timeout",
        "--wake-mode", "--caller-app", "--caller-window", "--caller-pane",
        "--caller-tab", "--caller-tty", "--group", "--group-size", "--title",
    }
    bool_opts = {"--background", "--no-flash"}
    out: dict[str, Any] = {}
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--acp-cmd":
            i += 1
            vals: list[str] = []
            while i < len(tokens) and not tokens[i].startswith("--"):
                vals.append(tokens[i])
                i += 1
            out["--acp-cmd"] = vals
            continue
        if tok in bool_opts:
            out[tok] = True
            i += 1
            continue
        if "=" in tok and tok.startswith("--"):
            k, v = tok.split("=", 1)
            if k in single_opts:
                out[k] = v
                i += 1
                continue
        if tok in single_opts and i + 1 < len(tokens):
            out[tok] = tokens[i + 1]
            i += 2
            continue
        i += 1
    return out


def _proc_matches_legacy_r7_protocol_worker(pid: int, task: dict[str, Any], path: Path) -> bool:
    """强核验无 R8 worker.lock 的 R7 前台同步协议 worker：绝不单靠 PID，必须同时核验 UID、非僵尸、启动时间窗、SYNAPSE_HOME、synapse.cli run 及任务参数。"""
    if task.get("mode") != "protocol" or task.get("status") != "working" or task.get("background"):
        return False
    if (path / "worker.lock").exists():
        return False
    if not isinstance(pid, int) or pid <= 0 or pid == os.getpid():
        return False
    bsd = _darwin_proc_bsd_info(pid)
    if bsd is None:
        return False
    uid, status, start_sec = bsd
    if uid != os.getuid() or status == 5:
        return False
    created = int(task.get("createdAt") or 0)
    ref_hi = max(int(task.get("startedWorkingAt") or created), int(task.get("updatedAt") or created), created)
    if created and (start_sec < created - 15 or start_sec > ref_hi + 5):
        return False
    proc_args = _darwin_proc_args_and_env(pid)
    if proc_args is None:
        return False
    _, argv, envs = proc_args
    if not _env_matches_home_root(envs):
        return False
    is_cli, sub_idx = _argv_synapse_subcommand(argv)
    if not is_cli or sub_idx >= len(argv) or argv[sub_idx] != "run":
        return False
    flags = _parse_run_cli_flags(argv[sub_idx + 1 :])
    if flags.get("--background"):
        return False
    to_raw = flags.get("--to")
    if not isinstance(to_raw, str) or not to_raw.strip():
        return False
    try:
        t_agent, t_sess = _parse_protocol_target(to_raw)
    except ValueError:
        return False
    if t_agent != task.get("targetAgent"):
        return False
    if t_sess and t_sess != task.get("targetSession"):
        return False
    from_raw = flags.get("--from")
    if isinstance(from_raw, str) and from_raw.strip() and from_raw.strip() != "auto":
        expected_from = f"{task.get('callerAgent')}:{task.get('callerSession')}"
        if from_raw.strip().lower() != expected_from.lower():
            return False
    cwd_raw = flags.get("--cwd")
    if isinstance(cwd_raw, str) and cwd_raw.strip() and task.get("cwd"):
        try:
            if Path(cwd_raw).expanduser().resolve() != Path(str(task["cwd"])).expanduser().resolve():
                return False
        except OSError:
            return False
    prompt_raw = flags.get("--prompt")
    if isinstance(prompt_raw, str) and prompt_raw.strip() != str(task.get("prompt") or "").strip():
        return False
    tr_raw = flags.get("--transport")
    if isinstance(tr_raw, str) and tr_raw.strip() and tr_raw.strip() != str(task.get("requestedTransport") or "auto"):
        return False
    grp_raw = flags.get("--group")
    if (grp_raw or task.get("groupId")) and grp_raw != task.get("groupId"):
        return False
    acp_raw = flags.get("--acp-cmd")
    if isinstance(acp_raw, list) and task.get("acpCommand"):
        norm_acp = shlex.split(acp_raw[0]) if (len(acp_raw) == 1 and any(ch.isspace() for ch in acp_raw[0])) else acp_raw
        if norm_acp != list(task["acpCommand"]):
            return False
    return True


def _protocol_worker_active(task: dict[str, Any], path: Path) -> tuple[bool, str]:
    """统一判定协议任务是否有可信存活 worker（优先内核锁，其次核验 R8 启动窗口 / R7 活进程身份与任务匹配）。"""
    if worker_lock_active(path):
        return True, "worker_lock"
    if task.get("mode") != "protocol" or task.get("status") not in {"starting", "working"}:
        return False, "none"
    rec_pid = task.get("pid")
    if isinstance(rec_pid, int) and rec_pid > 0:
        if _proc_matches_bg_protocol_worker(rec_pid, task):
            return True, "protocol_worker_starting" if task.get("status") == "starting" else "protocol_worker_process"
        if _proc_matches_legacy_r7_protocol_worker(rec_pid, task, path):
            return True, "legacy_r7_protocol_worker"
    # 兜底扫描同 UID 的精确 `_run_protocol <task_id>` 进程（覆盖 Popen 后写 pid 前的瞬时窗口）
    for pid in _darwin_list_all_pids():
        if pid != rec_pid and _proc_matches_bg_protocol_worker(pid, task):
            return True, "protocol_worker_starting" if task.get("status") == "starting" else "protocol_worker_process"
    return False, "none"


@contextmanager
def _recovery_lock():
    root = home_root()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    # 早期 App 可能先创建 0755 的根目录。允许只读共享的外层目录，
    # 任务子目录仍要求 0700，恢复锁必须是本人独占的普通文件。
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise PermissionError("unsafe_directory")
    fd = os.open(root / ".recovery.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        lock = os.fstat(fd)
        if not stat.S_ISREG(lock.st_mode) or lock.st_uid != os.getuid() or lock.st_nlink != 1 or lock.st_mode & 0o077:
            raise PermissionError("unsafe_recovery_lock")
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def atomic_write(path: Path, data: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        temp = Path(out.name)
        try:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
            os.chmod(temp, 0o600)
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def save_task(task: dict[str, Any], status: str, **fields: Any) -> None:
    task.update(status=status, updatedAt=int(time.time()), **fields)
    path = task_folder(task["task"]) / "task.json"
    atomic_write(path, (json.dumps(task, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def load_task(key: str, caller_check: Optional[tuple[str, str]] = None) -> dict[str, Any]:
    full_key = resolve_task_id(key)
    path = task_folder(full_key) / "task.json"
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError("unsafe_record")
    task = json.loads(path.read_text(encoding="utf-8"))
    if task.get("task") != full_key:
        raise PermissionError("corrupted_record")
    if caller_check is not None:
        if (task.get("callerAgent"), task.get("callerSession")) != caller_check:
            raise PermissionError("wrong_owner")
    return task


def public_view(task: dict[str, Any]) -> dict[str, Any]:
    view = {k: v for k, v in task.items() if k not in {"marker", "sha256"}}
    if _is_non_retryable_cold_start_record(view):
        view["autoResendAllowed"] = False
    return view


def _service_label(key: str) -> str:
    return "local.agent-synapse.watch." + key


def _service_domain() -> str:
    return f"gui/{os.getuid()}"


def _run(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)


def _build_watch_plist(task: dict[str, Any]) -> tuple[Path, dict[str, str]]:
    key = task["task"]
    dirs: list[str] = []
    for bin_name in ("codex", "agy", "claude", "node", "synapse-gui"):
        found = shutil.which(bin_name)
        if found:
            parent = str(Path(found).absolute().parent)
            if parent not in dirs:
                dirs.append(parent)
    for extra in (str(Path.home() / ".local/bin"), "/opt/homebrew/bin", "/usr/local/bin"):
        if extra not in dirs and Path(extra).is_dir():
            dirs.append(extra)
    env: dict[str, str] = {
        "PATH": os.pathsep.join(dirs + [os.defpath]),
        "SYNAPSE_HOME": str(home_root()),
        "PYTHONPATH": str(Path(__file__).resolve().parent.parent),
    }
    for passthrough in (
        "HOME",
        "CODEX_HOME",
        "AGY_BRAIN_DIR",
        "CLAUDE_PROJECTS_DIR",
        "ZCODE_DB_PATH",
        "OPENCODE_DB_PATH",
        "SYNAPSE_GUI_BIN",
        "SYNAPSE_GUI_SOCKET",
        "SYNAPSE_SETTLE_SECONDS",
        "SYNAPSE_RECEIPT_TIMEOUT",
        "SYNAPSE_DISABLE_LAUNCHCTL",
        "SYNAPSE_RECOVERY_SERVICE_CMD",
    ):
        if os.environ.get(passthrough):
            env[passthrough] = os.environ[passthrough]

    plist = task_folder(key) / "watch.plist"
    atomic_write(
        plist,
        plistlib.dumps(
            {
                "Label": _service_label(key),
                "RunAtLoad": True,
                "EnvironmentVariables": env,
                "ProgramArguments": [sys.executable, "-B", "-m", "synapse.cli", "_watch", key],
            }
        ),
    )
    return plist, env


def launch_watcher(task: dict[str, Any]) -> None:
    if sys.platform != "darwin":
        raise RuntimeError("macos_required")
    key = task["task"]
    plist, _ = _build_watch_plist(task)
    service = _service_domain() + "/" + _service_label(key)
    if _run(["launchctl", "print", service]).returncode == 0:
        res = _run(["launchctl", "kickstart", service])
        if res.returncode != 0:
            _run(["launchctl", "bootout", service])
            res = _run(["launchctl", "bootstrap", _service_domain(), str(plist)])
    else:
        res = _run(["launchctl", "bootstrap", _service_domain(), str(plist)])
    if res.returncode != 0:
        raise RuntimeError("launch_failed")


def _launch_watcher_for_recovery(task: dict[str, Any]) -> str:
    """按当前运行环境拉起恢复 watcher，并短暂等待内核 worker.lock 交接以保证并发幂等。"""
    key = task["task"]
    tdir = task_folder(key)
    surrogate = (os.environ.get("SYNAPSE_RECOVERY_SERVICE_CMD") or "").strip()
    if surrogate:
        plist, _ = _build_watch_plist(task)
        cmd = [*shlex.split(surrogate), "bootstrap", _service_label(key), str(plist)]
        res = _run(cmd)
        if res.returncode != 0:
            raise RuntimeError("launch_failed")
        backend = "service_surrogate"
    elif not os.environ.get("SYNAPSE_DISABLE_LAUNCHCTL") and sys.platform == "darwin":
        launch_watcher(task)
        backend = "launchd"
    else:
        _, env = _build_watch_plist(task)
        proc_env = os.environ.copy()
        proc_env.update(env)
        subprocess.Popen(
            [sys.executable, "-B", "-m", "synapse.cli", "_watch", key],
            env=proc_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        backend = "detached_subprocess"

    # 短暂等待新 watcher 持锁或快速收敛完成，避免紧随其后的并发恢复扫描看到空锁并重复拉起
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline:
        if worker_lock_active(tdir):
            break
        try:
            cur = load_task(key)
            if cur.get("status") not in {"starting", "watching", "working"}:
                break
        except Exception:
            break
        time.sleep(0.02)
    return backend


def _parse_xy(raw: Optional[str]) -> Optional[list[float]]:
    if not raw:
        return None
    parts = raw.split(",")
    if len(parts) != 2:
        raise ValueError("invalid_xy")
    return [float(parts[0].strip()), float(parts[1].strip())]


def _load_notice_templates() -> dict[str, str]:
    return json.loads(Path(__file__).with_name("notice.json").read_text(encoding="utf-8"))


def _all_known_agents() -> set[str]:
    return adapters.REGISTRY.names() | set(cfg_mod.BUILTIN_AGENT_WAKE_MODES.keys())


def prepare(
    caller_spec: Optional[str],
    target_spec: str,
    body: str,
    wake_mode: str = "auto",
    caller_app: Optional[str] = None,
    caller_window: Optional[str] = None,
    caller_pane: Optional[str] = None,
    caller_tab: Optional[str] = None,
    caller_tty: Optional[str] = None,
    caller_input_xy: Optional[str] = None,
    caller_send_key: str = "return",
    min_idle_seconds: Optional[float] = None,
    idle_timeout_seconds: Optional[float] = None,
    stall_timeout: Optional[float] = None,
    group_id: Optional[str] = None,
    group_size: Optional[int] = None,
    depth: int = 0,
    no_flash: bool = False,
    title: Optional[str] = None,
    conversation_id: Optional[str] = None,
    reply_to: Optional[str] = None,
    new_conversation: bool = False,
    topic: Optional[str] = None,
    return_via: Any = _UNSET,
) -> dict[str, Any]:
    norm_return_via = _parse_return_via(return_via, allow_inline=True, default_when_unset="auto")
    return_via_explicit = (return_via is not _UNSET)
    allowed_targets = adapters.REGISTRY.names()
    allowed_callers = _all_known_agents() | {"cli", "mcp"}
    if caller_spec and caller_spec != "auto":
        caller_agent, caller_session = protocol.parse_endpoint(caller_spec, allowed_callers)
    else:
        detected = protocol.detect_caller_endpoint(allowed_callers)
        if not detected:
            raise ValueError("missing_caller_endpoint")
        caller_agent, caller_session = detected

    target_agent, target_session = protocol.parse_endpoint(target_spec, allowed_targets)

    if wake_mode not in WAKE_MODES:
        raise ValueError("invalid_wake_mode")
    if depth < 0 or depth >= MAX_DEPTH:
        raise ValueError("recursion_depth_exceeded")
    if norm_return_via == "inline" and (group_id is not None or group_size is not None):
        raise ValueError("inline_return_unsupported_with_group")
    if group_id is not None:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", group_id):
            raise ValueError("invalid_group")
        if group_size is None or group_size < 2 or group_size > 32:
            raise ValueError("invalid_group_size")

    clean_body = body.strip()
    if not clean_body or "[synapse:" in clean_body:
        raise ValueError("invalid_prompt_body")

    user_cfg = cfg_mod.load_config()
    target_policy = cfg_mod.evaluate_route_policy(target_agent, requested_mode="auto", entry_kind="prepare", cfg=user_cfg)
    if not target_policy["allowed"]:
        raise ValueError(target_policy["blockedReason"])
    caller_policy = cfg_mod.evaluate_route_policy(
        caller_agent,
        requested_mode=wake_mode,
        requested_app=caller_app,
        entry_kind="prepare",
        cfg=user_cfg,
    )
    if not caller_policy["allowed"]:
        raise ValueError(caller_policy["blockedReason"])

    is_self_preview = (caller_agent == target_agent and caller_session == target_session)
    if norm_return_via == "inline":
        if is_self_preview:
            raise ValueError("inline_return_unsupported_self_dispatch")
        if caller_agent in {"cli", "mcp"} or caller_policy["effectiveMode"] != "app":
            raise ValueError("inline_return_requires_app_caller")
    inline_eligible = (
        group_id is None
        and group_size is None
        and (not is_self_preview)
        and (caller_agent not in {"cli", "mcp"})
        and (caller_policy["effectiveMode"] == "app")
    )
    if norm_return_via == "auto":
        effective_return_via = "auto" if (inline_eligible and wake_mode == "auto") else "wake"
    else:
        effective_return_via = norm_return_via
    default_non_atomic_safe = bool(
        norm_return_via == "auto"
        and wake_mode == "auto"
        and caller_policy["effectiveMode"] == "app"
    )

    # 对话校验（在写任何任务前完成参与方权限校验，非参与方拒绝）
    resolved_conv_id: Optional[str] = None
    resolved_reply_to: Optional[str] = None
    if reply_to:
        conv_found, _ = conv_mod.find_message(reply_to, viewer_agent=caller_agent, viewer_session=caller_session)
        resolved_conv_id = conv_found["conversationId"]
        if conversation_id and conversation_id != resolved_conv_id:
            raise ValueError("conversation_mismatch")
        conv_mod.ensure_participant_access(
            resolved_conv_id,
            from_agent=caller_agent,
            from_session=caller_session,
            to_agent=target_agent,
            to_session=target_session,
        )
        resolved_reply_to = reply_to
    elif conversation_id:
        conv_mod.ensure_participant_access(
            conversation_id,
            from_agent=caller_agent,
            from_session=caller_session,
            to_agent=target_agent,
            to_session=target_session,
        )
        resolved_conv_id = conversation_id

    target_adapter = adapters.REGISTRY.get(target_agent)
    baseline = target_adapter.baseline(target_session)

    key = uuid.uuid4().hex
    marker = f"[synapse:{key}]\n\n"
    full_text = marker + clean_body

    root = dispatches_root()
    home_root().mkdir(mode=0o700, parents=True, exist_ok=True)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    _private_dir(root)
    maybe_auto_prune()

    is_self = (caller_agent == target_agent and caller_session == target_session)
    eff_min_idle = user_cfg["minIdleSeconds"] if min_idle_seconds is None else max(0.0, float(min_idle_seconds))
    eff_idle_timeout = user_cfg["idleTimeoutSeconds"] if idle_timeout_seconds is None else max(0.0, float(idle_timeout_seconds))
    resolved_mode = caller_policy["effectiveMode"]
    eff_caller_app = caller_policy["effectiveApp"]
    disp_sum, full_sum = summary_mod.extract_work_summary(clean_body, explicit_title=title)

    dispatch_msg_id: Optional[str] = None
    if resolved_conv_id is None and (new_conversation or (topic and topic.strip())):
        created_conv = conv_mod.create_conversation(
            from_agent=caller_agent,
            from_session=caller_session,
            to_agent=target_agent,
            to_session=target_session,
            topic=topic or full_sum or disp_sum,
        )
        resolved_conv_id = created_conv["conversationId"]
    if resolved_conv_id:
        d_msg = conv_mod.append_message(
            resolved_conv_id,
            from_agent=caller_agent,
            from_session=caller_session,
            to_agent=target_agent,
            to_session=target_session,
            body_text=clean_body,
            kind="task_dispatch",
            reply_to_message_id=resolved_reply_to,
            task_id=key,
            explicit_title=title,
            route_policy=caller_policy,
        )
        dispatch_msg_id = d_msg["messageId"]

    task: dict[str, Any] = {
        "task": key,
        "protocol": "agent-synapse-v1",
        "callerAgent": caller_agent,
        "callerSession": caller_session,
        "targetAgent": target_agent,
        "targetSession": target_session,
        "selfDispatch": is_self,
        "depth": depth + 1,
        "wakeMode": wake_mode,
        "resolvedWakeMode": resolved_mode,
        "returnVia": effective_return_via,
        "requestedReturnVia": norm_return_via,
        "returnViaExplicit": return_via_explicit,
        "inlineEligible": inline_eligible,
        "defaultNonAtomicSafe": default_non_atomic_safe,
        "routePolicy": caller_policy,
        "callerApp": eff_caller_app,
        "callerWindow": caller_window or "",
        "callerPane": caller_pane or "",
        "callerTab": caller_tab or "",
        "callerTty": caller_tty or "",
        "callerInputXY": _parse_xy(caller_input_xy),
        "callerSendKey": caller_send_key,
        "minIdleSeconds": eff_min_idle,
        "idleTimeoutSeconds": eff_idle_timeout,
        "stallTimeout": stall_timeout if (stall_timeout and stall_timeout > 0) else None,
        "noFlash": bool(no_flash),
        "groupId": group_id,
        "groupSize": group_size,
        "baseline": baseline,
        "marker": marker,
        "sha256": protocol.digest(full_text),
        "createdAt": int(time.time()),
    }
    if resolved_conv_id:
        task["conversationId"] = resolved_conv_id
    if dispatch_msg_id:
        task["dispatchMessageId"] = dispatch_msg_id
    if resolved_reply_to:
        task["replyToMessageId"] = resolved_reply_to
    if disp_sum:
        task["summary"] = disp_sum
        if full_sum:
            task["summaryFull"] = full_sum
    if title and full_sum:
        task["title"] = full_sum
    _register_prepared(task)

    out_prep: dict[str, Any] = {
        "task": key,
        "marker": marker,
        "from": f"{caller_agent}:{caller_session}",
        "to": f"{target_agent}:{target_session}",
        "selfDispatch": is_self,
        "groupId": group_id,
        "groupSize": group_size,
        "resolvedWakeMode": task["resolvedWakeMode"],
        "returnVia": task["returnVia"],
        "requestedReturnVia": norm_return_via,
        "inlineEligible": inline_eligible,
        "routePolicy": caller_policy,
        "summary": task.get("summary"),
        "status": "prepared",
    }
    if resolved_conv_id:
        out_prep["conversationId"] = resolved_conv_id
    if dispatch_msg_id:
        out_prep["messageId"] = dispatch_msg_id
    if resolved_reply_to:
        out_prep["replyToMessageId"] = resolved_reply_to
    return out_prep


def _render_single_notice(task: dict[str, Any]) -> str:
    tpl = _load_notice_templates()
    ev = task["event"]
    return tpl["single"].format(
        target=f"{task['targetAgent']}:{task['targetSession']}",
        target_agent=task["targetAgent"],
        task=task["task"],
        event=tpl.get(ev, ev),
        anchor=task["binding"]["anchor"],
        reply=task["replySequence"],
    )


def _render_group_notice(gdata: dict[str, Any]) -> str:
    tpl = _load_notice_templates()
    parts = []
    compact_parts = []
    for tid, info in gdata["tasks"].items():
        ev = info.get("event") or info.get("status")
        ev_label = tpl.get(ev, ev)
        raw_target = str(info.get("target") or "")
        agent_only = raw_target.split(":", 1)[0] if ":" in raw_target else raw_target
        parts.append(f"{agent_only}:{tid[:8]}({ev_label})" if agent_only else f"{tid[:8]}({ev_label})")
        compact_parts.append(f"{tid[:8]}:{ev_label}")
    full = tpl["group"].format(
        group=gdata["groupId"],
        total=gdata["groupSize"],
        summary=", ".join(parts),
    )
    if len(full) <= 150:
        return full
    compact = f"【Synapse 组完成】{gdata['groupId']}（{gdata['groupSize']}项）：" + ", ".join(compact_parts)
    if len(compact) <= 240:
        return compact
    return compact[:200] + f"…（共{gdata['groupSize']}项，synapse group-status {gdata['groupId']}）"


def _deliver_wake(task: dict[str, Any], custom_message: Optional[str] = None) -> dict[str, Any]:
    # 发前再次从磁盘核验最新归档态（防范外部无锁原子写入 archivedAt 后被旧内存副本覆盖或发出通知）
    try:
        fresh_disk = load_task(task["task"])
        if fresh_disk.get("archivedAt") is not None:
            task.clear()
            task.update(fresh_disk)
            return public_view(fresh_disk)
    except Exception:
        pass
    try:
        message = custom_message or _render_single_notice(task)
    except Exception as exc:
        save_task(
            task,
            "not_queued",
            wakeIssue=type(exc).__name__,
            issue=task.get("executionIssue") or type(exc).__name__,
            deliveryState="deferred",
            receiptVerified=False,
            receiptDetail=type(exc).__name__,
            autoResendAllowed=True,
        )
        return public_view(task)
    # 上次写前退避的临时错误不能污染本次投递判断。
    for field in ("wakeIssue", "detail", "receiptBaseline", "receiptAnchor", "wakeStatus", "_isGroupWake"):
        task.pop(field, None)
    if not task.get("executionIssue"):
        task.pop("issue", None)
    task["lastWakeMessage"] = message
    task["deliveryPhase"] = "send_attempted"
    task["sendAttemptedAt"] = int(time.time())
    save_task(task, "sending")
    try:
        receipt = adapters.wake_caller(task, message)
    except Exception as exc:
        save_task(
            task,
            "unknown",
            wakeIssue=type(exc).__name__,
            issue=task.get("executionIssue") or type(exc).__name__,
            deliveryState="submitted_unconfirmed",
            deliveryPhase="unconfirmed",
            receiptVerified=False,
            receiptDetail=type(exc).__name__,
            autoResendAllowed=False,
        )
        return public_view(task)
    next_status = receipt.pop("status", "unknown")
    delivery_issue = receipt.pop("issue", None)
    # 拆分投递退出码，绝不覆盖协议执行退出码（returncode）
    if "returncode" in receipt:
        receipt["wakeReturncode"] = receipt.pop("returncode")
    if next_status in {"woken", "queued", "notified"}:
        if task.get("executionIssue"):
            task["issue"] = task["executionIssue"]
        task["wakeStatus"] = next_status
        # 对 cancelled / error / interrupted 成员统一保留其真实执行终态（同时记录 wakeStatus）
        final_status = task.get("event") if task.get("event") in {"cancelled", "error", "interrupted"} else next_status
    else:
        if delivery_issue:
            task["wakeIssue"] = delivery_issue
            if not task.get("executionIssue"):
                task["issue"] = delivery_issue
        final_status = next_status
    d_state = receipt.get("deliveryState")
    if d_state in ("deferred", "rejected") and not receipt.get("receiptBaseline"):
        task.pop("sendAttemptedAt", None)
        task.pop("receiptBaseline", None)
        task["deliveryPhase"] = "deferred_pre_send"
    elif receipt.get("receiptVerified") is True or (next_status == "notified" and receipt.get("wakeChannel") == "notify"):
        task["deliveryPhase"] = "settled"
        if task.get("recoveredAt"):
            task["recoveryState"] = "recovered_settled"
            task["recoveryAction"] = "read_result"
    elif d_state == "notified" and not receipt.get("receiptBaseline"):
        task.pop("sendAttemptedAt", None)
        task.pop("receiptBaseline", None)
        task["deliveryPhase"] = "deferred_pre_send"
    elif d_state == "queued" or next_status == "queued":
        task["deliveryPhase"] = "queued"
    elif d_state == "submitted_unconfirmed":
        task["deliveryPhase"] = "unconfirmed"

    # 若任务归属某个多轮对话：自动回传挂回原任务，方向为实际回传方向（target -> caller），去重不另建孤立任务
    if task.get("conversationId"):
        try:
            wake_msg = conv_mod.append_message(
                str(task["conversationId"]),
                from_agent=str(task.get("targetAgent") or ""),
                from_session=str(task.get("targetSession") or ""),
                to_agent=str(task.get("callerAgent") or ""),
                to_session=str(task.get("callerSession") or ""),
                body_text=message,
                kind="task_wake",
                reply_to_message_id=task.get("dispatchMessageId"),
                task_id=str(task.get("task") or ""),
                receipt={"status": final_status, **receipt},
                route_policy=receipt.get("routePolicy"),
                require_participant=False,
            )
            task["wakeMessageId"] = wake_msg["messageId"]
        except Exception:
            pass

    save_task(task, final_status, **receipt)
    return public_view(task)


def _finalize_barrier_siblings(group_id: str, exclude_task_id: str) -> None:
    try:
        gfile = group_folder(group_id) / "group.json"
        if not gfile.is_file():
            return
        gdata = json.loads(gfile.read_text(encoding="utf-8"))
        tasks_map = gdata.get("tasks") if isinstance(gdata.get("tasks"), dict) else {}
        for tid in tasks_map.keys():
            if tid == exclude_task_id:
                continue
            try:
                tpath = task_folder(tid)
                with locked(tpath):
                    sib = load_task(tid)
                    if sib.get("groupId") == group_id and sib.get("status") == "barrier_waiting":
                        save_task(sib, "done")
            except Exception:
                continue
    except Exception:
        return


_GROUP_ROUTE = ("wakeMode", "resolvedWakeMode", "callerApp", "callerWindow", "callerPane", "callerTab", "callerTty")
_MEMBER_END = {"done", "interrupted", "cancelled", "error"}


def _group_caller(gdata: dict[str, Any], task: dict[str, Any]) -> tuple[str, str]:
    # 旧版仅存 caller，新版同时存拆分字段。两份声明若有一份矛盾就不能选其中一份外发。
    agent, session = task.get("callerAgent"), task.get("callerSession")
    if not agent or not session:
        raise ValueError("group_caller_mismatch")
    caller = f"{agent}:{session}"
    if "caller" in gdata and gdata["caller"] != caller:
        raise ValueError("group_caller_mismatch")
    if "caller" not in gdata or "callerAgent" in gdata or "callerSession" in gdata:
        if (gdata.get("callerAgent"), gdata.get("callerSession")) != (agent, session):
            raise ValueError("group_caller_mismatch")
    return agent, session


def _inspect_group_members_on_disk(gdata: dict[str, Any], task: dict[str, Any]) -> None:
    """锁内逐一核对已登记成员，旧组条目可能遗漏 noFlash，不能只查摘要。"""
    size, members = gdata.get("groupSize"), gdata.get("tasks")
    if gdata.get("groupId") != task.get("groupId") or type(size) is not int or not 2 <= size <= 32:
        raise ValueError("invalid_group")
    if size != task.get("groupSize"):
        raise ValueError("group_size_mismatch")
    if not isinstance(members, dict) or not members or len(members) > size:
        raise ValueError("invalid_group_members")
    caller = _group_caller(gdata, task)
    strict = bool(gdata.get("noFlash")) or bool(task.get("noFlash"))
    safe_default = bool(gdata.get("defaultNonAtomicSafe")) or bool(task.get("defaultNonAtomicSafe") is True)
    for tid, entry in members.items():
        if not re.fullmatch("[a-f0-9]{32}", tid) or not isinstance(entry, dict):
            raise ValueError("invalid_group_members")
        try:
            member = load_task(tid)
        except (ValueError, OSError, AttributeError) as exc:
            raise ValueError("group_member_unavailable") from exc
        if member.get("groupId") != gdata["groupId"] or member.get("groupSize") != size:
            raise ValueError("invalid_group_members")
        if (member.get("callerAgent"), member.get("callerSession")) != caller:
            raise ValueError("group_caller_mismatch")
        if not isinstance(entry.get("target"), str) or not isinstance(entry.get("status"), str):
            raise ValueError("invalid_group_members")
        if entry["status"] in _MEMBER_END:
            target = f"{member.get('targetAgent')}:{member.get('targetSession')}"
            if entry["target"] != target or (tid != task["task"] and member.get("status") not in _MEMBER_END | {"barrier_waiting"}):
                raise ValueError("invalid_group_members")
        strict = strict or bool(entry.get("noFlash")) or member.get("noFlash") is not False
        safe_default = safe_default or bool(entry.get("defaultNonAtomicSafe") is True) or bool(member.get("defaultNonAtomicSafe") is True)
    gdata["noFlash"] = strict
    gdata["defaultNonAtomicSafe"] = safe_default


def _save_group(path: Path, gdata: dict[str, Any]) -> None:
    atomic_write(path, (json.dumps(gdata, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def _register_prepared(task: dict[str, Any]) -> None:
    """两个登记入口共用同一个组锁。写完成员再发布索引，避免其他进程看到半个组。"""
    key = task["task"]
    gid = task.get("groupId")
    if not gid:
        (dispatches_root() / key).mkdir(mode=0o700)
        save_task(task, "prepared")
        return
    gdir = group_folder(gid)
    with locked(gdir):
        path = gdir / "group.json"
        if path.exists():
            group = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(group, dict):
                raise ValueError("invalid_group")
            if group.get("woken") or group.get("completedAt") or group.get("wakeTask"):
                raise ValueError("group_already_completed")
            _inspect_group_members_on_disk(group, task)
            if len(group["tasks"]) >= group["groupSize"]:
                raise ValueError("group_full")
        else:
            group = {
                "groupId": gid, "groupSize": task["groupSize"],
                "caller": f"{task['callerAgent']}:{task['callerSession']}",
                "callerAgent": task["callerAgent"], "callerSession": task["callerSession"],
                **{k: task[k] for k in _GROUP_ROUTE},
                "noFlash": task["noFlash"],
                "defaultNonAtomicSafe": bool(task.get("defaultNonAtomicSafe") is True),
                "tasks": {}, "woken": False,
                "wakeDelivered": False, "receiptVerified": False, "createdAt": int(time.time()),
            }
        group["tasks"][key] = {
            "target": f"{task['targetAgent']}:{task['targetSession'] or 'acp'}",
            "status": "prepared", "event": None, "noFlash": task["noFlash"],
            "defaultNonAtomicSafe": bool(task.get("defaultNonAtomicSafe") is True),
        }
        (dispatches_root() / key).mkdir(mode=0o700)
        save_task(task, "prepared")
        _save_group(path, group)


def _sync_group_delivery_state(group_id: str, wake_res: dict[str, Any]) -> None:
    """动作、排队和原会话实收分开记。显式通知模式可结束等待，但不冒充原会话实收。"""
    gdir = group_folder(group_id)
    with locked(gdir):
        path = gdir / "group.json"
        if not path.is_file():
            return
        group = json.loads(path.read_text(encoding="utf-8"))
        if group.get("wakeTask") != wake_res["task"]:
            return
        action = wake_res.get("wakeStatus") or wake_res.get("status")
        state = wake_res.get("deliveryState") or ("notified" if action == "notified" else "submitted_unconfirmed")
        verified = wake_res.get("receiptVerified") is True and state == "delivered_verified"
        settled = verified or (state == "notified" and action == "notified" and wake_res.get("wakeChannel") == "notify")
        group.update(
            woken=settled, wakeDelivered=verified, wakeStatus=action,
            deliveryStatus=state, deliveryState=state, receiptVerified=verified,
            receiptDetail=wake_res.get("receiptDetail"), receiptAnchor=wake_res.get("receiptAnchor"),
            autoResendAllowed=bool(wake_res.get("autoResendAllowed")) and not settled,
        )
        _save_group(path, group)
    # 取兄弟任务锁前必须先释放组锁，避免与末位完成/取消并发时锁顺序反转。
    if settled:
        _finalize_barrier_siblings(group_id, exclude_task_id=wake_res["task"])


def _prepare_group_wake(task: dict[str, Any], member_status: Optional[str] = None) -> Optional[str]:
    """首次完成与显式复核在同一道门前核对归属。缺组、混组、缺成员都不可降级成单人投递。"""
    gid, key = task["groupId"], task["task"]
    gdir = group_folder(gid)
    with locked(gdir):
        path = gdir / "group.json"
        group = None
        try:
            if not path.is_file():
                raise ValueError("group_not_found")
            group = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(group, dict):
                raise ValueError("invalid_group")
            _inspect_group_members_on_disk(group, task)
            members = group["tasks"]
            if member_status is not None and group.get("wakeTask"):
                # 已分配给其他成员则绝不重复发送；若就是本成员且尚未发生任何发送动作（断电在分配与发送之间），允许安全续传
                if group.get("wakeTask") != key or group.get("woken"):
                    return None
                if task.get("sendAttemptedAt") or task.get("lastWakeMessage") or task.get("receiptBaseline"):
                    return None
            if key not in members or group.get("wakeTask") not in (None, key):
                raise ValueError("invalid_group_members")
            if member_status is not None:
                # 即使首次动作不确定也不能重开 Barrier 或发第二版摘要；仅允许已分配给自己且从未发送的断点安全续传
                if group.get("woken"):
                    return None
                if group.get("completedAt") and group.get("wakeTask") != key:
                    return None
                entry = members[key]
                entry.update(
                    target=f"{task['targetAgent']}:{task['targetSession']}",
                    status=member_status, event=task.get("event") or member_status,
                    replySequence=task.get("replySequence"),
                    noFlash=bool(entry.get("noFlash") or task.get("noFlash")),
                )
                if task.get("executionIssue"):
                    entry["executionIssue"] = task["executionIssue"]
            if len(members) != group["groupSize"] or not all(e["status"] in _MEMBER_END for e in members.values()):
                if member_status is None:
                    raise ValueError("group_incomplete")
                save_task(task, "barrier_waiting" if member_status == "done" else member_status)
                _save_group(path, group)
                return None
            message = _render_group_notice(group)
            if member_status is None and task.get("lastWakeMessage") and task["lastWakeMessage"] != message:
                raise ValueError("group_message_mismatch")
        except (OSError, ValueError) as exc:
            reason = str(exc) if isinstance(exc, ValueError) and not isinstance(exc, json.JSONDecodeError) else "invalid_group"
            if isinstance(group, dict) and group.get("groupId") == gid:
                group.update(wakeBlocked=reason, woken=False, wakeDelivered=False, wakeStatus="deferred_window_mismatch",
                             receiptVerified=False,
                             deliveryStatus="deferred", deliveryState="deferred", receiptDetail=reason,
                             receiptAnchor=None, autoResendAllowed=False)
                _save_group(path, group)
            task.pop("wakeStatus", None)
            save_task(task, "deferred_window_mismatch", detail=reason, deliveryState="deferred",
                      receiptVerified=False, receiptDetail=reason, receiptAnchor=None, autoResendAllowed=False)
            return None

        was_unset = group.get("wakeTask") is None
        group.pop("wakeBlocked", None)
        group["wakeTask"] = key
        group.setdefault("completedAt", int(time.time()))
        if member_status is not None or was_unset:
            group.update(woken=False, wakeDelivered=False, receiptVerified=False, deliveryStatus="sending")
        _save_group(path, group)
        task["noFlash"] = group["noFlash"]
        task["defaultNonAtomicSafe"] = bool(group.get("defaultNonAtomicSafe") is True)
        task.update({k: group[k] for k in _GROUP_ROUTE if group.get(k) is not None})
        return message


def _record_barrier_member_and_maybe_wake(task: dict[str, Any], member_status: str = "done") -> bool:
    """登记 Barrier 成员状态并在齐组时触发唯一一次组通知；返回是否实际执行了通知发送。"""
    if not task.get("groupId"):
        if member_status == "done":
            _deliver_wake(task)
            return True
        save_task(task, member_status)
        return False
    message = _prepare_group_wake(task, member_status)
    if message is not None:
        result = _deliver_wake(task, custom_message=message)
        _sync_group_delivery_state(task["groupId"], result)
        return True
    return False


def _complete_with_barrier_or_wake(task: dict[str, Any]) -> bool:
    return _record_barrier_member_and_maybe_wake(task, member_status="done")


def confirm(key: str, caller_spec: Optional[str] = None, no_launch: bool = False) -> dict[str, Any]:
    allowed = _all_known_agents() | {"cli", "mcp"}
    caller_check = protocol.parse_endpoint(caller_spec, allowed) if (caller_spec and caller_spec != "auto") else None
    with locked(task_folder(key)):
        task = load_task(key, caller_check=caller_check)
        status = task["status"]
        if status in FINAL_STATUSES:
            return public_view(task)
        if status == "prepared":
            user_cfg = cfg_mod.load_config()
            t_pol = cfg_mod.evaluate_route_policy(task["targetAgent"], requested_mode="auto", entry_kind="confirm", cfg=user_cfg)
            if not t_pol["allowed"]:
                raise ValueError(t_pol["blockedReason"])
            # 无论是否存在 config.json，外部同文/同标记消息绝不归 Synapse 管理：
            # confirm 前必须存在由 Synapse 实际投递并记录的提交证明（dispatchDelivery.submitObserved == True）。
            dd = task.get("dispatchDelivery")
            if not (isinstance(dd, dict) and dd.get("submitObserved") is True):
                raise ValueError("unsent_prepared_task_not_dispatched_by_synapse")
            adapter = adapters.REGISTRY.get(task["targetAgent"])
            task["binding"] = adapter.bind(task)
            if task.get("conversationId") and task.get("dispatchMessageId"):
                conv_mod.update_message_receipt(
                    str(task["conversationId"]),
                    str(task["dispatchMessageId"]),
                    {
                        "status": "watching",
                        "deliveryState": "delivered_verified",
                        "receiptVerified": True,
                        "receiptDetail": "task_confirmed_bound",
                        "receiptAnchor": task["binding"].get("anchor"),
                    },
                )
        if status in {"watching", "starting", "working"}:
            with worker_lock(task_folder(key)) as acquired:
                if not acquired:
                    return public_view(task)
        if task.get("returnVia") == "inline":
            # 显式原请求直返单任务：不新建 launchd/后台监听常驻服务，由同发起会话在 result(waitSeconds=...) 中直接等待并读取终答
            task.pop("inlineReturnedAt", None)
            save_task(
                task,
                "watching",
                deliveryPhase="waiting_inline",
                deliveryState="waiting_inline",
                inlineReady=False,
                inlineReturned=False,
                inlineWaitClaimed=True,
                receiptVerified=False,
            )
            return public_view(task)
        if task.get("returnVia") == "auto":
            task.pop("inlineReturnedAt", None)
            task["inlineReady"] = False
            task["inlineReturned"] = False
        if no_launch or os.environ.get("SYNAPSE_DISABLE_LAUNCHCTL"):
            save_task(task, "watching")
            return public_view(task)
        save_task(task, "starting")
        try:
            launch_watcher(task)
        except Exception as exc:
            save_task(task, "launch_failed", issue=type(exc).__name__)
            raise
        return public_view(task)


def status_of(key: str) -> dict[str, Any]:
    path = task_folder(key)
    with locked(path):
        task = load_task(key)
        view = public_view(task)
        if task["status"] in {"starting", "watching", "working"}:
            view["workerActive"] = worker_lock_active(path)
        view["recovery"] = diagnose_task_recovery(task, path)
        return view


def group_status(group_id: str) -> dict[str, Any]:
    gdir = group_folder(group_id)
    with locked(gdir):
        gfile = gdir / "group.json"
        if not gfile.is_file():
            raise ValueError("group_not_found")
        return json.loads(gfile.read_text(encoding="utf-8"))


def cancel_task(key: str) -> dict[str, Any]:
    with locked(task_folder(key)):
        task = load_task(key)
        was_active = task["status"] not in FINAL_STATUSES
        if "binding" in task and not _is_inline_claimed_task(task) and sys.platform == "darwin" and not os.environ.get("SYNAPSE_DISABLE_LAUNCHCTL"):
            service = _service_domain() + "/" + _service_label(key)
            _run(["launchctl", "bootout", service])
        if was_active:
            task["event"] = "cancelled"
            if task.get("groupId"):
                # 先原子落盘取消终态再进入组通知，避免断电在 _deliver_wake 前留下 watching 状态被恢复复活
                save_task(task, "cancelled", event="cancelled")
                _record_barrier_member_and_maybe_wake(task, member_status="cancelled")
            else:
                save_task(task, "cancelled")
            if task.get("conversationId") and task.get("dispatchMessageId"):
                conv_mod.update_message_receipt(
                    str(task["conversationId"]),
                    str(task["dispatchMessageId"]),
                    {
                        "status": "cancelled",
                        "deliveryState": "cancelled",
                        "receiptVerified": False,
                        "receiptDetail": "task_cancelled",
                    },
                )
        return public_view(load_task(key))


def _record_send_message(
    desc: dict[str, Any],
    clean_text: str,
    receipt: dict[str, Any],
    allowed: set[str],
    caller_spec: Optional[str] = None,
    title: Optional[str] = None,
) -> None:
    """将单向 synapse_send / synapse send 记为轻量交互记录（供任务监控台更新最近交互时间与消息计数）。
    - 若正文以 `[synapse:<32hex>]` 开头且对应派单目录已存在，说明本次 send 是在投递该派单正文，不另建 `send-*` 防止 prepare+send 双计；
    - 优先采信显式 `caller_spec`（`--from` / `from`），否则自动探测环境会话；
    - 不启动监听、不影响 Barrier/list_tasks（32 位 hex 派单列表），写入失败不影响主投递返回。"""
    try:
        send_id = str(desc.get("task") or "").strip()
        if not re.fullmatch(r"send-[a-f0-9]{12}", send_id):
            return
        m_marker = re.match(r"^\[synapse:([a-f0-9]{32})\]", clean_text)
        if m_marker and (dispatches_root() / m_marker.group(1) / "task.json").is_file():
            return
        if caller_spec and caller_spec != "auto":
            caller_agent, caller_session = protocol.parse_endpoint(caller_spec, allowed | {"cli", "mcp"})
        else:
            detected = protocol.detect_caller_endpoint(allowed)
            caller_agent, caller_session = detected if detected else ("cli", "local")
        now = int(time.time())
        disp_sum, full_sum = summary_mod.extract_work_summary(clean_text, explicit_title=title)
        root = dispatches_root()
        home_root().mkdir(mode=0o700, parents=True, exist_ok=True)
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        _private_dir(root)
        sdir = root / send_id
        sdir.mkdir(mode=0o700, exist_ok=True)
        os.chmod(sdir, 0o700)
        rec: dict[str, Any] = {
            "task": send_id,
            "protocol": "agent-synapse-v1",
            "mode": "send",
            "callerAgent": caller_agent,
            "callerSession": caller_session,
            "targetAgent": desc.get("targetAgent", ""),
            "targetSession": desc.get("targetSession", ""),
            "wakeMode": desc.get("wakeMode", "auto"),
            "resolvedWakeMode": desc.get("resolvedWakeMode", ""),
            "status": str(receipt.get("status") or "unknown"),
            "deliveryState": receipt.get("deliveryState"),
            "receiptVerified": bool(receipt.get("receiptVerified", False)),
            "createdAt": now,
            "updatedAt": now,
        }
        if desc.get("conversationId"):
            rec["conversationId"] = desc["conversationId"]
        if desc.get("messageId"):
            rec["messageId"] = desc["messageId"]
        if desc.get("replyToMessageId"):
            rec["replyToMessageId"] = desc["replyToMessageId"]
        if desc.get("routePolicy"):
            rec["routePolicy"] = desc["routePolicy"]
        if disp_sum:
            rec["summary"] = disp_sum
            rec["prompt"] = disp_sum
            if full_sum:
                rec["summaryFull"] = full_sum
        if title and full_sum:
            rec["title"] = full_sum
        atomic_write(sdir / "task.json", (json.dumps(rec, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    except Exception:
        return


def send_message(
    target_spec: str,
    text: str,
    *,
    caller_spec: Optional[str] = None,
    mode: str = "auto",
    app_name: Optional[str] = None,
    window_title: Optional[str] = None,
    pane_id: Optional[str] = None,
    tab_id: Optional[str] = None,
    tty_name: Optional[str] = None,
    min_idle_seconds: Optional[float] = None,
    no_flash: bool = False,
    title: Optional[str] = None,
    conversation_id: Optional[str] = None,
    reply_to: Optional[str] = None,
    new_conversation: bool = False,
    topic: Optional[str] = None,
    idempotency_key: Optional[str] = None,
    launch_if_closed: bool = True,
    launch_app_path: Optional[str] = None,
    launch_args: Optional[list[str]] = None,
    strict_atomic: bool = False,
) -> dict[str, Any]:
    """向指定 Agent 会话发送一条单向消息或通知（支持同一对话多轮双向通信、路由硬约束与受控冷启动）。"""
    clean_text = (text or "").strip()
    if not clean_text:
        raise ValueError("empty_message")
    allowed = _all_known_agents()
    target_agent, target_session = protocol.parse_endpoint(target_spec, allowed)

    needs_conv_auth = bool(conversation_id or reply_to or new_conversation or topic)
    if caller_spec and caller_spec != "auto":
        try:
            actual_caller_agent, actual_caller_session = protocol.parse_endpoint(caller_spec, allowed | {"cli", "mcp"})
        except ValueError:
            if needs_conv_auth:
                raise
            parts = str(caller_spec).split(":", 1)
            actual_caller_agent = parts[0].strip().lower() if parts else "cli"
            actual_caller_session = parts[1].strip() if len(parts) > 1 else "local"
    else:
        detected = protocol.detect_caller_endpoint(allowed)
        actual_caller_agent, actual_caller_session = detected if detected else ("cli", "local")

    # 1. 对话归属与参与方访问控制（在任何外部副作用前拦截非参与方）
    resolved_conv_id: Optional[str] = None
    resolved_reply_to: Optional[str] = None
    if reply_to:
        conv_found, _ = conv_mod.find_message(reply_to, viewer_agent=actual_caller_agent, viewer_session=actual_caller_session)
        resolved_conv_id = conv_found["conversationId"]
        if conversation_id and conversation_id != resolved_conv_id:
            raise ValueError("conversation_mismatch")
        conv_mod.ensure_participant_access(
            resolved_conv_id,
            from_agent=actual_caller_agent,
            from_session=actual_caller_session,
            to_agent=target_agent,
            to_session=target_session,
        )
        resolved_reply_to = reply_to
    elif conversation_id:
        conv_mod.ensure_participant_access(
            conversation_id,
            from_agent=actual_caller_agent,
            from_session=actual_caller_session,
            to_agent=target_agent,
            to_session=target_session,
        )
        resolved_conv_id = conversation_id

    # 2. 全局用户配置路由硬检查（优先于任何参数与副作用）
    user_cfg = cfg_mod.load_config()
    eff_min_idle = user_cfg["minIdleSeconds"] if min_idle_seconds is None else max(0.0, float(min_idle_seconds))
    eff_idle_timeout = float(user_cfg.get("idleTimeoutSeconds", 12.0))
    target_policy = cfg_mod.evaluate_route_policy(
        target_agent,
        requested_mode=mode,
        requested_app=app_name,
        entry_kind="send",
        cfg=user_cfg,
    )
    resolved_mode = target_policy["effectiveMode"]
    eff_target_app = target_policy["effectiveApp"]
    send_id = f"send-{uuid.uuid4().hex[:12]}"

    # 3. 若归属对话，先原子建对话并在对话文件锁下完成占位或幂等去重（防止并发双发与重试遗留旧 taskId）
    if resolved_conv_id is None and (new_conversation or (topic and topic.strip())):
        created_conv = conv_mod.create_conversation(
            from_agent=actual_caller_agent,
            from_session=actual_caller_session,
            to_agent=target_agent,
            to_session=target_session,
            topic=topic or title,
        )
        resolved_conv_id = created_conv["conversationId"]

    msg_entry: Optional[dict[str, Any]] = None
    if resolved_conv_id:
        msg_kind = "notify" if resolved_mode == "notify" else "message"
        msg_entry, deduplicated = conv_mod.reserve_or_dedup_message(
            resolved_conv_id,
            from_agent=actual_caller_agent,
            from_session=actual_caller_session,
            to_agent=target_agent,
            to_session=target_session,
            body_text=clean_text,
            kind=msg_kind,
            reply_to_message_id=resolved_reply_to,
            task_id=send_id,
            explicit_title=title,
            route_policy=target_policy,
            idempotency_key=idempotency_key,
        )
        if deduplicated:
            return {
                "to": f"{target_agent}:{target_session}",
                "from": f"{actual_caller_agent}:{actual_caller_session}",
                "conversationId": resolved_conv_id,
                "messageId": msg_entry["messageId"],
                "replyToMessageId": msg_entry.get("replyToMessageId"),
                "taskId": msg_entry.get("taskId"),
                "deduplicated": True,
                "status": msg_entry.get("status"),
                "deliveryState": msg_entry.get("deliveryState"),
                "receiptVerified": bool(msg_entry.get("receiptVerified", False)),
                "receiptDetail": msg_entry.get("receiptDetail", ""),
                "receiptAnchor": msg_entry.get("receiptAnchor"),
                "wakeChannel": msg_entry.get("wakeChannel", ""),
                "routePolicy": msg_entry.get("routePolicy"),
            }

    desc: dict[str, Any] = {
        "task": send_id,
        "callerAgent": target_agent,
        "callerSession": target_session,
        "targetAgent": target_agent,
        "targetSession": target_session,
        "notifyFromAgent": actual_caller_agent,
        "notifyFromSession": actual_caller_session,
        "notifyToAgent": target_agent,
        "notifyToSession": target_session,
        "wakeMode": mode,
        "resolvedWakeMode": resolved_mode,
        "routePolicy": target_policy,
        "callerApp": eff_target_app,
        "callerWindow": window_title or "",
        "callerPane": pane_id or "",
        "callerTab": tab_id or "",
        "callerTty": tty_name or "",
        "callerSendKey": "return",
        "minIdleSeconds": eff_min_idle,
        "idleTimeoutSeconds": eff_idle_timeout,
        "noFlash": bool(no_flash),
        "launchIfClosed": bool(launch_if_closed),
        "strictAtomic": bool(strict_atomic),
    }
    if resolved_conv_id and msg_entry is not None:
        desc["conversationId"] = resolved_conv_id
        desc["messageId"] = msg_entry["messageId"]
        if resolved_reply_to:
            desc["replyToMessageId"] = resolved_reply_to
    if launch_app_path:
        desc["launchAppPath"] = launch_app_path
    if launch_args:
        desc["launchArgs"] = list(launch_args)

    if not target_policy["allowed"]:
        receipt: dict[str, Any] = {
            "status": "route_blocked",
            "wakeChannel": "route_policy",
            "issue": target_policy["blockedReason"],
            "deliveryState": "rejected",
            "receiptVerified": False,
            "receiptDetail": target_policy["blockedReason"],
            "receiptAnchor": None,
            "autoResendAllowed": False,
            "submitObserved": False,
            "routePolicy": target_policy,
        }
    else:
        receipt = adapters.wake_caller(desc, clean_text)

    _record_send_message(desc, clean_text, receipt, allowed, caller_spec=f"{actual_caller_agent}:{actual_caller_session}", title=title)
    _save_one_way_receipt(desc, clean_text, receipt)
    _maybe_record_prepared_dispatch_delivery(target_agent, target_session, clean_text, send_id, receipt)
    if resolved_conv_id and msg_entry is not None:
        conv_mod.update_message_receipt(
            resolved_conv_id,
            msg_entry["messageId"],
            {"taskId": send_id, **receipt},
        )
    out: dict[str, Any] = {
        "to": f"{target_agent}:{target_session}",
        "from": f"{actual_caller_agent}:{actual_caller_session}",
        "resolvedMode": resolved_mode,
        "routePolicy": target_policy,
        **receipt,
    }
    if resolved_conv_id:
        out["conversationId"] = resolved_conv_id
    if msg_entry is not None:
        out["messageId"] = msg_entry["messageId"]
    if resolved_reply_to:
        out["replyToMessageId"] = resolved_reply_to
    return out


def reply_message(
    message_id: str,
    text: str,
    *,
    caller_spec: Optional[str] = None,
    mode: str = "auto",
    app_name: Optional[str] = None,
    window_title: Optional[str] = None,
    pane_id: Optional[str] = None,
    tab_id: Optional[str] = None,
    tty_name: Optional[str] = None,
    min_idle_seconds: Optional[float] = None,
    no_flash: bool = False,
    title: Optional[str] = None,
    idempotency_key: Optional[str] = None,
) -> dict[str, Any]:
    """在同一对话内回复指定消息：方向按本轮实际发送者翻转，无须另建孤立任务，普通通知不自动触发无限回复。"""
    allowed = _all_known_agents()
    if caller_spec and caller_spec != "auto":
        sender_agent, sender_session = protocol.parse_endpoint(caller_spec, allowed | {"cli", "mcp"})
    else:
        detected = protocol.detect_caller_endpoint(allowed)
        if not detected:
            raise ValueError("missing_caller_endpoint")
        sender_agent, sender_session = detected

    conv, target_msg = conv_mod.find_message(message_id, viewer_agent=sender_agent, viewer_session=sender_session)
    orig_from = (str(target_msg.get("fromAgent") or ""), str(target_msg.get("fromSession") or ""))
    orig_to = (str(target_msg.get("toAgent") or ""), str(target_msg.get("toSession") or ""))
    sender_pair = (sender_agent, sender_session)
    if sender_pair == orig_to and orig_from[0]:
        dest_agent, dest_session = orig_from
    elif sender_pair == orig_from and orig_to[0]:
        dest_agent, dest_session = orig_to
    else:
        others = [
            (str(p.get("agent") or ""), str(p.get("session") or ""))
            for p in conv.get("participants") or []
            if (str(p.get("agent") or ""), str(p.get("session") or "")) != sender_pair
        ]
        if len(others) != 1:
            raise ValueError("ambiguous_reply_target")
        dest_agent, dest_session = others[0]

    return send_message(
        target_spec=f"{dest_agent}:{dest_session}",
        text=text,
        caller_spec=f"{sender_agent}:{sender_session}",
        mode=mode,
        app_name=app_name,
        window_title=window_title,
        pane_id=pane_id,
        tab_id=tab_id,
        tty_name=tty_name,
        min_idle_seconds=min_idle_seconds,
        no_flash=no_flash,
        title=title,
        conversation_id=conv["conversationId"],
        reply_to=message_id,
        idempotency_key=idempotency_key,
    )


def _maybe_record_prepared_dispatch_delivery(
    target_agent: str,
    target_session: str,
    clean_text: str,
    send_id: str,
    receipt: dict[str, Any],
) -> None:
    """当 Synapse 经 send_message 实际向目标提交带有 [synapse:<task>] 标记的派单正文时，
    在对应 prepared 任务上写入产品投递证明，供 confirm 校验来源（绝不允许未投递准备单被外部同文激活）。"""
    m = re.match(r"^\[synapse:([0-9a-f]{32})\]\n\n(.*)", clean_text, flags=re.DOTALL)
    if not m:
        return
    if not (
        receipt.get("submitObserved") is True
        or receipt.get("receiptVerified") is True
        or receipt.get("deliveryState") in {"delivered_verified", "queued"}
    ):
        return
    task_key = m.group(1)
    tdir = dispatches_root() / task_key
    tpath = tdir / "task.json"
    if not tpath.is_file():
        return
    try:
        with locked(tdir):
            trec = load_task(task_key)
            if (
                trec.get("status") == "prepared"
                and trec.get("targetAgent") == target_agent
                and trec.get("targetSession") == target_session
                and trec.get("sha256") == protocol.digest(clean_text)
            ):
                ch = str(receipt.get("wakeChannel") or "")
                trec["dispatchDelivery"] = {
                    "via": ch,
                    "receiptId": str(receipt.get("receiptId") or send_id),
                    "submitObserved": True,
                    "composerChannel": ch.startswith("app"),
                    "at": int(time.time()),
                }
                trec["updatedAt"] = int(time.time())
                atomic_write(tpath, json.dumps(trec, ensure_ascii=False, indent=2).encode("utf-8"))
    except Exception:
        return


def _save_one_way_receipt(desc: dict[str, Any], message: str, receipt: dict[str, Any]) -> None:
    """单向投递复核只存正文摘要及原始水位，独立于监控台的轻量预览，不创建监听任务。"""
    if not receipt.get("receiptBaseline"):
        return
    key = desc["task"]
    path = dispatches_root() / key
    try:
        _private_dir(path)
        saved = {
            "receiptId": key, "agent": desc["targetAgent"], "session": desc["targetSession"],
            "receiptBaseline": receipt["receiptBaseline"], "status": receipt["status"],
            "expectedSha256": protocol.digest(receipt_mod.normalize_message_body(message)),
            "submitObserved": bool(receipt.get("submitObserved", False)),
            "wakeChannel": str(receipt.get("wakeChannel") or ""),
        }
        if receipt.get("queueId"):
            saved["queueId"] = receipt["queueId"]
        if desc.get("conversationId"):
            saved["conversationId"] = desc["conversationId"]
        if desc.get("messageId"):
            saved["messageId"] = desc["messageId"]
        if receipt.get("fallbackNotificationId"):
            saved["fallbackNotificationId"] = str(receipt["fallbackNotificationId"])
        atomic_write(path / "receipt.json", json.dumps(saved).encode("utf-8"))
    except OSError:
        return
    receipt["receiptId"] = key


def _recheck_one_way(key: str) -> dict[str, Any]:
    """单向回执句柄没有重发路径。未消费的原生队列号也可用于定位，歧义时拒绝猜测。"""
    root = dispatches_root()
    _private_dir(root)
    if not key.startswith("send-"):
        matches = []
        for path in root.glob("send-*/receipt.json"):
            if re.fullmatch("send-[a-f0-9]{12}", path.parent.name):
                _private_dir(path.parent)
                if json.loads(path.read_text(encoding="utf-8")).get("queueId") == key:
                    matches.append(path.parent.name)
        if len(matches) != 1:
            raise ValueError("ambiguous_queue_id" if matches else "invalid_task")
        key = matches[0]
    directory = root / key
    _private_dir(directory)
    with locked(directory):
        path = directory / "receipt.json"
        saved = json.loads(path.read_text(encoding="utf-8"))
        if saved.get("receiptId") != key or not re.fullmatch("[0-9a-f]{64}", saved.get("expectedSha256", "")):
            raise ValueError("invalid_receipt")
        if saved.get("submitObserved") is False:
            # 超时、写中止或无驱动提交证据时，绝不按裸同文认领目标会话中可能来自外部的事件
            result: dict[str, Any] = {
                "deliveryState": "submitted_unconfirmed",
                "receiptVerified": False,
                "receiptDetail": "unproven_submit_cannot_claim_external_match",
                "receiptAnchor": None,
                "expectedSha256": saved["expectedSha256"],
                "autoResendAllowed": False,
            }
        else:
            ch = str(saved.get("wakeChannel") or "")
            # 兼容旧版未在 receipt.json 写入 wakeChannel 的已确认记录：
            # 仅当同一对话、同一消息且同一 taskId 已带有 receiptVerified=True 及明确 wakeChannel 时才沿用其已核验通道，
            # 绝不放宽对任何未确认旧记录的保护。
            if not ch and saved.get("conversationId") and saved.get("messageId"):
                try:
                    cobj = conv_mod.get_conversation(str(saved["conversationId"]))
                    for cm in cobj.get("messages") or []:
                        if (
                            cm.get("messageId") == saved["messageId"]
                            and cm.get("taskId") == key
                            and cm.get("receiptVerified") is True
                            and cm.get("wakeChannel")
                        ):
                            ch = str(cm["wakeChannel"])
                            break
                except Exception:
                    pass
            result = receipt_mod.verify_session_receipt(
                saved["agent"], saved["session"], saved["receiptBaseline"], "", adapters,
                claim_id=key, timeout=0, queued=saved["status"] == "queued",
                expected_sha=saved["expectedSha256"],
                composer_channel=ch.startswith("app"),
            )
        new_status = "woken" if result.get("receiptVerified") else saved["status"]
        if result.get("receiptVerified") is True:
            fb_id = saved.get("fallbackNotificationId")
            if isinstance(fb_id, str) and fb_id.startswith("synapse-fallback-") and not saved.get("fallbackNotificationDismissed"):
                if adapters.dismiss_macos_notification(fb_id):
                    saved["fallbackNotificationDismissed"] = True
                    atomic_write(path, json.dumps(saved).encode("utf-8"))
        if saved.get("conversationId") and saved.get("messageId"):
            conv_mod.update_message_receipt(
                str(saved["conversationId"]),
                str(saved["messageId"]),
                {"taskId": key, "status": new_status, **result},
            )
        task_path = directory / "task.json"
        if task_path.is_file():
            trec = json.loads(task_path.read_text(encoding="utf-8"))
            if isinstance(trec, dict):
                trec["status"] = new_status
                trec["deliveryState"] = result.get("deliveryState", trec.get("deliveryState"))
                trec["receiptVerified"] = bool(result.get("receiptVerified", False))
                trec["receiptDetail"] = result.get("receiptDetail", "")
                trec["receiptAnchor"] = result.get("receiptAnchor")
                if result.get("receiptMatchMode") is not None:
                    trec["receiptMatchMode"] = result.get("receiptMatchMode")
                trec["updatedAt"] = int(time.time())
                atomic_write(task_path, json.dumps(trec, ensure_ascii=False, indent=2).encode("utf-8"))
        return {"receiptId": key, "status": new_status, **result}


_PRE_SEND_RETRYABLE_DETAILS = {
    "deferred_busy",
    "preflight_draft_not_empty",
    "preflight_draft_has_attachments",
    "window_title_not_matched",
    "preflight_session_not_matched",
    "ambiguous_window_title",
    "no_composer_found",
    "no_ax_windows",
    "preflight_react_requires_active_window",
    "preflight_draft_check_unreadable",
    "preflight_window_hidden_no_flash",
    "app_not_running",
    "cold_start_failed",
    "missing_session_locator",
    "no_flash_enforced",
    "terminal_draft_not_empty",
    "stale_pane_id",
    "stale_tab_id",
    "pane_not_found",
    "ambiguous_terminal_pane",
    "missing_terminal_locator",
    "plain_shell_not_agent",
    "target_process_exited",
    "agent_process_mismatch",
    "terminal_state_unverifiable",
    "session_mismatch",
    "session_binding_unverifiable",
    "unknown_target_session",
    "terminal_bg_unavailable",
    "terminal_bg_unsupported_host",
    "cli_unsupported_for_caller",
    "unknown_wake_mode",
}

_PRE_SEND_NOT_QUEUED_ISSUES = {
    "focus_failed",
    "missing_codex",
    "daemon_unavailable",
    "missing_agy",
    "missing_claude",
    "missing_gemini",
    "notification_failed",
    "missing_gui_bin_or_app",
}

_PRE_SEND_NON_RETRYABLE_DETAILS = {
    "preflight_shared_editor_non_atomic_submit",
    "preflight_cold_start_focus_risk_no_flash",
    "preflight_windowless_reopen_focus_risk_no_flash",
    "cold_start_focus_stolen_no_flash",
    "cli_session_binding_unsupported",
    "group_caller_mismatch",
    "group_size_mismatch",
    "group_not_found",
    "invalid_group",
    "invalid_group_members",
    "group_member_unavailable",
    "group_incomplete",
    "group_message_mismatch",
    "group_provenance_unverified",
}

_NON_RETRYABLE_COLD_SUBCODES = {
    "launch_focus_stolen_no_flash",
    "cold_start_focus_stolen_no_flash",
    "preflight_cold_start_focus_risk_no_flash",
    "preflight_windowless_reopen_focus_risk_no_flash",
    "focus_evidence_unverified",
    "contradictory_launch_state",
    "invalid_window_count",
    "invalid_action",
    "invalid_detail",
    "contradictory_exit_code",
    "bundle_mismatch",
    "app_mismatch",
    "app_bundle_not_found",
    "missing_pid",
    "missing_launch_proof",
    "launch_timeout",
    "rpc_response_lost",
    "rpc_write_partial",
    "launch_parse_failed",
}


def _strip_notify_failed_suffix(code: str) -> str:
    return code[:-len("_notify_failed")] if code.endswith("_notify_failed") else code


def _is_non_retryable_cold_start_record(rec: dict[str, Any]) -> bool:
    """识别禁止自动/重复重发的冷启动记录（兼容旧长驻 MCP 误写 autoResendAllowed=true 的落盘记录）。"""
    if rec.get("focusStolen") is True:
        return True
    cold = rec.get("coldStart")
    if isinstance(cold, dict):
        if cold.get("focusStolen") is True or cold.get("activationObserved") is True:
            return True
        cdet = str(cold.get("detail") or "").strip()
        if (
            cdet in _NON_RETRYABLE_COLD_SUBCODES
            or "focus_stolen" in cdet
            or "focus_risk" in cdet
            or "focus_unverified" in cdet
            or "focus_evidence_unverified" in cdet
        ):
            return True
        if rec.get("noFlash") is True and cold.get("ok") is True and (
            cold.get("focusStolen") is not False or cold.get("activationObserved") is not False
        ):
            return True
    for k in ("detail", "receiptDetail", "wakeIssue", "issue"):
        val = _strip_notify_failed_suffix(str(rec.get(k) or "").strip())
        if not val:
            continue
        if (
            val in _NON_RETRYABLE_COLD_SUBCODES
            or "focus_stolen" in val
            or "focus_risk" in val
            or "focus_unverified" in val
            or "focus_evidence_unverified" in val
        ):
            return True
        if val.startswith("cold_start_failed:"):
            sub = val.split(":", 1)[1].strip()
            if (
                sub in _NON_RETRYABLE_COLD_SUBCODES
                or "focus_stolen" in sub
                or "focus_risk" in sub
                or "focus_unverified" in sub
                or "focus_evidence_unverified" in sub
            ):
                return True
    return False


def _is_valid_cold_start_pre_send_code(code: str) -> bool:
    clean = _strip_notify_failed_suffix(code)
    if clean in {"preflight_cold_start_focus_risk_no_flash", "preflight_windowless_reopen_focus_risk_no_flash", "cold_start_focus_stolen_no_flash"}:
        return True
    if clean.startswith("cold_start_failed:"):
        sub = clean.split(":", 1)[1].strip()
        if sub in {"launch_timeout", "rpc_response_lost", "rpc_write_partial", "launch_parse_failed"}:
            return False
        return bool(sub)
    return False


def _is_confirmed_pre_send_deferred(task: dict[str, Any]) -> bool:
    """判断任务是否确凿处于写入前安全退避态。此类任务绝不允许认领外部同文消息。"""
    if task.get("receiptVerified"):
        return False
    st = str(task.get("status") or "")
    if st in {"sending", "unknown", "woken", "queued"} or task.get("wakeStatus") in {"woken", "queued"}:
        return False
    if task.get("deliveryState") != "deferred":
        return False
    allowed = set(_PRE_SEND_RETRYABLE_DETAILS) | _PRE_SEND_NOT_QUEUED_ISSUES | _PRE_SEND_NON_RETRYABLE_DETAILS
    if task.get("wakeChannel") == "tui_terminal":
        allowed.update(("draft_not_empty", "draft_check_unreadable"))
    det = str(task.get("detail") or "").strip()
    iss = str(task.get("wakeIssue") or ("" if task.get("executionIssue") else task.get("issue")) or "").strip()
    rdet = str(task.get("receiptDetail") or "").strip()
    fields = [f for f in (det, iss, rdet) if f]
    if not fields:
        return False
    for f in fields:
        if f not in allowed and _strip_notify_failed_suffix(f) not in allowed and not _is_valid_cold_start_pre_send_code(f):
            return False
    return True


def _legacy_task_allows_resend(task: dict[str, Any]) -> bool:
    """严格白名单判断任务是否允许重新发送（不盲信旧 R4/旧长驻 MCP 写入的 autoResendAllowed=true，也不放行无 detail 的旧 R3 未知态）：
    仅当明确属于发送前可重试安全退避或已知发送前失败（如 focus_failed / missing_codex / 无夺焦冷启输入框暂未就绪）时才允许重新发送。"""
    if task.get("autoResendAllowed") is False or task.get("receiptBaseline") or task.get("receiptVerified"):
        return False
    if _is_non_retryable_cold_start_record(task):
        return False
    if task.get("deliveryState") not in (None, "deferred"):
        return False
    pre_send_only_details = set(_PRE_SEND_RETRYABLE_DETAILS)
    pre_send_not_queued_issues = _PRE_SEND_NOT_QUEUED_ISSUES
    st = task.get("status")
    det = str(task.get("detail") or "").strip()
    # 严格区分执行错误（executionIssue）与投递错误（wakeIssue），避免执行失败成员在解除草稿后无法重试
    iss = str(task.get("wakeIssue") or ("" if task.get("executionIssue") else task.get("issue")) or "").strip()
    rdet = str(task.get("receiptDetail") or "").strip()

    # 旧 TUI 的独立草稿检查先于任何写入；旧桌面合并调用里的同名信号则可能已经写过。
    if task.get("wakeChannel") == "tui_terminal":
        pre_send_only_details.update(("draft_not_empty", "draft_check_unreadable"))
    # 若存在非空的未知错误码（如旧 R4 遗留的 transport_uncertain），即使 autoResendAllowed=true 也拒绝重发
    for field_val in (det, iss, rdet):
        if field_val:
            base_val = _strip_notify_failed_suffix(field_val)
            is_retryable_cold_sub = (
                base_val.startswith("cold_start_failed:")
                and _is_valid_cold_start_pre_send_code(base_val)
                and not _is_non_retryable_cold_start_record(task)
            )
            if (
                field_val not in pre_send_only_details
                and field_val not in pre_send_not_queued_issues
                and base_val not in pre_send_only_details
                and not is_retryable_cold_sub
            ):
                return False

    if st == "deferred_busy":
        return True
    if st in {"deferred_draft", "deferred_window_mismatch", "deferred_no_flash", "not_queued"}:
        return bool(det or rdet or iss)
    return False


def _recheck_wake(task: dict[str, Any], message: Optional[str]) -> dict[str, Any]:
    """已尝试发送的任务只复核水位，任何不确定结果均不可再写；确凿写前未发任务绝不认领外部同文消息。"""
    status = task["status"]
    if _is_confirmed_pre_send_deferred(task):
        # 确凿未写入：清除历史遗留的脏水位，绝不认领原会话中外部出现的同文消息
        task.pop("receiptBaseline", None)
        task.pop("sendAttemptedAt", None)
        task["deliveryPhase"] = "deferred_pre_send"
        if _legacy_task_allows_resend(task):
            return _deliver_wake(task, custom_message=message)
        save_task(
            task,
            status,
            deliveryState="deferred",
            deliveryPhase="deferred_pre_send",
            receiptVerified=False,
            receiptDetail=task.get("receiptDetail") or task.get("detail") or "deferred",
            receiptAnchor=None,
            autoResendAllowed=False,
        )
        return public_view(task)

    baseline = task.get("receiptBaseline")
    if baseline and task.get("lastWakeMessage"):
        if task.get("submitObserved") is False:
            unproven = {
                "wakeIssue": "auto_resend_blocked_unknown_state",
                "deliveryState": "submitted_unconfirmed",
                "receiptVerified": False,
                "receiptDetail": "unproven_submit_cannot_claim_external_match",
                "receiptAnchor": None,
                "autoResendAllowed": False,
            }
            save_task(task, status, **unproven)
            if task.get("conversationId") and task.get("wakeMessageId"):
                conv_mod.update_message_receipt(
                    str(task["conversationId"]),
                    str(task["wakeMessageId"]),
                    {"status": status, **unproven},
                )
            return public_view(task)
        result = receipt_mod.verify_session_receipt(
            task["callerAgent"], task["callerSession"], baseline, task["lastWakeMessage"],
            adapters, claim_id=task["task"], timeout=0, queued=task.get("deliveryState") == "queued",
            composer_channel=str(task.get("wakeChannel") or "").startswith("app"),
        )
        if result["receiptVerified"]:
            if not task.get("receiptVerified"):
                result["receiptDetail"] = "late_authoritative_session_event_verified"
            task.pop("wakeIssue", None)
            task.pop("detail", None)
            if task.get("executionIssue"):
                task["issue"] = task["executionIssue"]
            else:
                task.pop("issue", None)
            final = task["event"] if task.get("event") in {"cancelled", "error", "interrupted"} else "woken"
            fb_id = task.get("fallbackNotificationId")
            if isinstance(fb_id, str) and fb_id.startswith("synapse-fallback-") and task.get("fallbackNotificationDismissedId") != fb_id:
                if adapters.dismiss_macos_notification(fb_id):
                    task["fallbackNotificationDismissedId"] = fb_id
                    task.pop("fallbackNotificationId", None)
            save_task(task, final, wakeStatus="woken", **result)
            if task.get("conversationId") and task.get("wakeMessageId"):
                conv_mod.update_message_receipt(
                    str(task["conversationId"]),
                    str(task["wakeMessageId"]),
                    {"status": final, **result},
                )
            return public_view(task)
        if task.get("receiptVerified") or result["receiptDetail"] not in {
            "receipt_timeout_unconfirmed", "queued_awaiting_session_consumption",
        }:
            save_task(task, status, **result)
            if task.get("conversationId") and task.get("wakeMessageId"):
                conv_mod.update_message_receipt(
                    str(task["conversationId"]),
                    str(task["wakeMessageId"]),
                    {"status": status, **result},
                )
            return public_view(task)
    if _legacy_task_allows_resend(task):
        return _deliver_wake(task, custom_message=message)
    if task.get("wakeStatus", status) in {"woken", "queued"}:
        save_task(task, status, autoResendAllowed=False)
    else:
        # 旧版同名错误可能发生在写入之后，缺失水位时不可把它展示成确定的写前退避。
        if not baseline and task.get("deliveryState") in (None, "deferred"):
            task.update(deliveryState="submitted_unconfirmed", receiptVerified=False, receiptAnchor=None)
        save_task(
            task, status, wakeIssue="auto_resend_blocked_unknown_state",
            receiptDetail=task.get("receiptDetail") or "auto_resend_blocked_unknown_state",
            autoResendAllowed=False,
        )
    return public_view(task)


def wake_retry(key: str) -> dict[str, Any]:
    """复核或重试均先校验组归属，避免为旧混组认领实收或转为单人投递。"""
    if re.fullmatch(r"send-[a-f0-9]{12}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", key):
        return _recheck_one_way(key)
    with locked(task_folder(key)):
        task = load_task(key)
        if _is_inline_claimed_task(task):
            raise ValueError("inline_task_no_wake_retry")
        status = task["status"]
        if status not in {
            "deferred_busy", "deferred_draft", "deferred_window_mismatch", "deferred_no_flash",
            "not_queued", "unknown", "woken", "queued", "sending",
        } and task.get("wakeStatus") not in {"woken", "queued"}:
            raise ValueError("task_not_retryable")
        if task.get("executionIssue") == "protocol_worker_lost" and not task.get("groupId"):
            save_task(task, status, autoResendAllowed=False)
            return public_view(task)
        if task.get("receiptVerified") and not (task.get("receiptBaseline") and task.get("lastWakeMessage")):
            raise ValueError("task_not_retryable")
        gid = task.get("groupId")
        message = None
        if gid:
            message = _prepare_group_wake(task)
            if message is None:
                return public_view(task)
        if status == "sending":
            result = _converge_unconfirmed_delivery_locked(task, source="wake_retry", interrupted_send=True)
        else:
            result = _recheck_wake(task, message)
        if gid:
            _sync_group_delivery_state(gid, result)
        return result


def _can_read_unknown_result(task: dict[str, Any], path: Path) -> bool:
    """回传 unknown 时，仅当本单执行已成功落盘且具备完整校验元数据（无执行错误/取消/打断）才允许只读 result，绝不放宽归属与内容核验。"""
    if task.get("status") != "unknown":
        return False
    if task.get("event") not in {"stop", "needs_input"}:
        return False
    if task.get("executionIssue"):
        return False
    if task.get("mode") == "protocol":
        expected_sha = task.get("resultSha256")
        if not isinstance(expected_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha):
            return False
        return task.get("executionCompletedAt") is not None or task.get("replySequence") is not None
    return _has_valid_watch_binding(task) and task.get("replySequence") is not None


def _settle_map_from_env() -> dict[str, float]:
    if os.environ.get("SYNAPSE_SETTLE_SECONDS"):
        try:
            sec = max(0.01, float(os.environ["SYNAPSE_SETTLE_SECONDS"]))
            return {"stop": sec, "error": sec, "interrupted": sec}
        except ValueError:
            pass
    return dict(protocol.SETTLE)


def _watch_paths_settled_quiet(adapter: adapters.TargetAdapter, task: dict[str, Any], settle_sec: float) -> bool:
    """判断目标会话存储文件最后修改时间是否已静默超过 settle_sec，用于零等待/恢复路径只读确认离线终态。"""
    mtimes: list[float] = []
    for p in adapter.watch_paths(task):
        try:
            if p.is_file():
                mtimes.append(p.stat().st_mtime)
        except OSError:
            continue
    if not mtimes:
        return False
    return (time.time() - max(mtimes)) >= max(0.0, float(settle_sec))


def _settle_inline_observation_locked(
    rec: dict[str, Any],
    obs: protocol.Observation,
    *,
    source: str = "inline_result",
) -> None:
    """在已持 task 目录锁下，为 returnVia=inline 任务落盘执行终态（仅标记已就绪待取 inline_ready，绝不在归属与内容校验通过前标记已返或追加对话，绝不写发起端输入框、绝不发系统通知）。"""
    _ = source
    if rec.get("status") not in {"starting", "watching", "working"} or rec.get("archivedAt") is not None:
        return
    now = int(time.time())
    rec.pop("inlineReturnedAt", None)
    if obs.kind == "interrupted":
        save_task(
            rec,
            "interrupted",
            event="interrupted",
            deliveryPhase="settled",
            deliveryState="interrupted",
            inlineReady=False,
            inlineReturned=False,
            receiptVerified=False,
            receiptDetail="user_interrupted",
            wakeChannel="inline_result",
            autoResendAllowed=False,
        )
        return
    if obs.kind == "error":
        exec_issue = (obs.text or "").strip() or "target_error"
        save_task(
            rec,
            "error",
            event="error",
            replySequence=obs.sequence,
            executionIssue=exec_issue,
            issue=exec_issue,
            executionCompletedAt=now,
            deliveryPhase="settled",
            deliveryState="error",
            inlineReady=False,
            inlineReturned=False,
            receiptVerified=False,
            receiptDetail=exec_issue,
            wakeChannel="inline_result",
            autoResendAllowed=False,
        )
        return
    if obs.kind == "stop":
        reply_sha = protocol.digest(obs.text)
        save_task(
            rec,
            "done",
            event=obs.kind,
            replySequence=obs.sequence,
            replySha256=reply_sha,
            executionCompletedAt=now,
            deliveryPhase="ready_inline",
            deliveryState="inline_ready",
            inlineReady=True,
            inlineReadyAt=now,
            inlineReturned=False,
            receiptVerified=False,
            receiptDetail="inline_ready_pending_owner_read",
            wakeChannel="inline_result",
            autoResendAllowed=False,
        )


def _ensure_inline_conversation_return_recorded(rec: dict[str, Any], body_text: str, event_kind: str) -> bool:
    """在已通过发起方归属与正文 SHA-256 一致性校验后，幂等同步对话时间线（重复读取或崩溃恢复均绝不重复追加）。"""
    conv_id = rec.get("conversationId")
    if not conv_id:
        return False
    conv_id_str = str(conv_id)
    task_id_str = str(rec.get("task") or "")
    existing_mid = rec.get("inlineMessageId")
    conv_obj = conv_mod.get_conversation(conv_id_str)
    for m in conv_obj.get("messages") or []:
        if not isinstance(m, dict):
            continue
        if (existing_mid and m.get("messageId") == existing_mid) or (
            m.get("kind") == "task_inline_result" and m.get("taskId") == task_id_str
        ):
            if rec.get("inlineMessageId") != m.get("messageId"):
                rec["inlineMessageId"] = m.get("messageId")
                return True
            return False
    inline_msg = conv_mod.append_message(
        conv_id_str,
        from_agent=str(rec.get("targetAgent") or ""),
        from_session=str(rec.get("targetSession") or ""),
        to_agent=str(rec.get("callerAgent") or ""),
        to_session=str(rec.get("callerSession") or ""),
        body_text=body_text or f"[synapse inline {event_kind}]",
        kind="task_inline_result",
        reply_to_message_id=rec.get("dispatchMessageId"),
        task_id=task_id_str,
        receipt={
            "status": "done",
            "deliveryState": "returned_inline",
            "receiptVerified": False,
            "receiptDetail": "returned_inline_to_waiting_request",
            "wakeChannel": "inline_result",
            "autoResendAllowed": False,
        },
        require_participant=False,
    )
    rec["inlineMessageId"] = inline_msg["messageId"]
    return True


def _format_inline_task_error(rec: dict[str, Any]) -> ValueError:
    iss = str(rec.get("executionIssue") or rec.get("issue") or "").strip()
    if iss and re.fullmatch(r"[a-z0-9_.-]{1,64}", iss):
        return ValueError(f"task_error:{iss}")
    return ValueError("task_error")


def _read_settled_inline_locked(rec: dict[str, Any], *, mark_returned: bool = True) -> Optional[dict[str, Any]]:
    """在已持 task 目录锁且已通过 caller 归属校验后，核验终答与 SHA-256 一致性，仅在全部校验通过后幂等推进为 returned_inline。"""
    st = str(rec.get("status") or "")
    ev = str(rec.get("event") or "")
    if st == "prepared" or not _has_valid_watch_binding(rec):
        raise ValueError("no_confirmed_receipt")
    if st == "cancelled" or ev == "cancelled":
        raise ValueError("task_cancelled")
    if st == "interrupted" or ev == "interrupted":
        raise ValueError("task_interrupted")
    if st == "error" or ev == "error" or rec.get("executionIssue"):
        raise _format_inline_task_error(rec)
    if st == "done":
        adapter = adapters.REGISTRY.get(rec["targetAgent"])
        obs = adapter.observe(rec)
        if obs.kind != rec.get("event") or obs.sequence != rec.get("replySequence"):
            raise ValueError("reply_changed")
        expected_sha = rec.get("replySha256")
        if not isinstance(expected_sha, str) or protocol.digest(obs.text) != expected_sha:
            raise ValueError("reply_changed")
        already_returned = (
            rec.get("inlineReturned") is True
            and rec.get("deliveryState") == "returned_inline"
            and rec.get("deliveryPhase") == "settled"
            and isinstance(rec.get("inlineReturnedAt"), int)
        )
        first_return = False
        if mark_returned:
            fb_id = rec.get("fallbackNotificationId")
            if isinstance(fb_id, str) and fb_id.startswith("synapse-fallback-") and rec.get("fallbackNotificationDismissedId") != fb_id:
                if adapters.dismiss_macos_notification(fb_id):
                    rec["fallbackNotificationDismissedId"] = fb_id
                    rec.pop("fallbackNotificationId", None)
            conv_changed = _ensure_inline_conversation_return_recorded(rec, obs.text, obs.kind)
            if conv_changed or not already_returned:
                first_return = not already_returned
                returned_at = rec["inlineReturnedAt"] if isinstance(rec.get("inlineReturnedAt"), int) else int(time.time())
                rec.pop("wakeIssue", None)
                rec.pop("detail", None)
                if not rec.get("executionIssue"):
                    rec.pop("issue", None)
                save_task(
                    rec,
                    "done",
                    deliveryPhase="settled",
                    deliveryState="returned_inline",
                    inlineReady=True,
                    inlineReturned=True,
                    inlineWaitClaimed=True,
                    inlineReturnedAt=returned_at,
                    receiptVerified=False,
                    receiptDetail="returned_inline_to_waiting_request",
                    wakeChannel="inline_result",
                    autoResendAllowed=False,
                )
        return {
            "task": rec["task"],
            "from": f"{rec['callerAgent']}:{rec['callerSession']}",
            "to": f"{rec['targetAgent']}:{rec['targetSession']}",
            "event": obs.kind,
            "replySequence": obs.sequence,
            "text": obs.text,
            "returnVia": "inline",
            "deliveryState": "returned_inline",
            "wakeChannel": "inline_result",
            "receiptVerified": False,
            "inlineReturned": True,
            "firstInlineReturn": first_return,
            "waiting": False,
            "timedOut": False,
        }
    # 兼容默认 returnVia=auto 任务在发起方调用 result(waitSeconds) 前已由后台 watcher 触发共享输入框写前防残文退避的场景：
    # 此时从未向共享输入框写入且未完成会话投递，允许等待中的原会话本人在校验归属与正文 SHA-256 后唯一认领为 inline 返回。
    if (
        rec.get("returnVia") == "auto"
        and rec.get("event") == "stop"
        and rec.get("deliveryState") == "deferred"
        and rec.get("receiptDetail") == "preflight_shared_editor_non_atomic_submit"
        and rec.get("receiptVerified") is not True
    ):
        adapter = adapters.REGISTRY.get(rec["targetAgent"])
        obs = adapter.observe(rec)
        if obs.kind != rec.get("event") or obs.sequence != rec.get("replySequence"):
            raise ValueError("reply_changed")
        expected_sha = rec.get("replySha256")
        if isinstance(expected_sha, str) and protocol.digest(obs.text) != expected_sha:
            raise ValueError("reply_changed")
        if mark_returned:
            rec["replySha256"] = protocol.digest(obs.text)
            fb_id = rec.get("fallbackNotificationId")
            if isinstance(fb_id, str) and fb_id.startswith("synapse-fallback-") and rec.get("fallbackNotificationDismissedId") != fb_id:
                if adapters.dismiss_macos_notification(fb_id):
                    rec["fallbackNotificationDismissedId"] = fb_id
                    rec.pop("fallbackNotificationId", None)
            _ensure_inline_conversation_return_recorded(rec, obs.text, obs.kind)
            returned_at = int(time.time())
            rec.pop("wakeIssue", None)
            rec.pop("detail", None)
            if not rec.get("executionIssue"):
                rec.pop("issue", None)
            save_task(
                rec,
                "done",
                deliveryPhase="settled",
                deliveryState="returned_inline",
                inlineReady=True,
                inlineReturned=True,
                inlineWaitClaimed=True,
                inlineReturnedAt=returned_at,
                receiptVerified=False,
                receiptDetail="returned_inline_to_waiting_request",
                wakeChannel="inline_result",
                autoResendAllowed=False,
            )
        return {
            "task": rec["task"],
            "from": f"{rec['callerAgent']}:{rec['callerSession']}",
            "to": f"{rec['targetAgent']}:{rec['targetSession']}",
            "event": obs.kind,
            "replySequence": obs.sequence,
            "text": obs.text,
            "returnVia": "inline",
            "deliveryState": "returned_inline",
            "wakeChannel": "inline_result",
            "receiptVerified": False,
            "inlineReturned": True,
            "firstInlineReturn": True,
            "waiting": False,
            "timedOut": False,
        }
    if st in {"starting", "watching", "working"}:
        return None
    raise ValueError("no_confirmed_receipt")


def _inline_waiting_payload(rec: dict[str, Any], elapsed_seconds: float, *, event: Optional[str] = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "task": rec["task"],
        "from": f"{rec['callerAgent']}:{rec['callerSession']}",
        "to": f"{rec['targetAgent']}:{rec['targetSession']}",
        "status": rec.get("status"),
        "returnVia": "inline",
        "deliveryState": "waiting_inline",
        "wakeChannel": "inline_result",
        "receiptVerified": False,
        "inlineReturned": False,
        "waiting": True,
        "timedOut": True,
        "elapsedSeconds": round(max(0.0, elapsed_seconds), 3),
    }
    if event:
        out["event"] = event
    return out


def result_of(key: str, caller_spec: Optional[str] = None, wait_seconds: float = 0.0) -> dict[str, Any]:
    if isinstance(wait_seconds, bool):
        raise ValueError("invalid_wait_seconds")
    try:
        wait_sec = float(wait_seconds)
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid_wait_seconds") from exc
    if not math.isfinite(wait_sec) or wait_sec < 0.0 or wait_sec > MAX_INLINE_WAIT_SECONDS:
        raise ValueError("invalid_wait_seconds")

    allowed = _all_known_agents() | {"cli", "mcp"}
    if caller_spec and caller_spec != "auto":
        caller_check: Optional[tuple[str, str]] = protocol.parse_endpoint(caller_spec, allowed)
    elif caller_spec == "auto":
        caller_check = protocol.detect_caller_endpoint(allowed)
    else:
        caller_check = None

    tdir = task_folder(key)
    start_mono = time.monotonic()

    # Step 1: 短锁检验归属、模式与已终结态（绝不在持锁期间等待或睡眠）
    with locked(tdir):
        raw_task = load_task(key)
        supports_inline = _task_supports_inline_wait(raw_task)
        use_inline_flow = _is_inline_claimed_task(raw_task) or (
            raw_task.get("returnVia") == "auto"
            and supports_inline
            and (
                wait_sec > 0.0
                or raw_task.get("deliveryState") in {"inline_ready", "returned_inline"}
            )
        )
        if use_inline_flow or wait_sec > 0.0:
            if caller_check is None:
                raise ValueError("missing_caller_endpoint")
            task = load_task(key, caller_check=caller_check)
        else:
            task = load_task(key, caller_check=caller_check)

        if wait_sec > 0.0 and not supports_inline:
            raise ValueError("wait_requires_inline_return")

        # 若默认 returnVia=auto 任务已通过无侵入原会话通道（如 bound_original_session）完成实收投递，直接按已投递结果只读返回，绝不重复追加 inline 返回
        if (
            use_inline_flow
            and not _is_inline_claimed_task(task)
            and task.get("receiptVerified") is True
            and task.get("deliveryState") == "delivered_verified"
        ):
            use_inline_flow = False

        if not use_inline_flow:
            if task.get("event") in {"interrupted", "cancelled", "error"} or task.get("executionIssue"):
                raise ValueError("no_confirmed_receipt")
            if task["status"] not in READABLE_RESULT_STATUSES and not _can_read_unknown_result(task, tdir):
                raise ValueError("no_confirmed_receipt")
            # 协议直连任务（ACP / CLI / acpx）：校验受保护的 result.txt 哈希完整性
            if task.get("mode") == "protocol":
                res_file = tdir / "result.txt"
                if not res_file.is_file():
                    raise ValueError("missing_protocol_result")
                text = res_file.read_text(encoding="utf-8")
                if protocol.digest(text) != task.get("resultSha256"):
                    raise ValueError("reply_changed")
                return {
                    "task": task["task"],
                    "from": f"{task['callerAgent']}:{task['callerSession']}",
                    "to": f"{task['targetAgent']}:{task['targetSession']}",
                    "transport": task.get("transport", "acp"),
                    "event": task.get("event", "stop"),
                    "replySequence": task.get("replySequence", 1),
                    "text": text,
                }
            adapter = adapters.REGISTRY.get(task["targetAgent"])
            obs = adapter.observe(task)
            if obs.kind != task.get("event") or obs.sequence != task.get("replySequence"):
                raise ValueError("reply_changed")
            expected_sha = task.get("replySha256")
            if isinstance(expected_sha, str) and protocol.digest(obs.text) != expected_sha:
                raise ValueError("reply_changed")
            fb_id = task.get("fallbackNotificationId")
            if caller_check is not None and isinstance(fb_id, str) and fb_id.startswith("synapse-fallback-") and task.get("fallbackNotificationDismissedId") != fb_id:
                if adapters.dismiss_macos_notification(fb_id):
                    task["fallbackNotificationDismissedId"] = fb_id
                    task.pop("fallbackNotificationId", None)
                    save_task(task, task["status"])
            return {
                "task": task["task"],
                "from": f"{task['callerAgent']}:{task['callerSession']}",
                "to": f"{task['targetAgent']}:{task['targetSession']}",
                "event": obs.kind,
                "replySequence": obs.sequence,
                "text": obs.text,
            }

        # 原请求直返（显式 inline 或默认 auto 等待认领）严格路径：锁内先标记 inlineWaitClaimed 防止后台 watcher 并发写输入框或发提醒
        if wait_sec > 0.0 and task.get("status") in {"starting", "watching", "working"} and not task.get("inlineWaitClaimed"):
            save_task(
                task,
                task["status"],
                inlineWaitClaimed=True,
                deliveryPhase="waiting_inline",
                deliveryState="waiting_inline",
                inlineReady=False,
                inlineReturned=False,
            )
        settled_out = _read_settled_inline_locked(task)
        if settled_out is not None:
            return settled_out
        if task.get("archivedAt") is not None:
            raise ValueError("no_confirmed_receipt")
        task_snapshot = dict(task)

    # Step 2: 无锁等待目标完成（不阻塞 cancel / status / 并发读者，不写任何输入框，不发任何通知）
    adapter = adapters.REGISTRY.get(task_snapshot["targetAgent"])
    settle_map = _settle_map_from_env()
    observed: Optional[protocol.Observation] = None

    if wait_sec == 0.0:
        obs_now = adapter.observe(task_snapshot)
        if obs_now.is_terminal and _watch_paths_settled_quiet(adapter, task_snapshot, settle_map.get(obs_now.kind, 3.0)):
            observed = obs_now
        elif obs_now.kind == "working":
            with locked(tdir):
                rec = load_task(key, caller_check=caller_check)
                if rec.get("status") in {"starting", "watching"} and rec.get("archivedAt") is None:
                    save_task(rec, "working", startedWorkingAt=int(time.time()))
    else:
        def _on_working() -> None:
            try:
                with locked(tdir):
                    rec = load_task(key, caller_check=caller_check)
                    if rec.get("status") in {"starting", "watching"} and rec.get("archivedAt") is None:
                        save_task(rec, "working", startedWorkingAt=int(time.time()))
            except Exception:
                return

        def _stop_check() -> bool:
            try:
                cur = load_task(key)
                if cur.get("archivedAt") is not None:
                    return True
                return cur.get("status") not in {"starting", "watching", "working"}
            except Exception:
                return True

        observed = protocol.await_terminal(
            watch_paths_fn=lambda: adapter.watch_paths(task_snapshot),
            observe_fn=lambda: adapter.observe(task_snapshot),
            on_working=_on_working,
            settle_map=settle_map,
            stall_timeout=task_snapshot.get("stallTimeout"),
            max_wait=wait_sec,
            stop_check=_stop_check,
        )

    # Step 3: 重新短锁核验并原子收敛/返回结果或明确超时仍在等待
    with locked(tdir):
        rec = load_task(key, caller_check=caller_check)
        settled_out = _read_settled_inline_locked(rec)
        if settled_out is not None:
            return settled_out
        if rec.get("archivedAt") is not None:
            raise ValueError("no_confirmed_receipt")
        if observed is not None and rec.get("status") in {"starting", "watching", "working"}:
            if observed.kind == "needs_input":
                return _inline_waiting_payload(rec, time.monotonic() - start_mono, event="needs_input")
            re_obs = adapter.observe(rec)
            if re_obs.kind == observed.kind and re_obs.sequence == observed.sequence:
                _settle_inline_observation_locked(rec, re_obs, source="inline_result")
            settled_after = _read_settled_inline_locked(rec, mark_returned=True)
            if settled_after is not None:
                return settled_after
        return _inline_waiting_payload(rec, time.monotonic() - start_mono)


def _parse_protocol_target(spec: str) -> tuple[str, str]:
    raw = (spec or "").strip()
    if ":" in raw:
        agent, sess = raw.split(":", 1)
        agent = agent.strip().lower()
        sess = sess.strip()
        if not re.fullmatch(r"[a-z0-9_-]{1,32}", agent):
            raise ValueError("invalid_target_agent")
        return agent, sess
    agent = raw.lower()
    if not re.fullmatch(r"[a-z0-9_-]{1,32}", agent):
        raise ValueError("invalid_target_agent")
    return agent, ""


def _rejected_acp_session() -> dict[str, Any]:
    issue = "session_resume_unsupported"
    return {
        "status": "error", "event": "error", "transport": "acp", "issue": issue, "executionIssue": issue,
        "deliveryState": "rejected", "receiptVerified": False, "receiptDetail": issue,
        "submitObserved": False, "autoResendAllowed": False,
    }


def run_protocol_worker(key: str) -> dict[str, Any]:
    """执行已登记的零权限协议任务（ACP JSON-RPC / acpx / 原生 CLI），记录 6 态并可选唤醒发起方。"""
    tdir = task_folder(key)
    with worker_lock(tdir) as acquired:
        if not acquired:
            return public_view(load_task(key))
        with locked(tdir):
            task = load_task(key)
            if task["status"] in FINAL_STATUSES or task.get("archivedAt") is not None:
                return public_view(task)
            # 重入硬保护：若本单执行结果已落盘或已进入发送阶段，绝不允许再次重放有副作用的 prompt
            already_executed = (
                _has_verified_protocol_result(task, tdir)
                or task.get("executionCompletedAt") is not None
                or task.get("deliveryPhase") in {"pending_send", "send_attempted", "deferred_pre_send", "queued", "unconfirmed", "settled"}
            )
            if already_executed:
                if _has_reliable_unsent_result(task, tdir):
                    task.setdefault("event", "stop" if _has_verified_protocol_result(task, tdir) else "error")
                    task.setdefault("replySequence", 1)
                    task.setdefault("binding", {"anchor": 0, "transport": task.get("transport", "acp")})
                    if task.get("event") == "error":
                        if task.get("background") or task.get("groupId"):
                            _record_barrier_member_and_maybe_wake(task, member_status="error")
                        else:
                            save_task(task, "error")
                    else:
                        if task.get("background") or task.get("groupId"):
                            _complete_with_barrier_or_wake(task)
                        else:
                            save_task(task, "done", deliveryPhase="settled")
                    out = public_view(load_task(key))
                    if not task.get("background") and _has_verified_protocol_result(task, tdir):
                        out["text"] = (tdir / "result.txt").read_text(encoding="utf-8")
                    return out
                return public_view(task)
            bsd = _darwin_proc_bsd_info(os.getpid())
            extra_proc: dict[str, Any] = {}
            if bsd is not None:
                extra_proc["workerProcStart"] = bsd[2]
            # 后台 worker 启动实际协议子进程前再次执行全局路由硬检查，防止旧单或绕过建单启动不可见 CLI
            w_cfg = cfg_mod.load_config()
            w_pol = cfg_mod.evaluate_route_policy(
                task["targetAgent"],
                requested_transport=task.get("requestedTransport", "auto"),
                entry_kind="protocol_run",
                cfg=w_cfg,
            )
            if not w_pol["allowed"]:
                save_task(
                    task,
                    "route_blocked",
                    issue=w_pol["blockedReason"],
                    executionIssue=w_pol["blockedReason"],
                    deliveryState="rejected",
                    receiptVerified=False,
                    receiptDetail=w_pol["blockedReason"],
                    autoResendAllowed=False,
                    routePolicy=w_pol,
                )
                return public_view(load_task(key))
            save_task(task, "working", startedWorkingAt=int(time.time()), pid=os.getpid(), **extra_proc)

        def mark_working() -> None:
            with locked(tdir):
                rec = load_task(key)
                if rec["status"] in {"prepared", "starting", "watching"}:
                    save_task(rec, "working", startedWorkingAt=int(time.time()), pid=os.getpid())

        res = acp_client.execute_protocol_prompt(
            agent=task["targetAgent"],
            prompt=task["prompt"],
            # 保留建单时的 requestedTransport 供恢复核对，执行只用本次复核的结果。
            transport=w_pol["effectiveMode"],
            allow_acpx=w_pol["requestedTransport"] == "auto" and w_pol["effectiveMode"] == "acp",
            acp_cmd=task.get("acpCommand"),
            cwd=task.get("cwd"),
            session_id=task.get("targetSession") or None,
            timeout=float(task.get("timeout", 180.0)),
            on_working=mark_working,
        )

        with locked(tdir):
            rec = load_task(key)
            # 无论当前处于 cancelled 还是取消后通知失败待重试（status=not_queued, event=cancelled），迟到 worker 绝不允许覆盖取消态
            if rec["status"] in FINAL_STATUSES or rec.get("event") == "cancelled" or rec.get("archivedAt") is not None:
                return public_view(rec)
            # 已排队任务可能在启动前失去自定义 ACP 服务，拒绝时不能伪造执行完成或回执。
            if rec["targetAgent"] == "gemini" and res.transport == "acp" and res.error == "session_resume_unsupported":
                rec.update(_rejected_acp_session())
                _record_barrier_member_and_maybe_wake(rec, member_status="error")
                return public_view(rec)
            if res.session_id and not rec.get("targetSession"):
                rec["targetSession"] = res.session_id
            rec["transport"] = res.transport
            rec["event"] = "stop" if res.ok else "error"
            rec["replySequence"] = 1
            rec["binding"] = {"anchor": 0, "transport": res.transport}
            rec["executionCompletedAt"] = int(time.time())
            if res.ok:
                atomic_write(tdir / "result.txt", res.text.encode("utf-8"))
                rec["resultSha256"] = protocol.digest(res.text)
                if rec.get("background") or rec.get("groupId"):
                    # 先原子落盘已持久化且尚未发出的证据，崩溃后可安全补发而不重放 prompt
                    save_task(rec, rec["status"], deliveryPhase="pending_send", stopReason=res.stop_reason)
                    _complete_with_barrier_or_wake(rec)
                else:
                    save_task(rec, "done", stopReason=res.stop_reason, deliveryPhase="settled")
            else:
                exec_issue = res.error or "protocol_run_failed"
                rec["executionIssue"] = exec_issue
                rec["issue"] = exec_issue
                rec["returncode"] = res.returncode
                if rec.get("background") or rec.get("groupId"):
                    save_task(rec, rec["status"], deliveryPhase="pending_send")
                    _record_barrier_member_and_maybe_wake(rec, member_status="error")
                else:
                    save_task(rec, "error", issue=exec_issue, executionIssue=exec_issue, returncode=res.returncode)
            out = public_view(load_task(key))
            if not rec.get("background"):
                out["text"] = res.text
            return out


def run_protocol_dispatch(
    target_spec: str,
    prompt: str,
    caller_spec: Optional[str] = None,
    transport: str = "auto",
    acp_cmd: Optional[list[str]] = None,
    cwd: Optional[str] = None,
    timeout: float = 180.0,
    wake_mode: str = "auto",
    caller_app: Optional[str] = None,
    caller_window: Optional[str] = None,
    caller_pane: Optional[str] = None,
    caller_tab: Optional[str] = None,
    caller_tty: Optional[str] = None,
    group_id: Optional[str] = None,
    group_size: Optional[int] = None,
    background: bool = False,
    no_flash: bool = False,
    title: Optional[str] = None,
    return_via: Any = _UNSET,
) -> dict[str, Any]:
    """免桌面 App、免 macOS 权限的协议直连派单（ACP / acpx / 原生 CLI）。"""
    _parse_return_via(return_via, allow_inline=False, default_when_unset="wake")
    target_agent, target_session = _parse_protocol_target(target_spec)
    clean_prompt = (prompt or "").strip()
    if not clean_prompt:
        raise ValueError("empty_prompt")
    if group_id is not None:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", group_id):
            raise ValueError("invalid_group")
        if group_size is None or group_size < 2 or group_size > 32:
            raise ValueError("invalid_group_size")

    allowed = _all_known_agents()
    if caller_spec and caller_spec != "auto":
        caller_agent, caller_session = protocol.parse_endpoint(caller_spec, allowed | {target_agent, "mcp", "cli"})
    else:
        detected = protocol.detect_caller_endpoint(allowed)
        caller_agent, caller_session = detected if detected else ("cli", "local")

    user_cfg = cfg_mod.load_config()
    target_policy = cfg_mod.evaluate_route_policy(
        target_agent,
        requested_transport=transport,
        entry_kind="protocol_run",
        cfg=user_cfg,
    )
    if not target_policy["allowed"]:
        raise ValueError(target_policy["blockedReason"])
    eff_wake_req = wake_mode
    if wake_mode == "auto" and caller_agent in ("cli", "mcp"):
        eff_wake_req = "notify"
    caller_policy = cfg_mod.evaluate_route_policy(
        caller_agent,
        requested_mode=eff_wake_req,
        requested_app=caller_app,
        entry_kind="wake",
        cfg=user_cfg,
    )
    if not caller_policy["allowed"]:
        raise ValueError(caller_policy["blockedReason"])
    # 在登记任务和启动后台 worker 前拒绝，避免留下可恢复的派单或占用组成员名额。
    if acp_client.unsupported_gemini_acp_session(
        target_agent, target_session, target_policy["effectiveMode"], acp_cmd, user_cfg,
    ):
        return {
            "mode": "protocol", "targetAgent": target_agent, "targetSession": target_session,
            "requestedTransport": transport, **_rejected_acp_session(),
        }

    key = uuid.uuid4().hex
    root = dispatches_root()
    home_root().mkdir(mode=0o700, parents=True, exist_ok=True)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    _private_dir(root)
    maybe_auto_prune()

    resolved_cwd, isolated_ws = _resolve_protocol_cwd(cwd, key)
    resolved_mode = caller_policy["effectiveMode"]
    eff_caller_app = caller_policy["effectiveApp"]
    if caller_agent == "opencode" and resolved_mode == "acp" and caller_policy["requestedApp"]:
        eff_caller_app = caller_policy["requestedApp"]
    default_proto_non_atomic_safe = bool(
        (background or group_id is not None)
        and resolved_mode == "app"
        and wake_mode == "auto"
        and return_via is _UNSET
    )
    disp_sum, full_sum = summary_mod.extract_work_summary(clean_prompt, explicit_title=title)
    task: dict[str, Any] = {
        "task": key,
        "protocol": "agent-synapse-v1",
        "mode": "protocol",
        "callerAgent": caller_agent,
        "callerSession": caller_session,
        "targetAgent": target_agent,
        "targetSession": target_session,
        "requestedTransport": transport,
        "acpCommand": list(acp_cmd) if acp_cmd else None,
        "cwd": resolved_cwd,
        "isolatedWorkspace": isolated_ws,
        "timeout": float(timeout),
        "prompt": clean_prompt,
        "wakeMode": wake_mode,
        "resolvedWakeMode": resolved_mode,
        "defaultNonAtomicSafe": default_proto_non_atomic_safe,
        "callerApp": eff_caller_app,
        "callerWindow": caller_window or "",
        "callerPane": caller_pane or "",
        "callerTab": caller_tab or "",
        "callerTty": caller_tty or "",
        "noFlash": bool(no_flash),
        "background": bool(background),
        "groupId": group_id,
        "groupSize": group_size,
        "createdAt": int(time.time()),
    }
    if disp_sum:
        task["summary"] = disp_sum
        if full_sum:
            task["summaryFull"] = full_sum
    if title and full_sum:
        task["title"] = full_sum
    _register_prepared(task)

    if not background:
        return run_protocol_worker(key)

    # 后台异步执行：锁内先落盘 starting 并记录子进程身份，消除启动窗口被误判未确认或失联的竞态
    env = os.environ.copy()
    env["SYNAPSE_HOME"] = str(home_root())
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)
    tdir = task_folder(key)
    with locked(tdir):
        rec = load_task(key)
        save_task(rec, "starting", workerDispatchedAt=int(time.time()))
        try:
            proc = subprocess.Popen(
                [sys.executable, "-B", "-m", "synapse.cli", "_run_protocol", key],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except Exception as exc:
            save_task(rec, "launch_failed", issue=type(exc).__name__)
            raise
        proc_pid = getattr(proc, "pid", None)
        if isinstance(proc_pid, int) and proc_pid > 0:
            extra_proc: dict[str, Any] = {"pid": proc_pid}
            bsd = _darwin_proc_bsd_info(proc_pid)
            if bsd is not None:
                extra_proc["workerProcStart"] = bsd[2]
            save_task(rec, "starting", **extra_proc)
    return {
        "task": key,
        "mode": "protocol",
        "status": "starting",
        "to": f"{target_agent}:{target_session or 'acp'}",
        "groupId": group_id,
    }


def archive_task(key: str) -> dict[str, Any]:
    """将已结束的任务软归档（写入 archivedAt，保留数据可随时恢复；运行中任务不可归档）。"""
    path = task_folder(key)
    with locked(path):
        task = load_task(key)
        if task.get("status") in {"prepared", "starting", "watching", "working", "sending", "barrier_waiting"}:
            raise ValueError("cannot_archive_active_task")
        task["archivedAt"] = int(time.time())
        atomic_write(path / "task.json", (json.dumps(task, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        return public_view(task)


def unarchive_task(key: str) -> dict[str, Any]:
    """将已归档的任务恢复回活跃列表。"""
    path = task_folder(key)
    with locked(path):
        task = load_task(key)
        task.pop("archivedAt", None)
        atomic_write(path / "task.json", (json.dumps(task, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        return public_view(task)


def list_tasks(limit: int = 20) -> list[dict[str, Any]]:
    root = dispatches_root()
    if not root.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for sub in sorted(root.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
        if not sub.is_dir() or not re.fullmatch("[a-f0-9]{32}", sub.name):
            continue
        try:
            task = load_task(sub.name)
            view = public_view(task)
            view["recovery"] = diagnose_task_recovery(task, sub)
            items.append(view)
        except Exception:
            continue
        if len(items) >= limit:
            break
    return items


def _dir_size_bytes(path: Path) -> int:
    total = 0
    try:
        for p in path.rglob("*"):
            if p.is_file() and not p.is_symlink():
                total += p.stat().st_size
    except OSError:
        pass
    return total


def prune_old_records(
    retention_days: Optional[int] = None,
    max_dispatches: Optional[int] = None,
    dry_run: bool = False,
    all_completed: bool = False,
    archived_only: bool = False,
) -> dict[str, Any]:
    """自动清理超期/超量历史派单、孤立组目录、临时日志与失效 launchd plist（绝不删除运行中或待重试任务）。"""
    cfg = cfg_mod.load_config()
    days = int(cfg.get("retentionDays", 14) if retention_days is None else max(0, retention_days))
    cap = int(cfg.get("maxDispatches", 200) if max_dispatches is None else max(0, max_dispatches))
    now = time.time()
    cutoff = now - (days * 86400)

    removed_dispatches = 0
    removed_groups = 0
    removed_aux_files = 0
    removed_plists = 0
    freed_bytes = 0
    kept_terminal_ids: set[str] = set()

    d_root = dispatches_root()
    # 先扫描未集齐成员或含待重试/运行中成员的 Barrier 组，整组及其已终结成员一律受保护，避免 prune --all-completed 拆散未齐组
    protected_group_ids: set[str] = set()
    protected_group_task_ids: set[str] = set()
    g_root = groups_root()
    if g_root.is_dir():
        for gsub in g_root.iterdir():
            if not gsub.is_dir():
                continue
            gfile = gsub / "group.json"
            if not gfile.is_file():
                continue
            try:
                gdata = json.loads(gfile.read_text(encoding="utf-8"))
                tasks_map = gdata.get("tasks") if isinstance(gdata.get("tasks"), dict) else {}
                gsize = int(gdata.get("groupSize") or 0)
                terminal_states = {"done", "interrupted", "cancelled", "error"}
                finished_cnt = sum(
                    1 for v in tasks_map.values()
                    if isinstance(v, dict) and v.get("status") in terminal_states
                )
                is_incomplete = (not gdata.get("woken")) and (len(tasks_map) < gsize or finished_cnt < gsize)
                has_protected_member = False
                for tid in tasks_map.keys():
                    tfile = d_root / tid / "task.json"
                    if tfile.is_file():
                        trec = json.loads(tfile.read_text(encoding="utf-8"))
                        if trec.get("status") in (PROTECTED_PRUNE_STATUSES | {"not_queued"}):
                            has_protected_member = True
                            break
                if is_incomplete or has_protected_member:
                    protected_group_ids.add(gsub.name)
                    protected_group_task_ids.update(tasks_map.keys())
            except Exception:
                continue

    terminal_entries: list[tuple[float, Path, dict[str, Any]]] = []
    if d_root.is_dir():
        for sub in d_root.iterdir():
            if not sub.is_dir() or not (re.fullmatch("[a-f0-9]{32}", sub.name) or re.fullmatch("send-[a-f0-9]{12}", sub.name)):
                continue
            tf = sub / "task.json"
            if not tf.is_file():
                # 损坏空目录且超过 1 小时直接回收
                try:
                    if now - sub.stat().st_mtime > 3600:
                        freed_bytes += _dir_size_bytes(sub)
                        if not dry_run:
                            shutil.rmtree(sub, ignore_errors=True)
                        removed_dispatches += 1
                except OSError:
                    pass
                continue
            try:
                rec = json.loads(tf.read_text(encoding="utf-8"))
            except Exception:
                continue
            st = str(rec.get("status") or "")
            if st in PROTECTED_PRUNE_STATUSES or sub.name in protected_group_task_ids:
                continue
            ts = float(rec.get("updatedAt") or rec.get("createdAt") or sub.stat().st_mtime)
            terminal_entries.append((ts, sub, rec))

    # 按时间倒序排列：优先保留最新的 max_dispatches 条且未超过 retention_days 的终态记录
    terminal_entries.sort(key=lambda x: x[0], reverse=True)
    for idx, (ts, sub, rec) in enumerate(terminal_entries):
        is_archived = rec.get("archivedAt") is not None
        if archived_only:
            should_remove = is_archived
        else:
            should_remove = all_completed or (ts < cutoff) or (idx >= cap)
        if should_remove:
            freed_bytes += _dir_size_bytes(sub)
            w_sub = workspaces_root() / sub.name
            if w_sub.is_dir():
                freed_bytes += _dir_size_bytes(w_sub)
            if not dry_run:
                shutil.rmtree(sub, ignore_errors=True)
                if w_sub.is_dir():
                    shutil.rmtree(w_sub, ignore_errors=True)
            removed_dispatches += 1
        else:
            kept_terminal_ids.add(sub.name)
            # 保留的终态记录顺手清掉不再需要的临时 worker.log / worker.lock / launchd.plist
            for aux_name in ("worker.log", "worker.lock", "launchd.plist"):
                aux = sub / aux_name
                if aux.is_file():
                    try:
                        freed_bytes += aux.stat().st_size
                        if not dry_run:
                            aux.unlink(missing_ok=True)
                        removed_aux_files += 1
                    except OSError:
                        pass

    # 清理已过期或空置的 Barrier groups 目录（受保护/未齐组一律跳过）
    if g_root.is_dir():
        for gsub in g_root.iterdir():
            if not gsub.is_dir() or gsub.name in protected_group_ids:
                continue
            try:
                mtime = gsub.stat().st_mtime
            except OSError:
                continue
            if all_completed or mtime < cutoff:
                freed_bytes += _dir_size_bytes(gsub)
                if not dry_run:
                    shutil.rmtree(gsub, ignore_errors=True)
                removed_groups += 1

    # 清理受控临时工作区 ~/.agent-synapse/workspace/ 中的孤立/过期目录（绝不删除受保护任务的目录）
    w_root = workspaces_root()
    if w_root.is_dir():
        for wsub in w_root.iterdir():
            if not wsub.is_dir():
                continue
            tid = wsub.name
            tfile = d_root / tid / "task.json"
            if tfile.is_file():
                try:
                    trec = json.loads(tfile.read_text(encoding="utf-8"))
                    if trec.get("status") in (PROTECTED_PRUNE_STATUSES | {"not_queued"}):
                        continue
                except Exception:
                    continue
                if not all_completed:
                    continue
            try:
                wmtime = wsub.stat().st_mtime
            except OSError:
                continue
            if all_completed or wmtime < cutoff or not (d_root / tid).is_dir():
                freed_bytes += _dir_size_bytes(wsub)
                if not dry_run:
                    shutil.rmtree(wsub, ignore_errors=True)

    # 清理孤立的 launchd plist（仅匹配本仓命名空间 local.agent-synapse.<32hex>.plist；测试/禁 launchctl 环境跳过）
    la_dir = Path.home() / "Library/LaunchAgents"
    if la_dir.is_dir() and not os.environ.get("SYNAPSE_DISABLE_LAUNCHCTL"):
        for plist in la_dir.glob("local.agent-synapse.*.plist"):
            m = re.fullmatch(r"local\.agent-synapse\.([a-f0-9]{32})\.plist", plist.name)
            if not m:
                continue
            tid = m.group(1)
            tdir = d_root / tid
            is_orphan = (not tdir.is_dir()) or (tid in kept_terminal_ids)
            if is_orphan:
                try:
                    freed_bytes += plist.stat().st_size
                    if not dry_run:
                        subprocess.run(
                            ["/bin/launchctl", "bootout", f"gui/{os.getuid()}", str(plist)],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=3,
                        )
                        plist.unlink(missing_ok=True)
                    removed_plists += 1
                except Exception:
                    pass

    if not dry_run:
        stamp = home_root() / ".last_prune"
        try:
            stamp.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            stamp.write_text(str(int(now)), encoding="utf-8")
        except OSError:
            pass

    return {
        "dryRun": dry_run,
        "retentionDays": days,
        "maxDispatches": cap,
        "removedDispatches": removed_dispatches,
        "removedGroups": removed_groups,
        "removedAuxFiles": removed_aux_files,
        "removedOrphanPlists": removed_plists,
        "freedBytes": freed_bytes,
    }


def maybe_auto_prune(min_interval_seconds: float = 3600.0) -> None:
    """低频自动清理（默认每小时最多扫一次），避免派单目录无限积压。"""
    stamp = home_root() / ".last_prune"
    try:
        if stamp.is_file():
            last = float(stamp.read_text(encoding="utf-8").strip() or "0")
            if time.time() - last < min_interval_seconds:
                return
        prune_old_records(dry_run=False)
    except Exception:
        pass


def watch(key: str, settle_map: Optional[dict[str, float]] = None) -> None:
    if settle_map is None and os.environ.get("SYNAPSE_SETTLE_SECONDS"):
        try:
            sec = max(0.01, float(os.environ["SYNAPSE_SETTLE_SECONDS"]))
            settle_map = {"stop": sec, "error": sec, "interrupted": sec}
        except ValueError:
            pass
    path = task_folder(key)
    with worker_lock(path) as acquired:
        if not acquired:
            return
        with locked(path):
            task = load_task(key)
            if task.get("returnVia") == "inline":
                return
            if task["status"] not in {"starting", "watching", "working"} or task.get("archivedAt") is not None:
                return
            if _has_reliable_unsent_result(task, path):
                m_status = "error" if task.get("event") == "error" else "done"
                _record_barrier_member_and_maybe_wake(task, member_status=m_status)
                return
            adapter = adapters.REGISTRY.get(task["targetAgent"])
            stall = task.get("stallTimeout")

        def on_ready() -> None:
            with locked(path):
                rec = load_task(key)
                if rec["status"] in FINAL_STATUSES or rec.get("archivedAt") is not None:
                    raise SystemExit
                rec.pop("issue", None)
                if rec.get("recoveredAt"):
                    rec["recoveryState"] = "recovered_watching"
                    rec["recoveryReason"] = "watcher_resumed"
                    rec["recoveryAction"] = "none"
                elif rec.get("recoveryState") == "waiting_target":
                    rec.pop("recoveryState", None)
                    rec.pop("recoveryReason", None)
                    rec.pop("recoveryAction", None)
                if rec["status"] != "working":
                    save_task(rec, "watching", pid=os.getpid())
                else:
                    save_task(rec, "working", pid=os.getpid())

        def on_waiting_target(reason: str) -> None:
            with locked(path):
                rec = load_task(key)
                if rec["status"] in FINAL_STATUSES or rec.get("archivedAt") is not None:
                    raise SystemExit
                save_task(
                    rec,
                    rec["status"] if rec["status"] in {"starting", "watching", "working"} else "starting",
                    pid=os.getpid(),
                    recoveryState="waiting_target",
                    recoveryReason=reason,
                    recoveryAction="wait_target_ready",
                )

        def on_working() -> None:
            with locked(path):
                rec = load_task(key)
                if rec["status"] in {"starting", "watching"} and rec.get("archivedAt") is None:
                    save_task(rec, "working", startedWorkingAt=int(time.time()), pid=os.getpid())

        try:
            obs = protocol.await_terminal(
                watch_paths_fn=lambda: adapter.watch_paths(task),
                observe_fn=lambda: adapter.observe(task),
                on_ready=on_ready,
                on_working=on_working,
                settle_map=settle_map,
                stall_timeout=stall,
                on_waiting_target=on_waiting_target,
            )
        except Exception as exc:
            with locked(path):
                rec = load_task(key)
                if rec["status"] not in FINAL_STATUSES and rec.get("archivedAt") is None:
                    save_task(rec, "watch_failed", issue=type(exc).__name__)
            raise

        with locked(path):
            rec = load_task(key)
            if rec["status"] not in {"starting", "watching", "working"} or rec.get("archivedAt") is not None:
                return
            if _is_inline_claimed_task(rec):
                _settle_inline_observation_locked(rec, obs, source="watch_inline")
                return
            if obs.kind == "interrupted":
                rec.update(event="interrupted")
                _record_barrier_member_and_maybe_wake(rec, member_status="interrupted")
                return
            if obs.kind == "error":
                exec_issue = (obs.text or "").strip() or "target_error"
                rec.update(
                    event="error",
                    replySequence=obs.sequence,
                    executionIssue=exec_issue,
                    issue=exec_issue,
                    executionCompletedAt=int(time.time()),
                    deliveryPhase="pending_send",
                )
                save_task(rec, rec["status"])
                _record_barrier_member_and_maybe_wake(rec, member_status="error")
                return
            rec.update(
                event=obs.kind,
                replySequence=obs.sequence,
                replySha256=protocol.digest(obs.text),
                executionCompletedAt=int(time.time()),
                deliveryPhase="pending_send",
            )
            save_task(rec, rec["status"])
            _complete_with_barrier_or_wake(rec)


# MARK: - 重启/崩溃恢复与只读诊断引擎（严禁重放有副作用 prompt 或盲目补发未知态通知）

_TRANSIENT_PRESEND_ISSUES = {"daemon_unavailable", "notification_failed"}
_UNRECOVERABLE_TERMINAL = {"cancelled", "interrupted"}


def _has_valid_watch_binding(task: dict[str, Any]) -> bool:
    if task.get("mode") == "protocol":
        return False
    binding = task.get("binding")
    if not isinstance(binding, dict) or "anchor" not in binding:
        return False
    if not task.get("marker") or not task.get("sha256"):
        return False
    target_agent = task.get("targetAgent")
    return isinstance(target_agent, str) and target_agent in adapters.REGISTRY.names()


def _has_verified_protocol_result(task: dict[str, Any], tdir: Path) -> bool:
    if task.get("mode") != "protocol":
        return False
    expected_sha = task.get("resultSha256")
    if not isinstance(expected_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha):
        return False
    res_file = tdir / "result.txt"
    if not res_file.is_file():
        return False
    try:
        text = res_file.read_text(encoding="utf-8")
    except OSError:
        return False
    return protocol.digest(text) == expected_sha


def _has_reliable_unsent_result(task: dict[str, Any], tdir: Path) -> bool:
    """仅当存在确切的结果持久化证据且从未进入发送阶段时才返回 True。"""
    if task.get("sendAttemptedAt") or task.get("lastWakeMessage") or task.get("receiptBaseline"):
        return False
    if task.get("deliveryState") not in (None, "not_sent"):
        return False
    if task.get("mode") == "protocol":
        if _has_verified_protocol_result(task, tdir):
            return True
        if task.get("deliveryPhase") == "pending_send" and task.get("event") == "error" and task.get("executionIssue"):
            return True
        return False
    return (
        task.get("deliveryPhase") == "pending_send"
        and task.get("executionCompletedAt") is not None
        and task.get("event") in {"stop", "error", "needs_input"}
        and task.get("replySequence") is not None
    )


MAX_AUTO_PRESEND_RETRIES = 3
_DEFAULT_PRESEND_BACKOFF_SECONDS = (15, 60, 300)


def _presend_backoff_schedule() -> tuple[int, ...]:
    raw = (os.environ.get("SYNAPSE_RECOVERY_BACKOFF_SECONDS") or "").strip()
    if raw:
        try:
            vals = tuple(max(0, int(x.strip())) for x in raw.split(",") if x.strip())
            if vals:
                return vals
        except ValueError:
            pass
    return _DEFAULT_PRESEND_BACKOFF_SECONDS


def _task_eligible_for_presend_auto_retry(task: dict[str, Any], path: Path, now: Optional[int] = None) -> tuple[bool, str]:
    """严苛校验写前瞬时失败任务是否允许自动补偿：必须有明确写前未发证据、合法绑定/结果，且未超出有界退避配额。"""
    if task.get("status") != "not_queued":
        return False, "not_eligible_status"
    if not _legacy_task_allows_resend(task):
        return False, "resend_not_allowed"
    if task.get("deliveryState") != "deferred" or task.get("autoResendAllowed") is not True:
        return False, "not_confirmed_pre_send_deferred"
    if task.get("deliveryPhase") != "deferred_pre_send":
        return False, "not_confirmed_pre_send_phase"
    if task.get("sendAttemptedAt") or task.get("receiptBaseline"):
        return False, "send_already_attempted"
    reason = str(task.get("detail") or task.get("receiptDetail") or task.get("wakeIssue") or task.get("issue") or "")
    if reason not in _TRANSIENT_PRESEND_ISSUES:
        return False, "not_transient_pre_send_issue"
    if task.get("mode") == "protocol":
        if not isinstance(task.get("binding"), dict):
            return False, "missing_protocol_binding"
        if not (_has_verified_protocol_result(task, path) or (task.get("event") == "error" and task.get("executionIssue"))):
            return False, "missing_protocol_result"
    else:
        if not _has_valid_watch_binding(task):
            return False, "unconfirmed_or_unbound"
    retries = int(task.get("autoRetryCount") or 0)
    if retries >= MAX_AUTO_PRESEND_RETRIES:
        return False, "retry_budget_exhausted"
    cur_now = int(time.time()) if now is None else now
    next_at = int(task.get("nextRecoveryAt") or 0)
    if next_at and cur_now < next_at:
        return False, "backoff_pending"
    return True, reason


def _is_task_settled(task: dict[str, Any]) -> bool:
    st = task.get("status")
    if st == "done":
        if _is_inline_claimed_task(task) or task.get("deliveryState") in {"inline_ready", "returned_inline"}:
            return task.get("inlineReturned") is True and task.get("deliveryState") == "returned_inline"
        return True
    if st == "queued":
        return task.get("receiptVerified") is True
    if st == "woken":
        return task.get("receiptVerified") is not False
    if st == "notified":
        return task.get("wakeChannel") == "notify" or task.get("deliveryState") == "notified"
    if st == "error":
        if task.get("executionIssue") == "protocol_worker_lost":
            return False
        if task.get("wakeStatus") == "woken":
            return task.get("receiptVerified") is not False
        if task.get("wakeStatus") == "notified":
            return True
        if not task.get("groupId") and not task.get("background"):
            return True
        return task.get("deliveryState") in {"delivered_verified", "notified"}
    return False


def _wake_result_is_settled(task: dict[str, Any]) -> bool:
    action = task.get("wakeStatus") or task.get("status")
    state = task.get("deliveryState") or ("notified" if action == "notified" else "submitted_unconfirmed")
    verified = task.get("receiptVerified") is True and state == "delivered_verified"
    return verified or (state == "notified" and action == "notified" and task.get("wakeChannel") == "notify")


def _is_group_truly_settled(gdata: dict[str, Any]) -> bool:
    """判断 Barrier 组是否真正完成回传结算（绝不盲信旧版仅记动作、未验证实收的 woken=True）。"""
    if gdata.get("woken") is not True:
        return False
    if gdata.get("receiptVerified") is True:
        if gdata.get("wakeDelivered") is False:
            return False
        d_st = gdata.get("deliveryState") or gdata.get("deliveryStatus")
        return d_st in (None, "", "delivered_verified")
    d_st = gdata.get("deliveryState") or gdata.get("deliveryStatus")
    if d_st == "notified" and gdata.get("wakeStatus") in (None, "notified"):
        return True
    wake_tid = gdata.get("wakeTask")
    if isinstance(wake_tid, str) and wake_tid:
        try:
            wrec = load_task(wake_tid)
            return _wake_result_is_settled(wrec)
        except Exception:
            return False
    return False


def _needs_group_terminal_receipt_recheck(task: dict[str, Any]) -> bool:
    """Barrier 组末位 cancelled/interrupted 成员已发组通知且待只读实收收敛时返回 True（绝不复活执行，绝不重发）。"""
    if not task.get("groupId"):
        return False
    if task.get("receiptVerified") is not False:
        return False
    if not (task.get("lastWakeMessage") and (task.get("receiptBaseline") or task.get("callerAgent") == "opencode")):
        return False
    d_state = str(task.get("deliveryState") or "")
    w_stat = str(task.get("wakeStatus") or "")
    return d_state in {"queued", "submitted_unconfirmed"} or w_stat in {"queued", "woken"}


def _group_member_recorded_terminal(task: dict[str, Any]) -> Optional[str]:
    """检查 group.json 是否已将本成员记为 cancelled/interrupted（防御旧版断电在取消写盘前的残留活跃态）。"""
    gid = task.get("groupId")
    if not isinstance(gid, str) or not gid:
        return None
    gdata = _read_group_readonly(gid)
    if not isinstance(gdata, dict):
        return None
    members = gdata.get("tasks") if isinstance(gdata.get("tasks"), dict) else {}
    entry = members.get(task.get("task"))
    if isinstance(entry, dict) and entry.get("status") in _UNRECOVERABLE_TERMINAL:
        return str(entry["status"])
    return None


def _infer_persisted_member_terminal_state(member: dict[str, Any], mdir: Path) -> Optional[tuple[str, str]]:
    """根据成员磁盘上的可靠持久化证据推断其终结状态 (member_status, event)；未确切终结返回 None。"""
    st = str(member.get("status") or "")
    ev = str(member.get("event") or "")
    if st == "cancelled":
        return "cancelled", "cancelled"
    if st == "interrupted":
        return "interrupted", "interrupted"
    if st == "error":
        return "error", "error"
    if st == "done":
        return "done", ev or "stop"
    if st == "barrier_waiting":
        if member.get("mode") == "protocol":
            if _has_verified_protocol_result(member, mdir):
                return "done", ev or "stop"
            if ev == "error" and member.get("executionIssue"):
                return "error", "error"
            return None
        if ev in {"stop", "needs_input"} and member.get("replySequence") is not None and _has_valid_watch_binding(member):
            return "done", ev
        if ev == "error" and member.get("executionIssue") and _has_valid_watch_binding(member):
            return "error", "error"
        return None
    if st in {"woken", "notified"} and ev not in {"cancelled", "interrupted", "error"}:
        return "done", ev or "stop"
    return None


def _readonly_receipt_available(task: dict[str, Any]) -> Optional[bool]:
    """完全只读检查原会话是否已出现匹配的新增消息（不改账本、不发网络请求、无副作用）。"""
    if _is_confirmed_pre_send_deferred(task):
        return None
    baseline = task.get("receiptBaseline")
    msg = task.get("lastWakeMessage")
    if not isinstance(baseline, dict) or not isinstance(msg, str) or not msg:
        return None
    scan = receipt_mod.find_authoritative_matches(
        str(task.get("callerAgent") or ""),
        str(task.get("callerSession") or ""),
        baseline,
        msg,
        adapters,
    )
    if not scan.get("available"):
        return None
    return len(scan.get("anchors") or []) > 0


def _read_group_readonly(group_id: str) -> Optional[dict[str, Any]]:
    try:
        gfile = groups_root() / group_id / "group.json"
        if not gfile.is_file():
            return None
        raw = json.loads(gfile.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else None
    except Exception:
        return None


def diagnose_task_recovery(task: dict[str, Any], path: Path) -> dict[str, Any]:
    """纯只读单任务恢复诊断：不写盘、不建锁、不拉进程、不发通知。"""
    st = str(task.get("status") or "")
    ev = str(task.get("event") or "")
    mode = str(task.get("mode") or "desktop")
    worker_active = worker_lock_active(path)
    proto_active, proto_kind = _protocol_worker_active(task, path) if (mode == "protocol" and st in {"starting", "working"}) else (worker_active, "worker_lock")
    base: dict[str, Any] = {
        "state": "settled",
        "reason": "completed",
        "action": "none",
        "canAutoRecover": False,
        "requiresManualConfirm": False,
        "workerActive": worker_active,
    }
    if task.get("recoveredAt") is not None:
        base["recoveredAt"] = task["recoveredAt"]
    if task.get("recoveryCount") is not None:
        base["recoveryCount"] = task["recoveryCount"]
    if task.get("recoverySource") is not None:
        base["recoverySource"] = task["recoverySource"]

    if task.get("archivedAt") is not None:
        base.update(state="archived", reason="task_archived", action="none", canAutoRecover=False)
        return base

    if st in _UNRECOVERABLE_TERMINAL or (not task.get("groupId") and ev in _UNRECOVERABLE_TERMINAL):
        if _needs_group_terminal_receipt_recheck(task):
            pass  # 组末位已取消/打断成员已发出组通知待实收：转入下方只读实收诊断
        else:
            if st == "cancelled" or ev == "cancelled":
                base.update(state="terminal_cancelled", reason="task_cancelled", action="none", canAutoRecover=False)
            else:
                base.update(state="terminal_interrupted", reason="user_interrupted", action="none", canAutoRecover=False)
            return base

    if st in {"starting", "watching", "working", "watch_failed", "launch_failed"}:
        grp_term = _group_member_recorded_terminal(task)
        if grp_term in _UNRECOVERABLE_TERMINAL:
            if grp_term == "cancelled":
                base.update(state="terminal_cancelled", reason="task_cancelled", action="none", canAutoRecover=False)
            else:
                base.update(state="terminal_interrupted", reason="user_interrupted", action="none", canAutoRecover=False)
            return base

    if st == "prepared":
        base.update(state="not_recoverable", reason="unconfirmed_task", action="confirm_if_dispatched", canAutoRecover=False)
        return base

    if st in {"starting", "watching", "working"} and (proto_active if mode == "protocol" else worker_active):
        if task.get("recoveryState") == "waiting_target":
            base.update(
                state="waiting_target",
                reason=str(task.get("recoveryReason") or "target_not_ready"),
                action="wait_target_ready",
                canAutoRecover=True,
            )
        elif task.get("recoveredAt") is not None:
            base.update(state="recovered_watching", reason="watcher_resumed", action="none", canAutoRecover=False)
        elif mode == "protocol" and not worker_active:
            base.update(state="healthy_active", reason=proto_kind, action="none", canAutoRecover=False)
        else:
            base.update(state="healthy_active", reason="worker_active", action="none", canAutoRecover=False)
        return base

    if mode == "protocol" and st in {"starting", "working"}:
        if _has_reliable_unsent_result(task, path):
            base.update(
                state="pending_delivery",
                reason="protocol_result_persisted_unsent",
                action="auto_recover_delivery",
                canAutoRecover=True,
            )
        else:
            base.update(
                state="manual_required",
                reason="protocol_worker_lost",
                action="inspect_and_redispatch_manually",
                canAutoRecover=False,
            )
        return base

    if mode != "protocol" and st in {"starting", "watching", "working", "watch_failed", "launch_failed"}:
        if not _has_valid_watch_binding(task):
            base.update(state="not_recoverable", reason="unconfirmed_or_unbound", action="confirm_if_dispatched", canAutoRecover=False)
            return base
        if _is_inline_claimed_task(task):
            base.update(state="healthy_active", reason="inline_waiting_caller", action="read_result", canAutoRecover=False)
            return base
        if _has_reliable_unsent_result(task, path):
            base.update(
                state="pending_delivery",
                reason="result_persisted_unsent",
                action="auto_recover_delivery",
                canAutoRecover=True,
            )
            return base
        adapter = adapters.REGISTRY.get(task["targetAgent"])
        ready, ready_reason = adapter.storage_ready(task)
        if not ready:
            base.update(state="waiting_target", reason=ready_reason, action="wait_target_ready", canAutoRecover=True)
            return base
        try:
            obs = adapter.observe(task)
            if obs.is_terminal:
                base.update(
                    state="needs_watch_recovery",
                    reason="offline_terminal_detected",
                    action="auto_resume_watch",
                    canAutoRecover=True,
                )
                return base
        except Exception:
            pass
        reason = st if st in {"watch_failed", "launch_failed"} else "watcher_not_running"
        base.update(state="needs_watch_recovery", reason=reason, action="auto_resume_watch", canAutoRecover=True)
        return base

    if st == "sending":
        if _has_reliable_unsent_result(task, path):
            base.update(
                state="pending_delivery",
                reason="result_persisted_unsent",
                action="auto_recover_delivery",
                canAutoRecover=True,
            )
            return base
        found = _readonly_receipt_available(task)
        if found is True:
            base.update(state="recheck_ready", reason="late_receipt_detected", action="recheck_receipt", canAutoRecover=True)
        else:
            base.update(
                state="manual_required",
                reason="send_interrupted_unconfirmed",
                action="verify_caller_session_or_recheck",
                canAutoRecover=False,
            )
        return base

    if st == "barrier_waiting":
        gid = task.get("groupId")
        gdata = _read_group_readonly(gid) if isinstance(gid, str) and gid else None
        if isinstance(gdata, dict):
            if _is_group_truly_settled(gdata):
                base.update(
                    state="pending_finalize",
                    reason="group_already_settled",
                    action="auto_finalize_sibling",
                    canAutoRecover=True,
                )
                return base
            wake_tid = gdata.get("wakeTask")
            if isinstance(wake_tid, str) and wake_tid and not gdata.get("wakeBlocked"):
                try:
                    wdir = dispatches_root() / wake_tid
                    wrec = load_task(wake_tid)
                    if _wake_result_is_settled(wrec):
                        base.update(
                            state="pending_finalize",
                            reason="group_wake_settled_unsynced",
                            action="auto_finalize_sibling",
                            canAutoRecover=True,
                        )
                        return base
                    if _has_reliable_unsent_result(wrec, wdir):
                        base.update(
                            state="pending_delivery",
                            reason="group_wake_assigned_unsent",
                            action="auto_recover_group_wake",
                            canAutoRecover=True,
                        )
                        return base
                except Exception:
                    pass
            members = gdata.get("tasks") if isinstance(gdata.get("tasks"), dict) else {}
            gsize = gdata.get("groupSize")
            if isinstance(gsize, int) and len(members) == gsize and not wake_tid and not gdata.get("wakeBlocked"):
                all_done_now = True
                for mid, entry in members.items():
                    if isinstance(entry, dict) and entry.get("status") in _MEMBER_END:
                        continue
                    try:
                        mrec = load_task(mid)
                        if _infer_persisted_member_terminal_state(mrec, dispatches_root() / mid) is None:
                            all_done_now = False
                            break
                    except Exception:
                        all_done_now = False
                        break
                if all_done_now:
                    base.update(
                        state="pending_delivery",
                        reason="group_completed_unsent",
                        action="auto_recover_group_wake",
                        canAutoRecover=True,
                    )
                    return base
        base.update(state="barrier_waiting", reason="waiting_group_siblings", action="wait_group", canAutoRecover=False)
        return base

    if task.get("executionIssue") == "protocol_worker_lost":
        base.update(
            state="manual_required",
            reason="protocol_worker_lost",
            action="inspect_and_redispatch_manually",
            canAutoRecover=False,
        )
        return base

    d_state = str(task.get("deliveryState") or "")
    if st == "queued" and task.get("receiptVerified") is True:
        base.update(
            state="recovered_settled" if task.get("recoveredAt") is not None else "settled",
            reason="completed",
            action="read_result",
            canAutoRecover=False,
        )
        return base

    if (st == "queued" and task.get("receiptVerified") is not True) or (d_state == "queued" and task.get("receiptVerified") is False):
        found = _readonly_receipt_available(task)
        if found is True:
            base.update(state="recheck_ready", reason="queued_receipt_detected", action="recheck_receipt", canAutoRecover=True)
        else:
            base.update(
                state="awaiting_receipt",
                reason="queued_awaiting_session_consumption",
                action="recheck_receipt",
                canAutoRecover=True,
            )
        return base

    if (
        d_state == "submitted_unconfirmed"
        or st == "unknown"
        or (st == "woken" and task.get("receiptVerified") is False)
        or (task.get("wakeStatus") == "woken" and task.get("receiptVerified") is False)
    ):
        found = _readonly_receipt_available(task)
        if found is True:
            base.update(state="recheck_ready", reason="late_receipt_detected", action="recheck_receipt", canAutoRecover=True)
        else:
            reason = str(task.get("receiptDetail") or task.get("wakeIssue") or "delivery_unconfirmed")
            base.update(
                state="manual_required",
                reason=reason,
                action="verify_caller_session_or_recheck",
                canAutoRecover=False,
            )
        return base

    if st in {"deferred_busy", "deferred_draft", "deferred_window_mismatch", "deferred_no_flash", "not_queued"}:
        if mode != "protocol" and not _has_valid_watch_binding(task):
            base.update(state="not_recoverable", reason="unconfirmed_or_unbound", action="none", canAutoRecover=False)
            return base
        reason = str(task.get("detail") or task.get("receiptDetail") or task.get("wakeIssue") or task.get("issue") or st)
        if _legacy_task_allows_resend(task):
            eligible, why = _task_eligible_for_presend_auto_retry(task, path)
            if eligible:
                base.update(state="pending_delivery", reason=why, action="auto_retry_pre_send", canAutoRecover=True)
            elif why == "backoff_pending":
                base.update(state="pending_delivery", reason=reason, action="wait_retry_backoff", canAutoRecover=True)
            else:
                base.update(state="deferred_retryable", reason=reason, action="wake_retry", canAutoRecover=False)
        else:
            base.update(state="deferred_manual", reason=reason, action="read_result", canAutoRecover=False)
        return base

    if st == "error":
        base.update(
            state="terminal_error",
            reason=str(task.get("executionIssue") or task.get("issue") or "execution_error"),
            action="none",
            canAutoRecover=False,
        )
        return base

    if (_is_inline_claimed_task(task) or task.get("deliveryState") in {"inline_ready", "returned_inline"}) and st == "done":
        if task.get("inlineReturned") is True and task.get("deliveryState") == "returned_inline":
            base.update(state="settled", reason="returned_inline", action="read_result", canAutoRecover=False)
        else:
            base.update(state="inline_ready", reason="inline_ready_pending_owner_read", action="read_result", canAutoRecover=False)
        return base

    if task.get("recoveredAt") is not None:
        base.update(
            state="recovered_settled",
            reason=str(task.get("recoveryReason") or "completed"),
            action="read_result" if st in READABLE_RESULT_STATUSES else "none",
            canAutoRecover=False,
        )
        return base

    base.update(
        state="settled",
        reason="completed",
        action="read_result" if st in READABLE_RESULT_STATUSES else "none",
        canAutoRecover=False,
    )
    return base


def _detect_autostart_status() -> dict[str, Any]:
    """只读探测当前 HOME 下是否已配置登录自启（绝不修改任何全局配置）。"""
    la_dir = Path.home() / "Library/LaunchAgents"
    plists: list[str] = []
    if la_dir.is_dir():
        try:
            for p in sorted(la_dir.glob("*synapse*.plist")):
                if p.is_file():
                    plists.append(str(p))
        except OSError:
            pass
    return {
        "launchctlDisabled": bool(os.environ.get("SYNAPSE_DISABLE_LAUNCHCTL")),
        "serviceSurrogateConfigured": bool((os.environ.get("SYNAPSE_RECOVERY_SERVICE_CMD") or "").strip()),
        "launchAgentPlists": plists,
        "appBundleInstalled": Path("/Applications/AgentSynapse.app").is_dir(),
    }


def diagnose_recovery(limit: int = 200) -> dict[str, Any]:
    """纯只读全局恢复诊断（供 CLI setup --doctor 与 MCP synapse_agents 展示，零副作用）。"""
    root = dispatches_root()
    counts: dict[str, int] = {}
    items: list[dict[str, Any]] = []
    if root.is_dir():
        subs = sorted(
            (p for p in root.iterdir() if p.is_dir() and re.fullmatch("[a-f0-9]{32}", p.name)),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for sub in subs[:limit]:
            try:
                task = load_task(sub.name)
                diag = diagnose_task_recovery(task, sub)
            except Exception:
                continue
            st = diag["state"]
            counts[st] = counts.get(st, 0) + 1
            if st not in {"settled", "inline_ready", "archived", "terminal_interrupted", "terminal_cancelled", "terminal_error", "recovered_settled"}:
                items.append({
                    "task": task["task"],
                    "status": task.get("status"),
                    "mode": task.get("mode", "desktop"),
                    "target": f"{task.get('targetAgent', '')}:{task.get('targetSession', '')}",
                    "caller": f"{task.get('callerAgent', '')}:{task.get('callerSession', '')}",
                    "groupId": task.get("groupId"),
                    "recovery": diag,
                })
    recoverable_count = sum(1 for it in items if it["recovery"].get("canAutoRecover"))
    manual_count = sum(1 for it in items if it["recovery"].get("state") in {"manual_required", "deferred_manual", "deferred_retryable"})
    return {
        "readOnly": True,
        "recoverableCount": recoverable_count,
        "manualAttentionCount": manual_count,
        "countsByState": counts,
        "tasks": items,
        "autostart": _detect_autostart_status(),
    }


def _verify_group_provenance_for_recheck(task: dict[str, Any]) -> bool:
    """只读复核前先校验 Barrier 组归属，避免为损坏/混组认领原会话实收。"""
    gid = task.get("groupId")
    if not gid:
        return True
    try:
        gdir = group_folder(gid)
        with locked(gdir):
            gfile = gdir / "group.json"
            if not gfile.is_file():
                return False
            gdata = json.loads(gfile.read_text(encoding="utf-8"))
            if not isinstance(gdata, dict):
                return False
            _inspect_group_members_on_disk(gdata, task)
            if gdata.get("wakeTask") != task["task"]:
                return False
            expected_msg = _render_group_notice(gdata)
            if task.get("lastWakeMessage") and task["lastWakeMessage"] != expected_msg:
                return False
            return True
    except Exception:
        return False


def _converge_unconfirmed_delivery_locked(
    task: dict[str, Any],
    *,
    source: str,
    interrupted_send: bool = False,
    queued: bool = False,
) -> dict[str, Any]:
    """在已持 task 目录锁下，对发送中断/排队/回执丢失任务执行纯只读实收收敛，绝不盲发。"""
    now = int(time.time())
    prev_count = int(task.get("recoveryCount") or 0)
    gid = task.get("groupId")
    if gid and not _verify_group_provenance_for_recheck(task):
        if interrupted_send or task.get("status") == "sending":
            save_task(
                task,
                "deferred_window_mismatch",
                detail="group_provenance_unverified",
                deliveryState="deferred",
                deliveryPhase="unconfirmed",
                receiptVerified=False,
                receiptDetail="group_provenance_unverified",
                receiptAnchor=None,
                autoResendAllowed=False,
                recoveryState="manual_required",
                recoveryReason="group_provenance_unverified",
                recoveryAction="inspect_caller_session",
                recoveredAt=now,
                recoverySource=source,
                recoveryCount=prev_count + 1,
            )
        return public_view(task)

    if _is_confirmed_pre_send_deferred(task):
        task.pop("receiptBaseline", None)
        task.pop("sendAttemptedAt", None)
        save_task(
            task,
            task["status"],
            deliveryState="deferred",
            deliveryPhase="deferred_pre_send",
            receiptVerified=False,
            receiptDetail=task.get("receiptDetail") or task.get("detail") or "deferred",
            receiptAnchor=None,
            autoResendAllowed=bool(task.get("autoResendAllowed")),
        )
        return public_view(task)

    result: Optional[dict[str, Any]] = None
    msg = task.get("lastWakeMessage")
    baseline = task.get("receiptBaseline")
    if task.get("submitObserved") is False and isinstance(baseline, dict) and isinstance(msg, str) and msg:
        next_st = "unknown" if task.get("status") == "sending" else task["status"]
        unproven_conv = {
            "status": next_st,
            "deliveryState": "submitted_unconfirmed",
            "receiptVerified": False,
            "receiptDetail": "unproven_submit_cannot_claim_external_match",
            "receiptAnchor": None,
            "autoResendAllowed": False,
        }
        save_task(
            task,
            next_st,
            deliveryState="submitted_unconfirmed",
            deliveryPhase="unconfirmed",
            receiptVerified=False,
            receiptDetail="unproven_submit_cannot_claim_external_match",
            receiptAnchor=None,
            autoResendAllowed=False,
            recoveryState="manual_required",
            recoveryReason="unproven_submit_cannot_claim_external_match",
            recoveryAction="inspect_caller_session",
            recoveredAt=now,
            recoverySource=source,
            recoveryCount=prev_count + 1,
        )
        if task.get("conversationId") and task.get("wakeMessageId"):
            conv_mod.update_message_receipt(
                str(task["conversationId"]),
                str(task["wakeMessageId"]),
                unproven_conv,
            )
        return public_view(task)

    if task.get("callerAgent") == "opencode" and isinstance(msg, str) and msg:
        if bound_session.get_binding("opencode", str(task.get("callerSession") or ""), include_revoked=True) is not None:
            try:
                result = bound_session.recheck_bound_delivery(
                    agent="opencode",
                    session=str(task.get("callerSession") or ""),
                    request_id=task["task"],
                    message=msg,
                )
            except Exception:
                result = None
    elif isinstance(baseline, dict) and isinstance(msg, str) and msg:
        result = receipt_mod.verify_session_receipt(
            str(task.get("callerAgent") or ""),
            str(task.get("callerSession") or ""),
            baseline,
            msg,
            adapters,
            claim_id=task["task"],
            timeout=0,
            queued=queued or task.get("deliveryState") == "queued",
            composer_channel=str(task.get("wakeChannel") or "").startswith("app"),
        )

    if isinstance(result, dict) and result.get("receiptVerified") is True:
        if not task.get("receiptVerified"):
            result["receiptDetail"] = "late_authoritative_session_event_verified"
        task.pop("wakeIssue", None)
        task.pop("detail", None)
        if task.get("executionIssue"):
            task["issue"] = task["executionIssue"]
        else:
            task.pop("issue", None)
        final = task["event"] if task.get("event") in {"cancelled", "error", "interrupted"} else "woken"
        fb_id = task.get("fallbackNotificationId")
        if isinstance(fb_id, str) and fb_id.startswith("synapse-fallback-") and task.get("fallbackNotificationDismissedId") != fb_id:
            if adapters.dismiss_macos_notification(fb_id):
                task["fallbackNotificationDismissedId"] = fb_id
                task.pop("fallbackNotificationId", None)
        verified_fields = {k: v for k, v in result.items() if k in {
            "deliveryState", "receiptVerified", "receiptDetail", "receiptAnchor",
            "expectedSha256", "autoResendAllowed", "messageId", "receiptMatchMode",
        }}
        save_task(
            task,
            final,
            wakeStatus="woken",
            deliveryPhase="settled",
            recoveryState="recovered_verified",
            recoveryReason="queued_receipt_verified" if queued else "late_receipt_verified",
            recoveryAction="read_result",
            recoveredAt=now,
            recoverySource=source,
            recoveryCount=prev_count + 1,
            **verified_fields,
        )
        if task.get("conversationId") and task.get("wakeMessageId"):
            conv_mod.update_message_receipt(
                str(task["conversationId"]),
                str(task["wakeMessageId"]),
                {"status": final, **{k: v for k, v in verified_fields.items() if k != "messageId"}},
            )
        return public_view(task)

    r_detail = str((result or {}).get("receiptDetail") or "")
    if isinstance(result, dict) and r_detail in {
        "late_duplicate_detected",
        "duplicate_receipt_detected",
        "ambiguous_concurrent_or_serial_receipt",
    }:
        next_st = "unknown" if task.get("status") == "sending" else task["status"]
        save_task(
            task,
            next_st,
            deliveryState="submitted_unconfirmed",
            deliveryPhase="unconfirmed",
            receiptVerified=False,
            receiptDetail=r_detail,
            receiptAnchor=result.get("receiptAnchor"),
            autoResendAllowed=False,
            recoveryState="manual_required",
            recoveryReason=r_detail,
            recoveryAction="inspect_caller_session",
            recoveredAt=now,
            recoverySource=source,
            recoveryCount=prev_count + 1,
        )
        if task.get("conversationId") and task.get("wakeMessageId"):
            conv_mod.update_message_receipt(
                str(task["conversationId"]),
                str(task["wakeMessageId"]),
                {
                    "status": next_st,
                    "deliveryState": "submitted_unconfirmed",
                    "receiptVerified": False,
                    "receiptDetail": r_detail,
                    "receiptAnchor": result.get("receiptAnchor"),
                    "autoResendAllowed": False,
                },
            )
        return public_view(task)

    if interrupted_send or task.get("status") == "sending":
        if isinstance(result, dict) and result.get("deliveryState") == "queued":
            save_task(
                task,
                "queued",
                wakeStatus="queued",
                deliveryState="queued",
                deliveryPhase="queued",
                receiptVerified=False,
                receiptDetail=r_detail or "queued_awaiting_session_consumption",
                autoResendAllowed=False,
                recoveryState="awaiting_receipt",
                recoveryReason="queued_awaiting_session_consumption",
                recoveryAction="recheck_receipt",
                recoveredAt=now,
                recoverySource=source,
                recoveryCount=prev_count + 1,
            )
            return public_view(task)
        reason = r_detail if r_detail and r_detail not in {"receipt_timeout_unconfirmed", "queued_awaiting_session_consumption"} else "send_interrupted_unconfirmed"
        save_task(
            task,
            "unknown",
            wakeIssue="send_interrupted_unconfirmed",
            issue=task.get("executionIssue") or "send_interrupted_unconfirmed",
            deliveryState="submitted_unconfirmed",
            deliveryPhase="unconfirmed",
            receiptVerified=False,
            receiptDetail=reason,
            receiptAnchor=None,
            autoResendAllowed=False,
            recoveryState="manual_required",
            recoveryReason="send_interrupted_unconfirmed",
            recoveryAction="verify_caller_session_or_recheck",
            recoveredAt=now,
            recoverySource=source,
            recoveryCount=prev_count + 1,
        )
        return public_view(task)

    # 非 sending 的 queued / submitted_unconfirmed 未收敛时保持原状、绝不重发
    return public_view(task)


def recover_tasks(
    source: str = "startup",
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """重启/崩溃后自动恢复入口：幂等、并发安全、严禁重放协议 prompt、严禁盲发未知态通知、严禁复活终态/取消/打断/未确认/归档任务。"""
    if dry_run:
        return diagnose_recovery()

    now = int(time.time())
    summary: dict[str, Any] = {
        "source": source,
        "scanned": 0,
        "resumedWatch": [],
        "waitingTarget": [],
        "deliveredUnsent": [],
        "convergedReceipts": [],
        "finalizedSiblings": [],
        "manualRequired": [],
        "activeUntouched": [],
        "skipped": [],
        "errors": [],
    }

    with _recovery_lock():
        root = dispatches_root()
        need_launch: list[tuple[str, bool]] = []  # (task_id, target_ready)

        if root.is_dir():
            for sub in sorted(root.iterdir()):
                if not sub.is_dir() or not re.fullmatch("[a-f0-9]{32}", sub.name):
                    continue
                tid = sub.name
                summary["scanned"] += 1
                try:
                    with locked(sub):
                        task = load_task(tid)
                        st = str(task.get("status") or "")
                        ev = str(task.get("event") or "")
                        mode = str(task.get("mode") or "desktop")

                        def _retry_pending_fallback_dismiss() -> None:
                            fb_id = task.get("fallbackNotificationId")
                            if (
                                task.get("receiptVerified") is True
                                and isinstance(fb_id, str)
                                and fb_id.startswith("synapse-fallback-")
                                and task.get("fallbackNotificationDismissedId") != fb_id
                            ):
                                if adapters.dismiss_macos_notification(fb_id):
                                    task["fallbackNotificationDismissedId"] = fb_id
                                    task.pop("fallbackNotificationId", None)
                                    save_task(task, task["status"])
                                    summary.setdefault("dismissedNotifications", []).append(tid)

                        # 负例硬闸门：归档、取消、打断、未确认、已终结正常任务绝不复活
                        if task.get("archivedAt") is not None:
                            summary["skipped"].append({"task": tid, "reason": "archived"})
                            continue
                        if st in _UNRECOVERABLE_TERMINAL or (not task.get("groupId") and ev in _UNRECOVERABLE_TERMINAL):
                            if not _needs_group_terminal_receipt_recheck(task):
                                _retry_pending_fallback_dismiss()
                                summary["skipped"].append({"task": tid, "reason": "terminal_" + (st if st in _UNRECOVERABLE_TERMINAL else ev)})
                                continue
                        if st == "prepared":
                            summary["skipped"].append({"task": tid, "reason": "unconfirmed_task"})
                            continue
                        if (_is_inline_claimed_task(task) or task.get("deliveryState") == "inline_ready") and st == "done" and not _is_task_settled(task):
                            summary["skipped"].append({"task": tid, "reason": "inline_ready_pending_read"})
                            continue
                        if _is_task_settled(task):
                            _retry_pending_fallback_dismiss()
                            summary["skipped"].append({"task": tid, "reason": "settled"})
                            continue

                        # 防御旧版取消/打断在组通知前断电导致 task.json 仍留活跃态：同步终态，绝不重拉 watcher
                        if st in {"starting", "watching", "working", "watch_failed", "launch_failed"}:
                            grp_term = _group_member_recorded_terminal(task)
                            if grp_term in _UNRECOVERABLE_TERMINAL:
                                save_task(task, grp_term, event=grp_term)
                                summary["skipped"].append({"task": tid, "reason": "terminal_" + grp_term})
                                continue

                        # 严禁按 PID 单独认活：优先内核 worker.lock，对协议任务额外核验可信进程身份与任务匹配（保护 R7 旧 worker 与 R8 启动窗口）
                        if st in {"starting", "watching", "working"}:
                            if mode == "protocol":
                                alive, _ = _protocol_worker_active(task, sub)
                                if alive:
                                    summary["activeUntouched"].append(tid)
                                    continue
                            elif worker_lock_active(sub):
                                summary["activeUntouched"].append(tid)
                                continue

                        prev_count = int(task.get("recoveryCount") or 0)

                        # 1) 协议执行进程失联：绝不重放 prompt；有已持久化且匹配 SHA-256 的结果才只读收敛
                        if mode == "protocol" and st in {"starting", "working"}:
                            if _has_reliable_unsent_result(task, sub):
                                task["recoveryState"] = "recovered_delivery"
                                task["recoveryReason"] = "protocol_result_persisted_unsent"
                                task["recoveredAt"] = now
                                task["recoverySource"] = source
                                task["recoveryCount"] = prev_count + 1
                                task.setdefault("event", "stop" if _has_verified_protocol_result(task, sub) else "error")
                                task.setdefault("replySequence", 1)
                                task.setdefault("binding", {"anchor": 0, "transport": task.get("transport", "acp")})
                                sent_now = False
                                if task["event"] == "stop":
                                    if task.get("background") or task.get("groupId"):
                                        sent_now = _complete_with_barrier_or_wake(task)
                                    else:
                                        save_task(task, "done", deliveryPhase="settled", recoveryState="recovered_settled", recoveryAction="read_result")
                                        sent_now = True
                                else:
                                    if task.get("background") or task.get("groupId"):
                                        sent_now = _record_barrier_member_and_maybe_wake(task, member_status="error")
                                    else:
                                        save_task(task, "error")
                                        sent_now = True
                                if sent_now:
                                    summary["deliveredUnsent"].append(tid)
                            else:
                                task["executionIssue"] = "protocol_worker_lost"
                                task["issue"] = "protocol_worker_lost"
                                task["event"] = "error"
                                task["autoResendAllowed"] = False
                                task["recoveryState"] = "manual_required"
                                task["recoveryReason"] = "protocol_worker_lost"
                                task["recoveryAction"] = "inspect_and_redispatch_manually"
                                task["recoveredAt"] = now
                                task["recoverySource"] = source
                                task["recoveryCount"] = prev_count + 1
                                if task.get("groupId"):
                                    _record_barrier_member_and_maybe_wake(task, member_status="error")
                                else:
                                    save_task(
                                        task,
                                        "unknown",
                                        deliveryState="not_sent",
                                        deliveryPhase="unconfirmed",
                                        receiptVerified=False,
                                        receiptDetail="protocol_worker_lost",
                                    )
                                summary["manualRequired"].append({"task": tid, "reason": "protocol_worker_lost"})
                            continue

                        # 2) 已确认且有绑定的监听任务无活 worker
                        if mode != "protocol" and st in {"starting", "watching", "working", "watch_failed", "launch_failed"}:
                            if not _has_valid_watch_binding(task):
                                summary["skipped"].append({"task": tid, "reason": "unconfirmed_or_unbound"})
                                continue
                            # 原请求直返（显式 inline 或已被等待请求认领的 auto）任务绝不拉起常驻 watcher、绝不写发起端输入框、绝不发系统通知；
                            # 若目标已在离线期间静默到达终态，则仅只读落盘 inline_ready 待取态，供发起方归属校验后读取。
                            if _is_inline_claimed_task(task):
                                adapter = adapters.REGISTRY.get(task["targetAgent"])
                                settle_map = _settle_map_from_env()
                                try:
                                    obs = adapter.observe(task)
                                except Exception:
                                    obs = None
                                if obs is not None and obs.is_terminal and _watch_paths_settled_quiet(adapter, task, settle_map.get(obs.kind, 3.0)):
                                    _settle_inline_observation_locked(task, obs, source=source)
                                    summary.setdefault("readyInline", []).append(tid)
                                else:
                                    summary["activeUntouched"].append(tid)
                                continue
                            if _has_reliable_unsent_result(task, sub):
                                task["recoveryState"] = "recovered_delivery"
                                task["recoveryReason"] = "result_persisted_unsent"
                                task["recoveredAt"] = now
                                task["recoverySource"] = source
                                task["recoveryCount"] = prev_count + 1
                                m_status = "error" if task.get("event") == "error" else "done"
                                if _record_barrier_member_and_maybe_wake(task, member_status=m_status):
                                    summary["deliveredUnsent"].append(tid)
                                continue
                            adapter = adapters.REGISTRY.get(task["targetAgent"])
                            ready, ready_reason = adapter.storage_ready(task)
                            task.pop("issue", None)
                            save_task(
                                task,
                                "starting",
                                recoveryState="recovered_watching" if ready else "waiting_target",
                                recoveryReason=("watch_failed" if st == "watch_failed" else "launch_failed" if st == "launch_failed" else "watcher_not_running") if ready else ready_reason,
                                recoveryAction="none" if ready else "wait_target_ready",
                                recoveredAt=now,
                                recoverySource=source,
                                recoveryCount=prev_count + 1,
                            )
                            need_launch.append((tid, ready))
                            continue

                        # 3) 发送中断（status == sending）
                        if st == "sending":
                            if _has_reliable_unsent_result(task, sub):
                                task["recoveryState"] = "recovered_delivery"
                                task["recoveryReason"] = "result_persisted_unsent"
                                task["recoveredAt"] = now
                                task["recoverySource"] = source
                                task["recoveryCount"] = prev_count + 1
                                gid = task.get("groupId")
                                if gid:
                                    msg = _prepare_group_wake(task)
                                    if msg is not None:
                                        wres = _deliver_wake(task, custom_message=msg)
                                        _sync_group_delivery_state(gid, wres)
                                        summary["deliveredUnsent"].append(tid)
                                else:
                                    _deliver_wake(task)
                                    summary["deliveredUnsent"].append(tid)
                            else:
                                before_ver = bool(task.get("receiptVerified"))
                                wres = _converge_unconfirmed_delivery_locked(task, source=source, interrupted_send=True)
                                if task.get("groupId"):
                                    _sync_group_delivery_state(task["groupId"], wres)
                                if wres.get("receiptVerified") and not before_ver:
                                    summary["convergedReceipts"].append(tid)
                                else:
                                    summary["manualRequired"].append({"task": tid, "reason": wres.get("receiptDetail") or "send_interrupted_unconfirmed"})
                            continue

                        # 4) 排队未消费或回执丢失/未确认：仅只读复核收敛，绝不盲发（已实收 queued 已在前置 settled 跳过）
                        d_state = str(task.get("deliveryState") or "")
                        if (
                            (st == "queued" and task.get("receiptVerified") is not True)
                            or (d_state in {"queued", "submitted_unconfirmed"} and task.get("receiptVerified") is False)
                            or (st in {"unknown", "woken"} and task.get("receiptVerified") is False)
                            or (task.get("wakeStatus") in {"woken", "queued"} and task.get("receiptVerified") is False)
                        ):
                            if task.get("executionIssue") == "protocol_worker_lost" and not task.get("groupId"):
                                summary["manualRequired"].append({"task": tid, "reason": "protocol_worker_lost"})
                                continue
                            before_ver = bool(task.get("receiptVerified"))
                            before_det = task.get("receiptDetail")
                            is_q = st == "queued" or d_state == "queued"
                            wres = _converge_unconfirmed_delivery_locked(task, source=source, queued=is_q)
                            changed = (bool(wres.get("receiptVerified")) != before_ver) or (wres.get("receiptDetail") != before_det)
                            if changed and task.get("groupId"):
                                _sync_group_delivery_state(task["groupId"], wres)
                            if wres.get("receiptVerified") and not before_ver:
                                summary["convergedReceipts"].append(tid)
                            elif wres.get("receiptDetail") in {"late_duplicate_detected", "duplicate_receipt_detected", "ambiguous_concurrent_or_serial_receipt"}:
                                summary["manualRequired"].append({"task": tid, "reason": wres.get("receiptDetail")})
                            continue

                        # 5) 确切未尝试的写前瞬时失败：在有界重试配额与退避窗内安全补偿，无绑定/未确认历史单绝不触碰
                        if st == "not_queued":
                            eligible, reason = _task_eligible_for_presend_auto_retry(task, sub, now=now)
                            if eligible:
                                # 发前重读磁盘确认未被外部（如 App setTaskArchived）并发归档
                                fresh = load_task(tid)
                                if fresh.get("archivedAt") is not None:
                                    summary["skipped"].append({"task": tid, "reason": "archived"})
                                    continue
                                task = fresh
                                gid = task.get("groupId")
                                prev_retries = int(task.get("autoRetryCount") or 0)
                                new_retries = prev_retries + 1
                                task["autoRetryCount"] = new_retries
                                task["lastAutoRetryAt"] = now
                                task.pop("nextRecoveryAt", None)
                                task["recoveryState"] = "recovered_delivery"
                                task["recoveryReason"] = reason
                                task["recoveredAt"] = now
                                task["recoverySource"] = source
                                task["recoveryCount"] = prev_count + 1
                                wres: Optional[dict[str, Any]] = None
                                if gid:
                                    msg = _prepare_group_wake(task)
                                    if msg is not None:
                                        wres = _deliver_wake(task, custom_message=msg)
                                        if wres.get("archivedAt") is None:
                                            _sync_group_delivery_state(gid, wres)
                                else:
                                    wres = _deliver_wake(task)
                                if wres is not None and wres.get("archivedAt") is None:
                                    summary["deliveredUnsent"].append(tid)
                                    if wres.get("deliveryState") == "deferred" and wres.get("autoResendAllowed") is True:
                                        schedule = _presend_backoff_schedule()
                                        delay = schedule[min(prev_retries, len(schedule) - 1)]
                                        cur_rec = load_task(tid)
                                        if cur_rec.get("archivedAt") is None:
                                            extra_b: dict[str, Any] = {"nextRecoveryAt": now + delay}
                                            if new_retries >= MAX_AUTO_PRESEND_RETRIES:
                                                extra_b["recoveryState"] = "deferred_retryable"
                                                extra_b["recoveryAction"] = "wake_retry"
                                            save_task(cur_rec, cur_rec["status"], **extra_b)
                            continue
                except Exception as exc:
                    summary["errors"].append({"task": tid, "error": type(exc).__name__})

        # 释放单任务锁后，在全局恢复锁内逐一拉起 watcher 并确认 worker.lock 交接（防并发双监听）
        for tid, target_ready in need_launch:
            tdir = dispatches_root() / tid
            try:
                with locked(tdir):
                    fresh = load_task(tid)
                    if fresh.get("status") != "starting" or fresh.get("archivedAt") is not None:
                        continue
                    if worker_lock_active(tdir):
                        summary["activeUntouched"].append(tid)
                        continue
                backend = _launch_watcher_for_recovery(fresh)
                if target_ready:
                    summary["resumedWatch"].append({"task": tid, "backend": backend})
                else:
                    summary["waitingTarget"].append({"task": tid, "backend": backend})
            except Exception as exc:
                try:
                    with locked(tdir):
                        cur = load_task(tid)
                        if cur.get("status") == "starting" and cur.get("archivedAt") is None:
                            save_task(
                                cur,
                                "launch_failed",
                                issue=type(exc).__name__,
                                recoveryState="launch_retry_pending",
                                recoveryReason=type(exc).__name__,
                                recoveryAction="retry_launch",
                            )
                except Exception:
                    pass
                summary["errors"].append({"task": tid, "error": type(exc).__name__})

        # 6) Barrier 组级收口扫描（成员结果已落盘但 group 未记齐、已分配通知者未发送、实收成功但组未更新、已唤醒兄弟卡 barrier_waiting）
        g_root = groups_root()
        if g_root.is_dir():
            for gsub in sorted(g_root.iterdir()):
                if not gsub.is_dir():
                    continue
                gid = gsub.name
                gfile = gsub / "group.json"
                if not gfile.is_file():
                    continue
                try:
                    with locked(gsub):
                        gdata = json.loads(gfile.read_text(encoding="utf-8"))
                        if not isinstance(gdata, dict):
                            continue
                        woken = _is_group_truly_settled(gdata)
                        wake_task = gdata.get("wakeTask")
                        wake_blocked = gdata.get("wakeBlocked")
                        members = gdata.get("tasks") if isinstance(gdata.get("tasks"), dict) else {}
                        gsize = gdata.get("groupSize")
                        # 6a) 成员结果/终态已可靠落盘但 group.json 尚未记齐（如写盘中断在 _save_group 前）：先校验归属再补记
                        if not woken and not wake_task and not wake_blocked and isinstance(gsize, int) and members:
                            sample_member: Optional[dict[str, Any]] = None
                            reconciled = False
                            for mid, entry in members.items():
                                if not re.fullmatch("[a-f0-9]{32}", mid) or not isinstance(entry, dict):
                                    continue
                                try:
                                    mdir = task_folder(mid)
                                    mrec = load_task(mid)
                                except Exception:
                                    continue
                                if sample_member is None:
                                    sample_member = mrec
                                if entry.get("status") in _MEMBER_END:
                                    continue
                                inferred = _infer_persisted_member_terminal_state(mrec, mdir)
                                if inferred is None:
                                    continue
                                m_status, m_event = inferred
                                entry.update(
                                    target=f"{mrec.get('targetAgent')}:{mrec.get('targetSession')}",
                                    status=m_status,
                                    event=m_event,
                                    replySequence=mrec.get("replySequence"),
                                    noFlash=bool(entry.get("noFlash") or mrec.get("noFlash")),
                                )
                                if mrec.get("executionIssue"):
                                    entry["executionIssue"] = mrec["executionIssue"]
                                reconciled = True
                            if reconciled and sample_member is not None:
                                try:
                                    _inspect_group_members_on_disk(gdata, sample_member)
                                    _save_group(gfile, gdata)
                                except (OSError, ValueError):
                                    gdata = json.loads(gfile.read_text(encoding="utf-8"))
                                    members = gdata.get("tasks") if isinstance(gdata.get("tasks"), dict) else {}
                        all_ended = (
                            isinstance(gsize, int)
                            and len(members) == gsize
                            and all(isinstance(v, dict) and v.get("status") in _MEMBER_END for v in members.values())
                        )
                        member_ids = list(members.keys())
                except Exception:
                    continue

                if woken:
                    for mid in member_ids:
                        if mid == wake_task:
                            continue
                        try:
                            mdir = task_folder(mid)
                            with locked(mdir):
                                sib = load_task(mid)
                                if sib.get("groupId") == gid and sib.get("status") == "barrier_waiting" and sib.get("archivedAt") is None:
                                    save_task(
                                        sib,
                                        "done",
                                        recoveryState="recovered_settled",
                                        recoveryReason="group_already_settled",
                                        recoveryAction="read_result",
                                        recoveredAt=now,
                                        recoverySource=source,
                                    )
                                    summary["finalizedSiblings"].append(mid)
                        except Exception:
                            continue
                elif wake_task and not wake_blocked:
                    # 6b) 已分配 wakeTask 但组未标记 woken：区分“实收已成功/状态已更新未回写组”与“已分配但从未发送”
                    try:
                        wdir = task_folder(wake_task)
                        with locked(wdir):
                            wrec = load_task(wake_task)
                            if wrec.get("archivedAt") is None and wrec.get("groupId") == gid:
                                if _has_reliable_unsent_result(wrec, wdir):
                                    msg = _prepare_group_wake(wrec, member_status=None)
                                    if msg is not None:
                                        wrec["recoveryState"] = "recovered_delivery"
                                        wrec["recoveryReason"] = "group_wake_assigned_unsent"
                                        wrec["recoveredAt"] = now
                                        wrec["recoverySource"] = source
                                        wrec["recoveryCount"] = int(wrec.get("recoveryCount") or 0) + 1
                                        wres = _deliver_wake(wrec, custom_message=msg)
                                        _sync_group_delivery_state(gid, wres)
                                        summary["deliveredUnsent"].append(wake_task)
                                elif _wake_result_is_settled(wrec) or wrec.get("deliveryState") in {"queued", "submitted_unconfirmed", "deferred", "delivered_verified", "notified"}:
                                    if _verify_group_provenance_for_recheck(wrec):
                                        before_waiting = []
                                        for mid in member_ids:
                                            if mid == wake_task:
                                                continue
                                            try:
                                                if load_task(mid).get("status") == "barrier_waiting":
                                                    before_waiting.append(mid)
                                            except Exception:
                                                continue
                                        _sync_group_delivery_state(gid, public_view(wrec))
                                        if _wake_result_is_settled(wrec):
                                            for mid in before_waiting:
                                                try:
                                                    if load_task(mid).get("status") == "done":
                                                        summary["finalizedSiblings"].append(mid)
                                                except Exception:
                                                    continue
                    except Exception as exc:
                        summary["errors"].append({"group": gid, "error": type(exc).__name__})
                elif all_ended and not wake_task and not wake_blocked and member_ids:
                    # 仅当全员均无发送痕迹时，安全补发唯一一次整组通知（优先选最后完成的未归档成员）
                    chosen_id: Optional[str] = None
                    chosen_key: tuple[int, int] = (-1, -1)
                    any_sent = False
                    for idx, mid in enumerate(member_ids):
                        try:
                            mrec = load_task(mid)
                        except Exception:
                            any_sent = True
                            break
                        if mrec.get("sendAttemptedAt") or mrec.get("lastWakeMessage") or mrec.get("receiptBaseline"):
                            any_sent = True
                            break
                        if mrec.get("archivedAt") is None:
                            rank = (int(mrec.get("updatedAt") or 0), idx)
                            if rank >= chosen_key:
                                chosen_key = rank
                                chosen_id = mid
                    if not any_sent and chosen_id:
                        try:
                            cdir = task_folder(chosen_id)
                            with locked(cdir):
                                crec = load_task(chosen_id)
                                if crec.get("archivedAt") is None:
                                    msg = _prepare_group_wake(crec, member_status=None)
                                    if msg is not None:
                                        crec["recoveryState"] = "recovered_delivery"
                                        crec["recoveryReason"] = "group_completed_unsent"
                                        crec["recoveredAt"] = now
                                        crec["recoverySource"] = source
                                        crec["recoveryCount"] = int(crec.get("recoveryCount") or 0) + 1
                                        wres = _deliver_wake(crec, custom_message=msg)
                                        _sync_group_delivery_state(gid, wres)
                                        summary["deliveredUnsent"].append(chosen_id)
                        except Exception as exc:
                            summary["errors"].append({"group": gid, "error": type(exc).__name__})

    return summary
