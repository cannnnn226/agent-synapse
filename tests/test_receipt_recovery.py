"""跨版本回执与组投递。复用隔离宿主夹具，实际走 CLI/MCP、worker、会话读取及文件锁。"""
from __future__ import annotations

import json
import os
import subprocess
import unittest
from pathlib import Path
from unittest import mock

_REAL_POPEN = subprocess.Popen

from synapse import acp_client, adapters, bus, config, receipt
_REAL_NOTIFY = adapters.send_macos_notification
from tests import test_r4_full_bg as fixtures
from tests._dispatch_fixture import mark_fixture_dispatched
from tests.test_e2e_regressions import _add_zcode_msg, _append_jsonl, _run_cli, _run_mcp
from tests.test_synapse import _init_codex_thread


class TestReceiptRecovery(unittest.TestCase):
    def setUp(self):
        self.fx = fixtures.TestR4TerminalBgAndAuthoritativeReceipt()
        self.fx.setUp()
        self.addCleanup(self.fx.tearDown)
        self.log = self.fx._create_agy_session("lead")
        self.commands = []
        self.dismissed = []
        self.reply = "submit_unconfirmed"
        self.suffix = None
        self.flash = False
        self.queue_id = "11111111-1111-4111-8111-111111111111"
        self.thread = "22222222-2222-4222-8222-222222222222"
        self.rollout = _init_codex_thread(self.fx.codex_home, self.thread)
        for patch in (
            mock.patch.dict(os.environ, SYNAPSE_RECEIPT_TIMEOUT="0"),
            mock.patch.object(adapters, "_run", side_effect=self._execute),
            mock.patch.object(adapters, "send_macos_notification", return_value=True),
            mock.patch.object(acp_client, "execute_protocol_prompt", return_value=acp_client.ProtocolRunResult(
                ok=True, transport="cli", text="ok", session_id="target",
            )),
            mock.patch.object(subprocess, "Popen"),
            mock.patch.object(adapters.shutil, "which", return_value=str(self.fx.fake_gui)),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def _append(self, text: str, log: Path = None):
        path = log or self.log
        step = 1 + max((r["step_index"] for r in adapters.AGYTargetAdapter._read_rows(path)), default=0)
        _append_jsonl(path, {
            "step_index": step, "type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE",
            "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>",
        })
        return step

    def _execute(self, command, **_):
        if len(command) > 1 and command[1] == "dismiss-notify":
            self.dismissed.append(command)
            return subprocess.CompletedProcess(command, 0, json.dumps({"ok": True}), "")
        self.commands.append(command)
        if command[1] in ("app-server", "wait-idle"):
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[1] == "queue":
            return subprocess.CompletedProcess(command, 0, f"Queued message {self.queue_id} for thread {self.thread}\n", "")
        self.assertEqual(command[1], "bg-send")
        if self.flash and "--allow-flash" not in command:
            detail = "preflight_react_requires_active_window"
        else:
            detail = self.reply
            if self.suffix is not None:
                self._append(command[command.index("--text") + 1] + self.suffix)
        ok = detail == "ax_press_zero_focus_verified"
        return subprocess.CompletedProcess(command, 0 if ok else 1, json.dumps({"ok": ok, "detail": detail}), "")

    def _start(self, gid, strict=False, mcp=False, queue=False):
        args = {"from": "codex:" + self.thread if queue else "agy:lead", "to": "opencode",
                "prompt": "job", "wakeMode": "cli" if queue else "app", "callerWindow": "Origin",
                "noFlash": strict, "group": gid, "groupSize": 2, "background": True}
        if mcp:
            return _run_mcp("synapse_run", args)["data"]
        return _run_cli([
            "run", "--from", args["from"], "--to", args["to"], "--prompt", args["prompt"],
            "--wake-mode", args["wakeMode"], "--caller-window", "Origin", "--background",
            "--group", gid, "--group-size", "2", *(["--no-flash"] if strict else []),
        ])["data"]

    def _pair(self, gid, strict=True, queue=False):
        head = self._start(gid, strict, queue=queue)["task"]
        last = self._start(gid, mcp=True, queue=queue)["task"]
        bus.run_protocol_worker(head)
        self.assertEqual(bus.load_task(head)["status"], "barrier_waiting")
        return head, last

    def _retry(self, key, mcp=False):
        if mcp:
            result = _run_mcp("synapse_wake_retry", {"task": key})
            self.assertFalse(result["isError"], result)
        else:
            result = _run_cli(["wake-retry", key])
            self.assertEqual(result["code"], 0, result)
        return result["data"]

    def _view(self, gid):
        group = _run_mcp("synapse_status", {"group": gid})["data"]
        self.assertEqual(group, _run_cli(["group-status", gid])["data"])
        self.assertEqual(group, json.loads((bus.group_folder(gid) / "group.json").read_text()))
        return group

    def test_group_provenance_before_send_and_before_claim(self):
        for phase in ("finish", "retry"):
            for fault in ("member", "group", "mixed", "split", "no_origin", "corrupt", "wrong_size"):
                gid = phase + "_" + fault
                with self.subTest(gid=gid):
                    head, last = self._pair(gid)
                    if phase == "retry":
                        first = bus.run_protocol_worker(last)
                        self._append(first["lastWakeMessage"])
                    self.commands.clear()
                    path = bus.group_folder(gid) / "group.json"
                    group = json.loads(path.read_text())
                    group.pop("wakeTask", None)
                    group.pop("noFlash", None)
                    group["tasks"][head].pop("noFlash", None)
                    if fault == "member":
                        (bus.task_folder(head) / "task.json").rename(bus.task_folder(head) / "hidden")
                    elif fault == "mixed":
                        bus.save_task(bus.load_task(head), "barrier_waiting", callerSession="other")
                    elif fault == "split":
                        group["callerSession"] = "other"
                    elif fault == "no_origin":
                        for field in ("caller", "callerAgent", "callerSession"):
                            group.pop(field)
                    elif fault == "wrong_size":
                        group["groupSize"] = 3
                    if fault == "group":
                        path.rename(path.with_suffix(".hidden"))
                    else:
                        path.write_text("{" if fault == "corrupt" else json.dumps(group))
                    with mock.patch.object(adapters, "wake_caller") as wake:
                        result = self._retry(last, True) if phase == "retry" else bus.run_protocol_worker(last)
                        wake.assert_not_called()
                    self.assertFalse(result["receiptVerified"])
                    self.assertFalse(result["autoResendAllowed"])
                    self.assertFalse((self.fx.synapse_home / "receipt_claims.json").exists())
                    self.assertEqual(self.commands, [])

    def test_group_capacity_and_inconsistent_declared_size(self):
        self._start("capacity")
        with self.assertRaisesRegex(ValueError, "group_size_mismatch"):
            bus.prepare("agy:lead", "zcode:zc-r4", "job", group_id="capacity", group_size=3)
        self._start("capacity", strict=True)
        for mcp in (True, False):
            self.assertEqual(self._start("capacity", mcp=mcp)["error"], "group_full")
        with self.assertRaisesRegex(ValueError, "group_full"):
            bus.prepare("agy:lead", "zcode:zc-r4", "job", group_id="capacity", group_size=2)
        self.assertEqual(len(self._view("capacity")["tasks"]), 2)
        self.assertEqual(len(list(bus.dispatches_root().iterdir())), 2)

    def test_safe_preflight_only_and_sticky_group_policy(self):
        for reason in ("draft_not_empty", "draft_has_attachments", "session_not_matched", "draft_check_unreadable",
                       "react_requires_active_window"):
            with self.subTest(reason=reason):
                self.commands.clear()
                head, last = self._pair(reason)
                group = self._view(reason)
                for field in ("noFlash", "callerAgent", "callerSession"):
                    group.pop(field)
                for entry in group["tasks"].values():
                    entry.pop("noFlash")
                (bus.group_folder(reason) / "group.json").write_text(json.dumps(group))
                self.reply, self.suffix = "preflight_" + reason, None
                with mock.patch.object(acp_client, "execute_protocol_prompt", return_value=acp_client.ProtocolRunResult(
                    ok=False, transport="cli", text="", error="failed", returncode=11,
                )):
                    blocked = bus.run_protocol_worker(last)
                self.assertTrue(blocked["autoResendAllowed"])
                self.reply, self.suffix = "submit_unconfirmed_skylight_cleared", ""
                recovered = self._retry(last, True)
                self.assertTrue(recovered["receiptVerified"])
                self.assertEqual(recovered["status"], "error")
                self.assertEqual((recovered["executionIssue"], recovered["returncode"]), ("failed", 11))
                self.assertEqual(bus.load_task(head)["status"], "done")
                self.assertTrue(self._view(reason)["wakeDelivered"])
                self.assertEqual(len(self.commands), 2)
                self.assertTrue(all("--no-flash" in c and "--allow-flash" not in c for c in self.commands))

    def test_uncertain_legacy_or_post_write_never_resends(self):
        for detail in ("session_not_matched", "draft_has_attachments", "draft_not_empty", "draft_check_unreadable",
                       "react_requires_active_window", "write_unverified_attachments_changed",
                       "write_unverified_session_changed", "write_unverified_empty", "submit_unconfirmed", "future_error"):
            expected_ds = "unsubmitted_residue" if detail.startswith("write_unverified_") else "submitted_unconfirmed"
            with self.subTest(detail=detail):
                self.commands.clear()
                self.reply = detail
                head, last = self._pair(detail, strict=False)
                task = bus.run_protocol_worker(last)
                self.assertEqual(task["deliveryState"], expected_ds)
                self.assertFalse(task["autoResendAllowed"])
                self.assertIn("receiptBaseline", task)
                self.assertFalse(self._retry(last)["receiptVerified"])
                self.assertFalse(self._view(detail)["wakeDelivered"])
                self.assertEqual(bus.load_task(head)["status"], "barrier_waiting")
                self._append(task["lastWakeMessage"])
                for mcp in (True, False):
                    recovered = self._retry(last, mcp)
                    # R10-EXTRA/R15fix：裸 submit_unconfirmed、写中止残文与未证实错误均无明确通道清空证据，绝不认领外部同文且绝不重发
                    self.assertFalse(recovered["receiptVerified"])
                    self.assertEqual(recovered["deliveryState"], expected_ds)
                    self.assertEqual(recovered["receiptDetail"], "unproven_submit_cannot_claim_external_match")
                self.assertEqual(len(self.commands), 1)
                self.assertFalse(self._view(detail)["wakeDelivered"])

    def test_legacy_no_watermark_cannot_invent_receipt_or_retry(self):
        for reason in ("session_not_matched", "draft_has_attachments", "react_requires_active_window", ""):
            with self.subTest(reason=reason):
                gid = "old_" + reason
                head, last = self._pair(gid)
                task = bus.run_protocol_worker(last)
                self._append(task["lastWakeMessage"])
                task.pop("receiptBaseline")
                bus.save_task(task, "deferred_window_mismatch", deliveryState="deferred",
                              detail=reason, receiptDetail=reason, autoResendAllowed=True)
                self.commands.clear()
                result = self._retry(last, True)
                self.assertFalse(result["receiptVerified"])
                self.assertEqual(result["deliveryState"], "submitted_unconfirmed")
                self.assertFalse(result["autoResendAllowed"])
                self.assertEqual(self.commands, [])
                self.assertEqual(bus.load_task(head)["status"], "barrier_waiting")

    def test_native_actions_and_immediate_recovery_detect_late_duplicate(self):
        # 裸 submit_unconfirmed 与 rpc_response_lost 无带通道清空证明 -> 绝不误签
        for bare in ("submit_unconfirmed", "rpc_response_lost"):
            gid = f"bare_{bare}"
            with self.subTest(gid=gid):
                self.commands.clear()
                self.reply, self.suffix, self.flash = bare, "", False
                _, last = self._pair(gid, strict=True)
                task = bus.run_protocol_worker(last)
                self.assertFalse(task["receiptVerified"])
                self.assertFalse(self._view(gid)["wakeDelivered"])
                self.assertEqual(self._retry(last, True)["receiptDetail"], "unproven_submit_cannot_claim_external_match")

        for signal in ("submit_unconfirmed_ax_press_cleared",
                       "submit_unconfirmed_pid_cleared", "submit_unconfirmed_skylight_cleared",
                       "submit_unconfirmed_flash_cleared"):
            for strict in (True, False):
                gid = f"{signal}_s{int(strict)}"
                with self.subTest(gid=gid):
                    self.commands.clear()
                    self.reply, self.suffix, self.flash = signal, "", False
                    _, last = self._pair(gid, strict=strict)
                    task = bus.run_protocol_worker(last)
                    self.assertTrue(task["receiptVerified"])
                    self.assertTrue(self._view(gid)["wakeDelivered"])
                    self.assertIn("receiptBaseline", task)
                    self._append(task["lastWakeMessage"])
                    for mcp in (True, False):
                        self.assertEqual(self._retry(last, mcp)["receiptDetail"], "late_duplicate_detected")
                    group = self._view(gid)
                    self.assertFalse(group["wakeDelivered"])
                    self.assertFalse(group["woken"])
                    self.assertEqual(group["receiptDetail"], "late_duplicate_detected")
                    self.assertEqual([c[1] for c in self.commands], ["bg-send"])
                    self.assertFalse(any("--allow-flash" in c for c in self.commands))

        # 未带 --no-flash 遇到 preflight_react_requires_active_window 也必须写前安全退避，绝不二次 --allow-flash 或 wait-idle
        self.commands.clear()
        self.reply, self.suffix, self.flash = "submit_unconfirmed", "", True
        head, last = self._pair("react_no_second_flash", strict=False)
        deferred = bus.run_protocol_worker(last)
        self.assertEqual(deferred["deliveryState"], "deferred")
        self.assertEqual(deferred["receiptDetail"], "preflight_react_requires_active_window")
        self.assertFalse(deferred["receiptVerified"])
        self.assertEqual([c[1] for c in self.commands], ["bg-send"])
        self.assertFalse(any("--allow-flash" in c for c in self.commands))
        self.assertEqual(bus.load_task(head)["status"], "barrier_waiting")

    def test_wrong_body_action_success_does_not_release_siblings(self):
        for idx, suffix in enumerate((" ", "\t", "\n", "EXTRA")):
            gid = f"wrong{idx}"
            with self.subTest(suffix=suffix):
                self.commands.clear()
                self.reply, self.suffix = "ax_press_zero_focus_verified", suffix
                head, last = self._pair(gid)
                task = bus.run_protocol_worker(last)
                self.assertFalse(task["receiptVerified"])
                self.assertFalse(self._retry(last, True)["receiptVerified"])
                group = self._view(gid)
                self.assertFalse(group["wakeDelivered"])
                self.assertFalse(group["woken"])
                self.assertEqual(group["deliveryStatus"], "submitted_unconfirmed")
                self.assertEqual(bus.load_task(head)["status"], "barrier_waiting")
                self.assertEqual(len(self.commands), 1)

    def test_queued_group_and_read_only_one_way_receipts(self):
        head, last = self._pair("queue", queue=True)
        queued = bus.run_protocol_worker(last)
        self.assertEqual(self._view("queue")["deliveryState"], "queued")
        self.assertFalse(self._view("queue")["wakeDelivered"])
        self.assertEqual(bus.load_task(head)["status"], "barrier_waiting")
        self._append_codex(queued["lastWakeMessage"])
        self.assertTrue(self._retry(last)["receiptVerified"])
        self.assertTrue(self._view("queue")["wakeDelivered"])
        self.assertEqual(bus.load_task(head)["status"], "done")
        self.queue_id = "44444444-4444-4444-8444-444444444444"
        args = ["send", "--to", "codex:" + self.thread, "--mode", "cli", "--text"]
        direct = _run_cli(args + ["queue test"])["data"]
        self._append_codex("queue test")
        for key in (self.queue_id, direct["receiptId"]):
            self.assertTrue(self._retry(key, True)["receiptVerified"])
        _run_cli(args + ["other"])
        self.assertEqual(_run_cli(["wake-retry", self.queue_id])["data"]["error"], "ambiguous_queue_id")
        self.assertEqual(sum(c[1] == "queue" for c in self.commands), 3)

    def _append_codex(self, text):
        _append_jsonl(self.rollout, {"type": "response_item", "payload": {
            "role": "user", "type": "message", "content": [{"type": "input_text", "text": text}],
        }})

    def test_receipt_preserves_whitespace_all_adapters(self):
        claude = self.fx._create_claude_session("lead")
        for idx, (agent, session, append) in enumerate((
            ("agy", "lead", self._append),
            ("codex", self.thread, self._append_codex),
            ("claude", "lead", lambda text: _append_jsonl(claude, {
                "type": "user", "sessionId": "lead", "message": {"role": "user", "content": text},
            })),
            ("zcode", "zc-r4", lambda text: _add_zcode_msg(self.fx.zcode_db, "zc-r4", len(text), "user", text)),
        )):
            with self.subTest(agent=agent):
                baseline = receipt.capture_session_baseline(agent, session, adapters)
                text = f"body{idx}"
                append(text + "\t")
                append(" " + text + " ")
                self.assertFalse(receipt.verify_session_receipt(
                    agent, session, baseline, text, adapters, timeout=0,
                )["receiptVerified"])
                append(text)
                self.assertTrue(receipt.verify_session_receipt(
                    agent, session, baseline, text, adapters, timeout=0,
                )["receiptVerified"])

    def test_path_inode_and_legacy_hardlink_cannot_double_claim(self):
        (self.fx.agy_brain / "new-log").mkdir()
        base = receipt.capture_session_baseline("agy", "new-log", adapters)
        self.assertTrue(base["storeId"].startswith("agy:path:"))
        log = self.fx._create_agy_session("new-log")
        self._append("after creation", log)
        now = dict(base, storeId=receipt.canonical_store_identity("agy", "new-log", base))
        self.assertTrue(receipt.verify_session_receipt(
            "agy", "new-log", now, "after creation", adapters, claim_id="other", timeout=0,
        )["receiptVerified"])
        self.assertFalse(receipt.verify_session_receipt(
            "agy", "new-log", base, "after creation", adapters, claim_id="old", timeout=0,
        )["receiptVerified"])
        alias = adapters.AGYTargetAdapter()._transcript_path("alias")
        alias.parent.mkdir(parents=True)
        os.link(self.log, alias)
        before = receipt.capture_session_baseline("agy", "lead", adapters)
        anchor = self._append("owned")
        claims = self.fx.synapse_home / "receipt_claims.json"
        for key in ("agy:alias", "agy:sess:alias", f"agy:path:{alias}"):
            with self.subTest(key=key):
                claims.write_text(json.dumps({f"{key}:{anchor}": "old"}))
                self.assertFalse(receipt.verify_session_receipt(
                    "agy", "lead", before, "owned", adapters, claim_id="new", timeout=0,
                )["receiptVerified"])
                self.assertEqual(list(json.loads(claims.read_text()).values()), ["old"])
        receipt.register_inflight("old-pending", "agy", "alias", "pending")
        self._append("pending")
        self.assertEqual(receipt.verify_session_receipt(
            "agy", "lead", before, "pending", adapters, claim_id="new", timeout=0,
        )["receiptDetail"], "ambiguous_concurrent_or_serial_receipt")

    def test_terminal_uncertain_reply_never_attempts_a_second_write(self):
        # 旧驱动可能遗漏 safetyBlock，结果不明仍不能当作枚举失败后再次发送。
        from synapse import terminal_bg

        log = self.fx._create_claude_session("lead")
        for idx, gate in enumerate((True, False, None)):
            with self.subTest(safetyBlock=gate):
                with mock.patch.object(terminal_bg, "background_send_terminal", return_value={
                    "ok": False, "detail": "submit_unconfirmed", "safetyBlock": gate,
                }) as send:
                    args = {"from": "claude:lead", "to": "opencode", "prompt": "job", "background": True,
                            "wakeMode": "tui", "callerApp": "WezTerm", "callerPane": str(idx), "noFlash": True}
                    key = _run_mcp("synapse_run", args)["data"]["task"]
                    result = bus.run_protocol_worker(key)
                    self.assertEqual(result["deliveryState"], "submitted_unconfirmed")
                    self.assertFalse(self._retry(key)["autoResendAllowed"])
                    _append_jsonl(log, {
                        "type": "user", "sessionId": "lead",
                        "message": {"role": "user", "content": result["lastWakeMessage"]},
                    })
                    self.assertEqual(self._retry(key, True)["receiptAnchor"], idx + 2)
                    self.assertEqual(send.call_count, 1)

    def test_replaced_log_or_corrupt_ledger_cannot_yield_new_owner(self):
        base = receipt.capture_session_baseline("agy", "lead", adapters)
        self.log.rename(self.log.with_suffix(".previous"))
        self.log = self.fx._create_agy_session("lead")
        self._append("not ours")
        self.assertFalse(receipt.verify_session_receipt(
            "agy", "lead", base, "not ours", adapters, timeout=0,
        )["receiptVerified"])
        next_base = receipt.capture_session_baseline("agy", "lead", adapters)
        self._append("blocked by broken ledger")
        claims = receipt._ledger_dir() / "receipt_claims.json"
        claims.write_text("{")
        self.assertFalse(receipt.verify_session_receipt(
            "agy", "lead", next_base, "blocked by broken ledger", adapters, timeout=0,
        )["receiptVerified"])
        self.assertEqual(claims.read_text(), "{")

    def test_r8_delivery_breakpoints_persisted_unsent_send_interrupted_queued_and_late_receipt(self):
        """R8：已持久化未发出（并发幂等补发 1 次）、发送中断（未知禁盲发 + 迟到实收收敛）、排队未消费与回执丢失恢复。"""
        import threading

        # 1) 已持久化结果但尚未发出（deliveryPhase=pending_send，无发送痕迹）-> 4 路并发恢复只安全补发 1 次
        p_unsent = bus.prepare("agy:lead", "zcode:zc-r4", "unsent job", wake_mode="app", caller_window="Origin")
        t_unsent = p_unsent["task"]
        _add_zcode_msg(self.fx.zcode_db, "zc-r4", 101, "user", p_unsent["marker"] + "unsent job")
        mark_fixture_dispatched(p_unsent, "unsent job")
        bus.confirm(t_unsent, no_launch=True)
        _add_zcode_msg(self.fx.zcode_db, "zc-r4", 102, "assistant", "UNSENT_RESULT_OK", finish="stop", parent_id="msg_101")
        with bus.locked(bus.task_folder(t_unsent)):
            rec = bus.load_task(t_unsent)
            bus.save_task(rec, "working", event="stop", replySequence=102, executionCompletedAt=1798632000, deliveryPhase="pending_send")

        self.commands.clear()
        self.reply, self.suffix = "ax_press_zero_focus_verified", ""
        threads = [threading.Thread(target=bus.recover_tasks, kwargs={"source": f"conc-{i}"}) for i in range(4)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=10)
        st_u = bus.status_of(t_unsent)
        self.assertEqual(len(self.commands), 1)
        self.assertTrue(st_u["receiptVerified"])
        self.assertEqual(st_u["deliveryState"], "delivered_verified")
        self.assertEqual(bus.result_of(t_unsent)["text"], "UNSENT_RESULT_OK")

        # 2) 发送中断（status=sending，已尝试发送且有基线）：未见实收绝不盲发，迟到实收自动只读收敛
        p_send = bus.prepare("agy:lead", "zcode:zc-r4", "send crash", wake_mode="app", caller_window="Origin")
        t_send = p_send["task"]
        _add_zcode_msg(self.fx.zcode_db, "zc-r4", 111, "user", p_send["marker"] + "send crash")
        mark_fixture_dispatched(p_send, "send crash")
        bus.confirm(t_send, no_launch=True)
        _add_zcode_msg(self.fx.zcode_db, "zc-r4", 112, "assistant", "SEND_CRASH_RES", finish="stop", parent_id="msg_111")
        base_send = receipt.capture_session_baseline("agy", "lead", adapters)
        with bus.locked(bus.task_folder(t_send)):
            rec = bus.load_task(t_send)
            rec.update(event="stop", replySequence=112)
            msg_send = bus._render_single_notice(rec)
            bus.save_task(
                rec, "sending", lastWakeMessage=msg_send, receiptBaseline=base_send,
                deliveryPhase="send_attempted", sendAttemptedAt=1798632001,
            )
        self.commands.clear()
        bus.recover_tasks(source="after_send_crash")
        st_s1 = bus.status_of(t_send)
        self.assertEqual(self.commands, [])
        self.assertEqual(st_s1["status"], "unknown")
        self.assertEqual(st_s1["deliveryState"], "submitted_unconfirmed")
        self.assertFalse(st_s1["autoResendAllowed"])
        self.assertEqual(st_s1["recovery"]["state"], "manual_required")
        self.assertEqual(st_s1["recovery"]["reason"], "send_interrupted_unconfirmed")

        # 原通知迟到落盘 -> 再次恢复纯只读收敛为 delivered_verified，零补发
        self._append(msg_send)
        self.assertEqual(bus.status_of(t_send)["recovery"]["state"], "recheck_ready")
        bus.recover_tasks(source="late_arrival")
        st_s2 = bus.status_of(t_send)
        self.assertEqual(self.commands, [])
        self.assertTrue(st_s2["receiptVerified"])
        self.assertEqual(st_s2["status"], "woken")
        self.assertEqual(st_s2["deliveryState"], "delivered_verified")
        self.assertEqual(bus.result_of(t_send)["text"], "SEND_CRASH_RES")

        # 3) 排队未消费（Codex queue）-> 未消费时不重发，消费后只读收敛并收口 Barrier 兄弟
        head_q, last_q = self._pair("r8_queue_rec", queue=True)
        q_res = bus.run_protocol_worker(last_q)
        self.commands.clear()
        self.assertEqual(bus.status_of(last_q)["recovery"]["state"], "awaiting_receipt")
        bus.recover_tasks(source="queue_still_pending")
        self.assertEqual(self.commands, [])
        self.assertEqual(bus.status_of(last_q)["status"], "queued")
        self.assertEqual(bus.status_of(head_q)["status"], "barrier_waiting")
        self._append_codex(q_res["lastWakeMessage"])
        bus.recover_tasks(source="queue_consumed")
        self.assertEqual(self.commands, [])
        self.assertTrue(bus.status_of(last_q)["receiptVerified"])
        self.assertTrue(self._view("r8_queue_rec")["wakeDelivered"])
        self.assertEqual(bus.status_of(head_q)["status"], "done")
        self.assertEqual(bus.result_of(head_q)["text"], "ok")

        # 4) 带通道已清空证明（submit_unconfirmed_skylight_cleared）迟到实收 -> 零补发且自动收敛；
        #    无提交证明（rpc_response_lost）-> 绝不认领外部同文
        self.commands.clear()
        self.reply, self.suffix = "submit_unconfirmed_skylight_cleared", None
        head_l, last_l = self._pair("r8_lost_rec", strict=True)
        lost_res = bus.run_protocol_worker(last_l)
        self.assertEqual(lost_res["deliveryState"], "submitted_unconfirmed")
        self.assertFalse(lost_res["autoResendAllowed"])
        self.commands.clear()
        bus.recover_tasks(source="lost_before_arrival")
        self.assertEqual(self.commands, [])
        self.assertFalse(bus.status_of(last_l)["receiptVerified"])
        self._append(lost_res["lastWakeMessage"])
        bus.recover_tasks(source="lost_after_arrival")
        self.assertEqual(self.commands, [])
        self.assertTrue(bus.status_of(last_l)["receiptVerified"])
        self.assertTrue(self._view("r8_lost_rec")["wakeDelivered"])
        self.assertEqual(bus.status_of(head_l)["status"], "done")

        self.commands.clear()
        self.reply, self.suffix = "rpc_response_lost", None
        head_unp, last_unp = self._pair("r8_unproven_rpc_lost", strict=True)
        unp_res = bus.run_protocol_worker(last_unp)
        self.commands.clear()
        self._append(unp_res["lastWakeMessage"])
        bus.recover_tasks(source="unproven_rpc_after_external")
        self.assertEqual(self.commands, [])
        self.assertFalse(bus.status_of(last_unp)["receiptVerified"])
        self.assertFalse(self._view("r8_unproven_rpc_lost")["wakeDelivered"])
        self.assertEqual(bus.status_of(head_unp)["status"], "barrier_waiting")

    def test_r8_protocol_worker_lost_no_replay_and_mixed_barrier_group_recovery(self):
        """R8：真实协议子进程 SIGKILL 严禁重放 prompt；已持久化结果安全收敛；混合 Barrier 组保留 noFlash/原归属/执行错误且至多唤醒一次。"""
        import signal
        import sys
        import time

        # 1) 真实后台协议子进程运行慢脚本 -> SIGKILL -> 恢复绝不重放 prompt
        exec_log = self.fx.root / "proto_exec_count.log"
        slow_acp = self.fx.root / "slow_acp.py"
        slow_acp.write_text(
            f"""#!/usr/bin/env python3
import json, sys, time
from pathlib import Path
with Path({str(exec_log)!r}).open("a", encoding="utf-8") as fh:
    fh.write("EXEC\\n")
    fh.flush()
for line in sys.stdin:
    msg = json.loads(line)
    m = msg.get("method")
    mid = msg.get("id")
    if m == "initialize":
        print(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{"protocolVersion": 1}}}}), flush=True)
    elif m == "session/new":
        print(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{"sessionId": "s-slow"}}}}), flush=True)
    elif m == "session/prompt":
        time.sleep(30)
""",
            encoding="utf-8",
        )
        p_lost = bus.run_protocol_dispatch(
            "opencode", "side-effect prompt must never replay",
            caller_spec="agy:lead", transport="acp", acp_cmd=[sys.executable, str(slow_acp)],
            wake_mode="app", caller_window="Origin", background=True,
        )
        t_lost = p_lost["task"]
        # 启动真实 _run_protocol 子进程（绕过 setUp 对 Popen 的隔离补丁）
        repo_root = Path(__file__).resolve().parent.parent
        p_env = os.environ.copy()
        p_env["PYTHONPATH"] = str(repo_root)
        proto_proc = _REAL_POPEN(
            [sys.executable, "-B", "-m", "synapse.cli", "_run_protocol", t_lost],
            env=p_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline:
                if exec_log.is_file() and bus.worker_lock_active(bus.task_folder(t_lost)):
                    break
                time.sleep(0.03)
            self.assertTrue(exec_log.is_file())
            self.assertTrue(bus.worker_lock_active(bus.task_folder(t_lost)))
            proto_proc.send_signal(signal.SIGKILL)
            proto_proc.wait(timeout=3)
        finally:
            if proto_proc.poll() is None:
                proto_proc.kill()
                proto_proc.wait(timeout=3)

        self.assertFalse(bus.worker_lock_active(bus.task_folder(t_lost)))
        bus.recover_tasks(source="after_proto_kill_1")
        bus.recover_tasks(source="after_proto_kill_2")
        # 严格断言：只执行过 1 次（绝不重放 prompt），保留证据并明确提示
        self.assertEqual(len(exec_log.read_text(encoding="utf-8").splitlines()), 1)
        st_lost = bus.status_of(t_lost)
        self.assertEqual(st_lost["status"], "unknown")
        self.assertEqual(st_lost["executionIssue"], "protocol_worker_lost")
        self.assertEqual(st_lost["recovery"]["state"], "manual_required")
        self.assertEqual(st_lost["recovery"]["reason"], "protocol_worker_lost")
        self.assertFalse(st_lost["autoResendAllowed"])
        with self.assertRaisesRegex(ValueError, "no_confirmed_receipt"):
            bus.result_of(t_lost)

        # 2) 协议任务结果已写盘 result.txt + resultSha256 但崩溃在发通知前 -> 零重放、安全送达 1 次且 result 可读
        p_persisted = self._start("r8_proto_persisted_unused", strict=True) if False else bus.run_protocol_dispatch(
            "opencode", "already persisted", caller_spec="agy:lead", wake_mode="app", caller_window="Origin", background=True,
        )
        t_per = p_persisted["task"]
        tdir_per = bus.task_folder(t_per)
        (tdir_per / "result.txt").write_text("PROTO_PERSISTED_BEFORE_CRASH", encoding="utf-8")
        with bus.locked(tdir_per):
            rec_per = bus.load_task(t_per)
            bus.save_task(
                rec_per, "working", event="stop", replySequence=1, transport="acp",
                binding={"anchor": 0, "transport": "acp"},
                resultSha256=bus.protocol.digest("PROTO_PERSISTED_BEFORE_CRASH"),
                executionCompletedAt=1798632010, deliveryPhase="pending_send",
            )
        self.commands.clear()
        self.reply, self.suffix = "ax_press_zero_focus_verified", ""
        bus.recover_tasks(source="proto_persisted")
        self.assertEqual(len(self.commands), 1)
        self.assertTrue(bus.status_of(t_per)["receiptVerified"])
        self.assertEqual(bus.result_of(t_per)["text"], "PROTO_PERSISTED_BEFORE_CRASH")

        # 3) 混合 Barrier 组：Watch 成员（noFlash=True 已完成）+ 协议成员（worker 失联）
        gid_mix = "r8_mixed_grp"
        w_prep = bus.prepare(
            "agy:lead", "zcode:zc-r4", "watch member", wake_mode="app", caller_window="Origin",
            no_flash=True, group_id=gid_mix, group_size=2,
        )
        t_watch_m = w_prep["task"]
        _add_zcode_msg(self.fx.zcode_db, "zc-r4", 201, "user", w_prep["marker"] + "watch member")
        mark_fixture_dispatched(w_prep, "watch member")
        bus.confirm(t_watch_m, no_launch=True)
        _add_zcode_msg(self.fx.zcode_db, "zc-r4", 202, "assistant", "WATCH_MEMBER_DONE", finish="stop", parent_id="msg_201")
        p_mix = bus.run_protocol_dispatch(
            "opencode", "proto member lost", caller_spec="agy:lead",
            wake_mode="app", caller_window="Origin", no_flash=False,
            group_id=gid_mix, group_size=2, background=True,
        )
        t_proto_m = p_mix["task"]
        with bus.locked(bus.task_folder(t_proto_m)):
            bus.save_task(bus.load_task(t_proto_m), "working", pid=os.getpid())
        bus.watch(t_watch_m, settle_map={"stop": 0.01, "error": 0.01, "interrupted": 0.01})
        self.assertEqual(bus.status_of(t_watch_m)["status"], "barrier_waiting")

        self.commands.clear()
        self.reply, self.suffix = "ax_press_zero_focus_verified", ""
        bus.recover_tasks(source="mixed_group_recover")
        bus.recover_tasks(source="mixed_group_recover_repeat")
        self.assertEqual(len(self.commands), 1)
        self.assertIn("--no-flash", self.commands[0])
        self.assertNotIn("--allow-flash", self.commands[0])
        g_mix = self._view(gid_mix)
        self.assertTrue(g_mix["wakeDelivered"])
        self.assertTrue(g_mix["noFlash"])
        self.assertEqual(g_mix["tasks"][t_proto_m]["status"], "error")
        self.assertEqual(g_mix["tasks"][t_proto_m]["executionIssue"], "protocol_worker_lost")
        self.assertEqual(bus.status_of(t_watch_m)["status"], "done")
        self.assertEqual(bus.result_of(t_watch_m)["text"], "WATCH_MEMBER_DONE")
        with self.assertRaisesRegex(ValueError, "no_confirmed_receipt"):
            bus.result_of(t_proto_m)

        # 4) 组级断点：已 woken 但兄弟卡 barrier_waiting -> 零新通知收口；全员终结但无 wakeTask -> 补发唯一一次
        gid_sib = "r8_sib_finalize"
        h_s, l_s = self._pair(gid_sib, strict=True)
        self.commands.clear()
        self.reply, self.suffix = "ax_press_zero_focus_verified", ""
        bus.run_protocol_worker(l_s)
        self.assertEqual(bus.status_of(h_s)["status"], "done")
        # 模拟在 finalize 兄弟前崩溃（把兄弟退回 barrier_waiting）
        with bus.locked(bus.task_folder(h_s)):
            bus.save_task(bus.load_task(h_s), "barrier_waiting")
        self.commands.clear()
        bus.recover_tasks(source="finalize_sibling_only")
        self.assertEqual(self.commands, [])
        self.assertEqual(bus.status_of(h_s)["status"], "done")

        gid_unwoken = "r8_group_unsent"
        h_u, l_u = self._pair(gid_unwoken, strict=True)
        with bus.locked(bus.task_folder(l_u)):
            rec_lu = bus.load_task(l_u)
            (bus.task_folder(l_u) / "result.txt").write_text("LU_OK", encoding="utf-8")
            bus.save_task(
                rec_lu, "barrier_waiting", event="stop", replySequence=1, transport="cli",
                targetSession="acp",
                binding={"anchor": 0, "transport": "cli"},
                resultSha256=bus.protocol.digest("LU_OK"),
            )
        gpath = bus.group_folder(gid_unwoken) / "group.json"
        gobj = json.loads(gpath.read_text(encoding="utf-8"))
        gobj["tasks"][l_u].update(target="opencode:acp", status="done", event="stop")
        gpath.write_text(json.dumps(gobj, indent=2), encoding="utf-8")
        self.commands.clear()
        bus.recover_tasks(source="group_unsent_1")
        bus.recover_tasks(source="group_unsent_2")
        self.assertEqual(len(self.commands), 1)
        self.assertTrue(self._view(gid_unwoken)["wakeDelivered"])
        self.assertEqual(bus.status_of(h_u)["status"], "done")

    def test_r9_diagnostic_never_blocks_worker_start_and_dispatch_kill_before_lock(self):
        """R9：只读诊断不撞飞 worker 启动、后台协议派单立落 starting 及启动窗口/锁前 SIGKILL 保护、pending_send 重入零重跑。"""
        import signal
        import sys
        import threading
        import time

        # 1) diagnostic_blocks_start：预先存在空 worker.lock 且多路只读诊断高频并发，不撞飞真实协议 worker 启动
        exec_log = self.fx.root / "r9_diag_exec.log"
        acp_script = self.fx.root / "r9_diag_acp.py"
        acp_script.write_text(
            f"""#!/usr/bin/env python3
import json, sys
from pathlib import Path
with Path({str(exec_log)!r}).open("a", encoding="utf-8") as fh:
    fh.write("PROMPT\\n")
    fh.flush()
for line in sys.stdin:
    msg = json.loads(line)
    m, mid = msg.get("method"), msg.get("id")
    if m == "initialize":
        print(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{"protocolVersion": 1}}}}), flush=True)
    elif m == "session/new":
        print(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{"sessionId": "s-diag"}}}}), flush=True)
    elif m == "session/prompt":
        print(json.dumps({{"jsonrpc": "2.0", "method": "session/update", "params": {{"update": {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": "DIAG_SAFE_OK"}}}}}}}}), flush=True)
        print(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{"stopReason": "end_turn"}}}}), flush=True)
""",
            encoding="utf-8",
        )
        dispatched = bus.run_protocol_dispatch(
            "opencode", "diag race", caller_spec="agy:lead", transport="acp",
            acp_cmd=[sys.executable, str(acp_script)], cwd=str(self.fx.root),
            wake_mode="notify", background=True,
        )
        t_diag = dispatched["task"]
        # 磁盘立落 starting，绝不残留 prepared
        self.assertEqual(dispatched["status"], "starting")
        self.assertEqual(bus.load_task(t_diag)["status"], "starting")
        (bus.task_folder(t_diag) / "worker.lock").touch()

        stop_evt = threading.Event()
        diag_errors = []

        def _spam_diagnostics():
            while not stop_evt.is_set():
                try:
                    bus.worker_lock_active(bus.task_folder(t_diag))
                    bus.diagnose_recovery()
                    bus.status_of(t_diag)
                except Exception as exc:
                    diag_errors.append(exc)

        spammers = [threading.Thread(target=_spam_diagnostics) for _ in range(3)]
        for th in spammers:
            th.start()
        repo_root = Path(__file__).resolve().parent.parent
        p_env = os.environ.copy()
        p_env["PYTHONPATH"] = str(repo_root)
        worker_proc = _REAL_POPEN(
            [sys.executable, "-B", "-m", "synapse.cli", "_run_protocol", t_diag],
            env=p_env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            _, w_err = worker_proc.communicate(timeout=10)
            self.assertEqual(worker_proc.returncode, 0, w_err)
        finally:
            stop_evt.set()
            for th in spammers:
                th.join(timeout=3)
        self.assertEqual(diag_errors, [])
        self.assertEqual(exec_log.read_text(encoding="utf-8").count("PROMPT"), 1)
        self.assertEqual(bus.result_of(t_diag)["text"], "DIAG_SAFE_OK")

        # 2) killed_after_dispatch_before_lock + R8 启动窗口保护
        gate_file = self.fx.root / "before_lock_ready"
        stub_pkg = self.fx.root / "stub_startup" / "synapse"
        stub_pkg.mkdir(parents=True)
        (stub_pkg / "__init__.py").write_text("", encoding="utf-8")
        (stub_pkg / "cli.py").write_text(
            f"""import sys, time
from pathlib import Path
Path({str(gate_file)!r}).write_text("ready", encoding="utf-8")
time.sleep(30)
""",
            encoding="utf-8",
        )
        spawned_procs = []

        def _spawn_stub(cmd, **kw):
            p = _REAL_POPEN(
                cmd,
                cwd=str(self.fx.root / "stub_startup"),
                env=dict(kw["env"], PYTHONPATH=str(self.fx.root / "stub_startup")),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
            )
            spawned_procs.append(p)
            return p

        with mock.patch.object(subprocess, "Popen", side_effect=_spawn_stub):
            started = bus.run_protocol_dispatch(
                "opencode", "killed before lock", caller_spec="agy:lead",
                wake_mode="notify", background=True,
            )
        t_kill = started["task"]
        self.assertEqual(started["status"], "starting")
        disk_before = bus.load_task(t_kill)
        self.assertEqual(disk_before["status"], "starting")
        child_proc = spawned_procs[0]
        child_pid = disk_before["pid"]
        try:
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline and not gate_file.is_file():
                time.sleep(0.02)
            self.assertTrue(gate_file.is_file())
            self.assertFalse(bus.worker_lock_active(bus.task_folder(t_kill)))
            # R8 启动窗口内（无锁但精确 _run_protocol <tid> 子进程存活）：诊断为健康活跃，恢复扫描不误判 unknown
            st_win = bus.status_of(t_kill)
            self.assertEqual(st_win["recovery"]["state"], "healthy_active")
            rep_win = bus.recover_tasks(source="startup_window_scan")
            self.assertIn(t_kill, rep_win["activeUntouched"])
            self.assertEqual(bus.load_task(t_kill)["status"], "starting")

            # 拿锁前 SIGKILL：诊断为 manual_required/protocol_worker_lost（非 not_recoverable/confirm_if_dispatched）
            child_proc.send_signal(signal.SIGKILL)
            self.assertEqual(child_proc.wait(timeout=4), -9)
        finally:
            if child_proc.poll() is None:
                child_proc.kill()
                child_proc.wait(timeout=4)

        diag_dead = bus.status_of(t_kill)["recovery"]
        self.assertEqual(diag_dead["state"], "manual_required")
        self.assertEqual(diag_dead["reason"], "protocol_worker_lost")
        self.assertEqual(diag_dead["action"], "inspect_and_redispatch_manually")
        bus.recover_tasks(source="after_kill_before_lock")
        disk_after = bus.load_task(t_kill)
        self.assertEqual(disk_after["status"], "unknown")
        self.assertEqual(disk_after["executionIssue"], "protocol_worker_lost")

        # 3) completed_pending_worker_reentry：已落盘 pending_send 重入 run_protocol_worker 严禁重跑 prompt
        acp_client.execute_protocol_prompt.reset_mock()
        self.commands.clear()
        self.reply, self.suffix = "ax_press_zero_focus_verified", ""
        re_disp = bus.run_protocol_dispatch(
            "opencode", "once only", caller_spec="agy:lead",
            wake_mode="app", caller_window="Origin", background=True,
        )
        t_re = re_disp["task"]
        with mock.patch.object(bus, "_complete_with_barrier_or_wake", side_effect=SystemExit("power-loss")):
            try:
                bus.run_protocol_worker(t_re)
            except SystemExit:
                pass
        mid = bus.load_task(t_re)
        self.assertEqual(mid["status"], "working")
        self.assertEqual(mid["deliveryPhase"], "pending_send")
        self.assertEqual(acp_client.execute_protocol_prompt.call_count, 1)
        # 连续重入 2 次：零重跑 prompt、只安全送达 1 次
        bus.run_protocol_worker(t_re)
        bus.run_protocol_worker(t_re)
        self.assertEqual(acp_client.execute_protocol_prompt.call_count, 1)
        self.assertEqual(len(self.commands), 1)
        self.assertEqual(bus.result_of(t_re)["text"], "ok")

    def test_r9_legacy_r7_protocol_worker_identity_matching_and_spoof_rejection(self):
        """R9：无 R8 锁的 R7 旧协议 worker 靠可信进程身份与任务参数匹配受保护；PID 复用、错任务、错环境一律拒绝认活。"""
        import signal
        import sys
        import time

        # 构造隔离的旧协议前台 CLI 替身进程（完全无 worker.lock）
        r7_stub_root = self.fx.root / "r7_stub"
        (r7_stub_root / "synapse").mkdir(parents=True)
        (r7_stub_root / "synapse" / "__init__.py").write_text("", encoding="utf-8")
        r7_ready = self.fx.root / "r7_live_ready"
        (r7_stub_root / "synapse" / "cli.py").write_text(
            f"""import time
from pathlib import Path
Path({str(r7_ready)!r}).write_text("alive", encoding="utf-8")
time.sleep(30)
""",
            encoding="utf-8",
        )
        r7_cwd = self.fx.root / "r7_work"
        r7_cwd.mkdir()
        r7_env = os.environ.copy()
        r7_env["PYTHONPATH"] = str(r7_stub_root)
        r7_proc = _REAL_POPEN(
            [
                sys.executable, "-B", "-m", "synapse.cli", "run",
                "--from", "agy:lead", "--to", "opencode", "--prompt", "legacy-safe",
                "--transport", "acp", "--cwd", str(r7_cwd), "--timeout", "10",
            ],
            env=r7_env, cwd=r7_cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        decoy_proc = _REAL_POPEN(
            [sys.executable, "-B", "-c", "import time; time.sleep(30)"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        other_home = self.fx.root / "other_synapse_home"
        other_home_proc = _REAL_POPEN(
            [
                sys.executable, "-B", "-m", "synapse.cli", "run",
                "--from", "agy:lead", "--to", "opencode", "--prompt", "legacy-safe",
                "--transport", "acp", "--cwd", str(r7_cwd),
            ],
            env=dict(r7_env, SYNAPSE_HOME=str(other_home)),
            cwd=r7_cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline and not r7_ready.is_file():
                time.sleep(0.02)
            self.assertTrue(r7_ready.is_file())

            # 正例：task.json 无 worker.lock，但 pid + UID + SYNAPSE_HOME + synapse.cli run 参数与本任务完全匹配
            p_live = bus.run_protocol_dispatch(
                "opencode", "legacy-safe", caller_spec="agy:lead",
                transport="acp", cwd=str(r7_cwd), wake_mode="notify", background=True,
            )
            t_live = p_live["task"]
            with bus.locked(bus.task_folder(t_live)):
                rec = bus.load_task(t_live)
                rec["background"] = False
                bus.save_task(rec, "working", startedWorkingAt=int(time.time()), pid=r7_proc.pid)
            self.assertFalse((bus.task_folder(t_live) / "worker.lock").exists())
            self.assertEqual(bus.status_of(t_live)["recovery"]["state"], "healthy_active")
            rep = bus.recover_tasks(source="mcp_startup")
            self.assertIn(t_live, rep["activeUntouched"])
            self.assertEqual(bus.load_task(t_live)["status"], "working")
            self.assertIsNone(bus.load_task(t_live).get("executionIssue"))

            # 负对照 1：PID 复用（无关 python 进程）-> 拒绝认活，判 protocol_worker_lost
            p_decoy = bus.run_protocol_dispatch(
                "opencode", "legacy-safe", caller_spec="agy:lead",
                transport="acp", cwd=str(r7_cwd), wake_mode="notify", background=True,
            )
            t_decoy = p_decoy["task"]
            with bus.locked(bus.task_folder(t_decoy)):
                rec_d = bus.load_task(t_decoy)
                rec_d["background"] = False
                bus.save_task(rec_d, "working", startedWorkingAt=int(time.time()), pid=decoy_proc.pid)

            # 负对照 2：同 CLI 进程但不同 prompt 任务 -> 拒绝认活
            p_wrong_prompt = bus.run_protocol_dispatch(
                "opencode", "different-task-prompt", caller_spec="agy:lead",
                transport="acp", cwd=str(r7_cwd), wake_mode="notify", background=True,
            )
            t_wp = p_wrong_prompt["task"]
            with bus.locked(bus.task_folder(t_wp)):
                rec_wp = bus.load_task(t_wp)
                rec_wp["background"] = False
                bus.save_task(rec_wp, "working", startedWorkingAt=int(time.time()), pid=r7_proc.pid)

            # 负对照 3：同 CLI 进程但不同 SYNAPSE_HOME -> 拒绝认活
            p_wrong_home = bus.run_protocol_dispatch(
                "opencode", "legacy-safe", caller_spec="agy:lead",
                transport="acp", cwd=str(r7_cwd), wake_mode="notify", background=True,
            )
            t_wh = p_wrong_home["task"]
            with bus.locked(bus.task_folder(t_wh)):
                rec_wh = bus.load_task(t_wh)
                rec_wh["background"] = False
                bus.save_task(rec_wh, "working", startedWorkingAt=int(time.time()), pid=other_home_proc.pid)

            bus.recover_tasks(source="spoof_check")
            for bad_tid in (t_decoy, t_wp, t_wh):
                st_bad = bus.load_task(bad_tid)
                self.assertEqual(st_bad["status"], "unknown")
                self.assertEqual(st_bad["executionIssue"], "protocol_worker_lost")
            # 正例依然未受影响
            self.assertEqual(bus.load_task(t_live)["status"], "working")
        finally:
            for proc in (r7_proc, decoy_proc, other_home_proc):
                try:
                    proc.send_signal(signal.SIGKILL)
                except OSError:
                    pass
                proc.wait(timeout=3)

    def test_r9_barrier_power_loss_boundaries_and_group_protections(self):
        """R9：Barrier 分配前/分配后未发/实收后未同步/成员结果落盘未记组全断电边界 + 取消保留 + 未知禁补发 + 并发幂等。"""
        import threading

        def _break_at(method, fn):
            with mock.patch.object(bus, method, side_effect=SystemExit("power-loss")):
                try:
                    fn()
                except SystemExit as exc:
                    self.assertEqual(str(exc), "power-loss")
                else:
                    self.fail(f"expected interruption at {method}")

        for name, boundary in (
            ("r9_bar_before_assign", "_prepare_group_wake"),
            ("r9_bar_after_assign", "_deliver_wake"),
            ("r9_bar_after_send", "_sync_group_delivery_state"),
            ("r9_bar_member_saved", "_save_group"),
        ):
            with self.subTest(boundary=name):
                self.commands.clear()
                acp_client.execute_protocol_prompt.reset_mock()
                self.reply, self.suffix = "ax_press_zero_focus_verified", ""
                if boundary == "_save_group":
                    head, last = [self._start(name, strict=True)["task"] for _ in range(2)]
                    _break_at(boundary, lambda: bus.run_protocol_worker(head))
                    bus.run_protocol_worker(last)
                else:
                    head, last = self._pair(name, strict=True)
                    _break_at(boundary, lambda: bus.run_protocol_worker(last))

                # 并发两路恢复 + 再次幂等恢复
                reps = []
                lock_rep = threading.Lock()

                def _run_rec(tag):
                    r = bus.recover_tasks(source=tag)
                    with lock_rep:
                        reps.append(r)

                th1 = threading.Thread(target=_run_rec, args=(f"{name}_c1",))
                th2 = threading.Thread(target=_run_rec, args=(f"{name}_c2",))
                th1.start(); th2.start()
                th1.join(timeout=10); th2.join(timeout=10)
                rep_again = bus.recover_tasks(source=f"{name}_repeat")

                g = self._view(name)
                self.assertTrue(g["woken"])
                self.assertTrue(g["wakeDelivered"])
                self.assertTrue(g["noFlash"])
                self.assertEqual([g["tasks"][k]["status"] for k in (head, last)], ["done", "done"])
                self.assertEqual(bus.load_task(head)["status"], "done")
                self.assertEqual(bus.load_task(last)["status"], "woken")
                self.assertEqual(acp_client.execute_protocol_prompt.call_count, 2)
                self.assertEqual(len(self.commands), 1)
                self.assertIn("--no-flash", self.commands[0])
                self.assertEqual([bus.result_of(head)["text"], bus.result_of(last)["text"]], ["ok", "ok"])
                total_reported = sum(len(r["deliveredUnsent"]) for r in reps)
                expected_sent_reports = 0 if boundary == "_sync_group_delivery_state" else 1
                self.assertEqual(total_reported, expected_sent_reports)
                self.assertEqual(rep_again["deliveredUnsent"], [])

        # 取消成员落盘但 _save_group 断电：恢复补记 cancelled（不改写成 done），齐组发唯一通知并保留 noFlash
        gid_can = "r9_bar_cancel_saved"
        self.commands.clear()
        self.reply, self.suffix = "ax_press_zero_focus_verified", ""
        h_c, l_c = [self._start(gid_can, strict=True)["task"] for _ in range(2)]
        _break_at("_save_group", lambda: bus.cancel_task(h_c))
        bus.run_protocol_worker(l_c)
        bus.recover_tasks(source="cancel_member_saved")
        g_c = self._view(gid_can)
        self.assertTrue(g_c["woken"])
        self.assertTrue(g_c["noFlash"])
        self.assertEqual(g_c["tasks"][h_c]["status"], "cancelled")
        self.assertEqual(g_c["tasks"][l_c]["status"], "done")
        self.assertEqual(bus.load_task(h_c)["status"], "cancelled")
        self.assertEqual(len(self.commands), 1)

        # 已分配 wakeTask 且有带通道清空证明但回执暂未落盘：严禁补发，仅在迟到实收后同步组并释放兄弟
        gid_unk = "r9_bar_unknown_no_resend"
        self.commands.clear()
        self.reply, self.suffix = "submit_unconfirmed_skylight_cleared", None
        h_u, l_u = self._pair(gid_unk, strict=True)
        _break_at("_sync_group_delivery_state", lambda: bus.run_protocol_worker(l_u))
        self.commands.clear()
        bus.recover_tasks(source="unknown_before_late")
        self.assertEqual(self.commands, [])
        self.assertFalse(self._view(gid_unk)["woken"])
        self.assertEqual(bus.load_task(h_u)["status"], "barrier_waiting")
        self._append(bus.load_task(l_u)["lastWakeMessage"])
        bus.recover_tasks(source="unknown_after_late")
        self.assertEqual(self.commands, [])
        self.assertTrue(self._view(gid_unk)["wakeDelivered"])
        self.assertEqual(bus.load_task(h_u)["status"], "done")

    def test_r9_history_guards_notify_unconfirmed_bounded_backoff_and_pinned_route(self):
        """R9：已实收 queued 与无绑定历史单零改动；通知空回执禁降级禁重发；写前瞬时失败有界退避；恢复严格保留原路由。"""
        # 1) 已实收 queued 历史单：多次恢复字节零改动、零重入队列
        def _immediate_consume(cmd, **kwargs):
            out = self._execute(cmd, **kwargs)
            if cmd[1] == "queue":
                self._append_codex(cmd[cmd.index("--message") + 1])
            return out

        k_q = bus.run_protocol_dispatch(
            "opencode", "q-verified", caller_spec="codex:" + self.thread,
            wake_mode="cli", caller_window="Origin", no_flash=True, background=True,
        )["task"]
        with mock.patch.object(adapters, "_run", side_effect=_immediate_consume):
            bus.run_protocol_worker(k_q)
        p_q = bus.task_folder(k_q) / "task.json"
        raw_q = p_q.read_bytes()
        self.assertEqual(bus.load_task(k_q)["status"], "queued")
        self.assertTrue(bus.load_task(k_q)["receiptVerified"])
        self.assertEqual(bus.status_of(k_q)["recovery"]["state"], "settled")
        bus.recover_tasks(source="queued_hist_1")
        bus.recover_tasks(source="queued_hist_2")
        self.assertEqual(p_q.read_bytes(), raw_q)

        # 2) 通知执行后空回执：严禁降级 osascript，严禁恢复反复重发
        k_n = bus.run_protocol_dispatch(
            "opencode", "notify-empty-reply", caller_spec="agy:lead",
            wake_mode="notify", no_flash=True, background=True,
        )["task"]
        notify_calls = []

        def _empty_notify(cmd, **_):
            notify_calls.append(cmd[1] if len(cmd) > 1 and cmd[1] == "notify" else "fallback")
            return subprocess.CompletedProcess(cmd, 0 if (len(cmd) > 1 and cmd[1] == "notify") else 1, "", "")

        with mock.patch.dict(os.environ, {"SYNAPSE_NOTIFICATION_SINK": "", "SYNAPSE_DISABLE_NOTIFICATIONS": ""}), \
             mock.patch.object(adapters, "send_macos_notification", _REAL_NOTIFY), \
             mock.patch.object(adapters, "_run", side_effect=_empty_notify):
            st_n = bus.run_protocol_worker(k_n)
            for idx in range(3):
                bus.recover_tasks(source=f"notify_scan_{idx}")
        self.assertEqual(st_n["receiptDetail"], "notification_receipt_unconfirmed")
        self.assertEqual(st_n["deliveryState"], "submitted_unconfirmed")
        self.assertFalse(st_n["autoResendAllowed"])
        self.assertEqual(notify_calls.count("notify"), 1)
        self.assertEqual(notify_calls.count("fallback"), 0)
        self.assertIsNone(bus.load_task(k_n).get("recoveryCount"))

        # 3) 确切未尝试的写前瞬时失败：有界退避与重试上限（防死循环）
        k_b = bus.run_protocol_dispatch(
            "opencode", "presend-backoff", caller_spec="agy:lead",
            wake_mode="notify", no_flash=True, background=True,
        )["task"]
        with mock.patch.object(adapters, "send_macos_notification", return_value=False) as mock_fail_n, \
             mock.patch.dict(os.environ, SYNAPSE_RECOVERY_BACKOFF_SECONDS="60,120,300"):
            bus.run_protocol_worker(k_b)
            self.assertEqual(mock_fail_n.call_count, 1)
            # 第一次自动补偿进入 60s 退避窗；退避期内连扫 3 次绝不重复触发
            bus.recover_tasks(source="backoff_try_1")
            self.assertEqual(mock_fail_n.call_count, 2)
            for i in range(3):
                bus.recover_tasks(source=f"backoff_within_window_{i}")
            self.assertEqual(mock_fail_n.call_count, 2)
            # 推进超过退避窗直至耗尽 MAX_AUTO_PRESEND_RETRIES（共 3 次自动补偿）
            for step_i in range(5):
                rec_b = bus.load_task(k_b)
                if rec_b.get("nextRecoveryAt"):
                    bus.save_task(rec_b, rec_b["status"], nextRecoveryAt=1)
                bus.recover_tasks(source=f"backoff_after_window_{step_i}")
            self.assertEqual(mock_fail_n.call_count, 1 + bus.MAX_AUTO_PRESEND_RETRIES)
            self.assertEqual(bus.status_of(k_b)["recovery"]["state"], "deferred_retryable")

        # 4) 无绑定历史单：零改动、零通知、不抛 KeyError
        prep_ub = bus.prepare("agy:lead", "zcode:zc-r4", "unbound-hist", wake_mode="notify", no_flash=True)
        k_ub = prep_ub["task"]
        bus.save_task(
            bus.load_task(k_ub), "not_queued", event="stop", replySequence=2,
            receiptDetail="notification_failed", issue="notification_failed",
        )
        p_ub = bus.task_folder(k_ub) / "task.json"
        raw_ub = p_ub.read_bytes()
        adapters.send_macos_notification.reset_mock()
        bus.recover_tasks(source="unbound_hist_1")
        bus.recover_tasks(source="unbound_hist_2")
        self.assertEqual(p_ub.read_bytes(), raw_ub)
        self.assertEqual(adapters.send_macos_notification.call_count, 0)
        self.assertEqual(bus.status_of(k_ub)["recovery"]["state"], "not_recoverable")

        # 5) auto_route_change：单任务与 Barrier 组均严格使用建单时固化的原路由
        config.set_wake_mode("agy", "notify")
        k_rt = bus.run_protocol_dispatch(
            "opencode", "pinned-route-solo", caller_spec="agy:lead",
            wake_mode="auto", caller_window="Origin", no_flash=True, background=True,
        )["task"]
        with mock.patch.object(bus, "_complete_with_barrier_or_wake", side_effect=SystemExit("power-loss")):
            try:
                bus.run_protocol_worker(k_rt)
            except SystemExit:
                pass
        # 同时建一个 auto -> notify 的 Barrier 组
        gid_rt = "r9_pinned_grp"
        h_rt = bus.run_protocol_dispatch(
            "opencode", "g1", caller_spec="agy:lead", wake_mode="auto",
            caller_window="Origin", no_flash=True, group_id=gid_rt, group_size=2, background=True,
        )["task"]
        l_rt = bus.run_protocol_dispatch(
            "opencode", "g2", caller_spec="agy:lead", wake_mode="auto",
            caller_window="Origin", no_flash=True, group_id=gid_rt, group_size=2, background=True,
        )["task"]
        bus.run_protocol_worker(h_rt)
        with mock.patch.object(bus, "_deliver_wake", side_effect=SystemExit("power-loss")):
            try:
                bus.run_protocol_worker(l_rt)
            except SystemExit:
                pass
        # 修改全局设置从 notify 改成 app：R10 强制用户配置高于旧记录固化路由，
        # 恢复期检测到冲突后显式阻断（route_blocked），零越权通知、零静默改道，同时结果仍可读。
        config.set_wake_mode("agy", "app")
        self.commands.clear()
        adapters.send_macos_notification.reset_mock()
        self.reply, self.suffix = "ax_press_zero_focus_verified", ""
        bus.recover_tasks(source="after_route_change")
        self.assertEqual(self.commands, [])
        self.assertEqual(adapters.send_macos_notification.call_count, 0)
        self.assertEqual(bus.load_task(k_rt)["status"], "route_blocked")
        self.assertTrue(str(bus.load_task(k_rt).get("wakeIssue") or "").startswith("route_policy_blocked:"))
        self.assertEqual(bus.result_of(k_rt)["text"], "ok")
        self.assertEqual(bus.load_task(k_rt)["resolvedWakeMode"], "notify")
        self.assertFalse(self._view(gid_rt)["woken"])
        self.assertEqual(bus.load_task(l_rt)["status"], "route_blocked")
        self.assertEqual(bus.result_of(h_rt)["text"], "ok")
        self.assertEqual(bus.result_of(l_rt)["text"], "ok")

    def test_r9_unknown_result_readonly_with_strict_negative_controls(self):
        """R9：回传 unknown 但结果已落盘且完整核验的本单可只读 result；绝不放宽归属/篡改/错误拦截，也不伪造实收。"""
        # 1) 协议任务发送中途断电 -> 恢复为 unknown，实收到达前即可只读 result，不改状态不伪造实收
        k_u = bus.run_protocol_dispatch(
            "opencode", "unknown-readable", caller_spec="agy:lead",
            wake_mode="app", caller_window="Origin", no_flash=True, background=True,
        )["task"]
        with mock.patch.object(adapters, "_run", side_effect=SystemExit("power-loss")) as mock_send:
            try:
                bus.run_protocol_worker(k_u)
            except SystemExit:
                pass
        self.assertEqual(mock_send.call_count, 1)
        self.commands.clear()
        bus.recover_tasks(source="after_send_powerloss")
        before_read = (bus.task_folder(k_u) / "task.json").read_bytes()
        st_u = bus.load_task(k_u)
        self.assertEqual(st_u["status"], "unknown")
        self.assertFalse(st_u["receiptVerified"])
        self.assertEqual(bus.result_of(k_u, caller_spec="agy:lead")["text"], "ok")
        # 只读绝不修改 task.json 或伪造实收
        self.assertEqual((bus.task_folder(k_u) / "task.json").read_bytes(), before_read)

        # 负对照 A：错误调用方归属仍被拒绝
        with self.assertRaisesRegex(PermissionError, "wrong_owner"):
            bus.result_of(k_u, caller_spec="agy:other")

        # 负对照 B：内容篡改仍被哈希核验拦截
        rfile = bus.task_folder(k_u) / "result.txt"
        rfile.write_text("tampered", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "reply_changed"):
            bus.result_of(k_u)
        rfile.write_text("ok", encoding="utf-8")
        self.assertEqual(bus.result_of(k_u)["text"], "ok")

        # 迟到实收到达后正常收敛为 woken 且零额外发送
        self._append(st_u["lastWakeMessage"])
        bus.recover_tasks(source="late_receipt_converge")
        st_final = bus.load_task(k_u)
        self.assertEqual(st_final["status"], "woken")
        self.assertTrue(st_final["receiptVerified"])
        self.assertEqual(self.commands, [])
        self.assertEqual(bus.result_of(k_u)["text"], "ok")

        # 负对照 C：执行错误 / protocol_worker_lost 的 unknown 单绝不可读
        k_err = bus.run_protocol_dispatch(
            "opencode", "exec-error-unknown", caller_spec="agy:lead",
            wake_mode="app", caller_window="Origin", background=True,
        )["task"]
        (bus.task_folder(k_err) / "result.txt").write_text("should-not-read", encoding="utf-8")
        bus.save_task(
            bus.load_task(k_err), "unknown", event="error",
            executionIssue="protocol_worker_lost",
            resultSha256=bus.protocol.digest("should-not-read"),
            executionCompletedAt=1798632000,
        )
        with self.assertRaisesRegex(ValueError, "no_confirmed_receipt"):
            bus.result_of(k_err)

        # 2) 监听任务回传 unknown 但目标会话原回复完整可校验 -> 可只读，篡改则报 reply_changed
        p_w = bus.prepare("agy:lead", "zcode:zc-r4", "watch-unknown", wake_mode="app", caller_window="Origin")
        k_w = p_w["task"]
        _add_zcode_msg(self.fx.zcode_db, "zc-r4", 301, "user", p_w["marker"] + "watch-unknown")
        mark_fixture_dispatched(p_w, "watch-unknown")
        bus.confirm(k_w, no_launch=True)
        _add_zcode_msg(self.fx.zcode_db, "zc-r4", 302, "assistant", "WATCH_UNKNOWN_OK", finish="stop", parent_id="msg_301")
        bus.save_task(bus.load_task(k_w), "unknown", event="stop", replySequence=302, deliveryState="submitted_unconfirmed", receiptVerified=False)
        self.assertEqual(bus.result_of(k_w, caller_spec="agy:lead")["text"], "WATCH_UNKNOWN_OK")
        with self.assertRaisesRegex(PermissionError, "wrong_owner"):
            bus.result_of(k_w, caller_spec="agy:intruder")

    def test_r9_edges_cancel_archive_empty_log_legacy_woken_and_cancelled_queue_receipt(self):
        """R9 交错时序与边界回归：组取消断电不复活、并发归档零外发、空日志不误判打断、旧组未验证 woken 不放行兄弟、取消末位排队迟到实收自动收敛。"""
        # 1) barrier_cancel_before_send：组末位取消中断在 _deliver_wake 前，恢复零拉起 watcher 且保持 cancelled
        gid_cb = "r9_edge_cancel_before_send"
        h_cb = self._start(gid_cb, strict=True)["task"]
        prep_cb = bus.prepare("agy:lead", "zcode:zc-r4", "job", wake_mode="app", caller_window="Origin", group_id=gid_cb, group_size=2)
        l_cb = prep_cb["task"]
        _add_zcode_msg(self.fx.zcode_db, "zc-r4", 401, "user", prep_cb["marker"] + "job")
        mark_fixture_dispatched(prep_cb, "job")
        bus.confirm(l_cb, no_launch=True)
        bus.run_protocol_worker(h_cb)
        with mock.patch.object(bus, "_deliver_wake", side_effect=SystemExit("power-loss")):
            try:
                bus.cancel_task(l_cb)
            except SystemExit:
                pass
        self.assertEqual(bus.load_task(l_cb)["status"], "cancelled")
        with mock.patch.object(bus, "_launch_watcher_for_recovery", return_value="mock") as mock_boot:
            bus.recover_tasks(source="edge_cancel_before_send")
        self.assertEqual(mock_boot.call_count, 0)
        self.assertEqual(bus.load_task(l_cb)["status"], "cancelled")

        # 2) archive_between_check_and_wake：校验与发通知间外部无锁原子归档，恢复必须中止且保留 archivedAt
        k_ar = bus.run_protocol_dispatch(
            "opencode", "archive race", caller_spec="agy:lead", wake_mode="notify", no_flash=True, background=True,
        )["task"]
        with mock.patch.object(adapters, "send_macos_notification", return_value=False):
            bus.run_protocol_worker(k_ar)
        tpath_ar = bus.task_folder(k_ar) / "task.json"
        self.assertEqual(bus.load_task(k_ar)["status"], "not_queued")
        orig_allow = bus._legacy_task_allows_resend

        def _archive_mid_check(rec):
            ok = orig_allow(rec)
            data = json.loads(tpath_ar.read_text(encoding="utf-8"))
            data["archivedAt"] = 1798639999
            bus.atomic_write(tpath_ar, json.dumps(data).encode("utf-8"))
            return ok

        adapters.send_macos_notification.reset_mock()
        with mock.patch.object(bus, "_legacy_task_allows_resend", side_effect=_archive_mid_check):
            bus.recover_tasks(source="edge_archive_race")
        st_ar = bus.load_task(k_ar)
        self.assertEqual(st_ar["archivedAt"], 1798639999)
        self.assertEqual(st_ar["status"], "not_queued")
        self.assertEqual(adapters.send_macos_notification.call_count, 0)

        # 3) 空 0 字节日志文件（AGY）-> waiting_target，绝不误判 interrupted；恢复写入后可正常 observe stop
        agy_empty = self.fx._create_agy_session("empty-log-sess")
        prep_emp = bus.prepare("agy:lead", "agy:empty-log-sess", "empty-check", wake_mode="notify")
        k_emp = prep_emp["task"]
        step_emp = self._append(prep_emp["marker"] + "empty-check", agy_empty)
        mark_fixture_dispatched(prep_emp, "empty-check")
        bus.confirm(k_emp, no_launch=True)
        orig_log = agy_empty.read_text(encoding="utf-8")
        agy_empty.write_text("", encoding="utf-8")
        agy_adapter = adapters.REGISTRY.get("agy")
        t_emp = bus.load_task(k_emp)
        ready, reason = agy_adapter.storage_ready(t_emp)
        self.assertFalse(ready)
        self.assertEqual(reason, "target_transcript_empty")
        self.assertEqual(agy_adapter.observe(t_emp).kind, "waiting_target")
        self.assertEqual(bus.status_of(k_emp)["recovery"]["state"], "waiting_target")
        agy_empty.write_text(orig_log, encoding="utf-8")
        _append_jsonl(agy_empty, {
            "step_index": step_emp + 1, "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE",
            "content": "EMPTY_RECOVERED_OK",
        })
        obs_ok = agy_adapter.observe(bus.load_task(k_emp))
        self.assertEqual(obs_ok.kind, "stop")
        self.assertEqual(obs_ok.text, "EMPTY_RECOVERED_OK")

        # 4) barrier_legacy_woken_unverified：旧组仅标记 woken=True 但 receiptVerified=False -> 绝不释放兄弟、零补发
        gid_leg = "r9_edge_legacy_woken"
        self.commands.clear()
        self.reply, self.suffix = "submit_unconfirmed", None
        h_lg, l_lg = self._pair(gid_leg, strict=True)
        bus.run_protocol_worker(l_lg)
        g_lg = self._view(gid_leg)
        self.assertFalse(g_lg["receiptVerified"])
        self.assertFalse(g_lg["woken"])
        g_lg["woken"] = True
        bus._save_group(bus.group_folder(gid_leg) / "group.json", g_lg)
        bus.recover_tasks(source="edge_legacy_woken_1")
        bus.recover_tasks(source="edge_legacy_woken_2")
        self.assertEqual(bus.load_task(h_lg)["status"], "barrier_waiting")
        self.assertEqual(len(self.commands), 1)

        # 5) barrier_cancel_queue_late_receipt：末位 cancelled + wakeStatus=queued 迟到实收后自动只读收敛并释放兄弟
        gid_cq = "r9_edge_cancel_queue"
        self.commands.clear()
        h_cq, l_cq = self._pair(gid_cq, strict=True, queue=True)
        bus.cancel_task(l_cq)
        r_cq = bus.load_task(l_cq)
        self.assertEqual(r_cq["status"], "cancelled")
        self.assertEqual(r_cq["wakeStatus"], "queued")
        self._append_codex(r_cq["lastWakeMessage"])
        self.assertEqual(bus.status_of(l_cq)["recovery"]["state"], "recheck_ready")
        bus.recover_tasks(source="edge_cancel_queue_converge")
        self.assertTrue(self._view(gid_cq)["wakeDelivered"])
        self.assertEqual(bus.load_task(h_cq)["status"], "done")
        self.assertEqual(bus.load_task(l_cq)["status"], "cancelled")
        self.assertTrue(bus.load_task(l_cq)["receiptVerified"])
        self.assertEqual(sum(c[1] == "queue" for c in self.commands), 1)

    def test_stable_idempotency_plain_new_existing_and_boundaries(self):
        """P0 幂等回归：普通无会话 send、newConversation=true 与已有对话同键重试稳定复用原标识，
        覆盖提交超时迟到实收、残文、冲突、并发、可重试写前退避、无键行为、CLI/MCP 跨入口一致与发起方隔离。"""
        import threading
        from synapse import conversations

        caller_a = f"codex:{self.thread}"
        caller_b = "codex:33333333-3333-4333-8333-333333333333"
        target_alt = self.fx._create_agy_session("alt-lead")
        _ = target_alt

        def bg_count() -> int:
            return sum(cmd[1] == "bg-send" for cmd in self.commands)

        def user_hits(text_needle: str) -> int:
            return sum(
                r["type"] == "USER_INPUT" and text_needle in r["content"]
                for r in adapters.AGYTargetAdapter._read_rows(self.log)
            )

        # 1) 提交超时后的迟到实收 + 残文：覆盖 plain / new / existing 三种范围
        for kind_name, reply_code, late_arrive in (
            ("submitted_unconfirmed", "submit_unconfirmed_skylight_cleared", True),
            ("unsubmitted_residue", "write_unverified_session_changed", False),
        ):
            for scope in ("plain", "new", "existing"):
                self.commands.clear()
                self.reply = reply_code
                self.suffix = None
                body = f"idem-{kind_name}-{scope}"
                ikey = f"key-{kind_name}-{scope}"
                convs_before = len(conversations.list_conversations())
                arg = {
                    "from": caller_a,
                    "to": "agy:lead",
                    "text": body,
                    "mode": "app",
                    "window": "Origin",
                    "noFlash": True,
                    "waitTimeoutSeconds": 0,
                    "idempotencyKey": ikey,
                }
                if scope != "plain":
                    arg["newConversation"] = True
                first_res = _run_mcp("synapse_send", arg)
                self.assertFalse(first_res["isError"], first_res)
                first = first_res["data"]
                self.assertEqual(first["deliveryState"], kind_name)
                self.assertFalse(first["autoResendAllowed"])
                self.assertEqual(bg_count(), 1)
                self.assertTrue(first.get("sendId"))
                self.assertEqual(first["taskId"], first["sendId"])
                self.assertEqual(first["receiptId"], first["sendId"])

                if late_arrive:
                    self._append(body)
                    self.suffix = ""

                retry_arg = dict(arg)
                if scope == "existing":
                    retry_arg.pop("newConversation", None)
                    retry_arg["conversationId"] = first["conversationId"]
                retry_res = _run_mcp("synapse_send", retry_arg)
                self.assertFalse(retry_res["isError"], retry_res)
                retry = retry_res["data"]
                self.assertTrue(retry["deduplicated"])
                self.assertFalse(retry["autoResendAllowed"])
                self.assertEqual(retry["sendId"], first["sendId"])
                self.assertEqual(retry["taskId"], first["taskId"])
                self.assertEqual(retry["receiptId"], first["receiptId"])
                self.assertEqual(bg_count(), 1)
                self.assertEqual(user_hits(body), 1 if late_arrive else 0)
                if scope != "plain":
                    self.assertEqual(retry["conversationId"], first["conversationId"])
                    self.assertEqual(retry["messageId"], first["messageId"])
                    self.assertEqual(len(conversations.list_conversations()), convs_before + 1)

                # CLI 跨入口同键重试同样复用原标识且不二次投递
                cli_cmd = [
                    "send", "--from", caller_a, "--to", "agy:lead", "--text", body,
                    "--mode", "app", "--window", "Origin", "--no-flash", "--wait-timeout", "0",
                    "--idempotency-key", ikey,
                ]
                if scope == "new":
                    cli_cmd.append("--new-conversation")
                elif scope == "existing":
                    cli_cmd += ["--conversation", first["conversationId"]]
                cli_res = _run_cli(cli_cmd)
                self.assertEqual(cli_res["code"], 0, cli_res)
                cli_retry = cli_res["data"]
                self.assertTrue(cli_retry["deduplicated"])
                self.assertEqual(cli_retry["sendId"], first["sendId"])
                self.assertEqual(bg_count(), 1)

                if late_arrive:
                    # 凭借复用的原 receiptId 只读复核即可收敛迟到实收，之后再次同键读取直接返回已实收
                    rechecked = bus.wake_retry(retry["receiptId"], caller_spec=caller_a)
                    self.assertTrue(rechecked["receiptVerified"])
                    self.assertEqual(rechecked["deliveryState"], "delivered_verified")
                    self.assertEqual(bg_count(), 1)
                    after_conv = _run_mcp("synapse_send", retry_arg)["data"]
                    self.assertTrue(after_conv["deduplicated"])
                    self.assertTrue(after_conv["receiptVerified"])
                    self.assertEqual(after_conv["deliveryState"], "delivered_verified")
                    self.assertEqual(after_conv["sendId"], first["sendId"])
                    self.assertEqual(bg_count(), 1)

                # 2) 同发起方同键冲突（正文/目标/范围变更）必须拒绝且 0 次新增发送
                conflict_variants = [dict(retry_arg, text=body + "-changed")]
                if scope == "plain":
                    conflict_variants.append(dict(retry_arg, to="agy:alt-lead"))
                    conflict_variants.append(dict(retry_arg, newConversation=True))
                elif scope == "new":
                    conflict_variants.append(dict(retry_arg, to="agy:alt-lead"))
                    conflict_variants.append(dict(retry_arg, topic="different-topic"))
                    plain_conflict = dict(arg)
                    plain_conflict.pop("newConversation", None)
                    conflict_variants.append(plain_conflict)
                else:
                    conflict_variants.append(dict(retry_arg, replyTo=first["messageId"]))
                    plain_conflict = dict(arg)
                    plain_conflict.pop("newConversation", None)
                    plain_conflict.pop("conversationId", None)
                    conflict_variants.append(plain_conflict)
                    # 已有对话内切到非参与方目标先由参与方鉴权拦截，同样零发送
                    non_part = _run_mcp("synapse_send", dict(retry_arg, to="agy:alt-lead"))
                    self.assertTrue(non_part["isError"])
                    self.assertEqual(non_part["data"]["error"], "conversation_target_not_participant")
                for bad in conflict_variants:
                    err = _run_mcp("synapse_send", bad)
                    self.assertTrue(err["isError"], f"{scope} expected conflict for {bad}")
                    self.assertEqual(err["data"]["error"], "idempotency_key_conflict")
                self.assertEqual(bg_count(), 1)

        # 3) 发起方隔离：不同发起方使用同一 idempotencyKey（plain 与 newConversation=true）互不冲突、不复用
        self.commands.clear()
        self.reply, self.suffix = "submit_unconfirmed_skylight_cleared", ""
        iso_a = _run_mcp("synapse_send", {
            "from": caller_a, "to": "agy:lead", "text": "shared-key-body", "mode": "app",
            "window": "Origin", "noFlash": True, "waitTimeoutSeconds": 0, "idempotencyKey": "shared-key-plain",
        })["data"]
        iso_b = _run_mcp("synapse_send", {
            "from": caller_b, "to": "agy:lead", "text": "shared-key-body", "mode": "app",
            "window": "Origin", "noFlash": True, "waitTimeoutSeconds": 0, "idempotencyKey": "shared-key-plain",
        })["data"]
        self.assertFalse(iso_b.get("deduplicated", False))
        self.assertNotEqual(iso_a["sendId"], iso_b["sendId"])
        self.assertEqual(bg_count(), 2)

        new_a = _run_mcp("synapse_send", {
            "from": caller_a, "to": "agy:lead", "text": "shared-key-new", "mode": "app",
            "window": "Origin", "noFlash": True, "waitTimeoutSeconds": 0,
            "newConversation": True, "idempotencyKey": "shared-key-new",
        })["data"]
        new_b = _run_mcp("synapse_send", {
            "from": caller_b, "to": "agy:lead", "text": "shared-key-new", "mode": "app",
            "window": "Origin", "noFlash": True, "waitTimeoutSeconds": 0,
            "newConversation": True, "idempotencyKey": "shared-key-new",
        })["data"]
        self.assertFalse(new_b.get("deduplicated", False))
        self.assertNotEqual(new_a["conversationId"], new_b["conversationId"])
        self.assertNotEqual(new_a["sendId"], new_b["sendId"])

        # 4) 明确可重试的写前退避（deferred_busy）：plain 与 newConversation=true 重试均复用原请求标识且成功送达
        for scope in ("plain", "new"):
            self.commands.clear()
            self.reply, self.suffix = "deferred_busy", None
            base_arg = {
                "from": caller_a, "to": "agy:lead", "text": f"retry-prewrite-{scope}", "mode": "app",
                "window": "Origin", "noFlash": True, "waitTimeoutSeconds": 0,
                "idempotencyKey": f"key-prewrite-{scope}",
            }
            if scope == "new":
                base_arg["newConversation"] = True
            d1 = _run_mcp("synapse_send", base_arg)["data"]
            self.assertEqual(d1["deliveryState"], "deferred")
            self.assertTrue(d1["autoResendAllowed"])
            self.assertEqual(bg_count(), 1)
            self.reply, self.suffix = "submit_unconfirmed_skylight_cleared", ""
            d2 = _run_mcp("synapse_send", base_arg)["data"]
            self.assertFalse(d2.get("deduplicated", False))
            self.assertTrue(d2["receiptVerified"])
            self.assertEqual(d2["sendId"], d1["sendId"])
            self.assertEqual(d2["taskId"], d1["taskId"])
            self.assertEqual(d2["receiptId"], d1["sendId"])
            if scope == "new":
                self.assertEqual(d2["conversationId"], d1["conversationId"])
                self.assertEqual(d2["messageId"], d1["messageId"])
            self.assertEqual(bg_count(), 2)
            # 成功后再次同键重试只读去重，不再发第三次
            d3 = _run_mcp("synapse_send", base_arg)["data"]
            self.assertTrue(d3["deduplicated"])
            self.assertTrue(d3["receiptVerified"])
            self.assertEqual(d3["sendId"], d1["sendId"])
            self.assertEqual(bg_count(), 2)

        # 5) 无幂等键行为不变：两次相同请求仍各自生成新 sendId / 新对话
        self.commands.clear()
        self.reply, self.suffix = "submit_unconfirmed_skylight_cleared", ""
        nk1 = _run_mcp("synapse_send", {
            "from": caller_a, "to": "agy:lead", "text": "no-key-plain", "mode": "app",
            "window": "Origin", "noFlash": True, "waitTimeoutSeconds": 0,
        })["data"]
        nk2 = _run_mcp("synapse_send", {
            "from": caller_a, "to": "agy:lead", "text": "no-key-plain", "mode": "app",
            "window": "Origin", "noFlash": True, "waitTimeoutSeconds": 0,
        })["data"]
        self.assertNotEqual(nk1["sendId"], nk2["sendId"])
        self.assertEqual(bg_count(), 2)

        # 6) 并发同键竞争（plain 与 newConversation=true）：严格只触发 1 次底层 bg-send、最多建 1 个对话
        for scope in ("plain", "new"):
            self.commands.clear()
            self.reply, self.suffix = "submit_unconfirmed_skylight_cleared", ""
            convs_before = len(conversations.list_conversations())
            entered = threading.Event()
            release = threading.Event()
            orig_exec = self._execute

            def _slow_exec(command, **kw):
                if len(command) > 1 and command[1] == "bg-send":
                    entered.set()
                    release.wait(timeout=3.0)
                return orig_exec(command, **kw)

            results: list[dict] = []
            errors: list[Exception] = []

            def _worker():
                try:
                    results.append(bus.send_message(
                        "agy:lead", f"concurrent-{scope}", caller_spec=caller_a, mode="app",
                        window_title="Origin", no_flash=True, wait_timeout=0,
                        new_conversation=(scope == "new"), idempotency_key=f"key-concurrent-{scope}",
                    ))
                except Exception as exc:
                    errors.append(exc)

            with mock.patch.object(adapters, "_run", side_effect=_slow_exec):
                t1 = threading.Thread(target=_worker)
                t2 = threading.Thread(target=_worker)
                t1.start()
                self.assertTrue(entered.wait(timeout=3.0))
                t2.start()
                t2.join(timeout=3.0)
                release.set()
                t1.join(timeout=3.0)

            self.assertEqual(errors, [])
            self.assertEqual(len(results), 2)
            self.assertEqual(bg_count(), 1)
            self.assertEqual(sum(1 for r in results if r.get("deduplicated") is True), 1)
            self.assertEqual(results[0]["sendId"], results[1]["sendId"])
            if scope == "new":
                self.assertEqual(results[0]["conversationId"], results[1]["conversationId"])
                self.assertEqual(results[0]["messageId"], results[1]["messageId"])
                self.assertEqual(len(conversations.list_conversations()), convs_before + 1)

    def test_stable_prepared_dispatch_crash_persistence_boundaries_and_negative_controls(self):
        """P0 派单实收后落盘间隙退出恢复回归：覆盖真实持久化边界故障注入、启动恢复、
        原回复提取、仅投一次，以及外部同文与非原发起方归属阴性对照。"""
        from tests.test_r10_routing_conversations import _agy_planner_row

        caller = f"codex:{self.thread}"
        stranger = "codex:33333333-3333-4333-8333-333333333333"
        old_settle = os.environ.get("SYNAPSE_SETTLE_SECONDS")
        os.environ["SYNAPSE_SETTLE_SECONDS"] = "0.02"
        self.addCleanup(
            lambda: os.environ.pop("SYNAPSE_SETTLE_SECONDS", None)
            if old_settle is None else os.environ.__setitem__("SYNAPSE_SETTLE_SECONDS", old_settle)
        )

        def bg_count() -> int:
            return sum(cmd[1] == "bg-send" for cmd in self.commands)

        # 边界 1：wake_caller 返回 receiptVerified=True 后、_record_send_message 处中断退出
        self.commands.clear()
        self.reply, self.suffix = "submit_unconfirmed_skylight_cleared", ""
        prep1 = bus.prepare(caller, "agy:lead", "crash-after-wake", wake_mode="app", no_flash=True, return_via="inline")
        k1 = prep1["task"]
        arg1 = {
            "from": caller, "to": "agy:lead", "mode": "app", "window": "Origin",
            "noFlash": True, "waitTimeoutSeconds": 0, "task": k1, "text": prep1["marker"] + "crash-after-wake",
        }
        verified_before_exit = {}

        def _stop_at_record(desc, text, rec_obj, *a, **kw):
            verified_before_exit.update(rec_obj)
            raise SystemExit(77)

        with self.assertRaises(SystemExit) as cm1:
            with mock.patch.object(bus, "_record_send_message", side_effect=_stop_at_record):
                _run_mcp("synapse_send", arg1)
        self.assertEqual(cm1.exception.code, 77)
        self.assertTrue(verified_before_exit.get("receiptVerified"))
        durable1 = bus.load_task(k1)
        self.assertTrue(isinstance(durable1.get("dispatchDelivery"), dict) and durable1["dispatchDelivery"].get("submitObserved"))
        self.assertNotIn("inFlightAttempt", durable1)

        step1 = 1 + max((r["step_index"] for r in adapters.AGYTargetAdapter._read_rows(self.log)), default=0)
        _append_jsonl(self.log, _agy_planner_row(step1, "ok-boundary-1"))
        bus.recover_tasks(source="startup")
        # 归属阴性对照：非原发起方禁止 confirm / result / send
        with self.assertRaisesRegex(PermissionError, "wrong_owner"):
            bus.confirm(k1, caller_spec=stranger, no_launch=True)
        with self.assertRaisesRegex(PermissionError, "wrong_owner"):
            bus.result_of(k1, caller_spec=stranger, wait_seconds=1)
        with self.assertRaisesRegex(PermissionError, "wrong_owner"):
            bus.send_message("agy:lead", arg1["text"], caller_spec=stranger, task_id=k1, mode="app", window_title="Origin", no_flash=True)

        conf1 = bus.confirm(k1, caller_spec=caller, no_launch=True)
        self.assertEqual(conf1["status"], "watching")
        res1 = bus.result_of(k1, caller_spec=caller, wait_seconds=1)
        self.assertEqual(res1["text"], "ok-boundary-1")
        self.assertEqual(res1["deliveryState"], "returned_inline")
        dup1 = _run_mcp("synapse_send", arg1)["data"]
        self.assertTrue(dup1["deduplicated"])
        self.assertEqual(bg_count(), 1)

        # 边界 2：在原子落盘 dispatchDelivery（os.replace）前退出 -> 原 inFlightAttempt 完好保留，启动恢复自动收敛并可取原回复
        self.commands.clear()
        self.reply, self.suffix = "submit_unconfirmed_skylight_cleared", ""
        prep2 = bus.prepare(caller, "agy:lead", "crash-before-replace", wake_mode="app", no_flash=True, return_via="inline")
        k2 = prep2["task"]
        arg2 = {
            "from": caller, "to": "agy:lead", "mode": "app", "window": "Origin",
            "noFlash": True, "waitTimeoutSeconds": 0, "task": k2, "text": prep2["marker"] + "crash-before-replace",
        }
        orig_replace = os.replace
        tpath2 = str(bus.task_folder(k2) / "task.json")

        def _crash_on_dispatch_replace(src_p, dst_p):
            if str(dst_p) == tpath2:
                try:
                    cand = json.loads(Path(src_p).read_text(encoding="utf-8"))
                    if isinstance(cand, dict) and isinstance(cand.get("dispatchDelivery"), dict):
                        raise SystemExit(78)
                except SystemExit:
                    raise
                except Exception:
                    pass
            return orig_replace(src_p, dst_p)

        with self.assertRaises(SystemExit) as cm2:
            with mock.patch.object(os, "replace", side_effect=_crash_on_dispatch_replace):
                _run_mcp("synapse_send", arg2)
        self.assertEqual(cm2.exception.code, 78)
        durable2 = bus.load_task(k2)
        self.assertIsInstance(durable2.get("inFlightAttempt"), dict)
        self.assertTrue(durable2["inFlightAttempt"].get("submitObserved"))
        self.assertNotIn("dispatchDelivery", durable2)

        step2 = 1 + max((r["step_index"] for r in adapters.AGYTargetAdapter._read_rows(self.log)), default=0)
        _append_jsonl(self.log, _agy_planner_row(step2, "ok-boundary-2"))
        rec2 = bus.recover_tasks(source="startup")
        self.assertIn(k2, rec2["convergedReceipts"])
        with self.assertRaisesRegex(PermissionError, "wrong_owner"):
            bus.result_of(k2, caller_spec=stranger, wait_seconds=1)
        conf2 = bus.confirm(k2, caller_spec=caller, no_launch=True)
        self.assertEqual(conf2["status"], "watching")
        res2 = bus.result_of(k2, caller_spec=caller, wait_seconds=1)
        self.assertEqual(res2["text"], "ok-boundary-2")
        self.assertEqual(res2["deliveryState"], "returned_inline")
        dup2 = _run_mcp("synapse_send", arg2)["data"]
        self.assertTrue(dup2["deduplicated"])
        self.assertEqual(bg_count(), 1)

        # 阴性对照 1：从未由 Synapse 投递的 prepared 任务出现外部同文，恢复与 confirm 均不得认领
        self.commands.clear()
        prep_ext = bus.prepare(caller, "agy:lead", "external-forged-body", wake_mode="app", no_flash=True, return_via="inline")
        k_ext = prep_ext["task"]
        step_ext = self._append(prep_ext["marker"] + "external-forged-body")
        _append_jsonl(self.log, _agy_planner_row(step_ext + 1, "forged-reply"))
        rec_ext = bus.recover_tasks(source="startup")
        self.assertNotIn(k_ext, rec_ext["convergedReceipts"])
        with self.assertRaisesRegex(ValueError, "unsent_prepared_task_not_dispatched_by_synapse"):
            bus.confirm(k_ext, caller_spec=caller, no_launch=True)
        with self.assertRaisesRegex(ValueError, "no_confirmed_receipt"):
            bus.result_of(k_ext, caller_spec=caller, wait_seconds=1)
        self.assertEqual(bg_count(), 0)

        # 阴性对照 2：无提交证明（rpc_response_lost, submitObserved=False）后出现外部同文，绝不误认实收
        self.commands.clear()
        self.reply, self.suffix = "rpc_response_lost", None
        prep_unp = bus.prepare(caller, "agy:lead", "unproven-crash-body", wake_mode="app", no_flash=True, return_via="inline")
        k_unp = prep_unp["task"]
        unp_res = _run_mcp("synapse_send", {
            "from": caller, "to": "agy:lead", "mode": "app", "window": "Origin",
            "noFlash": True, "waitTimeoutSeconds": 0, "task": k_unp, "text": prep_unp["marker"] + "unproven-crash-body",
        })["data"]
        self.assertEqual(unp_res["deliveryState"], "submitted_unconfirmed")
        self.assertFalse(unp_res["submitObserved"])
        step_unp = self._append(prep_unp["marker"] + "unproven-crash-body")
        _append_jsonl(self.log, _agy_planner_row(step_unp + 1, "unproven-reply"))
        rec_unp = bus.recover_tasks(source="startup")
        self.assertNotIn(k_unp, rec_unp["convergedReceipts"])
        with self.assertRaisesRegex(ValueError, "dispatch_submitted_unconfirmed|no_confirmed_receipt"):
            bus.result_of(k_unp, caller_spec=caller, wait_seconds=1)
        self.assertEqual(bg_count(), 1)
