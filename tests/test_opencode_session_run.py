"""OpenCode 指定 ID 只通过原服务执行。内存服务、真实账本和 CLI/MCP 入口。"""
from __future__ import annotations

import unittest
from unittest.mock import patch

from synapse import acp_client, bound_session as bound, bus, cli, config
from tests import test_opencode_watch as fixture
from tests.test_full_matrix_coverage import _mcp_call


class OpenCodeSessionRunTest(unittest.TestCase):
    def setUp(self):
        self.f = fixture.OpenCodeWatchTest()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.f.intercept = self.finish
        blocked = patch.object(acp_client, "execute_protocol_prompt", side_effect=AssertionError("独立执行器"))
        blocked.start()
        self.addCleanup(blocked.stop)

    def finish(self, route, body, reply):
        if body:
            self.f.finish()
        return reply

    def dispatch(self, *args):
        return cli.main(["run", "--to", self.f.dst, "--from", "cli:test", "--prompt", "live",
                         "--timeout", "1", *args])

    def mcp(self, **kwargs):
        return _mcp_call("synapse_run", {"to": self.f.dst, "prompt": "live", "from": "cli:test",
                                         "timeout": 1, **kwargs})["data"]

    def assert_success(self, rec):
        self.assertEqual((rec["transport"], rec["status"], rec["text"]), ("opencode_http", "done", "ACK"))
        self.assertEqual(rec["targetSession"], self.f.session)
        self.assertEqual(rec["cwd"], str(self.f.home))
        self.assertEqual(rec["targetSessionRoute"], "bound_original_session")
        self.assertTrue(rec["targetReceiptVerified"])
        self.assertFalse(rec["targetTerminalOutputVerified"])
        self.assertFalse(rec.get("receiptVerified"))
        self.assertFalse(rec["targetAutoResendAllowed"])
        self.assertEqual(self.f.posts, [{"type": "user", "id": rec["targetMessageId"],
                                        "text": f"[synapse:{rec['task']}]\n\nlive"}])
        self.assertEqual(bus.result_of(rec["task"], caller_spec="cli:test")["text"], "ACK")
        bus.run_protocol_worker(rec["task"])
        self.assertEqual(len(self.f.posts), 1)

    def test_cli_bound_run_returns_only_original_turn(self):
        self.assert_success(self.dispatch())

    def test_mcp_configured_acp_lost_response_only_rechecks_original_message(self):
        def lost(route, body, reply):
            if body:
                self.f.finish()
                raise OSError("dropped response")
            return reply

        self.f.intercept = lost
        config.set_wake_mode("opencode", "acp")
        self.assert_success(self.mcp(cwd=str(self.f.home)))

    def test_crash_after_post_can_only_read_original_ledger(self):
        def crash(route, body, reply):
            if body:
                self.f.finish()
                raise KeyboardInterrupt
            return reply

        self.f.intercept = crash
        with self.assertRaises(KeyboardInterrupt):
            self.dispatch()
        key = self.f.posts[0]["text"].split("]")[0].split(":")[-1]
        self.assertIn("targetRequestId", bus.load_task(key))
        self.assert_success(bus.run_protocol_worker(key))

    def test_lost_response_without_anchor_times_out_and_never_resends(self):
        def lost(route, body, reply):
            if body:
                self.f.rows.clear()
                raise OSError("uncertain")
            return reply

        self.f.intercept = lost
        out = self.mcp(timeout=.25)
        self.assertEqual(out["issue"], "bound_session_timeout")
        self.assertFalse(out["targetReceiptVerified"])
        self.assertEqual(out["targetDeliveryState"], "unknown")
        self.assertEqual(out["text"], "")
        bus.run_protocol_worker(out["task"])
        self.assertEqual(len(self.f.posts), 1)

    def test_unbound_invalid_or_revoked_never_starts_task(self):
        for dst, reason in (("opencode:ses_other", "binding_not_found"), ("opencode:bad", "invalid_session"),
                            ("opencode:", "invalid_session")):
            self.f.dst = dst
            out = self.mcp(background=True, group="peers", groupSize=2)
            self.assertEqual(out.get("issue") or out.get("error"), reason)
            self.assertNotIn("task", out)
        self.f.dst = "opencode:" + self.f.session
        self.f.revoke()
        out = self.dispatch()
        self.assertEqual(out["issue"], "binding_revoked")
        self.assertFalse(out["submitObserved"])
        self.assertFalse(out["autoResendAllowed"])
        self.assertFalse(bus.groups_root().exists())
        self.assertFalse(self.f.posts)

    def test_custom_transport_cwd_and_cli_never_borrow_http(self):
        for opt in ({"transport": "cli"}, {"transport": "acpx"}, {"transport": "acp"}, {"acpCommand": ["custom"]}):
            self.assertEqual(self.mcp(**opt)["issue"], "session_resume_unsupported")
        self.assertEqual(self.dispatch("--cwd", str(self.f.home / "other"))["issue"], "bound_directory_mismatch")
        config.set_acp_command("opencode", ["custom"])
        self.assertEqual(self.mcp()["issue"], "session_resume_unsupported")
        self.assertFalse(self.f.posts)
        self.assertEqual(self.f.identity_reads, 0)

    def test_background_same_url_rebind_is_not_old_authority(self):
        with patch.object(bus.subprocess, "Popen"):
            pending = self.mcp(background=True)
        self.f.bind()
        rejected = bus.run_protocol_worker(pending["task"])
        self.assertEqual(rejected["issue"], "binding_revoked")
        self.assertFalse(rejected["submitObserved"])
        self.assertFalse(self.f.posts)

    def test_queued_message_requires_history_before_receipt(self):
        def queued(route, body, reply):
            if body:
                self.f.inbox.append(reply)
                self.f.rows.clear()
            return reply

        self.f.intercept = queued
        out = self.mcp(timeout=.25)
        self.assertEqual(out["targetDeliveryState"], "queued")
        self.assertFalse(out["targetReceiptVerified"])
        self.assertEqual(out["issue"], "bound_session_timeout")
        self.assertEqual(len(self.f.posts), 1)

    def test_cancel_after_post_stops_wait_and_preserves_cancellation(self):
        def cancel(route, body, reply):
            if not body and self.f.posts:
                key = self.f.posts[0]["text"].split("]")[0].split(":")[-1]
                rec = bus.load_task(key)
                bus.save_task(rec, "cancelled", event="cancelled")
            return reply

        self.f.intercept = cancel
        out = self.dispatch()
        self.assertEqual(out["status"], "cancelled")
        self.assertFalse(out["targetReceiptVerified"])
        self.assertEqual(len(self.f.posts), 1)

    def test_preflight_rejects_foreign_project_and_busy_session(self):
        self.f.project = "other"
        self.assertEqual(self.dispatch()["issue"], "session_identity_mismatch")
        self.f.project = "project"
        self.f.inbox.append({"id": "msg_waiting"})
        self.assertEqual(self.mcp()["issue"], "bound_session_busy")
        self.assertFalse(self.f.posts)

    def test_disabled_during_preflight_blocks_post(self):
        def disable(route, body, reply):
            if self.f.identity_reads == 2:
                config.set_agent_disabled("opencode", True)
            return reply

        self.f.intercept = disable
        out = self.dispatch()
        self.assertEqual(out["status"], "error")
        self.assertFalse(out["targetReceiptVerified"])
        self.assertFalse(self.f.posts)

    def test_intervening_user_blocks_result(self):
        def insert(route, body, reply):
            if body:
                self.f.finish()
                self.f.rows.insert(2, {"id": "msg_new", "type": "user", "time": {"created": 104}, "text": "new"})
            return reply

        self.f.intercept = insert
        out = self.dispatch()
        self.assertEqual(out["issue"], "bound_request_interrupted")
        self.assertEqual(out["text"], "")
        self.assertEqual(len(self.f.posts), 1)

    def test_explicit_location_or_host_without_proof_cannot_send(self):
        for mode, app in (("app", ""), ("tui", "Wave"), ("auto", "Wave")):
            out = bus.send_message(self.f.dst, "check", mode=mode, app_name=app)
            self.assertEqual(out["receiptDetail"], "bound_locator_mismatch")
        bound.bind_session(agent="opencode", session=self.f.session, project_id="project",
                           directory=str(self.f.home), server_url="http://127.0.0.1:41999",
                           tty="/dev/ttys01", pane="p1", window="same", host="Wave", verify_live=False)
        out = bus.send_message(self.f.dst, "check", mode="app", app_name="Wave")
        self.assertEqual(out["receiptDetail"], "bound_locator_mismatch")
        config.set_agent_profile("opencode", mode="tui", terminal_name="Wave")
        with self.assertRaisesRegex(ValueError, "protocol_run_disallowed_for_mode:tui"):
            self.dispatch()
        for field, other in (("tty", "/dev/ttys02"), ("pane", "p2"), ("tab", "n/a"), ("window", "other")):
            out = _mcp_call("synapse_send", {"to": self.f.dst, "from": "cli:test", "text": "check",
                                             "mode": "tui", "app": "Wave", field: other})["data"]
            self.assertEqual(out["receiptDetail"], "bound_locator_mismatch")
        self.assertFalse(self.f.posts)
        sent = bus.send_message(self.f.dst, "check", mode="tui", app_name="Wave", tty_name="/dev/ttys01",
                                pane_id="p1", window_title="same")
        self.assertTrue(sent["receiptVerified"])
        self.assertEqual(len(self.f.posts), 1)
