"""管理单个 Antigravity Sidecar。旧登记仅绑定原会话，全会话授权须显式启用。"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import time
from contextlib import contextmanager, suppress
from typing import Any, Callable, NamedTuple
import uuid

from .config import home_root

_ID = re.compile(r"agent-synapse-[0-9a-f]{16}")
_BINDING = "agy-sidecar.json"
_ID_ENV = "SYNAPSE_AGY_SIDECAR_ID"
_ERRORS = (OSError, ValueError, RuntimeError)
_HOST_METADATA = {"projectId", "schemaVersion", "resolvedPermissions"}


def _result(reason: str, *, ok: bool = False, selected: bool = True,
            session: str = "", name: str = "") -> dict[str, Any]:
    return {"ok": ok, "reason": reason, "selected": selected, "sessionId": session,
            "sidecarId": name, "enabled": reason == "enabled"}


def _valid_session(sid: Any) -> bool:
    if not isinstance(sid, str):
        return False
    try:
        value = uuid.UUID(sid)
        return bool(value.int) and str(value) == sid
    except ValueError:
        return False


def _encode(obj: dict) -> bytes:
    return (json.dumps(obj, sort_keys=True, indent=2) + "\n").encode()


def _fingerprint(content: bytes, sid: str) -> str:
    # 把授权范围和清单一起核对。旧登记只接受 UUID，修改范围字段不能扩大原有授权。
    scope = sid.encode() if sid else b"scope:all"
    return hashlib.sha256(scope + b"\0" + content).hexdigest()


def _manifest(root: Path, name: str, *, python: str, safe_path: bool) -> bytes:
    # App 没有交互式 shell 的 PATH。源码与安装入口都以实际导入的包为准。
    package_root = Path(__file__).resolve().parent.parent
    args = ["-B", "-s", "-S", "-m", "synapse.agy_sidecar"]
    env = {"SYNAPSE_HOME": str(root), _ID_ENV: name}
    if safe_path:
        args.insert(0, "-P")
        env["PYTHONPATH"] = str(package_root)
    else:
        # 旧版 Python 的 -m 优先从工作目录导入。用同一进程切到可信目录后再执行，
        # 避免宿主当前打开的项目提供同名模块。路径作为独立参数传入。
        args = ["-IBS", "-c", "import os,sys; os.chdir(sys.argv[1]); "
                "os.execv(sys.executable,[sys.executable,'-E',*sys.argv[2:]])", str(package_root), *args]
    return _encode({"display_name": "Agent Synapse", "command": python,
                    "args": args, "env": env})


def _directory(path: Path, *, create: bool = False) -> None:
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    meta = path.lstat()
    if not stat.S_ISDIR(meta.st_mode) or meta.st_uid != os.geteuid() or meta.st_mode & 0o022:
        raise PermissionError("unsafe_directory")


def _host_dir(*, create: bool = False) -> Path:
    base = Path.home()
    for part in (".gemini", "config", "sidecars"):
        base /= part
        _directory(base, create=create)
    return base


@contextmanager
def _locked(*, create: bool = False):
    # 以目录为锁，不遗留锁文件。状态查询和撤销未登记项也不创建任何目录。
    raw = Path(os.environ.get("SYNAPSE_HOME") or Path.home() / ".agent-synapse").expanduser()
    if raw.is_symlink():
        raise PermissionError("unsafe_synapse_home")
    root = home_root()
    if root.is_relative_to(Path.home().resolve() / ".gemini/config"):
        raise PermissionError("unsafe_synapse_home")
    try:
        _directory(root, create=create)
    except FileNotFoundError:
        if create:
            raise
        yield root
        return
    with _directory_lock(root):
        yield root


@contextmanager
def _directory_lock(path: Path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        # 查询也在 App 派单的写前路径上。并发更新中的登记不能无限阻塞派单，
        # 也不能因为锁忙而被当作“从未登记”并回退输入框。
        deadline = time.monotonic() + 0.25
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.005)
        yield
    finally:
        os.close(fd)


class _Snapshot(NamedTuple):
    raw: bytes
    inode: int
    mode: int


def _read(path: Path, *, private: bool = True) -> _Snapshot:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        meta = os.fstat(fd)
        if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.geteuid() or meta.st_nlink != 1
                or meta.st_mode & (0o077 if private else 0o022)):
            raise PermissionError("unsafe_file")
        raw = f.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ValueError("oversize_file")
        return _Snapshot(raw, meta.st_ino, meta.st_mode & 0o777)


def _object(pairs: list) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate_key")
    return obj


def _invalid_number(value: str) -> None:
    raise ValueError("invalid_json_number")


def _host_config(directory: Path, name: str) -> tuple[dict, _Snapshot | None]:
    try:
        snapshot = _read(directory.parent / "config.json", private=False)
    except FileNotFoundError:
        return {}, None
    config = json.loads(snapshot.raw, object_pairs_hook=_object, parse_constant=_invalid_number)
    entries = config.get("sidecars", {}) if isinstance(config, dict) else None
    entry = entries.get(name, {}) if isinstance(entries, dict) else None
    if not isinstance(entry, dict) or not isinstance(entry.get("enabled", False), bool):
        raise ValueError("invalid_host_config")
    return config, snapshot


def _host_enabled(directory: Path, name: str) -> bool:
    config, _ = _host_config(directory, name)
    return config.get("sidecars", {}).get(name, {}).get("enabled") is True


def _publish(path: Path, content: bytes, *, replace: _Snapshot | None = None,
             validate: Callable[[], None] | None = None) -> int:
    # 新文件排他发布。仅宿主配置允许替换，宿主不参与目录锁，提交前复核内容和文件身份。
    if len(content) > 1024 * 1024:
        raise ValueError("oversize_file")
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(content)
            f.flush()
            if replace is not None and not replace.mode & 0o200:
                raise PermissionError("read_only_host_config")
            os.fchmod(fd, replace.mode if replace else 0o600)
            os.fsync(fd)
            inode = os.fstat(fd).st_ino
        if validate is not None:
            validate()
        _directory(path.parent)
        if replace is None:
            os.link(tmp, path)
        else:
            if _read(path, private=False) != replace:
                raise ValueError("host_config_changed")
            os.replace(tmp, path)
            tmp = None
        return inode
    finally:
        if tmp is not None:
            os.unlink(tmp)


def _update_host(directory: Path, root: Path, name: str, *, enable: bool, fresh: bool = False) -> bool:
    """仅更改本登记的开关。返回是否完整清理，意外扩展字段留给用户处理。"""
    config, snapshot = _host_config(directory, name)
    entries = config.setdefault("sidecars", {})
    if fresh and name in entries:
        raise ValueError("host_entry_changed")
    entry = entries.get(name, {})
    if enable:
        if entry.get("enabled") is True:
            return True
        entries[name] = dict(entry, enabled=True)
    elif set(entry) - _HOST_METADATA - {"enabled"}:
        if "enabled" not in entry:
            return False
        del entry["enabled"]
    elif name in entries:
        del entries[name]
    else:
        return True

    def verify_ownership() -> None:
        # 临时文件落盘期间可能有宿主或用户改动清单。撤销时已先删除清单和本地授权。
        if enable:
            current, _ = _binding(root)
            if current.get("sidecarId") != name or current.get("scope") != "all":
                raise ValueError("registration_changed")
            _owned(_host_dir(), root, current)
        elif os.path.lexists(directory / name / "sidecar.json"):
            raise ValueError("foreign_manifest")

    content = (json.dumps(config, ensure_ascii=False, allow_nan=False, indent=2) + "\n").encode()
    _publish(directory.parent / "config.json", content, replace=snapshot, validate=verify_ownership)
    return enable or name not in entries


def _binding(root: Path) -> tuple[dict, _Snapshot | None]:
    try:
        snapshot = _read(root / _BINDING)
    except FileNotFoundError:
        return {}, None
    data = json.loads(snapshot.raw, object_pairs_hook=_object)
    keys = {"sidecarId", "sessionId", "inode", "sha256"}
    if (not isinstance(data, dict)
            or not ((set(data) == keys and _valid_session(data["sessionId"]))
                    or (set(data) == keys | {"scope"} and data["scope"] == "all"
                        and data["sessionId"] == ""))
            or not _ID.fullmatch(str(data["sidecarId"]))
            or type(data["inode"]) is not int or not re.fullmatch("[0-9a-f]{64}", str(data["sha256"]))):
        raise ValueError("invalid_binding")
    return data, snapshot


def _owned(directory: Path, root: Path, binding: dict) -> Path:
    folder = directory / binding["sidecarId"]
    _directory(folder)
    path = folder / "sidecar.json"
    snapshot = _read(path)
    raw = snapshot.raw
    if (snapshot.inode != binding["inode"]
            or _fingerprint(raw, binding["sessionId"]) != binding["sha256"]):
        raise ValueError("foreign_manifest")
    # 控制台、MCP 和宿主可以使用不同的 Python。以登记时的绝对命令核验，
    # 不因查询端解释器改变而丢失登记，仍逐字节核对包路径和启动参数。
    manifest = json.loads(raw)
    python = manifest.get("command") if isinstance(manifest, dict) else None
    if not isinstance(python, str) or not os.path.isabs(python):
        raise ValueError("invalid_manifest")
    safe_path = isinstance(manifest.get("env"), dict) and "PYTHONPATH" in manifest["env"]
    if raw != _manifest(root, binding["sidecarId"], python=python, safe_path=safe_path):
        raise ValueError("foreign_manifest")
    return path


def _inspect(root: Path) -> dict:
    binding, _ = _binding(root)
    if not binding:
        # 本地绑定丢失时，保留此前选择通道的证据，禁止静默回落到桌面代输。
        try:
            for folder in _host_dir().iterdir():
                if _ID.fullmatch(folder.name) and os.path.lexists(folder / "sidecar.json"):
                    return _result("binding_missing", name=folder.name)
        except FileNotFoundError:
            pass
        return _result("not_registered", ok=True, selected=False)

    name, sid = binding["sidecarId"], binding["sessionId"]
    state = _result("manifest_mismatch", name=name, session=sid)
    if binding.get("scope") == "all":
        state["scope"] = "all"
    try:
        directory = _host_dir()
        _owned(directory, root, binding)
    except _ERRORS:
        return state
    try:
        enabled = _host_enabled(directory, name)
    except _ERRORS:
        return dict(state, reason="host_config_invalid")
    return dict(state, reason="enabled" if enabled else "host_disabled", ok=True, enabled=enabled)


def status() -> dict[str, Any]:
    """只读检查两份登记及宿主开关，不探测进程，也不启动宿主。"""
    try:
        with _locked() as root:
            return _inspect(root)
    except _ERRORS:
        return _result("registration_unreadable")


def active_session() -> str:
    state = status()
    # 已被撤销的旧宿主进程即使还在运行，也不能沿用同一会话的新登记。
    if state["enabled"] and os.environ.get(_ID_ENV, state["sidecarId"]) == state["sidecarId"]:
        return "*" if state.get("scope") == "all" else state["sessionId"]
    return ""


def register(session_id: str) -> dict[str, Any]:
    """只接受显式确认的完整会话 ID。变更目标须先撤销，再由用户重新启用。"""
    if not _valid_session(session_id):
        return dict(status(), ok=False, reason="invalid_session_id")
    try:
        with _locked(create=True) as root:
            current = _inspect(root)
            if current["selected"]:
                if current["ok"] and current["sessionId"] != session_id:
                    return dict(current, ok=False, reason="already_registered")
                return current

            directory = _host_dir(create=True)
            # 不同 SYNAPSE_HOME 也可能共享同一宿主。发布前在宿主目录锁内复查。
            with _directory_lock(directory):
                current = _inspect(root)
                if current["selected"]:
                    return current
                return _install(directory, root, session_id)
    except _ERRORS:
        return dict(status(), ok=False, reason="registration_failed")


def enable_all(*, expected_id: str | None = None) -> dict[str, Any]:
    """调用方已确认 App 路由和全会话身份授权。旧的单会话登记须另行撤销。"""
    try:
        with _locked(create=expected_id is None) as root:
            current = _inspect(root)
            if expected_id is not None and (not expected_id or current["sidecarId"] != expected_id):
                return dict(current, ok=False, reason="registration_changed")
            if not current["ok"]:
                return current
            if current["selected"] and current.get("scope") != "all":
                return dict(current, ok=False, reason="already_registered")
            if current["enabled"]:
                return current
            directory = _host_dir(create=True)
            with _directory_lock(directory):
                latest = _inspect(root)
                if current != latest:
                    return dict(latest, ok=False, reason="registration_changed")
                if not current["selected"]:
                    return _install(directory, root, None)
                _update_host(directory, root, current["sidecarId"], enable=True)
                return _inspect(root)
    except _ERRORS:
        return dict(status(), ok=False, reason="registration_failed")


def _install(directory: Path, root: Path, session_id: str | None) -> dict:
    # 不能借旧登记残留的 enabled=true 让新会话自动获得以用户身份发送的权限。
    name = "agent-synapse-" + uuid.uuid4().hex[:16]
    config, _ = _host_config(directory, name)
    entries = config.get("sidecars", {})
    if name in entries and (session_id is None or entries[name].get("enabled")):
        return _result("prior_host_approval", selected=False)
    folder = directory / name
    folder.mkdir(mode=0o700)
    path = folder / "sidecar.json"
    content = _manifest(root, name, python=sys.executable, safe_path=sys.version_info >= (3, 11))
    binding = {}
    local_inode = None
    try:
        inode = _publish(path, content)
        binding = {"sidecarId": name, "sessionId": session_id or "",
                   "inode": inode, "sha256": _fingerprint(content, session_id or "")}
        if session_id is None:
            binding["scope"] = "all"
        raw = _encode(binding)
        local_inode = _publish(root / _BINDING, raw)
        if session_id is None:
            # 最后才打开宿主开关。写入失败只清理仍属于这一次操作的文件。
            _update_host(directory, root, name, enable=True, fresh=True)
    except _ERRORS:
        if local_inode is not None:
            with suppress(*_ERRORS):
                if _read(root / _BINDING) == _Snapshot(raw, local_inode, 0o600):
                    (root / _BINDING).unlink()
        if binding:
            with suppress(*_ERRORS):
                _owned(directory, root, binding).unlink()
        with suppress(OSError):
            folder.rmdir()
        raise
    return _inspect(root)


def unregister(*, expected_id: str | None = None) -> dict[str, Any]:
    """先撤销本地能力。只清理仍与登记时内容和文件身份一致的清单。"""
    try:
        with _locked() as root:
            binding, snapshot = _binding(root)
            if expected_id is not None and binding.get("sidecarId") != expected_id:
                return dict(_inspect(root), ok=False, reason="registration_changed")
            if not binding:
                return _inspect(root)
            if _read(root / _BINDING) != snapshot:
                return dict(_inspect(root), ok=False, reason="registration_changed")
            (root / _BINDING).unlink()
            name = binding["sidecarId"]
            try:
                directory = _host_dir()
                with _directory_lock(directory):
                    path = _owned(directory, root, binding)
                    path.unlink()
                    with suppress(OSError):
                        path.parent.rmdir()
                    if binding.get("scope") == "all":
                        try:
                            if _update_host(directory, root, name, enable=False):
                                return _result("unregistered", ok=True, selected=False)
                        except _ERRORS:
                            pass
                        return _result("revoked_host_config_preserved", ok=True, selected=False, name=name)
            except FileNotFoundError:
                if binding.get("scope") == "all":
                    return _result("revoked_host_config_preserved", ok=True, selected=False, name=name)
            except _ERRORS:
                return _result("revoked_manifest_preserved", ok=True, name=name)
            return _result("unregistered", ok=True, selected=False)
    except _ERRORS:
        return dict(status(), ok=False, reason="unregister_failed")
