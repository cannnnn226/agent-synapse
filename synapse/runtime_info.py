"""运行态版本、能力自省与升级后常驻进程过期检测（纯只读、零副作用，不中断进行中任务）。"""
from __future__ import annotations

import atexit
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

from . import __version__

CODE_ROOT = Path(__file__).resolve().parent.parent
PACKAGE_DIR = Path(__file__).resolve().parent

CAPABILITIES: tuple[str, ...] = (
    "runtime_introspection_v1",
    "mcp_worker_rotation_v1",
    "per_position_projection_merge",
    "chromium_indent_readback_verified",
    "retract_verified_residue_v2",
    "prepared_focus_retry_start_caret",
    "start_caret_novalue_string_for_range",
    "receipt_audit_readonly_v1",
    "real_host_evidence_verifier_v1",
    "mcp_only_bridge_17_tools",
    "agy_app_sidecar_v1",
    "agy_app_sidecar_all_sessions_v1",
)


def _sha256_file(path: Path) -> Optional[str]:
    try:
        h = hashlib.sha256()
        with path.open("rb") as fh:
            while True:
                chunk = fh.read(65536)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def compute_disk_module_shas(package_dir: Path = PACKAGE_DIR) -> dict[str, str]:
    out: dict[str, str] = {}
    if not package_dir.is_dir():
        return out
    for path in sorted(package_dir.glob("*.py")):
        if path.is_symlink() or not path.is_file():
            continue
        digest = _sha256_file(path)
        if digest:
            out[f"synapse/{path.name}"] = digest
    return out


def fingerprint_module_shas(shas: dict[str, str]) -> str:
    payload = "\n".join(f"{k}:{shas[k]}" for k in sorted(shas.keys()))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _read_git_head(repo_root: Path = CODE_ROOT) -> Optional[str]:
    try:
        head_file = repo_root / ".git" / "HEAD"
        if not head_file.is_file():
            return None
        raw = head_file.read_text(encoding="utf-8", errors="replace").strip()
        if raw.startswith("ref: "):
            ref_path = repo_root / ".git" / raw[5:].strip()
            if ref_path.is_file():
                sha = ref_path.read_text(encoding="utf-8", errors="replace").strip()
                if re.fullmatch(r"[0-9a-f]{40}", sha):
                    return sha
            packed = repo_root / ".git" / "packed-refs"
            if packed.is_file():
                target_ref = raw[5:].strip()
                for line in packed.read_text(encoding="utf-8", errors="replace").splitlines():
                    if not line or line.startswith("#") or line.startswith("^"):
                        continue
                    parts = line.split(" ", 1)
                    if len(parts) == 2 and parts[1].strip() == target_ref and re.fullmatch(r"[0-9a-f]{40}", parts[0]):
                        return parts[0]
            return None
        if re.fullmatch(r"[0-9a-f]{40}", raw):
            return raw
    except OSError:
        return None
    return None


def _parent_command(ppid: int) -> str:
    if ppid <= 0:
        return ""
    try:
        proc = subprocess.run(
            ["ps", "-o", "command=", "-p", str(ppid)],
            capture_output=True,
            text=True,
            timeout=2,
        )
        return (proc.stdout or "").strip()
    except Exception:
        return ""


def infer_host_hint(parent_cmd: str) -> str:
    low = (parent_cmd or "").lower()
    if "antigravity" in low:
        return "antigravity"
    if "chatgpt" in low or "/codex" in low or "codex " in low:
        return "chatgpt_codex"
    if "claude" in low:
        return "claude"
    if "zcode" in low:
        return "zcode"
    if "cursor" in low:
        return "cursor"
    if "windsurf" in low:
        return "windsurf"
    if "opencode" in low:
        return "opencode"
    if "gemini" in low:
        return "gemini"
    return "unknown"


