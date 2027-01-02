"""通过 CLI 和 MCP 验证原会话定向投递。OpenCode 仅用内存服务，协议执行停在进程边界。"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from synapse import acp_client, adapters, bound_session, bus, cli, conversations
from tests.test_bound_lifecycle import InMemoryOpenCode
from tests.test_full_matrix_coverage import _mcp_call


class TestACPSessionDelivery(InMemoryOpenCode, unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.init_session(Path(tmp.name), "ses_original")
        self.target = "opencode:" + self.session
        self.source = "claude:peer"
        for mocker in (
            patch.dict(os.environ, HOME=tmp.name, SYNAPSE_HOME=tmp.name, SYNAPSE_DISABLE_LAUNCHCTL="1",
                       SYNAPSE_DISABLE_AUTO_RECOVERY="1", clear=True),
            patch.object(bound_session, "_make_http_api", return_value=self.api),
            patch.object(acp_client, "execute_protocol_prompt"),
            patch.object(adapters, "send_macos_notification"),
            patch.object(bus.subprocess, "Popen"),
        ):
            mocker.start()
            self.addCleanup(mocker.stop)
        peers = dict(from_agent=self.agent, from_session=self.session, to_agent="claude", to_session="peer")
        self.cid = conversations.create_conversation(**peers)["conversationId"]
        self.mid = conversations.append_message(self.cid, body_text="question", **peers)["messageId"]

    def tearDown(self):
        acp_client.execute_protocol_prompt.assert_not_called()
        adapters.send_macos_notification.assert_not_called()
        bus.subprocess.Popen.assert_not_called()

    def mcp(self, action, **args):
        res = _mcp_call("synapse_" + action, args)
        self.assertFalse(res["isError"], res["data"])
        return res["data"]

    def deliver(self, interface, action, app=None):
        if action == "run":
            # 只替换启动和执行子进程，保留公开建单、后台 worker、回传、状态和取结果链路。
            with patch.object(bus.subprocess, "Popen") as spawn:
                if interface == "cli":
                    args = ["--caller-app", app] if app else []
                    pending = cli.main(["run", "--to", "claude", "--from", self.target, "--prompt", "check",
                                        "--cwd", str(self.home), "--background", *args])
                else:
                    pending = self.mcp("run", to="claude", prompt="check", cwd=str(self.home),
                                       background=True, callerApp=app, **{"from": self.target})
            key = pending["task"]
            spawn.assert_called_once()
            self.assertEqual(spawn.call_args.args[0][-2:], ["_run_protocol", key])
            answer = acp_client.ProtocolRunResult(True, "cli", "answer", session_id="peer")
            with patch.object(acp_client, "execute_protocol_prompt", return_value=answer) as execute:
                cli.main(["_run_protocol", key])
                execute.assert_called_once()
                self.assertEqual(execute.call_args.kwargs["agent"], "claude")
            if interface == "cli":
                self.assertEqual(cli.main(["result", key, "--from", self.target])["text"], "answer")
                return cli.main(["status", key])
            self.assertEqual(self.mcp("result", task=key, **{"from": self.target})["text"], "answer")
            return self.mcp("status", task=key)
        if interface == "cli":
            dest = ["--to", self.target] if action == "send" else ["--to-message", self.mid]
            args = ["--app", app] if app else []
            return cli.main([action, "--from", self.source, *dest, "--text", action, *args])
        dest = {"to": self.target} if action == "send" else {"messageId": self.mid}
        return self.mcp(action, text=action, app=app, **dest, **{"from": self.source})

    def check_routes(self, reason=None, app=None):
        for interface in ("cli", "mcp"):
            for action in ("send", "reply", "run"):
                with self.subTest(interface=interface, action=action, reason=reason):
                    before = len(self.posts)
                    result = self.deliver(interface, action, app)
                    self.assertEqual(result["routePolicy"]["effectiveMode"], "acp")
                    self.assertEqual(result["wakeChannel"], "bound_original_session")
                    self.assertIs(result["autoResendAllowed"], False)
                    self.assertIs(result["receiptVerified"], reason is None)
                    if action != "run":
                        self.assertEqual(result["to"], self.target)
                    if reason:
                        self.assertIs(result["submitObserved"], False)
                        self.assertEqual(result["receiptDetail"], reason)
                        self.assertEqual(result["issue"], reason)
                        state = "binding_revoked" if reason == "binding_revoked" else "rejected"
                        self.assertEqual(result["deliveryState"], state)
                        self.assertEqual(len(self.posts), before)
                        if action == "run":
                            self.assertNotIn("sendAttemptedAt", result)
                            self.assertEqual(result["wakeIssue"], reason)
                            self.assertIs(result["recovery"]["canAutoRecover"], False)
                            retry = self.mcp("wake_retry", task=result["task"], **{"from": self.target})
                            self.assertEqual(retry["wakeIssue"], reason)
                        continue
                    self.assertEqual(result["deliveryState"], "delivered_verified")
                    self.assertEqual(len(self.posts), before + 1)
                    text = result["lastWakeMessage"] if action == "run" else action
                    self.assertEqual(self.posts[-1]["text"], text)
                    recheck = self.mcp("bound_recheck", to=self.target, requestId=result["requestId"], text=text)
                    self.assertEqual(recheck["messageId"], self.posts[-1]["id"])
                    self.assertIs(recheck["receiptVerified"], True)
                    self.assertEqual(len(self.posts), before + 1)

    def test_default_missing_binding_never_replays_after_registration(self):
        self.bind("ses_other")
        self.check_routes("binding_not_found")
        self.assertFalse(bound_session._ledger_path().exists())
        args = {"from": self.source, "text": "reply", "messageId": self.mid, "idempotencyKey": "same"}
        blocked = self.mcp("reply", **args)
        self.bind()
        retry = self.mcp("reply", **args)
        self.assertTrue(retry["deduplicated"])
        self.assertEqual(retry["messageId"], blocked["messageId"])
        recovered = bus.recover_tasks(source="test")
        self.assertEqual(recovered["errors"], [])
        self.assertEqual(recovered["deliveredUnsent"], [])
        self.assertEqual(self.posts, [])

    def test_bound_unique_receipt_and_revocation(self):
        self.bind()
        self.check_routes()
        self.revoke()
        self.check_routes("binding_revoked")
        self.assertEqual(len(self.posts), 6)

    def test_configured_acp_preserves_explicit_host_and_policy(self):
        cfg = self.home / "config.json"
        cfg.write_text(json.dumps({"agentWakeModes": {"opencode": "acp"}}))
        bound_session.bind_session(agent=self.agent, session=self.session, server_url="http://127.0.0.1:41999",
                                   project_id="project", directory=str(self.home), host="Wave", verify_live=False)
        self.check_routes("bound_locator_mismatch", app="Warp")
        self.assertEqual(self.identity_reads, 0)
        self.check_routes(app="Wave")
        conflict = self.mcp("send", to=self.target, text="probe", mode="tui")
        self.assertEqual(conflict["status"], "route_blocked")
        self.assertIs(conflict["autoResendAllowed"], False)
        cfg.write_text(json.dumps({"disabledAgents": ["opencode"]}))
        self.assertEqual(self.deliver("cli", "reply")["status"], "route_blocked")
        self.assertEqual(len(self.posts), 6)

    def test_unsupported_acp_session_cannot_start_protocol_task(self):
        (self.home / "config.json").write_text(json.dumps({"agentWakeModes": {"gemini": "acp"}}))
        result = self.mcp("send", to="gemini:peer", text="probe")
        self.assertEqual(result["receiptDetail"], "acp_session_binding_unsupported")
        self.assertEqual(result["deliveryState"], "rejected")
        self.assertIs(result["autoResendAllowed"], False)
        self.assertIs(result["receiptVerified"], False)

    def test_identity_change_cannot_reach_post(self):
        self.bind()
        api = Mock(return_value={"id": "ses_other"})
        with patch.object(bound_session, "_make_http_api", return_value=api):
            result = self.deliver("mcp", "run")
        api.assert_called_once_with("session/" + self.session, None)
        self.assertEqual(result["receiptDetail"], "unavailable")
        self.assertIs(result["receiptVerified"], False)
        self.assertIs(result["autoResendAllowed"], False)
        self.assertNotIn("sendAttemptedAt", result)
        self.assertEqual(self.posts, [])

    def test_duplicate_receipt_never_verifies(self):
        self.bind()

        def duplicate(route, body=None):
            response = self.api(route, body)
            return response * 2 if route.endswith("/message") else response

        with patch.object(bound_session, "_make_http_api", return_value=duplicate):
            result = self.deliver("cli", "send")
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(result["deliveryState"], "unknown")
        self.assertIs(result["receiptVerified"], False)
        self.assertIs(result["autoResendAllowed"], False)

    def test_legacy_acp_error_cannot_authorize_new_post(self):
        record = {"status": "not_queued", "wakeChannel": "acp", "receiptDetail": "unknown_wake_mode",
                  "autoResendAllowed": True, "deliveryState": "deferred"}
        args = {"from": self.source, "text": "message", "to": self.target,
                "conversationId": self.cid, "idempotencyKey": "legacy"}
        failed = self.mcp("send", **args)
        conversations.update_message_receipt(self.cid, failed["messageId"], record)
        self.bind()
        retry = self.mcp("send", **args)
        self.assertIs(retry["deduplicated"], True)
        self.assertEqual(self.posts, [])
        self.assertIs(bus.public_view(record)["autoResendAllowed"], False)

    def test_opencode_native_cli_cannot_wake_an_original_session(self):
        for bound in (False, True):
            with self.subTest(bound=bound):
                if bound:
                    self.bind()
                sent = cli.main(["send", "--from", self.source, "--to", self.target,
                                 "--mode", "cli", "--text", "message"])
                reply = self.mcp("reply", messageId=self.mid, text="reply", mode="cli", **{"from": self.source})
                # 模拟已保存的 CLI 配置，确认默认回传同样不会借用 HTTP 原会话。
                (self.home / "config.json").write_text(json.dumps({"agentWakeModes": {"opencode": "cli"}}))
                result = self.deliver("mcp", "run")
                retry = self.mcp("wake_retry", task=result["task"], **{"from": self.target})
                self.assertEqual(retry["wakeIssue"], "cli_session_binding_unsupported")
                for receipt in (sent, reply, result):
                    self.assertEqual(receipt["wakeChannel"], "opencode_cli")
                    self.assertEqual(receipt["status"], "not_queued")
                    self.assertEqual(receipt["deliveryState"], "rejected")
                    self.assertEqual(receipt["issue"], "cli_session_binding_unsupported")
                    self.assertEqual(receipt["receiptDetail"], receipt["issue"])
                    self.assertIs(receipt["receiptVerified"], False)
                    self.assertIs(receipt["autoResendAllowed"], False)
                self.assertEqual(self.identity_reads, 0)
                self.assertEqual(self.posts, [])
