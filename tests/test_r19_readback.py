"""通过 MCP 和真实总线验证读回失败诊断。桌面命令及后台调度均在临时目录隔离。"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

from synapse import adapters, bus, cli, conversations, mcp_server
from tests.test_r15_wrong_session_wait import _IsolatedDesktopHost


FOCUS = {"phase": "afterSubmit", "cause": "write_unverified_focus_changed",
         "postedUTF16": 47, "paragraphCount": 0}
PREFIX = {"phase": "prefix", "cause": "projection_blocks_mismatch",
          "postedUTF16": 32, "topUTF16": 31, "paragraphCount": 2}
PRIVATE = "PRIVATE_COMPOSER_BODY"


class ReadbackTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.host = _IsolatedDesktopHost(Path(stack.enter_context(tempfile.TemporaryDirectory())))
        stack.enter_context(mock.patch.dict(os.environ, self.host.env))
        self.bridge = stack.enter_context(mock.patch.object(adapters, "_run"))
        stack.enter_context(mock.patch.object(bus, "_launch_deliver_wait", return_value="isolated"))
        self.watch = stack.enter_context(mock.patch.object(bus, "launch_watcher"))
        self.caller = "agy:" + self.host.agy_other
        self.target = "codex:" + self.host.codex_target

    def rpc(self, tool, args, *, error=False):
        if tool in ("synapse_send", "synapse_reply"):
            args = dict(args, window="CodexTargetB")
        result = mcp_server.handle_rpc_message({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": tool, "arguments": args},
        })["result"]
        raw = result["content"][0]["text"]
        self.assertNotIn(PRIVATE, raw)
        self.assertEqual(result["isError"], error, raw)
        return json.loads(raw)

    def simulate(self, detail, failure, waiting=False, **extra):
        responses = [{"ok": False, "detail": detail, "readbackFailure": failure, **extra}]
        if waiting:
            responses.insert(0, {"ok": False, "detail": "preflight_session_not_matched"})
        self.bridge.side_effect = [subprocess.CompletedProcess([], 1, json.dumps(row), "") for row in responses]

    def snapshot(self):
        return {p: p.read_bytes() for p in self.host.syn_home.rglob("*.json")}

    def assert_record(self, key, conv_id, failure, state):
        folder = self.host.syn_home / "dispatches" / key
        self.assertFalse((folder / "pending_delivery.json").exists())
        record = json.loads((folder / "task.json").read_text())
        status = self.rpc("synapse_status", {"task": key})
        timeline = self.rpc("synapse_conversations", {
            "action": "show", "conversationId": conv_id, "participant": self.caller,
        })
        for row in (record, status, timeline["messages"][-1]):
            self.assertEqual(row["readbackFailure"], failure)
            self.assertEqual(row["deliveryState"], state)
            self.assertFalse(row["autoResendAllowed"])
            self.assertFalse(row["receiptVerified"])
        self.assertFalse(status["submitObserved"])
        self.assertNotIn("dispatchDelivery", status)
        latest = self.rpc("synapse_conversations", {"participant": self.caller})["conversations"][0]
        self.assertEqual(latest["lastMessage"]["readbackFailure"], failure)
        if key.startswith("send-"):
            self.assertEqual(json.loads((folder / "receipt.json").read_text())["readbackFailure"], failure)
        before = self.snapshot()
        audit = cli.main(["audit-receipts", "--conversation", conv_id, "--id", key])
        self.assertTrue(audit["readOnly"])
        item = next(row for row in audit["records"] if row["recordId"] == key)
        self.assertEqual(item["readbackFailure"], failure)
        self.assertEqual(item["conversationMessages"][-1]["readbackFailure"], failure)
        self.assertFalse(item["canBackSign"])
        self.assertEqual(self.snapshot(), before)
        recheck = self.rpc("synapse_wake_retry", {"task": key, "from": self.caller})
        self.assertEqual(recheck["readbackFailure"], failure)
        self.assertEqual(recheck["deliveryState"], state)
        self.assertFalse(recheck["receiptVerified"])
        self.assertFalse(recheck["autoResendAllowed"])
        self.assertEqual(self.rpc("synapse_status", {"task": key})["readbackFailure"], failure)
        self.assertFalse((self.host.syn_home / "receipt_claims.json").exists())
        self.watch.assert_not_called()
        for path in self.host.syn_home.rglob("*.json"):
            self.assertNotIn(PRIVATE, path.read_text(), path.name)

    def exercise_reply(self, waiting, failure, detail, state):
        endpoints = dict(from_agent="codex", from_session=self.host.codex_target,
                         to_agent="agy", to_session=self.host.agy_other)
        conv = conversations.create_conversation(**endpoints)
        msg = conversations.append_message(conv["conversationId"], **endpoints,
                                           body_text="request", kind="message")
        args = {"messageId": msg["messageId"], "from": self.caller, "text": "x" * 47,
                "noFlash": True, "idempotencyKey": "reply", "waitTimeoutSeconds": 60 if waiting else 0}
        self.simulate(detail, dict(failure, rawText=PRIVATE, extra={"body": PRIVATE}), waiting)
        sent = self.rpc("synapse_reply", args)
        if waiting:
            self.assertEqual(sent["deliveryState"], "waiting_target")
            key = sent["task"]
            self.assertEqual(bus.poll_delivery_wait_once(key)["action"], "stop")
        else:
            self.assertEqual(sent["readbackFailure"], failure)
            key = sent["receiptId"]
        self.assert_record(key, conv["conversationId"], failure, state)
        replay = self.rpc("synapse_reply", args)
        self.assertTrue(replay["deduplicated"])
        self.assertEqual(replay["messageId"], sent["messageId"])
        self.assertEqual(replay["readbackFailure"], failure)
        self.assertEqual(replay["deliveryState"], state)
        conflict = self.rpc("synapse_reply", dict(args, text="different"), error=True)
        self.assertEqual(conflict["error"], "idempotency_key_conflict")
        self.assertEqual(self.bridge.call_count, 2 if waiting else 1)
        for call in self.bridge.call_args_list:
            self.assertEqual(call.args[0][1], "bg-send")
            self.assertIn("--no-flash", call.args[0])

    def test_reply_after_submit_without_top_value(self):
        self.exercise_reply(False, FOCUS, "submit_unconfirmed", "submitted_unconfirmed")

    def test_waiting_reply_prefix_residue(self):
        self.exercise_reply(True, PREFIX, "write_unverified_unreadable", "unsubmitted_residue")

    def test_waiting_reply_after_submit_with_top_value(self):
        self.exercise_reply(True, dict(FOCUS, cause="clear_unstable", topUTF16=0),
                            "submit_unconfirmed", "submitted_unconfirmed")

    def exercise_dispatch(self, waiting):
        prepared = self.rpc("synapse_prepare", {"from": self.caller, "to": self.target,
                            "prompt": "ping", "noFlash": True, "newConversation": True})
        key = prepared["task"]
        args = {"from": self.caller, "to": self.target, "task": key, "text": prepared["marker"] + "ping",
                "noFlash": True, "waitTimeoutSeconds": 60 if waiting else 0}
        self.simulate("submit_unconfirmed", FOCUS, waiting)
        sent = self.rpc("synapse_send", args)
        if waiting:
            self.assertEqual(sent["deliveryState"], "waiting_target")
            self.assertEqual(bus.poll_delivery_wait_once(key)["action"], "stop")
        else:
            self.assertEqual(sent["readbackFailure"], FOCUS)
        self.assert_record(key, prepared["conversationId"], FOCUS, "submitted_unconfirmed")
        self.assertEqual(self.rpc("synapse_list", {})[0]["readbackFailure"], FOCUS)
        replay = self.rpc("synapse_send", args)
        self.assertTrue(replay["deduplicated"])
        self.assertEqual(replay["readbackFailure"], FOCUS)
        self.assertEqual(self.bridge.call_count, 2 if waiting else 1)

    def test_direct_prepared_dispatch(self):
        self.exercise_dispatch(False)

    def test_waiting_prepared_dispatch(self):
        self.exercise_dispatch(True)

    def test_old_messages_without_diagnostics_cannot_reenter(self):
        endpoints = dict(from_agent="agy", from_session=self.host.agy_other,
                         to_agent="codex", to_session=self.host.codex_target)
        cid = conversations.create_conversation(**endpoints)["conversationId"]
        for status, state, detail in (
            ("unsubmitted_residue", "unsubmitted_residue", "write_unverified_unreadable"),
            ("sending", "sending", ""),
            ("deferred_no_flash", "submitted_unconfirmed", "submit_unconfirmed"),
            ("unknown", "unknown", ""),
            ("deferred_busy", "deferred", "write_unverified_timeout"),
            ("unsubmitted_residue", "deferred", "deferred_busy"),
        ):
            key = f"{state}-{status}"
            old = conversations.append_message(cid, **endpoints, kind="message", body_text="old",
                    idempotency_key=key, receipt={"status": status, "deliveryState": state,
                    "receiptDetail": detail, "autoResendAllowed": True})
            replay = self.rpc("synapse_send", {"from": self.caller, "to": self.target, "text": "old",
                              "conversationId": cid, "idempotencyKey": key, "waitTimeoutSeconds": 0})
            self.assertTrue(replay["deduplicated"])
            self.assertFalse(replay["autoResendAllowed"])
            self.assertEqual(replay["messageId"], old["messageId"])
            self.assertNotIn("readbackFailure", replay)
        self.bridge.assert_not_called()

    def test_legacy_dispatch_without_attempt_cannot_reenter(self):
        for state in ("unsubmitted_residue", "sending", "unknown", "submitted_unconfirmed"):
            prepared = self.rpc("synapse_prepare", {"from": self.caller, "to": self.target, "prompt": "ping"})
            key = prepared["task"]
            bus.save_task(bus.load_task(key), state)
            replay = self.rpc("synapse_send", {"from": self.caller, "to": self.target,
                              "task": key, "text": prepared["marker"] + "ping", "waitTimeoutSeconds": 0})
            self.assertTrue(replay["deduplicated"])
            self.assertFalse(replay["autoResendAllowed"])
            self.assertEqual(replay["status"], state)
            self.assertNotIn("readbackFailure", replay)
        self.bridge.assert_not_called()

    def test_only_confirmed_preflight_can_retry_same_request(self):
        args = {"from": self.caller, "to": self.target, "text": "x" * 47, "idempotencyKey": "same",
                "noFlash": True, "waitTimeoutSeconds": 0, "readbackFailure": dict(FOCUS, text=PRIVATE)}
        self.simulate("preflight_session_not_matched", None,
                      switchDecision="blocked_foreground", sessionSwitched=False)
        first = self.rpc("synapse_send", dict(args, newConversation=True))
        self.assertEqual(first["deliveryState"], "deferred")
        self.assertTrue(first["autoResendAllowed"])
        self.assertEqual(first["switchDecision"], "blocked_foreground")
        self.assertNotIn("receiptBaseline", first)
        self.assertNotIn("readbackFailure", first)
        args["conversationId"] = first["conversationId"]
        for change in ({"from": self.target, "to": self.caller}, {"replyTo": first["messageId"]},
                       {"text": "different"}):
            error = self.rpc("synapse_send", {**args, **change}, error=True)
            self.assertEqual(error["error"], "idempotency_key_conflict")
        self.bridge.assert_called_once()
        self.simulate("submit_unconfirmed", FOCUS)
        second = self.rpc("synapse_send", args)
        self.assertEqual(second["messageId"], first["messageId"])
        self.assertEqual(second["readbackFailure"], FOCUS)
        self.assertTrue(self.rpc("synapse_send", args)["deduplicated"])
        self.assertEqual(self.bridge.call_count, 2)

    def test_native_projection_diagnostics(self):
        for phase, cause in (("prefix", "ax_unreadable"), ("authorize", "top_projection_changed"),
                             ("settle", "leading_blank_line_contradiction:top=1,tree=2"),
                             ("settle", "internal_gap_contradiction_at_0:top=1,tree=2"),
                             ("settle", "trailing_blank_line_contradiction:top=1,tree=2")):
            diagnostic = dict(PREFIX, phase=phase, cause=cause)
            self.simulate("write_unverified_unreadable", diagnostic)
            sent = self.rpc("synapse_send", {"from": self.caller, "to": self.target,
                            "text": "x" * 47, "noFlash": True, "waitTimeoutSeconds": 0})
            self.assertEqual(sent["readbackFailure"], diagnostic)
            self.assertEqual(self.rpc("synapse_status", {"task": sent["receiptId"]})["readbackFailure"], diagnostic)

    def test_queries_filter_legacy_untrusted_fields_without_rewriting(self):
        self.simulate("submit_unconfirmed", FOCUS)
        sent = self.rpc("synapse_send", {"from": self.caller, "to": self.target, "text": "x" * 47,
                        "newConversation": True, "noFlash": True, "waitTimeoutSeconds": 0})
        key, cid = sent["receiptId"], sent["conversationId"]
        folder = self.host.syn_home / "dispatches" / key
        conv = self.host.syn_home / "conversations" / (cid + ".json")
        for path in (folder / "task.json", folder / "receipt.json", conv):
            data = json.loads(path.read_text())
            row = data["messages"][-1] if path == conv else data
            row["readbackFailure"] = dict(FOCUS, cause=PRIVATE) if path.name == "task.json" else dict(FOCUS, body=PRIVATE)
            path.write_text(json.dumps(data))
        before = self.snapshot()
        self.assertNotIn("readbackFailure", self.rpc("synapse_status", {"task": key}))
        timeline = self.rpc("synapse_conversations", {"action": "show", "conversationId": cid})
        self.assertEqual(timeline["messages"][-1]["readbackFailure"], FOCUS)
        report = cli.main(["audit-receipts", "--conversation", cid])
        self.assertNotIn(PRIVATE, json.dumps(report))
        self.assertEqual(report["records"][0]["readbackFailure"], FOCUS)
        self.assertEqual(self.snapshot(), before)

    def test_legacy_and_invalid_diagnostics_are_omitted(self):
        for data in (None, PRIVATE, {}, dict(FOCUS, phase=PRIVATE), dict(FOCUS, cause=[PRIVATE]),
                     dict(FOCUS, cause="write_unverified_" + PRIVATE), dict(FOCUS, postedUTF16=True),
                     dict(FOCUS, topUTF16=-1), dict(FOCUS, paragraphCount=2**64),
                     dict(PREFIX, cause="internal_gap_contradiction_at_1:top=1,tree=2" + PRIVATE)):
            with self.subTest(data_type=type(data)):
                self.simulate("submit_unconfirmed", data)
                result = self.rpc("synapse_send", {"from": self.caller, "to": self.target, "noFlash": True,
                                  "text": "safe", "newConversation": True, "waitTimeoutSeconds": 0})
                self.assertEqual(result["deliveryState"], "submitted_unconfirmed")
                self.assertNotIn("readbackFailure", result)
                key = result["receiptId"]
                self.assertNotIn("readbackFailure", self.rpc("synapse_status", {"task": key}))
                self.assertNotIn("readbackFailure", self.rpc("synapse_wake_retry", {"task": key}))
        for path in self.host.syn_home.rglob("*.json"):
            self.assertNotIn(PRIVATE, path.read_text(), path.name)
