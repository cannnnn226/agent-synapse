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
from typing import Any, Callable, Optional

from . import opencode_run
from . import acp_client, adapters, agy_sidecar, bound_session, config as cfg_mod, conversations as conv_mod, protocol, receipt as receipt_mod, summary as summary_mod

FINAL_STATUSES = {
    "sending", "unknown", "queued", "woken", "notified", "not_queued", "done", "error", "route_blocked",
    "deferred_draft", "deferred_busy", "deferred_window_mismatch", "deferred_no_flash", "unsubmitted_residue",
    "barrier_waiting", "cancelled", "interrupted",
}
PROTECTED_PRUNE_STATUSES = {
    "prepared", "waiting_target", "starting", "watching", "working", "sending", "not_queued", "route_blocked",
    "barrier_waiting", "deferred_busy", "deferred_draft", "deferred_window_mismatch", "deferred_no_flash",
    "unsubmitted_residue", "watch_failed", "launch_failed",
}
READABLE_RESULT_STATUSES = {
    "done", "queued", "woken", "notified", "not_queued", "route_blocked",
    "deferred_draft", "deferred_busy", "deferred_window_mismatch", "deferred_no_flash", "unsubmitted_residue",
    "barrier_waiting",
}
WAKE_MODES = ("auto", "app", "desktop", "tui", "cli", "codex_queue", "notify")
RETURN_VIAS = ("auto", "wake", "inline")
MAX_INLINE_WAIT_SECONDS = 600.0
DEFAULT_DELIVER_WAIT_TIMEOUT_SECONDS = 600.0
MAX_DELIVER_WAIT_TIMEOUT_SECONDS = 3600.0
_DEFAULT_DELIVER_WAIT_BACKOFF = (0.35, 0.5, 1.0, 2.0)
SEND_ID_RE = re.compile(r"^send-[a-f0-9]{12}$")
WAITABLE_PREFLIGHT_REASONS: dict[str, str] = {
    **dict.fromkeys(adapters.AGY_WINDOW_WAIT_DETAILS, "waiting_app_window"),
    "preflight_session_not_matched": "waiting_session_match",
    "target_session_not_active": "waiting_session_match",
    "preflight_draft_not_empty": "waiting_draft_clear",
    "preflight_draft_present": "waiting_draft_clear",
    "preflight_draft_has_attachments": "waiting_attachments_clear",
    "preflight_attachments_present": "waiting_attachments_clear",
    "deferred_busy": "waiting_target_idle",
}
MAX_DEPTH = 2
_UNSET: Any = object()
_SWITCH_AUDIT_KEYS = (
    "sessionSwitched",
    "originalSessionRestored",
    "restoreVerified",
    "originalSessionLabel",
    "switchDecision",
    "restoreDetail",
)


def _extract_switch_audit(receipt: Optional[dict[str, Any]]) -> dict[str, Any]:
    if not isinstance(receipt, dict):
        return {}
    return {k: receipt[k] for k in _SWITCH_AUDIT_KEYS if receipt.get(k) is not None}


def _dispatch_evidence(channel: str, source: dict[str, Any]) -> dict[str, Any]:
    # 回传会重用任务顶层的证明与基线，派单和单向恢复时需独立保留本次快照。
    if channel == adapters.claude_peer.CHANNEL:
        return {"receiptBaseline": source.get("receiptBaseline")}
    if channel != adapters.AGY_SIDECAR:
        return {}
    return {key: source.get(key) for key in ("submitProofFile", "lastInFlightAttemptId", "receiptBaseline")}


def _is_unsubmitted_residue_receipt(receipt: Optional[dict[str, Any]]) -> bool:
    if not isinstance(receipt, dict):
        return False
    if receipt.get("submitObserved") is True:
        return False
    if receipt.get("status") == "unsubmitted_residue" or receipt.get("deliveryState") == "unsubmitted_residue":
        return True
    det = receipt.get("receiptDetail") or receipt.get("detail") or receipt.get("issue")
    return adapters.is_unsubmitted_residue_detail(str(det) if det is not None else None)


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


_HELD_WAIT_LOCKS: set[str] = set()
_HELD_WAIT_LOCKS_GUARD = threading.Lock()


@contextmanager
def deliver_wait_lock(path: Path):
    """独立于 watcher worker.lock 的派单等待互斥锁，防止并发恢复双投且避免自动 confirm 启动 watch 时互锁。"""
    lock_file = path / "deliver_wait.lock"
    lock_key = str(lock_file.resolve())
    with _HELD_WAIT_LOCKS_GUARD:
        if lock_key in _HELD_WAIT_LOCKS:
            already_held = True
        else:
            _HELD_WAIT_LOCKS.add(lock_key)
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
            with _HELD_WAIT_LOCKS_GUARD:
                _HELD_WAIT_LOCKS.discard(lock_key)
            os.close(fd)
            fd = None
        yield acquired
    finally:
        if fd is not None:
            os.close(fd)
        with _HELD_WAIT_LOCKS_GUARD:
            _HELD_WAIT_LOCKS.discard(lock_key)


def deliver_wait_lock_active(path: Path) -> bool:
    """纯只读检查派单等待锁 deliver_wait.lock 是否被活进程持有。"""
    lock_file = path / "deliver_wait.lock"
    if not lock_file.is_file():
        return False
    lock_key = str(lock_file.resolve())
    with _HELD_WAIT_LOCKS_GUARD:
        if lock_key in _HELD_WAIT_LOCKS:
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


_HELD_ATTEMPT_LOCKS: set[str] = set()
_HELD_ATTEMPT_LOCKS_GUARD = threading.Lock()


def _deliver_attempt_lock_active(path: Path) -> bool:
    """纯只读检查单次投递尝试锁 deliver_attempt.lock 是否被活进程或本进程线程持有。"""
    lock_file = path / "deliver_attempt.lock"
    lock_key = str(lock_file.resolve())
    with _HELD_ATTEMPT_LOCKS_GUARD:
        if lock_key in _HELD_ATTEMPT_LOCKS:
            return True
    if not lock_file.is_file():
        return False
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


def _drain_deliver_attempt_lock(path: Path, timeout: float = 1.5) -> bool:
    """在有限时间内等待正在执行的单次预检/投递尝试退出。
    返回 True 表示尝试已完全退出；返回 False 表示超时后仍有在途投递持有锁（绝不可假报已取消）。"""
    lock_file = path / "deliver_attempt.lock"
    deadline = time.monotonic() + max(0.0, float(timeout))
    if not lock_file.is_file() and not _deliver_attempt_lock_active(path):
        return True
    while True:
        if not _deliver_attempt_lock_active(path):
            if not lock_file.is_file():
                return True
            fd: Optional[int] = None
            try:
                fd = os.open(lock_file, os.O_RDONLY | os.O_NOFOLLOW)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fd, fcntl.LOCK_UN)
                return True
            except FileNotFoundError:
                return True
            except BlockingIOError:
                pass
            except OSError:
                return not _deliver_attempt_lock_active(path)
            finally:
                if fd is not None:
                    os.close(fd)
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.02)


