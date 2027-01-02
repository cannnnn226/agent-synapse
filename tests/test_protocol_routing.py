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
        out = client.execute_protocol_prompt("claude", "test", session_id="previous")
        self.assertEqual(self.run.call_args.args[0], ["native", "--resume", "previous", "-p", "test"])
        self.assertEqual(out.session_id, "previous")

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
