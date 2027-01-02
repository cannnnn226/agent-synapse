#!/usr/bin/env python3
"""R16-live 第 3 路独立回归：Python 候投/取消/截止时间穿透至原生执行边界（adapters.py + bus.py + 生产 MCP）。

全部用例使用严格隔离的临时 HOME / SYNAPSE_HOME / SYNAPSE_GUI_BIN / SYNAPSE_DISABLE_LAUNCHCTL=1 / SYNAPSE_NOTIFICATION_SINK
与真实生产 MCP (`python3 -B -m synapse.cli mcp`) 及模拟真实原生协议的可控隔离假宿主，绝不触碰真实配置、真实宿主或用户会话。
"""
from __future__ import annotations

import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Optional
from unittest import mock

from synapse import adapters, bus, conversations as conv_mod, receipt as receipt_mod

REPO_ROOT = Path(__file__).resolve().parent.parent


def _append_agy_user(tfile: Path, step: int, text: str) -> None:
    with tfile.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": step,
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "status": "DONE",
            "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>",
        }, ensure_ascii=False) + "\n")


def _init_codex_state_db(codex_home: Path, threads: list[tuple[str, Path, str]]) -> None:
    db_path = codex_home / "state_5.sqlite"
    with sqlite3.connect(db_path) as db:
        db.execute("CREATE TABLE IF NOT EXISTS threads (id TEXT PRIMARY KEY, rollout_path TEXT, title TEXT)")
        for tid, rpath, title in threads:
            db.execute("INSERT OR REPLACE INTO threads (id, rollout_path, title) VALUES (?, ?, ?)", (tid, str(rpath), title))
        db.commit()


