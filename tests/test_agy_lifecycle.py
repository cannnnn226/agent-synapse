"""AGY 长任务后台生命周期、防提前返回与终态复核专项回归测试（P0）。"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from synapse import adapters, bus, cli, mcp_server, protocol
from tests._dispatch_fixture import mark_fixture_dispatched


def _user_row(step: int, text: str) -> dict:
    return {
        "step_index": step,
        "source": "USER_EXPLICIT",
        "type": "USER_INPUT",
        "status": "DONE",
        "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>",
    }


def _planner_row(step: int, content: str = "", *, status: str = "DONE", tool_calls: list | None = None, error: str | None = None) -> dict:
    row = {
        "step_index": step,
        "source": "MODEL",
        "type": "PLANNER_RESPONSE",
        "status": status,
        "content": content,
    }
    if tool_calls:
        row["tool_calls"] = tool_calls
    if error:
        row["error"] = error
    return row


def _bg_start_row(step: int, task_id: str) -> dict:
    return {
        "step_index": step,
        "source": "MODEL",
        "type": "GENERIC",
        "status": "RUNNING",
        "content": f"Created At: 2026-12-30T17:47:59+08:00\nTool is running as a background task with task id: {task_id}\nTask Description: long task",
    }


def _bg_finish_row(step: int, task_id: str, exit_code: int = 0) -> dict:
    return {
        "step_index": step,
        "source": "SYSTEM",
        "type": "SYSTEM_MESSAGE",
        "status": "DONE",
        "content": (
            "The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n"
            "<SYSTEM_MESSAGE>\n"
            f'[Message] timestamp=2026-12-30T09:49:53Z sender={task_id} priority=MESSAGE_PRIORITY_HIGH '
            f'content=Task id "{task_id}" finished with result:\nCommand exited with code {exit_code}.\n'
            "</SYSTEM_MESSAGE>"
        ),
    }


def _still_running_row(step: int, task_id: str) -> dict:
    return {
        "step_index": step,
        "source": "SYSTEM",
        "type": "SYSTEM_MESSAGE",
        "status": "DONE",
        "content": (
            "The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n"
            "<SYSTEM_MESSAGE>\n"
            f"[Message] timestamp=2026-12-30T09:49:20Z sender={task_id} priority=MESSAGE_PRIORITY_HIGH "
            "content=Background command is still running after 60s: long task\n"
            "</SYSTEM_MESSAGE>"
        ),
    }


def _generic_row(step: int, content: str = "OK", *, status: str = "DONE") -> dict:
    return {
        "step_index": step,
        "source": "MODEL",
        "type": "GENERIC",
        "status": status,
        "content": content,
    }


class TestAGYLifecycle(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="synapse_agy_p0_")
        self.root = Path(self._td.name)
        self.home = self.root / "synapse_home"
        self.brain = self.root / "brain"
        self.sess = "sess-p0-001"
        self.tpath = self.brain / self.sess / ".system_generated/logs/transcript_full.jsonl"
        self.tpath.parent.mkdir(parents=True, exist_ok=True)
        self.tpath.write_text("", encoding="utf-8")
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "SYNAPSE_HOME": str(self.home),
                "AGY_BRAIN_DIR": str(self.brain),
                "SYNAPSE_DISABLE_LAUNCHCTL": "1",
            },
            clear=False,
        )
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._td.cleanup()

    def _append(self, row: dict) -> None:
        with self.tpath.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
            f.flush()

    def _prepare_and_bind(self, anchor: int, prompt: str, *, group_id: str | None = None, group_size: int | None = None) -> dict:
        prep = bus.prepare(
            "codex:019c0000-0000-7000-8000-000000000001",
            f"agy:{self.sess}",
            prompt,
            wake_mode="notify",
            group_id=group_id,
            group_size=group_size,
        )
        self._append(_user_row(anchor, prep["marker"] + prompt))
        mark_fixture_dispatched(prep, prompt)
        conf = bus.confirm(prep["task"], caller_spec="codex:019c0000-0000-7000-8000-000000000001", no_launch=True)
        self.assertEqual(conf["status"], "watching")
        return prep

    def test_real_counterexample_ee100001_incremental_replay_no_premature_stop(self) -> None:
        """真实反例 ee100001（anchor=3461 -> 中途进度 3563/3568/3584 -> 最终 3604 -> 下一条用户消息 3605）。"""
        prep = self._prepare_and_bind(3461, "执行 r5/task.md 全部三项，含安装重启。")
        task_key = prep["task"]

        events = [
            _planner_row(3558, tool_calls=[{"name": "run_command"}]),
            _bg_start_row(3560, "ee000002/task-3560"),
            _bg_start_row(3561, "ee000002/task-3561"),
            _planner_row(3563, "INTERIM_3563_RUNNING_E2E"),
            _still_running_row(3564, "ee000002/task-3561"),
            _generic_row(3566, "Task: ee000002/task-3560\nStatus: RUNNING\nLog: ..."),
            _generic_row(3567, "Task: ee000002/task-3561\nStatus: RUNNING\nLog: ..."),
            _planner_row(3568, "INTERIM_3568_STILL_WAITING"),
            _bg_finish_row(3569, "ee000002/task-3560"),
            _bg_finish_row(3570, "ee000002/task-3561"),
            _planner_row(3571, tool_calls=[{"name": "run_command"}]),
            _bg_start_row(3573, "ee000002/task-3573"),
            _bg_finish_row(3577, "ee000002/task-3573"),
            _planner_row(3580, tool_calls=[{"name": "run_command"}]),
            _bg_start_row(3583, "ee000002/task-3583"),
            _planner_row(3584, "INTERIM_3584_RERUNNING"),
            _bg_finish_row(3585, "ee000002/task-3583"),
            _planner_row(3604, "FINAL_3604_COMPLETE"),
            _user_row(3605, "NEXT_USER_TURN_MUST_NOT_LEAK"),
            _planner_row(3606, "NEXT_TURN_REPLY_MUST_NOT_LEAK"),
        ]
        pause_steps = {3563, 3568, 3584}

        def feeder() -> None:
            time.sleep(0.05)
            for row in events:
                self._append(row)
                if row["step_index"] in pause_steps:
                    time.sleep(0.35)  # 远大于 settle 0.12s
                else:
                    time.sleep(0.005)

        wakes: list[str] = []
        with mock.patch.object(protocol, "SETTLE", {"stop": 0.12, "error": 0.12, "interrupted": 0.12}), \
             mock.patch.object(adapters, "wake_caller", side_effect=lambda desc, msg: (wakes.append(msg), {"status": "woken", "deliveryState": "delivered_verified", "receiptVerified": True})[1]):
            t = threading.Thread(target=feeder, daemon=True)
            t.start()
            bus.watch(task_key)
            t.join(timeout=10)

        self.assertEqual(len(wakes), 1)
        st = bus.status_of(task_key)
        self.assertEqual(st["event"], "stop")
        self.assertEqual(st["replySequence"], 3604)

        # CLI 与 MCP 读取结果均须精确命中 3604，且无 reply_changed
        res_cli = bus.result_of(task_key, caller_spec="codex:019c0000-0000-7000-8000-000000000001")
        self.assertEqual(res_cli["replySequence"], 3604)
        self.assertEqual(res_cli["text"], "FINAL_3604_COMPLETE")

        mcp_out = mcp_server.dispatch_tool(
            "synapse_result",
            {"task": task_key, "from": "codex:019c0000-0000-7000-8000-000000000001"},
        )
        self.assertEqual(mcp_out["replySequence"], 3604)
        self.assertEqual(mcp_out["text"], "FINAL_3604_COMPLETE")

    def test_real_counterexample_ee100002_with_barrier_group_no_premature_group_wake(self) -> None:
        """真实反例 ee100002（anchor=3605 -> 3635/3640 中途汇报 -> 3652 最终），挂接 2 成员 Barrier 组，确认零提前组唤醒。"""
        gid = "grp-p0-ee100002"
        # 成员 1 先完成，使成员 2 成为触发组汇聚的最后一项
        prep1 = self._prepare_and_bind(3600, "member 1 quick task", group_id=gid, group_size=2)
        self._append(_planner_row(3601, "MEMBER1_DONE"))
        with mock.patch.object(protocol, "SETTLE", {"stop": 0.05, "error": 0.05, "interrupted": 0.05}):
            bus.watch(prep1["task"])

        prep = self._prepare_and_bind(3605, "执行 r5/last.md 全量补齐", group_id=gid, group_size=2)
        task_key = prep["task"]

        events = [
            _bg_start_row(3634, "ee000002/task-3634"),
            _planner_row(3635, "INTERIM_3635_E2E_RUNNING"),
            _bg_finish_row(3636, "ee000002/task-3634"),
            _bg_start_row(3639, "ee000002/task-3639"),
            _planner_row(3640, "INTERIM_3640_E2E_RERUN"),
            _bg_finish_row(3641, "ee000002/task-3639"),
            _planner_row(3652, "FINAL_3652_ALL_DONE"),
        ]
        pause_steps = {3635, 3640}
        wakes: list[str] = []

        def feeder() -> None:
            time.sleep(0.05)
            for row in events:
                self._append(row)
                if row["step_index"] in pause_steps:
                    time.sleep(0.35)
                else:
                    time.sleep(0.005)

        with mock.patch.object(protocol, "SETTLE", {"stop": 0.12, "error": 0.12, "interrupted": 0.12}), \
             mock.patch.object(adapters, "wake_caller", side_effect=lambda desc, msg: (wakes.append(msg), {"status": "woken", "deliveryState": "delivered_verified", "receiptVerified": True})[1]):
            t = threading.Thread(target=feeder, daemon=True)
            t.start()
            bus.watch(task_key)
            t.join(timeout=10)

        self.assertEqual(len(wakes), 1)
        self.assertIn(gid, wakes[0])
        res = bus.result_of(task_key, caller_spec="codex:019c0000-0000-7000-8000-000000000001")
        self.assertEqual(res["replySequence"], 3652)
        self.assertEqual(res["text"], "FINAL_3652_ALL_DONE")

    def test_parallel_out_of_order_bg_tasks_and_command_fail_continue_fix(self) -> None:
        """并行后台任务乱序完成 + 单条命令失败后继续修复 + API 瞬时错误自动重试，均不得提前判终态。"""
        prep = self._prepare_and_bind(10, "parallel and retry task")
        adapter = adapters.AGYTargetAdapter()
        task = bus.load_task(prep["task"])

        self._append(_bg_start_row(11, "s/task-A"))
        self._append(_bg_start_row(12, "s/task-B"))
        self._append(_bg_finish_row(13, "s/task-B", exit_code=1))  # B 先失败结束，A 仍在跑
        self._append(_planner_row(14, "task-B failed, waiting for task-A before fixing"))
        self.assertEqual(adapter.observe(task).kind, "working")

        # API 瞬时错误后自动重试
        self._append(_planner_row(15, "partial", status="ERROR", error="stream idle timeout"))
        self._append({"step_index": 16, "source": "SYSTEM", "type": "ERROR_MESSAGE", "status": "DONE", "content": ""})
        self._append(_bg_finish_row(17, "s/task-A", exit_code=0))
        self.assertEqual(adapter.observe(task).kind, "working")

        # 修复命令执行（先失败后成功）
        self._append(_generic_row(18, "Command exited with code 1.", status="ERROR"))
        self._append(_generic_row(19, "Command exited with code 0.", status="DONE"))
        self._append(_planner_row(20, "ALL_FIXED_FINAL"))
        obs = adapter.observe(task)
        self.assertEqual((obs.kind, obs.sequence, obs.text), ("stop", 20, "ALL_FIXED_FINAL"))

    def test_late_event_cancels_tentative_stop_and_waits_for_final(self) -> None:
        """暂定 stop 窗口内若新事件到达，必须撤销暂定完成并等待最终回复。"""
        prep = self._prepare_and_bind(100, "late event test")
        task_key = prep["task"]

        def feeder() -> None:
            time.sleep(0.04)
            self._append(_planner_row(101, "TENTATIVE_EARLY_REPLY"))
            time.sleep(0.08)  # < settle 0.25s
            self._append(_generic_row(102, "Tool output arrived late"))
            time.sleep(0.05)
            self._append(_planner_row(103, "REAL_FINAL_AFTER_LATE_EVENT"))

        with mock.patch.object(protocol, "SETTLE", {"stop": 0.25, "error": 0.25, "interrupted": 0.25}), \
             mock.patch.object(adapters, "wake_caller", return_value={"status": "woken", "deliveryState": "delivered_verified", "receiptVerified": True}):
            t = threading.Thread(target=feeder, daemon=True)
            t.start()
            bus.watch(task_key)
            t.join(timeout=10)

        res = bus.result_of(task_key, caller_spec="codex:019c0000-0000-7000-8000-000000000001")
        self.assertEqual(res["replySequence"], 103)
        self.assertEqual(res["text"], "REAL_FINAL_AFTER_LATE_EVENT")

    def test_queued_next_user_turn_interrupts_unfinished_without_leaking(self) -> None:
        """未完成时新真实用户消息插队 -> 判 interrupted，绝不泄漏下一轮回复。"""
        prep = self._prepare_and_bind(200, "interrupted turn")
        adapter = adapters.AGYTargetAdapter()
        task = bus.load_task(prep["task"])

        self._append(_bg_start_row(201, "s/task-201"))
        self._append(_planner_row(202, "STILL_RUNNING_PROGRESS"))
        self._append(_user_row(203, "NEW_USER_QUESTION"))
        self._append(_planner_row(204, "ANSWER_TO_NEW_USER_QUESTION"))

        obs = adapter.observe(task)
        self.assertEqual(obs.kind, "interrupted")
        self.assertEqual(obs.text, "")

    def test_real_cancel_error_killed_bg_subagent_and_normal_short_reply(self) -> None:
        """覆盖真实取消、真实未恢复错误、manage_task 杀死后台任务、子 Agent 完成、普通短回复及 reply_changed 门禁。"""
        adapter = adapters.AGYTargetAdapter()

        # 1. 普通短回复（无后台任务）
        p1 = self._prepare_and_bind(300, "short reply")
        self._append(_planner_row(301, "SHORT_OK"))
        obs1 = adapter.observe(bus.load_task(p1["task"]))
        self.assertEqual((obs1.kind, obs1.sequence, obs1.text), ("stop", 301, "SHORT_OK"))

        # 2. manage_task kill 清除后台任务后可正常收尾
        p2 = self._prepare_and_bind(310, "killed bg")
        self._append(_bg_start_row(311, "s/task-311"))
        self._append(_planner_row(312, "waiting"))
        self.assertEqual(adapter.observe(bus.load_task(p2["task"])).kind, "working")
        self._append(_generic_row(313, 'Task "s/task-311" cancelled.'))
        self._append(_planner_row(314, "DONE_AFTER_KILL"))
        obs2 = adapter.observe(bus.load_task(p2["task"]))
        self.assertEqual((obs2.kind, obs2.sequence, obs2.text), ("stop", 314, "DONE_AFTER_KILL"))

        # 3. 子 Agent 派发与回传
        p3 = self._prepare_and_bind(320, "subagent turn")
        self._append(_generic_row(321, 'Created the following subagent:\n{\n  "conversationId": "sub-uuid-1234"\n}'))
        self._append(_planner_row(322, "waiting for subagent"))
        self.assertEqual(adapter.observe(bus.load_task(p3["task"])).kind, "working")
        self._append({
            "step_index": 323,
            "source": "SYSTEM",
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "content": "<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-30T10:00:00Z sender=sub-uuid-1234 priority=MESSAGE_PRIORITY_HIGH content=Subagent done\n</SYSTEM_MESSAGE>",
        })
        self._append(_planner_row(324, "DONE_AFTER_SUBAGENT"))
        obs3 = adapter.observe(bus.load_task(p3["task"]))
        self.assertEqual((obs3.kind, obs3.sequence, obs3.text), ("stop", 324, "DONE_AFTER_SUBAGENT"))

        callback = json.loads(self.tpath.read_text().splitlines()[-2])
        expected = protocol.digest("323:" + protocol.digest(callback["content"]) + "\n")
        self.assertEqual(obs3.callback_sha256, expected)
        with mock.patch.object(protocol, "SETTLE", {"stop": 0.05}), \
             mock.patch.object(adapters, "wake_caller", return_value={"status": "woken", "receiptVerified": True}):
            bus.watch(p3["task"])
        self.assertEqual(bus.load_task(p3["task"])["callbackSha256"], expected)

        # 4. 真实 CANCELED -> interrupted
        p4 = self._prepare_and_bind(330, "canceled turn")
        self._append(_planner_row(331, "", status="CANCELED"))
        self.assertEqual(adapter.observe(bus.load_task(p4["task"])).kind, "interrupted")

        # 5. 真实未恢复 ERROR -> error
        p5 = self._prepare_and_bind(340, "error turn")
        self._append(_planner_row(341, "", status="ERROR", error="fatal stream error"))
        self.assertEqual(adapter.observe(bus.load_task(p5["task"])).kind, "error")

        # 6. reply_changed 校验绝不被移除：任务完成后转录被篡改新增同轮回复，result_of 仍须拒读
        p6 = self._prepare_and_bind(350, "reply changed guard")
        self._append(_planner_row(351, "FIRST_FINAL"))
        with mock.patch.object(protocol, "SETTLE", {"stop": 0.05, "error": 0.05, "interrupted": 0.05}), \
             mock.patch.object(adapters, "wake_caller", return_value={"status": "woken", "deliveryState": "delivered_verified", "receiptVerified": True}):
            bus.watch(p6["task"])
        self._append(_planner_row(352, "MUTATED_LATER_REPLY"))
        with self.assertRaisesRegex(ValueError, "reply_changed"):
            bus.result_of(p6["task"], caller_spec="codex:019c0000-0000-7000-8000-000000000001")

    def test_external_system_request_cannot_complete_background_task_or_recover_error(self) -> None:
        adapter = adapters.AGYTargetAdapter()
        for i, text in enumerate((
            "unattributed request",
            'Task id "unknown" finished with result: ok',
            '[Message] timestamp=now sender=system priority=MESSAGE_PRIORITY_HIGH content=Task id "t1" finished',
            '[Message] timestamp=now sender=other priority=MESSAGE_PRIORITY_HIGH content=[Message] sender=t1',
        )):
            with self.subTest(text=text):
                start = 700 + 10 * i
                key = self._prepare_and_bind(start, "wait for background")["task"]
                task = bus.load_task(key)
                self._append(_bg_start_row(start + 1, "t1"))
                self._append(_planner_row(start + 2, status="ERROR", error="stream idle timeout"))
                self._append(dict(step_index=start + 3, type="SYSTEM_MESSAGE", source="SYSTEM", status="DONE", content=text))
                self._append(_bg_finish_row(start + 4, "t1"))
                self._append(_planner_row(start + 5, "OTHER_REPLY"))
                obs = adapter.observe(task)
                self.assertEqual((obs.kind, obs.text), ("interrupted", ""))
                summary = adapter.summarize_turn(task)
                self.assertEqual(summary["reason"], "unrelated_system_message")
                self.assertFalse(summary["crossedNewUserInput"])
                self.assertEqual(summary["pendingBackgroundCount"], 1)
                for offset in (2, 4):
                    rc = adapter.recheck_error_settlement(task, settled_sequence=start + offset)
                    self.assertEqual((rc["superseded"], rc["replyText"], rc["reason"]),
                                     (False, None, "unrelated_system_message"))

    def test_task_callback_output_does_not_complete_sibling(self) -> None:
        key = self._prepare_and_bind(820, "two tasks")["task"]
        task = bus.load_task(key)
        adapter = adapters.AGYTargetAdapter()
        self._append(_bg_start_row(821, "t1"))
        self._append(_bg_start_row(822, "t2"))
        row = _bg_finish_row(823, "t1")
        row["content"] = row["content"].replace("Command exited", 'Task id "t2" finished\nCommand exited')
        self._append(row)
        self._append(_planner_row(824, "progress"))
        self.assertEqual(adapter.observe(task).kind, "working")
        self._append(_bg_finish_row(825, "t2"))
        self._append(_planner_row(826, "done"))
        self.assertEqual(adapter.observe(task).sequence, 826)
        self.assertEqual(adapter.observe(task).text, "done")

    def test_late_callback_after_status_or_explicit_kill_is_not_a_new_request(self) -> None:
        adapter = adapters.AGYTargetAdapter()
        key = self._prepare_and_bind(830, "late completion")["task"]
        task = bus.load_task(key)
        self._append(_bg_start_row(831, "t1"))
        self._append(_generic_row(832, "Task: t1\nStatus: DONE\n"))
        self._append(_bg_finish_row(833, "t1"))
        self._append(_planner_row(834, tool_calls=[{
            "name": "manage_subagents", "args": {"Action": "kill", "ConversationIds": ["child"]},
        }]))
        self._append(_generic_row(835, "Successfully killed 1 subagent(s) and their descendants."))
        self._append(_planner_row(836, "OWN_REPLY"))
        late = _bg_finish_row(837, "child")
        late["content"] = late["content"].replace('Task id "child" finished', "late child response")
        self._append(late)
        self.assertEqual((adapter.observe(task).sequence, adapter.observe(task).text), (836, "OWN_REPLY"))

    def test_unrelated_system_request_interrupts_watcher_without_waking(self) -> None:
        key = self._prepare_and_bind(840, "watch")["task"]
        self._append(_bg_finish_row(841, "previous-task"))
        self._append(_planner_row(842, "UNRELATED_REPLY"))
        with mock.patch.object(protocol, "SETTLE", {"stop": 0.02, "interrupted": 0.02}), \
             mock.patch.object(adapters, "wake_caller", side_effect=AssertionError("wrong turn")):
            bus.watch(key)
        task = bus.load_task(key)
        self.assertEqual(task["status"], "interrupted")
        self.assertNotIn("replySha256", task)
        info = bus.diagnose_task_recovery(task, bus.task_folder(key))
        self.assertEqual(info["reason"], "unrelated_system_message")
        self.assertFalse(info["canAutoRecover"])

    def test_watcher_recovery_and_server_restart_notice(self) -> None:
        """监听重启恢复仍能完整重放后台任务状态，且服务端重启通知会清空已中止的后台任务。"""
        prep = self._prepare_and_bind(400, "recovery test")
        task_key = prep["task"]
        # 第一次监听前已存在未完成后台任务与进度回复
        self._append(_bg_start_row(401, "s/task-401"))
        self._append(_planner_row(402, "INTERIM_BEFORE_WATCHER_RESTART"))

        def feeder() -> None:
            time.sleep(0.25)  # > settle 0.10s，确认重启后的新 watcher 也不会把 402 误判为 stop
            self._append({
                "step_index": 403,
                "source": "SYSTEM",
                "type": "SYSTEM_MESSAGE",
                "status": "DONE",
                "content": "<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-30T10:00:00Z sender=system priority=MESSAGE_PRIORITY_LOW content=[Notice] All your subagents and background tasks have been stopped due to server restart.\n</SYSTEM_MESSAGE>",
            })
            time.sleep(0.05)
            self._append(_planner_row(404, "FINAL_AFTER_SERVER_RESTART"))

        with mock.patch.object(protocol, "SETTLE", {"stop": 0.10, "error": 0.10, "interrupted": 0.10}), \
             mock.patch.object(adapters, "wake_caller", return_value={"status": "woken", "deliveryState": "delivered_verified", "receiptVerified": True}):
            t = threading.Thread(target=feeder, daemon=True)
            t.start()
            bus.watch(task_key)
            t.join(timeout=10)

        res = bus.result_of(task_key, caller_spec="codex:019c0000-0000-7000-8000-000000000001")
        self.assertEqual(res["replySequence"], 404)
        self.assertEqual(res["text"], "FINAL_AFTER_SERVER_RESTART")

    def test_real_counterexample_3653_run_command_subagent_text_conditional_timer_and_transient_error(self) -> None:
        """真实反例 ee100004000000000000000000000000（anchor=3653 -> 3686/3690 伪子 Agent 文本 -> 3838 后台任务 + 3845/3846 条件计时器 -> 3847 瞬时错误超 error 窗口 -> 3849 结束 -> 3857 最终回复 -> 3858 新用户输入）。"""
        prep = self._prepare_and_bind(3653, "R6 完整返工任务")
        task_key = prep["task"]
        adapter = adapters.AGYTargetAdapter()
        task = bus.load_task(task_key)

        # 3685/3686 & 3689/3690: run_command 输出打印了历史 subagent 文本，不得误判为本轮派生
        self._append(_planner_row(3685, tool_calls=[{"name": "run_command", "args": {"CommandLine": "python3 -c ..."}}]))
        self._append(_generic_row(
            3686,
            'Created At: 2026-12-30T18:22:44+08:00\nCompleted At: 2026-12-30T18:22:45+08:00\n'
            'Command exited with code 0.\n\nCommand output:\nCreated the following subagent:\n{\n  "conversationId": "ee000004-0000-4000-8000-000000000125"\n}',
        ))
        self._append(_planner_row(3689, tool_calls=[{"name": "run_command", "args": {"CommandLine": "python3 -c ..."}}]))
        self._append(_generic_row(
            3690,
            'Created At: 2026-12-30T18:23:17+08:00\nCompleted At: 2026-12-30T18:23:18+08:00\n'
            'Command exited with code 0.\n\nCommand output:\n=== STEP 958 ===\nCreated the following subagent:\n{\n  "conversationId": "ee000004-0000-4000-8000-000000000125"\n}',
        ))

        # 3835/3838: 后台命令 task-3838；3845/3846: 依附于 task-3838 的条件计时器 task-3846
        self._append(_planner_row(3835, tool_calls=[
            {"name": "update_steps", "args": {}},
            {"name": "update_focus", "args": {}},
            {"name": "run_command", "args": {"CommandLine": "bash scripts/run_e2e.sh"}},
        ]))
        self._append(_generic_row(3836, "OK"))
        self._append(_generic_row(3837, "OK"))
        self._append(_bg_start_row(3838, "sess/task-3838"))
        self._append(_planner_row(3845, tool_calls=[
            {"name": "schedule", "args": {"DurationSeconds": 120, "Prompt": "check", "TimerCondition": "sess/task-3838"}},
        ]))
        self._append(_bg_start_row(3846, "sess/task-3846"))
        # 3847: 后台任务仍在运行时出现 provider 瞬时 ERROR
        self._append(_planner_row(3847, "partial...", status="ERROR", error="response stopped due to an unspecified provider reason"))
        self.assertEqual(adapter.observe(task).kind, "working")

        def feeder() -> None:
            # 在 3847 停顿 0.35s > error settle(0.12s)，证明不会提前报 error
            time.sleep(0.35)
            self._append(_planner_row(3848, "recovered interim while task-3838 still running"))
            time.sleep(0.05)
            # 3849: task-3838 结束 -> 同时自动解除依附它的条件计时器 task-3846
            self._append(_bg_finish_row(3849, "sess/task-3838"))
            time.sleep(0.05)
            self._append(_planner_row(3857, "FINAL_3857_ALL_DONE"))
            time.sleep(0.25)
            self._append(_user_row(3858, "NEXT_USER_FOLLOWUP"))

        wakes: list[str] = []
        with mock.patch.object(protocol, "SETTLE", {"stop": 0.12, "error": 0.12, "interrupted": 0.12}), \
             mock.patch.object(adapters, "wake_caller", side_effect=lambda desc, msg: (wakes.append(msg), {"status": "woken", "deliveryState": "delivered_verified", "receiptVerified": True})[1]):
            t = threading.Thread(target=feeder, daemon=True)
            t.start()
            bus.watch(task_key)
            t.join(timeout=10)

        self.assertEqual(len(wakes), 1)
        st = bus.status_of(task_key)
        self.assertEqual(st["event"], "stop")
        self.assertEqual(st["replySequence"], 3857)
        # 下一用户输入 3858 到来后，result_of 仍精确返回 3857，不变成 interrupted
        res_cli = bus.result_of(task_key, caller_spec="codex:019c0000-0000-7000-8000-000000000001")
        self.assertEqual(res_cli["replySequence"], 3857)
        self.assertEqual(res_cli["text"], "FINAL_3857_ALL_DONE")
        res_mcp = mcp_server.dispatch_tool("synapse_result", {"task": task_key, "from": "codex:019c0000-0000-7000-8000-000000000001"})
        self.assertEqual(res_mcp["replySequence"], 3857)

    def test_unconditional_bg_task_not_cleared_by_other_task_finish(self) -> None:
        """反向断言：普通未完成后台命令（无 TimerCondition）绝不会因其他任务完成而被误清。"""
        prep = self._prepare_and_bind(500, "unconditional bg guard")
        adapter = adapters.AGYTargetAdapter()
        task = bus.load_task(prep["task"])

        self._append(_planner_row(501, tool_calls=[
            {"name": "run_command", "args": {"CommandLine": "cmd-1"}},
            {"name": "run_command", "args": {"CommandLine": "cmd-2"}},
        ]))
        self._append(_bg_start_row(502, "sess/task-502"))
        self._append(_bg_start_row(503, "sess/task-503"))
        self._append(_bg_finish_row(504, "sess/task-502"))
        self._append(_planner_row(505, "cmd-1 done, waiting for cmd-2"))
        self.assertEqual(adapter.observe(task).kind, "working")

    def _make_isolated_helpers(self) -> tuple[Path, Path, Path, Path]:
        """构造隔离的伪 GUI notify 记录器与隔离服务替身（零真机通知、零 launchctl）。"""
        notify_log = self.root / "notify_log.jsonl"
        fake_gui = self.root / "fake_gui.py"
        fake_gui.write_text(
            f"""#!/usr/bin/env python3
