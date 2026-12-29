"""Agent Synapse 核心神经总线：任务登记、绑定、6 态监听、Barrier 并行汇聚与防注入验收。"""
from __future__ import annotations

import fcntl
import json
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Optional

from . import acp_client, adapters, config as cfg_mod, protocol

FINAL_STATUSES = {
    "sending", "unknown", "queued", "woken", "notified", "done", "error",
    "deferred_draft", "deferred_busy", "deferred_window_mismatch", "barrier_waiting",
    "cancelled", "interrupted",
}
PROTECTED_PRUNE_STATUSES = {
    "prepared", "starting", "watching", "working", "sending", "not_queued",
    "barrier_waiting", "deferred_busy", "deferred_draft", "deferred_window_mismatch", "deferred_no_flash",
}
READABLE_RESULT_STATUSES = {
    "done", "queued", "woken", "notified", "not_queued",
    "deferred_draft", "deferred_busy", "deferred_window_mismatch", "deferred_no_flash", "barrier_waiting",
}
WAKE_MODES = ("auto", "app", "desktop", "tui", "cli", "codex_queue", "notify")
MAX_DEPTH = 2


def home_root() -> Path:
    return Path(os.environ.get("SYNAPSE_HOME") or Path.home() / ".agent-synapse").expanduser().resolve()


def dispatches_root() -> Path:
    return home_root() / "dispatches"


def groups_root() -> Path:
    return home_root() / "groups"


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


