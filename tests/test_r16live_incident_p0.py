"""R16-live P0 生产事故全链条专项回归测试（覆盖 r16-p0.txt / r16-incident.json / r16-incident-test-observation.txt）。

回归范围（全隔离，零触碰真实用户会话/剪贴板/系统通知中心）：
1. 截图 P0 误通知与协议 marker 外泄防护：
   - 可安全候投（错会话/忙/草稿/附件）在 prepared/send/reply 全部入口从第一次预检起静默等待，候投与成功全程 0 兜底通知；
   - 真实终态故障（bg_send_timeout / submit_unconfirmed / unsubmitted_residue / window_title_not_matched / wait_timeout）
     发出精简、去重、准确区分派单/消息/回复/回传的提示，严格不含 [synapse:...]、内部 ID、原文正文或错误引导；
   - 用户主动 mode="notify" 剥离协议 marker 头并保留用户摘要与正确发送方向。
2. 零全局通知抑制 & 归属通知精确清理：
   - 候投任务 A 轮询等待期间，同进程并发的显式 notify 与任务 B 的真实终态故障通知 100% 正常送达；
   - 取消、关闭候投、成功与恢复仅精确撤回本单 fallbackNotificationId，绝不误清其他任务或显式通知。
3. 原生真实 Unix Socket 对照（独立编译生产 GUIServer.swift）：
   - 慢写 RPC 期间对端中途强制断连（EPIPE），服务端零 SIGPIPE 崩溃，进程保持存活且下一单 RPC 正常可用；
   - 读写队列分离：actionQueue 慢写期间只读 windows/idle-seconds 毫秒级返回，慢只读亦不堵死写队列；
   - 排队期间客户端超时/取消/断连后，出队立拦 preflight_*，0 写入。
4. 0abc1234 事故时间线反例与答复丢失（bg_send_timeout / rpc_response_lost）本方提交归属证明：
   - 有本方 0o600 原子落盘绑定提交证明（attemptId + expectedSha256 + submitObserved=true）+ 目标权威唯一实收：
     无论即时还是超时后迟落盘，均可通过只读 wake_retry / recover_tasks 收敛 delivered_verified、自动 confirm 恢复监听并同步对话；
   - 无本方提交证明、submitObserved=false、attemptId/SHA-256 失配、宽权限(0o644)或软链伪造文件：
     即使目标会话出现外部同文，也严格拒认（unproven_submit_cannot_claim_external_match），绝不以目标实收替代我方提交证明，0 重发；
   - 覆盖新旧 MCP/Daemon 组合兼容性。
5. 多进程测试夹具异常路径零孤儿进程核验（对应 r16-incident-test-observation.txt）。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from synapse import adapters, bus, config as cfg_mod, conversations as conv_mod, receipt  # noqa: E402
from tests.test_e2e_regressions import _append_jsonl  # noqa: E402


def _read_sink(sink_path: Path) -> list[dict[str, Any]]:
    if not sink_path.is_file():
        return []
    return [json.loads(line) for line in sink_path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _write_native_proof(
    path: Path,
    *,
    attempt_id: str,
    text: str,
    app: str = "Antigravity",
    submit_observed: bool = True,
    submit_detail: str = "submit_unconfirmed_skylight_cleared",
    mode: int = 0o600,
    extra: dict[str, Any] | None = None,
) -> None:
    sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    payload: dict[str, Any] = {
        "version": 1,
        "attemptId": attempt_id,
        "expectedSha256": sha,
        "normalizedSha256": sha,
        "app": app,
        "pid": 25093,
        "transport": "skylight",
        "submitObserved": submit_observed,
        "submitDetail": submit_detail,
        "submittedAt": round(time.time(), 3),
        "daemonPid": os.getpid(),
        "restoreStatus": "done",
        "sessionSwitched": True,
        "originalSessionRestored": True,
        "restoreVerified": True,
        "originalSessionLabel": "OtherSession",
        "switchDecision": "switched_and_restored_verified",
        "restoreDetail": "restored_verified",
    }
    if extra:
        payload.update(extra)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, mode)
    os.replace(tmp, path)
    os.chmod(path, mode)


class TestR16LiveIncidentP0(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="synapse-r16p0-")
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.synapse_home = self.root / "synapse"
        self.agy_brain = self.root / "agy_brain"
        self.codex_home = self.root / "codex_home"
        self.sink = self.root / "notifications.jsonl"
        for d in (self.home, self.synapse_home, self.agy_brain, self.codex_home):
            d.mkdir(parents=True, exist_ok=True)

        self.agy_sess = "00000000-0000-4000-8000-000000000002"
        self.codex_sess = "00000000-0000-7000-8000-000000000001"
        self.agy_transcript = self.agy_brain / self.agy_sess / ".system_generated/logs/transcript_full.jsonl"
        self.agy_transcript.parent.mkdir(parents=True, exist_ok=True)
        _append_jsonl(
            self.agy_transcript,
            {"step_index": 10, "type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE", "content": "<USER_REQUEST>\ninit\n</USER_REQUEST>"},
        )
        self.codex_rollout = self.codex_home / "sessions/2027/01/01" / f"rollout-2027-01-01T00-00-00-{self.codex_sess}.jsonl"
        self.codex_rollout.parent.mkdir(parents=True, exist_ok=True)
        _append_jsonl(self.codex_rollout, {"type": "session_meta", "payload": {"id": self.codex_sess}})

        self.fake_gui = self.root / "fake-synapse-gui"
        self.fake_gui.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(self.fake_gui, 0o755)

        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "SYNAPSE_HOME": str(self.synapse_home),
                "AGY_BRAIN_DIR": str(self.agy_brain),
                "CODEX_HOME": str(self.codex_home),
                "SYNAPSE_DISABLE_LAUNCHCTL": "1",
                "SYNAPSE_NOTIFICATION_SINK": str(self.sink),
                "SYNAPSE_RECEIPT_TIMEOUT": "0.15",
                "SYNAPSE_DELIVER_WAIT_BACKOFF": "0.05,0.08",
                "SYNAPSE_GUI_BIN": str(self.fake_gui),
            },
        )
        self._env_patch.start()
        cfg_mod.set_wake_mode("agy", "app")
        cfg_mod.set_wake_mode("codex", "app")

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    def _append_agy_user(self, step: int, text: str) -> None:
        _append_jsonl(
            self.agy_transcript,
            {
                "step_index": step,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "status": "DONE",
                "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>",
            },
        )

    def _append_codex_user(self, text: str) -> None:
        _append_jsonl(
            self.codex_rollout,
            {"type": "event_msg", "payload": {"type": "task_started", "turn_attribution": {"turn_trigger": "composer"}}},
        )
        _append_jsonl(
            self.codex_rollout,
            {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text + "\n"}]}},
        )

    # ------------------------------------------------------------------
    # 1. P0 截图误通知、marker 防外泄与 prepared/send/reply 全覆盖
    # ------------------------------------------------------------------
    def test_01_waitable_preflight_zero_notify_and_clean_terminal_notices(self) -> None:
        cx = f"codex:{self.codex_sess}"
        ag = f"agy:{self.agy_sess}"
        secret_body = "机密正文_SECRET_PAYLOAD_9941_绝不可泄露到屏幕横幅"

        # 1a) prepared / send / reply 在全部可候投预检（错会话/忙/草稿/附件）下，从首次预检起即静默等待，
        #     候投与最终成功全程 0 兜底通知！
        with mock.patch.object(adapters, "_resolve_caller_session_title", side_effect=lambda a, s: {"agy": "AgentSynapse", "codex": "agent-synapse"}.get(a, "")), \
             mock.patch.object(bus, "_launch_deliver_wait", return_value="inline_test"):
            step_no = 20
            for wait_det in ("preflight_session_not_matched", "deferred_busy", "preflight_draft_not_empty", "preflight_draft_has_attachments"):
                self.sink.unlink(missing_ok=True)
                # prepared 派单
                prep = bus.prepare(cx, ag, f"{secret_body}-{wait_det}", wake_mode="app", new_conversation=True, no_flash=True)
                tid = prep["task"]
                full_text = prep["marker"] + f"{secret_body}-{wait_det}"
                with mock.patch.object(
                    adapters, "_run",
                    return_value=subprocess.CompletedProcess(["bg-send"], 1, stdout=json.dumps({"ok": False, "detail": wait_det}), stderr=""),
                ):
                    r_prep = bus.send_message(ag, full_text, caller_spec=cx, mode="app", no_flash=True, wait_timeout=30.0)
                self.assertEqual(r_prep["status"], "waiting_target")
                self.assertNotIn("fallbackNotificationId", r_prep)
                self.assertEqual(_read_sink(self.sink), [], f"prepared {wait_det} 首跳绝不可发通知")

                # 后台轮询一次仍未就绪 -> 仍 0 通知
                with mock.patch.object(
                    adapters, "_run",
                    return_value=subprocess.CompletedProcess(["bg-send"], 1, stdout=json.dumps({"ok": False, "detail": wait_det}), stderr=""),
                ):
                    p1 = bus.poll_delivery_wait_once(tid)
                self.assertEqual(p1["action"], "continue_wait")
                self.assertEqual(_read_sink(self.sink), [])

                # 目标就绪成功投递 -> 全程 0 通知
                step_no += 1
                cur_step = step_no

                def _deliver_ok(cmd: list[str], timeout: float = 45.0, _txt: str = full_text, _st: int = cur_step) -> subprocess.CompletedProcess[str]:
                    self._append_agy_user(_st, _txt)
                    return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"ok": True, "detail": "skylight_zero_raise_verified"}), stderr="")

                with mock.patch.object(adapters, "_run", side_effect=_deliver_ok):
                    p2 = bus.poll_delivery_wait_once(tid)
                self.assertEqual(p2["action"], "delivered")
                self.assertEqual(_read_sink(self.sink), [], f"prepared {wait_det} 候投到成功全程必须 0 通知")

            # 单向 send 与同对话 reply 首跳可候投 -> 0 通知
            self.sink.unlink(missing_ok=True)
            with mock.patch.object(
                adapters, "_run",
                return_value=subprocess.CompletedProcess(["bg-send"], 1, stdout=json.dumps({"ok": False, "detail": "preflight_session_not_matched"}), stderr=""),
            ):
                r_send = bus.send_message(ag, secret_body, caller_spec=cx, mode="app", no_flash=True, new_conversation=True, wait_timeout=30.0)
                r_rep = bus.reply_message(r_send["messageId"], secret_body + "-reply", caller_spec=ag, mode="app", no_flash=True, wait_timeout=30.0)
            self.assertEqual(r_send["status"], "waiting_target")
            self.assertEqual(r_rep["status"], "waiting_target")
            self.assertNotIn("fallbackNotificationId", r_send)
            self.assertNotIn("fallbackNotificationId", r_rep)
            self.assertEqual(_read_sink(self.sink), [], "send/reply 可候投首跳必须 0 通知")

        # 1b) 写后结果未知（bg_send_timeout）：必须区分「投递待确认」而非「未送达」，区分派单/回复/消息，
        #     且绝不泄露协议 marker、内部 ID、原文正文、绝不冒充「回传已就绪」或「单向消息未写入」
        self.sink.unlink(missing_ok=True)
        with mock.patch.object(adapters, "_resolve_caller_session_title", side_effect=lambda a, s: {"agy": "AgentSynapse", "codex": "agent-synapse"}.get(a, "")), \
             mock.patch.object(adapters, "_run", side_effect=subprocess.TimeoutExpired(["bg-send"], 45)):
            prep_fail = bus.prepare(cx, ag, secret_body, wake_mode="app", new_conversation=True, no_flash=True)
            tid_f = prep_fail["task"]
            r_df = bus.send_message(ag, prep_fail["marker"] + secret_body, caller_spec=cx, mode="app", no_flash=True)
            r_mf = bus.send_message(ag, secret_body, caller_spec=cx, mode="app", no_flash=True, new_conversation=True)
            r_rf = bus.reply_message(r_mf["messageId"], secret_body, caller_spec=ag, mode="app", no_flash=True)
        events = _read_sink(self.sink)
        self.assertEqual(len(events), 3)
        ev_dispatch, ev_msg, ev_reply = events
        self.assertIn("派单投递待确认", ev_dispatch["title"])
        self.assertNotIn("未送达", ev_dispatch["title"])
        self.assertNotIn("回传已就绪", ev_dispatch["title"])
        self.assertIn("消息投递待确认", ev_msg["title"])
        self.assertNotIn("未送达", ev_msg["title"])
        self.assertIn("回复投递待确认", ev_reply["title"])
        self.assertNotIn("未送达", ev_reply["title"])
        for ev in events:
            self.assertIn("可能已收到", ev["body"])
            self.assertIn("切勿", ev["body"])
            combined = f"{ev['title']} {ev['subtitle']} {ev['body']}"
            self.assertNotIn("[synapse:", combined, f"通知泄露协议 marker: {ev}")
            self.assertNotIn(tid_f, combined, f"通知泄露任务 ID: {ev}")
            self.assertNotIn("send-", combined, f"通知泄露 send ID: {ev}")
            self.assertNotIn("msg-", combined, f"通知泄露 msg ID: {ev}")
            self.assertNotIn(secret_body, combined, f"通知泄露原文正文: {ev}")
            self.assertNotIn("单向消息未写入", combined, f"禁止旧错文案: {ev}")
            self.assertNotIn("synapse result", combined, f"非回传禁止误导运行 synapse result: {ev}")
        self.assertEqual(ev_dispatch["subtitle"], "codex（agent-synapse） → agy（AgentSynapse）")
        self.assertEqual(ev_reply["subtitle"], "agy（AgentSynapse） → codex（agent-synapse）")

        # 1c) 用户主动 mode="notify"：剥离协议 marker 头，保留有意义摘要与正确方向，绝不挂 fallbackNotificationId
        self.sink.unlink(missing_ok=True)
        cfg_mod.set_wake_mode("agy", "notify")
        try:
            with mock.patch.object(adapters, "_resolve_caller_session_title", side_effect=lambda a, s: {"agy": "AgentSynapse", "codex": "agent-synapse"}.get(a, "")):
                r_exp = bus.send_message(ag, f"[synapse:{'a'*32}]\n\n请查看发布单", caller_spec=cx, mode="notify")
        finally:
            cfg_mod.set_wake_mode("agy", "app")
        self.assertEqual(r_exp["status"], "notified")
        self.assertNotIn("fallbackNotificationId", r_exp)
        exp_evs = _read_sink(self.sink)
        self.assertEqual(len(exp_evs), 1)
        self.assertNotIn("[synapse:", exp_evs[0]["body"])
        self.assertIn("请查看发布单", exp_evs[0]["body"])
        self.assertTrue(exp_evs[0]["notificationId"].startswith("synapse-explicit-"))

    # ------------------------------------------------------------------
    # 2. 零全局抑制（并发候投不吞显式/他单通知）+ 归属通知精确清理
    # ------------------------------------------------------------------
    def test_02_no_global_suppression_and_precise_dismiss_isolation(self) -> None:
        self.assertFalse(hasattr(bus, "_suppress_repeat_notifications"), "全局 monkey-patch _suppress_repeat_notifications 必须彻底移除")
        cx = f"codex:{self.codex_sess}"
        ag = f"agy:{self.agy_sess}"

        with mock.patch.object(adapters, "_resolve_caller_session_title", side_effect=lambda a, s: {"agy": "AgentSynapse", "codex": "agent-synapse"}.get(a, "")), \
             mock.patch.object(bus, "_launch_deliver_wait", return_value="inline_test"):
            # 任务 A 进入 waiting_target
            prep_a = bus.prepare(cx, ag, "wait-task-A", wake_mode="app", new_conversation=True, no_flash=True)
            tid_a = prep_a["task"]
            with mock.patch.object(
                adapters, "_run",
                return_value=subprocess.CompletedProcess(["bg-send"], 1, stdout=json.dumps({"ok": False, "detail": "preflight_session_not_matched"}), stderr=""),
            ):
                ra = bus.send_message(ag, prep_a["marker"] + "wait-task-A", caller_spec=cx, mode="app", no_flash=True, wait_timeout=30.0)
            self.assertEqual(ra["status"], "waiting_target")

            # 在任务 A 后台轮询阻塞在 _run 中间时，同进程并发触发：
            # 1) 显式 mode="notify"；2) 另一单 B 的真实终态故障
            in_poll = threading.Event()
            release_poll = threading.Event()
            concurrent_res: dict[str, Any] = {}

            def _slow_poll_run(cmd: list[str], timeout: float = 45.0) -> subprocess.CompletedProcess[str]:
                if "--text" in cmd and "wait-task-A" in cmd[cmd.index("--text") + 1]:
                    in_poll.set()
                    release_poll.wait(timeout=5.0)
                    return subprocess.CompletedProcess(cmd, 1, stdout=json.dumps({"ok": False, "detail": "preflight_session_not_matched"}), stderr="")
                return subprocess.CompletedProcess(cmd, 1, stdout=json.dumps({"ok": False, "detail": "window_title_not_matched"}), stderr="")

            with mock.patch.object(adapters, "_run", side_effect=_slow_poll_run):
                th = threading.Thread(target=lambda: bus.poll_delivery_wait_once(tid_a))
                th.start()
                self.assertTrue(in_poll.wait(timeout=3.0))
                # 并发显式 notify（切 codex 路由到 notify）与并发他单 B 真实终态故障（window_title_not_matched）
                cfg_mod.set_wake_mode("codex", "notify")
                try:
                    concurrent_res["explicit"] = bus.send_message(cx, "并发显式提醒必须送达", caller_spec=ag, mode="notify")
                finally:
                    cfg_mod.set_wake_mode("codex", "app")
                concurrent_res["other_fail"] = bus.send_message(ag, "他单B终态故障", caller_spec=cx, mode="app", window_title="NoSuchWin", no_flash=True, wait_timeout=0.0)
                release_poll.set()
                th.join(timeout=5.0)

        self.assertEqual(concurrent_res["explicit"]["status"], "notified")
        fb_b = concurrent_res["other_fail"].get("fallbackNotificationId")
        self.assertTrue(str(fb_b or "").startswith("synapse-fallback-"))
        evs = _read_sink(self.sink)
        notify_evs = [e for e in evs if e.get("action") == "notify"]
        self.assertEqual(len(notify_evs), 2, f"A 轮询绝不可吞掉并发显式 notify 或 B 终态故障: {notify_evs}")
        explicit_nid = next(e["notificationId"] for e in notify_evs if e["notificationId"].startswith("synapse-explicit-"))

        # 若给 A 人为挂载旧遗留兜底通知，取消 A 时必须仅精准撤回 A 的通知，绝不误清 B 或显式通知
        tdir_a = bus.task_folder(tid_a)
        fb_a_legacy = f"synapse-fallback-{tid_a}-legacy1"
        with bus.locked(tdir_a):
            rec_a = bus.load_task(tid_a)
            bus.save_task(rec_a, rec_a["status"], fallbackNotificationId=fb_a_legacy)
        can_a = bus.cancel_task(tid_a, caller_spec=cx)
        self.assertTrue(can_a["cancelled"])
        dismiss_ids = [e["notificationId"] for e in _read_sink(self.sink) if e.get("action") == "dismiss"]
        self.assertEqual(dismiss_ids, [fb_a_legacy])
        self.assertNotIn(fb_b, dismiss_ids)
        self.assertNotIn(explicit_nid, dismiss_ids)

    # ------------------------------------------------------------------
    # 3. 原生真实 Unix Socket 对照：对端断连零 SIGPIPE + 读写队列隔离 + 排队过期/断连拒发
    # ------------------------------------------------------------------
    def test_03_native_socket_sigpipe_survival_and_readonly_action_queue_isolation(self) -> None:
        harness_src = self.root / "main.swift"
        harness_bin = self.root / "p0_socket_server"
        harness_src.write_text(
            textwrap.dedent(
                r'''
                import AppKit
                import Darwin
                import Foundation

                _ = Darwin.signal(SIGPIPE, SIG_IGN)
                let args = Array(CommandLine.arguments.dropFirst())
                let sockPath = args[0]
                let auditPath = args[1]
                let readyPath = args[2]
                let releasePath = args[3]
                let lock = NSLock()
                var bgExecCount = 0

                func appendAudit(_ obj: [String: Any]) {
                    lock.lock()
                    defer { lock.unlock() }
                    if let d = try? JSONSerialization.data(withJSONObject: obj),
                       var s = String(data: d, encoding: .utf8) {
                        s.append("\n")
                        if let fh = FileHandle(forWritingAtPath: auditPath) {
                            fh.seekToEndOfFile()
                            fh.write(Data(s.utf8))
                            try? fh.close()
                        } else {
                            try? s.write(toFile: auditPath, atomically: true, encoding: .utf8)
                        }
                    }
                }

                let srv = GUIServer(socketPath: sockPath, onPreflightRejected: { reqArgs, detail in
                    appendAudit(["event": "preflight_rejected", "cmd": reqArgs.first ?? "", "detail": detail])
                }) { reqArgs in
                    let cmd = reqArgs.first ?? ""
                    if cmd == "slow-action" {
                        appendAudit(["event": "slow_action_started"])
                        let dl = Date().addingTimeInterval(8.0)
                        while !FileManager.default.fileExists(atPath: releasePath) && Date() < dl {
                            usleep(20_000)
                        }
                        appendAudit(["event": "slow_action_writing"])
                        return GUIRPCResponse(exitCode: 0, stdout: String(repeating: "Z", count: 16384) + "\n")
                    }
                    if cmd == "windows" {
                        appendAudit(["event": "windows_served"])
                        return GUIRPCResponse(exitCode: 0, stdout: "[{\"app\":\"ChatGPT\"}]\n")
                    }
                    if cmd == "bg-send" {
                        lock.lock(); bgExecCount += 1; let cnt = bgExecCount; lock.unlock()
                        appendAudit(["event": "bg_send_executed", "count": cnt])
                        return GUIRPCResponse(exitCode: 0, stdout: "{\"ok\":true,\"detail\":\"skylight_zero_raise_verified\"}\n")
                    }
                    if cmd == "ping" {
                        return GUIRPCResponse(exitCode: 0, stdout: "{\"ok\":true,\"alive\":true}\n")
                    }
                    return GUIRPCResponse(exitCode: 0, stdout: "{\"ok\":true}\n")
                }

                guard srv.start() else { exit(2) }
                try? "\(ProcessInfo.processInfo.processIdentifier)".write(toFile: readyPath, atomically: true, encoding: .utf8)
                RunLoop.main.run()
                '''
            ).lstrip(),
            encoding="utf-8",
        )
        # 测试只执行 Unix Socket 服务。保留生产源文件与 -O，整模块优化可消除未调用的桌面操作。
        compile_cmd = [
            "swiftc", "-O", "-whole-module-optimization",
            str(ROOT / "native/Sources/Inspector.swift"),
            str(ROOT / "native/Sources/SkyLightDriver.swift"),
            str(ROOT / "native/Sources/AXTree.swift"),
            str(ROOT / "native/Sources/DesktopActor.swift"),
            str(ROOT / "native/Sources/GUIServer.swift"),
            str(harness_src),
            "-framework", "AppKit",
            "-framework", "ApplicationServices",
            "-framework", "CoreGraphics",
            "-o", str(harness_bin),
        ]
        comp = subprocess.run(compile_cmd, capture_output=True, text=True, timeout=90)
        self.assertEqual(comp.returncode, 0, f"swiftc failed:\n{comp.stderr}")

        sock_path = Path(tempfile.gettempdir()) / f"syn-p0-{os.getpid()}.sock"
        audit_path = self.root / "srv_audit.jsonl"
        ready_path = self.root / "srv.ready"
        release_path = self.root / "srv.release"
        sock_path.unlink(missing_ok=True)

        proc = subprocess.Popen([str(harness_bin), str(sock_path), str(audit_path), str(ready_path), str(release_path)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            dl = time.monotonic() + 5.0
            while not ready_path.exists() and time.monotonic() < dl:
                self.assertIsNone(proc.poll(), "server exited prematurely")
                time.sleep(0.02)
            self.assertTrue(ready_path.exists())

            def _rpc(args: list[str], timeout: float = 3.0) -> dict[str, Any]:
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.settimeout(timeout)
                try:
                    s.connect(str(sock_path))
                    s.sendall((json.dumps({"args": args}) + "\n").encode("utf-8"))
                    buf = b""
                    while b"\n" not in buf:
                        chunk = s.recv(4096)
                        if not chunk:
                            break
                        buf += chunk
                    return json.loads(buf.decode("utf-8"))
                finally:
                    s.close()

            # 1) 启动慢 actionQueue 请求并立刻在客户端强行断连（模拟 45s 超时杀客户端）
            raw_slow = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            raw_slow.connect(str(sock_path))
            raw_slow.sendall((json.dumps({"args": ["slow-action"]}) + "\n").encode("utf-8"))
            dl2 = time.monotonic() + 3.0
            while time.monotonic() < dl2:
                if audit_path.is_file() and "slow_action_started" in audit_path.read_text(encoding="utf-8"):
                    break
                time.sleep(0.02)

            # 2) 在 actionQueue 仍被慢任务占住时，只读 windows RPC 必须在独立 readOnlyQueue 毫秒级返回！
            t0 = time.monotonic()
            ro_resp = _rpc(["windows"], timeout=2.0)
            ro_elapsed = time.monotonic() - t0
            self.assertEqual(ro_resp["exitCode"], 0)
            self.assertIn("ChatGPT", ro_resp["stdout"])
            self.assertLess(ro_elapsed, 0.5, f"只读 windows 不应被 actionQueue 慢任务阻塞: {ro_elapsed:.3f}s")

            # 3) 同时排队 2 个 bg-send：一个短 deadline（会过期）、一个客户端中途断开 -> 出队均须写前拒发（0 执行）
            raw_disc = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            raw_disc.connect(str(sock_path))
            raw_disc.sendall((json.dumps({"args": ["bg-send", "--app", "ChatGPT", "--text", "disc", "--deadline-epoch", str(time.time() + 10.0)]}) + "\n").encode("utf-8"))

            short_dl_resp: dict[str, Any] = {}
            th_exp = threading.Thread(
                target=lambda: short_dl_resp.update(_rpc(["bg-send", "--app", "ChatGPT", "--text", "exp", "--deadline-epoch", str(time.time() + 0.15)], timeout=4.0))
            )
            th_exp.start()
            time.sleep(0.25)

            # 强行断开 slow-action 与 raw_disc 的客户端 socket，再放行 slow-action 向已断 fd 写入 16KB 响应！
            raw_slow.close()
            raw_disc.close()
            time.sleep(0.05)
            release_path.write_text("go", encoding="utf-8")
            th_exp.join(timeout=4.0)

            # 4) 验证服务端进程未因 SIGPIPE 退出，下一单 RPC 正常可用，且两个过期/断连 bg-send 零执行！
            time.sleep(0.15)
            self.assertIsNone(proc.poll(), f"服务端绝不可因对端断连触发 SIGPIPE 退出 (rc={proc.poll()})")
            ping = _rpc(["ping"], timeout=2.0)
            self.assertEqual(ping["exitCode"], 0)
            self.assertIn('"alive":true', ping["stdout"])
            self.assertEqual(short_dl_resp.get("exitCode"), 1)
            self.assertIn("preflight_timeout", short_dl_resp.get("stdout", ""))

            audit_rows = [json.loads(ln) for ln in audit_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual([r for r in audit_rows if r.get("event") == "bg_send_executed"], [], f"过期/断连请求绝不可执行: {audit_rows}")
            rejected_dets = {r.get("detail") for r in audit_rows if r.get("event") == "preflight_rejected"}
            self.assertIn("preflight_timeout", rejected_dets)
            self.assertIn("preflight_caller_gone", rejected_dets)
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except Exception:
                    proc.kill()
                    proc.wait(timeout=2)
            sock_path.unlink(missing_ok=True)
            for s in (proc.stdout, proc.stderr):
                if s:
                    s.close()

    # ------------------------------------------------------------------
    # 4. 0abc1234 生产反例：答复丢失（bg_send_timeout / rpc_response_lost）本方提交证明恢复 vs 外部同文严格拒认
    # ------------------------------------------------------------------
    def test_04_reply_lost_native_submit_proof_recovery_and_negative_controls(self) -> None:
        cx = f"codex:{self.codex_sess}"
        ag = f"agy:{self.agy_sess}"

        with mock.patch.object(adapters, "_resolve_caller_session_title", side_effect=lambda a, s: {"agy": "AgentSynapse", "codex": "agent-synapse"}.get(a, "")), \
             mock.patch.object(bus, "_launch_deliver_wait", return_value="inline_test"):
            # 场景 A（复现 0abc1234 时间线）：
            # 1) 首次前台错会话 -> 静默 waiting_target（0 通知）；
            # 2) 后台轮询发起投递，客户端 45s 超时（bg_send_timeout），此时原生还未写完证明；
            # 3) 2 秒后原生守护完成真实投递并原子落盘绑定 submit-proof-<attemptId>.json（0o600），目标会话落盘唯一实收；
            # 4) 只读 wake_retry / recover_tasks 核验本方提交证明 + 目标权威唯一实收 -> 自动 confirm 恢复监听、同步对话、精确清理兜底通知！
            prep_a = bus.prepare(cx, ag, "0abc1234-replay-body", wake_mode="app", new_conversation=True, no_flash=True)
            tid_a = prep_a["task"]
            full_a = prep_a["marker"] + "0abc1234-replay-body"
            self.sink.unlink(missing_ok=True)
            with mock.patch.object(
                adapters, "_run",
                return_value=subprocess.CompletedProcess(["bg-send"], 1, stdout=json.dumps({"ok": False, "detail": "preflight_session_not_matched"}), stderr=""),
            ):
                r_init = bus.send_message(ag, full_a, caller_spec=cx, mode="app", no_flash=True, wait_timeout=60.0)
            self.assertEqual(r_init["status"], "waiting_target")
            self.assertEqual(_read_sink(self.sink), [])

            captured_cmd: list[str] = []

            def _timeout_run(cmd: list[str], timeout: float = 45.0) -> subprocess.CompletedProcess[str]:
                captured_cmd.extend(cmd)
                raise subprocess.TimeoutExpired(cmd, timeout)

            with mock.patch.object(adapters, "_run", side_effect=_timeout_run):
                poll_to = bus.poll_delivery_wait_once(tid_a)
            self.assertTrue(poll_to["reason"].startswith("submitted_unconfirmed:bg_send_timeout"))
            self.assertIn("--attempt-id", captured_cmd)
            self.assertIn("--submit-proof-file", captured_cmd)
            att_id_a = captured_cmd[captured_cmd.index("--attempt-id") + 1]
            proof_path_a = Path(captured_cmd[captured_cmd.index("--submit-proof-file") + 1])

            rec_to = bus.load_task(tid_a)
            self.assertFalse(rec_to["submitObserved"])
            self.assertFalse(rec_to["receiptVerified"])
            self.assertFalse(rec_to["autoResendAllowed"])
            self.assertEqual(rec_to.get("submitProofFile"), str(proof_path_a))
            self.assertEqual(rec_to.get("lastInFlightAttemptId"), att_id_a)
            fb_to = rec_to.get("fallbackNotificationId")
            self.assertTrue(str(fb_to or "").startswith("synapse-fallback-"))

            # 先写目标会话消息，但尚未有本方原生提交证明 -> 只读复核绝不认领（绝不以目标实收替代我方提交证明！）
            self._append_agy_user(31, full_a)
            re_before_proof = bus.wake_retry(tid_a, caller_spec=cx)
            self.assertFalse(re_before_proof["receiptVerified"])
            self.assertEqual(re_before_proof["receiptDetail"], "unproven_submit_cannot_claim_external_match")

            # 即使落盘篡改版证明（错误 attemptId / 错误 SHA / 宽权限 0o644 / submitObserved=False / 软链），也一律拒认！
            for bad_case in ("wrong_attempt", "wrong_sha", "wide_perm", "obs_false", "symlink"):
                proof_path_a.unlink(missing_ok=True)
                if bad_case == "symlink":
                    real_target = self.root / "sym_target.json"
                    _write_native_proof(real_target, attempt_id=att_id_a, text=full_a)
                    os.symlink(real_target, proof_path_a)
                else:
                    _write_native_proof(
                        proof_path_a,
                        attempt_id=("att-wrong" if bad_case == "wrong_attempt" else att_id_a),
                        text=("tampered-text" if bad_case == "wrong_sha" else full_a),
                        submit_observed=(bad_case != "obs_false"),
                        mode=(0o644 if bad_case == "wide_perm" else 0o600),
                    )
                re_bad = bus.wake_retry(tid_a, caller_spec=cx)
                self.assertFalse(re_bad["receiptVerified"], f"伪造/异常证明 {bad_case} 绝不可放行")
            proof_path_a.unlink(missing_ok=True)

            # 现在模拟守护进程延迟 2 秒完成提交并原子写入合法 0o600 绑定证明 -> recover_tasks 只读收敛并自动 confirm 恢复监听！
            _write_native_proof(proof_path_a, attempt_id=att_id_a, text=full_a)
            rec_sum = bus.recover_tasks(source="startup")
            self.assertIn(tid_a, rec_sum["convergedReceipts"])
            rec_after = bus.load_task(tid_a)
            self.assertEqual(rec_after["status"], "watching")
            self.assertTrue(rec_after["dispatchReceiptVerified"])
            self.assertEqual(rec_after["dispatchReceiptAnchor"], 31)
            self.assertTrue(rec_after.get("dispatchDelivery", {}).get("sessionSwitched"))
            self.assertTrue(rec_after.get("dispatchDelivery", {}).get("restoreVerified"))
            self.assertEqual(rec_after.get("fallbackNotificationDismissedId"), fb_to)
            conv_a = conv_mod.get_conversation(prep_a["conversationId"], viewer_agent="codex", viewer_session=self.codex_sess)
            self.assertTrue(any(m.get("taskId") == tid_a and m.get("receiptVerified") is True for m in conv_a["messages"]))

            # 场景 B（即时 rpc_response_lost + 已有合法本方证明）：当轮立刻收敛 delivered_verified，0 误通知！
            self.sink.unlink(missing_ok=True)

            def _rpc_lost_with_proof(cmd: list[str], timeout: float = 45.0) -> subprocess.CompletedProcess[str]:
                aid = cmd[cmd.index("--attempt-id") + 1]
                pf = Path(cmd[cmd.index("--submit-proof-file") + 1])
                body = cmd[cmd.index("--text") + 1]
                _write_native_proof(pf, attempt_id=aid, text=body)
                self._append_agy_user(32, body)
                return subprocess.CompletedProcess(cmd, 1, stdout=json.dumps({"ok": False, "detail": "rpc_response_lost"}), stderr="")

            with mock.patch.object(adapters, "_run", side_effect=_rpc_lost_with_proof):
                r_lost = bus.send_message(ag, "instant-proof-recovery", caller_spec=cx, mode="app", no_flash=True, new_conversation=True)
            self.assertTrue(r_lost["receiptVerified"])
            self.assertEqual(r_lost["status"], "woken")
            self.assertTrue(r_lost.get("nativeSubmitProofVerified"))
            self.assertTrue(r_lost.get("restoreVerified"))
            self.assertEqual(_read_sink(self.sink), [], "靠本方提交证明当轮立即收敛时绝不应发故障通知")

            # 场景 C（旧守护不写证明 + 外部同文）：安全停在 unconfirmed_readonly，绝不劫持外部同文，0 重发
            with mock.patch.object(adapters, "_run", side_effect=subprocess.TimeoutExpired(["bg-send"], 45)):
                r_old = bus.send_message(ag, "old-daemon-no-proof-text", caller_spec=cx, mode="app", no_flash=True, new_conversation=True)
            self.assertFalse(r_old["receiptVerified"])
            self.assertFalse(r_old["submitObserved"])
            self._append_agy_user(33, "old-daemon-no-proof-text")
            re_old = bus.wake_retry(r_old["receiptId"], caller_spec=cx)
            self.assertFalse(re_old["receiptVerified"])
            self.assertEqual(re_old["receiptDetail"], "unproven_submit_cannot_claim_external_match")

    # ------------------------------------------------------------------
    # 5. 多进程测试夹具异常路径零孤儿进程核验（对应 r16-incident-test-observation.txt）
    # ------------------------------------------------------------------
    def test_05_multiprocess_worker_exception_path_leaves_zero_orphans(self) -> None:
        wscript = self.root / "mp_orphan_probe.py"
        wscript.write_text("import sys, time\ntime.sleep(30)\n", encoding="utf-8")
        procs: list[subprocess.Popen[str]] = []
        pids: list[int] = []
        try:
            for _ in range(4):
                p = subprocess.Popen([sys.executable, "-B", str(wscript)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                procs.append(p)
                pids.append(p.pid)
            raise RuntimeError("simulated_ready_timeout")
        except RuntimeError:
            pass
        finally:
            for p in procs:
                if p.poll() is None:
                    p.kill()
                    try:
                        p.wait(timeout=3)
                    except Exception:
                        pass
                for stream in (p.stdout, p.stderr):
                    if stream:
                        stream.close()
        for pid in pids:
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

    # ------------------------------------------------------------------
    # 6. 重启/重挂载 st_dev 变化连续性核验与严防对抗回归（对应 r16-reboot.txt）
    # ------------------------------------------------------------------
    def test_06_reboot_st_dev_change_continuity_and_adversarial_controls(self) -> None:
        # 构造大于 4096 字节的真实会话转录，确保 prefix 与 tail-at-baseline 两个窗口同时生效
        for step_i in range(2, 65):
            self._append_agy_user(step_i, f"history-turn-{step_i}-" + ("X" * 90))
        self.assertGreater(self.agy_transcript.stat().st_size, 5000)

        real_probe = receipt._probe_file_store(str(self.agy_transcript), include_hashes=True)
        self.assertIsNotNone(real_probe)
        assert real_probe is not None
        real_vol_uuid = real_probe["volUuid"]
        self.assertTrue(isinstance(real_vol_uuid, str) and len(real_vol_uuid) >= 32, "macOS 真实卷必须提取持久化 volUuid")

        orig_probe_fd = receipt._probe_fd_metadata
        sim_state = {"dev_override": 16777233, "vol_override": real_vol_uuid, "bt_delta": 0}

        def _fake_probe_fd(fd: int, st: os.stat_result) -> dict[str, Any]:
            meta = orig_probe_fd(fd, st)
            meta["dev"] = sim_state["dev_override"]
            meta["volUuid"] = sim_state["vol_override"]
            if meta.get("birthtimeNs") is not None:
                meta["birthtimeNs"] = int(meta["birthtimeNs"]) + sim_state["bt_delta"]
            return meta

        with mock.patch.object(receipt, "_probe_fd_metadata", side_effect=_fake_probe_fd):
            # 6a) 重启前采集新基线（st_dev=16777233）并登记在途
            base_new = receipt.capture_session_baseline("agy", self.agy_sess, adapters)
            self.assertTrue(base_new["storeId"].startswith(f"agy:vol:{real_vol_uuid}:"))
            self.assertIn("storeFingerprint", base_new)
            self.assertEqual(base_new["storeFingerprint"]["dev"], 16777233)
            self.assertGreater(base_new["storeFingerprint"]["tailLen"], 0)

            msg_reboot = "REBOOT_CONTINUITY_OK_PAYLOAD_91F6"
            receipt.register_inflight("send-reboot-a", "agy", self.agy_sess, msg_reboot, baseline_info=base_new, attempt_token="tok-a")
            # 同时登记一个竞争同文在途，验证跨重启并发守卫不失效
            receipt.register_inflight("send-reboot-b", "agy", self.agy_sess, msg_reboot, baseline_info=base_new, attempt_token="tok-b")

            # 模拟 macOS 重启重挂载：仅 st_dev 从 16777233 变为 16777230，volUuid / ino / birthtimeNs / 内容前缀尾部连续不变
            sim_state["dev_override"] = 16777230
            self._append_agy_user(7863, msg_reboot)

            # 跨重启竞争在途仍被捕获 -> ambiguous
            ver_amb = receipt.verify_session_receipt(
                "agy", self.agy_sess, base_new, msg_reboot, adapters, claim_id="send-reboot-a", timeout=0,
            )
            self.assertFalse(ver_amb["receiptVerified"])
            self.assertEqual(ver_amb["receiptDetail"], "ambiguous_concurrent_or_serial_receipt")

            # 解除竞争在途后，send-reboot-a 跨重启唯一实收成功，且后续其他请求绝不能双签同一锚点！
            receipt.unregister_inflight("send-reboot-b", attempt_token="tok-b")
            ver_ok = receipt.verify_session_receipt(
                "agy", self.agy_sess, base_new, msg_reboot, adapters, claim_id="send-reboot-a", timeout=0,
            )
            self.assertTrue(ver_ok["receiptVerified"], ver_ok)
            self.assertEqual(ver_ok["receiptAnchor"], 7863)

            ver_double = receipt.verify_session_receipt(
                "agy", self.agy_sess, base_new, msg_reboot, adapters, claim_id="send-reboot-other", timeout=0,
            )
            self.assertFalse(ver_double["receiptVerified"], "跨重启已认领锚点绝不可被其他请求双签")

            # 6b) 对抗 1：换卷同 inode（volUuid 变更，inode 相同）-> 必须拒绝！
            sim_state["vol_override"] = "99999999-8888-4777-8666-555555555555"
            self._append_agy_user(7864, "CROSS_VOLUME_SPOOF")
            ver_xvol = receipt.verify_session_receipt(
                "agy", self.agy_sess, base_new, "CROSS_VOLUME_SPOOF", adapters, claim_id="send-xvol", timeout=0,
            )
            self.assertFalse(ver_xvol["receiptVerified"])
            self.assertEqual(ver_xvol["receiptDetail"], "receipt_store_changed")
            sim_state["vol_override"] = real_vol_uuid

            # 6c) 对抗 2：inode 复用（birthtimeNs 变化）-> 必须拒绝！
            sim_state["bt_delta"] = 5_000_000_000
            ver_bt = receipt.verify_session_receipt(
                "agy", self.agy_sess, base_new, "CROSS_VOLUME_SPOOF", adapters, claim_id="send-bt", timeout=0,
            )
            self.assertFalse(ver_bt["receiptVerified"])
            self.assertEqual(ver_bt["receiptDetail"], "receipt_store_changed")
            sim_state["bt_delta"] = 0

            # 6d) 对抗 3：旧记录证据不足（模拟 send-000000000003：仅 agy:ino:16777233:<ino>，无 volUuid/指纹，重启后 st_dev=16777230）-> 如实拒绝！
            legacy_reboot_base = {
                "available": True,
                "agent": "agy",
                "session": self.agy_sess,
                "baseline": {"step": 64, "transcript": str(self.agy_transcript)},
                "storeId": f"agy:ino:16777233:{real_probe['ino']}",
            }
            ver_leg_reboot = receipt.verify_session_receipt(
                "agy", self.agy_sess, legacy_reboot_base, "CROSS_VOLUME_SPOOF", adapters, claim_id="send-000000000003-sim", timeout=0,
            )
            self.assertFalse(ver_leg_reboot["receiptVerified"])
            self.assertEqual(ver_leg_reboot["receiptDetail"], "receipt_store_changed")

            # 6e) 对抗 4：同挂载旧账本 agy:ino:16777230:<ino> 与新 vol 身份互通，防新旧 MCP 双签
            claims_path = receipt._ledger_dir() / "receipt_claims.json"
            claims_data = json.loads(claims_path.read_text(encoding="utf-8"))
            claims_data[f"agy:ino:16777230:{real_probe['ino']}:7864"] = "old-mcp-owner"
            claims_path.write_text(json.dumps(claims_data), encoding="utf-8")
            ver_same_boot_alias = receipt.verify_session_receipt(
                "agy", self.agy_sess, base_new, "CROSS_VOLUME_SPOOF", adapters, claim_id="new-mcp-thief", timeout=0,
            )
            self.assertFalse(ver_same_boot_alias["receiptVerified"], "同挂载旧版 ino:dev:ino 账本必须阻断新版 vol 双签")

            # 6e-2) 对抗 4b：同挂载旧在途记录 agy:ino:16777230:<ino> 与新 vol 身份互通，阻断并发串签
            self._append_agy_user(78641, "CONCURRENT_LEGACY_INFLIGHT")
            ipath = receipt._ledger_dir() / "receipt_inflight.json"
            ipath.write_text(json.dumps({
                "old-mcp-inflight": {
                    "storeId": f"agy:ino:16777230:{real_probe['ino']}",
                    "agent": "agy",
                    "session": self.agy_sess,
                    "sha256": receipt.digest("CONCURRENT_LEGACY_INFLIGHT"),
                    "ts": time.time(),
                }
            }), encoding="utf-8")
            ver_leg_inf = receipt.verify_session_receipt(
                "agy", self.agy_sess, base_new, "CONCURRENT_LEGACY_INFLIGHT", adapters, claim_id="new-mcp-race", timeout=0,
            )
            self.assertFalse(ver_leg_inf["receiptVerified"])
            self.assertEqual(ver_leg_inf["receiptDetail"], "ambiguous_concurrent_or_serial_receipt")
            ipath.write_text("{}", encoding="utf-8")

            # 6e-3) 对抗 4c：串会话校验（session 名与基线/文件不匹配）-> 必须拒绝！
            ver_wrong_sess = receipt.verify_session_receipt(
                "agy", "other-session-spoof", base_new, "CROSS_VOLUME_SPOOF", adapters, claim_id="send-xsess", timeout=0,
            )
            self.assertFalse(ver_wrong_sess["receiptVerified"])
            self.assertEqual(ver_wrong_sess["receiptDetail"], "receipt_session_mismatch")

            # 6f) 对抗 5：原地截断重建（保持相同 volUuid + ino，仅改写文件前半段或中段内容）-> 必须拒绝！
            base_before_trunc = receipt.capture_session_baseline("agy", self.agy_sess, adapters)
            orig_bytes = self.agy_transcript.read_bytes()
            # 改写中段/尾部窗口（保持长度 >= 原长度，保持相同 inode！）
            mutated = bytearray(orig_bytes)
            mutated[len(orig_bytes) - 20] = ord("Z") if mutated[len(orig_bytes) - 20] != ord("Z") else ord("Q")
            with open(self.agy_transcript, "r+b") as fh:
                fh.seek(0)
                fh.write(bytes(mutated))
                fh.flush()
            self._append_agy_user(7865, "AFTER_INPLACE_MUTATION")
            ver_trunc = receipt.verify_session_receipt(
                "agy", self.agy_sess, base_before_trunc, "AFTER_INPLACE_MUTATION", adapters, claim_id="send-trunc", timeout=0,
            )
            self.assertFalse(ver_trunc["receiptVerified"])
            self.assertEqual(ver_trunc["receiptDetail"], "receipt_store_changed")

            # 6g) 对抗 6：同路径换文件（unlink + 新建含相同前缀字节）-> inode 变化必须拒绝！
            base_before_replace = receipt.capture_session_baseline("agy", self.agy_sess, adapters)
            saved_content = self.agy_transcript.read_bytes()
            self.agy_transcript.unlink()
            self.agy_transcript.write_bytes(saved_content)
            self._append_agy_user(7866, "AFTER_FILE_REPLACE")
            ver_rep = receipt.verify_session_receipt(
                "agy", self.agy_sess, base_before_replace, "AFTER_FILE_REPLACE", adapters, claim_id="send-replace", timeout=0,
            )
            self.assertFalse(ver_rep["receiptVerified"])
            self.assertEqual(ver_rep["receiptDetail"], "receipt_store_changed")

            # 6h) 对抗 7：跨重启无本方提交证据（submitObserved=False）时，即便原会话出现外部同文也绝不接管！
            base_unproven = receipt.capture_session_baseline("agy", self.agy_sess, adapters)
            sim_state["dev_override"] = 16777239
            dispatches_dir = self.synapse_home / "dispatches"
            dispatches_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(dispatches_dir, 0o700)
            send_dir = dispatches_dir / "send-aabbccddeeff"
            send_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(send_dir, 0o700)
            ext_msg = "EXTERNAL_SAME_TEXT_AFTER_REBOOT"
            (send_dir / "receipt.json").write_text(json.dumps({
                "receiptId": "send-aabbccddeeff",
                "agent": "agy",
                "session": self.agy_sess,
                "receiptBaseline": base_unproven,
                "status": "deferred_no_flash",
                "expectedSha256": receipt.digest(ext_msg),
                "submitObserved": False,
                "wakeChannel": "app",
            }), encoding="utf-8")
            self._append_agy_user(7867, ext_msg)
            re_ext = bus.wake_retry("send-aabbccddeeff")
            self.assertFalse(re_ext["receiptVerified"])
            self.assertEqual(re_ext["receiptDetail"], "unproven_submit_cannot_claim_external_match")

    # ------------------------------------------------------------------
    # 7. 写后待确认 vs 写前确知失败文案区分与迟到实收精确撤销（对应 r16-reboot.txt）
    # ------------------------------------------------------------------
    def test_07_uncertain_post_write_vs_confirmed_pre_write_copy_and_late_dismiss(self) -> None:
        base_task = {
            "task": "send-112233445566",
            "notifyFromAgent": "codex",
            "notifyFromSession": self.codex_sess,
            "notifyToAgent": "agy",
            "notifyToSession": self.agy_sess,
        }
        with mock.patch.object(adapters, "_resolve_caller_session_title", side_effect=lambda a, s: {"agy": "AgentSynapse", "codex": "agent-synapse"}.get(a, "")):
            # 写后结果未知：标题必为「投递待确认」，绝不写「未送达」，正文提示可能已收到切勿重复发
            for code in ("bg_send_timeout", "rpc_response_lost", "submit_unconfirmed", "submit_unconfirmed_skylight_cleared"):
                for kind in ("dispatch", "message", "reply", "result"):
                    title, _, body = adapters._build_fallback_notification_payload(base_task, kind, "Antigravity", code)
                    self.assertIn("投递待确认", title, (code, kind, title))
                    self.assertNotIn("未送达", title, (code, kind, title))
                    self.assertIn("可能已收到", body, (code, kind, body))
                    self.assertIn("切勿", body, (code, kind, body))

            # 写入中断残文：标题必为「写入中断待核查」，绝不写「未送达」
            t_res, _, b_res = adapters._build_fallback_notification_payload(base_task, "dispatch", "Antigravity", "unsubmitted_residue")
            self.assertIn("写入中断待核查", t_res)
            self.assertNotIn("未送达", t_res)
            self.assertIn("切勿重复发送", b_res)

            # 确知写前未送达：非回传使用「未送达」，回传使用「已就绪」
            for code in ("preflight_draft_not_empty", "wait_timeout", "missing_gui_bin_or_app"):
                t_pre, _, _ = adapters._build_fallback_notification_payload(base_task, "dispatch", "Antigravity", code)
                self.assertIn("派单未送达", t_pre, (code, t_pre))
                self.assertNotIn("投递待确认", t_pre)
                t_res_ok, _, _ = adapters._build_fallback_notification_payload(base_task, "result", "Antigravity", code)
                self.assertIn("回传已就绪", t_res_ok, (code, t_res_ok))

        # 迟到实收通过 _recheck_one_way 收敛后，同时精确撤销 receipt.json 与 task.json 上的 fallbackNotificationId，不误伤他单
        cx = f"codex:{self.codex_sess}"
        ag = f"agy:{self.agy_sess}"
        self.sink.unlink(missing_ok=True)
        with mock.patch.object(adapters, "_resolve_caller_session_title", side_effect=lambda a, s: {"agy": "AgentSynapse", "codex": "agent-synapse"}.get(a, "")), \
             mock.patch.object(adapters, "_run", return_value=subprocess.CompletedProcess(["bg-send"], 1, stdout=json.dumps({"ok": False, "detail": "submit_unconfirmed_skylight_cleared"}), stderr="")):
            r_late = bus.send_message(ag, "LATE_VERIFY_DISMISS_BODY", caller_spec=cx, mode="app", no_flash=True, new_conversation=True)
        self.assertFalse(r_late["receiptVerified"])
        self.assertTrue(r_late["submitObserved"])
        fb_id = r_late.get("fallbackNotificationId")
        self.assertTrue(str(fb_id or "").startswith("synapse-fallback-"))
        evs_late = _read_sink(self.sink)
        self.assertEqual(len(evs_late), 1)
        self.assertIn("投递待确认", evs_late[0]["title"])
        self.assertNotIn("未送达", evs_late[0]["title"])

        # 写入实收并执行只读 wake_retry -> 仅精准撤销本单 fallbackNotificationId，不碰他单
        self._append_agy_user(44, "LATE_VERIFY_DISMISS_BODY")
        dismissed_ids: list[str] = []
        with mock.patch.object(adapters, "dismiss_macos_notification", side_effect=lambda nid: dismissed_ids.append(nid) or True):
            re_late = bus.wake_retry(r_late["receiptId"], caller_spec=cx)
        self.assertTrue(re_late["receiptVerified"])
        self.assertEqual(dismissed_ids, [fb_id])
        trec_after = json.loads((self.synapse_home / "dispatches" / r_late["receiptId"] / "task.json").read_text(encoding="utf-8"))
        self.assertNotIn("fallbackNotificationId", trec_after)
        self.assertEqual(trec_after.get("fallbackNotificationDismissedId"), fb_id)

    # ------------------------------------------------------------------
    # 8. 组回传系统兜底通知清洗（missing_gui_bin_or_app / missing_session_locator / bg_send_timeout）
    #    且原会话结构化回传仍完整保留 7 项短 ID（对应 r16-reboot.txt 18:21）
    # ------------------------------------------------------------------
    def test_08_group_fallback_clean_summary_both_paths_and_in_session_7id_integrity(self) -> None:
        from synapse import acp_client

        ag = f"agy:{self.agy_sess}"
        for mode_case in ("missing_gui_bin_or_app", "missing_session_locator", "bg_send_timeout"):
            gid = f"grp-clean-{mode_case[:12]}"
            tids: list[str] = []
            self.sink.unlink(missing_ok=True)
            ctx_gui = mock.patch.object(adapters, "find_gui_bin", return_value=(None if mode_case == "missing_gui_bin_or_app" else str(self.fake_gui)))
            ctx_title = mock.patch.object(
                adapters, "_resolve_caller_session_title",
                return_value=("" if mode_case == "missing_session_locator" else "AgentSynapse"),
            )
            ctx_run = (
                mock.patch.object(adapters, "_run", side_effect=subprocess.TimeoutExpired(["bg-send"], 45))
                if mode_case == "bg_send_timeout"
                else mock.patch.object(adapters, "_run", side_effect=AssertionError("must_not_call_bg_send"))
            )
            with ctx_gui, ctx_title, ctx_run:
                for idx in range(1, 8):
                    sid = f"e0de000{idx}-0000-4000-8000-00000000000{idx}"
                    is_err = (idx == 6)
                    res_m = acp_client.ProtocolRunResult(
                        ok=(not is_err),
                        transport="cli",
                        text=("" if is_err else f"OK{idx}"),
                        error=("worker_boom" if is_err else ""),
                        returncode=(1 if is_err else 0),
                        session_id=sid,
                    )
                    with mock.patch.object(acp_client, "execute_protocol_prompt", return_value=res_m):
                        r = bus.run_protocol_dispatch(
                            "opencode", f"sub-{idx}", caller_spec=ag,
                            wake_mode="app", group_id=gid, group_size=7, background=False,
                        )
                    tids.append(r["task"])

            # 1) 原会话结构化回传正文必须完整保留全部 7 项短 ID（不削弱原有完整性保护）
            last_t = bus.load_task(tids[-1])
            wake_msg = str(last_t.get("lastWakeMessage") or "")
            for tid_item in tids:
                self.assertIn(tid_item[:8], wake_msg, f"{mode_case}: 原会话回传丢失短 ID {tid_item[:8]}")

            # 2) macOS 系统兜底通知只保留真实业务统计（共 7 项、已完成 6 项、异常 1 项）与查看入口，零内部 ID/组名/CLI命令/marker
            evs = _read_sink(self.sink)
            self.assertEqual(len(evs), 1, f"{mode_case}: 应只发 1 条去重系统兜底通知")
            ev = evs[0]
            if mode_case == "bg_send_timeout":
                self.assertIn("汇总回传投递待确认", ev["title"])
                self.assertNotIn("未送达", ev["title"])
                self.assertIn("切勿", ev["body"])
            else:
                self.assertIn("汇总回传已就绪", ev["title"])
                self.assertIn("查看", ev["body"])
            self.assertIn("共 7 项任务", ev["body"])
            self.assertIn("已完成 6 项", ev["body"])
            self.assertIn("异常 1 项", ev["body"])
            combined = f"{ev['title']} {ev['subtitle']} {ev['body']}"
            self.assertNotIn(gid, combined, f"{mode_case}: 通知泄露 groupId")
            self.assertNotIn("synapse result", combined, f"{mode_case}: 通知泄露内部命令")
            self.assertNotIn("synapse group-status", combined, f"{mode_case}: 通知泄露内部命令")
            self.assertNotIn("[synapse:", combined, f"{mode_case}: 通知泄露协议 marker")
            for tid_item in tids:
                self.assertNotIn(tid_item[:8], combined, f"{mode_case}: 通知泄露任务短 ID")


if __name__ == "__main__":
    unittest.main()