# 模块首次加载时即固化内存中的源码指纹，后续与磁盘实时哈希比对以发现热改/升级后的常驻过期进程
_STARTUP_MODULE_SHAS: dict[str, str] = compute_disk_module_shas(PACKAGE_DIR)
_STARTUP_FINGERPRINT: str = fingerprint_module_shas(_STARTUP_MODULE_SHAS)
_STARTUP_GIT_HEAD: Optional[str] = _read_git_head(CODE_ROOT)
_STARTUP_EPOCH: int = int(time.time())
_STARTUP_PID: int = os.getpid()
_STARTUP_PPID: int = os.getppid()
_REGISTERED_PATH: Optional[Path] = None


def _runtime_dir(synapse_home: Optional[Path] = None) -> Path:
    base = synapse_home or Path(os.environ.get("SYNAPSE_HOME") or Path.home() / ".agent-synapse").expanduser().resolve()
    return base / "runtime"


def current_process_snapshot(*, package_dir: Path = PACKAGE_DIR, code_root: Path = CODE_ROOT) -> dict[str, Any]:
    disk_shas = compute_disk_module_shas(package_dir)
    disk_fp = fingerprint_module_shas(disk_shas)
    disk_head = _read_git_head(code_root)
    stale_modules: list[str] = []
    for mod in sorted(set(_STARTUP_MODULE_SHAS.keys()) | set(disk_shas.keys())):
        if _STARTUP_MODULE_SHAS.get(mod) != disk_shas.get(mod):
            stale_modules.append(mod)
    parent_cmd = _parent_command(_STARTUP_PPID)
    return {
        "pid": _STARTUP_PID,
        "ppid": _STARTUP_PPID,
        "hostHint": infer_host_hint(parent_cmd),
        "startedAt": _STARTUP_EPOCH,
        "synapseVersion": __version__,
        "codeRoot": str(code_root),
        "loadedGitHead": _STARTUP_GIT_HEAD,
        "diskGitHead": disk_head,
        "loadedFingerprint": _STARTUP_FINGERPRINT,
        "diskFingerprint": disk_fp,
        "loadedVersionVerified": True,
        "stale": bool(stale_modules),
        "staleModules": stale_modules,
        "capabilities": list(CAPABILITIES),
    }


def register_mcp_process(
    synapse_home: Optional[Path] = None, *, worker=None, refresh: Optional[dict[str, Any]] = None,
) -> Optional[Path]:
    """MCP 进程启动时写入仅本人可读写（0600）的运行态自省文件，退出时自动清理。"""
    global _REGISTERED_PATH
    rdir = _runtime_dir(synapse_home)
    try:
        rdir.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = rdir.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            return None
        os.chmod(rdir, 0o700)
    except OSError:
        return None
    parent_cmd = _parent_command(_STARTUP_PPID)
    payload = {
        "version": 1,
        "role": "mcp_server",
        "pid": _STARTUP_PID,
        "ppid": _STARTUP_PPID,
        "hostHint": infer_host_hint(parent_cmd),
        "startedAt": _STARTUP_EPOCH,
        "synapseVersion": __version__,
        "codeRoot": str(CODE_ROOT),
        "loadedGitHead": _STARTUP_GIT_HEAD,
        "loadedFingerprint": _STARTUP_FINGERPRINT,
        "loadedModuleShas": dict(_STARTUP_MODULE_SHAS),
        "capabilities": list(CAPABILITIES),
    }
    if refresh is not None:
        # 登记文件归宿主直连的进程所有，加载版本来自实际处理 tools/call 的子进程握手。
        payload.update(version=2, autoRefresh=refresh, workerPid=None)
        if worker is not None:
            payload.update(
                workerPid=worker.process.pid, loadedFingerprint=worker.info["fingerprint"],
                loadedModuleShas=worker.shas, loadedGitHead=worker.info["gitHead"],
                synapseVersion=worker.info["version"], capabilities=worker.info["capabilities"],
            )
        else:
            payload.update(loadedFingerprint=None, loadedModuleShas={}, loadedGitHead=None, capabilities=[])
    target = rdir / f"mcp-{_STARTUP_PID}.json"
    tmp = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=rdir, delete=False) as out:
            tmp = Path(out.name)
            json.dump(payload, out, ensure_ascii=False, indent=2)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, target)
        if _REGISTERED_PATH is None:
            atexit.register(unregister_mcp_process)
        _REGISTERED_PATH = target
        return target
    except OSError:
        try:
            if tmp:
                tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return None