@contextmanager
def worker_lock(path: Path):
    fd = os.open(path / "worker.lock", os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except BlockingIOError:
            acquired = False
        yield acquired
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
    return {k: v for k, v in task.items() if k not in {"marker", "sha256"}}


def _service_label(key: str) -> str:
    return "local.agent-synapse.watch." + key


def _service_domain() -> str:
    return f"gui/{os.getuid()}"


def _run(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)


def launch_watcher(task: dict[str, Any]) -> None:
    if sys.platform != "darwin":
        raise RuntimeError("macos_required")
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
    for passthrough in ("CODEX_HOME", "AGY_BRAIN_DIR", "CLAUDE_PROJECTS_DIR", "ZCODE_DB_PATH", "SYNAPSE_GUI_BIN"):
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
    service = _service_domain() + "/" + _service_label(key)
    if _run(["launchctl", "print", service]).returncode == 0:
        res = _run(["launchctl", "kickstart", service])
    else:
        res = _run(["launchctl", "bootstrap", _service_domain(), str(plist)])
    if res.returncode != 0:
        raise RuntimeError("launch_failed")


def _parse_xy(raw: Optional[str]) -> Optional[list[float]]:
    if not raw:
        return None
    parts = raw.split(",")
    if len(parts) != 2:
        raise ValueError("invalid_xy")
    return [float(parts[0].strip()), float(parts[1].strip())]


def _load_notice_templates() -> dict[str, str]:
    return json.loads(Path(__file__).with_name("notice.json").read_text(encoding="utf-8"))


def prepare(
    caller_spec: Optional[str],
    target_spec: str,
    body: str,
    wake_mode: str = "auto",
    caller_app: Optional[str] = None,
    caller_window: Optional[str] = None,
    caller_input_xy: Optional[str] = None,
    caller_send_key: str = "return",
    min_idle_seconds: Optional[float] = None,
    idle_timeout_seconds: Optional[float] = None,
    stall_timeout: Optional[float] = None,
    group_id: Optional[str] = None,
    group_size: Optional[int] = None,
    depth: int = 0,
) -> dict[str, Any]:
    allowed = adapters.REGISTRY.names()
    if caller_spec and caller_spec != "auto":
        caller_agent, caller_session = protocol.parse_endpoint(caller_spec, allowed)
    else:
        detected = protocol.detect_caller_endpoint(allowed)
        if not detected:
            raise ValueError("missing_caller_endpoint")
        caller_agent, caller_session = detected

    target_agent, target_session = protocol.parse_endpoint(target_spec, allowed)

    if wake_mode not in WAKE_MODES:
        raise ValueError("invalid_wake_mode")
    if depth < 0 or depth >= MAX_DEPTH:
        raise ValueError("recursion_depth_exceeded")
    if group_id is not None:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", group_id):
            raise ValueError("invalid_group")
        if group_size is None or group_size < 2 or group_size > 32:
            raise ValueError("invalid_group_size")

    clean_body = body.strip()
    if not clean_body or "[synapse:" in clean_body:
        raise ValueError("invalid_prompt_body")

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
    (root / key).mkdir(mode=0o700)

    is_self = (caller_agent == target_agent and caller_session == target_session)
    user_cfg = cfg_mod.load_config()
    eff_min_idle = user_cfg["minIdleSeconds"] if min_idle_seconds is None else max(0.0, float(min_idle_seconds))
    eff_idle_timeout = user_cfg["idleTimeoutSeconds"] if idle_timeout_seconds is None else max(0.0, float(idle_timeout_seconds))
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
        "resolvedWakeMode": adapters.resolve_wake_mode(caller_agent, wake_mode, caller_app, cfg=user_cfg),
        "callerApp": cfg_mod.effective_app_name(caller_agent, caller_app, cfg=user_cfg),
        "callerWindow": caller_window or "",
        "callerInputXY": _parse_xy(caller_input_xy),
        "callerSendKey": caller_send_key,
        "minIdleSeconds": eff_min_idle,
        "idleTimeoutSeconds": eff_idle_timeout,
        "stallTimeout": stall_timeout if (stall_timeout and stall_timeout > 0) else None,
        "groupId": group_id,
        "groupSize": group_size,
        "baseline": baseline,
        "marker": marker,
        "sha256": protocol.digest(full_text),
        "createdAt": int(time.time()),
    }
    save_task(task, "prepared")

    if group_id and group_size:
        gdir = group_folder(group_id)
        with locked(gdir):
            gfile = gdir / "group.json"
            if gfile.is_file():
                gdata = json.loads(gfile.read_text(encoding="utf-8"))
            else:
                gdata = {
                    "groupId": group_id,
                    "groupSize": group_size,
                    "caller": f"{caller_agent}:{caller_session}",
                    "tasks": {},
                    "woken": False,
                    "createdAt": int(time.time()),
                }
            gdata["tasks"][key] = {
                "target": f"{target_agent}:{target_session}",
                "status": "prepared",
                "event": None,
            }
            atomic_write(gfile, (json.dumps(gdata, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))

    return {
        "task": key,
        "marker": marker,
        "from": f"{caller_agent}:{caller_session}",
        "to": f"{target_agent}:{target_session}",
        "selfDispatch": is_self,
        "groupId": group_id,
        "groupSize": group_size,
        "resolvedWakeMode": task["resolvedWakeMode"],
        "status": "prepared",
    }


def _render_single_notice(task: dict[str, Any]) -> str:
    tpl = _load_notice_templates()
    ev = task["event"]
    return tpl["single"].format(
        target=f"{task['targetAgent']}:{task['targetSession']}",
        task=task["task"],
        event=tpl.get(ev, ev),
        anchor=task["binding"]["anchor"],
        reply=task["replySequence"],
    )


def _render_group_notice(gdata: dict[str, Any]) -> str:
    tpl = _load_notice_templates()
    parts = []
    for tid, info in gdata["tasks"].items():
        ev = info.get("event") or info.get("status")
        parts.append(f"{info['target']}({tid[:8]}:{tpl.get(ev, ev)})")
    return tpl["group"].format(
        group=gdata["groupId"],
        total=gdata["groupSize"],
        summary=", ".join(parts),
    )


def _deliver_wake(task: dict[str, Any], custom_message: Optional[str] = None) -> dict[str, Any]:
    try:
        message = custom_message or _render_single_notice(task)
    except Exception as exc:
        save_task(task, "not_queued", issue=type(exc).__name__)
        return public_view(task)
    save_task(task, "sending")
    try:
        receipt = adapters.wake_caller(task, message)
    except Exception as exc:
        save_task(task, "unknown", issue=type(exc).__name__)
        return public_view(task)
    next_status = receipt.pop("status", "unknown")
    if next_status in {"woken", "queued", "notified"}:
        task.pop("issue", None)
        task.pop("detail", None)
    save_task(task, next_status, **receipt)
    # 若属于 Barrier 组且整组唤醒成功，把同组先前处于 barrier_waiting 的成员收口为 done，便于正常归档
    gid = task.get("groupId")
    if gid and next_status in {"woken", "queued", "notified"}:
        _finalize_barrier_siblings(gid, exclude_task_id=task["task"])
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
                    if sib.get("status") == "barrier_waiting":
                        save_task(sib, "done")
            except Exception:
                continue
    except Exception:
        return


def _record_barrier_member_and_maybe_wake(task: dict[str, Any], member_status: str = "done") -> None:
    """将 Barrier 组成员记为终态（done / interrupted / cancelled / error），全部到达终态后唤醒发起方，防止单成员异常卡死整组。"""
    group_id = task.get("groupId")
    if not group_id:
        if member_status == "done":
            _deliver_wake(task)
        else:
            save_task(task, member_status)
        return

    gdir = group_folder(group_id)
    should_wake_group = False
    group_message: Optional[str] = None
    terminal_member_statuses = {"done", "interrupted", "cancelled", "error"}

    with locked(gdir):
        gfile = gdir / "group.json"
        if not gfile.is_file():
            if member_status == "done":
                _deliver_wake(task)
            else:
                save_task(task, member_status)
            return
        gdata = json.loads(gfile.read_text(encoding="utf-8"))
        gdata["tasks"][task["task"]] = {
            "target": f"{task['targetAgent']}:{task['targetSession']}",
            "status": member_status,
            "event": task.get("event") or member_status,
            "replySequence": task.get("replySequence"),
        }
        finished_count = sum(
            1 for v in gdata["tasks"].values()
            if isinstance(v, dict) and v.get("status") in terminal_member_statuses
        )
        if finished_count >= gdata["groupSize"] and not gdata.get("woken"):
            gdata["woken"] = True
            gdata["completedAt"] = int(time.time())
            should_wake_group = True
            group_message = _render_group_notice(gdata)
        atomic_write(gfile, (json.dumps(gdata, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))

    if should_wake_group and group_message is not None:
        _deliver_wake(task, custom_message=group_message)
    elif member_status == "done":
        save_task(task, "barrier_waiting")
    else:
        save_task(task, member_status)


def _complete_with_barrier_or_wake(task: dict[str, Any]) -> None:
    _record_barrier_member_and_maybe_wake(task, member_status="done")


def confirm(key: str, caller_spec: Optional[str] = None, no_launch: bool = False) -> dict[str, Any]:
    allowed = adapters.REGISTRY.names()
    caller_check = protocol.parse_endpoint(caller_spec, allowed) if (caller_spec and caller_spec != "auto") else None
    with locked(task_folder(key)):
        task = load_task(key, caller_check=caller_check)
        status = task["status"]
        if status in FINAL_STATUSES:
            return public_view(task)
        if status == "prepared":
            adapter = adapters.REGISTRY.get(task["targetAgent"])
            task["binding"] = adapter.bind(task)
        if status in {"watching", "starting", "working"}:
            with worker_lock(task_folder(key)) as acquired:
                if not acquired:
                    return public_view(task)
        if no_launch:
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
    with locked(task_folder(key)):
        task = load_task(key)
        if task["status"] in {"starting", "watching", "working"}:
            with worker_lock(task_folder(key)) as acquired:
                task["workerActive"] = not acquired
        return public_view(task)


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
        if task["status"] not in FINAL_STATUSES:
            save_task(task, "cancelled")
        if "binding" in task and sys.platform == "darwin":
            service = _service_domain() + "/" + _service_label(key)
            _run(["launchctl", "bootout", service])
        return public_view(task)


def send_message(
    target_spec: str,
    text: str,
    *,
    mode: str = "auto",
    app_name: Optional[str] = None,
    window_title: Optional[str] = None,
    min_idle_seconds: Optional[float] = None,
    no_flash: bool = False,
) -> dict[str, Any]:
    """向指定 Agent 会话发送一条单向消息或通知（不启动后台监听闭环，复用全部空闲/草稿/错窗硬闸门；no_flash=True 时严格禁止切窗）。"""
    clean_text = (text or "").strip()
    if not clean_text:
        raise ValueError("empty_message")
    allowed = adapters.REGISTRY.names()
    target_agent, target_session = protocol.parse_endpoint(target_spec, allowed)
    user_cfg = cfg_mod.load_config()
    eff_min_idle = user_cfg["minIdleSeconds"] if min_idle_seconds is None else max(0.0, float(min_idle_seconds))
    eff_idle_timeout = float(user_cfg.get("idleTimeoutSeconds", 12.0))
    resolved_mode = adapters.resolve_wake_mode(target_agent, mode, app_name, cfg=user_cfg)
    desc: dict[str, Any] = {
        "task": f"send-{uuid.uuid4().hex[:12]}",
        "callerAgent": target_agent,
        "callerSession": target_session,
        "targetAgent": target_agent,
        "targetSession": target_session,
        "wakeMode": mode,
        "resolvedWakeMode": resolved_mode,
        "callerApp": cfg_mod.effective_app_name(target_agent, app_name, cfg=user_cfg),
        "callerWindow": window_title or "",
        "callerSendKey": "return",
        "minIdleSeconds": eff_min_idle,
        "idleTimeoutSeconds": eff_idle_timeout,
        "noFlash": bool(no_flash),
    }
    receipt = adapters.wake_caller(desc, clean_text)
    return {
        "to": f"{target_agent}:{target_session}",
        "resolvedMode": resolved_mode,
        **receipt,
    }


def wake_retry(key: str) -> dict[str, Any]:
    """针对因用户忙碌(deferred_busy)、草稿保护(deferred_draft)或窗口未匹配(deferred_window_mismatch)退避的任务重新尝试唤醒。
    若该任务属于已完成汇聚的 Barrier 任务组，自动重新渲染整组汇总通知，防止遗漏同组其他任务。
    """
    with locked(task_folder(key)):
        task = load_task(key)
        if task["status"] not in {"deferred_busy", "deferred_draft", "deferred_window_mismatch", "deferred_no_flash", "not_queued"}:
            raise ValueError("task_not_retryable")
        custom_msg: Optional[str] = None
        gid = task.get("groupId")
        if gid:
            gfile = group_folder(gid) / "group.json"
            if gfile.is_file():
                try:
                    gdata = json.loads(gfile.read_text(encoding="utf-8"))
                    tasks_map = gdata.get("tasks") if isinstance(gdata.get("tasks"), dict) else {}
                    done_count = sum(
                        1 for v in tasks_map.values()
                        if isinstance(v, dict) and v.get("status") in {"done", "interrupted", "cancelled", "error"}
                    )
                    if done_count >= int(gdata.get("groupSize") or 0) > 0:
                        custom_msg = _render_group_notice(gdata)
                except Exception:
                    custom_msg = None
        return _deliver_wake(task, custom_message=custom_msg)


def result_of(key: str, caller_spec: Optional[str] = None) -> dict[str, Any]:
    allowed = adapters.REGISTRY.names()
    caller_check = protocol.parse_endpoint(caller_spec, allowed) if (caller_spec and caller_spec != "auto") else None
    with locked(task_folder(key)):
        task = load_task(key, caller_check=caller_check)
        if task["status"] not in READABLE_RESULT_STATUSES:
            raise ValueError("no_confirmed_receipt")
        # 协议直连任务（ACP / CLI / acpx）：校验受保护的 result.txt 哈希完整性
        if task.get("mode") == "protocol":
            res_file = task_folder(key) / "result.txt"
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
        return {
            "task": task["task"],
            "from": f"{task['callerAgent']}:{task['callerSession']}",
            "to": f"{task['targetAgent']}:{task['targetSession']}",
            "event": obs.kind,
            "replySequence": obs.sequence,
            "text": obs.text,
        }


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


def run_protocol_worker(key: str) -> dict[str, Any]:
    """执行已登记的零权限协议任务（ACP JSON-RPC / acpx / 原生 CLI），记录 6 态并可选唤醒发起方。"""
    tdir = task_folder(key)
    with locked(tdir):
        task = load_task(key)
        if task["status"] in FINAL_STATUSES:
            return public_view(task)
        save_task(task, "working", startedWorkingAt=int(time.time()), pid=os.getpid())

    def mark_working() -> None:
        with locked(tdir):
            rec = load_task(key)
            if rec["status"] in {"prepared", "starting", "watching"}:
                save_task(rec, "working", startedWorkingAt=int(time.time()), pid=os.getpid())

    res = acp_client.execute_protocol_prompt(
        agent=task["targetAgent"],
        prompt=task["prompt"],
        transport=task.get("requestedTransport", "auto"),
        acp_cmd=task.get("acpCommand"),
        cwd=task.get("cwd"),
        session_id=task.get("targetSession") or None,
        timeout=float(task.get("timeout", 180.0)),
        on_working=mark_working,
    )

    with locked(tdir):
        rec = load_task(key)
        if rec["status"] == "cancelled":
            return public_view(rec)
        if res.session_id and not rec.get("targetSession"):
            rec["targetSession"] = res.session_id
        rec["transport"] = res.transport
        rec["event"] = "stop" if res.ok else "error"
        rec["replySequence"] = 1
        rec["binding"] = {"anchor": 0, "transport": res.transport}
        if res.ok:
            atomic_write(tdir / "result.txt", res.text.encode("utf-8"))
            rec["resultSha256"] = protocol.digest(res.text)
            if rec.get("background") or rec.get("groupId"):
                _complete_with_barrier_or_wake(rec)
            else:
                save_task(rec, "done", stopReason=res.stop_reason)
        else:
            rec["issue"] = res.error or "protocol_run_failed"
            if rec.get("background") or rec.get("groupId"):
                _complete_with_barrier_or_wake(rec)
            else:
                save_task(rec, "error", issue=rec["issue"], returncode=res.returncode)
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
    wake_mode: str = "notify",
    group_id: Optional[str] = None,
    group_size: Optional[int] = None,
    background: bool = False,
) -> dict[str, Any]:
    """免桌面 App、免 macOS 权限的协议直连派单（ACP / acpx / 原生 CLI）。"""
    target_agent, target_session = _parse_protocol_target(target_spec)
    clean_prompt = (prompt or "").strip()
    if not clean_prompt:
        raise ValueError("empty_prompt")
    if group_id is not None:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", group_id):
            raise ValueError("invalid_group")
        if group_size is None or group_size < 2 or group_size > 32:
            raise ValueError("invalid_group_size")

    allowed = adapters.REGISTRY.names()
    if caller_spec and caller_spec != "auto":
        caller_agent, caller_session = protocol.parse_endpoint(caller_spec, allowed | {target_agent, "mcp", "cli"})
    else:
        detected = protocol.detect_caller_endpoint(allowed)
        caller_agent, caller_session = detected if detected else ("cli", "local")

    key = uuid.uuid4().hex
    root = dispatches_root()
    home_root().mkdir(mode=0o700, parents=True, exist_ok=True)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    _private_dir(root)
    maybe_auto_prune()
    (root / key).mkdir(mode=0o700)

    user_cfg = cfg_mod.load_config()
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
        "cwd": str(Path(cwd or os.getcwd()).expanduser().resolve()),
        "timeout": float(timeout),
        "prompt": clean_prompt,
        "wakeMode": wake_mode,
        "resolvedWakeMode": adapters.resolve_wake_mode(caller_agent, wake_mode, None, cfg=user_cfg),
        "background": bool(background),
        "groupId": group_id,
        "groupSize": group_size,
        "createdAt": int(time.time()),
    }
    save_task(task, "prepared")

    if group_id and group_size:
        gdir = group_folder(group_id)
        with locked(gdir):
            gfile = gdir / "group.json"
            if gfile.is_file():
                gdata = json.loads(gfile.read_text(encoding="utf-8"))
            else:
                gdata = {
                    "groupId": group_id,
                    "groupSize": group_size,
                    "caller": f"{caller_agent}:{caller_session}",
                    "tasks": {},
                    "woken": False,
                    "createdAt": int(time.time()),
                }
            gdata["tasks"][key] = {
                "target": f"{target_agent}:{target_session or 'acp'}",
                "status": "prepared",
                "event": None,
            }
            atomic_write(gfile, (json.dumps(gdata, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))

    if not background:
        return run_protocol_worker(key)

    # 后台异步执行：不依赖 launchd 也能跨平台工作（detached subprocess）
    env = os.environ.copy()
    env["SYNAPSE_HOME"] = str(home_root())
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)
    subprocess.Popen(
        [sys.executable, "-B", "-m", "synapse.cli", "_run_protocol", key],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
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
            items.append(public_view(load_task(sub.name)))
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
    terminal_entries: list[tuple[float, Path, dict[str, Any]]] = []
    if d_root.is_dir():
        for sub in d_root.iterdir():
            if not sub.is_dir() or not re.fullmatch("[a-f0-9]{32}", sub.name):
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
            if st in PROTECTED_PRUNE_STATUSES:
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
            if not dry_run:
                shutil.rmtree(sub, ignore_errors=True)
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

    # 清理已过期或空置的 Barrier groups 目录（若组内仍有受保护/待重试任务，保留 group.json 以防重试丢组信息）
    g_root = groups_root()
    if g_root.is_dir():
        for gsub in g_root.iterdir():
            if not gsub.is_dir():
                continue
            try:
                mtime = gsub.stat().st_mtime
            except OSError:
                continue
            has_protected_member = False
            gfile = gsub / "group.json"
            if gfile.is_file():
                try:
                    gdata = json.loads(gfile.read_text(encoding="utf-8"))
                    for tid in (gdata.get("tasks") or {}).keys():
                        tfile = d_root / tid / "task.json"
                        if tfile.is_file():
                            trec = json.loads(tfile.read_text(encoding="utf-8"))
                            if trec.get("status") in (PROTECTED_PRUNE_STATUSES | {"not_queued"}):
                                has_protected_member = True
                                break
                except Exception:
                    pass
            if has_protected_member:
                continue
            if all_completed or mtime < cutoff:
                freed_bytes += _dir_size_bytes(gsub)
                if not dry_run:
                    shutil.rmtree(gsub, ignore_errors=True)
                removed_groups += 1

    # 清理孤立的 launchd plist（仅匹配本仓命名空间 local.agent-synapse.<32hex>.plist）
    la_dir = Path.home() / "Library/LaunchAgents"
    if la_dir.is_dir():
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
    path = task_folder(key)
    with worker_lock(path) as acquired:
        if not acquired:
            return
        with locked(path):
            task = load_task(key)
            if task["status"] not in {"starting", "watching", "working"}:
                return
            adapter = adapters.REGISTRY.get(task["targetAgent"])
            stall = task.get("stallTimeout")

        def on_ready() -> None:
            with locked(path):
                rec = load_task(key)
                if rec["status"] in FINAL_STATUSES:
                    raise SystemExit
                rec.pop("issue", None)
                if rec["status"] != "working":
                    save_task(rec, "watching", pid=os.getpid())

        def on_working() -> None:
            with locked(path):
                rec = load_task(key)
                if rec["status"] in {"starting", "watching"}:
                    save_task(rec, "working", startedWorkingAt=int(time.time()), pid=os.getpid())

        try:
            obs = protocol.await_terminal(
                watch_paths_fn=lambda: adapter.watch_paths(task),
                observe_fn=lambda: adapter.observe(task),
                on_ready=on_ready,
                on_working=on_working,
                settle_map=settle_map,
                stall_timeout=stall,
            )
        except Exception as exc:
            with locked(path):
                rec = load_task(key)
                if rec["status"] not in FINAL_STATUSES:
                    save_task(rec, "watch_failed", issue=type(exc).__name__)
            raise

        with locked(path):
            rec = load_task(key)
            if rec["status"] not in {"starting", "watching", "working"}:
                return
            if obs.kind == "interrupted":
                rec.update(event="interrupted")
                _record_barrier_member_and_maybe_wake(rec, member_status="interrupted")
                return
            rec.update(event=obs.kind, replySequence=obs.sequence)
            _complete_with_barrier_or_wake(rec)
