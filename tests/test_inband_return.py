"""R10 后续回归：原 App 会话等待请求内直接返回终答（returnVia=inline + result waitSeconds）。"""
from __future__ import annotations

import io
import json
import math
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from synapse import adapters, bus, cli, config as cfg_mod, conversations as conv_mod, mcp_server, protocol


def _write_agy_transcript(brain_dir: Path, session_id: str, rows: list[dict]) -> Path:
    tpath = brain_dir / session_id / ".system_generated" / "logs" / "transcript_full.jsonl"
    tpath.parent.mkdir(parents=True, exist_ok=True)
    with tpath.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    return tpath


def _append_agy_row(tpath: Path, row: dict) -> None:
    with tpath.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


class TestInBandResultReturn(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="synapse-inband-")
        self.root = Path(self._td.name)
        self.syn_home = self.root / "synapse-home"
        self.syn_home.mkdir(mode=0o700, parents=True)
        self.brain = self.root / "agy-brain"
        self.codex_home = self.root / "codex-home"
        self.codex_home.mkdir(parents=True)
        self.notify_sink = self.root / "notify-sink.jsonl"

        self.caller_session = "019f0001-0000-7000-8000-000000000d53"
        self.caller_spec = f"codex:{self.caller_session}"
        self.target_session = "ee000002-0000-4000-8000-000000000336"
        self.target_spec = f"agy:{self.target_session}"

        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "SYNAPSE_HOME": str(self.syn_home),
                "AGY_BRAIN_DIR": str(self.brain),
                "CODEX_HOME": str(self.codex_home),
                "SYNAPSE_DISABLE_LAUNCHCTL": "1",
                "SYNAPSE_SETTLE_SECONDS": "0.05",
                "SYNAPSE_NOTIFICATION_SINK": str(self.notify_sink),
                "CODEX_THREAD_ID": "",
                "ANTIGRAVITY_CONVERSATION_ID": "",
                "ZCODE_SESSION_ID": "",
                "CLAUDE_SESSION_ID": "",
            },
            clear=False,
        )
        self._env_patch.start()
        # 显式配置 codex & agy 均走原 App 会话（不改动真实用户配置）
        cfg = cfg_mod.default_config()
        cfg["agentWakeModes"]["codex"] = "app"
        cfg["agentWakeModes"]["agy"] = "app"
        cfg["agentApps"]["codex"] = "ChatGPT"
        cfg["agentApps"]["agy"] = "Antigravity"
        cfg_mod.save_config(cfg)

        self.tpath = _write_agy_transcript(
            self.brain,
            self.target_session,
            [
                {
                    "step_index": 1,
                    "type": "USER_INPUT",
                    "source": "USER_EXPLICIT",
                    "status": "DONE",
                    "content": "<USER_REQUEST>\ninitial prompt\n</USER_REQUEST>",
                },
                {
                    "step_index": 2,
                    "type": "PLANNER_RESPONSE",
                    "source": "MODEL",
                    "status": "DONE",
                    "content": "initial reply",
                },
            ],
        )

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._td.cleanup()

    def _mock_target_send_and_spy_caller(self, *, next_step: int = 10):
        """拦截 adapters.wake_caller：仅允许向目标 agy 发送原派单正文并写入目标 transcript，
        同时记录发起端 codex 是否出现任何输入框动作、通知或 CLI/队列降级。"""
        counters = {
            "target_sends": 0,
            "caller_wake_calls": 0,
            "cli_or_queue_fallbacks": 0,
            "notifications": 0,
            "last_sent_text": "",
        }
        step_box = {"step": next_step}

        def fake_wake_caller(desc: dict, text: str) -> dict:
            t_agent = desc.get("targetAgent") or desc.get("callerAgent")
            t_sess = desc.get("targetSession") or desc.get("callerSession")
            if t_agent == "agy" and t_sess == self.target_session:
                counters["target_sends"] += 1
                counters["last_sent_text"] = text
                step = step_box["step"]
                step_box["step"] += 1
                _append_agy_row(
                    self.tpath,
                    {
                        "step_index": step,
                        "type": "USER_INPUT",
                        "source": "USER_EXPLICIT",
                        "status": "DONE",
                        "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>",
                    },
                )
                return {
                    "status": "woken",
                    "wakeChannel": "app_background_skylight",
                    "deliveryState": "delivered_verified",
                    "receiptVerified": True,
                    "receiptDetail": "authoritative_session_event_verified",
                    "receiptAnchor": step,
                    "submitObserved": True,
                    "autoResendAllowed": False,
                }
            counters["caller_wake_calls"] += 1
            if str(desc.get("resolvedWakeMode") or "") in {"cli", "codex_queue"}:
                counters["cli_or_queue_fallbacks"] += 1
            return {
                "status": "woken",
                "wakeChannel": "app_background_skylight",
                "deliveryState": "delivered_verified",
                "receiptVerified": True,
                "submitObserved": True,
            }

        def fake_notify(*args, **kwargs):
            counters["notifications"] += 1
            return True

        return counters, fake_wake_caller, fake_notify

    def _dispatch_inline_task(
        self,
        prompt: str,
        *,
        via: str = "cli",
        conversation_id: str | None = None,
        new_conversation: bool = False,
        next_step: int = 10,
    ) -> tuple[str, dict, dict]:
        counters, fake_wake, fake_notify = self._mock_target_send_and_spy_caller(next_step=next_step)
        with (
            mock.patch.object(adapters, "wake_caller", side_effect=fake_wake),
            mock.patch.object(adapters, "send_macos_notification", side_effect=fake_notify),
            mock.patch.object(bus, "launch_watcher", side_effect=AssertionError("must_not_launch_daemon")),
        ):
            if via == "mcp":
                p_resp = mcp_server.handle_rpc_message({
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "synapse_prepare",
                        "arguments": {
                            "from": self.caller_spec,
                            "to": self.target_spec,
                            "prompt": prompt,
                            "returnVia": "inline",
                            "newConversation": new_conversation,
                            **({"conversationId": conversation_id} if conversation_id else {}),
                        },
                    },
                })
                self.assertFalse(p_resp["result"]["isError"], p_resp)
                prep = json.loads(p_resp["result"]["content"][0]["text"])
                full_msg = prep["marker"] + prompt
                s_resp = mcp_server.handle_rpc_message({
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "synapse_send",
                        "arguments": {"from": self.caller_spec, "to": self.target_spec, "text": full_msg},
                    },
                })
                self.assertFalse(s_resp["result"]["isError"], s_resp)
                c_resp = mcp_server.handle_rpc_message({
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "synapse_confirm",
                        "arguments": {"task": prep["task"], "from": self.caller_spec},
                    },
                })
                self.assertFalse(c_resp["result"]["isError"], c_resp)
                conf = json.loads(c_resp["result"]["content"][0]["text"])
            else:
                with mock.patch.object(cli.sys, "stdin", io.StringIO(prompt)):
                    cli_args = ["prepare", "--from", self.caller_spec, "--to", self.target_spec, "--return-via", "inline"]
                    if new_conversation:
                        cli_args.append("--new-conversation")
                    if conversation_id:
                        cli_args.extend(["--conversation", conversation_id])
                    prep = cli.main(cli_args)
                full_msg = prep["marker"] + prompt
                cli.main(["send", "--from", self.caller_spec, "--to", self.target_spec, "--text", full_msg])
                conf = cli.main(["confirm", prep["task"], "--from", self.caller_spec])
        self.assertEqual(prep["returnVia"], "inline")
        self.assertEqual(conf["status"], "watching")
        self.assertEqual(counters["target_sends"], 1)
        self.assertEqual(counters["caller_wake_calls"], 0)
        self.assertEqual(counters["notifications"], 0)
        self.assertFalse(self.notify_sink.exists())
        return prep["task"], prep, counters

    def test_protocol_run_rejects_inline_and_invalid_return_via_and_keeps_wake_compat(self) -> None:
        # MCP 工具全集与 returnVia/waitSeconds schema 契约已归并至 test_r16_mcp_guidance_and_no_skill_e2e::test_01；
        # 此处专注验证 synapse_run 显式传 inline 或非法 returnVia 必须在任何协议调用前明确拒绝，且省略或显式传 wake 保持兼容。
        cfg = cfg_mod.load_config()
        cfg["agentWakeModes"]["opencode"] = "acp"
        cfg["acpCommands"]["opencode"] = ["fake-opencode-acp"]
        cfg_mod.save_config(cfg)
        try:
            with mock.patch.object(bus.acp_client, "execute_protocol_prompt", side_effect=AssertionError("protocol_must_not_run")) as m_exec:
                before_dirs = set(bus.dispatches_root().iterdir()) if bus.dispatches_root().is_dir() else set()
                for bad_run_rv, expected_err in [
                    ("inline", "inline_return_unsupported_for_protocol_run"),
                    ("INLINE", "inline_return_unsupported_for_protocol_run"),
                    (" inline ", "inline_return_unsupported_for_protocol_run"),
                    (False, "invalid_return_via"),
                    (True, "invalid_return_via"),
                    (None, "invalid_return_via"),
                    ("", "invalid_return_via"),
                    ("   ", "invalid_return_via"),
                    (0, "invalid_return_via"),
                    ("stream", "invalid_return_via"),
                ]:
                    resp = mcp_server.handle_rpc_message({
                        "jsonrpc": "2.0",
                        "id": 77,
                        "method": "tools/call",
                        "params": {
                            "name": "synapse_run",
                            "arguments": {"to": "opencode", "prompt": "hi", "returnVia": bad_run_rv},
                        },
                    })
                    self.assertTrue(resp["result"]["isError"], (bad_run_rv, resp))
                    err_obj = json.loads(resp["result"]["content"][0]["text"])
                    self.assertEqual(err_obj["error"], expected_err, bad_run_rv)
                    with self.assertRaisesRegex(ValueError, f"^{expected_err}$"):
                        bus.run_protocol_dispatch("opencode", "hi", return_via=bad_run_rv)
                self.assertEqual(m_exec.call_count, 0)
                after_dirs = set(bus.dispatches_root().iterdir()) if bus.dispatches_root().is_dir() else set()
                self.assertEqual(before_dirs, after_dirs)

            from types import SimpleNamespace
            fake_ok = SimpleNamespace(ok=True, transport="acp", text="PROTO_OK", session_id="s1", stop_reason="end_turn", returncode=0, error=None)
            with mock.patch.object(bus.acp_client, "execute_protocol_prompt", return_value=fake_ok) as m_ok:
                r_omit = mcp_server.handle_rpc_message({
                    "jsonrpc": "2.0",
                    "id": 78,
                    "method": "tools/call",
                    "params": {"name": "synapse_run", "arguments": {"to": "opencode", "prompt": "legacy ok"}},
                })
                self.assertFalse(r_omit["result"]["isError"], r_omit)
                r_wake = mcp_server.handle_rpc_message({
                    "jsonrpc": "2.0",
                    "id": 79,
                    "method": "tools/call",
                    "params": {"name": "synapse_run", "arguments": {"to": "opencode", "prompt": "explicit wake ok", "returnVia": "wake"}},
                })
                self.assertFalse(r_wake["result"]["isError"], r_wake)
                self.assertEqual(m_ok.call_count, 2)
        finally:
            cfg = cfg_mod.default_config()
            cfg["agentWakeModes"]["codex"] = "app"
            cfg["agentWakeModes"]["agy"] = "app"
            cfg_mod.save_config(cfg)

    def test_inline_e2e_cli_mcp_delayed_and_progress_done_with_running_bg(self) -> None:
        # 场景集合：正常、用户切入、已有草稿、已有附件、延迟结束、进度标 DONE 但后台任务仍在跑
        scenarios = [
            ("cli", "normal", False),
            ("mcp", "user_switched_in_with_draft_and_attachment", False),
            ("mcp", "progress_done_while_bg_running", True),
        ]
        step_cursor = 10
        for via, label, simulate_progress_done in scenarios:
            task_id, prep, counters = self._dispatch_inline_task(
                f"执行隔离场景 {label}",
                via=via,
                new_conversation=(label == "normal"),
                next_step=step_cursor,
            )
            step_cursor += 10
            expected_reply = f"FINAL_VERIFIED_REPLY_{label}"
            anchor_step = step_cursor - 10

            def target_worker(st_base: int = anchor_step, reply_txt: str = expected_reply, bg_mode: bool = simulate_progress_done) -> None:
                time.sleep(0.12)
                if bg_mode:
                    # 后台工具仍在 RUNNING 时，模型输出一条 status=DONE 的进度播报，绝不能提前截断返回
                    _append_agy_row(self.tpath, {
                        "step_index": st_base + 1,
                        "type": "PLANNER_RESPONSE",
                        "source": "MODEL",
                        "status": "DONE",
                        "content": "正在后台执行中…",
                        "tool_calls": [{"name": "run_command", "args": {}}],
                    })
                    _append_agy_row(self.tpath, {
                        "step_index": st_base + 2,
                        "type": "GENERIC",
                        "status": "RUNNING",
                        "content": "Tool is running as a background task with task id: bg-task-999",
                    })
                    _append_agy_row(self.tpath, {
                        "step_index": st_base + 3,
                        "type": "PLANNER_RESPONSE",
                        "source": "MODEL",
                        "status": "DONE",
                        "content": "进度已标 DONE 但后台仍在跑（非终答）",
                    })
                    time.sleep(0.18)
                    _append_agy_row(self.tpath, {
                        "step_index": st_base + 4,
                        "type": "SYSTEM_MESSAGE",
                        "status": "DONE",
                        "content": 'Task id "bg-task-999" finished with result: ok',
                    })
                    time.sleep(0.05)
                    _append_agy_row(self.tpath, {
                        "step_index": st_base + 5,
                        "type": "PLANNER_RESPONSE",
                        "source": "MODEL",
                        "status": "DONE",
                        "content": reply_txt,
                    })
                else:
                    _append_agy_row(self.tpath, {
                        "step_index": st_base + 1,
                        "type": "GENERIC",
                        "status": "DONE",
                        "content": "tool done",
                    })
                    time.sleep(0.08)
                    _append_agy_row(self.tpath, {
                        "step_index": st_base + 2,
                        "type": "PLANNER_RESPONSE",
                        "source": "MODEL",
                        "status": "DONE",
                        "content": reply_txt,
                    })

            th = threading.Thread(target=target_worker, daemon=True)
            th.start()

            with (
                mock.patch.object(adapters, "wake_caller", side_effect=AssertionError("must_not_touch_caller_composer")),
                mock.patch.object(adapters, "send_macos_notification", side_effect=AssertionError("must_not_notify")),
            ):
                if via == "mcp":
                    r_resp = mcp_server.handle_rpc_message({
                        "jsonrpc": "2.0",
                        "id": 9,
                        "method": "tools/call",
                        "params": {
                            "name": "synapse_result",
                            "arguments": {"task": task_id, "from": self.caller_spec, "waitSeconds": 5.0},
                        },
                    })
                    self.assertFalse(r_resp["result"]["isError"], r_resp)
                    res = json.loads(r_resp["result"]["content"][0]["text"])
                else:
                    res = cli.main(["result", task_id, "--from", self.caller_spec, "--wait", "5"])
            th.join(timeout=3)

            self.assertEqual(res["text"], expected_reply)
            self.assertEqual(res["returnVia"], "inline")
            self.assertEqual(res["deliveryState"], "returned_inline")
            self.assertEqual(res["wakeChannel"], "inline_result")
            self.assertIs(res["receiptVerified"], False)
            self.assertIs(res["inlineReturned"], True)
            self.assertIs(res["waiting"], False)
            self.assertIs(res["timedOut"], False)
            self.assertEqual(counters["target_sends"], 1)
            self.assertEqual(counters["caller_wake_calls"], 0)
            self.assertEqual(counters["cli_or_queue_fallbacks"], 0)
            self.assertEqual(counters["notifications"], 0)
            self.assertFalse(self.notify_sink.exists())

            saved = bus.load_task(task_id)
            self.assertEqual(saved["status"], "done")
            self.assertEqual(saved["deliveryState"], "returned_inline")
            self.assertIs(saved["receiptVerified"], False)
            self.assertNotEqual(saved.get("wakeChannel"), "app")
            if prep.get("conversationId"):
                c = conv_mod.get_conversation(prep["conversationId"])
                inline_msgs = [m for m in c["messages"] if m.get("kind") == "task_inline_result"]
                self.assertEqual(len(inline_msgs), 1)
                self.assertIs(inline_msgs[0]["receiptVerified"], False)
                self.assertEqual(inline_msgs[0]["deliveryState"], "returned_inline")

    def test_inline_timeout_continue_wait_repeat_read_and_offline_recovery(self) -> None:
        task_id, prep, _ = self._dispatch_inline_task("延迟超时后续等并恢复", via="mcp", new_conversation=True, next_step=100)
        conv_id = prep["conversationId"]
        # 1) 尚未完成时有限等待超时：明确返回 waiting=True, timedOut=True
        with (
            mock.patch.object(adapters, "wake_caller", side_effect=AssertionError("must_not_touch_caller_composer")),
            mock.patch.object(adapters, "send_macos_notification", side_effect=AssertionError("must_not_notify")),
        ):
            t_res = bus.result_of(task_id, caller_spec=self.caller_spec, wait_seconds=0.12)
        self.assertIs(t_res["waiting"], True)
        self.assertIs(t_res["timedOut"], True)
        self.assertEqual(t_res["deliveryState"], "waiting_inline")
        self.assertIs(t_res["inlineReturned"], False)
        self.assertIs(t_res["receiptVerified"], False)

        # 2) 模拟调用方断开期间目标离线完成，并触发 recover_tasks(source="startup")：
        #    此时尚未有任何归属校验请求读取，必须仅标 inline_ready / inlineReturned=False，绝不标 returned_inline 或追加对话！
        _append_agy_row(self.tpath, {
            "step_index": 101,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "status": "DONE",
            "content": "OFFLINE_SETTLED_REPLY",
        })
        time.sleep(0.08)  # 超过 settle=0.05s
        with (
            mock.patch.object(adapters, "wake_caller", side_effect=AssertionError("recover_must_not_write_composer")),
            mock.patch.object(adapters, "send_macos_notification", side_effect=AssertionError("recover_must_not_notify")),
            mock.patch.object(bus, "launch_watcher", side_effect=AssertionError("recover_must_not_launch_watcher")),
        ):
            rec_summary = bus.recover_tasks(source="startup")
            rec_summary_2 = bus.recover_tasks(source="startup")
        self.assertIn(task_id, rec_summary.get("readyInline", []))
        self.assertNotIn(task_id, rec_summary["convergedReceipts"])
        self.assertEqual(rec_summary["resumedWatch"], [])
        self.assertEqual(rec_summary["deliveredUnsent"], [])
        self.assertIn({"task": task_id, "reason": "inline_ready_pending_read"}, rec_summary_2["skipped"])

        ready_disk = bus.load_task(task_id)
        self.assertEqual(ready_disk["status"], "done")
        self.assertEqual(ready_disk["deliveryPhase"], "ready_inline")
        self.assertEqual(ready_disk["deliveryState"], "inline_ready")
        self.assertIs(ready_disk["inlineReady"], True)
        self.assertIs(ready_disk["inlineReturned"], False)
        self.assertNotIn("inlineReturnedAt", ready_disk)
        self.assertIs(ready_disk["receiptVerified"], False)
        self.assertEqual(bus.status_of(task_id)["recovery"]["state"], "inline_ready")
        self.assertEqual(
            len([m for m in conv_mod.get_conversation(conv_id)["messages"] if m.get("kind") == "task_inline_result"]),
            0,
        )

        # 2b) 未读态下：缺失调用者、伪造调用者、非本人读取均被拒绝，且绝不能把状态推进成 returned_inline 或写输入框
        with (
            mock.patch.object(adapters, "wake_caller", side_effect=AssertionError("auth_fail_must_not_write_composer")),
            mock.patch.object(adapters, "send_macos_notification", side_effect=AssertionError("auth_fail_must_not_notify")),
        ):
            with self.assertRaisesRegex(ValueError, "missing_caller_endpoint"):
                bus.result_of(task_id, caller_spec=None, wait_seconds=0.0)
            with self.assertRaises(ValueError):
                bus.result_of(task_id, caller_spec="codex:not-a-uuid", wait_seconds=0.0)
            with self.assertRaisesRegex(PermissionError, "wrong_owner"):
                bus.result_of(task_id, caller_spec="codex:11111111-2222-3333-4444-555555555555", wait_seconds=0.0)
        still_unread = bus.load_task(task_id)
        self.assertEqual(still_unread["deliveryState"], "inline_ready")
        self.assertIs(still_unread["inlineReturned"], False)
        self.assertNotIn("inlineReturnedAt", still_unread)
        self.assertEqual(
            len([m for m in conv_mod.get_conversation(conv_id)["messages"] if m.get("kind") == "task_inline_result"]),
            0,
        )

        # 2c) 未读态下：若首次合法读取前目标正文被篡改（reply_changed），必须拒绝且保持 inline_ready / inlineReturned=False / 对话零追加
        orig_transcript = self.tpath.read_text(encoding="utf-8")
        self.tpath.write_text(orig_transcript.replace("OFFLINE_SETTLED_REPLY", "TAMPERED_BEFORE_FIRST_READ"), encoding="utf-8")
        try:
            with (
                mock.patch.object(adapters, "wake_caller", side_effect=AssertionError("tamper_must_not_write_composer")),
                mock.patch.object(adapters, "send_macos_notification", side_effect=AssertionError("tamper_must_not_notify")),
            ):
                with self.assertRaisesRegex(ValueError, "reply_changed"):
                    bus.result_of(task_id, caller_spec=self.caller_spec, wait_seconds=0.0)
            after_tamper = bus.load_task(task_id)
            self.assertEqual(after_tamper["deliveryState"], "inline_ready")
            self.assertIs(after_tamper["inlineReturned"], False)
            self.assertNotIn("inlineReturnedAt", after_tamper)
            self.assertEqual(
                len([m for m in conv_mod.get_conversation(conv_id)["messages"] if m.get("kind") == "task_inline_result"]),
                0,
            )
        finally:
            self.tpath.write_text(orig_transcript, encoding="utf-8")

        # 3) 本人合法读取：推进为 returned_inline / inlineReturned=True 并与对话一致；重复读取保持幂等不重复追加
        with (
            mock.patch.object(adapters, "wake_caller", side_effect=AssertionError("repeat_read_must_not_write_composer")),
            mock.patch.object(adapters, "send_macos_notification", side_effect=AssertionError("repeat_read_must_not_notify")),
        ):
            r1 = bus.result_of(task_id, caller_spec=self.caller_spec, wait_seconds=0.0)
            first_returned_disk = bus.load_task(task_id)
            r2 = bus.result_of(task_id, caller_spec=self.caller_spec, wait_seconds=1.0)
            r3 = bus.result_of(task_id, caller_spec=self.caller_spec, wait_seconds=0.0)
        self.assertEqual(r1["text"], "OFFLINE_SETTLED_REPLY")
        self.assertEqual(r2["text"], "OFFLINE_SETTLED_REPLY")
        self.assertEqual(r3["text"], "OFFLINE_SETTLED_REPLY")
        self.assertIs(r1["receiptVerified"], False)
        self.assertIs(r1["inlineReturned"], True)
        self.assertEqual(first_returned_disk["deliveryPhase"], "settled")
        self.assertEqual(first_returned_disk["deliveryState"], "returned_inline")
        self.assertIs(first_returned_disk["inlineReturned"], True)
        self.assertIsInstance(first_returned_disk.get("inlineReturnedAt"), int)
        self.assertEqual(bus.status_of(task_id)["recovery"]["state"], "settled")
        second_returned_disk = bus.load_task(task_id)
        self.assertEqual(second_returned_disk["inlineReturnedAt"], first_returned_disk["inlineReturnedAt"])
        self.assertEqual(second_returned_disk["updatedAt"], first_returned_disk["updatedAt"])
        inline_conv_msgs = [m for m in conv_mod.get_conversation(conv_id)["messages"] if m.get("kind") == "task_inline_result"]
        self.assertEqual(len(inline_conv_msgs), 1)
        self.assertEqual(inline_conv_msgs[0]["messageId"], second_returned_disk["inlineMessageId"])
        self.assertEqual(inline_conv_msgs[0]["deliveryState"], "returned_inline")
        self.assertIs(inline_conv_msgs[0]["receiptVerified"], False)
        with self.assertRaisesRegex(ValueError, "inline_task_no_wake_retry"):
            bus.wake_retry(task_id)

    def test_inline_cancel_does_not_block_on_lock(self) -> None:
        task_id, _, _ = self._dispatch_inline_task("取消时不持锁阻塞", via="cli", next_step=200)
        result_box: dict = {}

        def waiter() -> None:
            try:
                result_box["res"] = bus.result_of(task_id, caller_spec=self.caller_spec, wait_seconds=8.0)
            except Exception as exc:
                result_box["exc"] = exc

        th = threading.Thread(target=waiter, daemon=True)
        th.start()
        time.sleep(0.15)
        t0 = time.monotonic()
        cancelled = bus.cancel_task(task_id)
        cancel_ms = (time.monotonic() - t0) * 1000.0
        th.join(timeout=2.0)

        self.assertEqual(cancelled["status"], "cancelled")
        self.assertLess(cancel_ms, 400.0, f"cancel_task blocked by result wait: {cancel_ms:.1f}ms")
        self.assertFalse(th.is_alive())
        self.assertIsInstance(result_box.get("exc"), ValueError)
        self.assertEqual(str(result_box["exc"]), "task_cancelled")

    def test_inline_error_and_user_inserted_message(self) -> None:
        # 1) 目标报错
        tid_err, _, _ = self._dispatch_inline_task("目标执行报错场景", via="cli", next_step=300)
        def write_err() -> None:
            time.sleep(0.08)
            _append_agy_row(self.tpath, {
                "step_index": 301,
                "type": "ERROR_MESSAGE",
                "status": "ERROR",
                "content": "model_failed",
            })
        t1 = threading.Thread(target=write_err, daemon=True)
        t1.start()
        with self.assertRaisesRegex(ValueError, "^task_error"):
            bus.result_of(tid_err, caller_spec=self.caller_spec, wait_seconds=3.0)
        t1.join(timeout=2)
        self.assertEqual(bus.load_task(tid_err)["status"], "error")

        # 2) 用户在目标会话中途插入新消息 -> interrupted
        tid_int, _, _ = self._dispatch_inline_task("目标会话被用户插入新消息", via="cli", next_step=320)
        def write_interrupt() -> None:
            time.sleep(0.08)
            _append_agy_row(self.tpath, {
                "step_index": 321,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "status": "DONE",
                "content": "<USER_REQUEST>\n用户手动插话\n</USER_REQUEST>",
            })
        t2 = threading.Thread(target=write_interrupt, daemon=True)
        t2.start()
        with self.assertRaisesRegex(ValueError, "^task_interrupted$"):
            bus.result_of(tid_int, caller_spec=self.caller_spec, wait_seconds=3.0)
        t2.join(timeout=2)
        self.assertEqual(bus.load_task(tid_int)["status"], "interrupted")

    def test_agy_unrelated_system_request_before_reply_or_claim_or_reread(self) -> None:
        """同一会话里第二个请求也可能来自系统。不得错收，已领取的原答仍须可复查。"""
        def append(step, kind, source, text):
            _append_agy_row(self.tpath, dict(step_index=step, type=kind, source=source, status="DONE", content=text))

        for anchor, timing in [(350, "before_reply"), (360, "before_claim"), (370, "after_claim")]:
            with self.subTest(timing=timing):
                key, prep, _ = self._dispatch_inline_task(timing, via="mcp", new_conversation=True, next_step=anchor)
                args = {"task": key, "from": self.caller_spec, "waitSeconds": 1}
                if timing != "before_reply":
                    append(anchor + 1, "PLANNER_RESPONSE", "MODEL", "OWN_REPLY")
                if timing == "after_claim":
                    first = mcp_server.dispatch_tool("synapse_result", args)
                    self.assertEqual((first["text"], first["firstInlineReturn"]), ("OWN_REPLY", True))
                append(anchor + 2, "SYSTEM_MESSAGE", "SYSTEM",
                       "The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n"
                       "<SYSTEM_MESSAGE>\n[Message] timestamp=2027-01-01T18:07:53Z sender=system "
                       "priority=MESSAGE_PRIORITY_HIGH content=other request\n</SYSTEM_MESSAGE>")
                append(anchor + 3, "PLANNER_RESPONSE", "MODEL", "UNRELATED_REPLY")
                if timing == "before_reply":
                    with self.assertRaisesRegex(ValueError, "^task_interrupted$"):
                        mcp_server.dispatch_tool("synapse_result", args)
                    saved = bus.load_task(key)
                    self.assertFalse(saved["inlineReturned"])
                    self.assertNotIn("replySha256", saved)
                    self.assertEqual(saved["receiptDetail"], "unrelated_system_message")
                else:
                    reply = mcp_server.dispatch_tool("synapse_result", args)
                    self.assertEqual((reply["text"], reply["replySequence"]), ("OWN_REPLY", anchor + 1))
                    self.assertEqual(reply["firstInlineReturn"], timing == "before_claim")
                    self.assertEqual(bus.load_task(key)["replySha256"], protocol.digest("OWN_REPLY"))
                messages = conv_mod.get_conversation(prep["conversationId"])["messages"]
                self.assertEqual(sum(m["kind"] == "task_inline_result" for m in messages), int(timing != "before_reply"))
                self.assertNotIn("UNRELATED_REPLY", json.dumps(messages))

    def test_inline_concurrent_readers(self) -> None:
        task_id, prep, _ = self._dispatch_inline_task("并发多读者安全读终答", via="mcp", new_conversation=True, next_step=400)
        def finish_later() -> None:
            time.sleep(0.15)
            _append_agy_row(self.tpath, {
                "step_index": 401,
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "status": "DONE",
                "content": "CONCURRENT_OK_42",
            })
        threading.Thread(target=finish_later, daemon=True).start()

        outs: list[dict] = []
        errs: list[Exception] = []
        lock = threading.Lock()

        def reader() -> None:
            try:
                r = bus.result_of(task_id, caller_spec=self.caller_spec, wait_seconds=4.0)
                with lock:
                    outs.append(r)
            except Exception as exc:
                with lock:
                    errs.append(exc)

        threads = [threading.Thread(target=reader) for _ in range(4)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=5)

        self.assertEqual(errs, [])
        self.assertEqual(len(outs), 4)
        self.assertTrue(all(o["text"] == "CONCURRENT_OK_42" and o["deliveryState"] == "returned_inline" for o in outs))
        c = conv_mod.get_conversation(prep["conversationId"])
        self.assertEqual(len([m for m in c["messages"] if m.get("kind") == "task_inline_result"]), 1)

    def test_inline_ownership_unsent_and_reply_changed_guards(self) -> None:
        # 1) 未投递 prepared 任务：confirm 和 result 都必须拒绝
        prep_unsent = bus.prepare(
            caller_spec=self.caller_spec,
            target_spec=self.target_spec,
            body="未投递测试单",
            return_via="inline",
        )
        with self.assertRaisesRegex(ValueError, "unsent_prepared_task_not_dispatched_by_synapse"):
            bus.confirm(prep_unsent["task"], caller_spec=self.caller_spec)
        with self.assertRaisesRegex(ValueError, "no_confirmed_receipt"):
            bus.result_of(prep_unsent["task"], caller_spec=self.caller_spec, wait_seconds=1.0)

        # 2) 已投递已确认任务：校验非本人、缺失调用者、伪造调用者、reply_changed 篡改
        task_id, _, _ = self._dispatch_inline_task("鉴权与内容防篡改测试", via="cli", next_step=500)
        _append_agy_row(self.tpath, {
            "step_index": 501,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "status": "DONE",
            "content": "ORIGINAL_VERIFIED_TEXT",
        })
        # 缺失调用者
        with self.assertRaisesRegex(ValueError, "missing_caller_endpoint"):
            bus.result_of(task_id, caller_spec=None, wait_seconds=1.0)
        with self.assertRaisesRegex(ValueError, "missing_caller_endpoint"):
            bus.result_of(task_id, caller_spec="auto", wait_seconds=1.0)
        # 伪造/格式非法调用者
        with self.assertRaises(ValueError):
            bus.result_of(task_id, caller_spec="codex:not-a-uuid", wait_seconds=1.0)
        with self.assertRaisesRegex(ValueError, "invalid_endpoint"):
            bus.result_of(task_id, caller_spec="evil:session-1", wait_seconds=1.0)
        # 非本人（其他合法会话）
        with self.assertRaisesRegex(PermissionError, "wrong_owner"):
            bus.result_of(task_id, caller_spec="codex:11111111-2222-3333-4444-555555555555", wait_seconds=1.0)

        # 本人正常取回
        ok = bus.result_of(task_id, caller_spec=self.caller_spec, wait_seconds=2.0)
        self.assertEqual(ok["text"], "ORIGINAL_VERIFIED_TEXT")

        # 篡改目标 transcript 中原回复内容 -> reply_changed
        raw = self.tpath.read_text(encoding="utf-8")
        self.tpath.write_text(raw.replace("ORIGINAL_VERIFIED_TEXT", "TAMPERED_INJECTION_TEXT"), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "reply_changed"):
            bus.result_of(task_id, caller_spec=self.caller_spec, wait_seconds=0.0)

    def test_inline_rejects_unsupported_combinations_and_preserves_legacy_wake(self) -> None:
        # 1) 不支持的组合显式拒绝
        with self.assertRaisesRegex(ValueError, "inline_return_unsupported_with_group"):
            bus.prepare(self.caller_spec, self.target_spec, "组单不支持 inline", group_id="grp1", group_size=2, return_via="inline")
        with self.assertRaisesRegex(ValueError, "inline_return_requires_app_caller"):
            bus.prepare("cli:local", self.target_spec, "CLI 发起不支持 inline", return_via="inline")
        with self.assertRaisesRegex(ValueError, "inline_return_unsupported_self_dispatch"):
            bus.prepare(self.target_spec, self.target_spec, "自调不支持 inline", return_via="inline")
        with self.assertRaisesRegex(ValueError, "invalid_return_via"):
            bus.prepare(self.caller_spec, self.target_spec, "非法模式", return_via="stream")
        # prepare 显式传入 False / True / None / 空串 / 非字符串均不可静默退回 wake（Python 与 MCP 一致）
        for bad_rv in (False, True, None, "", "   ", 0, [], {}):
            with self.assertRaisesRegex(ValueError, "^invalid_return_via$", msg=f"prepare accepted {bad_rv!r}"):
                bus.prepare(self.caller_spec, self.target_spec, "非法空值或布尔", return_via=bad_rv)
            m_bad = mcp_server.handle_rpc_message({
                "jsonrpc": "2.0",
                "id": 88,
                "method": "tools/call",
                "params": {
                    "name": "synapse_prepare",
                    "arguments": {"from": self.caller_spec, "to": self.target_spec, "prompt": "非法空值或布尔", "returnVia": bad_rv},
                },
            })
            self.assertTrue(m_bad["result"]["isError"], (bad_rv, m_bad))
            self.assertEqual(json.loads(m_bad["result"]["content"][0]["text"])["error"], "invalid_return_via")
        # 省略 returnVia 的有效原 App 单任务默认走 auto（支持 result waitSeconds，不写共享输入框）
        m_default_auto = mcp_server.handle_rpc_message({
            "jsonrpc": "2.0",
            "id": 89,
            "method": "tools/call",
            "params": {
                "name": "synapse_prepare",
                "arguments": {"from": self.caller_spec, "to": self.target_spec, "prompt": "省略 returnVia 的默认无残文请求"},
            },
        })
        self.assertFalse(m_default_auto["result"]["isError"], m_default_auto)
        self.assertEqual(json.loads(m_default_auto["result"]["content"][0]["text"])["returnVia"], "auto")

        # 非 app 路由配置下，returnVia=inline 拒绝（且不改用户原路由），而默认省略 returnVia 自动收敛为 wake(notify)
        cfg = cfg_mod.load_config()
        cfg["agentWakeModes"]["codex"] = "notify"
        cfg_mod.save_config(cfg)
        with self.assertRaisesRegex(ValueError, "inline_return_requires_app_caller"):
            bus.prepare(self.caller_spec, self.target_spec, "notify 路由不支持 inline", return_via="inline")
        auto_notify_prep = bus.prepare(self.caller_spec, self.target_spec, "notify 路由默认兼容")
        self.assertEqual(auto_notify_prep["returnVia"], "wake")
        cfg["agentWakeModes"]["codex"] = "app"
        cfg_mod.save_config(cfg)

        # 2) 显式 returnVia=wake 及旧任务（task.json 为 wake）保持兼容且拒绝 waitSeconds > 0
        legacy_prep = bus.prepare(self.caller_spec, self.target_spec, "显式 wake 任务", return_via="wake")
        self.assertEqual(legacy_prep["returnVia"], "wake")
        for bad_wait in (-1, 601, float("nan"), float("inf"), True):
            with self.assertRaisesRegex(ValueError, "invalid_wait_seconds"):
                bus.result_of(legacy_prep["task"], caller_spec=self.caller_spec, wait_seconds=bad_wait)  # type: ignore[arg-type]
        with self.assertRaisesRegex(ValueError, "wait_requires_inline_return"):
            bus.result_of(legacy_prep["task"], caller_spec=self.caller_spec, wait_seconds=1.0)


if __name__ == "__main__":
    unittest.main()