def unregister_mcp_process() -> None:
    global _REGISTERED_PATH
    p = _REGISTERED_PATH
    _REGISTERED_PATH = None
    if p is None:
        return
    try:
        if p.is_file():
            obj = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(obj, dict) and obj.get("pid") == os.getpid():
                p.unlink(missing_ok=True)
    except Exception:
        pass


def _list_live_mcp_os_processes() -> list[dict[str, Any]]:
    try:
        proc = subprocess.run(
            ["ps", "-axo", "pid=,ppid=,lstart=,command="],
            capture_output=True,
            text=True,
            timeout=3,
        )
    except Exception:
        return []
    rows: list[dict[str, Any]] = []
    # macOS lstart format: "Fri Jan  1 20:49:28 2027" (5 whitespace-separated fields)
    pattern = re.compile(r"^\s*(\d+)\s+(\d+)\s+([A-Z][a-z]{2}\s+[A-Z][a-z]{2}\s+\d+\s+\d{2}:\d{2}:\d{2}\s+\d{4})\s+(.*)$")
    for line in (proc.stdout or "").splitlines():
        m = pattern.match(line)
        if not m:
            continue
        pid, ppid, lstart_str, cmd = int(m.group(1)), int(m.group(2)), m.group(3), m.group(4)
        if not re.match(r"^(?:[^\n]*?/)?python[.\d]*\s+(?:-\S+\s+)*-m\s+synapse\.cli\s+mcp(?:\s|$)", cmd, re.I):
            continue
        started_epoch: Optional[int] = None
        try:
            started_epoch = int(time.mktime(time.strptime(lstart_str, "%a %b %d %H:%M:%S %Y")))
        except ValueError:
            started_epoch = None
        parent_cmd = _parent_command(ppid)
        rows.append({
            "pid": pid,
            "ppid": ppid,
            "hostHint": infer_host_hint(parent_cmd),
            "startedAtText": lstart_str,
            "startedAt": started_epoch,
            "command": cmd,
        })
    return rows


def _count_active_inflight_tasks(synapse_home: Path, *, strict: bool = False) -> int:
    """异常记录不能作为空闲证据。切换前严格检查，普通只读诊断仍兼容历史损坏记录。"""
    disp = synapse_home / "dispatches"
    try:
        entries = list(disp.iterdir())
    except FileNotFoundError:
        return 0
    except OSError:
        if strict:
            raise
        return 0
    active = 0
    for sub in entries:
        try:
            if not sub.is_dir():
                continue
            tfile = sub / "task.json"
            if sub.is_symlink() or not stat.S_ISREG(tfile.lstat().st_mode):
                raise ValueError("unsafe_task")
            obj = json.loads(tfile.read_text(encoding="utf-8"))
            if not isinstance(obj, dict) or not isinstance(obj.get("status"), str):
                raise ValueError("invalid_task")
        except FileNotFoundError:
            continue
        except (ValueError, OSError, RecursionError):
            if strict:
                raise
            continue
        if obj.get("archivedAt") is None and (
            obj["status"] in {"watching", "sending", "waiting_target", "starting", "working", "barrier_waiting"}
            or obj.get("deliveryState") == "waiting_target"
            or isinstance(obj.get("inFlightAttempt"), dict)
        ):
            active += 1
    return active


