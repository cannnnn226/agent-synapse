"""真实 MCP 传输、隔离编辑器和本地会话存储。通过不代表相应 App 已真机收件。"""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from synapse import bound_session, bus
from tests.test_bound_lifecycle import InMemoryOpenCode
from tests.test_full_matrix_coverage import _sample_session
from tests.test_r15_wrong_session_wait import (
    _IsolatedDesktopHost, _McpStdioClient, _append_claude_reply, _append_zcode_assistant,
)
from tests.test_r18_receipt import BODY


class HostRouteTests(unittest.TestCase):
    def test_six_callers_to_two_stores(self):
        targets = {"claude": ("Claude", "ClaudeTargetB"), "zcode": ("ZCode", "ZCodeTargetB")}
        for origin in ("claude", "zcode", "opencode", "gemini", "cursor", "windsurf"):
            for dest, (app, window) in targets.items():
                if dest == origin:
                    continue
                with self.subTest(origin=origin, dest=dest), tempfile.TemporaryDirectory() as tmp:
                    host = _IsolatedDesktopHost(Path(tmp))
                    host.update_state(active_session_by_app={app: window})
                    client = _McpStdioClient(host.env)
                    try:
                        self.check_route(client, host, origin, dest, app, window)
                    finally:
                        client.close()

    def check_route(self, client, host, origin, dest, app, window):
        def tool(name, args, error=None):
            response = client.call_tool("synapse_" + name, args)
            data = response["data"]
            self.assertEqual(response["isError"], error is not None, (name, data.get("error")))
            if error:
                self.assertEqual(data["error"], error)
            return data

        caller = origin + ":" + _sample_session(origin)
        target = dest + ":" + getattr(host, dest + "_target")
        peers = {"from": caller, "to": target}
        prepare = dict(peers, prompt=BODY, returnVia="inline", noFlash=True)
        inline = origin not in {"opencode", "gemini"}
        if not inline:
            tool("prepare", prepare, error="inline_return_requires_app_caller")
            prepare["returnVia"] = "wake"
        prepared = tool("prepare", prepare)
        sent = tool("send", dict(peers, text=prepared["marker"] + BODY, mode="app", app=app,
                                 window=window, noFlash=True, waitTimeoutSeconds=0, launchIfClosed=False))
        self.assertEqual(sent["deliveryState"], "delivered_verified", sent.get("receiptDetail"))
        self.assertIs(sent["receiptVerified"], True)
        task = {"task": prepared["task"], "from": caller}
        tool("confirm", {**task, "from": "cursor:foreign", "noLaunch": True}, error="wrong_owner")
        self.assertEqual(tool("confirm", task)["status"], "watching")

        answer = "PASS_" + origin
        state = host.read_state()
        if dest == "zcode":
            _append_zcode_assistant(host.zcode_db, host.zcode_target, state["zcode_last_user_id"],
                                    state["zcode_next_seq"], answer)
        else:
            _append_claude_reply(host.claude_target_jsonl, host.claude_target, answer)
        if inline:
            result = tool("result", dict(task, waitSeconds=5))
            self.assertEqual(result["deliveryState"], "returned_inline")
            self.assertFalse(host.read_notifications())
        else:
            self.check_wake(host, origin, task["task"])
            result = tool("result", task)
        self.assertEqual(result["text"], answer)
        state = host.read_state()
        self.assertEqual((state["a_writes"], state["c_writes"], state["focus_switches"]), (0, 0, 0))
        self.assertEqual((sum(state["b_writes"].values()), state["b_writes"][app]), (1, 1))
        self.assertFalse(state["forbidden_ops"])
        events = host.read_events()
        self.assertNotIn("launch-app", [event["op"] for event in events])
        writes = [e["argv"] for e in events if e["op"] == "bg-send" and "--text" in e["argv"]]
        self.assertEqual(len(writes), 1)
        self.assertIn("--no-flash", writes[0])

    def check_wake(self, host, origin, task):
        # 非 App 发起方保留原路由，仅允许隔离的内存服务或通知文件。
        fake = InMemoryOpenCode()
        fake.init_session(host.home, _sample_session("opencode"))
        with patch.dict(os.environ, host.env), patch.object(bound_session, "_make_http_api", return_value=fake.api):
            if origin == "opencode":
                fake.bind()
            bus.watch(task)
            record = bus.load_task(task)
            if origin == "opencode":
                self.assertEqual(len(fake.posts), 1)
                self.assertIs(record["receiptVerified"], True)
                self.assertEqual(record["wakeChannel"], "bound_original_session")
            else:
                self.assertFalse(fake.posts)
                self.assertEqual(len(host.read_notifications()), 1)
                self.assertEqual(record["deliveryState"], "notified")
                self.assertIs(record["receiptVerified"], False)
