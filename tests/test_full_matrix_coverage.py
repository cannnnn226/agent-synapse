"""全量 CLI / MCP / Agent / 终端宿主参数化覆盖与防遗漏自动门禁测试（隔离 HOME，零焦点打扰）。"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Optional
from unittest import mock

from synapse import (
    acp_client,
    adapters,
    bound_session,
    bus,
    cli,
    config as cfg_mod,
    mcp_server,
    protocol,
    receipt as receipt_mod,
    terminal_bg,
)
from tests._dispatch_fixture import mark_fixture_dispatched
from tests.test_r16_mcp_guidance_and_no_skill_e2e import REPO_ROOT, _ProductionMcpClient

EXPECTED_AGENTS = {"agy", "claude", "codex", "cursor", "gemini", "opencode", "windsurf", "zcode"}
EXPECTED_AUTH_ADAPTERS = {"agy", "claude", "codex", "zcode"}
EXPECTED_TUI_AGENTS = {"claude", "codex", "gemini", "opencode"}
EXPECTED_TERMINAL_HOSTS = ("WezTerm", "iTerm2", "Terminal", "Ghostty", "Wave", "Warp")
EXPECTED_MCP_TOOLS = {
    "synapse_agents",
    "synapse_config",
    "synapse_run",
    "synapse_send",
    "synapse_reply",
    "synapse_conversations",
    "synapse_prepare",
    "synapse_confirm",
    "synapse_status",
    "synapse_result",
    "synapse_list",
    "synapse_cancel",
    "synapse_wake_retry",
    "synapse_bind_session",
    "synapse_unbind_session",
    "synapse_bound_sessions",
    "synapse_bound_recheck",
}
EXPECTED_CLI_SUBCOMMANDS = {
    "run", "send", "reply", "conversations", "prepare", "confirm", "status", "group-status", "result",
    "wake-retry", "cancel", "archive", "unarchive", "list", "agents",
    "config", "show", "set", "set-wake", "set-app", "set-terminal", "set-lang", "set-acp", "disable", "enable", "reset",
    "setup", "integrate", "prune", "agy-sidecar",
    "bind-session", "unbind-session", "bound-sessions", "bound-recheck",
    "retract-residue", "audit-receipts",
}

AGENT_ENV_KEYS = {
    "codex": "CODEX_THREAD_ID",
    "agy": "ANTIGRAVITY_CONVERSATION_ID",
    "zcode": "ZCODE_SESSION_ID",
    "claude": "CLAUDE_SESSION_ID",
    "opencode": "OPENCODE_SESSION_ID",
    "gemini": "GEMINI_SESSION_ID",
    "cursor": "CURSOR_SESSION_ID",
    "windsurf": "WINDSURF_SESSION_ID",
}


def _sample_session(agent: str) -> str:
    if agent == "codex":
        return "019f0001-0000-7000-8000-000000000d53"
    if agent == "opencode":
        return "ses_matrix001"
    return f"sess-{agent}-matrix"


def _agy_user_row(step: int, text: str) -> dict[str, Any]:
    return {
        "step_index": step,
        "source": "USER_EXPLICIT",
        "type": "USER_INPUT",
        "status": "DONE",
        "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>",
    }


def _agy_planner_row(step: int, text: str) -> dict[str, Any]:
    return {
        "step_index": step,
        "source": "MODEL",
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "content": text,
    }


def _mcp_call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    resp = mcp_server.handle_rpc_message(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
    )
    assert resp is not None
    res = resp["result"]
    txt = res["content"][0]["text"]
    return {"isError": bool(res.get("isError")), "data": json.loads(txt)}


class TestFullMatrixCoverage(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="synapse-matrix-")
        self.root = Path(self.tmp.name)
        self.synapse_home = self.root / "synapse"
        self.agy_brain = self.root / "agy-brain"
        self.codex_home = self.root / "codex-home"
        self.claude_projects = self.root / "claude-projects"
        self.zcode_db = self.root / "zcode" / "db.sqlite"
        for d in (self.synapse_home, self.agy_brain, self.codex_home, self.claude_projects, self.zcode_db.parent):
            d.mkdir(parents=True, exist_ok=True)
        os.chmod(self.synapse_home, 0o700)
        self._init_zcode_db()

        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.root),
                "SYNAPSE_HOME": str(self.synapse_home),
                "AGY_BRAIN_DIR": str(self.agy_brain),
                "CODEX_HOME": str(self.codex_home),
                "CLAUDE_PROJECTS_DIR": str(self.claude_projects),
                "ZCODE_DB_PATH": str(self.zcode_db),
                "SYNAPSE_DISABLE_LAUNCHCTL": "1",
                "SYNAPSE_RECEIPT_TIMEOUT": "0.1",
            },
            clear=False,
        )
        self.env_patch.start()

    def tearDown(self) -> None:
        self.env_patch.stop()
        self.tmp.cleanup()

    def _init_zcode_db(self) -> None:
        conn = sqlite3.connect(self.zcode_db)
        conn.executescript(
            """
            create table if not exists session (id text primary key, title text, time_deleted integer, parent_id text, time_archived integer);
            create table if not exists message (id text primary key, session_id text, sequence integer, data text);
            create table if not exists part (id text primary key, session_id text, message_id text, sequence integer, data text);
            """
        )
        conn.execute("insert or replace into session values (?, ?, null, null, null)", ("sess-zcode-matrix", "ZCode Matrix"))
        conn.execute("insert or replace into session values (?, ?, null, null, null)", ("sess-zcode-other", "ZCode Other"))
        conn.commit()
        conn.close()

    def _seed_auth_sessions(self) -> None:
        # AGY（严格使用真实 transcript_full.jsonl 字段结构）
        for sess in ("sess-agy-matrix", "sess-agy-other"):
            agy_log = self.agy_brain / sess / ".system_generated/logs/transcript_full.jsonl"
            agy_log.parent.mkdir(parents=True, exist_ok=True)
            agy_log.write_text(json.dumps(_agy_user_row(1, "init"), ensure_ascii=False) + "\n", encoding="utf-8")
        # Codex
        for cx_id in (_sample_session("codex"), "019f0001-0000-7000-8000-000000000d54"):
            rollout = self.codex_home / "sessions" / f"rollout-{cx_id}.jsonl"
            rollout.parent.mkdir(parents=True, exist_ok=True)
            rollout.write_text(json.dumps({"type": "session_meta", "payload": {"id": cx_id}}) + "\n", encoding="utf-8")
            db = sqlite3.connect(self.codex_home / "state_5.sqlite")
            db.execute("create table if not exists threads (id text primary key, rollout_path text)")
            db.execute("insert or replace into threads values (?, ?)", (cx_id, str(rollout)))
            db.commit()
            db.close()
        # Claude
        for cl_sess in ("sess-claude-matrix", "sess-claude-other"):
            cl_log = self.claude_projects / "proj-m" / f"{cl_sess}.jsonl"
            cl_log.parent.mkdir(parents=True, exist_ok=True)
            cl_log.write_text(
                json.dumps({"type": "user", "sessionId": cl_sess, "message": {"role": "user", "content": "init"}}) + "\n",
                encoding="utf-8",
            )

    def _append_auth_message(self, agent: str, sess: str, seq: int, text: str) -> None:
        if agent == "agy":
            p = self.agy_brain / sess / ".system_generated/logs/transcript_full.jsonl"
            with p.open("a", encoding="utf-8") as f:
                f.write(json.dumps(_agy_user_row(seq, text), ensure_ascii=False) + "\n")
        elif agent == "codex":
            p = self.codex_home / "sessions" / f"rollout-{sess}.jsonl"
            with p.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}}) + "\n")
        elif agent == "claude":
            p = self.claude_projects / "proj-m" / f"{sess}.jsonl"
            with p.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"type": "user", "sessionId": sess, "message": {"role": "user", "content": text}}) + "\n")
        elif agent == "zcode":
            conn = sqlite3.connect(self.zcode_db)
            mid = f"m-{sess}-{seq}"
            pid = f"p-{sess}-{seq}"
            conn.execute(
                "insert into message values (?, ?, ?, ?)",
                (mid, sess, seq, json.dumps({"role": "user", "semantics": {"origin": "real_user", "uiVisibility": "visible"}, "metadata": {"conversationInputIntent": {"text": text, "dispatch": {"state": "drained"}, "attachments": []}}})),
            )
            conn.execute("insert into part values (?, ?, ?, 1, ?)", (pid, sess, mid, json.dumps({"type": "text", "text": text, "semantics": {"uiVisibility": "visible"}})))
            conn.commit()
            conn.close()

    # ------------------------------------------------------------------
    # 1. 自动发现遗漏门禁：新增 Agent / CLI / MCP 工具 / 终端宿主未补覆盖时直接报错
    # ------------------------------------------------------------------
    def test_dynamic_inventory_has_zero_unregistered_agents_tools_or_hosts(self) -> None:
        actual_agents = set(cfg_mod.BUILTIN_AGENT_WAKE_MODES.keys())
        self.assertEqual(actual_agents, EXPECTED_AGENTS, f"未纳入矩阵的内置 Agent: {actual_agents ^ EXPECTED_AGENTS}")

        actual_adapters = adapters.REGISTRY.names()
        expected_watchers = EXPECTED_AUTH_ADAPTERS | {"opencode"}
        self.assertEqual(actual_adapters, expected_watchers, f"未纳入矩阵的适配器: {actual_adapters ^ expected_watchers}")

        actual_tui = set(cfg_mod.BUILTIN_AGENT_TERMINALS.keys())
        self.assertEqual(actual_tui, EXPECTED_TUI_AGENTS, f"未纳入矩阵的 TUI Agent: {actual_tui ^ EXPECTED_TUI_AGENTS}")

        actual_tools = {t["name"] for t in mcp_server.tool_definitions()}
        self.assertEqual(actual_tools, EXPECTED_MCP_TOOLS, f"未纳入矩阵的 MCP 工具: {actual_tools ^ EXPECTED_MCP_TOOLS}")

        cli_src = (Path(__file__).resolve().parent.parent / "synapse" / "cli.py").read_text(encoding="utf-8")
        actual_subs = set(re.findall(r'sub\.add_parser\("([^"]+)"', cli_src))
        self.assertEqual(actual_subs, EXPECTED_CLI_SUBCOMMANDS, f"未纳入矩阵的 CLI 子命令: {actual_subs ^ EXPECTED_CLI_SUBCOMMANDS}")

        drivers = {terminal_bg.normalize_terminal_driver(h) for h in EXPECTED_TERMINAL_HOSTS}
        self.assertEqual(drivers, {"wezterm", "iterm2", "terminal", "ghostty", "wave", "warp"})

    def test_prepare_capabilities_for_all_56_directions_in_cli_and_mcp(self) -> None:
        self._seed_auth_sessions()
        with mock.patch.object(cli.runtime_info, "inspect_runtime_health", return_value={}), \
             mock.patch.object(acp_client, "which_agent", return_value=None):
            inventory = cli.main(["agents"])
            rpc = _mcp_call("synapse_agents", {})
        self.assertFalse(rpc["isError"])
        for field in ("hostCapabilities", "adapters", "terminalDrivers", "protocolRuntimes"):
            self.assertEqual(inventory[field], rpc["data"][field])
        hosts = inventory["hostCapabilities"]
        self.assertEqual(set(hosts), EXPECTED_AGENTS)
        self.assertEqual(set(inventory["protocolRuntimes"]["agents"]), EXPECTED_AGENTS)
        self.assertEqual({a["agent"] for a in inventory["adapters"]}, adapters.REGISTRY.names())
        self.assertEqual({a for a, h in hosts.items() if h["receiptBackend"]}, EXPECTED_AUTH_ADAPTERS | {"opencode"})
        self.assertEqual({a for a, h in hosts.items() if h["requiresBinding"]}, {"opencode"})
        self.assertEqual({a for a, h in hosts.items() if h["supportsTerminalPane"]}, EXPECTED_TUI_AGENTS - {"opencode"})

        prepared = 0
        denied = 0
        for source in sorted(EXPECTED_AGENTS):
            self.assertTrue(hosts[source]["supportsPrepareCaller"])
            caller = f"{source}:{_sample_session(source)}"
            for target in sorted(EXPECTED_AGENTS - {source}):
                endpoint = f"{target}:{_sample_session(target)}"
                with self.subTest(pair=f"{source}->{target}"), mock.patch("sys.stdin", io.StringIO("check")):
                    self.assertEqual(hosts[target]["supportsPrepareWatch"], target in adapters.REGISTRY.names())
                    args = ["prepare", "--from", caller, "--to", endpoint]
                    res = _mcp_call("synapse_prepare", {"from": caller, "to": endpoint, "prompt": "check"})
                    if target in EXPECTED_AUTH_ADAPTERS:
                        self.assertFalse(hosts[target]["prepareBlockedReason"])
                        self.assertFalse(res["isError"], res)
                        for data in (cli.main(args), res["data"]):
                            self.assertEqual((data["from"], data["to"], data["status"]), (caller, endpoint, "prepared"))
                            self.assertFalse(data.get("receiptVerified"))
                        prepared += 1
                    else:
                        expected = "prepare_watch_unsupported"
                        if target == "opencode" and hosts[target]["supportsPrepareWatch"]:
                            expected = "binding_not_found"
                        else:
                            self.assertEqual(hosts[target]["prepareBlockedReason"], expected)
                        with self.assertRaisesRegex(ValueError, f"^{expected}$"):
                            cli.main(args)
                        self.assertEqual(res, {"isError": True, "data": {"error": expected}})
                        denied += 1
        self.assertEqual((prepared, denied), (28, 28))
        self.assertEqual(len(list((self.synapse_home / "dispatches").glob("*/task.json"))), prepared * 2)

    def test_prepare_distinguishes_unknown_malformed_disabled_and_protocol_only(self) -> None:
        cfg_mod.set_acp_command("custom", ["missing-server"])
        cfg_mod.set_agent_disabled("windsurf", True)
        for target, error in (
            ("other:session", "invalid_endpoint"), ("gemini", "invalid_endpoint"), ("cursor:bad/path", "invalid_endpoint"),
            ("windsurf:session", "route_policy_blocked:agent_disabled"), ("custom:session", "prepare_watch_unsupported"),
        ):
            with self.subTest(target=target), mock.patch("sys.stdin", io.StringIO("check")):
                with self.assertRaisesRegex(ValueError, f"^{error}$"):
                    cli.main(["prepare", "--from", "cursor:caller", "--to", target, "--new-conversation"])
                res = _mcp_call("synapse_prepare", {"from": "cursor:caller", "to": target,
                                                     "prompt": "check", "newConversation": True})
                self.assertEqual(res, {"isError": True, "data": {"error": error}})
        self.assertFalse((self.synapse_home / "dispatches").exists())
        self.assertFalse((self.synapse_home / "conversations").exists())

    def test_agents_and_prepare_from_cli_and_mcp_stdio(self) -> None:
        self._seed_auth_sessions()
        cfg_mod.set_agent_disabled("windsurf", True)
        env = {k: os.environ[k] for k in ("HOME", "SYNAPSE_HOME", "AGY_BRAIN_DIR", "SYNAPSE_DISABLE_LAUNCHCTL")}
        env.update(PYTHONPATH=str(REPO_ROOT), SYNAPSE_DISABLE_AUTO_RECOVERY="1", SYNAPSE_ISOLATED_HOME_ONLY="1",
                   SYNAPSE_NOTIFICATION_SINK=str(self.root / "notifications"), SYNAPSE_GUI_BIN="/usr/bin/false")

        def invoke(*args):
            return subprocess.run([sys.executable, "-B", "-m", "synapse.cli", *args], input="check",
                                  text=True, capture_output=True, env=env, cwd=self.root, timeout=15)

        client = _ProductionMcpClient(env, cwd=self.root)
        try:
            inventory = json.loads(invoke("agents").stdout)
            mcp = client.call_tool("synapse_agents", {})["data"]
            self.assertEqual(inventory["hostCapabilities"], mcp["hostCapabilities"])
            self.assertEqual(inventory["terminalDrivers"], mcp["terminalDrivers"])
            for target, error in (("agy:sess-agy-matrix", ""), ("gemini:session", "prepare_watch_unsupported"),
                                  ("windsurf:session", "route_policy_blocked:agent_disabled"), ("cursor:", "invalid_endpoint")):
                out = invoke("prepare", "--from", "cursor:caller", "--to", target)
                rpc = client.call_tool("synapse_prepare", {"from": "cursor:caller", "to": target, "prompt": "check"})
                if error:
                    self.assertEqual(out.returncode, 1)
                    self.assertEqual(json.loads(out.stderr)["error"], error)
                    self.assertEqual(rpc, {"isError": True, "data": {"error": error}})
                else:
                    self.assertEqual(out.returncode, 0, out.stderr)
                    self.assertEqual(json.loads(out.stdout)["status"], "prepared")
                    self.assertEqual(rpc["data"]["status"], "prepared")
        finally:
            self.assertEqual(client.close(), (0, ""))
        self.assertFalse((self.root / "notifications").exists())

    def test_terminal_capabilities_follow_driver_and_binding_without_opening_panes(self) -> None:
        cfg_mod.set_agent_profile("claude", mode="tui", terminal_name="Wave")
        cfg_mod.set_agent_profile("opencode", mode="tui", terminal_name="Wave")
        with mock.patch.object(cli.runtime_info, "inspect_runtime_health", return_value={}), \
             mock.patch.object(terminal_bg, "_find_wezterm_bin", return_value=None), \
             mock.patch.object(terminal_bg, "_run_cmd") as command:
            inventory = cli.main(["agents"])
            drivers = inventory["terminalDrivers"]
            self.assertEqual(drivers, _mcp_call("synapse_agents", {})["data"]["terminalDrivers"])
            self.assertEqual(set(drivers), {terminal_bg.normalize_terminal_driver(h) for h in EXPECTED_TERMINAL_HOSTS})
            self.assertEqual({d for d, h in drivers.items() if h["supportsBackgroundSend"]}, {"wezterm", "iterm2", "terminal"})
            self.assertEqual(drivers["wezterm"]["blockedReason"], "terminal_bg_unavailable")
            for d in ("ghostty", "wave", "warp"):
                result = terminal_bg.background_send_terminal(d, {"callerWindow": "fixture"}, "check")
                self.assertFalse(result["ok"])
                self.assertEqual(drivers[d]["blockedReason"], result["detail"])
            hosts = inventory["hostCapabilities"]
            self.assertEqual(hosts["claude"]["terminalDriver"], "wave")
            self.assertFalse(hosts["claude"]["verifiedDeliveryBlockedReason"])
            self.assertEqual(hosts["claude"]["terminalPaneBlockedReason"], "terminal_bg_unsupported_host")
            self.assertEqual(hosts["claude"]["terminalSessionRoute"], "tui_claude_peer")
            self.assertTrue(hosts["claude"]["terminalSessionRequiresVerification"])
            self.assertFalse(hosts["claude"]["terminalVisibilityVerified"])
            self.assertEqual(hosts["opencode"]["terminalSessionRoute"], "bound_original_session")
            self.assertEqual(hosts, _mcp_call("synapse_agents", {})["data"]["hostCapabilities"])
            self.assertIsNone(hosts["opencode"]["terminalDriver"])
            self.assertEqual(hosts["opencode"]["receiptBackend"], "opencode_http")
            command.assert_not_called()

    # ------------------------------------------------------------------
    # 2. 全量 8 家 Agent 显式 caller 全链路闭环（prepare -> confirm -> status -> watch -> result）+ 异源拒读 + 目标监听门禁
    # ------------------------------------------------------------------
    def test_all_8_agents_explicit_caller_lifecycle_and_ownership_protection(self) -> None:
        self._seed_auth_sessions()
        all_agents = sorted(cfg_mod.BUILTIN_AGENT_WAKE_MODES.keys())
        agy_log = self.agy_brain / "sess-agy-matrix" / ".system_generated/logs/transcript_full.jsonl"
        step_cursor = 10

        # 2a) 环境变量自动识别发起方覆盖全部 8 家
        for agent in all_agents:
            sess = _sample_session(agent)
            with mock.patch.dict(os.environ, {AGENT_ENV_KEYS[agent]: sess}, clear=False):
                detected = protocol.detect_caller_endpoint({agent})
                self.assertEqual(detected, (agent, sess), f"detect_caller_endpoint failed for {agent}")

        # 2b) 发起角色、原会话投递与监听是独立能力。合法但不能监听的目标保留专用错误。
        for non_listener in sorted(EXPECTED_AGENTS - adapters.REGISTRY.names()):
            with self.assertRaisesRegex(ValueError, "^prepare_watch_unsupported$"):
                bus.prepare("codex:019f0001-0000-7000-8000-000000000d53", f"{non_listener}:{_sample_session(non_listener)}", "bad target")

        # 2c) 全量 8 家作为显式 --from / from 发起方，完整跑通 prepare -> confirm -> status -> watch -> result（CLI + MCP）与异源拒读
        for agent in all_agents:
            sess = _sample_session(agent)
            caller_spec = f"{agent}:{sess}"
            foreign_spec = "cursor:foreign-session-999" if agent != "cursor" else "windsurf:foreign-session-999"
            prompt = f"e2e caller {agent}"

            with mock.patch("sys.stdin", io.StringIO(prompt)):
                prep = cli.main(["prepare", "--from", caller_spec, "--to", "agy:sess-agy-matrix", "--wake-mode", "notify"])
            task_key = prep["task"]
            self.assertEqual(prep["from"], caller_spec)

            # 写入真实 AGY 锚点与最终回复
            anchor = step_cursor
            reply_step = step_cursor + 1
            step_cursor += 10
            with agy_log.open("a", encoding="utf-8") as f:
                f.write(json.dumps(_agy_user_row(anchor, prep["marker"] + prompt), ensure_ascii=False) + "\n")
                f.write(json.dumps(_agy_planner_row(reply_step, f"DONE_FOR_{agent}"), ensure_ascii=False) + "\n")
            mark_fixture_dispatched(prep, prompt)

            # 异源 caller 调 confirm 必须被拒
            r_bad_conf = _mcp_call("synapse_confirm", {"task": task_key, "from": foreign_spec, "noLaunch": True})
            self.assertTrue(r_bad_conf["isError"], f"foreign confirm should fail for {agent}")
            self.assertEqual(r_bad_conf["data"]["error"], "wrong_owner")

            # 本源 caller 调 confirm（CLI 与 MCP 同主正向均须成功）
            conf_cli = cli.main(["confirm", task_key, "--from", caller_spec, "--no-launch"])
            self.assertEqual(conf_cli["status"], "watching")
            conf_mcp = _mcp_call("synapse_confirm", {"task": task_key, "from": caller_spec, "noLaunch": True})
            self.assertFalse(conf_mcp["isError"], f"same-owner MCP confirm failed for {agent}: {conf_mcp}")
            self.assertEqual(conf_mcp["data"]["status"], "watching")

            st = cli.main(["status", task_key])
            self.assertEqual(st["status"], "watching")

            with mock.patch.object(protocol, "SETTLE", {"stop": 0.02, "error": 0.02, "interrupted": 0.02}), \
                 mock.patch.object(adapters, "send_macos_notification", return_value=True):
                bus.watch(task_key)

            # 异源 caller 调 result 必须被拒
            with self.assertRaisesRegex(PermissionError, "wrong_owner"):
                bus.result_of(task_key, caller_spec=foreign_spec)

            # 本源 caller 调 CLI result 与 MCP synapse_result 均成功读回精确回复
            res_cli = cli.main(["result", task_key, "--from", caller_spec])
            self.assertEqual(res_cli["text"], f"DONE_FOR_{agent}")
            res_mcp = _mcp_call("synapse_result", {"task": task_key, "from": caller_spec})
            self.assertFalse(res_mcp["isError"], f"MCP result failed for {agent}: {res_mcp}")
            self.assertEqual(res_mcp["data"]["text"], f"DONE_FOR_{agent}")

    # ------------------------------------------------------------------
    # 3. Gemini CLI 防新开会话冒充 + 全部 Agent CLI/配置声明一致性核验
    # ------------------------------------------------------------------
    def test_cli_wake_session_binding_and_config_routing_parity(self) -> None:
        self._seed_auth_sessions()
        # 仅 codex / agy / claude 具备可校验原会话 CLI 回传能力
        self.assertEqual(cfg_mod.CLI_CAPABLE_AGENTS, {"codex", "agy", "claude"})

        # 1) Gemini 与 OpenCode 可为新任务配置 CLI。以下目标均不能用 CLI 唤醒原会话，必须拒发且零子进程。
        for non_cli in ("gemini", "cursor", "opencode", "windsurf", "zcode"):
            if non_cli not in {"gemini", "opencode"}:
                with self.assertRaisesRegex(ValueError, "cli_unsupported_for_agent"):
                    cfg_mod.set_wake_mode(non_cli, "cli")
            with mock.patch.object(adapters, "_run") as mock_run:
                res = bus.send_message(f"{non_cli}:{_sample_session(non_cli)}", "must not spawn", mode="cli")
            self.assertEqual(mock_run.call_count, 0, f"{non_cli} mode=cli unexpectedly spawned subprocess")
            self.assertEqual(res["status"], "not_queued")
            self.assertFalse(res.get("receiptVerified"))
            if non_cli in {"gemini", "opencode"}:
                self.assertEqual(res["issue"], "cli_session_binding_unsupported")
                self.assertFalse(res["autoResendAllowed"])
            else:
                self.assertEqual(res["issue"], "cli_unsupported_for_caller")

        # 2) 支持原会话 CLI 绑定的 3 家（codex / agy / claude）：缺二进制退避可重试；不同会话产生不同的显式会话参数
        for cli_agent, missing_issue in (("codex", "missing_codex"), ("agy", "missing_agy"), ("claude", "missing_claude")):
            sess = _sample_session(cli_agent)
            with mock.patch("shutil.which", return_value=None), mock.patch.object(Path, "is_file", return_value=False):
                r_miss = bus.send_message(f"{cli_agent}:{sess}", "cli check", mode="cli")
            self.assertEqual(r_miss["status"], "not_queued")
            self.assertEqual(r_miss["issue"], missing_issue)
            self.assertTrue(r_miss["autoResendAllowed"])

        # 验证两个不同会话参数严格区分（不丢 session）
        seen_cmds: list[list[str]] = []

        def fake_cli_run(cmd: list[str], timeout: int = 30):
            seen_cmds.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with mock.patch("shutil.which", return_value="/usr/bin/fake-cli"), \
             mock.patch.object(Path, "is_file", return_value=True), \
             mock.patch.object(adapters, "_run", side_effect=fake_cli_run):
            bus.send_message("agy:sess-agy-matrix", "msg-1", mode="cli")
            bus.send_message("agy:sess-agy-other", "msg-2", mode="cli")
            bus.send_message("claude:sess-claude-matrix", "msg-3", mode="cli")
            bus.send_message("claude:sess-claude-other", "msg-4", mode="cli")

        self.assertIn("sess-agy-matrix", seen_cmds[0])
        self.assertIn("sess-agy-other", seen_cmds[1])
        self.assertNotEqual(seen_cmds[0], seen_cmds[1])
        self.assertIn("sess-claude-matrix", seen_cmds[2])
        self.assertIn("sess-claude-other", seen_cmds[3])
        self.assertNotEqual(seen_cmds[2], seen_cmds[3])

    # ------------------------------------------------------------------
    # 4. 全量 6 终端宿主 × 全量 4 TUI Agent：走真实 background_send_terminal 驱动逻辑（不整体替换）
    # ------------------------------------------------------------------
    def test_all_6_terminal_hosts_x_all_tui_agents_success_deferral_and_no_flash(self) -> None:
        self._seed_auth_sessions()
        # 动态校验终端驱动映射与预期 6 宿主集合一致
        for host in EXPECTED_TERMINAL_HOSTS:
            self.assertIn(
                terminal_bg.normalize_terminal_driver(host),
                {"wezterm", "iterm2", "terminal", "ghostty", "wave", "warp"},
            )

        for host in EXPECTED_TERMINAL_HOSTS:
            driver = terminal_bg.normalize_terminal_driver(host)
            for agent in sorted(EXPECTED_TUI_AGENTS):
                sess = _sample_session(agent)
                to_spec = f"{agent}:{sess}"

                if driver == "ghostty":
                    # 生产 _send_ghostty 因缺少屏幕缓冲与草稿核验而明确拒发，绝不伪造成功
                    with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
                         mock.patch.object(adapters, "_run") as mock_gui, \
                         mock.patch.object(adapters, "send_macos_notification", return_value=True):
                        r_gh = cli.main(["send", "--to", to_spec, "--mode", "tui", "--app", host, "--window", "Win-1", "--no-flash", "--text", "tui ghostty"])
                    self.assertEqual(mock_gui.call_count, 0)
                    self.assertFalse(r_gh.get("receiptVerified"))
                    if agent == "opencode":
                        self.assertEqual(r_gh["receiptDetail"], "binding_not_found")
                    else:
                        self.assertEqual(r_gh["detail"], "terminal_state_unverifiable")
                        self.assertEqual(r_gh["status"], "deferred_window_mismatch")
                elif driver in ("wave", "warp"):
                    # Wave / Warp 无可验证原生后台通道 -> 拒绝回落前台输入，零 GUI 调用
                    with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
                         mock.patch.object(adapters, "_run") as mock_gui, \
                         mock.patch.object(adapters, "send_macos_notification", return_value=True):
                        r_unsup = cli.main(["send", "--to", to_spec, "--mode", "tui", "--app", host, "--window", "Win-1", "--no-flash", "--text", "tui wave"])
                    self.assertEqual(mock_gui.call_count, 0)
                    self.assertFalse(r_unsup.get("receiptVerified"))
                    if agent != "opencode":
                        self.assertEqual(r_unsup["detail"], "terminal_bg_unsupported_host")
                else:
                    # WezTerm / iTerm2 / Terminal：走真实 background_send_terminal（仅在 OS 命令边界 mock _run_cmd）
                    # 4a) 缺可用后端时安全退避且零前台 GUI 调用
                    with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
                         mock.patch.object(adapters, "_run") as mock_gui, \
                         mock.patch.object(terminal_bg, "_run_cmd", return_value=subprocess.CompletedProcess([], 1, b"", b"")), \
                         mock.patch.object(adapters, "send_macos_notification", return_value=True):
                        r_unavail = cli.main(["send", "--to", to_spec, "--mode", "tui", "--app", host, "--window", "Win-1", "--no-flash", "--text", "tui unavail"])
                    self.assertEqual(mock_gui.call_count, 0)
                    self.assertFalse(r_unavail.get("receiptVerified"))
                    if agent != "opencode":
                        self.assertIn(r_unavail["status"], {"deferred_no_flash", "deferred_window_mismatch"})

                    # 4b) 草稿非空安全退避（可重试，零切窗）
                    with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
                         mock.patch.object(adapters, "_run") as mock_gui, \
                         mock.patch.object(terminal_bg, "background_send_terminal", return_value={"ok": False, "safetyBlock": True, "detail": "terminal_draft_not_empty"}), \
                         mock.patch.object(adapters, "send_macos_notification", return_value=True):
                        r_draft = _mcp_call("synapse_send", {"to": to_spec, "mode": "tui", "app": host, "window": "Win-1", "noFlash": True, "text": "tui draft"})
                    self.assertEqual(mock_gui.call_count, 0)
                    self.assertFalse(r_draft["isError"])
                    if agent != "opencode":
                        self.assertEqual(r_draft["data"]["status"], "deferred_draft")
                        self.assertTrue(r_draft["data"]["autoResendAllowed"])

                    # 4c) 未知发送后异常（禁止自动重发，零切窗）
                    with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
                         mock.patch.object(adapters, "_run") as mock_gui, \
                         mock.patch.object(terminal_bg, "background_send_terminal", return_value={"ok": False, "safetyBlock": True, "detail": "send_transport_uncertain"}), \
                         mock.patch.object(adapters, "send_macos_notification", return_value=True):
                        r_unk = cli.main(["send", "--to", to_spec, "--mode", "tui", "--app", host, "--window", "Win-1", "--no-flash", "--text", "tui unk"])
                    self.assertEqual(mock_gui.call_count, 0)
                    if agent != "opencode":
                        self.assertEqual(r_unk["deliveryState"], "submitted_unconfirmed")
                        self.assertFalse(r_unk["autoResendAllowed"])

    # ------------------------------------------------------------------
    # 5. 全量 4 家权威适配器（使用真实 AGY 格式）：精确命中 + 尾随空白/Tab/错会话/重复拒签 + 假结构负对照
    # ------------------------------------------------------------------
    def test_all_4_authoritative_adapters_real_format_receipt_and_negative_controls(self) -> None:
        self._seed_auth_sessions()
        other_sessions = {
            "agy": "sess-agy-other",
            "codex": "019f0001-0000-7000-8000-000000000d54",
            "claude": "sess-claude-other",
            "zcode": "sess-zcode-other",
        }
        for agent in sorted(EXPECTED_AUTH_ADAPTERS):
            sess = _sample_session(agent)
            other_sess = other_sessions[agent]
            base = receipt_mod.capture_session_baseline(agent, sess, adapters)
            self.assertTrue(base.get("available"), f"Baseline unavailable for {agent}: {base}")
            msg = f"EXACT_{agent}_BODY"

            # 负对照 1：AGY 写入旧假字段结构 {"step": 2, "type": "user_input", "text": msg} 必须零命中
            if agent == "agy":
                p = self.agy_brain / sess / ".system_generated/logs/transcript_full.jsonl"
                with p.open("a", encoding="utf-8") as f:
                    f.write(json.dumps({"step": 2, "type": "user_input", "text": msg}) + "\n")
                self.assertEqual(receipt_mod.find_authoritative_matches(agent, sess, base, msg, adapters)["anchors"], [])

            # 负对照 2：尾随空格、尾随 Tab、写入错会话均须零命中
            self._append_auth_message(agent, sess, 3, msg + " ")
            self._append_auth_message(agent, sess, 4, msg + "\t")
            self._append_auth_message(agent, other_sess, 5, msg)
            scan_neg = receipt_mod.find_authoritative_matches(agent, sess, base, msg, adapters)
            self.assertTrue(scan_neg["available"])
            self.assertEqual(scan_neg["anchors"], [], f"{agent} falsely matched whitespace/wrong-session variant")

            # 正向验证：写入真实精确正文必须唯一命中 1 条，verify_session_receipt 返回 receiptVerified=True
            self._append_auth_message(agent, sess, 6, msg)
            scan_pos = receipt_mod.find_authoritative_matches(agent, sess, base, msg, adapters)
            self.assertEqual(len(scan_pos["anchors"]), 1, f"{agent} failed to match exact body")
            ver_ok = receipt_mod.verify_session_receipt(agent, sess, base, msg, adapters, claim_id=f"c-{agent}-ok", timeout=0)
            self.assertTrue(ver_ok["receiptVerified"], f"{agent} exact receipt not verified: {ver_ok}")

            # 负对照 3：同一基线下同时存在 2 条未认领的相同正文 -> 歧义拒签（防重复/歧义）
            dup_msg = f"DUP_{agent}_BODY"
            base_dup = receipt_mod.capture_session_baseline(agent, sess, adapters)
            self._append_auth_message(agent, sess, 7, dup_msg)
            self._append_auth_message(agent, sess, 8, dup_msg)
            ver_dup = receipt_mod.verify_session_receipt(agent, sess, base_dup, dup_msg, adapters, claim_id=f"c-{agent}-dup", timeout=0)
            self.assertFalse(ver_dup["receiptVerified"], f"{agent} should reject ambiguous duplicate receipt: {ver_dup}")

    # ------------------------------------------------------------------
    # 6. 全量 29 个 CLI 子命令与全量 15 个 MCP 工具实际执行覆盖（非仅名称核对）
    # ------------------------------------------------------------------
    def test_execute_all_29_cli_subcommands_and_all_15_mcp_tools(self) -> None:
        self._seed_auth_sessions()
        executed_cli: set[str] = set()
        executed_mcp: set[str] = set()

        def run_cli(argv: list[str]) -> Any:
            executed_cli.add(argv[0])
            if argv[0] == "config" and len(argv) > 1:
                executed_cli.add(argv[1])
            return cli.main(argv)

        def run_mcp(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            executed_mcp.add(name)
            return _mcp_call(name, arguments)

        # CLI & MCP: agents / config 子命令族
        self.assertIn("adapters", run_cli(["agents"]))
        self.assertFalse(run_mcp("synapse_agents", {})["isError"])

        self.assertIn("agentWakeModes", run_cli(["config", "show"]))
        self.assertFalse(run_cli(["config", "agy-sidecar", "status"])["selected"])
        self.assertEqual(run_cli(["config", "set", "--agent", "cursor", "--mode", "notify"])["agentWakeModes"]["cursor"], "notify")
        self.assertEqual(run_cli(["config", "set-wake", "--agent", "windsurf", "--mode", "notify"])["agentWakeModes"]["windsurf"], "notify")
        self.assertEqual(run_cli(["config", "set-app", "--agent", "cursor", "--app", "Cursor"])["agentApps"]["cursor"], "Cursor")
        self.assertEqual(run_cli(["config", "set-terminal", "--agent", "gemini", "--terminal", "WezTerm"])["agentTerminals"]["gemini"], "WezTerm")
        self.assertEqual(run_cli(["config", "set-lang", "zh"])["language"], "zh")
        self.assertEqual(run_cli(["config", "set-acp", "--agent", "opencode", "--cmd", "opencode", "acp"])["acpCommands"]["opencode"], ["opencode", "acp"])
        self.assertIn("windsurf", run_cli(["config", "disable", "--agent", "windsurf"])["config"]["disabledAgents"])
        self.assertNotIn("windsurf", run_cli(["config", "enable", "--agent", "windsurf"])["config"]["disabledAgents"])
        self.assertEqual(run_cli(["config", "reset"])["language"], "auto")
        self.assertFalse(run_mcp("synapse_config", {"action": "set-terminal", "agent": "gemini", "terminal": "WezTerm"})["isError"])
        self.assertFalse(run_mcp("synapse_config", {"action": "disable", "agent": "windsurf"})["isError"])
        self.assertFalse(run_mcp("synapse_config", {"action": "enable", "agent": "windsurf"})["isError"])

        # CLI: setup / integrate / prune（隔离目录，不碰真实宿主配置）
        self.assertIn("configPath", run_cli(["setup", "--doctor"]))
        self.assertIn("hosts", run_cli(["integrate", "status", "--host", "opencode"]))
        self.assertIn("removedDispatches", run_cli(["prune", "--max-count", "50"]))

        # CLI & MCP: run（协议直连，mock execute_protocol_prompt）
        from types import SimpleNamespace
        fake_proto = SimpleNamespace(ok=True, text="PROTO_OK", transport="acp", session_id="s-proto", stop_reason="end_turn", returncode=0, error=None)
        with mock.patch.object(acp_client, "execute_protocol_prompt", return_value=fake_proto):
            r_run_cli = run_cli(["run", "--to", "opencode", "--prompt", "ping"])
            self.assertEqual(r_run_cli["text"], "PROTO_OK")
            r_run_mcp = run_mcp("synapse_run", {"to": "opencode", "prompt": "ping mcp"})
            self.assertFalse(r_run_mcp["isError"])

        # CLI & MCP: send / reply / conversations（先显式将 cursor 与 agy 切回 notify 以遵守用户配置硬边界）
        self.assertEqual(run_cli(["config", "set", "--agent", "cursor", "--mode", "notify"])["agentWakeModes"]["cursor"], "notify")
        self.assertEqual(run_cli(["config", "set", "--agent", "agy", "--mode", "notify"])["agentWakeModes"]["agy"], "notify")
        with mock.patch.object(adapters, "send_macos_notification", return_value=True):
            s_cli = run_cli(["send", "--from", "agy:sess-agy-matrix", "--to", "cursor:sess-cursor-matrix", "--mode", "notify", "--new-conversation", "--topic", "matrix-conv", "--text", "hi"])
            self.assertEqual(s_cli["status"], "notified")
            s_mcp = run_mcp("synapse_send", {"from": "agy:sess-agy-matrix", "to": "cursor:sess-cursor-matrix", "mode": "notify", "text": "hi mcp"})
            self.assertFalse(s_mcp["isError"])
            conv_id = s_cli["conversationId"]
            msg_id = s_cli["messageId"]
            r_rep_cli = run_cli(["reply", "--to-message", msg_id, "--from", "cursor:sess-cursor-matrix", "--mode", "notify", "--text", "follow up"])
            self.assertEqual(r_rep_cli["conversationId"], conv_id)
            r_rep_mcp = run_mcp("synapse_reply", {"messageId": r_rep_cli["messageId"], "from": "agy:sess-agy-matrix", "mode": "notify", "text": "follow up mcp"})
            self.assertFalse(r_rep_mcp["isError"])
            self.assertIn("conversations", run_cli(["conversations", "list"]))
            self.assertEqual(run_cli(["conversations", "show", conv_id])["conversationId"], conv_id)
            self.assertFalse(run_mcp("synapse_conversations", {"action": "list"})["isError"])
            self.assertFalse(run_mcp("synapse_conversations", {"action": "show", "conversationId": conv_id})["isError"])

        # CLI & MCP: prepare / confirm / status / group-status / result / list / archive / unarchive / cancel / wake-retry
        gid = "grp-all-29"
        with mock.patch("sys.stdin", io.StringIO("g1")):
            p1 = run_cli(["prepare", "--from", "cursor:sess-cursor-matrix", "--to", "agy:sess-agy-matrix", "--wake-mode", "notify", "--group", gid, "--group-size", "2"])
        p2_m = run_mcp("synapse_prepare", {"from": "cursor:sess-cursor-matrix", "to": "agy:sess-agy-matrix", "wakeMode": "notify", "group": gid, "groupSize": 2, "prompt": "g2"})
        self.assertFalse(p2_m["isError"])
        p2 = p2_m["data"]

        agy_log = self.agy_brain / "sess-agy-matrix" / ".system_generated/logs/transcript_full.jsonl"
        step_ref = [20]

        def _deliver_prepared(prep_obj: dict[str, Any], raw_body: str, reply_text: str) -> None:
            # 经 Synapse 真实 send_message 提交后写入回执与回复（满足显式配置下的 dispatchDelivery 证明要求）
            run_cli(["config", "set", "--agent", "agy", "--mode", "app"])
            def received(cmd, timeout=30):
                row = _agy_user_row(step_ref[0], cmd[cmd.index("--text") + 1])
                with agy_log.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
                result = {"ok": False, "detail": "submit_unconfirmed_skylight_cleared"}
                return subprocess.CompletedProcess(cmd, 1, stdout=json.dumps(result), stderr="")

            with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
                 mock.patch.object(adapters, "_run", side_effect=received), \
                 mock.patch.object(adapters, "_resolve_caller_session_title", return_value="MatrixAGY"):
                ds = bus.send_message("agy:sess-agy-matrix", prep_obj["marker"] + raw_body, caller_spec="cursor:sess-cursor-matrix")
                self.assertTrue(ds["receiptVerified"])
            step_ref[0] += 1
            with agy_log.open("a", encoding="utf-8") as f:
                f.write(json.dumps(_agy_planner_row(step_ref[0], reply_text), ensure_ascii=False) + "\n")
            step_ref[0] += 1

        _deliver_prepared(p1, "g1", "RES_G1")
        _deliver_prepared(p2, "g2", "RES_G2")

        self.assertEqual(run_cli(["confirm", p1["task"], "--from", "cursor:sess-cursor-matrix", "--no-launch"])["status"], "watching")
        self.assertFalse(run_mcp("synapse_confirm", {"task": p2["task"], "from": "cursor:sess-cursor-matrix", "noLaunch": True})["isError"])

        self.assertEqual(run_cli(["status", p1["task"]])["status"], "watching")
        self.assertFalse(run_mcp("synapse_status", {"task": p2["task"]})["isError"])
        self.assertEqual(run_cli(["group-status", gid])["groupId"], gid)

        # 完成 p1、p2 并触发退避以便实跑 wake-retry（CLI & MCP）
        with mock.patch.object(protocol, "SETTLE", {"stop": 0.02, "error": 0.02, "interrupted": 0.02}), \
             mock.patch.object(adapters, "send_macos_notification", return_value=False):
            bus.watch(p1["task"])
            bus.watch(p2["task"])

        self.assertEqual(run_cli(["result", p1["task"], "--from", "cursor:sess-cursor-matrix"])["text"], "RES_G1")
        self.assertEqual(run_mcp("synapse_result", {"task": p2["task"], "from": "cursor:sess-cursor-matrix"})["data"]["text"], "RES_G2")

        with mock.patch.object(adapters, "send_macos_notification", return_value=True):
            self.assertIn("status", run_cli(["wake-retry", p2["task"]]))
            # 再测一次 MCP wake-retry
            p3 = bus.prepare("cursor:sess-cursor-matrix", "agy:sess-agy-matrix", "retry-mcp", wake_mode="notify")
            _deliver_prepared(p3, "retry-mcp", "RES_P3")
            bus.confirm(p3["task"], caller_spec="cursor:sess-cursor-matrix", no_launch=True)
            with mock.patch.object(protocol, "SETTLE", {"stop": 0.02, "error": 0.02, "interrupted": 0.02}), \
                 mock.patch.object(adapters, "send_macos_notification", return_value=False):
                bus.watch(p3["task"])
            self.assertFalse(run_mcp("synapse_wake_retry", {"task": p3["task"]})["isError"])

        self.assertIsInstance(run_cli(["list"]), list)
        self.assertFalse(run_mcp("synapse_list", {})["isError"])

        self.assertIsNotNone(run_cli(["archive", p1["task"]]).get("archivedAt"))
        self.assertIsNone(run_cli(["unarchive", p1["task"]]).get("archivedAt"))

        # cancel（CLI & MCP）
        pc1 = bus.prepare("cursor:sess-cursor-matrix", "agy:sess-agy-matrix", "cancel-cli", wake_mode="notify")
        pc2 = bus.prepare("cursor:sess-cursor-matrix", "agy:sess-agy-matrix", "cancel-mcp", wake_mode="notify")
        self.assertEqual(run_cli(["cancel", pc1["task"]])["status"], "cancelled")
        self.assertEqual(run_mcp("synapse_cancel", {"task": pc2["task"]})["data"]["status"], "cancelled")

        # bind-session / bound-sessions / bound-recheck / unbind-session（CLI & MCP）
        msgs: list[dict[str, Any]] = []

        def fake_api(route: str, body: Optional[dict[str, Any]] = None):
            if route == "session/ses_matrix001":
                return {"id": "ses_matrix001", "projectID": "proj_m", "location": {"directory": "/tmp/m"}}
            if route == "session/ses_matrix001/inbox":
                return []
            if route == "session/ses_matrix001/message":
                return list(msgs)
            if route.startswith("session/ses_matrix001/message/"):
                mid = route.rsplit("/", 1)[-1]
                return next((m for m in msgs if m["id"] == mid), {})
            if route == "session/ses_matrix001/prompt" and isinstance(body, dict):
                ev = {"id": body["id"], "type": "user", "sessionID": "ses_matrix001", "text": body["text"], "payload": {"text": body["text"]}}
                msgs.append(ev)
                return ev
            raise RuntimeError("unexpected")

        with mock.patch.object(bound_session, "_make_http_api", return_value=fake_api):
            run_cli(["config", "set", "--agent", "opencode", "--mode", "tui"])
            run_cli(["config", "set-terminal", "--agent", "opencode", "--terminal", "Wave"])
            b_res = run_cli(["bind-session", "--target", "opencode:ses_matrix001", "--server-url", "http://127.0.0.1:42100", "--project", "proj_m", "--directory", "/tmp/m", "--host", "wave", "--tty", "/dev/ttys088"])
            self.assertIn("bindingId", b_res)
            self.assertIn("bindings", run_cli(["bound-sessions"]))
            r_sent = cli.main(["send", "--to", "opencode:ses_matrix001", "--mode", "tui", "--app", "Wave", "--tty", "/dev/ttys088", "--text", "exec check"])
            self.assertTrue(run_cli(["bound-recheck", "--to", "opencode:ses_matrix001", "--request", r_sent["requestId"], "--text", "exec check"])["receiptVerified"])
            ub_res = run_cli(["unbind-session", "--to", "opencode:ses_matrix001"])
            self.assertIsNotNone(ub_res.get("revokedAt"))

            self.assertFalse(run_mcp("synapse_bind_session", {"to": "opencode:ses_matrix001", "serverUrl": "http://127.0.0.1:42100", "projectId": "proj_m", "directory": "/tmp/m", "host": "wave", "tty": "/dev/ttys088"})["isError"])
            self.assertFalse(run_mcp("synapse_bound_sessions", {})["isError"])
            self.assertFalse(run_mcp("synapse_bound_recheck", {"to": "opencode:ses_matrix001", "requestId": r_sent["requestId"], "text": "exec check"})["isError"])
            self.assertFalse(run_mcp("synapse_unbind_session", {"to": "opencode:ses_matrix001"})["isError"])

        # retract-residue（CLI 实跑：无真实绑定失败单时必须明确拒删，绝不新增 MCP 通用清空工具）
        r_pay = self.root / "matrix-retract-payload.json"
        r_txt = "A\n\nB"
        r_sha = hashlib.sha256(r_txt.encode("utf-8")).hexdigest()
        r_top = hashlib.sha256("A\nB".encode("utf-8")).hexdigest()
        r_pay.write_text(json.dumps({"text": r_txt, "sha256": r_sha}), encoding="utf-8")
        r_ret = run_cli([
            "retract-residue",
            "--receipt", "send-000000000000",
            "--conversation", "conv-matrix00000001",
            "--message-id", "msg-matrix00000001",
            "--target", "codex:00000000-0000-4000-8000-000000000001",
            "--payload-json", str(r_pay),
            "--full-sha256", r_sha,
            "--residue-sha256", r_sha,
            "--residue-len", str(len(r_txt)),
            "--top-sha256", r_top,
            "--paragraph-lengths", "1,0,1",
            "--max-age", "3600",
            "--claim-token", "MATRIX-CHK",
            "--dry-run",
        ])
        self.assertFalse(r_ret["ok"])
        self.assertEqual(r_ret["detail"], "retract_blocked_missing_receipt_record")

        # audit-receipts（CLI 只读归因审计）
        r_aud = run_cli(["audit-receipts", "--id", "send-000000000000"])
        self.assertTrue(r_aud["ok"])
        self.assertTrue(r_aud["readOnly"])

        self.assertEqual(executed_cli, EXPECTED_CLI_SUBCOMMANDS, f"未实际执行的 CLI 子命令: {EXPECTED_CLI_SUBCOMMANDS - executed_cli}")
        self.assertEqual(executed_mcp, EXPECTED_MCP_TOOLS, f"未实际执行的 MCP 工具: {EXPECTED_MCP_TOOLS - executed_mcp}")

    # ------------------------------------------------------------------
    # 7. OpenCode 原会话通道 CLI + MCP 一致性（绑定 / tab 校验 / 只读复查 / 撤销）
    # ------------------------------------------------------------------
    def test_opencode_bound_session_cli_mcp_parity_including_tab_and_revoke(self) -> None:
        msgs: list[dict[str, Any]] = []
        posts = [0]

        def fake_api(route: str, body: Optional[dict[str, Any]] = None):
            if route == "session/ses_matrix001":
                return {"id": "ses_matrix001", "projectID": "proj_m", "location": {"directory": "/tmp/m"}}
            if route == "session/ses_matrix001/inbox":
                return []
            if route == "session/ses_matrix001/message":
                return list(msgs)
            if route.startswith("session/ses_matrix001/message/"):
                mid = route.rsplit("/", 1)[-1]
                return next((m for m in msgs if m["id"] == mid), {})
            if route == "session/ses_matrix001/prompt" and isinstance(body, dict):
                posts[0] += 1
                ev = {"id": body["id"], "type": "user", "sessionID": "ses_matrix001", "text": body["text"], "payload": {"text": body["text"]}}
                msgs.append(ev)
                return ev
            raise RuntimeError("unexpected")

        with mock.patch.object(bound_session, "_make_http_api", return_value=fake_api):
            b = _mcp_call(
                "synapse_bind_session",
                {"to": "opencode:ses_matrix001", "serverUrl": "http://127.0.0.1:42100", "projectId": "proj_m", "directory": "/tmp/m", "host": "wave", "tty": "/dev/ttys088"},
            )
            self.assertFalse(b["isError"])
            # 未绑定 tab -> CLI 和 MCP 均零 POST
            r_tab_cli = cli.main(["send", "--to", "opencode:ses_matrix001", "--mode", "tui", "--app", "Wave", "--tty", "/dev/ttys088", "--tab", "t-other", "--text", "block"])
            r_tab_mcp = _mcp_call("synapse_send", {"to": "opencode:ses_matrix001", "mode": "tui", "app": "Wave", "tty": "/dev/ttys088", "tab": "t-other", "text": "block"})
            self.assertEqual(r_tab_cli["receiptDetail"], "bound_locator_mismatch")
            self.assertEqual(r_tab_mcp["data"]["receiptDetail"], "bound_locator_mismatch")
            self.assertEqual(posts[0], 0)
            # 合法发送 -> 实收 1 次
            r_ok = cli.main(["send", "--to", "opencode:ses_matrix001", "--mode", "tui", "--app", "Wave", "--tty", "/dev/ttys088", "--text", "matrix ok"])
            self.assertTrue(r_ok["receiptVerified"])
            self.assertEqual(posts[0], 1)
            # 只读复查 & 撤销
            rc = cli.main(["bound-recheck", "--to", "opencode:ses_matrix001", "--request", r_ok["requestId"], "--text", "matrix ok"])
            self.assertTrue(rc["receiptVerified"])
            self.assertEqual(posts[0], 1)
            cli.main(["unbind-session", "--to", "opencode:ses_matrix001"])
            r_rev = _mcp_call("synapse_send", {"to": "opencode:ses_matrix001", "mode": "tui", "app": "Wave", "tty": "/dev/ttys088", "text": "after revoke"})
            self.assertEqual(r_rev["data"]["deliveryState"], "binding_revoked")
            self.assertEqual(posts[0], 1)


if __name__ == "__main__":
    unittest.main()
