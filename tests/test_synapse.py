"""Agent Synapse 全矩阵离线单元测试（覆盖 4×4 跨 Agent 与自调、6 态感知、温和避让、Barrier 汇聚与扩展注册）。"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

from synapse import adapters, bus, config as cfg_mod, protocol
from tests._dispatch_fixture import mark_fixture_dispatched

ROOT = Path(__file__).resolve().parent.parent


def _init_zcode_db(path: Path, session_id: str) -> None:
    conn = sqlite3.connect(path)
    conn.execute("pragma journal_mode=wal")
    conn.executescript(
        """
        create table session (id text primary key, time_deleted integer, parent_id text, time_archived integer);
        create table message (id text primary key, session_id text, sequence integer, data text);
        create table part (id text primary key, session_id text, message_id text, sequence integer, data text);
        """
    )
    conn.execute("insert into session values (?, null, null, null)", (session_id,))
    conn.commit()
    conn.close()


def _zcode_insert_user(path: Path, session_id: str, mid: str, seq: int, text: str) -> None:
    conn = sqlite3.connect(path)
    msg_data = {
        "role": "user",
        "semantics": {"origin": "real_user", "uiVisibility": "visible"},
        "metadata": {
            "conversationInputIntent": {
                "inputOrigin": "desktop",
                "kind": "sendText",
                "text": text,
                "dispatch": {"state": "drained"},
                "attachments": [],
            }
        },
    }
    part_data = {"type": "text", "text": text, "semantics": {"uiVisibility": "visible"}}
    conn.execute("insert into message values (?, ?, ?, ?)", (mid, session_id, seq, json.dumps(msg_data)))
    conn.execute("insert into part values (?, ?, ?, 1, ?)", (mid + "-p1", session_id, mid, json.dumps(part_data)))
    conn.commit()
    conn.close()


def _zcode_insert_assistant(path: Path, session_id: str, mid: str, parent_id: str, seq: int,
                            text: str = "", tool: bool = False, completed: bool = True, finish: str = "stop") -> None:
    conn = sqlite3.connect(path)
    msg_data = {
        "role": "assistant",
        "parentID": parent_id,
        "finish": finish,
        "time": {"completed": 1700000001} if completed else {},
        "semantics": {"uiVisibility": "visible"},
    }
    conn.execute("insert into message values (?, ?, ?, ?)", (mid, session_id, seq, json.dumps(msg_data)))
    if tool:
        conn.execute(
            "insert into part values (?, ?, ?, 1, ?)",
            (mid + "-t1", session_id, mid, json.dumps({"type": "tool", "semantics": {"uiVisibility": "visible"}})),
        )
    if text:
        conn.execute(
            "insert into part values (?, ?, ?, 2, ?)",
            (mid + "-p2", session_id, mid, json.dumps({"type": "text", "text": text, "semantics": {"uiVisibility": "visible"}})),
        )
    conn.commit()
    conn.close()


def _init_codex_thread(codex_home: Path, thread_id: str) -> Path:
    rollout = codex_home / "sessions" / f"rollout-{thread_id}.jsonl"
    rollout.parent.mkdir(parents=True, exist_ok=True)
    rollout.write_text("", encoding="utf-8")
    db = sqlite3.connect(codex_home / "state_5.sqlite")
    db.execute("create table if not exists threads (id text primary key, rollout_path text)")
    db.execute("insert or replace into threads values (?, ?)", (thread_id, str(rollout)))
    db.commit()
    db.close()
    return rollout


def _append_jsonl(path: Path, row: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


class TestAgentSynapse(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.synapse_home = self.root / "synapse-home"
        self.zcode_db = self.root / "zcode" / "db.sqlite"
        self.zcode_db.parent.mkdir(parents=True, exist_ok=True)
        self.agy_brain = self.root / "agy-brain"
        self.codex_home = self.root / "codex-home"
        self.claude_projects = self.root / "claude-projects"
        for d in (self.agy_brain, self.codex_home, self.claude_projects):
            d.mkdir(parents=True, exist_ok=True)

        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.root / "fake-home"),
                "SYNAPSE_HOME": str(self.synapse_home),
                "SYNAPSE_DISABLE_LAUNCHCTL": "1",
                "ZCODE_DB_PATH": str(self.zcode_db),
                "AGY_BRAIN_DIR": str(self.agy_brain),
                "CODEX_HOME": str(self.codex_home),
                "CLAUDE_PROJECTS_DIR": str(self.claude_projects),
            },
            clear=False,
        )
        self.env_patch.start()
        self.fast_settle = {"stop": 0.05, "error": 0.05, "interrupted": 0.05}

    def tearDown(self) -> None:
        self.env_patch.stop()
        self.tmp.cleanup()

    def test_agy_to_zcode_6state_and_gentle_desktop_wake(self) -> None:
        """AGY 派单 ZCode：验证显式 return_via=wake 下 pending → working → stop 6 态演进、桌面温和唤醒与只读 result 验收。"""
        _init_zcode_db(self.zcode_db, "zc-session-1")
        prep = bus.prepare("agy:conv-agy-1", "zcode:zc-session-1", "请检查单测并给出结论", caller_window="Antigravity", return_via="wake")
        self.assertEqual(prep["resolvedWakeMode"], "app")

        full_text = prep["marker"] + "请检查单测并给出结论"
        _zcode_insert_user(self.zcode_db, "zc-session-1", "u1", 1, full_text)
        mark_fixture_dispatched(prep, "请检查单测并给出结论")
        conf = bus.confirm(prep["task"], caller_spec="agy:conv-agy-1", no_launch=True)
        self.assertEqual(conf["status"], "watching")

        calls: list[list[str]] = []

        def fake_run(cmd: list[str], timeout: int = 30):
            calls.append(cmd)
            if "bg-send" in cmd:
                return mock.Mock(returncode=0, stdout=json.dumps({"ok": True, "action": "bg-send", "detail": "ax_press_zero_focus"}), stderr="")
            if "draft-check" in cmd:
                return mock.Mock(returncode=0, stdout=json.dumps({"ok": True, "allEmpty": True}), stderr="")
            return mock.Mock(returncode=0, stdout=json.dumps({"ok": True}), stderr="")

        def produce_events():
            # 等待监听进程进入 watching 状态后再推进事件，避免竞态
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if bus.status_of(prep["task"])["status"] == "watching":
                    break
                time.sleep(0.02)
            # 先写一条带 tool 的消息触发 working 实证
            _zcode_insert_assistant(self.zcode_db, "zc-session-1", "a1", "u1", 2, tool=True, completed=False, finish="")
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if bus.status_of(prep["task"])["status"] == "working":
                    break
                time.sleep(0.02)
            # 再写终态文本回复
            _zcode_insert_assistant(self.zcode_db, "zc-session-1", "a2", "u1", 3, text="全部 12 项单测通过", completed=True, finish="stop")

        with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             mock.patch.object(adapters, "_run", side_effect=fake_run):
            t = threading.Thread(target=produce_events)
            t.start()
            bus.watch(prep["task"], settle_map=self.fast_settle)
            t.join()

        st = bus.status_of(prep["task"])
        self.assertEqual(st["status"], "woken")
        self.assertEqual(st["wakeChannel"], "app_bg_zero_focus")
        self.assertIn("startedWorkingAt", st)
        # 首选零抢焦点后台发送 bg-send（全程不调用 focus / paste / key）
        subcmds = [c[1] for c in calls]
        self.assertEqual(subcmds, ["bg-send"])
        # 验证防注入：后台写入内容不含外部回复原文，只含固定回执和任务 ID
        bg_cmd = calls[0]
        bg_text = bg_cmd[bg_cmd.index("--text") + 1]
        self.assertIn(prep["task"], bg_text)
        self.assertNotIn("全部 12 项单测通过", bg_text)

        res = bus.result_of(prep["task"], caller_spec="agy:conv-agy-1")
        self.assertEqual(res["event"], "stop")
        self.assertEqual(res["text"], "全部 12 项单测通过")

    def test_zcode_to_agy_and_tamper_rejection(self) -> None:
        """ZCode 派单 AGY：完整监听 transcript_full.jsonl，且目标记录被篡改后 result 拒绝读取。"""
        conv_dir = self.agy_brain / "conv-agy-2"
        transcript = conv_dir / ".system_generated/logs/transcript_full.jsonl"
        _append_jsonl(transcript, {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE", "content": "<USER_REQUEST>old</USER_REQUEST>"})

        prep = bus.prepare("zcode:zc-caller", "agy:conv-agy-2", "分析接口性能瓶颈", wake_mode="notify")
        full_text = prep["marker"] + "分析接口性能瓶颈"
        _append_jsonl(transcript, {"step_index": 1, "type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE", "content": f"<USER_REQUEST>{full_text}</USER_REQUEST>"})
        mark_fixture_dispatched(prep, "分析接口性能瓶颈")
        bus.confirm(prep["task"], no_launch=True)

        _append_jsonl(transcript, {"step_index": 2, "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "tool_calls": [{"name": "read_file"}], "content": ""})
        _append_jsonl(transcript, {"step_index": 3, "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "content": "定位到 SQL 缺少联合索引"})

        with mock.patch.object(adapters, "send_macos_notification", return_value=True):
            bus.watch(prep["task"], settle_map=self.fast_settle)

        res = bus.result_of(prep["task"])
        self.assertEqual(res["text"], "定位到 SQL 缺少联合索引")

        # 篡改 transcript_full.jsonl 里的回复步骤号后，再次 result 必须拒绝
        _append_jsonl(transcript, {"step_index": 4, "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "content": "被篡改的新正文"})
        with self.assertRaisesRegex(ValueError, "reply_changed"):
            bus.result_of(prep["task"])

    def test_agy_to_codex_and_codex_to_claude(self) -> None:
        """验证 Codex 与 Claude Code 作为目标的完整只读监听，以及 Codex 原生队列唤醒。"""
        codex_tid = str(uuid.uuid4())
        rollout = _init_codex_thread(self.codex_home, codex_tid)

        # 1) AGY → Codex
        prep1 = bus.prepare("agy:conv-1", f"codex:{codex_tid}", "审查鉴权逻辑", wake_mode="notify")
        _append_jsonl(rollout, {
            "type": "response_item",
            "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": prep1["marker"] + "审查鉴权逻辑"}]},
        })
        mark_fixture_dispatched(prep1, "审查鉴权逻辑")
        bus.confirm(prep1["task"], no_launch=True)
        _append_jsonl(rollout, {"type": "event_msg", "payload": {"type": "task_started"}})
        _append_jsonl(rollout, {"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "未发现鉴权越权风险"}})
        with mock.patch.object(adapters, "send_macos_notification", return_value=True):
            bus.watch(prep1["task"], settle_map=self.fast_settle)
        self.assertEqual(bus.result_of(prep1["task"])["text"], "未发现鉴权越权风险")

        # 2) Codex → Claude（并验证 codex queue 原生唤醒回执）
        claude_file = self.claude_projects / "demo-proj" / "claude-s1.jsonl"
        _append_jsonl(claude_file, {"type": "user", "message": {"role": "user", "content": "hello"}})
        prep2 = bus.prepare(f"codex:{codex_tid}", "claude:claude-s1", "生成边界测试用例")
        self.assertEqual(prep2["resolvedWakeMode"], "codex_queue")
        _append_jsonl(claude_file, {"type": "user", "message": {"role": "user", "content": prep2["marker"] + "生成边界测试用例"}})
        mark_fixture_dispatched(prep2, "生成边界测试用例")
        bus.confirm(prep2["task"], no_launch=True)
        _append_jsonl(claude_file, {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "name": "Read"}], "stop_reason": "tool_use"}})
        _append_jsonl(claude_file, {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "已补充 8 条边界用例"}], "stop_reason": "end_turn"}})

        fake_qid = str(uuid.uuid4())
        def fake_codex_run(cmd: list[str], timeout: int = 30):
            if "queue" in cmd:
                return mock.Mock(returncode=0, stdout=f"Queued message {fake_qid} for thread {codex_tid}\n", stderr="")
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch.object(adapters.shutil, "which", return_value="/usr/local/bin/codex"), \
             mock.patch.object(adapters, "_run", side_effect=fake_codex_run):
            bus.watch(prep2["task"], settle_map=self.fast_settle)

        st2 = bus.status_of(prep2["task"])
        self.assertEqual(st2["status"], "queued")
        self.assertEqual(st2["queueId"], fake_qid)
        self.assertEqual(bus.result_of(prep2["task"])["text"], "已补充 8 条边界用例")

    def test_self_dispatch_and_recursion_depth_guard(self) -> None:
        """验证自己操控自己（AGY→AGY）正常工作，且超过 depth 限制被拒绝防死循环。"""
        conv_dir = self.agy_brain / "conv-self"
        transcript = conv_dir / ".system_generated/logs/transcript_full.jsonl"
        transcript.parent.mkdir(parents=True, exist_ok=True)
        transcript.write_text("", encoding="utf-8")

        prep = bus.prepare("agy:conv-self", "agy:conv-self", "自我交接核查", wake_mode="notify", depth=1)
        self.assertTrue(prep["selfDispatch"])

        with self.assertRaisesRegex(ValueError, "recursion_depth_exceeded"):
            bus.prepare("agy:conv-self", "agy:conv-self", "禁止无限递归", depth=bus.MAX_DEPTH)

    def test_gentle_wake_defers_on_busy_user_or_draft_and_retries(self) -> None:
        """显式 wake 下缺输入框或输入框有草稿时写前安全退避、绝不跌入前台切窗粘贴，条件恢复后支持 wake_retry 重试。"""
        _init_zcode_db(self.zcode_db, "zc-gentle")
        prep = bus.prepare("zcode:zc-caller", "zcode:zc-gentle", "温和唤醒测试", caller_window="ZCode", return_via="wake")
        _zcode_insert_user(self.zcode_db, "zc-gentle", "u1", 1, prep["marker"] + "温和唤醒测试")
        mark_fixture_dispatched(prep, "温和唤醒测试")
        bus.confirm(prep["task"], no_launch=True)
        _zcode_insert_assistant(self.zcode_db, "zc-gentle", "a1", "u1", 2, text="完成了", completed=True, finish="stop")

        # 场景 1：无 AX 输入框直接写前退避 → deferred_window_mismatch（绝不跌入 wait-idle / draft-check / focus / paste / key）
        calls_s1: list[list[str]] = []

        def run_missing_composer(cmd: list[str], timeout: int = 30):
            calls_s1.append(list(cmd))
            return mock.Mock(returncode=1, stdout=json.dumps({"ok": False, "detail": "no_composer_found"}), stderr="")

        with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             mock.patch.object(adapters, "_run", side_effect=run_missing_composer), \
             mock.patch.object(adapters, "send_macos_notification", return_value=True):
            bus.watch(prep["task"], settle_map=self.fast_settle)

        st1 = bus.status_of(prep["task"])
        self.assertEqual(st1["status"], "deferred_window_mismatch")
        self.assertEqual(st1["deliveryState"], "deferred")
        self.assertEqual(st1["receiptDetail"], "no_composer_found")
        self.assertEqual([c[1] for c in calls_s1], ["bg-send"])
        # 即使退避，result 依然可读
        self.assertEqual(bus.result_of(prep["task"])["text"], "完成了")

        # 场景 2：重试时 bg-send 发现输入框有草稿 → 直接 deferred_draft（绝不覆盖草稿）
        def run_draft(cmd: list[str], timeout: int = 30):
            if "bg-send" in cmd:
                return mock.Mock(returncode=1, stdout=json.dumps({"ok": False, "detail": "preflight_draft_not_empty"}), stderr="")
            return mock.Mock(returncode=0, stdout=json.dumps({"ok": True}), stderr="")

        with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             mock.patch.object(adapters, "_run", side_effect=run_draft), \
             mock.patch.object(adapters, "send_macos_notification", return_value=True):
            retried = bus.wake_retry(prep["task"])
        self.assertEqual(retried["status"], "deferred_draft")

        # 场景 3：草稿清空且后台通道就绪后再次重试 → 通过经验证的零切窗后台通道成功 woken（绝不调用 focus / paste / key）
        calls_s3: list[list[str]] = []

        def run_ok(cmd: list[str], timeout: int = 30):
            calls_s3.append(list(cmd))
            if "bg-send" in cmd:
                return mock.Mock(returncode=0, stdout=json.dumps({"ok": True, "detail": "ax_press_zero_focus_verified"}), stderr="")
            raise AssertionError(f"unexpected foreground command: {cmd}")

        with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             mock.patch.object(adapters, "_run", side_effect=run_ok):
            retried2 = bus.wake_retry(prep["task"])
        self.assertEqual(retried2["status"], "woken")
        self.assertEqual(retried2["wakeChannel"], "app_bg_zero_focus")
        self.assertEqual([c[1] for c in calls_s3], ["bg-send"])

    def test_barrier_fanout_wakes_caller_only_once(self) -> None:
        """并行扇出 Barrier：2 个异构目标都完成后才汇总唤醒发起方一次。"""
        _init_zcode_db(self.zcode_db, "zc-g1")
        codex_tid = str(uuid.uuid4())
        rollout = _init_codex_thread(self.codex_home, codex_tid)

        p1 = bus.prepare("agy:lead", "zcode:zc-g1", "前端改造", group_id="sprint-9", group_size=2, wake_mode="notify")
        p2 = bus.prepare("agy:lead", f"codex:{codex_tid}", "后端单测", group_id="sprint-9", group_size=2, wake_mode="notify")

        _zcode_insert_user(self.zcode_db, "zc-g1", "u1", 1, p1["marker"] + "前端改造")
        _append_jsonl(rollout, {
            "type": "response_item",
            "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": p2["marker"] + "后端单测"}]},
        })
        mark_fixture_dispatched(p1, "前端改造")
        mark_fixture_dispatched(p2, "后端单测")
        bus.confirm(p1["task"], no_launch=True)
        bus.confirm(p2["task"], no_launch=True)

        _zcode_insert_assistant(self.zcode_db, "zc-g1", "a1", "u1", 2, text="前端完成", completed=True, finish="stop")
        _append_jsonl(rollout, {"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "后端全绿"}})

        woken_messages: list[str] = []

        def capture_wake(task: dict, msg: str) -> dict:
            woken_messages.append(msg)
            return {"status": "notified", "wakeChannel": "notify"}

        with mock.patch.object(adapters, "wake_caller", side_effect=capture_wake):
            bus.watch(p1["task"], settle_map=self.fast_settle)
            self.assertEqual(len(woken_messages), 0)
            self.assertEqual(bus.status_of(p1["task"])["status"], "barrier_waiting")

            bus.watch(p2["task"], settle_map=self.fast_settle)
            self.assertEqual(len(woken_messages), 1)
            self.assertIn("sprint-9", woken_messages[0])
            self.assertIn(p1["task"][:8], woken_messages[0])
            self.assertIn(p2["task"][:8], woken_messages[0])

        self.assertTrue(bus.group_status("sprint-9")["woken"])
        self.assertEqual(bus.result_of(p1["task"])["text"], "前端完成")
        self.assertEqual(bus.result_of(p2["task"])["text"], "后端全绿")

    def test_stall_timeout_triggers_needs_input_alert(self) -> None:
        """被控 Agent 长时间无活动时，触发 needs_input 主动求救唤醒。"""
        _init_zcode_db(self.zcode_db, "zc-stall")
        prep = bus.prepare("agy:lead", "zcode:zc-stall", "需要审批的任务", wake_mode="notify", stall_timeout=0.15)
        _zcode_insert_user(self.zcode_db, "zc-stall", "u1", 1, prep["marker"] + "需要审批的任务")
        mark_fixture_dispatched(prep, "需要审批的任务")
        bus.confirm(prep["task"], no_launch=True)

        seen_msgs: list[str] = []
        with mock.patch.object(adapters, "wake_caller", side_effect=lambda t, m: (seen_msgs.append(m) or {"status": "notified", "wakeChannel": "notify"})):
            bus.watch(prep["task"], settle_map=self.fast_settle)

        st = bus.status_of(prep["task"])
        self.assertEqual(st["event"], "needs_input")
        self.assertTrue(any("等待人工/审批介入" in m for m in seen_msgs))

    def test_pluggable_custom_adapter_registration(self) -> None:
        """可插拔扩展：动态注册一个新 Agent 适配器后立即可用。"""
        dummy_file = self.root / "cursor-dummy.txt"
        dummy_file.write_text("", encoding="utf-8")

        class CursorDummyAdapter(adapters.TargetAdapter):
            name = "cursor_mock"
            description = "测试用可插拔适配器"

            def baseline(self, session: str):
                return {"file": str(dummy_file)}

            def bind(self, task: dict):
                return {"anchor": 1, "file": str(dummy_file)}

            def observe(self, task: dict):
                return protocol.Observation("stop", 2, "cursor-ok")

            def watch_paths(self, task: dict):
                return [dummy_file.parent, dummy_file]

        adapters.REGISTRY.register(CursorDummyAdapter())
        try:
            prep = bus.prepare("agy:lead", "cursor_mock:c1", "扩展测试", wake_mode="notify")
            mark_fixture_dispatched(prep, "扩展测试")
            bus.confirm(prep["task"], no_launch=True)
            with mock.patch.object(adapters, "send_macos_notification", return_value=True):
                bus.watch(prep["task"], settle_map=self.fast_settle)
            self.assertEqual(bus.result_of(prep["task"])["text"], "cursor-ok")
        finally:
            adapters.REGISTRY._targets.pop("cursor_mock", None)

    def test_custom_per_agent_and_global_wake_mode_config(self) -> None:
        """用户可自定义单个或全部 Agent 默认唤醒方式（app/cli/notify）与目标 App，且单次参数可覆写。"""
        _init_zcode_db(self.zcode_db, "zc-cfg")
        codex_tid = str(uuid.uuid4())
        _init_codex_thread(self.codex_home, codex_tid)

        # 1) 把 agy 改成默认 cli，把 codex 改成默认 app，把 claude 终端改成 Ghostty
        cfg_mod.set_wake_mode("agy", "cli")
        cfg_mod.set_wake_mode("codex", "app")
        cfg_mod.set_agent_app("claude", "Ghostty")

        p_agy = bus.prepare("agy:c1", "zcode:zc-cfg", "测 agy 默认 cli")
        self.assertEqual(p_agy["resolvedWakeMode"], "cli")

        p_codex = bus.prepare(f"codex:{codex_tid}", "zcode:zc-cfg", "测 codex 默认 app")
        self.assertEqual(p_codex["resolvedWakeMode"], "app")

        # 2) 用户已在 config.json 显式配置 agy=cli 时，启动方不得用 --wake-mode notify 覆盖用户配置
        with self.assertRaisesRegex(ValueError, "route_policy_blocked:mode_conflict"):
            bus.prepare("agy:c1", "zcode:zc-cfg", "单次覆盖冲突", wake_mode="notify")
        # 显式传入与用户配置一致的 --wake-mode cli 允许放行
        p_same = bus.prepare("agy:c1", "zcode:zc-cfg", "与配置一致", wake_mode="cli")
        self.assertEqual(p_same["resolvedWakeMode"], "cli")

        # 3) 全部统一设为 app
        cfg_mod.set_wake_mode("all", "app")
        self.assertEqual(cfg_mod.effective_wake_mode("codex"), "app")
        self.assertEqual(cfg_mod.effective_wake_mode("claude"), "app")
        self.assertEqual(cfg_mod.effective_app_name("claude"), "Ghostty")

        # 4) zcode 显式设 cli 会明确报错（无原生 CLI）
        with self.assertRaisesRegex(ValueError, "cli_unsupported_for_agent"):
            cfg_mod.set_wake_mode("zcode", "cli")

        # 5) reset 恢复内置智能默认
        cfg_mod.reset_config()
        self.assertEqual(cfg_mod.effective_wake_mode("codex"), "codex_queue")
        self.assertEqual(cfg_mod.effective_wake_mode("agy"), "app")

    def _write_mock_acp_server(self) -> Path:
        script = self.root / "mock_acp_server.py"
        script.write_text(
            """
