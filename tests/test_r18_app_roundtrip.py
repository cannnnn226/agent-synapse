"""从 prepare 到原会话终答，只有桌面命令和目标存储在隔离夹具中模拟。"""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from synapse import adapters, bus, config
from tests.test_r15_wrong_session_wait import _IsolatedDesktopHost, _append_codex_reply
from tests.test_r16live_incident_p0 import _write_native_proof
from tests.test_r18_receipt import BODY, RAW, SESSION, TURN, _pair
from tests.test_synapse import _append_jsonl


class AppRoundtripTests(unittest.TestCase):
    def test_only_current_submit_proof_binds_and_observes_in_turn_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            h = _IsolatedDesktopHost(Path(tmp))
            rollout = h.codex_target_rollout
            caller, target = "agy:" + h.agy_other, "codex:" + h.codex_target
            sends = []

            def append_pair(text, label):
                for row in _pair(text, label):
                    if row["type"] == "event_msg":
                        self.assertEqual(row["payload"]["thread_id"], SESSION)
                        row["payload"]["thread_id"] = h.codex_target
                    _append_jsonl(rollout, row)

            rollout.write_text("", encoding="utf-8")
            _append_jsonl(rollout, {"type": "session_meta", "payload": {
                "id": h.codex_target, "originator": "Codex Desktop", "thread_source": "user"}})
            _append_jsonl(rollout, {"type": "event_msg", "payload": {"type": "task_started",
                "turn_id": TURN, "turn_attribution": {"turn_trigger": "composer", "turn_id": TURN, "root_turn_id": TURN}}})
            append_pair("initial\n", "first")

            def deliver(cmd, **_):
                self.assertEqual(cmd[1], "bg-send")
                self.assertIn("--no-flash", cmd)
                self.assertNotIn("--allow-flash", cmd)
                arg = lambda flag: cmd[cmd.index(flag) + 1]
                self.assertEqual(arg("--app"), "ChatGPT")
                self.assertEqual(arg("--text"), text)
                sends.append(1)
                _write_native_proof(Path(arg("--submit-proof-file")), attempt_id=arg("--attempt-id"),
                                    text=text, app="ChatGPT")
                append_pair(prepared["marker"] + RAW, "delivered")
                return subprocess.CompletedProcess(cmd, 1, json.dumps({
                    "ok": False, "action": "bg-send", "app": "ChatGPT", "pid": 25093,
                    "detail": "submit_unconfirmed_skylight_cleared"}), "")

            with mock.patch.dict(os.environ, h.env), mock.patch.object(adapters, "_run", side_effect=deliver):
                config.set_wake_mode("codex", "app")
                prepared = bus.prepare(caller, target, BODY, no_flash=True, return_via="inline")
                text = prepared["marker"] + BODY
                receipt = bus.send_message(target, text, caller_spec=caller, mode="app", app_name="ChatGPT",
                                           window_title="CodexTargetB", no_flash=True, wait_timeout=0)
                self.assertEqual(receipt["deliveryState"], "delivered_verified", receipt.get("receiptDetail"))
                self.assertEqual(receipt["receiptAnchor"], 5)
                bus.confirm(prepared["task"], caller_spec=caller)
                task = bus.load_task(prepared["task"])
                self.assertEqual(task["binding"]["anchor"], 5)
                _append_codex_reply(rollout, "verified")
                adapter = adapters.REGISTRY.get("codex")
                self.assertEqual(adapter.observe(task).kind, "stop")
                for field in ("receiptAnchor", "receiptVerified", "expectedSha256", "receiptMatchMode"):
                    altered = dict(task, dispatchDelivery=dict(task["dispatchDelivery"], **{field: None}))
                    with self.assertRaisesRegex(ValueError, "missing_or_ambiguous_dispatch"):
                        adapter.bind(altered)
                self.assertEqual(sends, [1])
