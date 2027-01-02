"""R10 专项回归：用户配置路由硬边界、冷启动防误判、外部消息零接管与同一对话多轮双向通信（隔离 HOME，零外部进程）。"""
from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from synapse import (
    acp_client,
    adapters,
    bus,
    cli,
    config as cfg_mod,
    conversations as conv_mod,
    mcp_server,
    protocol,
)


def _agy_user_row(step: int, text: str) -> dict:
    return {
        "step_index": step,
        "source": "USER_EXPLICIT",
        "type": "USER_INPUT",
        "status": "DONE",
        "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>",
    }


def _agy_planner_row(step: int, text: str) -> dict:
    return {
        "step_index": step,
        "source": "MODEL",
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "content": text,
    }


def _mcp_call(name: str, arguments: dict) -> dict:
    resp = mcp_server.handle_rpc_message(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
    )
    assert resp is not None
    res = resp["result"]
    return {"isError": bool(res.get("isError")), "data": json.loads(res["content"][0]["text"])}


class TestR10RoutingColdStartExternalAndConversations(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="synapse-r10-")
        self.root = Path(self.tmp.name)
        self.synapse_home = self.root / "synapse"
        self.agy_brain = self.root / "agy-brain"
        self.codex_home = self.root / "codex-home"
        self.zcode_db = self.root / "zcode" / "db.sqlite"
        for d in (self.synapse_home, self.agy_brain, self.codex_home, self.zcode_db.parent):
            d.mkdir(parents=True, exist_ok=True)
        os.chmod(self.synapse_home, 0o700)

        self.agy_sess = "ee000002-0000-4000-8000-000000000336"
        self.codex_sess = "019f0001-0000-7000-8000-000000000d53"
        self.other_codex_sess = "019f0001-0000-7000-8000-000000000d99"
        self._seed_sessions()

        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.root),
                "SYNAPSE_HOME": str(self.synapse_home),
                "AGY_BRAIN_DIR": str(self.agy_brain),
                "CODEX_HOME": str(self.codex_home),
                "ZCODE_DB_PATH": str(self.zcode_db),
                "SYNAPSE_DISABLE_LAUNCHCTL": "1",
                "SYNAPSE_RECEIPT_TIMEOUT": "0.15",
            },
            clear=False,
        )
        self.env_patch.start()

        # 写入真实用户等价配置：agy=app(Antigravity), codex=app(ChatGPT), zcode=app(ZCode), claude=tui(Wave), gemini=cli, opencode=acp
        cfg = cfg_mod.default_config()
        cfg["agentWakeModes"].update(
            {
                "agy": "app",
                "codex": "app",
                "zcode": "app",
                "claude": "tui",
                "gemini": "cli",
                "opencode": "acp",
                "cursor": "app",
                "windsurf": "app",
            }
        )
        cfg["agentApps"].update(
            {
                "agy": "Antigravity",
                "codex": "ChatGPT",
                "zcode": "ZCode",
                "cursor": "Grok Build",
                "windsurf": "Devin",
            }
        )
        cfg_mod.save_config(cfg)

    def tearDown(self) -> None:
        self.env_patch.stop()
        self.tmp.cleanup()

    def _seed_sessions(self) -> None:
        agy_log = self.agy_brain / self.agy_sess / ".system_generated/logs/transcript_full.jsonl"
        agy_log.parent.mkdir(parents=True, exist_ok=True)
        agy_log.write_text(json.dumps(_agy_user_row(1, "init"), ensure_ascii=False) + "\n", encoding="utf-8")

        db = sqlite3.connect(self.codex_home / "state_5.sqlite")
        db.execute("create table if not exists threads (id text primary key, rollout_path text)")
        for cid in (self.codex_sess, self.other_codex_sess):
            rollout = self.codex_home / "sessions" / f"rollout-{cid}.jsonl"
            rollout.parent.mkdir(parents=True, exist_ok=True)
            rollout.write_text(json.dumps({"type": "session_meta", "payload": {"id": cid}}) + "\n", encoding="utf-8")
            db.execute("insert or replace into threads values (?, ?)", (cid, str(rollout)))
        db.commit()
        db.close()

        conn = sqlite3.connect(self.zcode_db)
        conn.executescript(
            """
            create table if not exists session (id text primary key, title text, time_deleted integer, parent_id text, time_archived integer);
            create table if not exists message (id text primary key, session_id text, sequence integer, data text);
            create table if not exists part (id text primary key, session_id text, message_id text, sequence integer, data text);
            """
        )
        conn.execute("insert or replace into session values (?, ?, null, null, null)", ("zc-r10", "ZCode R10"))
        conn.commit()
        conn.close()

    def _append_agy_user(self, step: int, text: str) -> None:
        p = self.agy_brain / self.agy_sess / ".system_generated/logs/transcript_full.jsonl"
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(_agy_user_row(step, text), ensure_ascii=False) + "\n")

    def _append_agy_reply(self, step: int, text: str) -> None:
        p = self.agy_brain / self.agy_sess / ".system_generated/logs/transcript_full.jsonl"
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(_agy_planner_row(step, text), ensure_ascii=False) + "\n")

    def _append_codex_user(self, text: str, cid: str | None = None) -> None:
        sess = cid or self.codex_sess
        p = self.codex_home / "sessions" / f"rollout-{sess}.jsonl"
        with p.open("a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}},
                    ensure_ascii=False,
                )
                + "\n"
            )

    # ------------------------------------------------------------------
    # 1. P0：用户配置路由硬边界覆盖 CLI/MCP/send/prepare/run/worker/retry/recovery
    # ------------------------------------------------------------------
    def test_p0_user_config_route_hard_enforcement_all_entries_zero_side_effects(self) -> None:
        with mock.patch.object(acp_client, "execute_protocol_prompt") as mock_proto, \
             mock.patch.object(adapters, "_run") as mock_run, \
             mock.patch.object(adapters, "send_macos_notification") as mock_notify:
            # 1a) agy=app 时，CLI 和 MCP 调用 run --to agy（含显式 --transport cli / --wake-mode cli）均须立即阻断，零进程启动
            with self.assertRaisesRegex(ValueError, "route_policy_blocked:protocol_run_disallowed_for_mode:app"):
                cli.main(["run", "--to", "agy", "--transport", "cli", "--wake-mode", "cli", "--from", f"codex:{self.codex_sess}", "--prompt", "hi"])
            r_mcp = _mcp_call("synapse_run", {"to": "agy", "transport": "cli", "wakeMode": "cli", "from": f"codex:{self.codex_sess}", "prompt": "hi"})
            self.assertTrue(r_mcp["isError"])
            self.assertIn("route_policy_blocked:", str(r_mcp["data"].get("detail") or r_mcp["data"].get("message") or r_mcp["data"].get("error")))

            # 1b) agy=app 时，send --mode cli 或 --app WrongApp 均返回 route_blocked，零子进程、零 GUI、零系统通知降级
            s_cli = bus.send_message(f"agy:{self.agy_sess}", "must block", caller_spec=f"codex:{self.codex_sess}", mode="cli")
            self.assertEqual(s_cli["status"], "route_blocked")
            self.assertEqual(s_cli["deliveryState"], "rejected")
            self.assertIn("mode_conflict", s_cli["receiptDetail"])
            s_app = bus.send_message(f"agy:{self.agy_sess}", "must block app", caller_spec=f"codex:{self.codex_sess}", mode="app", app_name="OtherIDE")
            self.assertEqual(s_app["status"], "route_blocked")
            self.assertIn("app_conflict", s_app["receiptDetail"])

            # 1c) prepare 冲突 --wake-mode cli 拒绝登记
            with self.assertRaisesRegex(ValueError, "route_policy_blocked:mode_conflict"):
                bus.prepare(f"codex:{self.codex_sess}", f"agy:{self.agy_sess}", "blocked", wake_mode="cli")

            # 1d) 禁用 Agent 后所有入口一律阻断
            cfg_dis = cfg_mod.load_config()
            cfg_dis["disabledAgents"] = ["zcode"]
            cfg_mod.save_config(cfg_dis)
            s_dis = bus.send_message("zcode:zc-r10", "disabled test", caller_spec=f"codex:{self.codex_sess}")
            self.assertEqual(s_dis["status"], "route_blocked")
            self.assertIn("agent_disabled", s_dis["receiptDetail"])
            cfg_dis["disabledAgents"] = []
            cfg_mod.save_config(cfg_dis)

            self.assertEqual(mock_proto.call_count, 0)
            self.assertEqual(mock_run.call_count, 0)
            self.assertEqual(mock_notify.call_count, 0)

        # 1e) 历史遗留 task.json 写着 resolvedWakeMode="cli"：回传与 wake-retry 均按现行用户配置(codex=app)阻断，零 codex queue 进程，且结果仍可读
        prep = bus.prepare(f"codex:{self.codex_sess}", f"agy:{self.agy_sess}", "legacy route task", wake_mode="auto")
        tkey = prep["task"]
        # 必须经 Synapse 真实投递（带 submitObserved 证明）才能 confirm
        with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             mock.patch.object(
                 adapters, "_run",
                 side_effect=lambda cmd, timeout=30: (
                     self._append_agy_user(2, cmd[cmd.index("--text") + 1]),
                     subprocess.CompletedProcess(cmd, 1, stdout=json.dumps({"ok": False, "detail": "submit_unconfirmed_skylight_cleared"}), stderr=""),
                 )[1],
             ), \
             mock.patch.object(adapters, "_resolve_caller_session_title", return_value="AgentSynapse"):
            ds = bus.send_message(f"agy:{self.agy_sess}", prep["marker"] + "legacy route task", caller_spec=f"codex:{self.codex_sess}")
            self.assertTrue(ds["receiptVerified"])
        self._append_agy_reply(3, "LEGACY_RESULT_OK")
        bus.confirm(tkey, caller_spec=f"codex:{self.codex_sess}", no_launch=True)
        # 模拟旧版持久化把 wakeMode/resolvedWakeMode 写成 codex_queue
        raw_task = bus.load_task(tkey)
        bus.save_task(raw_task, raw_task["status"], wakeMode="cli", resolvedWakeMode="codex_queue")
        with mock.patch.object(adapters, "_run") as mock_run, \
             mock.patch.object(adapters, "send_macos_notification") as mock_notify:
            bus.watch(tkey, settle_map={"stop": 0.02, "error": 0.02, "interrupted": 0.02})
        self.assertEqual(mock_run.call_count, 0)
        self.assertEqual(mock_notify.call_count, 0)
        st = bus.status_of(tkey)
        self.assertEqual(st["status"], "route_blocked")
        # 即使回传被路由策略阻断，仍可安全只读获取完整任务结果
        self.assertEqual(bus.result_of(tkey, caller_spec=f"codex:{self.codex_sess}")["text"], "LEGACY_RESULT_OK")

    # ------------------------------------------------------------------
    # 2. P0：目标 App 未运行时（app_not_running）走受控冷启动、区分功能成功与零抢前台、失败保持 deferred 可重试
    # ------------------------------------------------------------------
    def test_p0_cold_start_app_not_running_launch_retry_and_no_launch_deferral(self) -> None:
        step_counter = [10]
        gui_calls: list[list[str]] = []

        def fake_gui_run(cmd: list[str], timeout: int = 30):
            gui_calls.append(list(cmd))
            sub = cmd[1] if len(cmd) > 1 else ""
            if sub == "bg-send":
                if "--pid" not in cmd:
                    # 首次未传 pid -> 目标 App 未运行
                    return subprocess.CompletedProcess(
                        cmd, 1,
                        stdout=json.dumps({"ok": False, "action": "bg-send", "detail": "app_not_running", "app": "Antigravity"}),
                        stderr="",
                    )
                # 冷启动后带 --pid 重试 -> 写入并实收
                idx = cmd.index("--text") + 1
                step_counter[0] += 1
                self._append_agy_user(step_counter[0], cmd[idx])
                return subprocess.CompletedProcess(
                    cmd, 1,
                    stdout=json.dumps({"ok": False, "action": "bg-send", "detail": "submit_unconfirmed_skylight_cleared", "app": "Antigravity", "pid": 88881}),
                    stderr="",
                )
            if sub == "launch-app":
                return subprocess.CompletedProcess(
                    cmd, 0,
                    stdout=json.dumps({
                        "ok": True, "action": "launch-app", "app": "Antigravity", "pid": 88881,
                        "launched": True, "alreadyRunning": False, "windowCount": 1, "composerReady": True,
                        "focusStolen": False, "activationObserved": False,
                        "expectedBundleId": "com.google.antigravity", "observedBundleId": "com.google.antigravity",
                        "frontmostBefore": "ChatGPT", "frontmostAfter": "ChatGPT",
                        "detail": "launched_composer_ready",
                    }),
                    stderr="",
                )
            return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

        # 2a) 正例：严格 --no-flash + 无抢前台（focusStolen=False, activationObserved=False, composerReady=True）-> 冷启并成功投递实收
        with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             mock.patch.object(adapters, "_run", side_effect=fake_gui_run), \
             mock.patch.object(adapters, "_resolve_caller_session_title", return_value="AgentSynapse"):
            res = bus.send_message(
                f"agy:{self.agy_sess}",
                "冷启动正文\n第二行 🚀",
                caller_spec=f"codex:{self.codex_sess}",
                mode="auto",
                no_flash=True,
                launch_if_closed=True,
            )

        self.assertEqual(res["status"], "woken")
        self.assertTrue(res["receiptVerified"])
        self.assertEqual(res["deliveryState"], "delivered_verified")
        self.assertTrue(res["coldStart"]["launched"])
        self.assertEqual(res["coldStart"]["pid"], 88881)
        self.assertFalse(res["coldStart"]["focusStolen"])
        self.assertEqual([c[1] for c in gui_calls], ["bg-send", "launch-app", "bg-send"])
        self.assertIn("--no-activate", gui_calls[1])
        self.assertIn("--wait-composer", gui_calls[1])
        self.assertIn("--session", gui_calls[1])
        self.assertIn("88881", gui_calls[2])

        # 2b) 反例（cold-review.md）：严格 --no-flash 下若冷启动阶段发生抢前台或瞬时激活 -> 必须在写入前停止，零 bg-send 二次写入、禁自动重发
        gui_calls.clear()

        def fake_gui_focus_stolen(cmd: list[str], timeout: int = 30):
            gui_calls.append(list(cmd))
            if cmd[1] == "bg-send":
                return subprocess.CompletedProcess(cmd, 1, stdout=json.dumps({"ok": False, "detail": "app_not_running"}), stderr="")
            return subprocess.CompletedProcess(
                cmd, 0,
                stdout=json.dumps({
                    "ok": True, "action": "launch-app", "app": "Antigravity", "pid": 88889,
                    "launched": True, "alreadyRunning": False, "windowCount": 1, "composerReady": True,
                    "focusStolen": True, "activationObserved": True,
                    "expectedBundleId": "com.google.antigravity", "observedBundleId": "com.google.antigravity",
                    "frontmostBefore": "ChatGPT", "frontmostAfter": "Antigravity",
                    "detail": "launched_composer_ready",
                }),
                stderr="",
            )

        with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             mock.patch.object(adapters, "_run", side_effect=fake_gui_focus_stolen), \
             mock.patch.object(adapters, "_resolve_caller_session_title", return_value="AgentSynapse"), \
             mock.patch.object(adapters, "send_macos_notification", return_value=True):
            res_stolen = bus.send_message(
                f"agy:{self.agy_sess}", "抢前台必须停止写入",
                caller_spec=f"codex:{self.codex_sess}", mode="auto", no_flash=True, launch_if_closed=True,
            )
        self.assertEqual(res_stolen["status"], "deferred_no_flash")
        self.assertEqual(res_stolen["deliveryState"], "deferred")
        self.assertEqual(res_stolen["receiptDetail"], "cold_start_focus_stolen_no_flash")
        self.assertFalse(res_stolen["autoResendAllowed"])
        self.assertTrue(res_stolen["focusStolen"])
        self.assertEqual([c[1] for c in gui_calls], ["bg-send", "launch-app"])

        # 2c) 反例：目标 bundleId 错配 -> cold_start_failed:bundle_mismatch，零 bg-send 写入
        gui_calls.clear()

        def fake_gui_wrong_bundle(cmd: list[str], timeout: int = 30):
            gui_calls.append(list(cmd))
            if cmd[1] == "bg-send":
                return subprocess.CompletedProcess(cmd, 1, stdout=json.dumps({"ok": False, "detail": "app_not_running"}), stderr="")
            return subprocess.CompletedProcess(
                cmd, 0,
                stdout=json.dumps({
                    "ok": True, "action": "launch-app", "app": "Other", "pid": 88890,
                    "launched": True, "alreadyRunning": False, "windowCount": 1, "composerReady": True,
                    "focusStolen": False, "activationObserved": False,
                    "expectedBundleId": "com.google.antigravity", "observedBundleId": "com.other.app",
                    "detail": "launched_composer_ready",
                }),
                stderr="",
            )

        with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             mock.patch.object(adapters, "_run", side_effect=fake_gui_wrong_bundle), \
             mock.patch.object(adapters, "_resolve_caller_session_title", return_value="AgentSynapse"), \
             mock.patch.object(adapters, "send_macos_notification", return_value=True):
            res_bm = bus.send_message(
                f"agy:{self.agy_sess}", "错宿主拒写",
                caller_spec=f"codex:{self.codex_sess}", mode="auto", no_flash=True, launch_if_closed=True,
            )
        self.assertEqual(res_bm["receiptDetail"], "cold_start_failed:bundle_mismatch")
        self.assertEqual([c[1] for c in gui_calls], ["bg-send", "launch-app"])

        # 冷启动仅建窗但原会话输入框未就绪（composerReady=False）-> 必须安全退避，绝不盲目尝试 bg-send
        gui_calls.clear()

        def fake_gui_composer_not_ready(cmd: list[str], timeout: int = 30):
            gui_calls.append(list(cmd))
            if cmd[1] == "bg-send":
                return subprocess.CompletedProcess(cmd, 1, stdout=json.dumps({"ok": False, "detail": "app_not_running"}), stderr="")
            return subprocess.CompletedProcess(
                cmd, 1,
                stdout=json.dumps({
                    "ok": False, "action": "launch-app", "app": "Antigravity", "pid": 88882,
                    "launched": True, "alreadyRunning": False, "windowCount": 1, "composerReady": False,
                    "focusStolen": False, "activationObserved": False,
                    "expectedBundleId": "com.google.antigravity", "observedBundleId": "com.google.antigravity",
                    "frontmostBefore": "ChatGPT", "frontmostAfter": "ChatGPT",
                    "detail": "launch_composer_timeout:no_composer_found",
                }),
                stderr="",
            )

        with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             mock.patch.object(adapters, "_run", side_effect=fake_gui_composer_not_ready), \
             mock.patch.object(adapters, "_resolve_caller_session_title", return_value="AgentSynapse"), \
             mock.patch.object(adapters, "send_macos_notification", return_value=True):
            res_cnr = bus.send_message(
                f"agy:{self.agy_sess}", "输入框未就绪不盲发",
                caller_spec=f"codex:{self.codex_sess}", mode="auto", no_flash=True, launch_if_closed=True,
            )
        self.assertEqual(res_cnr["deliveryState"], "deferred")
        self.assertTrue(res_cnr["autoResendAllowed"])
        self.assertIn("launch_composer_timeout", res_cnr["receiptDetail"])
        self.assertEqual([c[1] for c in gui_calls], ["bg-send", "launch-app"])

        # 负对照：--no-launch（launch_if_closed=False）遇到 app_not_running 必须保持 deferred + autoResendAllowed=True，绝不误判 submitted_unconfirmed
        gui_calls.clear()
        with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             mock.patch.object(adapters, "_run", side_effect=fake_gui_run), \
             mock.patch.object(adapters, "_resolve_caller_session_title", return_value="AgentSynapse"), \
             mock.patch.object(adapters, "send_macos_notification", return_value=True):
            res_nolaunch = bus.send_message(
                f"agy:{self.agy_sess}",
                "不冷启动负对照",
                caller_spec=f"codex:{self.codex_sess}",
                mode="auto",
                no_flash=True,
                launch_if_closed=False,
            )
        self.assertEqual(res_nolaunch["status"], "deferred_no_flash")
        self.assertEqual(res_nolaunch["deliveryState"], "deferred")
        self.assertTrue(res_nolaunch["autoResendAllowed"])
        self.assertEqual(res_nolaunch["detail"], "app_not_running")
        self.assertEqual([c[1] for c in gui_calls], ["bg-send"])

    # ------------------------------------------------------------------
    # 3. 外部投递零接管（§3.1）：同会话外部消息、同文或类似标记绝不被认领、监听、建对话或覆盖
    # ------------------------------------------------------------------
    def test_external_delivery_zero_takeover_and_no_false_claim(self) -> None:
        # 3a) 存在未发送的 prepared 任务，用户/Computer Use 在目标会话手工写入了完全相同的正文甚至伪造标记
        prep = bus.prepare(f"codex:{self.codex_sess}", f"agy:{self.agy_sess}", "外部手工同文任务", wake_mode="auto")
        tkey = prep["task"]
        self._append_agy_user(20, "外部手工同文任务")
        self._append_agy_user(21, "[synapse:ffffffffffffffffffffffffffffffff]\n\n外部伪造标记")
        self._append_agy_reply(22, "EXTERNAL_REPLY")

        # 恢复扫描、列表与对话列表均不得把外部消息纳管、不得把 prepared 升级为 watching/woken、不得新建对话
        rec = bus.recover_tasks(source="external_check")
        self.assertEqual(rec.get("recovered", 0), 0)
        self.assertEqual(bus.status_of(tkey)["status"], "prepared")
        self.assertEqual(conv_mod.list_conversations(), [])

        # 3b) 确凿写前退避（deferred_pre_send，如 app_not_running）后，外部在发起方会话写入完全相同的正文 -> wake-retry 绝不认领外部消息！
        with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             mock.patch.object(
                 adapters, "_run",
                 return_value=subprocess.CompletedProcess([], 1, stdout=json.dumps({"ok": False, "detail": "app_not_running"}), stderr=""),
             ), \
             mock.patch.object(adapters, "_resolve_caller_session_title", return_value="AgentSynapse"), \
             mock.patch.object(adapters, "send_macos_notification", return_value=True):
            s_def = bus.send_message(
                f"codex:{self.codex_sess}",
                "同文外部防误认领",
                caller_spec=f"agy:{self.agy_sess}",
                launch_if_closed=False,
            )
        self.assertEqual(s_def["deliveryState"], "deferred")
        self.assertFalse(s_def["receiptVerified"])
        # 外部手动写入完全一致正文到 Codex 会话
        self._append_codex_user("同文外部防误认领")
        # 仍无任何已实收记录或自动对话吸收外部消息
        self.assertEqual(conv_mod.list_conversations(), [])

    # ------------------------------------------------------------------
    # 4. 同一对话多轮双向通信（§3.3）：三轮往返、并行双话题隔离、任务回传归属、复验、幂等去重、重启恢复与非参与方拒读
    # ------------------------------------------------------------------
    def test_same_conversation_multi_turn_bidirectional_parallel_tasks_dedup_and_acl(self) -> None:
        step_counter = [30]

        def fake_app_send(cmd: list[str], timeout: int = 30):
            app_name = cmd[cmd.index("--app") + 1] if "--app" in cmd else ""
            text = cmd[cmd.index("--text") + 1] if "--text" in cmd else ""
            if app_name == "ChatGPT":
                self._append_codex_user(text)
            elif app_name == "Antigravity":
                step_counter[0] += 1
                self._append_agy_user(step_counter[0], text)
            return subprocess.CompletedProcess(
                cmd, 1,
                stdout=json.dumps({"ok": False, "action": "bg-send", "detail": "submit_unconfirmed_skylight_cleared", "app": app_name, "pid": 12345}),
                stderr="",
            )

        with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             mock.patch.object(adapters, "_run", side_effect=fake_app_send), \
             mock.patch.object(adapters, "_resolve_caller_session_title", return_value="SharedSession"):
            # Round 1: agy -> codex 开启话题 A
            m1 = bus.send_message(
                f"codex:{self.codex_sess}",
                "第一轮：请核对路由边界",
                caller_spec=f"agy:{self.agy_sess}",
                new_conversation=True,
                topic="话题A-路由验收",
                idempotency_key="idem-r1",
            )
            self.assertTrue(m1["receiptVerified"])
            conv_a = m1["conversationId"]
            self.assertTrue(conv_a.startswith("conv-"))

            # 同对话同 idempotencyKey 重试 -> 幂等去重，不重发、不新增消息
            m1_dup = bus.send_message(
                f"codex:{self.codex_sess}",
                "第一轮：请核对路由边界",
                caller_spec=f"agy:{self.agy_sess}",
                conversation_id=conv_a,
                idempotency_key="idem-r1",
            )
            self.assertTrue(m1_dup.get("deduplicated"))
            self.assertEqual(m1_dup["messageId"], m1["messageId"])

            # Round 2: codex -> agy 在同一对话内 reply（自动翻转方向）
            m2 = bus.reply_message(
                m1["messageId"],
                "第二轮：已核对，请补充冷启动证据",
                caller_spec=f"codex:{self.codex_sess}",
            )
            self.assertTrue(m2["receiptVerified"])
            self.assertEqual(m2["conversationId"], conv_a)
            self.assertEqual(m2["replyToMessageId"], m1["messageId"])
            self.assertEqual(m2["from"], f"codex:{self.codex_sess}")
            self.assertEqual(m2["to"], f"agy:{self.agy_sess}")

            # Round 3: agy -> codex 再次 reply（三轮往返）
            m3 = bus.reply_message(
                m2["messageId"],
                "第三轮：冷启动证据已落盘",
                caller_spec=f"agy:{self.agy_sess}",
            )
            self.assertTrue(m3["receiptVerified"])
            self.assertEqual(m3["conversationId"], conv_a)
            self.assertEqual(m3["replyToMessageId"], m2["messageId"])
            self.assertEqual(m3["from"], f"agy:{self.agy_sess}")
            self.assertEqual(m3["to"], f"codex:{self.codex_sess}")

            # 并行话题 B（完全相同的一对会话）：必须独立 conversationId，绝不与话题 A 启发式混并
            mb1 = bus.send_message(
                f"codex:{self.codex_sess}",
                "话题B独立消息",
                caller_spec=f"agy:{self.agy_sess}",
                new_conversation=True,
                topic="话题B-并行隔离",
            )
            conv_b = mb1["conversationId"]
            self.assertNotEqual(conv_b, conv_a)

            # 话题 A 内发起任务派单（codex -> agy）：必须经 Synapse 真实 send 投递后 confirm，
            # 自动回传挂在原任务上，方向 agy -> codex，不另建孤立任务
            p_task1 = bus.prepare(
                f"codex:{self.codex_sess}",
                f"agy:{self.agy_sess}",
                "对话内任务一",
                conversation_id=conv_a,
                reply_to=m3["messageId"],
            )
            t1 = p_task1["task"]
            ds_t1 = bus.send_message(
                f"agy:{self.agy_sess}",
                p_task1["marker"] + "对话内任务一",
                caller_spec=f"codex:{self.codex_sess}",
            )
            self.assertTrue(ds_t1["receiptVerified"])
            step_counter[0] += 1
            self._append_agy_reply(step_counter[0], "TASK1_DONE")
            bus.confirm(t1, caller_spec=f"codex:{self.codex_sess}", no_launch=True)
            bus.watch(t1, settle_map={"stop": 0.02, "error": 0.02, "interrupted": 0.02})
            self.assertEqual(bus.status_of(t1)["status"], "woken")

            # 话题 A 内发起复验任务（另开独立任务 ID，归属同一对话）
            p_task2 = bus.prepare(
                f"codex:{self.codex_sess}",
                f"agy:{self.agy_sess}",
                "对话内复验任务二",
                conversation_id=conv_a,
            )
            self.assertNotEqual(p_task2["task"], t1)
            self.assertEqual(p_task2["conversationId"], conv_a)

        # 重启后从磁盘重新加载核验时间线完整性
        view_a = conv_mod.get_conversation(conv_a, viewer_agent="agy", viewer_session=self.agy_sess)
        view_b = conv_mod.get_conversation(conv_b, viewer_agent="codex", viewer_session=self.codex_sess)
        self.assertEqual(len(view_b["messages"]), 1)
        # 话题 A 含：m1 + m2 + m3 + task1派单消息 + task1回传消息 + task2派单消息 = 6 条独立消息
        msgs_a = view_a["messages"]
        self.assertEqual(len(msgs_a), 6)
        self.assertEqual([m["direction"] for m in msgs_a[:3]], [
            f"agy:{self.agy_sess} -> codex:{self.codex_sess}",
            f"codex:{self.codex_sess} -> agy:{self.agy_sess}",
            f"agy:{self.agy_sess} -> codex:{self.codex_sess}",
        ])
        wake_msgs = [m for m in msgs_a if m.get("kind") == "task_wake"]
        self.assertEqual(len(wake_msgs), 1)
        self.assertEqual(wake_msgs[0]["taskId"], t1)
        self.assertEqual(wake_msgs[0]["direction"], f"agy:{self.agy_sess} -> codex:{self.codex_sess}")
        self.assertTrue(wake_msgs[0]["receiptVerified"])

        # 非参与方拒读、拒发、拒回复、拒建任务（严格访问控制）
        with self.assertRaisesRegex(PermissionError, "conversation_access_denied"):
            conv_mod.get_conversation(conv_a, viewer_agent="codex", viewer_session=self.other_codex_sess)
        with self.assertRaisesRegex(PermissionError, "conversation_access_denied"):
            bus.send_message(
                f"agy:{self.agy_sess}", "越权插入",
                caller_spec=f"codex:{self.other_codex_sess}",
                conversation_id=conv_a,
            )
        with self.assertRaisesRegex(PermissionError, "conversation_access_denied"):
            bus.reply_message(
                m1["messageId"], "越权回复",
                caller_spec=f"codex:{self.other_codex_sess}",
            )
        with self.assertRaisesRegex(PermissionError, "conversation_access_denied"):
            bus.prepare(
                f"codex:{self.other_codex_sess}", f"agy:{self.agy_sess}", "越权任务",
                conversation_id=conv_a,
            )

        # notify 普通提醒消息不会触发任何自动回复
        cfg_mod.set_wake_mode("cursor", "notify")
        with mock.patch.object(adapters, "send_macos_notification", return_value=True) as mock_n:
            r_n = bus.send_message(
                "cursor:cur-r10", "仅提醒不触发循环回复",
                caller_spec=f"agy:{self.agy_sess}",
                mode="notify",
                new_conversation=True,
                topic="notify-test",
            )
            self.assertEqual(r_n["status"], "notified")
            self.assertEqual(mock_n.call_count, 1)
            c_n = conv_mod.get_conversation(r_n["conversationId"])
            self.assertEqual(len(c_n["messages"]), 1)

        # 对话不得绕过用户路由策略
        r_blk = bus.send_message(
            f"codex:{self.codex_sess}", "试图在对话内绕过路由",
            caller_spec=f"agy:{self.agy_sess}",
            conversation_id=conv_a,
            mode="cli",
        )
        self.assertEqual(r_blk["status"], "route_blocked")
        self.assertIn("mode_conflict", r_blk["receiptDetail"])

    # ------------------------------------------------------------------
    # 5. ChatGPT/Codex Desktop composer ProseMirror 转义 + 末尾单换行实收核验与严格负对照
    # ------------------------------------------------------------------
    def test_codex_composer_prosemirror_unescape_and_strict_negative_controls(self) -> None:
        from synapse import receipt as receipt_mod

        rollout = self.codex_home / "sessions" / f"rollout-{self.codex_sess}.jsonl"
        orig = "多轮对话（conv-*/msg-*、reply），请回复。"
        base = receipt_mod.capture_session_baseline("codex", self.codex_sess, adapters)

        # 负对照 1：非 composer 轮次即使只差末尾 '\n' 或 '\*' 绝不匹配
        with rollout.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "event_msg", "payload": {"type": "task_started", "turn_attribution": {"turn_trigger": "cli"}}}) + "\n")
            f.write(json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "多轮对话（conv-\\*/msg-\\*、reply），请回复。\n"}]}}) + "\n")
        v_non_comp = receipt_mod.verify_session_receipt("codex", self.codex_sess, base, orig, adapters, claim_id="c-neg-cli", timeout=0)
        self.assertFalse(v_non_comp["receiptVerified"])

        # 负对照 2：composer 轮次含尾随空格或 Tab 仍严格拒签
        with rollout.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "event_msg", "payload": {"type": "task_started", "turn_attribution": {"turn_trigger": "composer"}}}) + "\n")
            f.write(json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": orig + " \n"}]}}) + "\n")
            f.write(json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": orig + "\t\n"}]}}) + "\n")
        v_ws = receipt_mod.verify_session_receipt("codex", self.codex_sess, base, orig, adapters, claim_id="c-neg-ws", timeout=0)
        self.assertFalse(v_ws["receiptVerified"])

        # 负对照 3：即使在新的 composer 轮次，若实际并非桌面 composer 通道（composer_channel=False）也绝不走转义匹配
        with rollout.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "event_msg", "payload": {"type": "task_started", "turn_attribution": {"turn_trigger": "composer"}}}) + "\n")
            f.write(json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "多轮对话（conv-\\*/msg-\\*、reply），请回复。\n"}]}}) + "\n")
        v_no_ch = receipt_mod.verify_session_receipt("codex", self.codex_sess, base, orig, adapters, claim_id="c-neg-noch", timeout=0, composer_channel=False)
        self.assertFalse(v_no_ch["receiptVerified"])

        # 正向：明确桌面 composer 通道 + 同轮 turn_trigger=composer 精确匹配 ProseMirror 序列化（\* + 单末尾 \n）并如实标注 receiptMatchMode
        v_ok = receipt_mod.verify_session_receipt("codex", self.codex_sess, base, orig, adapters, claim_id="c-pos-comp", timeout=0, composer_channel=True)
        self.assertTrue(v_ok["receiptVerified"])
        self.assertEqual(v_ok["deliveryState"], "delivered_verified")
        self.assertEqual(v_ok["receiptMatchMode"], "composer_prosemirror_normalized")

    # ------------------------------------------------------------------
    # 6. R10-FIX 审计反例：未投递 prepared 拒 confirm、超时/写中止拒认外部同文、task.json/对话双同步、同键前置去重与重试 taskId 一致
    # ------------------------------------------------------------------
    def test_r10_fix_receipt_audit_ownership_sync_and_idempotency_guards(self) -> None:
        # 6a) 未由 Synapse 实际投递的 prepared 准备单即使外部写入完全一致 marker+正文，confirm 必须拒绝且保持 prepared
        prep = bus.prepare(f"codex:{self.codex_sess}", f"agy:{self.agy_sess}", "unsent audit", wake_mode="app")
        self._append_agy_user(70, prep["marker"] + "unsent audit")
        with self.assertRaisesRegex(ValueError, "unsent_prepared_task_not_dispatched_by_synapse"):
            bus.confirm(prep["task"], caller_spec=f"codex:{self.codex_sess}", no_launch=True)
        self.assertEqual(bus.status_of(prep["task"])["status"], "prepared")

        # 6b) bg_send_timeout 无提交证明时，外部同文写入绝不得被 wake_retry 认领，且 task.json 与对话保持一致未确认
        with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             mock.patch.object(adapters, "_run", side_effect=subprocess.TimeoutExpired(["bg-send"], 45)), \
             mock.patch.object(adapters, "send_macos_notification", return_value=False), \
             mock.patch.object(adapters, "_resolve_caller_session_title", return_value="AgentSynapse"):
            s_to = bus.send_message(
                f"agy:{self.agy_sess}", "timeout external body",
                caller_spec=f"codex:{self.codex_sess}", mode="app", new_conversation=True, no_flash=True,
            )
        self.assertEqual(s_to["deliveryState"], "submitted_unconfirmed")
        self._append_agy_user(71, "timeout external body")
        rec_to = bus.wake_retry(s_to["receiptId"])
        self.assertFalse(rec_to["receiptVerified"])
        self.assertEqual(rec_to["receiptDetail"], "unproven_submit_cannot_claim_external_match")
        task_to = json.loads((bus.dispatches_root() / s_to["receiptId"] / "task.json").read_text(encoding="utf-8"))
        self.assertFalse(task_to["receiptVerified"])
        conv_to = conv_mod.get_conversation(s_to["conversationId"])
        self.assertFalse(conv_to["messages"][0]["receiptVerified"])

        # 6c) 真实驱动提交（submit_unconfirmed_skylight_cleared）迟到实收后，task.json（atomic_write）与对话同步为 verified；
        # 再次出现重复同文事件时，两者同步降级为 late_duplicate_detected
        with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             mock.patch.object(
                 adapters, "_run",
                 return_value=subprocess.CompletedProcess([], 1, stdout=json.dumps({"ok": False, "detail": "submit_unconfirmed_skylight_cleared"}), stderr=""),
             ), \
             mock.patch.object(adapters, "send_macos_notification", return_value=False), \
             mock.patch.object(adapters, "_resolve_caller_session_title", return_value="AgentSynapse"):
            s_real = bus.send_message(
                f"agy:{self.agy_sess}", "real submit late sync",
                caller_spec=f"codex:{self.codex_sess}", mode="app", new_conversation=True, no_flash=True,
            )
        self.assertFalse(s_real["receiptVerified"])
        self._append_agy_user(72, "real submit late sync")
        rec_ok = bus.wake_retry(s_real["receiptId"])
        self.assertTrue(rec_ok["receiptVerified"])
        self.assertEqual(rec_ok["status"], "woken")
        task_ok = json.loads((bus.dispatches_root() / s_real["receiptId"] / "task.json").read_text(encoding="utf-8"))
        self.assertTrue(task_ok["receiptVerified"])
        self.assertEqual(task_ok["status"], "woken")
        conv_ok = conv_mod.get_conversation(s_real["conversationId"])
        self.assertTrue(conv_ok["messages"][0]["receiptVerified"])
        # 迟到重复同文 -> 降级并双同步
        self._append_agy_user(73, "real submit late sync")
        rec_dup = bus.wake_retry(s_real["receiptId"])
        self.assertFalse(rec_dup["receiptVerified"])
        self.assertEqual(rec_dup["receiptDetail"], "late_duplicate_detected")
        task_dup = json.loads((bus.dispatches_root() / s_real["receiptId"] / "task.json").read_text(encoding="utf-8"))
        self.assertFalse(task_dup["receiptVerified"])
        self.assertEqual(task_dup["receiptDetail"], "late_duplicate_detected")
        conv_dup = conv_mod.get_conversation(s_real["conversationId"])
        self.assertFalse(conv_dup["messages"][0]["receiptVerified"])

        # 6d) 同对话同 idempotencyKey：首次写前退避 deferred 后重试，conversation.taskId 必须更新为新 receiptId；
        # 相同 key 传冲突正文必须抛 idempotency_key_conflict
        with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             mock.patch.object(
                 adapters, "_run",
                 return_value=subprocess.CompletedProcess([], 1, stdout=json.dumps({"ok": False, "detail": "deferred_busy"}), stderr=""),
             ), \
             mock.patch.object(adapters, "send_macos_notification", return_value=False), \
             mock.patch.object(adapters, "_resolve_caller_session_title", return_value="AgentSynapse"):
            r_def = bus.send_message(
                f"agy:{self.agy_sess}", "retry handle sync body",
                caller_spec=f"codex:{self.codex_sess}", mode="app", new_conversation=True, no_flash=True,
                idempotency_key="idem-sync-check",
            )
        self.assertEqual(r_def["deliveryState"], "deferred")
        cid = r_def["conversationId"]
        with self.assertRaisesRegex(ValueError, "idempotency_key_conflict"):
            bus.send_message(
                f"agy:{self.agy_sess}", "different body same key",
                caller_spec=f"codex:{self.codex_sess}", mode="app", conversation_id=cid, no_flash=True,
                idempotency_key="idem-sync-check",
            )
        with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             mock.patch.object(
                 adapters, "_run",
                 side_effect=lambda cmd, timeout=30: (
                     self._append_agy_user(74, cmd[cmd.index("--text") + 1]),
                     subprocess.CompletedProcess(cmd, 1, stdout=json.dumps({"ok": False, "detail": "submit_unconfirmed_skylight_cleared"}), stderr=""),
                 )[1],
             ), \
             mock.patch.object(adapters, "_resolve_caller_session_title", return_value="AgentSynapse"):
            r_ok2 = bus.send_message(
                f"agy:{self.agy_sess}", "retry handle sync body",
                caller_spec=f"codex:{self.codex_sess}", mode="app", conversation_id=cid, no_flash=True,
                idempotency_key="idem-sync-check",
            )
        self.assertTrue(r_ok2["receiptVerified"])
        conv_sync = conv_mod.get_conversation(cid)
        self.assertEqual(len(conv_sync["messages"]), 1)
        self.assertEqual(conv_sync["messages"][0]["taskId"], r_ok2["receiptId"])
        self.assertTrue(conv_sync["messages"][0]["receiptVerified"])

        # 6e) 对话内 prepared 派单被 cancel 后，所属时间线的 dispatchMessageId 必须同步为 cancelled（修复旧 4090b2fb 不一致）
        p_can = bus.prepare(
            f"codex:{self.codex_sess}", f"agy:{self.agy_sess}", "cancel sync dispatch",
            conversation_id=cid,
        )
        bus.cancel_task(p_can["task"])
        conv_after_cancel = conv_mod.get_conversation(cid)
        disp_msg = next(m for m in conv_after_cancel["messages"] if m.get("taskId") == p_can["task"])
        self.assertEqual(disp_msg["status"], "cancelled")
        self.assertEqual(disp_msg["deliveryState"], "cancelled")
        self.assertEqual(disp_msg["receiptDetail"], "task_cancelled")

        # 6f) 裸 submit_unconfirmed 与 rpc_response_lost 无带通道清空证明 -> 绝不误签外部同文
        for bare_detail, step_no in (("submit_unconfirmed", 75), ("rpc_response_lost", 76)):
            with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
                 mock.patch.object(
                     adapters, "_run",
                     return_value=subprocess.CompletedProcess([], 1, stdout=json.dumps({"ok": False, "detail": bare_detail}), stderr=""),
                 ), \
                 mock.patch.object(adapters, "send_macos_notification", return_value=False), \
                 mock.patch.object(adapters, "_resolve_caller_session_title", return_value="AgentSynapse"):
                s_bare = bus.send_message(
                    f"agy:{self.agy_sess}", f"bare-{bare_detail}",
                    caller_spec=f"codex:{self.codex_sess}", mode="app", no_flash=True,
                )
            self.assertEqual(s_bare["deliveryState"], "submitted_unconfirmed")
            self.assertFalse(s_bare["receiptVerified"])
            self._append_agy_user(step_no, f"bare-{bare_detail}")
            rec_bare = bus.wake_retry(s_bare["receiptId"])
            self.assertFalse(rec_bare["receiptVerified"])
            self.assertEqual(rec_bare["receiptDetail"], "unproven_submit_cannot_claim_external_match")

    def test_r10_startup_recovery_ownership_and_timeline_sync(self) -> None:
        """启动恢复与手动复核统一守卫：无有效提交证明绝不认领外部同文，带通道清空证明迟到实收时同步 task 与对话时间线。"""
        cx = f"codex:{self.codex_sess}"
        ag = f"agy:{self.agy_sess}"
        step = 100
        for case in ("unconfirmed", "rpc_lost", "timeout", "no_submit", "late"):
            for mode in ("retry", "startup"):
                with self.subTest(case=case, mode=mode):
                    step += 1
                    cur_step = step

                    def fake_run(cmd: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
                        body = cmd[cmd.index("--text") + 1]
                        if cmd[cmd.index("--app") + 1] == "Antigravity":
                            self._append_agy_user(cur_step, body)
                            return subprocess.CompletedProcess(
                                cmd, 1, stdout=json.dumps({"ok": False, "detail": "submit_unconfirmed_skylight_cleared"}), stderr="",
                            )
                        if case == "timeout":
                            raise subprocess.TimeoutExpired(cmd, timeout)
                        tag = {
                            "unconfirmed": "submit_unconfirmed",
                            "rpc_lost": "rpc_response_lost",
                            "no_submit": "write_unverified_user_input_detected",
                            "late": "submit_unconfirmed_skylight_cleared",
                        }[case]
                        return subprocess.CompletedProcess(cmd, 1, stdout=json.dumps({"ok": False, "detail": tag}), stderr="")

                    with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
                         mock.patch.object(adapters, "_run", side_effect=fake_run) as drv, \
                         mock.patch.object(adapters, "send_macos_notification", return_value=False), \
                         mock.patch.object(adapters, "_resolve_caller_session_title", return_value="AgentSynapse"):
                        prep = bus.prepare(cx, ag, f"body-{case}-{mode}", wake_mode="app", new_conversation=True, no_flash=True)
                        tid = prep["task"]
                        sent = bus.send_message(ag, prep["marker"] + f"body-{case}-{mode}", caller_spec=cx, mode="app", no_flash=True)
                        self.assertTrue(sent["receiptVerified"])
                        self._append_agy_reply(cur_step + 1, f"DONE_{case}_{mode}")
                        step += 1
                        self.assertEqual(bus.confirm(tid, caller_spec=cx, no_launch=True)["status"], "watching")
                        bus.watch(tid, settle_map={"stop": 0.01, "error": 0.01, "interrupted": 0.01})
                        task_before = bus.load_task(tid)
                        calls_before = drv.call_count
                        self._append_codex_user(task_before["lastWakeMessage"])
                        if mode == "startup":
                            rec = bus.recover_tasks(source="startup")
                            self.assertEqual(rec["errors"], [])
                        else:
                            bus.wake_retry(tid)
                        task_after = bus.load_task(tid)
                        cv = conv_mod.get_conversation(prep["conversationId"], viewer_agent="agy", viewer_session=self.agy_sess)
                        wmsg = next(m for m in cv["messages"] if m.get("messageId") == task_after["wakeMessageId"])
                        self.assertEqual(drv.call_count, calls_before)
                        if case == "late":
                            self.assertTrue(task_after["receiptVerified"])
                            self.assertTrue(wmsg["receiptVerified"])
                            self.assertEqual(task_after["status"], "woken")
                            self.assertEqual(wmsg["status"], "woken")
                        else:
                            self.assertFalse(task_after["receiptVerified"])
                            self.assertFalse(wmsg["receiptVerified"])

    def test_r10_cold_start_host_identity_and_proof_guards(self) -> None:
        """冷启动宿主与就绪证明门禁：错宿主/缺 PID/缺 focusStolen/未就绪/非零退出均零写入，仅完整可信同宿主放行一次。"""
        step = 200
        for case in ("ready", "not_ready", "stolen", "missing_ready", "missing_focus", "missing_both_bundles", "both_same_other_bundle", "wrong_app", "missing_pid", "bad_result"):
            with self.subTest(case=case):
                step += 1
                cur_step = step
                calls: list[str] = []
                written: list[str] = []

                def fake_cold(cmd: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
                    calls.append(cmd[1])
                    if cmd[1] == "bg-send" and len(calls) == 1:
                        return subprocess.CompletedProcess(
                            cmd, 1, stdout=json.dumps({"ok": False, "action": "bg-send", "detail": "app_not_running", "app": "Antigravity"}), stderr="",
                        )
                    if cmd[1] == "launch-app":
                        r: dict[str, Any] = {
                            "ok": True, "action": "launch-app", "app": "Antigravity", "pid": 88881,
                            "launched": True, "alreadyRunning": False, "windowCount": 1,
                            "composerReady": True, "focusStolen": False, "activationObserved": False,
                            "expectedBundleId": "com.google.antigravity", "observedBundleId": "com.google.antigravity",
                            "frontmostBefore": "ChatGPT", "frontmostAfter": "ChatGPT",
                            "detail": "launched_composer_ready",
                        }
                        rc = 0
                        if case == "stolen":
                            r.update(focusStolen=True, frontmostAfter="Antigravity")
                        elif case == "missing_focus":
                            del r["focusStolen"]
                        elif case == "missing_both_bundles":
                            del r["expectedBundleId"]
                            del r["observedBundleId"]
                        elif case == "both_same_other_bundle":
                            r["expectedBundleId"] = "org.fixture.other"
                            r["observedBundleId"] = "org.fixture.other"
                        elif case == "not_ready":
                            r["composerReady"] = False
                        elif case == "missing_ready":
                            del r["composerReady"]
                        elif case == "wrong_app":
                            r["app"] = "Elsewhere"
                        elif case == "missing_pid":
                            del r["pid"]
                        elif case == "bad_result":
                            rc = 1
                        return subprocess.CompletedProcess(cmd, rc, stdout=json.dumps(r), stderr="")
                    body = cmd[cmd.index("--text") + 1]
                    written.append(body)
                    self._append_agy_user(cur_step, body)
                    return subprocess.CompletedProcess(
                        cmd, 1, stdout=json.dumps({"ok": False, "action": "bg-send", "detail": "submit_unconfirmed_skylight_cleared", "app": "Antigravity", "pid": 88881}), stderr="",
                    )

                with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
                     mock.patch.object(adapters, "_run", side_effect=fake_cold), \
                     mock.patch.object(adapters, "_resolve_caller_session_title", return_value="AgentSynapse"), \
                     mock.patch.object(adapters, "send_macos_notification", return_value=False):
                    res = bus.send_message(
                        f"agy:{self.agy_sess}", f"cold-guard-{case}",
                        caller_spec=f"codex:{self.codex_sess}", mode="app", no_flash=True, launch_if_closed=True,
                    )
                if case == "ready":
                    self.assertEqual(calls, ["bg-send", "launch-app", "bg-send"])
                    self.assertEqual(len(written), 1)
                    self.assertTrue(res["receiptVerified"])
                else:
                    self.assertEqual(calls, ["bg-send", "launch-app"])
                    self.assertEqual(written, [])
                    self.assertFalse(res["receiptVerified"])

    def test_r10_one_way_notification_direction_sink_isolation_and_targeted_withdrawal(self) -> None:
        """单向通知箭头方向修正、测试通知 sink 全链路隔离（含 osascript 兜底）、同次投递唯一 ID 去重与迟到实收定向撤回。"""
        cx = f"codex:{self.codex_sess}"
        ag = f"agy:{self.agy_sess}"
        sink = self.root / "isolated-notifications.jsonl"

        def read_sink() -> list[dict[str, Any]]:
            if not sink.is_file():
                return []
            return [json.loads(line) for line in sink.read_text(encoding="utf-8").splitlines() if line.strip()]

        # 1) 单向发送（agy -> codex 与 codex -> agy 与 cli -> claude）副标题方向必须为 发送方 → 收件人，绝不出现收件人 → 收件人，
        #    同时测试通知在 SYNAPSE_NOTIFICATION_SINK 下全程不触发 synapse-gui notify 或 /usr/bin/osascript（不按正文特判）
        cfg_mod.set_wake_mode("codex", "notify")
        cfg_mod.set_wake_mode("agy", "notify")
        cfg_mod.set_wake_mode("claude", "notify")
        with mock.patch.dict(os.environ, {"SYNAPSE_NOTIFICATION_SINK": str(sink)}), \
             mock.patch.object(adapters, "find_gui_bin", return_value=None), \
             mock.patch.object(adapters, "_run", side_effect=AssertionError("osascript_or_gui_must_not_run_in_sink_mode")), \
             mock.patch.object(adapters, "_resolve_caller_session_title", side_effect=lambda a, s: {"agy": "AgentSynapse", "codex": "CodexMain"}.get(a, "")):
            r_ag_to_cx = bus.send_message(cx, "hello codex", caller_spec=ag, mode="notify", new_conversation=True)
            r_cx_to_ag = bus.send_message(ag, "hello agy", caller_spec=cx, mode="notify", conversation_id=r_ag_to_cx["conversationId"])
            r_cli_to_cl = bus.send_message("claude:probe-s1", "hello claude", caller_spec="cli:local", mode="notify")
        cfg_mod.set_wake_mode("codex", "app")
        cfg_mod.set_wake_mode("agy", "app")
        self.assertEqual(r_ag_to_cx["status"], "notified")
        self.assertEqual(r_cx_to_ag["status"], "notified")
        self.assertEqual(r_cli_to_cl["status"], "notified")
        # 显式 notify 绝不设置 fallbackNotificationId
        self.assertNotIn("fallbackNotificationId", r_ag_to_cx)
        events = read_sink()
        self.assertEqual(len(events), 3)
        self.assertEqual(events[0]["subtitle"], "agy（AgentSynapse） → codex（CodexMain）")
        self.assertEqual(events[1]["subtitle"], "codex（CodexMain） → agy（AgentSynapse）")
        self.assertEqual(events[2]["subtitle"], "cli → claude")
        self.assertTrue(events[0]["notificationId"].startswith("synapse-explicit-"))
        self.assertTrue(events[1]["notificationId"].startswith("synapse-explicit-"))
        # 显式通知 ID 绝不允许被 dismiss_macos_notification 撤回
        with mock.patch.dict(os.environ, {"SYNAPSE_NOTIFICATION_SINK": str(sink)}):
            self.assertFalse(adapters.dismiss_macos_notification(events[0]["notificationId"]))
        self.assertEqual(len(read_sink()), 3)

        # 2) 单向桌面发送首次未确认发出临时兜底（正确箭头 + 唯一 synapse-fallback-* ID），
        #    迟到实收前绝不撤回；迟到权威实收后仅撤回该次兜底，且重复复核不重复撤回；
        #    另一条未确认单向发送与显式通知均不被波及。
        sink.unlink(missing_ok=True)
        with mock.patch.dict(os.environ, {"SYNAPSE_NOTIFICATION_SINK": str(sink)}), \
             mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             mock.patch.object(
                 adapters, "_run",
                 side_effect=lambda cmd, timeout=30: (
                     subprocess.CompletedProcess(
                         cmd, 1, stdout=json.dumps({"ok": False, "detail": "submit_unconfirmed_skylight_cleared"}), stderr=""
                     )
                     if cmd[1] == "bg-send"
                     else (_ for _ in ()).throw(AssertionError(f"unexpected gui call in sink mode: {cmd}"))
                 ),
             ), \
             mock.patch.object(adapters, "_resolve_caller_session_title", side_effect=lambda a, s: {"agy": "AgentSynapse", "codex": "CodexMain"}.get(a, "")):
            s1 = bus.send_message(cx, "late-receipt-one-way-1", caller_spec=ag, mode="app", no_flash=True)
            s2 = bus.send_message(cx, "still-unconfirmed-one-way-2", caller_spec=ag, mode="app", no_flash=True)
            # 另一条裸 submit_unconfirmed（无提交证明）
            with mock.patch.object(
                adapters, "_run",
                return_value=subprocess.CompletedProcess(["bg-send"], 1, stdout=json.dumps({"ok": False, "detail": "submit_unconfirmed"}), stderr=""),
            ):
                s_unp = bus.send_message(cx, "unproven-bare-one-way", caller_spec=ag, mode="app", no_flash=True)

            self.assertFalse(s1["receiptVerified"])
            self.assertTrue(str(s1.get("fallbackNotificationId") or "").startswith(f"synapse-fallback-{s1['receiptId']}-"))
            self.assertTrue(str(s2.get("fallbackNotificationId") or "").startswith(f"synapse-fallback-{s2['receiptId']}-"))
            self.assertNotEqual(s1["fallbackNotificationId"], s2["fallbackNotificationId"])
            ev_before = read_sink()
            self.assertEqual(len(ev_before), 3)
            self.assertTrue(all(e["action"] == "notify" for e in ev_before))
            self.assertTrue(all(e["subtitle"] == "agy（AgentSynapse） → codex（CodexMain）" for e in ev_before))

            # 未落盘前复核 s1 -> 仍未确认 -> 零撤回
            r_pre = bus.wake_retry(s1["receiptId"])
            self.assertFalse(r_pre["receiptVerified"])
            self.assertEqual(len([e for e in read_sink() if e["action"] == "dismiss"]), 0)

            # 无提交证明的 s_unp 即使外部出现同文 -> 仍未确认 -> 零撤回
            self._append_codex_user("unproven-bare-one-way")
            r_unp = bus.wake_retry(s_unp["receiptId"])
            self.assertFalse(r_unp["receiptVerified"])
            self.assertEqual(len([e for e in read_sink() if e["action"] == "dismiss"]), 0)

            # s1 迟到权威实收 -> 仅撤回 s1 的 fallbackNotificationId，且再次复核不重复撤回
            self._append_codex_user("late-receipt-one-way-1")
            r_ok = bus.wake_retry(s1["receiptId"])
            self.assertTrue(r_ok["receiptVerified"])
            r_ok_again = bus.wake_retry(s1["receiptId"])
            self.assertTrue(r_ok_again["receiptVerified"])
            dismisses = [e for e in read_sink() if e["action"] == "dismiss"]
            self.assertEqual(len(dismisses), 1)
            self.assertEqual(dismisses[0]["notificationId"], s1["fallbackNotificationId"])
            self.assertNotEqual(dismisses[0]["notificationId"], s2["fallbackNotificationId"])

        # 3) 任务回传迟到权威实收（启动恢复 startup 路径）只撤回该次投递的临时兜底，
        #    同任务前一次投递的兜底 ID 与其他任务通知不受影响；且任务回传箭头保持 target → caller。
        sink.unlink(missing_ok=True)
        with mock.patch.dict(os.environ, {"SYNAPSE_NOTIFICATION_SINK": str(sink)}), \
             mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             mock.patch.object(adapters, "_resolve_caller_session_title", side_effect=lambda a, s: {"agy": "AgentSynapse", "codex": "CodexMain"}.get(a, "")):
            prep = bus.prepare(cx, ag, "task-wake-withdraw", wake_mode="app", new_conversation=True, no_flash=True)
            tid = prep["task"]
            self._append_agy_user(260, prep["marker"] + "task-wake-withdraw")
            from tests._dispatch_fixture import mark_fixture_dispatched
            mark_fixture_dispatched(prep, "task-wake-withdraw")
            self.assertEqual(bus.confirm(tid, caller_spec=cx, no_launch=True)["status"], "watching")
            self._append_agy_reply(261, "TASK_DONE_FOR_WITHDRAW")

            # 首次投递尝试（attempt 1）：键鼠活跃 deferred_busy -> 发出 att1 临时兜底
            with mock.patch.object(
                adapters, "_run",
                return_value=subprocess.CompletedProcess(["bg-send"], 1, stdout=json.dumps({"ok": False, "detail": "deferred_busy"}), stderr=""),
            ):
                bus.watch(tid, settle_map={"stop": 0.01, "error": 0.01, "interrupted": 0.01})
            t_att1 = bus.load_task(tid)
            fb_att1 = t_att1["fallbackNotificationId"]
            self.assertTrue(fb_att1.startswith(f"synapse-fallback-{tid}-"))

            # 第二次投递尝试（attempt 2）：submit_unconfirmed_skylight_cleared -> 发出新 ID att2 临时兜底
            with mock.patch.object(
                adapters, "_run",
                return_value=subprocess.CompletedProcess(["bg-send"], 1, stdout=json.dumps({"ok": False, "detail": "submit_unconfirmed_skylight_cleared"}), stderr=""),
            ):
                bus.wake_retry(tid)
            t_att2 = bus.load_task(tid)
            fb_att2 = t_att2["fallbackNotificationId"]
            self.assertTrue(fb_att2.startswith(f"synapse-fallback-{tid}-"))
            self.assertNotEqual(fb_att1, fb_att2)
            ev_t = read_sink()
            self.assertEqual(ev_t[-1]["subtitle"], "agy（AgentSynapse） → codex（CodexMain）")

            # 启动恢复迟到实收 -> 仅撤回 att2，不误撤 att1
            self._append_codex_user(t_att2["lastWakeMessage"])
            rec = bus.recover_tasks(source="startup")
            self.assertEqual(rec["errors"], [])
            t_final = bus.load_task(tid)
            self.assertTrue(t_final["receiptVerified"])
            self.assertEqual(t_final.get("fallbackNotificationDismissedId"), fb_att2)
            dismisses_t = [e for e in read_sink() if e["action"] == "dismiss"]
            self.assertEqual([d["notificationId"] for d in dismisses_t], [fb_att2])

    def test_r10_followup_compact_wake_and_interrupted_residue_protections(self) -> None:
        """精简自动回传（<=80 UTF-16 单元，保留来源/任务号/只读提取与权限校验）及写前冲突/写中中断正反例。"""
        from tests._dispatch_fixture import mark_fixture_dispatched

        cx = f"codex:{self.codex_sess}"
        ag = f"agy:{self.agy_sess}"
        sink = self.root / "followup-wake-sink.jsonl"

        # 1) 单任务精简自动回传：长度 <= 80 UTF-16 单元、含来源与完整 32 位任务号及 synapse result、不含外部回复正文
        prep = bus.prepare(cx, ag, "followup compact wake", wake_mode="app", new_conversation=True, no_flash=True)
        tid = prep["task"]
        self._append_agy_user(310, prep["marker"] + "followup compact wake")
        mark_fixture_dispatched(prep, "followup compact wake")
        self.assertEqual(bus.confirm(tid, caller_spec=cx, no_launch=True)["status"], "watching")
        secret_reply = "SECRET_EXTERNAL_REPLY_NEVER_EMBEDDED_IN_WAKE_NOTICE"
        self._append_agy_reply(311, secret_reply)

        sent_texts: list[str] = []

        def fake_ok(cmd: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
            self.assertEqual(cmd[1], "bg-send")
            body = cmd[cmd.index("--text") + 1]
            sent_texts.append(body)
            self._append_codex_user(body)
            return subprocess.CompletedProcess(
                cmd, 1, stdout=json.dumps({"ok": False, "detail": "submit_unconfirmed_skylight_cleared"}), stderr="",
            )

        with mock.patch.dict(os.environ, {"SYNAPSE_NOTIFICATION_SINK": str(sink)}), \
             mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             mock.patch.object(adapters, "_run", side_effect=fake_ok), \
             mock.patch.object(adapters, "_resolve_caller_session_title", return_value="CodexMain"):
            bus.watch(tid, settle_map={"stop": 0.01, "error": 0.01, "interrupted": 0.01})

        self.assertEqual(len(sent_texts), 1)
        wake_body = sent_texts[0]
        self.assertLessEqual(len(wake_body.encode("utf-16-le")) // 2, 80)
        self.assertIn("agy", wake_body)
        self.assertIn(f"synapse result {tid}", wake_body)
        self.assertNotIn(secret_reply, wake_body)
        st_ok = bus.load_task(tid)
        self.assertTrue(st_ok["receiptVerified"])
        self.assertEqual(st_ok["status"], "woken")
        # 保留权限校验与只读原结果提取
        self.assertEqual(bus.result_of(tid, caller_spec=cx)["text"], secret_reply)
        with self.assertRaisesRegex(PermissionError, "wrong_owner"):
            bus.result_of(tid, caller_spec="codex:00000000-0000-4000-8000-000000000099")

        # 2) 反例：写中中断（write_unverified_user_input_detected / chunk_overwrite_detected）
        #    绝不误认成功、绝不盲重发、绝不认领外部同文、绝不改走 CLI/queue，但原结果仍可权限校验只读提取
        for idx, err_det in enumerate(("write_unverified_user_input_detected", "chunk_overwrite_detected"), start=1):
            with self.subTest(err_det=err_det):
                p_int = bus.prepare(cx, ag, f"interrupted-{idx}", wake_mode="app", new_conversation=True, no_flash=True)
                tid_i = p_int["task"]
                self._append_agy_user(320 + idx * 2, p_int["marker"] + f"interrupted-{idx}")
                mark_fixture_dispatched(p_int, f"interrupted-{idx}")
                bus.confirm(tid_i, caller_spec=cx, no_launch=True)
                self._append_agy_reply(321 + idx * 2, f"ORIGINAL_REPLY_{idx}")

                calls_i: list[list[str]] = []

                def fake_int(cmd: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
                    calls_i.append(list(cmd))
                    return subprocess.CompletedProcess(
                        cmd, 1, stdout=json.dumps({"ok": False, "detail": err_det}), stderr="",
                    )

                with mock.patch.dict(os.environ, {"SYNAPSE_NOTIFICATION_SINK": str(sink)}), \
                     mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
                     mock.patch.object(adapters, "_run", side_effect=fake_int), \
                     mock.patch.object(adapters, "_resolve_caller_session_title", return_value="CodexMain"):
                    bus.watch(tid_i, settle_map={"stop": 0.01, "error": 0.01, "interrupted": 0.01})
                    t_i = bus.load_task(tid_i)
                    self.assertFalse(t_i["receiptVerified"])
                    self.assertFalse(t_i["submitObserved"])
                    self.assertFalse(t_i["autoResendAllowed"])
                    self.assertEqual(t_i["deliveryState"], "submitted_unconfirmed")
                    self.assertEqual([c[1] for c in calls_i], ["bg-send"])
                    # 外部出现同文后手动复核与启动恢复均绝不认领、绝不重发
                    self._append_codex_user(t_i["lastWakeMessage"])
                    bus.wake_retry(tid_i)
                    bus.recover_tasks(source="startup")
                    self.assertEqual(len(calls_i), 1)
                    self.assertFalse(bus.load_task(tid_i)["receiptVerified"])
                    self.assertEqual(bus.result_of(tid_i, caller_spec=cx)["text"], f"ORIGINAL_REPLY_{idx}")

        # 3) 写前冲突（deferred_busy）：0 写入退避且冲突解除后安全重试成功
        p_pre = bus.prepare(cx, ag, "prewrite-conflict", wake_mode="app", new_conversation=True, no_flash=True)
        tid_p = p_pre["task"]
        self._append_agy_user(340, p_pre["marker"] + "prewrite-conflict")
        mark_fixture_dispatched(p_pre, "prewrite-conflict")
        bus.confirm(tid_p, caller_spec=cx, no_launch=True)
        self._append_agy_reply(341, "PREWRITE_RETRY_OK")
        attempt_no = 0

        def fake_pre_then_ok(cmd: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
            nonlocal attempt_no
            attempt_no += 1
            if attempt_no == 1:
                return subprocess.CompletedProcess(
                    cmd, 1, stdout=json.dumps({"ok": False, "detail": "deferred_busy"}), stderr="",
                )
            body = cmd[cmd.index("--text") + 1]
            self._append_codex_user(body)
            return subprocess.CompletedProcess(
                cmd, 1, stdout=json.dumps({"ok": False, "detail": "submit_unconfirmed_skylight_cleared"}), stderr="",
            )

        with mock.patch.dict(os.environ, {"SYNAPSE_NOTIFICATION_SINK": str(sink)}), \
             mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             mock.patch.object(adapters, "_run", side_effect=fake_pre_then_ok), \
             mock.patch.object(adapters, "_resolve_caller_session_title", return_value="CodexMain"):
            bus.watch(tid_p, settle_map={"stop": 0.01, "error": 0.01, "interrupted": 0.01})
            t_p1 = bus.load_task(tid_p)
            self.assertEqual(t_p1["status"], "deferred_busy")
            self.assertEqual(t_p1["deliveryState"], "deferred")
            self.assertTrue(t_p1["autoResendAllowed"])
            r_p2 = bus.wake_retry(tid_p)
            self.assertTrue(r_p2["receiptVerified"])
            self.assertEqual(r_p2["status"], "woken")

    def test_r10_followup_dismiss_failure_retries_across_one_way_task_and_recovery(self) -> None:
        """单向、任务手动复核、启动恢复三处撤回失败后不记已撤回，保持实收且不重发正文，下次复核以同 ID 重试成功，成功后再查不再重调。"""
        from tests._dispatch_fixture import mark_fixture_dispatched

        cx = f"codex:{self.codex_sess}"
        ag = f"agy:{self.agy_sess}"

        def run_scenario(kind: str) -> None:
            calls: list[list[str]] = []
            dismiss_attempts: dict[str, int] = {}

            def fake_gui(cmd: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
                calls.append(list(cmd))
                action = cmd[1]
                if action == "bg-send":
                    return subprocess.CompletedProcess(
                        cmd, 1, stdout=json.dumps({"ok": False, "detail": "submit_unconfirmed_skylight_cleared"}), stderr="",
                    )
                if action == "notify":
                    return subprocess.CompletedProcess(
                        cmd, 0, stdout=json.dumps({"ok": True, "action": "notify", "detail": "posted"}), stderr="",
                    )
                if action == "dismiss-notify":
                    nid = cmd[cmd.index("--id") + 1]
                    dismiss_attempts[nid] = dismiss_attempts.get(nid, 0) + 1
                    if dismiss_attempts[nid] == 1:
                        # 首次撤回失败（返回非零与 ok=false）
                        return subprocess.CompletedProcess(
                            cmd, 1, stdout=json.dumps({"ok": False, "action": "dismiss-notify", "detail": "notification_unavailable"}), stderr="",
                        )
                    return subprocess.CompletedProcess(
                        cmd, 0, stdout=json.dumps({"ok": True, "action": "dismiss-notify", "detail": "dismissed"}), stderr="",
                    )
                raise AssertionError(f"unexpected gui command: {cmd}")

            # 清理隔离 sink 环境变量以测试真实 _run -> dismiss-notify 生产分支（全程由 mock _run 隔离，零真实通知）
            with mock.patch.dict(os.environ, {"SYNAPSE_NOTIFICATION_SINK": "", "SYNAPSE_DISABLE_NOTIFICATIONS": ""}), \
                 mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
                 mock.patch.object(adapters, "_run", side_effect=fake_gui), \
                 mock.patch.object(adapters, "_resolve_caller_session_title", return_value="AgentSynapse"):
                if kind == "one_way":
                    s1 = bus.send_message(ag, "dismiss-retry-one-way-1", caller_spec=cx, mode="app", new_conversation=True, no_flash=True)
                    s2 = bus.send_message(ag, "dismiss-retry-one-way-other", caller_spec=cx, mode="app", new_conversation=True, no_flash=True)
                    fb1 = s1["fallbackNotificationId"]
                    fb2 = s2["fallbackNotificationId"]
                    self._append_agy_user(401, "dismiss-retry-one-way-1")
                    calls.clear()

                    # 第一次复核：实收 True，撤回失败 -> 不降级实收、不重发正文、不标已撤回
                    r1 = bus.wake_retry(s1["receiptId"])
                    self.assertTrue(r1["receiptVerified"])
                    self.assertEqual([c[1:] for c in calls], [["dismiss-notify", "--id", fb1]])
                    saved1 = json.loads((bus.dispatches_root() / s1["receiptId"] / "receipt.json").read_text(encoding="utf-8"))
                    self.assertFalse(saved1.get("fallbackNotificationDismissed", False))
                    calls.clear()

                    # 第二次复核：以同一 ID 重试撤回成功，仍不重发正文，不影响 s2
                    r2 = bus.wake_retry(s1["receiptId"])
                    self.assertTrue(r2["receiptVerified"])
                    self.assertEqual([c[1:] for c in calls], [["dismiss-notify", "--id", fb1]])
                    saved2 = json.loads((bus.dispatches_root() / s1["receiptId"] / "receipt.json").read_text(encoding="utf-8"))
                    self.assertTrue(saved2.get("fallbackNotificationDismissed"))
                    calls.clear()

                    # 第三次复核：已成功撤回，不再重复调用；s2 仍保留其 ID
                    r3 = bus.wake_retry(s1["receiptId"])
                    self.assertTrue(r3["receiptVerified"])
                    self.assertEqual(calls, [])
                    saved_other = json.loads((bus.dispatches_root() / s2["receiptId"] / "receipt.json").read_text(encoding="utf-8"))
                    self.assertEqual(saved_other.get("fallbackNotificationId"), fb2)
                    self.assertFalse(saved_other.get("fallbackNotificationDismissed", False))
                else:
                    step_base = 420 if kind == "task_retry" else 440
                    prep = bus.prepare(cx, ag, f"dismiss-retry-{kind}", wake_mode="app", new_conversation=True, no_flash=True)
                    tid = prep["task"]
                    self._append_agy_user(step_base, prep["marker"] + f"dismiss-retry-{kind}")
                    mark_fixture_dispatched(prep, f"dismiss-retry-{kind}")
                    bus.confirm(tid, caller_spec=cx, no_launch=True)
                    self._append_agy_reply(step_base + 1, f"DONE_{kind}")
                    bus.watch(tid, settle_map={"stop": 0.01, "error": 0.01, "interrupted": 0.01})
                    t0 = bus.load_task(tid)
                    fb_id = t0["fallbackNotificationId"]
                    self._append_codex_user(t0["lastWakeMessage"])
                    calls.clear()

                    def trigger() -> None:
                        if kind == "task_retry":
                            bus.wake_retry(tid)
                        else:
                            rec = bus.recover_tasks(source="startup")
                            self.assertEqual(rec["errors"], [])

                    # 首次收敛：实收 True，撤回失败 -> 保留 fallbackNotificationId、绝不降级实收或重发
                    trigger()
                    t1 = bus.load_task(tid)
                    self.assertTrue(t1["receiptVerified"])
                    self.assertEqual(t1["status"], "woken")
                    self.assertEqual(t1.get("fallbackNotificationId"), fb_id)
                    self.assertIsNone(t1.get("fallbackNotificationDismissedId"))
                    self.assertEqual([c[1:] for c in calls], [["dismiss-notify", "--id", fb_id]])
                    calls.clear()

                    # 第二次复核/恢复：以同一 ID 重试撤回成功，不重发正文
                    trigger()
                    t2 = bus.load_task(tid)
                    self.assertTrue(t2["receiptVerified"])
                    self.assertEqual(t2["status"], "woken")
                    self.assertIsNone(t2.get("fallbackNotificationId"))
                    self.assertEqual(t2.get("fallbackNotificationDismissedId"), fb_id)
                    self.assertEqual([c[1:] for c in calls], [["dismiss-notify", "--id", fb_id]])
                    calls.clear()

                    # 第三次复核/恢复：零额外调用
                    trigger()
                    self.assertEqual(calls, [])

        for sc in ("one_way", "task_retry", "startup_recovery"):
            with self.subTest(scenario=sc):
                run_scenario(sc)

    def test_r10_residue_matrix_attachment_session_and_same_draft_guards(self) -> None:
        """残文专项生产回传路径矩阵：覆盖同文草稿退避、附件与会话变更中止、失败与恢复绝不自动重发或误认外部同文。"""
        from tests._dispatch_fixture import mark_fixture_dispatched

        cx = f"codex:{self.codex_sess}"
        ag = f"agy:{self.agy_sess}"
        sink = self.root / "residue-matrix-sink.jsonl"

        cases = [
            ("preflight_draft_not_empty", "deferred_draft", "deferred", True),
            ("preflight_draft_has_attachments", "deferred_draft", "deferred", True),
            ("preflight_session_not_matched", "deferred_window_mismatch", "deferred", True),
            ("write_unverified_attachments_changed", "deferred_no_flash", "submitted_unconfirmed", False),
            ("write_unverified_session_changed", "deferred_no_flash", "submitted_unconfirmed", False),
            ("text_truncated_or_mismatch", "deferred_no_flash", "submitted_unconfirmed", False),
        ]
        for idx, (detail, exp_status, exp_delivery, exp_resend) in enumerate(cases, start=1):
            with self.subTest(detail=detail):
                prep = bus.prepare(cx, ag, f"residue-case-{idx}", wake_mode="app", new_conversation=True, no_flash=True)
                tid = prep["task"]
                self._append_agy_user(500 + idx * 2, prep["marker"] + f"residue-case-{idx}")
                mark_fixture_dispatched(prep, f"residue-case-{idx}")
                bus.confirm(tid, caller_spec=cx, no_launch=True)
                self._append_agy_reply(501 + idx * 2, f"RESIDUE_REPLY_{idx}")

                calls_c: list[list[str]] = []

                def fake_case(cmd: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
                    calls_c.append(list(cmd))
                    return subprocess.CompletedProcess(
                        cmd, 1, stdout=json.dumps({"ok": False, "detail": detail}), stderr="",
                    )

                with mock.patch.dict(os.environ, {"SYNAPSE_NOTIFICATION_SINK": str(sink)}), \
                     mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
                     mock.patch.object(adapters, "_run", side_effect=fake_case), \
                     mock.patch.object(adapters, "_resolve_caller_session_title", return_value="CodexMain"):
                    bus.watch(tid, settle_map={"stop": 0.01, "error": 0.01, "interrupted": 0.01})
                    t_cur = bus.load_task(tid)
                    self.assertEqual(t_cur["status"], exp_status)
                    self.assertEqual(t_cur["deliveryState"], exp_delivery)
                    self.assertFalse(t_cur["receiptVerified"])
                    self.assertEqual(bool(t_cur["autoResendAllowed"]), exp_resend)
                    self.assertEqual([c[1] for c in calls_c], ["bg-send"])
                    # 外部同文出现后：写前退避与写中中断均绝不误认外部同文；写中中断在 wake_retry 与 startup 恢复下均零自动重发
                    self._append_codex_user(t_cur["lastWakeMessage"])
                    bus.recover_tasks(source="startup")
                    self.assertFalse(bus.load_task(tid)["receiptVerified"])
                    if not exp_resend:
                        bus.wake_retry(tid)
                        self.assertEqual(len(calls_c), 1)
                        self.assertFalse(bus.load_task(tid)["receiptVerified"])
                    self.assertEqual(bus.result_of(tid, caller_spec=cx)["text"], f"RESIDUE_REPLY_{idx}")


if __name__ == "__main__":
    unittest.main()
