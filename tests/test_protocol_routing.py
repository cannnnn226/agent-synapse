"""只用本地夹具验证执行器选择、会话归属与 ACP 终态。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from itertools import product
from pathlib import Path
from unittest import mock

from synapse import acp_client as client, bus, cli, mcp_server


class TestProtocolDispatchRouting(unittest.TestCase):
    """从公开入口跑到执行器边界，记录实际 argv，禁止碰真实 Agent 或系统通知。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.bins = {name: f"/fixture/{name}" for name in (*client.BUILTIN_CLI_BINARIES, "acpx")}
        self.native = mock.Mock(return_value=subprocess.CompletedProcess([], 0, "native", ""))
        self.acp = mock.Mock(return_value=client.ProtocolRunResult(True, "acp", "protocol"))
        for patch in (
            mock.patch.dict(os.environ, HOME=tmp.name, SYNAPSE_HOME=tmp.name,
                            SYNAPSE_DISABLE_LAUNCHCTL="1", SYNAPSE_DISABLE_AUTO_RECOVERY="1",
                            SYNAPSE_NOTIFICATION_SINK=str(self.home / "notifications")),
            mock.patch.object(client, "which_agent", side_effect=self.bins.get),
            mock.patch.object(client, "_snapshot_latest_session", return_value=set()),
            mock.patch.object(client, "_run_cli_command", self.native),
            mock.patch.object(client, "run_acp_stdio", self.acp),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def configure(self, agent, mode, **extra):
        (self.home / "config.json").write_text(json.dumps({"agentWakeModes": {agent: mode}, **extra}))

    def mcp(self, target, **options):
        args = {"to": target, "prompt": "check", "from": "mcp:test", "cwd": str(self.home), **options}
        response = mcp_server.handle_rpc_message({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "synapse_run", "arguments": args},
        })["result"]
        self.assertFalse(response["isError"], response)
        return json.loads(response["content"][0]["text"])

    def test_auto_uses_configured_native_cli_even_with_acp_and_acpx(self):
        for target in ("gemini", "opencode", "codex", "claude", "agy"):
            with self.subTest(target=target):
                self.configure(target, "cli")
                self.native.reset_mock()
                self.acp.reset_mock()
                out = self.mcp(target)
                self.assertEqual((out["status"], out["transport"], out["text"]), ("done", "cli", "native"))
                self.assertEqual(bus.load_task(out["task"])["requestedTransport"], "auto")
                self.native.assert_called_once()
                self.assertEqual(self.native.call_args.args[0][0], self.bins[target])
                self.acp.assert_not_called()

        self.configure("gemini", "cli", acpCommands={"gemini": ["configured-acp"]})
        self.native.reset_mock()
        out = cli.main(["run", "--to", "gemini", "--from", "cli:test", "--transport", "auto",
                        "--prompt", "check", "--cwd", str(self.home), "--acp-cmd", "once-acp"])
        self.assertEqual(out["transport"], "cli")
        self.assertEqual(self.native.call_args.args[0], [self.bins["gemini"], "-p", "check"])
        self.acp.assert_not_called()

    def test_auto_acp_never_falls_back_to_native_cli(self):
        self.configure("codex", "acp")
        # 控制台把 acpx 计入 ACP 能力。只有自动新任务允许选择它。
        self.assertEqual(self.mcp("codex")["transport"], "acpx")
        self.assertEqual(self.native.call_args.args[0], [self.bins["acpx"], "codex", "exec", "check"])
        self.native.reset_mock()
        self.assertEqual(self.mcp("codex", transport="acp")["issue"], "missing_acp_command")
        self.assertEqual(self.mcp("codex:original")["status"], "error")
        del self.bins["acpx"]
        out = self.mcp("codex")
        self.assertEqual((out["status"], out.get("issue")), ("error", "missing_acp_command"))
        self.native.assert_not_called()
        self.acp.assert_not_called()

    def test_explicit_transport_and_unconfigured_auto_keep_their_meanings(self):
        self.assertEqual(self.mcp("gemini")["transport"], "acp")
        self.assertEqual(self.acp.call_args.args[0], [self.bins["gemini"], "--acp"])
        self.configure("opencode", "acp", acpCommands={"opencode": ["custom-acp"]})
        self.assertEqual(self.mcp("opencode")["transport"], "acp")
        self.assertEqual(self.acp.call_args.args[0], ["custom-acp"])
        self.assertEqual(self.mcp("opencode", transport="acpx")["transport"], "acpx")
        self.assertEqual(self.native.call_args.args[0], [self.bins["acpx"], "opencode", "exec", "check"])
        self.configure("opencode", "cli")
        with self.assertRaisesRegex(ValueError, "transport_conflict"):
            cli.main(["run", "--to", "opencode", "--from", "cli:test", "--prompt", "check",
                      "--transport", "acp", "--cwd", str(self.home)])
        self.assertEqual(self.acp.call_count, 2)
        self.native.assert_called_once()

    def test_gemini_builtin_acp_cannot_reach_an_existing_session(self):
        sid = "a1b2c3d4-e5f6-4890-abcd-ef1234567890"
        target = "gemini:" + sid
        with mock.patch.object(subprocess, "Popen") as spawn:
            for configured, transport, background in product((False, True), ("acp", "auto"), (False, True)):
                if configured:
                    self.configure("gemini", "acp")
                with self.subTest(configured=configured, transport=transport, background=background):
                    args = ["run", "--to", target, "--from", "cli:test", "--prompt", "check",
                            "--transport", transport, "--cwd", str(self.home)]
                    if background:
                        args.append("--background")
                    for out in (cli.main(args), self.mcp(target, transport=transport, background=background)):
                        self.assertEqual(out["status"], "error")
                        self.assertEqual(out["issue"], "session_resume_unsupported")
                        self.assertEqual(out["targetSession"], sid)
                        self.assertEqual(out["deliveryState"], "rejected")
                        self.assertIs(out["receiptVerified"], False)
                        self.assertIs(out["submitObserved"], False)
                        self.assertIs(out["autoResendAllowed"], False)
                        self.assertNotIn("task", out)
            # 显式重填同一内置命令也无法绑定另一个进程。
            self.configure("gemini", "acp", acpCommands={"gemini": ["gemini", "--acp"]})
            self.assertEqual(self.mcp(target)["issue"], "session_resume_unsupported")
            self.assertEqual(self.mcp(target, acpCommand=[self.bins["gemini"], "--acp"])["issue"],
                             "session_resume_unsupported")
            self.assertEqual(self.mcp(target, background=True, group="peers", groupSize=2)["issue"],
                             "session_resume_unsupported")
            self.assertFalse(bus.groups_root().exists())
            self.assertFalse(bus.list_tasks())
            self.assertFalse((self.home / "notifications").exists())
            spawn.assert_not_called()
            self.native.assert_not_called()
            self.acp.assert_not_called()

    def test_gemini_background_rechecks_removed_custom_command(self):
        for group in ({}, {"group": "peers", "groupSize": 2}):
            with self.subTest(group=group), mock.patch.object(subprocess, "Popen") as spawn:
                self.configure("gemini", "acp", acpCommands={"gemini": ["custom-acp"]})
                pending = self.mcp("gemini:existing", background=True, **group)
                self.configure("gemini", "acp")
                key = pending["task"]
                cli.main(["_run_protocol", key])
                record = bus.status_of(key)
                self.assertEqual(record["issue"], "session_resume_unsupported")
                self.assertNotIn("executionCompletedAt", record)
                self.assertNotIn("binding", record)
                self.assertIs(record["autoResendAllowed"], False)
                self.assertIs(record["recovery"]["canAutoRecover"], False)
                if group:
                    member = bus.group_status("peers")["tasks"][key]
                    self.assertEqual(member["status"], "error")
                    self.assertEqual(member["executionIssue"], "session_resume_unsupported")
                with self.assertRaisesRegex(ValueError, "task_not_retryable"):
                    bus.wake_retry(key)
                cli.main(["_run_protocol", key])
                spawn.assert_called_once()
                self.assertFalse((self.home / "notifications").exists())
                self.native.assert_not_called()
                self.acp.assert_not_called()

    def test_background_auto_rechecks_route_immediately_before_start(self):
        for mode in ("cli", "app"):
            with self.subTest(mode=mode):
                self.configure("gemini", "acp")
                # 暂停在创建 worker 的瞬间，改配置后从真实后台入口继续。
                with mock.patch.object(bus.subprocess, "Popen") as spawn:
                    pending = self.mcp("gemini", transport="auto", background=True)
                key = pending["task"]
                self.assertEqual(spawn.call_args.args[0][-2:], ["_run_protocol", key])
                self.configure("gemini", mode)
                self.native.reset_mock()
                self.acp.reset_mock()
                cli.main(["_run_protocol", key])
                record = bus.load_task(key)
                self.assertEqual(record["requestedTransport"], "auto")
                if mode == "cli":
                    self.assertEqual(record["transport"], "cli")
                    self.assertEqual(self.native.call_args.args[0], [self.bins["gemini"], "-p", "check"])
                    self.native.assert_called_once()
                else:
                    self.assertEqual(record["status"], "route_blocked")
                    self.native.assert_not_called()
                self.acp.assert_not_called()


