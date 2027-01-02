"""R15 AGY 瞬时错误防提前判错与已落盘 error 只读复核专项回归套件（完全脱敏、隔离临时目录）。

覆盖：
1. 瞬时/可重试错误与终态不可恢复错误精准分类（含真实结构：TLS 握手超时、EOF、broken pipe、stream idle timeout、attempt N、429/5xx、fatal/model_failed/auth/quota/max retries）。
2. 真实反例 1 脱敏增量回放（anchor 6879 -> step 7008 TLS 握手超时 -> 4s/76s 后 7009-7012 恢复 -> 7013 进度不当终答 -> 最终合法回复），同时覆盖 watch 通道与 inline result 通道。
3. 真实反例 2 脱敏增量回放（同锚点 step 7021-7024 跨 13 分 17 秒连续 4 次 attempt 网络异常 -> 7025-7028 恢复 -> 7029 进度不当终答 -> 最终合法回复 -> 新 USER_INPUT 截断），含真实相对时间窗与有界上限校验（绝非单一几秒延时）。
4. 首次读取时已有后续进展或已收敛终答的场景。
5. 重启后旧误判 error 单（仅隔离副本，零修改真实历史）经原有归属权限 + recheck_agy_error_settlement 纯只读复核恢复，含篡改拦截与权限拒绝。
6. 无后续进展的真实终态失败（非瞬时错误立即 error；瞬时错误超时耗尽后收敛 error；恢复后再遇真实终态错误保持 error），不吞失败、不无限等。
7. 取消、已完成 stop 不可推翻、新 USER_INPUT 截断、子 Agent 仍在运行、进度文本不当终答、无重复回传与防串单。
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest import mock

from synapse import adapters, bus, mcp_server, protocol
from tests._dispatch_fixture import mark_fixture_dispatched


_BASE_TS = datetime(2026, 6, 1, 9, 30, 0, tzinfo=timezone.utc)


def _iso_offset(seconds: int) -> str:
    return (_BASE_TS + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _epoch_offset(seconds: int) -> float:
    return (_BASE_TS + timedelta(seconds=seconds)).timestamp()


def _user_row(step: int, text: str, *, offset_s: int = 0) -> dict[str, Any]:
    return {
        "step_index": step,
        "source": "USER_EXPLICIT",
        "type": "USER_INPUT",
        "status": "DONE",
        "created_at": _iso_offset(offset_s),
        "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>",
    }


def _planner_row(
    step: int,
    content: str = "",
    *,
    status: str = "DONE",
    tool_calls: list[dict[str, Any]] | None = None,
    error: str | None = None,
    error_code: int | None = None,
    offset_s: int = 0,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "step_index": step,
        "source": "MODEL",
        "type": "PLANNER_RESPONSE",
        "status": status,
        "created_at": _iso_offset(offset_s),
        "content": content,
    }
    if tool_calls:
        row["tool_calls"] = tool_calls
    if error is not None:
        row["error"] = error
    if error_code is not None:
        row["error_code"] = error_code
    return row


def _error_msg_row(
    step: int,
    error: str = "",
    *,
    content: str = "",
    status: str = "DONE",
    error_code: int | None = 2,
    offset_s: int = 0,
    include_created_at: bool = True,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "step_index": step,
        "source": "SYSTEM",
        "type": "ERROR_MESSAGE",
        "status": status,
        "content": content,
    }
    if include_created_at:
        row["created_at"] = _iso_offset(offset_s)
    if error:
        row["error"] = error
    if error_code is not None:
        row["error_code"] = error_code
    return row


def _generic_row(
    step: int,
    content: str = "Command exited with code 0.",
    *,
    status: str = "DONE",
    offset_s: int = 0,
) -> dict[str, Any]:
    return {
        "step_index": step,
        "source": "MODEL",
        "type": "GENERIC",
        "status": status,
        "created_at": _iso_offset(offset_s),
        "content": content,
    }


def _bg_start_row(step: int, task_id: str, *, offset_s: int = 0) -> dict[str, Any]:
    return {
        "step_index": step,
        "source": "MODEL",
        "type": "GENERIC",
        "status": "RUNNING",
        "created_at": _iso_offset(offset_s),
        "content": (
            f"Created At: {_iso_offset(offset_s)}\n"
            f"Tool is running as a background task with task id: {task_id}\n"
            "Task Description: synthetic verification command"
        ),
    }


def _bg_finish_row(step: int, task_id: str, *, exit_code: int = 0, offset_s: int = 0) -> dict[str, Any]:
    return {
        "step_index": step,
        "source": "SYSTEM",
        "type": "SYSTEM_MESSAGE",
        "status": "DONE",
        "created_at": _iso_offset(offset_s),
        "content": (
            "The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n"
            "<SYSTEM_MESSAGE>\n"
            f"[Message] timestamp={_iso_offset(offset_s)} sender={task_id} priority=MESSAGE_PRIORITY_HIGH "
            f'content=Task id "{task_id}" finished with result:\nCommand exited with code {exit_code}.\n'
            "</SYSTEM_MESSAGE>"
        ),
    }


class TestR15AGYTransientErrorAndRecovery(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="synapse_r15_agy_err_")
        self.root = Path(self._td.name)
        self.fake_home = self.root / "home"
        self.fake_home.mkdir(mode=0o700, parents=True)
        self.syn_home = self.fake_home / ".agent-synapse"
        self.syn_home.mkdir(mode=0o700, parents=True)
        self.brain = self.root / "agy_brain"
        self.sess = "sess-r15-isolated-001"
        self.tpath = self.brain / self.sess / ".system_generated/logs/transcript_full.jsonl"
        self.tpath.parent.mkdir(parents=True, exist_ok=True)
        self.tpath.write_text("", encoding="utf-8")
        self.notify_sink = self.root / "notify_sink.jsonl"
        self.caller_spec = "codex:019c0000-0000-7000-8000-000000000015"
        self.other_caller_spec = "codex:019c0000-0000-7000-8000-000000000099"

        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.fake_home),
                "SYNAPSE_HOME": str(self.syn_home),
                "AGY_BRAIN_DIR": str(self.brain),
                "SYNAPSE_DISABLE_LAUNCHCTL": "1",
                "SYNAPSE_NOTIFICATION_SINK": str(self.notify_sink),
                "SYNAPSE_SETTLE_SECONDS": "0.06",
            },
            clear=False,
        )
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._td.cleanup()

    def _append(self, row: dict[str, Any]) -> None:
        with self.tpath.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            fh.flush()

    def _prepare_and_bind(
        self,
        anchor: int,
        prompt: str,
        *,
        wake_mode: str = "notify",
        return_via: str = "wake",
        offset_s: int = 0,
    ) -> dict[str, Any]:
        prep = bus.prepare(
            self.caller_spec,
            f"agy:{self.sess}",
            prompt,
            wake_mode=wake_mode,
            return_via=return_via,
        )
        self._append(_user_row(anchor, prep["marker"] + prompt, offset_s=offset_s))
        mark_fixture_dispatched(prep, prompt)
        conf = bus.confirm(prep["task"], caller_spec=self.caller_spec, no_launch=True)
        self.assertEqual(conf["status"], "watching")
        return prep

    # 1. 事件与错误分类矩阵
    def test_classify_agy_error_and_event_matrix(self) -> None:
        transient_samples = [
            _error_msg_row(
                7008,
                'API error (attempt 1): request failed: Post "https://api.example.invalid/v1:stream": '
                'Post "https://auth.example.invalid/token": net/http: TLS handshake timeout',
                error_code=2,
            ),
            _error_msg_row(
                7021,
                'API error (attempt 1): request failed: Post "https://api.example.invalid/v1:stream": EOF',
                error_code=2,
            ),
            _error_msg_row(
                7022,
                'API error (attempt 2): request failed: Post "https://api.example.invalid/v1:stream": '
                "write tcp 127.0.0.1:50001->127.0.0.1:7897: write: broken pipe",
                error_code=2,
            ),
            _error_msg_row(
                7024,
                'API error (attempt 4): request failed: Post "https://api.example.invalid/v1:stream": EOF',
                error_code=2,
            ),
            _planner_row(
                3018,
                status="ERROR",
                error="stream reading error: stream idle timeout (5m0s): context deadline exceeded",
                error_code=4,
            ),
            _planner_row(3847, status="ERROR", error="response stopped due to an unspecified provider reason"),
            _error_msg_row(
                6447,
                "model output error: model output must contain either output text or tool calls, "
                "these cannot both be empty, please try again",
                error_code=None,
            ),
            _error_msg_row(9001, "HTTP 429 Too Many Requests: rate limit exceeded", error_code=8),
            _error_msg_row(9002, "upstream 503 service unavailable", error_code=14),
        ]
        for row in transient_samples:
            with self.subTest(transient_step=row["step_index"]):
                info = adapters.classify_agy_error(row)
                self.assertTrue(info["transient"], info)
                ev = adapters.AGYTargetAdapter.classify_event(row)
                self.assertEqual(ev["kind"], "transient_error", ev)

        terminal_samples = [
            _planner_row(341, status="ERROR", error="fatal stream error"),
            _error_msg_row(301, content="model_failed", status="ERROR", error_code=None),
            _error_msg_row(9101, "invalid_api_key: credential rejected", error_code=16),
            _error_msg_row(9102, "403 Forbidden: permission denied", error_code=7),
            _error_msg_row(9103, "context_length_exceeded: prompt too long", error_code=3),
            _error_msg_row(9104, "API error (attempt 5): max retries exceeded", error_code=2),
            _error_msg_row(9105, "unrecoverable engine failure", error_code=2),
            _error_msg_row(9106, "", content="", error_code=None),
        ]
        for row in terminal_samples:
            with self.subTest(terminal_step=row["step_index"]):
                info = adapters.classify_agy_error(row)
                self.assertFalse(info["transient"], info)
                ev = adapters.AGYTargetAdapter.classify_event(row)
                self.assertEqual(ev["kind"], "terminal_error", ev)

        self.assertEqual(adapters.classify_agy_event(_generic_row(10))["kind"], "tool_result")
        self.assertEqual(adapters.classify_agy_event({"step_index": 11, "type": "TOOL_CALL", "status": "DONE"})["kind"], "tool_progress")
        self.assertEqual(adapters.classify_agy_event({"step_index": 12, "type": "CHECKPOINT", "source": "SYSTEM", "status": "DONE"})["kind"], "checkpoint")

    # 2. 真实反例 1：step 7008 TLS 握手超时 -> +4s/+76s 恢复 7009-7012 -> 进度 7013 不当终答 -> 最终合法回复
    def test_counterexample_1_tls_timeout_incremental_replay_watch_and_inline(self) -> None:
        # 2A) watch 通道增量回放
        prep = self._prepare_and_bind(6879, "synthetic counterexample 1 watch", wake_mode="notify", return_via="wake", offset_s=0)
        tid = prep["task"]
        task_obj = bus.load_task(tid)

        ce1_events = [
            _generic_row(7007, "Command exited with code 0.", offset_s=526),
            _error_msg_row(
                7008,
                'API error (attempt 1): request failed: Post "https://api.example.invalid/v1:stream": '
                'Post "https://auth.example.invalid/token": net/http: TLS handshake timeout',
                error_code=2,
                offset_s=527,  # 17:38:47
            ),
            _planner_row(7009, tool_calls=[{"name": "run_command", "args": {"CommandLine": "probe"}}], offset_s=531),  # +4s
            _generic_row(7010, "Command exited with code 1.", offset_s=603),  # +76s
            _planner_row(7011, tool_calls=[{"name": "run_command", "args": {"CommandLine": "diag"}}], offset_s=605),
            _bg_start_row(7012, f"{self.sess}/task-7012", offset_s=676),
            _planner_row(7013, "INTERIM_PROGRESS_7013_MUST_NOT_SETTLE", offset_s=689),
            _bg_finish_row(7014, f"{self.sess}/task-7012", exit_code=0, offset_s=723),
            _planner_row(7020, "SAN_CE1_VERIFIED_FINAL_REPLY", offset_s=760),
        ]
        pause_steps = {7008, 7013}

        def feeder() -> None:
            time.sleep(0.05)
            for row in ce1_events:
                self._append(row)
                if row["step_index"] in pause_steps:
                    time.sleep(0.32)  # 远超测试 settle 0.08s
                else:
                    time.sleep(0.01)

        wakes: list[str] = []
        with mock.patch.object(protocol, "SETTLE", {"stop": 0.08, "error": 0.08, "interrupted": 0.08}), \
             mock.patch.object(
                 adapters,
                 "wake_caller",
                 side_effect=lambda desc, msg: (
                     wakes.append(msg),
                     {"status": "woken", "deliveryState": "delivered_verified", "receiptVerified": True},
                 )[1],
             ):
            th = threading.Thread(target=feeder, daemon=True)
            th.start()
            bus.watch(tid)
            th.join(timeout=10)

        self.assertEqual(len(wakes), 1)
        st = bus.status_of(tid)
        self.assertEqual(st["event"], "stop")
        self.assertEqual(st["replySequence"], 7020)
        res = bus.result_of(tid, caller_spec=self.caller_spec)
        self.assertEqual(res["replySequence"], 7020)
        self.assertEqual(res["text"], "SAN_CE1_VERIFIED_FINAL_REPLY")

        # 2B) 精确墙钟验证：在 7008 后 +4s / +16s / +76s 均保持 working 且携带 transientError 元数据
        snap_path = self.root / "ce1_snap.jsonl"
        snap_rows = [
            _user_row(6879, task_obj["marker"] + "synthetic counterexample 1 watch", offset_s=0),
            ce1_events[0],
            ce1_events[1],
        ]
        snap_path.write_text("\n".join(json.dumps(r) for r in snap_rows) + "\n", encoding="utf-8")
        for extra_s in (4, 16, 76):
            sm = adapters.summarize_agy_turn(
                {"anchor": 6879, "transcript": str(snap_path)},
                marker=task_obj["marker"],
                expected_sha256=task_obj["sha256"],
                now=_epoch_offset(527 + extra_s),
            )
            self.assertEqual(sm["state"], "working", (extra_s, sm))
            self.assertEqual(sm["reason"], "transient_retry_in_progress", (extra_s, sm))
            self.assertEqual(sm["transientErrorCount"], 1)
            self.assertIsNotNone(sm["transientError"])
            self.assertTrue(sm["transientError"]["active"])
            self.assertEqual(sm["transientError"]["attempt"], 1)

        # 2C) inline result(wait_seconds) 增量回放（模拟 R14 真实 returnVia=inline 入口）
        prep_in = self._prepare_and_bind(7100, "synthetic counterexample 1 inline", wake_mode="app", return_via="inline", offset_s=800)
        tid_in = prep_in["task"]

        def feeder_inline() -> None:
            time.sleep(0.05)
            self._append(_error_msg_row(7101, 'API error (attempt 1): Post "https://auth.example.invalid/token": net/http: TLS handshake timeout', offset_s=805))
            time.sleep(0.32)  # 超过 settle 0.08s
            self._append(_planner_row(7102, tool_calls=[{"name": "run_command", "args": {"CommandLine": "check"}}], offset_s=809))
            self._append(_generic_row(7103, "Command exited with code 0.", offset_s=815))
            self._append(_planner_row(7104, "SAN_CE1_INLINE_FINAL_OK", offset_s=820))

        with mock.patch.object(protocol, "SETTLE", {"stop": 0.08, "error": 0.08, "interrupted": 0.08}):
            th2 = threading.Thread(target=feeder_inline, daemon=True)
            th2.start()
            inline_res = bus.result_of(tid_in, caller_spec=self.caller_spec, wait_seconds=5.0)
            th2.join(timeout=10)

        self.assertEqual(inline_res["replySequence"], 7104)
        self.assertEqual(inline_res["text"], "SAN_CE1_INLINE_FINAL_OK")
        self.assertEqual(inline_res["deliveryState"], "returned_inline")

    # 3. 真实反例 2：同锚点 step 7021-7024 跨 13 分 17 秒 4 次 attempt 网络异常 -> 7025-7028 恢复 -> 7272 终答 -> 7273 新用户输入
    def test_counterexample_2_four_network_attempts_13m17s_incremental_replay_and_clock_intervals(self) -> None:
        prep = self._prepare_and_bind(6879, "synthetic counterexample 2 multi-attempt", wake_mode="notify", return_via="wake", offset_s=0)
        tid = prep["task"]
        task_obj = bus.load_task(tid)

        # 精确复刻两段真实相对时间间隔：
        # 第一段 7008 (+527s) -> 7009 (+531s)
        # 第二段 7021 (+1158s) -> +266s 7022 (+1424s) -> +10s 7023 (+1434s) -> +521s 7024 (+1955s, 跨度 797s = 13m17s) -> 7025 (+1980s)
        ce2_events = [
            _error_msg_row(
                7008,
                'API error (attempt 1): request failed: Post "https://auth.example.invalid/token": net/http: TLS handshake timeout',
                offset_s=527,
            ),
            _planner_row(7009, tool_calls=[{"name": "run_command", "args": {"CommandLine": "step1"}}], offset_s=531),
            _generic_row(7010, "Command exited with code 0.", offset_s=603),
            _error_msg_row(
                7021,
                'API error (attempt 1): request failed: Post "https://api.example.invalid/v1:stream": EOF',
                offset_s=1158,
            ),
            _error_msg_row(
                7022,
                'API error (attempt 2): request failed: Post "https://api.example.invalid/v1:stream": '
                "write tcp 127.0.0.1:50002->127.0.0.1:7897: write: broken pipe",
                offset_s=1424,  # +4m26s
            ),
            _error_msg_row(
                7023,
                'API error (attempt 3): request failed: Post "https://api.example.invalid/v1:stream": EOF',
                offset_s=1434,  # +10s
            ),
            _error_msg_row(
                7024,
                'API error (attempt 4): request failed: Post "https://api.example.invalid/v1:stream": EOF',
                offset_s=1955,  # +8m41s (total 13m17s from 7021)
            ),
            _planner_row(
                7025,
                tool_calls=[
                    {"name": "update_focus", "args": {}},
                    {"name": "edit_file", "args": {}},
                    {"name": "run_command", "args": {}},
                ],
                offset_s=1980,
            ),
            _generic_row(7026, "OK", offset_s=2065),
            _generic_row(7027, "Edited file.", offset_s=2071),
            _bg_start_row(7028, f"{self.sess}/task-7028", offset_s=2077),
            _planner_row(7029, "INTERIM_PROGRESS_7029_RUNNING_VERIFICATION", offset_s=2088),
            _bg_finish_row(7030, f"{self.sess}/task-7028", exit_code=0, offset_s=2162),
            _planner_row(7272, "SAN_CE2_FINAL_REPLY_AFTER_13M17S_RECOVERY", offset_s=5112),
            _user_row(7273, "NEXT_USER_TURN_MUST_NOT_LEAK", offset_s=5339),
            _planner_row(7274, "NEXT_TURN_MODEL_REPLY_MUST_NOT_LEAK", offset_s=5350),
        ]
        pause_steps = {7008, 7021, 7022, 7023, 7024, 7029}

        def feeder() -> None:
            time.sleep(0.05)
            for row in ce2_events:
                self._append(row)
                if row["step_index"] in pause_steps:
                    time.sleep(0.24)  # 每次都远大于 settle 0.07s
                else:
                    time.sleep(0.008)

        wakes: list[str] = []
        with mock.patch.object(protocol, "SETTLE", {"stop": 0.07, "error": 0.07, "interrupted": 0.07}), \
             mock.patch.object(
                 adapters,
                 "wake_caller",
                 side_effect=lambda desc, msg: (
                     wakes.append(msg),
                     {"status": "woken", "deliveryState": "delivered_verified", "receiptVerified": True},
                 )[1],
             ):
            th = threading.Thread(target=feeder, daemon=True)
            th.start()
            bus.watch(tid)
            th.join(timeout=15)

        self.assertEqual(len(wakes), 1)
        st = bus.status_of(tid)
        self.assertEqual(st["event"], "stop")
        self.assertEqual(st["replySequence"], 7272)
        res = bus.result_of(tid, caller_spec=self.caller_spec)
        self.assertEqual(res["replySequence"], 7272)
        self.assertEqual(res["text"], "SAN_CE2_FINAL_REPLY_AFTER_13M17S_RECOVERY")

        # 精确真实时间间隔验证（注入墙钟 now，不靠短延时冒充）：
        anchor_row = _user_row(6879, task_obj["marker"] + "synthetic counterexample 2 multi-attempt", offset_s=0)
        partial_path = self.root / "ce2_clock_check.jsonl"
        checkpoints = [
            # (截断 step, 模拟当前 offset_s, 期望状态, 期望原因)
            (7021, 1158 + 265, "working", "transient_retry_in_progress"),   # attempt 1 后静默 4m25s
            (7022, 1424 + 9, "working", "transient_retry_in_progress"),     # attempt 2 后静默 9s
            (7023, 1434 + 520, "working", "transient_retry_in_progress"),   # attempt 3 后静默 8m40s
            (7024, 1955 + 110, "working", "transient_retry_in_progress"),   # attempt 4 后静默 1m50s（总跨度 15m07s）
            (7024, 1955 + 905, "error", "transient_retry_grace_expired"),   # 超过单步 15m 宽限 -> 收敛 error，不无限等
            (7024, 1158 + 1805, "error", "transient_retry_grace_expired"),  # 超过连续错误总上限 30m -> 收敛 error
        ]
        for cut_step, now_off, exp_state, exp_reason in checkpoints:
            sub = [anchor_row] + [r for r in ce2_events if r["step_index"] <= cut_step]
            partial_path.write_text("\n".join(json.dumps(r) for r in sub) + "\n", encoding="utf-8")
            sm = adapters.summarize_agy_turn(
                {"anchor": 6879, "transcript": str(partial_path)},
                marker=task_obj["marker"],
                expected_sha256=task_obj["sha256"],
                now=_epoch_offset(now_off),
            )
            self.assertEqual((sm["state"], sm["reason"]), (exp_state, exp_reason), (cut_step, now_off, sm))

    # 4. 首次读取时已有后续进展与已有终答场景
    def test_first_read_already_has_subsequent_progress_and_final_reply(self) -> None:
        prep = self._prepare_and_bind(100, "first read already resumed", wake_mode="notify", return_via="wake")
        task = bus.load_task(prep["task"])
        adapter = adapters.AGYTargetAdapter()

        # 首次读取前已连续落盘 error + 后续 TOOL_CALL/GENERIC
        self._append(_error_msg_row(101, 'API error (attempt 1): Post "https://api.example.invalid": net/http: TLS handshake timeout', offset_s=10))
        self._append(_planner_row(102, tool_calls=[{"name": "run_command"}], offset_s=14))
        self._append(_generic_row(103, "Command exited with code 0.", offset_s=20))

        obs1 = adapter.observe(task)
        self.assertEqual((obs1.kind, obs1.sequence), ("working", 103))

        rc1 = adapters.recheck_agy_error_settlement(task, settled_sequence=101, allow_live_grace=False)
        self.assertTrue(rc1["superseded"])
        self.assertEqual(rc1["state"], "working")
        self.assertEqual(rc1["reason"], "subsequent_activity_resumed")
        self.assertIsNone(rc1["replyText"])
        self.assertFalse(rc1["terminalConfirmed"])
        self.assertEqual(rc1["transientErrorCount"], 1)

        # 继续落盘终答与下一轮用户输入后首次读取
        self._append(_planner_row(104, "FIRST_READ_FINAL_ANSWER", offset_s=30))
        self._append(_user_row(105, "FOLLOWUP_USER_TURN", offset_s=40))
        self._append(_planner_row(106, "FOLLOWUP_REPLY_MUST_NOT_LEAK", offset_s=45))

        obs2 = adapter.observe(task)
        self.assertEqual((obs2.kind, obs2.sequence, obs2.text), ("stop", 104, "FIRST_READ_FINAL_ANSWER"))

        rc2 = adapters.recheck_agy_error_settlement(task, settled_sequence=101, allow_live_grace=False)
        self.assertTrue(rc2["superseded"])
        self.assertEqual(rc2["state"], "stop")
        self.assertEqual(rc2["reason"], "verified_final_reply")
        self.assertEqual(rc2["replySequence"], 104)
        self.assertEqual(rc2["replyText"], "FIRST_READ_FINAL_ANSWER")
        self.assertEqual(rc2["replySha256"], protocol.digest("FIRST_READ_FINAL_ANSWER"))
        self.assertTrue(rc2["terminalConfirmed"])
        self.assertTrue(rc2["crossedNewUserInput"])
        self.assertEqual(rc2["nextUserInputSequence"], 105)

    # 5. 重启后旧误判 error 单（隔离副本）经原有权限纯只读重新核验恢复 + 防篡改
    def test_restarted_legacy_misjudged_error_task_isolated_copy_recheck_with_owner_guard(self) -> None:
        prep = self._prepare_and_bind(6879, "isolated copy of legacy settled error task", wake_mode="app", return_via="inline")
        tid = prep["task"]
        tfile = bus.task_folder(tid) / "task.json"

        # 构造隔离副本的旧误判已落盘状态（模拟老版本在 step 7008 钉死 status=error）
        rec = json.loads(tfile.read_text(encoding="utf-8"))
        rec.update({
            "status": "error",
            "event": "error",
            "replySequence": 7008,
            "executionIssue": "target_error",
            "issue": "target_error",
            "executionCompletedAt": 1798709943,
            "deliveryPhase": "settled",
            "deliveryState": "error",
            "inlineReady": False,
            "inlineReturned": False,
            "receiptVerified": False,
            "receiptDetail": "target_error",
            "wakeChannel": "inline_result",
            "autoResendAllowed": False,
        })
        tfile.write_text(json.dumps(rec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        raw_before = tfile.read_bytes()

        # 非原有归属方必须被 load_task(..., caller_check=...) 严格拦截
        other_owner = protocol.parse_endpoint(self.other_caller_spec, {"codex", "agy"})
        with self.assertRaisesRegex(PermissionError, "wrong_owner"):
            bus.load_task(tid, caller_check=other_owner)

        # 原有归属方校验通过
        owner = protocol.parse_endpoint(self.caller_spec, {"codex", "agy"})
        loaded = bus.load_task(tid, caller_check=owner)

        # 阶段 A：转录停在 7008 -> 离线复核确认 error；live 复核在宽限内识别为重试中
        self._append(_error_msg_row(7008, 'API error (attempt 1): Post "https://auth.example.invalid/token": net/http: TLS handshake timeout', offset_s=527))
        rc_a_off = adapters.recheck_agy_error_settlement(loaded, settled_sequence=7008, allow_live_grace=False, now=_epoch_offset(543))
        self.assertFalse(rc_a_off["superseded"])
        self.assertEqual(rc_a_off["state"], "error")
        self.assertEqual(rc_a_off["reason"], "terminal_error_confirmed")
        self.assertTrue(rc_a_off["terminalConfirmed"])

        rc_a_live = adapters.recheck_agy_error_settlement(loaded, settled_sequence=7008, allow_live_grace=True, now=_epoch_offset(543))
        self.assertTrue(rc_a_live["superseded"])
        self.assertEqual(rc_a_live["state"], "working")
        self.assertEqual(rc_a_live["reason"], "transient_retry_in_progress")

        # 阶段 B：7009-7013 后续进展与后台任务运行中 -> superseded=True, state="working"（绝不把 7013 进度当终答）
        self._append(_planner_row(7009, tool_calls=[{"name": "run_command"}], offset_s=531))
        self._append(_bg_start_row(7012, f"{self.sess}/task-7012", offset_s=676))
        self._append(_planner_row(7013, "INTERIM_PROGRESS_NOT_FINAL", offset_s=689))
        rc_b = adapters.recheck_agy_error_settlement(loaded, settled_sequence=7008, allow_live_grace=False)
        self.assertTrue(rc_b["superseded"])
        self.assertEqual(rc_b["state"], "working")
        self.assertEqual(rc_b["reason"], "pending_subagent_or_bg_task")
        self.assertIsNone(rc_b["replyText"])

        # 阶段 C：后台完成 + 连续 4 次 attempt 异常 7021-7024 -> 离线复核不伪造恢复，live 复核在宽限内保持 working
        self._append(_bg_finish_row(7014, f"{self.sess}/task-7012", exit_code=0, offset_s=723))
        self._append(_error_msg_row(7021, "API error (attempt 1): EOF", offset_s=1158))
        self._append(_error_msg_row(7022, "API error (attempt 2): write: broken pipe", offset_s=1424))
        self._append(_error_msg_row(7023, "API error (attempt 3): EOF", offset_s=1434))
        self._append(_error_msg_row(7024, "API error (attempt 4): EOF", offset_s=1955))
        rc_c_off = adapters.recheck_agy_error_settlement(loaded, settled_sequence=7008, allow_live_grace=False, now=_epoch_offset(2065))
        self.assertFalse(rc_c_off["superseded"])
        self.assertEqual(rc_c_off["state"], "error")
        self.assertEqual(rc_c_off["reason"], "later_terminal_error_confirmed")
        self.assertEqual(rc_c_off["transientErrorCount"], 5)

        rc_c_live = adapters.recheck_agy_error_settlement(loaded, settled_sequence=7008, allow_live_grace=True, now=_epoch_offset(2065))
        self.assertTrue(rc_c_live["superseded"])
        self.assertEqual(rc_c_live["state"], "working")
        self.assertEqual(rc_c_live["reason"], "transient_retry_in_progress")

        # 阶段 D：7025 恢复执行 -> 7272 最终合法回复 -> 7273 新用户输入 -> 精准恢复 7272，幂等且纯只读零改盘
        self._append(_planner_row(7025, tool_calls=[{"name": "edit_file"}], offset_s=1980))
        self._append(_generic_row(7026, "Edited.", offset_s=2065))
        self._append(_planner_row(7272, "ISOLATED_LEGACY_TASK_VERIFIED_FINAL", offset_s=5112))
        self._append(_user_row(7273, "SUBSEQUENT_TURN_PROMPT", offset_s=5339))

        rc_d1 = adapters.recheck_agy_error_settlement(loaded, settled_sequence=7008, allow_live_grace=False)
        rc_d2 = adapters.recheck_agy_error_settlement(loaded, settled_sequence=7008, allow_live_grace=False)
        self.assertEqual(rc_d1, rc_d2)
        self.assertTrue(rc_d1["superseded"])
        self.assertEqual(rc_d1["state"], "stop")
        self.assertEqual(rc_d1["reason"], "verified_final_reply")
        self.assertEqual(rc_d1["replySequence"], 7272)
        self.assertEqual(rc_d1["replyText"], "ISOLATED_LEGACY_TASK_VERIFIED_FINAL")
        self.assertEqual(rc_d1["replySha256"], protocol.digest("ISOLATED_LEGACY_TASK_VERIFIED_FINAL"))
        self.assertEqual(rc_d1["transientErrorCount"], 5)
        self.assertTrue(rc_d1["terminalConfirmed"])

        # 纯只读核验：隔离副本 task.json 与通知槽零改动
        self.assertEqual(tfile.read_bytes(), raw_before)
        self.assertFalse(self.notify_sink.exists())

        # 篡改防护：错误 sha256 / 错误 marker / 错会话路径 / 路径穿越全部严格拦停
        bad_sha = dict(loaded, sha256="0" * 64)
        rc_bad_sha = adapters.recheck_agy_error_settlement(bad_sha, settled_sequence=7008)
        self.assertEqual((rc_bad_sha["superseded"], rc_bad_sha["state"], rc_bad_sha["reason"]), (False, "unverifiable", "anchor_sha256_mismatch"))

        bad_marker = dict(loaded, marker="[synapse:deadbeef00000000deadbeef00000000]")
        rc_bad_m = adapters.recheck_agy_error_settlement(bad_marker, settled_sequence=7008)
        self.assertEqual((rc_bad_m["superseded"], rc_bad_m["state"], rc_bad_m["reason"]), (False, "unverifiable", "anchor_marker_mismatch"))

        bad_sess = dict(loaded, targetSession="other-session-xyz")
        rc_bad_s = adapters.recheck_agy_error_settlement(bad_sess, settled_sequence=7008)
        self.assertEqual((rc_bad_s["superseded"], rc_bad_s["state"], rc_bad_s["reason"]), (False, "unverifiable", "transcript_path_mismatch"))

        bad_trav = {"anchor": 6879, "transcript": str(self.tpath.parent / "../../evil.jsonl")}
        rc_bad_t = adapters.recheck_agy_error_settlement(bad_trav, settled_sequence=7008)
        self.assertEqual((rc_bad_t["superseded"], rc_bad_t["state"], rc_bad_t["reason"]), (False, "unverifiable", "invalid_agy_path"))

    # 6. 无后续进展的真实终态失败：不吞失败、不无限等待
    def test_real_terminal_failure_without_subsequent_progress_preserved_and_bounded(self) -> None:
        adapter = adapters.AGYTargetAdapter()

        # 6A) 非瞬时致命错误：立即识别为 error，inline result 迅速抛 task_error，复核保持 terminal_error_confirmed
        prep_fatal = self._prepare_and_bind(200, "real fatal error case", wake_mode="app", return_via="inline")
        tid_fatal = prep_fatal["task"]
        self._append(_error_msg_row(201, "invalid_api_key: credential rejected", error_code=16, offset_s=10))

        obs_fatal = adapter.observe(bus.load_task(tid_fatal))
        self.assertEqual(obs_fatal.kind, "error")
        self.assertEqual(obs_fatal.sequence, 201)
        self.assertIn("invalid_api_key", obs_fatal.text)

        with mock.patch.object(protocol, "SETTLE", {"stop": 0.05, "error": 0.05, "interrupted": 0.05}):
            with self.assertRaisesRegex(ValueError, "^task_error"):
                bus.result_of(tid_fatal, caller_spec=self.caller_spec, wait_seconds=2.0)
        self.assertEqual(bus.load_task(tid_fatal)["status"], "error")

        for allow_grace in (False, True):
            rc_f = adapters.recheck_agy_error_settlement(bus.load_task(tid_fatal), settled_sequence=201, allow_live_grace=allow_grace)
            self.assertFalse(rc_f["superseded"])
            self.assertEqual(rc_f["state"], "error")
            self.assertEqual(rc_f["reason"], "terminal_error_confirmed")
            self.assertTrue(rc_f["terminalConfirmed"])

        # 6B) 瞬时网络错误最终彻底失联（无任何后续进展）：超过宽限窗后必须收敛为真实 error，绝不无限等
        prep_stall = self._prepare_and_bind(220, "stalled transient error case", wake_mode="app", return_via="inline")
        tid_stall = prep_stall["task"]

        with mock.patch.dict(os.environ, {"SYNAPSE_AGY_TRANSIENT_ERROR_GRACE_SECONDS": "0.25"}, clear=False), \
             mock.patch.object(protocol, "SETTLE", {"stop": 0.05, "error": 0.05, "interrupted": 0.05}):
            self._append(
                _error_msg_row(
                    221,
                    'API error (attempt 1): Post "https://api.example.invalid": EOF',
                    include_created_at=False,
                )
            )
            # 宽限期内处于 working
            self.assertEqual(adapter.observe(bus.load_task(tid_stall)).kind, "working")
            # 超过宽限期（0.25s + settle 0.05s）在有限时间内收敛为 task_error
            t0 = time.monotonic()
            with self.assertRaisesRegex(ValueError, "^task_error"):
                bus.result_of(tid_stall, caller_spec=self.caller_spec, wait_seconds=3.0)
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 2.0)
            self.assertEqual(bus.load_task(tid_stall)["status"], "error")

        # 6C) 先恢复后又遇真实终态错误（7008 瞬时 -> 7009 进展 -> 7010 fatal stream error）-> 必须保持 error
        prep_later = self._prepare_and_bind(240, "recovered then fatal", wake_mode="notify", return_via="wake")
        tid_later = prep_later["task"]
        self._append(_error_msg_row(241, "API error (attempt 1): EOF", offset_s=10))
        self._append(_planner_row(242, tool_calls=[{"name": "run_command"}], offset_s=15))
        self._append(_planner_row(243, "", status="ERROR", error="fatal stream error", offset_s=20))
        rc_later = adapters.recheck_agy_error_settlement(bus.load_task(tid_later), settled_sequence=241, allow_live_grace=True)
        self.assertFalse(rc_later["superseded"])
        self.assertEqual(rc_later["state"], "error")
        self.assertEqual(rc_later["reason"], "later_terminal_error_confirmed")
        self.assertEqual(rc_later["latestErrorSequence"], 243)
        self.assertTrue(rc_later["terminalConfirmed"])

    # 7. 取消、已终结 stop 不可推翻、新 USER_INPUT 截断、子 Agent 运行中、防串单
    def test_cancel_new_user_input_truncation_subagent_running_and_anti_cross_task(self) -> None:
        adapter = adapters.AGYTargetAdapter()

        # 7A) 已取消任务绝不被推翻
        prep_can = self._prepare_and_bind(300, "cancelled task must stay cancelled")
        tid_can = prep_can["task"]
        bus.cancel_task(tid_can)
        self._append(_planner_row(301, "LATE_REPLY_AFTER_CANCEL", offset_s=10))
        rc_can = adapters.recheck_agy_error_settlement(bus.load_task(tid_can), settled_sequence=300)
        self.assertEqual((rc_can["superseded"], rc_can["state"], rc_can["reason"], rc_can["terminalConfirmed"]), (False, "unverifiable", "task_cancelled", True))
        self.assertIsNone(rc_can["replyText"])

        # 7B) 已核验完成的 stop 任务绝不被推翻
        prep_done = self._prepare_and_bind(310, "already done stop task")
        tid_done = prep_done["task"]
        done_copy = bus.load_task(tid_done)
        done_copy.update(status="done", event="stop", replySequence=311)
        rc_done = adapters.recheck_agy_error_settlement(done_copy, settled_sequence=311)
        self.assertEqual((rc_done["superseded"], rc_done["state"], rc_done["reason"], rc_done["terminalConfirmed"]), (False, "unverifiable", "already_settled_stop", True))

        # 7C) 本轮出现 PLANNER_RESPONSE status=CANCELED -> 拦停，不恢复
        prep_tc = self._prepare_and_bind(320, "turn canceled after transient error")
        self._append(_error_msg_row(321, "API error (attempt 1): EOF", offset_s=10))
        self._append(_planner_row(322, "", status="CANCELED", offset_s=15))
        self.assertEqual(adapter.observe(bus.load_task(prep_tc["task"])).kind, "interrupted")
        rc_tc = adapters.recheck_agy_error_settlement(bus.load_task(prep_tc["task"]), settled_sequence=321)
        self.assertEqual((rc_tc["superseded"], rc_tc["state"], rc_tc["reason"], rc_tc["terminalConfirmed"]), (False, "unverifiable", "turn_canceled", True))

        # 7D) 错误后直接来新 USER_INPUT（无恢复）-> 严格拦停在边界，绝不越界偷取下一任务终答
        prep_a = self._prepare_and_bind(400, "task A interrupted by task B")
        self._append(_error_msg_row(401, "API error (attempt 1): net/http: TLS handshake timeout", offset_s=10))
        prep_b = self._prepare_and_bind(402, "task B next user turn", offset_s=20)
        self._append(_planner_row(403, "TASK_B_PRIVATE_REPLY", offset_s=25))

        obs_a = adapter.observe(bus.load_task(prep_a["task"]))
        self.assertEqual(obs_a.kind, "interrupted")
        self.assertEqual(obs_a.text, "")

        rc_a = adapters.recheck_agy_error_settlement(bus.load_task(prep_a["task"]), settled_sequence=401, allow_live_grace=True)
        self.assertFalse(rc_a["superseded"])
        self.assertEqual(rc_a["state"], "error")
        self.assertEqual(rc_a["reason"], "crossed_new_user_input")
        self.assertIsNone(rc_a["replyText"])
        self.assertEqual(rc_a["nextUserInputSequence"], 402)
        self.assertTrue(rc_a["terminalConfirmed"])

        # Task B 自身仍可准确读取 403，且绝不串单
        obs_b = adapter.observe(bus.load_task(prep_b["task"]))
        self.assertEqual((obs_b.kind, obs_b.sequence, obs_b.text), ("stop", 403, "TASK_B_PRIVATE_REPLY"))

        # 7E) 错误后有部分进展但未产终答即遇新 USER_INPUT -> 严禁偷取下一轮回复或谎报 working
        prep_cut = self._prepare_and_bind(410, "task resumed then cut off by new user input")
        self._append(_error_msg_row(411, "API error (attempt 1): EOF", offset_s=10))
        self._append(_planner_row(412, tool_calls=[{"name": "run_command"}], offset_s=12))
        self._append(_user_row(413, "USER_CUTOFF_PROMPT", offset_s=15))
        self._append(_planner_row(414, "NEXT_TURN_SECRET_REPLY", offset_s=18))
        rc_cut = adapters.recheck_agy_error_settlement(bus.load_task(prep_cut["task"]), settled_sequence=411, allow_live_grace=True)
        self.assertEqual((rc_cut["superseded"], rc_cut["state"], rc_cut["reason"], rc_cut["replyText"]), (False, "unverifiable", "crossed_new_user_input", None))

        # 7F) 子 Agent 仍在运行 + 瞬时错误 + 中间进度文本 -> 保持 working，绝不误判 error 或把进度当终答
        prep_sub = self._prepare_and_bind(500, "subagent running across transient error")
        self._append(_planner_row(501, tool_calls=[{"name": "invoke_subagent", "args": {"Role": "Verifier"}}], offset_s=5))
        self._append(_generic_row(502, 'Created the following subagent:\n{\n  "conversationId": "sub-r15-001"\n}', offset_s=6))
        self._append(_error_msg_row(503, "API error (attempt 1): net/http: TLS handshake timeout", offset_s=10))
        self._append(_planner_row(504, "INTERIM_WAITING_FOR_SUBAGENT", offset_s=15))

        task_sub = bus.load_task(prep_sub["task"])
        self.assertEqual(adapter.observe(task_sub).kind, "working")
        rc_sub_mid = adapters.recheck_agy_error_settlement(task_sub, settled_sequence=503, allow_live_grace=False)
        self.assertTrue(rc_sub_mid["superseded"])
        self.assertEqual(rc_sub_mid["state"], "working")
        self.assertEqual(rc_sub_mid["reason"], "pending_subagent_or_bg_task")
        self.assertIsNone(rc_sub_mid["replyText"])
        self.assertEqual(rc_sub_mid["pendingBackgroundCount"], 1)

        # 子 Agent 结束后产出最终回复 -> 精准收敛 stop
        self._append({
            "step_index": 505,
            "source": "SYSTEM",
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "created_at": _iso_offset(40),
            "content": "<SYSTEM_MESSAGE>\n[Message] timestamp=2026-06-01T09:30:40Z sender=sub-r15-001 priority=MESSAGE_PRIORITY_HIGH content=done\n</SYSTEM_MESSAGE>",
        })
        self._append(_planner_row(506, "FINAL_AFTER_SUBAGENT_AND_TRANSIENT_ERROR", offset_s=45))
        rc_sub_end = adapters.recheck_agy_error_settlement(task_sub, settled_sequence=503, allow_live_grace=False)
        self.assertTrue(rc_sub_end["superseded"])
        self.assertEqual(rc_sub_end["state"], "stop")
        self.assertEqual(rc_sub_end["replySequence"], 506)
        self.assertEqual(rc_sub_end["replyText"], "FINAL_AFTER_SUBAGENT_AND_TRANSIENT_ERROR")
        self.assertEqual(rc_sub_end["replySha256"], protocol.digest("FINAL_AFTER_SUBAGENT_AND_TRANSIENT_ERROR"))

        # 7G) 同会话防串单：连续两个完整任务各自分离复核
        prep_x = self._prepare_and_bind(600, "session task X")
        self._append(_error_msg_row(601, "API error (attempt 1): EOF", offset_s=10))
        self._append(_planner_row(602, "TASK_X_FINAL", offset_s=15))
        prep_y = self._prepare_and_bind(603, "session task Y")
        self._append(_error_msg_row(604, "API error (attempt 1): EOF", offset_s=20))
        self._append(_planner_row(605, "TASK_Y_FINAL", offset_s=25))

        rc_x = adapters.recheck_agy_error_settlement(bus.load_task(prep_x["task"]), settled_sequence=601)
        rc_y = adapters.recheck_agy_error_settlement(bus.load_task(prep_y["task"]), settled_sequence=604)
        self.assertEqual((rc_x["state"], rc_x["replySequence"], rc_x["replyText"]), ("stop", 602, "TASK_X_FINAL"))
        self.assertEqual((rc_y["state"], rc_y["replySequence"], rc_y["replyText"]), ("stop", 605, "TASK_Y_FINAL"))

    # 8. CHECKPOINT / TOOL_CALL 覆盖与伴生空 ERROR_MESSAGE / 缺失转录防护
    def test_checkpoint_tool_call_companion_empty_error_and_missing_transcript(self) -> None:
        adapter = adapters.AGYTargetAdapter()
        prep = self._prepare_and_bind(700, "checkpoint and companion empty error")
        task = bus.load_task(prep["task"])

        # PLANNER_RESPONSE(ERROR, transient) 后紧跟空 ERROR_MESSAGE（伴生日志）仍应维持瞬时宽限
        self._append(_planner_row(701, "", status="ERROR", error="stream reading error: unexpected EOF", offset_s=10))
        self._append(_error_msg_row(702, "", content="", error_code=None, offset_s=11))
        self.assertEqual(adapter.observe(task).kind, "working")

        # CHECKPOINT 覆盖先前的错误
        self._append({"step_index": 703, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE", "created_at": _iso_offset(20), "content": ""})
        rc_cp = adapters.recheck_agy_error_settlement(task, settled_sequence=702, allow_live_grace=False)
        self.assertTrue(rc_cp["superseded"])
        self.assertEqual(rc_cp["state"], "working")
        self.assertEqual(rc_cp["reason"], "subsequent_activity_resumed")

        # 缺失转录文件 -> unverifiable / transcript_missing
        rc_miss = adapters.recheck_agy_error_settlement(
            {"anchor": 700, "transcript": str(self.root / "nonexistent_transcript.jsonl")},
            settled_sequence=702,
        )
        self.assertEqual((rc_miss["superseded"], rc_miss["state"], rc_miss["reason"], rc_miss["terminalConfirmed"]), (False, "unverifiable", "transcript_missing", False))

    # 9. Barrier 组遇瞬时错误不提前发错误组通知、恢复后仅唯一回传一次
    def test_barrier_group_no_premature_error_wake_on_transient_error(self) -> None:
        gid = "grp-r15-transient-001"
        prep1 = bus.prepare(self.caller_spec, f"agy:{self.sess}", "group member 1", wake_mode="notify", group_id=gid, group_size=2)
        self._append(_user_row(800, prep1["marker"] + "group member 1", offset_s=0))
        mark_fixture_dispatched(prep1, "group member 1")
        bus.confirm(prep1["task"], caller_spec=self.caller_spec, no_launch=True)
        self._append(_planner_row(801, "MEMBER_1_DONE", offset_s=5))
        with mock.patch.object(protocol, "SETTLE", {"stop": 0.05, "error": 0.05, "interrupted": 0.05}):
            bus.watch(prep1["task"])

        prep2 = bus.prepare(self.caller_spec, f"agy:{self.sess}", "group member 2 transient", wake_mode="notify", group_id=gid, group_size=2)
        self._append(_user_row(810, prep2["marker"] + "group member 2 transient", offset_s=10))
        mark_fixture_dispatched(prep2, "group member 2 transient")
        bus.confirm(prep2["task"], caller_spec=self.caller_spec, no_launch=True)

        def feeder() -> None:
            time.sleep(0.04)
            self._append(_error_msg_row(811, "API error (attempt 1): net/http: TLS handshake timeout", offset_s=15))
            time.sleep(0.24)  # > settle 0.06s
            self._append(_planner_row(812, tool_calls=[{"name": "run_command"}], offset_s=19))
            self._append(_generic_row(813, "Command exited with code 0.", offset_s=22))
            self._append(_planner_row(814, "MEMBER_2_RECOVERED_FINAL", offset_s=25))

        wakes: list[str] = []
        with mock.patch.object(protocol, "SETTLE", {"stop": 0.06, "error": 0.06, "interrupted": 0.06}), \
             mock.patch.object(
                 adapters,
                 "wake_caller",
                 side_effect=lambda desc, msg: (
                     wakes.append(msg),
                     {"status": "woken", "deliveryState": "delivered_verified", "receiptVerified": True},
                 )[1],
             ):
            th = threading.Thread(target=feeder, daemon=True)
            th.start()
            bus.watch(prep2["task"])
            th.join(timeout=10)

        self.assertEqual(len(wakes), 1)
        self.assertIn(gid, wakes[0])
        res2 = bus.result_of(prep2["task"], caller_spec=self.caller_spec)
        self.assertEqual((res2["replySequence"], res2["text"]), (814, "MEMBER_2_RECOVERED_FINAL"))

    # 10. 契约 A 最小 binding 调用形态与边界入参防护
    def test_recheck_contract_minimal_binding_and_boundary_guards(self) -> None:
        p = self.root / "minimal_binding.jsonl"
        rows = [
            _user_row(10, "[synapse:aaa] minimal binding test", offset_s=0),
            _error_msg_row(11, "API error (attempt 1): EOF", offset_s=5),
            _planner_row(12, tool_calls=[{"name": "run_command"}], offset_s=9),
            _planner_row(13, "MINIMAL_BINDING_FINAL", offset_s=15),
        ]
        p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

        # 仅传最简 binding={anchor, transcript} + settled_sequence，核验全部契约字段存在且类型正确
        rc = adapters.recheck_agy_error_settlement({"anchor": 10, "transcript": str(p)}, settled_sequence=11, allow_live_grace=False)
        for req_key in ("superseded", "state", "reason", "replyText", "replySequence", "replySha256", "lastSequence", "transientErrorCount", "terminalConfirmed"):
            self.assertIn(req_key, rc)
        self.assertTrue(rc["superseded"])
        self.assertEqual(rc["state"], "stop")
        self.assertEqual(rc["reason"], "verified_final_reply")
        self.assertEqual(rc["replyText"], "MINIMAL_BINDING_FINAL")
        self.assertEqual(rc["replySequence"], 13)
        self.assertEqual(rc["replySha256"], protocol.digest("MINIMAL_BINDING_FINAL"))
        self.assertEqual(rc["lastSequence"], 13)
        self.assertEqual(rc["transientErrorCount"], 1)
        self.assertTrue(rc["terminalConfirmed"])

        # 非法入参 / 截断 / 越界 settled_sequence / 重复锚点均严格返回 unverifiable
        self.assertEqual(adapters.recheck_agy_error_settlement({"anchor": 10, "transcript": str(p)}, settled_sequence=5)["reason"], "invalid_settled_sequence")
        self.assertEqual(adapters.recheck_agy_error_settlement({"anchor": 10, "transcript": str(p)}, settled_sequence=999)["reason"], "settled_sequence_not_found")
        self.assertEqual(adapters.recheck_agy_error_settlement({"anchor": True, "transcript": str(p)})["reason"], "invalid_anchor")
        self.assertEqual(adapters.recheck_agy_error_settlement({"targetAgent": "codex", "binding": {"anchor": 10}})["reason"], "unsupported_target_agent")

        # settled_sequence 越过新 USER_INPUT（anchor=10 -> 11 USER_INPUT -> settled_sequence=12）
        p_cross = self.root / "crossed_settled.jsonl"
        p_cross.write_text(
            "\n".join(json.dumps(r) for r in [
                _user_row(10, "turn 1", offset_s=0),
                _user_row(11, "turn 2", offset_s=5),
                _error_msg_row(12, "API error (attempt 1): EOF", offset_s=6),
                _planner_row(13, "TURN_2_REPLY", offset_s=10),
            ]) + "\n",
            encoding="utf-8",
        )
        rc_cross = adapters.recheck_agy_error_settlement({"anchor": 10, "transcript": str(p_cross)}, settled_sequence=12)
        self.assertEqual((rc_cross["superseded"], rc_cross["state"], rc_cross["reason"], rc_cross["replyText"]), (False, "unverifiable", "crossed_new_user_input", None))

        # 重复锚点行（篡改检测）
        p_dup = self.root / "dup_anchor.jsonl"
        p_dup.write_text(
            "\n".join(json.dumps(r) for r in [
                _user_row(10, "turn 1", offset_s=0),
                _user_row(10, "turn 1 tampered", offset_s=1),
                _planner_row(11, "TAMPERED_REPLY", offset_s=2),
            ]) + "\n",
            encoding="utf-8",
        )
        rc_dup = adapters.recheck_agy_error_settlement({"anchor": 10, "transcript": str(p_dup)}, settled_sequence=10)
        self.assertEqual((rc_dup["superseded"], rc_dup["state"], rc_dup["reason"], rc_dup["replyText"]), (False, "unverifiable", "anchor_duplicate", None))


if __name__ == "__main__":
    unittest.main()
