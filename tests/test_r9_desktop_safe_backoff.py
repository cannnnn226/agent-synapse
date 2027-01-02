"""R9 桌面安全退避与实收归属回归测试：覆盖写前退避防错投、禁止未发送误认领、清理本次在途与保留未知态守卫。"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from synapse import adapters, bus, cli, receipt as receipt_mod, terminal_bg
from tests._dispatch_fixture import mark_fixture_dispatched
from tests import test_full_matrix_coverage as matrix_fx
from tests.test_synapse import _zcode_insert_assistant, _zcode_insert_user


FORBIDDEN_GUI_OPS = {"wait-idle", "draft-check", "focus", "click", "paste", "key"}
_mcp_call = matrix_fx._mcp_call
_sample_session = matrix_fx._sample_session


def _read_inflight(synapse_home: Path) -> dict[str, Any]:
    path = synapse_home / "receipt_inflight.json"
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


class TestR9DesktopSafeBackoffAndReceiptOwnership(unittest.TestCase):
    def setUp(self) -> None:
        self.fx = matrix_fx.TestFullMatrixCoverage()
        self.fx.setUp()
        self.addCleanup(self.fx.tearDown)
        self.fx._seed_auth_sessions()
        self.fake_gui = str(self.fx.root / "fake-synapse-gui")
        Path(self.fake_gui).write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(self.fake_gui, 0o700)
        p_timeout = mock.patch.dict(os.environ, {"SYNAPSE_RECEIPT_TIMEOUT": "0"})
        p_gui = mock.patch.object(adapters, "find_gui_bin", return_value=self.fake_gui)
        p_timeout.start()
        p_gui.start()
        self.addCleanup(p_timeout.stop)
        self.addCleanup(p_gui.stop)

    def _run_wake_task(
        self,
        caller_agent: str,
        caller_session: str,
        *,
        window: str = "Alpha",
        no_flash: bool = False,
        group_id: str = "",
    ) -> dict[str, Any]:
        if group_id:
            p1 = bus.prepare(
                f"{caller_agent}:{caller_session}",
                "zcode:sess-zcode-other",
                "member-1",
                caller_window=window,
                wake_mode="app",
                no_flash=no_flash,
                group_id=group_id,
                group_size=2,
            )
            p2 = bus.prepare(
                f"{caller_agent}:{caller_session}",
                "zcode:sess-zcode-other",
                "member-2",
                caller_window=window,
                wake_mode="app",
                no_flash=no_flash,
                group_id=group_id,
                group_size=2,
            )
            t1, t2 = p1["task"], p2["task"]
            for idx, tid in enumerate((t1, t2), start=1):
                rec = bus.load_task(tid)
                rec.update({"event": "stop", "binding": {"anchor": idx}, "replySequence": idx + 1})
                bus.save_task(rec, "done")
            bus._record_barrier_member_and_maybe_wake(bus.load_task(t1), member_status="done")
            bus._record_barrier_member_and_maybe_wake(bus.load_task(t2), member_status="done")
            return {"head": t1, "task": t2, "state": bus.load_task(t2)}

        prep = bus.prepare(
            f"{caller_agent}:{caller_session}",
            "zcode:sess-zcode-other",
            "dispatch-body",
            caller_window=window,
            wake_mode="app",
            no_flash=no_flash,
        )
        _zcode_insert_user(self.fx.zcode_db, "sess-zcode-other", "u1", 1, prep["marker"] + "dispatch-body")
        mark_fixture_dispatched(prep, "dispatch-body")
        bus.confirm(prep["task"], no_launch=True)
        _zcode_insert_assistant(self.fx.zcode_db, "sess-zcode-other", "a1", "u1", 2, text="done-ok")
        bus.watch(prep["task"], settle_map={"stop": 0.005, "error": 0.005, "interrupted": 0.005})
        return {"task": prep["task"], "state": bus.load_task(prep["task"])}

    def test_desktop_failure_paths_never_fall_through_cli_mcp_wake_and_retry(self) -> None:
        """所有共享 GUI 编辑器失败路径在有无 --no-flash、有无会话名、显式 --window 与二次尝试下均写前退避，零切窗零写入零提交。"""
        cases = [
            ("cli", "agy", False, "preflight_shared_editor_non_atomic_submit", True),
            ("cli", "agy", False, "no_composer_found", True),
            ("cli", "agy", False, "no_ax_windows", True),
            ("cli", "agy", False, "preflight_react_requires_active_window", True),
            ("cli", "agy", True, "no_composer_found", True),
            ("mcp", "agy", False, "preflight_shared_editor_non_atomic_submit", True),
            ("mcp", "agy", False, "no_composer_found", True),
            ("mcp", "agy", False, "no_ax_windows", True),
            ("mcp", "agy", False, "preflight_react_requires_active_window", True),
            ("wake", "agy", False, "preflight_shared_editor_non_atomic_submit", True),
            ("wake", "agy", False, "no_composer_found", True),
            ("wake", "agy", False, "no_ax_windows", True),
            ("wake", "agy", False, "preflight_react_requires_active_window", True),
            ("cli", "zcode", False, "no_composer_found", True),
            ("cli", "zcode", False, "no_composer_found", False),
            ("cli", "codex", False, "no_composer_found", True),
            ("cli", "claude", False, "no_composer_found", True),
            ("cli", "claude", False, "no_ax_windows", True),
        ]
        for entry, agent, no_flash, detail, known_title in cases:
            with self.subTest(entry=entry, agent=agent, no_flash=no_flash, detail=detail, known_title=known_title):
                sess = _sample_session(agent)
                dst = f"{agent}:{sess}"
                window = "ZCode Matrix" if agent == "zcode" else "Alpha"
                with sqlite3.connect(self.fx.zcode_db) as db:
                    db.execute("UPDATE session SET title=? WHERE id=?", ("ZCode Matrix" if known_title else None, _sample_session("zcode")))
                    db.execute("DELETE FROM message WHERE session_id='sess-zcode-other'")
                    db.execute("DELETE FROM part WHERE session_id='sess-zcode-other'")
                    db.commit()

                events: list[str] = []
                cmds: list[list[str]] = []

                def fake_run(cmd: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
                    op = cmd[1]
                    events.append(op)
                    cmds.append(list(cmd))
                    if op in FORBIDDEN_GUI_OPS or "--allow-flash" in cmd:
                        raise AssertionError(f"forbidden non-atomic fallback command: {cmd}")
                    self.assertEqual(op, "bg-send")
                    return subprocess.CompletedProcess(cmd, 1, json.dumps({"ok": False, "action": "bg-send", "detail": detail}), "")

                with mock.patch.object(adapters, "_run", side_effect=fake_run), \
                     mock.patch.object(adapters, "send_macos_notification", return_value=True):
                    if entry == "cli":
                        args = ["send", "--to", dst, "--mode", "app", "--window", window, "--text", "intended"]
                        if no_flash:
                            args.append("--no-flash")
                        res = cli.main(args)
                    elif entry == "mcp":
                        resp = _mcp_call("synapse_send", {"to": dst, "mode": "app", "window": window, "text": "intended", "noFlash": no_flash})
                        self.assertFalse(resp["isError"])
                        res = resp["data"]
                    else:
                        run_info = self._run_wake_task(agent, sess, window=window, no_flash=no_flash)
                        res = run_info["state"]

                    self.assertEqual(events, ["bg-send"])
                    self.assertEqual(res["deliveryState"], "deferred")
                    self.assertFalse(res["receiptVerified"])
                    self.assertEqual(res["receiptDetail"], detail)
                    self.assertNotIn("receiptBaseline", res)
                    self.assertEqual(_read_inflight(self.fx.synapse_home), {})

                    # 二次尝试：不可重试退避不重发且保持 deferred；可重试退避仍只走 bg-send 写前退避、零前台切窗、零 inflight 残留
                    if entry == "wake":
                        retry_res = bus.wake_retry(run_info["task"])
                        self.assertEqual(retry_res["deliveryState"], "deferred")
                        self.assertFalse(retry_res["receiptVerified"])
                        self.assertEqual(retry_res["receiptDetail"], detail)
                        self.assertEqual(_read_inflight(self.fx.synapse_home), {})
                        if detail == "preflight_shared_editor_non_atomic_submit":
                            self.assertFalse(retry_res["autoResendAllowed"])
                            self.assertEqual(events, ["bg-send"])
                        else:
                            self.assertTrue(retry_res["autoResendAllowed"])
                            self.assertEqual(events, ["bg-send", "bg-send"])

    def test_confirmed_pre_send_never_claims_external_same_body_single_and_group_and_recovery(self) -> None:
        """确凿写前退避在外部同文写入原会话后，wake-retry / 诊断 / 重启恢复在单任务与 Barrier 组下均不得认领，且兼容清理历史脏水位。"""
        sess = _sample_session("agy")
        step_counter = 20

        for idx, (detail, is_group) in enumerate([
            ("preflight_shared_editor_non_atomic_submit", False),
            ("preflight_shared_editor_non_atomic_submit", True),
            ("no_composer_found", False),
            ("no_composer_found", True),
            ("no_ax_windows", False),
            ("preflight_react_requires_active_window", True),
        ]):
            with self.subTest(detail=detail, is_group=is_group):
                with sqlite3.connect(self.fx.zcode_db) as db:
                    db.execute("DELETE FROM message WHERE session_id='sess-zcode-other'")
                    db.execute("DELETE FROM part WHERE session_id='sess-zcode-other'")
                    db.commit()
                calls: list[list[str]] = []

                def fake_bg(cmd: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
                    calls.append(list(cmd))
                    self.assertEqual(cmd[1], "bg-send")
                    self.assertNotIn("--allow-flash", cmd)
                    return subprocess.CompletedProcess(cmd, 1, json.dumps({"ok": False, "action": "bg-send", "detail": detail}), "")

                with mock.patch.object(adapters, "_run", side_effect=fake_bg), \
                     mock.patch.object(adapters, "send_macos_notification", return_value=True):
                    gid = f"grp-r9-{idx}" if is_group else ""
                    info = self._run_wake_task("agy", sess, window="Alpha", no_flash=False, group_id=gid)
                    tid = info["task"]
                    state = info["state"]
                    self.assertEqual(state["deliveryState"], "deferred")
                    self.assertEqual(state.get("deliveryPhase"), "deferred_pre_send")
                    self.assertNotIn("receiptBaseline", state)
                    self.assertEqual(_read_inflight(self.fx.synapse_home), {})

                    # 外部往原会话写入完全相同的正文
                    step_counter += 1
                    self.fx._append_auth_message("agy", sess, step_counter, state["lastWakeMessage"])

                    # 只读诊断绝不误判为 recheck_ready
                    diag = bus.diagnose_task_recovery(bus.load_task(tid), bus.task_folder(tid))
                    self.assertNotEqual(diag["state"], "recheck_ready")
                    self.assertFalse(diag["canAutoRecover"])

                    # wake_retry 与 recover_tasks 均绝不认领外部同文
                    recheck_cli = bus.wake_retry(tid)
                    self.assertFalse(recheck_cli["receiptVerified"])
                    self.assertEqual(recheck_cli["deliveryState"], "deferred")
                    self.assertEqual(recheck_cli["receiptDetail"], detail)
                    self.assertNotEqual(recheck_cli.get("wakeIssue"), "auto_resend_blocked_unknown_state")

                    rec_summary = bus.recover_tasks(source="startup")
                    self.assertNotIn(tid, rec_summary["convergedReceipts"])
                    after = bus.load_task(tid)
                    self.assertFalse(after["receiptVerified"])
                    self.assertEqual(after["deliveryState"], "deferred")
                    self.assertFalse((self.fx.synapse_home / "receipt_claims.json").exists())
                    self.assertEqual(_read_inflight(self.fx.synapse_home), {})

                    if is_group:
                        gview = bus.group_status(gid)
                        self.assertFalse(gview["woken"])
                        self.assertFalse(gview["wakeDelivered"])
                        self.assertFalse(gview["receiptVerified"])
                        self.assertEqual(gview["deliveryState"], "deferred")
                        self.assertEqual(bus.load_task(info["head"])["status"], "barrier_waiting")

        # 历史 R7/R8 落盘形态：task.json 中残留 receiptBaseline + sendAttemptedAt，但 deliveryState=deferred 且 detail=preflight_shared_editor_non_atomic_submit
        legacy_base = receipt_mod.capture_session_baseline("agy", sess, adapters)
        legacy_tid = "9" * 32
        ldir = bus.dispatches_root() / legacy_tid
        ldir.mkdir(parents=True, exist_ok=True)
        os.chmod(ldir, 0o700)
        legacy_msg = "legacy-pre-send-body"
        bus.save_task(
            {
                "task": legacy_tid,
                "callerAgent": "agy",
                "callerSession": sess,
                "targetAgent": "zcode",
                "targetSession": "sess-zcode-other",
                "wakeMode": "app",
                "callerApp": "Antigravity",
                "callerWindow": "Alpha",
                "event": "stop",
                "binding": {"anchor": 1},
                "replySequence": 2,
                "lastWakeMessage": legacy_msg,
                "detail": "preflight_shared_editor_non_atomic_submit",
                "deliveryState": "deferred",
                "deliveryPhase": "send_attempted",
                "sendAttemptedAt": 1700000000,
                "receiptBaseline": legacy_base,
                "receiptVerified": False,
                "receiptDetail": "preflight_shared_editor_non_atomic_submit",
                "autoResendAllowed": False,
            },
            "not_queued",
        )
        step_counter += 1
        self.fx._append_auth_message("agy", sess, step_counter, legacy_msg)
        self.assertNotEqual(bus.diagnose_task_recovery(bus.load_task(legacy_tid), ldir)["state"], "recheck_ready")
        leg_res = bus.wake_retry(legacy_tid)
        self.assertFalse(leg_res["receiptVerified"])
        self.assertEqual(leg_res["deliveryState"], "deferred")
        self.assertEqual(leg_res["receiptDetail"], "preflight_shared_editor_non_atomic_submit")
        self.assertFalse(leg_res["autoResendAllowed"])
        self.assertNotIn("receiptBaseline", bus.load_task(legacy_tid))
        self.assertFalse((self.fx.synapse_home / "receipt_claims.json").exists())

        # 通知失败带 _notify_failed 后缀时仍精确识别为写前退避，不认领外部同文
        with sqlite3.connect(self.fx.zcode_db) as db:
            db.execute("DELETE FROM message WHERE session_id='sess-zcode-other'")
            db.execute("DELETE FROM part WHERE session_id='sess-zcode-other'")
            db.commit()
        with mock.patch.object(
            adapters,
            "_run",
            return_value=subprocess.CompletedProcess(
                ["gui"], 1, json.dumps({"ok": False, "detail": "preflight_shared_editor_non_atomic_submit"}), ""
            ),
        ), mock.patch.object(adapters, "send_macos_notification", return_value=False):
            nf_info = self._run_wake_task("agy", sess, window="Alpha", no_flash=False)
            nf_tid = nf_info["task"]
            step_counter += 1
            self.fx._append_auth_message("agy", sess, step_counter, nf_info["state"]["lastWakeMessage"])
            nf_recheck = bus.wake_retry(nf_tid)
        self.assertFalse(nf_recheck["receiptVerified"])
        self.assertEqual(nf_recheck["deliveryState"], "deferred")
        self.assertEqual(nf_recheck["receiptDetail"], "preflight_shared_editor_non_atomic_submit")
        self.assertEqual(_read_inflight(self.fx.synapse_home), {})

    def test_defer_first_does_not_poison_subsequent_native_receipt_all_agents(self) -> None:
        """先桌面写前退避、后同文改走原生 CLI/队列，不残留 inflight 且正常唯一实收；无回执保持未确认；不支持绑定不外发。"""
        step_no = 30
        for agent in ("codex", "agy", "claude"):
            sess = _sample_session(agent)
            dst = f"{agent}:{sess}"
            for scenario in ("normal", "exit-only", "defer-preflight-shared", "defer-no-composer", "defer-no-ax", "defer-react"):
                with self.subTest(agent=agent, scenario=scenario):
                    body = f"r9-native-{agent}-{scenario}"
                    if scenario.startswith("defer-"):
                        detail_map = {
                            "defer-preflight-shared": "preflight_shared_editor_non_atomic_submit",
                            "defer-no-composer": "no_composer_found",
                            "defer-no-ax": "no_ax_windows",
                            "defer-react": "preflight_react_requires_active_window",
                        }
                        det = detail_map[scenario]
                        with mock.patch.object(
                            adapters,
                            "_run",
                            return_value=subprocess.CompletedProcess(["gui"], 1, json.dumps({"ok": False, "detail": det}), ""),
                        ), mock.patch.object(adapters, "send_macos_notification", return_value=True):
                            prior = cli.main(["send", "--to", dst, "--mode", "app", "--window", "Alpha", "--text", body])
                        self.assertEqual(prior["deliveryState"], "deferred")
                        self.assertEqual(prior["receiptDetail"], det)
                        self.assertFalse(prior["receiptVerified"])
                        self.assertEqual(_read_inflight(self.fx.synapse_home), {})

                    calls: list[str] = []

                    def fake_native(cmd: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
                        nonlocal step_no
                        calls.append(cmd[1])
                        if cmd[1] == "app-server":
                            return subprocess.CompletedProcess(cmd, 0, "", "")
                        if agent == "codex":
                            self.assertEqual(cmd[1:], ["queue", "--thread", sess, "--message", body, "--resume"])
                        elif agent == "agy":
                            self.assertEqual(cmd[1:], ["--conversation", sess, "--print", body])
                        elif agent == "claude":
                            self.assertEqual(cmd[1:], ["--resume", sess, "-p", body])
                        if scenario != "exit-only":
                            step_no += 1
                            self.fx._append_auth_message(agent, sess, step_no, body)
                        stdout = f"Queued message ee000008-0000-4000-8000-000000000000 for thread {sess}\n" if agent == "codex" else ""
                        return subprocess.CompletedProcess(cmd, 0, stdout, "")

                    with mock.patch.object(adapters.shutil, "which", return_value=self.fake_gui), \
                         mock.patch.object(adapters, "_run", side_effect=fake_native), \
                         mock.patch.object(adapters, "send_macos_notification", return_value=True):
                        res = cli.main(["send", "--to", dst, "--mode", "cli", "--text", body])

                    if scenario == "exit-only":
                        self.assertFalse(res["receiptVerified"])
                        expected_state = "queued" if agent == "codex" else "submitted_unconfirmed"
                        self.assertEqual(res["deliveryState"], expected_state)
                        # 清理 exit-only 留下的在途记录前先验证它确实保留了守卫
                        self.assertEqual(len(_read_inflight(self.fx.synapse_home)), 1)
                        (self.fx.synapse_home / "receipt_inflight.json").unlink()
                    else:
                        self.assertTrue(res["receiptVerified"], res)
                        self.assertEqual(res["deliveryState"], "delivered_verified")
                        self.assertEqual(res["receiptDetail"], "authoritative_session_event_verified")
                        self.assertEqual(_read_inflight(self.fx.synapse_home), {})

        # 不支持原生 CLI 会话绑定的宿主：零外发、无 inflight 残留
        for agent in ("gemini", "cursor", "windsurf", "zcode", "opencode"):
            with self.subTest(unsupported_agent=agent):
                calls: list[list[str]] = []
                with mock.patch.object(adapters, "_run", side_effect=lambda c, timeout=30: calls.append(c)), \
                     mock.patch.object(adapters, "send_macos_notification", return_value=True) as notify, \
                     mock.patch.object(adapters.bound_session_mod, "deliver_to_bound_session") as bound:
                    res = cli.main(["send", "--to", f"{agent}:{_sample_session(agent)}", "--mode", "cli", "--text", "no-cli"])
                self.assertEqual(calls, [])
                bound.assert_not_called()
                if agent == "opencode":
                    # 显式 CLI 只能开新任务。原会话不能改由 HTTP 投递或重试。
                    self.assertEqual(res["deliveryState"], "rejected")
                    self.assertEqual(res["status"], "not_queued")
                    self.assertEqual(res["issue"], "cli_session_binding_unsupported")
                    self.assertEqual(res["receiptDetail"], res["issue"])
                    self.assertIs(res["autoResendAllowed"], False)
                    self.assertIs(res["submitObserved"], False)
                    notify.assert_not_called()
                else:
                    self.assertEqual(res["deliveryState"], "deferred")
                self.assertIs(res["receiptVerified"], False)
                self.assertEqual(_read_inflight(self.fx.synapse_home), {})

    def test_unknown_state_and_concurrent_guards_preserved_and_selective_inflight_cleanup(self) -> None:
        """超时/已有写入/丢回执的防重发和唯一性守卫不可解除；后续写前退避只清理本次拥有的未发送记录，保留其他未知态在途。"""
        sess = _sample_session("agy")
        dst = f"agy:{sess}"
        body = "same-body-unknown-guard"

        # 1) 请求 A（bg_send 超时 -> submitted_unconfirmed）留下在途记录 A
        def fake_timeout(cmd: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
            raise subprocess.TimeoutExpired(cmd, timeout)

        with mock.patch.object(adapters, "_run", side_effect=fake_timeout), \
             mock.patch.object(adapters, "send_macos_notification", return_value=True):
            res_a = cli.main(["send", "--to", dst, "--mode", "app", "--window", "Alpha", "--text", body])
        self.assertEqual(res_a["deliveryState"], "submitted_unconfirmed")
        self.assertFalse(res_a["autoResendAllowed"])
        inflight_after_a = _read_inflight(self.fx.synapse_home)
        self.assertEqual(len(inflight_after_a), 1)
        claim_a = next(iter(inflight_after_a.keys()))
        token_a = inflight_after_a[claim_a].get("attemptToken")
        self.assertTrue(token_a)

        # 错误 attempt_token 绝不能撤销已有记录
        self.assertFalse(receipt_mod.unregister_inflight(claim_a, attempt_token="wrong-token"))
        self.assertIn(claim_a, _read_inflight(self.fx.synapse_home))

        # 2) 请求 B（同文桌面写前退避）只撤回自己，完整保留请求 A 的在途记录
        with mock.patch.object(
            adapters,
            "_run",
            return_value=subprocess.CompletedProcess(["gui"], 1, json.dumps({"ok": False, "detail": "preflight_shared_editor_non_atomic_submit"}), ""),
        ), mock.patch.object(adapters, "send_macos_notification", return_value=True):
            res_b = _mcp_call("synapse_send", {"to": dst, "mode": "app", "window": "Alpha", "text": body})["data"]
        self.assertEqual(res_b["deliveryState"], "deferred")
        inflight_after_b = _read_inflight(self.fx.synapse_home)
        self.assertEqual(list(inflight_after_b.keys()), [claim_a])

        # 3) 请求 C（同文原生 CLI 落地 1 条消息）：由于 A 仍在途，唯一性守卫必须拦截为 ambiguous_concurrent_or_serial_receipt
        def fake_agy_cli(cmd: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
            self.fx._append_auth_message("agy", sess, 80, body)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(adapters.shutil, "which", return_value=self.fake_gui), \
             mock.patch.object(adapters, "_run", side_effect=fake_agy_cli), \
             mock.patch.object(adapters, "send_macos_notification", return_value=True):
            res_c = cli.main(["send", "--to", dst, "--mode", "cli", "--text", body])
        self.assertFalse(res_c["receiptVerified"])
        self.assertEqual(res_c["deliveryState"], "submitted_unconfirmed")
        self.assertEqual(res_c["receiptDetail"], "ambiguous_concurrent_or_serial_receipt")

        # 4) 同文真实并发：两条原生 CLI 请求同时在途，落地 1 条消息 -> 双方都保持未确认（ambiguous）
        (self.fx.synapse_home / "receipt_inflight.json").unlink()
        conc_body = "real-concurrent-native-body"
        barrier = threading.Barrier(2)
        results: list[dict[str, Any]] = []
        once_lock = threading.Lock()
        wrote = {"done": False}

        def fake_conc(cmd: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
            barrier.wait(timeout=5)
            with once_lock:
                if not wrote["done"]:
                    self.fx._append_auth_message("agy", sess, 81, conc_body)
                    wrote["done"] = True
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(adapters.shutil, "which", return_value=self.fake_gui), \
             mock.patch.object(adapters, "_run", side_effect=fake_conc), \
             mock.patch.object(adapters, "send_macos_notification", return_value=True):
            t1 = threading.Thread(target=lambda: results.append(cli.main(["send", "--to", dst, "--mode", "cli", "--text", conc_body])))
            t2 = threading.Thread(target=lambda: results.append(_mcp_call("synapse_send", {"to": dst, "mode": "cli", "text": conc_body})["data"]))
            t1.start(); t2.start(); t1.join(); t2.join()
        self.assertEqual(len(results), 2)
        self.assertTrue(all(not r["receiptVerified"] for r in results))
        self.assertTrue(all(r["receiptDetail"] == "ambiguous_concurrent_or_serial_receipt" for r in results))

        # 5) 未知态任务（bg_send_timeout）防重发守卫不解除，迟到实收落地后可通过 wake_retry 正常只读收敛
        (self.fx.synapse_home / "receipt_inflight.json").unlink()
        with sqlite3.connect(self.fx.zcode_db) as db:
            db.execute("DELETE FROM message WHERE session_id='sess-zcode-other'")
            db.execute("DELETE FROM part WHERE session_id='sess-zcode-other'")
            db.commit()
        timeout_calls: list[list[str]] = []

        def fake_timeout_once(cmd: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
            timeout_calls.append(list(cmd))
            raise subprocess.TimeoutExpired(cmd, timeout)

        with mock.patch.object(adapters, "_run", side_effect=fake_timeout_once), \
             mock.patch.object(adapters, "send_macos_notification", return_value=True):
            to_info = self._run_wake_task("agy", sess, window="Alpha", no_flash=False)
            to_tid = to_info["task"]
            self.assertEqual(to_info["state"]["deliveryState"], "submitted_unconfirmed")
            self.assertFalse(to_info["state"]["autoResendAllowed"])
            self.assertIn("receiptBaseline", to_info["state"])
            self.assertEqual(len(timeout_calls), 1)
            # 5) R10-FIX：无驱动提交证明的 bg_send_timeout 绝不认领目标会话中可能来自外部的同文消息且禁止重发
            still_unconf = bus.wake_retry(to_tid)
            self.assertFalse(still_unconf["receiptVerified"])
            self.assertEqual(len(timeout_calls), 1)
            self.fx._append_auth_message("agy", sess, 82, to_info["state"]["lastWakeMessage"])
            unproven = bus.wake_retry(to_tid)
            self.assertFalse(unproven["receiptVerified"])
            self.assertEqual(unproven["deliveryState"], "submitted_unconfirmed")
            self.assertEqual(unproven["receiptDetail"], "unproven_submit_cannot_claim_external_match")
            self.assertEqual(len(timeout_calls), 1)

        # 对照：经真实驱动提交（submit_unconfirmed_skylight_cleared）迟到实收仍可正常只读收敛且零重发
        with sqlite3.connect(self.fx.zcode_db) as db:
            db.execute("DELETE FROM message WHERE session_id='sess-zcode-other'")
            db.execute("DELETE FROM part WHERE session_id='sess-zcode-other'")
            db.commit()
        with mock.patch.object(
            adapters, "_run",
            return_value=subprocess.CompletedProcess([], 1, stdout=json.dumps({"ok": False, "detail": "submit_unconfirmed_skylight_cleared"}), stderr=""),
        ), mock.patch.object(adapters, "send_macos_notification", return_value=True):
            real_info = self._run_wake_task("agy", sess, window="Alpha", no_flash=False)
            real_tid = real_info["task"]
            self.assertEqual(real_info["state"]["deliveryState"], "submitted_unconfirmed")
            self.fx._append_auth_message("agy", sess, 83, real_info["state"]["lastWakeMessage"])
            converged = bus.wake_retry(real_tid)
            self.assertTrue(converged["receiptVerified"])
            self.assertEqual(converged["deliveryState"], "delivered_verified")
            self.assertEqual(converged["receiptDetail"], "late_authoritative_session_event_verified")

    def test_tui_unknown_host_safe_backoff_and_verifiable_tui_and_preflight_preserved(self) -> None:
        """未知 TUI 终端不跌入前台粘贴；可验证 TUI 后台与 --dry-run / --no-submit 通道保留完好。"""
        sess = _sample_session("claude")
        dst = f"claude:{sess}"

        # 1) 未知第三方终端带 --window 且未带 --no-flash -> 写前退避，零前台命令，零 inflight 残留
        with mock.patch.object(adapters, "_run", side_effect=AssertionError("must not invoke gui fallback")), \
             mock.patch.object(adapters, "send_macos_notification", return_value=True):
            res_unk = cli.main(["send", "--to", dst, "--mode", "tui", "--app", "CustomTerm", "--window", "Alpha", "--text", "hello"])
        self.assertEqual(res_unk["deliveryState"], "deferred")
        self.assertEqual(res_unk["receiptDetail"], "terminal_bg_unsupported_host")
        self.assertFalse(res_unk["receiptVerified"])
        self.assertEqual(_read_inflight(self.fx.synapse_home), {})

        # 2) 可验证 TUI（WezTerm）：先遇到草稿写前退避（清 inflight），草稿清空后同文再次发送正常实收
        tui_body = "wezterm-safe-after-draft"
        with mock.patch.object(
            terminal_bg,
            "background_send_terminal",
            return_value={"ok": False, "safetyBlock": True, "detail": "terminal_draft_not_empty"},
        ), mock.patch.object(adapters, "send_macos_notification", return_value=True):
            r_draft = cli.main(["send", "--to", dst, "--mode", "tui", "--app", "WezTerm", "--pane", "7", "--text", tui_body])
        self.assertEqual(r_draft["status"], "deferred_draft")
        self.assertEqual(r_draft["deliveryState"], "deferred")
        self.assertEqual(_read_inflight(self.fx.synapse_home), {})

        def fake_wez_ok(app_name: str, task: dict[str, Any], message: str) -> dict[str, Any]:
            self.fx._append_auth_message("claude", sess, 90, message)
            return {"ok": True, "driver": "wezterm", "paneId": "7", "detail": "wezterm_pane_sent_verified"}

        with mock.patch.object(terminal_bg, "background_send_terminal", side_effect=fake_wez_ok):
            r_ok = cli.main(["send", "--to", dst, "--mode", "tui", "--app", "WezTerm", "--pane", "7", "--text", tui_body])
        self.assertTrue(r_ok["receiptVerified"])
        self.assertEqual(r_ok["deliveryState"], "delivered_verified")
        self.assertEqual(r_ok["wakeChannel"], "tui_bg_wezterm")
        self.assertEqual(_read_inflight(self.fx.synapse_home), {})

        # 3) 只读预检 --dry-run 与 --no-submit 经 CLI gui 入口完整透传保留
        seen_gui_args: list[list[str]] = []

        def fake_exec(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
            seen_gui_args.append(list(cmd))
            flag = "--dry-run" if "--dry-run" in cmd else "--no-submit"
            det = "dry_run_ready:composer=AXTextArea" if flag == "--dry-run" else "tier1_no_submit_verified:len=4,cleaned=true"
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True, "detail": det}), "")

        with mock.patch.object(cli.subprocess, "run", side_effect=fake_exec):
            for flag in ("--dry-run", "--no-submit"):
                with self.assertRaises(SystemExit) as cm:
                    cli.main(["gui", "bg-send", "--app", "Editor", "--window", "Alpha", "--text", "test", flag])
                self.assertEqual(cm.exception.code, 0)
        self.assertEqual(len(seen_gui_args), 2)
        self.assertIn("--dry-run", seen_gui_args[0])
        self.assertIn("--no-submit", seen_gui_args[1])


if __name__ == "__main__":
    unittest.main()