class TestRouting(unittest.TestCase):
    def setUp(self):
        self.bins = {"claude": "native", "acpx": "wrapper", "agy": "local"}
        self.run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, "reply", ""))
        self.snapshots = mock.Mock(return_value=set())
        for patch in (
            mock.patch.object(client.cfg_mod, "load_config", return_value={}),
            mock.patch.object(client, "which_agent", side_effect=self.bins.get),
            mock.patch.object(client, "_snapshot_latest_session", self.snapshots),
            mock.patch.object(client, "_run_cli_command", self.run),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def test_explicit_cli_ignores_installed_wrapper(self):
        for mode, exe in (("auto", "wrapper"), ("acpx", "wrapper"), ("cli", "native")):
            with self.subTest(mode=mode):
                out = client.execute_protocol_prompt("claude", "test", transport=mode)
                self.assertTrue(out.ok)
                self.assertEqual(self.run.call_args.args[0][0], exe)
                self.assertEqual(out.transport, "cli" if exe == "native" else "acpx")

    def test_missing_or_unsupported_wrapper_never_starts_native(self):
        del self.bins["acpx"]
        for agent, error in (("claude", "missing_acpx"), ("agy", "unsupported_acpx_agent")):
            out = client.execute_protocol_prompt(agent, "test", transport="acpx")
            self.assertFalse(out.ok)
            self.assertEqual(out.error, error)
        self.run.assert_not_called()

    def test_bound_session_cannot_turn_into_new_job(self):
        for agent, mode in (("claude", "acpx"), ("codex", "cli"), ("gemini", "auto")):
            out = client.execute_protocol_prompt(agent, "test", transport=mode, session_id="previous")
            self.assertEqual(out.error, "session_resume_unsupported")
        self.run.assert_not_called()
        with mock.patch.object(client.terminal_session, "claude_resume_guard", return_value="") as guard:
            out = client.execute_protocol_prompt("claude", "test", session_id="previous")
            self.assertEqual(guard.call_count, 2)
        self.assertEqual(self.run.call_args.args[0], ["native", "--resume", "previous", "-p", "test"])
        self.assertEqual(out.session_id, "previous")

    def test_claude_resume_refuses_live_or_uncertain_terminal_even_after_callback(self):
        for reasons in (["claude_session_activity_unknown"], ["", "claude_session_active"]):
            with mock.patch.object(client.terminal_session, "claude_resume_guard", side_effect=reasons):
                result = client.execute_protocol_prompt("claude", "test", session_id="previous", transport="cli")
                self.assertEqual(result.error, reasons[-1])
        self.run.assert_not_called()

    def test_gemini_session_is_rejected_before_stdio_only_for_builtin_command(self):
        self.bins["gemini"] = "/fixture/gemini"
        self.bins["opencode"] = "/fixture/opencode"
        working = mock.Mock()
        with mock.patch.object(client, "run_acp_stdio") as acp:
            for transport in ("acp", "auto"):
                out = client.execute_protocol_prompt("gemini", "check", transport=transport, session_id="existing",
                                                     allow_acpx=True, on_working=working)
                self.assertFalse(out.ok)
                self.assertEqual((out.transport, out.error, out.text), ("acp", "session_resume_unsupported", ""))
            working.assert_not_called()
            self.run.assert_not_called()
            acp.assert_not_called()
            client.execute_protocol_prompt("opencode", "check", transport="acp", session_id="existing")
            acp.assert_called_once()
            self.assertEqual(acp.call_args.args[0], [self.bins["opencode"], "acp"])
            self.assertEqual(acp.call_args.kwargs["session_id"], "existing")

    def test_empty_wrapper_output_is_failure(self):
        self.run.return_value = subprocess.CompletedProcess([], 0, "   ", "")
        out = client.execute_protocol_prompt("claude", "test", transport="acpx")
        self.assertFalse(out.ok)
        self.assertEqual(out.error, "acpx_failed")

    def test_failed_cli_does_not_publish_partial_output_or_bind_session(self):
        self.run.return_value = subprocess.CompletedProcess([], 1, "partial", "failed")
        out = client.execute_protocol_prompt("agy", "test", transport="cli")
        self.assertFalse(out.ok)
        self.assertEqual((out.text, out.error, out.session_id), ("", "failed", ""))
        self.snapshots.assert_called_once_with("agy")

    def test_only_unique_new_session_can_be_inferred(self):
        for before, after, expected in (({"old"}, {"old", "one", "two"}, ""),
                                        ({"old"}, {"old", "one"}, "one"),
                                        (None, {"old"}, ""), (set(), None, "")):
            with self.subTest(before=before, after=after):
                self.snapshots.side_effect = [before, after]
                out = client.execute_protocol_prompt("agy", "test")
                self.assertEqual(out.text, "reply")
                self.assertEqual(out.session_id, expected)

    def test_diagnostic_receipt_takes_priority_over_text_and_snapshots(self):
        one = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        two = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
        self.bins["codex"] = "native"
        for err, expected in (("", ""), (f"session id: {one}", one),
                              (f"session id: {one}\nsession id: {two}", "")):
            self.snapshots.side_effect = [set(), {one, two}]
            self.run.return_value = subprocess.CompletedProcess([], 0, f"session id: {two}", err)
            out = client.execute_protocol_prompt("codex", "test", transport="cli")
            self.assertEqual(out.session_id, expected)


_SERVER = r"""
import json, sys, time
mode = sys.argv[1]
for line in sys.stdin:
    msg = json.loads(line)
    method = msg['method']
    if method == 'initialize':
        if mode == 'partial':
            print('{"id":', end='', flush=True)
            time.sleep(5)
        result = {'protocolVersion': 1}
    elif method == 'session/new':
        result = {'sessionId': 'mine'}
    else:
        if mode == 'noise':
            sys.stderr.write('x' * 500000)
            sys.stderr.flush()
        for sid, text in [('other', 'foreign'), ('mine', '正文')]:
            print(json.dumps({'method': 'session/update', 'params': {'sessionId': sid,
                'update': {'sessionUpdate': 'agent_message_chunk', 'text': text}}}, ensure_ascii=False))
        result = {'stopReason': 'cancelled' if mode == 'stop' else 'end_turn'}
        if mode == 'invalid':
            result = None
        if mode == 'mismatch':
            result['sessionId'] = 'other'
        if mode == 'result_json':
            result = json.loads(sys.argv[2])
    print(json.dumps({'id': msg['id'], 'result': result}), flush=True)
    if method == 'session/new' and mode == 'blocked':
        time.sleep(5)
"""


class TestAcpBoundaries(unittest.TestCase):
    def test_foreign_chunks_are_excluded(self):
        out = client.run_acp_stdio([sys.executable, "-c", _SERVER, "normal"], "hello")
        self.assertTrue(out.ok, out.error)
        self.assertEqual(out.text, "正文")

    def test_cancelled_and_mismatched_results_do_not_publish_partial_text(self):
        for mode, error in (("stop", "acp_incomplete:cancelled"), ("mismatch", "acp_session_mismatch"),
                            ("invalid", "acp_invalid_result")):
            out = client.run_acp_stdio([sys.executable, "-c", _SERVER, mode], "hello")
            self.assertFalse(out.ok)
            self.assertEqual(out.error, error)
            self.assertEqual(out.text, "")

    def test_valid_stop_reason_variants_and_consistent_dual_keys(self):
        for payload in (
            {"stopReason": "end_turn"},
            {"stop_reason": "end_turn"},
            {"stopReason": "end_turn", "stop_reason": "end_turn"},
        ):
            with self.subTest(payload=payload):
                out = client.run_acp_stdio(
                    [sys.executable, "-c", _SERVER, "result_json", json.dumps(payload)],
                    "hello",
                    timeout=3,
                )
                self.assertTrue(out.ok, out.error)
                self.assertEqual(out.stop_reason, "end_turn")
                self.assertEqual(out.error, "")
                self.assertEqual(out.text, "正文")
                self.assertEqual(out.session_id, "mine")

    def test_missing_invalid_blank_or_conflicting_stop_reason_rejects_partial_chunks(self):
        cases = (
            ({}, "acp_missing_stop_reason", ""),
            ({"text": "fallback"}, "acp_missing_stop_reason", ""),
            ({"stopReason": None}, "acp_invalid_stop_reason", ""),
            ({"stop_reason": None}, "acp_invalid_stop_reason", ""),
            ({"stopReason": True}, "acp_invalid_stop_reason", ""),
            ({"stopReason": False}, "acp_invalid_stop_reason", ""),
            ({"stopReason": 0}, "acp_invalid_stop_reason", ""),
            ({"stopReason": 1}, "acp_invalid_stop_reason", ""),
            ({"stopReason": ["end_turn"]}, "acp_invalid_stop_reason", ""),
            ({"stopReason": {"value": "end_turn"}}, "acp_invalid_stop_reason", ""),
            ({"stopReason": ""}, "acp_invalid_stop_reason", ""),
            ({"stopReason": "   \t\n"}, "acp_invalid_stop_reason", ""),
            ({"stop_reason": "   "}, "acp_invalid_stop_reason", ""),
            ({"stopReason": "end_turn", "stop_reason": None}, "acp_invalid_stop_reason", ""),
            ({"stopReason": None, "stop_reason": "end_turn"}, "acp_invalid_stop_reason", ""),
            ({"stopReason": "end_turn", "stop_reason": "  "}, "acp_invalid_stop_reason", ""),
            ({"stopReason": "end_turn", "stop_reason": "cancelled"}, "acp_conflicting_stop_reason", ""),
            ({"stopReason": "cancelled", "stop_reason": "end_turn"}, "acp_conflicting_stop_reason", ""),
            ({"stopReason": "cancelled", "stop_reason": "max_tokens"}, "acp_conflicting_stop_reason", ""),
            ({"stop_reason": "cancelled"}, "acp_incomplete:cancelled", "cancelled"),
            ({"stopReason": "cancelled", "stop_reason": "cancelled"}, "acp_incomplete:cancelled", "cancelled"),
        )
        for payload, expected_error, expected_reason in cases:
            with self.subTest(payload=payload):
                out = client.run_acp_stdio(
                    [sys.executable, "-c", _SERVER, "result_json", json.dumps(payload)],
                    "hello",
                    timeout=3,
                )
                self.assertFalse(out.ok)
                self.assertEqual(out.error, expected_error)
                self.assertEqual(out.stop_reason, expected_reason)
                self.assertEqual(out.text, "")
                self.assertEqual(out.session_id, "mine")

    @unittest.skipUnless(os.name == "posix", "需要支持选择器的管道")
    def test_stderr_flood_does_not_block_result(self):
        out = client.run_acp_stdio([sys.executable, "-c", _SERVER, "noise"], "hello", timeout=3)
        self.assertTrue(out.ok, out.error)
        self.assertEqual(out.text, "正文")

    @unittest.skipUnless(os.name == "posix", "需要支持选择器的管道")
    def test_deadline_includes_partial_read_and_blocked_write(self):
        for mode in ("partial", "blocked"):
            with self.subTest(mode=mode):
                start = time.monotonic()
                out = client.run_acp_stdio([sys.executable, "-c", _SERVER, mode], "x" * 1000000, timeout=0.5)
                self.assertEqual(out.error, "acp_timeout")
                self.assertLess(time.monotonic() - start, 3)
