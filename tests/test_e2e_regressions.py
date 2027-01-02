"""Agent Synapse 公开入口（CLI + MCP）端到端回归与核心链路 E2E 套件。

完全隔离运行（独立 SYNAPSE_HOME、临时 SQLite/JSONL 夹具、无真实桌面焦点操作），
覆盖：
1. Barrier 组公开取消（prepared/watching/working × AB/BA 顺序 × CLI/MCP）
2. Barrier 末位 interrupted 不误报 reply_changed
3. Barrier error 成员保留真实组状态与 executionIssue（不因通知成功被擦除）
4. not_queued / deferred_* 重复 confirm 幂等不丢重试入口
5. --no-flash / noFlash 全路径严禁切窗（显式窗口无输入框、TUI 指定窗口、bg-send 空回执/非法 JSON/超时、prepare/run/send）
6. 核心公开链路（CLI/MCP 正常派单与单向发送、短 ID 与歧义、防重复唤醒、草稿/忙碌/错窗/通知失败退避、归档恢复与 prune、integrate --host）
"""
from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from synapse import acp_client, adapters, bus, cli, config, mcp_server  # noqa: E402
from tests._dispatch_fixture import mark_fixture_dispatched  # noqa: E402


def _init_zcode_db(path: Path, session_id: str, title: str = "Alpha Session") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as db:
        db.executescript(
            """
            CREATE TABLE session (id TEXT PRIMARY KEY, title TEXT, time_deleted INTEGER, parent_id TEXT, time_archived INTEGER);
            CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, sequence INTEGER, data TEXT);
            CREATE TABLE part (id TEXT PRIMARY KEY, session_id TEXT, message_id TEXT, sequence INTEGER, data TEXT);
            """
        )
        db.execute("INSERT INTO session VALUES (?, ?, NULL, NULL, NULL)", (session_id, title))
        db.commit()