import json, sys

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        resp = {"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1, "agentInfo": {"name": "mock-acp"}}}
        sys.stdout.write(json.dumps(resp) + "\\n")
        sys.stdout.flush()
    elif method == "session/new":
        resp = {"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "acp-sess-42"}}
        sys.stdout.write(json.dumps(resp) + "\\n")
        sys.stdout.flush()
    elif method == "session/prompt":
        prompt_items = params.get("prompt") or []
        user_text = prompt_items[0].get("text", "") if prompt_items else ""
        for chunk in ["ACP_OK:", user_text]:
            note = {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": params.get("sessionId"),
                    "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": chunk}},
                },
            }
            sys.stdout.write(json.dumps(note) + "\\n")
            sys.stdout.flush()
        resp = {"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}}
        sys.stdout.write(json.dumps(resp) + "\\n")
        sys.stdout.flush()
""".strip()
            + "\n",
            encoding="utf-8",
        )
        return script

    def test_acp_stdio_jsonrpc_end_to_end_and_tamper_check(self) -> None:
        """零权限 ACP JSON-RPC 2.0 端到端派单：流式收敛结果、防篡改校验，完全不依赖 App 或 TCC 权限。"""
        from synapse import acp_client

        mock_acp = self._write_mock_acp_server()
        cfg_mod.set_acp_command("opencode", [sys.executable, str(mock_acp)])

        rt = acp_client.detect_protocol_runtimes()
        self.assertTrue(rt["agents"]["opencode"]["zeroPermissionCapable"])
        self.assertEqual(rt["agents"]["opencode"]["recommendedTransport"], "acp")

        out = bus.run_protocol_dispatch(
            target_spec="opencode",
            prompt="验证零权限 ACP 通道",
            caller_spec="agy:conv-acp",
            transport="acp",
            cwd=str(self.root),
        )
        self.assertEqual(out["status"], "done")
        self.assertEqual(out["transport"], "acp")
        self.assertEqual(out["targetSession"], "acp-sess-42")
        self.assertEqual(out["text"], "ACP_OK:验证零权限 ACP 通道")

        # 经 result_of 只读二次校验提取正文
        res = bus.result_of(out["task"])
        self.assertEqual(res["text"], "ACP_OK:验证零权限 ACP 通道")

        # 篡改 result.txt 后应拒绝读取
        (bus.task_folder(out["task"]) / "result.txt").write_text("tampered", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "reply_changed"):
            bus.result_of(out["task"])

    def test_acp_barrier_parallel_fanout_zero_permission(self) -> None:
        """免桌面 App 场景下的 Barrier 并行汇聚：2 个 ACP 任务全部完成后汇总唤醒一次。"""
        mock_acp = self._write_mock_acp_server()
        woken: list[str] = []

        def fake_wake(task: dict, msg: str) -> dict:
            woken.append(msg)
            return {"status": "notified", "wakeChannel": "notify"}

        with mock.patch.object(adapters, "wake_caller", side_effect=fake_wake):
            r1 = bus.run_protocol_dispatch(
                target_spec="agent_a",
                prompt="子任务A",
                caller_spec="agy:lead",
                transport="acp",
                acp_cmd=[sys.executable, str(mock_acp)],
                group_id="acp-grp-1",
                group_size=2,
            )
            self.assertEqual(r1["status"], "barrier_waiting")
            self.assertEqual(len(woken), 0)

            r2 = bus.run_protocol_dispatch(
                target_spec="agent_b",
                prompt="子任务B",
                caller_spec="agy:lead",
                transport="acp",
                acp_cmd=[sys.executable, str(mock_acp)],
                group_id="acp-grp-1",
                group_size=2,
            )
            self.assertEqual(r2["status"], "notified")
            self.assertEqual(len(woken), 1)
            self.assertIn("acp-grp-1", woken[0])

        self.assertEqual(bus.result_of(r1["task"])["text"], "ACP_OK:子任务A")
        self.assertEqual(bus.result_of(r2["task"])["text"], "ACP_OK:子任务B")

    def test_mcp_stdio_server_full_protocol_roundtrip(self) -> None:
        """真实子进程启动 `python3 -m synapse.cli mcp`，验证 newline 与 Content-Length 双帧及全工具调用。"""
        import subprocess

        mock_acp = self._write_mock_acp_server()
        env = os.environ.copy()
        env["SYNAPSE_HOME"] = str(self.synapse_home)
        env["PYTHONPATH"] = str(ROOT)

        proc = subprocess.Popen(
            [sys.executable, "-B", "-m", "synapse.cli", "mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        assert proc.stdin is not None and proc.stdout is not None
        try:
            def call_nl(payload: dict) -> dict:
                proc.stdin.write((json.dumps(payload) + "\n").encode("utf-8"))
                proc.stdin.flush()
                line = proc.stdout.readline()
                return json.loads(line.decode("utf-8"))

            # 1) initialize (newline framing)
            init = call_nl({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26", "clientInfo": {"name": "test"}},
            })
            self.assertEqual(init["result"]["serverInfo"]["name"], "agent-synapse")

            # notification (no reply expected)
            proc.stdin.write((json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n").encode("utf-8"))
            proc.stdin.flush()

            # 2) tools/list
            tools_resp = call_nl({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            names = {t["name"] for t in tools_resp["result"]["tools"]}
            self.assertTrue({"synapse_agents", "synapse_config", "synapse_run", "synapse_result"}.issubset(names))

            # 3) tools/call -> synapse_run via live mock ACP server
            run_resp = call_nl({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "synapse_run",
                    "arguments": {
                        "to": "custom_acp",
                        "prompt": "Hello via MCP+ACP",
                        "transport": "acp",
                        "acpCommand": [sys.executable, str(mock_acp)],
                    },
                },
            })
            self.assertFalse(run_resp["result"]["isError"])
            body = json.loads(run_resp["result"]["content"][0]["text"])
            self.assertEqual(body["status"], "done")
            self.assertEqual(body["text"], "ACP_OK:Hello via MCP+ACP")

            # 4) Content-Length framing ping check
            raw = json.dumps({"jsonrpc": "2.0", "id": 4, "method": "ping"}).encode("utf-8")
            proc.stdin.write(f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw)
            proc.stdin.flush()
            hdr = proc.stdout.readline().decode("ascii")
            self.assertTrue(hdr.lower().startswith("content-length:"))
            length = int(hdr.split(":", 1)[1].strip())
            _ = proc.stdout.readline()  # empty line
            cl_resp = json.loads(proc.stdout.read(length).decode("utf-8"))
            self.assertEqual(cl_resp["id"], 4)
            self.assertEqual(cl_resp["result"], {})
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()
            proc.wait(timeout=5)

    def test_tui_wake_channel_targets_configured_terminal(self) -> None:
        """验证独立 TUI 回传通道：与原窗口 App 解耦，绑定 Wave/Terminal 等终端窗口并走温和唤醒。"""
        cfg_mod.set_agent_profile("claude", mode="tui", terminal_name="Wave")
        cfg = cfg_mod.load_config()
        self.assertEqual(cfg["agentWakeModes"]["claude"], "tui")
        self.assertEqual(cfg["agentTerminals"]["claude"], "Wave")
        self.assertEqual(cfg["agentApps"]["claude"], "Claude")  # 专属桌面 App 不被污染
        self.assertEqual(cfg_mod.effective_wake_mode("claude", cfg=cfg), "tui")
        self.assertEqual(cfg_mod.effective_terminal_name("claude", cfg=cfg), "Wave")

        calls: list[list[str]] = []

        def fake_run(cmd: list[str], timeout: int = 30):
            calls.append(cmd)
            if "draft-check" in cmd:
                return mock.Mock(returncode=0, stdout=json.dumps({"ok": True, "allEmpty": True}), stderr="")
            return mock.Mock(returncode=0, stdout=json.dumps({"ok": True}), stderr="")

        task = {
            "task": "a" * 32,
            "callerAgent": "claude",
            "callerSession": "claude-tui-1",
            "targetAgent": "agy",
            "targetSession": "agy-1",
            "wakeMode": "auto",
            "callerApp": "",
            "callerWindow": "",
            "callerSendKey": "return",
            "minIdleSeconds": 2.0,
            "idleTimeoutSeconds": 10.0,
        }
        # 1) 未知目标会话：即使无窗口标题也必须先拒绝（绝不盲投或聚焦）
        with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             mock.patch.object(adapters, "_run", side_effect=fake_run), \
             mock.patch.object(adapters, "send_macos_notification", return_value=True) as mock_notify:
            res_unknown = adapters.wake_caller(task, "【Synapse 回传】完成")
        self.assertEqual(res_unknown["status"], "deferred_window_mismatch")
        self.assertEqual(res_unknown["detail"], "unknown_target_session")
        self.assertTrue(mock_notify.called)
        self.assertEqual(calls, [])

        # 2) 创建真实 claude 会话基线后：无窗口定位安全通知；指定 Wave 窗口但缺少原会话绑定/窗格归属时，默认模式亦禁止前台 focus/paste/key
        claude_jsonl = self.claude_projects / "proj-tui" / "claude-tui-1.jsonl"
        claude_jsonl.parent.mkdir(parents=True, exist_ok=True)
        claude_jsonl.write_text(json.dumps({"type": "user", "sessionId": "claude-tui-1", "message": {"role": "user", "content": "hi"}}) + "\n", encoding="utf-8")

        with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             mock.patch.object(adapters, "_run", side_effect=fake_run), \
             mock.patch.object(adapters, "send_macos_notification", return_value=True):
            res_safe = adapters.wake_caller(task, "【Synapse 回传】完成")
        self.assertEqual(res_safe["status"], "notified")
        self.assertEqual(res_safe["wakeChannel"], "tui_terminal_safe_notify")
        self.assertEqual(calls, [])

        task["callerWindow"] = "Wave Terminal - T2"
        with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             mock.patch.object(adapters, "_run", side_effect=fake_run), \
             mock.patch.object(adapters, "send_macos_notification", return_value=True):
            res = adapters.wake_caller(task, "【Synapse 回传】完成")
        self.assertEqual(res["status"], "deferred_window_mismatch")
        self.assertEqual(res["detail"], "terminal_bg_unsupported_host")
        self.assertEqual(calls, [])

    def test_host_auto_integration_mcp_and_skill_roundtrip(self) -> None:
        """验证开源零门槛宿主一键接入：非破坏性写入 4 家宿主 MCP + 独立 Skill，且支持幂等与干净移除。"""
        from synapse import integrate

        fake_home = self.root / "fake-home"
        # 在隔离 HOME 安装 4 家宿主的本地应用包（绝不靠配置文件残留推断已安装），并铺设既有其他 MCP 与注释
        for app_name in ("Antigravity.app", "ChatGPT.app", "Claude.app", "ZCode.app"):
            (fake_home / "Applications" / app_name).mkdir(parents=True, exist_ok=True)
        (fake_home / ".gemini/config").mkdir(parents=True)
        (fake_home / ".gemini/config/mcp_config.json").write_text(
            json.dumps({"mcpServers": {"other-mcp": {"command": "echo"}}}), encoding="utf-8"
        )
        (fake_home / ".codex").mkdir(parents=True)
        (fake_home / ".codex/config.toml").write_text(
            '# user comment\n[mcp_servers.other]\ncommand = "echo"\n', encoding="utf-8"
        )
        (fake_home / ".claude").mkdir(parents=True)
        (fake_home / ".claude.json").write_text(
            json.dumps({"mcpServers": {"other": {"command": "echo"}}}), encoding="utf-8"
        )
        (fake_home / ".zcode/cli").mkdir(parents=True)
        (fake_home / ".zcode/cli/config.json").write_text(
            json.dumps({"mcp": {"servers": {"other": {"command": "echo"}}}}), encoding="utf-8"
        )

        st0 = integrate.status(home=fake_home)
        self.assertEqual(st0["installedCount"], 4)
        self.assertEqual(st0["readyCount"], 0)

        # 第一次一键接入
        res1 = integrate.apply(home=fake_home, command="/usr/local/bin/synapse")
        self.assertEqual(res1["status"]["readyCount"], 4)
        # 保留原有配置与注释，且 R16 仅写 MCP、绝不写回独立 Skill
        codex_toml = (fake_home / ".codex/config.toml").read_text(encoding="utf-8")
        self.assertIn("# user comment", codex_toml)
        self.assertIn("[mcp_servers.other]", codex_toml)
        self.assertIn("[mcp_servers.agent-synapse]", codex_toml)
        self.assertFalse((fake_home / ".codex/skills/agent-synapse/SKILL.md").exists())
        self.assertFalse((fake_home / ".zcode/skills/agent-synapse/SKILL.md").exists())

        # 第二次重复执行必须幂等（不重复写 TOML 节）
        _ = integrate.apply(home=fake_home, command="/usr/local/bin/synapse")
        codex_toml2 = (fake_home / ".codex/config.toml").read_text(encoding="utf-8")
        self.assertEqual(codex_toml2.count("[mcp_servers.agent-synapse]"), 1)

        # 一键移除只删 agent-synapse，保留用户其他 MCP
        rem = integrate.remove(home=fake_home)
        self.assertEqual(rem["status"]["readyCount"], 0)
        self.assertIn("other-mcp", json.loads((fake_home / ".gemini/config/mcp_config.json").read_text())["mcpServers"])
        self.assertNotIn("[mcp_servers.agent-synapse]", (fake_home / ".codex/config.toml").read_text(encoding="utf-8"))
        self.assertIn("[mcp_servers.other]", (fake_home / ".codex/config.toml").read_text(encoding="utf-8"))

    def test_prune_old_records_protects_active_and_caps_history(self) -> None:
        """验证防积压自动清理：保护运行中/待重试任务，清理超期与超量终态任务及临时日志。"""
        d_root = self.synapse_home / "dispatches"
        d_root.mkdir(parents=True, exist_ok=True)
        os.chmod(self.synapse_home, 0o700)
        os.chmod(d_root, 0o700)
        now = int(time.time())

        def make_rec(idx: int, status: str, age_days: int) -> str:
            tid = f"{idx:032x}"
            tdir = d_root / tid
            tdir.mkdir(mode=0o700)
            (tdir / "task.json").write_text(
                json.dumps({"task": tid, "status": status, "updatedAt": now - age_days * 86400}),
                encoding="utf-8",
            )
            os.chmod(tdir / "task.json", 0o600)
            (tdir / "worker.log").write_text("debug log line\n", encoding="utf-8")
            (tdir / "worker.lock").write_text("", encoding="utf-8")
            return tid

        active_id = make_rec(1, "working", age_days=30)         # 运行中：即使超期也绝不删除
        deferred_id = make_rec(2, "deferred_draft", age_days=20) # 待重试：绝不删除
        old_done_id = make_rec(3, "done", age_days=20)          # 超期终态：应删除
        recent_done_1 = make_rec(4, "done", age_days=1)         # 最新终态：应保留并清掉 worker.log/lock
        recent_done_2 = make_rec(5, "woken", age_days=2)        # 超过 max_dispatches=1：应删除

        res = bus.prune_old_records(retention_days=14, max_dispatches=1, dry_run=False)
        self.assertEqual(res["removedDispatches"], 2)
        self.assertTrue((d_root / active_id).is_dir())
        self.assertTrue((d_root / deferred_id).is_dir())
        self.assertFalse((d_root / old_done_id).is_dir())
        self.assertFalse((d_root / recent_done_2).is_dir())
        self.assertTrue((d_root / recent_done_1).is_dir())
        self.assertFalse((d_root / recent_done_1 / "worker.log").exists())
        self.assertFalse((d_root / recent_done_1 / "worker.lock").exists())

        # 软归档 + 恢复 + archived_only 定向清空验证
        arch = bus.archive_task(recent_done_1)
        self.assertIsNotNone(arch.get("archivedAt"))
        unarch = bus.unarchive_task(recent_done_1)
        self.assertNotIn("archivedAt", unarch)
        bus.archive_task(recent_done_1)
        purged = bus.prune_old_records(archived_only=True)
        self.assertEqual(purged["removedDispatches"], 1)
        self.assertFalse((d_root / recent_done_1).is_dir())
        self.assertTrue((d_root / active_id).is_dir())

    def test_desktop_wake_refuses_wrong_window_and_defers_safely(self) -> None:
        """桌面回传遇到窗口标题或会话未匹配时，必须直接安全退避为系统通知，绝不盲目回退到 paste/key 误投。"""
        import subprocess
        from unittest.mock import patch

        calls: list[list[str]] = []

        def fake_run(cmd: list[str], timeout: int = 10):
            calls.append(cmd)
            if len(cmd) >= 2 and cmd[1] == "bg-send":
                return subprocess.CompletedProcess(
                    cmd,
                    1,
                    stdout=json.dumps({"ok": False, "action": "bg-send", "detail": "window_title_not_matched"}),
                    stderr="",
                )
            return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

        task = {
            "task": "mismatch123456",
            "callerAgent": "agy",
            "callerSession": "conv-lead-1",
            "targetAgent": "zcode",
            "targetSession": "sess-1",
            "wakeMode": "app",
            "resolvedWakeMode": "app",
            "callerApp": "Antigravity",
            "callerWindow": "Expected Workspace",
            "minIdleSeconds": 0.0,
        }
        with patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             patch.object(adapters, "_run", side_effect=fake_run), \
             patch.object(adapters, "send_macos_notification") as mock_notify:
            res = adapters.wake_caller(task, "wake message")

        self.assertEqual(res["status"], "deferred_window_mismatch")
        self.assertEqual(res["detail"], "window_title_not_matched")
        self.assertTrue(mock_notify.called)
        # 绝不能退回执行 focus / paste / key
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1], "bg-send")

        # 验证 deferred_window_mismatch 既允许 synapse result 只读提取，也允许 synapse wake-retry 重试
        tid = "c" * 32
        bus.dispatches_root().mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(bus.dispatches_root(), 0o700)
        tdir = bus.dispatches_root() / tid
        tdir.mkdir(mode=0o700, exist_ok=True)
        os.chmod(tdir, 0o700)
        (tdir / "result.txt").write_text("MISMATCH_RECOVERED_OK", encoding="utf-8")
        import hashlib
        rec = {
            "task": tid,
            "mode": "protocol",
            "protocol": "agent-synapse-v1",
            "callerAgent": "agy",
            "callerSession": "conv-lead-1",
            "targetAgent": "codex",
            "targetSession": "codex-1",
            "status": "deferred_window_mismatch", "detail": "window_title_not_matched",
            "wakeMode": "app",
            "resolvedWakeMode": "app",
            "callerApp": "Antigravity",
            "callerWindow": "Expected Workspace",
            "minIdleSeconds": 0.0,
            "resultSha256": hashlib.sha256(b"MISMATCH_RECOVERED_OK").hexdigest(),
            "binding": {"anchor": 0, "transport": "cli"},
            "event": "stop",
            "replySequence": 1,
            "updatedAt": int(time.time()),
        }
        tf = tdir / "task.json"
        tf.write_text(json.dumps(rec), encoding="utf-8")
        os.chmod(tf, 0o600)

        read_res = bus.result_of(tid)
        self.assertEqual(read_res["text"], "MISMATCH_RECOVERED_OK")

        with patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             patch.object(adapters, "_run", return_value=subprocess.CompletedProcess(["bg-send"], 0, stdout=json.dumps({"ok": True, "detail": "ax_press_zero_focus_verified"}), stderr="")):
            retry_res = bus.wake_retry(tid)
        self.assertEqual(retry_res["status"], "woken")

    def test_barrier_group_wake_retry_preserves_full_group_notice(self) -> None:
        """Barrier 组汇聚首次回传退避后，wake_retry 必须重新发送包含全部组员的汇总通知，绝不遗漏第一项。"""
        from unittest.mock import patch

        t1 = "1" * 32
        t2 = "2" * 32
        gid = "barrier-retry-g1"
        gdir = bus.group_folder(gid)
        bus.groups_root().mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(bus.groups_root(), 0o700)
        gdir.mkdir(mode=0o700, exist_ok=True)
        os.chmod(gdir, 0o700)
        gdata = {
            "groupId": gid,
            "groupSize": 2,
            "woken": True, "caller": "agy:conv-lead",
            "tasks": {
                t1: {"target": "zcode:sess_1", "status": "done", "event": "stop", "replySequence": 1},
                t2: {"target": "codex:thread_2", "status": "done", "event": "stop", "replySequence": 1},
            },
        }
        (gdir / "group.json").write_text(json.dumps(gdata), encoding="utf-8")

        bus.dispatches_root().mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(bus.dispatches_root(), 0o700)
        tdir = bus.dispatches_root() / t2
        tdir.mkdir(mode=0o700, exist_ok=True)
        os.chmod(tdir, 0o700)
        rec = {
            "task": t2,
            "mode": "protocol",
            "protocol": "agent-synapse-v1",
            "callerAgent": "agy",
            "callerSession": "conv-lead",
            "targetAgent": "codex",
            "targetSession": "thread_2",
            "groupId": gid,
            "groupSize": 2,
            "status": "deferred_busy",
            "wakeMode": "app",
            "resolvedWakeMode": "app",
            "callerApp": "Antigravity",
            "binding": {"anchor": 0, "transport": "cli"},
            "event": "stop",
            "replySequence": 1,
            "updatedAt": int(time.time()),
        }
        tf = tdir / "task.json"
        tf.write_text(json.dumps(rec), encoding="utf-8")
        os.chmod(tf, 0o600)

        (bus.dispatches_root() / t1).mkdir(mode=0o700)
        bus.save_task(dict(rec, task=t1, targetAgent="zcode", targetSession="sess_1"), "barrier_waiting")
        sent_messages: list[str] = []

        def fake_wake(task_obj, msg: str):
            sent_messages.append(msg)
            return {"status": "woken", "wakeChannel": "app"}

        with patch.object(adapters, "wake_caller", side_effect=fake_wake):
            res = bus.wake_retry(t2)

        self.assertEqual(res["status"], "woken")
        self.assertEqual(len(sent_messages), 1)
        self.assertIn(gid, sent_messages[0])
        self.assertIn(t1[:8], sent_messages[0])
        self.assertIn(t2[:8], sent_messages[0])

    def test_synapse_send_one_way_delivery_via_mcp(self) -> None:
        """验证 MCP synapse_send 单向发送工具：复用安全投递闸门，写入轻量消息记录供监控台统计，但不混入 32 位 hex 派单监听列表。"""
        from unittest.mock import patch
        from synapse import mcp_server

        with patch.object(adapters, "wake_caller", return_value={"status": "woken", "wakeChannel": "app_gentle_flash"}) as mock_wake:
            res = mcp_server.dispatch_tool(
                "synapse_send",
                {"from": "codex:019f0001-0000-7000-8000-000000000d53", "to": "agy:conv-target-1", "text": "Evaluation report ready", "mode": "app", "window": "Demo"},
            )
        self.assertEqual(res["status"], "woken")
        self.assertEqual(res["to"], "agy:conv-target-1")
        self.assertEqual(res["wakeChannel"], "app_gentle_flash")
        self.assertTrue(mock_wake.called)
        called_task, called_msg = mock_wake.call_args[0]
        self.assertEqual(called_task["callerWindow"], "Demo")
        self.assertEqual(called_msg, "Evaluation report ready")

        # 验证已写入轻量 send-* 记录，显式 from 正确归属，供监控台更新「最近交互」与消息计数，且不混入 bus.list_tasks()
        send_dirs = [p for p in bus.dispatches_root().iterdir() if p.is_dir() and p.name.startswith("send-")]
        self.assertEqual(len(send_dirs), 1)
        srec = json.loads((send_dirs[0] / "task.json").read_text(encoding="utf-8"))
        self.assertEqual(srec["mode"], "send")
        self.assertEqual(srec["callerAgent"], "codex")
        self.assertEqual(srec["callerSession"], "019f0001-0000-7000-8000-000000000d53")
        self.assertEqual(srec["targetAgent"], "agy")
        self.assertEqual(srec["targetSession"], "conv-target-1")
        self.assertEqual(srec["prompt"], "Evaluation report ready")
        self.assertEqual(bus.list_tasks(), [])

        # 验证 prepare + send（正文以已有派单 [synapse:<32hex>] 开头）不额外写 send-* 造成双计
        fake_tid = "f" * 32
        fdir = bus.dispatches_root() / fake_tid
        fdir.mkdir(mode=0o700, exist_ok=True)
        (fdir / "task.json").write_text(json.dumps({"task": fake_tid, "status": "prepared"}), encoding="utf-8")
        with patch.object(adapters, "wake_caller", return_value={"status": "woken", "wakeChannel": "app_gentle_flash"}):
            mcp_server.dispatch_tool(
                "synapse_send",
                {"from": "codex:019f0001-test", "to": "agy:conv-target-1", "text": f"[synapse:{fake_tid}]\n\nTask body", "mode": "app"},
            )
        send_dirs_after = [p for p in bus.dispatches_root().iterdir() if p.is_dir() and p.name.startswith("send-")]
        self.assertEqual(len(send_dirs_after), 1)

        pruned = bus.prune_old_records(all_completed=True, dry_run=False)
        self.assertEqual(pruned["removedDispatches"], 1)

    def test_short_task_prefix_and_barrier_sibling_finalization(self) -> None:
        """验证 8 位短 ID 读取/重试、Barrier 组重试后成员收口可归档、清理旧 issue，以及 prune 保护未完成重试组。"""
        import hashlib
        from unittest.mock import patch

        t1 = "a1b2c3d4" + "0" * 24
        t2 = "e5f60718" + "0" * 24
        gid = "barrier-finalize-g2"
        bus.groups_root().mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(bus.groups_root(), 0o700)
        gdir = bus.group_folder(gid)
        gdata = {
            "groupId": gid,
            "groupSize": 2,
            "woken": True, "caller": "agy:conv-lead",
            "tasks": {
                t1: {"target": "zcode:sess_1", "status": "done", "event": "stop", "replySequence": 1},
                t2: {"target": "codex:thread_2", "status": "done", "event": "stop", "replySequence": 1},
            },
        }
        (gdir / "group.json").write_text(json.dumps(gdata), encoding="utf-8")
        # 故意把 group 目录改旧到 20 天前，验证 prune 不会删掉还有待重试成员的 group.json
        old_ts = time.time() - 20 * 86400
        os.utime(gdir, (old_ts, old_ts))

        bus.dispatches_root().mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(bus.dispatches_root(), 0o700)
        for tid, st, txt, extra in [
            (t1, "barrier_waiting", "FIRST_MEMBER_OK", {}),
            (t2, "not_queued", "SECOND_MEMBER_OK", {"issue": "focus_failed"}),
        ]:
            d = bus.dispatches_root() / tid
            d.mkdir(mode=0o700, exist_ok=True)
            os.chmod(d, 0o700)
            (d / "result.txt").write_text(txt, encoding="utf-8")
            rec = {
                "task": tid,
                "mode": "protocol",
                "protocol": "agent-synapse-v1",
                "callerAgent": "agy",
                "callerSession": "conv-lead",
                "targetAgent": "zcode" if tid == t1 else "codex",
                "targetSession": "sess_1" if tid == t1 else "thread_2",
                "groupId": gid,
                "groupSize": 2,
                "status": st,
                "wakeMode": "app",
                "resolvedWakeMode": "app",
                "callerApp": "Antigravity",
                "resultSha256": hashlib.sha256(txt.encode()).hexdigest(),
                "binding": {"anchor": 0, "transport": "cli"},
                "event": "stop",
                "replySequence": 1,
                "updatedAt": int(time.time()),
                **extra,
            }
            tf = d / "task.json"
            tf.write_text(json.dumps(rec), encoding="utf-8")
            os.chmod(tf, 0o600)

        # 1) 8 位短 ID 可直接读两份结果（含 not_queued 状态）
        self.assertEqual(bus.result_of(t1[:8])["text"], "FIRST_MEMBER_OK")
        self.assertEqual(bus.result_of(t2[:8])["text"], "SECOND_MEMBER_OK")

        # 2) prune 必须保护还有待重试成员的 group.json
        prune_preview = bus.prune_old_records(retention_days=14, dry_run=True)
        self.assertEqual(prune_preview["removedGroups"], 0)

        # 3) 用 8 位短 ID 重试 t2 成功后：t2 清除旧 issue，t1 从 barrier_waiting 收口为 done 且可归档
        with patch.object(adapters, "wake_caller", return_value={"status": "woken", "wakeChannel": "app", "receiptVerified": True, "deliveryState": "delivered_verified"}):
            retried = bus.wake_retry(t2[:8])
        self.assertEqual(retried["status"], "woken")
        self.assertIsNone(retried.get("issue"))
        self.assertEqual(bus.status_of(t1[:8])["status"], "done")
        archived = bus.archive_task(t1[:8])
        self.assertIsNotNone(archived.get("archivedAt"))

    def test_zcode_session_table_lookup_and_missing_locator_guard(self) -> None:
        """验证 ZCode 使用 session 表反查标题；缺失定位或 no_composer_found 时绝不降级盲目粘贴，单向发送不误导 result send-。"""
        import sqlite3
        import subprocess
        from unittest.mock import patch

        zdb = Path(os.environ["ZCODE_DB_PATH"])
        with sqlite3.connect(zdb) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS session (id TEXT PRIMARY KEY, title TEXT)")
            conn.execute("INSERT OR REPLACE INTO session (id, title) VALUES (?, ?)", ("sess_real_1", "ZCode Real Title"))
            conn.commit()
        self.assertEqual(adapters._resolve_caller_session_title("zcode", "sess_real_1"), "ZCode Real Title")

        # 缺失标题且无 callerWindow 时，直接安全退避，不调 bg-send/paste；单向 send- 通知不出现 synapse result send-
        calls: list[list[str]] = []
        notifies: list[tuple] = []
        task_missing = {
            "task": "send-abc123456789",
            "callerAgent": "zcode",
            "callerSession": "sess_unknown_999",
            "targetAgent": "zcode",
            "targetSession": "sess_unknown_999",
            "wakeMode": "app",
            "resolvedWakeMode": "app",
            "callerApp": "ZCode",
            "callerWindow": "",
            "minIdleSeconds": 0.0,
        }
        with patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             patch.object(adapters, "_run", side_effect=lambda c, timeout=10: calls.append(c)), \
             patch.object(adapters, "send_macos_notification", side_effect=lambda *a, **kw: notifies.append(a)):
            res = adapters.wake_caller(task_missing, "hello")
        self.assertEqual(res["status"], "deferred_window_mismatch")
        self.assertEqual(res["detail"], "missing_session_locator")
        self.assertEqual(calls, [])
        self.assertNotIn("synapse result send-", str(notifies))

        # 有标题但 bg-send 报 no_composer_found 时，绝不降级到无会话校验的 focus+paste
        calls.clear()
        task_with_title = dict(task_missing, callerSession="sess_real_1", targetSession="sess_real_1")
        def fake_no_composer(cmd, timeout=10):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 1, stdout=json.dumps({"ok": False, "detail": "no_composer_found"}), stderr="")
        with patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             patch.object(adapters, "_run", side_effect=fake_no_composer), \
             patch.object(adapters, "send_macos_notification"):
            res2 = adapters.wake_caller(task_with_title, "hello")
        self.assertEqual(res2["status"], "deferred_window_mismatch")
        self.assertEqual(res2["detail"], "no_composer_found")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1], "bg-send")

    def test_integrate_status_filters_by_host(self) -> None:
        """验证 integrate status --host <id> 仅返回指定宿主并准确统计计数。"""
        from synapse import integrate

        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td)
            bin_dir = fake_home / ".local" / "bin"
            bin_dir.mkdir(parents=True)
            for cli_name in ("opencode", "codex"):
                p = bin_dir / cli_name
                p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                p.chmod(0o755)
            st_one = integrate.status(home=fake_home, host="opencode")
            self.assertEqual(len(st_one["hosts"]), 1)
            self.assertEqual(st_one["hosts"][0]["id"], "opencode")
            self.assertEqual(st_one["installedCount"], 1)
            st_all = integrate.status(home=fake_home, host="all")
            self.assertEqual(len(st_all["hosts"]), 2)
            self.assertEqual(st_all["totalHostsCount"], 2)

    def test_prune_protects_not_queued_barrier_interrupted_no_flash_and_notify_failure(self) -> None:
        """覆盖 5 项边界修复：prune 保护 not_queued、Barrier 成员中断不卡死整组、显式 window+no_composer 不盲贴、noFlash 禁止切窗、通知失败不误报 notified。"""
        import subprocess
        from unittest.mock import patch

        # 1) prune 必须保护超期的 not_queued 任务
        nq_id = "f" * 32
        bus.dispatches_root().mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(bus.dispatches_root(), 0o700)
        nq_dir = bus.dispatches_root() / nq_id
        nq_dir.mkdir(mode=0o700, exist_ok=True)
        os.chmod(nq_dir, 0o700)
        nq_file = nq_dir / "task.json"
        nq_file.write_text(json.dumps({"task": nq_id, "status": "not_queued", "updatedAt": 1}), encoding="utf-8")
        os.chmod(nq_file, 0o600)
        old_ts = time.time() - 30 * 86400
        os.utime(nq_dir, (old_ts, old_ts))
        prune_res = bus.prune_old_records(retention_days=14, dry_run=False)
        self.assertEqual(prune_res["removedDispatches"], 0)
        self.assertTrue(nq_dir.is_dir())

        # 2) Barrier 组中成员 B interrupted 时，必须触发整组唤醒并把成员 A 从 barrier_waiting 收口为 done
        a_id = "3" * 32
        b_id = "4" * 32
        gid = "barrier-interrupt-g3"
        bus.groups_root().mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(bus.groups_root(), 0o700)
        gdir = bus.group_folder(gid)
        (gdir / "group.json").write_text(json.dumps({
            "groupId": gid,
            "groupSize": 2,
            "woken": False, "caller": "agy:lead",
            "tasks": {
                a_id: {"target": "zcode:s1", "status": "done", "event": "stop", "replySequence": 1},
                b_id: {"target": "codex:t2", "status": "working", "event": None},
            },
        }), encoding="utf-8")
        for tid, st in [(a_id, "barrier_waiting"), (b_id, "working")]:
            d = bus.dispatches_root() / tid
            d.mkdir(mode=0o700, exist_ok=True)
            os.chmod(d, 0o700)
            tf = d / "task.json"
            tf.write_text(json.dumps({
                "task": tid, "protocol": "agent-synapse-v1", "callerAgent": "agy", "callerSession": "lead",
                "targetAgent": "zcode" if tid == a_id else "codex", "targetSession": "s1" if tid == a_id else "t2", "groupId": gid, "groupSize": 2,
                "status": st, "wakeMode": "notify", "resolvedWakeMode": "notify", "binding": {"anchor": 0},
                "updatedAt": int(time.time()),
            }), encoding="utf-8")
            os.chmod(tf, 0o600)
        with patch.object(adapters, "wake_caller", return_value={"status": "notified", "wakeChannel": "notify"}) as mw:
            b_rec = bus.load_task(b_id)
            b_rec["event"] = "interrupted"
            bus._record_barrier_member_and_maybe_wake(b_rec, member_status="interrupted")
        self.assertTrue(mw.called)
        self.assertEqual(bus.status_of(a_id)["status"], "done")

        # 3) noFlash=True 遇 react_requires_active_window 直接返回 deferred_no_flash，绝不触发 --allow-flash
        calls: list[list[str]] = []
        def fake_react(cmd, timeout=10):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 1, stdout=json.dumps({"ok": False, "detail": "react_requires_active_window"}), stderr="")
        t_nf = {
            "task": "send-noflash1234", "callerAgent": "agy", "callerSession": "c1",
            "targetAgent": "agy", "targetSession": "c1", "wakeMode": "app", "resolvedWakeMode": "app",
            "callerApp": "Antigravity", "callerWindow": "Demo", "minIdleSeconds": 0.0, "noFlash": True,
        }
        with patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             patch.object(adapters, "_run", side_effect=fake_react), \
             patch.object(adapters, "send_macos_notification", return_value=True):
            nf_res = adapters.wake_caller(t_nf, "hi")
        self.assertEqual(nf_res["status"], "deferred_no_flash")
        self.assertEqual(len(calls), 1)
        self.assertNotIn("--allow-flash", calls[0])

        # 4) 系统通知失败时绝不误报 notified
        cl1_jsonl = self.claude_projects / "proj-nf" / "cl-1.jsonl"
        cl1_jsonl.parent.mkdir(parents=True, exist_ok=True)
        cl1_jsonl.write_text(json.dumps({"type": "user", "sessionId": "cl-1", "message": {"role": "user", "content": "hi"}}) + "\n", encoding="utf-8")
        t_tui = {
            "task": "send-tui123456", "callerAgent": "claude", "callerSession": "cl-1",
            "targetAgent": "claude", "targetSession": "cl-1", "wakeMode": "tui", "resolvedWakeMode": "tui",
            "callerApp": "Wave", "callerWindow": "", "minIdleSeconds": 0.0,
        }
        with patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             patch.object(adapters, "send_macos_notification", return_value=False):
            nfail = adapters.wake_caller(t_tui, "hi")
        self.assertEqual(nfail["status"], "not_queued")


if __name__ == "__main__":
    unittest.main()
