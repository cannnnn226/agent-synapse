"""从 CLI、MCP 配置写入到实际协议选择。仅运行隔离的 ACP 夹具，禁止真实投递。"""
from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synapse import acp_client as client, adapters, bound_session, bus, cli, config
from tests.test_bound_lifecycle import InMemoryOpenCode
from tests.test_full_matrix_coverage import _mcp_call
from tests.test_protocol_routing import _SERVER


class TestProtocolConfigConsistency(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.bins = {"gemini": "/fixture/gemini", "acpx": "/fixture/acpx"}
        self.native = mock.Mock(return_value=subprocess.CompletedProcess([], 0, "native", ""))
        for patch in (
            mock.patch.dict(os.environ, HOME=tmp.name, SYNAPSE_HOME=tmp.name,
                            SYNAPSE_DISABLE_LAUNCHCTL="1", SYNAPSE_DISABLE_AUTO_RECOVERY="1",
                            SYNAPSE_NOTIFICATION_SINK=str(self.home / "notifications")),
            mock.patch.object(client, "which_agent", side_effect=self.bins.get),
            mock.patch.object(client, "_snapshot_latest_session", return_value=set()),
            mock.patch.object(client, "_run_cli_command", self.native),
            mock.patch.object(cli.runtime_info, "inspect_runtime_health", return_value={}),
            mock.patch.object(adapters, "find_gui_bin", return_value=None),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def mcp(self, tool, **args):
        result = _mcp_call(tool, args)
        self.assertFalse(result["isError"], result)
        return result["data"]

    def runtime(self, name):
        shown = cli.main(["agents"])["protocolRuntimes"]["agents"][name]
        self.assertEqual(self.mcp("synapse_agents")["protocolRuntimes"]["agents"][name], shown)
        return shown

    def run_cli(self, target, transport="auto"):
        return cli.main(["run", "--to", target, "--from", "cli:test", "--transport", transport,
                         "--prompt", "check", "--cwd", str(self.home)])

    def test_custom_command_alone_selects_acp_from_cli_and_mcp(self):
        script = self.home / "example.py"
        script.write_text(_SERVER, encoding="utf-8")
        cmd = [sys.executable, str(script), "normal"]
        cfg = cli.main(["config", "set-acp", "--agent", "example", "--cmd", *cmd])
        self.assertNotIn("example", cfg["agentWakeModes"])
        self.assertEqual(config.user_configured_mode("example"), "acp")
        self.assertEqual(self.runtime("example")["recommendedTransport"], "acp")
        for mode in ("auto", "acp"):
            for out in (self.run_cli("example", mode),
                        self.mcp("synapse_run", to="example", prompt="check", transport=mode, cwd=str(self.home))):
                self.assertEqual((out["status"], out["transport"], out["targetSession"]), ("done", "acp", "mine"))
                self.assertEqual(bus.load_task(out["task"])["requestedTransport"], mode)
        self.native.assert_not_called()

    def test_custom_command_respects_overrides_and_disabled_agents(self):
        self.mcp("synapse_config", action="set-acp", agent="example", acpCommand=["fixture"])
        self.mcp("synapse_config", action="set", agent="example", mode="notify")
        cli.main(["config", "set-acp", "--agent", "example", "--cmd", "changed"])
        self.assertEqual(config.user_configured_mode("example"), "notify")
        blocked = "route_policy_blocked:"
        with mock.patch.object(client, "run_acp_stdio") as acp:
            for overrides, reason in (
                ({}, "protocol_run_disallowed_for_mode:notify"),
                ({"agentWakeModes": {}, "defaultWakeMode": "app"}, "protocol_run_disallowed_for_mode:app"),
                ({"agentWakeModes": {"example": "acp"}, "disabledAgents": ["example"]}, "agent_disabled"),
            ):
                config.save_config({**config.load_config(), **overrides})
                runtime = self.runtime("example")
                self.assertIsNone(runtime["recommendedTransport"])
                self.assertEqual(runtime["protocolRunBlockedReason"], blocked + reason)
                with self.assertRaisesRegex(ValueError, blocked + reason):
                    self.run_cli("example")
                res = _mcp_call("synapse_run", {"to": "example", "prompt": "check", "transport": "acp"})
                self.assertTrue(res["isError"])
                self.assertEqual(res["data"]["error"], blocked + reason)
            acp.assert_not_called()
            self.native.assert_not_called()

    def test_auto_reset_and_invalid_registration_do_not_override_other_modes(self):
        config.set_acp_command("example", ["fixture"])
        config.set_wake_mode("example", "notify")
        config.set_wake_mode("example", "auto")
        self.assertEqual(config.user_configured_mode("example"), "acp")
        config.set_acp_command("gemini", ["fixture"])
        self.assertEqual(config.user_configured_mode("gemini"), "notify")
        for cmd in (None, [], ["  "], ["ok", 0], "fixture"):
            cfg = config.normalize_config({"acpCommands": {"example": cmd}})
            self.assertEqual(config.user_configured_mode("example", cfg), "notify")

    def test_setup_and_bulk_configuration_offer_gemini_cli(self):
        self.assertEqual(config.CLI_CONFIGURABLE_AGENTS, set(client.BUILTIN_CLI_BINARIES))
        self.assertIn("gemini", cli.main(["setup", "--doctor"])["headlessManagement"]["cli"])
        with mock.patch.object(sys.stdin, "isatty", return_value=True), \
             mock.patch("sys.stdout", new_callable=io.StringIO), \
             mock.patch("builtins.input", return_value="") as ask:
            cli.main(["setup"])
        cfg = cli.main(["config", "set", "--agent", "all", "--mode", "cli"])
        for agent in ("gemini", "opencode"):
            prompt = next(call.args[0] for call in ask.call_args_list if call.args[0].startswith(f"[{agent}]"))
            self.assertIn("cli", prompt)
            self.assertEqual(cfg["agentWakeModes"][agent], "cli")
            self.assertNotIn(agent, config.CLI_CAPABLE_AGENTS)

    def test_gemini_cli_round_trip_and_auto_follow_reselected_mode(self):
        cfg = cli.main(["config", "set", "--agent", "gemini", "--mode", "cli"])
        self.assertEqual(self.mcp("synapse_config", action="show"), cfg)
        runtime = self.runtime("gemini")
        self.assertTrue(runtime["supportsCliRun"])
        self.assertFalse(runtime["supportsCliWake"])
        self.assertEqual(runtime["recommendedTransport"], "cli")
        self.assertEqual(config.effective_wake_mode("gemini"), "cli")
        with mock.patch.object(client, "run_acp_stdio", return_value=client.ProtocolRunResult(True, "acp", "ok")) as acp:
            self.assertEqual(self.mcp("synapse_run", to="gemini", prompt="check")["transport"], "cli")
            self.assertEqual(self.native.call_args.args[0], [self.bins["gemini"], "-p", "check"])
            acp.assert_not_called()
            self.mcp("synapse_config", action="set", agent="gemini", mode="acp")
            self.assertEqual(self.runtime("gemini")["recommendedTransport"], "acp")
            self.assertEqual(self.run_cli("gemini")["transport"], "acp")
            self.assertEqual(acp.call_args.args[0], [self.bins["gemini"], "--acp"])
            self.mcp("synapse_config", action="set-wake", agent="gemini", mode="cli")
            self.assertEqual(cli.main(["config", "show"])["agentWakeModes"]["gemini"], "cli")
            del self.bins["gemini"]
            self.assertIsNone(self.runtime("gemini")["recommendedTransport"])
            self.assertEqual(self.run_cli("gemini")["issue"], "missing_gemini")
            self.native.assert_called_once()
            acp.assert_called_once()

    def test_gemini_cli_invalid_id_cannot_substitute_a_new_session(self):
        cli.main(["config", "set", "--agent", "gemini", "--mode", "cli"])
        with mock.patch.object(subprocess, "Popen") as spawn, mock.patch.object(client, "run_acp_stdio") as acp:
            self.assertEqual(self.run_cli("gemini:existing")["issue"], "gemini_invalid_session_id")
            sent = cli.main(["send", "--from", "claude:source", "--to", "gemini:existing",
                             "--text", "check", "--new-conversation"])
            reply = self.mcp("synapse_reply", messageId=sent["messageId"], text="followup",
                             **{"from": "claude:source"})
            for out in (sent, reply):
                self.assertEqual(out["issue"], "cli_session_binding_unsupported")
                self.assertFalse(out["autoResendAllowed"])
                self.assertFalse(out["receiptVerified"])
            self.assertFalse((self.home / "notifications").exists())
            spawn.assert_not_called()
            self.native.assert_not_called()
            acp.assert_not_called()

    def test_gemini_history_cli_and_mcp_verify_project_response_and_open_terminal(self):
        config.set_wake_mode("gemini", "cli")
        sid = "ee000009-0000-4000-8000-000000000682"
        dst = "gemini:" + sid
        project = str(self.home.resolve())
        base = self.home / ".gemini"
        chats = base / "tmp" / "probe" / "chats"
        chats.mkdir(parents=True)
        (base / "projects.json").write_text(json.dumps({"projects": {project: "probe"}}))
        (chats / "session-example.json").write_text(json.dumps({
            "sessionId": sid, "projectHash": hashlib.sha256(project.encode()).hexdigest(),
            "messages": [{"type": "user", "content": "history"}],
        }))
        output = json.dumps({"session_id": sid, "response": "original"})
        self.native.return_value = subprocess.CompletedProcess([], 0, output, "")
        with mock.patch.dict(os.environ, GEMINI_CLI_HOME=str(self.home), SANDBOX="", GEMINI_SESSION_ID=""), \
             mock.patch.object(client.gemini_resume, "_terminal_open", return_value=False) as active, \
             mock.patch.object(client, "run_acp_stdio", side_effect=AssertionError("unexpected ACP")), \
             mock.patch.object(os, "getcwd", return_value=project):
            with self.assertRaisesRegex(ValueError, "invalid_session"):
                self.run_cli("gemini:")
            for result in (self.run_cli(dst), self.mcp("synapse_run", to=dst, prompt="check")):
                self.assertEqual((result["targetSession"], result["text"]), (sid, "original"))
                self.assertEqual(result["targetSessionRoute"], "cli_history")
                self.assertFalse(result["targetTerminalOutputVerified"])
                self.assertFalse(result["targetReceiptVerified"])
                self.assertFalse(bus.load_task(result["task"])["isolatedWorkspace"])
            self.assertEqual(self.native.call_count, 2)
            for call in self.native.call_args_list:
                self.assertEqual(call.args[0], [self.bins["gemini"], "--resume", sid, "--output-format",
                                               "json", "--prompt=check"])
                self.assertEqual(call.args[1], project)
            for rc, reason in ((0, "gemini_invalid_response"), (1, "gemini_resume_failed")):
                self.native.return_value = subprocess.CompletedProcess([], rc, output.replace(sid, "other"), "PRIVATE")
                res = self.run_cli(dst)
                self.assertEqual(res["issue"], reason)
                self.assertNotIn("PRIVATE", str(res))
                self.assertFalse(res["targetAutoResendAllowed"])
            active.return_value = True
            self.assertEqual(self.run_cli(dst)["issue"], "gemini_terminal_required")
            active.side_effect = OSError("PRIVATE")
            self.assertEqual(self.mcp("synapse_run", to=dst, prompt="check")["issue"], "gemini_terminal_unverified")
            self.assertEqual(self.native.call_count, 4)

    def test_gemini_custom_acp_preserves_session_and_command_priority(self):
        config.set_wake_mode("gemini", "acp")
        config.set_acp_command("gemini", ["configured-acp"])
        answer = client.ProtocolRunResult(True, "acp", "ok", session_id="existing")
        with mock.patch.object(client, "run_acp_stdio", return_value=answer) as acp:
            self.assertEqual(self.run_cli("gemini:existing")["status"], "done")
            self.assertEqual(acp.call_args.args[0], ["configured-acp"])
            self.assertEqual(acp.call_args.kwargs["session_id"], "existing")
            out = self.mcp("synapse_run", to="gemini:existing", prompt="check", transport="acp",
                           acpCommand=["once-acp"])
            self.assertEqual((out["status"], out["targetSession"]), ("done", "existing"))
            self.assertEqual(acp.call_args.args[0], ["once-acp"])
            self.assertEqual(acp.call_args.kwargs["session_id"], "existing")
            config.set_wake_mode("gemini", "cli")
            with self.assertRaisesRegex(ValueError, "route_policy_blocked:transport_conflict"):
                self.run_cli("gemini:existing", "acp")
            self.assertEqual(acp.call_count, 2)
            self.native.assert_not_called()

    def test_opencode_new_task_cli_opt_in_and_no_bound_session_fallback(self):
        self.bins["opencode"] = "/fixture/opencode"
        self.assertEqual(config.user_configured_mode("opencode"), "acp")
        self.assertEqual(self.runtime("opencode")["recommendedTransport"], "acp")
        fixture = InMemoryOpenCode()
        fixture.init_session(self.home, "ses_original")
        fixture.bind()
        with mock.patch.object(bound_session, "_make_http_api", return_value=fixture.api) as http, \
             mock.patch.object(client, "run_acp_stdio", return_value=client.ProtocolRunResult(True, "acp", "ok")) as acp:
            self.mcp("synapse_config", action="set", agent="opencode", mode="cli")
            self.assertEqual(self.runtime("opencode")["recommendedTransport"], "cli")
            self.assertEqual(self.run_cli("opencode")["transport"], "cli")
            self.assertEqual(self.native.call_args.args[0], [self.bins["opencode"], "run", "check"])
            self.assertEqual(self.mcp("synapse_run", to="opencode:ses_original", prompt="check")["issue"],
                             "session_resume_unsupported")
            sent = self.mcp("synapse_send", to="opencode:ses_original", text="check", **{"from": "cli:test"})
            self.assertEqual(sent["issue"], "cli_session_binding_unsupported")
            self.assertFalse(sent["autoResendAllowed"])
            self.assertFalse(sent["receiptVerified"])
            self.native.assert_called_once()
            http.assert_not_called()
            acp.assert_not_called()
            cli.main(["config", "set", "--agent", "opencode", "--mode", "auto"])
            self.assertEqual(config.user_configured_mode("opencode"), "acp")
            self.assertEqual(self.mcp("synapse_run", to="opencode", prompt="check")["transport"], "acp")
            self.assertEqual(acp.call_args.args[0], [self.bins["opencode"], "acp"])

    def test_acpx_and_missing_dependencies_do_not_create_protocol_recommendations(self):
        self.bins.clear()
        with mock.patch.object(adapters, "find_wake_cli", return_value=None):
            hosts = self.mcp("synapse_agents")["hostCapabilities"]
            self.assertEqual(hosts["codex"]["verifiedDeliveryBlockedReason"], "missing_codex")
            self.assertEqual(hosts["claude"]["verifiedDeliveryBlockedReason"], "missing_claude")
            self.assertEqual(hosts["gemini"]["verifiedDeliveryBlockedReason"], "notify_only")
            for name in ("cursor", "windsurf"):
                self.assertEqual(hosts[name]["verifiedDeliveryBlockedReason"], "unsupported_authoritative_store")
        for agent in config.BUILTIN_AGENT_WAKE_MODES:
            runtime = self.runtime(agent)
            self.assertEqual(runtime["supportsAcpx"], agent in client.ACPX_SUPPORTED)
            self.assertEqual(runtime["acpxIssue"], "missing_acpx" if agent in client.ACPX_SUPPORTED else "unsupported_acpx_agent")
            self.assertFalse(runtime["acpxAvailable"])
            self.assertFalse(runtime["zeroPermissionCapable"])
            self.assertIsNone(runtime["recommendedTransport"])
            self.assertTrue(runtime["protocolRunUnavailableReason"])
            self.assertEqual(self.run_cli(agent, "acpx")["issue"], runtime["acpxIssue"])
        for agent in ("cursor", "windsurf"):
            self.assertFalse(self.runtime(agent)["supportsAcpRun"])
            self.assertFalse(self.runtime(agent)["supportsCliRun"])
        self.bins["acpx"] = "/fixture/acpx"
        self.assertEqual(self.runtime("opencode")["recommendedTransport"], "acpx")
        self.assertEqual(self.mcp("synapse_run", to="opencode", prompt="check")["transport"], "acpx")
        self.native.assert_called_once()
        config.set_acp_command("opencode", ["missing-server"])
        runtime = self.runtime("opencode")
        self.assertFalse(runtime["acpAvailable"])
        self.assertIsNone(runtime["recommendedTransport"])
        self.assertEqual(runtime["protocolRunUnavailableReason"], "missing_acp_executable")
        config.set_acp_command("opencode", ["./server"])
        self.assertEqual(self.runtime("opencode")["protocolRunUnavailableReason"], "acp_command_requires_cwd")
        config.set_wake_mode("opencode", "cli")
        self.assertTrue(self.runtime("opencode")["acpxAvailable"])
        self.assertIsNone(self.runtime("opencode")["recommendedTransport"])
        self.assertEqual(self.run_cli("opencode")["issue"], "missing_opencode")
        self.native.assert_called_once()

    def test_registry_distinguishes_bound_listener_and_receipt_only(self):
        class BoundListener(adapters.TargetAdapter):
            name = "opencode"
            requires_binding = True

            def baseline(self, session):
                return {"session": session}

        target = "opencode:ses_original"
        args = {"from": "cli:test", "to": target, "prompt": "check"}
        fixture = InMemoryOpenCode()
        fixture.init_session(self.home, "ses_original")
        with mock.patch.dict(adapters.REGISTRY._targets, opencode=BoundListener()):
            host = self.mcp("synapse_agents")["hostCapabilities"]["opencode"]
            self.assertTrue(host["supportsPrepareWatch"])
            self.assertTrue(host["requiresBinding"])
            self.assertEqual(_mcp_call("synapse_prepare", args)["data"]["error"], "binding_not_found")
            fixture.bind()
            self.assertEqual(self.mcp("synapse_prepare", **args)["status"], "prepared")
            for mode, error in (("cli", "cli_session_binding_unsupported"), ("notify", "notify_only")):
                config.set_wake_mode("opencode", mode)
                self.assertEqual(self.mcp("synapse_agents")["hostCapabilities"]["opencode"]["prepareBlockedReason"], error)
                self.assertEqual(_mcp_call("synapse_prepare", args)["data"]["error"], error)
            config.set_wake_mode("opencode", "auto")
            fixture.revoke()
            self.assertEqual(_mcp_call("synapse_prepare", args)["data"]["error"], "binding_revoked")
        self.assertEqual(fixture.posts, [])