import json, sys
from pathlib import Path
args = sys.argv[1:]
if args and args[0] == "notify":
    with Path({str(notify_log)!r}).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({{"args": args}}, ensure_ascii=False) + "\\n")
    print(json.dumps({{"ok": True, "action": "notify", "detail": "posted"}}))
    raise SystemExit(0)
print(json.dumps({{"ok": False, "detail": "unsupported"}}))
raise SystemExit(1)
""",
            encoding="utf-8",
        )
        os.chmod(fake_gui, 0o700)

        surrogate_state = self.root / "surrogate_state.json"
        surrogate = self.root / "service_surrogate.py"
        surrogate.write_text(
            f"""#!/usr/bin/env python3
import fcntl, json, os, plistlib, subprocess, sys
from pathlib import Path
state_file = Path({str(surrogate_state)!r})
lock_file = Path({str(self.root / "surrogate.lock")!r})
action, label, plist_path = sys.argv[1], sys.argv[2], sys.argv[3]
data = plistlib.loads(Path(plist_path).read_bytes())
env = os.environ.copy()
env.update(data.get("EnvironmentVariables") or {{}})
proc = subprocess.Popen(
    data["ProgramArguments"],
    env=env,
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
    start_new_session=True,
)
with lock_file.open("a+", encoding="utf-8") as lf:
    fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
    cur = json.loads(state_file.read_text(encoding="utf-8")) if state_file.is_file() else {{"services": {{}}, "launches": []}}
    cur["services"][label] = {{"pid": proc.pid, "plist": plist_path}}
    cur["launches"].append({{"label": label, "pid": proc.pid}})
    state_file.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
