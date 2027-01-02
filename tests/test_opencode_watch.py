"""复用绑定夹具，从 CLI/MCP 走真实派单、确认、kqueue 等待和结果复核。"""
from __future__ import annotations

import io
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

from synapse import adapters, bound_session as bound, bus, cli
from tests.test_bound_lifecycle import InMemoryOpenCode
from tests.test_full_matrix_coverage import _mcp_call


class OpenCodeWatchTest(InMemoryOpenCode, unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.init_session(Path(tmp.name), "ses_original")
        self.src = "agy:source"
        self.dst = f"opencode:{self.session}"
        self.inbox = []
        self.project = "project"
        self.rows = []
        self.intercept = None
        self.http = patch.object(bound, "_make_http_api", return_value=self.api)
        for m in (
            patch.dict(os.environ, HOME=tmp.name, SYNAPSE_HOME=tmp.name, SYNAPSE_DISABLE_LAUNCHCTL="1",
                       SYNAPSE_DISABLE_AUTO_RECOVERY="1", SYNAPSE_SETTLE_SECONDS="0.01", clear=True),
            self.http,
            patch.object(bus.subprocess, "Popen", side_effect=AssertionError("unexpected process")),
            patch.object(adapters, "send_macos_notification", side_effect=AssertionError("unexpected notification")),
        ):
            m.start()
            self.addCleanup(m.stop)
        self.bind()

    def api(self, route, body=None):
        if body is not None:
            self.assertEqual(route, f"session/{self.session}/prompt")
            self.assertTrue(body["resume"])
            self.assertEqual(body["delivery"], "queue")
            result = super().api(route, body)
            self.rows.insert(0, dict(self.posts[-1], time={"created": 100}))
        elif route == f"session/{self.session}":
            result = dict(super().api(route), projectID=self.project, time={"created": 10})
        elif route.endswith("/message"):
            result = list(self.rows)
        elif route.endswith("/inbox"):
            result = list(self.inbox)
        else:
            result = next((m for m in self.rows if route.endswith("/" + m["id"])), {})
        return self.intercept(route, body, result) if self.intercept else result

    def prepare(self, via="inline", *args):
        with patch("sys.stdin", io.StringIO("check")):
            prep = cli.main(["prepare", "--to", self.dst, "--from", self.src, "--return-via", via, *args])
        self.key, self.prompt = prep["task"], prep["marker"] + "check"
        return prep

    def send(self, *args):
        return cli.main(["send", "--from", self.src, "--to", self.dst, "--text", self.prompt, *args])

    def confirm(self):
        return cli.main(["confirm", self.key, "--from", self.src, "--no-launch"])

    def result(self, wait=0):
        return cli.main(["result", self.key, "--from", self.src, "--wait", str(wait)])

    def dispatch(self, via="inline", *args):
        self.prepare(via, *args)
        self.assertTrue(self.send()["receiptVerified"])
        self.assertEqual(self.confirm()["status"], "watching")

    def finish(self):
        # 复用 2.5.1 现场形态。列表倒序、没有 parentID，reasoning 不应出现在终答。
        self.rows[:0] = [
            {"id": "msg_idle", "type": "idle", "outcome": "succeeded", "time": {"created": 113}},
            {"id": "msg_final", "type": "assistant", "time": {"created": 110, "completed": 112},
             "finish": "stop", "rawFinish": "stop", "content": [
                 {"type": "reasoning", "text": "private"}, {"type": "text", "text": "ACK"}]},
        ]

    def test_public_cli_mcp_with_loopback_and_conversation(self):
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                obj = None
                if self.command == "POST":
                    obj = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                result = owner.api(self.path.removeprefix("/api/"), obj)
                payload = json.dumps({"data": result}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(payload)

            do_POST = do_GET

        self.http.stop()
        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            thread.start()
            try:
                cli.main(["bind-session", "--to", self.dst, "--server-url", f"http://127.0.0.1:{server.server_port}",
                          "--project", self.project, "--directory", str(self.home)])
                args = {"to": self.dst, "from": self.src}
                prep = _mcp_call("synapse_prepare", {**args, "prompt": "check", "newConversation": True})["data"]
                self.key, self.prompt = prep["task"], prep["marker"] + "check"
                self.assertEqual(prep["returnVia"], "auto")
                sent = self.send("--conversation", prep["conversationId"])
                self.assertTrue(sent["receiptVerified"])
                self.assertNotEqual(sent["messageId"], self.posts[0]["id"])
                req = {"task": self.key, "from": self.src}
                confirm = _mcp_call("synapse_confirm", {**req, "noLaunch": True})["data"]
                self.assertEqual(confirm["binding"]["anchor"], self.posts[0]["id"])
                self.assertEqual(confirm["binding"]["requestId"], sent["requestId"])
                self.assertTrue(self.result(0.02)["timedOut"])
                self.finish()
                reply = _mcp_call("synapse_result", {**req, "waitSeconds": 2})["data"]
                self.assertEqual(reply["text"], "ACK")
                self.assertTrue(reply["firstInlineReturn"])
                self.assertFalse(self.result()["firstInlineReturn"])
                self.assertTrue(self.send()["deduplicated"])
                self.assertEqual(len(self.posts), 1)
            finally:
                server.shutdown()
                thread.join(2)

    def test_watch_and_result_are_pinned_to_the_original_turn(self):
        self.dispatch("wake", "--wake-mode", "notify")
        self.finish()
        self.rows[1]["parentID"] = self.posts[0]["id"]
        with patch.object(adapters, "send_macos_notification", return_value=True):
            cli.main(["_watch", self.key])
        self.assertEqual(bus.load_task(self.key)["event"], "stop")
        self.rows[:0] = [
            {"id": "msg_nextidle", "time": {"created": 133}, "type": "idle", "outcome": "succeeded"},
            {"id": "msg_nextreply", "type": "assistant", "time": {"created": 130, "completed": 132},
             "finish": "stop", "content": [{"type": "text", "text": "other answer"}]},
            {"id": "msg_next", "type": "user", "time": {"created": 124}, "text": "next"},
        ]
        self.assertEqual(self.result()["text"], "ACK")
        self.rows[4]["id"] = "msg_replaced"
        with self.assertRaisesRegex(ValueError, "reply_changed"):
            self.result()
        self.assertEqual(len(self.posts), 1)

    def test_requires_live_identity_and_idle_boundary(self):
        self.revoke()
        with self.assertRaisesRegex(ValueError, "binding_revoked"):
            self.prepare()
        self.bind()
        self.project = "different"
        with self.assertRaisesRegex(ValueError, "session_identity_mismatch"):
            self.prepare()
        self.project = "project"
        self.rows.append({"type": "user", "id": "msg_other"})
        with self.assertRaisesRegex(ValueError, "bound_session_busy"):
            self.prepare()
        self.rows.clear()
        self.prepare()
        self.bind()
        self.assertEqual(self.send()["deliveryState"], "binding_revoked")
        self.assertFalse(self.posts)

    def test_unrelated_send_and_external_copy_are_not_proofs(self):
        self.prepare()
        self.rows.append({"type": "user", "id": "msg_other", "text": self.prompt})
        with self.assertRaisesRegex(ValueError, "unsent_prepared_task"):
            self.confirm()
        self.rows.clear()
        with self.assertRaisesRegex(PermissionError, "wrong_owner"):
            self.send("--from", "agy:other")
        with self.assertRaisesRegex(ValueError, "task_dispatch_mismatch"):
            self.send("--to", "opencode:ses_other")
        with self.assertRaisesRegex(ValueError, "task_dispatch_mismatch"):
            self.send("--text", self.prompt + "!")
        self.assertFalse(self.posts)
        self.send()
        with closing(sqlite3.connect(bound._ledger_path())) as db:
            db.execute("UPDATE sent SET request='unrelated'")
            db.commit()
        with self.assertRaisesRegex(ValueError, "bound_ledger_mismatch"):
            self.confirm()
        self.assertTrue(self.send()["deduplicated"])
        self.assertEqual(len(self.posts), 1)

    def test_recheck_requires_unique_anchor_and_continuous_history(self):
        self.finish()
        self.rows = [dict(r, time={"created": i}) for i, r in zip((50, 45), self.rows)]
        self.prepare()
        self.send()
        self.rows.append(dict(self.rows[0], id="msg_duplicate"))
        with self.assertRaisesRegex(ValueError, "bound_anchor_mismatch"):
            self.confirm()
        self.rows.pop()
        self.inbox.append({"id": self.posts[0]["id"]})
        with self.assertRaisesRegex(ValueError, "bound_dispatch_pending"):
            self.confirm()
        self.inbox.clear()
        self.confirm()
        self.assertTrue(self.result()["waiting"])
        self.rows.pop(1)
        with self.assertRaisesRegex(ValueError, "task_interrupted"):
            self.result()

    def test_revoke_during_final_read_and_rebind_are_not_old_authority(self):
        self.dispatch()
        self.finish()
        def replace(route, body, result):
            if route.endswith("/msg_final"):
                self.bind()
            return result
        self.intercept = replace
        with self.assertRaisesRegex(ValueError, "task_interrupted"):
            self.result()
        self.assertEqual(len(self.posts), 1)

    def test_missing_or_changed_result_cannot_be_read(self):
        self.dispatch()
        self.finish()
        self.assertEqual(self.result()["text"], "ACK")
        with self.assertRaisesRegex(PermissionError, "wrong_owner"):
            bus.result_of(self.key, "agy:other")
        self.rows[1]["content"][1]["text"] = "forged"
        with self.assertRaisesRegex(ValueError, "reply_changed"):
            self.result()
        self.rows[1]["content"][1]["text"] = "ACK"
        self.revoke()
        with self.assertRaisesRegex(ValueError, "reply_changed"):
            self.result()
        self.assertTrue(self.send()["deduplicated"])
        self.bind()
        self.assertTrue(self.send()["deduplicated"])
        with self.assertRaisesRegex(ValueError, "reply_changed"):
            self.result()
        self.assertEqual(len(self.posts), 1)

    def test_intervening_turn_between_prepare_and_send_never_posts(self):
        self.prepare()
        self.finish()
        self.rows.append({"id": "msg_external", "type": "user", "time": {"created": 102}, "text": "external"})
        self.assertEqual(self.send()["deliveryState"], "conflict")
        self.assertFalse(self.posts)
        with self.assertRaisesRegex(ValueError, "unsent_prepared_task"):
            self.confirm()

    def test_late_duplicate_and_readback_mismatch_revoke_result(self):
        self.dispatch()
        self.finish()
        self.assertEqual(self.result()["text"], "ACK")
        self.rows.insert(0, dict(self.rows[-1], id="msg_copy"))
        with self.assertRaisesRegex(ValueError, "reply_changed"):
            self.result()
        self.rows.pop(0)
        self.intercept = lambda r, b, v: dict(v, sessionID="ses_other") if r.endswith("/msg_final") else v
        with self.assertRaisesRegex(ValueError, "reply_changed"):
            self.result()
        self.assertEqual(len(self.posts), 1)

    def test_unfinished_tool_and_stop_without_idle_are_not_a_result(self):
        self.dispatch()
        self.rows.insert(0, {"type": "assistant", "id": "msg_tool", "finish": "tool-calls",
                             "content": [{"type": "text", "text": "draft"}, {"type": "tool"}],
                             "time": {"created": 102, "completed": 104}})
        self.assertTrue(self.result()["waiting"])
        self.finish()
        idle = self.rows.pop(0)
        self.assertTrue(self.result()["waiting"])
        self.rows.insert(0, idle)
        self.assertEqual(self.result()["text"], "ACK")

    def test_rejects_ambiguous_incomplete_or_foreign_events(self):
        self.dispatch()
        self.finish()
        adapter = adapters.REGISTRY.get("opencode")
        task = bus.load_task(self.key)
        for patch_fields in ({"sessionID": "ses_other"}, {"projectId": "different"}, {"parentID": "msg_else"},
                             {"time": {"created": 50, "completed": 112}}, {"time": {"created": 110}},
                             {"content": [{"type": "tool", "text": "leak"}]},
                             {"content": [{"type": "reasoning", "text": "leak"}]}):
            with self.subTest(fields=patch_fields):
                old = self.rows[1]
                self.rows[1] = dict(old, **patch_fields)
                self.assertEqual(adapter.observe(task).kind, "interrupted")
                self.rows[1] = old
        self.rows.insert(2, {"type": "user", "id": "msg_inserted", "time": {"created": 105}, "text": "intervene"})
        with self.assertRaisesRegex(ValueError, "task_interrupted"):
            self.result()

    def test_terminal_error_and_cancellation(self):
        self.dispatch()
        self.finish()
        self.rows[0]["outcome"] = "cancelled"
        self.assertEqual(adapters.REGISTRY.get("opencode").observe(bus.load_task(self.key)).kind, "interrupted")
        self.rows[0]["outcome"] = "failed"
        with self.assertRaisesRegex(ValueError, "task_error"):
            self.result()
        self.assertEqual(bus.load_task(self.key)["event"], "error")

    def test_local_cancel_stops_wait(self):
        self.dispatch()
        cli.main(["cancel", self.key, "--from", self.src])
        self.finish()
        with self.assertRaisesRegex(ValueError, "task_cancelled"):
            self.result(1)
        self.assertEqual(len(self.posts), 1)

    def test_lost_reply_is_read_only_until_unique_receipt(self):
        self.prepare()

        def lose_response(route, body, result):
            if body is not None:
                raise TimeoutError
            return result

        self.intercept = lose_response
        receipt = self.send()
        self.assertEqual(receipt["deliveryState"], "unknown")
        self.assertFalse(receipt["receiptVerified"])
        repeated = self.send()
        self.assertTrue(repeated["deduplicated"])
        self.assertFalse(repeated["submitObserved"])
        self.assertFalse(repeated["autoResendAllowed"])
        self.inbox.append({"id": self.posts[0]["id"]})
        with self.assertRaisesRegex(ValueError, "bound_dispatch_pending"):
            self.confirm()
        self.inbox.clear()
        self.assertTrue(self.confirm()["dispatchDelivery"]["receiptVerified"])
        self.finish()
        self.assertEqual(self.result()["text"], "ACK")
        self.assertEqual(len(self.posts), 1)

    def test_crash_after_post_reuses_the_same_ledger_entry(self):
        self.prepare()
        original = bus.save_task

        def crash(task, status, **fields):
            if task.get("dispatchDelivery"):
                raise OSError("simulated crash")
            original(task, status, **fields)

        with patch.object(bus, "save_task", side_effect=crash), self.assertRaisesRegex(OSError, "simulated crash"):
            self.send()
        with self.assertRaisesRegex(ValueError, "unsent_prepared_task"):
            self.confirm()
        self.assertFalse(self.send()["postAttempted"])
        self.confirm()
        self.finish()
        self.assertEqual(self.result()["text"], "ACK")
        self.assertEqual(len(self.posts), 1)

    def test_queue_is_not_a_receipt_and_confirm_only_reads(self):
        self.prepare()

        def queued(route, body, result):
            if body is not None:
                self.inbox.append(result)
                self.rows.clear()
            return result

        self.intercept = queued
        receipt = self.send()
        self.assertEqual(receipt["deliveryState"], "queued")
        self.assertFalse(receipt["receiptVerified"])
        with self.assertRaisesRegex(ValueError, "bound_dispatch_pending"):
            self.confirm()
        self.inbox.clear()
        self.rows.append(dict(self.posts[0], time={"created": 100}))
        self.confirm()
        self.finish()
        self.assertEqual(self.result()["text"], "ACK")
        self.assertEqual(len(self.posts), 1)

    def test_recovery_only_marks_inline_ready_for_owner(self):
        self.dispatch()
        self.finish()
        bus.recover_tasks()
        task = bus.load_task(self.key)
        self.assertEqual(task["deliveryState"], "inline_ready")
        self.assertFalse(task["inlineReturned"])
        self.assertTrue(self.result()["firstInlineReturn"])
        self.assertEqual(len(self.posts), 1)

    def test_identity_change_cancel_before_post_and_no_binding(self):
        self.prepare()
        self.project = "different"
        self.assertFalse(self.send()["receiptVerified"])
        self.project = "project"

        def cancel(route, body, result):
            if route.endswith("/message"):
                cli.main(["cancel", self.key, "--from", self.src])
            return result

        self.intercept = cancel
        self.assertFalse(self.send()["receiptVerified"])
        self.assertFalse(self.posts)
        with patch("sys.stdin", io.StringIO("check")), self.assertRaisesRegex(ValueError, "binding_not_found"):
            cli.main(["prepare", "--from", self.src, "--to", "opencode:ses_other"])

    def test_dispatch_proof_cannot_be_cross_assigned(self):
        self.dispatch()
        self.finish()
        task = bus.load_task(self.key)
        adapter = adapters.REGISTRY.get("opencode")
        for changed in (
            {"callerSession": "different"},
            {"dispatchDelivery": dict(task["dispatchDelivery"], receiptId="send-wrong")},
            {"dispatchDelivery": dict(task["dispatchDelivery"], deliveryState="rejected")},
            {"dispatchDelivery": dict(task["dispatchDelivery"], submitObserved=False)},
            {"binding": dict(task["binding"], anchor="msg_else")},
        ):
            with self.subTest(change=list(changed)):
                self.assertEqual(adapter.observe(dict(task, **changed)).kind, "interrupted")
        self.assertEqual(self.result()["text"], "ACK")
        self.assertEqual(len(self.posts), 1)
