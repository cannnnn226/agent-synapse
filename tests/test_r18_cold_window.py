"""反重力冷态只等原窗口。复用隔离的 R15 桌面、MCP、会话存储与进程锁夹具。"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from synapse import adapters, bus
from tests.test_r15_wrong_session_wait import _IsolatedDesktopHost, _McpStdioClient, _append_agy_reply


# R15 桩不认识 --dry-run。只补原生预检返回值，实际写入模拟仍走原桩和原会话存储。
_PROBE = r'''
import json, os, sys
from pathlib import Path
root = Path(__file__).parent
args = sys.argv[1:]
dry = "--dry-run" in args
phase = (root / "phase").read_text().strip()
with (root / "attempts").open("a") as out:
    out.write(json.dumps({"phase": phase, "op": args[0], "dry": dry, "payload": "--text" in args,
                          "pin": args[args.index("--pid") + 1] if "--pid" in args else None,
                          "strict": "--no-flash" in args and "--allow-flash" not in args}) + "\n")

def reply(detail, ok=False, **fields):
    print(json.dumps({"action": "bg-send", "app": "Antigravity", "ok": ok, "detail": detail, **fields}))
    sys.exit(0 if ok else 1)

if args[0] != "bg-send":
    sys.exit(2)
if phase == "closed":
    reply("app_not_running")
if phase == "conflicting":
    reply("app_not_running", submitObserved=True)
if phase == "vanished" and not dry:
    reply("app_not_running", pid=7711)
if phase == "malformed" and dry:
    reply("dry_run_ready:composer=AXTextArea", True, pid=True, sessionSwitched=False)
if phase not in {"ready", "vanished"}:
    reply(phase, pid=7711, sessionSwitched=False)
if dry:
    assert "--text" not in args and "--attempt-id" not in args and "--submit-proof-file" not in args
    assert "--session" in args and args[args.index("--session") + 1] == "AgentSynapse"
    assert "--cancel-file" in args and "--deadline-epoch" in args
    reply("dry_run_ready:composer=AXTextArea", True, pid=7711, sessionSwitched=False)
os.execv(str(root / "fake-synapse-gui"), ["fake-synapse-gui", *args])
'''


class ColdWindowTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="synapse-cold-window-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.host = _IsolatedDesktopHost(self.root, backoff="0.08,0.1")
        self.host.update_state(active_session_by_app={"Antigravity": "AgentSynapse"})
        self.phase("closed")
        self.db = self.host.agy_brain.parent / "conversation_summaries.db"
        with sqlite3.connect(self.db) as db:
            db.execute("CREATE TABLE conversation_summaries(conversation_id TEXT PRIMARY KEY, title TEXT)")
            db.execute("INSERT INTO conversation_summaries VALUES (?, 'AgentSynapse')", (self.host.agy_target,))
        gui = self.root / "window-probe"
        gui.write_text(f"#!{sys.executable}\n" + _PROBE, encoding="utf-8")
        gui.chmod(0o700)
        self.host.env["SYNAPSE_GUI_BIN"] = str(gui)
        env = mock.patch.dict(os.environ, self.host.env)
        env.start()
        self.addCleanup(env.stop)
        self.client = _McpStdioClient(self.host.env)
        self.addCleanup(self.client.close)
        self.addCleanup(self.cancel_pending)
        self.caller = f"codex:{self.host.codex_caller}"
        self.target = f"agy:{self.host.agy_target}"

    def cancel_pending(self):
        for pending in (self.host.syn_home / "dispatches").glob("*/pending_delivery.json"):
            bus.cancel_task(pending.parent.name, caller_spec=self.caller)

    def phase(self, name):
        tmp = self.root / "next"
        tmp.write_text(name, encoding="utf-8")
        tmp.replace(self.root / "phase")

    def attempts(self):
        return [json.loads(line) for line in (self.root / "attempts").read_text().splitlines()]

    def call(self, name, **args):
        answer = self.client.call_tool("synapse_" + name, {"from": self.caller, **args})
        self.assertFalse(answer["isError"], answer["data"])
        return answer["data"]

    def send(self, **args):
        return self.call("send", to=self.target, mode="app", noFlash=True,
                         **{"text": "isolated cold window", **args})

    def until(self, record, key, value):
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            info = bus._load_wait_record(record)
            if info.get(key) == value:
                return info
            time.sleep(0.03)
        self.fail((key, value, info.get("status"), info.get("receiptDetail"), info.get(key)))

    def test_closed_to_windowless_then_same_dispatch_inline_once(self):
        prompt = "single delivery after readiness"
        prep = self.call("prepare", to=self.target, prompt=prompt, returnVia="inline", noFlash=True)
        tid = prep["task"]
        sent = self.send(task=tid, text=prep["marker"] + prompt)
        self.assertEqual(sent["task"], tid)
        self.assertEqual(sent["waitReason"], "preflight_agy_not_running")
        self.assertEqual(sent["recoveryState"], "waiting_app_window")
        self.assertEqual(sent["deliveryState"], "waiting_target")
        self.assertFalse(sent["receiptVerified"])
        self.assertFalse(sent["submitObserved"])
        self.assertFalse(self.call("confirm", task=tid)["confirmed"])
        self.assertEqual(self.send(task=tid, text=prep["marker"] + prompt)["task"], tid)
        for phase, reason in (
            ("no_ax_windows", "preflight_agy_no_window"),
            ("preflight_window_hidden_no_flash", "preflight_agy_window_hidden"),
            ("no_composer_found", "preflight_agy_composer_loading"),
            ("preflight_session_not_matched", "preflight_session_not_matched"),
            ("preflight_draft_not_empty", "preflight_draft_not_empty"),
            ("preflight_draft_has_attachments", "preflight_draft_has_attachments"),
            ("vanished", "preflight_agy_not_running"),
        ):
            self.phase(phase)
            st = self.until(tid, "waitReason", reason)
            self.assertEqual(st["waitDeadlineAt"], sent["waitDeadlineAt"])
            self.assertFalse(st.get("inFlightAttempt"))
            self.assertFalse(st.get("receiptBaseline"))
            self.assertFalse(st.get("receiptVerified"))
            self.assertEqual(self.host.read_state()["b_writes"]["Antigravity"], 0)
        self.phase("ready")
        st = self.until(tid, "autoConfirmed", True)
        self.assertTrue(st["dispatchDelivery"]["receiptVerified"])
        _append_agy_reply(self.host.agy_transcript, self.host.read_state()["agy_next_step"], "final-ok")
        self.assertEqual(self.call("result", task=tid, waitSeconds=3)["text"], "final-ok")
        attempts = self.attempts()
        self.assertTrue(all(e["op"] == "bg-send" and e["strict"] for e in attempts))
        self.assertTrue(all(e["dry"] != e["payload"] for e in attempts))
        self.assertTrue(all(e["pin"] == "7711" for e in attempts[1:] if e["payload"]))
        self.assertEqual(self.host.read_state()["b_writes"]["Antigravity"], 1)
        self.assertFalse(self.host.read_notifications())

    def test_windowless_restart_then_one_way_verified(self):
        self.phase("no_ax_windows")
        with mock.patch.object(bus, "_launch_deliver_wait", return_value="interrupted"):
            sent = bus.send_message(self.target, "recover window", caller_spec=self.caller,
                                    mode="app", no_flash=True, wait_timeout=8)
        self.assertEqual(sent["waitReason"], "preflight_agy_no_window")
        self.phase("ready")
        bus.recover_tasks(source="cold_window_test")
        bus.recover_tasks(source="cold_window_test")
        end = self.until(sent["task"], "deliveryState", "delivered_verified")
        self.assertTrue(end["receiptVerified"])
        self.assertEqual(self.host.read_state()["b_writes"]["Antigravity"], 1)
        self.assertEqual(self.attempts()[-1]["pin"], "7711")

    def test_cancel_timeout_route_change_and_malformed_probe_never_send(self):
        first = self.send()
        self.call("cancel", task=first["task"])
        self.until(first["task"], "status", "cancelled")
        second = self.send(waitTimeoutSeconds=0.55)
        self.until(second["task"], "recoveryState", "wait_timeout")
        third = self.send()
        self.phase("malformed")
        end = self.until(third["task"], "recoveryState", "wait_aborted")
        self.assertFalse(end["autoResendAllowed"])
        self.phase("closed")
        fourth = self.send()
        self.client.call_tool("synapse_config", {"action": "disable", "agent": "agy"})
        self.until(fourth["task"], "status", "route_blocked")
        self.phase("ready")
        bus.recover_tasks(source="cold_window_test")
        time.sleep(0.25)
        self.assertFalse(any(e["phase"] == "ready" for e in self.attempts()))
        self.assertFalse(any((self.host.syn_home / "dispatches").glob("*/pending_delivery.json")))
        self.assertEqual(self.host.read_state()["b_writes"]["Antigravity"], 0)

    def test_opt_out_and_hot_path(self):
        self.assertEqual(self.send(launchIfClosed=False)["receiptDetail"], "app_not_running")
        self.phase("no_ax_windows")
        self.assertEqual(self.send(waitTimeoutSeconds=0)["deliveryState"], "deferred")
        self.phase("ready")
        sent = self.send()
        self.assertEqual(sent["deliveryState"], "delivered_verified")
        self.assertTrue(sent["receiptVerified"])
        self.assertFalse(any(e["dry"] for e in self.attempts()))
        self.assertEqual(self.host.read_state()["b_writes"]["Antigravity"], 1)

    def test_lost_receipt_after_readiness_no_retry(self):
        tid = self.send()["task"]
        self.host.update_state(post_write_mode="rpc_response_lost")
        self.phase("ready")
        end = self.until(tid, "deliveryState", "submitted_unconfirmed")
        self.assertFalse(end["receiptVerified"])
        self.assertFalse(end["autoResendAllowed"])
        bus.recover_tasks(source="cold_window_test")
        time.sleep(0.2)
        self.assertEqual(len([e for e in self.attempts() if e["phase"] == "ready" and e["payload"]]), 1)

    def test_conflicting_cold_receipt_never_launch_or_retry(self):
        self.phase("conflicting")
        sent = self.send()
        self.assertEqual(sent["deliveryState"], "submitted_unconfirmed")
        self.assertFalse(sent["autoResendAllowed"])
        self.assertEqual([e["op"] for e in self.attempts()], ["bg-send"])

    def test_window_filter_alone_never_authorizes_passive_delivery(self):
        with sqlite3.connect(self.db) as db:
            db.execute("DELETE FROM conversation_summaries")
        tid = self.send(window="AgentSynapse")["task"]
        self.phase("ready")
        self.until(tid, "waitReason", "preflight_session_not_matched")
        self.assertEqual(self.host.read_state()["b_writes"]["Antigravity"], 0)
        with sqlite3.connect(self.db) as db:
            db.execute("INSERT INTO conversation_summaries VALUES (?, 'AgentSynapse')", (self.host.agy_target,))
        self.until(tid, "deliveryState", "delivered_verified")
        self.assertEqual(self.host.read_state()["b_writes"]["Antigravity"], 1)

    def test_incomplete_or_conflicting_proof_cannot_start_wait(self):
        failed = {"ok": False, "action": "bg-send", "app": "Antigravity", "detail": "app_not_running"}
        for changed in ({"ok": 0}, {"action": "launch-app"}, {"app": "Other"}, {"pid": 1},
                        {"sessionSwitched": True}, {"submitObserved": True}, {"focusStolen": True},
                        {"receiptVerified": True}, {"receiptBaseline": {}}, {"activationObserved": True}):
            with self.subTest(changed=changed):
                self.assertIsNone(adapters._agy_window_preflight({**failed, **changed}, 1, probe=False))
        self.assertIsNone(adapters._agy_window_preflight(failed, 0, probe=False))