def _add_zcode_msg(
    path: Path,
    session_id: str,
    seq: int,
    role: str,
    text: str,
    finish: str | None = None,
    parent_id: str | None = None,
) -> str:
    mid = f"msg_{seq}"
    if role == "user":
        data: dict = {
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
    else:
        data = {
            "role": "assistant",
            "parentID": parent_id or f"msg_{seq - 1}",
            "finish": finish or "stop",
            "time": {"completed": 1700000001},
            "semantics": {"uiVisibility": "visible"},
        }
    part_data = {"type": "text", "text": text, "semantics": {"uiVisibility": "visible"}}
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO message VALUES (?, ?, ?, ?)", (mid, session_id, seq, json.dumps(data)))
        db.execute("INSERT INTO part VALUES (?, ?, ?, 1, ?)", (f"part_{seq}", session_id, mid, json.dumps(part_data)))
        db.commit()
    return mid


def _append_jsonl(path: Path, row: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def _run_cli(argv: list[str], stdin_text: str = "") -> dict:
    old_stdin = sys.stdin
    try:
        sys.stdin = io.StringIO(stdin_text)
        data = cli.main(argv)
        return {"code": 0, "data": data if isinstance(data, dict) else {"result": data}}
    except Exception as exc:
        return {"code": 1, "data": {"error": str(exc)}}
    finally:
        sys.stdin = old_stdin


def _run_mcp(tool_name: str, arguments: dict) -> dict:
    resp = mcp_server.handle_rpc_message({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool_name, "arguments": arguments},
    })
    assert resp is not None
    result = resp.get("result") or {}
    text = (result.get("content") or [{}])[0].get("text") or "{}"
    return {"isError": bool(result.get("isError")), "data": json.loads(text)}


class TestSynapseE2ERegressions(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.synapse_home = self.root / "synapse-home"
        self.zcode_db = self.root / "zcode.sqlite"
        self.codex_home = self.root / "codex-home"
        self.agy_brain = self.root / "agy-brain"
        self.codex_sessions = self.codex_home / "sessions"
        self.codex_sessions.mkdir(parents=True, exist_ok=True)
        self.agy_brain.mkdir(parents=True, exist_ok=True)
        _init_zcode_db(self.zcode_db, "zc-a", "Alpha Session")
        self.fast_settle = {"stop": 0.02, "error": 0.02, "interrupted": 0.02}

        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.root / "fake-home"),
                "SYNAPSE_HOME": str(self.synapse_home),
                "SYNAPSE_DISABLE_LAUNCHCTL": "1",
                "ZCODE_DB_PATH": str(self.zcode_db),
                "CODEX_HOME": str(self.codex_home),
                "AGY_BRAIN_DIR": str(self.agy_brain),
                "SYNAPSE_CALLER_AGENT": "",
                "SYNAPSE_CALLER_SESSION": "",
            },
            clear=False,
        )
        self.env_patch.start()

    def tearDown(self) -> None:
        self.env_patch.stop()
        self.tmp.cleanup()

    def _setup_codex_rollout(self, thread_id: str) -> Path:
        rollout = self.codex_sessions / f"rollout-2026-{thread_id}.jsonl"
        _append_jsonl(rollout, {"type": "session_meta", "payload": {"id": thread_id}})
        state_db = self.codex_home / "state_5.sqlite"
        with sqlite3.connect(state_db) as db:
            db.execute("CREATE TABLE IF NOT EXISTS threads (id TEXT PRIMARY KEY, rollout_path TEXT, title TEXT, archived INTEGER)")
            db.execute("INSERT OR REPLACE INTO threads VALUES (?, ?, ?, 0)", (thread_id, str(rollout), f"Codex {thread_id[:8]}"))
            db.commit()
        return rollout

    # ------------------------------------------------------------------
    # 1. Barrier 组公开取消回归（prepared / watching / working × AB / BA）
    # ------------------------------------------------------------------
    def test_barrier_public_cancel_cli_and_mcp_both_orders(self) -> None:
        uuids = {
            "cancel_first_prepared": "11111111-1111-4111-8111-111111111111",
            "cancel_second_watching": "22222222-2222-4222-8222-222222222222",
            "cancel_working_protocol": "33333333-3333-4333-8333-333333333333",
        }
        for order in ("cancel_first_prepared", "cancel_second_watching", "cancel_working_protocol"):
            gid = f"grp-{order}"
            cx_id = uuids[order]
            if order == "cancel_working_protocol":
                # 协议任务处于 working 时通过 CLI 取消，同组另一成员完成后整组唤醒一次
                rollout = self._setup_codex_rollout(cx_id)
                notices: list[str] = []
                prep_b = _run_cli(
                    ["prepare", "--from", "agy:lead", "--to", f"codex:{cx_id}", "--wake-mode", "notify", "--group", gid, "--group-size", "2"],
                    stdin_text="check B",
                )
                self.assertEqual(prep_b["code"], 0)
                tid_b = prep_b["data"]["task"]

                # 先建一个协议任务并置为 working
                with mock.patch.object(bus, "run_protocol_worker", return_value={"status": "working"}):
                    bus.run_protocol_dispatch(
                        "opencode", "check A", caller_spec="agy:lead",
                        wake_mode="notify", group_id=gid, group_size=2, background=False,
                    )
                # 模拟已进入 working 状态
                tid_a = next(k for k in bus.group_status(gid)["tasks"] if k != tid_b)
                with bus.locked(bus.task_folder(tid_a)):
                    rec_a = bus.load_task(tid_a)
                    bus.save_task(rec_a, "working")

                with mock.patch.object(adapters, "send_macos_notification", side_effect=lambda *a, **kw: notices.append(a[2]) or True):
                    can = _run_cli(["cancel", tid_a])
                    self.assertEqual(can["code"], 0)
                    self.assertEqual(can["data"]["status"], "cancelled")

                    _append_jsonl(rollout, {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": prep_b["data"]["marker"] + "check B"}]}})
                    mark_fixture_dispatched(prep_b["data"], "check B")
                    self.assertEqual(_run_cli(["confirm", tid_b, "--no-launch"])["code"], 0)
                    _append_jsonl(rollout, {"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "BBB_OK"}})
                    bus.watch(tid_b, settle_map=self.fast_settle)

                self.assertEqual(len(notices), 1)
                g = bus.group_status(gid)
                self.assertTrue(g["woken"])
                self.assertEqual(g["tasks"][tid_a]["status"], "cancelled")
                self.assertEqual(g["tasks"][tid_b]["status"], "done")
                self.assertEqual(bus.result_of(tid_b)["text"], "BBB_OK")
                self.assertEqual(_run_cli(["archive", tid_b])["code"], 0)
                continue

            rollout = self._setup_codex_rollout(cx_id)
            notices = []
            prep_a = _run_cli(
                ["prepare", "--from", "agy:lead", "--to", "zcode:zc-a", "--wake-mode", "notify", "--group", gid, "--group-size", "2"],
                stdin_text="task A",
            )
            prep_b = _run_cli(
                ["prepare", "--from", "agy:lead", "--to", f"codex:{cx_id}", "--wake-mode", "notify", "--group", gid, "--group-size", "2"],
                stdin_text="task B",
            )
            tid_a, tid_b = prep_a["data"]["task"], prep_b["data"]["task"]

            with mock.patch.object(adapters, "send_macos_notification", side_effect=lambda *a, **kw: notices.append(a[2]) or True):
                if order == "cancel_first_prepared":
                    # A 在 prepared 直接经 CLI 取消，再让 B 完成
                    res_can = _run_cli(["cancel", tid_a])
                    self.assertEqual(res_can["code"], 0)
                    self.assertEqual(len(notices), 0)

                    _append_jsonl(rollout, {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": prep_b["data"]["marker"] + "task B"}]}})
                    mark_fixture_dispatched(prep_b["data"], "task B")
                    _run_cli(["confirm", tid_b, "--no-launch"])
                    _append_jsonl(rollout, {"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "BBB_OK"}})
                    bus.watch(tid_b, settle_map=self.fast_settle)
                else:
                    # B 先完成进入 barrier_waiting，A 已 watching 时经 MCP synapse_cancel 取消
                    _add_zcode_msg(self.zcode_db, "zc-a", 1, "user", prep_a["data"]["marker"] + "task A")
                    mark_fixture_dispatched(prep_a["data"], "task A")
                    _run_cli(["confirm", tid_a, "--no-launch"])
                    _append_jsonl(rollout, {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": prep_b["data"]["marker"] + "task B"}]}})
                    mark_fixture_dispatched(prep_b["data"], "task B")
                    _run_cli(["confirm", tid_b, "--no-launch"])
                    _append_jsonl(rollout, {"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "BBB_OK"}})
                    bus.watch(tid_b, settle_map=self.fast_settle)
                    self.assertEqual(bus.status_of(tid_b)["status"], "barrier_waiting")
                    self.assertEqual(len(notices), 0)

                    mcp_can = _run_mcp("synapse_cancel", {"task": tid_a})
                    self.assertFalse(mcp_can["isError"])
                    self.assertEqual(mcp_can["data"]["status"], "cancelled")

            self.assertEqual(len(notices), 1, f"{order}: expected exactly 1 group notice")
            g = bus.group_status(gid)
            self.assertTrue(g["woken"])
            self.assertEqual(g["tasks"][tid_a]["status"], "cancelled")
            self.assertEqual(g["tasks"][tid_b]["status"], "done")
            self.assertEqual(bus.result_of(tid_b)["text"], "BBB_OK")
            with self.assertRaisesRegex(ValueError, "no_confirmed_receipt"):
                bus.result_of(tid_a)
            # 正常成员可归档，不再卡在 barrier_waiting
            self.assertEqual(_run_cli(["archive", tid_b])["code"], 0)

    # ------------------------------------------------------------------
    # 2. Barrier 末位 interrupted 不误报 reply_changed
    # ------------------------------------------------------------------
    def test_barrier_last_member_interrupted_returns_no_confirmed_receipt(self) -> None:
        gid = "grp-int-last"
        cx_id = "44444444-4444-4444-8444-444444444444"
        rollout = self._setup_codex_rollout(cx_id)
        prep_a = bus.prepare("agy:lead", "zcode:zc-a", "task A", wake_mode="notify", group_id=gid, group_size=2)
        prep_b = bus.prepare("agy:lead", f"codex:{cx_id}", "task B", wake_mode="notify", group_id=gid, group_size=2)
        tid_a, tid_b = prep_a["task"], prep_b["task"]

        _add_zcode_msg(self.zcode_db, "zc-a", 10, "user", prep_a["marker"] + "task A")
        mark_fixture_dispatched(prep_a, "task A")
        bus.confirm(tid_a, no_launch=True)
        _append_jsonl(rollout, {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": prep_b["marker"] + "task B"}]}})
        mark_fixture_dispatched(prep_b, "task B")
        bus.confirm(tid_b, no_launch=True)

        notices: list[str] = []
        with mock.patch.object(adapters, "send_macos_notification", side_effect=lambda *a, **kw: notices.append(a[2]) or True):
            # B 先正常完成
            _append_jsonl(rollout, {"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "B_DONE"}})
            bus.watch(tid_b, settle_map=self.fast_settle)
            self.assertEqual(bus.status_of(tid_b)["status"], "barrier_waiting")

            # A 后中断（无回复，追加新用户输入）
            _add_zcode_msg(self.zcode_db, "zc-a", 11, "user", "new user prompt")
            bus.watch(tid_a, settle_map=self.fast_settle)

        self.assertEqual(len(notices), 1)
        self.assertEqual(bus.status_of(tid_b)["status"], "done")
        self.assertEqual(bus.result_of(tid_b)["text"], "B_DONE")
        # 关键回归：末位中断必须报 no_confirmed_receipt，绝不能误报 reply_changed
        with self.assertRaisesRegex(ValueError, "no_confirmed_receipt"):
            bus.result_of(tid_a)
        cli_res = _run_cli(["result", tid_a])
        self.assertNotEqual(cli_res["code"], 0)
        self.assertEqual(cli_res["data"].get("error"), "no_confirmed_receipt")

    # ------------------------------------------------------------------
    # 3. Barrier error 成员保留真实组状态与 executionIssue
    # ------------------------------------------------------------------
    def test_barrier_error_preserves_member_status_and_execution_issue(self) -> None:
        gid = "grp-err-fid"
        cx_id = "55555555-5555-4555-8555-555555555555"
        rollout = self._setup_codex_rollout(cx_id)
        prep_b = bus.prepare("agy:lead", f"codex:{cx_id}", "task B", wake_mode="notify", group_id=gid, group_size=2)
        tid_b = prep_b["task"]
        _append_jsonl(rollout, {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": prep_b["marker"] + "task B"}]}})
        mark_fixture_dispatched(prep_b, "task B")
        bus.confirm(tid_b, no_launch=True)

        notices: list[str] = []
        with mock.patch.object(adapters, "send_macos_notification", side_effect=lambda *a, **kw: notices.append(a[2]) or True):
            # B 先正常完成
            _append_jsonl(rollout, {"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "B_OK"}})
            bus.watch(tid_b, settle_map=self.fast_settle)

            # A 为协议任务后失败（worker_failed, returncode=42），触发整组通知成功
            fake_err = acp_client.ProtocolRunResult(
                ok=False, transport="cli", text="", error="worker_failed", returncode=42,
            )
            with mock.patch.object(acp_client, "execute_protocol_prompt", return_value=fake_err):
                out_a = bus.run_protocol_dispatch(
                    "opencode", "fail A", caller_spec="agy:lead",
                    wake_mode="notify", group_id=gid, group_size=2, background=False,
                )
        tid_a = out_a["task"]
        self.assertEqual(len(notices), 1)
        g = bus.group_status(gid)
        self.assertEqual(g["tasks"][tid_a]["status"], "error")
        self.assertEqual(g["tasks"][tid_a].get("executionIssue"), "worker_failed")
        st_a = bus.status_of(tid_a)
        self.assertEqual(st_a["status"], "error")
        self.assertEqual(st_a.get("executionIssue"), "worker_failed")
        self.assertEqual(st_a.get("issue"), "worker_failed")
        self.assertEqual(st_a.get("returncode"), 42)
        self.assertEqual(bus.status_of(tid_b)["status"], "done")

    # ------------------------------------------------------------------
    # 4. not_queued 重复 confirm 幂等，不丢重试入口
    # ------------------------------------------------------------------
    def test_repeat_confirm_on_not_queued_is_idempotent(self) -> None:
        gid = "grp-rep-conf"
        cx_id = "66666666-6666-4666-8666-666666666666"
        rollout = self._setup_codex_rollout(cx_id)
        prep_a = bus.prepare("agy:lead", "zcode:zc-a", "A", wake_mode="notify", group_id=gid, group_size=2)
        prep_b = bus.prepare("agy:lead", f"codex:{cx_id}", "B", wake_mode="notify", group_id=gid, group_size=2)
        tid_a, tid_b = prep_a["task"], prep_b["task"]

        _add_zcode_msg(self.zcode_db, "zc-a", 20, "user", prep_a["marker"] + "A")
        mark_fixture_dispatched(prep_a, "A")
        bus.confirm(tid_a, no_launch=True)
        _append_jsonl(rollout, {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": prep_b["marker"] + "B"}]}})
        mark_fixture_dispatched(prep_b, "B")
        bus.confirm(tid_b, no_launch=True)

        # A 完成，B 完成但通知首次失败 -> B=not_queued, A=barrier_waiting
        _add_zcode_msg(self.zcode_db, "zc-a", 21, "assistant", "A_OK", finish="stop")
        bus.watch(tid_a, settle_map=self.fast_settle)
        _append_jsonl(rollout, {"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "B_OK"}})
        with mock.patch.object(adapters, "send_macos_notification", return_value=False):
            bus.watch(tid_b, settle_map=self.fast_settle)
        self.assertEqual(bus.status_of(tid_b)["status"], "not_queued")

        # 重复 confirm B --no-launch 绝不能把 not_queued 改回 watching
        again = _run_cli(["confirm", tid_b, "--no-launch"])
        self.assertEqual(again["code"], 0)
        self.assertEqual(again["data"]["status"], "not_queued")

        # 重试仍然有效且唤醒整组，A 收口为 done 可归档
        notices: list[str] = []
        with mock.patch.object(adapters, "send_macos_notification", side_effect=lambda *a, **kw: notices.append(a[2]) or True):
            retried = _run_cli(["wake-retry", tid_b[:8]])
        self.assertEqual(retried["code"], 0)
        self.assertEqual(len(notices), 1)
        self.assertIn(tid_a[:8], notices[0])
        self.assertIn(tid_b[:8], notices[0])
        self.assertEqual(bus.status_of(tid_a)["status"], "done")
        self.assertEqual(_run_cli(["archive", tid_a])["code"], 0)

    # ------------------------------------------------------------------
    # 5. --no-flash / noFlash 全路径严禁切窗与前台动作（CLI + MCP）
    # ------------------------------------------------------------------
    def test_no_flash_strictly_blocks_all_foreground_paths_cli_and_mcp(self) -> None:
        forbidden_cmds = {"focus", "click", "paste", "key"}

        def assert_no_foreground(recorded_cmds: list[list[str]]) -> None:
            for cmd in recorded_cmds:
                self.assertNotIn("--allow-flash", cmd, f"forbidden --allow-flash in {cmd}")
                sub = cmd[1] if len(cmd) > 1 else ""
                self.assertNotIn(sub, forbidden_cmds, f"forbidden foreground command {sub} in {cmd}")

        # 5a) 显式 --window 但无反查标题 + no_composer_found / no_ax_windows
        for err_detail in ("no_composer_found", "no_ax_windows"):
            calls: list[list[str]] = []
            notifies: list[tuple] = []

            def fake_run(cmd: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
                calls.append(list(cmd))
                return subprocess.CompletedProcess(cmd, 1, stdout=json.dumps({"ok": False, "detail": err_detail}), stderr="")

            with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
                 mock.patch.object(adapters, "_run", side_effect=fake_run), \
                 mock.patch.object(adapters, "send_macos_notification", side_effect=lambda *a, **kw: notifies.append(a) or True):
                r_cli = _run_cli(["send", "--to", "agy:missing", "--text", "sample", "--window", "Exact-project", "--no-flash"])
                r_mcp = _run_mcp("synapse_send", {"to": "agy:missing", "text": "sample", "window": "Exact-project", "noFlash": True})

            self.assertEqual(r_cli["data"]["status"], "deferred_no_flash")
            self.assertEqual(r_mcp["data"]["status"], "deferred_no_flash")
            self.assertEqual(len(notifies), 2)
            assert_no_foreground(calls)

        # 5b) 指定窗口的 TUI + --no-flash（CLI + MCP）
        calls_tui: list[list[str]] = []
        notifies_tui: list[tuple] = []
        with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             mock.patch.object(adapters, "_run", side_effect=lambda cmd, timeout=30: calls_tui.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0, "", "")), \
             mock.patch.object(adapters, "send_macos_notification", side_effect=lambda *a, **kw: notifies_tui.append(a) or True):
            r_cli = _run_cli(["send", "--to", "claude:example", "--text", "sample", "--window", "Exact-project", "--mode", "tui", "--app", "Wave", "--no-flash"])
            r_mcp = _run_mcp("synapse_send", {"to": "claude:example", "text": "sample", "window": "Exact-project", "mode": "tui", "app": "Wave", "noFlash": True})
        self.assertEqual(r_cli["data"]["status"], "deferred_no_flash")
        self.assertEqual(r_mcp["data"]["status"], "deferred_no_flash")
        self.assertEqual(len(notifies_tui), 2)
        assert_no_foreground(calls_tui)

        # 5c) bg-send 空回执 / 非法 JSON / 超时：无论是否开 --no-flash 都绝不降级前台或盲目重发
        for mode_case in ("empty_stdout", "invalid_json", "timeout"):
            calls_unc: list[list[str]] = []
            notifies_unc: list[tuple] = []

            def fake_uncertain(cmd: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
                calls_unc.append(list(cmd))
                if mode_case == "timeout":
                    raise subprocess.TimeoutExpired(cmd, timeout)
                if mode_case == "invalid_json":
                    return subprocess.CompletedProcess(cmd, 1, stdout="not-json", stderr="")
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

            with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
                 mock.patch.object(adapters, "_run", side_effect=fake_uncertain), \
                 mock.patch.object(adapters, "send_macos_notification", side_effect=lambda *a, **kw: notifies_unc.append(a) or True):
                r1 = _run_cli(["send", "--to", "zcode:zc-a", "--text", "sample", "--window", "Exact-project", "--no-flash"])
                r2 = _run_mcp("synapse_send", {"to": "zcode:zc-a", "text": "sample", "window": "Exact-project", "noFlash": True})
            self.assertEqual(r1["data"]["status"], "deferred_no_flash")
            self.assertEqual(r2["data"]["status"], "deferred_no_flash")
            self.assertEqual(len(calls_unc), 2)  # 每次只调用一次 bg-send，绝不盲目重发
            self.assertEqual(len(notifies_unc), 2)
            assert_no_foreground(calls_unc)

        # 5d) prepare / run 也支持 --no-flash 和 noFlash 并持久化
        p_cli = _run_cli(["prepare", "--from", "agy:lead", "--to", "zcode:zc-a", "--wake-mode", "app", "--no-flash"], stdin_text="body")
        self.assertEqual(p_cli["code"], 0)
        self.assertTrue(bus.load_task(p_cli["data"]["task"]).get("noFlash"))

        p_mcp = _run_mcp("synapse_prepare", {"from": "agy:lead", "to": "zcode:zc-a", "prompt": "body2", "wakeMode": "app", "noFlash": True})
        self.assertFalse(p_mcp["isError"])
        self.assertTrue(bus.load_task(p_mcp["data"]["task"]).get("noFlash"))

        # 5e) 后台 SkyLight 成功时，noFlash=True 不阻碍直接返回 woken/app_bg_skylight
        with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             mock.patch.object(adapters, "_run", return_value=subprocess.CompletedProcess(["gui"], 0, json.dumps({"ok": True, "detail": "skylight_zero_raise_verified"}), "")):
            r_sl = _run_cli(["send", "--to", "zcode:zc-a", "--text", "hi", "--no-flash"])
        self.assertEqual(r_sl["data"]["status"], "woken")
        self.assertEqual(r_sl["data"]["wakeChannel"], "app_bg_skylight")

    # ------------------------------------------------------------------
    # 6. 短 ID 歧义、防注入校验、Codex 默认队列 vs 显式 app
    # ------------------------------------------------------------------
    def test_short_id_ambiguity_and_codex_route_override(self) -> None:
        # 制造两个同前缀 32 位 hex 任务目录，验证 resolve_task_id 报 ambiguous_task_prefix
        droot = bus.dispatches_root()
        droot.mkdir(mode=0o700, parents=True, exist_ok=True)
        t1 = "abcdef01" + "1" * 24
        t2 = "abcdef01" + "2" * 24
        (droot / t1).mkdir(mode=0o700)
        (droot / t2).mkdir(mode=0o700)
        with self.assertRaisesRegex(ValueError, "ambiguous_task_prefix"):
            bus.resolve_task_id("abcdef01")
        self.assertEqual(bus.resolve_task_id(t1), t1)

        # Codex 默认走 codex_queue，显式 --mode app 走桌面路由
        self.assertEqual(adapters.resolve_wake_mode("codex", "auto", None), "codex_queue")
        self.assertEqual(adapters.resolve_wake_mode("codex", "app", None), "app")

    # ------------------------------------------------------------------
    # 7. 无工作区受控临时区（~/.agent-synapse/workspace/）与 prune 定期清理
    # ------------------------------------------------------------------
    def test_protocol_isolated_workspace_fallback_and_prune(self) -> None:
        non_git_dir = self.root / "plain-dir"
        non_git_dir.mkdir(parents=True, exist_ok=True)
        git_dir = self.root / "repo-dir"
        (git_dir / ".git").mkdir(parents=True, exist_ok=True)
        sub_git_dir = git_dir / "nested" / "sub"
        sub_git_dir.mkdir(parents=True, exist_ok=True)

        # 若外部 TMPDIR 位于某个 Git 工作树内，优先在仓外临时目录建非 Git 夹具；
        # 若沙箱禁止写仓外目录，则将 _is_in_git_repo 的祖先 .git 扫描边界收口到 self.root 内，
        # 保证 non_git_dir 满足“不在 Git 仓内”的用例前提，同时 sub_git_dir 仍走真实 .git 探测。
        git_boundary_patch = None
        if bus._is_in_git_repo(non_git_dir):
            external_non_git: Path | None = None
            for base in ("/tmp", "/var/tmp"):
                try:
                    base_path = Path(base)
                    if not base_path.is_dir() or bus._is_in_git_repo(base_path):
                        continue
                    extra_tmp = tempfile.TemporaryDirectory(prefix="synapse-nongit-", dir=base)
                    self.addCleanup(extra_tmp.cleanup)
                    cand = Path(extra_tmp.name) / "plain-dir"
                    cand.mkdir(parents=True, exist_ok=True)
                    if not bus._is_in_git_repo(cand):
                        external_non_git = cand
                        break
                except OSError:
                    continue
            if external_non_git is not None:
                non_git_dir = external_non_git
            else:
                root_resolved = self.root.resolve()
                orig_exists = Path.exists

                def _bounded_exists(p: Path) -> bool:
                    if p.name == ".git":
                        parent_res = p.parent.resolve()
                        if parent_res != root_resolved and root_resolved not in parent_res.parents:
                            return False
                    return orig_exists(p)

                git_boundary_patch = mock.patch.object(Path, "exists", _bounded_exists)
                git_boundary_patch.start()
                self.addCleanup(git_boundary_patch.stop)

        self.assertFalse(bus._is_in_git_repo(non_git_dir))
        self.assertTrue(bus._is_in_git_repo(sub_git_dir))

        fake_ok = acp_client.ProtocolRunResult(ok=True, transport="cli", text="OK", returncode=0)
        old_cwd = os.getcwd()
        try:
            # 7a) 未传 --cwd 且当前不在 Git 仓 -> 自动落到 SYNAPSE_HOME/workspace/<task_id>
            os.chdir(non_git_dir)
            with mock.patch.object(acp_client, "execute_protocol_prompt", return_value=fake_ok):
                res_iso = bus.run_protocol_dispatch("opencode", "hello", caller_spec="agy:lead", background=False)
            tid_iso = res_iso["task"]
            rec_iso = bus.load_task(tid_iso)
            expected_ws = (self.synapse_home / "workspace" / tid_iso).resolve()
            self.assertTrue(rec_iso.get("isolatedWorkspace"))
            self.assertEqual(Path(rec_iso["cwd"]).resolve(), expected_ws)
            self.assertTrue(expected_ws.is_dir())

            # 7b) 未传 --cwd 但当前在 Git 仓子目录 -> 继承当前目录，不建临时工作区
            os.chdir(sub_git_dir)
            with mock.patch.object(acp_client, "execute_protocol_prompt", return_value=fake_ok):
                res_git = bus.run_protocol_dispatch("opencode", "hello", caller_spec="agy:lead", background=False)
            rec_git = bus.load_task(res_git["task"])
            self.assertFalse(rec_git.get("isolatedWorkspace"))
            self.assertEqual(Path(rec_git["cwd"]).resolve(), sub_git_dir.resolve())

            # 7c) 显式传 --cwd（即使是非 Git 目录）-> 尊重显式路径
            os.chdir(non_git_dir)
            with mock.patch.object(acp_client, "execute_protocol_prompt", return_value=fake_ok):
                res_exp = bus.run_protocol_dispatch(
                    "opencode", "hello", caller_spec="agy:lead", cwd=str(non_git_dir), background=False
                )
            rec_exp = bus.load_task(res_exp["task"])
            self.assertFalse(rec_exp.get("isolatedWorkspace"))
            self.assertEqual(Path(rec_exp["cwd"]).resolve(), non_git_dir.resolve())
        finally:
            os.chdir(old_cwd)

        # 7d) prune --all-completed 自动回收受控临时工作区
        (expected_ws / "scratch.tmp").write_text("temp", encoding="utf-8")
        pruned = bus.prune_old_records(all_completed=True, dry_run=False)
        self.assertGreaterEqual(pruned["removedDispatches"], 1)
        self.assertFalse(expected_ws.exists())

    # ------------------------------------------------------------------
    # 8. R1 验收反例回归：迟到 worker 不覆盖取消、未齐组不被 prune、错误码/原因保真、3 成员通知不截断、严格回执与全 MCP 工具
    # ------------------------------------------------------------------
    def test_r1_late_worker_does_not_overwrite_cancelled_not_queued(self) -> None:
        gid = "grp-r1-late"
        cx_id = "77777777-7777-4777-8777-777777777777"
        rollout = self._setup_codex_rollout(cx_id)
        prep_b = _run_cli(
            ["prepare", "--from", "agy:lead", "--to", f"codex:{cx_id}", "--wake-mode", "notify", "--group", gid, "--group-size", "2"],
            stdin_text="task B",
        )
        tid_b = prep_b["data"]["task"]
        _append_jsonl(rollout, {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": prep_b["data"]["marker"] + "task B"}]}})
        mark_fixture_dispatched(prep_b["data"], "task B")
        self.assertFalse(_run_mcp("synapse_confirm", {"task": tid_b, "noLaunch": True})["isError"])
        _append_jsonl(rollout, {"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "B_READY"}})
        bus.watch(tid_b, settle_map=self.fast_settle)
        self.assertEqual(_run_mcp("synapse_status", {"task": tid_b})["data"]["status"], "barrier_waiting")

        # 注册成员 A，并在协议执行期间触发 MCP 取消 + 首次通知失败 -> A 进入 status=not_queued, event=cancelled
        def fake_exec(**kwargs):
            with mock.patch.object(adapters, "send_macos_notification", return_value=False):
                # 找出同组除 B 外的 A 并取消
                tid_a_inner = next(k for k in bus.group_status(gid)["tasks"] if k != tid_b)
                can = _run_mcp("synapse_cancel", {"task": tid_a_inner})
                self.assertEqual(can["data"]["status"], "not_queued")
                self.assertEqual(can["data"]["event"], "cancelled")
            return acp_client.ProtocolRunResult(ok=True, transport="cli", text="LATE_OK", returncode=0)

        with mock.patch.object(acp_client, "execute_protocol_prompt", side_effect=fake_exec):
            bus.run_protocol_dispatch("opencode", "slow A", caller_spec="agy:lead", wake_mode="notify", group_id=gid, group_size=2, background=False)

        tid_a = next(k for k in bus.group_status(gid)["tasks"] if k != tid_b)
        # 迟到 worker 返回后，A 仍必须保持 not_queued + event=cancelled，绝不能被覆写成 barrier_waiting 或可读 LATE_OK
        st_a = bus.status_of(tid_a)
        self.assertEqual(st_a["status"], "not_queued")
        self.assertEqual(st_a["event"], "cancelled")
        with self.assertRaisesRegex(ValueError, "no_confirmed_receipt"):
            bus.result_of(tid_a)

        # 通过 MCP synapse_wake_retry 重试，整组唤醒成功且 B 收口为 done 可通过 MCP synapse_result 读取与归档
        notices: list[str] = []
        with mock.patch.object(adapters, "send_macos_notification", side_effect=lambda *a, **kw: notices.append(a[2]) or True):
            ret = _run_mcp("synapse_wake_retry", {"task": tid_a[:8]})
        self.assertFalse(ret["isError"])
        self.assertEqual(ret["data"]["status"], "cancelled")
        self.assertEqual(len(notices), 1)
        self.assertEqual(bus.status_of(tid_b)["status"], "done")
        mcp_res = _run_mcp("synapse_result", {"task": tid_b})
        self.assertFalse(mcp_res["isError"])
        self.assertEqual(mcp_res["data"]["text"], "B_READY")
        self.assertFalse(_run_mcp("synapse_list", {"limit": 10})["isError"])

    def test_r1_incomplete_group_protected_from_prune_and_full_3member_notice(self) -> None:
        gid = "grp-r1-3m"
        fake_err = acp_client.ProtocolRunResult(ok=False, transport="cli", text="", error="worker_failed", returncode=42)
        with mock.patch.object(acp_client, "execute_protocol_prompt", return_value=fake_err):
            r1 = bus.run_protocol_dispatch("opencode", "m1", caller_spec="agy:lead", wake_mode="notify", group_id=gid, group_size=3, background=False)
        t1 = r1["task"]
        # 此时仅注册 1/3 成员且已 error；prune --all-completed 绝不能删除未齐组或该成员
        pruned = bus.prune_old_records(all_completed=True, dry_run=False)
        self.assertEqual(pruned["removedGroups"], 0)
        self.assertEqual(bus.status_of(t1)["status"], "error")

        # 补齐第 2、3 成员（带常规 UUID 会话），验证 3 成员整组通知正文不被 180 字符截断
        fake_ok2 = acp_client.ProtocolRunResult(ok=True, transport="cli", text="OK2", session_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
        fake_ok3 = acp_client.ProtocolRunResult(ok=True, transport="cli", text="OK3", session_id="bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
        notices: list[str] = []
        with mock.patch.object(adapters, "send_macos_notification", side_effect=lambda *a, **kw: notices.append(a[2]) or True):
            with mock.patch.object(acp_client, "execute_protocol_prompt", return_value=fake_ok2):
                r2 = bus.run_protocol_dispatch("opencode", "m2", caller_spec="agy:lead", wake_mode="notify", group_id=gid, group_size=3, background=False)
            with mock.patch.object(acp_client, "execute_protocol_prompt", return_value=fake_ok3):
                r3 = bus.run_protocol_dispatch("opencode", "m3", caller_spec="agy:lead", wake_mode="notify", group_id=gid, group_size=3, background=False)
        self.assertEqual(len(notices), 1)
        for tid in (t1, r2["task"], r3["task"]):
            self.assertIn(tid[:8], notices[0])

    def test_r1_error_reason_and_strict_receipt_validation(self) -> None:
        # ZCode / Codex error 原因保真，不折成泛化 target_error
        _add_zcode_msg(self.zcode_db, "zc-a", 30, "user", "hello")
        err_data = {"role": "assistant", "parentID": "msg_30", "finish": "failed", "error": "synthetic_zcode_failure", "time": {"completed": 1700000002}, "semantics": {"uiVisibility": "visible"}}
        with sqlite3.connect(self.zcode_db) as db:
            db.execute("INSERT INTO message VALUES (?, ?, ?, ?)", ("msg_31", "zc-a", 31, json.dumps(err_data)))
            db.commit()
        from synapse import protocol
        obs_z = adapters.ZCodeTargetAdapter().observe({
            "targetSession": "zc-a",
            "marker": "",
            "sha256": protocol.digest("hello"),
            "binding": {"anchor": 30, "message": "msg_30"},
        })
        self.assertEqual(obs_z.kind, "error")
        self.assertEqual(obs_z.text, "synthetic_zcode_failure")

        # 回执 ok="false"（非布尔）、空 detail、错误 detail 或伪装后台回执均绝不能误判 woken
        for fake_stdout in (
            json.dumps({"ok": "false", "detail": "no_composer_found"}),
            json.dumps({"ok": True}),
            json.dumps({"ok": True, "detail": "no_composer_found"}),
            json.dumps({"ok": True, "detail": "gentle_flash_sent_and_restored"}),
            json.dumps({"ok": True, "detail": "dry_run_ready:composer=AXTextArea"}),
        ):
            calls: list[list[str]] = []
            with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
                 mock.patch.object(adapters, "_run", side_effect=lambda c, timeout=30: calls.append(list(c)) or subprocess.CompletedProcess(c, 0, fake_stdout, "")), \
                 mock.patch.object(adapters, "send_macos_notification", return_value=True):
                res = _run_cli(["send", "--to", "zcode:zc-a", "--text=--allow-flash", "--no-flash"])
            self.assertEqual(res["data"]["status"], "deferred_no_flash")
            self.assertEqual(len(calls), 1)

        # 默认模式：退出码 1 与 ok=True 矛盾时直接退避不二次 --allow-flash；react 拒绝且通知失败时保留 notify_failed
        calls_contra: list[list[str]] = []
        with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             mock.patch.object(adapters, "_run", side_effect=lambda c, timeout=30: calls_contra.append(list(c)) or subprocess.CompletedProcess(c, 1, json.dumps({"ok": True, "detail": "react_requires_active_window"}), "")), \
             mock.patch.object(adapters, "send_macos_notification", return_value=True):
            res_c = _run_cli(["send", "--to", "zcode:zc-a", "--text", "hi"])
        self.assertEqual(res_c["data"]["status"], "not_queued")
        self.assertEqual(len(calls_contra), 1)

        with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             mock.patch.object(adapters, "_run", return_value=subprocess.CompletedProcess(["gui"], 1, json.dumps({"ok": False, "detail": "react_requires_active_window"}), "")), \
             mock.patch.object(adapters, "send_macos_notification", return_value=False):
            res_nf = _run_mcp("synapse_send", {"to": "zcode:zc-a", "text": "hi", "noFlash": True})
        self.assertEqual(res_nf["data"]["status"], "deferred_no_flash")
        self.assertEqual(res_nf["data"]["detail"], "react_requires_active_window_notify_failed")

    def test_r2_launchctl_isolation_all_mcp_tools_and_7member_group_notice(self) -> None:
        # 1) 默认 confirm（不传 --no-launch）在 SYNAPSE_DISABLE_LAUNCHCTL=1 下绝不调用 launchctl
        prep = _run_cli(["prepare", "--from", "agy:lead", "--to", "zcode:zc-a", "--wake-mode", "notify"], stdin_text="iso check")
        tid = prep["data"]["task"]
        _add_zcode_msg(self.zcode_db, "zc-a", 40, "user", prep["data"]["marker"] + "iso check")
        mark_fixture_dispatched(prep["data"], "iso check")
        with mock.patch.object(bus, "_run", side_effect=AssertionError("launchctl_must_not_run")):
            c_cli = _run_cli(["confirm", tid])
            c_mcp = _run_mcp("synapse_confirm", {"task": tid})
        self.assertEqual(c_cli["code"], 0)
        self.assertEqual(c_cli["data"]["status"], "watching")
        self.assertFalse(c_mcp["isError"])

        # 2) 补齐 MCP synapse_agents / synapse_config / synapse_run(noFlash=True)
        self.assertFalse(_run_mcp("synapse_agents", {})["isError"])
        self.assertFalse(_run_mcp("synapse_config", {"action": "show"})["isError"])
        fake_ok = acp_client.ProtocolRunResult(ok=True, transport="cli", text="MCP_OK", returncode=0)
        with mock.patch.object(acp_client, "execute_protocol_prompt", return_value=fake_ok):
            r_mcp = _run_mcp("synapse_run", {"to": "opencode", "prompt": "hi", "noFlash": True})
        self.assertFalse(r_mcp["isError"])
        self.assertTrue(bus.load_task(r_mcp["data"]["task"]).get("noFlash"))

        # 3) 7 成员 UUID 组回传：原会话结构化回传正文保留全部 7 项可查短 ID；
        #    系统兜底通知（missing_gui_bin_or_app 与 missing_session_locator 两条路径）仅展示人类可读完成/异常数与查看入口，不泄组名/任务号/CLI命令
        gid = "grp-r2-7m"
        tids: list[str] = []
        notices: list[tuple[str, str, str]] = []
        with mock.patch.object(adapters, "find_gui_bin", return_value=None), \
             mock.patch.object(adapters, "send_macos_notification", side_effect=lambda *a, **kw: notices.append((a[0], a[1], a[2])) or True):
            for idx in range(1, 8):
                sid = f"c0de000{idx}-0000-4000-8000-00000000000{idx}"
                res_m = acp_client.ProtocolRunResult(ok=True, transport="cli", text=f"OK{idx}", session_id=sid)
                with mock.patch.object(acp_client, "execute_protocol_prompt", return_value=res_m):
                    r = bus.run_protocol_dispatch(
                        "opencode", f"m{idx}", caller_spec="agy:lead",
                        wake_mode="app", group_id=gid, group_size=7, background=False,
                    )
                tids.append(r["task"])
        last_group_task = bus.load_task(tids[-1])
        in_session_msg = str(last_group_task.get("lastWakeMessage") or "")
        for tid_item in tids:
            self.assertIn(tid_item[:8], in_session_msg, "原会话内结构化组回传必须保留全部 7 项可查短 ID")
        self.assertEqual(len(notices), 1)
        t_gui, sub_gui, body_gui = notices[0]
        self.assertIn("汇总回传已就绪", t_gui)
        self.assertIn("共 7 项任务", body_gui)
        self.assertIn("已完成 7 项", body_gui)
        self.assertIn("查看", body_gui)
        combined_gui = f"{t_gui} {sub_gui} {body_gui}"
        self.assertNotIn(gid, combined_gui)
        self.assertNotIn("synapse result", combined_gui)
        self.assertNotIn("synapse group-status", combined_gui)
        self.assertNotIn("[synapse:", combined_gui)
        for tid_item in tids:
            self.assertNotIn(tid_item[:8], combined_gui)

        # 同期验证 missing_session_locator 路径：原会话正文保留 7 项短 ID，系统兜底通知只含完成数与查看入口
        gid2 = "grp-r2-7m-noloc"
        tids2: list[str] = []
        notices2: list[tuple[str, str, str]] = []
        with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             mock.patch.object(adapters, "_resolve_caller_session_title", return_value=""), \
             mock.patch.object(adapters, "send_macos_notification", side_effect=lambda *a, **kw: notices2.append((a[0], a[1], a[2])) or True):
            for idx in range(1, 8):
                sid = f"d0de000{idx}-0000-4000-8000-00000000000{idx}"
                res_m = acp_client.ProtocolRunResult(ok=True, transport="cli", text=f"OK{idx}", session_id=sid)
                with mock.patch.object(acp_client, "execute_protocol_prompt", return_value=res_m):
                    r = bus.run_protocol_dispatch(
                        "opencode", f"m{idx}", caller_spec="agy:lead",
                        wake_mode="app", group_id=gid2, group_size=7, background=False,
                    )
                tids2.append(r["task"])
        in_session_msg2 = str(bus.load_task(tids2[-1]).get("lastWakeMessage") or "")
        for tid_item in tids2:
            self.assertIn(tid_item[:8], in_session_msg2)
        self.assertEqual(len(notices2), 1)
        t_loc, sub_loc, body_loc = notices2[0]
        self.assertIn("汇总回传已就绪", t_loc)
        self.assertIn("缺少会话定位条件", t_loc)
        self.assertIn("共 7 项任务", body_loc)
        self.assertIn("已完成 7 项", body_loc)
        self.assertIn("查看", body_loc)
        combined_loc = f"{t_loc} {sub_loc} {body_loc}"
        self.assertNotIn(gid2, combined_loc)
        self.assertNotIn("synapse result", combined_loc)
        self.assertNotIn("synapse group-status", combined_loc)
        self.assertNotIn("[synapse:", combined_loc)
        for tid_item in tids2:
            self.assertNotIn(tid_item[:8], combined_loc)

    def test_r3_cli_run_no_flash_late_worker_error_and_codex_error_reason(self) -> None:
        # 1) CLI `synapse run --no-flash` 持久化 noFlash=True 并在真实回传链路中严禁切窗（断言后台命令与禁前台命令）
        fake_ok = acp_client.ProtocolRunResult(ok=True, transport="cli", text="CLI_RUN_OK", returncode=0)
        gui_calls: list[list[str]] = []
        with mock.patch.object(acp_client, "execute_protocol_prompt", return_value=fake_ok), \
             mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             mock.patch.object(adapters, "_run", side_effect=lambda c, timeout=30: gui_calls.append(list(c)) or subprocess.CompletedProcess(c, 1, json.dumps({"ok": False, "detail": "react_requires_active_window"}), "")), \
             mock.patch.object(adapters, "send_macos_notification", return_value=True), \
             mock.patch.object(adapters, "_resolve_caller_session_title", return_value="OriginSession"):
            with mock.patch.object(subprocess, "Popen"):
                r_cli = _run_cli(["run", "--to", "opencode", "--from", "agy:lead", "--prompt", "hi", "--wake-mode", "app", "--background", "--no-flash"])
            self.assertEqual(r_cli["code"], 0)
            tid_run = r_cli["data"]["task"]
            self.assertTrue(bus.load_task(tid_run).get("noFlash"))
            bus.run_protocol_worker(tid_run)
        self.assertEqual(bus.status_of(tid_run)["status"], "deferred_no_flash")
        self.assertEqual([c[1] for c in gui_calls], ["bg-send"])
        self.assertIn("--no-flash", gui_calls[0])
        self.assertNotIn("--allow-flash", gui_calls[0])
        self.assertFalse(any(c[1] in {"focus", "click", "paste", "key"} for c in gui_calls))

        # 2) working 末位取消 + 首次通知失败后，迟到 worker 返回 ERROR（worker_failed, rc=42）绝不覆写 cancelled 态，重试后正常成员可归档且 archivedAt 持久化
        gid = "grp-r3-late-err"
        cx_id = "88888888-8888-4888-8888-888888888888"
        rollout = self._setup_codex_rollout(cx_id)
        prep_b = _run_cli(
            ["prepare", "--from", "agy:lead", "--to", f"codex:{cx_id}", "--wake-mode", "notify", "--group", gid, "--group-size", "2"],
            stdin_text="task B",
        )
        tid_b = prep_b["data"]["task"]
        _append_jsonl(rollout, {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": prep_b["data"]["marker"] + "task B"}]}})
        mark_fixture_dispatched(prep_b["data"], "task B")
        self.assertEqual(_run_cli(["confirm", tid_b])["code"], 0)
        _append_jsonl(rollout, {"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "B_KEEP"}})
        bus.watch(tid_b, settle_map=self.fast_settle)
        self.assertEqual(bus.status_of(tid_b)["status"], "barrier_waiting")

        def fake_late_error(**kwargs):
            with mock.patch.object(adapters, "send_macos_notification", return_value=False):
                tid_a_inner = next(k for k in bus.group_status(gid)["tasks"] if k != tid_b)
                can = _run_cli(["cancel", tid_a_inner])
                self.assertEqual(can["data"]["status"], "not_queued")
                self.assertEqual(can["data"]["event"], "cancelled")
            return acp_client.ProtocolRunResult(ok=False, transport="cli", text="", error="worker_failed", returncode=42)

        with mock.patch.object(acp_client, "execute_protocol_prompt", side_effect=fake_late_error):
            bus.run_protocol_dispatch("opencode", "slow err", caller_spec="agy:lead", wake_mode="notify", group_id=gid, group_size=2, background=False)

        tid_a = next(k for k in bus.group_status(gid)["tasks"] if k != tid_b)
        self.assertEqual(bus.status_of(tid_a)["status"], "not_queued")
        self.assertEqual(bus.status_of(tid_a)["event"], "cancelled")
        with mock.patch.object(adapters, "send_macos_notification", return_value=True):
            ret = _run_cli(["wake-retry", tid_a[:8]])
        self.assertEqual(ret["code"], 0)
        self.assertEqual(ret["data"]["status"], "cancelled")
        self.assertEqual(bus.status_of(tid_b)["status"], "done")
        self.assertEqual(_run_cli(["archive", tid_b])["code"], 0)
        self.assertIsInstance(bus.load_task(tid_b).get("archivedAt"), int)

        # 3) Codex task_complete.error 经完整 prepare -> confirm -> watch 流程，任务层 executionIssue 保真
        cx_err_id = "99999999-9999-4999-8999-999999999999"
        rollout_err = self._setup_codex_rollout(cx_err_id)
        prep_err = _run_cli(["prepare", "--from", "agy:lead", "--to", f"codex:{cx_err_id}", "--wake-mode", "notify"], stdin_text="trigger err")
        tid_err = prep_err["data"]["task"]
        _append_jsonl(rollout_err, {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": prep_err["data"]["marker"] + "trigger err"}]}})
        mark_fixture_dispatched(prep_err["data"], "trigger err")
        self.assertEqual(_run_cli(["confirm", tid_err])["code"], 0)
        _append_jsonl(rollout_err, {"type": "event_msg", "payload": {"type": "task_complete", "error": "synthetic_codex_failure"}})
        with mock.patch.object(adapters, "send_macos_notification", return_value=True):
            bus.watch(tid_err, settle_map=self.fast_settle)
        st_err = bus.status_of(tid_err)
        self.assertEqual(st_err["status"], "error")
        self.assertEqual(st_err.get("executionIssue"), "synthetic_codex_failure")

    def test_r3_desktop_nested_draft_ambiguous_window_and_no_double_submit_guards(self) -> None:
        # 覆盖嵌套草稿、错窗歧义、草稿不可读、截断不符、提交未确认、RPC 部分写/丢回执、二次微闪伪回执全部拦截且绝不重发/切窗
        guarded_details = [
            ("draft_not_empty", "deferred_draft"),
            ("ambiguous_window_title", "deferred_no_flash"),
            ("session_not_matched", "deferred_window_mismatch"),
            ("draft_check_unreadable", "deferred_no_flash"),
            ("text_truncated_or_mismatch", "unsubmitted_residue"),
            ("write_unverified_unreadable", "unsubmitted_residue"),
            ("submit_unconfirmed", "deferred_no_flash"),
            ("rpc_response_lost", "deferred_no_flash"),
            ("rpc_write_partial", "deferred_no_flash"),
        ]
        for detail, expected_status in guarded_details:
            calls: list[list[str]] = []
            response = {"ok": False, "detail": detail}
            if detail == "write_unverified_unreadable":
                response["readbackFailure"] = {
                    "phase": "prefix", "cause": "projection_blocks_mismatch",
                    "postedUTF16": 152, "topUTF16": 151, "paragraphCount": 4,
                }
            with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
                 mock.patch.object(adapters, "_run", side_effect=lambda c, timeout=30: calls.append(list(c)) or subprocess.CompletedProcess(c, 1, json.dumps(response), "")), \
                 mock.patch.object(adapters, "send_macos_notification", return_value=True):
                r_cli = _run_cli(["send", "--to", "zcode:zc-a", "--text", "hello", "--no-flash"])
                r_mcp = _run_mcp("synapse_send", {"to": "zcode:zc-a", "text": "hello", "noFlash": True})
            self.assertEqual(r_cli["data"]["status"], expected_status, detail)
            self.assertEqual(r_mcp["data"]["status"], expected_status, detail)
            if "readbackFailure" in response:
                for result in (r_cli["data"], r_mcp["data"]):
                    self.assertEqual(result["readbackFailure"], response["readbackFailure"])
                    self.assertFalse(result["autoResendAllowed"])
                    self.assertFalse(result["submitObserved"])
            self.assertEqual([c[1] for c in calls], ["bg-send", "bg-send"], detail)
            for cmd in calls:
                self.assertIn("--no-flash", cmd)
                self.assertNotIn("--allow-flash", cmd)

        # 默认未带 --no-flash 时：preflight_react_requires_active_window 直接写前安全退避，绝不二次 --allow-flash 或 wait-idle；
        # 同时 bg-send 返回非提交回执 tier1_no_submit_verified 绝不误报 woken（归入 bg_send_invalid_receipt / submitted_unconfirmed）
        seq_calls: list[list[str]] = []
        def fake_react_preflight(cmd: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
            seq_calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 1, json.dumps({"ok": False, "detail": "preflight_react_requires_active_window"}), "")

        with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             mock.patch.object(adapters, "_run", side_effect=fake_react_preflight), \
             mock.patch.object(adapters, "send_macos_notification", return_value=True):
            r_react = _run_cli(["send", "--to", "zcode:zc-a", "--text", "hello", "--min-idle", "0"])
        self.assertEqual(r_react["data"]["status"], "not_queued")
        self.assertEqual(r_react["data"]["deliveryState"], "deferred")
        self.assertEqual(r_react["data"]["receiptDetail"], "preflight_react_requires_active_window")
        self.assertEqual([c[1] for c in seq_calls], ["bg-send"])
        self.assertFalse(any("--allow-flash" in c for c in seq_calls))

        inv_calls: list[list[str]] = []
        def fake_bg_invalid(cmd: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
            inv_calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True, "detail": "tier1_no_submit_verified:cleaned=true"}), "")

        with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             mock.patch.object(adapters, "_run", side_effect=fake_bg_invalid), \
             mock.patch.object(adapters, "send_macos_notification", return_value=True):
            r_inv = _run_cli(["send", "--to", "zcode:zc-a", "--text", "hello", "--min-idle", "0"])
        self.assertEqual(r_inv["data"]["status"], "not_queued")
        self.assertEqual(r_inv["data"].get("issue"), "bg_send_invalid_receipt")
        self.assertEqual(r_inv["data"]["deliveryState"], "submitted_unconfirmed")
        self.assertFalse(r_inv["data"]["autoResendAllowed"])
        self.assertEqual([c[1] for c in inv_calls], ["bg-send"])

    # ------------------------------------------------------------------
    # 10. R8 全量负例、历史 interrupted 单零复活、取消/归档竞态与重启中再次崩溃幂等
    # ------------------------------------------------------------------
    def test_r8_negative_guards_including_interrupted_historical_shapes_and_cancel_archive_races(self) -> None:
        # 1) 构造全量负例：未确认 prepared、无绑定 watching、已归档 active、历史 interrupted（含 ee100008/ee100009 形态）、
        #    cancelled、已终结 done/woken(verified)/notified(settled)
        p_prep = bus.prepare("agy:lead", "zcode:zc-a", "unconfirmed", wake_mode="notify")
        t_prep = p_prep["task"]

        p_unbound = bus.prepare("agy:lead", "zcode:zc-a", "missing binding", wake_mode="notify")
        t_unbound = p_unbound["task"]
        with bus.locked(bus.task_folder(t_unbound)):
            bus.save_task(bus.load_task(t_unbound), "watching")

        p_arch = bus.prepare("agy:lead", "zcode:zc-a", "archived active", wake_mode="notify")
        t_arch = p_arch["task"]
        _add_zcode_msg(self.zcode_db, "zc-a", 301, "user", p_arch["marker"] + "archived active")
        mark_fixture_dispatched(p_arch, "archived active")
        bus.confirm(t_arch, no_launch=True)
        with bus.locked(bus.task_folder(t_arch)):
            rec_a = bus.load_task(t_arch)
            rec_a["archivedAt"] = 1798631000
            bus.save_task(rec_a, "watching")

        p_can = bus.prepare("agy:lead", "zcode:zc-a", "cancelled task", wake_mode="notify")
        t_can = p_can["task"]
        _add_zcode_msg(self.zcode_db, "zc-a", 302, "user", p_can["marker"] + "cancelled task")
        mark_fixture_dispatched(p_can, "cancelled task")
        bus.confirm(t_can, no_launch=True)
        bus.cancel_task(t_can)

        p_done = bus.prepare("agy:lead", "zcode:zc-a", "settled done", wake_mode="notify")
        t_done = p_done["task"]
        _add_zcode_msg(self.zcode_db, "zc-a", 303, "user", p_done["marker"] + "settled done")
        mark_fixture_dispatched(p_done, "settled done")
        bus.confirm(t_done, no_launch=True)
        _add_zcode_msg(self.zcode_db, "zc-a", 304, "assistant", "DONE_ALREADY", finish="stop", parent_id="msg_303")
        with mock.patch.object(adapters, "send_macos_notification", return_value=True):
            bus.watch(t_done, settle_map=self.fast_settle)
        self.assertEqual(bus.status_of(t_done)["status"], "notified")

        # 精确复刻旧单 ee100008 与 ee100009（电脑重启前已因用户插话 interrupted），严禁恢复或重发
        hist_ids = ("ee100008000000000000000000000000", "ee100009000000000000000000000000")
        hist_before: dict[str, str] = {}
        for idx, hid in enumerate(hist_ids):
            hdir = bus.dispatches_root() / hid
            hdir.mkdir(mode=0o700, parents=True, exist_ok=True)
            payload = {
                "task": hid,
                "protocol": "agent-synapse-v1",
                "callerAgent": "codex",
                "callerSession": "019f0001-0000-7000-8000-000000000d53",
                "targetAgent": "agy",
                "targetSession": "sess-hist",
                "wakeMode": "cli",
                "resolvedWakeMode": "codex_queue",
                "noFlash": True,
                "status": "interrupted",
                "event": "interrupted",
                "binding": {"anchor": 4020 + idx * 85, "transcript": str(self.agy_brain / "sess-hist/.system_generated/logs/transcript_full.jsonl")},
                "marker": f"[synapse:{hid}]\n\n",
                "sha256": "0" * 64,
                "pid": 81211 + idx,
                "createdAt": 1798629874,
                "updatedAt": 1798630714,
            }
            hfile = hdir / "task.json"
            raw_txt = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
            hfile.write_text(raw_txt, encoding="utf-8")
            os.chmod(hfile, 0o600)
            hist_before[hid] = raw_txt

        # 触发恢复：断言零 watcher 启动、零唤醒、所有负例保持原状
        with mock.patch.object(bus, "_launch_watcher_for_recovery") as mock_launch, \
             mock.patch.object(adapters, "wake_caller") as mock_wake, \
             mock.patch.object(adapters, "send_macos_notification") as mock_notify:
            res = bus.recover_tasks(source="negative_guard_test")
            mock_launch.assert_not_called()
            mock_wake.assert_not_called()
            mock_notify.assert_not_called()

        self.assertEqual(res["resumedWatch"], [])
        self.assertEqual(res["deliveredUnsent"], [])
        for hid in hist_ids:
            self.assertEqual((bus.dispatches_root() / hid / "task.json").read_text(encoding="utf-8"), hist_before[hid])
            self.assertEqual(bus.status_of(hid)["recovery"]["state"], "terminal_interrupted")
            self.assertFalse(bus.status_of(hid)["recovery"]["canAutoRecover"])
        self.assertEqual(bus.status_of(t_prep)["recovery"]["state"], "not_recoverable")
        self.assertEqual(bus.status_of(t_unbound)["recovery"]["state"], "not_recoverable")
        self.assertEqual(bus.status_of(t_arch)["recovery"]["state"], "archived")
        self.assertEqual(bus.status_of(t_can)["recovery"]["state"], "terminal_cancelled")

        # 2) 重启中再次崩溃（首次拉起失败变 launch_failed）-> 第二次重启成功恢复且幂等
        p_crash = bus.prepare("agy:lead", "zcode:zc-a", "crash mid recovery", wake_mode="notify")
        t_crash = p_crash["task"]
        _add_zcode_msg(self.zcode_db, "zc-a", 310, "user", p_crash["marker"] + "crash mid recovery")
        mark_fixture_dispatched(p_crash, "crash mid recovery")
        bus.confirm(t_crash, no_launch=True)
        _add_zcode_msg(self.zcode_db, "zc-a", 311, "assistant", "RECOVERED_ON_SECOND_TRY", finish="stop", parent_id="msg_310")
        with mock.patch.object(bus, "_launch_watcher_for_recovery", side_effect=RuntimeError("boom_mid_reboot")):
            bus.recover_tasks(source="reboot_1_crash")
        st_fail = bus.status_of(t_crash)
        self.assertEqual(st_fail["status"], "launch_failed")
        self.assertEqual(st_fail["recovery"]["state"], "needs_watch_recovery")
        self.assertTrue(st_fail["recovery"]["canAutoRecover"])

        # 取消竞态：在第二轮拉起前用户取消 -> 绝不再拉起或通知
        p_race = bus.prepare("agy:lead", "zcode:zc-a", "cancel race", wake_mode="notify")
        t_race = p_race["task"]
        _add_zcode_msg(self.zcode_db, "zc-a", 320, "user", p_race["marker"] + "cancel race")
        mark_fixture_dispatched(p_race, "cancel race")
        bus.confirm(t_race, no_launch=True)
        bus.cancel_task(t_race)
        self.assertEqual(bus.status_of(t_race)["status"], "cancelled")

    # ------------------------------------------------------------------
    # 11. R8 只读诊断零副作用（CLI/MCP）与真实 App 后台/模拟登录自启入口端到端验证
    # ------------------------------------------------------------------
    def test_recovery_legacy_home_preserves_mode_and_requires_private_lock(self) -> None:
        root = self.synapse_home
        root.mkdir(exist_ok=True)
        lock = root / ".recovery.lock"
        for mode in (0o750, 0o755, 0o700):
            root.chmod(mode)
            self.assertEqual(bus.recover_tasks("legacy_home")["errors"], [])
            self.assertEqual(root.stat().st_mode & 0o777, mode)
            self.assertEqual(lock.stat().st_mode & 0o777, 0o600)
        root.chmod(0o775)
        with self.assertRaises(PermissionError):
            bus.recover_tasks("writable_by_others")
        root.chmod(0o755)
        lock.chmod(0o644)
        with self.assertRaises(PermissionError):
            bus.recover_tasks("nonprivate_lock")

    def test_r8_readonly_diagnostics_cli_mcp_and_real_app_daemon_login_autostart_trigger(self) -> None:
        import plistlib
        import signal
        import time

        # 准备一个离线已完成的 AGY 活动单与一张旧 interrupted 单
        sess = "sess-r8-app"
        agy_log = self.agy_brain / sess / ".system_generated/logs/transcript_full.jsonl"
        agy_log.parent.mkdir(parents=True, exist_ok=True)
        agy_log.write_text("", encoding="utf-8")
        prep = bus.prepare("codex:019c0000-0000-7000-8000-000000000001", f"agy:{sess}", "app autostart recovery", wake_mode="notify")
        tid = prep["task"]
        _append_jsonl(agy_log, {
            "step_index": 1, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
            "content": f"<USER_REQUEST>\n{prep['marker']}app autostart recovery\n</USER_REQUEST>",
        })
        mark_fixture_dispatched(prep, "app autostart recovery")
        bus.confirm(tid, no_launch=True)
        _append_jsonl(agy_log, {
            "step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
            "content": "APP_AUTOSTART_RECOVERED_OK",
        })
        # 确认确认后此时没有 worker.lock
        lock_file = bus.task_folder(tid) / "worker.lock"
        self.assertFalse(lock_file.exists())

        # 1) 只读诊断：CLI status / list / setup --doctor + MCP synapse_status / synapse_list / synapse_agents
        tjson_before = (bus.task_folder(tid) / "task.json").read_text(encoding="utf-8")
        st_cli = _run_cli(["status", tid])["data"]
        lst_cli = _run_cli(["list"])["data"]["result"]
        doc_cli = _run_cli(["setup", "--doctor"])["data"]
        st_mcp = _run_mcp("synapse_status", {"task": tid})["data"]
        lst_mcp = _run_mcp("synapse_list", {})["data"]
        ag_mcp = _run_mcp("synapse_agents", {})["data"]

        for view in (st_cli, st_mcp):
            self.assertEqual(view["recovery"]["state"], "needs_watch_recovery")
            self.assertEqual(view["recovery"]["reason"], "offline_terminal_detected")
            self.assertEqual(view["recovery"]["action"], "auto_resume_watch")
            self.assertTrue(view["recovery"]["canAutoRecover"])
            self.assertFalse(view["recovery"]["requiresManualConfirm"])
        self.assertEqual(lst_cli[0]["recovery"]["state"], "needs_watch_recovery")
        self.assertEqual(lst_mcp[0]["recovery"]["state"], "needs_watch_recovery")
        self.assertEqual(doc_cli["recovery"]["readOnly"], True)
        self.assertEqual(doc_cli["recovery"]["recoverableCount"], 1)
        self.assertEqual(ag_mcp["recovery"]["recoverableCount"], 1)
        # 严格零副作用断言：不创建 worker.lock、不写 task.json、不建 receipt_claims.json
        self.assertFalse(lock_file.exists())
        self.assertFalse((self.synapse_home / "receipt_claims.json").exists())
        self.assertEqual((bus.task_folder(tid) / "task.json").read_text(encoding="utf-8"), tjson_before)

        # 2) 真实编译版 synapse-gui --background 通过隔离模拟登录自启 LaunchAgent plist 启动并自动触发恢复
        gui_bin = ROOT / "dist/synapse-gui"
        if not gui_bin.is_file():
            self.skipTest("dist/synapse-gui not built")

        # 早期图形版可先于 CLI 创建 0755 根目录，保持原状完成真实后台启动。
        self.synapse_home.chmod(0o755)
        iso_home = self.root / "fake-home"
        la_dir = iso_home / "Library/LaunchAgents"
        la_dir.mkdir(parents=True, exist_ok=True)
        import uuid
        gui_sock = Path(f"/tmp/syn-r8-{os.getpid()}-{uuid.uuid4().hex[:6]}.sock")
        notify_log = self.root / "app_notify.jsonl"
        fake_gui_cli = self.root / "fake_gui_notify.py"
        fake_gui_cli.write_text(
            f"""#!/usr/bin/env python3
import json, sys
from pathlib import Path
if len(sys.argv) > 1 and sys.argv[1] == "notify":
    with Path({str(notify_log)!r}).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({{"args": sys.argv[1:]}}) + "\\n")
    print(json.dumps({{"ok": True, "action": "notify", "detail": "posted"}}))
    raise SystemExit(0)
raise SystemExit(1)
""",
            encoding="utf-8",
        )
        os.chmod(fake_gui_cli, 0o700)

        surrogate_state = self.root / "app_surrogate.json"
        surrogate = self.root / "app_surrogate.py"
        surrogate.write_text(
            f"""#!/usr/bin/env python3
import fcntl, json, os, plistlib, subprocess, sys
from pathlib import Path
sf = Path({str(surrogate_state)!r})
lf = Path({str(self.root / "app_surrogate.lock")!r})
_, label, plist_path = sys.argv[1], sys.argv[2], sys.argv[3]
data = plistlib.loads(Path(plist_path).read_bytes())
env = os.environ.copy()
env.update(data.get("EnvironmentVariables") or {{}})
p = subprocess.Popen(data["ProgramArguments"], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
with lf.open("a+", encoding="utf-8") as fh:
    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
    cur = json.loads(sf.read_text(encoding="utf-8")) if sf.is_file() else {{"launches": []}}
    cur["launches"].append({{"label": label, "pid": p.pid}})
    sf.write_text(json.dumps(cur), encoding="utf-8")
""",
            encoding="utf-8",
        )
        os.chmod(surrogate, 0o700)

        # 模拟登录自启 LaunchAgent plist（仅位于隔离临时 HOME 下，不触碰用户真实 ~/Library/LaunchAgents）
        plist_obj = {
            "Label": "local.agent-synapse.daemon",
            "RunAtLoad": True,
            "ProgramArguments": [str(gui_bin), "--background"],
            "EnvironmentVariables": {
                "HOME": str(iso_home),
                "SYNAPSE_HOME": str(self.synapse_home),
                "AGY_BRAIN_DIR": str(self.agy_brain),
                "ZCODE_DB_PATH": str(self.zcode_db),
                "CODEX_HOME": str(self.codex_home),
                "SYNAPSE_DISABLE_LAUNCHCTL": "1",
                "SYNAPSE_HEADLESS_DAEMON": "1",
                "SYNAPSE_GUI_SOCKET": str(gui_sock),
                "SYNAPSE_GUI_BIN": str(fake_gui_cli),
                "SYNAPSE_CLI_BIN": str(ROOT / "bin/synapse"),
                "SYNAPSE_RECOVERY_SERVICE_CMD": f"{sys.executable} {surrogate}",
                "SYNAPSE_SETTLE_SECONDS": "0.05",
                "SYNAPSE_RECOVERY_INTERVAL": "0.4",
                "PYTHONPATH": str(ROOT),
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            },
        }
        la_plist = la_dir / "local.agent-synapse.daemon.plist"
        la_plist.write_bytes(plistlib.dumps(plist_obj))
        loaded_plist = plistlib.loads(la_plist.read_bytes())

        daemon = subprocess.Popen(
            loaded_plist["ProgramArguments"],
            env=loaded_plist["EnvironmentVariables"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                if bus.status_of(tid)["status"] == "notified" and gui_sock.exists():
                    break
                time.sleep(0.05)

            self.assertTrue(gui_sock.exists(), "AgentSynapse background daemon did not bind isolated gui.sock")
            self.assertEqual(bus.status_of(tid)["status"], "notified")
            self.assertEqual(bus.status_of(tid)["recovery"]["state"], "recovered_settled")
            self.assertEqual(bus.result_of(tid)["text"], "APP_AUTOSTART_RECOVERED_OK")
            self.assertEqual(self.synapse_home.stat().st_mode & 0o777, 0o755)
            self.assertEqual((self.synapse_home / ".recovery.lock").stat().st_mode & 0o777, 0o600)

            # 通过 App 现有 RPC 入口 tasks-titles 验证恢复状态对 App 可见且只读
            rpc_out = subprocess.run(
                [str(gui_bin), "tasks-titles"],
                env=loaded_plist["EnvironmentVariables"],
                capture_output=True, text=True, timeout=5,
            )
            self.assertEqual(rpc_out.returncode, 0, rpc_out.stderr)
            rpc_data = json.loads(rpc_out.stdout)
            hit = next(r for r in rpc_data["tasks"] if r["taskPrefix"] == tid[:8])
            self.assertEqual(hit["recoveryState"], "recovered_settled")

            sdata = json.loads(surrogate_state.read_text(encoding="utf-8"))
            self.assertEqual(len([x for x in sdata["launches"] if x["label"] == bus._service_label(tid)]), 1)
            notifies = [json.loads(line) for line in notify_log.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(len([n for n in notifies if tid in n["args"]]), 1)
        finally:
            daemon.send_signal(signal.SIGTERM)
            try:
                daemon.wait(timeout=3)
            except subprocess.TimeoutExpired:
                daemon.kill()
                daemon.wait(timeout=3)
            if surrogate_state.is_file():
                sdata = json.loads(surrogate_state.read_text(encoding="utf-8"))
                for item in sdata.get("launches", []):
                    try:
                        os.kill(int(item["pid"]), signal.SIGKILL)
                    except OSError:
                        pass
            gui_sock.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
