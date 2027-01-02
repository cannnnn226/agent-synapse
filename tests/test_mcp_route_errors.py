"""从生产 MCP stdio 核对拒绝原因，路由校验不得触发实际派单。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from synapse import mcp_server
from tests.test_r16_mcp_guidance_and_no_skill_e2e import REPO_ROOT, _ProductionMcpClient


class TestMcpRouteErrors(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="synapse-route-errors-")
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        self.root = home / ".agent-synapse"
        self.root.mkdir(mode=0o700)
        self.sink = home / "notifications.jsonl"
        # 保留隔离会话 ID 并指定不存在的 ACP 程序，即便策略失效也不向本机 Agent 发信。
        (self.root / "config.json").write_text(json.dumps({
            "agentWakeModes": {"opencode": "acp", "gemini": "cli", "agy": "app", "claude": "tui"},
            "acpCommands": {name: [str(home / "no-acp")] for name in ("opencode", "gemini")},
            "disabledAgents": ["windsurf"],
        }), encoding="utf-8")
        self.client = _ProductionMcpClient({
            "HOME": str(home),
            "SYNAPSE_HOME": str(self.root),
            "SYNAPSE_ISOLATED_HOME_ONLY": "1",
            "SYNAPSE_DISABLE_LAUNCHCTL": "1",
            "SYNAPSE_DISABLE_AUTO_RECOVERY": "1",
            "SYNAPSE_NOTIFICATION_SINK": str(self.sink),
            "PYTHONPATH": str(REPO_ROOT),
        }, cwd=home)

    def tearDown(self):
        self.assertEqual(self.client.close(), (0, ""))
        self.assertFalse(any((self.root / "dispatches").glob("*/task.json")))
        self.assertFalse(self.sink.exists())

    def assert_error(self, name, args, expected):
        result = self.client.call_tool(name, args)
        self.assertEqual(result, {"isError": True, "data": {"error": expected}})

    def test_route_conflicts_preserve_only_known_values(self):
        for target, requested, configured in (
            ("opencode", "cli", "acp"), ("gemini", "acp", "cli"), ("gemini", "acpx", "cli"),
        ):
            with self.subTest(target=target, requested=requested):
                self.assert_error("synapse_run", {
                    "from": "mcp:test", "to": f"{target}:fixture", "prompt": "check", "transport": requested,
                }, f"route_policy_blocked:transport_conflict:configured={configured},requested={requested}")
        self.assert_error("synapse_prepare", {
            "from": "agy:fixture", "to": "zcode:fixture", "prompt": "check", "wakeMode": "cli",
        }, "route_policy_blocked:mode_conflict:configured=app,requested=cli")

    def test_free_form_values_are_not_echoed(self):
        for caller, kind in (("agy", "app"), ("claude", "terminal")):
            with self.subTest(caller=caller):
                self.assert_error("synapse_prepare", {
                    "from": f"{caller}:fixture", "to": "zcode:fixture", "prompt": "check",
                    "callerApp": "private-marker",
                }, f"route_policy_blocked:{kind}_conflict")
        for requested in ("private-marker", "cli,extra=private-marker", "cli\nprivate-marker"):
            with self.subTest(requested=requested):
                self.assert_error("synapse_run", {
                    "from": "mcp:test", "to": "opencode:fixture", "prompt": "check", "transport": requested,
                }, "ValueError")
        self.assert_error("unknown=private-marker,foo=bar", {}, "ValueError")

    def test_existing_error_codes_are_unchanged(self):
        self.assert_error("synapse_status", {}, "missing_task_or_group")
        for target, reason in (("agy", "protocol_run_disallowed_for_mode:app"), ("windsurf", "agent_disabled")):
            self.assert_error("synapse_run", {
                "from": "mcp:test", "to": f"{target}:fixture", "prompt": "check",
            }, f"route_policy_blocked:{reason}")


class TestToolErrorFiltering(unittest.TestCase):
    def test_untrusted_exception_details_fall_back_to_type(self):
        conflict = "route_policy_blocked:transport_conflict:configured=acp,requested=cli"
        for exc in (
            RuntimeError(conflict), PermissionError(conflict),
            ValueError("route_policy_blocked:unknown:private-marker"),
            ValueError("route_policy_blocked:mode_conflict:configured=app,requested=private-marker"),
            ValueError("token=private-marker,extra=value"), RuntimeError("file=/private/example"),
        ):
            with self.subTest(exc=exc):
                self.assertEqual(mcp_server._safe_tool_error(exc), type(exc).__name__)