def _verified_registration(cand, pid, ppid) -> bool:
    """校验登记内容与存活的执行进程，不能凭旧登记或磁盘版本认定换代成功。"""
    if not (isinstance(cand, dict) and cand.get("role") == "mcp_server" and cand.get("pid") == pid
            and (not ppid or cand.get("ppid") == ppid) and isinstance(cand.get("capabilities"), list)):
        return False
    shas = cand.get("loadedModuleShas")
    if not isinstance(shas, dict) or not shas or fingerprint_module_shas(shas) != cand.get("loadedFingerprint"):
        return False
    if cand.get("version") == 1:
        return True
    worker_pid = cand.get("workerPid")
    if (cand.get("version") != 2 or not isinstance(cand.get("autoRefresh"), dict)
            or type(worker_pid) is not int or worker_pid <= 0):
        return False
    if worker_pid == _STARTUP_PID:
        return pid == _STARTUP_PPID and cand["loadedFingerprint"] == _STARTUP_FINGERPRINT
    proc = subprocess.run(
        ["ps", "-p", str(worker_pid), "-o", "ppid=,command="],
        capture_output=True, text=True, timeout=2,
    )
    fields = proc.stdout.strip().split(maxsplit=1)
    return bool(len(fields) == 2 and fields[0] == str(pid)
                and "mcp_runtime.py " in fields[1] and fields[1].endswith(cand["loadedFingerprint"]))


def inspect_gui_daemon_runtime(gui_bin: Optional[str]) -> dict[str, Any]:
    app_bin = Path("/Applications/AgentSynapse.app/Contents/MacOS/synapse-gui")
    dist_app_bin = CODE_ROOT / "dist" / "AgentSynapse.app" / "Contents" / "MacOS" / "synapse-gui"
    out: dict[str, Any] = {
        "installedAppBin": str(app_bin) if app_bin.is_file() else None,
        "installedAppSha256": _sha256_file(app_bin) if app_bin.is_file() else None,
        "distAppSha256": _sha256_file(dist_app_bin) if dist_app_bin.is_file() else None,
        "distMatchesInstalled": None,
        "daemonReachable": False,
        "daemonIntrospection": "unavailable",
        "daemonPid": None,
        "daemonStartedAt": None,
        "daemonLoadedBinarySha256": None,
        "daemonOnDiskBinarySha256": None,
        "daemonStale": None,
        "daemonCapabilities": [],
    }
    if out["installedAppSha256"] and out["distAppSha256"]:
        out["distMatchesInstalled"] = out["installedAppSha256"] == out["distAppSha256"]
    if not gui_bin:
        return out
    try:
        proc = subprocess.run([gui_bin, "runtime-info"], capture_output=True, text=True, timeout=5)
        raw = (proc.stdout or "").strip()
        if proc.returncode == 0 and raw.startswith("{"):
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and parsed.get("action") == "runtime-info":
                out["daemonReachable"] = True
                out["daemonIntrospection"] = "verified_rpc"
                out["daemonPid"] = parsed.get("pid")
                out["daemonStartedAt"] = parsed.get("startedAt")
                out["daemonLoadedBinarySha256"] = parsed.get("loadedBinarySha256")
                out["daemonOnDiskBinarySha256"] = parsed.get("onDiskBinarySha256")
                out["daemonStale"] = parsed.get("stale")
                out["daemonCapabilities"] = list(parsed.get("capabilities") or [])
                return out
        # 兼容旧版尚无 runtime-info 的常驻守护：如实标注 legacy，绝不冒充已核验加载版本
        out["daemonIntrospection"] = "legacy_daemon_without_runtime_info"
    except Exception:
        out["daemonIntrospection"] = "probe_failed"
    return out