class _McpStdioClient:
    """真实生产 MCP stdio JSON-RPC 客户端（直接拉起 `python3 -B -m synapse.cli mcp`）。"""

    def __init__(self, env: dict[str, str]) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, "-B", "-m", "synapse.cli", "mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        self._lock = threading.Lock()
        self._req_id = 0
        self.init_resp = self.request("initialize", {"protocolVersion": "2025-03-26"})

    def request(self, method: str, params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        with self._lock:
            self._req_id += 1
            msg = {"jsonrpc": "2.0", "id": self._req_id, "method": method, "params": params or {}}
            assert self.proc.stdin is not None and self.proc.stdout is not None
            self.proc.stdin.write((json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8"))
            self.proc.stdin.flush()
            line = self.proc.stdout.readline()
            if not line:
                stderr_text = self.proc.stderr.read().decode("utf-8", "replace") if self.proc.stderr else ""
                raise RuntimeError(f"mcp_eof:{stderr_text}")
            return json.loads(line.decode("utf-8"))

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        resp = self.request("tools/call", {"name": name, "arguments": arguments})
        res = resp["result"]
        return {"isError": bool(res.get("isError")), "data": json.loads(res["content"][0]["text"])}

    def close(self) -> None:
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            try:
                if stream:
                    stream.close()
            except Exception:
                pass
        try:
            self.proc.wait(timeout=5)
        except Exception:
            self.proc.kill()
            self.proc.wait(timeout=2)


class _ProtocolAwareIsolatedHost:
    """实现 R16 原生桥接协议的可控隔离假宿主：
    - 严格记录每次 bg-send / launch-app 收到的 --deadline-epoch / --cancel-file / --caller-pid；
    - 模拟 GUIServer 队列/PID 锁阻塞，每 15ms 轮询 cancel-file、deadline-epoch 与 caller-pid 存活；
    - 支持精准注入 preflight_lock_failed、preflight_caller_gone、write_unverified_cancelled、
      write_unverified_timeout、已越写边界后取消（先过写边界再落实收）及冷启动写前超时。
    """

    def __init__(self, root: Path, *, backoff: str = "0.08,0.12,0.18") -> None:
        self.root = root
        self.home = root / "home"
        self.syn_home = self.home / ".agent-synapse"
        self.codex_home = self.home / ".codex"
        self.agy_brain = self.home / ".gemini" / "antigravity" / "brain"
        self.notify_sink = root / "notifications.jsonl"
        self.state_file = root / "host_state.json"
        self.events_file = root / "host_events.jsonl"
        self.entered_queue_signal = root / "entered_queue.json"
        self.crossed_write_signal = root / "crossed_write.json"
        self.gui_bin = root / "fake-synapse-gui"

        self.home.mkdir(parents=True, exist_ok=True)
        self.syn_home.mkdir(mode=0o700, parents=True, exist_ok=True)
        (self.codex_home / "sessions").mkdir(parents=True, exist_ok=True)

        self.codex_caller = "00000000-0000-7000-8000-000000000001"
        self.codex_stranger = "ee000006-0000-4000-8000-000000000456"
        self.agy_target = "00000000-0000-4000-8000-000000000002"

        threads: list[tuple[str, Path, str]] = []
        for cid, title in ((self.codex_caller, "CodexOwner"), (self.codex_stranger, "CodexStranger")):
            rp = self.codex_home / "sessions" / f"rollout-{cid}.jsonl"
            rp.write_text(json.dumps({"type": "session_meta", "payload": {"id": cid}}) + "\n", encoding="utf-8")
            threads.append((cid, rp, title))
        _init_codex_state_db(self.codex_home, threads)

        tdir = self.agy_brain / self.agy_target / ".system_generated" / "logs"
        tdir.mkdir(parents=True, exist_ok=True)
        self.agy_transcript = tdir / "transcript_full.jsonl"
        _append_agy_user(self.agy_transcript, 10, "init-r16live-target")

        (self.syn_home / "config.json").write_text(json.dumps({
            "agentWakeModes": {"agy": "app", "codex": "app"},
            "agentApps": {"agy": "Antigravity", "codex": "ChatGPT"},
            "minIdleSeconds": 0.0,
            "idleTimeoutSeconds": 2.0,
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        self.reset_state()
        self._write_fake_gui_bin()

        self.env = os.environ.copy()
        self.env.update({
            "HOME": str(self.home),
            "SYNAPSE_HOME": str(self.syn_home),
            "CODEX_HOME": str(self.codex_home),
            "AGY_BRAIN_DIR": str(self.agy_brain),
            "SYNAPSE_GUI_BIN": str(self.gui_bin),
            "SYNAPSE_DISABLE_LAUNCHCTL": "1",
            "SYNAPSE_NOTIFICATION_SINK": str(self.notify_sink),
            "SYNAPSE_SETTLE_SECONDS": "0.05",
            "SYNAPSE_RECEIPT_TIMEOUT": "0.35",
            "SYNAPSE_DELIVER_WAIT_BACKOFF": backoff,
            "PYTHONPATH": str(REPO_ROOT),
        })

    def reset_state(self, **overrides: Any) -> dict[str, Any]:
        self.entered_queue_signal.unlink(missing_ok=True)
        self.crossed_write_signal.unlink(missing_ok=True)
        base: dict[str, Any] = {
            "active_session": "OtherChatA",
            "expected_session": "AgentSynapse",
            "app_closed": False,
            "queue_wait_s": 0.0,
            "lock_fail": False,
            "force_caller_gone": False,
            "launch_mode": "ok",
            "launch_queue_s": 0.0,
            "write_phase_s": 0.0,
            "write_abort_mode": None,  # None | "cancel_residue" | "timeout_residue" | "deliver_after_boundary"
            "b_writes": 0,
            "b_write_texts": [],
            "agy_next_step": 11,
            "agy_transcript": str(self.agy_transcript),
        }
        base.update(overrides)
        self.write_state(base)
        return base

    def write_state(self, data: dict[str, Any]) -> None:
        tmp = self.state_file.with_suffix(f".tmp.{os.getpid()}.{threading.get_ident()}")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.state_file)

    def read_state(self) -> dict[str, Any]:
        return json.loads(self.state_file.read_text(encoding="utf-8"))

    def update_state(self, **patch: Any) -> dict[str, Any]:
        st = self.read_state()
        st.update(patch)
        self.write_state(st)
        return st

    def read_events(self) -> list[dict[str, Any]]:
        if not self.events_file.is_file():
            return []
        return [json.loads(line) for line in self.events_file.read_text(encoding="utf-8").splitlines() if line.strip()]

    def clear_events(self) -> None:
        self.events_file.unlink(missing_ok=True)

    def wait_signal(
        self,
        path: Path,
        timeout: float = 12.0,
        *,
        expect_record_id: Optional[str] = None,
    ) -> dict[str, Any]:
        dl = time.monotonic() + timeout
        while time.monotonic() < dl:
            if path.is_file():
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                    if expect_record_id:
                        cf = str(data.get("cancelFile") or "")
                        if f"/{expect_record_id}/" not in cf:
                            time.sleep(0.015)
                            continue
                    return data
                except Exception:
                    pass
            time.sleep(0.015)
        raise TimeoutError(f"signal_timeout:{path.name}")

    def _write_fake_gui_bin(self) -> None:
        script = f"""#!{sys.executable}
import fcntl, json, os, sys, time
from pathlib import Path

ST_PATH = Path({str(self.state_file)!r})
EV_PATH = Path({str(self.events_file)!r})
QUEUE_SIG = Path({str(self.entered_queue_signal)!r})
WRITE_SIG = Path({str(self.crossed_write_signal)!r})
LOCK_PATH = ST_PATH.with_suffix(".lock")

def log_event(ev):
    with EV_PATH.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(ev, ensure_ascii=False) + "\\n")

def load_st():
    with LOCK_PATH.open("a+", encoding="utf-8") as lfh:
        fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
        return json.loads(ST_PATH.read_text(encoding="utf-8"))

def flag_val(args, name):
    if name in args:
        idx = args.index(name)
        if idx + 1 < len(args):
            return args[idx + 1]
    return None

def pid_alive(pid):
    if pid is None or pid <= 0:
        return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True

def write_sig(path, payload):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)

def preflight_poll_wait(duration_s, deadline_epoch, cancel_file, caller_pid, action_name, app_name, force_caller_gone=False):
    if force_caller_gone:
        return "preflight_caller_gone"
    if cancel_file and os.path.exists(cancel_file):
        return "preflight_cancelled"
    if deadline_epoch is not None and time.time() >= deadline_epoch:
        return "preflight_timeout"
    if caller_pid is not None and not pid_alive(caller_pid):
        return "preflight_caller_gone"
    if duration_s <= 0:
        return None
    write_sig(QUEUE_SIG, {{
        "action": action_name,
        "pid": os.getpid(),
        "ppid": os.getppid(),
        "ts": time.time(),
        "deadlineEpoch": deadline_epoch,
        "cancelFile": cancel_file,
        "callerPid": caller_pid,
    }})
    end_m = time.monotonic() + duration_s
    while time.monotonic() < end_m:
        if cancel_file and os.path.exists(cancel_file):
            return "preflight_cancelled"
        if deadline_epoch is not None and time.time() >= deadline_epoch:
            return "preflight_timeout"
        if caller_pid is not None and not pid_alive(caller_pid):
            return "preflight_caller_gone"
        time.sleep(0.015)
    if cancel_file and os.path.exists(cancel_file):
        return "preflight_cancelled"
    if deadline_epoch is not None and time.time() >= deadline_epoch:
        return "preflight_timeout"
    if caller_pid is not None and not pid_alive(caller_pid):
        return "preflight_caller_gone"
    return None

argv = sys.argv[1:]
op = argv[0] if argv else ""
raw_dl = flag_val(argv, "--deadline-epoch")
deadline_epoch = float(raw_dl) if raw_dl is not None else None
cancel_file = flag_val(argv, "--cancel-file")
raw_cpid = flag_val(argv, "--caller-pid")
caller_pid = int(raw_cpid) if raw_cpid is not None else None

log_event({{
    "ts": time.time(),
    "op": op,
    "pid": os.getpid(),
    "ppid": os.getppid(),
    "deadlineEpoch": deadline_epoch,
    "cancelFile": cancel_file,
    "callerPid": caller_pid,
    "argv": argv,
}})

if op == "dismiss-notify":
    print(json.dumps({{"ok": True, "detail": "dismissed"}}))
    sys.exit(0)

if op == "launch-app":
    app = flag_val(argv, "--app") or "Antigravity"
    st = load_st()
    aborted = preflight_poll_wait(
        float(st.get("launch_queue_s") or 0.0),
        deadline_epoch, cancel_file, caller_pid,
        "launch-app", app,
        force_caller_gone=bool(st.get("force_caller_gone")),
    )
    if aborted:
        print(json.dumps({{
            "ok": False, "action": "launch-app", "detail": aborted,
            "app": app, "launched": False, "alreadyRunning": False,
            "focusStolen": False, "activationObserved": False,
            "frontmostBefore": "ChatGPT", "frontmostAfter": "ChatGPT",
        }}))
        sys.exit(1)
    if st.get("launch_mode") == "ok":
        print(json.dumps({{
            "ok": True, "action": "launch-app", "detail": "launched_composer_ready",
            "app": app, "pid": 93001, "launched": True, "alreadyRunning": False,
            "windowCount": 1, "composerReady": True,
            "expectedBundleId": "com.google.antigravity",
            "observedBundleId": "com.google.antigravity",
            "focusStolen": False, "activationObserved": False,
            "frontmostBefore": "ChatGPT", "frontmostAfter": "ChatGPT",
        }}))
        sys.exit(0)
    print(json.dumps({{"ok": False, "action": "launch-app", "detail": str(st.get("launch_mode") or "launch_failed"), "app": app}}))
    sys.exit(1)

if op != "bg-send":
    print(json.dumps({{"ok": True, "detail": "ok"}}))
    sys.exit(0)

app = flag_val(argv, "--app") or "Antigravity"
text = flag_val(argv, "--text") or ""
st = load_st()

if st.get("app_closed") and "--pid" not in argv:
    print(json.dumps({{"ok": False, "action": "bg-send", "detail": "app_not_running"}}))
    sys.exit(1)

if st.get("lock_fail"):
    print(json.dumps({{"ok": False, "action": "bg-send", "detail": "preflight_lock_failed"}}))
    sys.exit(1)

aborted = preflight_poll_wait(
    float(st.get("queue_wait_s") or 0.0),
    deadline_epoch, cancel_file, caller_pid,
    "bg-send", app,
    force_caller_gone=bool(st.get("force_caller_gone")),
)
if aborted:
    print(json.dumps({{"ok": False, "action": "bg-send", "detail": aborted}}))
    sys.exit(1)

st = load_st()
if st.get("active_session") != st.get("expected_session"):
    print(json.dumps({{"ok": False, "action": "bg-send", "detail": "preflight_session_not_matched"}}))
    sys.exit(1)

# 越过写边界阶段
write_abort_mode = st.get("write_abort_mode")
write_phase_s = float(st.get("write_phase_s") or 0.0)
if write_abort_mode in ("cancel_residue", "timeout_residue", "deliver_after_boundary"):
    write_sig(WRITE_SIG, {{"pid": os.getpid(), "ts": time.time(), "mode": write_abort_mode, "cancelFile": cancel_file}})
    end_w = time.monotonic() + max(0.05, write_phase_s)
    if write_abort_mode == "cancel_residue":
        while time.monotonic() < end_w:
            if cancel_file and os.path.exists(cancel_file):
                print(json.dumps({{"ok": False, "action": "bg-send", "detail": "write_unverified_cancelled"}}))
                sys.exit(1)
            time.sleep(0.015)
        print(json.dumps({{"ok": False, "action": "bg-send", "detail": "write_unverified_cancelled"}}))
        sys.exit(1)
    if write_abort_mode == "timeout_residue":
        while time.monotonic() < end_w:
            if deadline_epoch is not None and time.time() >= deadline_epoch:
                print(json.dumps({{"ok": False, "action": "bg-send", "detail": "write_unverified_timeout"}}))
                sys.exit(1)
            time.sleep(0.015)
        print(json.dumps({{"ok": False, "action": "bg-send", "detail": "write_unverified_timeout"}}))
        sys.exit(1)
    if write_abort_mode == "deliver_after_boundary":
        # 模拟写入已提交（无法撤回），耗时后再返回实收成功
        while time.monotonic() < end_w:
            time.sleep(0.015)

with LOCK_PATH.open("a+", encoding="utf-8") as lfh:
    fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
    st = json.loads(ST_PATH.read_text(encoding="utf-8"))
    st["b_writes"] = int(st.get("b_writes") or 0) + 1
    st.setdefault("b_write_texts", []).append(text)
    step = int(st["agy_next_step"])
    st["agy_next_step"] = step + 1
    with Path(st["agy_transcript"]).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({{
            "step_index": step,
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "status": "DONE",
            "content": f"<USER_REQUEST>\\n{{text}}\\n</USER_REQUEST>",
        }}, ensure_ascii=False) + "\\n")
    ST_PATH.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")

print(json.dumps({{"ok": True, "action": "bg-send", "detail": "skylight_zero_raise_verified"}}))
sys.exit(0)
"""
        self.gui_bin.write_text(script, encoding="utf-8")
        self.gui_bin.chmod(0o755)


class TestR16LiveDeadlineCancelBridge(unittest.TestCase):
    """覆盖 R16-live 第 3 路全部跨 Python-Swift 桥接场景与生产 MCP 隔离端到端验证。"""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="synapse-r16live-a3-")
        self.host = _ProtocolAwareIsolatedHost(Path(self._td.name))
        self._orig_env = os.environ.copy()
        os.environ.update(self.host.env)

    def tearDown(self) -> None:
        d_root = self.host.syn_home / "dispatches"
        if d_root.is_dir():
            for sub in d_root.iterdir():
                if sub.is_dir() and (sub / "pending_delivery.json").is_file():
                    try:
                        bus.cancel_task(sub.name, drain_timeout=0.3)
                    except Exception:
                        pass
        time.sleep(0.1)
        os.environ.clear()
        os.environ.update(self._orig_env)
        self._td.cleanup()

    def _cx(self) -> str:
        return f"codex:{self.host.codex_caller}"

    def _stranger(self) -> str:
        return f"codex:{self.host.codex_stranger}"

    def _ag(self) -> str:
        return f"agy:{self.host.agy_target}"

    # ------------------------------------------------------------------
    # 场景 1：排队期间过期（preflight_timeout）— 候投排队、首跳排队、入 _run 前拦截、冷启动透传
    # ------------------------------------------------------------------
    def test_01_queue_expiry_preflight_timeout_zero_write_and_clean_inflight(self) -> None:
        """排队期间过期（preflight_timeout）：0 写入、清理空在途、明确落 wait_timeout/deferred 且绝不迟发。"""
        cx, ag = self._cx(), self._ag()
        client = _McpStdioClient(self.host.env)
        try:
            # 1a) 候投队列在原生 bg-send 排队阻塞期间越过 --deadline-epoch -> 0 写入、落 wait_timeout
            self.host.reset_state(active_session="OtherChatA", queue_wait_s=0.0)
            self.host.clear_events()
            prep = client.call_tool("synapse_prepare", {"from": cx, "to": ag, "prompt": "queue expiry wait", "returnVia": "inline"})
            self.assertFalse(prep["isError"])
            tid = prep["data"]["task"]
            sent = client.call_tool("synapse_send", {
                "from": cx,
                "to": ag,
                "text": prep["data"]["marker"] + "queue expiry wait",
                "mode": "app",
                "window": "AgentSynapse",
                "noFlash": True,
                "waitTimeoutSeconds": 4.0,
            })
            self.assertFalse(sent["isError"])
            self.assertEqual(sent["data"]["deliveryState"], "waiting_target")
            wait_deadline = float(sent["data"]["waitDeadlineAt"])

            # 立即把宿主设为排队 7.0s 且目标已切换就绪：若没有 deadline 穿透，7s 后就会在到期后迟发！
            self.host.update_state(active_session="AgentSynapse", queue_wait_s=7.0)
            q_sig = self.host.wait_signal(self.host.entered_queue_signal, timeout=12.0, expect_record_id=tid)
            self.assertIsNotNone(q_sig["deadlineEpoch"])
            self.assertAlmostEqual(float(q_sig["deadlineEpoch"]), wait_deadline, delta=0.05)
            self.assertTrue(str(q_sig["cancelFile"]).endswith(f"/{tid}/cancel.flag"))
            self.assertIsInstance(q_sig["callerPid"], int)
            self.assertGreater(q_sig["callerPid"], 0)

            dl = time.monotonic() + 12.0
            final_st = None
            while time.monotonic() < dl:
                cur = client.call_tool("synapse_status", {"task": tid})["data"]
                if cur.get("recoveryState") == "wait_timeout":
                    final_st = cur
                    break
                time.sleep(0.04)
            self.assertIsNotNone(final_st, f"未能收敛 wait_timeout: {client.call_tool('synapse_status', {'task': tid})['data']}")
            assert final_st is not None
            self.assertEqual(final_st["deliveryState"], "deferred")
            self.assertFalse(final_st["receiptVerified"])
            self.assertFalse(final_st["submitObserved"])
            self.assertFalse(final_st["autoResendAllowed"])
            self.assertIsNone(final_st.get("inFlightAttempt"))
            self.assertIsNone(bus.load_task(tid).get("inFlightAttempt"))
            self.assertIsNone(bus.load_task(tid).get("receiptBaseline"))
            self.assertFalse((bus.task_folder(tid) / "pending_delivery.json").exists())

            # 过期后再恢复正常（无排队）+ 跑 recover_tasks：绝不迟发（b_writes == 0）
            self.host.update_state(queue_wait_s=0.0)
            time.sleep(0.35)
            bus.recover_tasks(source="after_queue_expiry")
            self.assertEqual(self.host.read_state()["b_writes"], 0)

            # 1b) 首跳直接排队过期（send-* 单向带有限期 1.2s，原生排队 5.0s）-> 0 写入、落 wait_timeout，且无需傻等 45s
            self.host.reset_state(active_session="AgentSynapse", queue_wait_s=5.0)
            t0 = time.monotonic()
            s_direct = client.call_tool("synapse_send", {
                "from": cx,
                "to": ag,
                "text": "initial queue expiry one-way",
                "mode": "app",
                "window": "AgentSynapse",
                "noFlash": True,
                "waitTimeoutSeconds": 1.2,
            })
            elapsed = time.monotonic() - t0
            self.assertFalse(s_direct["isError"])
            self.assertLess(elapsed, 4.2, "首跳排队过期必须在 deadline 附近及时中止，不得傻等 5.0s 或 45s")
            sd = s_direct["data"]
            self.assertEqual(sd["deliveryState"], "deferred")
            self.assertEqual(sd["recoveryState"], "wait_timeout")
            self.assertEqual(sd["receiptDetail"], "preflight_timeout")
            self.assertFalse(sd["autoResendAllowed"])
            self.assertFalse(sd["submitObserved"])
            self.assertEqual(self.host.read_state()["b_writes"], 0)
            sid_d = sd["task"]
            raw_sd = json.loads((bus._wait_record_folder(sid_d) / "task.json").read_text(encoding="utf-8"))
            self.assertIsNone(raw_sd.get("inFlightAttempt"))
            self.assertIsNone(raw_sd.get("receiptBaseline"))

            # 1c) 冷启动 launch-app 透传 --deadline-epoch / --cancel-file / --caller-pid 且排队超时 -> 0 写入、0 二次 bg-send
            self.host.reset_state(active_session="AgentSynapse", app_closed=True, launch_queue_s=5.0)
            self.host.clear_events()
            s_cold = client.call_tool("synapse_send", {
                "from": cx,
                "to": ag,
                "text": "cold start queue expiry",
                "mode": "app",
                "window": "AgentSynapse",
                "noFlash": True,
                "waitTimeoutSeconds": 1.2,
            })
            self.assertFalse(s_cold["isError"])
            self.assertEqual(s_cold["data"]["deliveryState"], "deferred")
            self.assertEqual(s_cold["data"]["recoveryState"], "wait_timeout")
            self.assertEqual(s_cold["data"]["receiptDetail"], "preflight_timeout")
            self.assertFalse(s_cold["data"]["autoResendAllowed"])
            self.assertEqual(self.host.read_state()["b_writes"], 0)
            evs_cold = self.host.read_events()
            launch_evs = [e for e in evs_cold if e.get("op") == "launch-app"]
            self.assertEqual(len(launch_evs), 1)
            self.assertIsNotNone(launch_evs[0]["deadlineEpoch"])
            self.assertIsNotNone(launch_evs[0]["cancelFile"])
            self.assertIsInstance(launch_evs[0]["callerPid"], int)
            bg_evs = [e for e in evs_cold if e.get("op") == "bg-send"]
            self.assertEqual(len(bg_evs), 1, "冷启动超时后绝不可再发起二次 bg-send")
        finally:
            client.close()

        # 1d) 单元测试契约：进入 _run 前 time.time() >= deliveryDeadlineEpoch -> 0 进程启动、触发 on_pre_send_abort("preflight_timeout")
        #     同时验证未过期时 subprocess timeout = max(0.5, min(45.0, deadline_epoch - time.time() + 1.5))
        aborts: list[dict[str, Any]] = []
        run_calls: list[tuple[list[str], float]] = []

        def fake_run(cmd: list[str], timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
            run_calls.append((list(cmd), float(timeout)))
            return subprocess.CompletedProcess(cmd, 1, stdout=json.dumps({"ok": False, "detail": "preflight_timeout"}), stderr="")

        with mock.patch.object(adapters, "_run", side_effect=fake_run):
            with adapters.delivery_attempt_hooks(on_pre_send_abort=aborts.append):
                expired_task = {
                    "callerAgent": "agy",
                    "callerSession": self.host.agy_target,
                    "wakeMode": "app",
                    "callerWindow": "AgentSynapse",
                    "noFlash": True,
                    "deliveryDeadlineEpoch": time.time() - 1.0,
                }
                res_exp = adapters.wake_caller(expired_task, "already expired")
                self.assertEqual(res_exp["deliveryState"], "deferred")
                self.assertEqual(res_exp["receiptDetail"], "preflight_timeout")
                self.assertFalse(res_exp["autoResendAllowed"])
                self.assertEqual(len(run_calls), 0, "已过期绝不可启动任何子进程")
                self.assertEqual(len(aborts), 1)
                self.assertEqual(aborts[0]["reason"], "preflight_timeout")

                # 未过期（还剩 3.0s）-> 动态 subprocess timeout 约为 3.0 + 1.5 = 4.5s（绝非写死 45s）
                live_dl = time.time() + 3.0
                live_task = {
                    "callerAgent": "agy",
                    "callerSession": self.host.agy_target,
                    "wakeMode": "app",
                    "callerWindow": "AgentSynapse",
                    "noFlash": True,
                    "deliveryDeadlineEpoch": live_dl,
                    "callerWorkerPid": 424242,
                }
                adapters.wake_caller(live_task, "live deadline timeout check")
                self.assertEqual(len(run_calls), 1)
                cmd_got, to_got = run_calls[0]
                self.assertIn("--deadline-epoch", cmd_got)
                self.assertIn("--caller-pid", cmd_got)
                self.assertEqual(cmd_got[cmd_got.index("--caller-pid") + 1], "424242")
                self.assertGreaterEqual(to_got, 3.5)
                self.assertLessEqual(to_got, 5.5)

    # ------------------------------------------------------------------
    # 场景 2：排队期间调用 synapse_cancel — 立即落 cancel.flag、原生 20ms 感知返回 preflight_cancelled、真正撤销
    # ------------------------------------------------------------------
    def test_02_cancel_during_native_queue_writes_flag_and_revokes_cleanly(self) -> None:
        """排队期间调用 synapse_cancel：立即落盘 cancel.flag，原生进程 20ms 内返 preflight_cancelled，真正撤回 0 写入 0 迟发。"""
        cx, stranger, ag = self._cx(), self._stranger(), self._ag()
        client = _McpStdioClient(self.host.env)
        try:
            for kind in ("prepared", "send"):
                with self.subTest(kind=kind):
                    self.host.reset_state(active_session="OtherChatA", queue_wait_s=0.0)
                    if kind == "prepared":
                        prep = client.call_tool("synapse_prepare", {
                            "from": cx, "to": ag, "prompt": f"queue cancel {kind}", "returnVia": "inline",
                        })
                        rec_id = prep["data"]["task"]
                        sent = client.call_tool("synapse_send", {
                            "from": cx, "to": ag, "text": prep["data"]["marker"] + f"queue cancel {kind}",
                            "mode": "app", "window": "AgentSynapse", "noFlash": True, "waitTimeoutSeconds": 30.0,
                        })
                    else:
                        sent = client.call_tool("synapse_send", {
                            "from": cx, "to": ag, "text": f"queue cancel {kind}",
                            "mode": "app", "window": "AgentSynapse", "noFlash": True,
                            "waitTimeoutSeconds": 30.0, "newConversation": True,
                        })
                        rec_id = sent["data"]["task"]
                    self.assertEqual(sent["data"]["deliveryState"], "waiting_target")

                    # 切回目标会话，但让原生进程在队列中阻塞 5.0s（远超 drain_timeout）
                    self.host.update_state(active_session="AgentSynapse", queue_wait_s=5.0)
                    try:
                        q_sig = self.host.wait_signal(self.host.entered_queue_signal, timeout=12.0, expect_record_id=rec_id)
                        cflag_path = Path(str(q_sig["cancelFile"]))
                        self.assertFalse(cflag_path.exists())

                        # 归属保护：陌生人取消被拒且绝不能写 cancel.flag
                        bad_can = client.call_tool("synapse_cancel", {"task": rec_id, "from": stranger})
                        self.assertTrue(bad_can["isError"])
                        self.assertFalse(cflag_path.exists(), "越权取消绝不可写入 cancel.flag")

                        # 合法原调用方在排队期间调用 synapse_cancel：应瞬间写 cancel.flag 并让原生进程快速退出返 preflight_cancelled
                        t0 = time.monotonic()
                        can = client.call_tool("synapse_cancel", {"task": rec_id, "from": cx})
                        elapsed = time.monotonic() - t0
                        self.assertFalse(can["isError"])
                        cd = can["data"]
                        self.assertLess(elapsed, 3.0, "cancel.flag 应唤醒排队中原生进程快速退出，不应卡满 5.0s 队列")
                        self.assertTrue(cflag_path.is_file())
                        mode_bits = stat.S_IMODE(cflag_path.lstat().st_mode)
                        self.assertEqual(mode_bits, 0o600, "cancel.flag 权限必须严格为 0600")
                        flag_payload = json.loads(cflag_path.read_text(encoding="utf-8"))
                        self.assertIsInstance(flag_payload.get("cancelledAt"), (int, float))

                        # 确凿写前取消：真正撤回为 cancelled、0 写入、无脏 inFlightAttempt
                        self.assertTrue(cd["cancelled"])
                        self.assertEqual(cd["status"], "cancelled")
                        self.assertEqual(cd["deliveryState"], "cancelled")
                        self.assertEqual(cd["cancelDisposition"], "cancelled_pre_write")
                        self.assertFalse(cd["inFlight"])
                        self.assertFalse(cd["autoResendAllowed"])

                        raw_after = json.loads((bus._wait_record_folder(rec_id) / "task.json").read_text(encoding="utf-8"))
                        self.assertIsNone(raw_after.get("inFlightAttempt"))
                        self.assertIsNone(raw_after.get("receiptBaseline"))
                        self.assertFalse((bus._wait_record_folder(rec_id) / "pending_delivery.json").exists())

                        # 后续恢复 0 写入、0 迟发
                        self.host.update_state(queue_wait_s=0.0)
                        time.sleep(0.35)
                        bus.recover_tasks(source=f"after_queue_cancel_{kind}")
                        self.assertEqual(self.host.read_state()["b_writes"], 0)
                    finally:
                        try:
                            bus.cancel_task(rec_id, caller_spec=cx, drain_timeout=0.5)
                        except Exception:
                            pass
        finally:
            client.close()

        # 2b) 单元测试契约：进入 _run 前 cancel.flag 已存在 -> 0 进程启动、触发 on_pre_send_abort("preflight_cancelled")
        pre_flag = Path(self._td.name) / "pre_existing_cancel.flag"
        pre_flag.write_text(json.dumps({"cancelledAt": time.time()}) + "\n", encoding="utf-8")
        aborts_c: list[dict[str, Any]] = []
        with mock.patch.object(adapters, "_run", side_effect=AssertionError("must_not_spawn_process")):
            with adapters.delivery_attempt_hooks(on_pre_send_abort=aborts_c.append):
                res_c = adapters.wake_caller({
                    "callerAgent": "agy",
                    "callerSession": self.host.agy_target,
                    "wakeMode": "app",
                    "callerWindow": "AgentSynapse",
                    "noFlash": True,
                    "cancelFlagPath": str(pre_flag),
                }, "already cancelled")
        self.assertEqual(res_c["deliveryState"], "deferred")
        self.assertEqual(res_c["receiptDetail"], "preflight_cancelled")
        self.assertFalse(res_c["autoResendAllowed"])
        self.assertEqual(len(aborts_c), 1)
        self.assertEqual(aborts_c[0]["reason"], "preflight_cancelled")

        # 2c) recover_tasks() 崩溃恢复：
        #     - 有 cancel.flag 且有 inFlightAttempt 的崩溃单 -> 仍严格走只读核验、绝不重发（已实收落 delivered_verified，未实收落 unconfirmed_readonly）
        #     - 有 cancel.flag 且确凿 preflight_cancelled 零写入 -> 诚实落 cancelled
        self.host.reset_state(active_session="AgentSynapse", b_writes=0)
        prep_cr = bus.prepare(cx, ag, "crash with cancel flag and inflight", return_via="inline", no_flash=True)
        tid_cr = prep_cr["task"]
        tdir_cr = bus.task_folder(tid_cr)
        base_cr = receipt_mod.capture_session_baseline("agy", self.host.agy_target, adapters)
        rec_cr = bus.load_task(tid_cr)
        rec_cr["inFlightAttempt"] = {
            "attemptId": "att-crash-cflag",
            "attemptToken": "tok-crash-cflag",
            "claimId": tid_cr,
            "stage": "write_in_flight",
            "startedAt": round(time.time(), 3),
            "pid": 999999,
            "wakeChannel": "app",
            "composerChannel": True,
            "expectedSha256": rec_cr["sha256"],
            "receiptBaseline": base_cr,
            "targetAgent": "agy",
            "targetSession": self.host.agy_target,
            "isPreparedTask": True,
        }
        rec_cr["receiptBaseline"] = base_cr
        rec_cr["sendAttemptedAt"] = int(time.time())
        bus.save_task(rec_cr, "waiting_target", deliveryState="waiting_target")
        bus._write_cancel_flag(tdir_cr, reason="task_cancelled")
        bus.recover_tasks(source="crashed_inflight_with_cancel_flag")
        st_cr = bus.status_of(tid_cr)
        self.assertNotEqual(st_cr["status"], "cancelled", "有 inFlightAttempt 时严禁跳过只读核验假报 cancelled")
        self.assertEqual(st_cr["recoveryState"], "unconfirmed_readonly")
        self.assertFalse(st_cr["autoResendAllowed"])
        self.assertEqual(self.host.read_state()["b_writes"], 0)

        # 零写入 preflight_cancelled 残留崩溃单 -> 诚实落 cancelled
        prep_zero = bus.prepare(cx, ag, "crash after preflight cancelled zero write", return_via="inline", no_flash=True)
        tid_z = prep_zero["task"]
        tdir_z = bus.task_folder(tid_z)
        rec_z = bus.load_task(tid_z)
        bus.save_task(
            rec_z,
            "sending",
            deliveryState="deferred",
            deliveryPhase="deferred_pre_send",
            receiptDetail="preflight_cancelled",
            submitObserved=False,
            autoResendAllowed=False,
        )
        bus._write_cancel_flag(tdir_z, reason="task_cancelled")
        bus.recover_tasks(source="preflight_cancelled_zero_write_recovery")
        st_z = bus.status_of(tid_z)
        self.assertEqual(st_z["status"], "cancelled")
        self.assertEqual(st_z["deliveryState"], "cancelled")
        self.assertEqual(st_z["cancelDisposition"], "cancelled_pre_write")
        self.assertEqual(self.host.read_state()["b_writes"], 0)

    # ------------------------------------------------------------------
    # 场景 3：已越写边界后调用 synapse_cancel — write_unverified_cancelled / write_unverified_timeout / delivered_verified
    # ------------------------------------------------------------------
    def test_03_post_write_boundary_cancel_and_timeout_never_lies_cancelled_or_resends(self) -> None:
        """已越写边界后取消/超时：绝不假报 cancelled、绝不清 receiptBaseline、绝不盲重发。"""
        cx, ag = self._cx(), self._ag()
        client = _McpStdioClient(self.host.env)
        try:
            # 3a) 已越写边界写到一半感知 cancel.flag -> write_unverified_cancelled -> unsubmitted_residue（绝不假报 cancelled）
            self.host.reset_state(active_session="OtherChatA", write_abort_mode="cancel_residue", write_phase_s=2.0)
            prep_r = client.call_tool("synapse_prepare", {"from": cx, "to": ag, "prompt": "post-write cancel residue", "returnVia": "inline"})
            tid_r = prep_r["data"]["task"]
            s_r = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": prep_r["data"]["marker"] + "post-write cancel residue",
                "mode": "app", "window": "AgentSynapse", "noFlash": True, "waitTimeoutSeconds": 30.0,
            })
            self.assertEqual(s_r["data"]["deliveryState"], "waiting_target")

            self.host.update_state(active_session="AgentSynapse")
            self.host.wait_signal(self.host.crossed_write_signal, timeout=12.0, expect_record_id=tid_r)

            can_r = client.call_tool("synapse_cancel", {"task": tid_r, "from": cx})
            self.assertFalse(can_r["isError"])
            crd = can_r["data"]
            self.assertFalse(crd["cancelled"], "已越写边界返回 write_unverified_cancelled 绝不可假报 cancelled")
            self.assertEqual(crd["status"], "unsubmitted_residue")
            self.assertEqual(crd["deliveryState"], "unsubmitted_residue")
            self.assertEqual(crd["recoveryState"], "unsubmitted_residue_readonly")
            self.assertEqual(crd["cancelDisposition"], "unsubmitted_residue_readonly")
            self.assertTrue(crd.get("residueObserved"))
            self.assertFalse(crd.get("submitObserved"))
            self.assertFalse(crd.get("autoResendAllowed"))
            raw_r = bus.load_task(tid_r)
            self.assertIsInstance(raw_r.get("receiptBaseline"), dict, "write_unverified_cancelled 绝不可误清 receiptBaseline")
            self.assertTrue(raw_r["receiptBaseline"].get("available"))
            self.assertIsNone(raw_r.get("inFlightAttempt"))

            # 后续 recover_tasks 绝不重发、绝不篡改为 cancelled
            bus.recover_tasks(source="after_write_unverified_cancelled")
            st_r2 = bus.status_of(tid_r)
            self.assertEqual(st_r2["status"], "unsubmitted_residue")
            self.assertEqual(st_r2["recoveryState"], "unsubmitted_residue_readonly")
            self.assertEqual(self.host.read_state()["b_writes"], 0)

            # 3b) 写中超时 write_unverified_timeout -> unsubmitted_residue、保留 baseline、绝不盲重发
            self.host.reset_state(active_session="AgentSynapse", write_abort_mode="timeout_residue", write_phase_s=2.0)
            s_wt = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": "write mid timeout residue",
                "mode": "app", "window": "AgentSynapse", "noFlash": True, "waitTimeoutSeconds": 0.45,
            })
            self.assertFalse(s_wt["isError"])
            wtd = s_wt["data"]
            self.assertEqual(wtd["status"], "unsubmitted_residue")
            self.assertEqual(wtd["deliveryState"], "unsubmitted_residue")
            self.assertEqual(wtd["receiptDetail"], "write_unverified_timeout")
            self.assertTrue(wtd.get("residueObserved"))
            self.assertFalse(wtd.get("submitObserved"))
            self.assertFalse(wtd.get("autoResendAllowed"))
            self.assertIsInstance(wtd.get("receiptBaseline"), dict)

            # 3c) 已越写边界完成提交后才取消 -> 绝不假报 cancelled，诚实收敛 delivered_verified / cancelled_after_delivery，写入=1
            self.host.reset_state(active_session="OtherChatA", write_abort_mode="deliver_after_boundary", write_phase_s=0.6)
            s_del = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": "delivered after write boundary",
                "mode": "app", "window": "AgentSynapse", "noFlash": True, "waitTimeoutSeconds": 30.0,
            })
            sid_del = s_del["data"]["task"]
            self.assertEqual(s_del["data"]["deliveryState"], "waiting_target")

            self.host.update_state(active_session="AgentSynapse")
            self.host.wait_signal(self.host.crossed_write_signal, timeout=12.0, expect_record_id=sid_del)

            can_del = client.call_tool("synapse_cancel", {"task": sid_del, "from": cx})
            self.assertFalse(can_del["isError"])
            cdd = can_del["data"]
            self.assertFalse(cdd["cancelled"], "已越写边界完成提交绝不可假报 cancelled")
            self.assertEqual(cdd["status"], "woken")
            self.assertEqual(cdd["deliveryState"], "delivered_verified")
            self.assertTrue(cdd["receiptVerified"])
            self.assertEqual(cdd["recoveryState"], "cancelled_after_delivery")
            self.assertEqual(cdd["cancelDisposition"], "delivered_before_cancel_settled")
            self.assertEqual(self.host.read_state()["b_writes"], 1)
        finally:
            client.close()

    # ------------------------------------------------------------------
    # 场景 4：preflight_lock_failed 与 preflight_caller_gone — 绝不当成已写出，保留准确诊断，不盲重发
    # ------------------------------------------------------------------
    def test_04_preflight_lock_failed_and_caller_gone_never_treated_as_written_or_blind_resent(self) -> None:
        """preflight_lock_failed 与 preflight_caller_gone：清理空在途、绝不当成已写出、保留准确诊断、不盲重发。"""
        cx, ag = self._cx(), self._ag()
        client = _McpStdioClient(self.host.env)
        try:
            # 4a) waitTimeoutSeconds=0 遇到 preflight_lock_failed -> 立即返回 deferred + preflight_lock_failed，0 写入，无脏在途
            self.host.reset_state(active_session="AgentSynapse", lock_fail=True)
            s_lf0 = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": "lock failed immediate",
                "mode": "app", "window": "AgentSynapse", "noFlash": True, "waitTimeoutSeconds": 0,
            })
            self.assertFalse(s_lf0["isError"])
            lf0 = s_lf0["data"]
            self.assertEqual(lf0["deliveryState"], "deferred")
            self.assertEqual(lf0["receiptDetail"], "preflight_lock_failed")
            self.assertFalse(lf0["autoResendAllowed"])
            self.assertFalse(lf0["submitObserved"])
            self.assertFalse(lf0["receiptVerified"])
            self.assertIsNone(lf0.get("receiptBaseline"))
            self.assertEqual(self.host.read_state()["b_writes"], 0)

            # 4b) 候投任务（waiting_target）期间遇到 preflight_lock_failed -> 停止并如实暴露 preflight_lock_failed，绝不误标 submitted_unconfirmed
            self.host.reset_state(active_session="OtherChatA", lock_fail=False)
            prep_lf = client.call_tool("synapse_prepare", {"from": cx, "to": ag, "prompt": "lock failed during wait", "returnVia": "inline"})
            tid_lf = prep_lf["data"]["task"]
            s_lfw = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": prep_lf["data"]["marker"] + "lock failed during wait",
                "mode": "app", "window": "AgentSynapse", "noFlash": True, "waitTimeoutSeconds": 10.0,
            })
            self.assertEqual(s_lfw["data"]["deliveryState"], "waiting_target")

            self.host.update_state(lock_fail=True)
            dl_lf = time.monotonic() + 12.0
            st_lf = None
            while time.monotonic() < dl_lf:
                cur = client.call_tool("synapse_status", {"task": tid_lf})["data"]
                if cur.get("deliveryState") == "deferred" and cur.get("receiptDetail") == "preflight_lock_failed":
                    st_lf = cur
                    break
                time.sleep(0.04)
            self.assertIsNotNone(st_lf, f"候投锁失败未如实暴露: {client.call_tool('synapse_status', {'task': tid_lf})['data']}")
            assert st_lf is not None
            self.assertEqual(st_lf["recoveryState"], "wait_aborted")
            self.assertFalse(st_lf["autoResendAllowed"])
            self.assertFalse(st_lf["submitObserved"])
            self.assertIsNone(bus.load_task(tid_lf).get("inFlightAttempt"))
            self.assertIsNone(bus.load_task(tid_lf).get("receiptBaseline"))
            self.assertEqual(self.host.read_state()["b_writes"], 0)
            bus.recover_tasks(source="after_lock_failed")
            self.assertEqual(self.host.read_state()["b_writes"], 0)

            # 4c) preflight_caller_gone：原生检测到调用进程退出 -> 写前零写入、清理空在途、绝不误标已写出、不盲重发
            self.host.reset_state(active_session="AgentSynapse", force_caller_gone=True)
            self.host.clear_events()
            s_cg = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": "caller gone test",
                "mode": "app", "window": "AgentSynapse", "noFlash": True, "waitTimeoutSeconds": 0,
            })
            self.assertFalse(s_cg["isError"])
            cgd = s_cg["data"]
            self.assertEqual(cgd["deliveryState"], "deferred")
            self.assertEqual(cgd["receiptDetail"], "preflight_caller_gone")
            self.assertFalse(cgd["autoResendAllowed"])
            self.assertFalse(cgd["submitObserved"])
            self.assertFalse(cgd["receiptVerified"])
            self.assertIsNone(cgd.get("receiptBaseline"))
            self.assertEqual(self.host.read_state()["b_writes"], 0)
            evs_cg = [e for e in self.host.read_events() if e.get("op") == "bg-send"]
            self.assertEqual(len(evs_cg), 1, "preflight_caller_gone 绝不可盲重发")
            self.assertIsInstance(evs_cg[0]["callerPid"], int)
            self.assertGreater(evs_cg[0]["callerPid"], 0)
        finally:
            client.close()

    # ------------------------------------------------------------------
    # 场景 5：严格区分 waitTimeoutSeconds=0（立即尝试不误超时）vs waitTimeoutSeconds=1.5（有期限候投、到期不迟发）
    # ------------------------------------------------------------------
    def test_05_distinguish_zero_wait_immediate_vs_finite_wait_deadline(self) -> None:
        """区分 waitTimeoutSeconds=0（不传过期 deadline、立即尝试成功或即时退避）vs waitTimeoutSeconds=1.5（有期限候投）。"""
        cx, ag = self._cx(), self._ag()
        client = _McpStdioClient(self.host.env)
        try:
            # 5a) waitTimeoutSeconds=0 且目标已就绪 -> 不传 --deadline-epoch，立即单次成功，绝不误报 preflight_timeout
            self.host.reset_state(active_session="AgentSynapse", queue_wait_s=0.0)
            self.host.clear_events()
            s_ok0 = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": "immediate zero wait ok",
                "mode": "app", "window": "AgentSynapse", "noFlash": True, "waitTimeoutSeconds": 0,
            })
            self.assertFalse(s_ok0["isError"])
            self.assertEqual(s_ok0["data"]["deliveryState"], "delivered_verified")
            self.assertTrue(s_ok0["data"]["receiptVerified"])
            evs_ok0 = [e for e in self.host.read_events() if e.get("op") == "bg-send"]
            self.assertEqual(len(evs_ok0), 1)
            self.assertIsNone(evs_ok0[0]["deadlineEpoch"], "waitTimeoutSeconds=0 绝不可传 --deadline-epoch 0.0")
            self.assertIsNotNone(evs_ok0[0]["cancelFile"])
            self.assertIsInstance(evs_ok0[0]["callerPid"], int)

            # 5b) waitTimeoutSeconds=0 且会话不匹配 -> 立即退避 deferred + preflight_session_not_matched，绝不进 waiting_target、绝不误报 preflight_timeout
            self.host.reset_state(active_session="OtherChatA", queue_wait_s=0.0)
            self.host.clear_events()
            s_def0 = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": "immediate zero wait mismatch",
                "mode": "app", "window": "AgentSynapse", "noFlash": True, "waitTimeoutSeconds": 0,
            })
            self.assertFalse(s_def0["isError"])
            d0 = s_def0["data"]
            self.assertEqual(d0["deliveryState"], "deferred")
            self.assertEqual(d0["receiptDetail"], "preflight_session_not_matched")
            self.assertNotEqual(d0.get("recoveryState"), "wait_timeout")
            self.assertFalse(d0.get("waiting", False))
            evs_def0 = [e for e in self.host.read_events() if e.get("op") == "bg-send"]
            self.assertEqual(len(evs_def0), 1)
            self.assertIsNone(evs_def0[0]["deadlineEpoch"])
            # 切回目标会话也不应有后台迟发
            self.host.update_state(active_session="AgentSynapse")
            time.sleep(0.35)
            self.assertEqual(self.host.read_state()["b_writes"], 0)

            # 5c) waitTimeoutSeconds=1.5：有期限候投 -> 首跳与后台每次轮询均透传有效且一致的 --deadline-epoch，到期精准停止、0 迟发
            self.host.reset_state(active_session="OtherChatA", queue_wait_s=0.0)
            self.host.clear_events()
            t_start = time.time()
            s_fin = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": "finite 1.5s wait deadline",
                "mode": "app", "window": "AgentSynapse", "noFlash": True, "waitTimeoutSeconds": 1.5,
            })
            self.assertFalse(s_fin["isError"])
            fd = s_fin["data"]
            sid_f = fd["task"]
            self.assertEqual(fd["deliveryState"], "waiting_target")
            dl_expected = float(fd["waitDeadlineAt"])
            self.assertGreater(dl_expected, t_start + 1.0)
            self.assertLess(dl_expected, t_start + 2.2)

            dl_wait = time.monotonic() + 12.0
            st_fin = None
            while time.monotonic() < dl_wait:
                cur = client.call_tool("synapse_status", {"task": sid_f})["data"]
                if cur.get("recoveryState") == "wait_timeout":
                    st_fin = cur
                    break
                time.sleep(0.05)
            self.assertIsNotNone(st_fin)
            assert st_fin is not None
            self.assertEqual(st_fin["deliveryState"], "deferred")
            self.assertFalse(st_fin["autoResendAllowed"])

            evs_fin = [e for e in self.host.read_events() if e.get("op") == "bg-send"]
            self.assertGreaterEqual(len(evs_fin), 2, "候投期间应有首跳与至少一次后台轮询")
            for ev in evs_fin:
                self.assertIsNotNone(ev["deadlineEpoch"], "有限期候投每次调用都必须透传 --deadline-epoch")
                self.assertAlmostEqual(float(ev["deadlineEpoch"]), dl_expected, delta=0.05)
                self.assertTrue(str(ev["cancelFile"]).endswith(f"/{sid_f}/cancel.flag"))
                self.assertIsInstance(ev["callerPid"], int)

            # 到期后再切回目标会话：绝不迟发（0 写入）
            self.host.update_state(active_session="AgentSynapse")
            time.sleep(0.4)
            self.assertEqual(self.host.read_state()["b_writes"], 0)
        finally:
            client.close()

    # ------------------------------------------------------------------
    # 场景 6：防回退 — 历史派单期 waitDeadlineAt 绝不误杀任务完成后的 _deliver_wake 结果回传
    # ------------------------------------------------------------------
    def test_06_result_wake_not_blocked_by_stale_dispatch_wait_deadline(self) -> None:
        """任务派单阶段曾有过期的 waitDeadlineAt，执行完成后的 _deliver_wake 结果回传绝不能被误判为 wait_timeout。"""
        seen_cmds: list[list[str]] = []

        def fake_run(cmd: list[str], timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
            seen_cmds.append(list(cmd))
            return subprocess.CompletedProcess(
                cmd, 1, stdout=json.dumps({"ok": False, "detail": "preflight_session_not_matched"}), stderr="",
            )

        with mock.patch.object(adapters, "_run", side_effect=fake_run):
            wake_task = {
                "callerAgent": "agy",
                "callerSession": self.host.agy_target,
                "wakeMode": "app",
                "callerWindow": "AgentSynapse",
                "noFlash": True,
                "waitDeadlineAt": time.time() - 600.0,  # 10 分钟前派单期已过期的旧字段
                "lastWakeMessage": "【Synapse 回传】已完成",
            }
            res = adapters.wake_caller(wake_task, "【Synapse 回传】已完成")
        self.assertEqual(len(seen_cmds), 1, "结果回传阶段绝不能被派单期旧 waitDeadlineAt 误杀")
        self.assertNotIn("--deadline-epoch", seen_cmds[0])
        self.assertEqual(res["receiptDetail"], "preflight_session_not_matched")


if __name__ == "__main__":
    unittest.main()