""",
            encoding="utf-8",
        )
        os.chmod(surrogate, 0o700)
        return fake_gui, notify_log, surrogate, surrogate_state

    def test_r8_real_watcher_sigkill_service_loss_offline_complete_and_live_control(self) -> None:
        """R8：真实 watcher 子进程 SIGKILL + 服务注册消失 + PID 复用陷阱 + MCP 启动入口自动恢复离线完成 + 正常活任务零打断对照。"""
        import signal
        import subprocess
        import sys

        fake_gui, notify_log, surrogate, surrogate_state = self._make_isolated_helpers()
        repo_root = Path(__file__).resolve().parent.parent
        extra_env = {
            "HOME": str(self.root / "iso-home"),
            "SYNAPSE_HOME": str(self.home),
            "AGY_BRAIN_DIR": str(self.brain),
            "SYNAPSE_DISABLE_LAUNCHCTL": "1",
            "SYNAPSE_NOTIFICATION_SINK": "",
            "SYNAPSE_DISABLE_NOTIFICATIONS": "",
            "SYNAPSE_GUI_BIN": str(fake_gui),
            "SYNAPSE_SETTLE_SECONDS": "0.05",
            "SYNAPSE_RECEIPT_TIMEOUT": "0",
            "SYNAPSE_RECOVERY_SERVICE_CMD": f"{sys.executable} {surrogate}",
            "PYTHONPATH": str(repo_root),
        }
        (self.root / "iso-home").mkdir(exist_ok=True)

        with mock.patch.dict(os.environ, extra_env, clear=False):
            # 1) 待恢复任务：启动真实 watcher 子进程 -> 确认持锁 -> SIGKILL + 抹除服务注册 + 伪造存活 PID
            prep = self._prepare_and_bind(600, "R8 offline recovery task")
            tid = prep["task"]
            plist_path, p_env = bus._build_watch_plist(bus.load_task(tid))
            res_boot = subprocess.run(
                [sys.executable, str(surrogate), "bootstrap", bus._service_label(tid), str(plist_path)],
                env={**os.environ, **p_env},
                check=True,
            )
            self.assertEqual(res_boot.returncode, 0)
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline and not bus.status_of(tid).get("workerActive"):
                time.sleep(0.03)
            self.assertTrue(bus.status_of(tid).get("workerActive"))

            # 真实杀死 watcher 子进程并清空服务替身注册表（模拟重启后进程死亡且原 launchd 服务丢失）
            st_before = json.loads(surrogate_state.read_text(encoding="utf-8"))
            killed_pid = st_before["services"][bus._service_label(tid)]["pid"]
            os.kill(killed_pid, signal.SIGKILL)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and bus.status_of(tid).get("workerActive"):
                time.sleep(0.02)
            self.assertFalse(bus.status_of(tid).get("workerActive"))
            surrogate_state.unlink()  # 原服务注册完全消失

            # PID 复用陷阱：将 task.json 的 pid 改为当前存活进程 PID，证明绝不按 PID 单独认活
            with bus.locked(bus.task_folder(tid)):
                rec = bus.load_task(tid)
                bus.save_task(rec, "working", pid=os.getpid())

            # 目标离线期间经历了后台任务、进度文本并最终完成
            self._append(_bg_start_row(601, "sess/bg-offline"))
            self._append(_planner_row(602, "INTERIM_OFFLINE_PROGRESS"))
            self._append(_bg_finish_row(603, "sess/bg-offline"))
            self._append(_planner_row(604, "R8_OFFLINE_FINAL_ANSWER"))

            # 2) 正常成功对照任务：保持真实活 watcher 运行中，验证恢复扫描不打断、不双监听、不重复通知
            prep_live = self._prepare_and_bind(700, "R8 live control task")
            tid_live = prep_live["task"]
            live_plist, live_env = bus._build_watch_plist(bus.load_task(tid_live))
            subprocess.run(
                [sys.executable, str(surrogate), "bootstrap", bus._service_label(tid_live), str(live_plist)],
                env={**os.environ, **live_env},
                check=True,
            )
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline and not bus.status_of(tid_live).get("workerActive"):
                time.sleep(0.03)
            self.assertTrue(bus.status_of(tid_live).get("workerActive"))

            # 3) 通过真实后台服务启动入口 `synapse mcp` 自动触发恢复（用户无需手动 confirm）
            mcp_proc = subprocess.Popen(
                [sys.executable, "-B", "-m", "synapse.cli", "mcp"],
                env=os.environ.copy(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            assert mcp_proc.stdin is not None and mcp_proc.stdout is not None
            try:
                mcp_proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n").encode("utf-8"))
                mcp_proc.stdin.flush()
                self.assertEqual(json.loads(mcp_proc.stdout.readline().decode("utf-8"))["id"], 1)

                # 同时并发触发多次重复恢复扫描，验证幂等与零双监听
                threads = [threading.Thread(target=bus.recover_tasks, kwargs={"source": f"dup-{i}"}) for i in range(4)]
                for th in threads:
                    th.start()
                for th in threads:
                    th.join(timeout=10)

                deadline = time.monotonic() + 6.0
                while time.monotonic() < deadline:
                    if bus.status_of(tid)["status"] == "notified":
                        break
                    time.sleep(0.05)

                # 离线任务已完成并通知一次
                st_rec = bus.status_of(tid)
                self.assertEqual(st_rec["status"], "notified")
                self.assertEqual(st_rec["recovery"]["state"], "recovered_settled")
                self.assertEqual(bus.result_of(tid)["text"], "R8_OFFLINE_FINAL_ANSWER")
                self.assertEqual(
                    mcp_server.dispatch_tool("synapse_result", {"task": tid})["text"],
                    "R8_OFFLINE_FINAL_ANSWER",
                )

                # 对照活任务仍在运行未被中断；此时写入终态，确认恰好通知一次
                self.assertTrue(bus.status_of(tid_live).get("workerActive"))
                self._append(_planner_row(701, "R8_LIVE_CONTROL_FINAL"))
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if bus.status_of(tid_live)["status"] == "notified":
                        break
                    time.sleep(0.05)
                self.assertEqual(bus.status_of(tid_live)["status"], "notified")
                self.assertEqual(bus.result_of(tid_live)["text"], "R8_LIVE_CONTROL_FINAL")
            finally:
                for stream in (mcp_proc.stdin, mcp_proc.stdout, mcp_proc.stderr):
                    if stream is not None:
                        stream.close()
                mcp_proc.wait(timeout=5)
                # 清理任何残留测试 watcher
                if surrogate_state.is_file():
                    sdata = json.loads(surrogate_state.read_text(encoding="utf-8"))
                    for info in sdata.get("services", {}).values():
                        try:
                            os.kill(int(info["pid"]), signal.SIGKILL)
                        except OSError:
                            pass

            # 精确断言：服务替身对恢复任务仅拉起 1 次，对活对照任务仅最初 1 次；通知每任务恰好 1 次
            sdata = json.loads(surrogate_state.read_text(encoding="utf-8"))
            launches_rec = [x for x in sdata["launches"] if x["label"] == bus._service_label(tid)]
            launches_live = [x for x in sdata["launches"] if x["label"] == bus._service_label(tid_live)]
            self.assertEqual(len(launches_rec), 1, f"expected 1 recovery watcher launch, got {launches_rec}")
            self.assertEqual(len(launches_live), 1, f"expected 1 live control launch, got {launches_live}")
            notifies = [json.loads(line) for line in notify_log.read_text(encoding="utf-8").splitlines() if line.strip()]
            rec_notifies = [n for n in notifies if tid in n["args"]]
            live_notifies = [n for n in notifies if tid_live in n["args"]]
            self.assertEqual(len(rec_notifies), 1)
            self.assertEqual(len(live_notifies), 1)

    def test_r8_boot_order_target_not_ready_then_recovers_without_false_interrupted(self) -> None:
        """R8：启动顺序/目标存储暂未就绪（AGY transcript 暂缺、ZCode DB 暂缺）绝不误判 interrupted，就绪后自动完成并可读结果。"""
        import signal
        import sqlite3
        import sys

        fake_gui, notify_log, surrogate, surrogate_state = self._make_isolated_helpers()
        zcode_db = self.root / "zcode-boot" / "db.sqlite"
        zcode_db.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(zcode_db) as db:
            db.execute("pragma journal_mode=wal")
            db.executescript(
                """
                CREATE TABLE session (id TEXT PRIMARY KEY, title TEXT, time_deleted INTEGER, parent_id TEXT, time_archived INTEGER);
                CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, sequence INTEGER, data TEXT);
                CREATE TABLE part (id TEXT PRIMARY KEY, session_id TEXT, message_id TEXT, sequence INTEGER, data TEXT);
                """
            )
            db.execute("INSERT INTO session VALUES ('zc-boot', 'ZCode Boot', NULL, NULL, NULL)")
            db.commit()

        repo_root = Path(__file__).resolve().parent.parent
        extra_env = {
            "HOME": str(self.root / "iso-home-boot"),
            "SYNAPSE_HOME": str(self.home),
            "AGY_BRAIN_DIR": str(self.brain),
            "ZCODE_DB_PATH": str(zcode_db),
            "SYNAPSE_DISABLE_LAUNCHCTL": "1",
            "SYNAPSE_NOTIFICATION_SINK": "",
            "SYNAPSE_DISABLE_NOTIFICATIONS": "",
            "SYNAPSE_GUI_BIN": str(fake_gui),
            "SYNAPSE_SETTLE_SECONDS": "0.05",
            "SYNAPSE_RECOVERY_SERVICE_CMD": f"{sys.executable} {surrogate}",
            "PYTHONPATH": str(repo_root),
        }
        (self.root / "iso-home-boot").mkdir(exist_ok=True)

        with mock.patch.dict(os.environ, extra_env, clear=False):
            p_agy = self._prepare_and_bind(800, "delayed agy target")
            t_agy = p_agy["task"]

            p_zc = bus.prepare("codex:019c0000-0000-7000-8000-000000000001", "zcode:zc-boot", "delayed zcode target", wake_mode="notify")
            t_zc = p_zc["task"]
            msg_text = p_zc["marker"] + "delayed zcode target"
            with sqlite3.connect(zcode_db) as db:
                db.execute(
                    "INSERT INTO message VALUES ('m1', 'zc-boot', 1, ?)",
                    (json.dumps({
                        "role": "user",
                        "semantics": {"origin": "real_user", "uiVisibility": "visible"},
                        "metadata": {"conversationInputIntent": {"inputOrigin": "desktop", "kind": "sendText", "text": msg_text, "dispatch": {"state": "drained"}, "attachments": []}},
                    }),),
                )
                db.execute("INSERT INTO part VALUES ('p1', 'zc-boot', 'm1', 1, ?)", (json.dumps({"type": "text", "text": msg_text, "semantics": {"uiVisibility": "visible"}}),))
                db.commit()
            mark_fixture_dispatched(p_zc, "delayed zcode target")
            bus.confirm(t_zc, no_launch=True)

            # 模拟开机初期目标存储尚未挂载/就绪
            agy_backup = self.tpath.with_suffix(".boot_hidden")
            zc_backup = zcode_db.with_suffix(".boot_hidden")
            self.tpath.rename(agy_backup)
            zcode_db.rename(zc_backup)

            # 只读诊断先确认识别为 waiting_target（绝不误判 interrupted）
            self.assertEqual(bus.status_of(t_agy)["recovery"]["state"], "waiting_target")
            self.assertEqual(bus.status_of(t_zc)["recovery"]["state"], "waiting_target")

            rec_out = bus.recover_tasks(source="boot_order_test")
            self.assertEqual(len(rec_out["waitingTarget"]), 2)
            time.sleep(0.35)  # 远大于 settle(0.05s)，确认等待期间绝不误判 interrupted
            self.assertNotEqual(bus.status_of(t_agy)["status"], "interrupted")
            self.assertNotEqual(bus.status_of(t_zc)["status"], "interrupted")
            self.assertEqual(bus.status_of(t_agy)["recovery"]["state"], "waiting_target")
            self.assertEqual(bus.status_of(t_zc)["recovery"]["state"], "waiting_target")

            # 目标就绪并写入最终结果 -> 恢复中的 watcher 自动收口
            agy_backup.rename(self.tpath)
            self._append(_planner_row(801, "AGY_READY_AFTER_BOOT"))
            zc_backup.rename(zcode_db)
            with sqlite3.connect(zcode_db) as db:
                db.execute(
                    "INSERT INTO message VALUES ('m2', 'zc-boot', 2, ?)",
                    (json.dumps({"role": "assistant", "parentID": "m1", "finish": "stop", "time": {"completed": 1700000001}, "semantics": {"uiVisibility": "visible"}}),),
                )
                db.execute("INSERT INTO part VALUES ('p2', 'zc-boot', 'm2', 1, ?)", (json.dumps({"type": "text", "text": "ZCODE_READY_AFTER_BOOT", "semantics": {"uiVisibility": "visible"}}),))
                db.commit()

            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline:
                if bus.status_of(t_agy)["status"] == "notified" and bus.status_of(t_zc)["status"] == "notified":
                    break
                time.sleep(0.05)

            self.assertEqual(bus.status_of(t_agy)["status"], "notified")
            self.assertEqual(bus.status_of(t_zc)["status"], "notified")
            self.assertEqual(bus.result_of(t_agy)["text"], "AGY_READY_AFTER_BOOT")
            self.assertEqual(bus.result_of(t_zc)["text"], "ZCODE_READY_AFTER_BOOT")
            notifies = [json.loads(line) for line in notify_log.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(len([n for n in notifies if t_agy in n["args"]]), 1)
            self.assertEqual(len([n for n in notifies if t_zc in n["args"]]), 1)
            if surrogate_state.is_file():
                sdata = json.loads(surrogate_state.read_text(encoding="utf-8"))
                for info in sdata.get("services", {}).values():
                    try:
                        os.kill(int(info["pid"]), signal.SIGKILL)
                    except OSError:
                        pass


if __name__ == "__main__":
    unittest.main()