def inspect_runtime_health(
    *,
    include_gui: bool = True,
    synapse_home: Optional[Path] = None,
    package_dir: Path = PACKAGE_DIR,
    code_root: Path = CODE_ROOT,
    os_processes: Optional[list[dict[str, Any]]] = None,
    gui_bin: Optional[str] = None,
) -> dict[str, Any]:
    """零副作用运行态自省：比较内存加载指纹与磁盘源码、扫描全机常驻 MCP 进程并检测版本混用与升级过期。"""
    home = synapse_home or Path(os.environ.get("SYNAPSE_HOME") or Path.home() / ".agent-synapse").expanduser().resolve()
    rdir = _runtime_dir(home)
    disk_shas = compute_disk_module_shas(package_dir)
    disk_fp = fingerprint_module_shas(disk_shas)
    newest_py_mtime = 0.0
    if package_dir.is_dir():
        for pyf in package_dir.glob("*.py"):
            try:
                newest_py_mtime = max(newest_py_mtime, pyf.stat().st_mtime)
            except OSError:
                pass

    cur = current_process_snapshot(package_dir=package_dir, code_root=code_root)
    live_procs = _list_live_mcp_os_processes() if os_processes is None else list(os_processes)

    resident: list[dict[str, Any]] = []
    seen_fingerprints: set[str] = set()
    stale_count = 0
    unverified_legacy_count = 0
    unverified_registration_count = 0

    for pinfo in live_procs:
        pid = int(pinfo["pid"])
        ppid = int(pinfo.get("ppid") or 0)
        started_at = pinfo.get("startedAt")
        reg_file = rdir / f"mcp-{pid}.json"
        reg_obj: Optional[dict[str, Any]] = None
        has_registration = reg_file.exists() or reg_file.is_symlink()
        if has_registration:
            try:
                info = reg_file.lstat()
                if stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077:
                    cand = json.loads(reg_file.read_text(encoding="utf-8"))
                    if _verified_registration(cand, pid, ppid):
                        reg_obj = cand
            except Exception:
                reg_obj = None

        if reg_obj is not None:
            loaded_shas = reg_obj.get("loadedModuleShas") if isinstance(reg_obj.get("loadedModuleShas"), dict) else {}
            loaded_fp = str(reg_obj.get("loadedFingerprint") or "")
            stale_mods = [
                m for m in sorted(set(loaded_shas.keys()) | set(disk_shas.keys()))
                if loaded_shas.get(m) != disk_shas.get(m)
            ]
            is_stale = bool(stale_mods) or (bool(loaded_fp) and loaded_fp != disk_fp)
            if is_stale:
                stale_count += 1
            if loaded_fp:
                seen_fingerprints.add(loaded_fp)
            resident.append({
                "pid": pid,
                "ppid": ppid,
                "hostHint": reg_obj.get("hostHint") or pinfo.get("hostHint") or "unknown",
                "startedAt": reg_obj.get("startedAt") or started_at,
                "introspectionStatus": "instrumented_verified",
                "loadedVersionVerified": True,
                "loadedGitHead": reg_obj.get("loadedGitHead"),
                "loadedFingerprint": loaded_fp,
                "stale": is_stale,
                "staleModules": stale_mods,
                "capabilities": list(reg_obj.get("capabilities") or []),
                "workerPid": reg_obj.get("workerPid"),
                "autoRefresh": reg_obj.get("autoRefresh"),
                "isCurrentProcess": _STARTUP_PID in (pid, reg_obj.get("workerPid")),
            })
        elif pid == _STARTUP_PID:
            if cur["stale"]:
                stale_count += 1
            seen_fingerprints.add(cur["loadedFingerprint"])
            resident.append({
                "pid": pid,
                "ppid": ppid,
                "hostHint": cur["hostHint"],
                "startedAt": cur["startedAt"],
                "introspectionStatus": "in_process_verified",
                "loadedVersionVerified": True,
                "loadedGitHead": cur["loadedGitHead"],
                "loadedFingerprint": cur["loadedFingerprint"],
                "stale": cur["stale"],
                "staleModules": cur["staleModules"],
                "capabilities": cur["capabilities"],
                "isCurrentProcess": True,
            })
        else:
            # 旧版未接入自省注册的常驻 MCP：绝不凭 PID/mtime 冒充已核验内存代码，仅如实标明未核验及时间线风险
            if has_registration:
                unverified_registration_count += 1
            else:
                unverified_legacy_count += 1
            suspected = bool(started_at is not None and newest_py_mtime > float(started_at))
            resident.append({
                "pid": pid,
                "ppid": ppid,
                "hostHint": pinfo.get("hostHint") or "unknown",
                "startedAt": started_at,
                "startedAtText": pinfo.get("startedAtText"),
                "introspectionStatus": "registration_unverified" if has_registration else "legacy_uninstrumented",
                "loadedVersionVerified": False,
                "loadedGitHead": None,
                "loadedFingerprint": None,
                "stale": None,
                "suspectedStaleByStartTime": suspected,
                "staleModules": [],
                "capabilities": [],
                "isCurrentProcess": False,
            })

    gui_info: Optional[dict[str, Any]] = None
    if include_gui:
        if gui_bin is None:
            from . import adapters
            gui_bin = adapters.find_gui_bin()
        gui_info = inspect_gui_daemon_runtime(gui_bin)

    active_tasks = _count_active_inflight_tasks(home)
    mixed_versions = (
        len(seen_fingerprints) > 1
        or (len(seen_fingerprints) >= 1 and unverified_legacy_count + unverified_registration_count > 0)
        or (stale_count > 0 and any(r.get("stale") is False for r in resident))
        or bool(gui_info and gui_info.get("daemonStale") is True)
        or bool(gui_info and gui_info.get("distMatchesInstalled") is False)
    )

    refreshes = [r["autoRefresh"] for r in resident if isinstance(r.get("autoRefresh"), dict)]
    current = next((r for r in resident if r["isCurrentProcess"]), {})
    if current.get("workerPid") == _STARTUP_PID:
        cur.update(transportPid=current["pid"], hostHint=current["hostHint"], autoRefresh=current["autoRefresh"])
    if active_tasks > 0 or any(r.get("state") == "deferred_busy" for r in refreshes):
        refresh_safety = "busy_do_not_interrupt"
        refresh_guidance = "Wait for active work to finish. Compatible workers refresh automatically when idle."
    elif any(r.get("state") == "deferred_task_state_unknown" for r in refreshes):
        refresh_safety = "task_state_unknown_do_not_interrupt"
        refresh_guidance = "Check task records. Worker rotation is deferred until the idle state can be verified."
    elif any(r.get("state") in {"candidate_failed", "incomplete_package", "unsafe_package"} for r in refreshes):
        refresh_safety = "update_failed_kept_previous"
        refresh_guidance = "Check the local package. The previous worker remains active."
    elif (stale_count > 0 or unverified_legacy_count + unverified_registration_count > 0
          or any(r.get("catalogRefreshPending") for r in refreshes)
          or (gui_info and gui_info.get("daemonStale") is True)):
        refresh_safety = "idle_host_reconnect_recommended"
        refresh_guidance = "Reconnect legacy or incompatible MCP sessions when idle. Check the GUI daemon separately."
    else:
        refresh_safety = "up_to_date"
        refresh_guidance = "No stale runtime detected."

    return {
        "readOnly": True,
        "checkedAt": int(time.time()),
        "diskFingerprint": disk_fp,
        "diskGitHead": _read_git_head(code_root),
        "currentProcess": cur,
        "residentMcpProcesses": resident,
        "residentSummary": {
            "total": len(resident),
            "verifiedCurrent": sum(1 for r in resident if r.get("loadedVersionVerified") and r.get("stale") is False),
            "verifiedStale": stale_count,
            "legacyUninstrumented": unverified_legacy_count,
            "unverifiedRegistrations": unverified_registration_count,
            "workerRotationEnabled": len(refreshes),
        },
        "guiDaemon": gui_info,
        "mixedVersionDetected": mixed_versions,
        "activeInFlightTasks": active_tasks,
        "workerRotationSupported": bool(current.get("autoRefresh")),
        "hotReloadSupported": False,
        "hotReloadBlockedReason": "python_stdio_mcp_shares_locks_closures_and_inflight_threads",
        "refreshSafety": refresh_safety,
        "refreshGuidance": refresh_guidance,
    }
