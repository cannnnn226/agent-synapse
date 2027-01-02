"""复用真实 stdio 客户端和隔离 HOME，在源码副本内验证常驻连接换代，不启动真实宿主。"""
from __future__ import annotations

import json
import os
import py_compile
import shutil
import signal
import tempfile
import time
import unittest
from pathlib import Path

from synapse import runtime_info
from tests.test_r16_mcp_guidance_and_no_skill_e2e import (
    REPO_ROOT, _IsolatedNoSkillAppFixture, _ProductionMcpClient,
)


class TestStdioRotation(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="synapse-r18-stdio-")
        self.addCleanup(tmp.cleanup)
        self.fixture = _IsolatedNoSkillAppFixture(Path(tmp.name))
        self.home = self.fixture.syn_home
        self.repo = self.fixture.root / "sandbox"
        self.pkg = self.repo / "synapse"
        shutil.copytree(REPO_ROOT / "synapse", self.pkg, ignore=shutil.ignore_patterns("__pycache__"))
        self.env = dict(self.fixture.env, PYTHONPATH=str(self.repo), SYNAPSE_DISABLE_AUTO_RECOVERY="1",
                        SYNAPSE_GUI_BIN="/usr/bin/false", SYNAPSE_DISABLE_MCP_AUTO_REFRESH="")
        self.server = self.pkg / "mcp_server.py"
        self.original = self.server.read_text(encoding="utf-8")
        self.events = self.home / "events"
        self.release = self.home / "release"

    def start(self):
        self.client = _ProductionMcpClient(self.env, cwd=self.repo)
        self.reg = self.home / "runtime" / f"mcp-{self.client.proc.pid}.json"
        self.addCleanup(self.stop)
        self.assertEqual(self.reg.stat().st_mode & 0o777, 0o600)
        self.before = self.registry()
        self.assertEqual(self.before["autoRefresh"]["generation"], 1)
        self.assertEqual(self.before["autoRefresh"]["state"], "current")
        self.assertNotEqual(self.before["workerPid"], self.client.proc.pid)

    def stop(self):
        self.release.touch()
        self.assertEqual(self.client.close(), (0, ""))
        self.assertFalse(self.reg.exists())

    def registry(self):
        return json.loads(self.reg.read_text(encoding="utf-8"))

    def wait_for(self, predicate):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.03)
        self.fail("No expected transition in stdio fixture")

    def revision(self, tag, *, wait=False, crash=False):
        # 只改副本中的 show 分支，用文件记录真实执行次数，不接入任何投递通道。
        action = f'''            import time
            root = bus.home_root()
            with (root / "events").open("a") as events:
                events.write("{tag}\\n")
            if {wait}:
                deadline = time.monotonic() + 10
                while not (root / "release").exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
            if {crash}:
                raise SystemExit(42)
            return {{"revision": "{tag}"}}'''
        self.server.write_text(self.original.replace("            return cfg_mod.load_config()", action), encoding="utf-8")

    def show(self):
        reply = self.client.call_tool("synapse_config", {"action": "show"})
        self.assertFalse(reply["isError"])
        return reply["data"]["revision"]

    def runtime(self):
        return self.client.call_tool("synapse_agents", {})["data"]["runtime"]

    def test_idle_update_loads_new_bytes_even_with_same_mtime_size_and_pyc(self):
        self.revision("v1")
        py_compile.compile(str(self.server), doraise=True)
        stamp = self.server.stat()
        self.start()
        self.assertEqual(self.show(), "v1")
        self.revision("v2")
        self.assertEqual(self.server.stat().st_size, stamp.st_size)
        os.utime(self.server, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        # 无后续宿主请求也能在空闲时完成，登记文件与工具实际返回交叉核验。
        self.wait_for(lambda: self.registry()["autoRefresh"]["generation"] == 2)
        after = self.registry()
        self.assertNotEqual(after["workerPid"], self.before["workerPid"])
        self.assertEqual(after["pid"], self.before["pid"])
        self.assertEqual(self.show(), "v2")
        health = self.runtime()
        cur = health["currentProcess"]
        self.assertTrue(health["workerRotationSupported"])
        self.assertFalse(health["hotReloadSupported"])
        self.assertEqual(cur["transportPid"], self.client.proc.pid)
        self.assertEqual(cur["pid"], after["workerPid"])
        self.assertEqual(cur["loadedFingerprint"], after["loadedFingerprint"])
        self.assertNotEqual(cur["loadedFingerprint"], self.before["loadedFingerprint"])
        self.assertEqual(cur["loadedFingerprint"], cur["diskFingerprint"])
        self.assertFalse(cur["stale"])
        observed = runtime_info.inspect_runtime_health(
            include_gui=False, synapse_home=self.home, package_dir=self.pkg, code_root=self.repo,
            os_processes=[{"pid": self.client.proc.pid, "ppid": os.getpid()}],
        )
        self.assertEqual(observed["residentSummary"]["verifiedCurrent"], 1)
        self.assertEqual(observed["residentMcpProcesses"][0]["workerPid"], cur["pid"])
        self.server.touch()
        self.assertEqual(self.client.request("ping")["result"], {})
        self.assertEqual(self.registry(), after)

    def test_inflight_reply_and_queued_mixed_frames_execute_once_in_order(self):
        self.revision("first", wait=True)
        self.start()
        proc = self.client.proc
        req = {"jsonrpc": "2.0", "id": "one", "method": "tools/call",
               "params": {"name": "synapse_config", "arguments": {"action": "show"}}}
        proc.stdin.write(json.dumps(req).encode() + b"\n")
        proc.stdin.flush()
        self.wait_for(self.events.exists)
        self.revision("second")
        raw = json.dumps(dict(req, id="二"), ensure_ascii=False).encode()
        proc.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n'
                         + f"Content-Length: {len(raw)}\r\n\r\n".encode() + raw
                         + b'{"jsonrpc":"2.0","id":77,"method":"ping"}\n')
        proc.stdin.flush()
        time.sleep(2.2)  # 覆盖一个完整的空闲轮询周期。
        self.assertEqual(self.registry(), self.before)
        self.release.touch()
        first = json.loads(proc.stdout.readline())
        self.assertEqual(first["id"], "one")
        self.assertEqual(json.loads(first["result"]["content"][0]["text"])["revision"], "first")
        header = proc.stdout.readline()
        self.assertTrue(header.startswith(b"Content-Length: "))
        self.assertEqual(proc.stdout.readline(), b"\r\n")
        second = json.loads(proc.stdout.read(int(header.split(b":")[1])))
        self.assertEqual(second["id"], "二")
        self.assertEqual(json.loads(second["result"]["content"][0]["text"])["revision"], "second")
        self.assertEqual(json.loads(proc.stdout.readline())["id"], 77)
        self.assertEqual(self.events.read_text().splitlines(), ["first", "second"])
        self.assertEqual(self.registry()["autoRefresh"]["generation"], 2)

    def test_pending_tasks_defer_until_idle_then_activate_only_newest(self):
        self.revision("v1")
        self.start()
        task = self.home / "dispatches" / ("a" * 32) / "task.json"
        task.parent.mkdir(parents=True)
        for state in ("working", "watching", "sending", "waiting_target", "starting", "barrier_waiting"):
            task.write_text(json.dumps({"task": task.parent.name, "status": state}))
            self.revision("v2")
            self.assertEqual(self.show(), "v1")
            self.assertEqual(self.registry()["autoRefresh"]["state"], "deferred_busy")
        rt = self.runtime()
        self.assertEqual(rt["refreshSafety"], "busy_do_not_interrupt")
        self.assertTrue(rt["currentProcess"]["stale"])
        self.assertIn("synapse/mcp_server.py", rt["currentProcess"]["staleModules"])
        task.write_text(json.dumps({"status": "prepared", "inFlightAttempt": {"phase": "writing"}}))
        self.revision("v3")
        self.assertEqual(self.show(), "v1")
        self.assertEqual(self.registry()["workerPid"], self.before["workerPid"])
        task.write_text("{")
        self.assertEqual(self.show(), "v1")
        self.assertEqual(self.registry()["autoRefresh"]["state"], "deferred_task_state_unknown")
        task.write_text(json.dumps({"status": "done"}))
        self.wait_for(lambda: self.registry()["autoRefresh"]["generation"] == 2)
        self.assertEqual(self.show(), "v3")
        self.assertNotIn("v2", self.events.read_text())

    def test_bad_package_and_incompatible_catalog_keep_known_good_worker(self):
        self.revision("v1")
        self.start()
        protocol = self.pkg / "protocol.py"
        original = protocol.read_bytes()
        for error, data in (
            ("incomplete_package", None), ("candidate_failed", b"invalid syntax!"),
            ("candidate_failed", b'raise RuntimeError("do_not_log_payload")'),
            ("candidate_failed", b"import time; time.sleep(30)"),
        ):
            with self.subTest(error=error):
                if data is None:
                    protocol.unlink()
                else:
                    protocol.write_bytes(data)
                self.assertEqual(self.show(), "v1")
                reg = self.registry()
                self.assertEqual(reg["autoRefresh"]["state"], error)
                self.assertEqual(reg["workerPid"], self.before["workerPid"])
                self.assertEqual(reg["loadedFingerprint"], self.before["loadedFingerprint"])
                self.assertNotIn("do_not_log_payload", self.reg.read_text())
        protocol.unlink()
        protocol.symlink_to(self.pkg / "config.py")
        self.assertEqual(self.show(), "v1")
        self.assertEqual(self.registry()["autoRefresh"]["state"], "unsafe_package")
        protocol.unlink()
        protocol.write_bytes(original)
        for src in (
            self.original.replace('"name": "synapse_config"', '"name": "renamed"'),
            self.original.replace('"2024-11-05"', '"unsupported"'),
            self.original.replace('"listChanged": False', '"listChanged": True'),
        ):
            self.server.write_text(src)
            self.assertEqual(self.show(), "v1")
            self.assertEqual(self.registry()["autoRefresh"]["state"], "incompatible_contract")
        self.revision("v2")
        self.assertEqual(self.show(), "v2")
        self.assertEqual(self.registry()["autoRefresh"]["generation"], 2)

    def test_unverified_registration_never_counts_as_current(self):
        self.start()
        observed = self.fixture.root / "read-only-check"
        copy = observed / "runtime" / self.reg.name
        copy.parent.mkdir(parents=True)
        for changes, mode in (
            ({"workerPid": os.getpid()}, 0o600), ({"loadedFingerprint": "a" * 64}, 0o600),
            ({"role": "invalid"}, 0o600), ({}, 0o644),
        ):
            copy.write_text(json.dumps(dict(self.before, **changes)))
            copy.chmod(mode)
            health = runtime_info.inspect_runtime_health(
                include_gui=False, synapse_home=observed, package_dir=self.pkg, code_root=self.repo,
                os_processes=[{"pid": self.client.proc.pid, "ppid": os.getpid()}],
            )
            self.assertEqual(health["residentSummary"]["verifiedCurrent"], 0)
            row = health["residentMcpProcesses"][0]
            self.assertEqual(row["introspectionStatus"], "registration_unverified")
            self.assertFalse(row["loadedVersionVerified"])
            self.assertIsNone(row["stale"])

    def test_metadata_update_preserves_negotiated_catalog_and_reports_it(self):
        self.revision("v1")
        self.start()
        catalog = self.client.request("tools/list")["result"]
        self.revision("v2")
        source = self.server.read_text()
        self.server.write_text(source.replace('"description": "', '"description": "updated ', 1))
        self.assertEqual(self.show(), "v2")
        self.assertEqual(self.client.request("tools/list")["result"], catalog)
        refresh = self.registry()["autoRefresh"]
        self.assertTrue(refresh["catalogRefreshPending"])
        self.assertEqual(refresh["transportModulesChanged"], ["mcp_server"])

    def test_worker_exit_after_effect_never_replays_request(self):
        self.revision("lost", crash=True)
        self.start()
        resp = self.client.request("tools/call", {"name": "synapse_config", "arguments": {"action": "show"}})
        self.assertEqual(resp["id"], 2)
        self.assertEqual(resp["error"]["message"], "worker_result_unknown_do_not_retry")
        self.assertIsNone(self.registry()["loadedFingerprint"])
        self.revision("fresh")
        self.assertEqual(self.show(), "fresh")
        self.assertEqual(self.events.read_text().splitlines(), ["lost", "fresh"])

    def test_suspended_stdio_process_consumes_queued_request_once_on_resume(self):
        self.revision("before")
        self.start()
        # 只挂起本用例通过 Popen 创建的隔离进程，绝不按系统 PID 枚举或发信号。
        proc = self.client.proc
        proc.send_signal(signal.SIGSTOP)
        try:
            _, status = os.waitpid(proc.pid, os.WUNTRACED)
            self.assertTrue(os.WIFSTOPPED(status))
            self.revision("after")
            request = {"jsonrpc": "2.0", "id": "queued", "method": "tools/call",
                       "params": {"name": "synapse_config", "arguments": {"action": "show"}}}
            proc.stdin.write(json.dumps(request).encode() + b"\n")
            proc.stdin.flush()
            self.assertEqual(self.registry(), self.before)
        finally:
            proc.send_signal(signal.SIGCONT)
        reply = json.loads(proc.stdout.readline())
        self.assertEqual(reply["id"], "queued")
        self.assertEqual(json.loads(reply["result"]["content"][0]["text"])["revision"], "after")
        self.assertEqual(self.client.request("ping")["result"], {})
        self.assertEqual(self.events.read_text().splitlines(), ["after"])
        self.assertEqual(self.registry()["autoRefresh"]["generation"], 2)

    def test_startup_recovery_defers_refresh_and_is_never_repeated(self):
        # 仅在隔离副本挂起启动恢复，替身不访问用户任务或启动真实进程。
        self.env.pop("SYNAPSE_DISABLE_AUTO_RECOVERY")
        with (self.pkg / "bus.py").open("a") as out:
            out.write("""
def recover_tasks(source):
    with (home_root() / "recoveries").open("a") as log:
        log.write(source + "\\n")
    deadline = time.monotonic() + 10
    while not (home_root() / "release").exists() and time.monotonic() < deadline:
        time.sleep(0.02)
""")
        self.revision("v1")
        self.start()
        recoveries = self.home / "recoveries"
        self.wait_for(recoveries.exists)
        self.revision("v2")
        self.assertEqual(self.show(), "v1")
        self.assertEqual(self.registry()["autoRefresh"]["state"], "deferred_busy")
        self.release.touch()
        self.wait_for(lambda: self.registry()["autoRefresh"]["generation"] == 2)
        self.assertEqual(self.show(), "v2")
        self.assertEqual(recoveries.read_text().splitlines(), ["mcp_startup"])