@contextmanager
def _deliver_attempt_lock(path: Path):
    lock_file = path / "deliver_attempt.lock"
    lock_key = str(lock_file.resolve())
    fd = os.open(lock_file, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        with _HELD_ATTEMPT_LOCKS_GUARD:
            _HELD_ATTEMPT_LOCKS.add(lock_key)
        try:
            yield
        finally:
            with _HELD_ATTEMPT_LOCKS_GUARD:
                _HELD_ATTEMPT_LOCKS.discard(lock_key)
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _is_send_record_id(key: str) -> bool:
    return bool(SEND_ID_RE.fullmatch((key or "").strip().lower()))


def _resolve_wait_record_id(key: str) -> str:
    clean = (key or "").strip().lower()
    if SEND_ID_RE.fullmatch(clean):
        return clean
    return resolve_task_id(clean)


def _wait_record_folder(key: str) -> Path:
    full_key = _resolve_wait_record_id(key)
    root = dispatches_root()
    _private_dir(root)
    _private_dir(root / full_key)
    return root / full_key


def _load_wait_record(key: str, caller_check: Optional[tuple[str, str]] = None) -> dict[str, Any]:
    full_key = _resolve_wait_record_id(key)
    path = _wait_record_folder(full_key) / "task.json"
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError("unsafe_record")
    rec = json.loads(path.read_text(encoding="utf-8"))
    if rec.get("task") != full_key:
        raise PermissionError("corrupted_record")
    if caller_check is not None:
        if (rec.get("callerAgent"), rec.get("callerSession")) != caller_check:
            raise PermissionError("wrong_owner")
    return rec


def _save_wait_record(rec: dict[str, Any], status: str, **fields: Any) -> None:
    rec.update(status=status, updatedAt=int(time.time()), **fields)
    path = _wait_record_folder(rec["task"]) / "task.json"
    atomic_write(path, (json.dumps(rec, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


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
    view = {k: v for k, v in task.items() if k not in {"marker", "sha256", "readbackFailure"}}
    view.update(adapters.readback_failure_fields(task))
    if view.get("wakeChannel") == "acp" or _is_non_retryable_cold_start_record(view):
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
    return adapters.REGISTRY.caller_agents()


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
    allowed_callers = _all_known_agents() | {"cli", "mcp"}
    if caller_spec and caller_spec != "auto":
        caller_agent, caller_session = protocol.parse_endpoint(caller_spec, allowed_callers)
    else:
        detected = protocol.detect_caller_endpoint(allowed_callers)
        if not detected:
            raise ValueError("missing_caller_endpoint")
        caller_agent, caller_session = detected

    # 先校验端点语法，再按接收端能力判定。已知发起方、独立协议服务也可能没有监听器。
    user_cfg = cfg_mod.load_config()
    target_agent, target_session = protocol.parse_endpoint(target_spec, allowed_callers | set(user_cfg.get("acpCommands", {})))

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

    target_policy = cfg_mod.evaluate_route_policy(target_agent, requested_mode="auto", entry_kind="prepare", cfg=user_cfg)
    blocked = adapters.REGISTRY.prepare_blocked_reason(target_agent, target_policy, target_session)
    if blocked:
        raise ValueError(blocked)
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
    for field in ("wakeIssue", "detail", "receiptBaseline", "receiptAnchor", "readbackFailure", "wakeStatus", "_isGroupWake"):
        task.pop(field, None)
    if not task.get("executionIssue"):
        task.pop("issue", None)
    task["lastWakeMessage"] = message
    task["deliveryKind"] = "result"
    task["deliveryPhase"] = "send_attempted"
    task["sendAttemptedAt"] = int(time.time())
    save_task(task, "sending")
    try:
        receipt = adapters.wake_caller(task, message)
    except Exception as exc:
        task.pop("inFlightAttempt", None)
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
    task.pop("inFlightAttempt", None)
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
    acp_pre_send = task.get("resolvedWakeMode") == "acp" and d_state in {"binding_revoked", "unavailable"}
    if (d_state in ("deferred", "rejected") or acp_pre_send) and not receipt.get("receiptBaseline"):
        task.pop("sendAttemptedAt", None)
        task.pop("receiptBaseline", None)
        task["deliveryPhase"] = "deferred_pre_send"
    elif receipt.get("receiptVerified") is True or (next_status == "notified" and receipt.get("wakeChannel") == "notify"):
        _dismiss_record_fallback_notify_locked(task)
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
        done_c = err_c = can_c = oth_c = 0
        for _info in members.values():
            ev_m = str(_info.get("event") or _info.get("status") or "").strip().lower()
            if ev_m in ("stop", "done", "completed", "ok"):
                done_c += 1
            elif ev_m in ("cancelled", "canceled"):
                can_c += 1
            elif ev_m in ("error", "failed", "interrupted", "timeout"):
                err_c += 1
            else:
                oth_c += 1
        task["groupSummary"] = {
            "total": int(group.get("groupSize") or len(members)),
            "done": done_c,
            "error": err_c,
            "cancelled": can_c,
            "other": oth_c,
        }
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
        if status == "waiting_target":
            # 派单尚处于写前安全等待阶段（未提交至目标会话）：绝不认领外部同文，返回清晰等待态并保持交付后自动 confirm
            user_cfg = cfg_mod.load_config()
            t_pol = cfg_mod.evaluate_route_policy(task["targetAgent"], requested_mode="auto", entry_kind="confirm", cfg=user_cfg)
            if not t_pol["allowed"]:
                raise ValueError(t_pol["blockedReason"])
            view = public_view(task)
            view["confirmed"] = False
            view["waiting"] = True
            view["autoConfirmPending"] = True
            return view
        if status == "prepared":
            user_cfg = cfg_mod.load_config()
            t_pol = cfg_mod.evaluate_route_policy(task["targetAgent"], requested_mode="auto", entry_kind="confirm", cfg=user_cfg)
            if not t_pol["allowed"]:
                raise ValueError(t_pol["blockedReason"])
            # 无论是否存在 config.json，外部同文/同标记消息绝不归 Synapse 管理：
            # OpenCode 回包丢失只允许凭本次 POST 记录进入只读复核，adapter.bind 仍须验账和验原会话。
            dd = task.get("dispatchDelivery")
            bound_pending = (
                task["targetAgent"] == "opencode" and adapters.OpenCodeTargetAdapter.pending_attempt(dd)
            )
            if not (isinstance(dd, dict) and dd.get("submitObserved") is True) and not bound_pending:
                raise ValueError("unsent_prepared_task_not_dispatched_by_synapse")
            if task.get("targetAgent") == "opencode" and task.get("cancelRequestedAt") is not None:
                raise ValueError("task_cancelled")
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
    if _is_send_record_id(key):
        path = _wait_record_folder(key)
        with locked(path):
            rec = _load_wait_record(key)
            view = public_view(rec)
            if (
                rec.get("status") in {"waiting_target", "sending"}
                or rec.get("deliveryState") == "waiting_target"
                or isinstance(rec.get("inFlightAttempt"), dict)
            ):
                view["workerActive"] = deliver_wait_lock_active(path) or _deliver_attempt_lock_active(path)
            view["recovery"] = diagnose_task_recovery(rec, path)
            return view
    path = task_folder(key)
    with locked(path):
        task = load_task(key)
        view = public_view(task)
        if task["status"] in {"starting", "watching", "working"}:
            view["workerActive"] = worker_lock_active(path)
            if task.get("targetAgent") == "agy" and _has_valid_watch_binding(task):
                try:
                    sm = adapters.summarize_agy_turn(task)
                    if sm.get("transientError"):
                        view["transientError"] = sm["transientError"]
                except Exception:
                    pass
        elif (
            task["status"] in {"waiting_target", "sending"}
            or task.get("deliveryState") == "waiting_target"
            or isinstance(task.get("inFlightAttempt"), dict)
        ):
            view["workerActive"] = deliver_wait_lock_active(path) or _deliver_attempt_lock_active(path)
        view["recovery"] = diagnose_task_recovery(task, path)
        return view


def group_status(group_id: str) -> dict[str, Any]:
    gdir = group_folder(group_id)
    with locked(gdir):
        gfile = gdir / "group.json"
        if not gfile.is_file():
            raise ValueError("group_not_found")
        return json.loads(gfile.read_text(encoding="utf-8"))


def _resolve_caller_check(caller_spec: Optional[str]) -> Optional[tuple[str, str]]:
    if not caller_spec:
        return None
    allowed = _all_known_agents() | {"cli", "mcp"}
    if caller_spec == "auto":
        return protocol.detect_caller_endpoint(allowed)
    return protocol.parse_endpoint(caller_spec, allowed)


def _sync_cancel_conversation_receipts(
    rec: dict[str, Any],
    pending_conv_id: Optional[str],
    pending_msg_id: Optional[str],
    receipt_patch: dict[str, Any],
) -> None:
    targets: list[tuple[str, str]] = []
    if rec.get("conversationId") and rec.get("dispatchMessageId"):
        targets.append((str(rec["conversationId"]), str(rec["dispatchMessageId"])))
    if rec.get("conversationId") and rec.get("messageId"):
        pair = (str(rec["conversationId"]), str(rec["messageId"]))
        if pair not in targets:
            targets.append(pair)
    if pending_conv_id and pending_msg_id:
        pair = (str(pending_conv_id), str(pending_msg_id))
        if pair not in targets:
            targets.append(pair)
    for cid, mid in targets:
        try:
            conv_mod.update_message_receipt(cid, mid, receipt_patch)
        except Exception:
            continue


def cancel_task(
    key: str,
    *,
    caller_spec: Optional[str] = None,
    drain_timeout: float = 1.5,
) -> dict[str, Any]:
    """两阶段安全取消：
    - 写/提交边界前（未持久化 inFlightAttempt 或仅处于预检退避队列）：可靠撤销并删除 pending_delivery，保证 0 迟发；
    - 已越过写/提交边界（inFlightAttempt 已落盘且在途超过排空窗、已提交未确认、或已实收）：绝不假报 cancelled，
      如实反馈在途/已越界状态，立即停止后续重试与监听并转入只读核验。"""
    caller_check = _resolve_caller_check(caller_spec)
    is_send = _is_send_record_id(key)
    tdir = _wait_record_folder(key) if is_send else task_folder(key)

    def _load_cur(check: Optional[tuple[str, str]] = None) -> dict[str, Any]:
        return _load_wait_record(key, caller_check=check) if is_send else load_task(key, caller_check=check)

    def _save_cur(rec_obj: dict[str, Any], status_val: str, **fields: Any) -> None:
        if is_send:
            _save_wait_record(rec_obj, status_val, **fields)
        else:
            save_task(rec_obj, status_val, **fields)

    phase = "pre_write"
    need_drain = False
    pending_conv_id: Optional[str] = None
    pending_msg_id: Optional[str] = None
    now_f = round(time.time(), 3)

    # 第一时间无锁校验归属后原子写入 <tdir>/cancel.flag（不等任何目录锁或投递尝试锁），
    # 让正在 GUIServer 队列或 PID 锁上排队的原生进程在 20ms 内感知取消并在写前 0 写入中止。
    try:
        pre_rec = _load_cur(caller_check)
    except (FileNotFoundError, json.JSONDecodeError):
        pre_rec = None
    if isinstance(pre_rec, dict):
        pre_st = str(pre_rec.get("status") or "")
        pre_dst = str(pre_rec.get("deliveryState") or "")
        pre_inf = pre_rec.get("inFlightAttempt")
        pre_has_inf = isinstance(pre_inf, dict) and pre_inf.get("stage") in {"write_in_flight", "submit_observed"}
        pre_already_delivered = bool(
            (pre_rec.get("receiptVerified") is True and pre_dst == "delivered_verified")
            or (
                not is_send
                and pre_st in {"prepared", "woken", "waiting_target", "sending"}
                and isinstance(pre_rec.get("dispatchDelivery"), dict)
                and pre_rec["dispatchDelivery"].get("submitObserved") is True
            )
        )
        if not (pre_already_delivered and not pre_has_inf) and pre_rec.get("archivedAt") is None:
            _write_cancel_flag(tdir, reason="task_cancelled", cancelled_at=now_f)

    with locked(tdir):
        rec = _load_cur(caller_check)
        st = str(rec.get("status") or "")
        d_st = str(rec.get("deliveryState") or "")
        in_flight = rec.get("inFlightAttempt")
        has_inflight = isinstance(in_flight, dict) and in_flight.get("stage") in {"write_in_flight", "submit_observed"}
        attempt_active = _deliver_attempt_lock_active(tdir)
        was_waiting = (
            st == "waiting_target"
            or d_st == "waiting_target"
            or (tdir / "pending_delivery.json").is_file()
        )
        if (tdir / "pending_delivery.json").is_file():
            try:
                p_raw = json.loads((tdir / "pending_delivery.json").read_text(encoding="utf-8"))
                if isinstance(p_raw, dict):
                    pending_conv_id = p_raw.get("conversationId")
                    pending_msg_id = p_raw.get("messageId")
            except Exception:
                pass
            (tdir / "pending_delivery.json").unlink(missing_ok=True)

        # 已确认进入运行/监听阶段的任务（非投递在途）：保持原有取消监听语义
        is_bound_watching = (not is_send) and st in {"starting", "watching", "working", "watch_failed", "launch_failed"}

        if is_bound_watching:
            phase = "bound_watching"
            if not _cancel_flag_exists(tdir):
                _write_cancel_flag(tdir, reason="task_cancelled", cancelled_at=now_f)
            _dismiss_record_fallback_notify_locked(rec)
            if "binding" in rec and not _is_inline_claimed_task(rec) and sys.platform == "darwin" and not os.environ.get("SYNAPSE_DISABLE_LAUNCHCTL"):
                service = _service_domain() + "/" + _service_label(key)
                _run(["launchctl", "bootout", service])
            rec["event"] = "cancelled"
            if rec.get("groupId"):
                save_task(rec, "cancelled", event="cancelled", cancelRequestedAt=now_f, autoResendAllowed=False)
                _record_barrier_member_and_maybe_wake(rec, member_status="cancelled")
            else:
                save_task(rec, "cancelled", cancelRequestedAt=now_f, autoResendAllowed=False)
            _sync_cancel_conversation_receipts(
                rec, pending_conv_id, pending_msg_id,
                {
                    "taskId": rec["task"],
                    "status": "cancelled",
                    "deliveryState": "cancelled",
                    "receiptVerified": False,
                    "receiptDetail": "task_cancelled",
                    "autoResendAllowed": False,
                },
            )
            view = public_view(rec)
            view["cancelled"] = True
            view["cancelDisposition"] = "cancelled_watcher"
            return view

        # 情况 1：在投递阶段已实收或已确认提交（绝不覆写为 cancelled，绝不吞掉已发送事实）
        already_delivered_delivery = bool(
            (rec.get("receiptVerified") is True and d_st == "delivered_verified")
            or (
                not is_send
                and st in {"prepared", "woken", "waiting_target", "sending"}
                and isinstance(rec.get("dispatchDelivery"), dict)
                and rec["dispatchDelivery"].get("submitObserved") is True
            )
        )
        if already_delivered_delivery and not has_inflight:
            _save_cur(
                rec,
                rec["status"],
                cancelRequestedAt=rec.get("cancelRequestedAt") or now_f,
                cancelDisposition="already_delivered_cannot_revoke",
                autoResendAllowed=False,
            )
            view = public_view(rec)
            view["cancelled"] = False
            view["cancelRequested"] = True
            view["inFlight"] = False
            view["cancelDisposition"] = "already_delivered_cannot_revoke"
            return view

        # 情况 2：已越过写边界且正在途执行中（绝不假报 cancelled，先记 cancelRequestedAt 停止后续重试/监听再短时排空观察）
        if (has_inflight and attempt_active) or (st == "sending" and attempt_active):
            phase = "in_flight_active"
            need_drain = True
            if not _cancel_flag_exists(tdir):
                _write_cancel_flag(tdir, reason="task_cancelled", cancelled_at=now_f)
            _save_cur(
                rec,
                rec["status"],
                cancelRequestedAt=rec.get("cancelRequestedAt") or now_f,
                cancelRequestedDuringInFlight=True,
                recoveryState="cancel_pending_inflight",
                autoResendAllowed=False,
            )
        # 情况 3：已越过写边界但 worker 已退出/崩溃，或此前已落盘 submitted_unconfirmed（转只读核验，绝不假报 cancelled）
        elif has_inflight or (
            d_st in {"submitted_unconfirmed", "unsubmitted_residue"}
            or rec.get("submitObserved") is True
            or (st == "sending" and (rec.get("receiptBaseline") or rec.get("sendAttemptedAt")))
        ):
            phase = "post_write_readonly"
            if not _cancel_flag_exists(tdir):
                _write_cancel_flag(tdir, reason="task_cancelled", cancelled_at=now_f)
            rec["cancelRequestedAt"] = rec.get("cancelRequestedAt") or now_f
            rec["cancelRequestedDuringInFlight"] = True
            rec["autoResendAllowed"] = False
            if has_inflight:
                _converge_crashed_inflight_locked(tdir, rec, source="cancel_readonly_recheck", cancel_requested=True)
            else:
                is_res_prev = (d_st == "unsubmitted_residue" or st == "unsubmitted_residue")
                _save_cur(
                    rec,
                    rec["status"],
                    cancelRequestedAt=rec["cancelRequestedAt"],
                    recoveryState="unsubmitted_residue_readonly" if is_res_prev else "unconfirmed_readonly",
                    cancelDisposition="unsubmitted_residue_readonly" if is_res_prev else "already_submitted_unconfirmed_readonly",
                    autoResendAllowed=False,
                )
            view = public_view(_load_cur())
            view["cancelled"] = False
            view["cancelRequested"] = True
            view["inFlight"] = False
            view.setdefault("cancelDisposition", "already_submitted_unconfirmed_readonly")
            return view
        # 情况 4：确凿写前取消（尚未越过 write_gate）：立即原子落盘 cancelled，后续 write_gate 必拦且 0 写入
        else:
            phase = "pre_write"
            if not _cancel_flag_exists(tdir):
                _write_cancel_flag(tdir, reason="task_cancelled", cancelled_at=now_f)
            _dismiss_record_fallback_notify_locked(rec)
            need_drain = was_waiting or attempt_active
            was_active = is_send or (st not in FINAL_STATUSES)
            if was_waiting or was_active:
                extra_cancel: dict[str, Any] = {
                    "event": "cancelled",
                    "deliveryState": "cancelled",
                    "recoveryState": "cancelled",
                    "cancelRequestedAt": now_f,
                    "cancelDisposition": "cancelled_pre_write",
                    "waitEndedAt": now_f,
                    "waitEndedReason": "cancelled",
                    "receiptVerified": False,
                    "submitObserved": False,
                    "receiptDetail": "task_cancelled",
                    "autoResendAllowed": False,
                }
                if not is_send and rec.get("groupId"):
                    save_task(rec, "cancelled", **extra_cancel)
                    _record_barrier_member_and_maybe_wake(rec, member_status="cancelled")
                else:
                    _save_cur(rec, "cancelled", **extra_cancel)
                _sync_cancel_conversation_receipts(
                    rec, pending_conv_id, pending_msg_id,
                    {
                        "taskId": rec["task"],
                        "status": "cancelled",
                        "deliveryState": "cancelled",
                        "receiptVerified": False,
                        "receiptDetail": "task_cancelled",
                        "autoResendAllowed": False,
                    },
                )

    if need_drain:
        drained = _drain_deliver_attempt_lock(tdir, timeout=drain_timeout)
    else:
        drained = True

    if phase == "in_flight_active":
        with locked(tdir):
            cur = _load_cur()
            cur_inf = cur.get("inFlightAttempt")
            cur_has_inf = isinstance(cur_inf, dict) and cur_inf.get("stage") in {"write_in_flight", "submit_observed"}
            still_active = _deliver_attempt_lock_active(tdir) or (not drained)
            # 若尝试已在排空窗内结束且确凿写前退避 -> 已安全收敛为 cancelled
            if cur.get("status") == "cancelled" and cur.get("deliveryState") == "cancelled" and not cur_has_inf:
                view = public_view(cur)
                view["cancelled"] = True
                view["cancelRequested"] = True
                view["inFlight"] = False
                view["cancelDisposition"] = "cancelled_pre_write"
                return view
            # 若尝试仍在途（如超过 1.5s/2s 锁等待窗）：绝不假报 cancelled，如实标 sending / in_flight_cannot_revoke 并禁止后续重试与幂等重发
            if still_active and cur_has_inf:
                _clear_pending_delivery(tdir)
                _save_cur(
                    cur,
                    "sending",
                    deliveryState="sending",
                    recoveryState="in_flight_cancel_requested",
                    cancelRequestedAt=cur.get("cancelRequestedAt") or now_f,
                    cancelRequestedDuringInFlight=True,
                    cancelDisposition="in_flight_cannot_revoke",
                    receiptDetail="cancel_requested_in_flight",
                    autoResendAllowed=False,
                )
                _sync_cancel_conversation_receipts(
                    cur, pending_conv_id, pending_msg_id,
                    {
                        "taskId": cur["task"],
                        "status": "sending",
                        "deliveryState": "sending",
                        "receiptVerified": False,
                        "receiptDetail": "cancel_requested_in_flight",
                        "autoResendAllowed": False,
                    },
                )
                view = public_view(cur)
                view["cancelled"] = False
                view["cancelRequested"] = True
                view["inFlight"] = True
                view["cancelDisposition"] = "in_flight_cannot_revoke"
                return view
            # 锁已排空但 inFlightAttempt 仍留在磁盘（worker 在写盘前崩溃）：立即转只读核验收敛
            if cur_has_inf and not _deliver_attempt_lock_active(tdir):
                _converge_crashed_inflight_locked(tdir, cur, source="cancel_after_crash", cancel_requested=True)
                cur = _load_cur()
            view = public_view(cur)
            is_actually_cancelled = (view.get("status") == "cancelled" and view.get("deliveryState") == "cancelled")
            view["cancelled"] = is_actually_cancelled
            view["cancelRequested"] = True
            view["inFlight"] = False
            if not is_actually_cancelled and not view.get("cancelDisposition"):
                if view.get("receiptVerified") is True or view.get("deliveryState") == "delivered_verified":
                    view["cancelDisposition"] = "delivered_before_cancel_settled"
                elif view.get("deliveryState") == "unsubmitted_residue" or view.get("status") == "unsubmitted_residue":
                    view["cancelDisposition"] = "unsubmitted_residue_readonly"
                else:
                    view["cancelDisposition"] = "submitted_unconfirmed_readonly"
            return view

    final_rec = _load_cur()
    view = public_view(final_rec)
    view["cancelled"] = (view.get("status") == "cancelled")
    view["cancelRequested"] = True
    view["inFlight"] = False
    view.setdefault("cancelDisposition", "cancelled_pre_write" if view["cancelled"] else "already_terminal")
    return view


def _build_initial_send_record(
    desc: dict[str, Any],
    clean_text: str,
    *,
    caller_agent: str,
    caller_session: str,
    title: Optional[str] = None,
    status: str = "sending",
    delivery_state: str = "sending",
) -> dict[str, Any]:
    now = int(time.time())
    disp_sum, full_sum = summary_mod.extract_work_summary(clean_text, explicit_title=title)
    rec: dict[str, Any] = {
        "task": str(desc.get("task") or ""),
        "protocol": "agent-synapse-v1",
        "mode": "send",
        "callerAgent": caller_agent,
        "callerSession": caller_session,
        "targetAgent": desc.get("targetAgent", ""),
        "targetSession": desc.get("targetSession", ""),
        "wakeMode": desc.get("wakeMode", "auto"),
        "resolvedWakeMode": desc.get("resolvedWakeMode", ""),
        "status": status,
        "deliveryState": delivery_state,
        "receiptVerified": False,
        "expectedSha256": protocol.digest(receipt_mod.normalize_message_body(clean_text)),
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
    return rec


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
        with locked(sdir):
            tpath = sdir / "task.json"
            existing: dict[str, Any] = {}
            if tpath.is_file():
                try:
                    raw_ex = json.loads(tpath.read_text(encoding="utf-8"))
                    if isinstance(raw_ex, dict) and raw_ex.get("task") == send_id:
                        existing = raw_ex
                except Exception:
                    existing = {}
            rec: dict[str, Any] = dict(existing)
            rec.update({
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
                "submitObserved": bool(receipt.get("submitObserved", False)),
                "expectedSha256": receipt.get("expectedSha256") or protocol.digest(receipt_mod.normalize_message_body(clean_text)),
                "createdAt": existing.get("createdAt", now),
                "updatedAt": now,
                **adapters.readback_failure_fields(receipt),
            })
            rec.pop("inFlightAttempt", None)
            if receipt.get("receiptDetail") is not None:
                rec["receiptDetail"] = receipt["receiptDetail"]
            if receipt.get("receiptAnchor") is not None:
                rec["receiptAnchor"] = receipt["receiptAnchor"]
            if receipt.get("receiptMatchMode") is not None:
                rec["receiptMatchMode"] = receipt["receiptMatchMode"]
            if receipt.get("receiptBaseline") is not None:
                rec["receiptBaseline"] = receipt["receiptBaseline"]
            elif receipt.get("deliveryState") in {"deferred", "cancelled"} and receipt.get("submitObserved") is not True:
                rec.pop("receiptBaseline", None)
                rec.pop("sendAttemptedAt", None)
            if receipt.get("wakeChannel"):
                rec["wakeChannel"] = str(receipt["wakeChannel"])
            if "autoResendAllowed" in receipt:
                rec["autoResendAllowed"] = bool(receipt["autoResendAllowed"])
            if receipt.get("recoveryState") is not None:
                rec["recoveryState"] = receipt["recoveryState"]
            if receipt.get("cancelDisposition") is not None:
                rec["cancelDisposition"] = receipt["cancelDisposition"]
            for extra_k in (
                "failureCategory",
                "residueObserved",
                "waitStartedAt",
                "waitDeadlineAt",
                "waitTimeoutSeconds",
                "waitEndedAt",
                "waitEndedReason",
                "detail",
                "submitProofFile",
                "lastInFlightAttemptId",
                "fallbackNotificationId",
            ):
                if receipt.get(extra_k) is not None:
                    rec[extra_k] = receipt[extra_k]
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
            atomic_write(tpath, (json.dumps(rec, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    except Exception:
        return


def _dismiss_record_fallback_notify_locked(rec: dict[str, Any]) -> bool:
    """精确清理本条任务/发送自身挂接的 synapse-fallback-* 通知，绝不跨任务误清，绝不碰显式 notify。"""
    fb_id = rec.get("fallbackNotificationId")
    if isinstance(fb_id, str) and fb_id.startswith("synapse-fallback-") and rec.get("fallbackNotificationDismissedId") != fb_id:
        if adapters.dismiss_macos_notification(fb_id):
            rec["fallbackNotificationDismissedId"] = fb_id
            rec.pop("fallbackNotificationId", None)
            return True
    return False


def _peer_submit_proof(
    record: dict[str, Any], attempt: Optional[str], expected: Optional[str], *, wake: bool = False,
) -> bool:
    """断连后只读证明本次同伴写入。普通同文、别的发送进程或别的尝试均不能认领。"""
    inf = record.get("inFlightAttempt") or {}
    channel = inf.get("wakeChannel") or record.get("wakeChannel")
    if channel != adapters.claude_peer.CHANNEL:
        return False
    baseline = inf.get("receiptBaseline") or record.get("receiptBaseline")
    agent = inf.get("targetAgent") or record.get("callerAgent" if wake else "targetAgent") or record.get("agent")
    session = inf.get("targetSession") or record.get("callerSession" if wake else "targetSession") or record.get("session")
    claim = inf.get("claimId") or record.get("receiptId") or (record.get("task") if wake else record.get("lastInFlightClaimId"))
    if (agent != "claude" or not session or not attempt or not expected or not claim
            or not isinstance(baseline, dict) or not baseline.get("storeFingerprint")
            or baseline.get("claudePeerAttempt") != attempt or baseline.get("claudePeerClaim") != claim
            or not baseline.get("claudePeerSender") or baseline.get("session") != session):
        return False
    scan = receipt_mod.find_authoritative_matches("claude", session, baseline, "", adapters, expected_sha=expected)
    return scan.get("count") == 1 and receipt_mod.anchor_uncontested(
        cfg_mod.home_root(), "claude", claim, session, expected, baseline, scan,
    )


def _resolve_native_submit_proof_for_record(
    rec: dict[str, Any],
    *,
    attempt_id: Optional[str] = None,
    expected_sha: Optional[str] = None,
    is_result_wake: Optional[bool] = None,
) -> tuple[bool, Optional[dict[str, Any]]]:
    """只读核验本记录绑定尝试的 Synapse 原生提交证明文件（仅本方原子落盘证明可升级 submitObserved=True）。"""
    inf = rec.get("inFlightAttempt") if isinstance(rec.get("inFlightAttempt"), dict) else {}
    proof_path = inf.get("submitProofFile") or rec.get("submitProofFile")
    exp_att = attempt_id or inf.get("attemptId") or rec.get("lastInFlightAttemptId")
    exp_sha = expected_sha or inf.get("expectedSha256") or rec.get("expectedSha256") or rec.get("sha256")
    is_send = _is_send_record_id(str(rec.get("task") or ""))
    result_wake_flag = bool(rec.get("lastWakeMessage")) if is_result_wake is None else bool(is_result_wake)
    if (inf.get("wakeChannel") or rec.get("wakeChannel")) == adapters.claude_peer.CHANNEL:
        if _peer_submit_proof(rec, exp_att, exp_sha, wake=result_wake_flag):
            return True, {"submitDetail": "claude_peer_observed"}
        return False, None
    if not isinstance(proof_path, str) or not proof_path.strip():
        return False, None
    destination = rec.get("callerAgent") if result_wake_flag else rec.get("targetAgent")
    if (inf.get("targetAgent") or destination) == "codex":
        directory = dispatches_root() / str(rec.get("task") or "")
        bound_path, bound_attempt = receipt_mod.codex_proof_binding(directory, rec)
        if not bound_attempt or bound_attempt != exp_att:
            return False, None
        proof = receipt_mod.verified_codex_submit_proof(adapters, bound_path, bound_attempt, exp_sha)
        return proof is not None, proof
    exp_app: Optional[str] = None
    if is_send:
        rp = rec.get("routePolicy")
        if isinstance(rp, dict):
            exp_app = rp.get("effectiveApp") or None
    elif result_wake_flag:
        exp_app = rec.get("callerApp") or None
    else:
        tgt_agent = str(inf.get("targetAgent") or rec.get("targetAgent") or "").strip()
        if tgt_agent:
            exp_app = cfg_mod.effective_app_name(tgt_agent) or None
    return adapters.read_verified_native_submit_proof(
        proof_path,
        expected_attempt_id=str(exp_att) if exp_att else None,
        expected_sha256=str(exp_sha) if exp_sha else None,
        expected_app=str(exp_app) if exp_app else None,
    )


def _parse_wait_timeout(wait_timeout: Any) -> tuple[float, bool]:
    if wait_timeout is None:
        raw_env = (os.environ.get("SYNAPSE_DELIVER_WAIT_TIMEOUT") or "").strip()
        if raw_env:
            try:
                val = float(raw_env)
                if math.isfinite(val) and 0.0 <= val <= MAX_DELIVER_WAIT_TIMEOUT_SECONDS:
                    return val, False
            except ValueError:
                pass
        return DEFAULT_DELIVER_WAIT_TIMEOUT_SECONDS, False
    if isinstance(wait_timeout, bool):
        raise ValueError("invalid_wait_timeout")
    try:
        val = float(wait_timeout)
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid_wait_timeout") from exc
    if not math.isfinite(val) or val < 0.0 or val > MAX_DELIVER_WAIT_TIMEOUT_SECONDS:
        raise ValueError("invalid_wait_timeout")
    return val, True


def _deliver_wait_backoff_schedule() -> tuple[float, ...]:
    raw = (os.environ.get("SYNAPSE_DELIVER_WAIT_BACKOFF") or "").strip()
    if raw:
        try:
            vals = tuple(max(0.05, float(x.strip())) for x in raw.split(",") if x.strip())
            if vals:
                return vals
        except ValueError:
            pass
    return _DEFAULT_DELIVER_WAIT_BACKOFF


def _executable_gui_bin() -> Optional[str]:
    gb = adapters.find_gui_bin()
    if isinstance(gb, str) and gb and os.path.isfile(gb) and os.access(gb, os.X_OK):
        return gb
    return None


def _classify_waitable_preflight(
    receipt: dict[str, Any],
    *,
    resolved_mode: str,
    is_prepared_task: bool,
    wait_timeout: float,
    wait_timeout_explicit: bool,
    gui_bin_executable: bool,
) -> Optional[tuple[str, str]]:
    """严格白名单判定 App 写前零输入可恢复阻断；任何写后未知、冷启拒发、路由禁用或无定位错误一律拒绝等待。"""
    if wait_timeout <= 0.0:
        return None
    if resolved_mode != "app":
        return None
    ch = str(receipt.get("wakeChannel") or "").strip()
    if ch not in ("", "app"):
        return None
    if receipt.get("deliveryState") != "deferred":
        return None
    if receipt.get("receiptVerified") is True:
        return None
    if receipt.get("submitObserved") is True:
        return None
    if receipt.get("autoResendAllowed") is not True:
        return None
    if receipt.get("receiptBaseline"):
        return None
    if receipt.get("coldStart") is not None or _is_non_retryable_cold_start_record(receipt):
        return None
    raw_iss = str(receipt.get("issue") or receipt.get("wakeIssue") or "").strip()
    if raw_iss:
        return None
    base_rdet = _strip_notify_failed_suffix(str(receipt.get("receiptDetail") or "").strip())
    base_det = _strip_notify_failed_suffix(str(receipt.get("detail") or "").strip())
    reason = base_rdet or base_det
    if not reason:
        return None
    if base_rdet and base_det and base_rdet != base_det:
        return None
    rec_state = WAITABLE_PREFLIGHT_REASONS.get(reason)
    if not rec_state:
        return None
    # 兼容既有进程内单测：非 prepared 单向 send 未显式传 wait_timeout 且使用非可执行模拟路径时保留 deferred_busy 原有即时 deferred 契约
    if reason == "deferred_busy" and not is_prepared_task and not wait_timeout_explicit and not gui_bin_executable:
        return None
    return reason, rec_state


def _match_prepared_task_for_send(
    target_agent: str,
    target_session: str,
    clean_text: str,
    explicit_task_id: Optional[str] = None,
    *,
    caller_check: Optional[tuple[str, str]] = None,
) -> Optional[str]:
    """解析并强校验 send_message 关联的同一 prepared 派单任务（支持 [synapse:<taskId>] 或显式 task），并校验原调用方归属。"""
    m = re.match(r"^\[synapse:([0-9a-f]{32})\]\n\n(.*)", clean_text, flags=re.DOTALL)
    marker_tid = m.group(1) if m else None
    candidate_tid: Optional[str] = None
    if explicit_task_id is not None and str(explicit_task_id).strip():
        candidate_tid = resolve_task_id(str(explicit_task_id).strip())
        if marker_tid and marker_tid != candidate_tid:
            raise ValueError("task_marker_mismatch")
    else:
        candidate_tid = marker_tid
    if not candidate_tid:
        return None
    tdir = dispatches_root() / candidate_tid
    tpath = tdir / "task.json"
    if not tpath.is_file():
        if explicit_task_id is not None or target_agent == "opencode":
            raise ValueError("invalid_task")
        return None
    try:
        trec = load_task(candidate_tid)
    except Exception:
        if explicit_task_id is not None or target_agent == "opencode":
            raise
        return None
    if (
        trec.get("targetAgent") == target_agent
        and trec.get("targetSession") == target_session
        and trec.get("sha256") == protocol.digest(clean_text)
    ):
        if caller_check is not None:
            if (trec.get("callerAgent"), trec.get("callerSession")) != caller_check:
                raise PermissionError("wrong_owner")
        if target_agent == "opencode" and caller_check is None:
            raise ValueError("missing_caller_endpoint")
        return candidate_tid
    if explicit_task_id is not None or "opencode" in (target_agent, trec.get("targetAgent")):
        if caller_check is not None and (trec.get("callerAgent"), trec.get("callerSession")) != caller_check:
            raise PermissionError("wrong_owner")
        raise ValueError("task_dispatch_mismatch")
    return None


def _cancel_flag_path(tdir: Path) -> Path:
    return tdir / "cancel.flag"


def _write_cancel_flag(
    tdir: Path,
    *,
    reason: str = "task_cancelled",
    cancelled_at: Optional[float] = None,
) -> Path:
    """无锁原子写入 <tdir>/cancel.flag（0600 权限，含 cancelledAt 时间戳），让排队中的原生进程 20ms 内感知取消。"""
    cpath = _cancel_flag_path(tdir)
    ts = round(time.time(), 3) if cancelled_at is None else round(float(cancelled_at), 3)
    payload = {
        "cancelledAt": ts,
        "reason": str(reason or "task_cancelled"),
        "pid": os.getpid(),
    }
    raw = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    tmp = tdir / f".cancel.flag.tmp.{os.getpid()}.{threading.get_ident()}"
    fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        try:
            os.write(fd, raw)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.chmod(tmp, 0o600)
        os.replace(tmp, cpath)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return cpath


def _cancel_flag_exists(tdir: Path) -> bool:
    return os.path.isfile(_cancel_flag_path(tdir))


def _pending_delivery_path(tdir: Path) -> Path:
    return tdir / "pending_delivery.json"


def _write_pending_delivery(tdir: Path, payload: dict[str, Any]) -> None:
    atomic_write(_pending_delivery_path(tdir), (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def _read_pending_delivery(tdir: Path) -> Optional[dict[str, Any]]:
    p = _pending_delivery_path(tdir)
    if not p.is_file():
        return None
    try:
        info = p.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            return None
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _clear_pending_delivery(tdir: Path) -> None:
    _pending_delivery_path(tdir).unlink(missing_ok=True)


def _update_wait_conv_receipts(
    rec: dict[str, Any],
    pending: Optional[dict[str, Any]],
    receipt_patch: dict[str, Any],
) -> None:
    targets: list[tuple[str, str]] = []
    if rec.get("conversationId") and rec.get("dispatchMessageId"):
        targets.append((str(rec["conversationId"]), str(rec["dispatchMessageId"])))
    if rec.get("conversationId") and rec.get("messageId"):
        pair = (str(rec["conversationId"]), str(rec["messageId"]))
        if pair not in targets:
            targets.append(pair)
    if isinstance(pending, dict) and pending.get("conversationId") and pending.get("messageId"):
        pair = (str(pending["conversationId"]), str(pending["messageId"]))
        if pair not in targets:
            targets.append(pair)
    for cid, mid in targets:
        try:
            conv_mod.update_message_receipt(cid, mid, receipt_patch)
        except Exception:
            continue


def _build_deliver_wait_env(gui_bin: str) -> dict[str, str]:
    env = os.environ.copy()
    env["SYNAPSE_HOME"] = str(home_root())
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)
    env["SYNAPSE_GUI_BIN"] = gui_bin
    return env


def _launch_deliver_wait(record_id: str) -> str:
    """在后台拉起带互斥锁的轻载等待恢复进程（synapse _deliver_wait <id>）；绝不回落触碰未指定的真实宿主二进制。"""
    tdir = _wait_record_folder(record_id)
    if deliver_wait_lock_active(tdir):
        return "already_running"
    gui_bin = _executable_gui_bin()
    if not gui_bin:
        return "in_process_only"
    env = _build_deliver_wait_env(gui_bin)
    proc = subprocess.Popen(
        [sys.executable, "-B", "-m", "synapse.cli", "_deliver_wait", record_id],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    threading.Thread(target=proc.wait, name=f"synapse-wait-reap-{record_id[:8]}", daemon=True).start()
    deadline = time.monotonic() + 0.8
    while time.monotonic() < deadline:
        if deliver_wait_lock_active(tdir):
            break
        try:
            cur = _load_wait_record(record_id)
            if cur.get("status") != "waiting_target" and cur.get("deliveryState") != "waiting_target":
                break
        except Exception:
            break
        time.sleep(0.015)
    return "detached_subprocess"


def _check_live_route_for_pending(pending: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
    """恢复前复检全局用户路由配置与原 App 绑定：禁用或通道变更立即中止，绝不私自切通道或切 App。"""
    user_cfg = cfg_mod.load_config()
    target_agent = str(pending.get("targetAgent") or "")
    requested_mode = str(pending.get("mode") or "auto")
    requested_app = pending.get("requestedApp")
    policy = cfg_mod.evaluate_route_policy(
        target_agent,
        requested_mode=requested_mode,
        requested_app=requested_app,
        entry_kind="send",
        cfg=user_cfg,
    )
    if not policy["allowed"]:
        return False, str(policy.get("blockedReason") or "route_blocked"), policy
    if policy.get("effectiveMode") != "app":
        return False, "route_config_changed", policy
    init_app = str(pending.get("initialEffectiveApp") or "").strip()
    if init_app and str(policy.get("effectiveApp") or "").strip() != init_app:
        return False, "route_config_changed", policy
    return True, "", policy


def _abort_wait_record_locked(
    tdir: Path,
    rec: dict[str, Any],
    pending: Optional[dict[str, Any]],
    *,
    status: str,
    delivery_state: str,
    recovery_state: str,
    reason: str,
    auto_resend: bool = False,
    extra_fields: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    now_f = round(time.time(), 3)
    _clear_pending_delivery(tdir)
    # 关闭候投时先精确清理此前可能残留的本单归属兜底通知（禁止跨任务误清）
    _dismiss_record_fallback_notify_locked(rec)
    fields: dict[str, Any] = {
        "deliveryState": delivery_state,
        "recoveryState": recovery_state,
        "waitEndedAt": now_f,
        "waitEndedReason": reason,
        "receiptVerified": False,
        "submitObserved": False,
        "receiptDetail": reason,
        "detail": reason,
        "autoResendAllowed": bool(auto_resend),
    }
    if extra_fields:
        fields.update(extra_fields)
    # 候投最终超时属于真实终态故障：发出 1 条去重、无协议 marker/正文外泄的精确终态提示
    if recovery_state == "wait_timeout" and status != "cancelled" and rec.get("archivedAt") is None:
        is_prep_wt = bool(pending.get("isPreparedTask")) if isinstance(pending, dict) else (not _is_send_record_id(str(rec.get("task") or "")))
        wt_kind = (
            "dispatch"
            if is_prep_wt
            else ("reply" if (isinstance(pending, dict) and pending.get("replyToMessageId")) or rec.get("replyToMessageId") else "message")
        )
        wt_app = (
            (pending.get("initialEffectiveApp") if isinstance(pending, dict) else "")
            or (rec.get("routePolicy", {}).get("effectiveApp") if isinstance(rec.get("routePolicy"), dict) else "")
            or str(rec.get("callerApp") or "")
        )
        wt_task_ctx: dict[str, Any] = {
            "notifyFromAgent": (pending.get("callerAgent") if isinstance(pending, dict) else None) or rec.get("callerAgent") or "",
            "notifyFromSession": (pending.get("callerSession") if isinstance(pending, dict) else None) or rec.get("callerSession") or "",
            "notifyToAgent": (pending.get("targetAgent") if isinstance(pending, dict) else None) or rec.get("targetAgent") or "",
            "notifyToSession": (pending.get("targetSession") if isinstance(pending, dict) else None) or rec.get("targetSession") or "",
            "callerWindow": (pending.get("window") if isinstance(pending, dict) else None) or rec.get("callerWindow") or "",
        }
        fb_wt_id = adapters.post_terminal_wait_timeout_notification(
            wt_task_ctx,
            kind=wt_kind,
            app_name=str(wt_app or ""),
            record_id=str(rec["task"]),
        )
        if fb_wt_id:
            fields["fallbackNotificationId"] = fb_wt_id
    _save_wait_record(rec, status, **fields)
    _update_wait_conv_receipts(
        rec,
        pending,
        {
            "taskId": rec["task"],
            "status": status,
            "deliveryState": delivery_state,
            "receiptVerified": False,
            "receiptDetail": reason,
            "autoResendAllowed": bool(auto_resend),
            **({"routePolicy": fields["routePolicy"]} if "routePolicy" in fields else {}),
        },
    )
    return public_view(rec)


def _auto_confirm_prepared_task_locked(
    tdir: Path,
    trec: dict[str, Any],
    pending: dict[str, Any],
    receipt: dict[str, Any],
) -> tuple[bool, Optional[str]]:
    """在已持 task 目录锁下，为已获权威实收（delivered_verified）的 prepared 派单自动完成 confirm 绑定。
    返回 (need_launch_watcher, error_code_or_none)。"""
    now_ts = int(time.time())
    user_cfg = cfg_mod.load_config()
    t_pol = cfg_mod.evaluate_route_policy(trec["targetAgent"], requested_mode="auto", entry_kind="confirm", cfg=user_cfg)
    if not t_pol["allowed"]:
        return False, str(t_pol.get("blockedReason") or "route_blocked")
    adapter = adapters.REGISTRY.get(trec["targetAgent"])
    try:
        binding = adapter.bind(trec)
    except Exception as exc:
        return False, str(exc) or "missing_or_ambiguous_dispatch"
    if receipt.get("receiptAnchor") is not None and binding.get("anchor") != receipt.get("receiptAnchor"):
        return False, "dispatch_anchor_mismatch"
    trec["binding"] = binding
    _update_wait_conv_receipts(
        trec,
        pending,
        {
            "taskId": trec["task"],
            "status": "watching",
            "deliveryState": "delivered_verified",
            "receiptVerified": True,
            "receiptDetail": "task_confirmed_bound",
            "receiptAnchor": binding.get("anchor"),
            "wakeChannel": receipt.get("wakeChannel", ""),
            "receiptMatchMode": receipt.get("receiptMatchMode"),
            "autoResendAllowed": False,
        },
    )
    trec.pop("detail", None)
    trec.pop("wakeIssue", None)
    if not trec.get("executionIssue"):
        trec.pop("issue", None)
    if trec.get("returnVia") == "inline" or trec.get("inlineWaitClaimed") is True:
        trec.pop("inlineReturnedAt", None)
        save_task(
            trec,
            "watching",
            deliveryPhase="waiting_inline",
            deliveryState="waiting_inline",
            inlineReady=False,
            inlineReturned=False,
            inlineWaitClaimed=True,
            receiptVerified=False,
            autoConfirmed=True,
            autoConfirmedAt=now_ts,
            dispatchReceiptVerified=True,
            dispatchReceiptAnchor=binding.get("anchor"),
            autoResendAllowed=False,
        )
        return False, None
    if trec.get("returnVia") == "auto":
        trec.pop("inlineReturnedAt", None)
        trec["inlineReady"] = False
        trec["inlineReturned"] = False
    if os.environ.get("SYNAPSE_DISABLE_LAUNCHCTL") or sys.platform != "darwin":
        save_task(
            trec,
            "watching",
            deliveryState="delivered_verified",
            autoConfirmed=True,
            autoConfirmedAt=now_ts,
            dispatchReceiptVerified=True,
            dispatchReceiptAnchor=binding.get("anchor"),
            autoResendAllowed=False,
        )
        return False, None
    save_task(
        trec,
        "starting",
        deliveryState="delivered_verified",
        autoConfirmed=True,
        autoConfirmedAt=now_ts,
        dispatchReceiptVerified=True,
        dispatchReceiptAnchor=binding.get("anchor"),
        autoResendAllowed=False,
    )
    return True, None


def _make_delivery_attempt_hooks(
    *,
    record_id: str,
    tdir: Path,
    is_prepared: bool,
    pending_snapshot: Optional[dict[str, Any]] = None,
    init_send_factory: Optional[Callable[[], dict[str, Any]]] = None,
    deadline_override: Optional[float] = None,
    check_live_route: bool = False,
) -> dict[str, Any]:
    """构造两阶段写边界回调：写前原子核对取消/截止时间/路由并落盘 inFlightAttempt；
    提交证实后立即升级 stage=submit_observed；确凿写前退避时清除在途标记。"""

    def _save_rec_locked(rec: dict[str, Any], status_val: str, **fields: Any) -> None:
        if is_prepared:
            save_task(rec, status_val, **fields)
        else:
            _save_wait_record(rec, status_val, **fields)

    def _can_continue() -> tuple[bool, Optional[str]]:
        if _cancel_flag_exists(tdir):
            with locked(tdir):
                _clear_pending_delivery(tdir)
            return False, "cancelled"
        with locked(tdir):
            tpath = tdir / "task.json"
            if os.path.isfile(tpath):
                rec = load_task(record_id) if is_prepared else _load_wait_record(record_id)
                if (
                    rec.get("archivedAt") is not None
                    or rec.get("status") == "cancelled"
                    or rec.get("event") == "cancelled"
                    or rec.get("recoveryState") == "cancelled"
                    or rec.get("cancelRequestedAt") is not None
                ):
                    _clear_pending_delivery(tdir)
                    return False, "cancelled"
                dl = float(rec.get("waitDeadlineAt") or deadline_override or 0.0)
                if dl > 0.0 and time.time() >= dl:
                    return False, "wait_timeout"
            elif deadline_override and deadline_override > 0.0 and time.time() >= deadline_override:
                return False, "wait_timeout"
            if check_live_route and isinstance(pending_snapshot, dict):
                route_ok, route_reason, _ = _check_live_route_for_pending(pending_snapshot)
                if not route_ok:
                    return False, route_reason
            return True, None

    def _write_gate(attempt_meta: dict[str, Any]) -> tuple[bool, Optional[str]]:
        with locked(tdir):
            if _cancel_flag_exists(tdir):
                _clear_pending_delivery(tdir)
                return False, "cancelled"
            tpath = tdir / "task.json"
            if os.path.isfile(tpath):
                rec = load_task(record_id) if is_prepared else _load_wait_record(record_id)
            elif init_send_factory is not None:
                rec = init_send_factory()
                atomic_write(tpath, (json.dumps(rec, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
            else:
                return False, "record_missing"

            if (
                rec.get("archivedAt") is not None
                or rec.get("status") == "cancelled"
                or rec.get("event") == "cancelled"
                or rec.get("recoveryState") == "cancelled"
                or rec.get("cancelRequestedAt") is not None
            ):
                _clear_pending_delivery(tdir)
                return False, "cancelled"

            dl = float(rec.get("waitDeadlineAt") or deadline_override or 0.0)
            if dl > 0.0 and time.time() >= dl:
                return False, "wait_timeout"

            if rec.get("submitObserved") is True or rec.get("receiptVerified") is True:
                return False, "already_submitted"
            if is_prepared and (
                rec.get("binding") is not None
                or (isinstance(rec.get("dispatchDelivery"), dict) and rec["dispatchDelivery"].get("submitObserved") is True)
            ):
                return False, "already_submitted"

            if isinstance(pending_snapshot, dict):
                live_pending = _read_pending_delivery(tdir)
                if not live_pending or live_pending.get("recordId") != record_id:
                    return False, "cancelled" if rec.get("cancelRequestedAt") is not None else "pending_delivery_missing"
                if rec.get("waitToken") and live_pending.get("waitToken") != rec.get("waitToken"):
                    return False, "wait_token_mismatch"
                if check_live_route:
                    route_ok, route_reason, _ = _check_live_route_for_pending(live_pending)
                    if not route_ok:
                        return False, route_reason

            in_flight = dict(attempt_meta)
            in_flight["isPreparedTask"] = bool(is_prepared)
            in_flight["fromWaiting"] = bool(rec.get("status") == "waiting_target" or rec.get("deliveryState") == "waiting_target")
            rec["inFlightAttempt"] = in_flight
            rec["sendAttemptedAt"] = int(attempt_meta.get("startedAt") or time.time())
            rec["deliveryPhase"] = "send_attempted"
            rec["expectedSha256"] = attempt_meta["expectedSha256"]
            if attempt_meta.get("submitProofFile"):
                rec["submitProofFile"] = attempt_meta["submitProofFile"]
            if attempt_meta.get("attemptId"):
                rec["lastInFlightAttemptId"] = attempt_meta["attemptId"]
            if isinstance(attempt_meta.get("receiptBaseline"), dict) and attempt_meta["receiptBaseline"].get("available"):
                rec["receiptBaseline"] = attempt_meta["receiptBaseline"]
            _save_rec_locked(rec, rec["status"])
            return True, None

    def _on_submit_observed(obs_meta: dict[str, Any]) -> None:
        with locked(tdir):
            tpath = tdir / "task.json"
            if not os.path.isfile(tpath):
                return
            rec = load_task(record_id) if is_prepared else _load_wait_record(record_id)
            inf = rec.get("inFlightAttempt")
            if isinstance(inf, dict) and inf.get("attemptId") == obs_meta.get("attemptId"):
                inf["stage"] = "submit_observed"
                inf["submitObserved"] = True
                inf["observedAt"] = obs_meta.get("observedAt")
                if obs_meta.get("wakeChannel"):
                    inf["wakeChannel"] = obs_meta["wakeChannel"]
                    inf["composerChannel"] = bool(obs_meta.get("composerChannel", str(obs_meta["wakeChannel"]).startswith("app")))
                rec["inFlightAttempt"] = inf
                rec["submitObserved"] = True
                _save_rec_locked(rec, rec["status"])

    def _on_pre_send_abort(abort_meta: dict[str, Any]) -> None:
        abort_reason = str(abort_meta.get("reason") or "")
        abort_att_id = abort_meta.get("attemptId")
        # 严禁在写中残文（write_unverified_* 等）时误清 inFlightAttempt 或 receiptBaseline
        if not abort_att_id or adapters.is_unsubmitted_residue_detail(abort_reason):
            return
        with locked(tdir):
            tpath = tdir / "task.json"
            if not os.path.isfile(tpath):
                return
            rec = load_task(record_id) if is_prepared else _load_wait_record(record_id)
            inf = rec.get("inFlightAttempt")
            if (
                isinstance(inf, dict)
                and inf.get("attemptId") == abort_att_id
                and inf.get("stage") == "write_in_flight"
                and inf.get("submitObserved") is not True
            ):
                rec.pop("inFlightAttempt", None)
                rec.pop("receiptBaseline", None)
                rec.pop("sendAttemptedAt", None)
                rec["deliveryPhase"] = "deferred_pre_send"
                _save_rec_locked(rec, rec["status"])

    return {
        "write_gate": _write_gate,
        "on_submit_observed": _on_submit_observed,
        "on_pre_send_abort": _on_pre_send_abort,
        "can_continue": _can_continue,
    }


def _converge_crashed_inflight_locked(
    tdir: Path,
    rec: dict[str, Any],
    *,
    source: str,
    cancel_requested: bool = False,
) -> tuple[str, bool, Optional[dict[str, Any]]]:
    """在已持 locked(tdir) 且确认无活尝试锁的前提下，对跨写边界后崩溃（或留存未收敛基线）的派单/单向消息执行纯只读收敛。
    严禁重发；基于持久化的 receiptBaseline + expectedSha256 + 唯一 claimId 核验原会话，收敛实收或保留 unconfirmed_readonly。
    返回 (outcome, need_launch_watcher, watcher_snapshot)。"""
    now = int(time.time())
    now_f = round(time.time(), 3)
    prev_count = int(rec.get("recoveryCount") or 0)
    record_id = str(rec["task"])
    is_send = _is_send_record_id(record_id)
    pending = _read_pending_delivery(tdir)
    _clear_pending_delivery(tdir)

    inf = rec.get("inFlightAttempt") if isinstance(rec.get("inFlightAttempt"), dict) else {}
    is_prepared = (not is_send) if not inf else bool(inf.get("isPreparedTask", not is_send))
    target_agent = str(inf.get("targetAgent") or rec.get("targetAgent") or (pending.get("targetAgent") if isinstance(pending, dict) else "") or "")
    target_session = str(inf.get("targetSession") or rec.get("targetSession") or (pending.get("targetSession") if isinstance(pending, dict) else "") or "")
    baseline = inf.get("receiptBaseline") or rec.get("receiptBaseline")
    expected_sha = str(
        inf.get("expectedSha256")
        or rec.get("expectedSha256")
        or (rec.get("sha256") if is_prepared else "")
        or (pending.get("textSha256") if isinstance(pending, dict) else "")
        or ""
    )
    claim_id = str(inf.get("claimId") or rec.get("lastInFlightClaimId") or (pending.get("sendId") if isinstance(pending, dict) else "") or record_id)
    wake_ch = str(inf.get("wakeChannel") or rec.get("wakeChannel") or "app")
    composer_ch = bool(inf.get("composerChannel", wake_ch.startswith("app")))
    stage = str(inf.get("stage") or rec.get("crashedInFlightStage") or "write_in_flight")
    explicit_submit_obs = (inf.get("submitObserved") is True) or (stage == "submit_observed") or (rec.get("submitObserved") is True)
    native_proof_audit: dict[str, Any] = {}
    if wake_ch == adapters.AGY_SIDECAR:
        if inf:
            explicit_submit_obs = agy_sidecar.verified_inflight_submission(tdir, rec)
        else:
            saved = None
            if is_send:
                try:
                    saved = json.loads((tdir / "receipt.json").read_bytes())
                except (OSError, ValueError):
                    pass
            explicit_submit_obs = bool(agy_sidecar.verified_record_submission(
                tdir, rec, saved=saved, dispatch=is_prepared,
            ))
    if not explicit_submit_obs and wake_ch != adapters.AGY_SIDECAR:
        proof_ok, proof_obj = _resolve_native_submit_proof_for_record(
            rec,
            attempt_id=str(inf.get("attemptId") or rec.get("lastInFlightAttemptId") or "") or None,
            expected_sha=expected_sha or None,
        )
        if proof_ok and isinstance(proof_obj, dict):
            explicit_submit_obs = True
            p_det = str(proof_obj.get("submitDetail") or "")
            if p_det in adapters._PROVEN_CLEARED_BG_DETAILS:
                wake_ch = adapters._PROVEN_CLEARED_BG_DETAILS[p_det]
                composer_ch = wake_ch.startswith("app")
            native_proof_audit = _extract_switch_audit(proof_obj)
    was_cancel_req = bool(
        cancel_requested
        or _cancel_flag_exists(tdir)
        or rec.get("cancelRequestedAt") is not None
        or rec.get("cancelRequestedDuringInFlight") is True
        or rec.get("status") == "cancelled"
        or rec.get("event") == "cancelled"
    )

    proof_file, proof_attempt = receipt_mod.codex_proof_binding(tdir, rec)
    rec.pop("inFlightAttempt", None)
    if inf.get("attemptId"):
        rec["lastInFlightAttemptId"] = inf["attemptId"]
    if inf.get("submitProofFile"):
        rec["submitProofFile"] = inf["submitProofFile"]
    if target_agent == "codex" and composer_ch and inf:
        # 当前尝试的绑定不完整时，不得让下一次复核回退到上一次的证明。
        rec["submitProofFile"], rec["lastInFlightAttemptId"] = proof_file, proof_attempt
    rec["lastInFlightClaimId"] = claim_id
    rec["crashedInFlightStage"] = stage

    # Codex 写前登记本身不能证明按下了提交键，防止崩溃时误签外部同文。
    can_verify = bool(
        isinstance(baseline, dict)
        and baseline.get("available")
        and re.fullmatch(r"[0-9a-f]{64}", expected_sha)
        and target_agent
        and target_session
        and (explicit_submit_obs or (
            wake_ch not in (adapters.AGY_SIDECAR, adapters.claude_peer.CHANNEL)
            and not (target_agent == "codex" and composer_ch)
            and (bool(inf) or rec.get("submitObserved") is not False)
        ))
    )
    ver: Optional[dict[str, Any]] = None
    if can_verify:
        ver = receipt_mod.verify_session_receipt(
            target_agent,
            target_session,
            baseline,
            "",
            adapters,
            claim_id=claim_id,
            timeout=0,
            queued=False,
            expected_sha=expected_sha,
            composer_channel=composer_ch,
            submit_proof_file=proof_file,
            attempt_id=proof_attempt,
            proof_record_id=record_id,
        )

    def _save_rec(status_val: str, **fields: Any) -> None:
        if is_send:
            _save_wait_record(rec, status_val, **fields)
        else:
            save_task(rec, status_val, **fields)

    if isinstance(ver, dict) and ver.get("receiptVerified") is True and ver.get("deliveryState") == "delivered_verified":
        dismissed_ids: set[str] = set()
        fb_id = rec.get("fallbackNotificationId")
        if isinstance(fb_id, str) and fb_id.startswith("synapse-fallback-") and rec.get("fallbackNotificationDismissedId") != fb_id:
            if adapters.dismiss_macos_notification(fb_id):
                rec["fallbackNotificationDismissedId"] = fb_id
                rec.pop("fallbackNotificationId", None)
                dismissed_ids.add(fb_id)
        if is_send:
            rpath_fb = tdir / "receipt.json"
            if rpath_fb.is_file():
                try:
                    saved_fb = json.loads(rpath_fb.read_text(encoding="utf-8"))
                    s_fb = saved_fb.get("fallbackNotificationId") if isinstance(saved_fb, dict) else None
                    if (
                        isinstance(s_fb, str)
                        and s_fb.startswith("synapse-fallback-")
                        and not saved_fb.get("fallbackNotificationDismissed")
                        and s_fb not in dismissed_ids
                    ):
                        adapters.dismiss_macos_notification(s_fb)
                except Exception:
                    pass
        if is_prepared:
            rec["dispatchDelivery"] = {
                "via": wake_ch,
                "receiptId": claim_id,
                "submitObserved": True,
                "receiptVerified": True,
                "deliveryState": "delivered_verified",
                "receiptAnchor": ver.get("receiptAnchor"),
                "receiptMatchMode": ver.get("receiptMatchMode"),
                "expectedSha256": expected_sha,
                "composerChannel": composer_ch,
                "recoveredFromCrash": True,
                "at": now,
                **_dispatch_evidence(wake_ch, rec),
                **native_proof_audit,
            }
            rec["waitEndedAt"] = rec.get("waitEndedAt") or now_f
            rec["waitEndedReason"] = "delivered_verified"
            rec["deliveredAt"] = rec.get("deliveredAt") or now_f
            rec["recoveredAt"] = now
            rec["recoverySource"] = source
            rec["recoveryCount"] = prev_count + 1
            rec.pop("dispatchUnconfirmedReadonly", None)
            if was_cancel_req:
                _save_rec(
                    "woken",
                    deliveryState="delivered_verified",
                    deliveryPhase="settled",
                    recoveryState="cancelled_after_delivery",
                    recoveryReason="crashed_inflight_verified_cancel_stopped",
                    cancelDisposition="delivered_before_cancel_settled",
                    receiptVerified=True,
                    submitObserved=True,
                    receiptDetail="recovered_inflight_receipt_verified",
                    receiptAnchor=ver.get("receiptAnchor"),
                    receiptMatchMode=ver.get("receiptMatchMode"),
                    expectedSha256=expected_sha,
                    receiptBaseline=baseline,
                    wakeChannel=wake_ch,
                    autoResendAllowed=False,
                )
                _update_wait_conv_receipts(
                    rec,
                    pending,
                    {
                        "taskId": record_id,
                        "status": "woken",
                        "deliveryState": "delivered_verified",
                        "receiptVerified": True,
                        "receiptDetail": "recovered_inflight_receipt_verified",
                        "receiptAnchor": ver.get("receiptAnchor"),
                        "receiptMatchMode": ver.get("receiptMatchMode"),
                        "wakeChannel": wake_ch,
                        "autoResendAllowed": False,
                    },
                )
                return "converged", False, None

            need_launch_watcher, confirm_err = _auto_confirm_prepared_task_locked(tdir, rec, pending or {}, {**ver, "wakeChannel": wake_ch})
            if confirm_err:
                _save_rec(
                    "prepared",
                    deliveryState="delivered_verified",
                    deliveryPhase="settled",
                    recoveryState="auto_confirm_failed",
                    autoConfirmError=confirm_err,
                    dispatchReceiptVerified=True,
                    dispatchReceiptAnchor=ver.get("receiptAnchor"),
                    receiptVerified=True,
                    submitObserved=True,
                    autoResendAllowed=False,
                )
                return "converged", False, None
            return "converged", need_launch_watcher, (dict(rec) if need_launch_watcher else None)

        # send-* 单向消息崩溃后只读收敛实收
        desc_rec: dict[str, Any] = {
            "task": record_id,
            "targetAgent": target_agent,
            "targetSession": target_session,
            "notifyFromAgent": rec.get("callerAgent", ""),
            "notifyFromSession": rec.get("callerSession", ""),
        }
        if rec.get("conversationId"):
            desc_rec["conversationId"] = rec["conversationId"]
        if rec.get("messageId"):
            desc_rec["messageId"] = rec["messageId"]
        rec_receipt = {
            "status": "woken",
            "deliveryState": "delivered_verified",
            "receiptVerified": True,
            "receiptDetail": "recovered_inflight_receipt_verified",
            "receiptAnchor": ver.get("receiptAnchor"),
            "receiptMatchMode": ver.get("receiptMatchMode"),
            "expectedSha256": expected_sha,
            "receiptBaseline": baseline,
            "submitObserved": True,
            "wakeChannel": wake_ch,
            "autoResendAllowed": False,
            **_dispatch_evidence(wake_ch, rec),
            **adapters.readback_failure_fields(rec),
        }
        _save_one_way_receipt(desc_rec, "", rec_receipt)
        extra_send: dict[str, Any] = {
            "deliveryState": "delivered_verified",
            "deliveryPhase": "settled",
            "recoveryState": "cancelled_after_delivery" if was_cancel_req else "recovered_verified",
            "recoveryReason": "crashed_inflight_receipt_verified",
            "recoveredAt": now,
            "recoverySource": source,
            "recoveryCount": prev_count + 1,
            "waitEndedAt": rec.get("waitEndedAt") or now_f,
            "waitEndedReason": "delivered_verified",
            "deliveredAt": rec.get("deliveredAt") or now_f,
            "receiptVerified": True,
            "submitObserved": True,
            "receiptDetail": "recovered_inflight_receipt_verified",
            "receiptAnchor": ver.get("receiptAnchor"),
            "receiptMatchMode": ver.get("receiptMatchMode"),
            "expectedSha256": expected_sha,
            "receiptBaseline": baseline,
            "wakeChannel": wake_ch,
            "autoResendAllowed": False,
            **native_proof_audit,
        }
        if was_cancel_req:
            extra_send["cancelDisposition"] = "delivered_before_cancel_settled"
        _save_rec("woken", **extra_send)
        _update_wait_conv_receipts(rec, pending, {"taskId": record_id, **rec_receipt})
        return "converged", False, None

    # 未收敛实收：严禁重发！转为 unconfirmed_readonly（仅当崩溃前驱动已明确证实 submit_observed 才允许后续迟到落盘收敛，否则 submitObserved=False 严防外部同文接管）
    v_det = str((ver or {}).get("receiptDetail") or "")
    if v_det in {"late_duplicate_detected", "duplicate_receipt_detected", "ambiguous_concurrent_or_serial_receipt"}:
        unconf_detail = v_det
    elif v_det == "unproven_submit_cannot_claim_external_match" or (
        not can_verify and (rec.get("submitObserved") is False or
                            ((target_agent == "codex" or wake_ch == adapters.AGY_SIDECAR) and not explicit_submit_obs))
    ):
        unconf_detail = "unproven_submit_cannot_claim_external_match"
    else:
        unconf_detail = "crashed_inflight_unconfirmed"

    persisted_submit_obs = bool(explicit_submit_obs)
    is_prev_residue = (
        not persisted_submit_obs
        and (
            rec.get("status") == "unsubmitted_residue"
            or rec.get("deliveryState") == "unsubmitted_residue"
            or rec.get("recoveryState") == "unsubmitted_residue_readonly"
        )
    )
    unconf_fields: dict[str, Any] = {
        "deliveryState": "unsubmitted_residue" if is_prev_residue else "submitted_unconfirmed",
        "deliveryPhase": "unconfirmed",
        "recoveryState": "unsubmitted_residue_readonly" if is_prev_residue else "unconfirmed_readonly",
        "recoveryReason": unconf_detail,
        "recoveryAction": "verify_target_session_readonly",
        "recoveredAt": now,
        "recoverySource": source,
        "recoveryCount": prev_count + 1,
        "waitEndedAt": rec.get("waitEndedAt") or now_f,
        "waitEndedReason": unconf_detail,
        "receiptVerified": False,
        "submitObserved": persisted_submit_obs,
        "receiptDetail": unconf_detail,
        "receiptAnchor": (ver or {}).get("receiptAnchor") if v_det in {"late_duplicate_detected", "duplicate_receipt_detected"} else None,
        "detail": unconf_detail,
        "wakeChannel": wake_ch,
        "autoResendAllowed": False,
    }
    if is_prev_residue:
        unconf_fields["failureCategory"] = "unsubmitted_residue_readonly"
        unconf_fields["residueObserved"] = True
    if isinstance(baseline, dict) and baseline.get("available"):
        unconf_fields["receiptBaseline"] = baseline
    if expected_sha:
        unconf_fields["expectedSha256"] = expected_sha
    if is_prepared:
        unconf_fields["dispatchUnconfirmedReadonly"] = True
    if was_cancel_req:
        unconf_fields["cancelDisposition"] = "submitted_unconfirmed_readonly"

    if is_send and isinstance(baseline, dict) and baseline.get("available") and re.fullmatch(r"[0-9a-f]{64}", expected_sha):
        desc_u: dict[str, Any] = {
            "task": record_id,
            "targetAgent": target_agent,
            "targetSession": target_session,
            "notifyFromAgent": rec.get("callerAgent", ""),
            "notifyFromSession": rec.get("callerSession", ""),
        }
        if rec.get("conversationId"):
            desc_u["conversationId"] = rec["conversationId"]
        if rec.get("messageId"):
            desc_u["messageId"] = rec["messageId"]
        _save_one_way_receipt(
            desc_u,
            "",
            {
                "status": "unsubmitted_residue" if is_prev_residue else "unknown",
                "receiptBaseline": baseline,
                "expectedSha256": expected_sha,
                "submitObserved": persisted_submit_obs,
                "wakeChannel": wake_ch,
                **_dispatch_evidence(wake_ch, rec),
                **adapters.readback_failure_fields(rec),
            },
        )
    _save_rec("unsubmitted_residue" if is_prev_residue else "unknown", **unconf_fields)
    _update_wait_conv_receipts(
        rec,
        pending,
        {
            "taskId": record_id,
            "status": "unsubmitted_residue" if is_prev_residue else "unknown",
            "deliveryState": "unsubmitted_residue" if is_prev_residue else "submitted_unconfirmed",
            "receiptVerified": False,
            "receiptDetail": unconf_detail,
            "receiptAnchor": unconf_fields["receiptAnchor"],
            "wakeChannel": wake_ch,
            "autoResendAllowed": False,
        },
    )
    return "unconfirmed_readonly", False, None


def _poll_delivery_wait_step_unlocked_lock_held(record_id: str, tdir: Path) -> dict[str, Any]:
    """在调用方已持 deliver_wait_lock(tdir) 的前提下，执行一次安全的写前等待复检与单次投递。"""
    with _deliver_attempt_lock(tdir):
        return _poll_delivery_wait_step_under_attempt_lock(record_id, tdir)


def _poll_delivery_wait_step_under_attempt_lock(record_id: str, tdir: Path) -> dict[str, Any]:
    now_f = time.time()
    is_send_rec = _is_send_record_id(record_id)
    need_launch_watcher_crash = False
    watcher_snapshot_crash: Optional[dict[str, Any]] = None
    with locked(tdir):
        rec = _load_wait_record(record_id)
        st = str(rec.get("status") or "")
        d_st = str(rec.get("deliveryState") or "")
        if rec.get("archivedAt") is not None:
            _clear_pending_delivery(tdir)
            return {"action": "stop", "reason": "archived"}
        # 若此前存在崩溃遗留的 inFlightAttempt / receiptBaseline / sendAttemptedAt：严禁重发，立即转只读收敛
        if (
            isinstance(rec.get("inFlightAttempt"), dict)
            or rec.get("submitObserved") is True
            or rec.get("receiptVerified") is True
            or rec.get("receiptBaseline")
            or rec.get("sendAttemptedAt")
        ):
            outcome_c, need_launch_watcher_crash, watcher_snapshot_crash = _converge_crashed_inflight_locked(
                tdir, rec, source="deliver_wait_preflight_guard",
            )
            if not need_launch_watcher_crash:
                return {"action": "stop", "reason": f"already_attempted:{outcome_c}"}
        else:
            if (
                st == "cancelled"
                or rec.get("event") == "cancelled"
                or rec.get("recoveryState") == "cancelled"
                or rec.get("cancelRequestedAt") is not None
                or _cancel_flag_exists(tdir)
            ):
                _clear_pending_delivery(tdir)
                if st != "cancelled":
                    _abort_wait_record_locked(
                        tdir, rec, _read_pending_delivery(tdir),
                        status="cancelled",
                        delivery_state="cancelled",
                        recovery_state="cancelled",
                        reason="task_cancelled",
                        auto_resend=False,
                        extra_fields={"event": "cancelled", "cancelDisposition": "cancelled_pre_write"},
                    )
                return {"action": "stop", "reason": "cancelled"}
            if st != "waiting_target" and d_st != "waiting_target":
                _clear_pending_delivery(tdir)
                return {"action": "stop", "reason": f"already_{st or d_st}"}

            pending = _read_pending_delivery(tdir)
            if not pending or pending.get("recordId") != record_id:
                _abort_wait_record_locked(
                    tdir, rec, None,
                    status=str(rec.get("origDeferredStatus") or "deferred_window_mismatch"),
                    delivery_state="deferred",
                    recovery_state="wait_aborted",
                    reason="pending_delivery_missing",
                    auto_resend=False,
                )
                return {"action": "stop", "reason": "pending_delivery_missing"}
            if rec.get("waitToken") and pending.get("waitToken") != rec.get("waitToken"):
                return {"action": "stop", "reason": "wait_token_mismatch"}

            deadline_at = float(rec.get("waitDeadlineAt") or 0.0)
            wait_reason = str(rec.get("waitReason") or "preflight_session_not_matched")
            orig_status = str(rec.get("origDeferredStatus") or "deferred_window_mismatch")
            if deadline_at > 0.0 and now_f >= deadline_at:
                _abort_wait_record_locked(
                    tdir, rec, pending,
                    status=orig_status,
                    delivery_state="deferred",
                    recovery_state="wait_timeout",
                    reason=f"wait_timeout:{wait_reason}",
                    auto_resend=False,
                )
                return {"action": "stop", "reason": "wait_timeout"}

            route_ok, route_reason, live_policy = _check_live_route_for_pending(pending)
            if not route_ok:
                _abort_wait_record_locked(
                    tdir, rec, pending,
                    status="route_blocked",
                    delivery_state="rejected",
                    recovery_state="route_blocked",
                    reason=route_reason,
                    auto_resend=False,
                    extra_fields={"routePolicy": live_policy},
                )
                return {"action": "stop", "reason": route_reason}

            is_prepared = bool(pending.get("isPreparedTask"))
            clean_text = str(pending.get("text") or "")
            if not clean_text:
                _abort_wait_record_locked(
                    tdir, rec, pending,
                    status=orig_status,
                    delivery_state="deferred",
                    recovery_state="wait_aborted",
                    reason="empty_pending_payload",
                    auto_resend=False,
                )
                return {"action": "stop", "reason": "empty_pending_payload"}

            if is_prepared:
                if (
                    rec.get("binding") is not None
                    or isinstance(rec.get("dispatchDelivery"), dict)
                    or rec.get("sha256") != pending.get("textSha256")
                    or rec.get("targetAgent") != pending.get("targetAgent")
                    or rec.get("targetSession") != pending.get("targetSession")
                ):
                    _abort_wait_record_locked(
                        tdir, rec, pending,
                        status=orig_status,
                        delivery_state="deferred",
                        recovery_state="wait_aborted",
                        reason="prepared_task_state_mismatch",
                        auto_resend=False,
                    )
                    return {"action": "stop", "reason": "prepared_task_state_mismatch"}

            attempts = int(rec.get("waitAttempts") or 0) + 1
            _save_wait_record(rec, "waiting_target", waitAttempts=attempts, lastWaitCheckAt=round(now_f, 3))

            send_handle = str(pending.get("sendId") or record_id)
            desc: dict[str, Any] = {
                "task": send_handle,
                "_recordId": record_id,
                "_fromDesktopWait": True,
                "callerAgent": pending["targetAgent"],
                "callerSession": pending["targetSession"],
                "targetAgent": pending["targetAgent"],
                "targetSession": pending["targetSession"],
                "notifyFromAgent": pending["callerAgent"],
                "notifyFromSession": pending["callerSession"],
                "notifyToAgent": pending["targetAgent"],
                "notifyToSession": pending["targetSession"],
                "wakeMode": pending.get("mode") or "auto",
                "resolvedWakeMode": "app",
                "routePolicy": live_policy,
                "callerApp": live_policy["effectiveApp"],
                "callerWindow": pending.get("window") or "",
                "callerPane": pending.get("pane") or "",
                "callerTab": pending.get("tab") or "",
                "callerTty": pending.get("tty") or "",
                "callerSendKey": "return",
                "minIdleSeconds": pending.get("minIdleSeconds", 0.0),
                "idleTimeoutSeconds": pending.get("idleTimeoutSeconds", 12.0),
                "noFlash": bool(pending.get("noFlash", False)),
                "launchIfClosed": bool(pending.get("launchIfClosed", True)),
                "strictAtomic": bool(pending.get("strictAtomic", False)),
                "deliveryKind": "dispatch" if is_prepared else ("reply" if pending.get("replyToMessageId") else "message"),
                "waitableSilentPreflight": True,
                "waitableSilentBusy": True,
                "waitableAppWindow": True,
                "passiveAppWait": rec.get("passiveAppWait") is True or wait_reason in adapters.AGY_WINDOW_WAIT_DETAILS,
                "cancelFlagPath": str(_cancel_flag_path(tdir)),
                "callerWorkerPid": os.getpid(),
            }
            if deadline_at > 0.0:
                desc["waitDeadlineAt"] = deadline_at
                desc["deliveryDeadlineEpoch"] = deadline_at
            if pending.get("conversationId") and pending.get("messageId"):
                desc["conversationId"] = pending["conversationId"]
                desc["messageId"] = pending["messageId"]
                if pending.get("replyToMessageId"):
                    desc["replyToMessageId"] = pending["replyToMessageId"]
            if pending.get("launchAppPath"):
                desc["launchAppPath"] = pending["launchAppPath"]
            if pending.get("launchArgs"):
                desc["launchArgs"] = list(pending["launchArgs"])

    if need_launch_watcher_crash and watcher_snapshot_crash is not None:
        try:
            launch_watcher(watcher_snapshot_crash)
        except Exception as exc:
            with locked(tdir):
                cur = load_task(record_id)
                if cur.get("status") == "starting" and cur.get("archivedAt") is None:
                    save_task(cur, "launch_failed", issue=type(exc).__name__)
        return {"action": "stop", "reason": "already_attempted:converged"}

    # 无目录锁调用 adapters.wake_caller（请求级 waitableSilentPreflight 静默可候投预检，绝不全局替换通知函数干扰并发通知）
    hooks = _make_delivery_attempt_hooks(
        record_id=record_id,
        tdir=tdir,
        is_prepared=(not is_send_rec) and is_prepared,
        pending_snapshot=pending,
        deadline_override=deadline_at if deadline_at > 0.0 else None,
        check_live_route=True,
    )
    with adapters.delivery_attempt_hooks(**hooks):
        receipt = adapters.wake_caller(desc, clean_text)

    done_ts = time.time()
    need_launch_watcher = False
    watcher_task_snapshot: Optional[dict[str, Any]] = None

    with locked(tdir):
        rec = _load_wait_record(record_id)
        rec.pop("inFlightAttempt", None)
        was_cancelled_midflight = (
            rec.get("status") == "cancelled"
            or rec.get("event") == "cancelled"
            or rec.get("recoveryState") == "cancelled"
            or rec.get("cancelRequestedAt") is not None
            or rec.get("cancelRequestedDuringInFlight") is True
            or rec.get("archivedAt") is not None
            or _cancel_flag_exists(tdir)
        )
        r_det_raw = str(receipt.get("receiptDetail") or receipt.get("detail") or "")
        is_confirmed_pre_write = (
            receipt.get("submitObserved") is not True
            and not receipt.get("receiptBaseline")
            and receipt.get("deliveryState") in {"deferred", "cancelled"}
        )

        # 0) 写前门禁拦截（确凿 0 写入，含原生 preflight_cancelled / preflight_timeout）：如实收敛为 cancelled / wait_timeout
        if is_confirmed_pre_write and (
            r_det_raw in {"cancelled_before_write", "preflight_cancelled"}
            or receipt.get("deliveryState") == "cancelled"
        ):
            _clear_pending_delivery(tdir)
            if rec.get("archivedAt") is None and rec.get("status") != "cancelled":
                _abort_wait_record_locked(
                    tdir, rec, pending,
                    status="cancelled",
                    delivery_state="cancelled",
                    recovery_state="cancelled",
                    reason="task_cancelled",
                    auto_resend=False,
                    extra_fields={"event": "cancelled", "cancelDisposition": "cancelled_pre_write"},
                )
            elif rec.get("archivedAt") is None:
                _save_wait_record(rec, rec["status"])
            return {"action": "stop", "reason": "cancelled"}

        if is_confirmed_pre_write and r_det_raw in {"wait_timeout_before_write", "preflight_timeout"}:
            _clear_pending_delivery(tdir)
            if was_cancelled_midflight and rec.get("archivedAt") is None:
                _abort_wait_record_locked(
                    tdir, rec, pending,
                    status="cancelled",
                    delivery_state="cancelled",
                    recovery_state="cancelled",
                    reason="task_cancelled",
                    auto_resend=False,
                    extra_fields={"event": "cancelled", "cancelDisposition": "cancelled_pre_write"},
                )
                return {"action": "stop", "reason": "cancelled"}
            if rec.get("archivedAt") is None:
                _abort_wait_record_locked(
                    tdir, rec, pending,
                    status=orig_status,
                    delivery_state="deferred",
                    recovery_state="wait_timeout",
                    reason=f"wait_timeout:{wait_reason}",
                    auto_resend=False,
                )
            return {"action": "stop", "reason": "wait_timeout"}

        # 1) 权威实收成功（delivered_verified）：即便中途收到取消请求也绝不可吞掉已发送事实或假报 cancelled，仅停止后续自动 confirm/监听
        if receipt.get("receiptVerified") is True and receipt.get("deliveryState") == "delivered_verified":
            _clear_pending_delivery(tdir)
            fb_id = rec.get("fallbackNotificationId")
            if isinstance(fb_id, str) and fb_id.startswith("synapse-fallback-") and rec.get("fallbackNotificationDismissedId") != fb_id:
                if adapters.dismiss_macos_notification(fb_id):
                    rec["fallbackNotificationDismissedId"] = fb_id
                    rec.pop("fallbackNotificationId", None)
            if is_prepared:
                ch = str(receipt.get("wakeChannel") or "")
                rec["dispatchDelivery"] = {
                    "via": ch,
                    "receiptId": str(receipt.get("receiptId") or desc["task"]),
                    "submitObserved": True,
                    "receiptVerified": True,
                    "deliveryState": "delivered_verified",
                    "receiptAnchor": receipt.get("receiptAnchor"),
                    "receiptMatchMode": receipt.get("receiptMatchMode"),
                    "expectedSha256": receipt.get("expectedSha256"),
                    "composerChannel": ch.startswith("app"),
                    "recoveredFromWait": True,
                    "waitAttempts": rec.get("waitAttempts"),
                    "at": int(done_ts),
                    **_dispatch_evidence(ch, receipt),
                    **_extract_switch_audit(receipt),
                }
                rec["waitEndedAt"] = round(done_ts, 3)
                rec["waitEndedReason"] = "delivered_verified"
                rec["deliveredAt"] = round(done_ts, 3)
                if was_cancelled_midflight:
                    save_task(
                        rec,
                        "woken",
                        deliveryState="delivered_verified",
                        deliveryPhase="settled",
                        recoveryState="cancelled_after_delivery",
                        cancelDisposition="delivered_before_cancel_settled",
                        receiptVerified=True,
                        submitObserved=True,
                        receiptDetail=str(receipt.get("receiptDetail") or "authoritative_session_event_verified"),
                        receiptAnchor=receipt.get("receiptAnchor"),
                        receiptMatchMode=receipt.get("receiptMatchMode"),
                        expectedSha256=receipt.get("expectedSha256"),
                        wakeChannel=ch,
                        autoConfirmed=False,
                        autoResendAllowed=False,
                    )
                    _update_wait_conv_receipts(
                        rec,
                        pending,
                        {"taskId": rec["task"], "status": "woken", **receipt, "autoResendAllowed": False},
                    )
                    return {"action": "stop", "reason": "delivered_but_cancelled"}
                rec["recoveryState"] = "recovered_delivered"
                need_launch_watcher, confirm_err = _auto_confirm_prepared_task_locked(tdir, rec, pending, receipt)
                if confirm_err:
                    save_task(
                        rec,
                        "prepared",
                        deliveryState="delivered_verified",
                        recoveryState="auto_confirm_failed",
                        autoConfirmError=confirm_err,
                        dispatchReceiptVerified=True,
                        dispatchReceiptAnchor=receipt.get("receiptAnchor"),
                        autoResendAllowed=False,
                    )
                    return {"action": "stop", "reason": f"auto_confirm_failed:{confirm_err}"}
                watcher_task_snapshot = dict(rec)
                # 仅在退出锁后拉起 watcher
            else:
                _save_one_way_receipt(desc, clean_text, receipt)
                extra_deliv: dict[str, Any] = {
                    "deliveryState": "delivered_verified",
                    "deliveryPhase": "settled",
                    "recoveryState": "cancelled_after_delivery" if was_cancelled_midflight else "recovered_delivered",
                    "waitEndedAt": round(done_ts, 3),
                    "waitEndedReason": "delivered_verified",
                    "deliveredAt": round(done_ts, 3),
                    "receiptVerified": True,
                    "submitObserved": True,
                    "receiptDetail": str(receipt.get("receiptDetail") or "authoritative_session_event_verified"),
                    "receiptAnchor": receipt.get("receiptAnchor"),
                    "receiptMatchMode": receipt.get("receiptMatchMode"),
                    "expectedSha256": receipt.get("expectedSha256"),
                    "wakeChannel": str(receipt.get("wakeChannel") or ""),
                    "detail": str(receipt.get("detail") or ""),
                    "autoResendAllowed": False,
                    **_extract_switch_audit(receipt),
                }
                if was_cancelled_midflight:
                    extra_deliv["cancelDisposition"] = "delivered_before_cancel_settled"
                _save_wait_record(rec, "woken", **extra_deliv)
                _update_wait_conv_receipts(
                    rec,
                    pending,
                    {"taskId": rec["task"], "status": "woken", **receipt, "autoResendAllowed": False},
                )
            if not need_launch_watcher:
                return {"action": "delivered", "receiptAnchor": receipt.get("receiptAnchor")}

        # 2) 仍在写前零输入可恢复等待条件（确凿 0 写入）
        wait_hit = _classify_waitable_preflight(
            receipt,
            resolved_mode="app",
            is_prepared_task=is_prepared,
            wait_timeout=1.0,
            wait_timeout_explicit=True,
            gui_bin_executable=True,
        )
        if wait_hit is not None and not need_launch_watcher:
            new_reason, new_rec_state = wait_hit
            if was_cancelled_midflight:
                _clear_pending_delivery(tdir)
                if rec.get("archivedAt") is None:
                    _abort_wait_record_locked(
                        tdir, rec, pending,
                        status="cancelled",
                        delivery_state="cancelled",
                        recovery_state="cancelled",
                        reason="task_cancelled",
                        auto_resend=False,
                        extra_fields={"event": "cancelled", "cancelDisposition": "cancelled_pre_write"},
                    )
                return {"action": "stop", "reason": "cancelled"}
            deadline_at = float(rec.get("waitDeadlineAt") or 0.0)
            if deadline_at > 0.0 and done_ts >= deadline_at:
                _abort_wait_record_locked(
                    tdir, rec, pending,
                    status=str(receipt.get("status") or rec.get("origDeferredStatus") or "deferred_window_mismatch"),
                    delivery_state="deferred",
                    recovery_state="wait_timeout",
                    reason=f"wait_timeout:{new_reason}",
                    auto_resend=False,
                )
                return {"action": "stop", "reason": "wait_timeout"}
            # 等待期间即便变成错会话或有草稿，也要保留冷态只读预检，重启后继续沿用。
            if desc["passiveAppWait"] or new_reason in adapters.AGY_WINDOW_WAIT_DETAILS:
                rec["passiveAppWait"] = True
            _save_wait_record(
                rec,
                "waiting_target",
                deliveryState="waiting_target",
                recoveryState=new_rec_state,
                waitReason=new_reason,
                detail=new_reason,
                receiptDetail=new_reason,
                lastWaitCheckAt=round(done_ts, 3),
                receiptVerified=False,
                submitObserved=False,
                autoResendAllowed=True,
            )
            return {"action": "continue_wait", "waitReason": new_reason}

        # 3) 写后未知 / 丢回执 / 未确认 / 未提交残文：立刻删除 pending_delivery，永久切为只读复核，绝不盲重发（即便中途取消也必须如实持久化，绝不吞掉已越界事实）
        if not need_launch_watcher and (
            receipt.get("deliveryState") in {"submitted_unconfirmed", "unsubmitted_residue"}
            or receipt.get("submitObserved") is True
            or receipt.get("receiptBaseline")
        ):
            _clear_pending_delivery(tdir)
            if not is_prepared:
                _save_one_way_receipt(desc, clean_text, receipt)
            is_residue = _is_unsubmitted_residue_receipt(receipt)
            unconf_status = "unsubmitted_residue" if is_residue else str(receipt.get("status") or "unknown")
            unconf_detail = str(receipt.get("receiptDetail") or receipt.get("detail") or receipt.get("issue") or ("unsubmitted_residue" if is_residue else "submitted_unconfirmed"))
            extra_u: dict[str, Any] = {
                "deliveryState": "unsubmitted_residue" if is_residue else "submitted_unconfirmed",
                "deliveryPhase": "unconfirmed",
                "recoveryState": "unsubmitted_residue_readonly" if is_residue else "unconfirmed_readonly",
                "failureCategory": "unsubmitted_residue_readonly" if is_residue else "submitted_unconfirmed_readonly",
                "residueObserved": is_residue,
                "waitEndedAt": round(done_ts, 3),
                "waitEndedReason": unconf_detail,
                "receiptVerified": False,
                "submitObserved": False if is_residue else bool(receipt.get("submitObserved", False)),
                "receiptDetail": unconf_detail,
                "detail": unconf_detail,
                "wakeChannel": str(receipt.get("wakeChannel") or ""),
                "autoResendAllowed": False,
                **_extract_switch_audit(receipt),
                **adapters.readback_failure_fields(receipt),
            }
            if is_prepared:
                extra_u["dispatchUnconfirmedReadonly"] = True
                extra_u["lastInFlightClaimId"] = str(desc["task"])
            if was_cancelled_midflight:
                extra_u["cancelDisposition"] = "unsubmitted_residue_readonly" if is_residue else "submitted_unconfirmed_readonly"
            if receipt.get("receiptBaseline") or rec.get("receiptBaseline"):
                extra_u["receiptBaseline"] = receipt.get("receiptBaseline") or rec.get("receiptBaseline")
            if receipt.get("expectedSha256"):
                extra_u["expectedSha256"] = receipt["expectedSha256"]
            if receipt.get("submitProofFile"):
                extra_u["submitProofFile"] = receipt["submitProofFile"]
            if receipt.get("lastInFlightAttemptId"):
                extra_u["lastInFlightAttemptId"] = receipt["lastInFlightAttemptId"]
            if receipt.get("fallbackNotificationId"):
                extra_u["fallbackNotificationId"] = receipt["fallbackNotificationId"]
            if rec.get("archivedAt") is None:
                _save_wait_record(rec, unconf_status, **extra_u)
                _update_wait_conv_receipts(
                    rec,
                    pending,
                    {"taskId": rec["task"], "status": unconf_status, **receipt, "autoResendAllowed": False},
                )
            return {"action": "stop", "reason": f"{'unsubmitted_residue' if is_residue else 'submitted_unconfirmed'}:{unconf_detail}"}

        # 4) 不可等待的非写后终态错误（如冷启风险拒发、路由被禁、无输入框、应用关闭且禁冷启等，确凿 0 写入）
        if not need_launch_watcher:
            _clear_pending_delivery(tdir)
            term_status = str(receipt.get("status") or "deferred_no_flash")
            term_dstate = str(receipt.get("deliveryState") or "deferred")
            term_detail = str(receipt.get("receiptDetail") or receipt.get("detail") or receipt.get("issue") or "wait_aborted")
            is_cold_block = _is_non_retryable_cold_start_record(receipt)
            term_rec_state = "route_blocked" if term_status == "route_blocked" else "wait_aborted"
            allow_resend_term = False if (is_cold_block or term_status == "route_blocked") else bool(receipt.get("autoResendAllowed", False))
            if was_cancelled_midflight:
                if rec.get("archivedAt") is None:
                    _abort_wait_record_locked(
                        tdir, rec, pending,
                        status="cancelled",
                        delivery_state="cancelled",
                        recovery_state="cancelled",
                        reason="task_cancelled",
                        auto_resend=False,
                        extra_fields={"event": "cancelled", "cancelDisposition": "cancelled_pre_write"},
                    )
                return {"action": "stop", "reason": "cancelled"}
            extra_a: dict[str, Any] = {}
            if receipt.get("coldStart") is not None:
                extra_a["coldStart"] = receipt["coldStart"]
            if "focusStolen" in receipt:
                extra_a["focusStolen"] = receipt["focusStolen"]
            if receipt.get("routePolicy") is not None:
                extra_a["routePolicy"] = receipt["routePolicy"]
            _abort_wait_record_locked(
                tdir, rec, pending,
                status=term_status,
                delivery_state=term_dstate,
                recovery_state=term_rec_state,
                reason=term_detail,
                auto_resend=allow_resend_term,
                extra_fields=extra_a,
            )
            return {"action": "stop", "reason": term_detail}

    if need_launch_watcher and watcher_task_snapshot is not None:
        try:
            launch_watcher(watcher_task_snapshot)
        except Exception as exc:
            with locked(tdir):
                cur = load_task(record_id)
                if cur.get("status") == "starting" and cur.get("archivedAt") is None:
                    save_task(cur, "launch_failed", issue=type(exc).__name__)
    return {"action": "delivered", "receiptAnchor": receipt.get("receiptAnchor")}


def poll_delivery_wait_once(record_id: str) -> dict[str, Any]:
    """在互斥 deliver_wait_lock 下执行单次等待复检（供进程内测试与恢复路径复用）。"""
    full_id = _resolve_wait_record_id(record_id)
    tdir = _wait_record_folder(full_id)
    with deliver_wait_lock(tdir) as acquired:
        if not acquired:
            return {"action": "busy_locked"}
        return _poll_delivery_wait_step_unlocked_lock_held(full_id, tdir)


def deliver_wait(record_id: str) -> dict[str, Any]:
    """后台渐进退避等待恢复循环（0.35s->0.5s->1.0s->2.0s），绝非忙轮询、不引入全局键鼠空闲门槛。"""
    full_id = _resolve_wait_record_id(record_id)
    tdir = _wait_record_folder(full_id)
    schedule = _deliver_wait_backoff_schedule()
    with deliver_wait_lock(tdir) as acquired:
        if not acquired:
            return {"action": "busy_locked"}
        step_idx = 0
        task_path = tdir / "task.json"
        while True:
            try:
                with locked(tdir):
                    rec = _load_wait_record(full_id)
                    if (
                        rec.get("archivedAt") is not None
                        or rec.get("status") == "cancelled"
                        or rec.get("event") == "cancelled"
                        or rec.get("cancelRequestedAt") is not None
                        or _cancel_flag_exists(tdir)
                        or isinstance(rec.get("inFlightAttempt"), dict)
                        or (rec.get("status") != "waiting_target" and rec.get("deliveryState") != "waiting_target")
                    ):
                        if isinstance(rec.get("inFlightAttempt"), dict):
                            _converge_crashed_inflight_locked(tdir, rec, source="deliver_wait_loop_guard")
                            return {"action": "stop", "reason": "crashed_inflight_converged"}
                        if _cancel_flag_exists(tdir) and rec.get("status") != "cancelled" and rec.get("archivedAt") is None:
                            _abort_wait_record_locked(
                                tdir, rec, _read_pending_delivery(tdir),
                                status="cancelled",
                                delivery_state="cancelled",
                                recovery_state="cancelled",
                                reason="task_cancelled",
                                auto_resend=False,
                                extra_fields={"event": "cancelled", "cancelDisposition": "cancelled_pre_write"},
                            )
                            return {"action": "stop", "reason": "cancelled"}
                        _clear_pending_delivery(tdir)
                        return {"action": "stop", "reason": str(rec.get("status") or "done")}
                    deadline_at = float(rec.get("waitDeadlineAt") or 0.0)
                    last_check = float(rec.get("lastWaitCheckAt") or 0.0)
            except Exception as exc:
                return {"action": "stop", "reason": type(exc).__name__}

            delay = schedule[min(step_idx, len(schedule) - 1)]
            now_t = time.time()
            if deadline_at > 0.0:
                remaining_to_deadline = deadline_at - now_t
                if remaining_to_deadline <= 0.0:
                    delay = 0.0
                else:
                    delay = min(delay, remaining_to_deadline)

            if delay > 0.0:
                wake_at = time.monotonic() + delay
                prev_mtime = task_path.stat().st_mtime if task_path.is_file() else 0.0
                while True:
                    rem = wake_at - time.monotonic()
                    if rem <= 0.0:
                        break
                    time.sleep(min(0.08, rem))
                    try:
                        if _cancel_flag_exists(tdir):
                            with locked(tdir):
                                rec_cf = _load_wait_record(full_id)
                                if not isinstance(rec_cf.get("inFlightAttempt"), dict):
                                    if rec_cf.get("status") != "cancelled" and rec_cf.get("archivedAt") is None:
                                        _abort_wait_record_locked(
                                            tdir, rec_cf, _read_pending_delivery(tdir),
                                            status="cancelled",
                                            delivery_state="cancelled",
                                            recovery_state="cancelled",
                                            reason="task_cancelled",
                                            auto_resend=False,
                                            extra_fields={"event": "cancelled", "cancelDisposition": "cancelled_pre_write"},
                                        )
                                    else:
                                        _clear_pending_delivery(tdir)
                            return {"action": "stop", "reason": "cancelled"}
                        cur_mtime = task_path.stat().st_mtime if task_path.is_file() else 0.0
                        if cur_mtime != prev_mtime:
                            prev_mtime = cur_mtime
                            rec_chk = _load_wait_record(full_id)
                            if (
                                rec_chk.get("archivedAt") is not None
                                or rec_chk.get("status") == "cancelled"
                                or rec_chk.get("event") == "cancelled"
                                or rec_chk.get("cancelRequestedAt") is not None
                                or isinstance(rec_chk.get("inFlightAttempt"), dict)
                                or (rec_chk.get("status") != "waiting_target" and rec_chk.get("deliveryState") != "waiting_target")
                            ):
                                if not isinstance(rec_chk.get("inFlightAttempt"), dict):
                                    _clear_pending_delivery(tdir)
                                return {"action": "stop", "reason": str(rec_chk.get("status") or "cancelled")}
                    except Exception:
                        break

            outcome = _poll_delivery_wait_step_unlocked_lock_held(full_id, tdir)
            if outcome.get("action") != "continue_wait":
                return outcome
            step_idx += 1


def _enter_waiting_target_response(
    *,
    record_id: str,
    target_agent: str,
    target_session: str,
    actual_caller_agent: str,
    actual_caller_session: str,
    resolved_mode: str,
    target_policy: dict[str, Any],
    receipt: dict[str, Any],
    wait_reason: str,
    recovery_state: str,
    wait_started: float,
    wait_deadline: float,
    wait_timeout_sec: float,
    wait_attempts: int,
    is_prepared: bool,
    worker_backend: str,
    resolved_conv_id: Optional[str],
    msg_entry: Optional[dict[str, Any]],
    resolved_reply_to: Optional[str],
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "to": f"{target_agent}:{target_session}",
        "from": f"{actual_caller_agent}:{actual_caller_session}",
        "task": record_id,
        "resolvedMode": resolved_mode,
        "routePolicy": target_policy,
        "status": "waiting_target",
        "wakeChannel": receipt.get("wakeChannel", "app"),
        "app": receipt.get("app", target_policy.get("effectiveApp", "")),
        "detail": wait_reason,
        "deliveryState": "waiting_target",
        "recoveryState": recovery_state,
        "waitReason": wait_reason,
        "waitStartedAt": wait_started,
        "waitDeadlineAt": wait_deadline,
        "waitTimeoutSeconds": wait_timeout_sec,
        "waitAttempts": wait_attempts,
        "lastWaitCheckAt": wait_started,
        "waiting": True,
        "autoConfirmOnDelivery": is_prepared,
        "waitWorkerBackend": worker_backend,
        "receiptVerified": False,
        "receiptDetail": wait_reason,
        "receiptAnchor": None,
        "autoResendAllowed": True,
        "submitObserved": False,
    }
    if not is_prepared:
        out["sendId"] = record_id
    out["taskId"] = record_id
    if receipt.get("fallbackNotificationId"):
        out["fallbackNotificationId"] = receipt["fallbackNotificationId"]
    if resolved_conv_id:
        out["conversationId"] = resolved_conv_id
    if msg_entry is not None:
        out["messageId"] = msg_entry["messageId"]
    if resolved_reply_to:
        out["replyToMessageId"] = resolved_reply_to
    return out


def _idempotency_root() -> Path:
    return home_root() / "idempotency"


def _idempotency_slot_key(caller_agent: str, caller_session: str, idempotency_key: str) -> str:
    return protocol.digest(f"v1\0{caller_agent}\0{caller_session}\0{idempotency_key}")


@contextmanager
def _idempotency_lock(slot_key: str) -> Iterator[None]:
    root = _idempotency_root()
    home_root().mkdir(mode=0o700, parents=True, exist_ok=True)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    _private_dir(root)
    lock_path = root / f"{slot_key}.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _load_idempotency_slot_unlocked(slot_key: str) -> Optional[dict[str, Any]]:
    path = _idempotency_root() / f"{slot_key}.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _save_idempotency_slot_unlocked(slot_key: str, data: dict[str, Any]) -> None:
    root = _idempotency_root()
    home_root().mkdir(mode=0o700, parents=True, exist_ok=True)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    _private_dir(root)
    atomic_write(root / f"{slot_key}.json", (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def _live_send_state_overlay(record_id: str, fallback: dict[str, Any]) -> dict[str, Any]:
    """只读合并 dispatches/<record_id> 的最新落盘状态，绝不触发补发。"""
    merged = dict(fallback)
    if not record_id:
        return merged
    is_send = _is_send_record_id(record_id)
    rdir = dispatches_root() / record_id
    if not rdir.is_dir():
        return merged
    if is_send:
        rdir = _wait_record_folder(record_id)
    tpath = rdir / "task.json"
    if tpath.is_file():
        try:
            raw = json.loads(tpath.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and raw.get("task") == record_id:
                for k in (
                    "status", "deliveryState", "recoveryState", "receiptVerified", "receiptDetail",
                    "receiptAnchor", "receiptMatchMode", "submitObserved", "autoResendAllowed",
                    "wakeChannel", "detail", "issue", "wakeIssue", "executionIssue", "coldStart",
                    "waitReason", "waitStartedAt", "waitDeadlineAt", "waitTimeoutSeconds",
                    "waitAttempts", "lastWaitCheckAt", "cancelDisposition", "receiptBaseline",
                    "inFlightAttempt", "routePolicy",
                ):
                    if k in raw and raw[k] is not None:
                        merged[k] = raw[k]
                rf = adapters.readback_failure_fields(raw)
                if rf:
                    merged.update(rf)
        except Exception:
            pass
    rpath = rdir / "receipt.json"
    if is_send and rpath.is_file():
        try:
            rraw = json.loads(rpath.read_text(encoding="utf-8"))
            if isinstance(rraw, dict) and rraw.get("receiptId") == record_id:
                merged["receiptId"] = record_id
                if rraw.get("receiptBaseline") and not merged.get("receiptBaseline"):
                    merged["receiptBaseline"] = rraw["receiptBaseline"]
                if "submitObserved" in rraw and merged.get("submitObserved") is None:
                    merged["submitObserved"] = bool(rraw["submitObserved"])
                rf_r = adapters.readback_failure_fields(rraw)
                if rf_r and "readbackFailure" not in merged:
                    merged.update(rf_r)
        except Exception:
            pass
    return merged


def _build_dedup_send_response(
    *,
    target_agent: str,
    target_session: str,
    actual_caller_agent: str,
    actual_caller_session: str,
    state: dict[str, Any],
    record_id: Optional[str],
    send_id: Optional[str] = None,
    resolved_conv_id: Optional[str] = None,
    message_id: Optional[str] = None,
    reply_to_message_id: Optional[str] = None,
) -> dict[str, Any]:
    eff_tid = str(record_id or state.get("taskId") or state.get("task") or "") or None
    eff_send = str(send_id or state.get("sendId") or (eff_tid if eff_tid and _is_send_record_id(eff_tid) else "")) or None
    live_status = state.get("status")
    live_dstate = state.get("deliveryState")
    live_rstate = state.get("recoveryState")
    is_waiting = live_status == "waiting_target" or live_dstate == "waiting_target"
    is_cancelled = live_status == "cancelled" or live_dstate == "cancelled"
    is_inflight = (
        isinstance(state.get("inFlightAttempt"), dict)
        or live_status == "sending"
        or live_dstate == "sending"
    )
    out: dict[str, Any] = {
        "to": f"{target_agent}:{target_session}",
        "from": f"{actual_caller_agent}:{actual_caller_session}",
        "deduplicated": True,
        "status": live_status,
        "deliveryState": live_dstate,
        "receiptVerified": bool(state.get("receiptVerified", False)),
        "receiptDetail": state.get("receiptDetail", ""),
        "receiptAnchor": state.get("receiptAnchor"),
        "submitObserved": bool(state.get("submitObserved", False)),
        "wakeChannel": state.get("wakeChannel", ""),
        "routePolicy": state.get("routePolicy"),
        "autoResendAllowed": False,
        **adapters.readback_failure_fields(state),
    }
    if eff_tid:
        out["taskId"] = eff_tid
    if eff_send:
        out["sendId"] = eff_send
    eff_rid = str(state.get("receiptId") or "")
    if not eff_rid and eff_send and (dispatches_root() / eff_send / "receipt.json").is_file():
        eff_rid = eff_send
    if eff_rid:
        out["receiptId"] = eff_rid
    if eff_tid and (
        not _is_send_record_id(eff_tid)
        or is_waiting
        or is_cancelled
        or live_rstate in {"wait_timeout", "cancelled", "unconfirmed_readonly", "unsubmitted_residue_readonly"}
    ):
        out["task"] = eff_tid
    if resolved_conv_id:
        out["conversationId"] = resolved_conv_id
    if message_id:
        out["messageId"] = message_id
    if resolved_conv_id or reply_to_message_id is not None:
        out["replyToMessageId"] = reply_to_message_id
    if is_waiting:
        out["waiting"] = True
        for k in (
            "recoveryState", "waitReason", "waitStartedAt", "waitDeadlineAt",
            "waitTimeoutSeconds", "waitAttempts", "lastWaitCheckAt", "cancelDisposition",
        ):
            if k in state and state[k] is not None:
                out[k] = state[k]
    elif is_cancelled:
        out["waiting"] = False
        out["recoveryState"] = live_rstate or "cancelled"
        if not out["receiptDetail"]:
            out["receiptDetail"] = "task_cancelled"
    elif live_rstate:
        out["recoveryState"] = live_rstate
        if live_rstate == "wait_timeout":
            out["waiting"] = False
    if is_inflight:
        out["inFlight"] = True
    return out


def _clear_prewrite_send_record_for_retry(send_id: str) -> None:
    """仅对确凿零写入、允许重试的旧 send-* 记录清理写前状态，以便复用同一 sendId 重试。"""
    if not _is_send_record_id(send_id):
        return
    raw_dir = dispatches_root() / send_id
    if not raw_dir.is_dir():
        return
    sdir = _wait_record_folder(send_id)
    tpath = sdir / "task.json"
    if not tpath.is_file() or (sdir / "receipt.json").is_file():
        return
    try:
        with locked(sdir):
            raw = json.loads(tpath.read_text(encoding="utf-8"))
            if not isinstance(raw, dict) or raw.get("task") != send_id:
                return
            if (
                raw.get("submitObserved") is True
                or raw.get("receiptVerified") is True
                or raw.get("receiptBaseline")
                or isinstance(raw.get("inFlightAttempt"), dict)
                or raw.get("archivedAt") is not None
                or raw.get("status") == "cancelled"
                or raw.get("cancelRequestedAt") is not None
            ):
                return
            for k in (
                "waitDeadlineAt", "waitStartedAt", "waitTimeoutSeconds", "waitEndedAt",
                "waitEndedReason", "recoveryState", "detail", "receiptDetail",
                "sendAttemptedAt", "fallbackNotificationId",
            ):
                raw.pop(k, None)
            raw["status"] = "sending"
            raw["deliveryState"] = "sending"
            raw["deliveryPhase"] = "retry_pending"
            raw["updatedAt"] = int(time.time())
            atomic_write(tpath, (json.dumps(raw, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    except Exception:
        return


def _sync_idempotency_slot(
    slot_key: Optional[str],
    slot_base: Optional[dict[str, Any]],
    response: dict[str, Any],
) -> None:
    if not slot_key or not isinstance(slot_base, dict):
        return
    try:
        with _idempotency_lock(slot_key):
            cur = _load_idempotency_slot_unlocked(slot_key)
            updated = dict(cur) if isinstance(cur, dict) else dict(slot_base)
            for k in (
                "status", "deliveryState", "recoveryState", "receiptVerified", "receiptDetail",
                "receiptAnchor", "receiptMatchMode", "submitObserved", "autoResendAllowed",
                "wakeChannel", "routePolicy", "detail", "issue", "wakeIssue", "executionIssue",
                "coldStart", "receiptId", "sendId", "taskId", "conversationId", "messageId",
                "waitReason", "waitStartedAt", "waitDeadlineAt", "waitTimeoutSeconds",
                "waitAttempts", "lastWaitCheckAt", "cancelDisposition",
            ):
                if k in response and response[k] is not None:
                    updated[k] = response[k]
            if response.get("receiptBaseline"):
                updated["receiptBaseline"] = response["receiptBaseline"]
            elif response.get("deliveryState") in {"deferred", "cancelled"} and response.get("submitObserved") is not True:
                updated.pop("receiptBaseline", None)
            rf = adapters.readback_failure_fields(response)
            if rf:
                updated.update(rf)
            elif response.get("deliveryState") in {"deferred", "delivered_verified", "waiting_target", "cancelled"} and not response.get("readbackFailure"):
                updated.pop("readbackFailure", None)
            updated["updatedAt"] = int(time.time())
            _save_idempotency_slot_unlocked(slot_key, updated)
    except Exception:
        return


def _build_prepared_dispatch_delivery(
    receipt: dict[str, Any],
    send_id: str,
    clean_text: str,
) -> dict[str, Any]:
    ch = str(receipt.get("wakeChannel") or "")
    return {
        "via": ch,
        "receiptId": str(receipt.get("receiptId") or send_id),
        "submitObserved": True,
        "receiptVerified": receipt.get("receiptVerified") is True,
        "receiptAnchor": receipt.get("receiptAnchor"),
        "receiptMatchMode": receipt.get("receiptMatchMode"),
        "deliveryState": receipt.get("deliveryState"),
        "expectedSha256": receipt.get("expectedSha256") or protocol.digest(clean_text),
        "composerChannel": ch.startswith("app"),
        "at": int(time.time()),
        **_dispatch_evidence(ch, receipt),
        **_extract_switch_audit(receipt),
    }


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
    task_id: Optional[str] = None,
    wait_timeout: Optional[float] = None,
) -> dict[str, Any]:
    """向指定 Agent 会话发送一条单向消息或通知（支持同一对话多轮双向通信、路由硬约束、受控冷启动与写前安全等待恢复）。"""
    clean_text = (text or "").strip()
    if not clean_text:
        raise ValueError("empty_message")
    send_start_wall = time.time()
    wait_timeout_sec, wait_timeout_explicit = _parse_wait_timeout(wait_timeout)
    allowed = _all_known_agents()
    target_agent, target_session = protocol.parse_endpoint(target_spec, allowed)

    needs_conv_auth = bool(conversation_id or reply_to or new_conversation or topic)
    caller_ownership_check: Optional[tuple[str, str]] = None
    if caller_spec and caller_spec != "auto":
        try:
            actual_caller_agent, actual_caller_session = protocol.parse_endpoint(caller_spec, allowed | {"cli", "mcp"})
            caller_ownership_check = (actual_caller_agent, actual_caller_session)
        except ValueError:
            if needs_conv_auth:
                raise
            parts = str(caller_spec).split(":", 1)
            actual_caller_agent = parts[0].strip().lower() if parts else "cli"
            actual_caller_session = parts[1].strip() if len(parts) > 1 else "local"
            caller_ownership_check = (actual_caller_agent, actual_caller_session)
    else:
        detected = protocol.detect_caller_endpoint(allowed)
        if detected:
            actual_caller_agent, actual_caller_session = detected
            caller_ownership_check = detected
        else:
            actual_caller_agent, actual_caller_session = ("cli", "local")

    # 0. 解析并校验是否关联了同一 prepared 派单任务（[synapse:<taskId>] 或显式 task）及原调用方归属
    matched_prepared_tid = _match_prepared_task_for_send(
        target_agent, target_session, clean_text, explicit_task_id=task_id, caller_check=caller_ownership_check,
    )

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
    if target_agent == "opencode" and resolved_mode == "acp" and target_policy["requestedApp"]:
        # ACP 没有要启动的 App，但显式宿主仍是绑定的定位约束。
        eff_target_app = target_policy["requestedApp"]
    send_id = f"send-{uuid.uuid4().hex[:12]}"
    bound_dispatch = matched_prepared_tid is not None and target_agent == "opencode"
    if bound_dispatch:
        if resolved_mode == "notify":
            raise ValueError("notify_only")
        send_id = adapters.OpenCodeTargetAdapter.request_id(load_task(matched_prepared_tid))

    # 3. 统一处理幂等键与对话占位（覆盖普通 send、newConversation=true 与已有对话，严格发起方隔离且防止并发双发或重复建会话）
    body_sha = protocol.digest(clean_text)
    requested_explicit_conv = resolved_conv_id
    requested_new_conv = bool(resolved_conv_id is None and (new_conversation or (topic and topic.strip())))
    requested_scope = "conversation" if (requested_explicit_conv or requested_new_conv) else "plain"
    requested_topic = (topic or "").strip() or None
    msg_entry: Optional[dict[str, Any]] = None
    idem_slot_key: Optional[str] = None
    idem_slot_base: Optional[dict[str, Any]] = None

    def _finish_send_response(payload: dict[str, Any]) -> dict[str, Any]:
        _sync_idempotency_slot(idem_slot_key, idem_slot_base, payload)
        return payload

    def _check_conv_pre_dedup(conv_id_val: str) -> Optional[dict[str, Any]]:
        if not idempotency_key:
            return None
        try:
            existing_conv = conv_mod.get_conversation(
                conv_id_val,
                viewer_agent=actual_caller_agent,
                viewer_session=actual_caller_session,
            )
            for m in existing_conv.get("messages") or []:
                if isinstance(m, dict) and m.get("idempotencyKey") == idempotency_key:
                    if (
                        m.get("fromAgent") != actual_caller_agent
                        or m.get("fromSession") != actual_caller_session
                        or m.get("toAgent") != target_agent
                        or m.get("toSession") != target_session
                        or (m.get("replyToMessageId") or None) != (resolved_reply_to or None)
                        or m.get("bodySha256") != body_sha
                    ):
                        raise ValueError("idempotency_key_conflict")
                    existing_tid = str(m.get("taskId") or "")
                    live_m = _live_send_state_overlay(existing_tid, m) if existing_tid else dict(m)
                    if live_m.get("deliveryState") == "cancelled" or live_m.get("status") == "cancelled":
                        return _build_dedup_send_response(
                            target_agent=target_agent,
                            target_session=target_session,
                            actual_caller_agent=actual_caller_agent,
                            actual_caller_session=actual_caller_session,
                            state=live_m,
                            record_id=existing_tid or None,
                            resolved_conv_id=conv_id_val,
                            message_id=m["messageId"],
                            reply_to_message_id=m.get("replyToMessageId"),
                        )
                    if live_m.get("deliveryState") == "waiting_target" or live_m.get("status") == "waiting_target":
                        return _build_dedup_send_response(
                            target_agent=target_agent,
                            target_session=target_session,
                            actual_caller_agent=actual_caller_agent,
                            actual_caller_session=actual_caller_session,
                            state=live_m,
                            record_id=existing_tid or None,
                            resolved_conv_id=conv_id_val,
                            message_id=m["messageId"],
                            reply_to_message_id=m.get("replyToMessageId"),
                        )
                    if live_m.get("deliveryState") == "deferred" and live_m.get("autoResendAllowed") is False:
                        w_rstate = str(live_m.get("recoveryState") or "")
                        if w_rstate in {"wait_timeout", "cancelled", "unconfirmed_readonly"}:
                            return _build_dedup_send_response(
                                target_agent=target_agent,
                                target_session=target_session,
                                actual_caller_agent=actual_caller_agent,
                                actual_caller_session=actual_caller_session,
                                state=live_m,
                                record_id=existing_tid or None,
                                resolved_conv_id=conv_id_val,
                                message_id=m["messageId"],
                                reply_to_message_id=m.get("replyToMessageId"),
                            )
        except (ValueError, PermissionError):
            raise
        except Exception:
            pass
        return None

    def _validate_slot_match(slot: dict[str, Any]) -> None:
        if (
            slot.get("callerAgent") != actual_caller_agent
            or slot.get("callerSession") != actual_caller_session
            or slot.get("targetAgent") != target_agent
            or slot.get("targetSession") != target_session
            or slot.get("bodySha256") != body_sha
            or (slot.get("replyToMessageId") or None) != (resolved_reply_to or None)
            or (slot.get("preparedTaskId") or None) != (matched_prepared_tid or None)
        ):
            raise ValueError("idempotency_key_conflict")
        slot_scope = str(slot.get("scope") or "plain")
        if slot_scope != requested_scope:
            raise ValueError("idempotency_key_conflict")
        if slot_scope == "conversation":
            slot_cid = str(slot.get("conversationId") or "")
            if not slot_cid:
                raise ValueError("idempotency_key_conflict")
            if requested_explicit_conv is not None:
                if requested_explicit_conv != slot_cid:
                    raise ValueError("idempotency_key_conflict")
            elif (slot.get("requestedTopic") or None) != requested_topic:
                raise ValueError("idempotency_key_conflict")

    if idempotency_key:
        idem_slot_key = _idempotency_slot_key(actual_caller_agent, actual_caller_session, idempotency_key)
        with _idempotency_lock(idem_slot_key):
            existing_slot = _load_idempotency_slot_unlocked(idem_slot_key)
            if existing_slot is not None:
                _validate_slot_match(existing_slot)
                if existing_slot.get("scope") == "conversation":
                    resolved_conv_id = str(existing_slot["conversationId"])
                    conv_mod.ensure_participant_access(
                        resolved_conv_id,
                        from_agent=actual_caller_agent,
                        from_session=actual_caller_session,
                        to_agent=target_agent,
                        to_session=target_session,
                    )
                    if not bound_dispatch and matched_prepared_tid is None:
                        prev_sid = str(existing_slot.get("sendId") or "")
                        if _is_send_record_id(prev_sid):
                            send_id = prev_sid
                else:
                    # 普通无会话字段 send 的幂等复用：合并最新落盘状态，严格仅对确凿写前可重试退避/路由拒发放行重试
                    prev_sid = str(existing_slot.get("sendId") or "")
                    prev_tid = str(existing_slot.get("taskId") or prev_sid)
                    live_plain = _live_send_state_overlay(prev_tid or prev_sid, existing_slot)
                    if live_plain.get("deliveryState") in {"cancelled", "waiting_target"} or live_plain.get("status") in {"cancelled", "waiting_target"}:
                        return _build_dedup_send_response(
                            target_agent=target_agent,
                            target_session=target_session,
                            actual_caller_agent=actual_caller_agent,
                            actual_caller_session=actual_caller_session,
                            state=live_plain,
                            record_id=prev_tid or prev_sid or None,
                            send_id=prev_sid or None,
                        )
                    if live_plain.get("recoveryState") in {"wait_timeout", "cancelled", "unconfirmed_readonly", "unsubmitted_residue_readonly"}:
                        return _build_dedup_send_response(
                            target_agent=target_agent,
                            target_session=target_session,
                            actual_caller_agent=actual_caller_agent,
                            actual_caller_session=actual_caller_session,
                            state=live_plain,
                            record_id=prev_tid or prev_sid or None,
                            send_id=prev_sid or None,
                        )
                    plain_retryable = (
                        live_plain.get("deliveryState") == "deferred"
                        and live_plain.get("autoResendAllowed") is True
                        and _legacy_task_allows_resend(live_plain)
                    ) or (
                        live_plain.get("deliveryState") == "rejected"
                        and live_plain.get("status") == "route_blocked"
                    )
                    if (
                        not plain_retryable
                        or live_plain.get("readbackFailure") is not None
                        or live_plain.get("submitObserved") is True
                        or live_plain.get("receiptVerified") is True
                        or live_plain.get("receiptId")
                        or live_plain.get("receiptAnchor") is not None
                        or live_plain.get("receiptBaseline")
                        or isinstance(live_plain.get("inFlightAttempt"), dict)
                        or live_plain.get("status") == "sending"
                        or live_plain.get("deliveryState") == "sending"
                    ):
                        return _build_dedup_send_response(
                            target_agent=target_agent,
                            target_session=target_session,
                            actual_caller_agent=actual_caller_agent,
                            actual_caller_session=actual_caller_session,
                            state=live_plain,
                            record_id=prev_tid or prev_sid or None,
                            send_id=prev_sid or None,
                        )
                    if not bound_dispatch and _is_send_record_id(prev_sid):
                        send_id = prev_sid
                        _clear_prewrite_send_record_for_retry(send_id)
                    now_slot = int(time.time())
                    idem_slot_base = dict(existing_slot)
                    idem_slot_base.update({
                        "sendId": send_id,
                        "taskId": matched_prepared_tid or send_id,
                        "status": "sending",
                        "deliveryState": "sending",
                        "autoResendAllowed": False,
                        "routePolicy": target_policy,
                        "updatedAt": now_slot,
                    })
                    for stale_k in ("recoveryState", "detail", "issue", "wakeIssue", "receiptDetail", "readbackFailure"):
                        idem_slot_base.pop(stale_k, None)
                    _save_idempotency_slot_unlocked(idem_slot_key, idem_slot_base)
            elif requested_scope == "plain":
                now_slot = int(time.time())
                idem_slot_base = {
                    "version": 1,
                    "idempotencyKey": idempotency_key,
                    "scope": "plain",
                    "callerAgent": actual_caller_agent,
                    "callerSession": actual_caller_session,
                    "targetAgent": target_agent,
                    "targetSession": target_session,
                    "bodySha256": body_sha,
                    "replyToMessageId": None,
                    "preparedTaskId": matched_prepared_tid,
                    "conversationId": None,
                    "messageId": None,
                    "sendId": send_id,
                    "taskId": matched_prepared_tid or send_id,
                    "status": "sending",
                    "deliveryState": "sending",
                    "receiptVerified": False,
                    "receiptDetail": "",
                    "receiptAnchor": None,
                    "submitObserved": False,
                    "autoResendAllowed": False,
                    "wakeChannel": "",
                    "routePolicy": target_policy,
                    "createdAt": now_slot,
                    "updatedAt": now_slot,
                }
                _save_idempotency_slot_unlocked(idem_slot_key, idem_slot_base)

            if requested_scope == "conversation":
                if resolved_conv_id is None and requested_new_conv:
                    created_conv = conv_mod.create_conversation(
                        from_agent=actual_caller_agent,
                        from_session=actual_caller_session,
                        to_agent=target_agent,
                        to_session=target_session,
                        topic=topic or title,
                    )
                    resolved_conv_id = created_conv["conversationId"]
                assert resolved_conv_id is not None
                pre_dedup = _check_conv_pre_dedup(resolved_conv_id)
                if pre_dedup is not None:
                    return pre_dedup
                # 复用已有对话内写前退避记录的原 sendId（确保同键重试请求标识稳定一致）
                if not bound_dispatch and matched_prepared_tid is None:
                    try:
                        c_snap = conv_mod.get_conversation(
                            resolved_conv_id,
                            viewer_agent=actual_caller_agent,
                            viewer_session=actual_caller_session,
                        )
                        for m_prev in c_snap.get("messages") or []:
                            if isinstance(m_prev, dict) and m_prev.get("idempotencyKey") == idempotency_key:
                                prev_mtid = str(m_prev.get("taskId") or "")
                                if _is_send_record_id(prev_mtid):
                                    send_id = prev_mtid
                                break
                    except Exception:
                        pass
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
                    task_id=matched_prepared_tid or send_id,
                    explicit_title=title,
                    route_policy=target_policy,
                    idempotency_key=idempotency_key,
                    can_retry_deferred=_legacy_task_allows_resend,
                )
                if deduplicated:
                    dedup_tid = str(msg_entry.get("taskId") or "")
                    live_dup = _live_send_state_overlay(dedup_tid, msg_entry) if dedup_tid else dict(msg_entry)
                    return _build_dedup_send_response(
                        target_agent=target_agent,
                        target_session=target_session,
                        actual_caller_agent=actual_caller_agent,
                        actual_caller_session=actual_caller_session,
                        state=live_dup,
                        record_id=dedup_tid or None,
                        resolved_conv_id=resolved_conv_id,
                        message_id=msg_entry["messageId"],
                        reply_to_message_id=msg_entry.get("replyToMessageId"),
                    )
                if not bound_dispatch and matched_prepared_tid is None:
                    _clear_prewrite_send_record_for_retry(send_id)
                now_slot = int(time.time())
                idem_slot_base = {
                    "version": 1,
                    "idempotencyKey": idempotency_key,
                    "scope": "conversation",
                    "callerAgent": actual_caller_agent,
                    "callerSession": actual_caller_session,
                    "targetAgent": target_agent,
                    "targetSession": target_session,
                    "bodySha256": body_sha,
                    "replyToMessageId": resolved_reply_to or None,
                    "preparedTaskId": matched_prepared_tid,
                    "requestedTopic": (existing_slot.get("requestedTopic") if existing_slot else requested_topic),
                    "conversationId": resolved_conv_id,
                    "messageId": msg_entry["messageId"],
                    "sendId": send_id,
                    "taskId": matched_prepared_tid or send_id,
                    "status": "sending",
                    "deliveryState": "sending",
                    "receiptVerified": False,
                    "receiptDetail": "",
                    "receiptAnchor": None,
                    "submitObserved": False,
                    "autoResendAllowed": False,
                    "wakeChannel": "",
                    "routePolicy": target_policy,
                    "createdAt": (existing_slot.get("createdAt", now_slot) if existing_slot else now_slot),
                    "updatedAt": now_slot,
                }
                _save_idempotency_slot_unlocked(idem_slot_key, idem_slot_base)
    else:
        if resolved_conv_id is None and requested_new_conv:
            created_conv = conv_mod.create_conversation(
                from_agent=actual_caller_agent,
                from_session=actual_caller_session,
                to_agent=target_agent,
                to_session=target_session,
                topic=topic or title,
            )
            resolved_conv_id = created_conv["conversationId"]
        if resolved_conv_id:
            msg_kind = "notify" if resolved_mode == "notify" else "message"
            msg_entry, _ = conv_mod.reserve_or_dedup_message(
                resolved_conv_id,
                from_agent=actual_caller_agent,
                from_session=actual_caller_session,
                to_agent=target_agent,
                to_session=target_session,
                body_text=clean_text,
                kind=msg_kind,
                reply_to_message_id=resolved_reply_to,
                task_id=matched_prepared_tid or send_id,
                explicit_title=title,
                route_policy=target_policy,
                idempotency_key=None,
                can_retry_deferred=_legacy_task_allows_resend,
            )

    # 区分立即尝试不等待（waitTimeoutSeconds=0）与有限期候投（waitTimeoutSeconds > 0）：
    # 仅在 wait_timeout_sec > 0 时计算 deliveryDeadlineEpoch 并穿透到原生执行器，
    # 绝不把 waitTimeoutSeconds=0 误设成 0.0 截止时间戳导致立刻 preflight_timeout。
    gui_bin_exec = _executable_gui_bin() is not None
    initial_wait_deadline: Optional[float] = (
        round(send_start_wall + wait_timeout_sec, 3) if wait_timeout_sec > 0.0 else None
    )
    delivery_kind = (
        "dispatch"
        if matched_prepared_tid is not None
        else ("reply" if resolved_reply_to else "message")
    )
    first_hop_silent_waitable = bool(resolved_mode == "app" and wait_timeout_sec > 0.0)
    first_hop_silent_busy = bool(
        first_hop_silent_waitable and (matched_prepared_tid is not None or wait_timeout_explicit or gui_bin_exec)
    )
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
        "deliveryKind": delivery_kind,
        "waitableSilentPreflight": first_hop_silent_waitable,
        "waitableSilentBusy": first_hop_silent_busy,
        "waitableAppWindow": first_hop_silent_waitable and gui_bin_exec,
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
        "callerWorkerPid": os.getpid(),
    }
    if initial_wait_deadline is not None:
        desc["deliveryDeadlineEpoch"] = initial_wait_deadline
        desc["waitDeadlineAt"] = initial_wait_deadline
    if resolved_conv_id and msg_entry is not None:
        desc["conversationId"] = resolved_conv_id
        desc["messageId"] = msg_entry["messageId"]
        if resolved_reply_to:
            desc["replyToMessageId"] = resolved_reply_to
    if launch_app_path:
        desc["launchAppPath"] = launch_app_path
    if launch_args:
        desc["launchArgs"] = list(launch_args)

    def _already_sent(record: Any) -> bool:
        return isinstance(record, dict) and (
            record.get("submitObserved") is True
            or (bound_dispatch and adapters.OpenCodeTargetAdapter.pending_attempt(record))
        )

    def _first_wait_reason(receipt: dict[str, Any]) -> Optional[tuple[str, str]]:
        return _classify_waitable_preflight(
            receipt,
            resolved_mode=resolved_mode,
            is_prepared_task=matched_prepared_tid is not None,
            wait_timeout=wait_timeout_sec,
            wait_timeout_explicit=wait_timeout_explicit,
            gui_bin_executable=gui_bin_exec,
        )

    def _preflight_timed_out(receipt: dict[str, Any], detail: str) -> bool:
        # 原生预检结束与 Python 收到结果之间也可能过期。只收口确定尚未写入的可等待结果。
        return detail in {"preflight_timeout", "wait_timeout_before_write"} or (
            initial_wait_deadline is not None
            and time.time() >= initial_wait_deadline
            and _first_wait_reason(receipt) is not None
        )

    # 若关联 prepared 派单：在 deliver_wait_lock 下校验防重入/防取消后投递/防并发双发
    wait_entered_id: Optional[str] = None
    wait_response_payload: Optional[dict[str, Any]] = None

    if matched_prepared_tid is not None:
        prep_dir = task_folder(matched_prepared_tid)
        desc["_recordId"] = matched_prepared_tid
        desc["cancelFlagPath"] = str(_cancel_flag_path(prep_dir))
        need_launch_watcher_crashed = False
        watcher_snapshot_crashed: Optional[dict[str, Any]] = None
        with deliver_wait_lock(prep_dir) as acquired_prep_lock:
            if not acquired_prep_lock:
                cur_prep = load_task(matched_prepared_tid)
                if cur_prep.get("status") == "cancelled" or cur_prep.get("event") == "cancelled":
                    return _finish_send_response({
                        "to": f"{target_agent}:{target_session}",
                        "from": f"{actual_caller_agent}:{actual_caller_session}",
                        "task": matched_prepared_tid,
                        "resolvedMode": resolved_mode,
                        "routePolicy": target_policy,
                        "deduplicated": True,
                        "status": "cancelled",
                        "deliveryState": "cancelled",
                        "recoveryState": "cancelled",
                        "receiptVerified": False,
                        "receiptDetail": "task_cancelled",
                        "submitObserved": False,
                        "autoResendAllowed": False,
                    })
                if (
                    isinstance(cur_prep.get("inFlightAttempt"), dict)
                    or cur_prep.get("status") == "sending"
                    or cur_prep.get("cancelRequestedDuringInFlight") is True
                ):
                    return _finish_send_response({
                        "to": f"{target_agent}:{target_session}",
                        "from": f"{actual_caller_agent}:{actual_caller_session}",
                        "task": matched_prepared_tid,
                        "resolvedMode": resolved_mode,
                        "routePolicy": target_policy,
                        "deduplicated": True,
                        "inFlight": True,
                        "status": cur_prep.get("status") or "sending",
                        "deliveryState": cur_prep.get("deliveryState") or "sending",
                        "recoveryState": cur_prep.get("recoveryState") or "in_flight_cancel_requested",
                        "receiptVerified": False,
                        "autoResendAllowed": False,
                    })
                if cur_prep.get("status") == "waiting_target" or cur_prep.get("deliveryState") == "waiting_target":
                    return _finish_send_response({
                        "to": f"{target_agent}:{target_session}",
                        "from": f"{actual_caller_agent}:{actual_caller_session}",
                        "task": matched_prepared_tid,
                        "resolvedMode": resolved_mode,
                        "routePolicy": target_policy,
                        "deduplicated": True,
                        "waiting": True,
                        "status": "waiting_target",
                        "deliveryState": "waiting_target",
                        "recoveryState": cur_prep.get("recoveryState") or "waiting_session_match",
                        "waitReason": cur_prep.get("waitReason") or "",
                        "waitStartedAt": cur_prep.get("waitStartedAt"),
                        "waitDeadlineAt": cur_prep.get("waitDeadlineAt"),
                        "waitTimeoutSeconds": cur_prep.get("waitTimeoutSeconds"),
                        "waitAttempts": cur_prep.get("waitAttempts", 0),
                        "lastWaitCheckAt": cur_prep.get("lastWaitCheckAt"),
                        "autoConfirmOnDelivery": True,
                        "receiptVerified": False,
                        "submitObserved": False,
                        "autoResendAllowed": True,
                    })
                dd_cur = cur_prep.get("dispatchDelivery")
                if _already_sent(dd_cur):
                    return _finish_send_response({
                        "to": f"{target_agent}:{target_session}",
                        "from": f"{actual_caller_agent}:{actual_caller_session}",
                        "task": matched_prepared_tid,
                        "resolvedMode": resolved_mode,
                        "routePolicy": target_policy,
                        "deduplicated": True,
                        "status": cur_prep.get("status"),
                        "deliveryState": dd_cur.get("deliveryState") or "delivered_verified",
                        "receiptVerified": bool(dd_cur.get("receiptVerified", False)),
                        "receiptAnchor": dd_cur.get("receiptAnchor"),
                        "submitObserved": dd_cur.get("submitObserved") is True,
                        "autoResendAllowed": False,
                    })
                raise RuntimeError("dispatch_lock_busy")

            with locked(prep_dir):
                cur_prep = load_task(matched_prepared_tid)
                if (
                    cur_prep.get("status") == "cancelled"
                    or cur_prep.get("event") == "cancelled"
                    or (
                        _cancel_flag_exists(prep_dir)
                        and not isinstance(cur_prep.get("inFlightAttempt"), dict)
                        and not cur_prep.get("receiptBaseline")
                        and cur_prep.get("submitObserved") is not True
                    )
                ):
                    return _finish_send_response({
                        "to": f"{target_agent}:{target_session}",
                        "from": f"{actual_caller_agent}:{actual_caller_session}",
                        "task": matched_prepared_tid,
                        "resolvedMode": resolved_mode,
                        "routePolicy": target_policy,
                        "status": "cancelled",
                        "deliveryState": "cancelled",
                        "recoveryState": "cancelled",
                        "receiptVerified": False,
                        "receiptDetail": "task_cancelled",
                        "submitObserved": False,
                        "autoResendAllowed": False,
                    })
                if isinstance(cur_prep.get("inFlightAttempt"), dict):
                    _, need_launch_watcher_crashed, watcher_snapshot_crashed = _converge_crashed_inflight_locked(
                        prep_dir, cur_prep, source="send_message_crash_guard",
                    )
                    cur_after = load_task(matched_prepared_tid)
                    wait_response_payload = {
                        "to": f"{target_agent}:{target_session}",
                        "from": f"{actual_caller_agent}:{actual_caller_session}",
                        "task": matched_prepared_tid,
                        "resolvedMode": resolved_mode,
                        "routePolicy": target_policy,
                        "deduplicated": True,
                        "status": cur_after.get("status"),
                        "deliveryState": cur_after.get("deliveryState"),
                        "recoveryState": cur_after.get("recoveryState"),
                        "receiptVerified": bool(cur_after.get("receiptVerified", False)),
                        "receiptAnchor": cur_after.get("receiptAnchor") or cur_after.get("dispatchReceiptAnchor"),
                        "receiptDetail": cur_after.get("receiptDetail", ""),
                        "submitObserved": bool(cur_after.get("submitObserved", False)),
                        "autoResendAllowed": False,
                        **adapters.readback_failure_fields(cur_after),
                    }
                elif (
                    cur_prep.get("deliveryState") in ("submitted_unconfirmed", "unsubmitted_residue")
                    or cur_prep.get("recoveryState") in ("unconfirmed_readonly", "unsubmitted_residue_readonly")
                    or cur_prep.get("dispatchUnconfirmedReadonly") is True
                    # 旧派单可能只有状态、没有 inFlightAttempt。不能据此推断尚未发起写入。
                    or (not cur_prep.get("dispatchDelivery") and (
                        cur_prep.get("status") in ("sending", "unknown", "unsubmitted_residue", "submitted_unconfirmed")
                        or cur_prep.get("deliveryState") in ("sending", "unknown")
                    ))
                ):
                    residue = _is_unsubmitted_residue_receipt(cur_prep)
                    state = "unsubmitted_residue" if residue else "submitted_unconfirmed"
                    return _finish_send_response({
                        "to": f"{target_agent}:{target_session}",
                        "from": f"{actual_caller_agent}:{actual_caller_session}",
                        "task": matched_prepared_tid,
                        "resolvedMode": resolved_mode,
                        "routePolicy": target_policy,
                        "deduplicated": True,
                        "status": cur_prep.get("status"),
                        "deliveryState": state,
                        "recoveryState": "unsubmitted_residue_readonly" if residue else "unconfirmed_readonly",
                        "receiptVerified": False,
                        "receiptDetail": cur_prep.get("receiptDetail", state),
                        "submitObserved": bool(cur_prep.get("submitObserved", False)),
                        "autoResendAllowed": False,
                        **adapters.readback_failure_fields(cur_prep),
                    })
                elif cur_prep.get("status") == "waiting_target" or cur_prep.get("deliveryState") == "waiting_target":
                    wait_entered_id = matched_prepared_tid
                    wait_response_payload = {
                        "to": f"{target_agent}:{target_session}",
                        "from": f"{actual_caller_agent}:{actual_caller_session}",
                        "task": matched_prepared_tid,
                        "resolvedMode": resolved_mode,
                        "routePolicy": target_policy,
                        "deduplicated": True,
                        "waiting": True,
                        "status": "waiting_target",
                        "deliveryState": "waiting_target",
                        "recoveryState": cur_prep.get("recoveryState") or "waiting_session_match",
                        "waitReason": cur_prep.get("waitReason") or "",
                        "waitStartedAt": cur_prep.get("waitStartedAt"),
                        "waitDeadlineAt": cur_prep.get("waitDeadlineAt"),
                        "waitTimeoutSeconds": cur_prep.get("waitTimeoutSeconds"),
                        "waitAttempts": cur_prep.get("waitAttempts", 0),
                        "lastWaitCheckAt": cur_prep.get("lastWaitCheckAt"),
                        "autoConfirmOnDelivery": True,
                        "receiptVerified": False,
                        "submitObserved": False,
                        "autoResendAllowed": True,
                    }
                else:
                    dd_cur = cur_prep.get("dispatchDelivery")
                    if _already_sent(dd_cur):
                        return _finish_send_response({
                            "to": f"{target_agent}:{target_session}",
                            "from": f"{actual_caller_agent}:{actual_caller_session}",
                            "task": matched_prepared_tid,
                            "resolvedMode": resolved_mode,
                            "routePolicy": target_policy,
                            "deduplicated": True,
                            "status": cur_prep.get("status"),
                            "deliveryState": dd_cur.get("deliveryState") or "delivered_verified",
                            "receiptVerified": bool(dd_cur.get("receiptVerified", False)),
                            "receiptAnchor": dd_cur.get("receiptAnchor"),
                            "submitObserved": dd_cur.get("submitObserved") is True,
                            "autoResendAllowed": False,
                        })

                if bound_dispatch:
                    if cur_prep.get("status") != "prepared" or not isinstance(cur_prep.get("baseline"), dict):
                        raise ValueError("bound_dispatch_unverified")
                    desc["_boundBaseline"] = cur_prep["baseline"]

            if wait_response_payload is None:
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
                    prep_hooks = _make_delivery_attempt_hooks(
                        record_id=matched_prepared_tid,
                        tdir=prep_dir,
                        is_prepared=True,
                        deadline_override=initial_wait_deadline,
                    )
                    # 首跳收敛写盘与 wake_caller 处于同一 deliver_attempt_lock 内，
                    # 确保 cancel_task 在排空锁后立刻读到精确收敛终态（cancelled / delivered_verified / unsubmitted_residue）。
                    with _deliver_attempt_lock(prep_dir):
                        with adapters.delivery_attempt_hooks(**prep_hooks):
                            receipt = adapters.wake_caller(desc, clean_text)

                        with locked(prep_dir):
                            trec_post = load_task(matched_prepared_tid)
                            had_inflight_post = "inFlightAttempt" in trec_post
                            mid_cancel_prep = bool(
                                trec_post.get("status") == "cancelled"
                                or trec_post.get("event") == "cancelled"
                                or trec_post.get("cancelRequestedAt") is not None
                                or trec_post.get("cancelRequestedDuringInFlight") is True
                                or _cancel_flag_exists(prep_dir)
                            )
                            r_det_prep = str(receipt.get("receiptDetail") or receipt.get("detail") or "")
                            is_pre_write_prep = (
                                receipt.get("submitObserved") is not True
                                and not receipt.get("receiptBaseline")
                                and receipt.get("deliveryState") in {"deferred", "cancelled"}
                            )
                            if mid_cancel_prep or (is_pre_write_prep and r_det_prep in {"preflight_cancelled", "cancelled_before_write"}):
                                trec_post.pop("inFlightAttempt", None)
                                if receipt.get("receiptVerified") is True and receipt.get("deliveryState") == "delivered_verified":
                                    ch = str(receipt.get("wakeChannel") or "")
                                    trec_post["dispatchDelivery"] = {
                                        "via": ch,
                                        "receiptId": str(receipt.get("receiptId") or send_id),
                                        "submitObserved": True,
                                        "receiptVerified": True,
                                        "deliveryState": "delivered_verified",
                                        "receiptAnchor": receipt.get("receiptAnchor"),
                                        "receiptMatchMode": receipt.get("receiptMatchMode"),
                                        "expectedSha256": receipt.get("expectedSha256"),
                                        "composerChannel": ch.startswith("app"),
                                        "at": int(time.time()),
                                        **_dispatch_evidence(ch, receipt),
                                    }
                                    save_task(
                                        trec_post,
                                        "woken",
                                        deliveryState="delivered_verified",
                                        deliveryPhase="settled",
                                        recoveryState="cancelled_after_delivery",
                                        cancelDisposition="delivered_before_cancel_settled",
                                        receiptVerified=True,
                                        submitObserved=True,
                                        receiptDetail=str(receipt.get("receiptDetail") or "authoritative_session_event_verified"),
                                        receiptAnchor=receipt.get("receiptAnchor"),
                                        receiptMatchMode=receipt.get("receiptMatchMode"),
                                        wakeChannel=ch,
                                        autoConfirmed=False,
                                        autoResendAllowed=False,
                                    )
                                    _update_wait_conv_receipts(
                                        trec_post,
                                        {"conversationId": resolved_conv_id, "messageId": msg_entry["messageId"]} if msg_entry else None,
                                        {"taskId": matched_prepared_tid, "status": "woken", **receipt, "autoResendAllowed": False},
                                    )
                                    wait_response_payload = {
                                        "to": f"{target_agent}:{target_session}",
                                        "from": f"{actual_caller_agent}:{actual_caller_session}",
                                        "task": matched_prepared_tid,
                                        "resolvedMode": resolved_mode,
                                        "routePolicy": target_policy,
                                        **receipt,
                                        "recoveryState": "cancelled_after_delivery",
                                        "cancelDisposition": "delivered_before_cancel_settled",
                                        "autoResendAllowed": False,
                                    }
                                elif (
                                    receipt.get("deliveryState") in {"submitted_unconfirmed", "unsubmitted_residue"}
                                    or receipt.get("submitObserved") is True
                                    or receipt.get("receiptBaseline")
                                ):
                                    is_res_post = _is_unsubmitted_residue_receipt(receipt)
                                    unconf_st = "unsubmitted_residue" if is_res_post else str(receipt.get("status") or "unknown")
                                    unconf_det = str(receipt.get("receiptDetail") or receipt.get("detail") or receipt.get("issue") or ("unsubmitted_residue" if is_res_post else "submitted_unconfirmed"))
                                    save_task(
                                        trec_post,
                                        unconf_st,
                                        deliveryState="unsubmitted_residue" if is_res_post else "submitted_unconfirmed",
                                        deliveryPhase="unconfirmed",
                                        recoveryState="unsubmitted_residue_readonly" if is_res_post else "unconfirmed_readonly",
                                        failureCategory="unsubmitted_residue_readonly" if is_res_post else "submitted_unconfirmed_readonly",
                                        residueObserved=is_res_post,
                                        cancelDisposition="unsubmitted_residue_readonly" if is_res_post else "submitted_unconfirmed_readonly",
                                        dispatchUnconfirmedReadonly=True,
                                        lastInFlightClaimId=send_id,
                                        receiptVerified=False,
                                        submitObserved=False if is_res_post else bool(receipt.get("submitObserved", False)),
                                        receiptDetail=unconf_det,
                                        receiptBaseline=receipt.get("receiptBaseline") or trec_post.get("receiptBaseline"),
                                        expectedSha256=receipt.get("expectedSha256") or protocol.digest(clean_text),
                                        wakeChannel=str(receipt.get("wakeChannel") or ""),
                                        autoResendAllowed=False,
                                        **_extract_switch_audit(receipt),
                                        **adapters.readback_failure_fields(receipt),
                                    )
                                    _update_wait_conv_receipts(
                                        trec_post,
                                        {"conversationId": resolved_conv_id, "messageId": msg_entry["messageId"]} if msg_entry else None,
                                        {"taskId": matched_prepared_tid, "status": unconf_st, **receipt, "autoResendAllowed": False},
                                    )
                                    wait_response_payload = {
                                        "to": f"{target_agent}:{target_session}",
                                        "from": f"{actual_caller_agent}:{actual_caller_session}",
                                        "task": matched_prepared_tid,
                                        "resolvedMode": resolved_mode,
                                        "routePolicy": target_policy,
                                        **receipt,
                                        "status": unconf_st,
                                        "deliveryState": "unsubmitted_residue" if is_res_post else "submitted_unconfirmed",
                                        "recoveryState": "unsubmitted_residue_readonly" if is_res_post else "unconfirmed_readonly",
                                        "cancelDisposition": "unsubmitted_residue_readonly" if is_res_post else "submitted_unconfirmed_readonly",
                                        "autoResendAllowed": False,
                                    }
                                else:
                                    now_c = round(time.time(), 3)
                                    trec_post.pop("receiptBaseline", None)
                                    trec_post.pop("sendAttemptedAt", None)
                                    save_task(
                                        trec_post,
                                        "cancelled",
                                        event="cancelled",
                                        deliveryState="cancelled",
                                        deliveryPhase="deferred_pre_send",
                                        recoveryState="cancelled",
                                        cancelDisposition="cancelled_pre_write",
                                        waitEndedAt=now_c,
                                        waitEndedReason="cancelled",
                                        receiptVerified=False,
                                        submitObserved=False,
                                        receiptDetail="task_cancelled",
                                        autoResendAllowed=False,
                                    )
                                    _update_wait_conv_receipts(
                                        trec_post,
                                        {"conversationId": resolved_conv_id, "messageId": msg_entry["messageId"]} if msg_entry else None,
                                        {
                                            "taskId": matched_prepared_tid,
                                            "status": "cancelled",
                                            "deliveryState": "cancelled",
                                            "receiptVerified": False,
                                            "receiptDetail": "task_cancelled",
                                            "autoResendAllowed": False,
                                        },
                                    )
                                    wait_response_payload = {
                                        "to": f"{target_agent}:{target_session}",
                                        "from": f"{actual_caller_agent}:{actual_caller_session}",
                                        "task": matched_prepared_tid,
                                        "resolvedMode": resolved_mode,
                                        "routePolicy": target_policy,
                                        "status": "cancelled",
                                        "deliveryState": "cancelled",
                                        "recoveryState": "cancelled",
                                        "cancelDisposition": "cancelled_pre_write",
                                        "receiptVerified": False,
                                        "receiptDetail": "task_cancelled",
                                        "submitObserved": False,
                                        "autoResendAllowed": False,
                                    }
                            elif (
                                initial_wait_deadline is not None
                                and is_pre_write_prep
                                and _preflight_timed_out(receipt, r_det_prep)
                            ):
                                trec_post.pop("inFlightAttempt", None)
                                now_to = round(time.time(), 3)
                                to_status = str(receipt.get("status") or ("deferred_no_flash" if no_flash else "not_queued"))
                                trec_post.pop("receiptBaseline", None)
                                trec_post.pop("sendAttemptedAt", None)
                                save_task(
                                    trec_post,
                                    to_status,
                                    deliveryState="deferred",
                                    deliveryPhase="deferred_pre_send",
                                    recoveryState="wait_timeout",
                                    waitStartedAt=round(send_start_wall, 3),
                                    waitDeadlineAt=initial_wait_deadline,
                                    waitTimeoutSeconds=round(wait_timeout_sec, 3),
                                    waitEndedAt=now_to,
                                    waitEndedReason="wait_timeout:preflight_timeout",
                                    receiptVerified=False,
                                    submitObserved=False,
                                    receiptDetail="preflight_timeout",
                                    detail="preflight_timeout",
                                    autoResendAllowed=False,
                                )
                                _update_wait_conv_receipts(
                                    trec_post,
                                    {"conversationId": resolved_conv_id, "messageId": msg_entry["messageId"]} if msg_entry else None,
                                    {
                                        "taskId": matched_prepared_tid,
                                        "status": to_status,
                                        "deliveryState": "deferred",
                                        "receiptVerified": False,
                                        "receiptDetail": "preflight_timeout",
                                        "autoResendAllowed": False,
                                    },
                                )
                                wait_response_payload = {
                                    "to": f"{target_agent}:{target_session}",
                                    "from": f"{actual_caller_agent}:{actual_caller_session}",
                                    "task": matched_prepared_tid,
                                    "resolvedMode": resolved_mode,
                                    "routePolicy": target_policy,
                                    **receipt,
                                    "status": to_status,
                                    "deliveryState": "deferred",
                                    "recoveryState": "wait_timeout",
                                    "waitStartedAt": round(send_start_wall, 3),
                                    "waitDeadlineAt": initial_wait_deadline,
                                    "waitTimeoutSeconds": round(wait_timeout_sec, 3),
                                    "waitEndedAt": now_to,
                                    "waitEndedReason": "wait_timeout:preflight_timeout",
                                    "waiting": False,
                                    "receiptVerified": False,
                                    "submitObserved": False,
                                    "receiptDetail": "preflight_timeout",
                                    "detail": "preflight_timeout",
                                    "autoResendAllowed": False,
                                }
                            else:
                                bound_record = (
                                    adapters.OpenCodeTargetAdapter.delivery_record(
                                        receipt, send_id, protocol.digest(clean_text)
                                    ) if bound_dispatch else {}
                                )
                                can_atomic_dispatch = bool(
                                    trec_post.get("status") == "prepared"
                                    and trec_post.get("targetAgent") == target_agent
                                    and trec_post.get("targetSession") == target_session
                                    and trec_post.get("sha256") == protocol.digest(clean_text)
                                    and (
                                        receipt.get("receiptVerified") is True
                                        or receipt.get("deliveryState") == "delivered_verified"
                                        or (
                                            receipt.get("deliveryState") == "queued"
                                            and receipt.get("submitObserved") is True
                                        )
                                        or (
                                            receipt.get("submitObserved") is True
                                            and receipt.get("deliveryState") not in {"submitted_unconfirmed", "unsubmitted_residue"}
                                            and not (receipt.get("receiptBaseline") and not receipt.get("receiptVerified"))
                                        )
                                    )
                                )
                                if bound_record and trec_post.get("status") == "prepared":
                                    trec_post.pop("inFlightAttempt", None)
                                    trec_post["dispatchDelivery"] = dict(bound_record, at=int(time.time()))
                                    save_task(trec_post, "prepared")
                                elif can_atomic_dispatch:
                                    # 与移除 inFlightAttempt 在同一原子写盘内落盘 dispatchDelivery，消除实收后落盘间隙丢凭据窗口
                                    trec_post.pop("inFlightAttempt", None)
                                    trec_post["dispatchDelivery"] = _build_prepared_dispatch_delivery(
                                        receipt, send_id, clean_text,
                                    )
                                    save_task(trec_post, "prepared")
                                elif trec_post.get("status") == "prepared" and (
                                    receipt.get("deliveryState") in {"submitted_unconfirmed", "unsubmitted_residue"}
                                    or (receipt.get("receiptBaseline") and not receipt.get("receiptVerified"))
                                ):
                                    trec_post.pop("inFlightAttempt", None)
                                    is_res_p2 = _is_unsubmitted_residue_receipt(receipt)
                                    extra_p2: dict[str, Any] = {}
                                    if receipt.get("submitProofFile"):
                                        extra_p2["submitProofFile"] = receipt["submitProofFile"]
                                    if receipt.get("lastInFlightAttemptId"):
                                        extra_p2["lastInFlightAttemptId"] = receipt["lastInFlightAttemptId"]
                                    if receipt.get("fallbackNotificationId"):
                                        extra_p2["fallbackNotificationId"] = receipt["fallbackNotificationId"]
                                    save_task(
                                        trec_post,
                                        "unsubmitted_residue" if is_res_p2 else str(receipt.get("status") or "unknown"),
                                        deliveryState="unsubmitted_residue" if is_res_p2 else "submitted_unconfirmed",
                                        deliveryPhase="unconfirmed",
                                        recoveryState="unsubmitted_residue_readonly" if is_res_p2 else "unconfirmed_readonly",
                                        failureCategory="unsubmitted_residue_readonly" if is_res_p2 else "submitted_unconfirmed_readonly",
                                        residueObserved=is_res_p2,
                                        dispatchUnconfirmedReadonly=True,
                                        lastInFlightClaimId=send_id,
                                        receiptVerified=False,
                                        submitObserved=False if is_res_p2 else bool(receipt.get("submitObserved", False)),
                                        receiptDetail=str(receipt.get("receiptDetail") or receipt.get("detail") or ("unsubmitted_residue" if is_res_p2 else "submitted_unconfirmed")),
                                        receiptBaseline=receipt.get("receiptBaseline") or trec_post.get("receiptBaseline"),
                                        expectedSha256=receipt.get("expectedSha256") or protocol.digest(clean_text),
                                        wakeChannel=str(receipt.get("wakeChannel") or ""),
                                        autoResendAllowed=False,
                                        **extra_p2,
                                        **_extract_switch_audit(receipt),
                                        **adapters.readback_failure_fields(receipt),
                                    )
                                    _update_wait_conv_receipts(
                                        trec_post, None, {"taskId": matched_prepared_tid, **receipt},
                                    )
                                elif had_inflight_post:
                                    if is_pre_write_prep:
                                        trec_post.pop("inFlightAttempt", None)
                                        trec_post.pop("receiptBaseline", None)
                                        trec_post.pop("sendAttemptedAt", None)
                                        trec_post["deliveryPhase"] = "deferred_pre_send"
                                        save_task(trec_post, trec_post["status"])
                                    elif receipt.get("submitObserved") is not True and not receipt.get("receiptBaseline"):
                                        trec_post.pop("inFlightAttempt", None)
                                        save_task(trec_post, trec_post["status"])

                if wait_response_payload is None:
                    wait_hit = _first_wait_reason(receipt)
                    if wait_hit is not None:
                        wait_reason, rec_state = wait_hit
                        now_f = round(time.time(), 3)
                        wait_started = round(send_start_wall, 3)
                        wait_deadline = initial_wait_deadline
                        wait_tok = uuid.uuid4().hex
                        pending_payload: dict[str, Any] = {
                            "recordId": matched_prepared_tid,
                            "sendId": send_id,
                            "isPreparedTask": True,
                            "text": clean_text,
                            "textSha256": protocol.digest(clean_text),
                            "callerAgent": actual_caller_agent,
                            "callerSession": actual_caller_session,
                            "targetAgent": target_agent,
                            "targetSession": target_session,
                            "mode": mode,
                            "requestedApp": app_name,
                            "initialEffectiveApp": eff_target_app,
                            "window": window_title or "",
                            "pane": pane_id or "",
                            "tab": tab_id or "",
                            "tty": tty_name or "",
                            "minIdleSeconds": eff_min_idle,
                            "idleTimeoutSeconds": eff_idle_timeout,
                            "noFlash": bool(no_flash),
                            "launchIfClosed": bool(launch_if_closed),
                            "launchAppPath": launch_app_path,
                            "launchArgs": list(launch_args) if launch_args else None,
                            "strictAtomic": bool(strict_atomic),
                            "conversationId": resolved_conv_id,
                            "messageId": msg_entry["messageId"] if msg_entry is not None else None,
                            "replyToMessageId": resolved_reply_to,
                            "idempotencyKey": idempotency_key,
                            "autoConfirm": True,
                            "waitToken": wait_tok,
                        }
                        with locked(prep_dir):
                            trec = load_task(matched_prepared_tid)
                            if (
                                trec.get("status") == "cancelled"
                                or trec.get("event") == "cancelled"
                                or trec.get("cancelRequestedAt") is not None
                                or _cancel_flag_exists(prep_dir)
                            ):
                                return _finish_send_response({
                                    "to": f"{target_agent}:{target_session}",
                                    "from": f"{actual_caller_agent}:{actual_caller_session}",
                                    "task": matched_prepared_tid,
                                    "resolvedMode": resolved_mode,
                                    "routePolicy": target_policy,
                                    "status": "cancelled",
                                    "deliveryState": "cancelled",
                                    "recoveryState": "cancelled",
                                    "receiptVerified": False,
                                    "receiptDetail": "task_cancelled",
                                    "submitObserved": False,
                                    "autoResendAllowed": False,
                                })
                            _write_pending_delivery(prep_dir, pending_payload)
                            extra_fb = {"fallbackNotificationId": receipt["fallbackNotificationId"]} if receipt.get("fallbackNotificationId") else {}
                            save_task(
                                trec,
                                "waiting_target",
                                deliveryState="waiting_target",
                                recoveryState=rec_state,
                                waitReason=wait_reason,
                                waitStartedAt=wait_started,
                                waitDeadlineAt=wait_deadline,
                                waitTimeoutSeconds=round(wait_timeout_sec, 3),
                                waitAttempts=1,
                                lastWaitCheckAt=now_f,
                                waitToken=wait_tok,
                                origDeferredStatus=str(receipt.get("status") or "deferred_window_mismatch"),
                                detail=wait_reason,
                                receiptDetail=wait_reason,
                                receiptVerified=False,
                                submitObserved=False,
                                autoResendAllowed=True,
                                autoConfirmOnDelivery=True,
                                **extra_fb,
                            )
                            _update_wait_conv_receipts(
                                trec,
                                pending_payload,
                                {
                                    "taskId": matched_prepared_tid,
                                    "status": "waiting_target",
                                    "deliveryState": "waiting_target",
                                    "receiptVerified": False,
                                    "receiptDetail": wait_reason,
                                    "wakeChannel": receipt.get("wakeChannel", "app"),
                                    "autoResendAllowed": True,
                                },
                            )
                        wait_entered_id = matched_prepared_tid
                        wait_response_payload = _enter_waiting_target_response(
                            record_id=matched_prepared_tid,
                            target_agent=target_agent,
                            target_session=target_session,
                            actual_caller_agent=actual_caller_agent,
                            actual_caller_session=actual_caller_session,
                            resolved_mode=resolved_mode,
                            target_policy=target_policy,
                            receipt=receipt,
                            wait_reason=wait_reason,
                            recovery_state=rec_state,
                            wait_started=wait_started,
                            wait_deadline=wait_deadline,
                            wait_timeout_sec=round(wait_timeout_sec, 3),
                            wait_attempts=1,
                            is_prepared=True,
                            worker_backend="pending",
                            resolved_conv_id=resolved_conv_id,
                            msg_entry=msg_entry,
                            resolved_reply_to=resolved_reply_to,
                        )
        # 释放 deliver_wait_lock 后再拉起后台等待或 watcher 进程，避免父进程占锁导致子进程退出
        if need_launch_watcher_crashed and watcher_snapshot_crashed is not None:
            try:
                launch_watcher(watcher_snapshot_crashed)
            except Exception:
                pass
        if wait_entered_id is not None and wait_response_payload is not None:
            backend = _launch_deliver_wait(wait_entered_id)
            wait_response_payload["waitWorkerBackend"] = backend
            return _finish_send_response(wait_response_payload)
        if wait_response_payload is not None:
            return _finish_send_response(wait_response_payload)
    else:
        if not target_policy["allowed"]:
            receipt = {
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
            m_mk_send = re.match(r"^\[synapse:([a-f0-9]{32})\]", clean_text)
            is_marker_existing = bool(m_mk_send and os.path.isfile(dispatches_root() / m_mk_send.group(1) / "task.json"))
            if not is_marker_existing:
                root_s = dispatches_root()
                home_root().mkdir(mode=0o700, parents=True, exist_ok=True)
                root_s.mkdir(mode=0o700, parents=True, exist_ok=True)
                _private_dir(root_s)
                sdir_init = root_s / send_id
                sdir_init.mkdir(mode=0o700, exist_ok=True)
                os.chmod(sdir_init, 0o700)
                desc["_recordId"] = send_id
                desc["cancelFlagPath"] = str(_cancel_flag_path(sdir_init))
                send_hooks = _make_delivery_attempt_hooks(
                    record_id=send_id,
                    tdir=sdir_init,
                    is_prepared=False,
                    init_send_factory=lambda: _build_initial_send_record(
                        desc,
                        clean_text,
                        caller_agent=actual_caller_agent,
                        caller_session=actual_caller_session,
                        title=title,
                    ),
                    deadline_override=initial_wait_deadline,
                )
                with _deliver_attempt_lock(sdir_init):
                    with adapters.delivery_attempt_hooks(**send_hooks):
                        receipt = adapters.wake_caller(desc, clean_text)
                    r_det_s = str(receipt.get("receiptDetail") or receipt.get("detail") or "")
                    is_pre_write_s = (
                        receipt.get("submitObserved") is not True
                        and not receipt.get("receiptBaseline")
                        and receipt.get("deliveryState") in {"deferred", "cancelled"}
                    )
                    if os.path.isfile(sdir_init / "task.json"):
                        with locked(sdir_init):
                            srec_chk = _load_wait_record(send_id)
                            srec_chk.update(adapters.readback_failure_fields(receipt))
                            had_inf_s = "inFlightAttempt" in srec_chk
                            srec_chk.pop("inFlightAttempt", None)
                            mid_can_send = bool(
                                srec_chk.get("status") == "cancelled"
                                or srec_chk.get("event") == "cancelled"
                                or srec_chk.get("cancelRequestedAt") is not None
                                or srec_chk.get("cancelRequestedDuringInFlight") is True
                                or _cancel_flag_exists(sdir_init)
                            )
                            if mid_can_send or (is_pre_write_s and r_det_s in {"preflight_cancelled", "cancelled_before_write"}):
                                if receipt.get("receiptVerified") is True and receipt.get("deliveryState") == "delivered_verified":
                                    receipt["recoveryState"] = "cancelled_after_delivery"
                                    receipt["cancelDisposition"] = "delivered_before_cancel_settled"
                                    receipt["autoResendAllowed"] = False
                                    _save_wait_record(
                                        srec_chk,
                                        "woken",
                                        deliveryState="delivered_verified",
                                        deliveryPhase="settled",
                                        recoveryState="cancelled_after_delivery",
                                        cancelDisposition="delivered_before_cancel_settled",
                                        receiptVerified=True,
                                        submitObserved=True,
                                        receiptDetail=str(receipt.get("receiptDetail") or "authoritative_session_event_verified"),
                                        receiptAnchor=receipt.get("receiptAnchor"),
                                        receiptMatchMode=receipt.get("receiptMatchMode"),
                                        expectedSha256=receipt.get("expectedSha256") or protocol.digest(clean_text),
                                        receiptBaseline=receipt.get("receiptBaseline") or srec_chk.get("receiptBaseline"),
                                        wakeChannel=str(receipt.get("wakeChannel") or ""),
                                        autoResendAllowed=False,
                                    )
                                elif (
                                    receipt.get("deliveryState") in {"submitted_unconfirmed", "unsubmitted_residue"}
                                    or receipt.get("submitObserved") is True
                                    or receipt.get("receiptBaseline")
                                ):
                                    is_res_s = _is_unsubmitted_residue_receipt(receipt)
                                    u_st_s = "unsubmitted_residue" if is_res_s else str(receipt.get("status") or "unknown")
                                    u_det_s = str(receipt.get("receiptDetail") or receipt.get("detail") or receipt.get("issue") or ("unsubmitted_residue" if is_res_s else "submitted_unconfirmed"))
                                    receipt["status"] = u_st_s
                                    receipt["deliveryState"] = "unsubmitted_residue" if is_res_s else "submitted_unconfirmed"
                                    receipt["recoveryState"] = "unsubmitted_residue_readonly" if is_res_s else "unconfirmed_readonly"
                                    receipt["cancelDisposition"] = "unsubmitted_residue_readonly" if is_res_s else "submitted_unconfirmed_readonly"
                                    receipt["autoResendAllowed"] = False
                                    if is_res_s:
                                        receipt["failureCategory"] = "unsubmitted_residue_readonly"
                                        receipt["residueObserved"] = True
                                        receipt["submitObserved"] = False
                                    _save_wait_record(
                                        srec_chk,
                                        u_st_s,
                                        deliveryState=receipt["deliveryState"],
                                        deliveryPhase="unconfirmed",
                                        recoveryState=receipt["recoveryState"],
                                        failureCategory="unsubmitted_residue_readonly" if is_res_s else "submitted_unconfirmed_readonly",
                                        residueObserved=is_res_s,
                                        cancelDisposition=receipt["cancelDisposition"],
                                        receiptVerified=False,
                                        submitObserved=False if is_res_s else bool(receipt.get("submitObserved", False)),
                                        receiptDetail=u_det_s,
                                        receiptBaseline=receipt.get("receiptBaseline") or srec_chk.get("receiptBaseline"),
                                        expectedSha256=receipt.get("expectedSha256") or protocol.digest(clean_text),
                                        wakeChannel=str(receipt.get("wakeChannel") or ""),
                                        autoResendAllowed=False,
                                    )
                                else:
                                    now_cs = round(time.time(), 3)
                                    srec_chk.pop("receiptBaseline", None)
                                    srec_chk.pop("sendAttemptedAt", None)
                                    receipt = {
                                        "status": "cancelled",
                                        "wakeChannel": receipt.get("wakeChannel", "app"),
                                        "deliveryState": "cancelled",
                                        "recoveryState": "cancelled",
                                        "cancelDisposition": "cancelled_pre_write",
                                        "receiptVerified": False,
                                        "receiptDetail": "task_cancelled",
                                        "receiptAnchor": None,
                                        "submitObserved": False,
                                        "autoResendAllowed": False,
                                        "routePolicy": target_policy,
                                    }
                                    _save_wait_record(
                                        srec_chk,
                                        "cancelled",
                                        event="cancelled",
                                        deliveryState="cancelled",
                                        deliveryPhase="deferred_pre_send",
                                        recoveryState="cancelled",
                                        cancelDisposition="cancelled_pre_write",
                                        waitEndedAt=now_cs,
                                        waitEndedReason="cancelled",
                                        receiptVerified=False,
                                        submitObserved=False,
                                        receiptDetail="task_cancelled",
                                        autoResendAllowed=False,
                                    )
                            elif (
                                initial_wait_deadline is not None
                                and is_pre_write_s
                                and _preflight_timed_out(receipt, r_det_s)
                            ):
                                now_ts = round(time.time(), 3)
                                to_st_s = str(receipt.get("status") or ("deferred_no_flash" if no_flash else "not_queued"))
                                srec_chk.pop("receiptBaseline", None)
                                srec_chk.pop("sendAttemptedAt", None)
                                receipt.update({
                                    "status": to_st_s,
                                    "deliveryState": "deferred",
                                    "recoveryState": "wait_timeout",
                                    "waitStartedAt": round(send_start_wall, 3),
                                    "waitDeadlineAt": initial_wait_deadline,
                                    "waitTimeoutSeconds": round(wait_timeout_sec, 3),
                                    "waitEndedAt": now_ts,
                                    "waitEndedReason": "wait_timeout:preflight_timeout",
                                    "receiptVerified": False,
                                    "submitObserved": False,
                                    "receiptDetail": "preflight_timeout",
                                    "detail": "preflight_timeout",
                                    "autoResendAllowed": False,
                                })
                                _save_wait_record(
                                    srec_chk,
                                    to_st_s,
                                    deliveryState="deferred",
                                    deliveryPhase="deferred_pre_send",
                                    recoveryState="wait_timeout",
                                    waitStartedAt=round(send_start_wall, 3),
                                    waitDeadlineAt=initial_wait_deadline,
                                    waitTimeoutSeconds=round(wait_timeout_sec, 3),
                                    waitEndedAt=now_ts,
                                    waitEndedReason="wait_timeout:preflight_timeout",
                                    receiptVerified=False,
                                    submitObserved=False,
                                    receiptDetail="preflight_timeout",
                                    detail="preflight_timeout",
                                    autoResendAllowed=False,
                                )
                            elif had_inf_s or is_pre_write_s:
                                if is_pre_write_s:
                                    srec_chk.pop("receiptBaseline", None)
                                    srec_chk.pop("sendAttemptedAt", None)
                                    srec_chk["deliveryPhase"] = "deferred_pre_send"
                                _save_wait_record(
                                    srec_chk,
                                    str(receipt.get("status") or srec_chk["status"]),
                                    deliveryState=receipt.get("deliveryState", srec_chk.get("deliveryState")),
                                    receiptDetail=receipt.get("receiptDetail", srec_chk.get("receiptDetail")),
                                    autoResendAllowed=bool(receipt.get("autoResendAllowed", False)),
                                )
                    elif (
                        initial_wait_deadline is not None
                        and is_pre_write_s
                        and _preflight_timed_out(receipt, r_det_s)
                    ):
                        now_ts = round(time.time(), 3)
                        to_st_s = str(receipt.get("status") or ("deferred_no_flash" if no_flash else "not_queued"))
                        receipt.update({
                            "status": to_st_s,
                            "deliveryState": "deferred",
                            "recoveryState": "wait_timeout",
                            "waitStartedAt": round(send_start_wall, 3),
                            "waitDeadlineAt": initial_wait_deadline,
                            "waitTimeoutSeconds": round(wait_timeout_sec, 3),
                            "waitEndedAt": now_ts,
                            "waitEndedReason": "wait_timeout:preflight_timeout",
                            "receiptVerified": False,
                            "submitObserved": False,
                            "receiptDetail": "preflight_timeout",
                            "detail": "preflight_timeout",
                            "autoResendAllowed": False,
                        })
            else:
                receipt = adapters.wake_caller(desc, clean_text)

        wait_hit = _first_wait_reason(receipt)
        if wait_hit is not None:
            wait_reason, rec_state = wait_hit
            now_f = round(time.time(), 3)
            wait_started = round(send_start_wall, 3)
            wait_deadline = initial_wait_deadline
            wait_tok = uuid.uuid4().hex
            _record_send_message(desc, clean_text, receipt, allowed, caller_spec=f"{actual_caller_agent}:{actual_caller_session}", title=title)
            sdir = _wait_record_folder(send_id)
            pending_payload = {
                "recordId": send_id,
                "sendId": send_id,
                "isPreparedTask": False,
                "text": clean_text,
                "textSha256": protocol.digest(clean_text),
                "callerAgent": actual_caller_agent,
                "callerSession": actual_caller_session,
                "targetAgent": target_agent,
                "targetSession": target_session,
                "mode": mode,
                "requestedApp": app_name,
                "initialEffectiveApp": eff_target_app,
                "window": window_title or "",
                "pane": pane_id or "",
                "tab": tab_id or "",
                "tty": tty_name or "",
                "minIdleSeconds": eff_min_idle,
                "idleTimeoutSeconds": eff_idle_timeout,
                "noFlash": bool(no_flash),
                "launchIfClosed": bool(launch_if_closed),
                "launchAppPath": launch_app_path,
                "launchArgs": list(launch_args) if launch_args else None,
                "strictAtomic": bool(strict_atomic),
                "conversationId": resolved_conv_id,
                "messageId": msg_entry["messageId"] if msg_entry is not None else None,
                "replyToMessageId": resolved_reply_to,
                "idempotencyKey": idempotency_key,
                "autoConfirm": False,
                "waitToken": wait_tok,
            }
            with locked(sdir):
                srec = _load_wait_record(send_id)
                _write_pending_delivery(sdir, pending_payload)
                extra_fb = {"fallbackNotificationId": receipt["fallbackNotificationId"]} if receipt.get("fallbackNotificationId") else {}
                _save_wait_record(
                    srec,
                    "waiting_target",
                    deliveryState="waiting_target",
                    recoveryState=rec_state,
                    waitReason=wait_reason,
                    waitStartedAt=wait_started,
                    waitDeadlineAt=wait_deadline,
                    waitTimeoutSeconds=round(wait_timeout_sec, 3),
                    waitAttempts=1,
                    lastWaitCheckAt=now_f,
                    waitToken=wait_tok,
                    origDeferredStatus=str(receipt.get("status") or "deferred_window_mismatch"),
                    detail=wait_reason,
                    receiptDetail=wait_reason,
                    receiptVerified=False,
                    submitObserved=False,
                    autoResendAllowed=True,
                    **extra_fb,
                )
            if resolved_conv_id and msg_entry is not None:
                conv_mod.update_message_receipt(
                    resolved_conv_id,
                    msg_entry["messageId"],
                    {
                        "taskId": send_id,
                        "status": "waiting_target",
                        "deliveryState": "waiting_target",
                        "receiptVerified": False,
                        "receiptDetail": wait_reason,
                        "wakeChannel": receipt.get("wakeChannel", "app"),
                        "autoResendAllowed": True,
                    },
                )
            backend = _launch_deliver_wait(send_id)
            return _finish_send_response(_enter_waiting_target_response(
                record_id=send_id,
                target_agent=target_agent,
                target_session=target_session,
                actual_caller_agent=actual_caller_agent,
                actual_caller_session=actual_caller_session,
                resolved_mode=resolved_mode,
                target_policy=target_policy,
                receipt=receipt,
                wait_reason=wait_reason,
                recovery_state=rec_state,
                wait_started=wait_started,
                wait_deadline=wait_deadline,
                wait_timeout_sec=round(wait_timeout_sec, 3),
                wait_attempts=1,
                is_prepared=False,
                worker_backend=backend,
                resolved_conv_id=resolved_conv_id,
                msg_entry=msg_entry,
                resolved_reply_to=resolved_reply_to,
            ))

    _record_send_message(desc, clean_text, receipt, allowed, caller_spec=f"{actual_caller_agent}:{actual_caller_session}", title=title)
    _save_one_way_receipt(desc, clean_text, receipt)
    if not bound_dispatch:
        _maybe_record_prepared_dispatch_delivery(target_agent, target_session, clean_text, send_id, receipt)
    if resolved_conv_id and msg_entry is not None:
        conv_mod.update_message_receipt(
            resolved_conv_id,
            msg_entry["messageId"],
            {"taskId": matched_prepared_tid or send_id, **receipt},
        )
    out: dict[str, Any] = {
        "to": f"{target_agent}:{target_session}",
        "from": f"{actual_caller_agent}:{actual_caller_session}",
        "resolvedMode": resolved_mode,
        "routePolicy": target_policy,
        **receipt,
    }
    if matched_prepared_tid is not None:
        out["task"] = matched_prepared_tid
        out["taskId"] = matched_prepared_tid
    else:
        out["sendId"] = send_id
        out["taskId"] = send_id
        if receipt.get("recoveryState") in {"wait_timeout", "cancelled", "unsubmitted_residue_readonly"} or receipt.get("deliveryState") == "cancelled":
            out["task"] = send_id
    if resolved_conv_id:
        out["conversationId"] = resolved_conv_id
    if msg_entry is not None:
        out["messageId"] = msg_entry["messageId"]
    if resolved_reply_to:
        out["replyToMessageId"] = resolved_reply_to
    return _finish_send_response(out)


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
    wait_timeout: Optional[float] = None,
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
        wait_timeout=wait_timeout,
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
                    "receiptVerified": receipt.get("receiptVerified") is True,
                    "receiptAnchor": receipt.get("receiptAnchor"),
                    "receiptMatchMode": receipt.get("receiptMatchMode"),
                    "deliveryState": receipt.get("deliveryState"),
                    "expectedSha256": receipt.get("expectedSha256"),
                    "composerChannel": ch.startswith("app"),
                    "at": int(time.time()),
                    **_dispatch_evidence(ch, receipt),
                    **_extract_switch_audit(receipt),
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
        exp_sha = (
            str(receipt.get("expectedSha256") or "")
            if (not message and re.fullmatch(r"[0-9a-f]{64}", str(receipt.get("expectedSha256") or "")))
            else protocol.digest(receipt_mod.normalize_message_body(message))
        )
        saved = {
            "receiptId": key, "agent": desc["targetAgent"], "session": desc["targetSession"],
            "receiptBaseline": receipt["receiptBaseline"], "status": receipt["status"],
            "expectedSha256": exp_sha,
            "submitObserved": bool(receipt.get("submitObserved", False)),
            "wakeChannel": str(receipt.get("wakeChannel") or ""),
            **adapters.readback_failure_fields(receipt),
        }
        if desc.get("notifyFromAgent") and desc.get("notifyFromSession"):
            saved["callerAgent"] = str(desc["notifyFromAgent"])
            saved["callerSession"] = str(desc["notifyFromSession"])
        if receipt.get("queueId"):
            saved["queueId"] = receipt["queueId"]
        if desc.get("conversationId"):
            saved["conversationId"] = desc["conversationId"]
        if desc.get("messageId"):
            saved["messageId"] = desc["messageId"]
        if receipt.get("fallbackNotificationId"):
            saved["fallbackNotificationId"] = str(receipt["fallbackNotificationId"])
        if receipt.get("submitProofFile"):
            saved["submitProofFile"] = str(receipt["submitProofFile"])
        if receipt.get("lastInFlightAttemptId"):
            saved["lastInFlightAttemptId"] = str(receipt["lastInFlightAttemptId"])
        atomic_write(path / "receipt.json", json.dumps(saved).encode("utf-8"))
    except OSError:
        return
    receipt["receiptId"] = key


def _recheck_one_way(key: str, *, caller_check: Optional[tuple[str, str]] = None) -> dict[str, Any]:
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
        task_path = directory / "task.json"
        trec_pre: Optional[dict[str, Any]] = None
        if task_path.is_file():
            try:
                raw_t = json.loads(task_path.read_text(encoding="utf-8"))
                if isinstance(raw_t, dict) and raw_t.get("task") == key:
                    trec_pre = raw_t
            except Exception:
                trec_pre = None
        if caller_check is not None and trec_pre is not None:
            if (trec_pre.get("callerAgent"), trec_pre.get("callerSession")) != caller_check:
                raise PermissionError("wrong_owner")
        if trec_pre is not None and isinstance(trec_pre.get("inFlightAttempt"), dict):
            if _deliver_attempt_lock_active(directory):
                view_inf = public_view(trec_pre)
                view_inf["receiptId"] = key
                view_inf["inFlight"] = True
                return view_inf
            _converge_crashed_inflight_locked(directory, trec_pre, source="wake_retry_one_way_crash")
            cur_t = _load_wait_record(key)
            view_c = public_view(cur_t)
            view_c["receiptId"] = key
            return view_c
        if trec_pre is not None and trec_pre.get("status") == "cancelled" and trec_pre.get("deliveryState") == "cancelled" and not trec_pre.get("submitObserved"):
            view_can = public_view(trec_pre)
            view_can["receiptId"] = key
            view_can["receiptVerified"] = False
            view_can["autoResendAllowed"] = False
            return view_can
        path = directory / "receipt.json"
        if not path.is_file():
            if trec_pre is not None:
                view = public_view(trec_pre)
                view["receiptId"] = key
                view["receiptVerified"] = False
                if trec_pre.get("recoveryState") in {"wait_timeout", "wait_aborted", "cancelled", "route_blocked", "unconfirmed_readonly", "unsubmitted_residue_readonly"}:
                    view["autoResendAllowed"] = False
                return view
            raise ValueError("invalid_receipt")
        saved = json.loads(path.read_text(encoding="utf-8"))
        if caller_check is not None and trec_pre is None:
            if (saved.get("callerAgent"), saved.get("callerSession")) != caller_check:
                raise PermissionError("wrong_owner")
        if saved.get("receiptId") != key or not re.fullmatch("[0-9a-f]{64}", saved.get("expectedSha256", "")):
            raise ValueError("invalid_receipt")
        proof_file, proof_attempt = receipt_mod.codex_proof_binding(directory, trec_pre or {}, saved)
        is_codex_app = saved.get("agent") == "codex" and str(saved.get("wakeChannel") or "app").startswith("app")
        is_sidecar = adapters.AGY_SIDECAR in (saved.get("wakeChannel"), (trec_pre or {}).get("wakeChannel"))
        if is_sidecar and not agy_sidecar.verified_record_submission(directory, trec_pre or {}, saved=saved):
            saved["submitObserved"] = False
        if (is_codex_app or is_sidecar) and saved.get("submitObserved") is not True:
            saved["submitObserved"] = False
        if saved.get("submitObserved") is False and not is_sidecar:
            # 超时、写中止或答复丢失时，仅当存在本方原生原子落盘且校验通过的提交归属证明（attemptId + SHA-256 + 有效提交 detail）
            # 才升级 submitObserved=True 并进入只读权威实收核验；无本方提交证明绝不按裸同文认领外部事件。
            if saved.get("wakeChannel") == adapters.claude_peer.CHANNEL:
                proof_ok_ow = _peer_submit_proof(saved, saved.get("lastInFlightAttemptId"), saved["expectedSha256"])
                proof_obj_ow = {"submitDetail": "claude_peer_observed"}
            elif is_codex_app:
                proof_obj_ow = receipt_mod.verified_codex_submit_proof(
                    adapters, proof_file, proof_attempt, saved["expectedSha256"],
                )
                proof_ok_ow = proof_obj_ow is not None
            else:
                proof_ok_ow, proof_obj_ow = adapters.read_verified_native_submit_proof(
                    saved.get("submitProofFile") or (trec_pre or {}).get("submitProofFile"),
                    expected_attempt_id=saved.get("lastInFlightAttemptId") or (trec_pre or {}).get("lastInFlightAttemptId"),
                    expected_sha256=saved["expectedSha256"],
                )
            if proof_ok_ow and isinstance(proof_obj_ow, dict):
                saved["submitObserved"] = True
                p_det_ow = str(proof_obj_ow.get("submitDetail") or "")
                if p_det_ow in adapters._PROVEN_CLEARED_BG_DETAILS:
                    saved["wakeChannel"] = adapters._PROVEN_CLEARED_BG_DETAILS[p_det_ow]
                atomic_write(path, json.dumps(saved).encode("utf-8"))
        if saved.get("submitObserved") is False:
            # 超时、写中止或无驱动提交证据时，绝不按裸同文认领目标会话中可能来自外部的事件
            is_saved_residue = saved.get("status") == "unsubmitted_residue"
            result: dict[str, Any] = {
                "deliveryState": "unsubmitted_residue" if is_saved_residue else "submitted_unconfirmed",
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
                submit_proof_file=proof_file,
                attempt_id=proof_attempt,
            )
        # 只读复核返回首次失败现场，复核结果仍完全由原提交证明和会话记录决定。
        result.update(adapters.readback_failure_fields(saved) or adapters.readback_failure_fields(trec_pre or {}))
        new_status = "woken" if result.get("receiptVerified") else saved["status"]
        dismissed_ow: set[str] = set()
        attempted_ow: set[str] = set()
        if result.get("receiptVerified") is True:
            fb_id = saved.get("fallbackNotificationId")
            if isinstance(fb_id, str) and fb_id.startswith("synapse-fallback-") and not saved.get("fallbackNotificationDismissed"):
                attempted_ow.add(fb_id)
                if adapters.dismiss_macos_notification(fb_id):
                    saved["fallbackNotificationDismissed"] = True
                    saved["fallbackNotificationDismissedId"] = fb_id
                    saved.pop("fallbackNotificationId", None)
                    dismissed_ow.add(fb_id)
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
                if result.get("receiptVerified") is True:
                    t_fb = trec.get("fallbackNotificationId")
                    if isinstance(t_fb, str) and t_fb.startswith("synapse-fallback-"):
                        if t_fb in dismissed_ow or trec.get("fallbackNotificationDismissedId") == t_fb:
                            trec["fallbackNotificationDismissedId"] = t_fb
                            trec.pop("fallbackNotificationId", None)
                        elif t_fb not in attempted_ow:
                            attempted_ow.add(t_fb)
                            if adapters.dismiss_macos_notification(t_fb):
                                trec["fallbackNotificationDismissedId"] = t_fb
                                trec.pop("fallbackNotificationId", None)
                                dismissed_ow.add(t_fb)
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
    "preflight_cancelled",
    "preflight_timeout",
    "preflight_caller_gone",
    "preflight_lock_failed",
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
        if (
            f not in allowed
            and _strip_notify_failed_suffix(f) not in allowed
            and not _is_valid_cold_start_pre_send_code(f)
            and not f.startswith("wait_timeout:")
        ):
            return False
    return True


def _legacy_task_allows_resend(task: dict[str, Any]) -> bool:
    """严格白名单判断任务是否允许重新发送（不盲信旧 R4/旧长驻 MCP 写入的 autoResendAllowed=true，也不放行无 detail 的旧 R3 未知态）：
    仅当明确属于发送前可重试安全退避或已知发送前失败（如 focus_failed / missing_codex / 无夺焦冷启输入框暂未就绪）时才允许重新发送。"""
    if task.get("autoResendAllowed") is False or task.get("receiptBaseline") or task.get("receiptVerified"):
        return False
    # 旧版把未绑定的 ACP 写成可重试的 unknown_wake_mode。补登记不能给旧请求补发授权。
    if task.get("wakeChannel") == "acp" or _is_non_retryable_cold_start_record(task):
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
    if ((task.get("resolvedWakeMode") == "acp" or task.get("wakeChannel") == "opencode_cli")
            and task.get("autoResendAllowed") is False
            and task.get("deliveryState") in {"rejected", "binding_revoked", "conflict", "unavailable"}):
        # 复核不能把已知的绑定拒绝改写为提交状态不明。
        return public_view(task)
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
        if (task.get("callerAgent") == "codex" and task.get("submitObserved") is not True
                and str(task.get("wakeChannel") or "app").startswith("app")):
            task["submitObserved"] = False
        sidecar = task.get("wakeChannel") == adapters.AGY_SIDECAR
        if sidecar and not agy_sidecar.verified_record_submission(dispatches_root() / task["task"], task):
            task["submitObserved"] = False
        if task.get("submitObserved") is False and not sidecar:
            proof_ok_rw, proof_obj_rw = _resolve_native_submit_proof_for_record(
                task,
                expected_sha=protocol.digest(receipt_mod.normalize_message_body(task["lastWakeMessage"])),
            )
            if proof_ok_rw and isinstance(proof_obj_rw, dict):
                task["submitObserved"] = True
                p_det_rw = str(proof_obj_rw.get("submitDetail") or "")
                if p_det_rw in adapters._PROVEN_CLEARED_BG_DETAILS:
                    task["wakeChannel"] = adapters._PROVEN_CLEARED_BG_DETAILS[p_det_rw]
        if task.get("submitObserved") is False:
            is_task_residue = status == "unsubmitted_residue" or task.get("deliveryState") == "unsubmitted_residue"
            unproven = {
                "wakeIssue": "auto_resend_blocked_unknown_state",
                "deliveryState": "unsubmitted_residue" if is_task_residue else "submitted_unconfirmed",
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
        proof_file, proof_attempt = receipt_mod.codex_proof_binding(dispatches_root() / task["task"], task)
        result = receipt_mod.verify_session_receipt(
            task["callerAgent"], task["callerSession"], baseline, task["lastWakeMessage"],
            adapters, claim_id=task["task"], timeout=0, queued=task.get("deliveryState") == "queued",
            composer_channel=str(task.get("wakeChannel") or "").startswith("app"),
            submit_proof_file=proof_file,
            attempt_id=proof_attempt,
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


def wake_retry(key: str, *, caller_spec: Optional[str] = None) -> dict[str, Any]:
    """复核或重试均先校验组归属与原调用方权限，避免为旧混组认领实收或转为单人投递；对在途/崩溃任务严禁盲重发。"""
    caller_check = _resolve_caller_check(caller_spec)
    if re.fullmatch(r"send-[a-f0-9]{12}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", key):
        return _recheck_one_way(key, caller_check=caller_check)
    tdir = task_folder(key)
    need_launch_watcher = False
    watcher_snapshot: Optional[dict[str, Any]] = None
    with locked(tdir):
        task = load_task(key, caller_check=caller_check)
        # 派单方向（caller -> target）在途或崩溃未确认：绝不重发，仅只读收敛
        if isinstance(task.get("inFlightAttempt"), dict) and not task.get("lastWakeMessage"):
            if _deliver_attempt_lock_active(tdir):
                view_inf = public_view(task)
                view_inf["inFlight"] = True
                return view_inf
            _, need_launch_watcher, watcher_snapshot = _converge_crashed_inflight_locked(
                tdir, task, source="wake_retry_crash_converge",
            )
            res_out = public_view(load_task(key))
        elif (
            task.get("dispatchUnconfirmedReadonly") is True
            and not _has_valid_watch_binding(task)
            and not task.get("lastWakeMessage")
        ):
            _, need_launch_watcher, watcher_snapshot = _converge_crashed_inflight_locked(
                tdir, task, source="wake_retry_dispatch_readonly",
            )
            res_out = public_view(load_task(key))
        else:
            if _is_inline_claimed_task(task):
                raise ValueError("inline_task_no_wake_retry")
            status = task["status"]
            if status not in {
                "deferred_busy", "deferred_draft", "deferred_window_mismatch", "deferred_no_flash",
                "unsubmitted_residue", "not_queued", "unknown", "woken", "queued", "sending",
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
    if need_launch_watcher and watcher_snapshot is not None:
        try:
            launch_watcher(watcher_snapshot)
        except Exception as exc:
            with locked(tdir):
                cur = load_task(key)
                if cur.get("status") == "starting" and cur.get("archivedAt") is None:
                    save_task(cur, "launch_failed", issue=type(exc).__name__)
    return res_out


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
    # HTTP 无文件时间戳，只有完整的本轮终止事件才能产生终态。实际领取时仍要复核。
    if isinstance(adapter, adapters.OpenCodeTargetAdapter):
        return True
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
            receiptDetail=obs.interruption_reason or "user_interrupted",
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
        if obs.callback_sha256:
            rec["callbackSha256"] = obs.callback_sha256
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


def _maybe_recover_superseded_agy_error_locked(
    rec: dict[str, Any],
    *,
    allow_live_grace: bool = False,
    mutate: bool = True,
) -> Optional[dict[str, Any]]:
    """仅对已落盘 status=error 且拥有合法绑定的 AGY 任务做同锚点核验：
    - 未被同锚点后续进展推翻（superseded=False）时返回 None，保持原有 error；
    - 严禁推翻 cancelled / interrupted / done / archived 任务；
    - mutate=False 时纯只读返回核验结果，零写盘。
    """
    if rec.get("targetAgent") != "agy" or rec.get("mode") == "protocol":
        return None
    if rec.get("archivedAt") is not None:
        return None
    if rec.get("status") != "error" or rec.get("event") in {"cancelled", "interrupted", "stop"}:
        return None
    if not _has_valid_watch_binding(rec):
        return None
    settled_seq = rec.get("replySequence") if isinstance(rec.get("replySequence"), int) else None
    rc = adapters.recheck_agy_error_settlement(
        rec,
        settled_sequence=settled_seq,
        allow_live_grace=allow_live_grace,
    )
    if not rc.get("superseded"):
        return None
    if not mutate:
        return rc

    now = int(time.time())
    prev_err_seq = settled_seq
    prev_err_issue = rec.get("executionIssue") or rec.get("issue")
    rec.pop("executionIssue", None)
    rec.pop("issue", None)
    rec["recoveredFromErrorAt"] = now
    if prev_err_seq is not None:
        rec["recoveredFromErrorSequence"] = prev_err_seq
    if prev_err_issue:
        rec["recoveredFromErrorIssue"] = prev_err_issue

    if rc["state"] == "stop" and isinstance(rc.get("replyText"), str) and isinstance(rc.get("replySequence"), int):
        reply_text = rc["replyText"]
        reply_sha = rc["replySha256"]
        if not isinstance(reply_sha, str) or protocol.digest(reply_text) != reply_sha:
            return None
        if rc.get("callbackSha256"):
            rec["callbackSha256"] = rc["callbackSha256"]
        if _is_inline_claimed_task(rec) or rec.get("returnVia") == "inline":
            save_task(
                rec,
                "done",
                event="stop",
                replySequence=rc["replySequence"],
                replySha256=reply_sha,
                executionCompletedAt=now,
                deliveryPhase="ready_inline",
                deliveryState="inline_ready",
                inlineReady=True,
                inlineReadyAt=now,
                inlineReturned=False,
                receiptVerified=False,
                receiptDetail="inline_ready_recovered_from_transient_error",
                wakeChannel="inline_result",
                autoResendAllowed=False,
            )
        else:
            save_task(
                rec,
                "done",
                event="stop",
                replySequence=rc["replySequence"],
                replySha256=reply_sha,
                executionCompletedAt=now,
                deliveryPhase="settled",
                deliveryState="settled",
                receiptDetail="recovered_from_transient_error",
                autoResendAllowed=False,
            )
        return rc

    if rc["state"] == "working":
        rec.pop("replySequence", None)
        rec.pop("replySha256", None)
        rec.pop("executionCompletedAt", None)
        rec.pop("event", None)
        if _is_inline_claimed_task(rec) or rec.get("returnVia") == "inline":
            save_task(
                rec,
                "working",
                deliveryPhase="waiting_inline",
                deliveryState="waiting_inline",
                inlineReady=False,
                inlineReturned=False,
                receiptDetail=rc["reason"],
                autoResendAllowed=False,
            )
        else:
            save_task(rec, "working", receiptDetail=rc["reason"])
        return rc

    return None


def _read_settled_inline_locked(
    rec: dict[str, Any],
    *,
    mark_returned: bool = True,
    allow_live_grace: bool = False,
) -> Optional[dict[str, Any]]:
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
        rc = _maybe_recover_superseded_agy_error_locked(rec, allow_live_grace=allow_live_grace, mutate=mark_returned)
        if rc is None:
            raise _format_inline_task_error(rec)
        if rc["state"] == "working":
            return None
        st = str(rec.get("status") or "")
        ev = str(rec.get("event") or "")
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


def _delivery_wait_result_payload(rec: dict[str, Any], elapsed_seconds: float, *, timed_out: bool) -> dict[str, Any]:
    return {
        "task": rec["task"],
        "from": f"{rec['callerAgent']}:{rec['callerSession']}",
        "to": f"{rec['targetAgent']}:{rec['targetSession']}",
        "status": "waiting_target",
        "returnVia": "inline" if _is_inline_claimed_task(rec) else str(rec.get("returnVia") or "auto"),
        "deliveryState": "waiting_target",
        "recoveryState": str(rec.get("recoveryState") or "waiting_session_match"),
        "waitReason": str(rec.get("waitReason") or rec.get("receiptDetail") or ""),
        "waitStartedAt": rec.get("waitStartedAt"),
        "waitDeadlineAt": rec.get("waitDeadlineAt"),
        "waitTimeoutSeconds": rec.get("waitTimeoutSeconds"),
        "waitAttempts": int(rec.get("waitAttempts") or 0),
        "lastWaitCheckAt": rec.get("lastWaitCheckAt"),
        "wakeChannel": "app",
        "receiptVerified": False,
        "submitObserved": False,
        "inlineReturned": False,
        "waiting": True,
        "timedOut": bool(timed_out),
        "elapsedSeconds": round(max(0.0, elapsed_seconds), 3),
    }


def _raise_if_undelivered_wait_terminal(task: dict[str, Any], *, inline_mode: bool) -> None:
    if _has_valid_watch_binding(task):
        return
    if task.get("mode") == "protocol" or task.get("lastWakeMessage") or task.get("executionCompletedAt") is not None:
        return
    rstate = str(task.get("recoveryState") or "")
    st = str(task.get("status") or "")
    if rstate == "wait_timeout":
        raise ValueError("dispatch_wait_timeout")
    if rstate == "route_blocked" or (st == "route_blocked" and task.get("waitEndedAt") is not None):
        raise ValueError("dispatch_route_blocked")
    if rstate in {"cancel_pending_inflight", "in_flight_cancel_requested"} or isinstance(task.get("inFlightAttempt"), dict):
        raise ValueError("dispatch_in_flight_cancel_requested")
    if rstate == "cancelled_after_delivery":
        raise ValueError("task_cancelled_after_delivery")
    if rstate in {"unconfirmed_readonly", "unsubmitted_residue_readonly"} or (task.get("deliveryState") in {"submitted_unconfirmed", "unsubmitted_residue"} and (task.get("waitEndedAt") is not None or task.get("dispatchUnconfirmedReadonly") is True)):
        raise ValueError("dispatch_submitted_unconfirmed")
    if rstate == "wait_aborted" or (rstate == "auto_confirm_failed"):
        raise ValueError("dispatch_not_delivered")
    if inline_mode and (st == "cancelled" or task.get("event") == "cancelled"):
        raise ValueError("task_cancelled")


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
    overall_deadline = start_mono + wait_sec
    in_delivery_wait = False

    # Step 1: 短锁检验归属、模式与已终结态（绝不在持锁期间等待或睡眠）
    with locked(tdir):
        raw_task = load_task(key)
        supports_inline = _task_supports_inline_wait(raw_task)
        is_waiting_delivery = (
            raw_task.get("status") == "waiting_target"
            or raw_task.get("deliveryState") == "waiting_target"
        )
        use_inline_flow = _is_inline_claimed_task(raw_task) or (
            raw_task.get("returnVia") == "auto"
            and supports_inline
            and (
                wait_sec > 0.0
                or is_waiting_delivery
                or raw_task.get("deliveryState") in {"inline_ready", "returned_inline"}
            )
        )
        if use_inline_flow or wait_sec > 0.0 or is_waiting_delivery:
            if caller_check is None:
                raise ValueError("missing_caller_endpoint")
            task = load_task(key, caller_check=caller_check)
        else:
            task = load_task(key, caller_check=caller_check)

        if wait_sec > 0.0 and not supports_inline:
            raise ValueError("wait_requires_inline_return")

        if is_waiting_delivery:
            if wait_sec > 0.0 and supports_inline and not task.get("inlineWaitClaimed"):
                save_task(task, task["status"], inlineWaitClaimed=True)
            if wait_sec == 0.0:
                return _delivery_wait_result_payload(task, time.monotonic() - start_mono, timed_out=False)
            in_delivery_wait = True
            task_snapshot = dict(task)
        else:
            _raise_if_undelivered_wait_terminal(task, inline_mode=use_inline_flow)

            # 若默认 returnVia=auto 任务已通过无侵入原会话通道（如 bound_original_session）完成实收投递，直接按已投递结果只读返回，绝不重复追加 inline 返回
            if (
                use_inline_flow
                and not _is_inline_claimed_task(task)
                and task.get("receiptVerified") is True
                and task.get("deliveryState") == "delivered_verified"
            ):
                use_inline_flow = False

            if not use_inline_flow:
                if task.get("status") == "error" and task.get("event") not in {"interrupted", "cancelled"}:
                    _maybe_recover_superseded_agy_error_locked(task, allow_live_grace=False, mutate=True)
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

    # Step 1.5: 若尚处于写前安全等待阶段，无锁等候后台交付与自动 confirm 完成，再无缝衔接终答读取
    if in_delivery_wait:
        relaunched_waiter = False
        inproc_schedule = _deliver_wait_backoff_schedule()
        inproc_idx = 0
        next_inproc_at = time.monotonic() + inproc_schedule[0]
        while True:
            if not deliver_wait_lock_active(tdir):
                if _executable_gui_bin():
                    if not relaunched_waiter:
                        relaunched_waiter = True
                        try:
                            _launch_deliver_wait(key)
                        except Exception:
                            pass
                elif time.monotonic() >= next_inproc_at:
                    poll_delivery_wait_once(key)
                    inproc_idx += 1
                    next_inproc_at = time.monotonic() + inproc_schedule[min(inproc_idx, len(inproc_schedule) - 1)]

            with locked(tdir):
                rec_w = load_task(key, caller_check=caller_check)
                still_waiting = (
                    rec_w.get("status") == "waiting_target"
                    or rec_w.get("deliveryState") == "waiting_target"
                )
                if not still_waiting:
                    _raise_if_undelivered_wait_terminal(rec_w, inline_mode=True)
                    if rec_w.get("status") in {"starting", "watching", "working"} and not rec_w.get("inlineWaitClaimed"):
                        save_task(
                            rec_w,
                            rec_w["status"],
                            inlineWaitClaimed=True,
                            deliveryPhase="waiting_inline",
                            deliveryState="waiting_inline",
                            inlineReady=False,
                            inlineReturned=False,
                        )
                    settled_now = _read_settled_inline_locked(rec_w)
                    if settled_now is not None:
                        return settled_now
                    if rec_w.get("archivedAt") is not None:
                        raise ValueError("no_confirmed_receipt")
                    task_snapshot = dict(rec_w)
                    break
                if time.monotonic() >= overall_deadline:
                    return _delivery_wait_result_payload(rec_w, time.monotonic() - start_mono, timed_out=True)

            rem_w = overall_deadline - time.monotonic()
            if rem_w <= 0.0:
                with locked(tdir):
                    rec_end = load_task(key, caller_check=caller_check)
                    if rec_end.get("status") == "waiting_target" or rec_end.get("deliveryState") == "waiting_target":
                        return _delivery_wait_result_payload(rec_end, time.monotonic() - start_mono, timed_out=True)
                    _raise_if_undelivered_wait_terminal(rec_end, inline_mode=True)
                    settled_end = _read_settled_inline_locked(rec_end)
                    if settled_end is not None:
                        return settled_end
                    task_snapshot = dict(rec_end)
                    break
            time.sleep(min(0.06, rem_w))

    # Step 2: 无锁等待目标完成（不阻塞 cancel / status / 并发读者，不写任何输入框，不发任何通知）
    adapter = adapters.REGISTRY.get(task_snapshot["targetAgent"])
    settle_map = _settle_map_from_env()
    observed: Optional[protocol.Observation] = None
    remaining_wait = max(0.0, overall_deadline - time.monotonic())

    if wait_sec == 0.0 or (in_delivery_wait and remaining_wait <= 0.0):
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
            max_wait=remaining_wait,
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
        if agent in {"opencode", "gemini", "claude", "codex"} and not sess:
            raise ValueError("invalid_session")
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
            bound_run = task["targetAgent"] == "opencode" and bool(task.get("targetSession"))
            if bound_run:
                try:
                    pinned = opencode_run.plan(task["targetSession"], w_pol, w_cfg, task.get("acpCommand"), task.get("cwd"))
                    if task.get("targetBindingId") != pinned["targetBindingId"]:
                        raise ValueError("binding_revoked")
                except ValueError as exc:
                    task.update(opencode_run.reject(str(exc), w_pol["effectiveMode"]))
                    _record_barrier_member_and_maybe_wake(task, member_status="error")
                    return public_view(task)
            save_task(task, "working", startedWorkingAt=int(time.time()), pid=os.getpid(), **extra_proc)

        def mark_working() -> None:
            with locked(tdir):
                rec = load_task(key)
                if rec["status"] in {"prepared", "starting", "watching"}:
                    save_task(rec, "working", startedWorkingAt=int(time.time()), pid=os.getpid())

        if bound_run:
            def active() -> bool:
                rec = load_task(key)
                return (rec["status"] == "working" and rec.get("event") != "cancelled"
                        and rec.get("cancelRequestedAt") is None and rec.get("archivedAt") is None)

            def record(**fields: Any) -> None:
                with locked(tdir):
                    rec = load_task(key)
                    if rec["status"] == "working" and rec.get("archivedAt") is None:
                        save_task(rec, "working", **fields)

            res = opencode_run.execute(task, active, record)
        else:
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

    bound_plan = {}
    if target_agent == "opencode" and target_session:
        try:
            bound_plan = opencode_run.plan(target_session, target_policy, user_cfg, acp_cmd, cwd)
        except ValueError as exc:
            return {
                "mode": "protocol", "targetAgent": target_agent, "targetSession": target_session,
                "requestedTransport": transport, **opencode_run.reject(str(exc), target_policy["effectiveMode"]),
            }

    key = uuid.uuid4().hex
    root = dispatches_root()
    home_root().mkdir(mode=0o700, parents=True, exist_ok=True)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    _private_dir(root)
    maybe_auto_prune()

    if target_session and target_agent in {"gemini", "claude"} and target_policy["effectiveMode"] == "cli":
        # 历史会话属于原项目，临时目录不能替代。CLI 答案不代表活动终端已显示。
        bound_plan = {
            "cwd": cwd or os.getcwd(), "targetSessionRoute": "cli_history",
            "targetTerminalOutputVerified": False, "targetReceiptVerified": False, "targetAutoResendAllowed": False,
        }
    resolved_cwd, isolated_ws = _resolve_protocol_cwd(bound_plan.get("cwd") or cwd, key)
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
    task.update(bound_plan)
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
        if task.get("status") in {"prepared", "waiting_target", "starting", "watching", "working", "sending", "barrier_waiting"}:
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
            # 保留的终态记录顺手清掉不再需要的临时 worker.log / worker.lock / deliver_wait.lock / deliver_attempt.lock / pending_delivery.json / launchd.plist
            for aux_name in ("worker.log", "worker.lock", "deliver_wait.lock", "deliver_attempt.lock", "pending_delivery.json", "launchd.plist"):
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

        def _watch_stop_check() -> bool:
            try:
                cur = load_task(key)
                if cur.get("archivedAt") is not None:
                    return True
                return cur.get("status") not in {"starting", "watching", "working"}
            except Exception:
                return True

        try:
            obs = protocol.await_terminal(
                watch_paths_fn=lambda: adapter.watch_paths(task),
                observe_fn=lambda: adapter.observe(task),
                on_ready=on_ready,
                on_working=on_working,
                settle_map=settle_map,
                stall_timeout=stall,
                on_waiting_target=on_waiting_target,
                stop_check=_watch_stop_check,
            )
        except Exception as exc:
            with locked(path):
                rec = load_task(key)
                if rec["status"] not in FINAL_STATUSES and rec.get("archivedAt") is None:
                    save_task(rec, "watch_failed", issue=type(exc).__name__)
            raise

        if obs is None:
            return

        with locked(path):
            rec = load_task(key)
            if rec["status"] not in {"starting", "watching", "working"} or rec.get("archivedAt") is not None:
                return
            if _is_inline_claimed_task(rec):
                _settle_inline_observation_locked(rec, obs, source="watch_inline")
                return
            if obs.kind == "interrupted":
                rec.update(event="interrupted")
                if obs.interruption_reason:
                    rec["receiptDetail"] = obs.interruption_reason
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
            if obs.callback_sha256:
                rec["callbackSha256"] = obs.callback_sha256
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
    interruption = "unrelated_system_message" if task.get("receiptDetail") == "unrelated_system_message" else "user_interrupted"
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
                base.update(state="terminal_interrupted", reason=interruption, action="none", canAutoRecover=False)
            return base

    if st in {"starting", "watching", "working", "watch_failed", "launch_failed"}:
        grp_term = _group_member_recorded_terminal(task)
        if grp_term in _UNRECOVERABLE_TERMINAL:
            if grp_term == "cancelled":
                base.update(state="terminal_cancelled", reason="task_cancelled", action="none", canAutoRecover=False)
            else:
                base.update(state="terminal_interrupted", reason=interruption, action="none", canAutoRecover=False)
            return base

    if isinstance(task.get("inFlightAttempt"), dict):
        att_active = _deliver_attempt_lock_active(path)
        if att_active:
            base.update(
                state="in_flight_cancel_requested" if task.get("cancelRequestedAt") is not None else "sending",
                reason="cancel_requested_in_flight" if task.get("cancelRequestedAt") is not None else "delivery_in_flight",
                action="none",
                canAutoRecover=False,
                workerActive=True,
            )
        else:
            base.update(
                state="unconfirmed_readonly",
                reason="crashed_inflight_unconfirmed",
                action="recheck_receipt",
                canAutoRecover=True,
                workerActive=False,
            )
        return base

    if st == "waiting_target" or task.get("deliveryState") == "waiting_target":
        wait_active = deliver_wait_lock_active(path) or _deliver_attempt_lock_active(path)
        if task.get("receiptBaseline") or task.get("sendAttemptedAt") or task.get("submitObserved") is True:
            base.update(
                state="unconfirmed_readonly",
                reason="crashed_inflight_unconfirmed",
                action="recheck_receipt",
                canAutoRecover=not wait_active,
                workerActive=wait_active,
            )
            return base
        deadline_at = float(task.get("waitDeadlineAt") or 0.0)
        wait_reason = str(task.get("waitReason") or task.get("receiptDetail") or "preflight_session_not_matched")
        rec_state = str(task.get("recoveryState") or "waiting_session_match")
        if _cancel_flag_exists(path) and not wait_active:
            base.update(
                state="terminal_cancelled",
                reason="task_cancelled",
                action="none",
                canAutoRecover=False,
                workerActive=False,
            )
            return base
        if deadline_at > 0.0 and time.time() >= deadline_at and not wait_active:
            base.update(
                state="wait_timeout",
                reason=f"wait_timeout:{wait_reason}",
                action="none",
                canAutoRecover=False,
                workerActive=False,
            )
        elif wait_active:
            base.update(
                state=rec_state,
                reason=wait_reason,
                action="wait_target_ready",
                canAutoRecover=False,
                workerActive=True,
            )
        else:
            base.update(
                state=rec_state,
                reason=wait_reason,
                action="auto_resume_delivery_wait",
                canAutoRecover=True,
                workerActive=False,
            )
        return base

    if task.get("recoveryState") == "wait_timeout":
        base.update(
            state="wait_timeout",
            reason=str(task.get("receiptDetail") or task.get("waitEndedReason") or "wait_timeout"),
            action="none",
            canAutoRecover=False,
        )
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
        if task.get("targetAgent") == "agy" and _has_valid_watch_binding(task):
            settled_seq = task.get("replySequence") if isinstance(task.get("replySequence"), int) else None
            try:
                rc = adapters.recheck_agy_error_settlement(task, settled_sequence=settled_seq, allow_live_grace=True)
            except Exception:
                rc = {"superseded": False}
            if rc.get("superseded"):
                base.update(
                    state="error_superseded_recoverable",
                    reason=str(rc.get("reason") or "subsequent_activity_resumed"),
                    action="read_result" if rc.get("state") == "stop" else "auto_resume_watch",
                    canAutoRecover=True,
                    recheck={k: v for k, v in rc.items() if k != "replyText"},
                )
                return base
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
        def _is_diag_candidate(p: Path) -> bool:
            if not p.is_dir():
                return False
            if re.fullmatch("[a-f0-9]{32}", p.name):
                return True
            if SEND_ID_RE.fullmatch(p.name):
                if (p / "pending_delivery.json").is_file():
                    return True
                tfile_d = p / "task.json"
                if tfile_d.is_file():
                    try:
                        raw_d = json.loads(tfile_d.read_text(encoding="utf-8"))
                        if isinstance(raw_d, dict) and (
                            raw_d.get("status") in {"waiting_target", "sending"}
                            or raw_d.get("deliveryState") == "waiting_target"
                            or isinstance(raw_d.get("inFlightAttempt"), dict)
                            or raw_d.get("recoveryState") == "unconfirmed_readonly"
                        ):
                            return True
                    except Exception:
                        pass
            return False

        subs = sorted(
            (p for p in root.iterdir() if _is_diag_candidate(p)),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for sub in subs[:limit]:
            try:
                task = _load_wait_record(sub.name) if SEND_ID_RE.fullmatch(sub.name) else load_task(sub.name)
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
    inf = task.get("inFlightAttempt")
    if isinstance(inf, dict) and inf.get("wakeChannel") == adapters.claude_peer.CHANNEL:
        task["wakeChannel"] = adapters.claude_peer.CHANNEL
        task["lastInFlightAttemptId"] = inf.get("attemptId")
        task["receiptBaseline"] = inf.get("receiptBaseline")
        task["submitObserved"] = inf.get("submitObserved") is True
    if isinstance(inf, dict) and inf.get("wakeChannel") == adapters.AGY_SIDECAR:
        task["wakeChannel"] = adapters.AGY_SIDECAR
        task["submitObserved"] = agy_sidecar.verified_inflight_submission(
            dispatches_root() / task["task"], task, result=True,
        )
        task["submitProofFile"] = inf.get("submitProofFile")
        task["lastInFlightAttemptId"] = inf.get("attemptId")
    if (isinstance(inf, dict) and task.get("callerAgent") == "codex" and task.get("lastWakeMessage")
            and str(inf.get("wakeChannel") or "app").startswith("app")):
        # 结果回传和派单共用任务目录，只能沿用本次回传的尝试。
        task["submitProofFile"], task["lastInFlightAttemptId"] = receipt_mod.codex_proof_binding(
            dispatches_root() / task["task"], task,
        )
        task["submitObserved"] = inf.get("submitObserved") is True or inf.get("stage") == "submit_observed"
        task["wakeChannel"] = inf.get("wakeChannel")
    task.pop("inFlightAttempt", None)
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
    if (task.get("callerAgent") == "codex" and task.get("submitObserved") is not True and msg and baseline
            and str(task.get("wakeChannel") or "app").startswith("app")):
        task["submitObserved"] = False
    sidecar = task.get("wakeChannel") == adapters.AGY_SIDECAR
    if sidecar and not agy_sidecar.verified_record_submission(dispatches_root() / task["task"], task):
        task["submitObserved"] = False
    if not sidecar and task.get("submitObserved") is False and isinstance(baseline, dict) and isinstance(msg, str) and msg:
        proof_ok_cu, proof_obj_cu = _resolve_native_submit_proof_for_record(
            task,
            expected_sha=protocol.digest(receipt_mod.normalize_message_body(msg)),
        )
        if proof_ok_cu and isinstance(proof_obj_cu, dict):
            task["submitObserved"] = True
            p_det_cu = str(proof_obj_cu.get("submitDetail") or "")
            if p_det_cu in adapters._PROVEN_CLEARED_BG_DETAILS:
                task["wakeChannel"] = adapters._PROVEN_CLEARED_BG_DETAILS[p_det_cu]
    if task.get("submitObserved") is False and isinstance(baseline, dict) and isinstance(msg, str) and msg:
        next_st = "unknown" if task.get("status") == "sending" else task["status"]
        if (
            task.get("status") == next_st
            and task.get("deliveryState") == "submitted_unconfirmed"
            and task.get("receiptDetail") == "unproven_submit_cannot_claim_external_match"
            and task.get("recoveryState") == "manual_required"
            and task.get("recoveryReason") == "unproven_submit_cannot_claim_external_match"
            and task.get("receiptVerified") is False
            and task.get("autoResendAllowed") is False
        ):
            return public_view(task)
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
        proof_file, proof_attempt = receipt_mod.codex_proof_binding(dispatches_root() / task["task"], task)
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
            submit_proof_file=proof_file,
            attempt_id=proof_attempt,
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
        need_deliver_wait: list[str] = []

        if root.is_dir():
            for sub in sorted(root.iterdir()):
                if not sub.is_dir():
                    continue
                is_send_sub = bool(SEND_ID_RE.fullmatch(sub.name))
                if not (re.fullmatch("[a-f0-9]{32}", sub.name) or is_send_sub):
                    continue
                if is_send_sub:
                    # 仅扫描处于等待交付态、保留 pending_delivery.json、跨写边界崩溃在途或待只读复核的单向发送记录，不改变普通历史 send-* 统计口径
                    if not (sub / "pending_delivery.json").is_file():
                        try:
                            raw_s = json.loads((sub / "task.json").read_text(encoding="utf-8"))
                            needs_send_scan = bool(
                                isinstance(raw_s, dict)
                                and (
                                    raw_s.get("status") in {"waiting_target", "sending"}
                                    or raw_s.get("deliveryState") == "waiting_target"
                                    or isinstance(raw_s.get("inFlightAttempt"), dict)
                                    or (
                                        _cancel_flag_exists(sub)
                                        and raw_s.get("status") not in {"cancelled", "woken", "done"}
                                        and str(raw_s.get("receiptDetail") or raw_s.get("detail") or "") == "preflight_cancelled"
                                    )
                                    or (
                                        raw_s.get("recoveryState") == "unconfirmed_readonly"
                                        and raw_s.get("deliveryState") == "submitted_unconfirmed"
                                        and raw_s.get("receiptVerified") is False
                                        and (
                                            raw_s.get("submitObserved") is True
                                            or (isinstance(raw_s.get("submitProofFile"), str) and os.path.isfile(raw_s["submitProofFile"]))
                                        )
                                        and bool(raw_s.get("receiptBaseline"))
                                    )
                                )
                            )
                            if not needs_send_scan:
                                continue
                        except Exception:
                            continue
                tid = sub.name
                summary["scanned"] += 1
                try:
                    with locked(sub):
                        task = _load_wait_record(tid) if is_send_sub else load_task(tid)
                        st = str(task.get("status") or "")
                        ev = str(task.get("event") or "")
                        mode = str(task.get("mode") or "desktop")

                        # -1) 活跃单次投递尝试锁保护：在途投递运行中绝不干扰、绝不双投、绝不篡改状态
                        if _deliver_attempt_lock_active(sub):
                            summary["activeUntouched"].append(tid)
                            continue

                        # -0.5) 跨写边界崩溃恢复（同时覆盖 prepared 派单与 send-* 单向消息）：严禁重发，仅基于已持久化基线与 SHA-256 只读核验收敛
                        # 若已被 cancel.flag 标记但仍有 inFlightAttempt，依然严格走只读核验、绝不重发；
                        # 仅当确凿零写入（无 inFlightAttempt / receiptBaseline / sendAttemptedAt / submitObserved 且已标记 preflight_cancelled / deferred_pre_send）才诚实落 cancelled。
                        has_crashed_inflight = isinstance(task.get("inFlightAttempt"), dict) and not task.get("lastWakeMessage")
                        is_dispatch_sending_orphan = (st == "sending" and not task.get("lastWakeMessage"))
                        is_preflight_cancel_unsettled = bool(
                            not has_crashed_inflight
                            and not task.get("receiptBaseline")
                            and not task.get("sendAttemptedAt")
                            and task.get("submitObserved") is not True
                            and (task.get("cancelRequestedAt") is not None or _cancel_flag_exists(sub))
                            and (
                                (is_dispatch_sending_orphan and task.get("deliveryPhase") == "deferred_pre_send")
                                or (
                                    st not in {"cancelled", "woken", "done", "watching", "working"}
                                    and str(task.get("receiptDetail") or task.get("detail") or "") == "preflight_cancelled"
                                )
                            )
                        )
                        if is_preflight_cancel_unsettled:
                            _abort_wait_record_locked(
                                sub, task, _read_pending_delivery(sub),
                                status="cancelled",
                                delivery_state="cancelled",
                                recovery_state="cancelled",
                                reason="task_cancelled",
                                auto_resend=False,
                                extra_fields={"event": "cancelled", "cancelDisposition": "cancelled_pre_write"},
                            )
                            summary["skipped"].append({"task": tid, "reason": "terminal_cancelled"})
                            continue
                        has_dispatch_readonly = bool(
                            (not is_send_sub)
                            and task.get("dispatchUnconfirmedReadonly") is True
                            and task.get("deliveryState") == "submitted_unconfirmed"
                            and not _has_valid_watch_binding(task)
                            and not task.get("lastWakeMessage")
                            and task.get("receiptVerified") is False
                            and (
                                task.get("submitObserved") is True
                                or (isinstance(task.get("submitProofFile"), str) and os.path.isfile(task["submitProofFile"]))
                            )
                            and bool(task.get("receiptBaseline"))
                        )
                        has_send_readonly = bool(
                            is_send_sub
                            and task.get("recoveryState") == "unconfirmed_readonly"
                            and task.get("deliveryState") == "submitted_unconfirmed"
                            and task.get("receiptVerified") is False
                            and (
                                task.get("submitObserved") is True
                                or (isinstance(task.get("submitProofFile"), str) and os.path.isfile(task["submitProofFile"]))
                            )
                            and bool(task.get("receiptBaseline"))
                        )
                        if has_crashed_inflight or is_dispatch_sending_orphan or has_dispatch_readonly or has_send_readonly:
                            if task.get("archivedAt") is not None:
                                _clear_pending_delivery(sub)
                                summary["skipped"].append({"task": tid, "reason": "archived"})
                                continue
                            outcome_ci, need_w_ci, _ = _converge_crashed_inflight_locked(sub, task, source=source)
                            if outcome_ci == "converged":
                                summary["convergedReceipts"].append(tid)
                                if need_w_ci:
                                    need_launch.append((tid, True))
                            else:
                                cur_after_ci = _load_wait_record(tid) if is_send_sub else load_task(tid)
                                summary["manualRequired"].append({
                                    "task": tid,
                                    "reason": str(cur_after_ci.get("receiptDetail") or "crashed_inflight_unconfirmed"),
                                })
                            continue

                        # 0) 写前安全等待恢复（prepared 派单与单向 send 共用）：严禁对已取消、已超时、已尝试提交或路由被禁记录续等/双投
                        if st == "waiting_target" or task.get("deliveryState") == "waiting_target":
                            if task.get("archivedAt") is not None:
                                _clear_pending_delivery(sub)
                                summary["skipped"].append({"task": tid, "reason": "archived"})
                                continue
                            if (
                                st == "cancelled"
                                or ev == "cancelled"
                                or task.get("recoveryState") == "cancelled"
                                or task.get("cancelRequestedAt") is not None
                                or _cancel_flag_exists(sub)
                            ):
                                _clear_pending_delivery(sub)
                                if st != "cancelled":
                                    _abort_wait_record_locked(
                                        sub, task, _read_pending_delivery(sub),
                                        status="cancelled",
                                        delivery_state="cancelled",
                                        recovery_state="cancelled",
                                        reason="task_cancelled",
                                        auto_resend=False,
                                        extra_fields={"event": "cancelled", "cancelDisposition": "cancelled_pre_write"},
                                    )
                                summary["skipped"].append({"task": tid, "reason": "terminal_cancelled"})
                                continue
                            if (
                                task.get("submitObserved") is True
                                or task.get("receiptVerified") is True
                                or task.get("receiptBaseline")
                                or task.get("sendAttemptedAt")
                            ):
                                outcome_w, need_w_w, _ = _converge_crashed_inflight_locked(sub, task, source=source)
                                if outcome_w == "converged":
                                    summary["convergedReceipts"].append(tid)
                                    if need_w_w:
                                        need_launch.append((tid, True))
                                else:
                                    summary["manualRequired"].append({"task": tid, "reason": "wait_record_already_submitted_readonly"})
                                continue
                            if deliver_wait_lock_active(sub):
                                summary["activeUntouched"].append(tid)
                                continue
                            pending = _read_pending_delivery(sub)
                            if not pending or pending.get("recordId") != tid:
                                _abort_wait_record_locked(
                                    sub, task, None,
                                    status=str(task.get("origDeferredStatus") or "deferred_window_mismatch"),
                                    delivery_state="deferred",
                                    recovery_state="wait_aborted",
                                    reason="pending_delivery_missing",
                                    auto_resend=False,
                                )
                                summary["manualRequired"].append({"task": tid, "reason": "pending_delivery_missing"})
                                continue
                            deadline_at = float(task.get("waitDeadlineAt") or 0.0)
                            wait_reason = str(task.get("waitReason") or "preflight_session_not_matched")
                            if deadline_at > 0.0 and time.time() >= deadline_at:
                                _abort_wait_record_locked(
                                    sub, task, pending,
                                    status=str(task.get("origDeferredStatus") or "deferred_window_mismatch"),
                                    delivery_state="deferred",
                                    recovery_state="wait_timeout",
                                    reason=f"wait_timeout:{wait_reason}",
                                    auto_resend=False,
                                )
                                summary.setdefault("timedOutWaits", []).append(tid)
                                continue
                            route_ok, route_reason, live_policy = _check_live_route_for_pending(pending)
                            if not route_ok:
                                _abort_wait_record_locked(
                                    sub, task, pending,
                                    status="route_blocked",
                                    delivery_state="rejected",
                                    recovery_state="route_blocked",
                                    reason=route_reason,
                                    auto_resend=False,
                                    extra_fields={"routePolicy": live_policy},
                                )
                                summary["manualRequired"].append({"task": tid, "reason": route_reason})
                                continue
                            _save_wait_record(
                                task,
                                "waiting_target",
                                recoveredAt=now,
                                recoverySource=source,
                                recoveryCount=int(task.get("recoveryCount") or 0) + 1,
                            )
                            need_deliver_wait.append(tid)
                            continue
                        if is_send_sub:
                            if st == "sending":
                                outcome_ss, _, _ = _converge_crashed_inflight_locked(sub, task, source=source)
                                if outcome_ss == "converged":
                                    summary["convergedReceipts"].append(tid)
                                else:
                                    summary["manualRequired"].append({"task": tid, "reason": "crashed_inflight_unconfirmed"})
                                continue
                            _clear_pending_delivery(sub)
                            summary["skipped"].append({"task": tid, "reason": f"send_{st}"})
                            continue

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
                        # 重启后核验历史上被旧版误判为 error 的 AGY 任务（严格不推翻 cancelled / interrupted / archived）
                        if (
                            mode != "protocol"
                            and st == "error"
                            and task.get("targetAgent") == "agy"
                            and _has_valid_watch_binding(task)
                        ):
                            settled_seq = task.get("replySequence") if isinstance(task.get("replySequence"), int) else None
                            rc = adapters.recheck_agy_error_settlement(
                                task,
                                settled_sequence=settled_seq,
                                allow_live_grace=False,
                            )
                            if rc.get("superseded"):
                                _maybe_recover_superseded_agy_error_locked(task, allow_live_grace=False, mutate=True)
                                if rc["state"] == "stop":
                                    if _is_inline_claimed_task(task) or task.get("returnVia") == "inline":
                                        summary.setdefault("readyInline", []).append(tid)
                                    else:
                                        task["deliveryPhase"] = "pending_send"
                                        save_task(task, task["status"])
                                        if _complete_with_barrier_or_wake(task):
                                            summary["deliveredUnsent"].append(tid)
                                elif rc["state"] == "working":
                                    if _is_inline_claimed_task(task) or task.get("returnVia") == "inline":
                                        summary["activeUntouched"].append(tid)
                                    else:
                                        ready, _ = adapters.REGISTRY.get("agy").storage_ready(task)
                                        need_launch.append((tid, ready))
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

        # 释放单任务锁后，在全局恢复锁内逐一拉起派单等待恢复进程并确认 deliver_wait.lock 交接（防并发双投）
        for tid in need_deliver_wait:
            tdir = dispatches_root() / tid
            try:
                with locked(tdir):
                    fresh_w = _load_wait_record(tid)
                    dl_w = float(fresh_w.get("waitDeadlineAt") or 0.0)
                    if (
                        fresh_w.get("archivedAt") is not None
                        or fresh_w.get("status") != "waiting_target"
                        or fresh_w.get("cancelRequestedAt") is not None
                        or _cancel_flag_exists(tdir)
                        or isinstance(fresh_w.get("inFlightAttempt"), dict)
                        or fresh_w.get("submitObserved") is True
                        or fresh_w.get("receiptBaseline")
                        or fresh_w.get("sendAttemptedAt")
                        or (dl_w > 0.0 and time.time() >= dl_w)
                    ):
                        continue
                    if deliver_wait_lock_active(tdir) or _deliver_attempt_lock_active(tdir):
                        summary["activeUntouched"].append(tid)
                        continue
                backend = _launch_deliver_wait(tid)
                summary.setdefault("resumedDeliveryWait", []).append({"task": tid, "backend": backend})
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


def _retract_read_only_post_inspect(
    canonical_claim_path: Path,
    gui_bin: str,
    eff_app: str,
    window_title: Optional[str],
) -> dict[str, Any]:
    info: dict[str, Any] = {"claimExists": canonical_claim_path.exists()}
    if canonical_claim_path.is_file():
        try:
            info["claimRecord"] = json.loads(canonical_claim_path.read_text(encoding="utf-8"))
        except Exception:
            info["claimRecord"] = "unreadable"
    try:
        dc_cmd = [gui_bin, "draft-check", "--app", eff_app]
        if window_title:
            dc_cmd += ["--window", window_title]
        dc_proc = adapters._run(dc_cmd, timeout=8)
        dc_out = (dc_proc.stdout or "").strip()
        if dc_out.startswith("{"):
            info["draftCheck"] = json.loads(dc_out)
        else:
            info["draftCheck"] = {"ok": False, "returncode": dc_proc.returncode}
    except Exception as exc:
        info["draftCheck"] = {"ok": False, "error": type(exc).__name__}
    return info


def retract_verified_residue(
    receipt_id: str,
    *,
    conversation_id: str,
    expected_message_id: str,
    target_spec: str,
    payload_text: str,
    expected_full_sha256: str,
    expected_residue_sha256: str,
    expected_residue_len: int,
    expected_top_sha256: str,
    expected_paragraph_lengths: list[int],
    max_receipt_age_seconds: float,
    claim_token: str,
    app_name: Optional[str] = None,
    window_title: Optional[str] = None,
    dry_run: bool = False,
    reauthorized_focus_abort_sha256: Optional[str] = None,
    reauthorized_start_caret: bool = False,
    visit_in_background: bool = False,
    cancel_file: Optional[Path] = None,
) -> dict[str, Any]:
    """受保护精确残文撤回（只读核验原单、原会话零提交、零归一化逐字节载荷前缀、保存路由一致与绑定失败单的唯一租约，严禁改历史或盲删）。"""
    import hashlib
    import math

    def _reject(detail: str, **extra: Any) -> dict[str, Any]:
        out: dict[str, Any] = {
            "ok": False,
            "state": "aborted_before_delete",
            "detail": detail,
            "deleted": False,
            "verifiedEmpty": False,
            "mutationUncertain": False,
        }
        out.update(extra)
        return out

    rid = (receipt_id or "").strip()
    if not (SEND_ID_RE.fullmatch(rid) or re.fullmatch(r"[a-f0-9]{32}", rid)):
        return _reject("invalid_receipt_id")
    conv_id = (conversation_id or "").strip()
    msg_id = (expected_message_id or "").strip()
    if not conv_id or not msg_id:
        return _reject("missing_conversation_or_message_id")
    norm_full_sha = (expected_full_sha256 or "").strip().lower()
    norm_res_sha = (expected_residue_sha256 or "").strip().lower()
    norm_top_sha = (expected_top_sha256 or "").strip().lower()
    if not (
        re.fullmatch(r"[0-9a-f]{64}", norm_full_sha)
        and re.fullmatch(r"[0-9a-f]{64}", norm_res_sha)
        and re.fullmatch(r"[0-9a-f]{64}", norm_top_sha)
    ):
        return _reject("invalid_sha256_spec")
    if not isinstance(expected_residue_len, int) or isinstance(expected_residue_len, bool) or expected_residue_len <= 0:
        return _reject("invalid_residue_len")
    if (
        not isinstance(expected_paragraph_lengths, list)
        or not expected_paragraph_lengths
        or not all(isinstance(x, int) and not isinstance(x, bool) and x >= 0 for x in expected_paragraph_lengths)
    ):
        return _reject("invalid_paragraph_lengths")
    if sum(expected_paragraph_lengths) + max(0, len(expected_paragraph_lengths) - 1) != expected_residue_len:
        return _reject("invalid_paragraph_length_sum")
    if (
        not isinstance(max_receipt_age_seconds, (int, float))
        or isinstance(max_receipt_age_seconds, bool)
        or not math.isfinite(float(max_receipt_age_seconds))
        or float(max_receipt_age_seconds) <= 0
    ):
        return _reject("invalid_max_receipt_age")
    clean_token = (claim_token or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9._-]{4,96}", clean_token):
        return _reject("invalid_claim_token")
    if not isinstance(payload_text, str) or not payload_text:
        return _reject("missing_payload_text")

    # 一次性租约严格绑定失败单 ID，固定落盘于 <SYNAPSE_HOME>/retract-claims/<receipt_id>.json，绝不可靠换文件名重放
    canonical_claim_path = home_root() / "retract-claims" / f"{rid}.json"
    # 仅人工再次授权的候投任务可绑定上次「失焦、零删除」终态。原记录永久只读。
    # 授权只可用一次，第二次的文件名也固定；普通重试、换 token 或未知态均不得走这条路径。
    if not isinstance(reauthorized_start_caret, bool) or (
        reauthorized_start_caret and (reauthorized_focus_abort_sha256 is None or visit_in_background)
    ):
        return _reject("retract_focus_abort_proof_invalid")
    if reauthorized_focus_abort_sha256 is not None:
        digest = reauthorized_focus_abort_sha256
        invalid = _reject("retract_focus_abort_proof_invalid")
        if (len(rid) != 32 or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                or canonical_claim_path.is_symlink() or not canonical_claim_path.is_file()):
            return invalid
        try:
            data = canonical_claim_path.read_bytes()
            previous = json.loads(data)
        except (OSError, ValueError):
            return invalid
        if (hashlib.sha256(data).hexdigest() != digest or not isinstance(previous, dict)
                or previous.get("version") != 2 or previous.get("state") != "aborted_before_delete"
                or previous.get("detail") != "retract_aborted_focus_changed"
                or previous.get("receiptId") != rid or previous.get("conversationId") != conv_id
                or previous.get("messageId") != msg_id or previous.get("expectedSha256") != norm_res_sha
                or previous.get("deleted") is not False or previous.get("verifiedEmpty") is not False
                or previous.get("selectionVerified") is not False or previous.get("targetInBackground") is not True
                or not previous.get("claimToken") or previous.get("claimToken") == clean_token):
            return invalid
        canonical_claim_path = canonical_claim_path.with_name(f"{rid}.focus-retry.json")
        if os.path.lexists(canonical_claim_path):
            return _reject("preflight_retract_already_consumed", claimFile=str(canonical_claim_path))
    if not dry_run and os.path.lexists(canonical_claim_path):
        return _reject("preflight_retract_already_consumed", claimFile=str(canonical_claim_path))

    allowed_agents = _all_known_agents()
    try:
        exp_agent, exp_session = protocol.parse_endpoint(target_spec, allowed_agents)
    except ValueError:
        return _reject("invalid_target_spec")

    # 严格零归一化逐字节校验完整原始 payload、前 expected_residue_len 字符前缀 SHA-256 与三段结构（严禁 CR/LF、Unicode 或空白归一化）
    raw_full_sha = hashlib.sha256(payload_text.encode("utf-8")).hexdigest()
    if raw_full_sha != norm_full_sha:
        return _reject("payload_full_sha256_mismatch")
    if len(payload_text) < expected_residue_len:
        return _reject("payload_shorter_than_residue")
    prefix_text = payload_text[:expected_residue_len]
    if "\r" in prefix_text:
        return _reject("payload_prefix_contains_cr")
    raw_prefix_sha = hashlib.sha256(prefix_text.encode("utf-8")).hexdigest()
    if raw_prefix_sha != norm_res_sha:
        return _reject("payload_prefix_sha256_mismatch")
    prefix_para_lens = [len(seg) for seg in prefix_text.split("\n")]
    if prefix_para_lens != expected_paragraph_lengths:
        return _reject("payload_prefix_paragraph_lengths_mismatch")

    # 纯只读加载历史失败记录（绝不改写历史 send-* / task.json / receipt.json）
    rec_dir = dispatches_root() / rid
    tpath = rec_dir / "task.json"
    rpath = rec_dir / "receipt.json"
    # 候投派单与 send-* 的持久化证据不同。严格按 ID 分流，不能给缺失回执的单向发送降级。
    prepared = len(rid) == 32
    if not tpath.is_file() or (not prepared and not rpath.is_file()):
        return _reject("retract_blocked_missing_receipt_record")
    try:
        trec = json.loads(tpath.read_text(encoding="utf-8"))
        rrec = {} if prepared else json.loads(rpath.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _reject("retract_blocked_corrupt_receipt_record")
    if not isinstance(trec, dict) or not isinstance(rrec, dict):
        return _reject("retract_blocked_corrupt_receipt_record")
    if trec.get("task") != rid or (not prepared and rrec.get("receiptId") != rid):
        return _reject("retract_blocked_receipt_id_mismatch")
    if trec.get("status") != "unsubmitted_residue" or trec.get("deliveryState") != "unsubmitted_residue":
        return _reject("retract_blocked_not_unsubmitted_residue")
    if not prepared and rrec.get("status") != "unsubmitted_residue":
        return _reject("retract_blocked_receipt_status_not_residue")
    if (trec.get("receiptVerified") is not False or trec.get("submitObserved") is not False
            or (not prepared and rrec.get("submitObserved") is not False)):
        return _reject("retract_blocked_already_submitted_or_verified")
    if trec.get("autoResendAllowed") is not False or rrec.get("autoResendAllowed") is True:
        return _reject("retract_blocked_unexpected_resend_flag")
    if trec.get("conversationId") != conv_id or (not prepared and rrec.get("conversationId") != conv_id):
        return _reject("retract_blocked_conversation_mismatch")
    if trec.get("dispatchMessageId" if prepared else "messageId") != msg_id or (not prepared and rrec.get("messageId") != msg_id):
        return _reject("retract_blocked_message_id_mismatch")
    if (trec.get("targetAgent") != exp_agent or trec.get("targetSession") != exp_session
            or (not prepared and (rrec.get("agent") != exp_agent or rrec.get("session") != exp_session))):
        return _reject("retract_blocked_target_mismatch")
    if (trec.get("expectedSha256") != norm_full_sha
            or (not prepared and rrec.get("expectedSha256") != norm_full_sha)):
        return _reject("retract_blocked_full_sha256_mismatch")

    # 时效校验（拒绝缺失时间戳、未来漂移或超龄回执）
    created_ts = float(trec.get("updatedAt") or trec.get("createdAt") or 0)
    now_ts = time.time()
    if created_ts <= 0 or (now_ts - created_ts) > float(max_receipt_age_seconds) or (now_ts - created_ts) < -300.0:
        return _reject("retract_blocked_expired_receipt")

    # 校验对话记录中的原消息绑定一致（纯只读）
    if prepared and not re.fullmatch(r"conv-[0-9a-f]{16}", conv_id):
        return _reject("retract_blocked_conversation_mismatch")
    cpath = home_root() / "conversations" / f"{conv_id}.json"
    if not cpath.is_file():
        return _reject("retract_blocked_missing_conversation_record")
    try:
        crec = json.loads(cpath.read_text(encoding="utf-8"))
        msgs = crec.get("messages") if isinstance(crec, dict) else None
    except Exception:
        return _reject("retract_blocked_corrupt_conversation_record")
    matches = [m for m in msgs if isinstance(m, dict) and m.get("messageId") == msg_id] if isinstance(msgs, list) else []
    if len(matches) != 1:
        return _reject("retract_blocked_message_not_in_conversation")
    matched_msg = matches[0]
    if matched_msg.get("taskId") != rid or matched_msg.get("to") != f"{exp_agent}:{exp_session}":
        return _reject("retract_blocked_conversation_message_binding_mismatch")

    # prepared 的 task.routePolicy 是回传路由，只有原派单消息保存了实际投递方向。
    if prepared:
        marker = f"[synapse:{rid}]\n\n"
        attempt = str(trec.get("lastInFlightAttemptId") or "")
        proof = rec_dir / f"submit-proof-{attempt}.json"
        if (exp_agent != "agy" or trec.get("protocol") != "agent-synapse-v1"
                or not re.fullmatch(r"att-[0-9a-f]{12}", attempt)
                or trec.get("submitProofFile") != str(proof) or os.path.lexists(proof) or os.path.lexists(rpath)
                or trec.get("dispatchUnconfirmedReadonly") is not True or trec.get("residueObserved") is not True
                or trec.get("wakeChannel") != "app" or trec.get("sha256") != norm_full_sha
                or trec.get("marker") != marker or not prefix_text.startswith(marker)
                or expected_residue_len <= len(marker) or norm_res_sha != norm_top_sha
                or matched_msg.get("kind") != "task_dispatch" or matched_msg.get("conversationId") != conv_id
                or matched_msg.get("from") != f"{trec.get('callerAgent')}:{trec.get('callerSession')}"
                or matched_msg.get("status") != "unsubmitted_residue" or matched_msg.get("deliveryState") != "unsubmitted_residue"
                or matched_msg.get("receiptVerified") is not False or matched_msg.get("receiptAnchor") is not None
                or matched_msg.get("autoResendAllowed") is not False
                or matched_msg.get("bodySha256") != hashlib.sha256(payload_text[len(marker):].encode()).hexdigest()):
            return _reject("retract_blocked_prepared_dispatch_mismatch")
        try:
            ledger = json.loads((home_root() / "receipt_inflight.json").read_text(encoding="utf-8"))
            inflight = ledger.get(trec.get("lastInFlightClaimId")) if isinstance(ledger, dict) else None
        except (ValueError, OSError, TypeError):
            inflight = None
        baseline = trec.get("receiptBaseline")
        if (not isinstance(baseline, dict) or not baseline.get("storeFingerprint")
                or not isinstance(inflight, dict) or inflight.get("storeId") != baseline.get("storeId")
                or inflight.get("sha256") != norm_full_sha or inflight.get("agent") != exp_agent
                or inflight.get("session") != exp_session):
            return _reject("retract_blocked_missing_inflight_binding")
        if receipt_mod.capture_session_baseline(exp_agent, exp_session, adapters) != baseline:
            return _reject("retract_blocked_target_advanced")
        rp = matched_msg.get("routePolicy")
        if not isinstance(rp, dict) or rp.get("agent") != exp_agent or rp.get("allowed") is not True:
            return _reject("retract_blocked_route_not_app")
    else:
        rp = trec.get("routePolicy") if isinstance(trec.get("routePolicy"), dict) else {}
        baseline = rrec.get("receiptBaseline")
    saved_mode = str(rp.get("effectiveMode") or trec.get("resolvedWakeMode") or trec.get("wakeMode") or "").strip().lower()
    saved_channel = str((matched_msg if prepared else rrec).get("wakeChannel") or "").strip().lower()
    saved_app = str(rp.get("effectiveApp") or rp.get("configuredApp") or "").strip()
    if saved_mode != "app" or saved_channel != "app" or not saved_app:
        return _reject("retract_blocked_route_not_app")
    if app_name is not None and app_name.strip():
        if app_name.strip().lower() != saved_app.lower():
            return _reject("retract_blocked_app_override_forbidden", savedApp=saved_app, requestedApp=app_name.strip())
    cur_cfg = cfg_mod.load_config()
    cur_mode = str((cur_cfg.get("agentWakeModes") or {}).get(exp_agent) or "app").strip().lower()
    cur_app = str(cfg_mod.effective_app_name(exp_agent, None) or "").strip()
    if cur_mode != "app" or not cur_app or cur_app.lower() != saved_app.lower():
        return _reject("retract_blocked_current_route_mismatch", savedApp=saved_app, configuredApp=cur_app, configuredMode=cur_mode)
    eff_app = saved_app

    # 权威原会话核验：确认目标原会话基线一致、未过期且确实零实收
    t_baseline = trec.get("receiptBaseline")
    if not isinstance(baseline, dict) or not baseline.get("available"):
        return _reject("retract_blocked_expired_or_unverifiable_receipt")
    if isinstance(t_baseline, dict) and t_baseline != baseline:
        return _reject("retract_blocked_baseline_mismatch")
    auth_scan = receipt_mod.find_authoritative_matches(
        exp_agent,
        exp_session,
        baseline,
        "",
        adapters,
        expected_sha=norm_full_sha,
        composer_channel=True,
    )
    if not auth_scan.get("available"):
        return _reject(f"retract_blocked_expired_or_unverifiable_receipt:{auth_scan.get('reason') or 'unavailable'}")
    if int(auth_scan.get("count") or 0) > 0:
        return _reject("retract_blocked_already_submitted", authoritativeMatches=auth_scan.get("anchors") or [])

    session_title = adapters._resolve_caller_session_title(exp_agent, exp_session)
    if not session_title:
        return _reject("retract_blocked_missing_app_or_session_title")
    gui_bin = adapters.find_gui_bin()
    if not gui_bin:
        return _reject("missing_gui_bin_or_app")

    cmd = [
        gui_bin, "retract-residue",
        "--receipt-id", rid,
        "--conversation-id", conv_id,
        "--message-id", msg_id,
        "--app", eff_app,
        "--session", session_title,
        "--expected-full-sha256", norm_full_sha,
        "--expected-sha256", norm_res_sha,
        "--expected-text-len", str(expected_residue_len),
        "--expected-top-sha256", norm_top_sha,
        "--expected-paragraph-lengths", ",".join(str(x) for x in expected_paragraph_lengths),
        "--max-age", str(float(max_receipt_age_seconds)),
        "--claim-token", clean_token,
        "--caller-pid", str(os.getpid()),
    ]
    if reauthorized_focus_abort_sha256 is not None:
        cmd += ["--reauthorize-focus-abort", reauthorized_focus_abort_sha256]
        if reauthorized_start_caret:
            cmd.append("--reauthorize-start-caret")
        if visit_in_background is True and not dry_run and window_title is None:
            cmd.append("--visit-in-background")
    if cancel_file is not None:
        cmd += ["--cancel-file", str(cancel_file)]
    if window_title:
        cmd += ["--window", window_title]
    if dry_run:
        cmd.append("--dry-run")

    try:
        if prepared:
            # 原生入口独立验证正文、标记和前缀。私有临时文件只在 RPC 期间存在，不把正文放进进程参数。
            with tempfile.NamedTemporaryFile(dir=home_root(), prefix=".retract-") as payload:
                payload.write(payload_text.encode("utf-8"))
                payload.flush()
                proc = adapters._run(cmd + ["--file", payload.name], timeout=25)
        else:
            proc = adapters._run(cmd, timeout=25)
    except subprocess.TimeoutExpired:
        ro = _retract_read_only_post_inspect(canonical_claim_path, gui_bin, eff_app, window_title)
        return {
            "ok": False,
            "state": "unknown",
            "detail": "retract_gui_timeout_unknown_state",
            "receiptId": rid,
            "conversationId": conv_id,
            "target": f"{exp_agent}:{exp_session}",
            "deleted": False if dry_run else None,
            "verifiedEmpty": False if dry_run else None,
            "mutationUncertain": not dry_run,
            "claimFile": str(canonical_claim_path),
            "readOnlyPostInspect": ro,
        }
    raw_out = (proc.stdout or "").strip()
    parsed: dict[str, Any] = {}
    if raw_out.startswith("{"):
        try:
            obj = json.loads(raw_out)
            if isinstance(obj, dict):
                parsed = obj
        except json.JSONDecodeError:
            parsed = {}
    required_bool_fields = ("ok", "deleted", "verifiedEmpty")
    if not parsed or not all(isinstance(parsed.get(k), bool) for k in required_bool_fields):
        # 底层进程若因参数或绑定前置拒绝（ActionResultDTO 无 deleted/verifiedEmpty 且未建租约且非 dry_run）需核验是否确定未触碰
        if (
            parsed
            and parsed.get("ok") is False
            and isinstance(parsed.get("detail"), str)
            and parsed.get("detail") in {
                "missing_required_retract_proof",
                "missing_claim_token",
                "invalid_expected_paragraph_lengths",
                "app_not_running",
                "retract_blocked_missing_receipt_record",
                "retract_blocked_prepared_dispatch_mismatch",
                "retract_blocked_corrupt_receipt_record",
                "retract_blocked_receipt_id_mismatch",
                "retract_blocked_not_unsubmitted_residue",
                "retract_blocked_receipt_status_not_residue",
                "retract_blocked_already_submitted_or_verified",
                "retract_blocked_unexpected_resend_flag",
                "retract_blocked_conversation_mismatch",
                "retract_blocked_message_id_mismatch",
                "retract_blocked_full_sha256_mismatch",
                "retract_blocked_route_not_app",
                "retract_blocked_app_override_forbidden",
                "retract_blocked_expired_receipt",
            }
            and not canonical_claim_path.exists()
        ):
            return _reject(parsed["detail"], receiptId=rid, conversationId=conv_id, target=f"{exp_agent}:{exp_session}")
        ro = _retract_read_only_post_inspect(canonical_claim_path, gui_bin, eff_app, window_title)
        return {
            "ok": False,
            "state": "unknown",
            "detail": "retract_gui_incomplete_response_unknown_state",
            "returncode": proc.returncode,
            "receiptId": rid,
            "conversationId": conv_id,
            "target": f"{exp_agent}:{exp_session}",
            "deleted": False if dry_run else None,
            "verifiedEmpty": False if dry_run else None,
            "mutationUncertain": not dry_run,
            "claimFile": str(canonical_claim_path),
            "readOnlyPostInspect": ro,
        }
    parsed["receiptId"] = rid
    parsed["conversationId"] = conv_id
    parsed["messageId"] = msg_id
    parsed["target"] = f"{exp_agent}:{exp_session}"
    parsed["claimFile"] = str(canonical_claim_path)
    parsed["authoritativeTargetMatchesAfterBaseline"] = 0
    if parsed.get("state") == "retract_unknown_or_not_empty":
        parsed["mutationUncertain"] = True
        parsed["readOnlyPostInspect"] = _retract_read_only_post_inspect(canonical_claim_path, gui_bin, eff_app, window_title)
    else:
        parsed["mutationUncertain"] = False
    return parsed
