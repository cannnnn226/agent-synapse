"""为单个 stdio 连接保留协议和请求顺序，只在空闲边界更换工具执行进程。"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import socket
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional

# 该文件也是隔离子进程入口，加载快照前只允许使用标准库。
_PACKAGE = Path(__file__).resolve().parent
_START_TIMEOUT = 3.0
_POLL_SECONDS = 2.0


def _manifest() -> tuple:
    """空闲轮询只读元数据。保留 mtime 的原子换包和等长改动仍会改变 inode 或 ctime。"""
    entries = []
    for path in [_PACKAGE, *sorted(_PACKAGE.glob("*.py"))]:
        info = path.lstat()
        kind = stat.S_ISDIR if path == _PACKAGE else stat.S_ISREG
        if not kind(info.st_mode) or info.st_uid not in {0, os.getuid()} or info.st_mode & 0o022:
            raise PermissionError("unsafe_package")
        entries.append((path.name, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    return tuple(entries)


class _Sources:
    """一次读取并编译整包，后续相对导入也固定在同一组字节上，完全绕开时间戳 pyc。"""

    def __init__(self, expected: str) -> None:
        self.code = {}
        self.shas = {}
        _manifest()
        for path in sorted(_PACKAGE.glob("*.py")):
            raw = path.read_bytes()
            self.shas[f"synapse/{path.name}"] = hashlib.sha256(raw).hexdigest()
            module = "synapse" if path.name == "__init__.py" else f"synapse.{path.stem}"
            self.code[module] = compile(raw, str(path), "exec", dont_inherit=True)
        payload = "\n".join(f"{key}:{self.shas[key]}" for key in sorted(self.shas))
        if hashlib.sha256(payload.encode()).hexdigest() != expected:
            raise ValueError("source_changed")

    def find_spec(self, fullname, path=None, target=None):
        if fullname == "synapse" or fullname.startswith("synapse."):
            if fullname not in self.code:
                raise ModuleNotFoundError(fullname)
            return importlib.util.spec_from_file_location(
                fullname, self.code[fullname].co_filename, loader=self,
                submodule_search_locations=[] if fullname == "synapse" else None,
            )
        return None

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        exec(self.code[module.__name__], module.__dict__)


def _contract(server) -> dict[str, str]:
    """宿主已缓存 listChanged=false 的工具清单。校验调用契约，原连接保留已公布的描述。"""
    def probe(method, **params):
        return server.handle_rpc_message({"jsonrpc": "2.0", "id": 0, "method": method, "params": params})["result"]

    def digest(obj):
        return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()

    if not callable(server.dispatch_tool) or probe("ping") != {}:
        raise ValueError("ping_failed")
    versions = {}
    for version in server.SUPPORTED_PROTOCOL_VERSIONS:
        init = probe("initialize", protocolVersion=version)
        versions[version] = [init["protocolVersion"], init["capabilities"], init["serverInfo"]["name"]]
    catalog = probe("tools/list")["tools"]
    tools = [{k: v for k, v in tool.items() if k != "description"} for tool in catalog]
    return {"contract": digest([versions, tools]), "catalog": digest(catalog)}


def _write(stream, obj: dict[str, Any]) -> None:
    stream.write(json.dumps(obj, separators=(",", ":")).encode() + b"\n")
    stream.flush()


def _run_worker(fd: int, expected: str) -> None:
    # 私有 socket 与宿主 stdio 完全分离。启动探测不读业务消息、不触发启动恢复或另行登记。
    with socket.socket(fileno=fd) as channel, channel.makefile("rwb") as stream:
        channel.set_inheritable(False)
        sources = _Sources(expected)
        sys.meta_path.insert(0, sources)
        from synapse import mcp_server, runtime_info
        if runtime_info._STARTUP_MODULE_SHAS != sources.shas:
            raise ValueError("source_changed")
        _write(stream, {
            "pid": os.getpid(), "fingerprint": runtime_info._STARTUP_FINGERPRINT,
            "gitHead": runtime_info._STARTUP_GIT_HEAD, "version": mcp_server.__version__,
            "capabilities": runtime_info.CAPABILITIES, **_contract(mcp_server),
        })
        for line in stream:
            request = json.loads(line)
            _write(stream, mcp_server.handle_rpc_message(request))


class _Worker:
    def __init__(self, shas: dict[str, str], contract: dict[str, Any]) -> None:
        from . import runtime_info

        self.shas = shas
        digest = runtime_info.fingerprint_module_shas(shas)
        self.channel, peer = socket.socketpair()
        try:
            with peer:
                self.process = subprocess.Popen(
                    [sys.executable, "-I", "-B", "-S", str(Path(__file__).resolve()), str(peer.fileno()), digest],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    pass_fds=(peer.fileno(),),
                )
            self.stream = self.channel.makefile("rwb")
            # 超时只约束尚未取得任何请求的候选进程。已转发的调用绝不因升级而超时或重试。
            self.channel.settimeout(_START_TIMEOUT)
            hello = json.loads(self.stream.readline())
            self.channel.settimeout(None)
            if (not isinstance(hello, dict) or hello["pid"] != self.process.pid or hello["fingerprint"] != digest
                    or not isinstance(hello["version"], str) or not isinstance(hello["capabilities"], list)
                    or "gitHead" not in hello or self.process.poll() is not None):
                raise ValueError("unverified_worker")
            if hello["contract"] != contract["contract"]:
                raise ValueError("incompatible_contract")
            self.catalog_changed = hello["catalog"] != contract["catalog"]
            self.info = hello
        except BaseException:
            self.close(unactivated=True)
            raise

    def call(self, msg):
        _write(self.stream, msg)
        response = json.loads(self.stream.readline())
        if (not isinstance(response, dict) or response.get("id") != msg["id"]
                or response.get("jsonrpc") != "2.0" or ("result" in response) == ("error" in response)):
            raise ValueError("invalid_worker_response")
        return response

    def close(self, *, unactivated: bool = False) -> None:
        if hasattr(self, "stream"):
            try:
                self.stream.close()
            except OSError:
                pass
        self.channel.close()
        if hasattr(self, "process"):
            try:
                self.process.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                # 只能强制回收从未接过请求的坏候选。已服务过的进程即便失联也要允许它完成清理。
                if unactivated:
                    self.process.kill()
                    self.process.wait()
                else:
                    threading.Thread(target=self.process.wait, name="synapse-mcp-reap", daemon=True).start()


class StdioRuntime:
    """单一请求所有者。持锁范围含完整写回，空闲探测不跨越在途请求。"""

    def __init__(self, recovery: Optional[threading.Thread]) -> None:
        from . import mcp_server, runtime_info

        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.recovery = recovery
        self.contract = _contract(mcp_server)
        self.worker: Optional[_Worker] = None
        self.manifest = None
        self.generation = 0
        self.state = {}
        self.retry_at = 0.0
        self.enabled = os.environ.get("SYNAPSE_DISABLE_MCP_AUTO_REFRESH") != "1"
        self.thread = threading.Thread(target=self._watch, name="synapse-mcp-refresh", daemon=True)
        if self.enabled:
            self.refresh()
            self.thread.start()
        else:
            runtime_info.register_mcp_process()

    def _publish(self, status, pending=None) -> None:
        from . import runtime_info

        state = {
            "state": status, "generation": self.generation, "pendingFingerprint": pending,
            "catalogRefreshPending": bool(self.worker and self.worker.catalog_changed),
            "transportFingerprint": runtime_info._STARTUP_FINGERPRINT,
            "transportModulesChanged": [
                name for name in ("cli", "mcp_runtime", "mcp_server", "runtime_info")
                if self.worker and self.worker.shas.get(f"synapse/{name}.py")
                != runtime_info._STARTUP_MODULE_SHAS.get(f"synapse/{name}.py")
            ],
        }
        if self.state != state:
            if runtime_info.register_mcp_process(worker=self.worker, refresh=state):
                self.state = state
            else:
                self.retry_at = 0

    def _defer(self, pending: str) -> bool:
        from . import bus, runtime_info

        if not self.generation:
            return False
        try:
            if ((self.recovery is None or not self.recovery.is_alive())
                    and not runtime_info._count_active_inflight_tasks(bus.home_root(), strict=True)):
                return False
            reason = "deferred_busy"
        except (OSError, ValueError, RecursionError):
            reason = "deferred_task_state_unknown"
        self.retry_at = 0
        self._publish(reason, pending)
        return True

    def refresh(self) -> None:
        from . import runtime_info

        candidate = None
        pending = None
        try:
            if self.worker is not None and self.worker.process.poll() is not None:
                self.worker.close()
                self.worker = None
            manifest = _manifest()
            if self.worker and self.manifest == manifest and time.monotonic() < self.retry_at:
                return
            self.manifest = manifest
            self.retry_at = float("inf")
            shas = runtime_info.compute_disk_module_shas()
            pending = runtime_info.fingerprint_module_shas(shas)
            if self.worker and shas == self.worker.shas:
                self._publish("current")
                return
            if runtime_info._STARTUP_MODULE_SHAS.keys() - shas.keys() or len(shas) != len(manifest) - 1:
                self._publish("incomplete_package", pending)
                return
            if self._defer(pending):
                return
            candidate = _Worker(shas, self.contract)
            if _manifest() != manifest or runtime_info.compute_disk_module_shas() != shas:
                self.retry_at = 0
                self._publish("source_changed", pending)
                return
            if self._defer(pending):
                return
            old, self.worker = self.worker, candidate
            candidate = None
            self.generation += 1
            self._publish("current")
            if old:
                old.close()
        except (OSError, ValueError, TypeError, KeyError, RecursionError, subprocess.SubprocessError) as exc:
            # 错误详情可能含源码或本地路径，登记只暴露稳定原因。换包后不受退避时间限制。
            code = str(exc) if str(exc) in {"incompatible_contract", "unsafe_package"} else "candidate_failed"
            self.retry_at = time.monotonic() + 30
            self._publish(code, pending)
        finally:
            if candidate:
                candidate.close(unactivated=True)

    def _watch(self) -> None:
        while not self.stop.wait(_POLL_SECONDS):
            if self.lock.acquire(blocking=False):
                try:
                    self.refresh()
                finally:
                    self.lock.release()

    def handle(self, msg):
        from . import mcp_server

        if not self.enabled:
            return mcp_server.handle_rpc_message(msg)
        self.refresh()
        if msg.get("id") is None or msg.get("method") != "tools/call":
            return mcp_server.handle_rpc_message(msg)
        if self.worker is None:
            return {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32603, "message": "worker_unavailable"}}
        try:
            return self.worker.call(msg)
        except (OSError, ValueError, RecursionError):
            # 传输失败时工具可能已经产生副作用。只对原 id 回明确的未知结果，绝不换进程重放。
            self.worker.close()
            self.worker = None
            self._publish("worker_lost")
            return {"jsonrpc": "2.0", "id": msg["id"], "error": {
                "code": -32603, "message": "worker_result_unknown_do_not_retry",
            }}

    def close(self) -> None:
        from . import runtime_info

        self.stop.set()
        if self.enabled:
            self.thread.join()
        if self.worker:
            self.worker.close()
        runtime_info.unregister_mcp_process()


if __name__ == "__main__":
    _run_worker(int(sys.argv[1]), sys.argv[2])
