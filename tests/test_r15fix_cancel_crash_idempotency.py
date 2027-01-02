#!/usr/bin/env python3
"""R15fix 专项回归：两阶段写边界取消、截止时间严守、跨写边界 SIGKILL 崩溃防重发、并发竞态、归属鉴权与外部同文零接管。

全部用例使用严格隔离的临时 HOME / SYNAPSE_HOME / SYNAPSE_GUI_BIN / SYNAPSE_DISABLE_LAUNCHCTL=1 / SYNAPSE_NOTIFICATION_SINK
与可控隔离假宿主 + 真实独立子进程 SIGKILL，绝不触碰真实配置、真实宿主或用户会话。
"""
from __future__ import annotations

import json
import os
import signal
import sqlite3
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


def _append_agy_reply(tfile: Path, step: int, text: str) -> None:
    with tfile.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": step,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "status": "DONE",
            "content": text,
        }, ensure_ascii=False) + "\n")


def _init_codex_state_db(codex_home: Path, threads: list[tuple[str, Path, str]]) -> None:
    db_path = codex_home / "state_5.sqlite"
    with sqlite3.connect(db_path) as db:
        db.execute("CREATE TABLE IF NOT EXISTS threads (id TEXT PRIMARY KEY, rollout_path TEXT, title TEXT)")
        for tid, rpath, title in threads:
            db.execute("INSERT OR REPLACE INTO threads (id, rollout_path, title) VALUES (?, ?, ?)", (tid, str(rpath), title))
        db.commit()


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _wait_pid_dead(pid: int, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return
        time.sleep(0.02)


class _ControllableIsolatedHost:
    """可控隔离桌面宿主（支持慢在途延迟、写后屏障暂停供真实 SIGKILL、延迟落盘、冷启动慢耗时等）。"""

    def __init__(self, root: Path, *, backoff: str = "0.08,0.12,0.2") -> None:
        self.root = root
        self.home = root / "home"
        self.syn_home = self.home / ".agent-synapse"
        self.codex_home = self.home / ".codex"
        self.agy_brain = self.home / ".gemini" / "antigravity" / "brain"
        self.notify_sink = root / "notifications.jsonl"
        self.state_file = root / "host_state.json"
        self.events_file = root / "host_events.jsonl"
        self.barrier_signal = root / "barrier_reached.json"
        self.barrier_release = root / "barrier_release.flag"
        self.gui_bin = root / "fake-synapse-gui"

        self.home.mkdir(parents=True, exist_ok=True)
        self.syn_home.mkdir(mode=0o700, parents=True, exist_ok=True)
        (self.codex_home / "sessions").mkdir(parents=True, exist_ok=True)

        self.codex_caller = "019f0001-0000-7000-8000-000000000d53"
        self.codex_other = "ee000006-0000-4000-8000-000000000456"
        self.agy_target = "ee000002-0000-4000-8000-000000000336"

        threads: list[tuple[str, Path, str]] = []
        for cid, title in ((self.codex_caller, "CodexOwner"), (self.codex_other, "CodexStranger")):
            rp = self.codex_home / "sessions" / f"rollout-{cid}.jsonl"
            rp.write_text(json.dumps({"type": "session_meta", "payload": {"id": cid}}) + "\n", encoding="utf-8")
            threads.append((cid, rp, title))
        _init_codex_state_db(self.codex_home, threads)

        tdir = self.agy_brain / self.agy_target / ".system_generated" / "logs"
        tdir.mkdir(parents=True, exist_ok=True)
        self.agy_transcript = tdir / "transcript_full.jsonl"
        _append_agy_user(self.agy_transcript, 10, "init-agy-target")

        (self.syn_home / "config.json").write_text(json.dumps({
            "agentWakeModes": {"agy": "app", "codex": "app"},
            "agentApps": {"agy": "Antigravity", "codex": "ChatGPT"},
            "minIdleSeconds": 0.0,
            "idleTimeoutSeconds": 2.0,
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        self.write_state({
            "active_session": "OtherChatA",
            "expected_session": "AgentSynapse",
            "app_closed": False,
            "launch_delay_s": 0.0,
            "launch_succeed": False,
            "preflight_delay_s": 0.0,
            "write_delay_s": 0.0,
            "post_write_mode": "ok",
            "pause_after_write": False,
            "write_transcript_on_send": True,
            "b_writes": 0,
            "b_write_texts": [],
            "agy_next_step": 11,
            "agy_transcript": str(self.agy_transcript),
        })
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

    def reset_barrier(self) -> None:
        self.barrier_signal.unlink(missing_ok=True)
        self.barrier_release.unlink(missing_ok=True)

    def wait_barrier(self, timeout: float = 6.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.barrier_signal.is_file():
                try:
                    return json.loads(self.barrier_signal.read_text(encoding="utf-8"))
                except Exception:
                    pass
            time.sleep(0.02)
        raise TimeoutError("barrier_not_reached")

    def _write_fake_gui_bin(self) -> None:
        script = f"""#!{sys.executable}
import fcntl, json, os, sys, time
from pathlib import Path

ST_PATH = Path({str(self.state_file)!r})
EV_PATH = Path({str(self.events_file)!r})
BARRIER_SIG = Path({str(self.barrier_signal)!r})
BARRIER_REL = Path({str(self.barrier_release)!r})
LOCK_PATH = ST_PATH.with_suffix(".lock")

def log_event(ev):
    with EV_PATH.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(ev, ensure_ascii=False) + "\\n")

def load_st():
    with LOCK_PATH.open("a+", encoding="utf-8") as lfh:
        fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
        return json.loads(ST_PATH.read_text(encoding="utf-8"))

argv = sys.argv[1:]
op = argv[0] if argv else ""
now = time.time()
log_event({{"ts": now, "op": op, "pid": os.getpid(), "ppid": os.getppid(), "argv": argv}})

if op == "dismiss-notify":
    print(json.dumps({{"ok": True, "detail": "dismissed"}}))
    sys.exit(0)

if op == "launch-app":
    app = argv[argv.index("--app") + 1] if "--app" in argv else "Antigravity"
    st = load_st()
    ldelay = float(st.get("launch_delay_s") or 0.0)
    if ldelay > 0:
        time.sleep(ldelay)
    if st.get("launch_succeed"):
        print(json.dumps({{
            "ok": True, "action": "launch-app", "detail": "launched_composer_ready",
            "app": app, "pid": 92001, "launched": True, "alreadyRunning": False,
            "windowCount": 1, "composerReady": True,
            "expectedBundleId": "com.google.antigravity",
            "observedBundleId": "com.google.antigravity",
            "focusStolen": False, "activationObserved": False,
            "frontmostBefore": "ChatGPT", "frontmostAfter": "ChatGPT",
        }}))
        sys.exit(0)
    print(json.dumps({{
        "ok": False, "action": "launch-app", "detail": "preflight_cold_start_focus_risk_no_flash",
        "app": app, "pid": 92001, "launched": False, "alreadyRunning": False,
        "windowCount": 0, "composerReady": False,
        "focusStolen": False, "activationObserved": False,
        "frontmostBefore": "ChatGPT", "frontmostAfter": "ChatGPT",
    }}))
    sys.exit(1)

if op != "bg-send":
    print(json.dumps({{"ok": True, "detail": "ok"}}))
    sys.exit(0)

text = argv[argv.index("--text") + 1] if "--text" in argv else ""
st = load_st()

if st.get("app_closed"):
    if "--pid" not in argv:
        print(json.dumps({{"ok": False, "action": "bg-send", "detail": "app_not_running"}}))
        sys.exit(1)

pdelay = float(st.get("preflight_delay_s") or 0.0)
if pdelay > 0:
    time.sleep(pdelay)

st = load_st()
if st.get("active_session") != st.get("expected_session"):
    print(json.dumps({{"ok": False, "action": "bg-send", "detail": "preflight_session_not_matched"}}))
    sys.exit(1)

wdelay = float(st.get("write_delay_s") or 0.0)
if wdelay > 0:
    time.sleep(wdelay)

with LOCK_PATH.open("a+", encoding="utf-8") as lfh:
    fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
    st = json.loads(ST_PATH.read_text(encoding="utf-8"))
    pmode = st.get("post_write_mode", "ok")
    write_tx = bool(st.get("write_transcript_on_send", True))
    st["b_writes"] = int(st.get("b_writes") or 0) + 1
    st.setdefault("b_write_texts", []).append(text)
    written_step = None
    if write_tx and pmode == "ok":
        step = int(st["agy_next_step"])
        st["agy_next_step"] = step + 1
        written_step = step
        with Path(st["agy_transcript"]).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({{
                "step_index": step,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "status": "DONE",
                "content": f"<USER_REQUEST>\\n{{text}}\\n</USER_REQUEST>",
            }}, ensure_ascii=False) + "\\n")
    ST_PATH.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
    pause_after = bool(st.get("pause_after_write", False))

if pause_after:
    sig_payload = {{
        "worker_pid": os.getppid(),
        "gui_pid": os.getpid(),
        "b_writes": st["b_writes"],
        "written_step": written_step,
        "text": text,
    }}
    tmp_sig = BARRIER_SIG.with_suffix(".tmp")
    tmp_sig.write_text(json.dumps(sig_payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp_sig, BARRIER_SIG)
    dl = time.monotonic() + 15.0
    while time.monotonic() < dl and not BARRIER_REL.is_file():
        time.sleep(0.02)

if pmode in ("rpc_response_lost", "submit_unconfirmed", "chunk_overwrite_detected"):
    print(json.dumps({{"ok": False, "action": "bg-send", "detail": pmode}}))
    sys.exit(1)
if pmode == "submit_unconfirmed_skylight_cleared":
    print(json.dumps({{"ok": False, "action": "bg-send", "detail": "submit_unconfirmed_skylight_cleared"}}))
    sys.exit(1)

print(json.dumps({{"ok": True, "action": "bg-send", "detail": "skylight_zero_raise_verified"}}))
sys.exit(0)
"""
        self.gui_bin.write_text(script, encoding="utf-8")
        self.gui_bin.chmod(0o755)


class TestR15FixCancelCrashIdempotency(unittest.TestCase):
    """覆盖 R15fix 第 3 路全部 7 项核心场景（取消边界、截止时间、>2s 在途取消、真实 SIGKILL 崩溃恢复、并发竞态、归属鉴权与外部同文零接管）。"""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="synapse-r15fix-a3-")
        self.host = _ControllableIsolatedHost(Path(self._td.name))
        self._orig_env = os.environ.copy()
        os.environ.update(self.host.env)
        self._tracked_pids: list[int] = []

    def tearDown(self) -> None:
        self.host.barrier_release.write_text("release", encoding="utf-8")
        d_root = self.host.syn_home / "dispatches"
        if d_root.is_dir():
            for sub in d_root.iterdir():
                if sub.is_dir() and (sub / "pending_delivery.json").is_file():
                    try:
                        bus.cancel_task(sub.name, drain_timeout=0.3)
                    except Exception:
                        pass
        for pid in self._tracked_pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except Exception:
                pass
        time.sleep(0.15)
        os.environ.clear()
        os.environ.update(self._orig_env)
        self._td.cleanup()

    def _cx(self) -> str:
        return f"codex:{self.host.codex_caller}"

    def _stranger(self) -> str:
        return f"codex:{self.host.codex_other}"

    def _ag(self) -> str:
        return f"agy:{self.host.agy_target}"

    # ------------------------------------------------------------------
    # 场景 1：写前取消（原单 prepared->waiting_target 与 send-* 单向消息 + 写前竞态窗口）
    # ------------------------------------------------------------------
    def test_01_pre_write_cancel_prepared_and_one_way_zero_late_send(self) -> None:
        """原单与单向消息在写前队列及写前预检窗口取消：真正撤销，切回目标会话后 0 写入、0 迟发。"""
        cx, ag = self._cx(), self._ag()

        # 1a) prepared -> waiting_target 正常写前取消
        prep = bus.prepare(cx, ag, "pre-write cancel prepared", return_via="inline", no_flash=True)
        tid = prep["task"]
        s1 = bus.send_message(
            ag, prep["marker"] + "pre-write cancel prepared",
            caller_spec=cx, mode="app", window_title="AgentSynapse", no_flash=True,
        )
        self.assertEqual(s1["deliveryState"], "waiting_target")

        # 1b) send-* 单向消息写前取消
        s2 = bus.send_message(
            ag, "pre-write cancel one-way",
            caller_spec=cx, mode="app", window_title="AgentSynapse", no_flash=True, new_conversation=True,
        )
        sid = s2["task"]
        conv_id = s2["conversationId"]
        self.assertEqual(s2["deliveryState"], "waiting_target")

        c1 = bus.cancel_task(tid, caller_spec=cx)
        c2 = bus.cancel_task(sid, caller_spec=cx)
        self.assertEqual(c1["status"], "cancelled")
        self.assertEqual(c1["deliveryState"], "cancelled")
        self.assertTrue(c1["cancelled"])
        self.assertEqual(c1["cancelDisposition"], "cancelled_pre_write")
        self.assertFalse(c1["autoResendAllowed"])
        self.assertEqual(c2["status"], "cancelled")
        self.assertEqual(c2["deliveryState"], "cancelled")
        self.assertTrue(c2["cancelled"])
        self.assertEqual(c2["cancelDisposition"], "cancelled_pre_write")
        self.assertFalse((bus.task_folder(tid) / "pending_delivery.json").exists())
        self.assertFalse((bus._wait_record_folder(sid) / "pending_delivery.json").exists())

        # 对话记录同步为 cancelled
        conv_obj = conv_mod.get_conversation(conv_id)
        self.assertEqual(conv_obj["messages"][0]["status"], "cancelled")
        self.assertEqual(conv_obj["messages"][0]["deliveryState"], "cancelled")

        # 切回目标会话并跑恢复：0 写入、0 迟发
        self.host.update_state(active_session="AgentSynapse")
        time.sleep(0.45)
        bus.recover_tasks(source="after_pre_write_cancel")
        self.assertEqual(self.host.read_state()["b_writes"], 0)

        # 1c) 写前竞态窗口：poll 已进入 wake_caller 正在慢采集 baseline（尚未跨 write_gate），此时 cancel 必拦且 0 写入
        self.host.update_state(active_session="OtherChatA")
        prep_race = bus.prepare(cx, ag, "pre-write gate race", return_via="inline", no_flash=True)
        tid_r = prep_race["task"]
        with mock.patch.object(adapters, "find_gui_bin", return_value="/nonexistent/no-bg-waiter"), \
             mock.patch.object(
                 adapters, "_run",
                 return_value=subprocess.CompletedProcess([], 1, stdout=json.dumps({"ok": False, "detail": "preflight_session_not_matched"}), stderr=""),
             ):
            sr = bus.send_message(
                ag, prep_race["marker"] + "pre-write gate race",
                caller_spec=cx, mode="app", window_title="AgentSynapse", no_flash=True, wait_timeout=30.0,
            )
            self.assertEqual(sr["deliveryState"], "waiting_target")

        self.host.update_state(active_session="AgentSynapse")
        entered_baseline = threading.Event()
        release_baseline = threading.Event()
        orig_capture = receipt_mod.capture_session_baseline

        def slow_capture(agent: str, sess: str, mod: Any) -> dict[str, Any]:
            entered_baseline.set()
            release_baseline.wait(timeout=3.0)
            return orig_capture(agent, sess, mod)

        poll_res: dict[str, Any] = {}
        with mock.patch.object(receipt_mod, "capture_session_baseline", side_effect=slow_capture):
            th_poll = threading.Thread(target=lambda: poll_res.update(bus.poll_delivery_wait_once(tid_r)))
            th_poll.start()
            self.assertTrue(entered_baseline.wait(timeout=2.0))
            cancel_holder: dict[str, Any] = {}
            th_can = threading.Thread(target=lambda: cancel_holder.update(bus.cancel_task(tid_r, caller_spec=cx, drain_timeout=2.0)))
            th_can.start()
            time.sleep(0.1)
            release_baseline.set()
            th_poll.join(timeout=4.0)
            th_can.join(timeout=4.0)

        self.assertEqual(cancel_holder["status"], "cancelled")
        self.assertTrue(cancel_holder["cancelled"])
        self.assertEqual(poll_res.get("reason"), "cancelled")
        self.assertEqual(self.host.read_state()["b_writes"], 0)

    # ------------------------------------------------------------------
    # 场景 2：截止时间（waitDeadlineAt）在慢预检与冷启动边界下严格生效，绝不超时后迟发
    # ------------------------------------------------------------------
    def test_02_wait_deadline_strictly_enforced_across_slow_preflight_and_cold_start(self) -> None:
        """慢 baseline / 慢冷启动跨过 waitDeadlineAt 后，write_gate 必拦且 0 写入、0 迟发。"""
        cx, ag = self._cx(), self._ag()

        # 2a) 慢 capture_session_baseline 跨越 waitDeadlineAt -> write_gate 写前阻断，0 写入
        prep_dl = bus.prepare(cx, ag, "deadline slow baseline", return_via="inline", no_flash=True)
        tid_dl = prep_dl["task"]
        with mock.patch.object(adapters, "find_gui_bin", return_value="/nonexistent/no-bg-waiter"), \
             mock.patch.object(
                 adapters, "_run",
                 return_value=subprocess.CompletedProcess([], 1, stdout=json.dumps({"ok": False, "detail": "preflight_session_not_matched"}), stderr=""),
             ):
            s_dl = bus.send_message(
                ag, prep_dl["marker"] + "deadline slow baseline",
                caller_spec=cx, mode="app", window_title="AgentSynapse", no_flash=True, wait_timeout=0.30,
            )
            self.assertEqual(s_dl["deliveryState"], "waiting_target")

        # 切回目标会话，但让 baseline 采集耗时 0.45s 越过 waitDeadlineAt
        self.host.update_state(active_session="AgentSynapse")
        orig_cap = receipt_mod.capture_session_baseline

        def slow_cap(agent: str, sess: str, mod: Any) -> dict[str, Any]:
            time.sleep(0.45)
            return orig_cap(agent, sess, mod)

        with mock.patch.object(receipt_mod, "capture_session_baseline", side_effect=slow_cap):
            out_dl = bus.poll_delivery_wait_once(tid_dl)

        self.assertEqual(out_dl["action"], "stop")
        self.assertEqual(out_dl["reason"], "wait_timeout")
        self.assertEqual(self.host.read_state()["b_writes"], 0)
        st_dl = bus.status_of(tid_dl)
        self.assertEqual(st_dl["recoveryState"], "wait_timeout")
        self.assertFalse(st_dl["autoResendAllowed"])
        self.assertFalse((bus.task_folder(tid_dl) / "pending_delivery.json").exists())

        # 2b) 冷启动 launch-app 耗时跨越 waitDeadlineAt -> 二次 bg-send 写前必拦，0 写入
        self.host.update_state(active_session="OtherChatA", app_closed=False, launch_delay_s=0.0, launch_succeed=False)
        prep_cs = bus.prepare(cx, ag, "deadline cold start", return_via="inline", no_flash=True)
        tid_cs = prep_cs["task"]
        with mock.patch.object(adapters, "find_gui_bin", return_value="/nonexistent/no-bg-waiter"), \
             mock.patch.object(
                 adapters, "_run",
                 return_value=subprocess.CompletedProcess([], 1, stdout=json.dumps({"ok": False, "detail": "preflight_session_not_matched"}), stderr=""),
             ):
            s_cs = bus.send_message(
                ag, prep_cs["marker"] + "deadline cold start",
                caller_spec=cx, mode="app", window_title="AgentSynapse", no_flash=True, wait_timeout=0.35,
            )
            self.assertEqual(s_cs["deliveryState"], "waiting_target")

        # 首次 bg-send 返回 app_not_running，随后 launch-app 耗时 0.55s 超过 waitDeadlineAt，即使 launch 成功也绝不能发起二次 bg-send 写目标
        self.host.update_state(active_session="AgentSynapse", app_closed=True, launch_delay_s=0.55, launch_succeed=True)
        out_cs = bus.poll_delivery_wait_once(tid_cs)
        self.assertEqual(out_cs["action"], "stop")
        self.assertEqual(out_cs["reason"], "wait_timeout")
        self.assertEqual(self.host.read_state()["b_writes"], 0)
        self.assertEqual(bus.status_of(tid_cs)["recoveryState"], "wait_timeout")
        self.assertFalse(bus.status_of(tid_cs)["autoResendAllowed"])

    # ------------------------------------------------------------------
    # 场景 3：在途投递超过 2 秒（3.2s）期间发起取消（原单 + send-* + 写后未确认 + 慢预检零写）
    # ------------------------------------------------------------------
    def test_03_cancel_during_slow_inflight_over_2s_never_lies_cancelled_and_converges_honestly(self) -> None:
        """在途投递超过 2 秒（3.2s）时调用取消：绝不假报 cancelled，如实反馈在途状态，完成后正确收敛且绝不二次补发。"""
        cx, ag = self._cx(), self._ag()

        for kind in ("prepared", "send"):
            with self.subTest(kind=kind):
                self.host.update_state(
                    active_session="OtherChatA",
                    app_closed=False,
                    preflight_delay_s=0.0,
                    write_delay_s=0.0,
                    post_write_mode="ok",
                    write_transcript_on_send=True,
                    b_writes=0,
                    b_write_texts=[],
                )
                if kind == "prepared":
                    prep = bus.prepare(cx, ag, f"slow inflight {kind}", return_via="inline", no_flash=True, new_conversation=True)
                    rec_id = prep["task"]
                    conv_id = prep["conversationId"]
                    sent = bus.send_message(
                        ag, prep["marker"] + f"slow inflight {kind}",
                        caller_spec=cx, mode="app", window_title="AgentSynapse", no_flash=True,
                    )
                else:
                    sent = bus.send_message(
                        ag, f"slow inflight {kind}",
                        caller_spec=cx, mode="app", window_title="AgentSynapse", no_flash=True, new_conversation=True,
                    )
                    rec_id = sent["task"]
                    conv_id = sent["conversationId"]
                self.assertEqual(sent["deliveryState"], "waiting_target")

                # 切回目标会话并让 bg-send 写操作在途持续 3.2 秒（远超旧 2.0s 锁等待）
                self.host.update_state(active_session="AgentSynapse", write_delay_s=3.2)

                # 等待后台 _deliver_wait 跨过 write_gate 落盘 inFlightAttempt
                tdir = bus._wait_record_folder(rec_id)
                dl_inf = time.monotonic() + 4.0
                while time.monotonic() < dl_inf:
                    raw = json.loads((tdir / "task.json").read_text(encoding="utf-8"))
                    if isinstance(raw.get("inFlightAttempt"), dict):
                        break
                    time.sleep(0.03)
                else:
                    self.fail(f"{kind}: inFlightAttempt 未在预期时间内落盘")

                # 在途约 0.2s 时调用 cancel_task（drain_timeout=1.2s，仍远小于 3.2s 在途耗时）
                t0 = time.monotonic()
                can_res = bus.cancel_task(rec_id, caller_spec=cx, drain_timeout=1.2)
                can_elapsed = time.monotonic() - t0
                self.assertLess(can_elapsed, 2.5, "cancel_task 不得卡死等待 45s")

                # 核心硬断言：绝不可假报 cancelled！
                self.assertNotEqual(can_res["status"], "cancelled")
                self.assertNotEqual(can_res.get("deliveryState"), "cancelled")
                self.assertFalse(can_res.get("cancelled"))
                self.assertTrue(can_res.get("inFlight"))
                self.assertTrue(can_res.get("cancelRequested"))
                self.assertEqual(can_res.get("cancelDisposition"), "in_flight_cannot_revoke")
                self.assertEqual(can_res["status"], "sending")
                self.assertEqual(can_res["deliveryState"], "sending")
                self.assertFalse(can_res.get("autoResendAllowed"))
                self.assertFalse((tdir / "pending_delivery.json").exists())

                # 等待 3.2s 在途投递真实完成并收敛
                dl_end = time.monotonic() + 6.0
                settled: Optional[dict[str, Any]] = None
                while time.monotonic() < dl_end:
                    cur = bus.status_of(rec_id)
                    if cur.get("deliveryState") == "delivered_verified" and not cur.get("workerActive"):
                        settled = cur
                        break
                    time.sleep(0.05)
                self.assertIsNotNone(settled, f"{kind}: 在途完成后未能诚实收敛实收: {bus.status_of(rec_id)}")
                assert settled is not None
                self.assertEqual(settled["status"], "woken")
                self.assertTrue(settled["receiptVerified"])
                self.assertTrue(settled["submitObserved"])
                self.assertEqual(settled["recoveryState"], "cancelled_after_delivery")
                self.assertEqual(settled["cancelDisposition"], "delivered_before_cancel_settled")
                self.assertFalse(settled["autoResendAllowed"])
                if kind == "prepared":
                    self.assertFalse(settled.get("autoConfirmed", False), "中途取消后必须停止后续自动 confirm/监听")
                    self.assertTrue(settled["dispatchDelivery"]["receiptVerified"])
                else:
                    self.assertTrue((tdir / "receipt.json").is_file())

                # 宿主写入次数严格为 1，绝不二次补发；对话时间线与真实实收一致
                time.sleep(0.3)
                self.assertEqual(self.host.read_state()["b_writes"], 1)
                conv_after = conv_mod.get_conversation(conv_id)
                self.assertTrue(conv_after["messages"][0]["receiptVerified"])
                self.assertEqual(conv_after["messages"][0]["deliveryState"], "delivered_verified")

        # 3b) >2s 慢在途最终返回 submitted_unconfirmed（如 rpc_response_lost）且中途被取消：绝不可吞掉未确认事实或假报 cancelled
        self.host.update_state(
            active_session="OtherChatA",
            write_delay_s=0.0,
            post_write_mode="rpc_response_lost",
            write_transcript_on_send=False,
            b_writes=0,
        )
        s_unconf = bus.send_message(
            ag, "slow inflight unconfirmed",
            caller_spec=cx, mode="app", window_title="AgentSynapse", no_flash=True,
        )
        sid_u = s_unconf["task"]
        self.host.update_state(active_session="AgentSynapse", write_delay_s=2.6)
        tdir_u = bus._wait_record_folder(sid_u)
        dl_u = time.monotonic() + 4.0
        while time.monotonic() < dl_u:
            if isinstance(json.loads((tdir_u / "task.json").read_text(encoding="utf-8")).get("inFlightAttempt"), dict):
                break
            time.sleep(0.03)
        can_u = bus.cancel_task(sid_u, caller_spec=cx, drain_timeout=0.6)
        self.assertEqual(can_u["status"], "sending")
        self.assertFalse(can_u["cancelled"])
        dl_u2 = time.monotonic() + 5.0
        final_u = None
        while time.monotonic() < dl_u2:
            cur_u = bus.status_of(sid_u)
            if cur_u.get("deliveryState") == "submitted_unconfirmed":
                final_u = cur_u
                break
            time.sleep(0.05)
        self.assertIsNotNone(final_u)
        assert final_u is not None
        self.assertEqual(final_u["recoveryState"], "unconfirmed_readonly")
        self.assertEqual(final_u["cancelDisposition"], "submitted_unconfirmed_readonly")
        self.assertFalse(final_u["autoResendAllowed"])
        self.assertEqual(self.host.read_state()["b_writes"], 1)

        # 3c) >2s 慢预检最终返回确凿写前退避（0 写入）且中途被取消：cancel 当下诚实报 sending，退避返回后安全收敛为 cancelled 且 0 写入
        self.host.update_state(
            active_session="OtherChatA",
            preflight_delay_s=0.0,
            write_delay_s=0.0,
            post_write_mode="ok",
            b_writes=0,
        )
        s_pre = bus.send_message(
            ag, "slow preflight then cancel",
            caller_spec=cx, mode="app", window_title="AgentSynapse", no_flash=True,
        )
        sid_p = s_pre["task"]
        self.host.update_state(preflight_delay_s=2.4)
        tdir_p = bus._wait_record_folder(sid_p)
        dl_p = time.monotonic() + 4.0
        while time.monotonic() < dl_p:
            if isinstance(json.loads((tdir_p / "task.json").read_text(encoding="utf-8")).get("inFlightAttempt"), dict):
                break
            time.sleep(0.03)
        can_p = bus.cancel_task(sid_p, caller_spec=cx, drain_timeout=0.5)
        self.assertEqual(can_p["status"], "sending")
        self.assertFalse(can_p["cancelled"])
        dl_p2 = time.monotonic() + 5.0
        final_p = None
        while time.monotonic() < dl_p2:
            cur_p = bus.status_of(sid_p)
            if cur_p.get("status") == "cancelled":
                final_p = cur_p
                break
            time.sleep(0.05)
        self.assertIsNotNone(final_p)
        assert final_p is not None
        self.assertEqual(final_p["deliveryState"], "cancelled")
        self.assertEqual(self.host.read_state()["b_writes"], 0)

    # ------------------------------------------------------------------
    # 场景 4：已写/已提交后尚未落盘回执时 SIGKILL 强杀隔离 worker（原单与 send-* + 并发恢复）
    # ------------------------------------------------------------------
    def test_04_sigkill_worker_after_host_write_never_resends_and_converges_readonly(self) -> None:
        """真实独立子进程 SIGKILL：宿主已写/已提交、回执未落盘 -> 并发 recover_tasks 写入严格为 1，精准只读收敛实收或保留 unconfirmed_readonly。"""
        cx, ag = self._cx(), self._ag()

        # 4a & 4b) 宿主已提交并落 transcript，worker 在收 JSON 前被 SIGKILL -> 并发恢复写入=1 且只读收敛 delivered_verified
        for kind in ("prepared", "send"):
            with self.subTest(case="sigkill_after_commit_converge", kind=kind):
                self.host.reset_barrier()
                self.host.update_state(
                    active_session="OtherChatA",
                    preflight_delay_s=0.0,
                    write_delay_s=0.0,
                    post_write_mode="ok",
                    pause_after_write=False,
                    write_transcript_on_send=True,
                    b_writes=0,
                    b_write_texts=[],
                )
                if kind == "prepared":
                    prep = bus.prepare(cx, ag, f"sigkill converge {kind}", return_via="inline", no_flash=True, new_conversation=True)
                    rec_id = prep["task"]
                    conv_id = prep["conversationId"]
                    sent = bus.send_message(
                        ag, prep["marker"] + f"sigkill converge {kind}",
                        caller_spec=cx, mode="app", window_title="AgentSynapse", no_flash=True,
                    )
                else:
                    sent = bus.send_message(
                        ag, f"sigkill converge {kind}",
                        caller_spec=cx, mode="app", window_title="AgentSynapse", no_flash=True, new_conversation=True,
                    )
                    rec_id = sent["task"]
                    conv_id = sent["conversationId"]
                self.assertEqual(sent["deliveryState"], "waiting_target")

                # 切回 B 并开启写后屏障：宿主写 transcript（b_writes=1）后暂停，等待强杀 worker
                self.host.update_state(active_session="AgentSynapse", pause_after_write=True)
                sig_info = self.host.wait_barrier(timeout=6.0)
                worker_pid = int(sig_info["worker_pid"])
                gui_pid = int(sig_info["gui_pid"])
                self._tracked_pids.extend([worker_pid, gui_pid])
                self.assertEqual(sig_info["b_writes"], 1)

                # 强杀前核验磁盘已原子持久化在途证明（含 receiptBaseline、expectedSha256、sendAttemptedAt）
                tdir = bus._wait_record_folder(rec_id)
                disk_before_kill = json.loads((tdir / "task.json").read_text(encoding="utf-8"))
                self.assertIsInstance(disk_before_kill.get("inFlightAttempt"), dict)
                self.assertEqual(disk_before_kill["inFlightAttempt"]["stage"], "write_in_flight")
                self.assertTrue(disk_before_kill["inFlightAttempt"]["receiptBaseline"]["available"])
                self.assertRegex(disk_before_kill["inFlightAttempt"]["expectedSha256"], r"^[0-9a-f]{64}$")
                self.assertIsNotNone(disk_before_kill.get("sendAttemptedAt"))

                # 真实 SIGKILL 强杀 _deliver_wait worker 与 fake-gui
                os.kill(worker_pid, signal.SIGKILL)
                try:
                    os.kill(gui_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                _wait_pid_dead(worker_pid)
                _wait_pid_dead(gui_pid)
                self.host.update_state(pause_after_write=False)

                # 4 路并发 recover_tasks() 模拟多 MCP 重启恢复
                summaries: list[dict[str, Any]] = []
                threads = [
                    threading.Thread(target=lambda idx=i: summaries.append(bus.recover_tasks(source=f"crash_rec_{idx}")))
                    for i in range(4)
                ]
                for th in threads:
                    th.start()
                for th in threads:
                    th.join(timeout=8.0)

                # 宿主写入次数严格为 1，绝不重发！
                self.assertEqual(self.host.read_state()["b_writes"], 1)
                self.assertFalse((tdir / "pending_delivery.json").exists())
                st_after = bus.status_of(rec_id)
                self.assertIsNone(st_after.get("inFlightAttempt"))
                self.assertFalse(st_after.get("autoResendAllowed"))
                if kind == "prepared":
                    self.assertEqual(st_after["status"], "watching")
                    self.assertTrue(st_after.get("autoConfirmed"))
                    self.assertTrue(st_after["dispatchDelivery"]["receiptVerified"])
                    self.assertTrue(st_after["dispatchDelivery"]["recoveredFromCrash"])
                    # 写入 AGY 回复并推进 step 计数器，验证原请求仍可正常取回终答
                    rep_step = int(self.host.read_state()["agy_next_step"])
                    _append_agy_reply(self.host.agy_transcript, rep_step, "AFTER_SIGKILL_REPLY_OK")
                    self.host.update_state(agy_next_step=rep_step + 1)
                    res_fin = bus.result_of(rec_id, caller_spec=cx, wait_seconds=1.5)
                    self.assertEqual(res_fin["text"], "AFTER_SIGKILL_REPLY_OK")
                else:
                    self.assertEqual(st_after["status"], "woken")
                    self.assertEqual(st_after["deliveryState"], "delivered_verified")
                    self.assertTrue(st_after["receiptVerified"])
                    self.assertTrue((tdir / "receipt.json").is_file())
                    conv_after = conv_mod.get_conversation(conv_id)
                    self.assertTrue(conv_after["messages"][0]["receiptVerified"])

        # 4c) 宿主已写但 transcript 尚未落盘时 SIGKILL（stage=write_in_flight）-> 严禁重发，保留 unconfirmed_readonly
        for kind in ("prepared", "send"):
            with self.subTest(case="sigkill_unconfirmed_readonly", kind=kind):
                self.host.reset_barrier()
                self.host.update_state(
                    active_session="OtherChatA",
                    post_write_mode="ok",
                    pause_after_write=False,
                    write_transcript_on_send=False,
                    b_writes=0,
                )
                if kind == "prepared":
                    prep = bus.prepare(cx, ag, f"sigkill unconfirmed {kind}", return_via="inline", no_flash=True)
                    rec_id = prep["task"]
                    sent = bus.send_message(
                        ag, prep["marker"] + f"sigkill unconfirmed {kind}",
                        caller_spec=cx, mode="app", window_title="AgentSynapse", no_flash=True,
                    )
                else:
                    sent = bus.send_message(
                        ag, f"sigkill unconfirmed {kind}",
                        caller_spec=cx, mode="app", window_title="AgentSynapse", no_flash=True,
                    )
                    rec_id = sent["task"]
                self.assertEqual(sent["deliveryState"], "waiting_target")

                self.host.update_state(active_session="AgentSynapse", pause_after_write=True)
                sig_info = self.host.wait_barrier(timeout=6.0)
                worker_pid = int(sig_info["worker_pid"])
                gui_pid = int(sig_info["gui_pid"])
                self._tracked_pids.extend([worker_pid, gui_pid])
                os.kill(worker_pid, signal.SIGKILL)
                try:
                    os.kill(gui_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                _wait_pid_dead(worker_pid)
                _wait_pid_dead(gui_pid)
                self.host.update_state(pause_after_write=False)

                # 多次重复恢复均绝不重发
                for r_idx in range(3):
                    bus.recover_tasks(source=f"unconf_rec_{r_idx}")
                self.assertEqual(self.host.read_state()["b_writes"], 1)
                st_u = bus.status_of(rec_id)
                self.assertEqual(st_u["deliveryState"], "submitted_unconfirmed")
                self.assertEqual(st_u["recoveryState"], "unconfirmed_readonly")
                self.assertFalse(st_u["receiptVerified"])
                self.assertFalse(st_u["autoResendAllowed"])
                self.assertFalse((bus._wait_record_folder(rec_id) / "pending_delivery.json").exists())

        # 4d) 驱动已证实提交（stage=submit_observed）后在 verify_session_receipt 等待期间 SIGKILL ->
        #     首次 recover_tasks 保留 unconfirmed_readonly(submitObserved=True)，真实 transcript 晚到后再只读收敛，写入严格为 1
        self.host.reset_barrier()
        self.host.update_state(
            active_session="OtherChatA",
            post_write_mode="ok",
            pause_after_write=False,
            write_transcript_on_send=False,
            b_writes=0,
        )
        os.environ["SYNAPSE_RECEIPT_TIMEOUT"] = "5.0"
        try:
            body_late = "sigkill after submit_observed delayed flush"
            s_so = bus.send_message(
                ag, body_late,
                caller_spec=cx, mode="app", window_title="AgentSynapse", no_flash=True,
            )
            sid_so = s_so["task"]
            self.assertEqual(s_so["deliveryState"], "waiting_target")
            self.host.update_state(active_session="AgentSynapse")

            tdir_so = bus._wait_record_folder(sid_so)
            so_pid = 0
            dl_so = time.monotonic() + 5.0
            while time.monotonic() < dl_so:
                raw_so = json.loads((tdir_so / "task.json").read_text(encoding="utf-8"))
                inf_so = raw_so.get("inFlightAttempt")
                if isinstance(inf_so, dict) and inf_so.get("stage") == "submit_observed":
                    so_pid = int(inf_so["pid"])
                    break
                time.sleep(0.02)
            self.assertGreater(so_pid, 0, "未观测到 stage=submit_observed 落盘")
            self._tracked_pids.append(so_pid)
            os.kill(so_pid, signal.SIGKILL)
            _wait_pid_dead(so_pid)
        finally:
            os.environ["SYNAPSE_RECEIPT_TIMEOUT"] = "0.35"

        bus.recover_tasks(source="after_submit_observed_kill_1")
        self.assertEqual(self.host.read_state()["b_writes"], 1)
        st_so1 = bus.status_of(sid_so)
        self.assertEqual(st_so1["recoveryState"], "unconfirmed_readonly")
        self.assertTrue(st_so1["submitObserved"])
        self.assertFalse(st_so1["receiptVerified"])
        self.assertFalse(st_so1["autoResendAllowed"])

        # 模拟原会话 transcript 异步刷盘 -> 再次恢复仅只读核验收敛，0 重发
        cur_step = self.host.read_state()["agy_next_step"]
        _append_agy_user(self.host.agy_transcript, cur_step, body_late)
        self.host.update_state(agy_next_step=cur_step + 1)
        bus.recover_tasks(source="after_submit_observed_kill_2")
        self.assertEqual(self.host.read_state()["b_writes"], 1)
        st_so2 = bus.status_of(sid_so)
        self.assertEqual(st_so2["status"], "woken")
        self.assertEqual(st_so2["deliveryState"], "delivered_verified")
        self.assertTrue(st_so2["receiptVerified"])

        # 4e) 首次同步 send_message（尚未进 waiting_target）在宿主已写后被 SIGKILL（覆盖 prepared 与 send-*）-> 恢复绝不重发并只读收敛
        for kind in ("prepared", "send"):
            with self.subTest(case="sigkill_initial_send_converge", kind=kind):
                self.host.reset_barrier()
                self.host.update_state(
                    active_session="AgentSynapse",
                    preflight_delay_s=0.0,
                    write_delay_s=0.0,
                    post_write_mode="ok",
                    pause_after_write=True,
                    write_transcript_on_send=True,
                    b_writes=0,
                    b_write_texts=[],
                )
                if kind == "prepared":
                    prep_init = bus.prepare(cx, ag, f"initial sigkill {kind}", return_via="inline", no_flash=True)
                    rec_init_id: Optional[str] = prep_init["task"]
                    send_text = prep_init["marker"] + f"initial sigkill {kind}"
                else:
                    rec_init_id = None
                    send_text = f"initial sigkill {kind}"

                child_code = (
                    "from synapse import bus; "
                    f"bus.send_message({ag!r}, {send_text!r}, caller_spec={cx!r}, "
                    "mode='app', window_title='AgentSynapse', no_flash=True)"
                )
                child = subprocess.Popen(
                    [sys.executable, "-B", "-c", child_code],
                    env=self.host.env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                self._tracked_pids.append(child.pid)
                sig_i = self.host.wait_barrier(timeout=6.0)
                self.assertEqual(sig_i["b_writes"], 1)
                self.assertEqual(int(sig_i["worker_pid"]), child.pid)
                os.kill(child.pid, signal.SIGKILL)
                try:
                    os.kill(int(sig_i["gui_pid"]), signal.SIGKILL)
                except ProcessLookupError:
                    pass
                child.wait(timeout=5.0)
                _wait_pid_dead(int(sig_i["gui_pid"]))
                self.host.update_state(pause_after_write=False)

                if rec_init_id is None:
                    # 定位刚持久化了 inFlightAttempt 的 send-* 目录
                    cands = [
                        p.name for p in (self.host.syn_home / "dispatches").iterdir()
                        if p.is_dir() and p.name.startswith("send-")
                        and isinstance(json.loads((p / "task.json").read_text(encoding="utf-8")).get("inFlightAttempt"), dict)
                    ]
                    self.assertEqual(len(cands), 1, f"应存在唯一在途崩溃 send-* 记录: {cands}")
                    rec_init_id = cands[0]

                bus.recover_tasks(source=f"after_init_kill_{kind}")
                self.assertEqual(self.host.read_state()["b_writes"], 1)
                st_i = bus.status_of(rec_init_id)
                self.assertIsNone(st_i.get("inFlightAttempt"))
                if kind == "prepared":
                    self.assertEqual(st_i["status"], "watching")
                    self.assertTrue(st_i.get("autoConfirmed"))
                    self.assertTrue(st_i["dispatchDelivery"]["receiptVerified"])
                else:
                    self.assertEqual(st_i["status"], "woken")
                    self.assertEqual(st_i["deliveryState"], "delivered_verified")
                    self.assertTrue(st_i["receiptVerified"])

    # ------------------------------------------------------------------
    # 场景 5：写前预检退避期间崩溃 vs 跨写边界后崩溃的精确区分
    # ------------------------------------------------------------------
    def test_05_distinguish_presend_backoff_crash_vs_post_write_boundary_crash(self) -> None:
        """写前退避睡眠期被 SIGKILL（无 inFlightAttempt/无基线）-> 恢复安全续等并单次送达；跨写边界崩溃 -> 绝不重发。"""
        cx, ag = self._cx(), self._ag()
        self.host.update_state(
            active_session="OtherChatA",
            preflight_delay_s=0.0,
            write_delay_s=0.0,
            post_write_mode="ok",
            pause_after_write=False,
            write_transcript_on_send=True,
            b_writes=0,
        )
        # 使用较长退避窗确保 worker 处于写前退避睡眠期
        os.environ["SYNAPSE_DELIVER_WAIT_BACKOFF"] = "0.1,3.0"
        try:
            s_pre = bus.send_message(
                ag, "presend backoff crash resume",
                caller_spec=cx, mode="app", window_title="AgentSynapse", no_flash=True,
            )
            sid = s_pre["task"]
            self.assertEqual(s_pre["deliveryState"], "waiting_target")

            # 等待后台 _deliver_wait 完成至少 1 次写前复检并进入 3s 退避睡眠
            tdir = bus._wait_record_folder(sid)
            dl = time.monotonic() + 4.0
            worker_pid = 0
            while time.monotonic() < dl:
                cur = json.loads((tdir / "task.json").read_text(encoding="utf-8"))
                if int(cur.get("waitAttempts") or 0) >= 2 and cur.get("inFlightAttempt") is None:
                    evs = [e for e in self.host.read_events() if e.get("op") == "bg-send"]
                    if len(evs) >= 2:
                        worker_pid = int(evs[-1]["ppid"])
                        break
                time.sleep(0.03)
            self.assertGreater(worker_pid, 0)
            self._tracked_pids.append(worker_pid)

            # 核验磁盘确实无在途写边界痕迹
            disk_pre = json.loads((tdir / "task.json").read_text(encoding="utf-8"))
            self.assertIsNone(disk_pre.get("inFlightAttempt"))
            self.assertIsNone(disk_pre.get("receiptBaseline"))
            self.assertIsNone(disk_pre.get("sendAttemptedAt"))
            self.assertEqual(self.host.read_state()["b_writes"], 0)

            # 睡眠期 SIGKILL worker
            os.kill(worker_pid, signal.SIGKILL)
            _wait_pid_dead(worker_pid)
        finally:
            os.environ["SYNAPSE_DELIVER_WAIT_BACKOFF"] = "0.08,0.12,0.2"

        # 切回目标会话并恢复：应识别为确凿写前零写入退避，安全拉起新 waiter 并恰好投递 1 次
        self.host.update_state(active_session="AgentSynapse")
        rec_sum = bus.recover_tasks(source="after_presend_backoff_kill")
        resumed_ids = [item["task"] for item in rec_sum.get("resumedDeliveryWait", [])]
        self.assertIn(sid, resumed_ids)

        dl_ok = time.monotonic() + 5.0
        while time.monotonic() < dl_ok:
            st_ok = bus.status_of(sid)
            if st_ok.get("deliveryState") == "delivered_verified":
                break
            time.sleep(0.05)
        st_fin = bus.status_of(sid)
        self.assertEqual(st_fin["status"], "woken")
        self.assertTrue(st_fin["receiptVerified"])
        self.assertEqual(self.host.read_state()["b_writes"], 1)

    # ------------------------------------------------------------------
    # 场景 6：取消与并发 recover_tasks / wake_retry / synapse_send 幂等键竞态
    # ------------------------------------------------------------------
    def test_06_cancel_races_with_concurrent_recover_wake_retry_and_idempotency_key(self) -> None:
        """取消与并发 recover_tasks / wake_retry / 同 idempotencyKey send 竞态：绝不复活、绝不双发。"""
        cx, ag = self._cx(), self._ag()

        # 6a) 写前取消 + 同 idempotencyKey 重试 -> 返回 deduplicated cancelled，0 写入
        self.host.update_state(active_session="OtherChatA", b_writes=0, write_delay_s=0.0)
        s1 = bus.send_message(
            ag, "idem cancel body",
            caller_spec=cx, mode="app", window_title="AgentSynapse", no_flash=True,
            new_conversation=True, idempotency_key="idem-cancel-01",
        )
        sid1 = s1["task"]
        cid1 = s1["conversationId"]
        self.assertEqual(s1["deliveryState"], "waiting_target")

        # 并发跑 cancel_task 与 3 路 recover_tasks
        can_out: dict[str, Any] = {}
        threads = [
            threading.Thread(target=lambda: can_out.update(bus.cancel_task(sid1, caller_spec=cx))),
            *[threading.Thread(target=bus.recover_tasks, kwargs={"source": f"race_rec_{i}"}) for i in range(3)],
        ]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=5.0)
        self.assertEqual(can_out["status"], "cancelled")

        # 切回 B 后以同一 idempotencyKey 重试 send -> 严禁复活重发！
        self.host.update_state(active_session="AgentSynapse")
        retry_same = bus.send_message(
            ag, "idem cancel body",
            caller_spec=cx, mode="app", window_title="AgentSynapse", no_flash=True,
            conversation_id=cid1, idempotency_key="idem-cancel-01",
        )
        self.assertTrue(retry_same.get("deduplicated"))
        self.assertEqual(retry_same["status"], "cancelled")
        self.assertEqual(retry_same["deliveryState"], "cancelled")
        self.assertFalse(retry_same.get("autoResendAllowed"))
        self.assertEqual(self.host.read_state()["b_writes"], 0)

        # 6b) 在途 >2s 取消期间并发 recover_tasks + wake_retry + 同 idempotencyKey send -> 全部去重/保护，写入严格为 1
        self.host.update_state(active_session="OtherChatA", b_writes=0, write_delay_s=0.0, post_write_mode="ok")
        s2 = bus.send_message(
            ag, "idem inflight race body",
            caller_spec=cx, mode="app", window_title="AgentSynapse", no_flash=True,
            conversation_id=cid1, idempotency_key="idem-inflight-02",
        )
        sid2 = s2["task"]
        self.host.update_state(active_session="AgentSynapse", write_delay_s=2.6)
        tdir2 = bus._wait_record_folder(sid2)
        dl2 = time.monotonic() + 4.0
        while time.monotonic() < dl2:
            if isinstance(json.loads((tdir2 / "task.json").read_text(encoding="utf-8")).get("inFlightAttempt"), dict):
                break
            time.sleep(0.03)

        can2 = bus.cancel_task(sid2, caller_spec=cx, drain_timeout=0.5)
        self.assertEqual(can2["status"], "sending")
        self.assertFalse(can2["cancelled"])

        rec_during = bus.recover_tasks(source="during_slow_inflight")
        self.assertIn(sid2, rec_during["activeUntouched"])

        wr_during = bus.wake_retry(sid2, caller_spec=cx)
        self.assertTrue(wr_during.get("inFlight"))

        idem_during = bus.send_message(
            ag, "idem inflight race body",
            caller_spec=cx, mode="app", window_title="AgentSynapse", no_flash=True,
            conversation_id=cid1, idempotency_key="idem-inflight-02",
        )
        self.assertTrue(idem_during.get("deduplicated"))

        # 等待唯一一次在途投递完成，确认写入严格为 1
        dl_fin = time.monotonic() + 6.0
        while time.monotonic() < dl_fin:
            if bus.status_of(sid2).get("deliveryState") == "delivered_verified":
                break
            time.sleep(0.05)
        self.assertEqual(self.host.read_state()["b_writes"], 1)
        self.assertTrue(bus.status_of(sid2)["receiptVerified"])

        # 6c) wait_timeout 后同 idempotencyKey 重试 -> 不得静默重发
        self.host.update_state(active_session="OtherChatA", b_writes=0, write_delay_s=0.0)
        s3 = bus.send_message(
            ag, "idem timeout body",
            caller_spec=cx, mode="app", window_title="AgentSynapse", no_flash=True,
            conversation_id=cid1, idempotency_key="idem-timeout-03", wait_timeout=0.25,
        )
        sid3 = s3["task"]
        dl_t3 = time.monotonic() + 3.0
        while time.monotonic() < dl_t3:
            if bus.status_of(sid3).get("recoveryState") == "wait_timeout":
                break
            time.sleep(0.04)
        self.assertEqual(bus.status_of(sid3)["recoveryState"], "wait_timeout")
        self.host.update_state(active_session="AgentSynapse")
        retry_to = bus.send_message(
            ag, "idem timeout body",
            caller_spec=cx, mode="app", window_title="AgentSynapse", no_flash=True,
            conversation_id=cid1, idempotency_key="idem-timeout-03",
        )
        self.assertTrue(retry_to.get("deduplicated"))
        self.assertEqual(retry_to.get("recoveryState"), "wait_timeout")
        self.assertFalse(retry_to.get("autoResendAllowed"))
        self.assertEqual(self.host.read_state()["b_writes"], 0)

    # ------------------------------------------------------------------
    # 场景 7：归属权限校验（非原调用方拒绝）与外部同文零接管保护
    # ------------------------------------------------------------------
    def test_07_ownership_authorization_and_external_same_body_zero_takeover(self) -> None:
        """非原调用方拒绝取消/重试/代发 prepared；外部同文在等待、取消、超时及未证实崩溃态下均绝不接管。"""
        cx, stranger, ag = self._cx(), self._stranger(), self._ag()
        self.host.update_state(active_session="OtherChatA", b_writes=0, write_delay_s=0.0, post_write_mode="ok")

        # 7a) prepared 派单归属保护：非原调用方 send / cancel / wake_retry 全部抛 wrong_owner
        prep = bus.prepare(cx, ag, "owner protected dispatch", return_via="inline", no_flash=True)
        tid = prep["task"]
        full_body = prep["marker"] + "owner protected dispatch"

        with self.assertRaisesRegex(PermissionError, "wrong_owner"):
            bus.send_message(ag, full_body, caller_spec=stranger, mode="app", window_title="AgentSynapse", no_flash=True)
        with self.assertRaisesRegex(PermissionError, "wrong_owner"):
            bus.send_message(ag, full_body, caller_spec=stranger, task_id=tid, mode="app", window_title="AgentSynapse", no_flash=True)
        with self.assertRaisesRegex(PermissionError, "wrong_owner"):
            bus.cancel_task(tid, caller_spec=stranger)
        self.assertEqual(bus.status_of(tid)["status"], "prepared")
        self.assertEqual(self.host.read_state()["b_writes"], 0)

        # 原调用方发起等待后，非原调用方仍无法取消
        s_own = bus.send_message(ag, full_body, caller_spec=cx, mode="app", window_title="AgentSynapse", no_flash=True)
        self.assertEqual(s_own["deliveryState"], "waiting_target")
        with self.assertRaisesRegex(PermissionError, "wrong_owner"):
            bus.cancel_task(tid, caller_spec=stranger)
        self.assertEqual(bus.status_of(tid)["status"], "waiting_target")

        # 外部写入完全一致 marker+正文 -> 等待中与写前取消后均绝不认领外部同文
        _append_agy_user(self.host.agy_transcript, 200, full_body)
        time.sleep(0.2)
        self.assertEqual(bus.status_of(tid)["status"], "waiting_target")
        self.assertFalse(bus.status_of(tid)["receiptVerified"])
        c_own = bus.cancel_task(tid, caller_spec=cx)
        self.assertEqual(c_own["status"], "cancelled")
        bus.recover_tasks(source="ext_after_cancel_prepared")
        self.assertFalse(bus.status_of(tid)["receiptVerified"])

        # 7b) send-* 单向消息归属保护：非原调用方 cancel / wake_retry 抛 wrong_owner
        s_ow = bus.send_message(
            ag, "owner protected one-way",
            caller_spec=cx, mode="app", window_title="AgentSynapse", no_flash=True,
        )
        sid = s_ow["task"]
        with self.assertRaisesRegex(PermissionError, "wrong_owner"):
            bus.cancel_task(sid, caller_spec=stranger)
        with self.assertRaisesRegex(PermissionError, "wrong_owner"):
            bus.wake_retry(sid, caller_spec=stranger)
        self.assertEqual(bus.status_of(sid)["status"], "waiting_target")
        bus.cancel_task(sid, caller_spec=cx)

        # 7c) 跨写边界未获驱动提交证明（stage=write_in_flight）崩溃、恢复时无消息 -> 后续外部同文绝不接管！
        self.host.reset_barrier()
        self.host.update_state(
            active_session="OtherChatA",
            pause_after_write=False,
            write_transcript_on_send=False,
            b_writes=0,
        )
        ext_body = "never claim external after unproven crash"
        s_unp = bus.send_message(
            ag, ext_body,
            caller_spec=cx, mode="app", window_title="AgentSynapse", no_flash=True,
        )
        sid_unp = s_unp["task"]
        self.host.update_state(active_session="AgentSynapse", pause_after_write=True)
        sig_unp = self.host.wait_barrier(timeout=6.0)
        os.kill(int(sig_unp["worker_pid"]), signal.SIGKILL)
        try:
            os.kill(int(sig_unp["gui_pid"]), signal.SIGKILL)
        except ProcessLookupError:
            pass
        _wait_pid_dead(int(sig_unp["worker_pid"]))
        _wait_pid_dead(int(sig_unp["gui_pid"]))
        self.host.update_state(pause_after_write=False)

        bus.recover_tasks(source="unproven_crash_first_scan")
        st_unp1 = bus.status_of(sid_unp)
        self.assertEqual(st_unp1["recoveryState"], "unconfirmed_readonly")
        self.assertFalse(st_unp1["submitObserved"])
        self.assertFalse(st_unp1["receiptVerified"])
        self.assertFalse(st_unp1["autoResendAllowed"])

        # 事后外部用户手动输入完全相同正文 -> wake_retry 与 recover_tasks 均严禁接管！
        _append_agy_user(self.host.agy_transcript, 250, ext_body)
        rechk_ext = bus.wake_retry(sid_unp, caller_spec=cx)
        self.assertFalse(rechk_ext["receiptVerified"])
        self.assertEqual(rechk_ext["receiptDetail"], "unproven_submit_cannot_claim_external_match")
        bus.recover_tasks(source="unproven_crash_after_external")
        self.assertFalse(bus.status_of(sid_unp)["receiptVerified"])
        self.assertEqual(self.host.read_state()["b_writes"], 1)


if __name__ == "__main__":
    unittest.main()
